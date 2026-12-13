"""Builder and reviewer roles: which adapter plays each, and where that came from.

Precedence: run flags, then the item's declaration, then ``[roles]`` in the policy. A role that
no source sets is refused. So is a branch that changed its own item's declared roles relative
to the policy ref, unless a flag settles it. Builder identity is declared, not verified.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
import shutil

from .config import ADAPTERS, Config
from .errors import LLMCrossreviewError
from .gitx import Git
from .reviewers.base import Settings
from .spec import SpecView

DISPLAY_NAMES = {"claude": "Claude", "codex": "Codex"}


@dataclass(frozen=True)
class Role:
    adapter: str
    source: str

    @property
    def name(self) -> str:
        return DISPLAY_NAMES[self.adapter]


@dataclass(frozen=True)
class Roles:
    builder: Role
    reviewer: Role

    @property
    def same_model(self) -> bool:
        return self.builder.adapter == self.reviewer.adapter

    @property
    def pair(self) -> str:
        return f"{self.builder.adapter}-{self.reviewer.adapter}"


def _pick(
    role: str,
    flag: str | None,
    spec: SpecView,
    configured: str | None,
) -> Role:
    if flag is not None:
        if flag not in ADAPTERS:
            raise LLMCrossreviewError(f"--{role} must be one of {', '.join(ADAPTERS)}.")
        return Role(flag, f"flag --{role}")
    declared = getattr(spec.head, role)
    if spec.base is not None:
        before = getattr(spec.base, role)
        if before != declared:
            raise LLMCrossreviewError(
                f"This branch changed the item's declared {role} from {before or 'unset'} to "
                f"{declared or 'unset'}. A branch may not pick its own {role}; pass --{role} "
                "explicitly."
            )
    if declared is not None:
        if declared not in ADAPTERS:
            raise LLMCrossreviewError(
                f"the item declares {role} {declared!r}; it must be one of {', '.join(ADAPTERS)}."
            )
        return Role(declared, spec.head.role_source)
    if configured is not None:
        return Role(configured, "config [roles]")
    raise LLMCrossreviewError(
        f"No {role} is set: not by --{role}, the item, or [roles] in the policy config."
    )


def resolve(
    config: Config,
    spec: SpecView,
    *,
    builder: str | None,
    reviewer: str | None,
    allow_same_model: bool,
) -> Roles:
    roles = Roles(
        _pick("builder", builder, spec, config.builder),
        _pick("reviewer", reviewer, spec, config.reviewer),
    )
    if roles.same_model:
        if config.same_model != "allow-labelled":
            raise LLMCrossreviewError(
                f"Builder and reviewer are both {roles.builder.adapter}. The policy refuses a "
                'same-model review (roles.same_model = "refuse").'
            )
        if not allow_same_model:
            raise LLMCrossreviewError(
                f"Builder and reviewer are both {roles.builder.adapter}. The policy allows a "
                "labelled same-model review, but only with --allow-same-model."
            )
    return roles


# -- the reviewer's settings, for `roles` -------------------------------------------------


@dataclass(frozen=True)
class ReviewerSetup:
    adapter: str
    settings: Settings | None
    problem: str | None  # why a send could not be made with these settings now


def reviewer_setup(config: Config, adapter: str) -> ReviewerSetup:
    """What a send to this reviewer would use, and where each value comes from. Runs nothing."""
    from .reviewers import claude, codex

    try:
        if adapter == codex.NAME:
            settings = codex.resolve_settings(config.codex, codex.codex_home())
        else:
            settings = claude.resolve_settings(config.claude, claude.config_dir())
    except LLMCrossreviewError as exc:
        return ReviewerSetup(adapter, None, str(exc))
    return ReviewerSetup(adapter, settings, None)


def check_reviewer(git: Git, config: Config, adapter: str, head: str) -> tuple[str, ...]:
    """The reviewer's free checks, without a request: what `review run` would verify first."""
    from .reviewers import claude, codex

    if adapter == codex.NAME:
        codex.require_no_project_config(git.root)
        version = codex.require_verified_version()
        return (f"codex {version} is a verified version",)
    settings = claude.resolve_settings(config.claude, claude.config_dir())
    found = claude.preflight(git, settings, head=head, artifacts_dir=config.artifacts_dir)
    model = found.settings.model
    resolved = f"{settings.model!r} resolves to {model}" if model != settings.model else model
    effort = f", effort {settings.effort}" if settings.effort else ""
    # The preflight's last line names the model too; say it once, with the alias.
    return (*found.checks[:-1], f"model {resolved}{effort}")


# -- the builder's side of the loop ---------------------------------------------------------

SKILL = "milestone-review"
SKILL_SOURCE = "integrations/claude/skills/milestone-review"
# Codex runs a command outside its sandbox when a rule allows its prefix (`review run` writes
# the records under .git and the approval state, and its reviewer needs the network). The
# rule is this exact prefix: `approve`, `grant` and `trust` stay sandboxed.
CODEX_RULE = 'prefix_rule(pattern=["llmcrossreview", "review", "run"], decision="allow")'
_CODEX_RULE = re.compile(
    r'prefix_rule\(\s*pattern\s*=\s*\[\s*"llmcrossreview"\s*,\s*"review"\s*,\s*"run"\s*\]\s*,'
    r'\s*decision\s*=\s*"allow"\s*\)'
)


def _home_relative(path: Path) -> str:
    try:
        return f"~/{path.relative_to(Path.home())}"
    except ValueError:
        return str(path)


def check_builder(adapter: str) -> list[tuple[bool, str]]:
    """Whether this builder can drive the loop on its own: (ready, what) for each part. Free."""
    from .reviewers import claude, codex

    if adapter == "claude":
        places = [claude.config_dir() / "skills"]
    else:
        places = [Path.home() / ".agents" / "skills", codex.codex_home() / "skills"]
    found = next((place for place in places if (place / SKILL / "SKILL.md").is_file()), None)
    shown = " or ".join(_home_relative(place) for place in places)
    checks = [
        (True, f"skill {SKILL} in {_home_relative(found)}")
        if found
        else (
            False,
            f"no {SKILL} skill in {shown}: link {SKILL_SOURCE} from your "
            f"llmcrossreview checkout there",
        )  # fmt: skip
    ]
    if adapter == "codex":
        rules = codex.codex_home() / "rules"
        with_rule = next(
            (
                path
                for path in sorted(rules.glob("*.rules"))
                if _CODEX_RULE.search(path.read_text(encoding="utf-8", errors="replace"))
            ),
            None,
        )
        checks.append(
            (
                True,
                f"`llmcrossreview review run` may leave the sandbox ({_home_relative(with_rule)})",
            )
            if with_rule
            else (
                False,
                f"Codex's sandbox refuses `review run`; add this line to "
                f"{_home_relative(rules / 'default.rules')}:  {CODEX_RULE}",
            )  # fmt: skip
        )
        on_path = shutil.which("llmcrossreview")
        checks.append(
            (True, f"llmcrossreview is on PATH ({_home_relative(Path(on_path))})")
            if on_path
            else (False, "llmcrossreview is not on PATH; the rule matches that name")
        )
    return checks
