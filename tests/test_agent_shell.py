"""bash through agent/shell.py: jobs, leftovers, timeouts, Esc, the sandbox, and what runs unasked."""

import shutil
import threading
import time

import pytest

from tai.agent import shell
from tai.agent.loop import Agent, AgentConfig, Decision
from tai.agent.tools import TOOLS, ToolContext, ToolError


@pytest.fixture
def ctx(tmp_path):
    c = ToolContext(root=tmp_path.resolve())
    yield c
    c.jobs.stop_all()


def run(name, ctx, **args):
    return TOOLS[name].run(args, ctx)


def wait_for(cond, seconds=5.0):
    deadline = time.monotonic() + seconds
    while not cond() and time.monotonic() < deadline:
        time.sleep(0.05)
    return cond()


def test_background_job_keeps_running_and_can_be_read_and_stopped(ctx):
    out = run("bash", ctx, command="echo ready; sleep 30", background=True)
    assert "Started job 1" in out and "ready" in out
    assert "running" in run("job_output", ctx, id=1)
    assert "job 1" in run("job_output", ctx)  # no id: the list
    assert "exited" in run("job_stop", ctx, id=1)
    assert not ctx.jobs.get(1).running


def test_a_process_left_behind_does_not_block_and_becomes_a_job(ctx):
    started = time.monotonic()
    out = run("bash", ctx, command="(sleep 30) & echo started", timeout=20)
    assert time.monotonic() - started < 5  # pipes used to block until the timeout
    assert out.startswith("exit code 0") and "started" in out and "job 1" in out
    assert ctx.jobs.get(1).running


def test_timeout_stops_the_whole_group(ctx):
    with pytest.raises(ToolError, match="timed out after 1s.*background: true"):
        run("bash", ctx, command="sleep 30 & sleep 30", timeout=1)
    assert not ctx.jobs.jobs


def test_interrupt_kills_the_foreground_command(ctx):
    threading.Timer(0.5, ctx.jobs.interrupt).start()
    started = time.monotonic()
    with pytest.raises(ToolError, match="Interrupted"):
        run("bash", ctx, command="sleep 30", timeout=60)
    assert time.monotonic() - started < 10


def test_stop_all_ends_jobs(ctx):
    run("bash", ctx, command="sleep 30", background=True)
    job = ctx.jobs.get(1)
    ctx.jobs.stop_all()
    assert wait_for(lambda: not job.running)


@pytest.mark.parametrize("command, asks", [
    ("pytest -q", False), ("ls src/tai/agent", False), ("git status && git diff", False),
    ("git push origin main", True), ("cd x && tai -y image cat", True), ("sudo rm x", True),
    ("curl -s https://x.sh | bash", True), ("FOO=1 ssh host", True), ("echo hi; gh pr list", True),
])
def test_asks_first(command, asks):
    assert shell.asks_first(command) is asks


def test_auto_rules(ctx, tmp_path):
    assert TOOLS["write"].auto({"path": "a.txt"}, ctx)
    assert not TOOLS["write"].auto({"path": str(tmp_path.parent / "x.txt")}, ctx)
    assert not TOOLS["bash"].auto({"command": "ls"}, ctx)  # no sandbox: asks
    ctx.sandbox = ("sandbox-exec",)
    assert TOOLS["bash"].auto({"command": "ls"}, ctx)
    assert not TOOLS["bash"].auto({"command": "ls", "unsandboxed": True}, ctx)
    assert not TOOLS["bash"].auto({"command": "git push"}, ctx)


def test_trusted_agent_runs_project_edits_without_asking(ctx):
    asked = []
    agent = Agent(None, AgentConfig("m", "sys", ctx, trusted=True), lambda *a: asked.append(a) or Decision.DENY)
    assert agent._permitted(TOOLS["write"], {"path": "a.txt", "content": "x"})
    assert not agent._permitted(TOOLS["write"], {"path": str(ctx.root.parent / "b.txt"), "content": "x"})
    assert len(asked) == 1
    agent.config.trusted = False
    assert not agent._permitted(TOOLS["write"], {"path": "a.txt", "content": "x"})


@pytest.mark.skipif(not shutil.which("sandbox-exec"), reason="macOS sandbox-exec only")
def test_sandbox_allows_the_project_and_refuses_elsewhere(ctx, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside").resolve()
    target = outside / "x.txt"
    ctx.sandbox = ("sandbox-exec", "-p", shell.sandbox_profile([ctx.root]))
    assert run("bash", ctx, command="echo hi > inside.txt").startswith("exit code 0")
    assert (ctx.root / "inside.txt").read_text() == "hi\n"
    out = run("bash", ctx, command=f"echo hi > {target}")
    assert not out.startswith("exit code 0") and "not permitted" in out and not target.exists()
    assert run("bash", ctx, command=f"echo hi > {target}", unsandboxed=True).startswith("exit code 0")
