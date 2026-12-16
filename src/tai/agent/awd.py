"""Report `tai agent`'s work to an Agent Work Display (github.com/epatel/ai-work-display).

The page shows an agent's plan, state and activity, and lets the person send it messages.
An agent normally reports by running `awd.py` commands it was told about in its prompt;
here tai reports for it, from the loop's events, so the model needs no instructions:

- state: working during a turn, idle after it, waiting while tai asks the person, error
- activity: what the person types, tool calls (as much as the page's detail level asks
  for), notices, and the agent's reply at the end of each turn
- plan: the wishes of `/split` or the phases of `/phase`, with their progress
- messages from the page go to the agent (``on_message``), as if typed in tai

Nothing here blocks the agent: calls go through a queue to a sender thread, and a reader
thread long-polls for messages. When the page is unreachable, ``on_problem`` is told once.
"""

from __future__ import annotations

import queue
import re
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import NamedTuple

import httpx

from tai.agent.loop import FROM_PAGE, Compacted, Event, Notice, TextDelta, ToolEnd, ToolStart, TurnEnd

DEFAULT_URL = "http://127.0.0.1:8765"
SESSION_HEADER = "X-AWD-Session"
POLL_WAIT = 20  # seconds the server holds a request for messages open
RETRY_AFTER = 5.0  # seconds before reading messages again after a failure
RESULT_LINES = 6  # lines of a failed call's result shown at detail level full
DETAIL = re.compile(r"Detail: (brief|normal|full)\.")
STATES = {"done": ("idle", "Waiting for your next request"), "interrupted": ("idle", "Interrupted"),
          "split": ("waiting", "Approve the list of wishes in tai"),
          "max_steps": ("idle", "Stopped at the step limit: say continue to go on"),
          "repeating": ("idle", "Stopped: it kept repeating the same check"),
          "context_full": ("idle", "Stopped: the context is nearly full")}  # turn end reason -> Status



class Task(NamedTuple):
    """A row of the plan the page shows."""
    title: str
    status: str  # pending | in_progress | done | skipped …
    subtasks: tuple[Task, ...] = ()


Rows = list[Task]


class Status(NamedTuple):
    """The agent's state on the page and the line shown with it."""
    state: str  # working | idle | waiting | done | error
    message: str = ""


class Call(NamedTuple):
    """One API call for the agent's tab: method, path below /api/agents/NAME, JSON body."""
    method: str
    path: str
    body: dict | None = None


class AwdError(Exception):
    pass


class AwdClient:
    """The work display's HTTP API for one agent (tab)."""

    def __init__(self, url: str, name: str, http: httpx.Client | None = None):
        self.url, self.name = url.rstrip("/"), name
        self.http = http or httpx.Client(timeout=10)
        self.http.headers[SESSION_HEADER] = uuid.uuid4().hex[:12]  # the tab's name stays ours while we run

    def call(self, call: Call, **kw) -> dict:
        url = f"{self.url}/api/agents/{httpx.URL(self.name).raw_path.decode()}{call.path}"
        try:
            r = self.http.request(call.method, url, json=call.body, **kw)
        except httpx.HTTPError as e:
            raise AwdError(f"can't reach the work display at {self.url}: {e}") from None
        if r.status_code == 409:
            raise NameTaken(self.name)
        if r.status_code >= 400:
            raise AwdError(f"the work display answered {r.status_code}: {r.text[:200]}")
        return r.json()

    def claim(self) -> str:
        """Take a tab: ``name``, else ``name-2``, ``name-3``… when another agent has it. Returns the
        detail level the page has for it."""
        base = self.name
        for n in range(2, 10):
            try:
                self.call(Call("PATCH", "", {"state": "idle", "message": "tai agent started"}), timeout=3)
                return self.call(Call("GET", ""), timeout=3).get("detail", "normal")
            except NameTaken:
                self.name = f"{base}-{n}"
        raise AwdError(f"the work display has no free tab named {base}")

    def messages(self, wait: float) -> list[dict]:
        """Unread messages, waiting up to ``wait`` s for one; confirm them with ``read``."""
        return self.call(Call("GET", "/feedback"), params={"wait": wait, "peek": 1}, timeout=wait + 10)["messages"]

    def read(self, ids: list[str]) -> None:
        self.call(Call("POST", "/feedback/read", {"ids": ids}))

    def close(self) -> None:
        self.http.close()


class NameTaken(AwdError):
    pass


@dataclass
class Plan:
    """The task list as last sent, so a change sends only what changed."""
    goal: str = ""
    rows: Rows = field(default_factory=list)

    def calls(self, goal: str, rows: Rows) -> list[Call]:
        """The API calls that bring the page from this plan to (goal, rows); updates self."""
        new, old = _flat(rows), _flat(self.rows)
        if [(i, t.title) for i, t in new] != [(i, t.title) for i, t in old] or goal != self.goal:
            calls = [Call("PUT", "/plan", {"goal": goal, "tasks": _tasks_json(rows)})]
        else:
            calls = [Call("PATCH", f"/tasks/{i}", {"status": t.status})
                     for (i, t), (_, was) in zip(new, old) if t.status != was.status]
        self.goal, self.rows = goal, rows
        return calls


def _flat(rows: Rows, prefix: str = "") -> list[tuple[str, Task]]:
    """Every task with its id (1, 1.1, 1.2, 2, …), parents before their subtasks."""
    out = []
    for n, t in enumerate(rows, 1):
        tid = f"{prefix}{n}"
        out += [(tid, t), *_flat(list(t.subtasks), f"{tid}.")]
    return out


def _tasks_json(rows: Rows, prefix: str = "") -> list[dict]:
    out = []
    for n, t in enumerate(rows, 1):
        item = {"id": f"{prefix}{n}", "title": t.title, "status": t.status}
        if t.subtasks:
            item["subtasks"] = _tasks_json(list(t.subtasks), f"{prefix}{n}.")
        out.append(item)
    return out


class Reporter:
    """Turns the agent's events into calls to the work display, and its messages into ``on_message``."""

    def __init__(self, client: AwdClient, changes: Callable[[str], bool], detail: str = "normal"):
        self.client, self.changes, self.detail = client, changes, detail
        self.on_message: Callable[[str], None] = lambda text: None
        self.on_problem: Callable[[str], None] = lambda text: None
        self._out: queue.SimpleQueue = queue.SimpleQueue()
        self._stop = threading.Event()
        self._labels: dict[str, str] = {}  # call id -> label
        self._text = ""  # the agent's reply so far in this step
        self._plan = Plan()
        self.answers: Callable[[dict], bool] = lambda message: False  # takes answers to the agent's questions
        self._plan_lock = threading.Lock()  # plans come from the UI thread and the agent's
        self._failed = False
        self._threads = [threading.Thread(target=self._send_loop, daemon=True, name="awd-send"),
                         threading.Thread(target=self._read_loop, daemon=True, name="awd-read")]

    @property
    def url(self) -> str:
        return self.client.url

    def start(self) -> None:
        for t in self._threads:
            t.start()

    def close(self, message: str = "tai agent closed") -> None:
        """Say goodbye on the page and stop; waits a little for the last calls to go out."""
        self.state(Status("idle", message))
        self._stop.set()
        self._out.put(None)
        self._threads[0].join(timeout=3)
        self.client.close()

    # -- what the TUI reports --------------------------------------------------
    def user(self, text: str) -> None:
        """The person typed this in tai."""
        self._log(f"**In tai:** {text}")
        self.state(Status("working", _first_line(text)))

    def from_page(self, text: str) -> None:
        """A message from the page starts a turn."""
        self.state(Status("working", _first_line(text)))

    def state(self, status: Status) -> None:
        self._out.put(Call("PATCH", "", {"state": status.state, "message": status.message[:200]}))

    @property
    def has_plan(self) -> bool:
        """The page shows a plan of ours."""
        return bool(self._plan.rows)

    def plan(self, goal: str, rows: Rows) -> None:
        with self._plan_lock:
            for call in self._plan.calls(goal, rows):
                self._out.put(call)

    def event(self, ev: Event) -> None:
        handler = {TextDelta: self._on_text, ToolStart: self._on_tool_start, ToolEnd: self._on_tool_end,
                   Notice: self._on_notice, TurnEnd: self._on_turn_end, Compacted: self._on_compacted}.get(type(ev))
        if handler is not None:
            handler(ev)

    # -- events ---------------------------------------------------------------
    def _on_text(self, ev: TextDelta) -> None:
        self._text += ev.text

    def _on_tool_start(self, ev: ToolStart) -> None:
        if self.detail == "full" and self._text.strip():
            self._log(self._text.strip())
        self._text = ""
        self._labels[ev.call_id] = ev.label

    def _on_tool_end(self, ev: ToolEnd) -> None:
        label = self._labels.pop(ev.call_id, ev.name)
        if self._worth_logging(ev):
            self._log(self._tool_line(label, ev), "warn" if _failed(ev) else "info")

    def _worth_logging(self, ev: ToolEnd) -> bool:
        """brief: no tool calls; normal: those that change things or failed; full: all."""
        if self.detail == "brief":
            return False
        return self.detail == "full" or _failed(ev) or self.changes(ev.name)

    def _tool_line(self, label: str, ev: ToolEnd) -> str:
        line = f"`{label}`"
        if not _failed(ev):
            return line
        line += " — denied" if ev.denied else " — failed"
        if self.detail == "full":
            line += "\n```\n" + "\n".join(ev.result.splitlines()[:RESULT_LINES]) + "\n```"
        return line

    def _on_notice(self, ev: Notice) -> None:
        if self.detail != "brief" and not ev.text.startswith(FROM_PAGE):  # the page shows its messages
            self._log(ev.text, "warn")

    def _on_compacted(self, ev: Compacted) -> None:
        self._log(f"The conversation was compacted ({ev.before} messages → a summary and {ev.kept}).")

    def _on_turn_end(self, ev: TurnEnd) -> None:
        reply, self._text = self._text.strip(), ""
        if reply:
            self._log(reply, "success" if ev.reason == "done" else "info")
        if ev.reason == "error":
            self._log(f"Error: {ev.error}", "error")
            self.state(Status("error", ev.error or "error"))
            return
        state, message = STATES.get(ev.reason, STATES["done"])
        self.state(Status(state, _first_line(reply) if ev.reason == "done" and reply else message))

    # -- threads --------------------------------------------------------------
    def _log(self, message: str, level: str = "info") -> None:
        self._out.put(Call("POST", "/log", {"message": message, "level": level}))

    def _send_loop(self) -> None:
        while (item := self._out.get()) is not None:
            try:
                self.client.call(item)
                self._failed = False
            except AwdError as e:
                self._problem(str(e))

    def _read_loop(self) -> None:
        while not self._stop.is_set():
            try:
                messages = self.client.messages(POLL_WAIT)
            except AwdError as e:
                self._problem(str(e))
                self._stop.wait(RETRY_AFTER)
                continue
            for m in messages:
                self._receive(m)
            if messages:
                self._confirm([m["id"] for m in messages])

    def _receive(self, m: dict) -> None:
        level = DETAIL.match(m["text"])
        if level:
            self.detail = level.group(1)
            return
        if self.answers(m):
            return
        self.on_message(page_text(m))

    def _confirm(self, ids: list[str]) -> None:
        try:
            self.client.read(ids)
        except AwdError as e:
            self._problem(str(e))

    def _problem(self, text: str) -> None:
        """Tell the person once, until the page answers again."""
        if not self._failed and not self._stop.is_set():
            self._failed = True
            self.on_problem(text)


def page_text(m: dict) -> str:
    """A message from the page as the agent gets it."""
    text = m["text"]
    if m.get("re"):
        text = f'(answering "{m["re"]}") {text}'
    images = len(m.get("images") or [])
    if images:
        text += f"\n\n[{images} image(s) were attached on the page; tai can't pass them on yet.]"
    return text


def tab_name(folder: str) -> str:
    """The tab's name: the project folder's, in the characters a tab name can safely have."""
    return re.sub(r"[^A-Za-z0-9._-]+", "-", folder).strip("-")[:40] or "tai"


def _failed(ev: ToolEnd) -> bool:
    return ev.denied or not ev.ok


def _first_line(text: str) -> str:
    return text.strip().splitlines()[0][:200] if text.strip() else ""


def connect(url: str, folder: str, changes: Callable[[str], bool]) -> Reporter:
    """A reporter with a tab on the page at ``url``; raises AwdError when the page can't be reached."""
    client = AwdClient(url, tab_name(folder))
    try:
        detail = client.claim()
    except AwdError:
        client.close()
        raise
    return Reporter(client, changes, detail)
