"""Starting configs for `llmcrossreview init`. A preset only seeds the file; nothing detects
the language at run time."""

from __future__ import annotations

HEAD = """\
requires = ">=0.1,<0.2"
contract = "bounded-rounds@1"

[project]
name = "{name}"
base = "{base}"

[roles]
builder = "{builder}"
reviewer = "{reviewer}"
same_model = "refuse"

[review]
# context_file = "docs/PROJECT_CONTEXT.md"
# conventions_files = ["docs/review/conventions.md"]

[[review.author_sections]]
id = "decisions"
heading = "Deliberate choices / out of scope"

[[review.author_sections]]
id = "risks"
heading = "Risk areas to pressure-test"

[[review.author_sections]]
id = "dispositions"
heading = "Prior findings and remediation"
from_round = 2

[artifacts]
dir = ".llmcrossreview"
"""

SPEC_CSV = """
[spec]
provider = "csv"
path = "docs/backlog/backlog.csv"
# decisions_path = "docs/backlog/decisions.csv"
id_pattern = '[A-Z][A-Z0-9]*-[0-9]{3,4}'
decision_pattern = '\\bD\\d+\\b'

[spec.columns]
id = "ID"
title = "Task"
description = "Description"
acceptance = "Acceptance Criteria"
status = "Status"
depends = "Dependency"
references = "Reference"
"""

SPEC_BRIEF = """
[spec]
provider = "brief"
dir = "docs/briefs"
"""

GATES = {
    "python": """
[[gates]]
name = "lint"
run = ["uv", "run", "ruff", "check", "."]
timeout_s = 300

[[gates]]
name = "test"
run = ["uv", "run", "pytest", "-q"]
timeout_s = 1800
""",
    "node": """
[[gates]]
name = "test"
run = ["npm", "test"]
timeout_s = 1800
""",
    "blank": """
# No gates yet. Add [[gates]] entries (argument arrays, never shell strings) and remove this.
gates_none = true
""",
}

POLICY = {
    "python": '\n[policy]\nwatch_paths = ["pyproject.toml", "Makefile"]\n',
    "node": '\n[policy]\nwatch_paths = ["package.json", "Makefile"]\n',
    "blank": "\n[policy]\nwatch_paths = []\n",
}


def render(*, preset: str, spec: str, name: str, base: str, builder: str, reviewer: str) -> str:
    gates = GATES[preset]
    head = HEAD.format(name=name, base=base, builder=builder, reviewer=reviewer)
    if preset == "blank":
        # gates_none is a top-level key, so it must come before the first table.
        head = head.replace(
            'contract = "bounded-rounds@1"\n', 'contract = "bounded-rounds@1"\ngates_none = true\n'
        )
        gates = ""
    spec_text = SPEC_CSV if spec == "csv" else SPEC_BRIEF
    return head + spec_text + gates + POLICY[preset]
