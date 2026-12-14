"""One wish at a time for `tai agent`: a request with several wishes is split into its parts, the
user changes or approves the list, and each wish is built in a fresh conversation.

Measured against the same agent given the whole request at once (cards/agent-context.md): better
tested and fewer silent mistakes, about three times slower. Kept plain on purpose: extra rules
and tests written beforehand made the results worse.

UI-independent like the loop: the UI runs ``propose``, shows ``wishes``, then sends the prompt of
each ``begin``; ``split_ui`` does that for the TUI.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import replace

from tai.agent.loop import Agent, Decision, Event, PromptProgress, TextDelta, ToolCallProgress, TurnEnd
from tai.client import TiinyError

ASK = """Split this request into its separate wishes, so that they can be built one at a time, in this order:

{request}

Reply with one wish per line and nothing else. Use the user's own words, copied exactly, with every command, \
name and number in them: don't reword, explain, add or leave out anything, except sentences that ask for nothing. A wish is something the user can try \
out when it is done. Two commands are two wishes; a sentence that only explains a wish stays on its line."""

ASK_SYSTEM = "You split requests into parts. You copy the user's words; you never do what the request asks for."

SYSTEM = """
# One wish at a time
The work is done one wish at a time, each in a new conversation. The user's whole request:
"{request}"
You are given one wish of it. Do only that one: the others are done already or come later. Keep what is there
working, and build yours so that the other wishes fit with it. Try things out in a temporary folder, and leave no
files in the project that don't belong there.
"""

BULLET = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+")


def parse(text: str) -> list[str]:
    """One wish per line; bullets, numbers and empty lines are dropped."""
    lines = (BULLET.sub("", line).strip() for line in text.splitlines())
    return [line for line in lines if line]


def reworded(request: str, wishes: list[str]) -> list[str]:
    """The wishes that aren't in the request word for word."""
    said = _words(request)
    return [w for w in wishes if _words(w) not in said]


def _words(text: str) -> str:
    words = re.findall(r"[^\W_]+", text.lower())
    return f" {' '.join(words)} "


class Splitter:
    """The wishes of one request and which of them is being built."""

    def __init__(self, agent: Agent):
        self.agent = agent
        self.request = ""
        self.wishes: list[str] = []
        self.at = 0  # the wish being built, from 1; 0 before the first
        self.active = False  # the list is approved and not all wishes are built
        self._system, self._offer = "", None

    def propose(self) -> Iterator[Event]:
        """Ask the model for the wishes of ``request``; ends with TurnEnd("split") and ``wishes`` filled in.

        Asked on the side, with instructions of its own and no tools: as the coding agent, Qwen4
        summarised or repeated the request instead of splitting it."""
        self.wishes = []
        aside = Agent(self.agent.client, replace(self.agent.config, system=ASK_SYSTEM, tools={}), lambda *a: Decision.DENY)
        self.agent.on_cancel.append(aside.cancel)
        try:
            text = yield from self._reply(aside.stream([{"role": "user", "content": ASK.format(request=self.request)}]))
        except TiinyError as e:
            yield TurnEnd("error", str(e))
            return
        finally:
            self.agent.on_cancel.remove(aside.cancel)
        if aside.cancelled:
            yield TurnEnd("interrupted")
            return
        self.wishes = parse(text) or [" ".join(self.request.split())]
        yield TurnEnd("split")

    @staticmethod
    def _reply(stream: Iterator[Event]) -> Iterator[Event]:
        """Pass on only the progress of the streamed answer; returns its text."""
        chars = 0
        while True:
            try:
                ev = next(stream)
            except StopIteration as done:
                return done.value.get("content") or ""
            if isinstance(ev, TextDelta):
                chars += len(ev.text)
                yield ToolCallProgress("the list of wishes", chars)
            elif isinstance(ev, PromptProgress):
                yield ev

    def start(self, wishes: list[str]) -> None:
        """Build these: the list as the user approved it."""
        config = self.agent.config
        self.wishes, self.at, self.active = wishes, 0, True
        self._system = config.system
        config.system += SYSTEM.format(request=self.request)
        self._offer = config.tools.pop("start_phases", None)  # one way of dividing the work is enough

    def begin(self, again: bool = False) -> str:
        """A fresh conversation for the next wish (or the same one ``again``); returns its prompt."""
        self.at = max(self.at, 1) if again else self.at + 1
        self.agent.clear()
        self.agent.nudges.wish = self.wishes[self.at - 1]
        return self.agent.nudges.wish

    @property
    def last(self) -> bool:
        return self.at >= len(self.wishes)

    @property
    def asking(self) -> bool:
        """The agent's last reply ends with a question, so the wish may not be built yet."""
        msg = self.agent.messages[-1] if self.agent.messages else {}
        return msg.get("role") == "assistant" and (msg.get("content") or "").rstrip(" *_`)").endswith("?")

    def stop(self) -> None:
        """Back to normal; the wishes stay for ``status``."""
        if not self.active:
            return
        self.active = False
        self.agent.nudges.wish = ""
        self.agent.config.system = self._system
        if self._offer is not None:
            self.agent.config.tools["start_phases"] = self._offer

    def label(self) -> str:
        return f"wish {self.at}/{len(self.wishes)}" if self.active and self.at else ""

    def status(self) -> str:
        """Markdown list: built, being built, still to come."""
        building = self.at if self.active else len(self.wishes) + 1
        marks = ("✓" if n < building else "▶" if n == building else "·" for n in range(1, len(self.wishes) + 1))
        return "\n".join(f"- {mark} {wish}" for mark, wish in zip(marks, self.wishes))
