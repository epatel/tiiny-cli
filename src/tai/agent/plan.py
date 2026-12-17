"""The `plan` tool: a short task list the agent keeps while it works, shown on the work display page.

Only offered when tai reports to an Agent Work Display (`--awd`): the list is for the person
watching there, and without a page a tool the model needn't call would only cost turns.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from tai.agent.awd import Task
from tai.agent.tools import Tool, ToolContext, ToolError

MAX_TASKS = 20

DESCRIPTION = ("Keep a short task list that the user follows on a page while you work. Before work that takes "
               "several steps, call it with `tasks`. As you go, mark the task you start with `doing` and those "
               "you finished with `done`. Send `tasks` again when the plan changes. Skip it for a quick answer "
               "or a one-step change.")

# The one prompt line the work display adds: in one live run the model never called `plan` without it.
HINT = ("\n# Work display\nThe user follows your work on a page: for a task with several steps, first list the steps "
        "with the `plan` tool, then mark each one as you start and finish it.\n")
MARKS = {"pending": " ", "in_progress": ">", "done": "x"}


@dataclass
class TaskList:
    """The agent's tasks, in order; empty until it makes a plan."""
    tasks: list[Task] = field(default_factory=list)
    goal: str = ""  # what the list is for; filled in by whoever shows it
    on_change: Callable[[], None] = lambda: None  # called on the agent's thread after each change

    def clear(self) -> None:
        self.tasks, self.goal = [], ""

    def replace(self, titles: list[str]) -> None:
        titles = [str(t).strip() for t in titles if str(t).strip()]
        if not titles:
            raise ToolError("`tasks` needs at least one task")
        if len(titles) > MAX_TASKS:
            raise ToolError(f"Keep the list short: at most {MAX_TASKS} tasks")
        self.tasks, self.goal = [Task(t, "pending") for t in titles], ""

    def mark(self, numbers: list[int], status: str) -> None:
        for n in numbers:
            if not (isinstance(n, int) and 1 <= n <= len(self.tasks)):
                raise ToolError(f"No task {n}: the list has {len(self.tasks)} (numbers start at 1)")
            self.tasks[n - 1] = self.tasks[n - 1]._replace(status=status)

    def text(self) -> str:
        return "\n".join(f"{n}. [{MARKS.get(t.status, ' ')}] {t.title}" for n, t in enumerate(self.tasks, 1))


def _numbers(value) -> list[int]:
    """`done` as the model sends it: a number, a list of numbers, or numbers as strings."""
    items = value if isinstance(value, list) else [value]
    try:
        return [int(v) for v in items]
    except (TypeError, ValueError):
        raise ToolError("`done` and `doing` take task numbers, such as [1, 2] and 3") from None


def make_plan_tool(tasks: TaskList) -> Tool:
    def run(args: dict, ctx: ToolContext) -> str:
        if args.get("tasks"):
            tasks.replace(args["tasks"])
        if not tasks.tasks:
            raise ToolError("There is no list yet: send `tasks` first")
        if args.get("done") is not None:
            tasks.mark(_numbers(args["done"]), "done")
        if args.get("doing") is not None:
            tasks.mark(_numbers(args["doing"]), "in_progress")
        tasks.on_change()  # now: the UI thread would see the list only after later calls changed it
        return tasks.text()

    return Tool("plan", DESCRIPTION,
                {"tasks": {"type": "array", "items": {"type": "string"},
                           "description": "The whole list, in order (replaces the old one)"},
                 "doing": {"type": "integer", "description": "The number of the task you start now"},
                 "done": {"type": "array", "items": {"type": "integer"},
                          "description": "Numbers of the tasks you finished"}},
                run)
