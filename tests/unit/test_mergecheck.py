"""`merge-check` passes only for an accepted APPROVE of what is about to be merged."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from llmcrossreview import accept, cycle, mergecheck

from .conftest import BACKLOG, FakeCodex, Repo, config_text, make_repo

ITEM = "ABC-101"
MERGE = "[merge]\npost_approval_paths = ['CHANGELOG.md', 'notes/']\n"


@pytest.fixture
def approved(tmp_path: Path, fake_codex: FakeCodex) -> Repo:
    repo = make_repo(tmp_path / "merge", config_text() + "\n" + MERGE)
    repo.accept_review("APPROVE")
    return repo


def check(repo: Repo) -> mergecheck.MergeCheck:
    return mergecheck.check(repo.g, ITEM)


def fails(repo: Repo, *reasons: str) -> None:
    result = check(repo)
    assert not result.passed
    text = "\n".join(result.reasons)
    for reason in reasons:
        assert reason in text, text


def test_an_approval_of_head_passes(approved: Repo) -> None:
    result = check(approved)
    assert result.passed, result.reasons
    assert result.approved is not None and result.approved.head == approved.head()


def test_no_review_fails(repo: Repo) -> None:
    fails(repo, "no review of ABC-101 has been accepted")


@pytest.mark.parametrize("verdict", ["CHANGES REQUESTED", "INSUFFICIENT EVIDENCE"])
def test_a_latest_verdict_other_than_approve_fails(
    repo: Repo, fake_codex: FakeCodex, verdict: str
) -> None:
    repo.accept_review(verdict)
    fails(repo, f"is {verdict}, not APPROVE")


def test_a_later_non_approval_withdraws_the_pass(approved: Repo) -> None:
    approved.write("src/app.txt", "more\n")
    approved.commit("more work")
    approved.accept_review("CHANGES REQUESTED")
    fails(approved, "CHANGES REQUESTED, not APPROVE")


def test_a_rejected_reply_that_says_approve_does_not_pass(
    repo: Repo, fake_codex: FakeCodex
) -> None:
    fake_codex.set(exit=1)
    assert repo.send(repo.prepared().request_path).state == accept.FAILED
    fails(repo, "no review of ABC-101 has been accepted")


def test_only_the_records_count_not_the_worktree_copy(repo: Repo) -> None:
    repo.write(".llmcrossreview/reviews/forged.response.md", "Verdict: APPROVE\n")
    fails(repo, "no review")


@pytest.mark.parametrize("kind", ["modified", "untracked", "hidden-untracked"])
def test_a_dirty_tree_fails(approved: Repo, kind: str) -> None:
    if kind == "hidden-untracked":
        approved.git("config", "status.showUntrackedFiles", "no")
    approved.write("src/app.txt" if kind == "modified" else "stray.txt", "x\n")
    fails(approved, "not clean")


def test_a_new_code_commit_makes_the_approval_stale(approved: Repo) -> None:
    approved.write("src/app.txt", "unreviewed\n")
    approved.commit("after approval")
    fails(approved, "stale", "src/app.txt changed after the approval")


def test_rewritten_history_is_stale(approved: Repo) -> None:
    approved.git("commit", "-q", "--amend", "--allow-empty", "-m", "rewritten")
    fails(approved, "not an ancestor")


def test_a_commit_that_changes_nothing_is_allowed(approved: Repo) -> None:
    approved.commit("empty")
    assert check(approved).passed


def test_listed_paths_may_change_after_approval(approved: Repo) -> None:
    approved.write("CHANGELOG.md", "released\n")
    approved.write("notes/handoff/today.md", "x\n")
    approved.commit("notes")
    result = check(approved)
    assert result.passed, result.reasons
    assert result.after_approval == ("CHANGELOG.md", "notes/handoff/today.md")


@pytest.mark.parametrize("path", ["CHANGELOG.md.orig", "notes2/x.md", "docs/context.md",
                                  "Makefile", "src/notes/x.md"])  # fmt: skip
def test_only_the_listed_paths(approved: Repo, path: str) -> None:
    approved.write(path, "changed\n")
    approved.commit("not listed")
    fails(approved, f"{path} changed after the approval")


def test_renaming_code_into_a_listed_directory_fails(approved: Repo) -> None:
    (approved.root / "notes").mkdir()
    approved.git("mv", "src/app.txt", "notes/app.txt")
    approved.commit("move code")
    fails(approved, "src/app.txt changed after the approval")


def test_a_later_commit_cannot_widen_what_may_change(approved: Repo) -> None:
    wider = config_text() + "\n[merge]\npost_approval_paths = ['src/']\n"
    approved.write(".llmcrossreview.toml", wider)
    approved.write("src/app.txt", "unreviewed\n")
    approved.commit("widen")
    fails(approved, "src/app.txt changed", ".llmcrossreview.toml changed")


def test_the_items_status_cell_may_change(approved: Repo) -> None:
    approved.write("docs/backlog.csv", BACKLOG.replace("once.,Not Started", "once.,Done"))
    approved.commit("mark done")
    result = check(approved)
    assert result.passed, result.reasons
    assert result.after_approval == ("docs/backlog.csv",)


@pytest.mark.parametrize(
    ("old", "new", "reason"),
    [
        ("Prints hello exactly once.", "Prints anything.", "not only in"),
        ("once.,Not Started,None", "once.,Done,ABC-999", "not only in"),
        ("Prints bye.,Not Started", "Prints bye.,Done", "not the ABC-101 row"),
        ("D99\n", "D99\nABC-103,Core,New,New.,New.,Not Started,None,\n", "added or removed"),
        ("ID,Epic", "ID,Area", "columns changed"),
    ],
)
def test_nothing_else_in_the_backlog_may_change(
    approved: Repo, old: str, new: str, reason: str
) -> None:
    assert old in BACKLOG
    approved.write("docs/backlog.csv", BACKLOG.replace(old, new))
    approved.commit("edit backlog")
    fails(approved, reason)


def test_a_mode_change_on_the_backlog_fails(approved: Repo) -> None:
    approved.write("docs/backlog.csv", BACKLOG.replace("once.,Not Started", "once.,Done"))
    (approved.root / "docs/backlog.csv").chmod(0o755)
    approved.commit("mark done and make executable")
    fails(approved, "file mode changed")


def test_a_status_outside_the_vocabulary_fails(tmp_path: Path, fake_codex: FakeCodex) -> None:
    config = config_text().replace(
        "[spec.columns]", '[spec.vocabularies]\nstatus = ["Not Started", "Done"]\n\n[spec.columns]'
    )
    repo = make_repo(tmp_path / "vocab", config)
    repo.accept_review("APPROVE")
    repo.write("docs/backlog.csv", BACKLOG.replace("once.,Not Started", "once.,Whatever"))
    repo.commit("odd status")
    fails(repo, "not in the vocabulary")


def test_a_same_model_approval_never_passes(tmp_path: Path, fake_codex: FakeCodex) -> None:
    roles = 'builder = "codex"\nreviewer = "codex"\nsame_model = "allow-labelled"\n'
    repo = make_repo(tmp_path / "same", config_text(roles=roles))
    status = repo.send(repo.prepared(allow_same_model=True).request_path)
    assert status.state == accept.ACCEPTED
    fails(repo, "SAME-MODEL")
    assert "SAME-MODEL" in check(repo).approved.labels  # type: ignore[union-attr]


def test_an_approval_of_an_unverified_request_never_passes(
    repo: Repo, fake_codex: FakeCodex
) -> None:
    status = repo.send(repo.prepare(no_verify=True).request_path)
    assert status.state == accept.ACCEPTED
    fails(repo, "verification is 'not-verified'")


def test_a_declared_gateless_project_passes(tmp_path: Path, fake_codex: FakeCodex) -> None:
    repo = make_repo(tmp_path / "none", config_text(gates="", extra_top="gates_none = true\n"))
    repo.accept_review("APPROVE")
    result = check(repo)
    assert result.passed, result.reasons


def edit_ledger(repo: Repo, **changes: object) -> None:
    path = repo.records().dir / "accepted" / "0001.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), **changes}))


def test_a_draft_record_never_passes(approved: Repo) -> None:
    edit_ledger(approved, draft=True)
    fails(approved, "is a draft")


@pytest.mark.parametrize("name", ["request.md", "manifest.json", "response.md"])
def test_a_tampered_record_never_passes(approved: Repo, name: str) -> None:
    [attempt] = approved.records().attempts()
    (attempt / name).write_bytes((attempt / name).read_bytes() + b"\n")
    with pytest.raises(Exception, match=f"{name} does not match the ledger"):
        check(approved)


def test_a_ledger_that_disagrees_with_its_manifest_never_passes(approved: Repo) -> None:
    edit_ledger(approved, head=approved.rev("HEAD~1"))
    approved.git("reset", "-q", "--hard", "HEAD")
    fails(approved, "does not match the manifest")


def test_a_ledger_verdict_the_reply_does_not_support_never_passes(
    repo: Repo, fake_codex: FakeCodex
) -> None:
    repo.accept_review("CHANGES REQUESTED")
    edit_ledger(repo, verdict="APPROVE")
    fails(repo, "does not support the recorded verdict")


def test_a_reassign_after_approval_withdraws_it(approved: Repo) -> None:
    cycle.reassign(
        approved.g, ITEM, builder="codex", reviewer="claude", confirm=lambda _t, _w: True
    )
    fails(approved, "no review of ABC-101 has been accepted in cycle 2")


def test_an_approval_outside_the_locked_roles_never_passes(approved: Repo) -> None:
    event = approved.records().cycle_events()[-1]
    approved.records().append_cycle_event({**event, "reviewer": "claude"})
    fails(approved, "locked roles and contract")


def test_the_cli_exit_status(approved: Repo) -> None:
    passed = approved.cli("merge-check", ITEM)
    assert passed.returncode == 0, passed.stderr
    assert "PASS: codex APPROVE" in passed.stdout
    approved.write("src/app.txt", "x\n")
    approved.commit("x")
    failed = approved.cli("merge-check", ITEM)
    assert failed.returncode == 1 and "FAIL: ABC-101 may not merge" in failed.stderr
