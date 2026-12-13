"""Standing grants: approve several paid reviews ahead of time, within fixed terms.

``llmcrossreview grant create`` is run by the operator in their own terminal and confirmed at
``/dev/tty``. It allows up to ``sends`` paid reviews until it expires, for the listed items (or
any item), on these **terms**, which a send must match exactly. A **permanent** grant has no
expiry and, unless ``sends`` is given, no cap on sends; its terms bind just the same, so a
Codex upgrade or a config edit still stops the next send with the term that differs:

- the clone, the builder and the reviewer, and the contract with its digest;
- where the policy is read from (``base``, ``head`` or ``bootstrap``), the policy ref, and the
  exact bytes of the config file, so a branch can't widen ``readable_ignored`` or change the
  gates or reviewer settings under a ``--policy-from head`` grant;
- the resolved model, effort and timeout, and the Codex CLI version (a Claude reviewer's CLI
  version is recorded, not bound: its preflight proves the installed version on every send);
- ``readable_ignored`` and any global instruction files, with their digests.

The commit, round and request may differ: that is what lets the review loop go on without a
terminal. A grant never covers a same-model review or a request whose gates were not run.

**Round limits** (per cycle) bound how far a grant carries the loop on its own. Rounds up to
``check_in_after`` are covered as above. A later round is covered only when the send says the
user confirmed that very round (``review run --confirmed-round N``): the builder asks in chat
at the check-in point, where one "continue" covers rounds up to ``max_rounds``, and again before
every round past ``max_rounds``. The tool can't see the chat; the flag makes going on a
deliberate, recorded step instead of something the loop drifts into. Grants made before round
limits existed (schemas 1 and 2) get the defaults.

The grant file is written once and never changed. Each send claims the next numbered use file
with an exclusive create, so no more than ``sends`` reviews can be sent however many run at
once. Revoking renames the grant away. As with every approval here, this stops accidents by
cooperating agents; it is not a security boundary.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
import datetime as dt
import hashlib
import itertools
import json
import os
from pathlib import Path
import re
import secrets
from typing import Any

from . import approval
from .errors import LLMCrossreviewError
from .policy import Policy, sha256
from .records import dump_json, load_json, now, write_new

GRANT_ID = re.compile(r"g[0-9a-f]{12}")
MAX_SENDS = 50
MAX_HOURS = 7 * 24
# Record schemas: 1 always has a send cap and an expiry; 2 may have neither (null); 3 adds
# the round limits, which 1 and 2 take from the defaults.
SCHEMA = 3
DEFAULT_CHECK_IN_AFTER = 3
DEFAULT_MAX_ROUNDS = 5
MAX_ROUNDS = 20
ANY_ITEM = "*"
CONFIRM_WORD = "grant"
COVERED_VERIFICATION = ("gates-passed", "gates-none")


def terms(
    *,
    clone: str,
    builder: str,
    reviewer: str,
    contract_id: str,
    contract_digest: str,
    policy: Policy,
    model: str,
    effort: str | None,
    timeout_s: int,
    codex_version: str | None,
    readable_ignored: Sequence[str],
    global_instructions: Iterable[tuple[str, str]],
) -> dict[str, Any]:
    """What a grant fixes. Built the same way when granting and when sending."""
    return {
        "clone": clone,
        "builder": builder,
        "reviewer": reviewer,
        "contract": f"{contract_id} {contract_digest}",
        "policy_source": policy.source,
        "policy_ref": policy.ref_name,
        "policy_config_sha256": sha256(policy.config_bytes),
        "model": model,
        "effort": effort,
        "timeout_s": timeout_s,
        "codex_version": codex_version,
        "readable_ignored": list(readable_ignored),
        "global_instructions": [f"{path} sha256 {digest}" for path, digest in global_instructions],
    }


@dataclass(frozen=True)
class Grant:
    id: str
    items: tuple[str, ...]
    sends: int | None  # None: no cap (permanent grants only)
    expires_at: str | None  # None: never expires (permanent)
    created_at: str
    terms: Mapping[str, Any]
    check_in_after: int = DEFAULT_CHECK_IN_AFTER
    max_rounds: int = DEFAULT_MAX_ROUNDS

    def covers_item(self, item: str) -> bool:
        return ANY_ITEM in self.items or item in self.items

    @property
    def permanent(self) -> bool:
        return self.expires_at is None

    def expired(self, at: dt.datetime | None = None) -> bool:
        if self.expires_at is None:
            return False
        return (at or _utcnow()) >= _parse_time(self.expires_at)

    @property
    def sends_text(self) -> str:
        return "unlimited" if self.sends is None else str(self.sends)

    @property
    def expires_text(self) -> str:
        return "never (permanent)" if self.expires_at is None else self.expires_at

    def describe(self) -> str:
        items = "any item" if ANY_ITEM in self.items else ", ".join(self.items)
        lines = [
            (
                f"Approve up to {self.sends} PAID reviews ahead of time  (grant {self.id})"
                if self.sends is not None
                else f"Approve UNLIMITED PAID reviews ahead of time  (grant {self.id})"
            ),
            "",
            f"  items       {items}",
            f"  sends       {self.sends_text}",
            f"  expires     {self.expires_text}",
            f"  rounds      check in after {self.check_in_after}, at most {self.max_rounds} per "
            "cycle; later rounds only when you confirm them in chat",
        ]
        width = max(len(key) for key in self.terms)
        for key, value in self.terms.items():
            if isinstance(value, list):
                value = ", ".join(str(entry) for entry in value) or "(none)"
            elif value is None:
                value = "(default)"
            shown = str(value).encode("unicode_escape").decode("ascii")
            lines.append(f"  {key:<{width}}  {shown}")
        lines += [
            "",
            "Each send must match every line above; the commit, round and request may differ.",
            "Never covered: a same-model review, or a request whose gates were not run.",
            "Revoke it any time with `llmcrossreview grant revoke " + self.id + "`.",
        ]
        return "\n".join(lines)


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(microsecond=0)


def _format_time(moment: dt.datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_time(text: str) -> dt.datetime:
    return dt.datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.UTC)


def grants_dir() -> Path:
    return approval.state_dir().parent / "grants"


def _grant_path(grant_id: str) -> Path:
    if not GRANT_ID.fullmatch(grant_id):
        raise LLMCrossreviewError(f"{grant_id!r} is not a grant id.")
    return grants_dir() / "active" / f"{grant_id}.json"


def _uses_dir(grant_id: str) -> Path:
    return grants_dir() / "uses" / grant_id


def _new_id(material: Mapping[str, Any]) -> str:
    canonical = json.dumps(material, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256((canonical + secrets.token_hex(8)).encode("utf-8")).hexdigest()
    return "g" + digest[:12]


def _limits_valid(check_in_after: object, max_rounds: object) -> bool:
    return (
        type(check_in_after) is int
        and type(max_rounds) is int
        and 1 <= check_in_after <= max_rounds <= MAX_ROUNDS
    )


def build(
    *,
    items: Sequence[str],
    sends: int | None,
    hours: int | None,
    terms_: Mapping[str, Any],
    check_in_after: int = DEFAULT_CHECK_IN_AFTER,
    max_rounds: int = DEFAULT_MAX_ROUNDS,
) -> Grant:
    """A grant; ``hours=None`` makes it permanent, and only then may ``sends`` be None."""
    if not items:
        raise LLMCrossreviewError("name the items the grant covers (--item), or --any-item.")
    if sends is None and hours is not None:
        raise LLMCrossreviewError("only a permanent grant may leave --sends unlimited.")
    if sends is not None and not 1 <= sends <= MAX_SENDS:
        raise LLMCrossreviewError(f"--sends must be between 1 and {MAX_SENDS}.")
    if hours is not None and not 1 <= hours <= MAX_HOURS:
        raise LLMCrossreviewError(f"--hours must be between 1 and {MAX_HOURS}.")
    if not _limits_valid(check_in_after, max_rounds):
        raise LLMCrossreviewError(
            f"round limits must satisfy 1 <= --check-in-after <= --max-rounds <= {MAX_ROUNDS} "
            f"(got {check_in_after} and {max_rounds})."
        )
    created = _utcnow()
    expires = None if hours is None else _format_time(created + dt.timedelta(hours=hours))
    material = {"items": list(items), "sends": sends, "terms": dict(terms_)}
    return Grant(
        id=_new_id(material),
        items=tuple(dict.fromkeys(items)),
        sends=sends,
        expires_at=expires,
        created_at=_format_time(created),
        terms=dict(terms_),
        check_in_after=check_in_after,
        max_rounds=max_rounds,
    )


def create(grant: Grant, confirm: approval.Confirm) -> Grant:
    """Store ``grant`` after the operator types the word at ``/dev/tty``."""
    if not confirm(grant.describe(), CONFIRM_WORD):
        raise LLMCrossreviewError("Not granted; nothing was changed.")
    record = {
        "schema": SCHEMA,
        "id": grant.id,
        "items": list(grant.items),
        "sends": grant.sends,
        "expires_at": grant.expires_at,
        "created_at": grant.created_at,
        "check_in_after": grant.check_in_after,
        "max_rounds": grant.max_rounds,
        "terms": dict(grant.terms),
    }
    write_new(_grant_path(grant.id), dump_json(record))
    return grant


def _load(path: Path) -> Grant | None:
    try:
        data = load_json(path)
        schema = data.get("schema")
        if schema not in (1, 2, SCHEMA) or path.stem != data["id"]:
            return None
        sends, expires_at = data["sends"], data["expires_at"]
        # Only schema 2 may leave either open, and an open cap only on a permanent grant.
        if schema == 1 and (sends is None or expires_at is None):
            return None
        if sends is None and expires_at is not None:
            return None
        if sends is not None and (type(sends) is not int or sends < 1):
            return None
        if expires_at is not None:
            _parse_time(str(expires_at))
        if schema == SCHEMA:
            check_in_after, max_rounds = data["check_in_after"], data["max_rounds"]
            if not _limits_valid(check_in_after, max_rounds):
                return None
        else:  # made before round limits existed: the defaults narrow it
            check_in_after, max_rounds = DEFAULT_CHECK_IN_AFTER, DEFAULT_MAX_ROUNDS
        grant = Grant(
            id=str(data["id"]),
            items=tuple(str(item) for item in data["items"]),
            sends=sends,
            expires_at=None if expires_at is None else str(expires_at),
            created_at=str(data["created_at"]),
            terms=dict(data["terms"]),
            check_in_after=check_in_after,
            max_rounds=max_rounds,
        )
    except (LLMCrossreviewError, KeyError, TypeError, ValueError, AttributeError):
        return None  # a malformed grant grants nothing
    return grant


def active() -> list[Grant]:
    directory = grants_dir() / "active"
    if not directory.is_dir():
        return []
    found = [_load(path) for path in sorted(directory.glob("g*.json"))]
    return [grant for grant in found if grant is not None]


def used(grant_id: str) -> int:
    directory = _uses_dir(grant_id)
    if not directory.is_dir():
        return 0
    return sum(1 for path in directory.glob("use-*.json"))


def revoke(grant_id: str) -> None:
    path = _grant_path(grant_id)
    target = grants_dir() / "revoked" / f"{grant_id}-{secrets.token_hex(4)}.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.rename(path, target)
    except FileNotFoundError:
        raise LLMCrossreviewError(f"there is no active grant {grant_id}.") from None


def differences(grant: Grant, item: str, send_terms: Mapping[str, Any]) -> list[str]:
    """Why ``grant`` does not cover this send; empty when it does (uses aside)."""
    reasons = []
    if not grant.covers_item(item):
        reasons.append(f"it does not cover item {item}")
    if grant.expired():
        reasons.append(f"it expired at {grant.expires_at}")
    for key in sorted(set(grant.terms) | set(send_terms)):
        if grant.terms.get(key) != send_terms.get(key):
            reasons.append(
                f"{key} differs (grant: {grant.terms.get(key)!r}; this send: "
                f"{send_terms.get(key)!r})"
            )
    return reasons


def round_gate(grant: Grant, round_: int, confirmed_round: int | None) -> tuple[str | None, str]:
    """``(reason, note)``: why ``grant`` does not cover round ``round_``, or None and a note.

    The note is empty within the check-in point, and names the limit a confirmed round passed.
    """
    if round_ <= grant.check_in_after:
        return None, ""
    if round_ > grant.max_rounds:
        limit = f"cap {grant.max_rounds}"
        why = (
            f"round {round_} is past the cap of {grant.max_rounds} round"
            f"{'' if grant.max_rounds == 1 else 's'} per cycle: ask the user in chat about this "
            "round"
        )
    else:
        limit = f"check-in {grant.check_in_after}"
        why = (
            f"round {round_} is past the check-in point ({grant.check_in_after}): ask the user "
            f'in chat (one "continue" covers rounds up to {grant.max_rounds})'
        )
    if confirmed_round == round_:
        return None, f"round {round_} past {limit}, confirmed in chat"
    return f"{why}; if they confirm, send again with --confirmed-round {round_}", ""


def round_report(round_: int, confirmed_round: int | None, clone: str) -> list[str]:
    """What each active grant for ``clone`` says about round ``round_``; for a dry run."""
    lines = []
    for grant in active():
        if grant.terms.get("clone") != clone:
            continue
        why, note = round_gate(grant, round_, confirmed_round)
        if why is not None:
            lines.append(f"grant {grant.id}: {why}")
        elif note:
            lines.append(f"grant {grant.id}: {note}")
        else:
            lines.append(
                f"grant {grant.id}: round {round_} is within the check-in point "
                f"({grant.check_in_after}; cap {grant.max_rounds})"
            )
    return lines


def use(
    *,
    item: str,
    action_id: str,
    send_terms: Mapping[str, Any],
    verification: str,
    same_model: bool,
    round_: int,
    confirmed_round: int | None,
) -> tuple[str | None, list[str]]:
    """Claim one send from a grant that covers it.

    Returns ``(approved_by, [])`` on success, or ``(None, reasons)``: why each grant that names
    this clone did not cover the send, so the operator can see what to change.
    """
    reasons: list[str] = []
    candidates = [g for g in active() if g.terms.get("clone") == send_terms.get("clone")]
    if not candidates:
        return None, []
    if same_model:
        return None, ["a standing grant never covers a same-model review"]
    if verification not in COVERED_VERIFICATION:
        return None, [f"a standing grant never covers a request that is {verification}"]
    for grant in candidates:
        why = differences(grant, item, send_terms)
        past, note = round_gate(grant, round_, confirmed_round)
        if past is not None:
            why.append(past)
        if why:
            reasons.append(f"grant {grant.id}: " + "; ".join(why))
            continue
        uses = _uses_dir(grant.id)
        numbers = itertools.count(1) if grant.sends is None else range(1, grant.sends + 1)
        for number in numbers:
            record = {"grant": grant.id, "item": item, "action": action_id, "at": now()}
            try:
                write_new(uses / f"use-{number}.json", dump_json(record))
            except FileExistsError:
                continue
            extra = f"; {note}" if note else ""
            return f"standing grant {grant.id} (send {number} of {grant.sends_text}{extra})", []
        reasons.append(f"grant {grant.id}: all {grant.sends} sends are used")
    return None, reasons
