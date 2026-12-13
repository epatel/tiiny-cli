"""`/split` in the TUI: the list of wishes to change or approve, then one turn per wish."""

from __future__ import annotations

from typing import TYPE_CHECKING

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import Static, TextArea

from tai.agent.split import Splitter, parse, reworded

if TYPE_CHECKING:
    from tai.agent.tui import AgentApp

SPLIT_HELP = """**One wish at a time** — for a request with several wishes. It is split into its parts, you change or approve the list, and each wish is built in a fresh conversation that also sees the whole request. Slower than one go, but better tested and with fewer silent mistakes.
`/split <request>` start · `/split` status · `/split next` go on with the next wish · `/split redo` build this wish again in a fresh conversation (its changes stay) · `/split stop` back to normal
It pauses when a wish ends with a question, an error or Esc. From the shell: `tai agent --split "<request>"`."""


class WishesScreen(ModalScreen[list]):
    """The proposed wishes, one per line, to edit; answers with the list, or None when cancelled."""
    BINDINGS = [Binding("ctrl+s", "build", "Build"), Binding("escape", "dismiss(None)", "Cancel")]

    def __init__(self, wishes: list[str], note: str = "") -> None:
        super().__init__()
        self.wishes, self.note = wishes, note

    def compose(self) -> ComposeResult:
        with Vertical(id="permission"):
            yield Static("[bold]Build these wishes, one at a time?[/]  One per line: change, move, add or delete", id="perm-title")
            if self.note:
                yield Static(self.note, classes="notice", markup=False)
            yield TextArea("\n".join(self.wishes), id="wishes", soft_wrap=True, show_line_numbers=True)
            yield Static("[bold]Ctrl+S[/] build them   [bold]Esc[/] cancel", id="perm-keys")

    def on_mount(self) -> None:
        self.query_one("#wishes", TextArea).focus()

    def action_build(self) -> None:
        wishes = parse(self.query_one("#wishes", TextArea).text)
        if wishes:
            self.dismiss(wishes)
        else:
            self.notify("The list is empty. Esc cancels.", severity="warning")


class SplitControl:
    """The `/split` commands, and what happens when a wish's turn ends."""

    def __init__(self, app: AgentApp) -> None:
        self.app, self.splitter = app, Splitter(app.agent)

    def command(self, arg: str) -> None:
        handlers = {"": self._status, "status": self._status, "help": lambda: self.app.note(SPLIT_HELP),
                    "next": self._next, "redo": self._redo, "stop": self._stop}
        if arg in ("", "status", "help"):
            handlers[arg]()
        elif not self.app.refuse_busy():
            handlers.get(arg, lambda: self.propose(arg))()

    def propose(self, request: str) -> None:
        if self.splitter.active or self.app.phases.active:
            self.app.notify("Finish or leave the divided work first (/split stop, /phase stop).", severity="warning")
            return
        self.splitter.request = request
        self.app.start_split()

    def after_turn(self, reason: str) -> None:
        if reason == "split":
            self._approve()
        elif self.splitter.active and self.splitter.at:
            self._after_wish(reason)

    def _approve(self) -> None:
        self.app.push_screen(WishesScreen(self.splitter.wishes, self._check()), self._approved)

    def _check(self) -> str:
        """What the user should look at in the list."""
        changed = len(reworded(self.splitter.request, self.splitter.wishes))
        if changed:
            return f"{changed} of them not word for word as you wrote them: check those."
        return "Only one wish was found. If there are more, put each on a line of its own." if len(self.splitter.wishes) == 1 else ""

    def _approved(self, wishes: list[str] | None) -> None:
        if not wishes:
            self.app.note("Nothing started.")
            return
        self.splitter.start(wishes)
        self._begin()

    def _begin(self, again: bool = False) -> None:
        from tai.agent.tui import FreshStart  # tui imports this module

        wish = self.splitter.begin(again)
        shown = f"{self.splitter.label()} — {wish}"
        self.app.new_context(FreshStart(shown, wish, shown))

    def _after_wish(self, reason: str) -> None:
        if reason != "done" or self.splitter.asking:
            self.app.note(f"Paused at {self.splitter.label()}. Answer or tell the agent what to do, and the next wish "
                          "follows when it is done. `/split next` goes on now, `/split redo` builds this one again.")
        elif self.splitter.last:
            self._finish()
        else:
            self._begin()

    def _finish(self) -> None:
        self.splitter.stop()
        self.app.update_title()
        self.app.note(f"**All wishes are built.** Try them together before you rely on them.\n\n{self.splitter.status()}")

    def _next(self) -> None:
        if not self.splitter.active:
            self._status()
        elif self.splitter.last:
            self._finish()
        else:
            self._begin()

    def _redo(self) -> None:
        if self.splitter.active:
            self._begin(again=True)
        else:
            self._status()

    def _stop(self) -> None:
        if not self.splitter.active:
            self._status()
            return
        self.app.note(f"Stopped. The changes made so far stay.\n\n{self.splitter.status()}")
        self.splitter.stop()
        self.app.update_title()

    def _status(self) -> None:
        self.app.note(self.splitter.status() if self.splitter.active else "Nothing is being built wish by wish.\n\n" + SPLIT_HELP)
