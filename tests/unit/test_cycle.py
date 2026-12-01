"""Rounds and baselines come from accepted reviews; roles and the contract lock at the first
paid send; changing them needs `review reassign`."""

from __future__ import annotations

import pytest

from llmcrossreview import accept, cycle
from llmcrossreview.errors import LLMCrossreviewError

from .conftest import FakeCodex, Repo


def reassign(repo: Repo, builder: str, reviewer: str, confirm=lambda _t, _w: True):  # noqa: ANN001, ANN201
    return cycle.reassign(repo.g, "ABC-101", builder=builder, reviewer=reviewer, confirm=confirm)


def fix(repo: Repo, text: str) -> str:
    repo.write("src/app.txt", text + "\n")
    return repo.commit(text)


def test_rounds_follow_accepted_reviews(repo: Repo, fake_codex: FakeCodex) -> None:
    assert (repo.position().cycle, repo.position().round) == (1, 1)
    first = repo.head()
    repo.accept_review("CHANGES REQUESTED")
    where = repo.position()
    assert (where.round, where.previous_reviewed) == (2, first)

    second = fix(repo, "first fix")
    request = repo.prepared()
    assert request.manifest["round"] == 2
    assert request.manifest["previous_reviewed"] == first
    assert repo.send(request.request_path).state == accept.ACCEPTED
    where = repo.position()
    assert (where.round, where.previous_reviewed) == (3, second)


def test_insufficient_evidence_is_recorded_but_the_round_repeats(
    repo: Repo, fake_codex: FakeCodex
) -> None:
    first = repo.head()
    repo.accept_review("INSUFFICIENT EVIDENCE")
    where = repo.position()
    assert (where.round, where.previous_reviewed, len(where.accepted)) == (1, None, 1)

    repo.accept_review("CHANGES REQUESTED")  # the same round 1, asked again
    fix(repo, "fix")
    repo.accept_review("INSUFFICIENT EVIDENCE")
    where = repo.position()
    # still round 2, still against the commit the last *decision* examined
    assert (where.round, where.previous_reviewed) == (2, first)
    assert [e.round for e in repo.records().ledger()] == [1, 1, 2]


def test_a_rejected_attempt_does_not_move_the_round(repo: Repo, fake_codex: FakeCodex) -> None:
    fake_codex.set(reply="nonsense")
    assert repo.send(repo.prepared().request_path).state == accept.REJECTED
    assert repo.position().round == 1


@pytest.mark.parametrize(("cycle_number", "round_number"), [(1, 2), (2, 1), (1, 3)])
def test_prepare_refuses_an_author_file_for_another_round(
    repo: Repo, cycle_number: int, round_number: int
) -> None:
    path = repo.author(round_number=round_number, cycle_number=cycle_number)
    with pytest.raises(LLMCrossreviewError, match="the next is cycle 1 round 1"):
        repo.prepare(author_path=path, no_verify=True)


def test_prepare_refuses_a_remediation_with_nothing_new(repo: Repo, fake_codex: FakeCodex) -> None:
    repo.accept_review("CHANGES REQUESTED")
    with pytest.raises(LLMCrossreviewError, match="no remediation delta"):
        repo.prepared()


def test_prepare_refuses_rewritten_history(repo: Repo, fake_codex: FakeCodex) -> None:
    repo.accept_review("CHANGES REQUESTED")
    repo.git("commit", "-q", "--amend", "--allow-empty", "-m", "rewritten")
    with pytest.raises(LLMCrossreviewError, match="must be an ancestor"):
        repo.prepared()


def test_author_init_takes_the_round_from_the_records(repo: Repo, fake_codex: FakeCodex) -> None:
    repo.accept_review("CHANGES REQUESTED")
    fix(repo, "fix")
    result = repo.cli("author", "init", "ABC-101")
    assert result.returncode == 0, result.stderr
    assert "ABC-101_c1_r2.md" in result.stdout
    wrong = repo.cli("author", "init", "ABC-101", "--round", "5")
    assert "will refuse this file" in wrong.stderr


# -- the lock -----------------------------------------------------------------------------


def test_roles_lock_when_a_review_is_sent_even_if_it_fails(
    repo: Repo, fake_codex: FakeCodex
) -> None:
    request = repo.prepared()
    assert repo.position().lock is None  # preparing locks nothing
    fake_codex.set(fail="boom")
    repo.send(request.request_path)
    lock = repo.position().lock
    assert lock is not None
    assert (lock.builder, lock.reviewer) == ("claude", "codex")
    assert lock.contract_digest == request.manifest["contract"]["digest"]  # type: ignore[index]
    with pytest.raises(LLMCrossreviewError, match="locked: builder claude -> codex"):
        author = repo.root / ".llmcrossreview/author/ABC-101_c1_r1.md"
        repo.prepare(author_path=author, no_verify=True, builder="codex", reviewer="claude")


def test_a_request_prepared_before_the_lock_is_checked_again_at_run(
    repo: Repo, fake_codex: FakeCodex
) -> None:
    request = repo.prepared()
    repo.seed_accepted(repo.head(), verdict="INSUFFICIENT EVIDENCE")
    event = repo.records().cycle_events()[-1]
    repo.records().append_cycle_event({**event, "builder": "codex"})
    with pytest.raises(LLMCrossreviewError, match="is locked: builder codex -> claude"):
        repo.send(request.request_path)
    assert fake_codex.calls("exec") == []


def test_a_changed_contract_is_refused(repo: Repo, fake_codex: FakeCodex) -> None:
    repo.seed_accepted(repo.head(), verdict="INSUFFICIENT EVIDENCE")
    event = repo.records().cycle_events()[-1]
    repo.records().append_cycle_event({**event, "contract_digest": "0" * 64})
    with pytest.raises(LLMCrossreviewError, match="locked: contract"):
        repo.prepared()


def test_reassign_needs_a_lock(repo: Repo) -> None:
    with pytest.raises(LLMCrossreviewError, match="no cycle lock yet"):
        reassign(repo, "codex", "claude")


def test_reassign_replaces_the_lock_when_nothing_was_accepted(
    repo: Repo, fake_codex: FakeCodex
) -> None:
    fake_codex.set(fail="boom")
    repo.send(repo.prepared().request_path)
    done = reassign(repo, "codex", "claude")
    assert (done.new_cycle, done.cycle) == (False, 1)
    lock = repo.position().lock
    assert lock is not None and (lock.builder, lock.reviewer) == ("codex", "claude")
    assert lock.contract_digest is None  # locks again at the next send
    assert len(repo.records().cycle_events()) == 2  # the history is kept


@pytest.mark.parametrize("verdict", ["CHANGES REQUESTED", "INSUFFICIENT EVIDENCE"])
def test_reassign_after_an_accepted_review_starts_a_new_broad_cycle(
    repo: Repo, fake_codex: FakeCodex, verdict: str
) -> None:
    repo.accept_review(verdict)
    done = reassign(repo, "codex", "claude")
    assert (done.new_cycle, done.cycle) == (True, 2)
    where = repo.position()
    assert (where.cycle, where.round, where.previous_reviewed) == (2, 1, None)
    assert len(repo.records().ledger()) == 1  # nothing is removed


def test_reassign_without_approval_changes_nothing(repo: Repo, fake_codex: FakeCodex) -> None:
    repo.accept_review("CHANGES REQUESTED")
    before = repo.records().cycle_events()
    with pytest.raises(LLMCrossreviewError, match="Not approved"):
        reassign(repo, "codex", "claude", confirm=lambda _t, _w: False)
    assert repo.records().cycle_events() == before


def test_a_gap_in_the_ledger_is_refused(repo: Repo) -> None:
    repo.seed_accepted(repo.head())
    repo.seed_accepted(repo.head())
    (repo.records().dir / "accepted" / "0001.json").unlink()
    with pytest.raises(LLMCrossreviewError, match="gap"):
        repo.position()


def test_records_survive_removing_the_worktree(
    repo: Repo, fake_codex: FakeCodex, tmp_path_factory: pytest.TempPathFactory
) -> None:
    linked = tmp_path_factory.mktemp("linked") / "tree"
    repo.git("switch", "-q", "main")
    repo.git("worktree", "add", "-q", str(linked), "feat/abc-101")
    worktree = Repo(linked)
    status = worktree.accept_review("APPROVE")
    assert status.directory.is_relative_to(repo.root / ".git" / "llmcrossreview")
    repo.git("worktree", "remove", "--force", str(linked))
    repo.git("switch", "-q", "feat/abc-101")
    assert [e.verdict for e in repo.records().ledger()] == ["APPROVE"]
    assert (status.directory / "response.md").is_file()
