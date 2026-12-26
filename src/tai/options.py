"""Click option bundles: related CLI options grouped into one typed parameter.

``@bundle("opts", ChatOptions, "model", "system", "think")`` pops those keyword
arguments from the click call and passes ``opts=ChatOptions(...)`` instead.
Apply it below the options it collects (closest to the function).
"""

from __future__ import annotations

# CLI boundary: click hands over plain strings, which this module turns into typed options.
# aihealth: disable=primitive_obsession

import base64
import functools
import json
from dataclasses import dataclass, field
from pathlib import Path

import click

from tai.chat import data_url


def bundle(param: str, cls: type, *fields: str):
    def decorate(f):
        @functools.wraps(f)
        def wrapper(*args, **kwargs):
            kwargs[param] = cls(**{name: kwargs.pop(name) for name in fields})
            return f(*args, **kwargs)
        return wrapper
    return decorate


# ---------------------------------------------------------------- -x KEY=VALUE
def _value(raw: str):
    """JSON when it parses (0.2, true, [1,2], {"a":1}), else the text as is."""
    try:
        return json.loads(raw)
    except ValueError:
        return raw


def _set_path(target: dict, key: str, value) -> None:
    *parents, last = key.split(".")
    for name in parents:
        target = target.setdefault(name, {})
        if not isinstance(target, dict):
            raise click.BadParameter(f"{key}: {name} is already set to a value, not an object")
    target[last] = value


def parse_extras(ctx, param, pairs: tuple[str, ...]) -> dict:
    """``("language=sv", "a.b=1")`` -> ``{"language": "sv", "a": {"b": 1}}``."""
    extra: dict = {}
    for pair in pairs:
        key, sep, raw = pair.partition("=")
        if not sep or not key:
            raise click.BadParameter(f"{pair!r}: use KEY=VALUE, e.g. language=sv")
        _set_path(extra, key, _value(raw))
    return extra


def merge(base: dict, extra: dict) -> dict:
    """``extra`` over ``base``, merging nested objects instead of replacing them."""
    merged = dict(base)
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            value = merge(merged[key], value)
        merged[key] = value
    return merged


def extra_option(where: str):
    """-x/--extra KEY=VALUE (repeatable) as ``extra: dict``; ``where`` says where it is sent."""
    return click.option(
        "-x", "--extra", "extra", multiple=True, callback=parse_extras, metavar="KEY=VALUE",
        help=f"Extra field sent {where}, for options tai has no flag for (see `tai info`). "
             "Repeatable; a.b=1 nests; values are JSON when they parse (0.2, true), else text.")


@dataclass(frozen=True)
class ChatOptions:
    """Shared by `ask` and `chat`."""
    model: str | None = None
    system: str | None = None
    think: bool | None = None
    extra: dict = field(default_factory=dict)  # -x fields for the chat request body
    effort: str | None = None  # reasoning_effort, for models whose catalog lists levels


def with_instructions(f):
    """Pop the -i/--instructions flag and add the folder's AGENTS.md / CLAUDE.md to ``system``."""
    @functools.wraps(f)
    def wrapper(*args, **kwargs):
        if kwargs.pop("instructions"):
            from tai.agent.prompt import INSTRUCTION_FILES, project_instructions

            found = project_instructions(Path.cwd()).strip()
            if not found:
                raise click.UsageError(f"-i: no {' or '.join(INSTRUCTION_FILES)} in {Path.cwd()}.")
            kwargs["system"] = "\n\n".join(filter(None, [kwargs["system"], found]))
        return f(*args, **kwargs)
    return wrapper


def chat_options(f):
    """Add -m/--model, -s/--system, -i/--instructions, --think/--no-think, --effort and -x as
    ``opts: ChatOptions``."""
    f = bundle("opts", ChatOptions, "model", "system", "think", "extra", "effort")(f)
    f = with_instructions(f)
    f = extra_option("in the chat request (e.g. temperature=0.2)")(f)
    f = click.option("--effort", help="Reasoning effort, e.g. low or high (models whose catalog lists levels; "
                                      "`tai info MODEL` shows them).")(f)
    f = click.option("--think/--no-think", default=None,
                     help="Toggle reasoning on models that support it.")(f)
    f = click.option("-i", "--instructions", is_flag=True,
                     help="Add this folder's AGENTS.md (or CLAUDE.md) to the system prompt, as `tai agent` does.")(f)
    f = click.option("-s", "--system", help="System prompt.")(f)
    return click.option("-m", "--model", help="Chat model (default: a loaded one, or your default).")(f)


@dataclass(frozen=True)
class SavedFile:
    """Where a generated file goes (-o) and whether to open it when done (--open)."""
    output: Path
    open_: bool = False


def saved_file(default: str, noun: str):
    """Add -o/--output (default ``default``) and --open as ``saved: SavedFile``."""
    def decorate(f):
        f = bundle("saved", SavedFile, "output", "open_")(f)
        f = click.option("--open", "open_", is_flag=True, help=f"Open the {noun} when done.")(f)
        return click.option("-o", "--output", type=click.Path(path_type=Path), default=Path(default),
                            show_default=True)(f)
    return decorate


@dataclass(frozen=True)
class Prompt:
    """PROMPT words and -m/--model of a command that generates a file (image, video)."""
    prompt: tuple[str, ...] = ()
    model: str | None = None

    @property
    def text(self) -> str:
        return " ".join(self.prompt)


def generator(default: str, noun: str):
    """PROMPT and -m as ``req: Prompt``, -o/--open as ``saved: SavedFile``, and a --seed
    (random unless given; collect it in the command's own bundle)."""
    def decorate(f):
        f = click.option("--seed", type=click.IntRange(0),
                         help=f"Reuse a seed to reproduce the {noun} (default: random).")(f)
        f = saved_file(default, noun)(f)
        f = bundle("req", Prompt, "prompt", "model")(f)
        f = click.option("-m", "--model")(f)
        return click.argument("prompt", nargs=-1, required=True)(f)
    return decorate


@dataclass(frozen=True)
class Question:
    """What `ask` sends: the prompt words plus attached files."""
    prompt: tuple[str, ...] = ()
    files: tuple[Path, ...] = ()


@dataclass(frozen=True)
class AskOutput:
    show_thinking: bool = False
    as_json: bool = False


@dataclass(frozen=True)
class SessionRef:
    """Which chat session to use: resume by id/name, continue the latest, or a new named one.
    ``no_save``: a new session kept only in memory, never written to the history."""
    resume: str | None = None
    cont: bool = False
    name: str | None = None
    no_save: bool = False

    @property
    def resuming(self) -> bool:
        return bool(self.resume or self.cont)


@dataclass(frozen=True)
class AgentRequest:
    """`tai agent` options."""
    task: tuple[str, ...] = ()
    model: str | None = None
    resume: str | None = None
    cont: bool = False
    no_mcp: bool = False
    no_save: bool = False
    think: bool | None = None  # --think/--no-think; None: agent.think, then think
    phase: bool = False  # --phase: TASK is the goal of phased work
    split: bool = False  # --split: build TASK's wishes one at a time
    awd: bool | None = None  # --awd/--no-awd: report to the work display; None: the agent.awd setting

    @property
    def text(self) -> str | None:
        return " ".join(self.task) or None

    def check(self) -> None:
        """--phase and --split start something new with TASK."""
        if not (self.phase or self.split):
            return
        option = "--phase" if self.phase else "--split"
        if self.phase and self.split:
            raise click.UsageError("Use either --phase or --split.")
        if not self.text:
            raise click.UsageError(f'{option} needs a TASK, e.g. tai agent {option} "add shell completion"')
        if self.resume or self.cont:
            raise click.UsageError(f"{option} starts something new; leave out -r and -c. "
                                   "(/phase resume inside the agent continues phased work.)")

    @property
    def session(self) -> SessionRef:
        return SessionRef(resume=self.resume, cont=self.cont, no_save=self.no_save)


@dataclass(frozen=True)
class ImageOptions:
    """`tai image` generation settings. The device doesn't report the seed it used,
    so a missing one is picked here to keep every result reproducible."""
    size: str = "1024x1024"
    seed: int | None = None
    steps: int | None = None
    guidance: float | None = None
    negative: str | None = None
    extra: dict = field(default_factory=dict)  # -x fields, over the ones above
    images: tuple[Path, ...] = ()  # pictures to start from (editing): one as ``image``, more as ``images``

    def request(self, seed: int) -> dict:
        fields = {"size": self.size, "seed": seed, "steps": self.steps,
                  "guidance_scale": self.guidance, "negative_prompt": self.negative, **self._images()}
        return merge({k: v for k, v in fields.items() if v is not None}, self.extra)

    def _images(self) -> dict:
        uris = [data_url(p) for p in self.images]
        return {"image": uris[0]} if len(uris) == 1 else {"images": uris} if uris else {}


@dataclass(frozen=True)
class TtsConfig:
    """`tai tts` voice settings, sent as the request's ``config``."""
    instruct: str | None = None
    extra: dict = field(default_factory=dict)  # -x fields, e.g. language
    clone: Path | None = None  # reference recording (WAV) of the voice to clone
    clone_text: str | None = None  # its words (Qwen3-VoiceClone needs them; VibeVoice refuses them)

    def config(self, default_instruct: str | None = None) -> dict | None:
        instruct = None if self.clone else (self.instruct or default_instruct)
        given = {"instruct": instruct} if instruct else {}
        if self.clone:
            given["ref_audio"] = base64.b64encode(self.clone.read_bytes()).decode()
        if self.clone_text:
            given["ref_text"] = self.clone_text
        return merge(given, self.extra) or None


@dataclass(frozen=True)
class AsrOptions:
    """`tai asr` form fields besides model and file."""
    language: str | None = None
    extra: dict = field(default_factory=dict)

    def fields(self) -> dict[str, str]:
        given = merge({"language": self.language} if self.language else {}, self.extra)
        return {k: v if isinstance(v, str) else json.dumps(v) for k, v in given.items()}
