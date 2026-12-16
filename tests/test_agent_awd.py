"""Reporting to the Agent Work Display: the API calls tai makes for the agent, and page messages."""

import asyncio
import json
import threading
from types import SimpleNamespace

import httpx
import pytest

from tai.agent import awd
from tai.agent.awd import AwdClient, Call, Plan, Reporter, Task, page_text, tab_name
from tai.agent.awd_ui import phase_rows, split_rows
from tai.agent.command import awd_url
from tai.agent.loop import (Agent, AgentConfig, Compacted, Decision, Notice, TextDelta, ToolEnd, ToolStart,
                            Transcript, TurnEnd)
from tai.agent.tools import ToolContext
from tai.agent.tui import AgentApp, AppInfo
from tai.options import AgentRequest


class FakePage:
    """The work display's API as an httpx transport: records calls, hands out queued messages."""

    def __init__(self, taken=(), detail="normal"):
        self.calls: list[tuple[str, str, dict | None]] = []
        self.taken, self.detail = set(taken), detail
        self.inbox: list[dict] = []
        self.read: list[str] = []
        self.lock = threading.Lock()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        name = path.split("/")[3]
        if name in self.taken:
            return httpx.Response(409, json={"error": "taken"})
        body = json.loads(request.content) if request.content else None
        with self.lock:
            self.calls.append((request.method, path, body))
        if path.endswith("/feedback"):
            with self.lock:
                messages, self.inbox = self.inbox, []
            if not messages:
                threading.Event().wait(0.02)  # the real server holds the request open
            return httpx.Response(200, json={"messages": messages})
        if path.endswith("/feedback/read"):
            self.read += body["ids"]
        if request.method == "GET":
            return httpx.Response(200, json={"name": name, "detail": self.detail})
        return httpx.Response(200, json={"ok": True, "unread": 0})

    def logs(self):
        return [b["message"] for m, p, b in self.calls if p.endswith("/log")]

    def states(self):
        patches = [b for m, p, b in self.calls if m == "PATCH"]
        return [(b["state"], b.get("message", "")) for b in patches if "state" in b]


def client(page, name="proj"):
    return AwdClient("http://awd.test", name, httpx.Client(transport=httpx.MockTransport(page)))


def reporter(page, detail="normal", changes=lambda name: name in ("edit", "bash")):
    return Reporter(client(page), changes, detail)


def flush(r: Reporter):
    """Send what the reporter queued, without its threads."""
    while not r._out.empty():
        r.client.call(r._out.get())


# -- the client -----------------------------------------------------------------
def test_claim_takes_the_next_free_name_and_the_detail_level():
    page = FakePage(taken={"proj"}, detail="brief")
    c = client(page)
    assert c.claim() == "brief"
    assert c.name == "proj-2"
    assert "X-AWD-Session" in c.http.headers


def test_unreachable_page_is_an_awd_error():
    def down(request):
        raise httpx.ConnectError("refused")
    c = AwdClient("http://awd.test", "proj", httpx.Client(transport=httpx.MockTransport(down)))
    with pytest.raises(awd.AwdError, match="can't reach the work display"):
        c.claim()


def test_tab_name_is_the_folder_in_safe_characters():
    assert tab_name("tiny cli/ä") == "tiny-cli"
    assert tab_name("???") == "tai"


# -- what the reporter sends ------------------------------------------------------
def turn(r, *events):
    for ev in events:
        r.event(ev)
    flush(r)


def test_a_turn_logs_changing_calls_and_the_reply_then_goes_idle():
    page = FakePage()
    r = reporter(page)
    r.user("fix the bug")
    turn(r, ToolStart("1", "read", "read a.py"), ToolEnd("1", "read", "x"),
         ToolStart("2", "edit", "edit a.py"), ToolEnd("2", "edit", "ok"),
         ToolStart("3", "bash", "bash pytest"), ToolEnd("3", "bash", "1 failed\nmore", ok=False),
         Notice("Asked the model to check its work"), Notice("Message from the page: hi"),
         TextDelta("Fixed it.\nDetails"), TurnEnd("done"))
    assert page.logs() == ["**In tai:** fix the bug", "`edit a.py`", "`bash pytest` — failed",
                           "Asked the model to check its work", "Fixed it.\nDetails"]
    assert page.states() == [("working", "fix the bug"), ("idle", "Fixed it.")]


def test_detail_brief_logs_only_the_reply_and_full_logs_everything():
    events = (TextDelta("Looking."), ToolStart("1", "read", "read a.py"), ToolEnd("1", "read", "x"),
              ToolStart("2", "bash", "bash make"), ToolEnd("2", "bash", "error 1\nerror 2", ok=False),
              Notice("note"), TextDelta("Done."), TurnEnd("done"))
    brief, full = FakePage(), FakePage()
    turn(reporter(brief, "brief"), *events)
    turn(reporter(full, "full"), *events)
    assert brief.logs() == ["Done."]
    assert full.logs() == ["Looking.", "`read a.py`", "`bash make` — failed\n```\nerror 1\nerror 2\n```", "note", "Done."]


def test_turn_end_states():
    page = FakePage()
    r = reporter(page)
    turn(r, TurnEnd("error", "device gone"), TurnEnd("interrupted"), TurnEnd("split"),
         Compacted("sum", 40, 6))
    assert page.states() == [("error", "device gone"), ("idle", "Interrupted"),
                             ("waiting", "Approve the list of wishes in tai")]
    assert "Error: device gone" in page.logs()
    assert any("compacted" in line for line in page.logs())


def test_plan_is_sent_whole_once_then_only_changes():
    plan = Plan()
    first = plan.calls("goal", [Task("a", "in_progress"), Task("b", "pending")])
    assert first == [Call("PUT", "/plan", {"goal": "goal", "tasks": [
        {"id": "1", "title": "a", "status": "in_progress"}, {"id": "2", "title": "b", "status": "pending"}]})]
    assert plan.calls("goal", [Task("a", "done"), Task("b", "in_progress")]) == [
        ("PATCH", "/tasks/1", {"status": "done"}), ("PATCH", "/tasks/2", {"status": "in_progress"})]
    assert plan.calls("goal", [Task("a", "done"), Task("b", "in_progress")]) == []
    assert plan.calls("goal", [Task("a", "done"), Task("b", "done"), Task("c", "pending")])[0].method == "PUT"


def test_rows_for_wishes_and_phases():
    wishes = SimpleNamespace(wishes=["w1", "w2", "w3"], at=2, active=True)
    assert split_rows(wishes) == [("w1", "done"), ("w2", "in_progress"), ("w3", "pending")]
    wishes.active = False
    assert split_rows(wishes) == [("w1", "done"), ("w2", "done"), ("w3", "skipped")]
    phases = [SimpleNamespace(name="explore", goal="look", status="done"),
              SimpleNamespace(name="plan", goal="decide", status="active")]
    assert phase_rows(phases) == [("explore: look", "done"), ("plan: decide", "in_progress")]


# -- messages from the page -----------------------------------------------------------
def test_page_messages_reach_on_message_and_are_confirmed_and_detail_changes_the_level():
    page = FakePage()
    page.inbox = [{"id": "a", "text": "Detail: brief. Report little."},
                  {"id": "b", "text": "Commit only", "re": "Commit and push?"},
                  {"id": "c", "text": "(image)", "images": [{"url": "/media/x"}]}]
    r = reporter(page)
    got = []
    r.on_message = got.append
    r.start()
    try:
        for _ in range(250):
            if len(page.read) == 3:
                break
            threading.Event().wait(0.02)
    finally:
        r.close()
    assert r.detail == "brief"
    assert got == ['(answering "Commit and push?") Commit only',
                   "(image)\n\n[1 image(s) were attached on the page; tai can't pass them on yet.]"]
    assert sorted(page.read) == ["a", "b", "c"]
    assert page.states()[-1] == ("idle", "tai agent closed")


def test_page_text_plain():
    assert page_text({"text": "hi"}) == "hi"


def test_an_unreachable_page_is_reported_once():
    calls = []

    def down(request):
        calls.append(1)
        raise httpx.ConnectError("refused")
    r = Reporter(AwdClient("http://awd.test", "p", httpx.Client(transport=httpx.MockTransport(down))), lambda n: False)
    problems = []
    r.on_problem = problems.append
    r.state(awd.Status("working"))
    r.state(awd.Status("idle"))
    r._out.put(None)
    r._send_loop()
    assert len(problems) == 1 and len(calls) == 2


# -- where to report ------------------------------------------------------------------
class Settings:
    def __init__(self, value):
        self.store = SimpleNamespace(get_setting=lambda key: value)


@pytest.mark.parametrize("flag,setting,url", [
    (None, None, None), (None, "off", None), (None, "on", awd.DEFAULT_URL),
    (None, "http://h:9", "http://h:9"), (True, None, awd.DEFAULT_URL), (True, "http://h:9", "http://h:9"),
    (False, "on", None)])
def test_awd_url_from_the_flag_and_the_setting(flag, setting, url):
    assert awd_url(Settings(setting), AgentRequest(awd=flag)) == url


# -- the loop and the TUI -------------------------------------------------------------
def text_reply(*parts):
    return [{"choices": [{"delta": {"content": p}}]} for p in parts]


def tool_reply(name, args, call_id="c1"):
    call = {"index": 0, "id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}
    return [{"choices": [{"delta": {"tool_calls": [call]}}]}]


class FakeModel:
    def __init__(self, *replies, before=None):
        self.replies, self.requests, self.before = list(replies), [], before

    def chat_stream(self, model, messages, **kw):
        if self.before:
            self.before(len(self.requests))
        self.requests.append([dict(m) for m in messages])
        yield from self.replies.pop(0)


def agent_with(tmp_path, *replies, before=None):
    cfg = AgentConfig(model_id="m", system="SYS", ctx=ToolContext(root=tmp_path.resolve()))
    return Agent(FakeModel(*replies, before=before), cfg, lambda *a: Decision.ALLOW, Transcript([]))


def test_a_message_during_a_turn_reaches_the_model_after_its_step(tmp_path):
    (tmp_path / "a.txt").write_text("x")
    agent = agent_with(tmp_path, tool_reply("read", {"path": "a.txt"}), text_reply("ok, in blue"),
                       before=lambda n: agent.inbox.put("make it blue") if n == 0 else None)
    events = list(agent.run("style it"))
    notices = [e.text for e in events if isinstance(e, Notice)]
    assert "Message from the page: make it blue" in notices
    last = agent.client.requests[1]
    assert last[-1] == {"role": "user", "content": "The user sent this while you were working:\nmake it blue"}
    assert events[-1] == TurnEnd("done")


def test_a_message_with_the_final_reply_keeps_the_turn_going(tmp_path):
    agent = agent_with(tmp_path, text_reply("Done."), text_reply("Changed."),
                       before=lambda n: agent.inbox.put("one more thing") if n == 0 else None)
    agent.config.recheck = False
    events = list(agent.run("do it"))
    assert len(agent.client.requests) == 2 and events[-1] == TurnEnd("done")


def test_leftover_messages_go_before_the_next_turn(tmp_path):
    agent = agent_with(tmp_path, text_reply("Hi."))
    agent.inbox.put("from the page")
    list(agent.run("hello"))
    users = [m["content"] for m in agent.client.requests[0] if m["role"] == "user"]
    assert users == ["from the page", "hello"]


def test_tui_starts_a_turn_for_a_page_message_and_reports_it(tmp_path):
    async def main():
        page = FakePage()
        r = reporter(page)
        agent = agent_with(tmp_path, text_reply("Blue it is."))
        app = AgentApp(agent, AppInfo("t", awd=r))  # tai agent sets info.awd the same way, before run
        async with app.run_test(size=(100, 30)) as pilot:
            app.awd.page_message("make it blue")
            for _ in range(250):
                if not app.busy and agent.messages:
                    break
                await pilot.pause(0.02)
            assert agent.messages[0] == {"role": "user", "content": "make it blue"}
            app.busy = True  # a turn runs: the next message waits for the agent's next step
            app.awd.page_message("and bold")
            assert agent.take_inbox() == ["and bold"]
            app.busy = False
        r.close()
        assert ("working", "make it blue") in page.states()
        assert "Blue it is." in page.logs()
        assert not any(line.startswith("**In tai:**") for line in page.logs())  # not typed in tai
    asyncio.run(main())


def test_split_wishes_become_the_plan_on_the_page(tmp_path):
    from test_agent_split import REQUEST, make_app as split_app
    from test_agent_tui import texts, wait_until
    from tai.agent.split_ui import WishesScreen

    async def main():
        page = FakePage()
        r = reporter(page)
        app, _ = split_app(tmp_path, text_reply("add a cancel command\nbill Anna"), text_reply("Built one."),
                           text_reply("Built two."), split=REQUEST, awd=r)
        async with app.run_test(size=(100, 40)) as pilot:
            await wait_until(pilot, lambda: isinstance(app.screen, WishesScreen))
            await pilot.press("ctrl+s")
            await wait_until(pilot, lambda: "All wishes are built" in texts(app))
        r.close()
        plans = [(m, p.rsplit("/", 2)[-2:], b) for m, p, b in page.calls if "/plan" in p or "/tasks/" in p]
        assert plans[0] == ("PUT", ["proj", "plan"], {"goal": REQUEST, "tasks": [
            {"id": "1", "title": "add a cancel command", "status": "in_progress"},
            {"id": "2", "title": "bill Anna", "status": "pending"}]})
        assert [(p[1], b) for m, p, b in plans[1:]] == [("1", {"status": "done"}), ("2", {"status": "in_progress"}),
                                                        ("2", {"status": "done"})]
        assert ("waiting", "Approve the list of wishes in tai") in page.states()
        assert ("working", "wish 2/2 — bill Anna") in page.states()
    asyncio.run(main())


def test_a_permission_question_shows_as_waiting(tmp_path):
    from test_agent_tui import make_app as tui_app, send, wait_until
    from tai.agent.tui import PermissionScreen

    (tmp_path / "a.txt").write_text("hello\n")

    async def main():
        page = FakePage()
        app = tui_app(tmp_path, tool_reply("edit", {"path": "a.txt", "old_string": "hello", "new_string": "bye"}),
                      text_reply("Changed it."))
        app.info.awd = r = reporter(page)
        async with app.run_test(size=(100, 30)) as pilot:
            await send(pilot, "change")
            await wait_until(pilot, lambda: isinstance(app.screen, PermissionScreen))
            app.awd.page_message("use goodbye instead")  # the turn runs: the model gets it after this step
            await pilot.press("y")
            await wait_until(pilot, lambda: not app.busy)
        r.close()
        states = page.states()
        assert states[:4] == [("working", "change"), ("waiting", "Waiting for you in tai: Edit a.txt"),
                              ("working", ""), ("idle", "Changed it.")]
        users = [m["content"] for m in app.agent.messages if m["role"] == "user"]
        assert users == ["change", "The user sent this while you were working:\nuse goodbye instead"]
    asyncio.run(main())
