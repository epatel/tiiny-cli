"""The work display in the TUI: what the app tells the reporter, and messages from the page.

Every method does nothing when tai runs without a work display, so the app calls them
without checking.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from tai.agent.awd import Reporter, Status, Task
from tai.agent.loop import Event, ToolStart, TurnEnd
from tai.agent.plan import TaskList

if TYPE_CHECKING:
    from tai.agent.awd_ask import PageQuestions
    from tai.agent.split import Splitter
    from tai.agent.tui import AgentApp

TASK_STATUS = {"active": "in_progress", "done": "done", "pending": "pending"}  # phase status -> task status


class AwdLink:
    def __init__(self, app: AgentApp) -> None:
        self.app = app
        self.tasks = TaskList(on_change=self._list_changed)  # the agent's own list (the `plan` tool)
        self._request = ""  # the latest request, the goal of a list made for it
        self.questions: PageQuestions | None = None  # the agent's questions on the page (`ask`)

    @property
    def reporter(self) -> Reporter | None:
        return self.app.info.awd

    def start(self) -> None:
        """On mount: messages from the page arrive on the UI thread from now on."""
        r = self.reporter
        if r is None:
            return
        r.on_message = lambda text: self.app.call_from_thread(self.page_message, text)
        r.on_problem = lambda text: self.app.call_from_thread(self.app.note, f"**Work display:** {text}")
        r.start()
        self.app.notify(f"Reporting to the work display at {r.url} (tab {r.client.name})")

    def _asks_on_page(self, ev: Event) -> bool:
        return self.questions is not None and isinstance(ev, ToolStart) and ev.name == "ask"

    def answer(self, text: str) -> bool:
        """Text typed in tai while the agent waits for an answer on the page: it is the answer."""
        return self.questions is not None and self.questions.answer_here(text)

    def typed(self, text: str) -> None:
        self._request = text
        if self.reporter is not None:
            self.reporter.user(text)

    def fresh_start(self, shown: str) -> None:
        """A wish or phase starts: a new conversation, so the agent's list starts over."""
        self.tasks.clear()
        if self.reporter is not None:
            self.reporter.state(Status("working", shown))
            self.plan()

    def event(self, ev: Event) -> None:
        if self.reporter is not None:
            self.reporter.event(ev)
        if self._asks_on_page(ev):
            self.app.note("The agent asks on the work display page. Answer there, or type the answer here.")

    def _list_changed(self) -> None:
        """Agent thread: the `plan` tool changed the list."""
        self.tasks.goal = self.tasks.goal or _first_line(self._request)
        self.plan()

    def cleared(self) -> None:
        """/clear: the conversation, and so the agent's list, is gone."""
        self.tasks.clear()
        self.plan()

    def waiting(self, what: str) -> None:
        if self.reporter is not None:
            self.reporter.state(Status("waiting", f"Waiting for you in tai: {what}"))

    def working(self) -> None:
        if self.reporter is not None:
            self.reporter.state(Status("working"))

    def plan(self) -> None:
        """Send the plan (from the UI thread, or the agent's from the `plan` tool): the phases of `/phase` or the wishes of `/split`, with the agent's own list
        under the one being worked on; else the agent's list alone."""
        r, app = self.reporter, self.app
        if r is None:
            return
        splitter, own = app.split.splitter, tuple(self.tasks.tasks)
        if app.phases.active:
            r.plan(app.phases.work.goal, _under_current(phase_rows(app.phases.work.phases), own))
        elif splitter.at:
            r.plan(splitter.request, _under_current(split_rows(splitter), own))
        elif own or r.has_plan:
            r.plan(self.tasks.goal, list(own))

    def page_message(self, text: str) -> None:
        """UI thread: a message from the page. Starts a turn when tai is idle, else the agent gets it
        after its current step (or with the next turn, while a question of tai's is open)."""
        app = self.app
        if not self._idle():
            app.agent.inbox.put(text)
            if not app.busy:
                app.note(f"**Message from the page** (the agent gets it with the next turn): {text}")
            return
        self._from_page(text)

    def _idle(self) -> bool:
        """Nothing runs and no question of tai's is open."""
        app = self.app
        return not (app.busy or app.device_busy) and len(app.screen_stack) == 1

    def after_turn(self, ev: TurnEnd) -> None:
        """Messages that came in as the turn ended start the next one."""
        self.plan()
        app = self.app
        if not self._idle() or app.agent.inbox.empty():
            return
        self._from_page("\n\n".join(app.agent.take_inbox()))

    def _from_page(self, text: str) -> None:
        app = self.app
        self._request = text
        if self.reporter is not None:
            self.reporter.from_page(text)
        app.start_turn(text, shown=f"› (from the page) {text}")

    def close(self) -> None:
        if self.reporter is not None:
            self.reporter.close()


def split_rows(splitter: Splitter) -> list[Task]:
    """`/split`: the wishes before ``at`` are built, ``at`` is being built; once stopped, the rest are skipped."""
    at, active = splitter.at, splitter.active

    def status(n: int) -> str:
        if n < at:
            return "done"
        if n == at:
            return "in_progress" if active else "done"
        return "pending" if active else "skipped"
    return [Task(w, status(n)) for n, w in enumerate(splitter.wishes, 1)]


def phase_rows(phases) -> list[Task]:
    """`/phase`: one task per phase."""
    return [Task(f"{p.name}: {p.goal}", TASK_STATUS.get(p.status, "pending")) for p in phases]


def _first_line(text: str) -> str:
    return text.strip().splitlines()[0][:200] if text.strip() else ""


def _under_current(rows: list[Task], own: tuple[Task, ...]) -> list[Task]:
    """The agent's list as the subtasks of the task in progress."""
    return [t._replace(subtasks=own) if t.status == "in_progress" else t for t in rows]
