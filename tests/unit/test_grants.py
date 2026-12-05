"""Standing grants (approve several paid reviews ahead of time) and `items` / `next`."""

from __future__ import annotations

import datetime as dt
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


def grant(repo: Repo, *, items: tuple[str, ...] = (ITEM,), sends: int | None = 3,
          hours: int | None = 24, **options: object) -> grants.Grant:  # fmt: skip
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
                   same_model=False, round_=1, confirmed_round=None)[0]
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


# -- permanent grants ---------------------------------------------------------------------


def test_a_permanent_grant_never_expires_and_counts_unlimited_sends(
    repo: Repo, fake_codex: FakeCodex, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = grant(repo, sends=None, hours=None, items=(grants.ANY_ITEM,))
    assert made.permanent and made.expires_at is None and made.sends is None
    record = json.loads((grants.grants_dir() / "active" / f"{made.id}.json").read_text())
    assert record["schema"] == 3 and record["sends"] is None and record["expires_at"] is None

    fake_codex.set(verdict="CHANGES REQUESTED")
    first = repo.send(repo.prepared().request_path, confirm=no_terminal)
    assert approved_by(first) == f"standing grant {made.id} (send 1 of unlimited)"

    # years later, and well past what a bounded grant may allow
    far = grants._utcnow() + dt.timedelta(days=3650)
    monkeypatch.setattr(grants, "_utcnow", lambda: far)
    assert not made.expired()
    uses = grants._uses_dir(made.id)
    for number in range(2, grants.MAX_SENDS + 2):
        (uses / f"use-{number}.json").write_text("{}")
    repo.write("src/app.txt", "hello, fixed\n")
    repo.commit("fix")
    fake_codex.set(verdict="APPROVE")
    later = repo.send(repo.prepared().request_path, confirm=no_terminal)
    assert later.state == accept.ACCEPTED, later.reasons
    assert approved_by(later) == (
        f"standing grant {made.id} (send {grants.MAX_SENDS + 2} of unlimited)"
    )
    assert grants.used(made.id) == grants.MAX_SENDS + 2


def test_a_capped_permanent_grant_still_stops_at_its_cap(repo: Repo, fake_codex: FakeCodex) -> None:
    made = grant(repo, sends=1, hours=None)
    assert made.permanent and made.sends == 1
    fake_codex.set(verdict="CHANGES REQUESTED")
    assert approved_by(repo.send(repo.prepared().request_path, confirm=no_terminal)) == (
        f"standing grant {made.id} (send 1 of 1)"
    )
    repo.write("src/app.txt", "hello, fixed\n")
    repo.commit("fix")
    assert "all 1 sends are used" in refused(
        repo, repo.prepared().request_path, "no controlling terminal"
    )


def test_a_permanent_grant_still_binds_its_terms(repo: Repo, fake_codex: FakeCodex) -> None:
    grant(repo, sends=None, hours=None, policy_from="head")
    repo.write(".gitignore", ".llmcrossreview/\nprivate/\n")
    repo.write(
        ".llmcrossreview.toml",
        config_text() + "\n[reviewer.codex]\nreadable_ignored = ['private']\n",
    )
    repo.commit("the branch widens what the reviewer reads")
    request = repo.prepared(policy_from="head").request_path
    assert "policy_config_sha256 differs" in refused(repo, request, "no controlling terminal")
    assert fake_codex.calls("exec") == []


def test_only_a_permanent_grant_may_leave_sends_unlimited() -> None:
    with pytest.raises(LLMCrossreviewError, match="only a permanent grant"):
        grants.build(items=[ITEM], sends=None, hours=4, terms_={})
    with pytest.raises(LLMCrossreviewError, match="between"):
        grants.build(items=[ITEM], sends=grants.MAX_SENDS + 1, hours=None, terms_={})


def test_the_permanent_terms_are_shown_to_the_operator() -> None:
    made = grants.build(items=[ITEM], sends=None, hours=None, terms_={"clone": "/x/.git"})
    text = made.describe()
    assert "UNLIMITED PAID reviews" in text
    assert "expires     never (permanent)" in text and "sends       unlimited" in text


@pytest.mark.parametrize(
    ("schema", "sends", "expires_at"),
    [
        (1, None, "2030-01-01T00:00:00Z"),  # schema 1 never had open fields
        (1, 3, None),
        (2, None, "2030-01-01T00:00:00Z"),  # unlimited sends only when permanent
        (2, "3", None),
        (2, True, None),
        (2, 0, None),
        (2, 3, "soon"),
        (4, 3, None),
    ],
)
def test_a_malformed_permanent_record_grants_nothing(
    schema: int, sends: object, expires_at: object
) -> None:
    made = grants.create(
        grants.build(items=[ITEM], sends=None, hours=None, terms_={"clone": "/x/.git"}),
        lambda _t, _w: True,
    )
    path = grants.grants_dir() / "active" / f"{made.id}.json"
    data = json.loads(path.read_text())
    data.update(schema=schema, sends=sends, expires_at=expires_at)
    path.write_text(json.dumps(data))
    assert grants.active() == []


def test_a_schema_1_record_still_loads() -> None:
    made = grants.create(
        grants.build(items=[ITEM], sends=2, hours=4, terms_={"clone": "/x/.git"}),
        lambda _t, _w: True,
    )
    path = grants.grants_dir() / "active" / f"{made.id}.json"
    data = json.loads(path.read_text())
    data["schema"] = 1
    path.write_text(json.dumps(data))
    assert [g.id for g in grants.active()] == [made.id]


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (("--permanent", "--hours", "4"), "not allowed with"),
        (("--sends", "2"), "one of the arguments"),
        (("--hours", "4"), "--sends is required"),
    ],
)
def test_the_cli_checks_the_grant_lifetime(
    repo: Repo, fake_codex: FakeCodex, args: tuple[str, ...], message: str
) -> None:
    result = repo.cli("grant", "create", "--any-item", *args)
    assert result.returncode == 2, result.stdout + result.stderr
    assert message in result.stderr
    assert grants.active() == []


def test_the_cli_cannot_create_a_permanent_grant_without_a_terminal(
    repo: Repo, fake_codex: FakeCodex
) -> None:
    result = repo.cli("grant", "create", "--any-item", "--permanent")
    assert result.returncode == 2, result.stdout + result.stderr
    assert "terminal" in result.stderr
    assert grants.active() == []


def test_grant_list_shows_a_permanent_grant(repo: Repo, fake_codex: FakeCodex) -> None:
    made = grant(repo, sends=None, hours=None, items=(grants.ANY_ITEM,))
    out = repo.cli("grant", "list").stdout
    assert f"{made.id}  0/\u221e sends used  permanent  rounds 3/5  any item" in out


# -- round limits -------------------------------------------------------------------------


def next_round(repo: Repo, text: str) -> Path:
    """Fix something, commit, and prepare the next round's request."""
    repo.write("src/app.txt", text)
    repo.commit(text)
    return repo.prepared().request_path


def test_a_grant_covers_rounds_up_to_its_check_in(repo: Repo, fake_codex: FakeCodex) -> None:
    made = grant(repo, sends=None, hours=None, check_in_after=2, max_rounds=3)
    fake_codex.set(verdict="CHANGES REQUESTED")
    first = repo.send(repo.prepared().request_path, confirm=no_terminal)
    second = repo.send(next_round(repo, "fix 1\n"), confirm=no_terminal)
    assert approved_by(first) == f"standing grant {made.id} (send 1 of unlimited)"
    assert approved_by(second) == f"standing grant {made.id} (send 2 of unlimited)"

    # round 3 is past the check-in: not covered until the user confirms it in chat
    request = next_round(repo, "fix 2\n")
    calls = len(fake_codex.calls("exec"))
    text = refused(repo, request, "no controlling terminal")
    assert "round 3 is past the check-in point (2)" in text
    assert "--confirmed-round 3" in text
    assert len(fake_codex.calls("exec")) == calls
    assert grants.used(made.id) == 2

    third = repo.send(request, confirm=no_terminal, confirmed_round=3)
    assert third.state == accept.ACCEPTED, third.reasons
    assert approved_by(third) == (
        f"standing grant {made.id} (send 3 of unlimited; round 3 past check-in 2, "
        "confirmed in chat)"
    )


def test_a_round_past_the_cap_needs_its_own_confirmation(repo: Repo, fake_codex: FakeCodex) -> None:
    made = grant(repo, sends=None, hours=None, check_in_after=1, max_rounds=1)
    fake_codex.set(verdict="CHANGES REQUESTED")
    repo.send(repo.prepared().request_path, confirm=no_terminal)
    request = next_round(repo, "fix 1\n")
    text = refused(repo, request, "no controlling terminal")
    assert "round 2 is past the cap of 1 round per cycle" in text
    status = repo.send(request, confirm=no_terminal, confirmed_round=2)
    assert approved_by(status) == (
        f"standing grant {made.id} (send 2 of unlimited; round 2 past cap 1, confirmed in chat)"
    )


def test_a_confirmation_for_another_round_is_refused(repo: Repo, fake_codex: FakeCodex) -> None:
    grant(repo, sends=None, hours=None)
    calls = len(fake_codex.calls("exec"))
    with pytest.raises(LLMCrossreviewError, match="--confirmed-round 5 .* round 1"):
        repo.send(repo.prepared().request_path, confirm=no_terminal, confirmed_round=5)
    with pytest.raises(LLMCrossreviewError, match="--confirmed-round 5 .* round 1"):
        run.dry_run(repo.g, run.RunOptions(request=repo.prepared().request_path, confirmed_round=5))
    assert len(fake_codex.calls("exec")) == calls


def test_the_dry_run_names_the_round_limit(repo: Repo, fake_codex: FakeCodex) -> None:
    made = grant(repo, sends=None, hours=None, check_in_after=1, max_rounds=1)
    fake_codex.set(verdict="CHANGES REQUESTED")
    repo.send(repo.prepared().request_path, confirm=no_terminal)
    request = next_round(repo, "fix 1\n")
    out = repo.cli("review", "run", str(request), "--dry-run")
    assert out.returncode == 0, out.stdout + out.stderr
    assert f"round limits: grant {made.id}: round 2 is past the cap of 1" in out.stdout
    ok = repo.cli("review", "run", str(request), "--dry-run", "--confirmed-round", "2")
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert f"round limits: grant {made.id}: round 2 past cap 1, confirmed in chat" in ok.stdout


def test_an_older_grant_gets_the_default_round_limits() -> None:
    made = grants.create(
        grants.build(items=[ITEM], sends=None, hours=None, terms_={"clone": "/x/.git"}),
        lambda _t, _w: True,
    )
    path = grants.grants_dir() / "active" / f"{made.id}.json"
    data = json.loads(path.read_text())
    data["schema"] = 2
    del data["check_in_after"], data["max_rounds"]
    path.write_text(json.dumps(data))
    [loaded] = grants.active()
    assert (
        (loaded.check_in_after, loaded.max_rounds)
        == (
            grants.DEFAULT_CHECK_IN_AFTER,
            grants.DEFAULT_MAX_ROUNDS,
        )
        == (3, 5)
    )


@pytest.mark.parametrize(
    "limits",
    [{}, {"check_in_after": 0}, {"max_rounds": "5"}, {"check_in_after": True},
     {"check_in_after": 4, "max_rounds": 3}, {"max_rounds": grants.MAX_ROUNDS + 1}],
)  # fmt: skip
def test_a_schema_3_record_with_bad_round_limits_grants_nothing(limits: dict) -> None:
    made = grants.create(
        grants.build(items=[ITEM], sends=1, hours=1, terms_={"clone": "/x/.git"}),
        lambda _t, _w: True,
    )
    path = grants.grants_dir() / "active" / f"{made.id}.json"
    data = json.loads(path.read_text())
    del data["check_in_after"], data["max_rounds"]
    data.update(limits)
    path.write_text(json.dumps(data))
    assert grants.active() == []


@pytest.mark.parametrize(
    ("check_in_after", "max_rounds"), [(0, 5), (4, 3), (3, grants.MAX_ROUNDS + 1)]
)
def test_round_limits_are_checked_when_granting(check_in_after: int, max_rounds: int) -> None:
    with pytest.raises(LLMCrossreviewError, match="round"):
        grants.build(
            items=[ITEM], sends=1, hours=1, terms_={},
            check_in_after=check_in_after, max_rounds=max_rounds,
        )  # fmt: skip


def test_the_round_limits_are_shown_to_the_operator(repo: Repo, fake_codex: FakeCodex) -> None:
    made = grants.build(
        items=[ITEM], sends=None, hours=None, terms_={"clone": "/x/.git"},
        check_in_after=2, max_rounds=4,
    )  # fmt: skip
    assert "rounds      check in after 2, at most 4 per cycle" in made.describe()
    listed = grant(repo, sends=None, hours=None, check_in_after=2, max_rounds=4)
    assert (
        f"{listed.id}  0/\u221e sends used  permanent  rounds 2/4"
        in repo.cli("grant", "list").stdout
    )


def test_the_cli_checks_the_round_limits(repo: Repo, fake_codex: FakeCodex) -> None:
    result = repo.cli(
        "grant", "create", "--any-item", "--permanent", "--check-in-after", "4",
        "--max-rounds", "3",
    )  # fmt: skip
    assert result.returncode == 2, result.stdout + result.stderr
    assert "--check-in-after" in result.stderr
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
        same_model=True, round_=1, confirmed_round=None,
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
        data["schema"] = grants.SCHEMA + 1  # a schema this version does not know
        path.write_text(json.dumps(data))
    else:
        path.rename(path.with_name("g000000000000.json"))
    assert grants.active() == []
