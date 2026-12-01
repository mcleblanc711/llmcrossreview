"""The review cycle: which round comes next, and the roles and contract it is locked to.

Both are derived from the records, never from a flag. In the current cycle, the next round
follows the last accepted review that reached a decision, and its baseline is the commit that
review examined. ``INSUFFICIENT EVIDENCE`` is recorded but decides nothing, so the same round
repeats against the same baseline.

Roles and the contract digest **lock** when the first paid review of a cycle is sent. Changing
them needs ``review reassign`` (approval). It replaces the lock if nothing has been accepted in
the cycle; otherwise it starts the next cycle at a broad round 1.
"""

from __future__ import annotations

from dataclasses import dataclass

from . import approval
from .config import ADAPTERS
from .errors import LLMCrossreviewError
from .gitx import Git
from .records import INSUFFICIENT, Accepted, ItemRecords, now


@dataclass(frozen=True)
class CycleLock:
    cycle: int
    builder: str
    reviewer: str
    contract_id: str | None  # None after a reassign, until the next paid send
    contract_digest: str | None


@dataclass(frozen=True)
class Position:
    cycle: int
    round: int
    previous_reviewed: str | None
    lock: CycleLock | None
    accepted: tuple[Accepted, ...]  # every accepted review in the current cycle, in order

    @property
    def last(self) -> Accepted | None:
        return self.accepted[-1] if self.accepted else None


def current_lock(records: ItemRecords) -> CycleLock | None:
    events = records.cycle_events()
    if not events:
        return None
    event = events[-1]
    try:
        return CycleLock(
            int(event["cycle"]),
            event["builder"],
            event["reviewer"],
            event["contract_id"],
            event["contract_digest"],
        )
    except (KeyError, TypeError, ValueError):
        raise LLMCrossreviewError(f"the cycle history of {records.item} is malformed.") from None


def position(records: ItemRecords) -> Position:
    lock = current_lock(records)
    cycle = lock.cycle if lock else 1
    ledger = records.ledger()
    if lock is None and ledger:
        raise LLMCrossreviewError(
            f"{records.item} has accepted reviews but no cycle lock; refusing to guess."
        )
    accepted = tuple(entry for entry in ledger if entry.cycle == cycle)
    decided = [entry for entry in accepted if entry.verdict != INSUFFICIENT]
    if not decided:
        return Position(cycle, 1, None, lock, accepted)
    return Position(cycle, decided[-1].round + 1, decided[-1].head, lock, accepted)


def check_lock(
    lock: CycleLock | None,
    *,
    item: str,
    builder: str,
    reviewer: str,
    contract_id: str,
    contract_digest: str,
) -> None:
    """Refuse roles or contract text that differ from what the cycle is locked to."""
    if lock is None:
        return
    differences = []
    if lock.builder != builder:
        differences.append(f"builder {lock.builder} -> {builder}")
    if lock.reviewer != reviewer:
        differences.append(f"reviewer {lock.reviewer} -> {reviewer}")
    if lock.contract_digest is not None and (
        lock.contract_id != contract_id or lock.contract_digest != contract_digest
    ):
        differences.append(
            f"contract {lock.contract_id} ({lock.contract_digest[:12]}) -> {contract_id} "
            f"({contract_digest[:12]})"
        )
    if differences:
        raise LLMCrossreviewError(
            f"{item} cycle {lock.cycle} is locked: " + "; ".join(differences) + ". Changing it "
            f"needs `llmcrossreview review reassign {item} --builder ... --reviewer ...` (your "
            "approval)."
        )


@dataclass(frozen=True)
class Reassigned:
    previous: CycleLock
    cycle: int
    builder: str
    reviewer: str
    new_cycle: bool


def reassign(
    git: Git, item: str, *, builder: str, reviewer: str, confirm: approval.Confirm
) -> Reassigned:
    for adapter in (builder, reviewer):
        if adapter not in ADAPTERS:
            raise LLMCrossreviewError(f"roles must be one of {', '.join(ADAPTERS)}.")
    records = ItemRecords(git, item)
    with records.lock():
        where = position(records)
        lock = where.lock
        if lock is None:
            raise LLMCrossreviewError(
                f"{item} has no cycle lock yet: nothing has been sent, so just choose the roles "
                "for the next request."
            )
        new_cycle = bool(where.accepted)
        cycle = lock.cycle + 1 if new_cycle else lock.cycle
        action = approval.Action(
            "review-reassign",
            {
                "clone": str(git.common_dir()),
                "item": item,
                "from": f"cycle {lock.cycle}: builder {lock.builder}, reviewer {lock.reviewer}, "
                f"contract {lock.contract_id or '(unlocked)'}",
                "builder": builder,
                "reviewer": reviewer,
                "accepted_in_cycle": len(where.accepted),
                "history": len(records.cycle_events()),
                "effect": f"start cycle {cycle} at a broad round 1"
                if new_cycle
                else f"replace the lock of cycle {cycle}; nothing was accepted in it",
            },
        )
        how = approval.require(action, confirm)
        records.append_cycle_event(
            {
                "event": "reassign",
                "cycle": cycle,
                "builder": builder,
                "reviewer": reviewer,
                "contract_id": None,
                "contract_digest": None,
                "action": action.id,
                "approved_by": how,
                "at": now(),
            }
        )
    return Reassigned(lock, cycle, builder, reviewer, new_cycle)
