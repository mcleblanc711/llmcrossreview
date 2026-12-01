"""`merge-check`: does an accepted APPROVE cover what is about to be merged?

It reads only the records under the git common directory, never the worktree copies. It passes
when the latest accepted review in the current cycle is an APPROVE, under the cycle's locked
roles and contract, of the current HEAD. It fails for a same-model review, a draft, a request
whose gates were not run, a stale HEAD or a dirty tree.

HEAD may be past the approved commit only if that commit is its ancestor and the **net**
difference touches nothing but ``merge.post_approval_paths`` and the item's status cell in the
CSV backlog. Both come from the policy the approved review pinned, so a later commit can't
widen them. Commits in between that cancel out are not seen.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json

from . import accept
from . import cycle as cycle_mod
from .config import covers
from .errors import LLMCrossreviewError
from .gitx import DIFF_FLAGS, Git
from .policy import Policy, load_pinned
from .records import APPROVE, Accepted, ItemRecords
from .run import Pins, read_pins
from .spec.csv_backlog import status_cell_violation

PASSING_VERIFICATION = ("gates-passed", "gates-none")
SHOWN = 10


@dataclass(frozen=True)
class MergeCheck:
    item: str
    head: str
    approved: Accepted | None
    reasons: tuple[str, ...]
    after_approval: tuple[str, ...] = ()  # paths changed since the approval, all allowed

    @property
    def passed(self) -> bool:
        return self.approved is not None and not self.reasons


def _record(records: ItemRecords, entry: Accepted) -> tuple[Pins, bytes]:
    """The accepted attempt's files, checked against the digests in the ledger."""
    directory = records.attempt_dir(entry.attempt)
    contents = {}
    for name, expected in (
        ("request.md", entry.request_sha256),
        ("manifest.json", entry.manifest_sha256),
        ("response.md", entry.response_sha256),
    ):
        try:
            data = (directory / name).read_bytes()
        except OSError:
            raise LLMCrossreviewError(f"the accepted record is missing {name}.") from None
        if hashlib.sha256(data).hexdigest() != expected:
            raise LLMCrossreviewError(f"the accepted record's {name} does not match the ledger.")
        contents[name] = data
    try:
        manifest = json.loads(contents["manifest.json"].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise LLMCrossreviewError("the accepted record's manifest is not JSON.") from None
    return read_pins(manifest, require_this_tool=False), contents["response.md"]


def _record_matches(entry: Accepted, pins: Pins, reply: bytes) -> list[str]:
    shared = (
        "cycle",
        "round",
        "head",
        "builder",
        "reviewer",
        "same_model",
        "contract_id",
        "contract_digest",
        "verification_state",
    )
    pinned = (pins.item, *(getattr(pins, name) for name in shared))
    recorded = (entry.item, *(getattr(entry, name) for name in shared))
    problems = []
    if pinned != recorded:
        problems.append("the ledger entry does not match the manifest it was accepted under")
    verdict, reasons = accept.check_reply(
        reply.decode("utf-8", "replace"), head=entry.head, nonce=pins.nonce
    )
    if reasons or verdict != entry.verdict:
        problems.append("the recorded reply does not support the recorded verdict")
    return problems


def _changed(git: Git, old: str, new: str) -> list[str]:
    # --no-renames: both sides of a rename are changes, and each must be allowed.
    out = git.run("diff", *DIFF_FLAGS, "--no-renames", "--name-only", "-z", old, new, "--").stdout
    return [path for path in out.split("\0") if path]


def _mode(git: Git, commit: str, path: str) -> str:
    return git.run("ls-tree", "-z", commit, "--", path).stdout.split(" ", 1)[0]


def _after_approval(
    git: Git, policy: Policy, entry: Accepted, head: str
) -> tuple[list[str], list[str]]:
    """(allowed paths changed since the approval, reasons for the ones that aren't)."""
    config = policy.config
    allowed, refused = [], []
    for path in _changed(git, entry.head, head):
        if any(covers(rule, path) for rule in config.post_approval_paths):
            allowed.append(path)
            continue
        if config.spec.provider == "csv" and path == config.spec.path:
            before, after = git.read_at(entry.head, path), git.read_at(head, path)
            if before is None or after is None:
                why = "the backlog was added or removed"
            elif _mode(git, entry.head, path) != _mode(git, head, path):
                why = "the backlog's file mode changed"
            else:
                why = status_cell_violation(before, after, config, entry.item)
            if why is None:
                allowed.append(path)
            else:
                refused.append(f"{path} changed after the approval: {why}")
            continue
        refused.append(f"{path} changed after the approval")
    if len(refused) > SHOWN:
        refused = [*refused[:SHOWN], f"... and {len(refused) - SHOWN} more"]
    return allowed, refused


def check(git: Git, item: str) -> MergeCheck:
    records = ItemRecords(git, item)
    head = git.resolve_commit("HEAD", label="HEAD")
    reasons: list[str] = []
    after: list[str] = []
    if git.dirty_paths():
        reasons.append("the working tree is not clean")

    where = cycle_mod.position(records)
    entry = where.last
    if entry is None:
        reasons.append(f"no review of {item} has been accepted in cycle {where.cycle}")
        return MergeCheck(item, head, None, tuple(reasons))
    if entry.verdict != APPROVE:
        reasons.append(
            f"the latest accepted review (cycle {entry.cycle} round {entry.round}) is "
            f"{entry.verdict}, not {APPROVE}"
        )
    lock = where.lock
    assert lock is not None  # position() refuses accepted reviews without one
    locked = ("builder", "reviewer", "contract_id", "contract_digest")
    if any(getattr(lock, name) != getattr(entry, name) for name in locked):
        reasons.append("the approval was not given under the cycle's locked roles and contract")
    if entry.same_model or entry.builder == entry.reviewer:
        reasons.append("SAME-MODEL: builder and reviewer are the same model")
    if entry.draft:
        reasons.append("the approved request is a draft")
    if entry.verification_state not in PASSING_VERIFICATION:
        reasons.append(
            f"the approved request's verification is {entry.verification_state!r}: its gates "
            "were not run"
        )

    pins, reply = _record(records, entry)
    reasons += _record_matches(entry, pins, reply)

    if head != entry.head:
        if not git.is_ancestor(entry.head, head):
            reasons.append(
                f"stale: the approval names {entry.head[:12]}, which is not an ancestor of "
                f"HEAD {head[:12]}"
            )
        else:
            policy = load_pinned(
                git,
                source=pins.policy_source,
                ref_name=pins.policy_ref,
                ref_commit=pins.policy_commit,
                head=pins.head,
                digest=pins.policy_digest,
                label=pins.policy_label,
            )
            after, refused = _after_approval(git, policy, entry, head)
            if refused:
                reasons.append(f"stale: the approval names {entry.head[:12]}")
                reasons += refused
    if git.resolve_commit("HEAD", label="HEAD") != head:
        reasons.append("HEAD moved during the check")
    return MergeCheck(item, head, entry, tuple(reasons), tuple(after))
