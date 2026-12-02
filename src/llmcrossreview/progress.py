"""`items` and `next`: where every item of the spec stands, and which one to build next.

Read-only and free. The state comes from the review records of this clone (the same ones
`merge-check` reads), so it is local: another clone has its own.
"""

from __future__ import annotations

from dataclasses import dataclass

from . import cycle as cycle_mod
from . import jobs
from .config import Config
from .errors import LLMCrossreviewError
from .gitx import Git
from .records import APPROVE, INSUFFICIENT, ItemRecords
from .spec import brief as brief_provider
from .spec import csv_backlog as csv_provider
from .spec import list_ids

NOT_REVIEWED = "not reviewed"
REVIEWING = "review running"
APPROVED = "approved"


@dataclass(frozen=True)
class ItemState:
    id: str
    title: str
    state: str  # NOT_REVIEWED, REVIEWING, APPROVED, or "<verdict> in round N"
    detail: str  # what to do about it
    spec_status: str | None = None  # the CSV status cell, if any

    @property
    def done(self) -> bool:
        return self.state == APPROVED


def _title(git: Git, config: Config, item_id: str, head: str) -> tuple[str, str | None]:
    provider = csv_provider if config.spec.provider == "csv" else brief_provider
    try:
        item = provider.load(git, config, item_id, head, brief_path=None, required=False)
    except LLMCrossreviewError as exc:
        return f"(unreadable: {exc})", None
    return (item.title, item.status) if item else ("", None)


def state_of(git: Git, item_id: str) -> tuple[str, str]:
    records = ItemRecords(git, item_id)
    if any(not status.finished for status in jobs.list_jobs(git, item_id)):
        return REVIEWING, f"wait: `llmcrossreview review status {item_id}`"
    where = cycle_mod.position(records)
    decided = [entry for entry in where.accepted if entry.verdict != INSUFFICIENT]
    if not decided:
        if where.accepted:
            return (
                f"{INSUFFICIENT} in round {where.round}",
                "answer what the reviewer could not verify, then send the same round again",
            )
        return NOT_REVIEWED, "build it, then prepare round 1"
    last = decided[-1]
    if last.verdict == APPROVE:
        return APPROVED, f"approved {last.head[:12]}: `llmcrossreview merge-check {item_id}`"
    return (
        f"{last.verdict} in round {last.round}",
        f"fix and prepare round {where.round}",
    )


def overview(git: Git, config: Config, head: str) -> list[ItemState]:
    states = []
    for item_id in list_ids(git, config, head):
        title, spec_status = _title(git, config, item_id, head)
        state, detail = state_of(git, item_id)
        states.append(ItemState(item_id, title, state, detail, spec_status))
    return states


def next_item(
    git: Git, config: Config, head: str, *, skip_status: tuple[str, ...] = ()
) -> ItemState | None:
    """The first item in spec order that is not approved (and whose status is not skipped)."""
    for state in overview(git, config, head):
        if state.done or (state.spec_status is not None and state.spec_status in skip_status):
            continue
        return state
    return None
