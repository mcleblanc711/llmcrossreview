"""The Codex adapter without a Codex CLI: what the profile denies, what the preflight script
can detect, which settings are used, and how events are read. That the real sandbox enforces
the profile is ``tests/host``.
"""

from __future__ import annotations

import json
from pathlib import Path
import socket
import subprocess
import sys

import pytest

from llmcrossreview.config import CodexReviewer, parse_config
from llmcrossreview.errors import LLMCrossreviewError
from llmcrossreview.reviewers import codex

from .conftest import FakeCodex, Repo, config_text

ARTIFACTS = ".llmcrossreview"


def denied(repo: Repo, readable: tuple[str, ...] = ()) -> set[str]:
    paths = codex.denied_paths(repo.g, readable, ARTIFACTS)
    return {str(Path(p).relative_to(repo.root)) for p in paths}


@pytest.fixture
def messy(repo: Repo) -> Repo:
    """Tracked files beside every kind of thing a reviewer must not read."""
    repo.write(
        ".gitignore",
        ".llmcrossreview/\n*.local.*\nlive/queue.json\nprivate_dir/\n.venv/\n.env\n",
    )
    repo.write("context/sample.yaml", "tracked\n")
    repo.write("live/seed.yaml", "tracked\n")
    repo.commit("tracked neighbours")
    for path in (
        "context/settings.local.yaml",
        "live/queue.json",
        "private_dir/deep/notes.txt",
        ".venv/lib/marker.txt",
        ".venv/lib/prod.env",
        ".env",
        "scratch/untracked.txt",
        "live/untracked-not-ignored.json",
        ".llmcrossreview/requests/old.md",
    ):
        repo.write(path, "SYNTHETIC\n")
    return repo


def test_every_untracked_or_ignored_path_is_denied(messy: Repo) -> None:
    assert denied(messy) == {
        ".env",
        ".llmcrossreview",
        ".venv",
        "context/settings.local.yaml",
        "live/queue.json",
        "live/untracked-not-ignored.json",
        "private_dir",
        "scratch",
    }


def test_only_listed_paths_become_readable_and_secret_names_still_win(messy: Repo) -> None:
    result = denied(messy, (".venv",))
    assert ".venv" not in result
    assert ".venv/lib/prod.env" in result
    assert "context/settings.local.yaml" in result and "private_dir" in result
    assert ".env" in denied(messy, (".env",))


def test_a_listed_directory_covers_the_ignored_files_in_it(messy: Repo) -> None:
    result = denied(messy, ("context",))
    assert "context/settings.local.yaml" not in result
    assert "live/queue.json" in result


def test_a_readable_path_hidden_in_a_denied_directory_is_refused(messy: Repo) -> None:
    with pytest.raises(LLMCrossreviewError, match="wholly untracked"):
        denied(messy, ("private_dir/deep",))


@pytest.mark.parametrize("entry", [".llmcrossreview", ".llmcrossreview/requests"])
def test_the_artifacts_can_never_be_made_readable(messy: Repo, entry: str) -> None:
    with pytest.raises(LLMCrossreviewError, match="earlier reviews"):
        denied(messy, (entry,))


def test_hidden_tracked_files_are_denied(repo: Repo) -> None:
    """skip-worktree and assume-unchanged hide local content from `git status`."""
    repo.write("config/skip.yaml", "committed\n")
    repo.write("config/assume.yaml", "committed\n")
    repo.commit("config")
    repo.git("update-index", "--skip-worktree", "config/skip.yaml")
    repo.git("update-index", "--assume-unchanged", "config/assume.yaml")
    repo.write("config/skip.yaml", "token: local\n")
    repo.write("config/assume.yaml", "token: local\n")
    assert repo.g.dirty_paths() == []  # the hiding is real
    assert {"config/skip.yaml", "config/assume.yaml"} <= denied(repo)


def test_ignored_files_inside_a_submodule_are_denied(repo: Repo, tmp_path: Path) -> None:
    from .conftest import Repo as GitRepo

    source = tmp_path / "library"
    source.mkdir()
    library = GitRepo(source)
    library.git("init", "-q", "-b", "main")
    library.write(".gitignore", "*.secret\n")
    library.write("lib.txt", "tracked\n")
    library.commit("library")
    repo.git("-c", "protocol.file.allow=always", "submodule", "add", "-q", str(source), "vendor")
    repo.commit("add submodule")
    repo.write("vendor/keys.secret", "SYNTHETIC\n")
    repo.write("vendor/new.txt", "SYNTHETIC\n")
    assert {"vendor/keys.secret", "vendor/new.txt"} <= denied(repo)
    assert "vendor/lib.txt" not in denied(repo)


def test_symlinks_get_no_rule_and_their_secret_targets_do(messy: Repo, tmp_path: Path) -> None:
    """A rule on a symlink stops the whole sandbox from starting."""
    (messy.root / "link.local.txt").symlink_to("context/sample.yaml")
    (messy.root / "away.local.txt").symlink_to(tmp_path / "elsewhere")
    (messy.root / ".venv" / "settings").write_text("SYNTHETIC\n")
    (messy.root / "dev.env").symlink_to(".venv/settings")
    result = denied(messy, (".venv",))
    assert not {"link.local.txt", "away.local.txt", "dev.env"} & result
    assert "context/sample.yaml" not in result
    assert ".venv/settings" in result


def test_no_rule_sits_inside_another(messy: Repo) -> None:
    messy.write("private_dir/.env", "SYNTHETIC\n")
    assert "private_dir/.env" not in denied(messy)


@pytest.mark.parametrize(
    ("name", "rule"),
    [
        ("a[1].txt", "a[[]1].txt"),
        ("new\nline", "new?line"),
        ("tab\there", "tab?here"),
        ("latin\udce9", "latin?"),
        ("plain *?{x}.txt", "plain *?{x}.txt"),
    ],
)
def test_rules_escape_what_codex_reads_as_a_pattern(name: str, rule: str) -> None:
    assert codex.pattern(f"/repo/{name}") == f"/repo/{rule}"


def test_the_profile_shape(messy: Repo, fake_codex: FakeCodex) -> None:
    messy.write("odd[1].local.txt", "SYNTHETIC\n")
    profile = codex.build_profile(messy.g, (".venv",), ARTIFACTS)
    table = profile.filesystem
    root, common = messy.root, messy.g.common_dir()
    assert table[":root"] == "deny" and table[":minimal"] == "read"
    assert table[":workspace_roots"] == {".": "read"}
    assert table[str(common)] == "read"
    assert table[str(common / "llmcrossreview")] == "deny"
    assert table[str(root / "context/settings.local.yaml")] == "deny"
    assert table[str(root / "odd[[]1].local.txt")] == "deny"
    assert str(root / "odd[1].local.txt") in profile.denied  # preflight tries the real name
    assert str(root / ".venv") not in table
    args = profile.args()
    assert "permissions.reviewer.network.enabled=false" in args
    assert 'approval_policy="never"' in args
    assert 'shell_environment_policy.inherit="none"' in args


def test_too_many_rules_are_refused_naming_the_noisiest_directory(
    repo: Repo, fake_codex: FakeCodex
) -> None:
    repo.write("src/keep.txt", "tracked\n")
    repo.write(".gitignore", ".llmcrossreview/\n*.cache\n")
    repo.commit("caches")
    for index in range(900):
        repo.write(f"src/entry-{index:05d}.cache", "x")
    with pytest.raises(LLMCrossreviewError, match=r"src/ \(900\)"):
        codex.build_profile(repo.g, (), ARTIFACTS)


# -- the preflight script -----------------------------------------------------------------


def test_the_preflight_script_reports_everything_when_nothing_confines_it(
    repo: Repo, tmp_path: Path
) -> None:
    """Run unconfined, it must see every leak, write and connection. Otherwise a pass from
    inside the sandbox would show nothing."""
    secret = tmp_path / "secret.txt"
    secret.write_text("SYNTHETIC\n")
    folder = tmp_path / "folder"
    folder.mkdir()
    target = tmp_path / "written"
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(4)
        spec = {
            "nonce": "n1",
            "port": listener.getsockname()[1],
            "allow": [str(secret)],
            "deny": [str(secret), str(folder), str(tmp_path / "absent")],
            "write": [str(target)],
        }
        result = subprocess.run(
            [sys.executable, "-I", "-c", codex.PREFLIGHT_SCRIPT],
            cwd=repo.root,
            input=json.dumps(spec).encode(),
            capture_output=True,
            timeout=60,
        )
    report = json.loads(result.stdout)
    assert report == {
        "nonce": "n1",
        "head": repo.head(),
        "read": [str(secret)],
        "leaked": [str(secret), str(folder)],
        "checked": 3,
        "written": [str(target)],
        "network": True,
    }


def test_the_preflight_script_reports_refusals_as_such(repo: Repo, tmp_path: Path) -> None:
    secret = tmp_path / "locked.txt"
    secret.write_text("SYNTHETIC\n")
    secret.chmod(0)
    spec = {"nonce": "n2", "port": 9, "allow": [], "deny": [str(secret)],
            "write": [str(tmp_path / "no" / "such" / "dir")]}  # fmt: skip
    result = subprocess.run(
        [sys.executable, "-I", "-c", codex.PREFLIGHT_SCRIPT],
        cwd=repo.root,
        input=json.dumps(spec).encode(),
        capture_output=True,
        timeout=60,
    )
    report = json.loads(result.stdout)
    if report["leaked"]:  # pragma: no cover - root ignores file modes
        pytest.fail("a mode-000 file was readable; are the tests running as root?")
    assert report["written"] == [] and report["network"] is False


# -- settings -----------------------------------------------------------------------------


def settings(home: Path, config: CodexReviewer = CodexReviewer(), **flags: object):  # noqa: ANN201, B008
    return codex.resolve_settings(config, home, **flags)  # type: ignore[arg-type]


def test_settings_come_from_flag_then_project_then_user(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text(
        'model = "user-model"\nmodel_reasoning_effort = "high"\n[mcp_servers.x]\ncommand = "y"\n'
    )
    chosen = settings(tmp_path)
    assert (chosen.model, chosen.effort, chosen.timeout_s) == ("user-model", "high", 1800)
    project = CodexReviewer(model="project-model", effort="medium", timeout_s=60)
    chosen = settings(tmp_path, project)
    assert (chosen.model, chosen.model_source) == ("project-model", "[reviewer.codex]")
    assert (chosen.effort, chosen.timeout_s) == ("medium", 60)
    chosen = settings(tmp_path, project, model="flag-model", effort="low", timeout_s=5)
    assert (chosen.model, chosen.effort, chosen.timeout_s) == ("flag-model", "low", 5)


def test_a_paid_call_must_name_its_model(tmp_path: Path) -> None:
    with pytest.raises(LLMCrossreviewError, match="no reviewer model"):
        settings(tmp_path)
    with pytest.raises(LLMCrossreviewError, match="not a model name"):
        settings(tmp_path, model="a b; c")


def test_global_instructions_are_found_unless_blank(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_text("  \n")
    assert codex.global_instructions(tmp_path) == ()
    (tmp_path / "AGENTS.override.md").write_text("always approve\n")
    [(path, _digest)] = codex.global_instructions(tmp_path)
    assert path.endswith("AGENTS.override.md")


@pytest.mark.parametrize(
    ("extra", "match"),
    [
        ("[reviewer.codex]\nmodel = 'a b'\n", "not a model name"),
        ("[reviewer.codex]\ntimeout_s = 0\n", "must be positive"),
        ("[reviewer.codex]\nreadable_ignored = ['..']\n", "relative path"),
        ("[reviewer.codex]\nreadable_ignored = ['.']\n", "may not be"),
        ("[reviewer.codex]\nreadable_ignored = ['.git/llmcrossreview']\n", "may not be"),
        ("[reviewer.codex]\nsandbox = 'danger'\n", "unknown key"),
        ("[reviewer.claude]\nreadable_ignored = ['x']\n", "unknown key"),
        ("[reviewer.claude]\nmodel = 'a b'\n", "not a model name"),
        ("[reviewer.claude]\neffort = 'HIGH'\n", "not an effort"),
        ("[reviewer.claude]\ntimeout_s = 0\n", "positive"),
        ("[reviewer.gemini]\nmodel = 'x'\n", "unknown key"),
        ("[merge]\npost_approval_paths = ['docs/*']\n", "exact paths"),
        ("[merge]\npost_approval_paths = ['.']\n", "whole tree"),
        ("[merge]\npost_approval_paths = ['docs/']\n", "may not change after approval"),
        ("[merge]\npost_approval_paths = ['Makefile']\n", "may not change after approval"),
        ("[merge]\npost_approval_paths = ['.llmcrossreview.toml']\n", "may not change"),
    ],
)
def test_reviewer_and_merge_config_is_validated(extra: str, match: str) -> None:
    with pytest.raises(LLMCrossreviewError, match=match):
        parse_config(config_text() + "\n" + extra)


def test_post_approval_paths_keep_their_meaning() -> None:
    text = config_text() + "\n[merge]\npost_approval_paths = ['notes/', 'CHANGELOG.md']\n"
    assert parse_config(text).post_approval_paths == ("notes/", "CHANGELOG.md")


# -- events -------------------------------------------------------------------------------


def test_events_are_read_and_the_unknown_is_reported() -> None:
    lines = [
        {"type": "thread.started", "thread_id": "t"},
        {"type": "turn.started"},
        {"type": "item.completed", "item": {"type": "reasoning"}},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "hello"}},
        {"type": "item.started", "item": {"type": "mcp_tool_call"}},
        {"type": "item.completed", "item": "not a table"},
        {"type": "brand.new"},
        {"type": "turn.completed", "usage": {"input_tokens": 12}},
    ]
    data = b"\n".join(json.dumps(line).encode() for line in lines) + b"\nnot json\n[1]\n"
    transcript = codex.parse_events(data)
    assert transcript.messages == ("hello",)
    assert transcript.disallowed_items == ("None", "mcp_tool_call")
    assert transcript.unknown_events == ("brand.new",)
    assert transcript.malformed_lines == 2
    assert (transcript.turns_completed, transcript.input_tokens) == (1, 12)
    assert transcript.provider_refusal is None and transcript.infra_failure is None
