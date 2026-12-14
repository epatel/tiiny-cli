"""One wish at a time: splitting a request, the fresh conversation per wish, and /split in the TUI."""

import asyncio
from types import SimpleNamespace

import pytest
from click.testing import CliRunner
from test_agent_phases import FakeClient, text_reply, tool_reply
from test_agent_tui import send, texts, wait_until
from textual.widgets import TextArea

from tai import cli as cli_mod
from tai.agent.command import SessionSink
from tai.agent.loop import Agent, AgentConfig, Decision, TurnEnd
from tai.agent.split import Splitter, parse, reworded
from tai.agent.split_ui import WishesScreen
from tai.agent.tools import ToolContext
from tai.agent.tui import AgentApp, AppInfo
from tai.client import TiinyError
from tai.db import Store

REQUEST = "add a cancel command. then `bill Anna` should show a total"


def make_agent(root, *replies):
    client = FakeClient(*replies)
    agent = Agent(client, AgentConfig(model_id="m", system="SYS", ctx=ToolContext(root=root.resolve())),
                  lambda *a: Decision.ALLOW)
    return agent, client


def make_app(root, *replies, **info):
    agent, client = make_agent(root, *replies)
    return AgentApp(agent, AppInfo("test", **info)), client


def asked(agent):
    splitter = Splitter(agent)
    splitter.request = REQUEST
    return splitter


def test_parse_drops_bullets_numbers_and_empty_lines():
    assert parse("1. add it\n\n- `bill Anna`\n2) 3 rooms\n 4 rooms ") == ["add it", "`bill Anna`", "3 rooms", "4 rooms"]


def test_reworded_finds_wishes_the_user_did_not_write():
    assert reworded(REQUEST, ["Add a cancel command", "bill Anna should show a total"]) == []
    assert reworded(REQUEST, ["add a cancel", "add a can", "support undo"]) == ["add a can", "support undo"]


def test_propose_leaves_the_conversation_alone(tmp_path):
    agent, client = make_agent(tmp_path, text_reply("- add a cancel command\n", "- `bill Anna` should show a total"))
    agent.messages.append({"role": "user", "content": "before"})
    splitter = asked(agent)
    assert list(splitter.propose())[-1] == TurnEnd("split")
    assert splitter.wishes == ["add a cancel command", "`bill Anna` should show a total"]
    assert REQUEST in client.requests[0]["messages"][-1]["content"]
    assert client.requests[0]["tools"] == [] and client.requests[0]["messages"][0]["content"] != "SYS"
    assert agent.messages == [{"role": "user", "content": "before"}]


def test_an_empty_answer_keeps_the_request_whole(tmp_path):
    agent, _ = make_agent(tmp_path, tool_reply("ls", {}))
    splitter = asked(agent)
    list(splitter.propose())
    assert splitter.wishes == [REQUEST]


def test_propose_reports_a_device_error(tmp_path):
    agent, client = make_agent(tmp_path)

    def broken(*a, **kw):
        raise TiinyError("gone")
        yield
    client.chat_stream = broken
    assert list(asked(agent).propose()) == [TurnEnd("error", "gone")]


def test_esc_stops_the_splitting(tmp_path):
    agent, _ = make_agent(tmp_path, text_reply("add a", " cancel", " command"))
    events = []
    for ev in asked(agent).propose():
        agent.cancel()
        events.append(ev)
    assert events[-1] == TurnEnd("interrupted") and agent.on_cancel == []


def test_each_wish_starts_fresh_and_sees_the_whole_request(tmp_path):
    agent, _ = make_agent(tmp_path)
    agent.config.tools["start_phases"] = offer = object()
    splitter = asked(agent)
    splitter.start(["one", "two"])
    assert REQUEST in agent.config.system and "start_phases" not in agent.config.tools
    assert splitter.begin() == "one" and agent.nudges.wish == "one"
    agent.messages.append({"role": "user", "content": "one"})
    assert splitter.begin(again=True) == "one" and agent.messages == []
    assert splitter.begin() == "two" and splitter.last and splitter.label() == "wish 2/2"
    assert splitter.status() == "- ✓ one\n- ▶ two"
    splitter.stop()
    assert agent.config.system == "SYS" and agent.config.tools["start_phases"] is offer and splitter.label() == ""
    assert agent.nudges.wish == ""


@pytest.mark.parametrize("reply, asking", [("Done.", False), ("Which **room?**", True), ("Why? Because. Done", False)])
def test_asking(tmp_path, reply, asking):
    agent, _ = make_agent(tmp_path)
    agent.messages.append({"role": "assistant", "content": reply})
    assert Splitter(agent).asking is asking


def test_tui_edit_the_list_then_build_every_wish(tmp_path):
    async def main():
        saved = []
        app, client = make_app(tmp_path, text_reply("add a cancel command\nshow a sum"), text_reply("Built one."),
                               text_reply("Built two."), split=REQUEST, on_new_context=saved.append)
        async with app.run_test(size=(100, 40)) as pilot:
            await wait_until(pilot, lambda: isinstance(app.screen, WishesScreen))
            assert "1 of them not word for word" in app.screen.note
            app.screen.query_one("#wishes", TextArea).text = "add a cancel command\nbill Anna"
            await pilot.press("ctrl+s")
            await wait_until(pilot, lambda: "All wishes are built" in texts(app))
            assert [r["messages"][1:] for r in client.requests[1:]] == [
                [{"role": "user", "content": "add a cancel command"}], [{"role": "user", "content": "bill Anna"}]]
            assert saved == ["wish 1/2 — add a cancel command", "wish 2/2 — bill Anna"]
            assert app.agent.config.system == "SYS" and "wish" not in app._title()
    asyncio.run(main())


def test_tui_escape_starts_nothing(tmp_path):
    async def main():
        app, client = make_app(tmp_path, text_reply("add a cancel command"))
        async with app.run_test(size=(100, 40)) as pilot:
            await send(pilot, "/split add a cancel command")
            await wait_until(pilot, lambda: isinstance(app.screen, WishesScreen))
            assert "Only one wish" in app.screen.note
            await pilot.press("escape")
            await wait_until(pilot, lambda: "Nothing started" in texts(app))
            assert len(client.requests) == 1 and not app.split.splitter.active
    asyncio.run(main())


def test_tui_pauses_on_a_question_and_goes_on_after_the_answer(tmp_path):
    async def main():
        app, client = make_app(tmp_path, text_reply("add a cancel command\nbill Anna"), text_reply("By name or by number?"),
                               text_reply("Built it."), text_reply("Built two."), split=REQUEST)
        async with app.run_test(size=(100, 40)) as pilot:
            await wait_until(pilot, lambda: isinstance(app.screen, WishesScreen))
            await pilot.press("ctrl+s")
            await wait_until(pilot, lambda: "Paused at wish 1/2" in texts(app))
            assert len(client.requests) == 2
            await send(pilot, "by number")
            await wait_until(pilot, lambda: "All wishes are built" in texts(app))
            assert client.requests[2]["messages"][-1]["content"] == "by number"
    asyncio.run(main())


def test_tui_redo_next_and_stop(tmp_path):
    async def main():
        question = text_reply("Sure?")
        app, client = make_app(tmp_path, text_reply("add a cancel command\nbill Anna"), question, question, question,
                               split=REQUEST)
        async with app.run_test(size=(100, 40)) as pilot:
            await wait_until(pilot, lambda: isinstance(app.screen, WishesScreen))
            await pilot.press("ctrl+s")
            for n, command in ((2, "/split redo"), (3, "/split next"), (4, "/split stop")):
                await wait_until(pilot, lambda: len(client.requests) == n and not app.busy)
                await send(pilot, command)
            await wait_until(pilot, lambda: "Stopped. The changes" in texts(app))
            asked = [r["messages"][-1]["content"] for r in client.requests[1:]]
            assert asked == ["add a cancel command", "add a cancel command", "bill Anna"]
            assert app.agent.config.system == "SYS"
    asyncio.run(main())


@pytest.mark.parametrize("args, message", [(["--split"], "needs a TASK"), (["--split", "-c", "x"], "leave out"),
                                           (["--split", "--phase", "x"], "either")])
def test_cli_refuses_what_does_not_fit(args, message):
    result = CliRunner().invoke(cli_mod.cli, ["agent", *args])
    assert result.exit_code == 2 and message in result.output


def test_building_the_same_wish_again_gets_a_session_name_of_its_own(tmp_path):
    store = Store(tmp_path / "t.db")
    sink = SessionSink(store, SimpleNamespace(model=SimpleNamespace(id="m"), root=tmp_path, sid=0))
    for _ in range(3):
        sink.new("wish 1/2 — " + "x" * 200)
    names = [row["name"] for row in store.sessions()]
    assert len(set(names)) == 3 and all(name.startswith("wish 1/2 — x") for name in names)
