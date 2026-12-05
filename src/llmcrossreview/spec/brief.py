"""Markdown briefs with free-form item ids.

A brief is ``<spec.dir>/<ID>.md`` at HEAD, optionally opening with TOML front matter between
``+++`` lines (``title``, ``builder``, ``reviewer``). ``--brief PATH`` outside the repository is
read from disk, hashed and embedded, and labelled as not version-controlled.
"""

from __future__ import annotations

from pathlib import Path
import re
import tomllib

from ..config import ADAPTERS, Config
from ..errors import LLMCrossreviewError
from ..gitx import Git
from ..policy import sha256
from . import Item
from .csv_backlog import _decisions

FRONT_MATTER_KEYS = ("title", "builder", "reviewer")


def _split(text: str, where: str) -> tuple[dict[str, str], str]:
    if not text.startswith("+++\n"):
        return {}, text
    end = text.find("\n+++\n", 3)
    if end == -1:
        raise LLMCrossreviewError(f"{where}: front matter opened with +++ is never closed.")
    try:
        data = tomllib.loads(text[4 : end + 1])
    except tomllib.TOMLDecodeError as exc:
        raise LLMCrossreviewError(f"{where}: front matter is not valid TOML ({exc}).") from None
    unknown = sorted(set(data) - set(FRONT_MATTER_KEYS))
    if unknown:
        raise LLMCrossreviewError(f"{where}: unknown front matter key(s): {', '.join(unknown)}.")
    for key, value in data.items():
        if not isinstance(value, str):
            raise LLMCrossreviewError(f"{where}: front matter {key} must be a string.")
    for role in ("builder", "reviewer"):
        if role in data and data[role] not in ADAPTERS:
            raise LLMCrossreviewError(
                f"{where}: front matter {role} must be one of {', '.join(ADAPTERS)}."
            )
    return data, text[end + 5 :]


def _title(meta: dict[str, str], body: str, item_id: str) -> str:
    if "title" in meta:
        return meta["title"]
    match = re.search(r"^#\s+(.+)$", body, re.MULTILINE)
    return match.group(1).strip() if match else item_id


def _quote(body: str) -> str:
    """Quote the brief so its own headings cannot pose as sections of the request."""
    return "\n".join(f"> {line}" if line else ">" for line in body.split("\n"))


def _inside(git: Git, path: Path) -> str | None:
    try:
        return path.resolve().relative_to(git.root.resolve()).as_posix()
    except ValueError:
        return None


def load(
    git: Git,
    config: Config,
    item_id: str,
    commit: str,
    *,
    brief_path: Path | None,
    required: bool,
) -> Item | None:
    external = False
    if brief_path is not None:
        relative = _inside(git, brief_path)
        if relative is None:
            try:
                data = brief_path.read_bytes()
            except OSError as exc:
                raise LLMCrossreviewError(
                    f"cannot read --brief {brief_path}: {exc.strerror}."
                ) from None
            external = True
            where = str(brief_path)
        else:
            where = relative
            data = git.read_at(commit, relative)
    else:
        assert config.spec.dir is not None
        where = f"{config.spec.dir}/{item_id}.md"
        data = git.read_at(commit, where)

    if data is None:
        if required:
            raise LLMCrossreviewError(
                f"there is no brief for {item_id} at HEAD ({where}). Commit it, or pass --brief."
            )
        return None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise LLMCrossreviewError(f"{where} is not UTF-8.") from None
    meta, body = _split(text, where)
    body = body.strip("\n")
    digest = sha256(data)
    if external:
        source = f"a brief outside the repository (not version-controlled), SHA-256 `{digest}`"
        header = f"From {source}:"
    else:
        source = f"`{where}`"
        header = f"From `{where}` at HEAD:"
    decisions, missing = _decisions(git, config, commit, body)
    return Item(
        id=item_id,
        title=_title(meta, body, item_id),
        source=source,
        spec_markdown=f"{header}\n\n{_quote(body)}",
        acceptance=body,
        builder=meta.get("builder"),
        reviewer=meta.get("reviewer"),
        role_source="item (brief front matter)",
        decisions=decisions,
        missing_decisions=missing,
        spec_sha256=digest,
        external=external,
    )
