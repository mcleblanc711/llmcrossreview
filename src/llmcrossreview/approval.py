"""Approval of paid and hard-to-undo actions.

An **action** is its kind plus the exact inputs it binds. Its id is a digest of both, and the
text shown to the operator is rendered from those same inputs, so what is read is what is
approved. Changing any input changes the id.

The operator approves either at ``/dev/tty`` when the command itself runs in their terminal,
or beforehand with ``llmcrossreview approve <id>``, also at ``/dev/tty``. Such a grant is
stored in the user's state directory and **used once**: it is consumed by an atomic rename
before anything is spent.

As with ``trust``, this stops accidents by cooperating agents. A process that allocates its
own terminal, or writes the state directory, can get past it.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
from typing import Any

from .errors import LLMCrossreviewError
from .records import dump_json, load_json, now, write_new, write_replace

ACTION_ID = re.compile(r"[0-9a-f]{20}")
# kind -> (title, the word the operator types)
KINDS = {
    "review-run": ("Send one PAID review", "send"),
    "review-reassign": ("Reassign the review roles", "reassign"),
}

# Confirm(text, word) -> True/False. Raises NoTerminal without a controlling terminal.
Confirm = Callable[[str, str], bool]


class NoTerminal(LLMCrossreviewError):
    """There is no controlling terminal to ask at, or none the operator alone can answer."""


# Set in every command an agent runs (observed: `probes/codex_builder_escalation.py`). Such a
# command may still have a terminal: Codex gives one on request and its model can type into
# it. A prompt there could be answered by the agent it guards against.
AGENT_SESSION_VARIABLES = ("CODEX_THREAD_ID", "CODEX_SESSION_ID", "CLAUDECODE")


def agent_session() -> str | None:
    """The variable that shows this runs inside an agent session, or None."""
    return next((name for name in AGENT_SESSION_VARIABLES if os.environ.get(name)), None)


@dataclass(frozen=True)
class Action:
    kind: str
    inputs: Mapping[str, Any]

    @property
    def id(self) -> str:
        material = {"kind": self.kind, "inputs": dict(self.inputs)}
        canonical = json.dumps(material, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:20]

    def describe(self) -> str:
        title, _word = KINDS[self.kind]
        lines = [f"{title}  (action {self.id})", ""]
        width = max(len(key) for key in self.inputs)
        for key, value in self.inputs.items():
            if isinstance(value, (list, tuple)):
                value = ", ".join(str(item) for item in value) or "(none)"
            elif value is None:
                value = "(none)"
            # One input, one line: a value may not forge another line of this text.
            shown = str(value).encode("unicode_escape").decode("ascii")
            lines.append(f"  {key:<{width}}  {shown}")
        return "\n".join(lines)


def state_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "llmcrossreview" / "approvals"


def _path(kind: str, action_id: str) -> Path:
    if not ACTION_ID.fullmatch(action_id):
        raise LLMCrossreviewError(f"{action_id!r} is not an action id.")
    return state_dir() / kind / f"{action_id}.json"


def record_pending(action: Action) -> None:
    write_replace(
        _path("pending", action.id),
        dump_json({"kind": action.kind, "inputs": list(action.inputs.items()), "at": now()}),
    )


def pending(action_id: str) -> Action:
    path = _path("pending", action_id)
    if not path.exists():
        raise LLMCrossreviewError(
            f"there is no pending action {action_id}. Run the command that needs approval "
            "first; it prints the id."
        )
    data = load_json(path)
    try:
        action = Action(data["kind"], dict(data["inputs"]))
    except (KeyError, TypeError, ValueError):
        raise LLMCrossreviewError(f"pending action {action_id} is malformed.") from None
    if action.kind not in KINDS or action.id != action_id:
        raise LLMCrossreviewError(
            f"pending action {action_id} does not match its own contents; refusing it."
        )
    return action


def approve(action_id: str, confirm: Confirm) -> Action:
    """`llmcrossreview approve <id>`: grant one pending action, once."""
    action = pending(action_id)
    _title, word = KINDS[action.kind]
    if not confirm(action.describe(), word):
        raise LLMCrossreviewError("Not approved; nothing was changed.")
    try:
        write_new(_path("granted", action_id), dump_json({"id": action_id, "at": now()}))
    except FileExistsError:
        pass  # already granted and not yet used: still one use
    return action


def consume(action: Action) -> bool:
    """Use up a grant for exactly this action. At most one caller can ever get True."""
    granted = _path("granted", action.id)
    used = state_dir() / "used" / f"{action.id}-{secrets.token_hex(4)}.json"
    used.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.rename(granted, used)
    except FileNotFoundError:
        return False
    return True


# Standing() -> (how it was approved, or None; why no standing grant covered it)
Standing = Callable[[], "tuple[str | None, list[str]]"]


def require(action: Action, confirm: Confirm, standing: Standing | None = None) -> str:
    """Return how ``action`` was approved, or refuse. Nothing may be spent before this.

    In order: a one-time ``approve`` grant for exactly this action, then ``standing`` (a
    standing grant, see ``grants``), then the operator at ``/dev/tty``.
    """
    why: list[str] = []
    try:
        record_pending(action)
        if consume(action):
            return "llmcrossreview approve"
        if standing is not None:
            how, why = standing()
            if how is not None:
                return how
    except OSError as exc:
        raise LLMCrossreviewError(
            f"cannot write the approval state under {state_dir()} ({exc.strerror}). A sandboxed "
            "builder can't approve or send; run this command yourself in a terminal."
        ) from None
    _title, word = KINDS[action.kind]
    try:
        answered = confirm(action.describe(), word)
    except NoTerminal:
        not_covered = "".join(f"\n  - {reason}" for reason in why)
        if not_covered:
            not_covered = f"\n\nNo standing grant covers it:{not_covered}"
        hint = (
            "\n\nTo approve several sends ahead of time, run `llmcrossreview grant create` "
            "in your terminal."
            if action.kind == "review-run"
            else ""
        )
        where = (
            f"this runs inside an agent session ({agent_session()} is set)"
            if agent_session()
            else "there is no controlling terminal"
        )
        raise LLMCrossreviewError(
            f"This needs your approval and {where}.\n\n"
            f"{action.describe()}\n\nIn your own terminal, run:\n\n"
            f"    llmcrossreview approve {action.id}\n\nthen run this command again. "
            f"Or run this command yourself in a terminal. Nothing was sent or changed."
            f"{not_covered}{hint}"
        ) from None
    if not answered:
        raise LLMCrossreviewError("Not approved; nothing was sent or changed.")
    return "terminal"


def tty_confirm(text: str, word: str, purpose: str = "to approve") -> bool:
    """Show ``text`` on the controlling terminal and require the operator to type ``word``.

    Reading ``/dev/tty`` rather than stdin keeps an agent's piped input from answering, and
    nothing is asked inside an agent session, whose terminal the agent may control. This stops
    accidents by cooperating agents; a process that allocates its own terminal and hides its
    session can still answer, so it is not a security boundary.
    """
    agent = agent_session()
    if agent is not None:
        raise NoTerminal(
            f"this runs inside an agent session ({agent} is set), whose terminal the agent "
            "could answer. Run it yourself in your own terminal."
        )
    # A terminal is not seekable, so a buffered "r+" file object cannot be opened on it; use
    # the raw descriptor for both directions.
    try:
        fd = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY)
    except OSError:
        raise NoTerminal(
            "this needs a controlling terminal. Run it yourself in a terminal."
        ) from None
    try:
        prompt = f"{text}\n\nType '{word}' {purpose}: "
        os.write(fd, prompt.encode("utf-8", "replace"))
        answer = b""
        while not answer.endswith(b"\n") and len(answer) < 256:
            chunk = os.read(fd, 1)
            if not chunk:
                break
            answer += chunk
    finally:
        os.close(fd)
    return answer.decode("utf-8", "replace").strip() == word
