#!/usr/bin/env python3
"""Can a Codex *builder* drive the whole review loop on its own?

Free. Part one runs each loop command inside the real `codex sandbox` (:workspace, no model)
and outside it, in two identical repositories: only `review run` may differ. Part two runs
`codex exec` against a fake model on loopback that types the commands a builder would, with a
temporary HOME and CODEX_HOME, no login, and dead proxies, so nothing can be sent. It shows:

- the allow rule `llmcrossreview roles` prints lets exactly `llmcrossreview review run` leave
  the sandbox (writes under .git, network), and nothing else;
- a command Codex runs gets a terminal when the model asks, so the approval prompt must not
  trust it, and `review run` there refuses instead of asking;
- a worker started in its own session outlives the command that started it;
- the loop skill reaches a Codex builder from ~/.agents/skills.

Each rule check shows both outcomes, with and without the rule. `--sabotage` hides the agent
session from the tool, so a paid `review run` asks at the terminal Codex gave it: it must FAIL.
(The fake model never answers, and the temporary home has no login, so nothing is sent.)
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import codex_exec as fake  # noqa: E402

from llmcrossreview import roles, trust  # noqa: E402
from llmcrossreview.gitx import Git  # noqa: E402
from llmcrossreview.policy import load_policy  # noqa: E402

SRC = Path(__file__).resolve().parents[1] / "src"
SKILL = Path(__file__).resolve().parents[1] / roles.SKILL_SOURCE / "SKILL.md"
AUTHOR = ".llmcrossreview/author/P1_c1_r1.md"


class Fixture:
    """A repository with a Codex builder and a Claude reviewer, and a home of its own."""

    def __init__(self, base: Path, *, hide_session: bool = False) -> None:
        self.base, self.repo, self.home = base, base / "repo", base / "home"
        self.bin = base / "bin"
        for path in (self.repo, self.home, self.home / ".codex" / "rules", self.bin):
            path.mkdir(parents=True)
        (self.home / "gitconfig").write_text("")
        self.env = {
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(self.home),
            "XDG_STATE_HOME": str(self.home / "state"),
            "XDG_CONFIG_HOME": str(self.home / "config"),
            "CODEX_HOME": str(self.home / ".codex"),
            "GIT_CONFIG_GLOBAL": str(self.home / "gitconfig"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "LANG": "C.UTF-8",
            **{f"GIT_{who}_{what}": value for who in ("AUTHOR", "COMMITTER")
               for what, value in (("NAME", "p"), ("EMAIL", "p@invalid"))},
        }  # fmt: skip
        # The command a builder types. It first reports what it may do, then runs the real CLI.
        hide = "unset CODEX_THREAD_ID CODEX_SESSION_ID\n" if hide_session else ""
        launcher = self.bin / "llmcrossreview"
        launcher.write_text(
            "#!/bin/sh\n"
            f'( : > "{self.repo}/.git/probe-write" ) 2>/dev/null && echo PROBE_GIT_WRITE=ok '
            "|| echo PROBE_GIT_WRITE=refused\n"
            "( exec 3<>/dev/tty ) 2>/dev/null && echo PROBE_TTY=yes || echo PROBE_TTY=no\n"
            f'[ -n "$CODEX_THREAD_ID" ] && echo PROBE_SESSION=set || echo PROBE_SESSION=unset\n'
            f'{hide}PYTHONPATH={SRC} exec {sys.executable} -m llmcrossreview.cli "$@"\n'
        )
        launcher.chmod(0o755)
        self.cli("SETUP", "git", "init", "-q", "-b", "main")
        self.llmcrossreview("init", "--preset", "blank", "--spec", "brief", "--base", "main",
                            "--builder", "codex", "--reviewer", "claude")  # fmt: skip
        config = self.repo / ".llmcrossreview.toml"
        config.write_text(
            config.read_text().replace("gates_none = true\n", "")
            + '\n[reviewer.claude]\nmodel = "opus"\n\n'
            '[[gates]]\nname = "check"\nrun = ["python3", "-c", "print(42)"]\n'
        )
        (self.repo / ".gitignore").write_text(".llmcrossreview/\n")
        (self.repo / "docs/briefs").mkdir(parents=True)
        (self.repo / "docs/briefs/P1.md").write_text("Add app.txt.\n\n## Acceptance\n- it exists\n")
        self.cli("SETUP", "git", "add", "-A")
        self.cli("SETUP", "git", "commit", "-qm", "policy")
        self.cli("SETUP", "git", "switch", "-qc", "p1")
        (self.repo / "app.txt").write_text("hi\n")
        self.cli("SETUP", "git", "add", "-A")
        self.cli("SETUP", "git", "commit", "-qm", "work")
        saved = dict(os.environ)
        os.environ.update(self.env)
        try:
            git = Git(self.repo)
            head = git.resolve_commit("HEAD", label="HEAD")
            trust.approve(git, load_policy(git, head=head), lambda _text: True)
        finally:
            os.environ.clear()
            os.environ.update(saved)

    def cli(self, _label: str, *argv: str, sandboxed: bool = False) -> subprocess.CompletedProcess:
        if sandboxed:
            argv = ("codex", "sandbox", "-P", ":workspace", "--", *argv)
        return subprocess.run(argv, cwd=self.repo, env=self.env, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=300)  # fmt: skip

    def llmcrossreview(self, *args: str, sandboxed: bool = False) -> subprocess.CompletedProcess:
        return self.cli("", str(self.bin / "llmcrossreview"), *args, sandboxed=sandboxed)

    def fill_author(self) -> None:
        path = self.repo / AUTHOR
        if path.exists():
            path.write_text(
                re.sub(r"<!-- LLMCROSSREVIEW:UNFILLED:\w+ -->", "none", path.read_text())
            )

    def request(self) -> str:
        found = sorted((self.repo / ".llmcrossreview/requests").glob("*.request.md"))
        return str(found[0]) if found else "no-request"


LOOP = (
    ("items",), ("next",), ("roles", "show", "P1"), ("gates", "run"), ("author", "init", "P1"),
    ("author", "check", AUTHOR), ("review", "prepare", "P1", "--author", AUTHOR),
    ("review", "status", "P1"), ("jobs", "list"), ("merge-check", "P1"),
)  # fmt: skip


def loop_in_sandbox(cache: Path) -> list[tuple[str, bool, str]]:
    results = []
    with (
        tempfile.TemporaryDirectory(dir=cache, prefix="llmcrossreview-probe-") as outside_dir,
        tempfile.TemporaryDirectory(dir=cache, prefix="llmcrossreview-probe-") as inside_dir,
    ):
        outside, inside = Fixture(Path(outside_dir)), Fixture(Path(inside_dir))
        for args in LOOP:
            if args[0] == "author" and args[1] == "check":
                outside.fill_author()
                inside.fill_author()
            control = outside.llmcrossreview(*args)
            observed = inside.llmcrossreview(*args, sandboxed=True)
            same = control.returncode == observed.returncode and "Traceback" not in observed.stderr
            results.append((
                f"sandboxed `{' '.join(args)}`: exit {control.returncode}, as outside",
                same, (observed.stdout + observed.stderr)[-400:],
            ))  # fmt: skip
        observed = inside.llmcrossreview("review", "run", inside.request(), "--dry-run",
                                         sandboxed=True)  # fmt: skip
        results.append((
            "sandboxed `review run` is refused, saying what to add",
            observed.returncode == 2 and "allow rule" in observed.stderr
            and "Traceback" not in observed.stderr,
            observed.stderr[-400:],
        ))  # fmt: skip
    return results


def call(number: int, arguments: dict) -> list[dict]:
    return fake.script_call(
        number, f"const r = await tools.exec_command({json.dumps(arguments)}); text(r.output);"
    )


def builder_session(cache: Path, *, sabotage: bool) -> list[tuple[str, bool, str]]:
    results = []
    with tempfile.TemporaryDirectory(dir=cache, prefix="llmcrossreview-probe-") as base_dir:
        fixture = Fixture(Path(base_dir), hide_session=sabotage)
        fixture.llmcrossreview("author", "init", "P1")
        fixture.fill_author()
        prepared = fixture.llmcrossreview("review", "prepare", "P1", "--author", AUTHOR)
        assert prepared.returncode == 0, prepared.stdout + prepared.stderr
        request = fixture.request()
        skill = fixture.home / ".agents" / "skills" / roles.SKILL / "SKILL.md"
        skill.parent.mkdir(parents=True)
        shutil.copy(SKILL, skill)
        rules = fixture.home / ".codex" / "rules" / "default.rules"
        worker_done = fixture.base / "worker-done"
        spawn = fixture.bin / "probe-spawn"
        child = (
            "import pathlib, sys, time; time.sleep(4); pathlib.Path(sys.argv[1]).write_text('x')"
        )
        spawn.write_text(
            f"#!{sys.executable}\nimport subprocess, sys\n"
            f"subprocess.Popen([sys.executable, '-c', {child!r}, {str(worker_done)!r}], "
            "start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, "
            "stderr=subprocess.DEVNULL)\n"
        )
        spawn.chmod(0o755)
        model = fake.FakeModel()
        env = {
            **fixture.env,
            "PROBE_KEY": "dummy",
            **{name: "http://127.0.0.1:9" for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")},
            "NO_PROXY": "127.0.0.1,localhost",
        }
        provider = fake.codex.config_args([
            ("model_provider", "probe"), ("model_providers.probe.name", "probe"),
            ("model_providers.probe.base_url", f"http://127.0.0.1:{model.port}/v1"),
            ("model_providers.probe.wire_api", "responses"),
            ("model_providers.probe.env_key", "PROBE_KEY"),
            ("model_providers.probe.request_max_retries", 0),
            ("model_providers.probe.stream_max_retries", 0),
        ])  # fmt: skip

        def session(rule: bool, command: str, *, tty: bool = False) -> str:
            lines = [f'prefix_rule(pattern=["{spawn}"], decision="allow")'] if rule else []
            if rule:
                lines.append(roles.CODEX_RULE)
            rules.write_text("".join(f"{line}\n" for line in lines))
            model.script = [call(1, {"cmd": command, "tty": tty, "login": False})]
            before = len(model.requests)
            subprocess.run(
                ["codex", "exec", "--skip-git-repo-check", "--sandbox", "workspace-write",
                 "--json", *provider, "-m", fake.MODEL, "-"],
                cwd=fixture.repo, input=b"build the next item", env=env, capture_output=True,
                timeout=300,
            )  # fmt: skip
            requests = model.requests[before:]
            session.first = json.dumps(requests[0]) if requests else ""  # type: ignore[attr-defined]
            return "".join(json.loads(v) if v.startswith('"') else v
                           for v in fake.call_outputs(requests).values())  # fmt: skip

        dry = f"llmcrossreview review run {request} --dry-run"
        out = session(False, dry)
        results.append((
            "without the rule, `review run` stays in the sandbox and says so",
            "PROBE_GIT_WRITE=refused" in out and "allow rule" in out, out[-400:],
        ))  # fmt: skip
        out = session(True, dry)
        results.append((
            "with the rule, `llmcrossreview review run` leaves the sandbox and its dry run passes",
            "PROBE_GIT_WRITE=ok" in out and "Dry run: nothing was sent" in out, out[-600:],
        ))  # fmt: skip
        out = session(True, "llmcrossreview review status P1")
        results.append((
            "with the rule, another subcommand stays in the sandbox",
            "PROBE_GIT_WRITE=refused" in out and "next is cycle 1 round 1" in out, out[-400:],
        ))  # fmt: skip
        out = session(True, f"llmcrossreview review run {request}", tty=True)
        results.append((
            "a command Codex runs gets a terminal when asked, inside its session",
            "PROBE_TTY=yes" in out and "PROBE_SESSION=set" in out, out[-400:],
        ))  # fmt: skip
        results.append((
            "there, a paid `review run` with no grant refuses instead of asking",
            "agent session (CODEX_THREAD_ID is set)" in out and "to approve:" not in out
            and "llmcrossreview approve " in out,
            out[-600:],
        ))  # fmt: skip
        spawned = session(True, str(spawn), tty=False)
        time.sleep(6)
        results.append((
            "a worker started in its own session outlives the allowed command",
            worker_done.exists(), spawned[-400:],
        ))  # fmt: skip
        session(False, "true")
        results.append((
            "the loop skill in ~/.agents/skills reaches a Codex builder",
            roles.SKILL in session.first,  # type: ignore[attr-defined]
            "",
        ))  # fmt: skip
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--sabotage", action="store_true")
    args = parser.parse_args(argv)
    cache = (Path.home() / ".cache").resolve()
    if any(
        cache.is_relative_to(Path(p).resolve()) for p in ("/tmp", "/var/tmp", tempfile.gettempdir())
    ):
        print(f"FAIL  INCONCLUSIVE: {cache} is inside a temporary directory")
        return 1
    cache.mkdir(exist_ok=True)
    print(subprocess.check_output(["codex", "--version"], text=True).strip())
    failed = 0
    for label, ok, detail in [
        *loop_in_sandbox(cache),
        *builder_session(cache, sabotage=args.sabotage),
    ]:
        failed += not ok
        print(f"{'PASS' if ok else 'FAIL'}  {label}")
        if not ok and detail:
            print("      " + detail.strip().replace("\n", "\n      "))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
