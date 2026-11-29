"""`tai keys`: the named, expiring API keys `tai serve` accepts on this machine (see apikeys.py)."""

from __future__ import annotations

import time

import click
from rich.console import Console
from rich.table import Table

from tai.apikeys import Expiry, KeyProblem, KeyRing

out = Console()
err = Console(stderr=True)


@click.group("keys", invoke_without_command=True)
@click.pass_context
def keys_group(ctx):
    """API keys for `tai serve` on this machine: named, and they can expire.

    Without a subcommand, lists them. Only a hash of each key is stored."""
    if ctx.invoked_subcommand is None:
        ctx.invoke(keys_list)


def _when(t: float | None, never: str = "never") -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(t)) if t else never


@keys_group.command("list")
@click.pass_obj
def keys_list(app):
    """List the keys, with when they expire and were last used."""
    rows = KeyRing(app.store.conn).all()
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
        expiry = Expiry.parse(expires)
        key = KeyRing(app.store.conn).add(name, expiry)
    except KeyProblem as e:
        raise click.UsageError(str(e)) from None
    click.echo(key)
    until = f", valid until {_when(expiry.at)}" if expiry.at else ", never expires"
    err.print(f"[dim]Key {name!r}{until}. Shown only now: set it as TAI_API_KEY on the client.[/]")


@keys_group.command("rm")
@click.argument("name")
@click.pass_obj
def keys_rm(app, name):
    """Remove key NAME; a running `tai serve` refuses it from the next request."""
    if not KeyRing(app.store.conn).remove(name):
        raise click.UsageError(f"no key named {name!r} (tai keys lists them)")
    err.print(f"Removed key {name!r}.")
