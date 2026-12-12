"""How the agent's bash tool runs commands: a log file instead of pipes, background jobs, a sandbox.

Every command runs in its own process group with its output going to a log file. A command
that leaves processes behind (``server &``) or is started with ``background`` becomes a
**job**: it keeps running, its log can be read (``job_output``) and the job stopped
(``job_stop``). Pipes would block the agent until the timeout, since a process left behind
keeps them open. Esc kills the command in the foreground; jobs are stopped when the agent exits.

On macOS, commands can run under ``sandbox-exec``, allowed to write only inside the project,
temporary folders, caches and tai's own data folder. Reads and network are not limited.
"""

from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

STARTUP_WAIT = 2.0  # seconds a background command gets to fail before it counts as started
STOP_WAIT = 3.0  # seconds between SIGTERM and SIGKILL
TAIL_BYTES = 64_000

# Commands that ask every time, even when sandboxed: they reach other machines, publish, need
# root, drive the Tiiny device (may unload models) or open apps. Matched where a command can
# start, also behind a path, a wrapper (`env`, `xargs`, `bash -c "…"`) or git's own options.
# It catches the usual spellings, not a determined disguise (a script file, an alias).
_WRAPPERS = (r"(?:(?:[^\s;&|()\"'`]*/)?(?:env|xargs|nohup|time|timeout|command|exec|nice|eval|then|do|else|(?:ba|z|da)?sh"
             r"|python[\d.]*) +(?:(?:-\S+|\d\S*|\w+=\S*) +)*[\"']?)*")
_RISKY = (r"(?:sudo|su|ssh|scp|sftp|rsync|tai|gh|open|osascript|twine"
          r"|git(?: +(?:-c +\S+|-\S+))* +push"
          r"|(?:npm|pnpm|yarn|cargo) +(?:-\S+ +)*publish|(?:docker|podman) +(?:image +)?push"
          r"|(?:curl|wget)\b[^;&|]*\| *(?:sudo +)?(?:\S*/)?(?:ba|z|da)?sh)")
ASK_FIRST = re.compile(r"(?:^|[;&|(`\n{!]) *(?:\w+=\S* +)*" + _WRAPPERS
                       + r"[\"']?(?:[^\s;&|()\"'`]*/)?" + _RISKY + r"(?=$|[\s;&|)\"'`<>])", re.IGNORECASE)

# Files in the project that make other programs run code later, outside the sandbox: git hooks and
# config, MCP servers, Claude Code hooks, editor tasks. Changing them asks every time.
PROTECTED = (".git/hooks", ".git/config", ".git/commondir", ".mcp.json", ".claude", ".vscode")


class CommandStopped(Exception):
    """The command ran out of time or was interrupted; the message is for the model."""


def asks_first(command: str) -> bool:
    """Blanks are single-line in the pattern: matching them across lines took minutes on long commands."""
    return bool(ASK_FIRST.search(command.replace("\\\n", " ").replace("\t", " ")))


def is_protected(relative: Path) -> bool:
    """Whether a path in the project is, or is inside, a PROTECTED one (at any depth, any case)."""
    path = f"/{relative.as_posix().lower()}/"
    return path.endswith("/.git/") or any(f"/{p}/" in path for p in PROTECTED)


# ------------------------------------------------------------------ sandbox
def _quote(path: Path) -> str:
    return '"' + str(path).replace("\\", "\\\\").replace('"', '\\"') + '"'


def writable_paths(root: Path, data: Path) -> list[Path]:
    home = Path.home()
    paths = [root, data, Path(tempfile.gettempdir()), Path("/private/tmp"), Path("/private/var/folders"),
             home / ".cache", home / "Library" / "Caches", home / ".npm"]
    return list(dict.fromkeys(p.resolve() for p in paths))


def _any_case(text: str) -> str:
    """A regex for ``text`` in any case: macOS file systems usually ignore case."""
    return "".join(f"[{c.lower()}{c.upper()}]" if c.isalpha() else re.escape(c) for c in text)


def _protected_rule(root: Path) -> str:
    """Deny PROTECTED at the project's top level, and replacing `.git` itself (a way around it)."""
    base = re.sub(r"([\[\]\\.^$*+?(){}|])", r"\\\1", str(root)).replace('"', ".")
    inside = "|".join(_any_case(p) for p in PROTECTED)
    return f'(deny file-write* (regex #"^{base}/({inside})(/|$)") (regex #"^{base}/{_any_case(".git")}$"))\n'


def sandbox_profile(root: Path, paths: list[Path]) -> str:
    allowed = " ".join(f"(subpath {_quote(p)})" for p in paths)
    return ("(version 1)\n(allow default)\n(deny file-write*)\n"
            f"(allow file-write* {allowed}\n"
            '  (literal "/dev/null") (literal "/dev/zero") (regex #"^/dev/tty") (regex #"^/dev/fd/"))\n'
            + _protected_rule(root))


def sandbox_prefix(root: Path, data: Path) -> tuple[str, ...]:
    """The prefix that confines a command's writes, or () where sandbox-exec is missing (not macOS)."""
    exe = shutil.which("sandbox-exec")
    return (exe, "-p", sandbox_profile(root.resolve(), writable_paths(root, data))) if exe else ()


# ------------------------------------------------------------------ jobs
@dataclass
class Job:
    command: str
    proc: subprocess.Popen
    log: Path
    started: float = field(default_factory=time.monotonic)
    id: int = 0

    def group_alive(self) -> bool:
        try:
            os.killpg(self.proc.pid, 0)
        except (ProcessLookupError, PermissionError):
            return False
        return True

    @property
    def running(self) -> bool:
        return self.proc.poll() is None or self.group_alive()

    def output(self, limit: int = TAIL_BYTES) -> str:
        try:
            with open(self.log, "rb") as f:
                size = f.seek(0, os.SEEK_END)
                f.seek(max(0, size - limit))
                data = f.read()
        except OSError:
            return ""
        text = data.decode("utf-8", errors="replace")
        return text if size <= limit else f"… [{size - limit} earlier bytes in {self.log}]\n" + text

    def tail(self, lines: int) -> str:
        return "\n".join(self.output().splitlines()[-lines:])

    def signal(self, sig: int) -> None:
        try:
            os.killpg(self.proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass

    def stop(self) -> None:
        self.signal(signal.SIGTERM)
        deadline = time.monotonic() + STOP_WAIT
        while self.running and time.monotonic() < deadline:
            time.sleep(0.05)
        if self.running:
            self.signal(signal.SIGKILL)
        try:
            self.proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            pass

    def describe(self) -> str:
        state = "running" if self.running else f"exited ({self.proc.returncode})"
        line = self.command.strip().splitlines()[0] if self.command.strip() else ""
        return f"job {self.id} · {state} · {time.monotonic() - self.started:.0f}s · {line[:80]}"


class Jobs:
    """The agent's commands: the one in the foreground, and the jobs left running."""

    def __init__(self) -> None:
        self.jobs: dict[int, Job] = {}
        self._dir: Path | None = None
        self._runs = 0
        self._foreground: Job | None = None
        self._interrupted = threading.Event()

    @property
    def folder(self) -> Path:
        if self._dir is None:
            self._dir = Path(tempfile.mkdtemp(prefix="tai-jobs-"))
        return self._dir

    def _start(self, argv: list[str], cwd: Path, command: str) -> Job:
        self._runs += 1
        log = self.folder / f"run-{self._runs}.log"
        with open(log, "wb") as out:
            proc = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=out,
                                    stderr=subprocess.STDOUT, start_new_session=True)
        return Job(command, proc, log)

    def _keep(self, job: Job) -> Job:
        job.id = max(self.jobs, default=0) + 1
        self.jobs[job.id] = job
        return job

    def run(self, argv: list[str], cwd: Path, command: str, timeout: float) -> tuple[int, str]:
        """Run in the foreground; returns (exit code, output + a note on what is left running)."""
        job = self._start(argv, cwd, command)
        self._foreground, self._interrupted = job, threading.Event()
        try:
            job.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            job.stop()
            raise CommandStopped(f"Command timed out after {timeout:.0f}s and was stopped. For servers, "
                                 f"watchers and other long runs use background: true.\n{job.tail(40)}") from None
        finally:
            self._foreground = None
        if self._interrupted.is_set():
            job.stop()
            raise CommandStopped(f"Interrupted by the user.\n{job.tail(40)}")
        output = job.output()
        if job.group_alive():
            self._keep(job)
            output += (f"\n[processes it started are still running as job {job.id}; read their output with "
                       f"job_output, stop them with job_stop]")
        else:
            job.log.unlink(missing_ok=True)
        return job.proc.returncode, output

    def background(self, argv: list[str], cwd: Path, command: str) -> str:
        job = self._start(argv, cwd, command)
        try:
            job.proc.wait(timeout=STARTUP_WAIT)
        except subprocess.TimeoutExpired:
            pass
        self._keep(job)
        if not job.running:
            return f"Job {job.id} exited at once with exit code {job.proc.returncode}\n{job.tail(40)}"
        return (f"Started job {job.id} in the background (pid {job.proc.pid}). Output so far:\n"
                f"{job.tail(20) or '(none yet)'}\nRead more with job_output, stop it with job_stop.")

    def interrupt(self) -> None:
        """Esc: kill the command in the foreground (jobs keep running)."""
        job = self._foreground
        if job is not None:
            self._interrupted.set()
            job.signal(signal.SIGTERM)

    def get(self, job_id: int) -> Job | None:
        return self.jobs.get(job_id)

    def listing(self) -> str:
        return "\n".join(j.describe() for j in self.jobs.values()) or "No jobs"

    def stop_all(self) -> None:
        for job in self.jobs.values():
            if job.running:
                job.stop()
        if self._dir is not None:
            shutil.rmtree(self._dir, ignore_errors=True)
