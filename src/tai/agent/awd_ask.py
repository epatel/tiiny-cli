"""The agent's questions on the work display page: the `ask` tool asks there and waits for the answer.

Replaces the browser viewer's `ask` when tai reports to a work display, so the person answers where
they follow the work: a button, a typed reply on the page, or text typed in tai while it waits.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import NamedTuple

from tai.agent.awd import AwdClient, AwdError, Call, page_text
from tai.agent.tools import Tool, ToolContext, ToolError

ASK_TIMEOUT = 1800.0  # seconds to wait for an answer; Esc stops sooner
POLL = 0.25
CANCELLED = "(tai stopped waiting for an answer)"


class AskCancelled(Exception):
    pass


class Question(NamedTuple):
    text: str
    choices: tuple[str, ...] = ()
    timeout: float = ASK_TIMEOUT


@dataclass
class _Open:
    """A question waiting for its answer."""
    qid: str = ""
    answer: str | None = None
    answered: threading.Event = field(default_factory=threading.Event)


class PageQuestions:
    """Questions asked on the page, by their text (the page names the question an answer is for)."""

    def __init__(self, client: AwdClient):
        self.client = client
        self._open: dict[str, _Open] = {}
        self._lock = threading.Lock()
        self._cancel = threading.Event()

    @property
    def asking(self) -> bool:
        return bool(self._open)

    def ask(self, q: Question) -> str:
        """Agent thread: post the question and block until it is answered, cancelled or times out."""
        text = q.text.strip()
        self._cancel.clear()
        waiting = _Open()
        with self._lock:
            self._open[text] = waiting
        try:
            waiting.qid = self.client.call(Call("POST", "/questions", {"text": text, "options": list(q.choices)}))["id"]
            return self._wait(waiting, q)
        except AwdError as e:
            raise AskCancelled(str(e)) from None
        finally:
            with self._lock:
                self._open.pop(text, None)

    def _wait(self, waiting: _Open, q: Question) -> str:
        deadline = time.monotonic() + q.timeout
        while not waiting.answered.wait(POLL):
            if self._cancel.is_set() or time.monotonic() > deadline:
                self._close(waiting)
                raise AskCancelled("interrupted" if self._cancel.is_set() else f"no answer within {q.timeout:.0f}s")
        return waiting.answer or ""

    def take(self, message: dict) -> bool:
        """Reader thread: a message from the page that answers one of our questions; False if it doesn't."""
        with self._lock:
            waiting = self._open.get(message.get("re") or "")
        if waiting is None:
            return False
        waiting.answer = page_text({**message, "re": None})
        waiting.answered.set()
        return True

    def answer_here(self, text: str) -> bool:
        """UI thread: the person typed an answer in tai. Answers the latest question and closes it on the
        page; False when nothing is being asked."""
        with self._lock:
            waiting = next(reversed(self._open.values()), None)
        if waiting is None:
            return False
        waiting.answer = text
        waiting.answered.set()
        threading.Thread(target=self._close, args=(waiting, text), daemon=True).start()
        return True

    def cancel(self) -> None:
        """Esc: stop waiting."""
        self._cancel.set()

    def _close(self, waiting: _Open, text: str = CANCELLED) -> None:
        """Answered elsewhere or given up: the page takes the buttons away."""
        if not waiting.qid:
            return
        try:
            self.client.call(Call("POST", "/questions/answered", {"text": text, "id": waiting.qid}), timeout=5)
        except AwdError:
            pass  # the question stays open on the page; the next answer to it goes to the agent as a message


def make_page_ask_tool(questions: PageQuestions) -> Tool:
    def run(args: dict, ctx: ToolContext) -> str:
        choices = tuple(str(c).strip() for c in args.get("choices") or [] if str(c).strip())
        try:
            answer = questions.ask(Question(args["question"], choices))
        except AskCancelled as e:
            raise ToolError(f"No answer from the user ({e})") from None
        return f"The user answered: {answer}"

    return Tool("ask", "Ask the user a question on the page where they follow your work, and wait for the "
                       "answer. Give choices for one-click answers, or none for a free-text answer. Use it when "
                       "you need the user's decision to go on.",
                {"question": {"type": "string"},
                 "choices": {"type": "array", "items": {"type": "string"}, "description": "Answers to pick from"}},
                run, required=["question"])
