"""Full-screen TUI for `tai agent` (textual).

The agent loop runs in a worker thread and posts its events here as messages.
Permission requests block that thread on a threading.Event until the modal
answers. Esc interrupts the current turn; Ctrl+C copies the selection, or quits.
"""

from __future__ import annotations

import asyncio
import json
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum

from rich.syntax import Syntax
from rich.text import Text
from textual import events, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import Collapsible, Footer, Static, TextArea
from textual.widgets import Markdown as MarkdownView

from tai.agent.awd import Reporter
from tai.agent.awd_ui import AwdLink
from tai.agent.compact import Compactor, is_summary
from tai.agent.loop import (Agent, Compacted, Decision, Event, Notice, ReasoningDelta, SummaryProgress, TextDelta,
                            ToolEnd, PromptProgress, ToolCallProgress, ToolStart, TurnEnd, Usage)
from tai.agent.device import MUTATING, DeviceCommands
from tai.models import short_tokens
from tai.agent.history import PromptHistory
from tai.agent.phases import PhaseRunner
from tai.agent.split_ui import SplitControl
from tai.agent.tools import Preview, Tool, ToolError
from tai.client import TiinyError
from tai.loader import LoadCancelled, ModelLoader
from tai.models import ResolveError

RESULT_PREVIEW = 3000  # characters of a tool result shown when expanded

HELP = """**Keys:** Enter send · Ctrl+J, Alt+Enter or `\\` then Enter for a new line · ↑/↓ earlier prompts · drag to select, Ctrl+C copy · Esc interrupt · Ctrl+C (nothing selected) quit
**Commands:** `/tiiny` manage the device (`/tiiny help`) · `/think on|off` reasoning from the next request · `/recheck on|off` check the work against the task's requirements before finishing · `/split <request>` build a request's wishes one at a time (`/split help`) · `/phase start <goal>` phased work (`/phase help`) · `/compact [focus]` summarise the conversation to free context · `/clear` forget the conversation · `/view` open the browser viewer · `/skills` · `/mcp` · `/jobs [stop N]` background commands · `/<skill> [task]` use a skill · `/help` · `/exit`
Edits inside the project and sandboxed commands (they may write only in the project, temp and caches) run without asking; anything else asks: **y** yes · **a** always (this session) · **n** no. `tai config set agent.permissions ask` asks for every change."""

PHASE_HELP = """**Phased work** — each phase starts with a fresh context and works from `.tai/work/<task>/` (plan.md, notes, tools, tests) and the earlier phases' handoffs. It starts with explore and plan; the plan defines the rest.
`/phase start <goal>` start · `/phase` status · `/phase next` start the next phase · `/phase redo` restart this phase fresh (its files stay) · `/phase resume` continue the latest task in this folder · `/phase stop` leave phased mode
From the shell: `tai agent --phase "<goal>"`. For a big task the agent may also offer to switch (you're asked first)."""


@dataclass
class Activity:
    """What the agent is doing right now, shown with elapsed time in the status line."""
    label: str
    detail: str = ""
    started: float = field(default_factory=time.monotonic)


class OnOff(Enum):
    """The argument of a `/think` or `/recheck` switch."""
    ON = "on"
    OFF = "off"

    @classmethod
    def parse(cls, text: str) -> OnOff | None:
        try:
            return cls(text.strip().lower())
        except ValueError:
            return None


@dataclass
class FreshStart:
    """The start of a conversation of its own: a phase or a wish."""
    name: str  # of the saved session
    prompt: str
    shown: str  # in the log, instead of the prompt


@dataclass
class AppInfo:
    title: str  # top bar: model, folder, session
    initial: str | None = None  # task to send on start
    on_clear: Callable[[], None] = lambda: None
    skills: list[tuple[str, str]] = field(default_factory=list)  # (name, description)
    servers: list[str] = field(default_factory=list)  # one status line per MCP server
    open_viewer: Callable[[], str] | None = None  # starts the browser viewer, opens it, returns its URL
    history: list[str] = field(default_factory=list)  # earlier prompts in this folder, oldest first
    on_prompt: Callable[[str], None] = lambda text: None  # saves a typed prompt to the history
    context_window: int = 0  # the agent model's context size in tokens; 0 if unknown
    can_think: bool = False  # the model's thinking can be switched (/think)
    on_new_context: Callable[[str], None] = lambda label: None  # a phase or wish starts: save it as a new session
    phase_goal: str | None = None  # `tai agent --phase TASK`: start phased work on this goal
    split: str | None = None  # `tai agent --split TASK`: build its wishes one at a time
    awd: Reporter | None = None  # reports to the Agent Work Display page (--awd, agent.awd)


class ConfirmScreen(ModalScreen[bool]):
    BINDINGS = [Binding("y", "answer(True)", "Yes"), Binding("n", "answer(False)", "No"),
                Binding("escape", "answer(False)", "No", show=False)]

    def __init__(self, question: str) -> None:
        super().__init__()
        self.question = question

    def compose(self) -> ComposeResult:
        with Vertical(id="permission"):
            yield Static(Text(self.question), id="perm-title")
            yield Static("[bold]y[/] yes   [bold]n[/] no", id="perm-keys")

    def action_answer(self, yes: bool) -> None:
        self.dismiss(yes)


class PhaseGateScreen(ModalScreen[str]):
    """Between phases: start the next one now (y), always without asking (a), or not yet (n)."""
    BINDINGS = [Binding("y", "answer('yes')", "Yes"), Binding("a", "answer('always')", "Always"),
                Binding("n", "answer('no')", "No"), Binding("escape", "answer('no')", "No", show=False)]

    def __init__(self, question: str) -> None:
        super().__init__()
        self.question = question

    def compose(self) -> ComposeResult:
        with Vertical(id="permission"):
            yield Static(Text(self.question), id="perm-title")
            yield Static("[bold]y[/] yes   [bold]a[/] always (this run)   [bold]n[/] not now", id="perm-keys")

    def action_answer(self, choice: str) -> None:
        self.dismiss(choice)


class TuiLoaderUI:
    """LoaderUI for worker threads: questions as a modal, progress in the status line."""

    def __init__(self, app: AgentApp) -> None:
        self.app = app

    def confirm(self, question: str) -> bool:
        return bool(self.app.wait_for_modal(ConfirmScreen(question), default=False))

    def info(self, message: str) -> None:
        self.app.call_from_thread(self.app._busy, message)

    def note(self, message: str) -> None:
        self.app.call_from_thread(self.app.note, message)

    def progress(self, name: str):
        return self.activity(f"Loading {name}")

    @contextmanager
    def activity(self, label: str):
        def update(pct: float, msg: str) -> None:
            self.app.call_from_thread(self.app._busy, label, f"{pct:.0f}% {msg[:40]}".strip())
        yield update


class MessageView(MarkdownView):
    """Assistant text as textual's Markdown widget (mouse-selectable, unlike a Rich
    renderable). While streaming it is fed the whole source on every delta, possibly
    before it is mounted: Markdown applies its constructor text on mount, which would
    overwrite earlier updates, so the latest source is re-applied after mounting."""

    def __init__(self, markdown: str = "", **kwargs) -> None:
        super().__init__(markdown, **kwargs)
        self._latest = markdown

    def set_source(self, markdown: str) -> None:
        self._latest = markdown
        if self.is_mounted:
            self.update(markdown)  # updates are serialised by the widget's lock; the last wins

    def on_mount(self) -> None:
        # Markdown's own mount handler (textual calls it too) applies the constructor text.
        self.call_after_refresh(self._reapply)

    @property
    def latest(self) -> str:
        """The text it shows, also in the moment between mounting and the next refresh."""
        return self._latest

    def _reapply(self) -> None:
        if self.source != self._latest:
            self.update(self._latest)


class PromptArea(TextArea):
    """Multi-line prompt: Enter sends; Ctrl+J, Alt+Enter, Shift+Enter (where the terminal
    reports it) or a trailing backslash + Enter insert a newline. Pasted text keeps its
    newlines and is not sent until Enter. Up on the first line / Down on the last line
    walk through earlier prompts (``prompts``)."""

    NEWLINE_KEYS = {"ctrl+j", "alt+enter", "shift+enter"}

    class Submitted(Message):
        def __init__(self, area: PromptArea, value: str) -> None:
            self.area, self.value = area, value
            super().__init__()

    def __init__(self, prompts: PromptHistory | None = None, **kwargs) -> None:
        super().__init__(soft_wrap=True, show_line_numbers=False, highlight_cursor_line=False,
                         placeholder="Ask tai agent to do something…  (Enter send · Ctrl+J new line · ↑ history · /help)",
                         **kwargs)
        self.prompts = prompts or PromptHistory()

    async def _on_key(self, event: events.Key) -> None:
        if self._recall(event):
            self._take(event)
        elif event.key in self.NEWLINE_KEYS:
            self._take(event)
            self.insert("\n")
        elif event.key == "enter":
            self._take(event)
            self._enter()
        else:
            await super()._on_key(event)

    def _recall(self, event: events.Key) -> bool:
        """Up on the first line / Down on the last line: show an older / newer prompt."""
        row = self.cursor_location[0]
        if event.key == "up" and row == 0:
            text = self.prompts.older(self.text)
        elif event.key == "down" and row == self.document.line_count - 1:
            text = self.prompts.newer()
        else:
            return False
        if text is not None:
            self.load_text(text)
            self.move_cursor(self.document.end)
        return text is not None

    @staticmethod
    def _take(event: events.Key) -> None:
        event.stop()
        event.prevent_default()

    def _enter(self) -> None:
        row, col = self.cursor_location
        if col and self.document.get_line(row)[col - 1] == "\\":
            self.replace("\n", (row, col - 1), (row, col))  # "\" + Enter: line continuation
        else:
            self.post_message(self.Submitted(self, self.text))


class AgentEvent(Message):
    def __init__(self, event: Event) -> None:
        self.event = event
        super().__init__()


# Dialog height: at most 85% of the screen; around the preview: border 2 + padding 2 +
# title 1 + the preview's margin 2 + the key line 1 rows.
DIALOG_SHARE, DIALOG_CHROME, PREVIEW_MAX = 0.5, 4, 12


class PermissionScreen(ModalScreen[Decision]):
    BINDINGS = [Binding("y", "decide('allow')", "Yes"), Binding("a", "decide('always')", "Always"),
                Binding("n", "decide('deny')", "No"), Binding("escape", "decide('deny')", "No", show=False)]

    def __init__(self, preview: Preview) -> None:
        super().__init__()
        self.preview = preview

    def compose(self) -> ComposeResult:
        p = self.preview
        lexer = {"diff": "diff", "command": "bash", "json": "json"}.get(p.kind, "text")
        warn = "  [bold red](outside the project)[/]" if p.outside else ""
        with Vertical(id="permission"):
            yield Static(f"[bold]{p.title}[/]{warn}", id="perm-title")
            with VerticalScroll(id="perm-body"):
                yield Static(Syntax(p.body, lexer, theme="ansi_dark", word_wrap=True))
            always = "" if p.every_time else "   [bold]a[/] always"
            yield Static(f"[bold]y[/] yes{always}   [bold]n[/] no", id="perm-keys")

    def on_mount(self) -> None:
        self._fit_body()

    def on_resize(self) -> None:
        self._fit_body()

    def _fit_body(self) -> None:
        """Let the preview shrink (and scroll) so the y/a/n line always fits on screen."""
        room = int(self.size.height * DIALOG_SHARE) - DIALOG_CHROME
        self.query_one("#perm-body").styles.max_height = max(3, min(PREVIEW_MAX, room))

    def action_decide(self, choice: str) -> None:
        decision = Decision(choice)
        if decision is Decision.ALWAYS and self.preview.every_time:
            decision = Decision.ALLOW
        self.dismiss(decision)


def _job_to_stop(jobs, arg: str):
    """The job `/jobs stop N` names, or None."""
    verb, _, number = arg.strip().partition(" ")
    number = number.strip()
    return jobs.get(int(number)) if verb == "stop" and number.isdigit() else None


class AgentApp(App):
    CSS = """
    #title { background: $boost; color: $text-muted; padding: 0 1; height: 1; }
    #log { padding: 0 1; }
    .user { color: $accent; margin-top: 1; text-style: bold; }
    .assistant { margin-top: 1; }
    .thinking { color: $text-muted; text-style: italic; margin-top: 1; }
    .tool { margin-top: 1; color: $warning; }
    .tool-ok { color: $success; }
    .tool-fail { color: $error; }
    .notice { color: $text-muted; margin-top: 1; }
    Collapsible { border: none; padding: 0; margin: 0 0 0 2; }
    #status { height: 1; padding: 0 1; color: $text-muted; }
    #prompt { height: auto; max-height: 12; margin: 0 1; }
    ConfirmScreen, PhaseGateScreen, WishesScreen { align: center middle; }
    #wishes { height: auto; max-height: 20; }
    PermissionScreen { align: center bottom; }
    #permission { width: 100%; height: auto; max-height: 85%; border: round $warning; background: $surface;
                  padding: 0 1; }
    PermissionScreen #permission { margin-bottom: 3; }
    #perm-body { height: auto; margin: 0; }  /* max-height set by PermissionScreen._fit_body */
    """
    BINDINGS = [Binding("escape", "interrupt", "Interrupt"),
                Binding("ctrl+c", "copy_or_quit", "Copy/Quit", priority=True),
                Binding("ctrl+l", "clear", "Clear")]

    def __init__(self, agent: Agent, info: AppInfo) -> None:
        super().__init__()
        self.agent, self.info = agent, info
        agent.approve = self.approve
        self.busy = False
        self._text: MessageView | None = None  # assistant message being streamed
        self._text_buf = ""
        self._think: Static | None = None
        self._think_buf = ""
        self._tools: dict[str, tuple[Static, str]] = {}  # call id -> (line, label)
        self._pending: threading.Event | None = None  # a worker waiting on a modal
        self.device_busy = False  # a /tiiny command is running
        self._activity: Activity | None = None
        self._idle = ""  # the plain status shown when nothing is going on
        self.tokens = 0  # context used by the last model request (0 until the first one)
        agent.reload_model = self._reload_agent_model
        self.phases = PhaseRunner(agent, agent.config.ctx.root)
        self.split = SplitControl(self)
        self.awd = AwdLink(self)

    # -- clipboard -------------------------------------------------------
    async def action_copy_or_quit(self) -> None:
        """Ctrl+C copies the selection (mouse-selected text, or text selected in the
        prompt) and quits when nothing is selected."""
        focused = self.focused
        text = focused.selected_text if isinstance(focused, TextArea) else ""
        text = text or self.screen.get_selected_text() or ""
        if not text:
            await self.action_quit()
            return
        self.copy_to_clipboard(text)
        self.screen.clear_selection()
        self.notify(f"Copied {len(text)} characters")

    def copy_to_clipboard(self, text: str) -> None:
        """Textual copies with OSC 52, which macOS Terminal ignores: use pbcopy there too."""
        super().copy_to_clipboard(text)
        if sys.platform == "darwin" and self._driver is not None:
            subprocess.run(["pbcopy"], input=text, text=True, check=False)

    # -- layout ----------------------------------------------------------
    def compose(self) -> ComposeResult:
        yield Static(self._title(), id="title")
        yield VerticalScroll(id="log")
        yield Static("", id="status")
        yield PromptArea(PromptHistory(self.info.history), id="prompt")
        yield Footer()

    def on_mount(self) -> None:
        self._quit_on_signals()
        self.awd.start()
        self._replay(self.agent.messages)
        self._status("ready")
        self.set_interval(1.0, self._render_activity)
        self.query_one("#prompt", PromptArea).focus()
        if self.info.phase_goal:
            self._phase_start(self.info.phase_goal)
        elif self.info.split:
            self.split.propose(self.info.split)
        elif self.info.initial:
            self._submit(self.info.initial)

    @property
    def log_view(self) -> VerticalScroll:
        return self.query_one("#log", VerticalScroll)

    def _add(self, widget) -> None:
        self.log_view.mount(widget)
        self.log_view.scroll_end(animate=False)

    def _status(self, text: str) -> None:
        """A plain status (idle states); ends the current activity."""
        self._activity = None
        self._idle = text
        self._show(text)

    def _show(self, text: str) -> None:
        self.query_one("#status", Static).update(" · ".join(p for p in (text, self._token_text()) if p))

    def _token_text(self) -> str:
        if not self.tokens:
            return ""
        window = self.info.context_window
        used = f"{short_tokens(self.tokens)} / {short_tokens(window)} tokens ({self.tokens * 100 // window}%)" if window else ""
        return used or f"{short_tokens(self.tokens)} tokens"

    def _busy(self, label: str, detail: str = "") -> None:
        """Show an ongoing activity; the elapsed time keeps counting while the label stays the same."""
        if self._activity is None or self._activity.label != label:
            self._activity = Activity(label, detail)
        else:
            self._activity.detail = detail
        self._render_activity()

    def _render_activity(self) -> None:
        a = self._activity
        if a is None:
            return
        secs = int(time.monotonic() - a.started)
        parts = [f"◐ {a.label}", a.detail, f"{secs}s" if secs else ""]
        self._show(" · ".join(p for p in parts if p))

    def _replay(self, messages: list[dict]) -> None:
        """Show a resumed conversation: user text, assistant text, tool-call labels."""
        for msg in messages:
            if is_summary(msg):
                self._add(Collapsible(Static(Text(msg["content"])), title="conversation compacted — summary",
                                      collapsed=True))
            elif msg["role"] == "user":
                self._add(Static(Text(f"› {msg['content']}"), classes="user"))
            elif msg["role"] == "assistant":
                if msg.get("content"):
                    self._add(MessageView(msg["content"], classes="assistant"))
                for call in msg.get("tool_calls") or []:
                    self._add(Static(Text(f"⏺ {_label(call, self.agent.config.tools)}"), classes="tool tool-ok"))

    # -- input -----------------------------------------------------------
    def on_prompt_area_submitted(self, event: PromptArea.Submitted) -> None:
        text = event.value.strip()
        event.area.clear()
        if event.area.prompts.add(text):
            self.info.on_prompt(text)
        if text:
            self._submit(text)

    def _submit(self, text: str) -> None:
        if text.startswith("/"):
            cmd, _, arg = text[1:].partition(" ")
            self._command(cmd, arg.strip())
            return
        if self.busy and self.awd.answer(text):
            self._add(Static(Text(f"› {text}"), classes="user"))
            return
        if self.refuse_busy():
            return
        self.awd.typed(text)
        self.start_turn(text)

    def refuse_busy(self) -> bool:
        if self.busy or self.device_busy:
            msg = "Still working — press Esc to interrupt first." if self.busy else "Wait for /tiiny to finish."
            self.notify(msg, severity="warning")
            return True
        return False

    def start_turn(self, text: str, shown: str | None = None) -> None:
        """Send ``text`` to the agent; the log shows ``shown`` instead when given."""
        self._add(Static(Text(shown or f"› {text}"), classes="user"))
        self.busy = True
        self._busy("working…")
        self.run_turn(text)

    def _command(self, cmd: str, arg: str) -> None:
        actions = {"exit": self.action_quit, "quit": self.action_quit, "q": self.action_quit,
                   "clear": self.action_clear, "help": lambda: self.note(HELP),
                   "skills": self._list_skills, "mcp": self._list_servers, "view": self._view,
                   "jobs": lambda: self._jobs_cmd(arg), "tiiny": lambda: self._tiiny(arg),
                   "think": lambda: self._think_cmd(OnOff.parse(arg)),
                   "recheck": lambda: self._recheck_cmd(OnOff.parse(arg)), "phase": lambda: self._phase_cmd(arg),
                   "split": lambda: self.split.command(arg), "compact": lambda: self._compact_cmd(arg)}
        if cmd in actions:
            actions[cmd]()
            self.awd.plan()  # /split stop, /phase next, …
        elif cmd in dict(self.info.skills):
            self._submit(f"Use the `{cmd}` skill." + (f" {arg}" if arg else ""))
        else:
            self.notify(f"Unknown command /{cmd} — try /help", severity="warning")

    # -- thinking --------------------------------------------------------
    @property
    def thinking(self) -> bool | None:
        """On/off as sent with each request; None: not sent (the model's default)."""
        return self.agent.config.extra.get("chat_template_kwargs", {}).get("enable_thinking")

    def _title(self) -> str:
        mode = self.thinking
        title = self.info.title + ("" if mode is None else f" · thinking {'on' if mode else 'off'}")
        label = self.phases.label() if self.phases.active else self.split.splitter.label()
        return title + (f" · {label}" if label else "")

    def update_title(self) -> None:
        self.query_one("#title", Static).update(self._title())

    def _think_cmd(self, switch: OnOff | None) -> None:
        """/think on|off: switch reasoning for this run, from the next model request."""
        if not self.info.can_think:
            self.notify("This model's thinking can't be switched.", severity="warning")
        elif switch is None:
            now = {None: "the model's default", True: "on", False: "off"}[self.thinking]
            self.notify(f"Thinking is {now}. Use /think on or /think off.")
        else:
            extra = self.agent.config.extra
            extra["chat_template_kwargs"] = {**extra.get("chat_template_kwargs", {}), "enable_thinking": switch is OnOff.ON}
            self.update_title()
            when = " from the next step" if self.busy else ""
            self.notify(f"Thinking {switch.value}{when} (this run; `tai config set agent.think` for the default).")

    def _recheck_cmd(self, switch: OnOff | None) -> None:
        """/recheck on|off: the requirements check before a turn ends, for this run."""
        if switch is None:
            self.notify(f"Recheck is {'on' if self.agent.config.recheck else 'off'}. Use /recheck on or /recheck off.")
            return
        self.agent.config.recheck = switch is OnOff.ON
        self.notify(f"Recheck {switch.value} (this run; `tai config set agent.recheck` for the default).")

    # -- compaction ------------------------------------------------------
    def _compact_cmd(self, focus: str) -> None:
        if self.refuse_busy():
            return
        if self.phases.active:
            self.notify("Phases don't compact: each starts fresh (/phase redo restarts this one).", severity="warning")
            return
        self.busy = True
        self._add(Static(Text(f"› /compact {focus}".rstrip()), classes="user"))
        self._busy("compacting…")
        self.run_compact(focus)

    @work(thread=True, exclusive=True, exit_on_error=False)
    def run_compact(self, focus: str) -> None:
        compactor = self.agent.compactor or Compactor(self.agent, 0)  # /compact works with auto off too
        self._pump(lambda: compactor.turn(focus))

    def _on_summary_progress(self, ev: SummaryProgress) -> None:
        self._busy("compacting…", f"summary {short_tokens(ev.chars)} chars")

    def _on_compacted(self, ev: Compacted) -> None:
        self._end_text()
        self.tokens = 0
        self._add(Static(Text(f"• Compacted {ev.before} messages into a summary; kept the last {ev.kept} "
                              f"word for word"), classes="notice"))
        self._add(Collapsible(Static(Text(ev.summary)), title="summary", collapsed=True))
        self._busy("working…")

    # -- phased work -----------------------------------------------------
    def _phase_cmd(self, arg: str) -> None:
        sub, _, rest = arg.strip().partition(" ")
        handlers = {"": self._phase_status, "status": self._phase_status, "help": lambda: self.note(PHASE_HELP),
                    "start": lambda: self._phase_start(rest.strip()), "next": self._phase_next,
                    "redo": self._phase_begin, "resume": self._phase_resume, "stop": self._phase_stop}
        handler = handlers.get(sub)
        if handler is None:
            self.notify(f"Unknown: /phase {sub} — try /phase help", severity="warning")
        elif sub in ("", "status", "help") or not self.refuse_busy():
            handler()

    def _phase_status(self) -> None:
        self.note(self.phases.status() if self.phases.active else
                   "No phased work running. `/phase start <goal>` or `/phase resume`.\n\n" + PHASE_HELP)

    def _phase_start(self, goal: str, background: str = "") -> None:
        if not goal:
            self.notify("Usage: /phase start <goal>", severity="warning")
            return
        if self.split.splitter.active:
            self.notify("Wishes are being built one at a time: /split stop first.", severity="warning")
            return
        work = self.phases.start(goal, background)
        self.note(f"Phased work in `{self.phases.rel(work.folder)}/`\n\n{self.phases.status()}")
        self._phase_begin()

    def _phase_resume(self) -> None:
        if self.phases.resume() is None:
            self.note("No phased work in `.tai/work/` here. Start with `/phase start <goal>`.")
            return
        self.note(self.phases.status())
        self._phase_next()

    def _phase_next(self) -> None:
        if not self.phases.active:
            self.note("No phased work running. `/phase start <goal>` or `/phase resume`.")
            return
        if self.phases.in_progress():
            self.note(f"Phase **{self.phases.work.current.name}** isn't finished. Ask the agent to finish it (it calls "
                       "`phase_done`), or `/phase redo` to restart it with a fresh context.")
            return
        self._phase_begin()

    def _phase_begin(self) -> None:
        """Start the current phase with a fresh context (also /phase redo)."""
        if not self.phases.active:
            self.note("No phased work running. `/phase start <goal>` or `/phase resume`.")
            return
        try:
            prompt = self.phases.begin()
        except ToolError as e:
            self.note(str(e))
            return
        label, phase = self.phases.label(), self.phases.work.current
        self.new_context(FreshStart(f"{label} — {self.phases.work.goal}", prompt, f"{label}: {phase.goal}"))

    def new_context(self, start: FreshStart) -> None:
        self.info.on_new_context(start.name)
        self.tokens = 0
        self.update_title()
        self.start_turn(start.prompt, shown=f"▶ {start.shown}")
        self.awd.fresh_start(start.shown)

    def _phase_stop(self) -> None:
        if self.phases.active:
            folder = self.phases.rel(self.phases.work.folder)
            self.phases.stop()
            self.update_title()
            self.note(f"Left phased mode. The work stays in `{folder}/` (`/phase resume` to continue).")

    def _phase_after_turn(self, reason: str) -> None:
        """A turn ended during phased work: offer the next phase, or say why the phase stopped."""
        if reason == "context_full":
            self.note("The phase stopped with the context nearly full. Its files stay: `/phase redo` "
                       "restarts it with a fresh context, or tell the agent what to do.")
            return
        if reason != "phase_done":
            return
        done = next(p for p in reversed(self.phases.work.phases) if p.status == "done")
        self.update_title()
        nxt = self.phases.work.current
        if nxt is None:
            self.note(f"**All phases done.**\n\n{self.phases.status()}")
            return
        self.note(f"**Phase {done.name} done.** Next: **{nxt.name}** — {nxt.goal}")
        if self.phases.auto:
            self._phase_begin()
        else:
            self.push_screen(PhaseGateScreen(f"Start phase {nxt.name} now (fresh context)?"), self._gate_answer)

    def _gate_answer(self, choice: str | None) -> None:
        if choice == "always":
            self.phases.auto = True
        if choice in ("yes", "always"):
            self._phase_begin()
        else:
            self._status("ready — `/phase next` starts the next phase")

    def _tiiny(self, arg: str) -> None:
        sub, _ = DeviceCommands.split(arg)
        if self.device_busy:
            self.notify("A /tiiny command is still running.", severity="warning")
        elif sub in MUTATING and self.busy:
            self.notify(f"/tiiny {sub} waits until the agent is idle (Esc to interrupt).", severity="warning")
        else:
            self.device_busy = True
            self._add(Static(Text(f"› /tiiny {arg}".rstrip()), classes="user"))
            self._busy(f"/tiiny {sub or 'status'}")
            self.run_device(arg)

    @work(thread=True, group="device", exclusive=True, exit_on_error=False)
    def run_device(self, arg: str) -> None:
        commands = DeviceCommands(self.agent.client, TuiLoaderUI(self), self.agent.config.model_id)
        try:
            result = commands.run(arg)
        except LoadCancelled:
            result = "Cancelled."
        except (TiinyError, ResolveError) as e:
            result = f"**error:** {e}"
        except Exception as e:  # never let a bug kill the UI silently
            result = f"**error:** {type(e).__name__}: {e}"
        self.call_from_thread(self._device_done, result)

    def _device_done(self, markdown: str) -> None:
        self.device_busy = False
        self.note(markdown)
        if self.busy:
            self._busy("working…")
        else:
            self._status("ready")

    def note(self, markdown: str) -> None:
        self._add(MessageView(markdown, classes="assistant"))

    def _view(self) -> None:
        if self.info.open_viewer is None:
            self.notify("No viewer in this session.", severity="warning")
            return
        self.note(f"Viewer: {self.info.open_viewer()}  (what the agent shows, and its questions, appear there)")

    def _list_skills(self) -> None:
        rows = [f"- **{name}** — {desc}" for name, desc in self.info.skills]
        self.note("**Skills** (`/<name> [task]` to use one)\n\n" + "\n".join(rows) if rows else
                   "No skills found in `.claude/skills/`, `~/.claude/skills/` or `~/.config/tai/skills/`.")

    def _jobs_cmd(self, arg: str) -> None:
        """/jobs lists the agent's background commands; /jobs stop N stops one."""
        jobs = self.agent.config.ctx.jobs
        job = _job_to_stop(jobs, arg)
        if job is not None:
            job.stop()
            self.note(f"Stopped {job.describe()}")
            return
        rows = [f"- {line}" for line in jobs.listing().splitlines()]
        self.note("**Jobs**\n\n" + "\n".join(rows) + "\n\n`/jobs stop N` stops one; all stop when you exit.")

    def _list_servers(self) -> None:
        rows = [f"- {line}" for line in self.info.servers]
        self.note("**MCP servers**\n\n" + "\n".join(rows) if rows else
                   "No MCP servers configured (`.mcp.json` or `~/.config/tai/mcp.json`).")

    # -- one wish at a time (split_ui) --------------------------------------
    def start_split(self) -> None:
        self._add(Static(Text(f"› /split {self.split.splitter.request}"), classes="user"))
        self.busy = True
        self._busy("splitting the request into wishes…")
        self.run_split()

    @work(thread=True, exclusive=True, exit_on_error=False)
    def run_split(self) -> None:
        self._pump(self.split.splitter.propose)

    # -- agent thread ------------------------------------------------------
    @work(thread=True, exclusive=True, exit_on_error=False)
    def run_turn(self, text: str) -> None:
        self._pump(lambda: self.agent.run(text))

    def _pump(self, events: Callable[[], Iterator[Event]]) -> None:
        """Worker thread: forward the agent's events to the UI."""
        try:
            for ev in events():
                self.post_message(AgentEvent(ev))
        except Exception as e:  # never let a bug kill the UI silently
            self.post_message(AgentEvent(TurnEnd("error", f"{type(e).__name__}: {e}")))

    def approve(self, tool: Tool, args: dict, preview: Preview) -> Decision:
        """Called from the agent thread; blocks until the user answers the modal."""
        self.call_from_thread(self._busy, f"waiting for you: {preview.title}")
        self.awd.waiting(preview.title)
        try:
            return self.wait_for_modal(PermissionScreen(preview), default=Decision.DENY)
        finally:
            self.awd.working()

    def _reload_agent_model(self) -> None:
        """Agent thread: load the agent's model again after something unloaded it."""
        loader = ModelLoader(self.agent.client, TuiLoaderUI(self))
        model = next((m for m in loader.catalog() if m.id == self.agent.config.model_id), None)
        if model is None:
            raise TiinyError(f"{self.agent.config.model_id} is not installed on the device")
        try:
            loader.ensure_loaded(model)
        except LoadCancelled:
            raise TiinyError(f"Reload cancelled: {model.name} is not loaded. "
                             f"Use `/tiiny load {model.name}` when you want to continue.") from None

    def wait_for_modal(self, screen: ModalScreen, default):
        """From a worker thread: show ``screen`` and block until it is dismissed.
        Quitting releases the wait, and the answer is then ``default``."""
        done = threading.Event()
        answer = [default]

        def answered(result) -> None:
            answer[0] = default if result is None else result
            done.set()

        self._pending = done
        self.call_from_thread(self.push_screen, screen, answered)
        done.wait()
        self._pending = None
        return answer[0]

    # -- events ----------------------------------------------------------
    def on_agent_event(self, message: AgentEvent) -> None:
        ev = message.event
        self.awd.event(ev)
        handler = {TextDelta: self._on_text, ReasoningDelta: self._on_reasoning, ToolStart: self._on_tool_start,
                   ToolEnd: self._on_tool_end, TurnEnd: self._on_turn_end, Notice: self._on_notice,
                   Usage: self._on_usage, PromptProgress: self._on_prompt_progress,
                   ToolCallProgress: self._on_tool_call_progress, SummaryProgress: self._on_summary_progress,
                   Compacted: self._on_compacted}[type(ev)]
        handler(ev)
        self.log_view.scroll_end(animate=False)
        if isinstance(ev, TurnEnd):
            self.awd.after_turn(ev)

    def _on_prompt_progress(self, ev: PromptProgress) -> None:
        if ev.done >= ev.total:
            self._busy("working…")
            return
        pct = ev.done * 100 // max(ev.total, 1)
        self._busy("reading the prompt…", f"{pct}% of {short_tokens(ev.total)} new tokens")

    def _on_tool_call_progress(self, ev: ToolCallProgress) -> None:
        self._busy(f"preparing {ev.name or 'a tool call'}…", f"{short_tokens(ev.chars)} chars")

    def _on_usage(self, ev: Usage) -> None:
        self.tokens = ev.total
        if self._activity is None:
            self._show(self._idle)
        else:
            self._render_activity()

    def _on_text(self, ev: TextDelta) -> None:
        if self._text is None:
            self._text_buf = ""
            self._text = MessageView(classes="assistant")
            self._add(self._text)
        self._text_buf += ev.text
        self._text.set_source(self._text_buf)

    def _on_reasoning(self, ev: ReasoningDelta) -> None:
        if self._think is None:
            self._busy("thinking…")  # only while the model really reasons
            self._think_buf = ""
            self._think = Static("", classes="thinking")
            self._add(self._think)
        self._think_buf += ev.text
        self._think.update(Text(self._think_buf))

    def _end_text(self) -> None:
        self._text = self._think = None

    def _on_tool_start(self, ev: ToolStart) -> None:
        self._end_text()
        line = Static(Text(f"⏺ {ev.label}"), classes="tool")
        self._tools[ev.call_id] = (line, ev.label)
        self._add(line)
        self._busy(ev.label)

    def _on_tool_end(self, ev: ToolEnd) -> None:
        entry = self._tools.pop(ev.call_id, None)
        if entry is not None:
            line, label = entry
            mark = " ✗ denied" if ev.denied else ("" if ev.ok else " ✗")
            line.update(Text(f"⏺ {label}{mark}"))
            line.add_class("tool-ok" if ev.ok else "tool-fail")
        body = ev.result if len(ev.result) <= RESULT_PREVIEW else ev.result[:RESULT_PREVIEW] + "\n…"
        title = _result_title(ev.result)
        self._add(Collapsible(Static(Text(body)), title=title, collapsed=True))
        self._busy("working…")

    def _on_notice(self, ev: Notice) -> None:
        self._end_text()
        self._add(Static(Text(f"• {ev.text}"), classes="notice"))
        self._busy("working…")

    def _on_turn_end(self, ev: TurnEnd) -> None:
        self._end_text()
        self.busy = False
        if ev.reason == "error":
            self._add(Static(Text(f"error: {ev.error}"), classes="tool-fail"))
        notes = {"done": "ready", "interrupted": "■ interrupted — ready",
                 "max_steps": "■ stopped: step limit reached — type continue to go on", "error": "■ error — ready",
                 "context_full": "■ stopped: context nearly full — ready",
                 "repeating": "■ stopped: the agent kept repeating the same check — type continue to go on"}
        self._status(notes.get(ev.reason, "ready"))
        if self.phases.active:
            self._phase_after_turn(ev.reason)
        elif ev.reason == "start_phases" and self.phases.requested is not None:
            self._phase_start(*self.phases.take_request())
        else:
            self.split.after_turn(ev.reason)

    # -- actions ---------------------------------------------------------
    def action_interrupt(self) -> None:
        if self.busy:
            self.agent.cancel()
            self._busy("interrupting…")

    def action_clear(self) -> None:
        if self.busy:
            self.notify("Interrupt first (Esc).", severity="warning")
            return
        self.agent.clear()
        self.awd.cleared()
        self.info.on_clear()
        self.log_view.remove_children()
        self.tokens = 0
        self._status("conversation cleared — ready")

    def _quit_on_signals(self) -> None:
        """Closing the terminal (SIGHUP) or `kill` quits like /exit, so the running commands stop too.
        Also when SIGHUP was ignored by whatever started us: textual would spin on the closed terminal."""
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGHUP, signal.SIGTERM):
            loop.add_signal_handler(sig, self.call_later, self.action_quit)

    async def action_quit(self) -> None:
        self.agent.cancel()
        if self._pending is not None:
            self._pending.set()  # release a thread waiting on a permission answer (answer stays DENY)
        self.exit()


def _label(call: dict, tools: dict[str, Tool]) -> str:
    name = call["function"]["name"]
    tool = tools.get(name)
    try:
        args = json.loads(call["function"]["arguments"] or "{}")
    except json.JSONDecodeError:
        return name
    return tool.summary(args) if tool and isinstance(args, dict) else name


def _result_title(result: str) -> str:
    lines = result.count("\n") + 1
    first = result.splitlines()[0] if result else "(no output)"
    return f"{first[:70]}" + (f"  (+{lines - 1} lines)" if lines > 1 else "")
