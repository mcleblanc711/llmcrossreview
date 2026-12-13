"""Shared fixtures: real temporary git repositories, isolated from the user's configuration.

Every repository is synthetic. Git's global and system config are replaced, the trust store
lives under the test's temporary directory, and identity comes from the environment.
"""

from __future__ import annotations

from collections.abc import Iterator
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest

from llmcrossreview import approval, author, contracts, cycle, jobs, run, trust
from llmcrossreview.gitx import Git
from llmcrossreview.policy import load_policy
from llmcrossreview.records import APPROVE, ItemRecords, now
from llmcrossreview.request import PrepareOptions, PrepareResult, prepare

FAKE_CODEX = Path(__file__).resolve().parents[1] / "fakes" / "codex.py"
FAKE_CLAUDE = Path(__file__).resolve().parents[1] / "fakes" / "claude.py"
MODEL = "test-model"

BACKLOG = (
    "ID,Epic,Task,Description,Acceptance Criteria,Status,Dependency,Reference\n"
    'ABC-101,Core,Add greeting,"Print a greeting, once.",Prints hello exactly once.,'
    "Not Started,None,D7; D100\n"
    "ABC-102,Core,Add farewell,Print a farewell.,Prints bye.,Not Started,ABC-101,D99\n"
)

DECISIONS = """\
Decision ID,Decision,Status,Rationale
D7,Keep changes small.,Locked,Small changes review well.
D99,Two digits.,Locked,The last two-digit id.
D100,Three digits.,Locked,A pattern capped at two digits misses this.
D101,Another three.,Locked,Also three digits.
"""

CONTEXT = "A synthetic example project used by the tests.\n"
CONVENTIONS = "- **Example convention.** Every function returns a value.\n"

GATE_PASS = '[[gates]]\nname = "check"\nrun = ["sh", "-c", "test -f src/app.txt"]\n'


def config_text(
    *,
    gates: str = GATE_PASS,
    roles: str = 'builder = "claude"\nreviewer = "codex"\n',
    extra_top: str = "",
    review_extra: str = "",
    watch: str = '["Makefile"]',
) -> str:
    return f"""\
requires = ">=0.1,<0.2"
contract = "bounded-rounds@1"
{extra_top}
[project]
name = "example"
base = "main"

[roles]
{roles}
[review]
context_file = "docs/context.md"
conventions_files = ["docs/conventions.md"]
{review_extra}
[artifacts]
dir = ".llmcrossreview"

[spec]
provider = "csv"
path = "docs/backlog.csv"
decisions_path = "docs/decisions.csv"
id_pattern = '[A-Z][A-Z0-9]*-[0-9]{{3,4}}'
decision_pattern = '\\bD\\d+\\b'

[spec.columns]
id = "ID"
title = "Task"
description = "Description"
acceptance = "Acceptance Criteria"
status = "Status"
depends = "Dependency"
references = "Reference"
group = "Epic"

{gates}
[policy]
watch_paths = {watch}
"""


class Repo:
    def __init__(self, root: Path) -> None:
        self.root = root

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=self.root, check=True, capture_output=True, text=True
        ).stdout

    def write(self, path: str, text: str) -> Path:
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        return target

    def commit(self, message: str = "change") -> str:
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.head()

    def head(self) -> str:
        return self.git("rev-parse", "HEAD").strip()

    def rev(self, name: str) -> str:
        return self.git("rev-parse", name).strip()

    def set_base_config(self, text: str, branch: str = "feat/abc-101") -> None:
        """Change the config on main (the policy ref) and rebase the branch onto it."""
        self.git("switch", "-q", "main")
        self.write(".llmcrossreview.toml", text)
        self.commit("config")
        self.git("switch", "-q", branch)
        self.git("rebase", "-q", "main")

    @property
    def g(self) -> Git:
        return Git(self.root)

    def policy(self, policy_from: str = "base"):  # noqa: ANN201
        return load_policy(self.g, head=self.head(), policy_from=policy_from)

    def trust(self, policy_from: str = "base") -> None:
        trust.approve(self.g, self.policy(policy_from), lambda _text: True)

    def records(self, item: str = "ABC-101") -> ItemRecords:
        return ItemRecords(self.g, item)

    def position(self, item: str = "ABC-101") -> cycle.Position:
        return cycle.position(self.records(item))

    def seed_accepted(
        self,
        head: str,
        *,
        item: str = "ABC-101",
        verdict: str = "CHANGES REQUESTED",
        round_number: int | None = None,
    ) -> None:
        """Write a ledger record, as an accepted review of ``head`` would have."""
        records = self.records(item)
        where = cycle.position(records)
        contract = contracts.load("bounded-rounds@1")
        if where.lock is None:
            records.append_cycle_event(
                {"event": "send", "cycle": 1, "builder": "claude", "reviewer": "codex",
                 "contract_id": contract.id, "contract_digest": contract.digest,
                 "attempt": "seeded", "at": now()}
            )  # fmt: skip
        records.append_accepted(
            cycle=where.cycle,
            round=round_number or where.round,
            verdict=verdict,
            head=head,
            diff_base=self.rev("main"),
            previous_reviewed=where.previous_reviewed,
            builder="claude",
            reviewer="codex",
            same_model=False,
            contract_id=contract.id,
            contract_digest=contract.digest,
            verification_state="gates-passed",
            draft=False,
            labels=(),
            attempt="seeded",
            request_sha256="0" * 64,
            manifest_sha256="0" * 64,
            response_sha256="0" * 64,
            tool_version="0.1.0",
            accepted_at=now(),
        )

    def author(self, item: str = "ABC-101", *, round_number: int = 1, cycle_number: int = 1,
               fill: dict[str, str] | None = None, policy_from: str = "base") -> Path:  # fmt: skip
        config = self.policy(policy_from).config
        path = author.init(self.g, config, item, cycle=cycle_number, round_number=round_number)
        text = path.read_text(encoding="utf-8")
        for section_id in author.applicable(config, round_number):
            value = (fill or {}).get(section_id, f"Author text for {section_id}.")
            text = text.replace(author.unfilled_marker(section_id), value)
        path.write_text(text, encoding="utf-8")
        return path

    def prepare(self, item: str = "ABC-101", **kwargs: object) -> PrepareResult:
        author_path = kwargs.pop("author_path", None) or self.author(
            item,
            round_number=int(kwargs.pop("round_number", 1)),  # type: ignore[arg-type]
            policy_from=str(kwargs.get("policy_from", "base")),
        )
        options = PrepareOptions(item=item, author_path=Path(str(author_path)), **kwargs)  # type: ignore[arg-type]
        return prepare(self.g, options)

    def send(
        self,
        request_path: Path,
        *,
        confirm: object = lambda _text, _word: True,
        **options: object,
    ) -> jobs.JobStatus:
        """Send a prepared request to the (fake) reviewer, approved, and wait for the job."""
        sent = run.send(
            self.g,
            run.RunOptions(request=request_path, **options),  # type: ignore[arg-type]
            confirm=confirm,  # type: ignore[arg-type]
        )
        sent.worker.wait(timeout=60)
        return jobs.find(self.g, sent.attempt)

    def prepared(self, item: str = "ABC-101", **kwargs: object) -> PrepareResult:
        """A gates-passed request for whatever round the records say is next."""
        where = self.position(item)
        directory = self.root / ".llmcrossreview" / "author"
        path = directory / author.file_name(item, where.cycle, where.round)
        if not path.exists():
            self.author(item, round_number=where.round, cycle_number=where.cycle)
        self.trust()
        options = PrepareOptions(item=item, author_path=path, **kwargs)  # type: ignore[arg-type]
        return prepare(self.g, options)

    def accept_review(self, verdict: str = APPROVE, item: str = "ABC-101") -> jobs.JobStatus:
        """One whole accepted review through the fake reviewer."""
        fake = FakeCodex.current
        assert fake is not None, "use the fake_codex fixture"
        fake.set(verdict=verdict)
        status = self.send(self.prepared(item).request_path)
        assert status.state == "accepted", status.reasons
        return status

    def cli(
        self, *args: str, stdin: int | None = subprocess.DEVNULL
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "llmcrossreview.cli", *args],
            cwd=self.root,
            capture_output=True,
            text=True,
            stdin=stdin,
            start_new_session=True,  # no controlling terminal, like an agent's shell
        )


def _install(directory: Path, name: str, source: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(f"#!{sys.executable}\n{source}", encoding="utf-8")
    path.chmod(0o755)


class FakeCodex:
    """The fake `codex` on PATH: set its behaviour, read what it was asked to do."""

    current: FakeCodex | None = None

    def __init__(self, directory: Path) -> None:
        self.bin = directory / "bin"
        self.scenario = directory / "scenario.json"
        self.log = directory / "calls.jsonl"
        _install(self.bin, "codex", FAKE_CODEX.read_text(encoding="utf-8"))

    def set(self, **scenario: object) -> None:
        self.scenario.write_text(json.dumps(scenario), encoding="utf-8")

    def calls(self, kind: str | None = None) -> list[dict[str, object]]:
        if not self.log.exists():
            return []
        entries = [json.loads(line) for line in self.log.read_text().splitlines()]
        return [e for e in entries if kind is None or e["call"] == kind]


@pytest.fixture
def fake_codex(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeCodex]:
    fake = FakeCodex(tmp_path / "fake-codex")
    monkeypatch.setenv("PATH", f"{fake.bin}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_CODEX_SCENARIO", str(fake.scenario))
    monkeypatch.setenv("FAKE_CODEX_LOG", str(fake.log))
    FakeCodex.current = fake
    yield fake
    FakeCodex.current = None


class FakeClaude:
    """The fake `claude` on PATH. Its scenario and log sit beside it (see tests/fakes/claude.py)."""

    def __init__(self, directory: Path) -> None:
        self.bin = directory / "bin"
        self.scenario = directory / "scenario.json"
        self.log = directory / "calls.jsonl"
        _install(self.bin, "claude", FAKE_CLAUDE.read_text(encoding="utf-8"))

    def set(self, **scenario: object) -> None:
        self.scenario.write_text(json.dumps(scenario), encoding="utf-8")

    def calls(self, kind: str | None = None) -> list[dict[str, object]]:
        if not self.log.exists():
            return []
        entries = [json.loads(line) for line in self.log.read_text().splitlines()]
        return [e for e in entries if kind is None or e["call"] == kind]


@pytest.fixture
def fake_claude(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeClaude]:
    fake = FakeClaude(tmp_path / "fake-claude")
    monkeypatch.setenv("PATH", f"{fake.bin}{os.pathsep}{os.environ['PATH']}")
    # A /model default, as Claude Code saves it.
    settings = Path(os.environ["HOME"]) / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(json.dumps({"model": "opus", "effortLevel": "high"}), encoding="utf-8")
    yield fake


@pytest.fixture(autouse=True)
def isolated_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    # No unit test may reach a real model: unless the fake replaces them, both CLIs fail.
    blocked = tmp_path / "blocked-bin"
    for name in ("codex", "claude"):
        _install(blocked, name, f"raise SystemExit('a unit test tried to run the real {name}')\n")
    monkeypatch.setenv("PATH", f"{blocked}{os.pathsep}{os.environ['PATH']}")
    codex_home = home / ".codex"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text(f'model = "{MODEL}"\n')
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("XDG_STATE_HOME", str(home / ".local" / "state"))
    (home / "gitconfig").write_text("")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(home / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for key in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{key}_NAME", "Test")
        monkeypatch.setenv(f"GIT_{key}_EMAIL", "test@example.invalid")
    monkeypatch.delenv("GIT_DIR", raising=False)
    monkeypatch.delenv("GIT_WORK_TREE", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    # The suite may itself run inside an agent session, where nothing is ever asked.
    for name in approval.AGENT_SESSION_VARIABLES:
        monkeypatch.delenv(name, raising=False)


def make_repo(root: Path, config: str | bool | None = None) -> Repo:
    root.mkdir(parents=True, exist_ok=True)
    repo = Repo(root)
    repo.git("init", "-q", "-b", "main")
    repo.write(".gitignore", ".llmcrossreview/\n")
    repo.write("docs/backlog.csv", BACKLOG)
    repo.write("docs/decisions.csv", DECISIONS)
    repo.write("docs/context.md", CONTEXT)
    repo.write("docs/conventions.md", CONVENTIONS)
    repo.write("Makefile", "all:\n\ttrue\n")
    if config is not False:
        repo.write(".llmcrossreview.toml", config if isinstance(config, str) else config_text())
    repo.commit("base")
    repo.git("switch", "-q", "-c", "feat/abc-101")
    repo.write("src/app.txt", "hello\n")
    repo.commit("add greeting")
    return repo


@pytest.fixture
def repo(tmp_path: Path) -> Iterator[Repo]:
    yield make_repo(tmp_path / "repo")


def section(body: str, heading: str) -> str:
    """The text of one `## heading` section of a rendered request."""
    start = body.index(heading)
    following = re.search(r"^#{1,2} ", body[start + len(heading) :], re.MULTILINE)
    end = start + len(heading) + following.start() if following else len(body)
    return body[start:end]


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """With LLMCROSSREVIEW_FORBID_SKIPS=1 (CI), any skip fails the run: a skip is not a pass."""
    del exitstatus
    if os.environ.get("LLMCROSSREVIEW_FORBID_SKIPS") != "1":
        return
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    if reporter is not None and reporter.stats.get("skipped"):
        reporter.write_line("FAIL: tests were skipped and LLMCROSSREVIEW_FORBID_SKIPS=1.")
        session.exitstatus = 1
