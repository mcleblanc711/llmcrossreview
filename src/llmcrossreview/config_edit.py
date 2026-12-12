"""Change the roles and a reviewer's model in ``.llmcrossreview.toml``, keeping the rest.

The standard library reads TOML but does not write it, so this edits lines: it replaces or adds
``key = "value"`` in one table, or appends the table. The result is parsed again and refused
unless exactly the requested values changed, so a file this can't edit safely is left alone.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import json
import re

from .config import ADAPTERS, SAFE_EFFORT, SAFE_MODEL, Config, parse_config
from .errors import LLMCrossreviewError


@dataclass(frozen=True)
class RoleChange:
    builder: str | None = None
    reviewer: str | None = None
    model: str | None = None  # for the reviewer: the new one, or the configured one
    effort: str | None = None

    def empty(self) -> bool:
        return all(v is None for v in (self.builder, self.reviewer, self.model, self.effort))


def _header(table: str) -> re.Pattern[str]:
    parts = r"\s*\.\s*".join(re.escape(part) for part in table.split("."))
    return re.compile(rf"^\s*\[\s*{parts}\s*\]\s*(#.*)?$")


ANY_HEADER = re.compile(r"^\s*\[")


def set_values(text: str, table: str, values: dict[str, str]) -> str:
    """``text`` with ``key = "value"`` set in ``[table]`` for each item of ``values``."""
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    header = _header(table)
    start = next((i for i, line in enumerate(lines) if header.match(line)), None)
    if start is None:
        block = [f"[{table}]\n", *(f"{k} = {json.dumps(v)}\n" for k, v in values.items())]
        separator = ["\n"] if lines and lines[-1].strip() else []
        return "".join([*lines, *separator, *block])
    end = next((i for i in range(start + 1, len(lines)) if ANY_HEADER.match(lines[i])), len(lines))
    for key, value in values.items():
        line = f"{key} = {json.dumps(value)}\n"
        pattern = re.compile(rf"^\s*{re.escape(key)}\s*=")
        found = next((i for i in range(start + 1, end) if pattern.match(lines[i])), None)
        if found is not None:
            lines[found] = line
            continue
        last = max(
            (i for i in range(start, end) if lines[i].strip()),
            default=start,
        )
        lines.insert(last + 1, line)
        end += 1
    return "".join(lines)


def apply(text: str, change: RoleChange) -> tuple[str, Config, list[str]]:
    """The edited text, its parsed config, and what changed. Raises rather than guess."""
    if change.empty():
        raise LLMCrossreviewError(
            "nothing to change: give --builder, --reviewer, --model or --effort."
        )
    for role, value in (("builder", change.builder), ("reviewer", change.reviewer)):
        if value is not None and value not in ADAPTERS:
            raise LLMCrossreviewError(f"--{role} must be one of {', '.join(ADAPTERS)}.")
    if change.model is not None and not SAFE_MODEL.fullmatch(change.model):
        raise LLMCrossreviewError(f"{change.model!r} is not a model name.")
    if change.effort is not None and not SAFE_EFFORT.fullmatch(change.effort):
        raise LLMCrossreviewError(f"{change.effort!r} is not an effort level.")

    before = parse_config(text)
    builder = change.builder or before.builder
    reviewer = change.reviewer or before.reviewer
    if builder is not None and builder == reviewer and before.same_model == "refuse":
        raise LLMCrossreviewError(
            f"builder and reviewer would both be {builder}, which the policy refuses "
            '(roles.same_model = "refuse").'
        )
    if (change.model or change.effort) and reviewer is None:
        raise LLMCrossreviewError("set --reviewer too: no reviewer is configured to give a model.")

    edited = text
    roles = {k: v for k, v in (("builder", change.builder), ("reviewer", change.reviewer)) if v}
    if roles:
        edited = set_values(edited, "roles", roles)
    settings = {k: v for k, v in (("model", change.model), ("effort", change.effort)) if v}
    if settings:
        assert reviewer is not None
        edited = set_values(edited, f"reviewer.{reviewer}", settings)

    try:
        after = parse_config(edited)
    except LLMCrossreviewError as exc:
        raise LLMCrossreviewError(
            f"the edited config would not parse ({exc}); edit it by hand."
        ) from None
    expected = replace(before, builder=builder, reviewer=reviewer)
    if reviewer is not None and settings:
        table = getattr(before, reviewer)
        expected = replace(expected, **{reviewer: replace(table, **settings)})
    if after != expected:
        raise LLMCrossreviewError(
            "the config could not be edited safely (it may use dotted keys or inline tables "
            "for these settings); edit it by hand."
        )

    changes = []
    for role, old, new in (("builder", before.builder, builder),
                           ("reviewer", before.reviewer, reviewer)):  # fmt: skip
        if old != new:
            changes.append(f"[roles] {role}: {old or 'unset'} -> {new}")
    for key, value in settings.items():
        old = getattr(getattr(before, str(reviewer)), key)
        if old != value:
            changes.append(f"[reviewer.{reviewer}] {key}: {old or 'unset'} -> {value}")
    return edited, after, changes
