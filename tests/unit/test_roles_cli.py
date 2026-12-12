"""`roles`: show who builds and who reviews, with which model; `roles set` changes them."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from llmcrossreview import config_edit
from llmcrossreview.config import parse_config
from llmcrossreview.errors import LLMCrossreviewError

from .conftest import FakeClaude, Repo, config_text, make_repo

ITEM = "ABC-101"


def test_roles_shows_the_reviewer_and_where_its_model_comes_from(
    repo: Repo, fake_claude: FakeClaude
) -> None:
    shown = repo.cli("roles")
    assert shown.returncode == 0, shown.stderr
    assert "builder:  claude  (from config [roles])" in shown.stdout
    assert "reviewer: codex  (from config [roles])" in shown.stdout
    assert "model:    test-model  (from" in shown.stdout  # the user's Codex config
    assert "roles set" in shown.stdout


def test_roles_shows_your_claude_default_and_checks_it(
    tmp_path: Path, fake_claude: FakeClaude
) -> None:
    repo = make_repo(tmp_path / "r", config_text(roles='builder = "codex"\nreviewer = "claude"\n'))
    shown = repo.cli("roles", "show", "--check")
    assert shown.returncode == 0, shown.stderr
    assert "model:    opus  (from" in shown.stdout and "/model default" in shown.stdout
    assert "effort:   high" in shown.stdout
    assert "ready:    model 'opus' resolves to claude-opus-5-5" in shown.stdout
    assert "escapes refused" in shown.stdout


def test_roles_says_when_no_model_is_set(tmp_path: Path, fake_claude: FakeClaude) -> None:
    repo = make_repo(tmp_path / "r", config_text(roles='builder = "codex"\nreviewer = "claude"\n'))
    (Path(os.environ["HOME"]) / ".claude" / "settings.json").write_text("{}")
    shown = repo.cli("roles")
    assert "model:    NOT SET: no reviewer model is set" in shown.stdout


def test_roles_for_an_item_shows_a_lock_that_disagrees(repo: Repo) -> None:
    repo.seed_accepted(repo.head())  # cycle 1 locked to claude builds, codex reviews
    repo.set_base_config(config_text(roles='builder = "codex"\nreviewer = "claude"\n'))
    shown = repo.cli("roles", "show", ITEM)
    assert shown.returncode == 0, shown.stderr
    assert "reviewer: claude  (from config [roles])" in shown.stdout
    assert "LOCKED: ABC-101 is in a cycle locked to builder claude, reviewer codex" in shown.stdout
    assert "review reassign ABC-101 --builder codex --reviewer claude" in shown.stdout


def test_roles_set_edits_only_what_it_says(repo: Repo) -> None:
    path = repo.root / ".llmcrossreview.toml"
    before = path.read_text()
    done = repo.cli("roles", "set", "--builder", "codex", "--reviewer", "claude", "--model", "opus")
    assert done.returncode == 0, done.stderr
    assert "[roles] reviewer: codex -> claude" in done.stdout
    assert "[reviewer.claude] model: unset -> opus" in done.stdout
    assert "Commit it" in done.stdout
    after = parse_config(path.read_text())
    assert (after.builder, after.reviewer, after.claude.model) == ("codex", "claude", "opus")
    changed = set(path.read_text().splitlines()) ^ set(before.splitlines())
    assert changed == {
        'builder = "claude"', 'reviewer = "codex"', 'builder = "codex"', 'reviewer = "claude"',
        "[reviewer.claude]", 'model = "opus"',
    }  # fmt: skip

    again = repo.cli("roles", "set", "--reviewer", "claude", "--model", "opus")
    assert "nothing changed" in again.stdout


def test_roles_set_refuses_what_the_policy_or_the_file_would_not_take(repo: Repo) -> None:
    same = repo.cli("roles", "set", "--reviewer", "claude")
    assert same.returncode == 2 and "refuses" in same.stderr
    bad = repo.cli("roles", "set", "--model", "a b")
    assert bad.returncode == 2 and "not a model name" in bad.stderr
    nothing = repo.cli("roles", "set")
    assert nothing.returncode == 2 and "nothing to change" in nothing.stderr


# -- the editor ---------------------------------------------------------------------------


def test_set_values_replaces_adds_and_appends() -> None:
    text = '# top\n[roles]\nbuilder = "claude"  # me\n\n[review]\nx = 1\n'
    edited = config_edit.set_values(text, "roles", {"builder": "codex", "reviewer": "claude"})
    assert edited == '# top\n[roles]\nbuilder = "codex"\nreviewer = "claude"\n\n[review]\nx = 1\n'
    appended = config_edit.set_values(edited, "reviewer.claude", {"model": "opus"})
    assert appended.endswith('x = 1\n\n[reviewer.claude]\nmodel = "opus"\n')
    spaced = config_edit.set_values('[ reviewer . claude ]\nmodel = "x"\n', "reviewer.claude",
                                    {"model": "y"})  # fmt: skip
    assert spaced == '[ reviewer . claude ]\nmodel = "y"\n'


def test_a_file_it_cannot_edit_safely_is_refused() -> None:
    text = config_text() + '\n[reviewer]\nclaude = { model = "x" }\n'
    with pytest.raises(LLMCrossreviewError, match="by hand"):
        config_edit.apply(text, config_edit.RoleChange(model="opus", reviewer="claude",
                                                       builder="codex"))  # fmt: skip


def test_the_edited_config_is_reparsed_before_anything_is_written(repo: Repo) -> None:
    path = repo.root / ".llmcrossreview.toml"
    path.write_text(path.read_text() + "\n[reviewer.codex]\nreadable_ignored = ['build']\n")
    before = path.read_text()
    done = repo.cli("roles", "set", "--model", "gpt-6.2-sol")
    assert done.returncode == 0, done.stderr
    config = parse_config(path.read_text())
    assert config.codex.model == "gpt-6.2-sol" and config.codex.readable_ignored == ("build",)
    assert path.read_text().startswith(before)


def test_an_edit_that_parses_but_says_something_else_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The last check compares the whole result: a wrong edit that still parses is refused."""
    real = config_edit.set_values
    monkeypatch.setattr(
        config_edit,
        "set_values",
        lambda text, _table, values: real(text, "reviewer.claude", values),
    )
    with pytest.raises(LLMCrossreviewError, match="could not be edited safely"):
        config_edit.apply(config_text(), config_edit.RoleChange(model="opus"))
