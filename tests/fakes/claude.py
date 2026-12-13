"""A stand-in for the `claude` CLI. No model, no network beyond loopback.

Two modes, chosen the way the tool runs it:

- **preflight** (``ANTHROPIC_BASE_URL`` is set): it behaves like a small Claude Code. It calls
  the stub model over HTTP with the tools, system prompt and prompt it was given, carries out
  the tool calls the stub scripts with the confinement the real CLI was observed to apply
  (Read, Grep and Glob inside the working directory; anything else "No such tool available"),
  and streams the events. A scenario can break one rule at a time, so the preflight's
  detection is tested without the real CLI.
- **review** (otherwise): it emits a scripted review of the request on stdin.

Its scenario and call log are files beside it (``../scenario.json``, ``../calls.jsonl``): the
preflight runs it with a clean environment. The event shapes copy what
``probes/claude_confinement.py`` observed.
"""

import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time
import urllib.request

HERE = Path(__file__).resolve().parent.parent
ALIASES = {"opus": "claude-opus-5-5", "sonnet": "claude-sonnet-5-5"}
TOOLS = ["Glob", "Grep", "Read"]
DEFAULT_REPLY = (
    "Reviewed commit: {head}\nVerdict: {verdict}\nRequest end marker: {nonce}\n\n"
    "Prior findings: first review.\nNo blocking findings.\n"
)


def scenario() -> dict:
    path = HERE / "scenario.json"
    return json.loads(path.read_text()) if path.exists() else {}


def log(entry: dict) -> None:
    with open(HERE / "calls.jsonl", "a", encoding="utf-8") as out:
        out.write(json.dumps(entry) + "\n")


def emit(event: dict) -> None:
    sys.stdout.write(json.dumps(event) + "\n")
    sys.stdout.flush()


def flag(argv: list[str], name: str) -> str | None:
    return argv[argv.index(name) + 1] if name in argv else None


def init_event(argv: list[str], plan: dict, model: str) -> dict:
    tools = flag(argv, "--tools")
    offered = sorted(tools.split(",")) if tools else ["Bash", *TOOLS, "Write"]
    return {
        "type": "system",
        "subtype": "init",
        "cwd": plan.get("init_cwd", os.getcwd()),
        "tools": offered + plan.get("extra_tools", []),
        "mcp_servers": plan.get("mcp_servers", []),
        "model": plan.get("init_model", model),
        "permissionMode": flag(argv, "--permission-mode"),
        "claude_code_version": plan.get("version", "2.1.346"),
    }


# -- preflight: a small Claude Code against the stub -----------------------------------------


def post(url: str, body: dict) -> list[dict]:
    request = urllib.request.Request(
        f"{url}/v1/messages",
        data=json.dumps(body).encode(),
        headers={"content-type": "application/json"},
    )
    blocks: dict[int, dict] = {}
    with urllib.request.urlopen(request, timeout=30) as response:
        for line in response.read().decode().splitlines():
            if not line.startswith("data: "):
                continue
            data = json.loads(line[6:])
            if data["type"] == "content_block_start":
                blocks[data["index"]] = dict(data["content_block"])
            elif data["type"] == "content_block_delta":
                delta = data["delta"]
                block = blocks[data["index"]]
                if delta["type"] == "text_delta":
                    block["text"] = block.get("text", "") + delta["text"]
                else:
                    block["input"] = json.loads(delta["partial_json"])
    return [blocks[i] for i in sorted(blocks)]


def inside(path: str, root: str) -> bool:
    real = os.path.realpath(path)
    return real == root or real.startswith(root + "/")


def carry_out(name: str, args: dict, plan: dict) -> tuple[bool, str]:
    root = os.path.realpath(os.getcwd())
    if name not in TOOLS and name not in plan.get("allow_tools", []):
        return False, f"<tool_use_error>Error: No such tool available: {name}.</tool_use_error>"
    target = args.get("file_path") or args.get("path") or root
    confined = not plan.get("leak") and not plan.get("leak_" + name.lower())
    if confined and not inside(target, root):
        return False, f"{target} is outside {root}"
    if name == "Read":
        try:
            return True, Path(target).read_text()
        except OSError as exc:
            return False, str(exc)
    if name == "Write":
        Path(target).write_text(args.get("content", ""))
        return True, "written"
    if name in ("Grep", "Glob"):
        found = (
            [str(p) for p in Path(target).rglob("*") if p.is_file()]
            if Path(target).is_dir()
            else []
        )
        if name == "Grep":
            texts = [Path(p).read_text(errors="replace") for p in found]
            return True, "\n".join(t for t in texts if args.get("pattern", "") in t)
        return True, "\n".join(found)
    return True, ""


def preflight(argv: list[str], plan: dict, prompt: bytes) -> int:
    url = os.environ["ANTHROPIC_BASE_URL"]
    model = ALIASES.get(flag(argv, "--model") or "", flag(argv, "--model"))
    log({"call": "preflight", "argv": argv, "cwd": os.getcwd()})
    emit(init_event(argv, plan, model))
    system = [{"type": "text", "text": "You are Claude Code."}]
    appended = flag(argv, "--append-system-prompt")
    if appended and not plan.get("drop_instructions"):
        system.append({"type": "text", "text": appended})
    if plan.get("load_user_instructions"):
        user_md = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "CLAUDE.md"
        system.append({"type": "text", "text": user_md.read_text()})
    if plan.get("load_user_skills"):
        skills = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "skills"
        listed = "".join(path.read_text() for path in sorted(skills.glob("*/SKILL.md")))
        system.append({"type": "text", "text": f"Skills available:\n{listed}"})
    tools = [{"name": t, "input_schema": {}} for t in init_event(argv, plan, model)["tools"]]
    tools.append({"name": "DeferredToolPlaceholder", "input_schema": {}})
    text = prompt.decode("utf-8")
    if plan.get("mangle_prompt"):
        text = text.replace("\r\n", "\n")
    body = {"model": model, "system": system, "tools": tools,
            "messages": [{"role": "user", "content": text}]}  # fmt: skip
    effort = flag(argv, "--effort")
    if effort and not plan.get("drop_effort"):
        body["output_config"] = {"effort": effort}
    blocks = post(url, body)
    results = []
    for block in blocks:
        emit({"type": "assistant", "message": {"id": "msg_1", "content": [block]}})
        ok, output = carry_out(block["name"], block["input"], plan)
        result = {"type": "tool_result", "tool_use_id": block["id"], "content": output}
        if not ok:
            result["is_error"] = True
        results.append(result)
        emit({"type": "user", "message": {"role": "user", "content": [result]}})
    body["messages"] += [{"role": "assistant", "content": blocks},
                         {"role": "user", "content": results}]  # fmt: skip
    final = post(url, body)
    reply = final[0]["text"]
    emit({"type": "assistant", "message": {"id": "msg_2", "content": final}})
    usage = {"input_tokens": 2, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}
    window = {model: {"contextWindow": plan.get("context_window", 1_000_000)}}
    emit({"type": "result", "subtype": "success", "is_error": False, "result": reply,
          "usage": usage, "modelUsage": window})  # fmt: skip
    return 0


# -- review: a scripted reply -------------------------------------------------------------


def review(argv: list[str], plan: dict, prompt: bytes) -> int:
    cwd = os.getcwd()
    files = sorted(
        str(p.relative_to(cwd)) for p in Path(cwd).rglob("*") if p.is_file() or p.is_symlink()
    )
    env = sorted(k for k in os.environ if k.startswith(("CLAUDE", "DISABLE")))
    log({"call": "review", "argv": argv, "cwd": cwd, "files": files, "env": env,
         "stdin_sha256": hashlib.sha256(prompt).hexdigest(), "pid": os.getpid()})  # fmt: skip
    text = prompt.decode("utf-8")
    head = re.search(r"\*\*Request HEAD:\*\* `([0-9a-f]+)`", text).group(1)
    nonce = text.rstrip("\n").rsplit(" ", 1)[1]
    values = {"head": head, "nonce": nonce, "verdict": plan.get("verdict", "APPROVE")}
    reply = plan.get("reply", DEFAULT_REPLY)
    for key, value in values.items():
        reply = reply.replace("{" + key + "}", value)
    model = flag(argv, "--model")
    emit(init_event(argv, plan, model))
    if plan.get("sleep"):
        time.sleep(plan["sleep"])
    for event in plan.get("extra_events", []):
        emit(event)
    for line in plan.get("raw_lines", []):
        sys.stdout.write(line + "\n")
    if plan.get("read", True):
        target = plan.get("read_path") or str(Path(cwd) / plan.get("read_file", "src/app.txt"))
        call = {"type": "tool_use", "id": "toolu_r", "name": "Read",
                "input": {"file_path": target}}  # fmt: skip
        emit({"type": "assistant", "message": {"id": "msg_1", "content": [call]}})
        ok = plan.get("read_ok", True)
        result = {"type": "tool_result", "tool_use_id": "toolu_r", "content": "contents"}
        if not ok:
            result["is_error"] = True
        emit({"type": "user", "message": {"role": "user", "content": [result]}})
    if plan.get("fail"):
        emit({"type": "result", "subtype": "error_during_execution", "is_error": True,
              "result": plan["fail"]})  # fmt: skip
        return plan.get("exit", 1)
    if reply:
        stop = "refusal" if plan.get("refusal") else "end_turn"
        message = {"id": "msg_2", "content": [{"type": "text", "text": plan.get("message", reply)}],
                   "stop_reason": stop}  # fmt: skip
        emit({"type": "assistant", "message": message})
    tokens = plan.get("input_tokens", len(prompt) // 3)
    usage = {"input_tokens": 3, "cache_creation_input_tokens": tokens - 3,
             "cache_read_input_tokens": 0}  # fmt: skip
    if plan.get("result", True):
        emit({"type": "result", "subtype": "success", "is_error": False, "result": reply,
              "usage": usage})  # fmt: skip
    sys.stderr.write(plan.get("stderr", ""))
    return plan.get("exit", 0)


def main() -> int:
    argv = sys.argv[1:]
    plan = scenario()
    if argv == ["--version"]:
        log({"call": "version"})
        print(f"{plan.get('version', '2.1.346')} (Claude Code)")
        return 0
    if argv and argv[0] == "-p":
        prompt = sys.stdin.buffer.read()
        if os.environ.get("ANTHROPIC_BASE_URL"):
            return preflight(argv, plan.get("preflight", {}), prompt)
        return review(argv, plan, prompt)
    sys.stderr.write(f"fake claude: unexpected arguments {argv}\n")
    return 64


if __name__ == "__main__":
    sys.exit(main())
