"""The same check, again and again: a message to the model, then the end of the turn.

Seen live (2026-12-14, Qwen4-35B): a finished wish, and 22 runs of ``todo.py done 999; echo "exit: $?"``
with another label in the echo each time. Every run passed, so the fix-loop note never came. Replayed
on the device, a note added to the result changed nothing (4 of 5 went on), also when it came first or
replaced the output; a message of its own that quotes the task and asks for an answer ended it 6 of 6
times. A repeat is the same bash command with the same output since the last edit; echoed labels and
timings don't count. Not only back to back: the next run alternated between two commands 80 times.
In 231 saved conversations only three reached three repeats, all real loops; the others had at most two.
Waiting (``sleep``) is not a repeat.
"""

from __future__ import annotations

import re
from collections import Counter

ASK_AT = 3  # the same check's run after which the model is asked for its answer
STOP_AT = 6  # the run that ends the turn

MESSAGE = """Stop running checks: you have run the same one {n} times, with the same result and no edit in between. The task:
{task}

Say in one or two sentences whether it is done, going by the results you already have. Only if something is \
missing, change what is wrong."""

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

    def message(self, task: str) -> str | None:
        """The message to send after this step, once until the next edit; else None."""
        if self.count < ASK_AT or self._asked:
            return None
        self._asked = True
        return MESSAGE.format(n=self.count, task=task)
