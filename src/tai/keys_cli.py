"""`tai keys`: the named, expiring API keys `tai serve` accepts (see apikeys.py).

On a client (TAI_URL set) the commands go through `tai serve`, which allows them only with
its own TAI_API_KEY. On the server itself they edit tai's database directly and ask for no
key: whoever is there already has the device's own key."""

from __future__ import annotations

import socket
import time

import click
from rich.console import Console
from rich.table import Table

from tai.apikeys import ApiKey, Expiry, KeyProblem, KeyRing
from tai.client import TiinyError

out = Console()
err = Console(stderr=True)


class LocalKeys:
    """The keys in this machine's tai database (on the server)."""

    def __init__(self, ring: KeyRing):
        self.ring = ring

    def all(self) -> list[ApiKey]:
        return self.ring.all()

    def add(self, name: str, expires: str) -> tuple[str, ApiKey]:
        key = self.ring.add(name, Expiry.parse(expires))
        return key, next(k for k in self.ring.all() if k.name == name)

    def remove(self, name: str) -> bool:
        return self.ring.remove(name)


class RemoteKeys:
    """The keys of the `tai serve` this client goes through."""

    def __init__(self, client):
        self.client = client

    def all(self) -> list[ApiKey]:
        return [ApiKey.from_json(k) for k in self.client.server_keys()]

    def add(self, name: str, expires: str) -> tuple[str, ApiKey]:
        try:
            made = self.client.add_server_key(name, expires)
        except TiinyError as e:
            if e.status == 400:
                raise KeyProblem(str(e).split(": ", 1)[-1]) from None
            raise
        return made["key"], ApiKey.from_json(made)

    def remove(self, name: str) -> bool:
        try:
            self.client.remove_server_key(name)
        except TiinyError as e:
            if e.status == 404:
                return False
            raise
        return True


def _keys(app) -> LocalKeys | RemoteKeys:
    if app.remote:
        return RemoteKeys(app.client)  # the server checks that this is its TAI_API_KEY
    # on the server itself no key is asked for: whoever is here already has the device's own key
    return LocalKeys(KeyRing(app.store.conn))


@click.group("keys", invoke_without_command=True)
@click.pass_context
def keys_group(ctx):
    """API keys for `tai serve`: named, and they can expire.

    Without a subcommand, lists them. Run on the server, or on a client (TAI_URL)
    whose TAI_API_KEY is the server's own. Only a hash of each key is stored."""
    if not ctx.obj.remote:  # say whose keys these are: a laptop's own keys are easy to mistake
        err.print(f"[dim]Keys of the `tai serve` on this machine ({socket.gethostname()}). "
                  "For a remote server's keys, set TAI_URL (or --url) and its TAI_API_KEY.[/]")
    if ctx.invoked_subcommand is None:
        ctx.invoke(keys_list)


def _when(t: float | None, never: str = "never") -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(t)) if t else never


@keys_group.command("list")
@click.pass_obj
def keys_list(app):
    """List the keys, with when they expire and were last used."""
    rows = _keys(app).all()
    if not rows:
        err.print("No keys. Make one with `tai keys add NAME`.")
        return
    t = Table(box=None, header_style="bold")
    for col in ("Name", "Created", "Expires", "Last used"):
        t.add_column(col)
    for k in rows:
        expires = f"[red]expired {_when(k.expires.at)}[/]" if k.expires.passed else _when(k.expires.at)
        t.add_row(k.name, _when(k.created_at), expires, _when(k.last_used_at, "-"))
    out.print(t)


@keys_group.command("add")
@click.argument("name")
@click.option("--expires", "-e", default="never", show_default=True,
              help="30d, 12h, 2w, 90m from now; a date (YYYY-MM-DD, valid through that day); or never.")
@click.pass_obj
def keys_add(app, name, expires):
    """Make a key named NAME and print it (it is shown only this once)."""
    try:
        key, made = _keys(app).add(name, expires)
    except KeyProblem as e:
        raise click.UsageError(str(e)) from None
    click.echo(key)
    until = f", valid until {_when(made.expires.at)}" if made.expires.at else ", never expires"
    err.print(f"[dim]Key {name!r}{until}. Shown only now: set it as TAI_API_KEY on the client.[/]")


@keys_group.command("rm")
@click.argument("name")
@click.pass_obj
def keys_rm(app, name):
    """Remove key NAME; a running `tai serve` refuses it from the next request."""
    if not _keys(app).remove(name):
        raise click.UsageError(f"no key named {name!r} (tai keys lists them)")
    err.print(f"Removed key {name!r}.")
