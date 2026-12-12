"""Whether a reply counts as a review. Fail closed: anything unexpected is not a review.

The reply must open with the three fixed lines (the reviewed commit, the verdict, the
request's end marker) and contradict none of them; the run must have completed normally using
only the allowed tools, with the whole request delivered; and what was reviewed must not have
changed while it ran.

**Accepting proves that a review ran, not that it was good.**

Delivery: the request goes to the reviewer as its prompt, byte for byte, so there is no file
read to check. That the CLI puts all of it into the model's input is a host fact
(``probes/codex_exec.py``; for Claude, also every preflight). Per run, the digest of the bytes
written to the reviewer must match the manifest, the end marker must come back, and the
reported input tokens must be at least ``MIN_TOKENS_PER_BYTE`` of the request. That last one
is a weak backstop: the count is summed over every model call, so a long run can pass it even
if the prompt had been cut.
"""

from __future__ import annotations

from dataclasses import dataclass
import re

from .records import VERDICTS
from .reviewers.base import Transcript

ACCEPTED = "accepted"
REJECTED = "rejected"  # the run completed, but the reply or the run breaks a rule
FAILED = "failed"  # the CLI or the turn failed, or there is no reply
TIMEOUT = "timeout"
STALE = "stale"  # what was reviewed changed while the review ran
REFUSED = "refused-by-provider"
OUTCOMES = (ACCEPTED, REJECTED, FAILED, TIMEOUT, STALE, REFUSED)

# English and code run about 3 to 4 bytes a token; 8 leaves a wide margin.
MIN_TOKENS_PER_BYTE = 1 / 8

# A line that presents a verdict, however it is decorated: "**Verdict:** APPROVE", "> Verdict -".
_VERDICT_LINE = re.compile(r"^[\s>*_`#|\-]*(?:\d+[.)]\s*)?[*_`]*verdict[*_`]*\s*[:=][*_`\s]*(.*)$")
# A verdict stated anywhere, including mid-line and inside code fences.
_VERDICT_ANYWHERE = re.compile(
    r"verdict[*_`]*\s*[:=][*_`\s]*(approve|changes[\s_]+requested|insufficient[\s_]+evidence)",
)
# A second "Reviewed commit:" line. Anchored to the start of a line, so that a remediation
# reply may still mention the previously reviewed commit in its prose.
_REVIEWED_LINE = re.compile(
    r"^[\s>*_`#|\-]*(?:\d+[.)]\s*)?[*_`]*reviewed commit[*_`]*\s*[:=][*_`\s]*([0-9a-f]{7,64})"
)


@dataclass(frozen=True)
class Evaluation:
    outcome: str
    verdict: str | None
    reasons: tuple[str, ...]


def _normal(value: str) -> str:
    return " ".join(value.strip().strip("*_`.").replace("_", " ").split()).lower()


def check_reply(reply: str, *, head: str, nonce: str) -> tuple[str | None, list[str]]:
    """The fixed opening lines, and nothing elsewhere that contradicts them."""
    reasons: list[str] = []
    lines = [line.rstrip() for line in reply.split("\n")]
    lines += [""] * (3 - len(lines))
    if lines[0] != f"Reviewed commit: {head}":
        reasons.append(f"line 1 is not `Reviewed commit: {head}`")
    verdict = next((v for v in VERDICTS if lines[1] == f"Verdict: {v}"), None)
    if verdict is None:
        reasons.append("line 2 is not a `Verdict:` line with one of " + ", ".join(VERDICTS))
    if lines[2] != f"Request end marker: {nonce}":
        reasons.append("line 3 does not repeat the request's end marker")

    conflicting: list[int] = []
    other_commit: list[int] = []
    for number, line in enumerate(lines, start=1):
        lowered = line.lower()
        if number != 2 and verdict is not None:
            stated = [_normal(m.group(1)) for m in _VERDICT_ANYWHERE.finditer(lowered)]
            heading = _VERDICT_LINE.match(lowered)
            if heading and _normal(heading.group(1)):
                stated.append(_normal(heading.group(1)))
            if any(value != verdict.lower() for value in stated):
                conflicting.append(number)
        named = _REVIEWED_LINE.match(lowered)
        if named and named.group(1) != head:
            other_commit.append(number)
    if conflicting:
        reasons.append(f"a conflicting verdict appears on line(s) {conflicting[:5]}")
    if other_commit:
        reasons.append(f"another reviewed commit is named on line(s) {other_commit[:5]}")
    return verdict, reasons


def evaluate(
    transcript: Transcript,
    *,
    reply: str | None,
    returncode: int | None,
    timed_out: bool,
    stale: tuple[str, ...],
    head: str,
    nonce: str,
    request_bytes: int,
    request_sha256: str,
    delivered_sha256: str | None,
    inspection: str | None,
    reviewer: str = "the reviewer",
) -> Evaluation:
    """Classify one finished run.

    ``inspection`` is the adapter's reason for doubting the reviewer looked at this revision
    (``None`` when its transcript shows it did): what counts as evidence depends on its tools.
    """

    def done(outcome: str, *reasons: str) -> Evaluation:
        return Evaluation(outcome, None, tuple(reasons))

    if timed_out:
        return done(TIMEOUT, "the reviewer did not finish within the timeout")
    broken = returncode != 0 or transcript.turns_completed == 0 or not (reply or "").strip()
    if broken and transcript.provider_refusal:
        return done(
            REFUSED,
            f"the provider declined: {transcript.provider_refusal}",
            "not retried automatically",
        )
    if returncode != 0:
        detail = transcript.errors[-1][:300] if transcript.errors else "no error event"
        return done(FAILED, f"{reviewer} exited {returncode} ({detail})")
    if stale:
        return done(STALE, *stale)
    if not (reply or "").strip():
        return done(FAILED, "the reviewer produced no reply")
    assert reply is not None

    verdict, reasons = check_reply(reply, head=head, nonce=nonce)
    if transcript.malformed_lines:
        reasons.append(f"{transcript.malformed_lines} line(s) of the event stream are not events")
    if transcript.unknown_events:
        reasons.append(
            "unknown event type(s): " + ", ".join(sorted(set(transcript.unknown_events)))
        )
    if transcript.disallowed_items:
        reasons.append(
            "a tool or item outside the allowlist: " + ", ".join(transcript.disallowed_items)
        )
    if transcript.errors:
        reasons.append("the run reported an error: " + transcript.errors[0][:300])
    if transcript.turns_completed != 1:
        reasons.append(f"expected one completed turn, saw {transcript.turns_completed}")
    if transcript.infra_failure:
        reasons.append(transcript.infra_failure)
    reasons.extend(transcript.problems)
    if inspection is not None:
        reasons.append(inspection)
    if not transcript.messages or transcript.messages[-1] != reply:
        reasons.append("the saved reply is not the reviewer's last message")
    if delivered_sha256 != request_sha256:
        reasons.append("the bytes sent to the reviewer are not the pinned request")
    floor = int(request_bytes * MIN_TOKENS_PER_BYTE)
    if transcript.input_tokens is None or transcript.input_tokens < floor:
        reasons.append(
            f"the reported input tokens ({transcript.input_tokens}) are fewer than the "
            f"request needs (at least {floor:,}); it may not have been delivered in full"
        )
    if reasons:
        return Evaluation(REJECTED, None, tuple(reasons))
    return Evaluation(ACCEPTED, verdict, ())
