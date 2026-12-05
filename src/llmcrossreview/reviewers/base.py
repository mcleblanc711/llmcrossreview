"""What an adapter hands to acceptance: what the reviewer did, in adapter-neutral terms.

An adapter turns its CLI's event stream into a ``Transcript``. ``accept`` judges only that, so
a second adapter needs a parser, not a second set of acceptance rules.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Command:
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
