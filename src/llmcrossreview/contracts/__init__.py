"""Review contracts: versioned, immutable text a request embeds.

A released contract never changes; a change is a new version (``bounded-rounds@2``). Its
digest is recorded in every request and manifest, and a test pins it.

Templates name the models only through ``{builder_name}`` and ``{reviewer_name}``, and the
reviewer's evidence standard through ``{evidence_standard}`` and ``{reproduction}``.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
from importlib import resources
import re

from ..errors import LLMCrossreviewError

KNOWN = {"bounded-rounds@1": "bounded_rounds_1"}
PLACEHOLDER = re.compile(r"\{([a-z_]+)\}")
ALLOWED_PLACEHOLDERS = frozenset(
    {"builder_name", "reviewer_name", "evidence_standard", "reproduction", "late_round_verdict"}
)


@dataclass(frozen=True)
class Contract:
    id: str
    files: dict[str, str]
    digest: str

    def text(self, name: str) -> str:
        return self.files[name]

    def render(self, name: str, **values: str) -> str:
        template = self.files[name]
        needed = set(PLACEHOLDER.findall(template))
        missing = needed - set(values)
        if missing:
            raise LLMCrossreviewError(f"contract {name}: missing value(s) {sorted(missing)}.")
        return PLACEHOLDER.sub(lambda match: values[match.group(1)], template)

    def round_policy(self, round_number: int, **values: str) -> str:
        """The round's policy with the three scope tests appended, as in every round."""
        if round_number < 1:
            raise LLMCrossreviewError("review round must be at least 1.")
        name = (
            "round1.md" if round_number == 1 else "round2.md" if round_number == 2 else "round3.md"
        )
        return self.render(name, **values) + "\n\n" + self.render("scope_tests.md", **values)

    def output_format(self, round_number: int, **values: str) -> str:
        late = self.files["late_round_verdict.md"] if round_number >= 3 else ""
        return self.render("output_format.md", late_round_verdict=late, **values)

    def evidence_values(self, builder: str, reviewer: str) -> dict[str, str]:
        from ..roles import DISPLAY_NAMES

        values = {
            "builder_name": DISPLAY_NAMES[builder],
            "reviewer_name": DISPLAY_NAMES[reviewer],
            "evidence_standard": self.files[f"evidence_{reviewer}.md"],
            "reproduction": self.files[f"reproduction_{reviewer}.md"],
        }
        return values


def load(contract_id: str) -> Contract:
    package = KNOWN.get(contract_id)
    if package is None:
        raise LLMCrossreviewError(
            f"unknown contract {contract_id!r}; this version knows {', '.join(sorted(KNOWN))}."
        )
    root = resources.files(__package__).joinpath(package)
    files: dict[str, str] = {}
    hasher = hashlib.sha256()
    for entry in sorted(root.iterdir(), key=lambda e: e.name):
        if not entry.name.endswith(".md"):
            continue
        raw = entry.read_bytes()
        hasher.update(entry.name.encode() + b"\0" + hashlib.sha256(raw).digest())
        text = raw.decode("utf-8").rstrip("\n")
        unknown = set(PLACEHOLDER.findall(text)) - ALLOWED_PLACEHOLDERS
        if unknown:
            raise LLMCrossreviewError(f"contract file {entry.name} has unknown {sorted(unknown)}.")
        files[entry.name] = text
    return Contract(contract_id, files, hasher.hexdigest())
