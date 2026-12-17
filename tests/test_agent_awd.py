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
        if path.endswith("/questions"):
            return httpx.Response(200, json={"ok": True, "id": f"q{len(self.calls)}"})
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
    assert split_rows(wishes) == [Task("w1", "done"), Task("w2", "in_progress"), Task("w3", "pending")]
    wishes.active = False
    assert split_rows(wishes) == [Task("w1", "done"), Task("w2", "done"), Task("w3", "skipped")]
    phases = [SimpleNamespace(name="explore", goal="look", status="done"),
              SimpleNamespace(name="plan", goal="decide", status="active")]
    assert phase_rows(phases) == [Task("explore: look", "done"), Task("plan: decide", "in_progress")]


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


def build_split(tmp_path, *replies, own_list=False) -> FakePage:
    """`/split REQUEST` in the TUI, the list approved as proposed, every wish built; the page it reported to."""
    from test_agent_split import REQUEST, make_app as split_app
    from test_agent_tui import texts, wait_until
    from tai.agent.plan import make_plan_tool
    from tai.agent.split_ui import WishesScreen

    async def main():
        app, _ = split_app(tmp_path, text_reply("add a cancel command\nbill Anna"), *replies, split=REQUEST, awd=r)
        if own_list:
            app.agent.config.tools["plan"] = make_plan_tool(app.awd.tasks)
        async with app.run_test(size=(100, 40)) as pilot:
            await wait_until(pilot, lambda: isinstance(app.screen, WishesScreen))
            await pilot.press("ctrl+s")
            await wait_until(pilot, lambda: "All wishes are built" in texts(app))
        r.close()

    page = FakePage()
    r = reporter(page)
    asyncio.run(main())
    return page


def test_split_wishes_become_the_plan_on_the_page(tmp_path):
    from test_agent_split import REQUEST

    page = build_split(tmp_path, text_reply("Built one."), text_reply("Built two."))
    plans = [(m, p.rsplit("/", 2)[-2:], b) for m, p, b in page.calls if "/plan" in p or "/tasks/" in p]
    assert plans[0] == ("PUT", ["proj", "plan"], {"goal": REQUEST, "tasks": [
        {"id": "1", "title": "add a cancel command", "status": "in_progress"},
        {"id": "2", "title": "bill Anna", "status": "pending"}]})
    assert [(p[1], b) for m, p, b in plans[1:]] == [("1", {"status": "done"}), ("2", {"status": "in_progress"}),
                                                    ("2", {"status": "done"})]
    assert ("waiting", "Approve the list of wishes in tai") in page.states()
    assert ("working", "wish 2/2 — bill Anna") in page.states()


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


# -- the plan tool (step 2) --------------------------------------------------------------
def test_plan_hint_names_the_tool():
    from tai.agent.plan import HINT, TaskList, make_plan_tool

    assert f"`{make_plan_tool(TaskList()).name}`" in HINT


def test_plan_tool_keeps_the_list_and_checks_numbers(tmp_path):
    from tai.agent.plan import TaskList, make_plan_tool
    from tai.agent.tools import ToolError

    tasks = TaskList()
    tool, ctx = make_plan_tool(tasks), ToolContext(root=tmp_path)
    with pytest.raises(ToolError, match="send `tasks` first"):
        tool.run({"done": [1]}, ctx)
    assert tool.run({"tasks": ["Write greet.py", " ", "Test it"], "doing": 1}, ctx) == (
        "1. [>] Write greet.py\n2. [ ] Test it")
    assert tool.run({"done": "1", "doing": 2}, ctx) == "1. [x] Write greet.py\n2. [>] Test it"
    with pytest.raises(ToolError, match="No task 3"):
        tool.run({"done": [3]}, ctx)
    with pytest.raises(ToolError, match="task numbers"):
        tool.run({"done": ["first"]}, ctx)
    assert tool.grant is None  # never asks


def test_nested_plans_send_subtask_ids():
    plan = Plan()
    rows = [Task("wish", "in_progress", (Task("a", "pending"), Task("b", "pending")))]
    assert plan.calls("g", rows)[0].body["tasks"] == [{"id": "1", "title": "wish", "status": "in_progress", "subtasks": [
        {"id": "1.1", "title": "a", "status": "pending"}, {"id": "1.2", "title": "b", "status": "pending"}]}]
    rows = [Task("wish", "in_progress", (Task("a", "done"), Task("b", "in_progress")))]
    assert plan.calls("g", rows) == [Call("PATCH", "/tasks/1.1", {"status": "done"}),
                                     Call("PATCH", "/tasks/1.2", {"status": "in_progress"})]


def plan_app(tmp_path, page, *replies):
    from test_agent_tui import make_app as tui_app
    from tai.agent.plan import make_plan_tool

    app = tui_app(tmp_path, *replies)
    app.info.awd = r = reporter(page)
    app.agent.config.tools["plan"] = make_plan_tool(app.awd.tasks)
    return app, r


def test_the_agents_list_is_the_plan_of_a_plain_request(tmp_path):
    from test_agent_tui import send, wait_until

    async def main():
        page = FakePage()
        app, r = plan_app(tmp_path, page, tool_reply("plan", {"tasks": ["Write it", "Test it"], "doing": 1}),
                          tool_reply("plan", {"done": [1], "doing": 2}, "c2"), text_reply("Done."))
        async with app.run_test(size=(100, 30)) as pilot:
            await send(pilot, "greet")
            await wait_until(pilot, lambda: not app.busy)
            await pilot.press("ctrl+l")  # /clear: the list goes too
        r.close()
        plans = [(m, p.split("/proj")[-1], b) for m, p, b in page.calls if "/plan" in p or "/tasks/" in p]
        assert plans == [
            ("PUT", "/plan", {"goal": "greet", "tasks": [{"id": "1", "title": "Write it", "status": "in_progress"},
                                                         {"id": "2", "title": "Test it", "status": "pending"}]}),
            ("PATCH", "/tasks/1", {"status": "done"}), ("PATCH", "/tasks/2", {"status": "in_progress"}),
            ("PUT", "/plan", {"goal": "", "tasks": []})]
    asyncio.run(main())


def test_the_agents_list_goes_under_the_wish_it_works_on(tmp_path):
    page = build_split(tmp_path, tool_reply("plan", {"tasks": ["code", "test"], "doing": 1}), text_reply("Built one."),
                       text_reply("Built two."), own_list=True)
    puts = [b["tasks"] for m, p, b in page.calls if p.endswith("/plan")]
    assert puts[1][0]["subtasks"] == [{"id": "1.1", "title": "code", "status": "in_progress"},
                                      {"id": "1.2", "title": "test", "status": "pending"}]
    assert "subtasks" not in puts[-1][1]  # wish 2 starts with a new conversation and no list


# -- questions on the page --------------------------------------------------------------
def asking(questions, q):
    """Ask on a thread; returns a function that gives the answer (or the error)."""
    from tai.agent.awd_ask import AskCancelled

    out = {}

    def run():
        try:
            out["answer"] = questions.ask(q)
        except AskCancelled as e:
            out["error"] = str(e)
    t = threading.Thread(target=run)
    t.start()
    for _ in range(250):
        if questions.asking and questions._open[q.text.strip()].qid:
            break
        threading.Event().wait(0.01)
    return lambda: (t.join(5), out)[1]


def answered(page):
    return [b for m, p, b in page.calls if p.endswith("/questions/answered")]


def test_a_question_is_answered_on_the_page():
    from tai.agent.awd_ask import PageQuestions, Question

    page = FakePage()
    questions = PageQuestions(client(page))
    result = asking(questions, Question("Which colour?", ("Blue", "Red")))
    assert page.calls[0][2] == {"text": "Which colour?", "options": ["Blue", "Red"]}
    assert not questions.take({"id": "m1", "text": "unrelated"})
    assert questions.take({"id": "m2", "text": "Blue", "re": "Which colour?"})
    assert result() == {"answer": "Blue"}
    assert not questions.asking and answered(page) == []  # the page closed it itself


def test_an_answer_typed_in_tai_closes_the_question_on_the_page():
    from tai.agent.awd_ask import PageQuestions, Question

    page = FakePage()
    questions = PageQuestions(client(page))
    result = asking(questions, Question("Name?"))
    assert questions.answer_here("Anna")
    assert result() == {"answer": "Anna"}
    for _ in range(250):
        if answered(page):
            break
        threading.Event().wait(0.01)
    assert answered(page) == [{"text": "Anna", "id": "q1"}]
    assert not questions.answer_here("late")  # nothing is asked now


def test_esc_and_timeouts_stop_waiting_and_close_the_question():
    from tai.agent.awd_ask import CANCELLED, PageQuestions, Question

    page = FakePage()
    questions = PageQuestions(client(page))
    result = asking(questions, Question("Go on?"))
    questions.cancel()
    assert result() == {"error": "interrupted"}
    assert asking(questions, Question("Still there?", timeout=0.3))() == {"error": "no answer within 0s"}
    assert [b["text"] for b in answered(page)] == [CANCELLED, CANCELLED]


def test_the_ask_tool_in_the_tui_takes_an_answer_typed_in_tai(tmp_path):
    from test_agent_tui import make_app as tui_app, send, texts, wait_until
    from tai.agent.awd_ask import PageQuestions, make_page_ask_tool

    async def main():
        page = FakePage()
        app = tui_app(tmp_path, tool_reply("ask", {"question": "Which name?", "choices": ["Anna", "Bo"]}),
                      text_reply("Using Bo."))
        app.info.awd = r = reporter(page)
        questions = PageQuestions(r.client)
        r.answers, app.awd.questions = questions.take, questions
        app.agent.config.tools["ask"] = make_page_ask_tool(questions)
        async with app.run_test(size=(100, 30)) as pilot:
            await send(pilot, "greet")
            await wait_until(pilot, lambda: questions.asking and "Answer there, or type" in texts(app))
            await send(pilot, "Bo")
            await wait_until(pilot, lambda: not app.busy)
        r.close()
        result = next(m for m in app.agent.messages if m["role"] == "tool")
        assert result["content"] == "The user answered: Bo"
    asyncio.run(main())


def test_the_reporter_gives_answers_to_the_questions_and_the_rest_to_the_agent():
    page = FakePage()
    page.inbox = [{"id": "a", "text": "Bo", "re": "Which name?"}, {"id": "b", "text": "also hi"}]
    r = reporter(page)
    got, taken = [], []
    r.on_message = got.append
    r.answers = lambda m: m.get("re") == "Which name?" and not taken.append(m["text"])
    r.start()
    for _ in range(250):
        if len(page.read) == 2:
            break
        threading.Event().wait(0.02)
    r.close()
    assert taken == ["Bo"] and got == ["also hi"]
