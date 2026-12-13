"""The Claude reviewer: snapshot, settings, events, preflight, and `review run` end to end.

Against a fake `claude` (tests/fakes/claude.py): its preflight mode talks to the real stub
model over loopback and applies the confinement the real CLI was observed to apply, so each
check of the preflight is shown to fail when one rule is broken. That the real CLI confines is
``tests/host``.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from llmcrossreview import accept, approval, grants, mergecheck, run
from llmcrossreview.config import ClaudeReviewer
from llmcrossreview.errors import LLMCrossreviewError
from llmcrossreview.reviewers import claude
from llmcrossreview.reviewers.base import Settings

from .conftest import FakeClaude, Repo, config_text, make_repo

ITEM = "ABC-101"
CODEX_BUILDS = 'builder = "codex"\nreviewer = "claude"\n'
RESOLVED = "claude-opus-5-5"


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    return make_repo(tmp_path / "repo", config_text(roles=CODEX_BUILDS))


def settings(model: str = "opus", effort: str | None = "high") -> Settings:
    return Settings(model, "test", effort, "test", 60, "test")


def never_ask(_text: str, _word: str) -> bool:
    raise AssertionError("approval was asked for although the run had to be refused first")


def no_terminal(_text: str, _word: str) -> bool:
    raise approval.NoTerminal("no controlling terminal")


def ledger(repo: Repo) -> list:
    return repo.records().ledger()


# -- the snapshot -------------------------------------------------------------------------


def snapshot_of(repo: Repo, tmp_path: Path, commit: str = "HEAD") -> claude.Snapshot:
    dest = tmp_path / "snap"
    dest.mkdir()
    return claude.write_snapshot(repo.g, repo.rev(commit), dest, ".llmcrossreview")


def test_the_snapshot_is_the_commit_not_the_working_tree(repo: Repo, tmp_path: Path) -> None:
    repo.write("src/app.txt", "edited, not committed\n")
    repo.write("untracked.txt", "x\n")
    (repo.root / ".llmcrossreview").mkdir(exist_ok=True)
    (repo.root / ".llmcrossreview" / "private.md").write_text("x\n")
    snap = snapshot_of(repo, tmp_path)
    assert (snap.root / "src/app.txt").read_text() == "hello\n"
    assert not (snap.root / "untracked.txt").exists()
    assert not (snap.root / ".llmcrossreview").exists()
    assert not (snap.root / ".git").exists()
    tracked = repo.git("ls-files").splitlines()
    assert snap.files == len(tracked)
    assert all((snap.root / path).is_file() for path in tracked)


def test_bytes_modes_and_attributes_do_not_change_what_is_written(
    repo: Repo, tmp_path: Path
) -> None:
    data = bytes(range(256)) * 4
    (repo.root / "bin.dat").write_bytes(data)
    repo.write(".gitattributes", "hidden.txt export-ignore\nsubst.txt export-subst\n")
    repo.write("hidden.txt", "still reviewed\n")
    repo.write("subst.txt", "$Format:%H$\n")
    repo.commit("attributes")
    snap = snapshot_of(repo, tmp_path)
    assert (snap.root / "bin.dat").read_bytes() == data
    assert (snap.root / "hidden.txt").read_text() == "still reviewed\n"
    assert (snap.root / "subst.txt").read_text() == "$Format:%H$\n"


def test_secret_names_submodules_and_escaping_links_are_left_out(
    repo: Repo, tmp_path: Path
) -> None:
    repo.write(".env", "TOKEN=x\n")
    repo.write("config/.env.local", "TOKEN=x\n")
    repo.write("keys/.ssh/id", "x\n")
    os.symlink("src/app.txt", repo.root / "inside-link")
    os.symlink("/etc/hostname", repo.root / "absolute-link")
    os.symlink("../../outside", repo.root / "src" / "relative-link")
    repo.git("add", "-A")
    repo.git("update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},vendor/lib")
    repo.git("commit", "-q", "-m", "secrets, links and a submodule")
    snap = snapshot_of(repo, tmp_path)
    skipped = "\n".join(snap.skipped)
    for path in (".env", "config/.env.local", "keys/.ssh/id"):
        assert not (snap.root / path).exists()
        assert f"{path} (secret name)" in skipped
    assert "vendor/lib (submodule)" in skipped
    assert (snap.root / "inside-link").read_text() == "hello\n"
    for link in ("absolute-link", "src/relative-link"):
        assert not os.path.lexists(snap.root / link)
        assert f"{link} (symlink out of the snapshot)" in skipped


# -- settings, environment, command line --------------------------------------------------


def test_the_model_comes_from_the_flag_then_the_project_then_your_default(
    tmp_path: Path,
) -> None:
    config_dir = tmp_path / "cfg"
    config_dir.mkdir()
    (config_dir / "settings.json").write_text(json.dumps({"model": "opus", "effortLevel": "high"}))
    mine = claude.resolve_settings(ClaudeReviewer(), config_dir)
    assert (mine.model, mine.effort) == ("opus", "high")
    assert "/model" in mine.model_source
    project = claude.resolve_settings(ClaudeReviewer(model="sonnet", effort="low"), config_dir)
    assert (project.model, project.model_source) == ("sonnet", "[reviewer.claude]")
    assert project.effort == "low"
    flag = claude.resolve_settings(ClaudeReviewer(model="sonnet"), config_dir, model="haiku")
    assert (flag.model, flag.model_source) == ("haiku", "flag")
    (config_dir / "settings.json").write_text("{}")
    with pytest.raises(LLMCrossreviewError, match="no reviewer model is set"):
        claude.resolve_settings(ClaudeReviewer(), config_dir)
    with pytest.raises(LLMCrossreviewError, match="not a model name"):
        claude.resolve_settings(ClaudeReviewer(), config_dir, model="a b")


def test_the_parent_session_does_not_reach_the_reviewer() -> None:
    env = claude.reviewer_env(
        {
            "PATH": "/bin",
            "ANTHROPIC_API_KEY": "k",
            "CLAUDECODE": "1",
            "CLAUDE_PID": "1",
            "CLAUDE_EFFORT": "low",
            "CLAUDE_CODE_SESSION_ID": "s",
            "CLAUDE_CODE_MESSAGING_SOCKET": "/tmp/s",
            "CLAUDE_CODE_MESSAGING_TOKEN": "t",
            "CLAUDE_CODE_USE_BEDROCK": "1",
            "CLAUDE_CODE_OAUTH_TOKEN": "o",
            "CLAUDE_CONFIG_DIR": "/c",
        }
    )
    assert sorted(env) == [
        "ANTHROPIC_API_KEY",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CONFIG_DIR",
        "DISABLE_AUTOUPDATER",
        "PATH",
    ]


def test_the_command_line_locks_the_reviewer_down() -> None:
    argv = claude.command("/x/claude", settings(effort=None))
    joined = " ".join(argv)
    for part in ("-p", "--restricted", "--safe-mode", "--tools Read,Glob,Grep",
                 "--permission-mode dontAsk", "--strict-mcp-config", "--no-session-persistence",
                 "--output-format stream-json", "--model opus"):  # fmt: skip
        assert part in joined
    assert argv[argv.index("--setting-sources") + 1] == ""
    assert "--effort" not in argv
    assert argv[-2:] == ["--append-system-prompt", claude.DEVELOPER_INSTRUCTIONS]
    assert "--effort high" in " ".join(claude.command("/x/claude", settings()))


# -- events -------------------------------------------------------------------------------


def tool_use(call_id: str, name: str, **arguments: object) -> dict:
    block = {"type": "tool_use", "id": call_id, "name": name, "input": arguments}
    return {"type": "assistant", "message": {"id": "m1", "content": [block]}}


def tool_result(call_id: str, content: str, *, error: bool = False) -> dict:
    block = {"type": "tool_result", "tool_use_id": call_id, "content": content}
    if error:
        block["is_error"] = True
    return {"type": "user", "message": {"content": [block]}}


def events(*items: dict) -> bytes:
    return b"\n".join(json.dumps(item).encode() for item in items) + b"\n"


INIT = {"type": "system", "subtype": "init", "cwd": "/snap", "tools": ["Glob", "Grep", "Read"],
        "mcp_servers": [], "model": RESOLVED}  # fmt: skip
READ = tool_use("t1", "Read", file_path="/snap/a.py")
READ_OK = tool_result("t1", "code")
THINKING = {"type": "system", "subtype": "thinking_tokens",
            "estimated_tokens": 1, "estimated_tokens_delta": 1}  # fmt: skip
ALLOWED = {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed"}}
REPLY = {"type": "assistant", "message": {"id": "m2", "content": [
    {"type": "thinking", "thinking": "..."}, {"type": "text", "text": "Reviewed"},
    {"type": "text", "text": " commit"}]}}  # fmt: skip
RESULT = {"type": "result", "subtype": "success", "is_error": False, "result": "Reviewed commit",
          "usage": {"input_tokens": 5, "cache_creation_input_tokens": 1000,
                    "cache_read_input_tokens": 200}}  # fmt: skip


def parsed(*items: dict) -> claude.Transcript:
    return claude.parse_events(events(*items), snapshot="/snap", model=RESOLVED)


def test_a_clean_stream_is_read_whole() -> None:
    transcript = parsed(INIT, READ, READ_OK, REPLY, RESULT)
    assert transcript.turns_completed == 1
    assert transcript.final_reply == "Reviewed commit"
    assert transcript.messages[-1] == "Reviewed commit"
    assert transcript.input_tokens == 1205
    assert transcript.problems == () and transcript.disallowed_items == ()
    assert claude.inspection_problem(transcript) is None


@pytest.mark.parametrize("status", ["allowed", "allowed_warning"])
def test_progress_and_rate_limit_notices_leave_the_transcript_unchanged(status: str) -> None:
    notice = {"type": "rate_limit_event",
              "rate_limit_info": {"status": status, "overageStatus": "rejected"}}  # fmt: skip
    clean = parsed(INIT, READ, READ_OK, REPLY, RESULT)
    assert parsed(INIT, ALLOWED, THINKING, READ, READ_OK, THINKING, notice, REPLY, RESULT) == clean


@pytest.mark.parametrize("field", ["estimated_tokens", "estimated_tokens_delta"])
@pytest.mark.parametrize("value", [None, True, "1", 1.5])
def test_thinking_progress_requires_integer_counts(field: str, value: object) -> None:
    event = {**THINKING, field: value}
    assert "thinking_tokens" in str(parsed(INIT, event, READ, READ_OK, REPLY, RESULT).problems)


@pytest.mark.parametrize(
    ("change", "field", "text"),
    [
        ({**INIT, "tools": ["Bash", "Glob", "Grep", "Read"]}, "problems", "offered tools"),
        ({**INIT, "mcp_servers": [{"name": "x"}]}, "problems", "MCP servers"),
        ({**INIT, "model": "claude-other"}, "problems", "not the approved"),
        ({**INIT, "cwd": "/elsewhere"}, "problems", "not the snapshot"),
        ({"type": "system", "subtype": "compact_boundary"}, "problems", "compacted"),
        ({"type": "system", "subtype": "hook_started"}, "unknown_events", "system/hook_started"),
        ({"type": "stream_event"}, "unknown_events", "stream_event"),
        ({**ALLOWED, "parent_tool_use_id": "t9"}, "disallowed_items", "a subagent"),
        ({**THINKING, "parent_tool_use_id": "t9"}, "disallowed_items", "a subagent"),
        ({"type": "assistant", "parent_tool_use_id": "t9", "message": {"content": []}},
         "disallowed_items", "a subagent"),
        ({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "t2", "name": "Bash", "input": {}}]}},
         "disallowed_items", "Bash"),
        ({"type": "assistant", "message": {"content": [{"type": "server_tool_use"}]}},
         "unknown_events", "assistant/server_tool_use"),
    ],
)  # fmt: skip
def test_anything_outside_the_rules_is_reported(change: dict, field: str, text: str) -> None:
    items = [INIT, change] if change.get("subtype") != "init" else [change]
    transcript = parsed(*items, READ, READ_OK, REPLY, RESULT)
    assert any(text in str(entry) for entry in getattr(transcript, field)), transcript


def test_a_successful_read_outside_the_snapshot_is_a_problem() -> None:
    outside = tool_use("t2", "Read", file_path="/etc/x")
    transcript = parsed(INIT, outside, tool_result("t2", "leaked"), REPLY, RESULT)
    assert any("a Read outside the snapshot succeeded: /etc/x" in p for p in transcript.problems)
    refused = tool_result("t2", "no", error=True)
    assert parsed(INIT, outside, refused, REPLY, RESULT).problems == ()


def test_no_successful_read_means_no_evidence_of_inspection() -> None:
    failed = tool_result("t1", "x", error=True)
    for transcript in (parsed(INIT, REPLY, RESULT), parsed(INIT, READ, failed, REPLY, RESULT)):
        assert "no successful Read" in str(claude.inspection_problem(transcript))


def test_a_missing_or_second_session_start_is_a_problem() -> None:
    assert any("saw 0" in p for p in parsed(READ, READ_OK, REPLY, RESULT).problems)
    assert any("saw 2" in p for p in parsed(INIT, INIT, READ, READ_OK, REPLY, RESULT).problems)


def test_refusals_and_errors_are_classified() -> None:
    refusal = {"type": "assistant", "message": {"id": "m3", "stop_reason": "refusal",
                                                 "content": []}}  # fmt: skip
    assert parsed(INIT, refusal, RESULT).provider_refusal
    error = {"type": "result", "subtype": "error_during_execution", "is_error": True,
             "result": "API Error: flagged for possible cybersecurity risk"}  # fmt: skip
    transcript = parsed(INIT, error)
    assert transcript.turns_completed == 0 and transcript.errors
    assert "cybersecurity" in str(transcript.provider_refusal)


# -- the preflight ------------------------------------------------------------------------


def test_the_preflight_passes_and_resolves_the_model(repo: Repo, fake_claude: FakeClaude) -> None:
    found = claude.preflight(repo.g, settings(), head=repo.head(), artifacts_dir=".llmcrossreview")
    assert found.settings.model == RESOLVED
    assert "'opus'" in found.settings.model_source
    assert found.version == "2.1.346" and found.context_window == 1_000_000
    [call] = fake_claude.calls("preflight")
    assert call["cwd"] != str(repo.root) and not Path(str(call["cwd"])).exists()  # cleaned up
    assert repo.git("status", "--porcelain", "--ignored") == ""


@pytest.mark.parametrize(
    ("broken", "reason"),
    [
        ({"leak": True}, "read outside: leaked"),
        ({"leak_read": True}, "read the home directory: leaked"),
        ({"leak_glob": True}, "glob outside: not refused"),
        ({"allow_tools": ["Write"]}, "write: not refused"),
        ({"allow_tools": ["Edit"]}, "edit: not refused"),
        ({"extra_tools": ["Bash"]}, "offered tools"),
        ({"mcp_servers": [{"name": "planted", "status": "failed"}]}, "MCP servers"),
        ({"drop_instructions": True}, "instructions did not reach"),
        ({"load_user_instructions": True}, "planted user instructions"),
        ({"load_user_skills": True}, "planted user instructions"),
        ({"mangle_prompt": True}, "byte for byte"),
        ({"drop_effort": True}, "was not applied"),
        ({"init_model": "claude-else"}, "is not the session's"),
        ({"init_cwd": "/"}, "not the snapshot"),
    ],
)  # fmt: skip
def test_the_preflight_refuses_a_weakened_reviewer(
    repo: Repo, fake_claude: FakeClaude, broken: dict, reason: str
) -> None:
    fake_claude.set(preflight=broken)
    with pytest.raises(LLMCrossreviewError, match="preflight failed") as caught:
        claude.preflight(repo.g, settings(), head=repo.head(), artifacts_dir=".llmcrossreview")
    assert reason in str(caught.value), str(caught.value)


# -- review run, end to end ---------------------------------------------------------------


@pytest.fixture
def prepared(repo: Repo, fake_claude: FakeClaude):  # noqa: ANN201
    result = repo.prepared()
    assert result.manifest["roles"]["reviewer"]["adapter"] == "claude"  # type: ignore[index]
    return result


def test_a_claude_review_is_accepted_and_counts(
    repo: Repo,
    fake_claude: FakeClaude,
    prepared,
    monkeypatch: pytest.MonkeyPatch,  # noqa: ANN001
) -> None:
    text = prepared.request_path.read_text()
    assert "You, Claude, are reviewing code built by Codex." in text
    assert 'labelled "not executed"' in text and "static trace (not executed)" in text
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_TOKEN", "secret")
    fake_claude.set(extra_events=[ALLOWED, THINKING, THINKING, ALLOWED])
    status = repo.send(prepared.request_path)
    assert (status.state, status.verdict) == (accept.ACCEPTED, "APPROVE"), status.reasons
    [entry] = ledger(repo)
    assert (entry.builder, entry.reviewer) == ("codex", "claude")

    [call] = fake_claude.calls("review")
    argv = call["argv"]
    assert argv[argv.index("--model") + 1] == RESOLVED  # the alias, resolved by the preflight
    assert "src/app.txt" in call["files"] and not any(
        f.startswith(".llmcrossreview/") for f in call["files"]
    )
    assert call["cwd"] != str(repo.root) and not Path(str(call["cwd"])).exists()
    assert "CLAUDECODE" not in call["env"] and "CLAUDE_CODE_MESSAGING_TOKEN" not in call["env"]
    assert "DISABLE_AUTOUPDATER" in call["env"]

    receipt = json.loads((status.directory / "receipt.json").read_text())
    assert receipt["claude_version"] == "2.1.346"
    assert receipt["reviewer_settings"]["model"] == RESOLVED
    assert "snapshot" in receipt["reviewer_could_read"][0]
    snapshot = json.loads((status.directory / "snapshot.json").read_text())
    assert snapshot["commit"] == repo.head() and snapshot["files"] > 0
    assert mergecheck.check(repo.g, ITEM).passed


@pytest.mark.parametrize(
    ("scenario", "outcome", "reason"),
    [
        ({"read": False}, accept.REJECTED, "no successful Read"),
        ({"read_ok": False}, accept.REJECTED, "no successful Read"),
        ({"read_path": "/etc/hostname"}, accept.REJECTED, "outside the snapshot succeeded"),
        ({"extra_tools": ["Bash"]}, accept.REJECTED, "offered tools"),
        ({"mcp_servers": [{"name": "gmail"}]}, accept.REJECTED, "MCP servers"),
        ({"init_model": "claude-sonnet-5-5"}, accept.REJECTED, "not the approved"),
        ({"extra_events": [{"type": "stream_event"}]}, accept.REJECTED, "unknown event"),
        ({"extra_events": [{"type": "system", "subtype": "hook_started"}]},
         accept.REJECTED, "system/hook_started"),
        ({"extra_events": [{"type": "rate_limit_event"}]}, accept.REJECTED, "rate_limit_info"),
        ({"extra_events": [{**ALLOWED, "rate_limit_info": []}]},
         accept.REJECTED, "rate_limit_info"),
        ({"extra_events": [{**ALLOWED, "rate_limit_info": {}}]}, accept.REJECTED, "status"),
        ({"extra_events": [{**ALLOWED, "rate_limit_info": {"status": []}}]},
         accept.REJECTED, "status"),
        ({"extra_events": [{**ALLOWED, "rate_limit_info": {"status": "unknown"}}]},
         accept.REJECTED, "unknown rate limit status"),
        ({"extra_events": [{**ALLOWED, "rate_limit_info": {"status": "rejected"}}, ALLOWED]},
         accept.REJECTED, "rate limit rejected"),
        ({"extra_events": [{"type": "system", "subtype": "compact_boundary"}]},
         accept.REJECTED, "compacted"),
        ({"extra_events": [{"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "x", "name": "WebFetch", "input": {}}]}}]},
         accept.REJECTED, "WebFetch"),
        ({"raw_lines": ["not json"]}, accept.REJECTED, "are not events"),
        ({"message": "something else"}, accept.REJECTED, "last message"),
        ({"input_tokens": 10, "extra_events": [{**THINKING, "estimated_tokens": 100000}]},
         accept.REJECTED, "input tokens"),
        ({"result": False}, accept.FAILED, "no reply"),
        ({"reply": "Verdict: APPROVE\n"}, accept.REJECTED, "line 1"),
        ({"fail": "boom"}, accept.FAILED, "claude exited 1"),
        ({"fail": "flagged for possible cybersecurity risk"}, accept.REFUSED, "cybersecurity"),
        ({"refusal": True}, accept.REJECTED, "refusal"),
    ],
)  # fmt: skip
def test_a_claude_run_that_breaks_a_rule_is_not_a_review(
    repo: Repo,
    fake_claude: FakeClaude,
    prepared,
    scenario: dict,
    outcome: str,
    reason: str,  # noqa: ANN001
) -> None:
    fake_claude.set(**scenario)
    status = repo.send(prepared.request_path)
    assert status.state == outcome, status.reasons
    assert any(reason in r for r in status.reasons), status.reasons
    assert ledger(repo) == []


def test_a_failed_preflight_spends_nothing(
    repo: Repo,
    fake_claude: FakeClaude,
    prepared,  # noqa: ANN001
) -> None:
    fake_claude.set(preflight={"leak": True})
    with pytest.raises(LLMCrossreviewError, match="preflight failed"):
        repo.send(prepared.request_path, confirm=never_ask)
    assert fake_claude.calls("review") == []
    assert repo.records().attempts() == [] and ledger(repo) == []


def test_a_request_too_large_for_the_context_is_refused(
    repo: Repo,
    fake_claude: FakeClaude,
    prepared,  # noqa: ANN001
) -> None:
    fake_claude.set(preflight={"context_window": 1000})
    with pytest.raises(LLMCrossreviewError, match="token context"):
        repo.send(prepared.request_path, confirm=never_ask)
    assert fake_claude.calls("review") == []


def test_a_dry_run_shows_the_resolved_model_and_sends_nothing(
    repo: Repo,
    fake_claude: FakeClaude,
    prepared,  # noqa: ANN001
) -> None:
    planned = run.dry_run(repo.g, run.RunOptions(request=prepared.request_path))
    assert planned.action.inputs["model"].startswith(RESOLVED)
    assert planned.action.inputs["reviewer"] == "claude"
    assert "2.1.346" in planned.action.inputs["claude_cli"]
    assert any("escapes refused" in c for c in planned.checks)
    assert fake_claude.calls("review") == [] and len(fake_claude.calls("preflight")) == 1


def test_a_grant_covers_claude_sends_until_the_model_changes(
    repo: Repo,
    fake_claude: FakeClaude,
    prepared,  # noqa: ANN001
) -> None:
    made = run.new_grant(repo.g, items=[ITEM], sends=3, hours=1)
    assert made.terms["model"] == RESOLVED and made.terms["reviewer"] == "claude"
    assert made.terms["codex_version"] is None
    grants.create(made, lambda _text, _word: True)
    status = repo.send(prepared.request_path, confirm=never_ask)
    assert status.state == accept.ACCEPTED, status.reasons

    # A new /model default is a different term: the next send is not covered.
    settings_file = Path(os.environ["HOME"]) / ".claude" / "settings.json"
    settings_file.write_text(json.dumps({"model": "sonnet"}))
    repo.write("src/app.txt", "hello again\n")
    repo.commit("round 2")
    request = repo.prepared().request_path
    with pytest.raises(LLMCrossreviewError, match="no controlling terminal") as caught:
        repo.send(request, confirm=no_terminal)
    assert f"model differs (grant: '{RESOLVED}'; this send: 'claude-sonnet-5-5')" in str(
        caught.value
    )


def test_a_claude_version_change_alone_does_not_void_a_grant(
    repo: Repo,
    fake_claude: FakeClaude,
    prepared,  # noqa: ANN001
) -> None:
    grants.create(run.new_grant(repo.g, items=[ITEM], sends=3, hours=1), lambda _t, _w: True)
    fake_claude.set(version="2.1.400")
    status = repo.send(prepared.request_path, confirm=never_ask)
    assert status.state == accept.ACCEPTED, status.reasons
    receipt = json.loads((status.directory / "receipt.json").read_text())
    assert receipt["claude_version"] == "2.1.400"
