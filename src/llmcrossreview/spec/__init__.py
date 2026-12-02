"""Spec providers: where an item's authoritative spec comes from.

The spec is read at HEAD (that is what was built). It is also read at the policy ref, and when
the acceptance criteria, the brief or a cited decision differ, the request shows both, so a
branch that edits its own criteria cannot do so quietly.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from ..config import SAFE_ITEM_ID, Config
from ..errors import LLMCrossreviewError
from ..gitx import Git


@dataclass(frozen=True)
class Decision:
    id: str
    text: str
    status: str
    rationale: str

    def render(self) -> str:
        return f"**{self.id}** ({self.status}) — {self.text}\n> Rationale: {self.rationale}"


@dataclass(frozen=True)
class Item:
    id: str
    title: str
    source: str  # e.g. "`docs/backlog/backlog.csv` (the X row)"
    spec_markdown: str
    acceptance: str  # what is compared against the policy ref
    group: str | None = None
    status: str | None = None
    builder: str | None = None
    reviewer: str | None = None
    role_source: str = "item"
    decisions: tuple[Decision, ...] = ()
    missing_decisions: tuple[str, ...] = ()
    spec_sha256: str = ""
    external: bool = False


@dataclass(frozen=True)
class SpecView:
    """The item at HEAD, and what changed relative to the policy ref."""

    head: Item
    base: Item | None
    base_commit: str | None
    changes: tuple[str, ...] = field(default_factory=tuple)

    @property
    def new_on_branch(self) -> bool:
        return self.base_commit is not None and self.base is None


def check_item_id(item_id: str, pattern: str) -> str:
    import re

    item_id = item_id.strip()
    if not SAFE_ITEM_ID.fullmatch(item_id) or ".." in item_id:
        raise LLMCrossreviewError(
            f"item id {item_id!r} must be letters, digits, '.', '_' or '-' (it names files)."
        )
    if not re.fullmatch(pattern, item_id):
        raise LLMCrossreviewError(f"item id {item_id!r} does not match spec.id_pattern.")
    return item_id


def load_spec(
    git: Git,
    config: Config,
    item_id: str,
    *,
    head: str,
    policy_commit: str | None,
    brief_path: Path | None = None,
) -> SpecView:
    item_id = check_item_id(item_id, config.spec.id_pattern)
    if config.spec.provider == "csv":
        from . import csv_backlog as provider
    else:
        from . import brief as provider  # type: ignore[no-redef]

    if brief_path is not None and config.spec.provider != "brief":
        raise LLMCrossreviewError("--brief is only valid with the brief spec provider.")

    head_item = provider.load(git, config, item_id, head, brief_path=brief_path, required=True)
    assert head_item is not None
    if head_item.external or policy_commit is None:
        return SpecView(head_item, None, None)
    base_item = provider.load(git, config, item_id, policy_commit, brief_path=None, required=False)
    changes: list[str] = []
    if base_item is not None:
        if base_item.acceptance != head_item.acceptance:
            changes.append("acceptance criteria" if config.spec.provider == "csv" else "the brief")
        base_decisions = {d.id: d for d in base_item.decisions}
        for decision in head_item.decisions:
            before = base_decisions.get(decision.id)
            if before is not None and before != decision:
                changes.append(f"decision {decision.id}")
        if {d.id for d in base_item.decisions} != {d.id for d in head_item.decisions}:
            changes.append("the set of cited decisions")
    return SpecView(head_item, base_item, policy_commit, tuple(changes))


def list_ids(git: Git, config: Config, commit: str) -> list[str]:
    """Every item id the spec holds at ``commit``, in spec order.

    Briefs are ordered by file name, so name them to sort in the order they should be built
    (``M01-…``, ``M02-…``). Backlog rows keep their order in the CSV.
    """
    import re

    def valid(item_id: str) -> bool:
        return (
            bool(SAFE_ITEM_ID.fullmatch(item_id))
            and ".." not in item_id
            and re.fullmatch(config.spec.id_pattern, item_id) is not None
        )

    if config.spec.provider == "csv":
        from .csv_backlog import _rows

        assert config.spec.path is not None
        data = git.read_at(commit, config.spec.path)
        if data is None:
            return []
        id_column = dict(config.spec.columns)["id"]
        rows = _rows(data, config.spec.path, tuple(dict(config.spec.columns).values()))
        return [row[id_column] for row in rows if valid(row[id_column])]
    assert config.spec.dir is not None
    listed = git.run("ls-tree", "--name-only", f"{commit}:{config.spec.dir}", check=False)
    if listed.returncode != 0:
        return []
    names = sorted(line for line in listed.stdout.splitlines() if line.endswith(".md"))
    return [name[:-3] for name in names if valid(name[:-3])]
