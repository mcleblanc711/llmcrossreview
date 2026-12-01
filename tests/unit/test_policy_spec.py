"""Policy ref vs HEAD, branch edits to policy and spec, and the two spec providers."""

from __future__ import annotations

from pathlib import Path

import pytest

from llmcrossreview.errors import LLMCrossreviewError
from llmcrossreview.gitx import Git
from llmcrossreview.policy import load_policy

from .conftest import Repo, config_text, make_repo, section


def body_of(repo: Repo, **kwargs: object) -> str:
    return repo.prepare(no_verify=True, **kwargs).request_path.read_text()


# -- policy ref ---------------------------------------------------------------------------


def test_gates_come_from_the_policy_ref_not_the_branch(repo: Repo) -> None:
    repo.write(".llmcrossreview.toml", config_text().replace("test -f src/app.txt", "true"))
    repo.commit("branch weakens its own gate")
    policy = repo.policy()
    assert policy.config.gates[0].run == ("sh", "-c", "test -f src/app.txt")
    body = body_of(repo)
    changes = section(body, "## Policy and spec changes on this branch")
    assert "- `.llmcrossreview.toml`" in changes
    assert body.index("## Policy and spec changes") < body.index("## Review-round contract")


def test_branch_edits_to_policy_text_are_surfaced_and_the_ref_text_is_used(repo: Repo) -> None:
    repo.write("docs/conventions.md", "- Anything goes.\n")
    repo.write("Makefile", "all:\n\tfalse\n")
    repo.commit("edit policy text and a watched path")
    body = body_of(repo)
    changes = section(body, "## Policy and spec changes on this branch")
    assert "- `docs/conventions.md`" in changes
    assert "- `Makefile` (watched path)" in changes
    conventions = section(body, "## Standing conventions this branch must honor")
    assert "Every function returns a value." in conventions
    assert "Anything goes." not in conventions


def test_no_changes_is_stated(repo: Repo) -> None:
    changes = section(body_of(repo), "## Policy and spec changes on this branch")
    assert "None: no policy file" in changes


def test_a_branch_that_adds_a_watched_path_is_still_caught(repo: Repo) -> None:
    repo.write(".llmcrossreview.toml", config_text(watch='["Makefile", "build.sh"]'))
    repo.write("build.sh", "echo\n")
    repo.commit("new watched file")
    changes = section(body_of(repo), "## Policy and spec changes on this branch")
    assert "`build.sh`" in changes


def test_no_config_at_the_policy_ref_is_refused_unless_bootstrapping(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "boot", config=False)
    repo.write(".llmcrossreview.toml", config_text())
    repo.commit("config arrives on the branch")
    with pytest.raises(LLMCrossreviewError, match="--policy-from head"):
        load_policy(repo.g, head=repo.head())
    result = repo.prepare(no_verify=True, policy_from="head")
    body = result.request_path.read_text()
    assert result.manifest["policy"]["source"] == "bootstrap"  # type: ignore[index]
    assert "**BOOTSTRAP:" in body
    assert "BOOTSTRAP (no config at the policy ref; read from HEAD)" in body.split("\n\n")[1]


def test_policy_from_head_is_labelled(repo: Repo) -> None:
    result = repo.prepare(no_verify=True, policy_from="head")
    assert result.policy.source == "head"
    assert "**POLICY FROM HEAD:" in result.request_path.read_text()


def test_a_branch_that_repoints_project_base_is_refused(repo: Repo) -> None:
    repo.git("branch", "mine")
    repo.write(".llmcrossreview.toml", config_text().replace('base = "main"', 'base = "mine"'))
    repo.commit("repoint")
    with pytest.raises(LLMCrossreviewError, match="config at that ref says 'main'"):
        repo.policy()


def test_project_base_is_part_of_the_trusted_digest() -> None:
    from llmcrossreview.config import parse_config
    from llmcrossreview.policy import executable_digest

    one = parse_config(config_text())
    two = parse_config(config_text().replace('base = "main"', 'base = "origin/main"'))
    assert executable_digest(one) != executable_digest(two)


def test_the_diff_base_is_separate_from_the_policy_ref(repo: Repo) -> None:
    """A stacked branch diffs against its parent while policy still comes from main."""
    parent = repo.head()
    repo.git("switch", "-q", "-c", "feat/abc-102")
    repo.write("src/bye.txt", "bye\n")
    head = repo.commit("child")
    result = repo.prepare("ABC-102", no_verify=True, diff_base="feat/abc-101")
    body = result.request_path.read_text()
    assert f"git diff {parent}...{head}" in body
    assert result.manifest["policy"]["commit"] == repo.rev("main")  # type: ignore[index]
    assert "src/bye.txt" in body and "diff --git a/src/app.txt" not in body


# -- CSV spec -----------------------------------------------------------------------------


def test_decision_ids_past_d99(repo: Repo) -> None:
    repo.write(
        "docs/backlog.csv",
        (repo.root / "docs/backlog.csv").read_text().replace("D7; D100", "D7; D99; D100; D101"),
    )
    repo.commit("cite more")
    spec = section(body_of(repo), "## Authoritative spec")
    for key in ("D7", "D99", "D100", "D101"):
        assert f"**{key}** (Locked)" in spec, key


def test_the_source_decision_regex_would_have_missed_d100() -> None:
    """Shows the regression test above can fail: the old two-digit pattern skips D100."""
    import re

    old = re.compile(r"\bD(\d{1,2})\b")
    assert [m.group(0) for m in old.finditer("D7; D100")] == ["D7"]


def test_cited_but_missing_decisions_are_listed(repo: Repo) -> None:
    repo.write(
        "docs/backlog.csv", (repo.root / "docs/backlog.csv").read_text().replace("D100", "D404")
    )
    repo.commit("cite a missing one")
    assert "Cited but not found in the decisions file: `D404`." in body_of(repo)


def test_branch_edits_to_acceptance_criteria_are_surfaced(repo: Repo) -> None:
    repo.write(
        "docs/backlog.csv",
        (repo.root / "docs/backlog.csv")
        .read_text()
        .replace("Prints hello exactly once.", "Prints something."),
    )
    repo.commit("weaken criteria")
    body = body_of(repo)
    changes = section(body, "## Policy and spec changes on this branch")
    assert "acceptance criteria differ from the policy ref" in changes
    spec = section(body, "## Authoritative spec")
    assert '> **Acceptance:** "Prints something."' in spec
    assert '> **Acceptance:** "Prints hello exactly once."' in spec
    assert spec.index("Prints something.") < spec.index("At the policy ref")


def test_branch_edits_to_a_cited_decision_are_surfaced(repo: Repo) -> None:
    repo.write(
        "docs/decisions.csv",
        (repo.root / "docs/decisions.csv").read_text().replace("Keep changes small.", "Any size."),
    )
    repo.commit("edit decision")
    body = body_of(repo)
    assert "decision D7 differ from the policy ref" in body
    spec = section(body, "## Authoritative spec")
    assert "Any size." in spec and "Keep changes small." in spec


def test_an_item_added_on_the_branch_is_noted(repo: Repo) -> None:
    csv_text = (repo.root / "docs/backlog.csv").read_text()
    repo.write(
        "docs/backlog.csv", csv_text + "ABC-103,Core,New,New item.,Works.,Not Started,None,\n"
    )
    repo.commit("new row")
    body = repo.prepare("ABC-103", no_verify=True).request_path.read_text()
    assert "does not exist at the policy ref" in body


def test_the_spec_section_matches_the_source_shape(repo: Repo) -> None:
    spec = section(body_of(repo), "## Authoritative spec")
    assert spec.startswith(
        "## Authoritative spec\n\nFrom `docs/backlog.csv` (the ABC-101 row):\n\n"
        "> **Add greeting.** Print a greeting, once.\n"
        '> **Acceptance:** "Prints hello exactly once."\n'
        "> Depends on None. Reference: D7; D100\n\n"
        "Decisions this item is bound by:\n\n"
        "**D7** (Locked) — Keep changes small.\n> Rationale: Small changes review well.\n"
    )


@pytest.mark.parametrize(
    ("csv_text", "message"),
    [
        ("ID,Task\nABC-101,x\n", "has no column"),
        ("ID,Epic,Task,Description,Acceptance Criteria,Status,Dependency,Reference\n"
         "ABC-101,a,b,c,d,e,f\n", "has 7 fields, expected 8"),
        ("ID,Epic,Task,Description,Acceptance Criteria,Status,Dependency,Reference\n"
         "ABC-101,a,b,c,d,e,f,g\nABC-101,a,b,c,d,e,f,g\n", "more than one row"),
    ],
)  # fmt: skip
def test_malformed_csv_is_refused(repo: Repo, csv_text: str, message: str) -> None:
    repo.write("docs/backlog.csv", csv_text)
    repo.commit("break csv")
    author_path = repo.author()
    with pytest.raises(LLMCrossreviewError, match=message):
        repo.prepare(no_verify=True, author_path=author_path)


def test_an_item_id_that_does_not_match_the_pattern_is_refused(repo: Repo) -> None:
    result = repo.cli("author", "init", "abc-101", "--round", "1")
    assert result.returncode == 2 and "does not match spec.id_pattern" in result.stderr
    result = repo.cli("author", "init", "../x", "--round", "1")
    assert result.returncode == 2 and "it names files" in result.stderr


DASHED_IDS_CONFIG = """\
requires = ">=0.1,<0.2"
contract = "bounded-rounds@1"
[project]
name = "other-shape"
base = "main"
[roles]
builder = "codex"
reviewer = "claude"
[spec]
provider = "csv"
path = "plan/items.csv"
decisions_path = "plan/decisions.csv"
id_pattern = '[A-Z]+-[0-9]{3}'
decision_pattern = '\\bD-\\d{3}\\b'
decision_fields = ["description", "acceptance", "references"]
[spec.columns]
id = "ID"
title = "Task"
description = "Description"
acceptance = "Acceptance Criteria"
status = "Status"
references = "Reference"
[spec.vocabularies]
status = ["Not Started", "In Review", "Done"]
[[gates]]
name = "py"
run = ["true"]
[[gates]]
name = "frontend-test"
run = ["true"]
cwd = "frontend"
when = { path_exists = "frontend/package.json" }
"""


def test_a_differently_shaped_csv_with_dashed_decision_ids(tmp_path: Path) -> None:
    root = tmp_path / "other"
    root.mkdir()
    repo = Repo(root)
    repo.git("init", "-q", "-b", "main")
    repo.write(".gitignore", ".llmcrossreview/\n")
    repo.write(".llmcrossreview.toml", DASHED_IDS_CONFIG)
    repo.write(
        "plan/items.csv",
        "ID,Epic,Task,Description,Dependency,Priority,Owner Role,Acceptance Criteria,"
        "Complexity,Status,Reference\n"
        'DATA-001,Data,Load records,"Load, per D-002.",None,High,builder,'
        "Loads all rows; see D-001.,M,In Review,Kickoff\n",
    )
    repo.write(
        "plan/decisions.csv",
        "Decision ID,Decision,Status,Rationale,Alternatives Considered,Backlog Item\n"
        "D-001,Static output.,Locked,Simple.,API,no-item\n"
        "D-002,Records are daily.,Locked,Matches the data.,Hourly,DATA-001\n",
    )
    repo.commit("base")
    repo.git("switch", "-q", "-c", "feat/data-001")
    repo.write("src/load.txt", "x\n")
    repo.commit("work")
    result = repo.prepare("DATA-001", no_verify=True)
    body = result.request_path.read_text()
    spec = section(body, "## Authoritative spec")
    assert "**D-002** (Locked) — Records are daily." in spec
    assert "**D-001** (Locked) — Static output." in spec
    assert "Depends on" not in spec  # no depends column mapped
    assert result.roles.builder.adapter == "codex"
    assert "static trace (not executed)" in section(body, "## Review-round contract")


# -- brief spec ---------------------------------------------------------------------------

BRIEF_CONFIG = (
    config_text().split("[spec]")[0]
    + """\
[spec]
provider = "brief"
dir = "docs/briefs"

[[gates]]
name = "check"
run = ["true"]
"""
)


def brief_repo(tmp_path: Path) -> Repo:
    repo = make_repo(tmp_path / "brief", config=BRIEF_CONFIG)
    repo.git("switch", "-q", "main")
    repo.write(
        "docs/briefs/tidy-ui.md",
        '+++\ntitle = "Tidy the UI"\nreviewer = "codex"\n+++\n# Tidy the UI\n\n'
        "Acceptance: buttons line up.\n",
    )
    repo.commit("brief")
    repo.git("switch", "-q", "feat/abc-101")
    repo.git("rebase", "-q", "main")
    return repo


def test_a_brief_with_a_free_form_id(tmp_path: Path) -> None:
    repo = brief_repo(tmp_path)
    result = repo.prepare("tidy-ui", no_verify=True)
    spec = section(result.request_path.read_text(), "## Authoritative spec")
    assert "From `docs/briefs/tidy-ui.md` at HEAD:" in spec
    assert "Acceptance: buttons line up." in spec
    assert "+++" not in spec
    assert result.roles.reviewer.source == "item (brief front matter)"


def test_a_brief_edited_on_the_branch_shows_both(tmp_path: Path) -> None:
    repo = brief_repo(tmp_path)
    path = repo.root / "docs/briefs/tidy-ui.md"
    path.write_text(path.read_text().replace("buttons line up", "it looks fine"))
    repo.commit("soften brief")
    body = repo.prepare("tidy-ui", no_verify=True).request_path.read_text()
    assert "the brief differ from the policy ref" in body
    spec = section(body, "## Authoritative spec")
    assert "it looks fine" in spec and "buttons line up" in spec


def test_a_brief_outside_the_repo_is_hashed_and_embedded(tmp_path: Path) -> None:
    import hashlib

    repo = brief_repo(tmp_path)
    outside = tmp_path / "private-brief.md"
    outside.write_text("Scope: test only.\nAcceptance: the outside text is embedded.\n")
    result = repo.prepare("loose-item", no_verify=True, brief_path=outside)
    spec = section(result.request_path.read_text(), "## Authoritative spec")
    digest = hashlib.sha256(outside.read_bytes()).hexdigest()
    assert f"not version-controlled), SHA-256 `{digest}`" in spec
    assert "the outside text is embedded" in spec
    assert result.manifest["spec"]["sha256"] == digest  # type: ignore[index]


def test_bad_brief_front_matter_is_refused(tmp_path: Path) -> None:
    repo = brief_repo(tmp_path)
    repo.write("docs/briefs/bad.md", '+++\nowner = "me"\n+++\nbody\n')
    repo.commit("bad brief")
    author_path = repo.author("bad")
    with pytest.raises(LLMCrossreviewError, match="unknown front matter key"):
        repo.prepare("bad", no_verify=True, author_path=author_path)


def test_git_discovery_needs_a_repository(tmp_path: Path) -> None:
    with pytest.raises(LLMCrossreviewError, match="not inside a git worktree"):
        Git.discover(tmp_path)
