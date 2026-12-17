"""tai command-line interface."""

from __future__ import annotations

import json
import mimetypes
import os
import platform
import random
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

import click
import httpx
from rich.console import Console
from rich.progress import BarColumn, MofNCompleteColumn, Progress, TextColumn, TimeElapsedColumn
from rich.table import Table
from rich.text import Text

from tai import __version__
from tai import usage as usage_mod
from tai.chat import ChatSession, SessionState, user_message
from tai.client import TiinyClient, TiinyError
from tai.config import ConfigError, Env, Settings, data_dir, load_settings
from tai.keys_cli import keys_group
from tai.db import Store
from tai.hfimport import CONTROLS as IMPORT_CONTROLS
from tai.hfimport import HfModel, ImportChoice, ImportJob, ImportOptions, Inspection, event_note, find_job
from tai.info import catalog_row, render, reported, reports_options
from tai.loader import LoadCancelled, ModelLoader
from tai.mesh import Mesh3D, MeshOptions
from tai.models import (SORTS, Model, ResolveError, build_catalog, fit_columns, gigabytes, in_list_order, match_store, resolve,
                        short_tokens)
from tai.music import MusicJob, MusicOptions
from tai.options import (AgentRequest, AskOutput, AsrOptions, ChatOptions, ImageOptions, Prompt,
                         Question, SavedFile, SessionRef, TtsConfig, bundle, chat_options, extra_option,
                         generator, merge)
from tai.video import MAX_SECONDS, VideoJob, VideoOptions

out = Console()
err = Console(stderr=True)

SETTING_KEYS = {
    "default.chat", "default.agent", "default.image", "default.tts", "default.asr", "default.embed", "default.3d",
    "think",  # on|off — default thinking mode for models that can toggle it
    "agent.think",  # on|off — the same for `tai agent` only (overrides `think` there)
    "agent.compact",  # off or 50-95 — % of the context window at which `tai agent` compacts (default 85)
    "agent.max_steps",  # off or a number >= 10 — model calls per `tai agent` turn (default 200; no limit in phases)
    "agent.recheck",  # on|off — `tai agent` checks its work against the task's requirements before a turn ends (on)
    "agent.awd",  # on|off|URL — `tai agent` reports to an Agent Work Display page (off; on = http://127.0.0.1:8765)
    "agent.search",  # duckduckgo|brave|URL — `tai agent`'s web_search (duckduckgo; brave needs BRAVE_API_KEY; URL = SearXNG)
    "agent.permissions",  # project|ask — `tai agent`: project edits and sandboxed commands run unasked (project)
    "show_thinking",  # on|off — print reasoning in `tai chat` (off: a "thinking…" spinner; `/think show|hide`)
    "tts.instruct",  # default voice-design instruct, e.g. "female, british accent"
}


class App:
    def __init__(self, device: str | None, yes: bool, url: str | None = None):
        self._device, self._url = device, url
        self.yes = yes
        self._client: TiinyClient | None = None
        self._store: Store | None = None

    @property
    def client(self) -> TiinyClient:
        if self._client is None:
            self._client = TiinyClient(load_settings(device=self._device, url=self._url))
        return self._client

    @property
    def remote(self) -> bool:
        """Client mode: --url or TAI_URL points at a `tai serve`."""
        return bool(self._url or Env().first("TAI_URL"))

    def device_settings(self) -> Settings:
        """The device itself (for `tai serve`), ignoring TAI_URL."""
        return load_settings(device=self._device, direct=True)

    @property
    def store(self) -> Store:
        if self._store is None:
            self._store = Store(data_dir() / "tai.db")
        return self._store

    def unsaved(self, session: SessionRef) -> None:
        """--no-save: from here on, use an in-memory copy of the store (settings only),
        so this session never reaches the history on disk."""
        if not session.no_save:
            return
        if session.resuming:
            raise click.UsageError("--no-save starts a new session; it can't resume a saved one.")
        self._store = self.store.private_copy()
        err.print("[dim]Not saved to tai's history. The Tiiny itself still records chats in its vault.[/]")

    def catalog(self) -> list[Model]:
        return build_catalog(self.client.models(), self.client.running())

    def agent_model(self, query: str | None) -> Model:
        """A chat model that supports tool use (for `tai agent`)."""
        tool_models = [m for m in self.catalog() if m.task == "chat" and m.tools]
        return resolve(tool_models, query, "chat", default=self.store.get_setting("default.agent"))

    def clone_model(self, query: str | None) -> Model:
        """A TTS model for --clone: ``query`` if given, else one that can clone, a loaded one first."""
        cloners = [m for m in self.catalog() if m.task == "tts" and m.clones]
        if query:
            return self.model_for("tts", query)
        if not cloners:
            raise ResolveError("No installed TTS model can clone a voice: tai download voiceclone")
        return min(cloners, key=lambda m: (not m.loaded, m.npu))

    def model_for(self, task: str, query: str | None) -> Model:
        models = self.catalog()
        return resolve(models, query, task, default=self.store.get_setting(f"default.{task}"))

    # -- loading ---------------------------------------------------------
    def ensure_loaded(self, target: Model) -> None:
        """Load ``target`` if needed, asking before unloading anything (see cards/npu-swapping.md)."""
        try:
            ModelLoader(self.client, CliLoaderUI(self.yes)).ensure_loaded(target)
        except LoadCancelled:
            raise click.Abort() from None


class CliLoaderUI:
    """Terminal prompts and a transient progress bar on stderr."""

    def __init__(self, yes: bool):
        self.yes = yes

    def confirm(self, question: str) -> bool:
        err.print(f"[yellow]{question}[/]", highlight=False)
        return self.yes or click.confirm("Proceed?", default=True, err=True)

    def info(self, message: str) -> None:
        err.print(f"[green]{message}[/]" if message.startswith("Loaded") else message, highlight=False)

    @contextmanager
    def progress(self, name: str):
        with Progress(TextColumn("[bold]Loading {task.fields[name]}"), BarColumn(),
                      TextColumn("{task.percentage:>3.0f}%"), TextColumn("[dim]{task.fields[msg]}"),
                      TimeElapsedColumn(), console=err, transient=True) as prog:
            tid = prog.add_task("load", total=100, name=name, msg="")
            yield lambda pct, msg: prog.update(tid, completed=pct, msg=msg[:50])


pass_app = click.make_pass_decorator(App)


class TaiGroup(click.Group):
    def invoke(self, ctx):
        try:
            return super().invoke(ctx)
        except (ConfigError, TiinyError, ResolveError) as e:
            err.print(f"[red]error:[/] {e}")
            sys.exit(1)
        except httpx.TransportError as e:
            err.print(f"[red]error:[/] {_unreachable(e, ctx.obj)}")
            sys.exit(1)
        except KeyboardInterrupt:
            err.print("[dim]interrupted[/]")
            sys.exit(130)


def _unreachable(e: httpx.TransportError, app: App) -> str:
    """What to say about a connection that failed or broke, in place of a traceback."""
    try:
        host = e.request.url.host
    except RuntimeError:  # raised outside a request
        host = "the device"
    return f"can't reach {host}: {e or type(e).__name__}. {app.client.settings.unreachable_hint}"


@click.group(cls=TaiGroup)
@click.option("--device", envvar="TAI_DEVICE", help="Device address (default: from tiiny config).")
@click.option("--url", is_eager=True,  # eager: parsed before --version, which shows the server
              help="Use a `tai serve` at this URL instead of the device (or set TAI_URL; key: TAI_API_KEY).")
@click.option("-y", "--yes", is_flag=True, envvar="TAI_YES", help="Don't ask before unloading models.")
@click.option("--version", is_flag=True, expose_value=False, is_eager=True, callback=lambda ctx, _p, v: _version(ctx, v),
              help="Show the version (and the build, from git) and exit.")
@click.pass_context
def cli(ctx, device, url, yes):
    """Use every model on your Tiiny device. Models are loaded on demand;
    when the NPU is full you'll be asked which models to unload.

    Talks to the device directly, or through `tai serve` when --url / TAI_URL is set."""
    ctx.obj = App(device, yes, url)


def _version(ctx: click.Context, given: bool) -> None:
    """Asks git only when --version is given, not on every command."""
    if given and not ctx.resilient_parsing:
        from tai.build import version_text
        click.echo(version_text(__version__))
        server = _server_version(ctx.params.get("url"))
        if server:
            click.echo(f"server: {server}")
        ctx.exit()


def _server_version(url: str | None) -> str | None:
    """Client mode: what the `tai serve` in between runs. None when talking to the device directly."""
    from tai.build import describe

    try:
        settings = load_settings(url=url)
    except ConfigError:
        return None
    if not settings.via_server:
        return None
    try:
        v = TiinyClient(settings).server_version()
    except (TiinyError, httpx.HTTPError) as e:
        old = str(e).startswith("HTTP 404")  # a server from before this endpoint
        return "an older tai serve (no version endpoint)" if old else f"unknown ({e})"
    return f"tai serve {describe(v.get('version', '?'), v.get('build'))} at {settings.device}"


def main():
    cli()


# ---------------------------------------------------------------- models
@cli.command("models")
@click.option("--json", "as_json", is_flag=True)
@click.option("--sort", "sort_by", type=click.Choice(SORTS), default="size", show_default=True,
              help="Order within each type.")
@pass_app
def models_cmd(app: App, as_json, sort_by):
    """List installed models by type, what they do, and whether they're loaded."""
    models = app.catalog()
    defaults = app.store.settings()
    if as_json:
        out.print_json(json.dumps([m.__dict__ | {"task": m.task} for m in models]))
        return
    rows = [_model_row(m, is_default=defaults.get(f"default.{m.task}") == m.id) for m in in_list_order(models, sort_by)]
    out.print(_models_table(rows, out.width))
    used = sum(m.npu for m in models if m.loaded)
    out.print(f"[dim]● loaded  ○ not loaded  * your default  ↑ update available — NPU in use: {used}%[/]")


MODEL_COLUMNS = ("", "Name", "Type", "Task", "Params", "Size", "NPU", "Context", "Version", "Model ID")
NUMBER_COLUMNS = {"Params", "Size", "NPU", "Context"}
# Left out first when the terminal is narrow (Task repeats Type); Name is cut short only as a last resort.
DROP_FIRST = ("Model ID", "Task", "Version", "Context", "Params", "Type")


def _models_table(rows: list[tuple[str, ...]], width: int) -> Table:
    """The models table in ``width`` cells: whole columns are left out rather than cut short."""
    widths = [max([len(col)] + [Text.from_markup(r[i]).cell_len for r in rows]) for i, col in enumerate(MODEL_COLUMNS)]
    name = MODEL_COLUMNS.index("Name")
    widths_cut = list(widths)
    widths_cut[name] = min(widths[name], 24)  # Name is cut no shorter than this before columns go
    shown = sorted(fit_columns(widths_cut, [MODEL_COLUMNS.index(c) for c in DROP_FIRST], width))
    name_room = width - sum(widths[i] + 2 for i in shown if i != name) - 2
    t = Table(box=None, header_style="bold")
    for i in shown:
        _add_model_column(t, MODEL_COLUMNS[i], widths[i], max(widths_cut[name], name_room))
    for r in rows:
        t.add_row(*(r[i] for i in shown))
    return t


def _add_model_column(t: Table, col: str, width: int, name_room: int) -> None:
    if col == "Name":
        t.add_column(col, no_wrap=True, overflow="ellipsis", max_width=name_room)
    else:
        t.add_column(col, no_wrap=True, min_width=width, justify="right" if col in NUMBER_COLUMNS else "left")


def _model_row(m: Model, is_default: bool) -> tuple[str, ...]:
    mark = "[green]●[/]" if m.loaded else ("[yellow]◐[/]" if m.status not in ("downloaded", "") else "[dim]○[/]")
    context = short_tokens(m.context) if m.context else ""
    star = " *" if is_default else ""
    version = m.version + (" [yellow]↑[/]" if m.update else "")
    return (mark, m.name + star, m.type, m.task, m.params, gigabytes(m.size), f"{m.npu}%", context,
            version, f"[dim]{m.id}[/]")


@cli.command()
@pass_app
def status(app: App):
    """Show NPU usage and loaded models."""
    npu = app.client.npu()
    hardware = _hardware(app.client)
    err.print(f"[dim]{app.client.settings.where}[/]")
    out.print(f"NPU: {npu.get('npu_used')}/{npu.get('npu_total')} used, {npu.get('npu_available')} free")
    for line in _load_lines(hardware) + _tailscale_lines(app.client):
        out.print(line)
    for m in npu.get("models", []):
        out.print(f"  [green]●[/] {m['model_id']}  {m['npu_usage']}%  [dim]{m['status']}[/]")
    for d in app.client.downloading():
        out.print(f"  [yellow]↓[/] {d['id']}  {float(d.get('progress') or 0):.0f}%  [dim]downloading[/]")


@cli.command()
@click.option("-w", "--weeks-ago", type=click.IntRange(min=0), default=0, show_default=True,
              help="An earlier week: 1 is last week.")
@click.option("--json", "as_json", is_flag=True)
@pass_app
def usage(app: App, weeks_ago, as_json):
    """Tokens and requests per day and model for a week (Monday to Sunday).

    The device counts everything it serves, not only tai's requests."""
    start = usage_mod.monday(usage_mod.today(), weeks_ago)
    week = app.client.week_usage(start.isoformat())
    if as_json:
        out.print_json(json.dumps(week))
        return
    found = usage_mod.rows(week)
    if not found:
        out.print(f"No usage in the week of {start.isoformat()}.")
        return
    out.print(usage_mod.table(found, out.width))
    out.print(f"[dim]Week of {start.isoformat()}, in tokens[/]")


def _tailscale_lines(client: TiinyClient) -> list[str]:
    """'Tailscale: Running, online, 100.101.102.103', or nothing when the device doesn't report it."""
    try:
        d = client.tailscale()
    except (TiinyError, httpx.HTTPError):
        return []
    return [line] if (line := tailscale_line(d)) else []


def tailscale_line(d: dict) -> str | None:
    """The status line for ``/api/v1/sys/tailscale``; None for an error or no ``backend_state``."""
    if _reports_failure(d) or not d.get("backend_state"):
        return None
    online = {True: "online", False: "offline"}.get((d.get("self") or {}).get("online"), "")
    ips = d.get("ipv4") or []
    parts = [str(d["backend_state"]), online, ", ".join(ips) if isinstance(ips, list) else str(ips)]
    return "Tailscale: " + ", ".join(p for p in parts if p)


def _reports_failure(d: dict) -> bool:
    """A device answer that says it failed (the TiinyOS app's test)."""
    return bool(d.get("detail") or d.get("error")) or d.get("success") is False or d.get("status", "ok") != "ok"


def _hardware(client: TiinyClient) -> dict:
    """The device's hardware readings; {} from a device without the route."""
    try:
        return client.npu_hardware()
    except TiinyError:
        return {}


def _load_lines(hardware: dict) -> list[str]:
    """'Load: NPU 100%, SoC 83%, RAM 55%, 54°C, 31 W' (the TiinyOS Dashboard's gauges, then the NPU
    chip's temperature and power), leaving out what the device doesn't report; [] for nothing."""
    chip = (hardware.get("devices") or [{}])[0]
    readings = [("NPU ", chip.get("util_percent"), "%"), ("SoC ", hardware.get("cpu", {}).get("total_percent"), "%"),
                ("RAM ", hardware.get("memory", {}).get("usage_percent"), "%"),
                ("", chip.get("temp_c"), "°C"), ("", chip.get("power_w"), " W")]
    shown = [f"{label}{value:.0f}{unit}" for label, value, unit in readings if value is not None]
    return [f"Load: {', '.join(shown)}"] if shown else []


@cli.command()
@click.option("-i", "--interval", type=click.FloatRange(min=0.2), default=1.0, show_default=True,
              help="Seconds between polls.")
@click.option("--ascii", "ascii_only", is_flag=True, help="Draw with plain ASCII (automatic without a UTF-8 locale).")
@pass_app
def top(app: App, interval, ascii_only):
    """Live full-screen view: NPU/CPU graphs, memory, per-core load, loaded models.

    Keys: q quit, p pause, + / - poll faster / slower."""
    from tai.top import run
    run(app.client, interval, ascii_only)


@cli.command()
@click.argument("model")
@pass_app
def load(app: App, model):
    """Load MODEL (unloading others if the NPU is full)."""
    m = resolve(app.catalog(), model)
    if m.loaded:
        out.print(f"{m.name} is already loaded.")
    app.ensure_loaded(m)


@cli.command()
@click.argument("model")
@click.option("--json", "as_json", is_flag=True)
@click.option("--no-load", is_flag=True, help="Don't load MODEL to ask it; show what the catalog knows.")
@pass_app
def info(app: App, model, as_json, no_load):
    """Show what MODEL is and the options it reports about itself.

    Chat, TTS, 3D and video models report their options, but only while loaded (you're asked
    before one is loaded). Image, ASR and embedding models report nothing."""
    m = resolve(app.catalog(), model)
    data = {"catalog": catalog_row(m)}
    options, note = _reported_options(app, m, no_load)
    if options is not None:
        data["reported"] = options
    if as_json:
        out.print_json(json.dumps(data))
    else:
        for section, values in data.items():
            out.print(f"[bold]{section}[/]")
            out.print("\n".join(render(values, 1)), markup=False, highlight=False)
    if note:
        err.print(f"[dim]{note}[/]")


def _reported_options(app: App, m: Model, no_load: bool) -> tuple[dict | None, str | None]:
    if not reports_options(m):
        return None, f"{m.type} models don't report their options; the catalog row is all there is."
    if not m.loaded:
        declined = no_load or not (app.yes or click.confirm(
            f"{m.name} isn't loaded. Load it to ask for its options?", default=True, err=True))
        if declined:
            return None, f"{m.name} reports its options only while loaded (tai load {m.name})."
        app.ensure_loaded(m)
    return reported(app.client, m), None


@cli.command()
@click.argument("model", required=False)
@click.option("--all", "all_", is_flag=True, help="Unload every loaded model.")
@pass_app
def unload(app: App, model, all_):
    """Unload MODEL (or --all) from the NPU."""
    models = app.catalog()
    if all_:
        targets = [m for m in models if m.loaded]
    elif model:
        targets = [resolve(models, model)]
    else:
        raise click.UsageError("Give a MODEL or --all.")
    for m in targets:
        app.client.stop(m.id)
        out.print(f"Unloaded {m.name}")


@cli.command()
@click.argument("model", required=False)
@pass_app
def download(app: App, model):
    """Download MODEL from the Tiiny store to the device (no MODEL: list what you can download).

    The device needs Wi-Fi with internet. Ctrl+C stops watching; check `tai models` afterwards."""
    store = app.client.store_models()
    have = {m.id for m in app.catalog()}
    if not model:
        _store_table([d for d in store if d["fullname"] not in have])
        return
    entry = match_store(store, model)
    name = entry.get("name") or entry["fullname"]
    if entry["fullname"] in have:
        hint = f" An update is available: tai update {name}" if entry.get("need_update") else ""
        out.print(f"{name} is already on the device.{hint}")
        return
    _watch_download(app, name, entry["fullname"])
    out.print(f"[green]Downloaded {name}[/] ({entry['fullname']})")


def _watch_download(app: App, name: str, model_id: str, verb: str = "Downloading") -> None:
    """Follow the device's download of ``model_id`` with a progress bar until it is done."""
    with Progress(TextColumn(f"[bold]{verb} {name}"), BarColumn(), TextColumn("{task.percentage:>3.0f}%"),
                  TextColumn("[dim]{task.fields[msg]}"), TimeElapsedColumn(), console=err, transient=True) as prog:
        tid = prog.add_task("download", total=100, msg="")
        for ev in app.client.download(model_id):
            prog.update(tid, completed=float(ev.get("progress") or 0), msg=_download_note(ev))


@cli.command()
@click.argument("model", required=False)
@pass_app
def update(app: App, model):
    """Update MODEL to the store's version (no MODEL: list the models that have an update).

    The device deletes its copy and downloads the new one, so the model is gone until the
    download finishes. Ctrl+C stops watching, not the download; `tai status` shows it."""
    models = app.catalog()
    if not model:
        _updates_table(app, [m for m in in_list_order(models) if m.update])
        return
    m = resolve(models, model)
    info = app.client.update_info(m.id)
    if not info.get("need_update"):
        out.print(f"{m.name} is up to date ({info.get('local_version') or m.version}).")
        return
    _must_be_unloaded(m)
    needed = gigabytes(info.get("required_bytes"))
    if info.get("disk_ok") is False:
        raise TiinyError(f"Not enough disk space on the device: {m.name} needs {needed}, "
                         f"{gigabytes(info.get('available_bytes'))} free.")
    err.print(f"{m.name}: {info.get('local_version')} → {info.get('cloud_version')}"
              f" ({needed} needed). The device deletes its copy first.")
    if not _confirmed(app, "Update?", default=True):
        return
    app.client.start_update(m.id)
    _watch_download(app, m.name, m.id, verb="Updating")
    out.print(f"[green]Updated {m.name}[/] to {info.get('cloud_version')}")


def _confirmed(app: App, question: str, default: bool) -> bool:
    return app.yes or click.confirm(question, default=default, err=True)


def _must_be_unloaded(m: Model) -> None:
    """Deleting or replacing a model's files under a running container isn't something to try."""
    if m.loaded:
        raise TiinyError(f"{m.name} is loaded. Unload it first: tai unload {m.name}")


def _updates_table(app: App, models: list[Model]) -> None:
    if not models:
        out.print("Every model is up to date.")
        return
    t = Table(box=None, header_style="bold")
    for col in ("Name", "Installed", "Available", "Model ID"):
        t.add_column(col, no_wrap=True)
    for m in models:
        t.add_row(m.name, m.version, str(app.client.update_info(m.id).get("cloud_version") or "?"), f"[dim]{m.id}[/]")
    out.print(t)
    out.print("[dim]Update one with: tai update MODEL[/]")


@cli.command()
@click.argument("model")
@pass_app
def rm(app: App, model):
    """Delete MODEL from the device's disk (it can be downloaded again with `tai download`)."""
    m = resolve(app.catalog(), model)
    _must_be_unloaded(m)
    size = f", {gigabytes(m.size)}" if m.size else ""
    if not _confirmed(app, f"Delete {m.name} ({m.id}{size}) from the device?", default=False):
        return
    app.client.delete(m.id)
    out.print(f"Deleted {m.name} ({m.id})")


@cli.command("import")
@click.argument("model", required=False)
@click.option("--name", help="Its name on the device (default: the repository's name).")
@click.option("--description", default="", help="A description shown with the model.")
@click.option("--reasoning/--no-reasoning", default=False, show_default=True,
              help="Whether it is a reasoning (thinking) model.")
@click.option("--hf-token", envvar="HF_TOKEN", help="A Hugging Face token for gated or private models "
              "(default: $HF_TOKEN). It is sent to the device, which does the download.")
@click.option("--check", is_flag=True, help="Only ask the device whether it can import MODEL.")
@bundle("opts", ImportOptions, "name", "description", "reasoning", "hf_token")
@pass_app
def import_cmd(app: App, model, check, opts: ImportOptions):
    """Import MODEL from Hugging Face to the device (org/name or its URL; no MODEL: list the converters).

    The device downloads and converts it, which can take a long time. It needs .safetensors files
    and a license that allows download (a token for gated models). Ctrl+C stops watching; the
    import goes on, and `tai imports` shows it."""
    if not model:
        _toolkits_table(app.client.import_toolkits())
        return
    try:
        hf = HfModel.parse(model)
    except ValueError as e:
        raise click.BadParameter(str(e), param_hint="MODEL") from None
    choice = ImportChoice(hf, opts)
    if any(m.name == choice.name for m in app.catalog()):
        raise TiinyError(f"{choice.name} is already on the device: pick another --name.")
    inspection = Inspection.of(app.client.import_inspect(hf.url))
    _print_inspection(choice, inspection)
    _must_be_importable(inspection)
    if check or not _confirmed(app, f"Import {choice.name}?", default=True):
        return
    _watch_import(app, choice, inspection)
    out.print(f"[green]Imported {choice.name}[/] from {hf.url}")


def _print_inspection(choice: ImportChoice, inspection: Inspection) -> None:
    m = inspection.model
    facts = [inspection.task, m.get("params"), gigabytes(inspection.size), inspection.support.get("toolkit_id")]
    err.print(f"{choice.model.url}: {', '.join(str(f) for f in facts if f) or 'no details'}")


def _must_be_importable(inspection: Inspection) -> None:
    base = inspection.needs_base_model
    if base is not None:
        which = base.get("display_name") or base.get("model_id") or "a base model"
        raise TiinyError(f"Importing this needs {which} on the device first: tai download {base.get('model_id', '')}".rstrip())
    if not inspection.supported:
        raise TiinyError(f"The device can't import this model: {inspection.why_not()}")


def _watch_import(app: App, choice: ImportChoice, inspection: Inspection) -> None:
    _show_import_progress(choice.name, app.client.import_model(inspection.request(choice)))


def _show_import_progress(name: str, events: Iterator[dict]) -> None:
    with Progress(TextColumn(f"[bold]Importing {name}"), BarColumn(), TextColumn("{task.percentage:>3.0f}%"),
                  TextColumn("[dim]{task.fields[msg]}"), TimeElapsedColumn(), console=err, transient=True) as prog:
        tid = prog.add_task("import", total=100, msg="")
        for ev in events:
            prog.update(tid, completed=float(ev.get("progress") or 0), msg=event_note(ev))


@cli.group(invoke_without_command=True)
@click.pass_context
def imports(ctx):
    """List the imports the device hasn't finished (running, paused or failed).

    `tai imports pause|resume|cancel|follow JOB` acts on one (JOB: its name or import id)."""
    if ctx.invoked_subcommand:
        return
    jobs = ctx.obj.client.import_jobs()
    if not jobs:
        out.print("[dim]No imports in progress.[/]")
        return
    t = Table(box=None, header_style="bold")
    for col in ("Name", "Status", "Stage", "Progress", "Import ID"):
        t.add_column(col)
    for j in jobs:
        t.add_row(j.name, j.status, j.stage, "" if j.progress is None else f"{j.progress:.0f}%", j.id)
    out.print(t)


def _job(app: App, text: str) -> ImportJob:
    try:
        return find_job(app.client.import_jobs(), text)
    except ValueError as e:
        raise click.BadParameter(str(e), param_hint="JOB") from None


def _import_control(action: str):
    @imports.command(action, help=f"{action.capitalize()} the import JOB (its name or import id).")
    @click.argument("job")
    @pass_app
    def command(app: App, job):
        j = _job(app, job)
        app.client.import_control(j.id, action)
        out.print(f"{action.capitalize()} requested for {j.name} ({j.id})")
    return command


for _action in IMPORT_CONTROLS:
    _import_control(_action)


@imports.command("follow")
@click.argument("job")
@pass_app
def imports_follow(app: App, job):
    """Watch the import JOB again (after Ctrl+C or a dropped connection)."""
    j = _job(app, job)
    _show_import_progress(j.name, app.client.import_events(j.id))
    out.print(f"[green]Imported {j.name}[/]")


def _toolkits_table(toolkits: list[dict]) -> None:
    usable = [t for t in toolkits if (t.get("compatibility") or {}).get("compatible") is not False]
    for t in usable:
        out.print(f"{t.get('display_name') or t.get('id')}  [dim]{t.get('id', '')}[/]")
    out.print(f"[dim]{len(usable)} converters. Import a model with: tai import org/name[/]")


def _download_note(ev: dict) -> str:
    """e.g. 'downloading 37/235 MB 12 MB/s'."""
    parts = [ev.get("stage") or ev.get("status") or "", _megabytes(ev)]
    if ev.get("speed_bytes_per_sec"):
        parts.append(ev.get("speed_human") or "")
    return " ".join(x for x in parts if x)


def _megabytes(ev: dict) -> str:
    total = ev.get("total_bytes") or 0
    return f"{(ev.get('downloaded_bytes') or 0) / 1e6:.0f}/{total / 1e6:.0f} MB" if total else ""


def _store_table(entries: list[dict]) -> None:
    t = Table(box=None, header_style="bold")
    t.add_column("Name", overflow="fold")
    t.add_column("Type", no_wrap=True)
    t.add_column("Model ID", no_wrap=True)
    for d in sorted(entries, key=lambda d: (d.get("type", ""), d.get("name", ""))):
        t.add_row(d.get("name", ""), d.get("type", ""), f"[dim]{d['fullname']}[/]")
    out.print(t)
    out.print(f"[dim]{len(entries)} models in the store aren't on the device. tai download NAME[/]")


@cli.group("config", invoke_without_command=True)
@click.pass_context
def config_cmd(ctx):
    """Show or change tai preferences (default models, thinking)."""
    if ctx.invoked_subcommand is None:
        app: App = ctx.obj
        for k, v in sorted(app.store.settings().items()):
            out.print(f"{k} = {v}")
        out.print(f"[dim]keys: {', '.join(sorted(SETTING_KEYS))}[/]")


@config_cmd.command("set")
@click.argument("key", type=click.Choice(sorted(SETTING_KEYS)))
@click.argument("value")
@pass_app
def config_set(app: App, key, value):
    """Set KEY to VALUE. Model defaults accept any unique model name."""
    if key == "default.agent":
        value = app.agent_model(value).id
    elif key.startswith("default."):
        value = resolve(app.catalog(), value, task=key.split(".", 1)[1]).id
    elif key in SETTING_CHECKS and not SETTING_CHECKS[key][0](value):
        raise click.BadParameter(f"{key} must be {SETTING_CHECKS[key][1]}")
    app.store.set_setting(key, value)
    out.print(f"{key} = {value}")


def _off_or_number(low: int, high: int | None = None) -> Callable[[str], bool]:
    """A check for "off" or a whole number from ``low`` (to ``high``)."""
    return lambda v: v == "off" or (v.isdigit() and low <= int(v) and (high is None or int(v) <= high))


def _on_off(value: str) -> bool:
    return value in ("on", "off")


SETTING_CHECKS = {  # key: (check, what a valid value is)
    "think": (_on_off, "on or off"),
    "agent.think": (_on_off, "on or off"),
    "agent.recheck": (_on_off, "on or off"),
    "agent.permissions": (lambda v: v in ("project", "ask"), "project or ask"),
    "agent.awd": (lambda v: v in ("on", "off") or v.startswith(("http://", "https://")), "on, off or a URL"),
    "agent.search": (lambda v: v in ("duckduckgo", "brave") or v.startswith(("http://", "https://")),
                     "duckduckgo, brave or the URL of a SearXNG instance"),
    "show_thinking": (_on_off, "on or off"),
    "agent.compact": (_off_or_number(50, 95), "off or a percentage from 50 to 95"),
    "agent.max_steps": (_off_or_number(10), "off or a number of at least 10"),
}


@config_cmd.command("unset")
@click.argument("key", type=click.Choice(sorted(SETTING_KEYS)))
@pass_app
def config_unset(app: App, key):
    app.store.set_setting(key, None)


# ---------------------------------------------------------------- chat
@dataclass(frozen=True)
class ChatRequest:
    model: Model
    messages: list[dict]
    extra: dict  # extra request fields, e.g. chat_template_kwargs

    def with_extra(self, extra: dict) -> ChatRequest:
        """The same request with ``-x`` fields merged over its own."""
        return replace(self, extra=merge(self.extra, extra))


def _chat_request(app: App, model: Model, messages: list[dict], think: bool | None) -> ChatRequest:
    return ChatRequest(model, messages, _think_extra(app, model, think))


def _effort_extra(model: Model, effort: str | None) -> dict:
    """``reasoning_effort`` (and thinking on, as the TiinyOS app sends it) for a model whose catalog lists
    levels. The device ignored the field on the models tested in 2026-11, so other models refuse it."""
    if effort is None:
        return {}
    if not model.efforts:
        raise click.BadParameter(f"{model.name} lists no reasoning effort levels.", param_hint="--effort")
    if effort not in model.efforts:
        raise click.BadParameter(f"{model.name} takes {', '.join(model.efforts)}.", param_hint="--effort")
    return {"reasoning_effort": effort, "thinking_enabled": True}


def _think_for(opts: ChatOptions) -> bool | None:
    """--think/--no-think; --effort alone turns thinking on."""
    return True if opts.effort and opts.think is None else opts.think


def _think_extra(app: App, model: Model, think: bool | None, settings: tuple[str, ...] = ("think",)) -> dict:
    """The request field that turns thinking on or off: ``think`` if given (a flag), else the
    first of ``settings`` that is set; nothing (the model's default) if none is."""
    if think is None:
        stored = next((s for s in map(app.store.get_setting, settings) if s is not None), None)
        think = None if stored is None else stored == "on"
    if think is None or not model.thinking.get("toggleable"):
        return {}
    return {"chat_template_kwargs": {"enable_thinking": think}}


class _ThinkingView:
    """Reasoning on stderr until the answer starts: printed dim, or (hidden) a spinner."""

    def __init__(self, show: bool) -> None:
        self.show, self.active, self.spinner = show, False, None

    def reasoning(self, text: str) -> None:
        if self.show:
            err.print(text, style="dim italic", end="", soft_wrap=True, highlight=False)
        elif self.spinner is None:
            self.spinner = err.status("[dim]thinking…[/]")
            self.spinner.start()
        self.active = True

    def end(self) -> None:
        if self.spinner is not None:
            self.spinner.stop()
            self.spinner = None
        elif self.active:
            err.print()
        self.active = False


def _stream_reply(app: App, req: ChatRequest, show_thinking: bool) -> str:
    text, view = [], _ThinkingView(show_thinking)
    try:
        for chunk in app.client.chat_stream(req.model.id, req.messages, **req.extra):
            delta = (chunk.get("choices") or [{}])[0].get("delta") or {}
            if delta.get("reasoning_content"):
                view.reasoning(delta["reasoning_content"])
            if delta.get("content"):
                view.end()
                text.append(delta["content"])
                sys.stdout.write(delta["content"])
                sys.stdout.flush()
    finally:
        view.end()
    sys.stdout.write("\n")
    return "".join(text)


def _system(opts: ChatOptions) -> list[dict]:
    return [{"role": "system", "content": opts.system}] if opts.system else []


@cli.command()
@click.argument("prompt", nargs=-1)
@click.option("-f", "--file", "files", multiple=True, type=click.Path(exists=True, path_type=Path),
              help="Attach an image (vision models) or a text file (inlined). Repeatable.")
@chat_options
@click.option("--show-thinking", is_flag=True, help="Print reasoning to stderr.")
@click.option("--json", "as_json", is_flag=True, help="Print the raw API response.")
@bundle("question", Question, "prompt", "files")
@bundle("output", AskOutput, "show_thinking", "as_json")
@pass_app
def ask(app: App, question: Question, opts: ChatOptions, output: AskOutput):
    """One-shot question. Reads stdin too: `git diff | tai ask "review this"`."""
    m = app.model_for("chat", opts.model)
    images, text = _split_files(m, question.files, _read_prompt(question.prompt))
    app.ensure_loaded(m)
    messages = _system(opts) + [user_message(text, images)]
    effort = _effort_extra(m, opts.effort)
    req = _chat_request(app, m, messages, _think_for(opts)).with_extra(merge(effort, opts.extra))
    if output.as_json:
        out.print_json(json.dumps(app.client.chat(m.id, req.messages, **req.extra)))
    else:
        _stream_reply(app, req, output.show_thinking)


def _read_prompt(words: tuple[str, ...]) -> str:
    """Prompt words, followed by piped stdin when there is any."""
    text = " ".join(words)
    piped = "" if sys.stdin.isatty() else sys.stdin.read()
    if piped.strip():
        text = f"{text}\n\n{piped}" if text else piped
    if not text.strip():
        raise click.UsageError("Nothing to ask.")
    return text


def _split_files(m: Model, files, text: str) -> tuple[list[Path], str]:
    images = []
    for f in files:
        if (mimetypes.guess_type(f.name)[0] or "").startswith("image/"):
            if not m.vision:
                raise click.UsageError(f"{m.name} can't see images; use a vision model (-m).")
            images.append(f)
        else:
            text += f"\n\n--- {f.name} ---\n{f.read_text(errors='replace')}"
    return images, text


@cli.command()
@chat_options
@click.option("-r", "--resume", help="Resume a session by id or name.")
@click.option("-c", "--continue", "cont", is_flag=True, help="Resume the most recent session.")
@click.option("-n", "--name", help="Name for a new session.")
@click.option("--no-save", is_flag=True, help="Don't save this session to the history.")
@bundle("session", SessionRef, "resume", "cont", "name", "no_save")
@pass_app
def chat(app: App, opts: ChatOptions, session: SessionRef):
    """Interactive multi-turn chat. Sessions are saved; resume with -c or -r."""
    try:
        import readline  # noqa: F401  (line editing + history for input())
    except ImportError:
        pass
    app.unsaved(session)
    state = _resume_session(app, session.resume, opts) if session.resuming else _new_session(app, opts, session.name)
    _effort_extra(state.model, opts.effort)  # refuse a level the model doesn't list before the chat starts
    state.think = _think_for(opts)
    state.show_thinking = app.store.get_setting("show_thinking") != "off"
    app.ensure_loaded(state.model)
    err.print(f"[bold]{state.model.name}[/] [dim]session {state.sid} — /help for commands, Ctrl-D to exit[/]")

    def reply(m: Model, convo: list[dict], think: bool | None) -> str:
        effort = _effort_extra(m, opts.effort) if m.efforts else {}  # a model picked later may list none
        req = _chat_request(app, m, convo, think).with_extra(merge(effort, opts.extra))
        return _stream_reply(app, req, show_thinking=state.show_thinking)

    ChatSession(app, state, err, reply).run()


def _new_session(app: App, opts: ChatOptions, name: str | None) -> SessionState:
    m = app.model_for("chat", opts.model)
    return SessionState(app.store.create_session(m.id, name=name, system=opts.system), m, opts.system)


def _resume_session(app: App, ref: str | None, opts: ChatOptions) -> SessionState:
    """Resume session ``ref`` (id or name), or the most recent one when ref is None.
    -m and -s, when given, override what the session had."""
    store = app.store
    row = store.find_session(ref) if ref else store.last_session()
    if not row:
        raise click.UsageError("No such session.")
    if row["kind"] != "chat":
        raise click.UsageError(f"Session {row['id']} is an {row['kind']} session; use `tai {row['kind']} -r`.")
    messages = [{"role": r["role"], "content": r["content"]} for r in store.messages(row["id"])]
    label = f" {row['name']}" if row["name"] else ""
    err.print(f"[dim]Resumed session {row['id']}{label} ({len(messages)} messages)[/]")
    return SessionState(row["id"], app.model_for("chat", opts.model or row["model"]),
                        opts.system or row["system"], messages=messages)


@cli.command()
@click.argument("task", nargs=-1)
@click.option("-m", "--model", help="Tool-capable chat model (default: default.agent, else a loaded one).")
@click.option("-r", "--resume", help="Resume an agent session by id.")
@click.option("-c", "--continue", "cont", is_flag=True, help="Continue the latest agent session in this folder.")
@click.option("--no-mcp", is_flag=True, help="Don't connect to MCP servers.")
@click.option("--no-save", is_flag=True, help="Don't save this session (or its prompts) to the history.")
@click.option("--think/--no-think", default=None,
              help="Toggle reasoning (default: the agent.think setting, else think, else the model's own).")
@click.option("--phase", is_flag=True, help="Phased work on TASK: explore, plan, then the phases the plan defines.")
@click.option("--split", is_flag=True, help="Build the wishes in TASK one at a time; you approve the list first.")
@click.option("--awd/--no-awd", default=None,
              help="Report to an Agent Work Display page (default: the agent.awd setting).")
@bundle("req", AgentRequest, "task", "model", "resume", "cont", "no_mcp", "no_save", "think", "phase", "split", "awd")
@pass_app
def agent(app: App, req: AgentRequest):
    """Coding agent in a full-screen UI: reads, edits and runs commands in this folder.

    Asks before every edit (shows the diff), shell command and non-read-only MCP tool.
    Uses MCP servers from .mcp.json / ~/.config/tai/mcp.json and skills from .claude/skills,
    ~/.claude/skills and ~/.config/tai/skills. TASK, if given, is sent first; with --phase it is
    the goal of phased work (each phase in a fresh context, see /phase help), with --split its wishes
    are built one at a time (see /split help)."""
    from tai.agent.command import run_agent  # textual loads only for this command

    req.check()
    run_agent(app, req)


@cli.command()
@click.option("--port", type=int, help="Port on 127.0.0.1 (or TAI_SERVE_PORT; default 8765).")
@click.option("--new-key", is_flag=True, help="Print a fresh random API key and exit.")
@pass_app
def serve(app: App, port, new_key):
    """Let other machines use the device through this one.

    Listens on 127.0.0.1; nginx gives it its external URL (e.g. https://host/tai).
    Checks `Authorization: Bearer <key>` and forwards the device routes tai uses. A key
    is TAI_API_KEY (never expires) or one made with `tai keys add NAME`. Clients set
    TAI_URL to the external URL and TAI_API_KEY to their key. This machine needs the
    usual device settings; TAI_URL is ignored here."""
    import secrets

    from tai import serve as server
    from tai.apikeys import KeyRing

    if new_key:
        click.echo(secrets.token_urlsafe(32))
        return
    port = port or Env().first("TAI_SERVE_PORT") or 8765
    if not str(port).isdigit():
        raise click.BadParameter(f"must be a number, not {port!r}", param_hint="TAI_SERVE_PORT")
    keys, master = KeyRing(app.store.conn), Env().first("TAI_API_KEY")
    if not master and not keys.all():
        raise ConfigError("No API keys: make one with `tai keys add NAME` (or set TAI_API_KEY).")
    cfg = server.ServeConfig(app.device_settings(), master, keys)
    server.run(cfg, int(port), log=lambda line: err.print(line, highlight=False, markup=False))


cli.add_command(keys_group)


@cli.command("mcp")
def mcp_cmd():
    """Connect to the MCP servers `tai agent` would use and list their tools."""
    from tai.agent import mcp_client

    root = Path.cwd().resolve()
    servers, problems = mcp_client.load_config(root)
    for p in problems:
        err.print(f"[yellow]config problem:[/] {p}")
    if not servers:
        out.print("No MCP servers configured. Add them to .mcp.json (project) or ~/.config/tai/mcp.json.")
        return
    hub = mcp_client.McpHub(servers, root, data_dir() / "logs")
    with err.status("Connecting…"):
        hub.start()
    try:
        for state in hub.states.values():
            _print_server(state)
    finally:
        hub.close()


def _print_server(s) -> None:
    where = s.config.url or " ".join([s.config.command or "", *s.config.args])
    if s.error:
        out.print(f"[red]✗[/] [bold]{s.config.name}[/] [dim]{where}[/]\n    {s.error}")
        return
    out.print(f"[green]●[/] [bold]{s.config.name}[/] [dim]{where}[/]")
    for t in s.tools:
        ro = " [dim](read-only)[/]" if t.read_only else ""
        first = t.description.splitlines()[0][:70] if t.description else ""
        out.print(f"    {t.name}{ro}  [dim]{first}[/]")


@cli.command("skills")
def skills_cmd():
    """List the skills `tai agent` can use."""
    from tai.agent import skills

    found = skills.discover(Path.cwd().resolve())
    if not found:
        dirs = ", ".join(str(d) for d in skills.skill_dirs(Path.cwd()))
        out.print(f"No skills found. Looked in: {dirs}")
        return
    for s in found:
        out.print(f"[bold]{s.name}[/]  [dim]{s.folder}[/]\n    {s.description[:160]}")


@cli.group(invoke_without_command=True)
@click.pass_context
def history(ctx):
    """List saved chat and agent sessions. `tai history clear` deletes them all.

    This is tai's own history. The Tiiny also records every chat in its vault
    (per day, not readable through the API)."""
    if ctx.invoked_subcommand:
        return
    app: App = ctx.obj
    t = Table(box=None, header_style="bold")
    for col in ("ID", "Kind", "Name", "Model", "Msgs", "Updated", "First message"):
        t.add_column(col)
    for s in app.store.sessions():
        first = (s["first"] or "").replace("\n", " ")
        t.add_row(str(s["id"]), s["kind"], s["name"] or "", s["model"].split("/")[-1], str(s["n"]),
                  time.strftime("%Y-%m-%d %H:%M", time.localtime(s["updated_at"])),
                  first[:50] + ("…" if len(first) > 50 else ""))
    out.print(t)


@history.command("show")
@click.argument("session")
@pass_app
def history_show(app: App, session):
    row = app.store.find_session(session)
    if not row:
        raise click.UsageError("No such session.")
    for msg in app.store.messages(row["id"]):
        style = "bold cyan" if msg["role"] == "user" else ""
        out.print(f"[{style or 'bold'}]{msg['role']}:[/] ", end="")
        out.print(msg["content"], style=style or None, highlight=False, markup=False)


@history.command("rm")
@click.argument("session")
@pass_app
def history_rm(app: App, session):
    row = app.store.find_session(session)
    if not row:
        raise click.UsageError("No such session.")
    app.store.delete_session(row["id"])
    out.print(f"Deleted session {row['id']}")


@history.command("clear")
@click.option("--yes", "confirmed", is_flag=True, help="Don't ask first.")
@pass_app
def history_clear(app: App, confirmed):
    """Delete ALL saved sessions (chat and agent) and the agent's prompt history."""
    if not confirmed and not click.confirm("Delete all saved sessions and prompt history?", err=True):
        raise click.Abort()
    n = app.store.clear_history()
    out.print(f"Deleted {n} session{'s' * (n != 1)} and the prompt history")


# ---------------------------------------------------------------- media
def _play(path: Path) -> None:
    player = {"Darwin": ["afplay"], "Linux": ["aplay", "-q"]}.get(platform.system())
    if player:
        subprocess.run([*player, str(path)], check=False)


def _open(path: Path) -> None:
    opener = {"Darwin": "open", "Linux": "xdg-open"}.get(platform.system())
    if opener:
        subprocess.run([opener, str(path)], check=False)


MAX_IMAGES = 10  # the device's limit for ``images``


@cli.command()
@generator("image.png", "image")
@click.option("--size", default="1024x1024", show_default=True, help="WIDTHxHEIGHT")
@click.option("--steps", type=click.IntRange(1), help="Denoising steps (default: the model's own).")
@click.option("--guidance", type=float, help="Guidance scale (default: the model's own).")
@click.option("--negative", help="What the image should not contain.")
@click.option("-i", "--image", "images", multiple=True, type=click.Path(exists=True, dir_okay=False, path_type=Path),
              help=f"A picture to start from (edit it as PROMPT says). Repeat for up to {MAX_IMAGES}.")
@extra_option("in the image request")
@bundle("opts", ImageOptions, "size", "seed", "steps", "guidance", "negative", "extra", "images")
@pass_app
def image(app: App, req: Prompt, saved: SavedFile, opts: ImageOptions):
    """Generate an image from PROMPT, or edit pictures given with -i."""
    if len(opts.images) > MAX_IMAGES:
        raise click.BadParameter(f"at most {MAX_IMAGES} pictures", param_hint="--image")
    m = app.model_for("image", req.model)
    if opts.images and not m.edits:
        err.print(f"[yellow]{m.name} doesn't say it takes pictures in; it may ignore them.[/] "
                  "Pick an editing model with -m.")
    app.ensure_loaded(m)
    seed = _seed(opts.seed)
    if opts.images:
        with err.status(f"Generating with {m.name}…"):
            data = app.client.image(m.id, req.text, **opts.request(seed))
    else:
        data = _generate_with_steps(app, m, req.text, opts.request(seed))
    _save(saved, data, f"seed {seed}")


def _generate_with_steps(app: App, m: Model, prompt: str, fields: dict) -> bytes:
    """Text-to-image with a step bar (the device's stream route; a spinner-like bar without it)."""
    with Progress(TextColumn(f"[bold]Generating with {m.name}"), BarColumn(), MofNCompleteColumn(),
                  TimeElapsedColumn(), console=err, transient=True) as prog:
        tid = prog.add_task("image", total=None)
        return app.client.image_stream(m.id, prompt, fields, lambda step, total: prog.update(
            tid, completed=step, total=total))


def _seed(given: int | None) -> int:
    """The device doesn't report the seed it used, so pick one to keep results reproducible."""
    return random.randrange(2**31) if given is None else given


def _save(saved: SavedFile, data: bytes, note: str) -> None:
    saved.output.write_bytes(data)
    click.echo(f"Saved {saved.output} ({note})")
    if saved.open_:
        _open(saved.output)


@cli.command()
@click.argument("text", nargs=-1)
@click.option("-m", "--model")
@click.option("-o", "--output", type=click.Path(path_type=Path), default=Path("speech.wav"), show_default=True)
@click.option("-i", "--instruct", help='Voice design, e.g. "female, british accent, low pitch".')
@click.option("--clone", type=click.Path(exists=True, dir_okay=False, path_type=Path),
              help="Speak in the voice of this recording (a few seconds of clean speech, WAV).")
@click.option("--clone-text", help="The words spoken in the --clone recording (Qwen3-VoiceClone needs them).")
@click.option("--play", is_flag=True, help="Play the audio when done.")
@extra_option("in the TTS config (e.g. language=sv)")
@bundle("voice", TtsConfig, "instruct", "extra", "clone", "clone_text")
@pass_app
def tts(app: App, text, model, output, voice: TtsConfig, play):
    """Speak TEXT (or stdin) into a WAV file.

    With --clone, the default model is one that can clone (a loaded one first)."""
    s = " ".join(text)
    if not s and not sys.stdin.isatty():
        s = sys.stdin.read().strip()
    if not s:
        raise click.UsageError("Nothing to say.")
    m = app.clone_model(model) if voice.clone else app.model_for("tts", model)
    app.ensure_loaded(m)
    config = voice.config(default_instruct=app.store.get_setting("tts.instruct"))
    with err.status(f"Synthesizing with {m.name}…"):
        audio, meta = app.client.tts(m.id, s, config)
    output.write_bytes(audio)
    duration = meta.get("duration")
    click.echo(f"Saved {output} ({round(duration, 2) if isinstance(duration, (int, float)) else '?'}s)")
    if play:
        _play(output)


@cli.command()
@click.argument("audio", type=click.Path(exists=True, path_type=Path))
@click.option("-m", "--model")
@click.option("-l", "--language", help="Language hint, e.g. en, sv.")
@extra_option("as a form field of the transcription request")
@bundle("opts", AsrOptions, "language", "extra")
@pass_app
def asr(app: App, audio, model, opts: AsrOptions):
    """Transcribe an AUDIO file to text."""
    m = app.model_for("asr", model)
    app.ensure_loaded(m)
    with err.status(f"Transcribing with {m.name}…"):
        d = app.client.asr(m.id, audio, opts.fields())
    click.echo(d.get("text", ""))


@cli.command()
@click.argument("texts", nargs=-1)
@click.option("-m", "--model")
@extra_option("in the embeddings request")
@pass_app
def embed(app: App, texts, model, extra):
    """Embed TEXTS (or stdin lines); prints one JSON object per input."""
    items = list(texts)
    if not items and not sys.stdin.isatty():
        items = [ln for ln in sys.stdin.read().splitlines() if ln.strip()]
    if not items:
        raise click.UsageError("Nothing to embed.")
    m = app.model_for("embed", model)
    app.ensure_loaded(m)
    d = app.client.embed(m.id, items, **extra)
    for text, row in zip(items, sorted(d["data"], key=lambda r: r["index"])):
        click.echo(json.dumps({"input": text, "embedding": row["embedding"]}))


@cli.command()
@generator("video.mp4", "video")
@click.option("--size", default="832x480", show_default=True,
              help="WIDTHxHEIGHT, one of the model's sizes (MiniMax-H3-Turbo: 832x480, 480x832, 1344x768, 768x1344).")
@click.option("--seconds", type=int, default=4, show_default=True, help=f"Clip length, 1-{MAX_SECONDS}.")
@click.option("--steps", type=int, help="Sampling steps (default: the model's own; fewer is faster).")
@click.option("-i", "--image", type=click.Path(exists=True, dir_okay=False, path_type=Path),
              help="Start frame: animate this image instead of starting from nothing.")
@extra_option("in the video request")
@bundle("opts", VideoOptions, "size", "seconds", "steps", "seed", "image", "extra")
@pass_app
def video(app: App, req: Prompt, saved: SavedFile, opts: VideoOptions):
    """Generate a short video clip with sound from PROMPT. Takes minutes:
    about 7 min for 2 s at 832x480; bigger sizes and more steps take much longer."""
    _check_video(opts, {})
    m = app.model_for("video", req.model)
    app.ensure_loaded(m)
    _check_video(opts, app.client.video_info(m.id))
    seed = _seed(opts.seed)
    err.print(f"[dim]{opts.seconds}s at {opts.size}, seed {seed}. The device gives up after 1 hour.[/]")
    try:
        data = VideoJob(app.client, _stage_progress).render(m.id, req.text, opts.request(seed))
    except KeyboardInterrupt:
        err.print(f"[yellow]The device keeps rendering; `tai unload {m.name}` stops it.[/]")
        raise
    _save(saved, data, f"seed {seed}")


def _check_video(opts: VideoOptions, info: dict) -> None:
    problems = opts.problems(info)
    if problems:
        raise click.UsageError("; ".join(problems))


@cli.command()
@generator("music.wav", "music")
@click.option("-l", "--lyrics", type=click.File("r"), callback=lambda ctx, param, f: f.read() if f else "",
              help="Lyrics file ('-' reads stdin); [verse], [chorus] lines mark the sections.")
@click.option("--seconds", type=click.FloatRange(1), help="Length (default: the model's own; SongGeneration 60).")
@click.option("--instrumental", is_flag=True, help="No vocals, so no lyrics needed (not YuE2).")
@click.option("--steps", type=click.IntRange(1), help="Sampling steps (default: the model's own).")
@click.option("--style", type=click.Path(exists=True, dir_okay=False, path_type=Path),
              help="10-30 s of music whose feel the song borrows (SongGeneration, AceStep).")
@extra_option("in the music config (e.g. temperature=0.9, ace_step.bpm=120)")
@bundle("opts", MusicOptions, "lyrics", "seconds", "instrumental", "steps", "seed", "style", "extra")
@pass_app
def music(app: App, req: Prompt, saved: SavedFile, opts: MusicOptions):
    """Make music in the style PROMPT describes: a song with --lyrics (YuE2, AceStep,
    SongGeneration) or an instrument loop (Foundation-1). Songs take many minutes.
    -o song.mp3 saves an MP3 when the device keeps the song as a session."""
    m = app.model_for("music", req.model)
    problems = opts.problems(m.id)
    if problems:
        raise click.UsageError("; ".join(problems))
    app.ensure_loaded(m)
    opts = replace(opts, seed=_seed(opts.seed))
    job = MusicJob(app.client, notice=lambda s: err.print(f"[yellow]{s}[/]"))
    started = time.monotonic()
    try:
        with err.status(f"Composing with {m.name}…"):
            song = job.make(m.id, req.text, opts, saved.output.suffix.lower().lstrip("."))
    except KeyboardInterrupt:
        err.print(f"[yellow]The device keeps composing; `tai unload {m.name}` stops it.[/]")
        raise
    output = saved.output if saved.output.suffix.lower() == f".{song.format}" else saved.output.with_suffix(f".{song.format}")
    _save(replace(saved, output=output), song.audio, f"seed {opts.seed}, {time.monotonic() - started:.0f}s")


@cli.command("3d")
@click.argument("image_path", metavar="IMAGE", type=click.Path(exists=True, path_type=Path))
@click.option("-m", "--model")
@click.option("-o", "--output", type=click.Path(path_type=Path), default=None,
              help="Output .glb (default: IMAGE name with .glb).")
@click.option("--faces", type=int, default=None,
              help="Simplify the mesh to about this many faces (default output can be >100 MB).")
@click.option("--quality", type=click.Choice(["fast", "balance", "quality"]), default=None)
@click.option("--seed", type=int, default=None)
@pass_app
def three_d(app: App, image_path, model, output, faces, quality, seed):
    """Turn an IMAGE into a textured 3D model (.glb). Takes several minutes."""
    m = app.model_for("3d", model)
    app.ensure_loaded(m)
    output = output or image_path.with_suffix(".glb")
    pipeline = Mesh3D(app.client, _stage_progress)
    output.write_bytes(pipeline.generate(image_path, output.name, MeshOptions(faces, quality, seed)))
    click.echo(f"Saved {output} ({output.stat().st_size / 1e6:.1f} MB)")


@contextmanager
def _stage_progress(stage: str):
    with Progress(TextColumn(f"[bold]{stage:<9}"), BarColumn(), TextColumn("{task.percentage:>3.0f}%"),
                  TextColumn("[dim]{task.fields[msg]}"), TimeElapsedColumn(), console=err) as prog:
        tid = prog.add_task(stage, total=100, msg="")
        yield lambda pct, msg: prog.update(tid, completed=pct, msg=msg[:45])
