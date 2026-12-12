"""`.llmcrossreview.toml`: parsing and validation into frozen dataclasses.

Unknown keys are errors, reported with their dotted path. Nothing here assumes a language:
gates are argument arrays the project declares, and presets (``llmcrossreview init``) only seed
the file.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import PurePosixPath
import re
import tomllib
from typing import Any

from . import __version__
from .errors import LLMCrossreviewError

CONFIG_FILE = ".llmcrossreview.toml"
ADAPTERS = ("claude", "codex")
SAME_MODEL_MODES = ("refuse", "allow-labelled")
SPEC_PROVIDERS = ("csv", "brief")

# Item ids end up in file names, so whatever the project pattern says, they must also be this.
SAFE_ITEM_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}")
SAFE_SECTION_ID = re.compile(r"[a-z][a-z0-9_-]{0,39}")
SAFE_GATE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
SAFE_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,99}")
SAFE_EFFORT = re.compile(r"[a-z]{1,20}")
GLOB_CHARS = frozenset("*?[]{}")

REQUIRED_COLUMNS = ("id", "title", "description", "acceptance")
OPTIONAL_COLUMNS = ("status", "depends", "references", "group", "builder", "reviewer")
DECISION_COLUMNS = {
    "id": "Decision ID",
    "text": "Decision",
    "status": "Status",
    "rationale": "Rationale",
}


@dataclass(frozen=True)
class AuthorSection:
    id: str
    heading: str
    from_round: int = 1
    guidance: str = ""


DEFAULT_AUTHOR_SECTIONS: tuple[AuthorSection, ...] = (
    AuthorSection(
        "decisions",
        "Deliberate choices / out of scope",
        guidance="Each non-obvious call and why; deviations; rejected alternatives; deferred "
        "boundaries and who owns them; what cannot be verified offline.",
    ),
    AuthorSection(
        "risks",
        "Risk areas to pressure-test",
        guidance="Where this is most likely wrong, as claims a reviewer can falsify, and how "
        "you checked each.",
    ),
    AuthorSection(
        "dispositions",
        "Prior findings and remediation",
        from_round=2,
        guidance="Every prior blocker and its disposition: fixed (with the test that fails "
        "without the fix), disputed with evidence, or moved to a named follow-up.",
    ),
)


@dataclass(frozen=True)
class GateCondition:
    path_exists: str


@dataclass(frozen=True)
class Gate:
    name: str
    run: tuple[str, ...]
    timeout_s: int = 3600
    env: tuple[tuple[str, str], ...] = ()
    cwd: str | None = None
    when: GateCondition | None = None

    def executable(self) -> dict[str, Any]:
        """Everything about this gate that decides what runs; the trust digest covers it."""
        return {
            "name": self.name,
            "run": list(self.run),
            "timeout_s": self.timeout_s,
            "env": [list(pair) for pair in self.env],
            "cwd": self.cwd,
            "when": None if self.when is None else {"path_exists": self.when.path_exists},
        }


@dataclass(frozen=True)
class SpecConfig:
    provider: str
    path: str | None = None  # csv: the backlog file
    dir: str | None = None  # brief: directory of <ID>.md files
    decisions_path: str | None = None
    id_pattern: str = SAFE_ITEM_ID.pattern
    decision_pattern: str = r"\bD\d+\b"
    decision_fields: tuple[str, ...] = ("references",)
    columns: tuple[tuple[str, str], ...] = ()
    decision_columns: tuple[tuple[str, str], ...] = tuple(DECISION_COLUMNS.items())
    status_values: tuple[str, ...] = ()

    def column(self, logical: str) -> str | None:
        return dict(self.columns).get(logical)

    def decision_column(self, logical: str) -> str:
        return dict(self.decision_columns)[logical]


@dataclass(frozen=True)
class CodexReviewer:
    """``[reviewer.codex]``. ``readable_ignored`` widens what the reviewer can read, so it is
    read from the pinned policy, shown at approval and bound into the approval id."""

    model: str | None = None
    effort: str | None = None
    timeout_s: int | None = None
    readable_ignored: tuple[str, ...] = ()


@dataclass(frozen=True)
class ClaudeReviewer:
    """``[reviewer.claude]``. The Claude reviewer reads only a snapshot of the tracked files,
    so there is nothing like ``readable_ignored`` to widen."""

    model: str | None = None
    effort: str | None = None
    timeout_s: int | None = None


@dataclass(frozen=True)
class Config:
    requires: str
    contract: str
    project_name: str
    base: str
    spec: SpecConfig
    builder: str | None = None
    reviewer: str | None = None
    same_model: str = "refuse"
    context_file: str | None = None
    conventions_files: tuple[str, ...] = ()
    author_sections: tuple[AuthorSection, ...] = DEFAULT_AUTHOR_SECTIONS
    artifacts_dir: str = ".llmcrossreview"
    gates: tuple[Gate, ...] = ()
    gates_none: bool = False
    watch_paths: tuple[str, ...] = ()
    codex: CodexReviewer = CodexReviewer()
    claude: ClaudeReviewer = ClaudeReviewer()
    post_approval_paths: tuple[str, ...] = ()
    raw: dict[str, Any] = field(default_factory=dict, compare=False, repr=False)

    def policy_files(self) -> tuple[str, ...]:
        files = [CONFIG_FILE]
        if self.context_file:
            files.append(self.context_file)
        files += list(self.conventions_files)
        return tuple(files)

    def section(self, section_id: str) -> AuthorSection | None:
        return next((s for s in self.author_sections if s.id == section_id), None)


# -- parsing helpers ----------------------------------------------------------------------


class _Table:
    """A TOML table that remembers which keys were read, so leftovers are errors."""

    def __init__(self, data: dict[str, Any], path: str) -> None:
        self.data = data
        self.path = path
        self.seen: set[str] = set()

    def _key(self, key: str) -> str:
        return f"{self.path}.{key}" if self.path else key

    def get(self, key: str, kind: type | tuple[type, ...], default: Any = None) -> Any:
        self.seen.add(key)
        if key not in self.data:
            return default
        value = self.data[key]
        # bool is an int subclass; never accept it where an int is meant.
        if isinstance(value, bool) and kind is int:
            raise LLMCrossreviewError(f"config: {self._key(key)} must be an integer.")
        if not isinstance(value, kind):
            names = kind.__name__ if isinstance(kind, type) else "/".join(k.__name__ for k in kind)
            raise LLMCrossreviewError(f"config: {self._key(key)} must be {names}.")
        return value

    def need(self, key: str, kind: type | tuple[type, ...]) -> Any:
        value = self.get(key, kind)
        if value is None:
            raise LLMCrossreviewError(f"config: {self._key(key)} is required.")
        return value

    def table(self, key: str) -> _Table:
        return _Table(self.get(key, dict, {}), self._key(key))

    def str_list(self, key: str) -> tuple[str, ...]:
        value = self.get(key, list, [])
        if not all(isinstance(item, str) for item in value):
            raise LLMCrossreviewError(f"config: {self._key(key)} must be a list of strings.")
        return tuple(value)

    def finish(self) -> None:
        unknown = sorted(set(self.data) - self.seen)
        if unknown:
            raise LLMCrossreviewError(
                "config: unknown key(s): " + ", ".join(self._key(key) for key in unknown)
            )


def _relative_path(value: str, where: str) -> str:
    path = PurePosixPath(value)
    if not value or path.is_absolute() or ".." in path.parts or "\\" in value:
        raise LLMCrossreviewError(
            f"config: {where} must be a relative path inside the repository: {value!r}"
        )
    return str(path)


def _regex(value: str, where: str) -> str:
    try:
        re.compile(value)
    except re.error as exc:
        raise LLMCrossreviewError(f"config: {where} is not a valid regex ({exc}).") from None
    return value


def _choice(value: str | None, allowed: tuple[str, ...], where: str) -> str | None:
    if value is not None and value not in allowed:
        raise LLMCrossreviewError(f"config: {where} must be one of {', '.join(allowed)}.")
    return value


# -- version ranges -----------------------------------------------------------------------

_COMPARATOR = re.compile(r"\s*(>=|<=|==|!=|>|<)\s*(\d+(?:\.\d+)*)\s*")


def _version_tuple(text: str) -> tuple[int, ...]:
    parts = [int(part) for part in text.split(".")]
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


def version_satisfies(version: str, spec: str) -> bool:
    current = _version_tuple(version)
    clauses = [clause for clause in spec.split(",")]
    if not clauses or any(not clause.strip() for clause in clauses):
        raise LLMCrossreviewError(f"config: requires {spec!r} is not a version range.")
    for clause in clauses:
        match = _COMPARATOR.fullmatch(clause)
        if match is None:
            raise LLMCrossreviewError(f"config: requires {spec!r} is not a version range.")
        op, bound_text = match.groups()
        bound = _version_tuple(bound_text)
        ok = {
            ">=": current >= bound,
            "<=": current <= bound,
            ">": current > bound,
            "<": current < bound,
            "==": current == bound,
            "!=": current != bound,
        }[op]
        if not ok:
            return False
    return True


# -- the parser ---------------------------------------------------------------------------


def parse_config(text: bytes | str, *, source: str = CONFIG_FILE) -> Config:
    if isinstance(text, bytes):
        try:
            text = text.decode("utf-8")
        except UnicodeDecodeError:
            raise LLMCrossreviewError(f"config: {source} is not UTF-8.") from None
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise LLMCrossreviewError(f"config: {source} is not valid TOML ({exc}).") from None

    top = _Table(data, "")
    requires = top.need("requires", str)
    if not version_satisfies(__version__, requires):
        raise LLMCrossreviewError(
            f"config: {source} requires llmcrossreview {requires}; this is {__version__}."
        )
    contract = top.need("contract", str)
    gates_none = top.get("gates_none", bool, False)

    project = top.table("project")
    project_name = project.need("name", str)
    base = project.need("base", str)
    if not base or base.startswith("-"):
        raise LLMCrossreviewError("config: project.base must name a revision.")
    project.finish()

    roles = top.table("roles")
    builder = _choice(roles.get("builder", str), ADAPTERS, "roles.builder")
    reviewer = _choice(roles.get("reviewer", str), ADAPTERS, "roles.reviewer")
    same_model = _choice(
        roles.get("same_model", str, "refuse"), SAME_MODEL_MODES, "roles.same_model"
    )
    roles.finish()

    review = top.table("review")
    context_file = review.get("context_file", str)
    if context_file is not None:
        context_file = _relative_path(context_file, "review.context_file")
    conventions = tuple(
        _relative_path(item, "review.conventions_files")
        for item in review.str_list("conventions_files")
    )
    raw_sections = review.get("author_sections", list, None)
    sections = DEFAULT_AUTHOR_SECTIONS
    if raw_sections is not None:
        sections = _author_sections(raw_sections)
    review.finish()

    artifacts = top.table("artifacts")
    artifacts_dir = _relative_path(
        artifacts.get("dir", str, ".llmcrossreview"), "artifacts.dir"
    ).rstrip("/")
    artifacts.finish()

    spec = _spec(top.table("spec"))

    gates = _gates(top.get("gates", list, []))
    if not gates and not gates_none:
        raise LLMCrossreviewError(
            "config: no [[gates]] are configured. Set gates_none = true to declare that on "
            "purpose; the request will say so."
        )
    if gates and gates_none:
        raise LLMCrossreviewError("config: gates_none = true but [[gates]] are configured.")

    policy = top.table("policy")
    watch_paths = tuple(
        _relative_path(item, "policy.watch_paths") for item in policy.str_list("watch_paths")
    )
    policy.finish()

    reviewer_tables = top.table("reviewer")
    codex = _codex_reviewer(reviewer_tables.table("codex"))
    claude = _claude_reviewer(reviewer_tables.table("claude"))
    reviewer_tables.finish()

    merge = top.table("merge")
    post_approval = tuple(
        _post_approval_path(item) for item in merge.str_list("post_approval_paths")
    )
    merge.finish()
    top.finish()

    config = Config(
        requires=requires,
        contract=contract,
        project_name=project_name,
        base=base,
        spec=spec,
        builder=builder,
        reviewer=reviewer,
        same_model=same_model or "refuse",
        context_file=context_file,
        conventions_files=conventions,
        author_sections=sections,
        artifacts_dir=artifacts_dir,
        gates=gates,
        gates_none=gates_none,
        watch_paths=watch_paths,
        codex=codex,
        claude=claude,
        post_approval_paths=post_approval,
        raw=data,
    )
    _check_post_approval(config)
    return config


def _model_settings(table: _Table, name: str) -> tuple[str | None, str | None, int | None]:
    model = table.get("model", str)
    if model is not None and not SAFE_MODEL.fullmatch(model):
        raise LLMCrossreviewError(f"config: reviewer.{name}.model is not a model name: {model!r}")
    effort = table.get("effort", str)
    if effort is not None and not SAFE_EFFORT.fullmatch(effort):
        raise LLMCrossreviewError(f"config: reviewer.{name}.effort is not an effort: {effort!r}")
    timeout_s = table.get("timeout_s", int)
    if timeout_s is not None and timeout_s < 1:
        raise LLMCrossreviewError(f"config: reviewer.{name}.timeout_s must be positive.")
    return model, effort, timeout_s


def _claude_reviewer(table: _Table) -> ClaudeReviewer:
    model, effort, timeout_s = _model_settings(table, "claude")
    table.finish()
    return ClaudeReviewer(model, effort, timeout_s)


def _codex_reviewer(table: _Table) -> CodexReviewer:
    model, effort, timeout_s = _model_settings(table, "codex")
    readable = []
    for item in table.str_list("readable_ignored"):
        path = _relative_path(item, "reviewer.codex.readable_ignored")
        if path == "." or PurePosixPath(path).parts[0] == ".git":
            raise LLMCrossreviewError(
                f"config: reviewer.codex.readable_ignored may not be {item!r}."
            )
        readable.append(path)
    table.finish()
    return CodexReviewer(model, effort, timeout_s, tuple(readable))


def _post_approval_path(value: str) -> str:
    """An exact file, or ``dir/`` for everything under a directory. No patterns: a broad one
    would quietly let unreviewed changes follow an approval."""
    if GLOB_CHARS & set(value):
        raise LLMCrossreviewError(
            f"config: merge.post_approval_paths takes exact paths or 'dir/', not {value!r}."
        )
    path = _relative_path(value, "merge.post_approval_paths")
    if path == ".":
        raise LLMCrossreviewError("config: merge.post_approval_paths may not be the whole tree.")
    return path + "/" if value.endswith("/") else path


def covers(entry: str, path: str) -> bool:
    """Whether a ``post_approval_paths`` entry covers a repository path."""
    return path.startswith(entry) if entry.endswith("/") else path == entry


def _check_post_approval(config: Config) -> None:
    """Nothing that decides the review, or what it was judged against, may change after it."""
    protected = [*config.policy_files(), *config.watch_paths]
    protected += [p for p in (config.spec.path, config.spec.decisions_path) if p]
    for entry in config.post_approval_paths:
        bad = [path for path in protected if covers(entry, path)]
        if config.spec.dir:
            inside = config.spec.dir + "/"
            if covers(entry, inside) or entry.startswith(inside):
                bad.append(inside)
        if bad:
            raise LLMCrossreviewError(
                f"config: merge.post_approval_paths entry {entry!r} covers {bad[0]!r}, which is "
                "policy, a watched path or the spec; it may not change after approval."
            )


def _author_sections(raw: list[Any]) -> tuple[AuthorSection, ...]:
    sections: list[AuthorSection] = []
    for index, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise LLMCrossreviewError(f"config: review.author_sections[{index}] must be a table.")
        table = _Table(entry, f"review.author_sections[{index}]")
        section_id = table.need("id", str)
        if not SAFE_SECTION_ID.fullmatch(section_id):
            raise LLMCrossreviewError(
                f"config: author section id {section_id!r} must match {SAFE_SECTION_ID.pattern}."
            )
        heading = table.need("heading", str).strip()
        if not heading or "\n" in heading:
            raise LLMCrossreviewError(f"config: author section {section_id!r} needs a heading.")
        from_round = table.get("from_round", int, 1)
        if from_round < 1:
            raise LLMCrossreviewError(f"config: author section {section_id!r} from_round < 1.")
        guidance = table.get("guidance", str, "")
        if "-->" in guidance:
            raise LLMCrossreviewError(f"config: author section {section_id!r} guidance has '-->'.")
        table.finish()
        if any(existing.id == section_id for existing in sections):
            raise LLMCrossreviewError(f"config: duplicate author section id {section_id!r}.")
        sections.append(AuthorSection(section_id, heading, from_round, guidance))
    if not sections:
        raise LLMCrossreviewError("config: review.author_sections is empty.")
    return tuple(sections)


def _spec(table: _Table) -> SpecConfig:
    provider = _choice(table.need("provider", str), SPEC_PROVIDERS, "spec.provider")
    path = table.get("path", str)
    directory = table.get("dir", str)
    decisions_path = table.get("decisions_path", str)
    id_pattern = _regex(table.get("id_pattern", str, SAFE_ITEM_ID.pattern), "spec.id_pattern")
    decision_pattern = _regex(
        table.get("decision_pattern", str, r"\bD\d+\b"), "spec.decision_pattern"
    )
    decision_fields = table.str_list("decision_fields") or ("references",)

    columns_table = table.table("columns")
    columns: dict[str, str] = {}
    for logical in REQUIRED_COLUMNS + OPTIONAL_COLUMNS:
        value = columns_table.get(logical, str)
        if value is not None:
            columns[logical] = value
    columns_table.finish()

    decision_table = table.table("decision_columns")
    decision_columns = dict(DECISION_COLUMNS)
    for logical in DECISION_COLUMNS:
        value = decision_table.get(logical, str)
        if value is not None:
            decision_columns[logical] = value
    decision_table.finish()

    vocab = table.table("vocabularies")
    status_values = vocab.str_list("status")
    vocab.finish()
    table.finish()

    if provider == "csv":
        if path is None:
            raise LLMCrossreviewError("config: spec.path is required for the csv provider.")
        if directory is not None:
            raise LLMCrossreviewError("config: spec.dir is only for the brief provider.")
        missing = [name for name in REQUIRED_COLUMNS if name not in columns]
        if missing:
            raise LLMCrossreviewError(
                "config: [spec.columns] must map " + ", ".join(missing) + " for the csv provider."
            )
        unknown_fields = [
            name for name in decision_fields if name not in REQUIRED_COLUMNS + OPTIONAL_COLUMNS
        ]
        if unknown_fields:
            raise LLMCrossreviewError(
                "config: spec.decision_fields names unknown column(s): " + ", ".join(unknown_fields)
            )
        path = _relative_path(path, "spec.path")
    else:
        if directory is None:
            raise LLMCrossreviewError("config: spec.dir is required for the brief provider.")
        if path is not None or columns:
            raise LLMCrossreviewError(
                "config: spec.path and [spec.columns] are only for the csv provider."
            )
        directory = _relative_path(directory, "spec.dir")
    if decisions_path is not None:
        decisions_path = _relative_path(decisions_path, "spec.decisions_path")

    return SpecConfig(
        provider=provider or "csv",
        path=path,
        dir=directory,
        decisions_path=decisions_path,
        id_pattern=id_pattern,
        decision_pattern=decision_pattern,
        decision_fields=decision_fields,
        columns=tuple(columns.items()),
        decision_columns=tuple(decision_columns.items()),
        status_values=status_values,
    )


def _gates(raw: list[Any]) -> tuple[Gate, ...]:
    gates: list[Gate] = []
    for index, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise LLMCrossreviewError(f"config: gates[{index}] must be a table.")
        table = _Table(entry, f"gates[{index}]")
        name = table.need("name", str)
        if not SAFE_GATE_NAME.fullmatch(name):
            raise LLMCrossreviewError(f"config: gate name {name!r} must match a simple name.")
        run = table.need("run", list)
        if not run or not all(isinstance(arg, str) and arg != "" for arg in run):
            raise LLMCrossreviewError(
                f"config: gates[{index}].run must be a non-empty array of non-empty strings "
                "(an argument array, never a shell string)."
            )
        timeout_s = table.get("timeout_s", int, 3600)
        if timeout_s < 1:
            raise LLMCrossreviewError(f"config: gates[{index}].timeout_s must be positive.")
        env_raw = table.get("env", dict, {})
        if not all(isinstance(k, str) and isinstance(v, str) for k, v in env_raw.items()):
            raise LLMCrossreviewError(f"config: gates[{index}].env values must be strings.")
        cwd = table.get("cwd", str)
        if cwd is not None:
            cwd = _relative_path(cwd, f"gates[{index}].cwd")
        when_raw = table.get("when", dict)
        when = None
        if when_raw is not None:
            when_table = _Table(when_raw, f"gates[{index}].when")
            when = GateCondition(
                _relative_path(when_table.need("path_exists", str), f"gates[{index}].when")
            )
            when_table.finish()
        table.finish()
        if any(gate.name == name for gate in gates):
            raise LLMCrossreviewError(f"config: duplicate gate name {name!r}.")
        gates.append(
            Gate(
                name=name,
                run=tuple(run),
                timeout_s=timeout_s,
                env=tuple(sorted(env_raw.items())),
                cwd=cwd,
                when=when,
            )
        )
    return tuple(gates)
