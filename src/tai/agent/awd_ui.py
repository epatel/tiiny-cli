"""The work display in the TUI: what the app tells the reporter, and messages from the page.

Every method does nothing when tai runs without a work display, so the app calls them
without checking.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from tai.agent.awd import Reporter, Status, Task
from tai.agent.loop import Event, TurnEnd

if TYPE_CHECKING:
    from tai.agent.split import Splitter
    from tai.agent.tui import AgentApp

TASK_STATUS = {"active": "in_progress", "done": "done", "pending": "pending"}  # phase status -> task status


class AwdLink:
    def __init__(self, app: AgentApp) -> None:
        self.app = app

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

    def typed(self, text: str) -> None:
        if self.reporter is not None:
            self.reporter.user(text)

    def fresh_start(self, shown: str) -> None:
        """A wish or phase starts."""
        if self.reporter is not None:
            self.reporter.state(Status("working", shown))
            self.plan()

    def event(self, ev: Event) -> None:
        if self.reporter is not None:
            self.reporter.event(ev)

    def waiting(self, what: str) -> None:
        if self.reporter is not None:
            self.reporter.state(Status("waiting", f"Waiting for you in tai: {what}"))

    def working(self) -> None:
        if self.reporter is not None:
            self.reporter.state(Status("working"))

    def plan(self) -> None:
        """Send the plan of `/phase` or `/split`, if one is under way or just ended."""
        r, app = self.reporter, self.app
        if r is None:
            return
        splitter = app.split.splitter
        if app.phases.active:
            r.plan(app.phases.work.goal, phase_rows(app.phases.work.phases))
        elif splitter.at:
            r.plan(splitter.request, split_rows(splitter))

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
