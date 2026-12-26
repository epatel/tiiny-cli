"""The agent loop, independent of any UI.

``Agent.run(text)`` yields events while it streams the model's reply, asks the
``approve`` callback before tools that change things, runs tools, feeds results
back and repeats until the model answers without tool calls. Every message it
appends is also passed to ``on_message`` so the caller can persist it.
"""

from __future__ import annotations

import itertools
import json
import queue
import threading
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import dataclass, field
from enum import Enum
from typing import Protocol

from tai.agent.nudges import Nudges
from tai.agent.tools import TOOLS, Preview, Tool, ToolContext, ToolError
from tai.client import StreamAbort, TiinyError

MAX_STEPS = 200  # model calls per user turn (a runaway guard); 0 = no limit
DENIED = "The user denied this tool call. Do not retry it; ask what to do instead or take another approach."
INTERRUPTED = "Interrupted by the user before this tool ran."
HEARD = "The user sent this while you were working:\n{text}"
FROM_PAGE = "Message from the page: "  # the notice for an inbox message


class Decision(Enum):
    ALLOW = "allow"
    ALWAYS = "always"  # allow this and future calls in the same permission group
    DENY = "deny"


@dataclass
class TextDelta:
    text: str


@dataclass
class ReasoningDelta:
    text: str


@dataclass
class ToolStart:
    call_id: str
    name: str
    label: str


@dataclass
class ToolEnd:
    call_id: str
    name: str
    result: str
    ok: bool = True
    denied: bool = False


@dataclass
class TurnEnd:
    reason: str  # done | max_steps | interrupted | error
    error: str | None = None


@dataclass
class Notice:
    """Something the user should know that isn't model output, e.g. a model reload."""
    text: str


@dataclass
class Usage:
    """Token counts the device reports at the end of each model request. ``total`` is the
    whole conversation as the model saw it plus its reply: how full the context is."""
    prompt: int
    completion: int

    @property
    def total(self) -> int:
        return self.prompt + self.completion


@dataclass
class PromptProgress:
    """The model reading the prompt, before its first token. Counts only tokens it must
    read now: the device reuses what it already read in the previous step (its cache)."""
    done: int
    total: int


@dataclass
class ToolCallProgress:
    """A tool call being written: its arguments (e.g. a whole file for `write`) stream in
    before the call can run."""
    name: str
    chars: int


@dataclass
class SummaryProgress:
    """The model writing the summary that compacts the conversation."""
    chars: int


@dataclass
class Compacted:
    """The conversation was replaced by ``summary`` plus its last ``kept`` messages."""
    summary: str
    before: int  # messages before
    kept: int


Event = (TextDelta | ReasoningDelta | ToolStart | ToolEnd | TurnEnd | Notice | Usage | PromptProgress
         | ToolCallProgress | SummaryProgress | Compacted)
Approver = Callable[[Tool, dict, Preview], Decision]


class Compactor(Protocol):
    """Compaction as the loop sees it (``tai.agent.compact.Compactor``)."""
    def new_turn(self) -> None: ...
    def due(self) -> bool: ...
    def run(self) -> Iterator[Event]: ...


@dataclass
class ContextUse:
    """How full the model's context is: ``tokens`` used out of ``window`` (0 = unknown)."""
    tokens: int
    window: int

    @property
    def share(self) -> float:
        return self.tokens / self.window if self.window else 0.0

    @property
    def pct(self) -> int:
        return int(self.share * 100)


@dataclass
class Budget:
    """How much of the context window a run may fill: at ``wrap_up_at`` the model is told
    to wrap up (``wrap_up`` with ``{pct}``, once), at ``stop_at`` the turn ends."""
    wrap_up: str
    wrap_up_at: float = 0.80
    stop_at: float = 0.95

    def state(self, use: ContextUse) -> str:
        """Returns "stop", "wrap_up" or ""."""
        share = use.share
        return "stop" if share >= self.stop_at else "wrap_up" if share >= self.wrap_up_at else ""


@dataclass
class AgentConfig:
    model_id: str
    system: str
    ctx: ToolContext
    extra: dict = field(default_factory=dict)  # extra request fields
    max_steps: int = MAX_STEPS  # 0 = no limit; not applied in phased work (the budget ends a phase)
    tools: dict[str, Tool] = field(default_factory=lambda: dict(TOOLS))  # built-ins + skill + MCP
    context_window: int = 0  # the model's context size in tokens; 0 = unknown (no budget checks)
    nudges: bool = True  # continue after an announced-but-not-done reply; break fix loops (agent/nudges.py)
    recheck: bool = True  # before a turn that changed files ends, check the task's requirements one by one
    trusted: bool = False  # calls a tool's ``auto`` clears (edits in the project, sandboxed bash) don't ask


@dataclass
class Transcript:
    """The conversation so far; ``on_message`` sees every appended message (for saving),
    ``on_replace`` the whole new conversation after compaction."""
    messages: list[dict] = field(default_factory=list)
    on_message: Callable[[dict], None] = lambda m: None
    on_replace: Callable[[list[dict]], None] = lambda msgs: None

    def append(self, msg: dict) -> None:
        self.messages.append(msg)
        self.on_message(msg)

    def replace(self, messages: list[dict]) -> None:
        self.messages[:] = messages
        self.on_replace(list(messages))


class _Accumulator:
    """Rebuilds one assistant message from streamed chat-completion deltas."""

    def __init__(self) -> None:
        self.text: list[str] = []
        self.calls: dict[int, dict] = {}

    def add(self, delta: dict) -> None:
        if delta.get("content"):
            self.text.append(delta["content"])
        for tc in delta.get("tool_calls") or []:
            call = self.calls.setdefault(tc.get("index", 0),
                                         {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
            call["id"] = tc.get("id") or call["id"]
            fn = tc.get("function") or {}
            call["function"]["name"] += fn.get("name") or ""
            call["function"]["arguments"] += fn.get("arguments") or ""

    def message(self) -> dict:
        msg: dict = {"role": "assistant", "content": "".join(self.text) or None}
        if self.calls:
            msg["tool_calls"] = [self.calls[i] for i in sorted(self.calls)]
        return msg


@dataclass
class _Call:
    """A tool call as it stands in an assistant message."""
    raw: dict

    @property
    def args(self) -> dict | None:
        """None when the arguments aren't a JSON object (cut off by Esc, or badly written)."""
        try:
            args = json.loads(self.raw["function"]["arguments"] or "{}")
        except json.JSONDecodeError:
            return None
        return args if isinstance(args, dict) else None

    def sendable(self) -> dict:
        """With empty arguments in place of unreadable ones: the device refuses the whole conversation
        otherwise, on every later message. The call's tool result says what went wrong."""
        if self.args is not None:
            return self.raw
        return {**self.raw, "function": {**self.raw["function"], "arguments": "{}"}}


def _missing_text(tool: Tool, args: dict, missing: list[str]) -> str:
    """Says what the call lacked and what it had: a bare KeyError ('path') made the model repeat
    the same call, a 3,600-character text each time."""
    got = ", ".join(f"{k} ({len(v):,} characters)" if isinstance(v, str) and len(v) > 200 else k
                    for k, v in args.items()) or "nothing"
    need = ", ".join(tool.missing({}))
    return (f"Error: {tool.name} was called without {', '.join(missing)}. It got: {got}. Nothing was done. "
            f"Call {tool.name} again with every required argument ({need}); write the short ones first.")


def model_missing(e: TiinyError) -> bool:
    """The device's ways of saying a model isn't loaded (404 model_not_found)."""
    text = str(e)
    return "is not loaded" in text or "does not exist or is not running" in text or "model_not_found" in text


def _chunk_events(chunk: dict, acc: _Accumulator) -> Iterator[Event]:
    """Events for one streamed chunk; its delta also goes into ``acc``."""
    yield from _progress_events(chunk)
    delta = (chunk.get("choices") or [{}])[0].get("delta") or {}
    acc.add(delta)
    yield from _delta_events(delta)
    if delta.get("tool_calls"):
        call = acc.calls[max(acc.calls)]["function"]
        yield ToolCallProgress(call["name"], len(call["arguments"]))


def _progress_events(chunk: dict) -> Iterator[Event]:
    """Prompt reading progress (before the first token) and token counts (in the last chunk)."""
    p = chunk.get("prompt_progress")
    if p:
        cached = p.get("cache") or 0
        yield PromptProgress((p.get("processed") or 0) - cached, (p.get("total") or 0) - cached)
    u = chunk.get("usage")
    if u:
        yield Usage(u.get("prompt_tokens") or 0, u.get("completion_tokens") or 0)


def _delta_events(delta: dict) -> Iterator[Event]:
    if delta.get("reasoning_content"):
        yield ReasoningDelta(delta["reasoning_content"])
    if delta.get("content"):
        yield TextDelta(delta["content"])


class Agent:
    def __init__(self, client, config: AgentConfig, approve: Approver, transcript: Transcript | None = None):
        self.client, self.config, self.approve = client, config, approve
        self.transcript = transcript or Transcript()
        self.granted: set[str] = set()
        self._cancel = threading.Event()
        # Called when the model is no longer loaded (e.g. a tool ran `tai image`, which swapped
        # it out). Should load it again or raise TiinyError. None = just fail the turn.
        self.reload_model: Callable[[], None] | None = None
        self.on_cancel: list[Callable[[], None]] = []  # e.g. release a question waiting in the viewer
        self._abort: StreamAbort | None = None  # the model request in flight, ended by cancel()
        # Calls that need no permission although their tool asks (e.g. writes in a phase's work folder).
        self.auto_allow: Callable[[Tool, dict], bool] | None = None
        self.budget: Budget | None = None  # context limits for this run (phased work); None = none
        self.tokens = 0  # context used by the last model request
        self._wrapped = False  # the wrap-up message was sent in this context
        self._end: TurnEnd | None = None  # a tool asked to end the turn (end_turn)
        self.compactor: Compactor | None = None  # compacts the conversation when the context fills up
        self.nudges = Nudges()
        # Messages from the person that arrive while a turn runs (the work display page): the model
        # gets them after its current step. Any left over go in front of the next turn's text.
        self.inbox: queue.SimpleQueue[str] = queue.SimpleQueue()

    @property
    def messages(self) -> list[dict]:
        return self.transcript.messages

    def cancel(self) -> None:
        """Stop the current turn at the next safe point (between chunks or tools)."""
        self._cancel.set()
        if self._abort is not None:
            self._abort.fire()  # also when the device is silent: no chunk would come to check the flag
        for hook in self.on_cancel:
            hook()

    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()

    def clear(self) -> None:
        self.messages.clear()
        self.reset_context()

    def reset_context(self) -> None:
        """The conversation was emptied or replaced: forget its size and the wrap-up message."""
        self.tokens, self._wrapped = 0, False

    def start_turn(self) -> None:
        self._cancel.clear()
        self._end = None
        if self.compactor is not None:
            self.compactor.new_turn()

    def end_turn(self, end: TurnEnd) -> None:
        """From a tool: end the turn with ``end`` once this step's tools have run."""
        self._end = end

    def _append(self, msg: dict) -> None:
        self.transcript.append(msg)

    # -- turn ------------------------------------------------------------
    def run(self, text: str) -> Iterator[Event]:
        self.start_turn()
        yield from self._compact_if_due()
        for heard in self.take_inbox():
            self._append({"role": "user", "content": heard})
        self._append({"role": "user", "content": text})
        self.nudges.new_turn(text)
        try:
            yield from self._steps()
        except TiinyError as e:
            yield TurnEnd("error", str(e))

    def _step_range(self) -> Iterator[int]:
        """Phased work (a budget) and max_steps 0 have no step limit: the context ends them."""
        limit = self.config.max_steps
        return itertools.count() if self.budget is not None or not limit else iter(range(limit))

    def _steps(self) -> Iterator[Event]:
        for _ in self._step_range():
            msg = yield from self._stream_or_reload()
            self._append(msg)
            calls = msg.get("tool_calls") or []
            for call in calls:
                yield from self._call(call)
            events, stop = self._after_step(calls)
            yield from events
            if stop:
                return
            yield from self._compact_if_due()
        yield TurnEnd("max_steps")

    def _compact_if_due(self) -> Iterator[Event]:
        if self.compactor is not None and self.compactor.due():
            yield from self.compactor.run()

    def _after_step(self, calls: list) -> tuple[list[Event], bool]:
        """Events to yield after a step, and whether the turn ends."""
        if self._cancel.is_set():
            return [TurnEnd("interrupted")], True
        if self._end is not None:
            return [self._end], True
        heard = self.take_inbox()
        if heard:
            for text in heard:
                self._append({"role": "user", "content": HEARD.format(text=text)})
            return [Notice(FROM_PAGE + text) for text in heard], False
        if not calls:
            return self._no_calls()
        ask = self.nudges.after_step() if self.config.nudges else None
        if ask is not None:
            self._append({"role": "user", "content": ask})
            return [Notice("The model repeated the same call with the same result — asked it to go on, or to say whether the work is done")], False
        return self._budget_events()

    def take_inbox(self) -> list[str]:
        """The messages waiting in ``inbox``; empties it."""
        taken = []
        while not self.inbox.empty():
            taken.append(self.inbox.get_nowait())
        return taken

    def _no_calls(self) -> tuple[list[Event], bool]:
        """A reply without tool calls ends the turn, unless it only announced what it would do, or the
        task's requirements are still to be checked (``recheck``)."""
        nudge = self.nudges.after_reply(self.messages[-1]) if self.config.nudges else None
        if nudge is not None:
            self._append({"role": "user", "content": nudge})
            return [Notice("The model said what it would do but didn't do it — asked it to continue")], False
        check = self.nudges.before_done() if self.config.recheck and self.budget is None else None  # not in phases
        if check is None:
            return [TurnEnd("done")], True
        self._append({"role": "user", "content": check})
        return [Notice("Asked the model to check its work against the task's requirements")], False

    def _budget_events(self) -> tuple[list[Event], bool]:
        use = ContextUse(self.tokens, self.config.context_window)
        state = self.budget.state(use) if self.budget else ""
        pct = use.pct
        if state == "stop":
            return [Notice(f"Context {pct}% full — stopping here"), TurnEnd("context_full")], True
        if state == "wrap_up" and not self._wrapped:
            self._wrapped = True
            self._append({"role": "user", "content": self.budget.wrap_up.format(pct=pct)})
            return [Notice(f"Context {pct}% full — asked the model to wrap up")], False
        return [], False

    def _stream_or_reload(self) -> Iterator[Event]:
        """Stream a reply; if the model has been unloaded meanwhile, reload it and retry once."""
        try:
            return (yield from self.stream())
        except TiinyError as e:
            if self.reload_model is None or not model_missing(e):
                raise
        yield Notice(f"{self.config.model_id} is no longer loaded (a tool probably swapped it out) — reloading it")
        self.reload_model()
        yield Notice("Model reloaded — continuing")
        return (yield from self.stream())

    @staticmethod
    def _sendable(messages: list[dict]) -> Iterator[dict]:
        for msg in messages:
            calls = msg.get("tool_calls")
            yield {**msg, "tool_calls": [_Call(c).sendable() for c in calls]} if calls else msg

    def stream(self, messages: list[dict] | None = None) -> Iterator[Event]:
        """One model request on ``messages`` (default: the conversation), with the system prompt
        and tools added; returns the reply message."""
        acc = _Accumulator()
        convo = [{"role": "system", "content": self.config.system},
                 *self._sendable(self.messages if messages is None else messages)]
        tools = [t.spec() for t in self.config.tools.values()]
        # return_progress: the device then streams prompt_progress while it reads the prompt
        self._abort = StreamAbort()
        if self._cancel.is_set():
            self._abort.fire()
        stream = self.client.chat_stream(self.config.model_id, convo, tools=tools, return_progress=True,
                                         abort=self._abort, **self.config.extra)
        with closing(stream):  # closing the generator ends the HTTP stream on interrupt
            for chunk in stream:
                if self._cancel.is_set():
                    break
                for ev in _chunk_events(chunk, acc):
                    if isinstance(ev, Usage):
                        self.tokens = ev.total
                    yield ev
        return acc.message()

    # -- tools -----------------------------------------------------------
    def _call(self, call: dict) -> Iterator[Event]:
        name = call["function"]["name"]
        tool = self.config.tools.get(name)
        args = _Call(call).args
        label = tool.summary(args) if tool and args is not None else name
        yield ToolStart(call["id"], name, label)
        result, ok, denied = self._execute(tool, name, args)
        if self.config.nudges:
            result = self.nudges.after_tool(name, args, result)
            if self.nudges.repeats.stuck and self._end is None:
                self._end = TurnEnd("repeating")
        self._append({"role": "tool", "tool_call_id": call["id"], "content": result})
        yield ToolEnd(call["id"], name, result, ok, denied)

    def _execute(self, tool: Tool | None, name: str, args) -> tuple[str, bool, bool]:
        """Returns (result text for the model, ok, denied)."""
        if self._cancel.is_set():
            return INTERRUPTED, False, False
        if tool is None:
            return f"Error: unknown tool '{name}'. Available: {', '.join(self.config.tools)}", False, False
        if not isinstance(args, dict):
            return "Error: tool arguments were not valid JSON", False, False
        if missing := tool.missing(args):
            return _missing_text(tool, args, missing), False, False
        try:
            if not self._permitted(tool, args):
                return DENIED, False, True
            return tool.run(args, self.config.ctx), True, False
        except ToolError as e:
            return f"Error: {e}", False, False
        except (KeyError, TypeError, ValueError) as e:
            return f"Error: bad arguments for {name}: {e}", False, False

    def _auto_allowed(self, tool: Tool, args: dict) -> bool:
        return self._trusted_call(tool, args) or (self.auto_allow is not None and self.auto_allow(tool, args))

    def _trusted_call(self, tool: Tool, args: dict) -> bool:
        """In trusted mode, a call the tool itself calls safe (edit in the project, sandboxed bash)."""
        if not self.config.trusted or tool.auto is None:
            return False
        return tool.auto(args, self.config.ctx)

    def _permitted(self, tool: Tool, args: dict) -> bool:
        if tool.grant is None or self._auto_allowed(tool, args):
            return True
        preview = tool.preview(args, self.config.ctx)  # may raise ToolError (e.g. edit target missing)
        if tool.grant in self.granted and not preview.every_time:
            return True
        decision = self.approve(tool, args, preview)
        if decision is Decision.ALWAYS and not preview.every_time:
            self.granted.add(tool.grant)
        return decision is not Decision.DENY
