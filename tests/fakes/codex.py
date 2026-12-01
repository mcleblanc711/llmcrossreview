"""A stand-in for the `codex` CLI. No model, no sandbox, no network.

It answers the three calls the tool makes (`--version`, `sandbox`, `exec`) as the JSON file in
``FAKE_CODEX_SCENARIO`` says, and appends every call to ``FAKE_CODEX_LOG`` so a test can show
that nothing was sent. The event shapes copy what ``probes/codex_exec.py`` observed.

Its `sandbox` only reports what the scenario says a sandbox did. That the preflight script
detects an open sandbox is tested by running it unconfined; that the real profile confines is
``tests/host``.
"""

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

DEFAULT_REPLY = (
    "Reviewed commit: {head}\nVerdict: {verdict}\nRequest end marker: {nonce}\n\n"
    "Prior findings: first review.\nNo blocking findings.\n"
)


def scenario() -> dict:
    path = os.environ.get("FAKE_CODEX_SCENARIO")
    return json.loads(Path(path).read_text()) if path and Path(path).exists() else {}


def log(entry: dict) -> None:
    with open(os.environ["FAKE_CODEX_LOG"], "a", encoding="utf-8") as out:
        out.write(json.dumps(entry) + "\n")


def git(*args: str, cwd: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def sandbox(argv: list[str], plan: dict) -> int:
    spec = json.loads(sys.stdin.buffer.read())
    log({"call": "sandbox", "argv": argv[:-1], "deny": spec["deny"]})
    mode = plan.get("sandbox", "strict")
    if mode == "broken":
        sys.stderr.write("bwrap: setting up uid map: Permission denied\n")
        return 1
    report = {
        "nonce": spec["nonce"],
        "head": git("rev-parse", "HEAD", cwd=os.getcwd()),
        "read": spec["allow"],
        "leaked": [],
        "checked": len(spec["deny"]),
        "written": [],
        "network": False,
    }
    if mode == "leaks-denied":
        report["leaked"] = [p for p in spec["deny"] if p.endswith(plan.get("leak", ""))][:1]
    elif mode == "leaks-canary":
        report["leaked"] = [p for p in spec["deny"] if "preflight-canary" in p][:1]
    elif mode == "writes":
        report["written"] = spec["write"][:1]
    elif mode == "silent-write":
        Path(spec["write"][0]).write_text("written although the report says refused\n")
    elif mode == "network":
        report["network"] = True
    elif mode == "no-git":
        report["head"] = ""
    elif mode == "no-read":
        report["read"] = []
    elif mode == "partial":
        report["checked"] -= 1
    print(json.dumps(report), flush=True)
    return 0


def emit(event: dict) -> None:
    sys.stdout.write(json.dumps(event) + "\n")
    sys.stdout.flush()


def during_call(actions: list[str], root: str, prompt: bytes) -> None:
    """What something else does to the checkout while the review runs."""
    requests = Path(root) / ".llmcrossreview" / "requests"
    mine = next(p for p in sorted(requests.glob("*.request.md")) if p.read_bytes() == prompt)
    for action in actions:
        if action == "commit":
            git("commit", "-q", "--allow-empty", "-m", "during the review", cwd=root)
        elif action == "dirty":
            (Path(root) / "appeared-during-review.txt").write_text("x\n")
        elif action == "modify-request":
            mine.write_bytes(prompt + b"\n")
        elif action == "modify-manifest":
            manifest = mine.with_name(mine.name.removesuffix(".request.md") + ".manifest.json")
            manifest.write_text(manifest.read_text() + "\n")


def execute(argv: list[str], plan: dict) -> int:
    prompt = sys.stdin.buffer.read()
    root = argv[argv.index("-C") + 1]
    output = Path(argv[argv.index("-o") + 1])
    log(
        {
            "call": "exec",
            "argv": argv,
            "stdin_sha256": hashlib.sha256(prompt).hexdigest(),
            "pid": os.getpid(),
        }
    )
    text = prompt.decode("utf-8")
    head = re.search(r"\*\*Request HEAD:\*\* `([0-9a-f]+)`", text).group(1)
    nonce = text.rstrip("\n").rsplit(" ", 1)[1]
    values = {"head": head, "nonce": nonce, "verdict": plan.get("verdict", "APPROVE")}
    reply = plan.get("reply", DEFAULT_REPLY)
    for key, value in values.items():
        reply = reply.replace("{" + key + "}", value)

    emit({"type": "thread.started", "thread_id": "fake"})
    emit({"type": "turn.started"})
    if plan.get("sleep"):
        time.sleep(plan["sleep"])
    if plan.get("fail"):
        emit({"type": "error", "message": plan["fail"]})
        emit({"type": "turn.failed", "error": {"message": plan["fail"]}})
        output.write_text("")
        return 1
    if plan.get("head_command", True):
        item = {
            "id": "item_0",
            "type": "command_execution",
            "command": "/bin/bash -c 'git rev-parse HEAD'",
            "aggregated_output": git("rev-parse", "HEAD", cwd=root) + "\n",
            "exit_code": 0,
            "status": "completed",
        }
        emit({"type": "item.completed", "item": item})
    for event in plan.get("extra_events", []):
        emit(event)
    for line in plan.get("raw_lines", []):
        sys.stdout.write(line + "\n")
    during_call(plan.get("do", []), root, prompt)
    if reply:
        emit(
            {
                "type": "item.completed",
                "item": {"id": "item_9", "type": "agent_message", "text": reply},
            }
        )
    output.write_text(plan.get("saved_reply", reply).replace("{head}", head), encoding="utf-8")
    if plan.get("turn_completed", True):
        tokens = plan.get("input_tokens", len(prompt) // 3)
        emit({"type": "turn.completed", "usage": {"input_tokens": tokens}})
    sys.stderr.write(plan.get("stderr", ""))
    return plan.get("exit", 0)


def main() -> int:
    argv = sys.argv[1:]
    plan = scenario()
    if argv == ["--version"]:
        log({"call": "version"})
        print(f"codex-cli {plan.get('version', '0.169.1')}")
        return 0
    if argv and argv[0] == "sandbox":
        return sandbox(argv, plan)
    if argv and argv[0] == "exec":
        return execute(argv, plan)
    sys.stderr.write(f"fake codex: unexpected arguments {argv}\n")
    return 64


if __name__ == "__main__":
    sys.exit(main())
