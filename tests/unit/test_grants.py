"""Standing grants (approve several paid reviews ahead of time) and `items` / `next`."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from llmcrossreview import accept, approval, grants, progress, run
from llmcrossreview.errors import LLMCrossreviewError
from llmcrossreview.policy import head_config

from .conftest import FakeCodex, Repo, config_text

ITEM = "ABC-101"


def no_terminal(_text: str, _word: str) -> bool:
    raise approval.NoTerminal("no terminal")


def grant(repo: Repo, *, items: tuple[str, ...] = (ITEM,), sends: int = 3, hours: int = 24,
          **options: object) -> grants.Grant:  # fmt: skip
    made = run.new_grant(repo.g, items=list(items), sends=sends, hours=hours, **options)  # type: ignore[arg-type]
    return grants.create(made, lambda _text, _word: True)


def refused(repo: Repo, request: Path, match: str, **options: object) -> str:
    with pytest.raises(LLMCrossreviewError, match=match) as excinfo:
        repo.send(request, confirm=no_terminal, **options)
    return str(excinfo.value)


def approved_by(status: object) -> str:
    receipt = json.loads((status.directory / "receipt.json").read_text())  # type: ignore[attr-defined]
    return str(receipt["approval"]["by"])


# -- what a grant covers ------------------------------------------------------------------


def test_a_grant_sends_without_a_terminal_and_counts_the_send(
    repo: Repo, fake_codex: FakeCodex
) -> None:
    made = grant(repo, sends=2)
    status = repo.send(repo.prepared().request_path, confirm=no_terminal)
    assert status.state == accept.ACCEPTED, status.reasons
    assert approved_by(status) == f"standing grant {made.id} (send 1 of 2)"
    assert grants.used(made.id) == 1


def test_a_grant_carries_the_loop_into_later_rounds(repo: Repo, fake_codex: FakeCodex) -> None:
    made = grant(repo, sends=2)
    fake_codex.set(verdict="CHANGES REQUESTED")
    first = repo.send(repo.prepared().request_path, confirm=no_terminal)
    assert first.state == accept.ACCEPTED and first.verdict == "CHANGES REQUESTED"

    repo.write("src/app.txt", "hello, fixed\n")
    repo.commit("fix")
    fake_codex.set(verdict="APPROVE")
    second = repo.send(repo.prepared().request_path, confirm=no_terminal)
    assert second.state == accept.ACCEPTED, second.reasons
    assert approved_by(second) == f"standing grant {made.id} (send 2 of 2)"

    # every send is used: the next one needs you again, and nothing is spent
    repo.write("src/app.txt", "hello, again\n")
    repo.commit("more")
    calls = len(fake_codex.calls("exec"))
    text = refused(repo, repo.prepared().request_path, "no controlling terminal")
    assert "all 2 sends are used" in text
    assert len(fake_codex.calls("exec")) == calls


@pytest.mark.parametrize(
    ("options", "reason"),
    [({"model": "another-model"}, "model differs"), ({"effort": "low"}, "effort differs"),
     ({"timeout_s": 99}, "timeout_s differs")],
)  # fmt: skip
def test_a_send_on_other_terms_is_not_covered(
    repo: Repo, fake_codex: FakeCodex, options: dict, reason: str
) -> None:
    grant(repo)
    text = refused(repo, repo.prepared().request_path, "no controlling terminal", **options)
    assert reason in text
    assert fake_codex.calls("exec") == []


def test_a_changed_codex_config_is_not_covered(repo: Repo, fake_codex: FakeCodex) -> None:
    grant(repo)
    codex_config = Path(repo.g.root).parent / "home" / ".codex" / "config.toml"
    codex_config.write_text('model = "swapped"\n')
    assert "model differs" in refused(repo, repo.prepared().request_path, "no controlling")
    assert fake_codex.calls("exec") == []


def test_another_item_is_not_covered(repo: Repo, fake_codex: FakeCodex) -> None:
    grant(repo, items=("ABC-102",))
    text = refused(repo, repo.prepared().request_path, "no controlling terminal")
    assert f"does not cover item {ITEM}" in text
    assert fake_codex.calls("exec") == []


def test_any_item_covers_every_item(repo: Repo, fake_codex: FakeCodex) -> None:
    grant(repo, items=(grants.ANY_ITEM,))
    assert repo.send(repo.prepared().request_path, confirm=no_terminal).state == accept.ACCEPTED


def test_an_expired_grant_covers_nothing(
    repo: Repo, fake_codex: FakeCodex, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = grant(repo, hours=1)
    later = grants._parse_time(made.expires_at)
    monkeypatch.setattr(grants, "_utcnow", lambda: later)
    assert "expired" in refused(repo, repo.prepared().request_path, "no controlling terminal")
    assert fake_codex.calls("exec") == []


def test_a_revoked_grant_covers_nothing(repo: Repo, fake_codex: FakeCodex) -> None:
    made = grant(repo)
    grants.revoke(made.id)
    refused(repo, repo.prepared().request_path, "no controlling terminal")
    assert fake_codex.calls("exec") == []
    with pytest.raises(LLMCrossreviewError, match="no active grant"):
        grants.revoke(made.id)


def test_a_request_whose_gates_did_not_run_is_never_covered(
    repo: Repo, fake_codex: FakeCodex
) -> None:
    grant(repo)
    request = repo.prepared(no_verify=True).request_path
    assert "not-verified" in refused(repo, request, "no controlling terminal")
    assert fake_codex.calls("exec") == []


def test_a_grant_never_covers_a_same_model_review(repo: Repo, fake_codex: FakeCodex) -> None:
    with pytest.raises(LLMCrossreviewError, match="same-model"):
        run.new_grant(repo.g, items=[ITEM], sends=1, hours=1, builder="codex")


def test_a_branch_that_edits_the_config_is_not_covered_under_policy_from_head(
    repo: Repo, fake_codex: FakeCodex
) -> None:
    grant(repo, policy_from="head")
    repo.write(".gitignore", ".llmcrossreview/\nprivate/\n")
    repo.write(
        ".llmcrossreview.toml",
        config_text() + "\n[reviewer.codex]\nreadable_ignored = ['private']\n",
    )
    repo.commit("the branch widens what the reviewer reads")
    request = repo.prepared(policy_from="head").request_path
    assert "policy_config_sha256 differs" in refused(repo, request, "no controlling terminal")
    assert fake_codex.calls("exec") == []


def test_the_policy_ref_moving_does_not_void_a_grant(repo: Repo, fake_codex: FakeCodex) -> None:
    """Merging an earlier milestone moves main; the config bytes, and so the grant, stand."""
    grant(repo)
    repo.git("switch", "-q", "main")
    repo.write("docs/other.md", "unrelated\n")
    repo.commit("main moves on")
    repo.git("switch", "-q", "feat/abc-101")
    repo.git("rebase", "-q", "main")
    assert repo.send(repo.prepared().request_path, confirm=no_terminal).state == accept.ACCEPTED


def test_a_one_time_approval_is_used_before_a_grant(repo: Repo, fake_codex: FakeCodex) -> None:
    made = grant(repo)
    grants.revoke(made.id)
    request = repo.prepared().request_path
    text = refused(repo, request, "no controlling terminal")
    action = text.split("llmcrossreview approve ")[1].split()[0]
    approval.approve(action, lambda _text, _word: True)
    again = grant(repo)
    status = repo.send(request, confirm=no_terminal)
    assert approved_by(status) == "llmcrossreview approve"
    assert grants.used(again.id) == 0


def test_no_more_than_the_granted_sends_can_be_claimed() -> None:
    terms = {"clone": "/x/.git", "model": "m"}
    made = grants.create(
        grants.build(items=[ITEM], sends=2, hours=1, terms_=terms), lambda _t, _w: True
    )
    results = [
        grants.use(item=ITEM, action_id="a" * 20, send_terms=terms, verification="gates-passed",
                   same_model=False)[0]
        for _ in range(3)
    ]  # fmt: skip
    assert results[:2] == [
        f"standing grant {made.id} (send 1 of 2)",
        f"standing grant {made.id} (send 2 of 2)",
    ]
    assert results[2] is None


def test_a_tampered_grant_file_grants_nothing() -> None:
    terms = {"clone": "/x/.git"}
    made = grants.create(
        grants.build(items=[ITEM], sends=1, hours=1, terms_=terms), lambda _t, _w: True
    )
    path = grants.grants_dir() / "active" / f"{made.id}.json"
    data = json.loads(path.read_text())
    data["sends"] = "lots"
    path.write_text(json.dumps(data))
    assert grants.active() == []


@pytest.mark.parametrize(("sends", "hours"), [(0, 1), (grants.MAX_SENDS + 1, 1), (1, 0),
                                              (1, grants.MAX_HOURS + 1)])  # fmt: skip
def test_grant_limits(sends: int, hours: int) -> None:
    with pytest.raises(LLMCrossreviewError, match="between"):
        grants.build(items=[ITEM], sends=sends, hours=hours, terms_={})


def test_creating_a_grant_needs_the_operator(repo: Repo, fake_codex: FakeCodex) -> None:
    made = run.new_grant(repo.g, items=[ITEM], sends=1, hours=1)
    with pytest.raises(LLMCrossreviewError, match="Not granted"):
        grants.create(made, lambda _text, _word: False)
    assert grants.active() == []
    shown: list[str] = []
    grants.create(made, lambda text, word: shown.append(f"{word}\n{text}") or True)
    assert shown[0].startswith("grant\n") and "test-model" in shown[0]


def test_the_cli_cannot_create_a_grant_without_a_terminal(
    repo: Repo, fake_codex: FakeCodex
) -> None:
    result = repo.cli("grant", "create", "--item", ITEM, "--sends", "2", "--hours", "4")
    assert result.returncode == 2, result.stdout + result.stderr
    assert "terminal" in result.stderr
    assert grants.active() == []


# -- items and next -----------------------------------------------------------------------


def test_items_and_next_follow_the_reviews(repo: Repo, fake_codex: FakeCodex) -> None:
    config = head_config(repo.g, repo.head())
    assert config is not None
    states = progress.overview(repo.g, config, repo.head())
    assert [(s.id, s.state, s.spec_status) for s in states] == [
        ("ABC-101", progress.NOT_REVIEWED, "Not Started"),
        ("ABC-102", progress.NOT_REVIEWED, "Not Started"),
    ]
    assert progress.next_item(repo.g, config, repo.head()).id == "ABC-101"  # type: ignore[union-attr]

    repo.accept_review("CHANGES REQUESTED")
    state = progress.next_item(repo.g, config, repo.head())
    assert state is not None and state.id == "ABC-101"
    assert state.state == "CHANGES REQUESTED in round 1"

    repo.write("src/app.txt", "hello, fixed\n")
    repo.commit("fix")
    repo.accept_review("APPROVE")
    assert progress.next_item(repo.g, config, repo.head()).id == "ABC-102"  # type: ignore[union-attr]
    assert repo.cli("next", "--id-only").stdout == "ABC-102\n"
    assert progress.next_item(repo.g, config, repo.head(), skip_status=("Not Started",)) is None


def test_briefs_are_listed_in_file_name_order(tmp_path: Path) -> None:
    from .conftest import make_repo

    brief_config = config_text().split("[spec]")[0] + (
        '[spec]\nprovider = "brief"\ndir = "docs/briefs"\n\n'
        '[[gates]]\nname = "check"\nrun = ["true"]\n'
    )
    repo = make_repo(tmp_path / "briefs", brief_config)
    repo.write("docs/briefs/M02-second.md", "# Second\n")
    repo.write("docs/briefs/M01-first.md", '+++\ntitle = "First"\n+++\nBody.\n')
    repo.write("docs/briefs/notes.txt", "not a brief\n")
    repo.commit("briefs")
    config = head_config(repo.g, repo.head())
    assert config is not None
    states = progress.overview(repo.g, config, repo.head())
    assert [(s.id, s.title) for s in states] == [("M01-first", "First"), ("M02-second", "Second")]


def test_use_refuses_a_same_model_send_whatever_the_grant_says() -> None:
    terms = {"clone": "/x/.git", "builder": "codex", "reviewer": "codex"}
    grants.create(grants.build(items=[ITEM], sends=1, hours=1, terms_=terms), lambda _t, _w: True)
    how, why = grants.use(
        item=ITEM, action_id="a" * 20, send_terms=terms, verification="gates-passed",
        same_model=True,
    )  # fmt: skip
    assert how is None and "same-model" in why[0]


@pytest.mark.parametrize("tamper", ["schema", "renamed"])
def test_a_grant_file_that_does_not_match_itself_grants_nothing(tamper: str) -> None:
    made = grants.create(
        grants.build(items=[ITEM], sends=1, hours=1, terms_={"clone": "/x/.git"}),
        lambda _t, _w: True,
    )
    path = grants.grants_dir() / "active" / f"{made.id}.json"
    if tamper == "schema":
        data = json.loads(path.read_text())
        data["schema"] = 2
        path.write_text(json.dumps(data))
    else:
        path.rename(path.with_name("g000000000000.json"))
    assert grants.active() == []
