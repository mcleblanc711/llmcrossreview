"""The policy ref: where gates, roles, context, conventions and the column map are read from.

The policy ref (``project.base``, pinned to a full hash) is separate from the per-item diff
base, so stacked branches can diff against their parent while the rules still come from the
trusted branch. A branch that edits its own policy files does not change the policy it is
reviewed under; it gets those edits listed near the top of the request instead.

``--policy-from head`` is a labelled override. With no config at the policy ref it is the only
route, labelled ``BOOTSTRAP``.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path

from .config import CONFIG_FILE, Config, parse_config
from .errors import LLMCrossreviewError
from .gitx import Git

POLICY_SOURCES = ("base", "head")


@dataclass(frozen=True)
class Policy:
    config: Config
    source: str  # "base", "head", "bootstrap" or "file"
    ref_name: str
    ref_commit: str | None
    label: str | None
    config_bytes: bytes
    context: str | None
    conventions: tuple[tuple[str, str], ...]
    digest: str

    @property
    def labelled(self) -> bool:
        return self.label is not None


def sha256(data: bytes | str) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def executable_digest(config: Config) -> str:
    """Digest of everything executable. Trust is bound to it; any change revokes trust.

    ``project.base`` is included because it decides where every other policy value is read
    from: a branch that repointed it could otherwise choose its own gates.
    """
    material = {
        "scheme": 1,
        "base": config.base,
        "gates_none": config.gates_none,
        "gates": [gate.executable() for gate in config.gates],
    }
    return sha256(json.dumps(material, sort_keys=True, separators=(",", ":")))


def _policy_digest(
    source: str, config_bytes: bytes, texts: list[tuple[str, str]], ref_commit: str | None
) -> str:
    material = {
        "source": source,
        "ref_commit": ref_commit,
        "config": sha256(config_bytes),
        "files": [[path, sha256(text)] for path, text in texts],
    }
    return sha256(json.dumps(material, sort_keys=True, separators=(",", ":")))


def _text(data: bytes, path: str) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise LLMCrossreviewError(f"policy file {path} is not UTF-8.") from None


def _read_policy_texts(
    git: Git, commit: str, config: Config
) -> tuple[str | None, tuple[tuple[str, str], ...]]:
    def read(path: str) -> str:
        data = git.read_at(commit, path)
        if data is None:
            raise LLMCrossreviewError(
                f"policy file {path} is configured but does not exist at {commit[:12]}."
            )
        return _text(data, path)

    context = read(config.context_file) if config.context_file else None
    conventions = tuple((path, read(path)) for path in config.conventions_files)
    return context, conventions


def head_config(git: Git, head: str) -> Config | None:
    data = git.read_at(head, CONFIG_FILE)
    return None if data is None else parse_config(data, source=f"{CONFIG_FILE} at HEAD")


def load_policy(git: Git, *, head: str, policy_from: str = "base") -> Policy:
    """Resolve the policy ref from HEAD's config and read the policy there.

    The ref *name* comes from HEAD's ``project.base`` (that is how the tool learns which branch
    is trusted); the config at that ref must name the same ref, and a branch edit to the config
    file is surfaced as a policy change either way.
    """
    if policy_from not in POLICY_SOURCES:
        raise LLMCrossreviewError(f"--policy-from must be one of {', '.join(POLICY_SOURCES)}.")
    at_head = head_config(git, head)
    if at_head is None:
        raise LLMCrossreviewError(
            f"{CONFIG_FILE} is not committed at HEAD. Commit it (llmcrossreview init writes one)."
        )
    ref_name = at_head.base
    ref_commit = git.resolve_commit(ref_name, label="policy ref (project.base)")
    base_bytes = git.read_at(ref_commit, CONFIG_FILE)

    if policy_from == "head":
        config_bytes = git.read_at(head, CONFIG_FILE) or b""
        config = at_head
        commit = head
        if base_bytes is None:
            source, label = (
                "bootstrap",
                (
                    f"BOOTSTRAP: there is no {CONFIG_FILE} at the policy ref `{ref_name}`, so "
                    "the policy was read from this branch's HEAD."
                ),
            )
        else:
            source, label = (
                "head",
                (
                    "POLICY FROM HEAD: --policy-from head was given, so the policy was read from "
                    f"this branch's HEAD instead of the policy ref `{ref_name}`."
                ),
            )
    else:
        if base_bytes is None:
            raise LLMCrossreviewError(
                f"There is no {CONFIG_FILE} at the policy ref {ref_name} "
                f"({ref_commit[:12]}). Land the config there first, or run with "
                "--policy-from head, which labels the request BOOTSTRAP."
            )
        config_bytes = base_bytes
        config = parse_config(base_bytes, source=f"{CONFIG_FILE} at {ref_name}")
        if config.base != ref_name:
            raise LLMCrossreviewError(
                f"HEAD's project.base is {ref_name!r} but the config at that ref says "
                f"{config.base!r}. Fix project.base on the branch."
            )
        source, label, commit = "base", None, ref_commit

    return _assemble(git, config, config_bytes, source, ref_name, ref_commit, commit, label)


def _assemble(
    git: Git,
    config: Config,
    config_bytes: bytes,
    source: str,
    ref_name: str,
    ref_commit: str | None,
    commit: str,
    label: str | None,
) -> Policy:
    context, conventions = _read_policy_texts(git, commit, config)
    texts = ([(config.context_file, context)] if config.context_file and context else []) + list(
        conventions
    )
    return Policy(
        config=config,
        source=source,
        ref_name=ref_name,
        ref_commit=ref_commit,
        label=label,
        config_bytes=config_bytes,
        context=context,
        conventions=conventions,
        digest=_policy_digest(source, config_bytes, texts, commit),
    )


def load_pinned(
    git: Git,
    *,
    source: str,
    ref_name: str,
    ref_commit: str | None,
    head: str,
    digest: str,
    label: str | None,
) -> Policy:
    """Reread the policy a manifest pinned, by full hashes, and check its digest.

    Nothing is resolved by name here: the policy ref may have moved since ``prepare``, and the
    review must run under the rules the request was written under.
    """
    if source not in ("base", "head", "bootstrap"):
        raise LLMCrossreviewError(
            f"the request's policy source is {source!r}; only a policy read from git can be run."
        )
    if ref_commit is None:
        raise LLMCrossreviewError("the request pins no policy commit.")
    commit = ref_commit if source == "base" else head
    data = git.read_at(commit, CONFIG_FILE)
    if data is None:
        raise LLMCrossreviewError(f"there is no {CONFIG_FILE} at the pinned {commit[:12]}.")
    config = parse_config(data, source=f"{CONFIG_FILE} at {commit[:12]}")
    policy = _assemble(git, config, data, source, ref_name, ref_commit, commit, label)
    if policy.digest != digest:
        raise LLMCrossreviewError(
            "the policy read at the manifest's pins does not match the manifest's policy digest."
        )
    return policy


def load_policy_from_files(
    config_path: Path,
    *,
    context_path: Path | None = None,
    conventions_paths: tuple[Path, ...] = (),
) -> Policy:
    """A policy from files outside git, labelled as such. For library callers and tests."""
    config_bytes = config_path.read_bytes()
    config = parse_config(config_bytes, source=str(config_path))
    context = context_path.read_text(encoding="utf-8") if context_path else None
    conventions = tuple((path.name, path.read_text(encoding="utf-8")) for path in conventions_paths)
    texts = ([("context", context)] if context else []) + list(conventions)
    return Policy(
        config=config,
        source="file",
        ref_name=config.base,
        ref_commit=None,
        label=f"POLICY FROM FILE: the policy was read from {config_path.name}, not from git.",
        config_bytes=config_bytes,
        context=context,
        conventions=conventions,
        digest=_policy_digest("file", config_bytes, texts, None),
    )


def branch_policy_changes(git: Git, policy: Policy, head: str) -> list[str]:
    """Policy files and watched paths this branch changed, relative to the policy ref.

    Three-dot: only what the branch did since it left the policy ref, not what the ref gained
    since. Paths come from both the policy's config and HEAD's, so a branch that adds a new
    watched file or renames a conventions file is still caught.
    """
    if policy.ref_commit is None:
        return []
    paths = set(policy.config.policy_files()) | set(policy.config.watch_paths)
    at_head = head_config(git, head)
    if at_head is not None:
        paths |= set(at_head.policy_files()) | set(at_head.watch_paths)
    return git.changed_names(f"{policy.ref_commit}...{head}", *sorted(paths))
