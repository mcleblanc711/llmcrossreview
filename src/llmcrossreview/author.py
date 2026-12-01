"""The author file: the sections only the builder can write, kept apart from the request.

The old wrapper regenerated the request just before sending it and dropped the author's text.
Here that text lives in its own file, written once by ``author init`` and never overwritten,
and ``prepare`` copies it in. Each slot carries a unique unfilled marker, so the word "TODO" in
prose or in a diff never trips the check; only the marker does.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
from pathlib import Path
import re

from .config import Config
from .errors import LLMCrossreviewError
from .gates import artifacts_root
from .gitx import Git

HEADER = re.compile(r"<!-- llmcrossreview:author item=(\S+) cycle=(\d+) round=(\d+) -->")
SECTION = re.compile(r"<!-- llmcrossreview:section ([a-z][a-z0-9_-]*) -->")
UNFILLED_PREFIX = "<!-- LLMCROSSREVIEW:UNFILLED:"
UNFILLED = re.compile(r"<!-- LLMCROSSREVIEW:UNFILLED:([a-z][a-z0-9_-]*) -->")
GUIDANCE = re.compile(r"<!-- guidance:.*?-->\n?", re.DOTALL)
COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)


def unfilled_marker(section_id: str) -> str:
    return f"{UNFILLED_PREFIX}{section_id} -->"


@dataclass(frozen=True)
class AuthorFile:
    path: Path
    item: str
    cycle: int
    round: int
    sections: tuple[tuple[str, str], ...]  # (id, text as rendered), in config order
    unfilled: tuple[str, ...]  # only non-empty for a draft
    sha256: str

    def text(self, section_id: str) -> str:
        return dict(self.sections)[section_id]


def file_name(item: str, cycle: int, round_number: int) -> str:
    return f"{item}_c{cycle}_r{round_number}.md"


def applicable(config: Config, round_number: int) -> list[str]:
    return [s.id for s in config.author_sections if s.from_round <= round_number]


def init(git: Git, config: Config, item: str, *, cycle: int, round_number: int) -> Path:
    if cycle < 1 or round_number < 1:
        raise LLMCrossreviewError("cycle and round must be at least 1.")
    directory = artifacts_root(git, config) / "author"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / file_name(item, cycle, round_number)
    lines = [
        f"<!-- llmcrossreview:author item={item} cycle={cycle} round={round_number} -->",
        '<!-- Replace each LLMCROSSREVIEW:UNFILLED marker with your text. Write "none" if a',
        "     section genuinely has nothing. Keep the section marker lines as they are. -->",
        "",
    ]
    for section_id in applicable(config, round_number):
        section = config.section(section_id)
        assert section is not None
        lines.append(f"<!-- llmcrossreview:section {section.id} -->")
        guidance = f" {section.guidance}" if section.guidance else ""
        lines.append(f"<!-- guidance: {section.heading}.{guidance} -->")
        lines.append(unfilled_marker(section.id))
        lines.append("")
    try:
        with path.open("x", encoding="utf-8") as out:
            out.write("\n".join(lines))
    except FileExistsError:
        raise LLMCrossreviewError(
            f"{path.relative_to(git.root)} already exists. Edit it; it is never overwritten."
        ) from None
    return path


def parse(
    path: Path,
    config: Config,
    *,
    item: str | None = None,
    allow_unfilled: bool = False,
) -> AuthorFile:
    """Parse and check an author file. Refuses rather than guessing."""
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise LLMCrossreviewError(f"cannot read author file {path}: {exc.strerror}.") from None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise LLMCrossreviewError(f"author file {path} is not UTF-8.") from None

    lines = text.split("\n")
    first = next((index for index, line in enumerate(lines) if line.strip()), None)
    header = HEADER.fullmatch(lines[first].strip()) if first is not None else None
    if header is None:
        raise LLMCrossreviewError(
            f"author file {path.name} does not start with its llmcrossreview:author header. "
            "Create it with `llmcrossreview author init`."
        )
    file_item, cycle, round_number = header.group(1), int(header.group(2)), int(header.group(3))
    if item is not None and file_item != item:
        raise LLMCrossreviewError(f"author file {path.name} is for {file_item}, not {item}.")

    problems: list[str] = []
    order: list[str] = []
    bodies: dict[str, list[str]] = {}
    preamble: list[str] = []
    current: str | None = None
    for line in lines[first + 1 :]:
        match = SECTION.fullmatch(line.strip())
        if match is None and "llmcrossreview:section" in line:
            problems.append(f"malformed section marker: {line.strip()!r}")
            continue
        if match is not None:
            current = match.group(1)
            if current in bodies:
                problems.append(f"section {current!r} appears more than once")
                current = f"{current}#duplicate"
            order.append(current)
            bodies[current] = []
            continue
        (preamble if current is None else bodies[current]).append(line)

    if COMMENT.sub("", "\n".join(preamble)).strip():
        problems.append("there is text before the first section marker")

    expected = applicable(config, round_number)
    configured = {s.id for s in config.author_sections}
    present = [section_id for section_id in order if "#" not in section_id]
    for section_id in present:
        if section_id not in configured:
            problems.append(f"unknown section {section_id!r}")
        elif section_id not in expected:
            problems.append(f"section {section_id!r} does not apply to round {round_number}")
    for section_id in expected:
        if section_id not in present:
            problems.append(f"missing section {section_id!r}")

    unfilled = sorted(set(UNFILLED.findall(text)))
    if UNFILLED_PREFIX in text and not unfilled:
        unfilled = ["(malformed marker)"]
    if unfilled and not allow_unfilled:
        problems.append("unfilled section(s): " + ", ".join(unfilled))

    sections: list[tuple[str, str]] = []
    for section_id in expected:
        if section_id not in bodies:
            continue
        body = "\n".join(bodies[section_id])
        if not COMMENT.sub("", body).strip():
            if not allow_unfilled:
                problems.append(f"section {section_id!r} is empty")
        sections.append((section_id, GUIDANCE.sub("", body).strip("\n")))

    if problems:
        raise LLMCrossreviewError(f"author file {path.name}: " + "; ".join(problems) + ".")
    return AuthorFile(
        path=path,
        item=file_item,
        cycle=cycle,
        round=round_number,
        sections=tuple(sections),
        unfilled=tuple(unfilled),
        sha256=hashlib.sha256(raw).hexdigest(),
    )
