"""A CSV backlog with a configurable column map, and an optional decisions CSV.

Columns, vocabularies and the id and decision patterns are config. Decision references are
found with the configured regex and matched whole against the decisions file's id column, so
``D100`` is ``D100`` (a two-digit pattern would silently stop at ``D99``).
"""

from __future__ import annotations

import csv
import io
from pathlib import Path
import re

from ..config import Config
from ..errors import LLMCrossreviewError
from ..gitx import Git
from ..policy import sha256
from . import Decision, Item


def _rows(data: bytes, path: str, required: tuple[str, ...]) -> list[dict[str, str]]:
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise LLMCrossreviewError(f"{path} is not UTF-8.") from None
    reader = csv.reader(io.StringIO(text, newline=""))
    try:
        header = next(reader)
    except StopIteration:
        raise LLMCrossreviewError(f"{path} is empty.") from None
    if len(set(header)) != len(header):
        raise LLMCrossreviewError(f"{path} has duplicate column names.")
    missing = [name for name in required if name not in header]
    if missing:
        raise LLMCrossreviewError(f"{path} has no column(s): {', '.join(missing)}.")
    rows = []
    for line_number, record in enumerate(reader, start=2):
        if not record or all(not cell.strip() for cell in record):
            continue
        if len(record) != len(header):
            raise LLMCrossreviewError(
                f"{path} line {line_number} has {len(record)} fields, expected {len(header)}."
            )
        rows.append(dict(zip(header, record, strict=True)))
    return rows


def status_cell_violation(before: bytes, after: bytes, config: Config, item_id: str) -> str | None:
    """None when the only difference between two versions of the backlog is the item's status
    cell; otherwise what else differs. Rows, order and columns must all be unchanged."""
    spec = config.spec
    status, id_column = spec.column("status"), spec.column("id")
    if status is None:
        return "no status column is mapped, so nothing in the backlog may change"
    tables = []
    for data in (before, after):
        try:
            text = data.decode("utf-8-sig")
            tables.append(list(csv.reader(io.StringIO(text, newline=""), strict=True)))
        except (UnicodeDecodeError, csv.Error):
            return "the backlog can't be parsed"
    old, new = tables
    if not old or not new or old[0] != new[0]:
        return "the columns changed"
    header = old[0]
    if status not in header or id_column not in header or len(set(header)) != len(header):
        return "the status or id column is missing or ambiguous"
    if len(old) != len(new):
        return "rows were added or removed"
    status_at, id_at = header.index(status), header.index(id_column)
    for number, (was, now) in enumerate(zip(old[1:], new[1:], strict=True), start=2):
        if was == now:
            continue
        is_item = len(was) == len(now) == len(header) and was[id_at] == now[id_at] == item_id
        if not is_item:
            return f"record {number} changed, and it is not the {item_id} row"
        differing = [header[i] for i in range(len(header)) if was[i] != now[i]]
        if differing != [status]:
            return f"{item_id} changed in {', '.join(differing)}, not only in {status}"
        if spec.status_values and now[status_at] not in spec.status_values:
            return f"{item_id} has status {now[status_at]!r}, not in the vocabulary"
    return None


def _decisions(
    git: Git, config: Config, commit: str, text: str
) -> tuple[tuple[Decision, ...], tuple[str, ...]]:
    spec = config.spec
    cited: list[str] = []
    for match in re.finditer(spec.decision_pattern, text):
        if match.group(0) not in cited:
            cited.append(match.group(0))
    if not cited or spec.decisions_path is None:
        return (), ()
    data = git.read_at(commit, spec.decisions_path)
    if data is None:
        return (), tuple(cited)
    columns = {
        logical: spec.decision_column(logical) for logical in ("id", "text", "status", "rationale")
    }
    rows = _rows(data, spec.decisions_path, tuple(columns.values()))
    by_id = {row[columns["id"]]: row for row in rows}
    found, missing = [], []
    for key in cited:
        row = by_id.get(key)
        if row is None:
            missing.append(key)
            continue
        found.append(
            Decision(key, row[columns["text"]], row[columns["status"]], row[columns["rationale"]])
        )
    return tuple(found), tuple(missing)


def load(
    git: Git,
    config: Config,
    item_id: str,
    commit: str,
    *,
    brief_path: Path | None,
    required: bool,
) -> Item | None:
    del brief_path
    spec = config.spec
    assert spec.path is not None
    data = git.read_at(commit, spec.path)
    if data is None:
        if required:
            raise LLMCrossreviewError(f"{spec.path} does not exist at {commit[:12]}.")
        return None
    columns = dict(spec.columns)
    rows = _rows(data, spec.path, tuple(columns.values()))
    id_column = columns["id"]
    seen: set[str] = set()
    for row in rows:
        if row[id_column] in seen:
            raise LLMCrossreviewError(f"{spec.path} has more than one row for {row[id_column]}.")
        seen.add(row[id_column])
    row = next((candidate for candidate in rows if candidate[id_column] == item_id), None)
    if row is None:
        if required:
            raise LLMCrossreviewError(
                f"{item_id} has no row in {spec.path} at HEAD. Add the row before requesting a "
                "review."
            )
        return None

    def cell(logical: str) -> str | None:
        name = columns.get(logical)
        return None if name is None else row[name]

    status = cell("status")
    if spec.status_values and status is not None and status not in spec.status_values:
        raise LLMCrossreviewError(f"{item_id} has status {status!r}, not in the vocabulary.")

    title, description, acceptance = cell("title"), cell("description"), cell("acceptance")
    lines = [
        f"From `{spec.path}` (the {item_id} row):",
        "",
        f"> **{title}.** {description}",
        f'> **Acceptance:** "{acceptance}"',
    ]
    depends, references = cell("depends"), cell("references")
    tail = []
    if "depends" in columns:
        tail.append(f"Depends on {depends or 'None'}.")
    if "references" in columns:
        tail.append(f"Reference: {references}")
    if tail:
        lines.append("> " + " ".join(tail))

    reference_text = " ".join(cell(name) or "" for name in spec.decision_fields)
    decisions, missing = _decisions(git, config, commit, reference_text)
    return Item(
        id=item_id,
        title=title or "",
        source=f"`{spec.path}` (the {item_id} row)",
        spec_markdown="\n".join(lines),
        acceptance=acceptance or "",
        group=cell("group"),
        status=status,
        builder=(cell("builder") or "").strip() or None,
        reviewer=(cell("reviewer") or "").strip() or None,
        role_source=f"item ({spec.path} row)",
        decisions=decisions,
        missing_decisions=missing,
        spec_sha256=sha256("\x1f".join(f"{key}={value}" for key, value in sorted(row.items()))),
    )
