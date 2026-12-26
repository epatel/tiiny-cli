"""The same check, again and again: a message to the model, then the end of the turn.

Seen live (2026-12-14, Qwen4-35B): a finished wish, and 22 runs of ``todo.py done 999; echo "exit: $?"``
with another label in the echo each time. Every run passed, so the fix-loop note never came. Replayed
on the device, a note added to the result changed nothing (4 of 5 went on), also when it came first or
replaced the output; a message of its own that quotes the task and asks for an answer ended it 6 of 6
times. A repeat is the same bash command with the same output since the last edit; echoed labels and
timings don't count. Not only back to back: the next run alternated between two commands 80 times.
In 231 saved conversations only three reached three repeats, all real loops; the others had at most two.
Waiting (``sleep``) is not a repeat.

Other tools count only back to back: the same call with the same arguments and the same result, again
and again. Seen live (2026-12-26, Qwen4-35B, thinking off, a QSpec build): after reading the spec files
it read ``lenses/program.qspec`` 31 times in a row with no text, twice at the same point. Polling a
background job (``job_output``) is waiting, not a repeat.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from typing import Any, NamedTuple

ASK_AT = 3  # the same check's run after which the model is asked for its answer
STOP_AT = 6  # the run that ends the turn

MESSAGE = """Stop running checks: you have run the same one {n} times, with the same result and no edit in between. The task:
{task}

Say in one or two sentences whether it is done, going by the results you already have. Only if something is \
missing, change what is wrong."""

CALL_MESSAGE = """Stop calling {tool} with the same arguments: you made the same call {n} times in a row and got the \
same result each time, so you already have it. The task:
{task}

Go on with the task using what you already have. If it is done, say so in one or two sentences."""

WAITING_TOOLS = ("job_output",)



class Call(NamedTuple):
    """A tool call and what it returned."""
    name: str
    args: Any
    result: str

    def key(self) -> tuple[str, str, str]:
        return self.name, json.dumps(self.args, sort_keys=True, default=str), self.result


_ECHO = re.compile(r"""\becho\s+("[^"]*"|'[^']*'|[^\s;&|]+)""")
_TIMING = re.compile(r"\b\d+(?:\.\d+)?\s?m?s\b")
_REDIRECT = re.compile(r"\s*\d?>\s*(?:&\d|/dev/null)")


def _labels(command: str) -> list[str]:
    """The fixed text in front of what each echo prints (``"exit: $?"`` → ``exit: ``)."""
    texts = (text.strip("\"'").split("$")[0] for text in _ECHO.findall(command))
    return [text for text in texts if text]


def _unlabelled(line: str, labels: list[str]) -> str:
    return next((line[len(label):] for label in labels if line.startswith(label)), line)


def check_key(command: str, result: str) -> tuple[str, str]:
    """What makes two runs the same check: the command and its output, without echoed labels and timings."""
    labels = _labels(command)
    plain = " ".join(_REDIRECT.sub("", _ECHO.sub("echo", command)).split())
    status, *output = result.splitlines() or [""]  # the first line is tai's own "exit code N"
    return plain, "\n".join([status, *(_unlabelled(line, labels) for line in _TIMING.sub("", "\n".join(output)).splitlines())])


class Repeats:
    """How many times the same check was run since the last edit."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self._runs: Counter[tuple[str, str]] = Counter()
        self.count = 0  # of the check that ran last
        self._asked = False
        self._last: tuple[str, str, str] | None = None  # the last call of another tool, to count it back to back
        self._tool = "bash"

    @property
    def stuck(self) -> bool:
        return self.count >= STOP_AT

    def ran(self, command: str, result: str) -> None:
        if re.search(r"\bsleep\b", command):
            self.count = 0
            return
        key = check_key(command, result)
        self._runs[key] += 1
        self.count = self._runs[key]
        self._last, self._tool = None, "bash"

    def called(self, call: Call) -> None:
        """A call of any tool but bash, write and edit: a repeat only right after the same call."""
        if call.name in WAITING_TOOLS:
            self.count, self._last = 0, None
            return
        key = call.key()
        self.count = self.count + 1 if key == self._last else 1
        self._last, self._tool = key, call.name

    def message(self, task: str) -> str | None:
        """The message to send after this step, once until the next edit; else None."""
        if self.count < ASK_AT or self._asked:
            return None
        self._asked = True
        if self._tool == "bash":
            return MESSAGE.format(n=self.count, task=task)
        return CALL_MESSAGE.format(tool=self._tool, n=self.count, task=task)
