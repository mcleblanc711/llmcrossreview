"""What an adapter hands to acceptance: what the reviewer did, in adapter-neutral terms.

An adapter turns its CLI's event stream into a ``Transcript``. ``accept`` judges only that, so
a second adapter needs a parser, not a second set of acceptance rules.
"""

from __future__ import annotations

from dataclasses import dataclass
import re

# A provider declining the request. Matched in error text; never retried automatically.
PROVIDER_REFUSAL = re.compile(
    r"cybersecurity risk|cyber_policy|content[_ ]policy|usage[_ ]polic|"
    r"flagged (?:for|as) |invalid_prompt|safety system",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Settings:
    """The reviewer's model, effort and timeout, each with where it came from."""

    model: str
    model_source: str
    effort: str | None
    effort_source: str
    timeout_s: int
    timeout_source: str


@dataclass(frozen=True)
class Command:
    """One thing the reviewer did with a tool: a shell command, or a Read, Grep or Glob."""

    command: str
    status: str
    exit_code: int | None
    output: str

    @property
    def succeeded(self) -> bool:
        return self.status == "completed" and self.exit_code == 0


@dataclass(frozen=True)
class Transcript:
    turns_completed: int = 0
    errors: tuple[str, ...] = ()  # error and failed-turn messages
    unknown_events: tuple[str, ...] = ()
    disallowed_items: tuple[str, ...] = ()  # tools or item types outside the allowlist
    malformed_lines: int = 0
    messages: tuple[str, ...] = ()  # the reviewer's messages, in order
    commands: tuple[Command, ...] = ()
    input_tokens: int | None = None  # summed over every model call of the run
    provider_refusal: str | None = None  # the provider declined; never auto-retried
    infra_failure: str | None = None  # the reviewer's sandbox did not work
    problems: tuple[str, ...] = ()  # anything else the adapter found that voids the run
    final_reply: str | None = None  # the reply, when the CLI reports it in its events
