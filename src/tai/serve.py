"""`tai serve`: let other machines use the device through this one.

The server forwards the device routes tai uses (``/v1/*`` and ``/api/v1/*``) to
the device. It checks the caller's ``Authorization: Bearer <key>`` (TAI_API_KEY, or a
named key from ``tai keys``, which may expire) and sends the device key instead, so clients never see the device key. Responses
are streamed through unchanged (SSE chat, load progress, large GLB downloads),
so a client is just a ``TiinyClient`` with a different base URL and key.

It also forwards the device's Anthropic and Ollama compatible gateways, which the
device picks by Host name (``anthropic.api.tiiny``, ``ollama.api.tiiny``): a client
whose base URL ends in ``/anthropic`` or ``/ollama`` reaches them, which an ordinary
client pointed at the device's IP can't. Those clients may send the key as
``x-api-key`` (the Anthropic SDK does) instead of a Bearer token.

It listens on 127.0.0.1 only; nginx on the same machine gives it its external URL,
e.g. ``https://host/tai`` -> ``http://127.0.0.1:8798``. Whatever prefix nginx leaves
in the path is ignored: the route starts at the first ``/v1/``, ``/api/v1/``,
``/anthropic/`` or ``/ollama/``. ``GET …/healthz`` answers without a key, for nginx or monitoring.
"""

from __future__ import annotations

import hmac
import re
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass

import aiohttp
from aiohttp import web

from tai.apikeys import MASTER, Check, Expiry, KeyProblem, KeyRing
from tai.config import Settings

FORWARDED_PREFIXES = ("/api/v1/", "/v1/")
# Not passed on in either direction: per-connection headers, and the two keys.
HOP_BY_HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer",
              "transfer-encoding", "upgrade", "host", "authorization", "x-api-key"}
MAX_REQUEST = 512 * 1024**2  # uploads (3D source images, audio for ASR)
DEVICE = web.AppKey("device", aiohttp.ClientSession)

Log = Callable[[str], None]


@dataclass(frozen=True)
class ServeConfig:
    device: Settings  # direct device settings (address + device key)
    api_key: str | None  # TAI_API_KEY: never expires; None when only named keys are used
    keys: KeyRing | None = None  # named keys (`tai keys`), looked up per request


def _error(status: int, message: str) -> web.Response:
    return web.json_response({"error": {"message": message}}, status=status)


def _caller(request: web.Request, cfg: ServeConfig) -> Check:
    """Whose key the request carries (Bearer, or ``x-api-key`` as the Anthropic SDK sends it)."""
    bearer = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
    given = bearer or request.headers.get("x-api-key", "").strip()
    if not given:
        return Check(None, "Missing API key.")
    if cfg.api_key and hmac.compare_digest(given.encode(), cfg.api_key.encode()):
        return Check(MASTER)
    return cfg.keys.check(given) if cfg.keys else Check(None, "Missing or wrong API key.")


VERSION_PATH = "/_tai/version"  # the server's own version (needs the key); never a device route
KEYS_PATH = "/_tai/keys"  # managing named keys (`tai keys` in client mode): TAI_API_KEY only
OWN_PATHS = ("/healthz", VERSION_PATH)
KEYS_ROUTE = re.compile(r"/_tai/keys(/[^/]+)?$")
# The device's protocol gateways, chosen by Host name: /anthropic/v1/messages -> /v1/messages there.
GATEWAYS = {"/anthropic/": "anthropic.api.tiiny", "/ollama/": "ollama.api.tiiny"}


@dataclass(frozen=True)
class Route:
    """Where a request goes: ``path`` on the device, under ``host`` (None: the device's IP)."""
    path: str
    host: str | None = None

    @property
    def shown(self) -> str:
        """The route as the client named it, for the log."""
        gateway = next((g for g, h in GATEWAYS.items() if h == self.host), "/")
        return gateway[:-1] + self.path


def _own_route(path: str) -> Route | None:
    own = next((p for p in OWN_PATHS if path.endswith(p)), None)
    keys = KEYS_ROUTE.search(path)
    if own or keys:
        return Route(own or KEYS_PATH + (keys[1] or ""))
    return None


def device_route(path: str) -> Route | None:
    """The device route in ``path``, ignoring any prefix nginx left in front
    (``/tai/v1/x`` -> ``/v1/x``, ``/tai/ollama/api/tags`` -> ``/api/tags`` on the Ollama host).
    The earliest marker wins, so a model id containing ``ollama/`` stays a device route.
    ``/healthz``, VERSION_PATH and KEYS_PATH are the server's own; None for anything else."""
    own = _own_route(path)
    if own:
        return own
    markers = [(path.find(m), m) for m in (*FORWARDED_PREFIXES, *GATEWAYS)]
    found = sorted((at, -len(m), m) for at, m in markers if at >= 0)  # /api/v1/ before the /v1/ inside it
    if not found:
        return None
    at, _, marker = found[0]
    host = GATEWAYS.get(marker)
    return Route(path[at + len(marker) - 1:] if host else path[at:], host)


def _headers(headers, drop: set[str]) -> dict[str, str]:
    return {k: v for k, v in headers.items() if k.lower() not in drop}


def make_app(cfg: ServeConfig, log: Log = lambda line: print(line, file=sys.stderr)) -> web.Application:
    device_auth = {"Authorization": f"Bearer {cfg.device.token}"}
    about = server_version()  # once: after a `git pull` the process still runs the old code

    async def session_ctx(app: web.Application):
        # No overall or read timeout: model loads, 3D stages and long answers take minutes.
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=15, sock_read=None)
        app[DEVICE] = aiohttp.ClientSession(cfg.device.base_url, timeout=timeout, auto_decompress=False)
        yield
        await app[DEVICE].close()

    async def handle(request: web.Request) -> web.StreamResponse:
        route = device_route(request.path)
        path = route.path if route else None
        if path == "/healthz":
            return web.json_response({"ok": True})
        caller = _caller(request, cfg)
        if caller.name is None:
            return _error(401, caller.problem)
        if path == VERSION_PATH:
            return web.json_response(about)
        if path and path.startswith(KEYS_PATH):
            return await _keys(request, path.removeprefix(KEYS_PATH).lstrip("/"), caller)
        if route is None:
            return _error(404, f"tai serve only forwards {', '.join((*FORWARDED_PREFIXES, *GATEWAYS))}")
        started = time.monotonic()
        try:
            resp = await _forward(request, route, device_auth)
        except aiohttp.ClientError as e:
            log(f"{request.method} {route.shown} -> device unreachable: {e} [{caller.name}]")
            return _error(502, f"tai serve can't reach the device at {cfg.device.device}: {e}")
        log(f"{request.method} {route.shown} {resp.status} {time.monotonic() - started:.1f}s [{caller.name}]")
        return resp

    async def _keys(request: web.Request, name: str, caller: Check) -> web.Response:
        """List (GET), add (POST {name, expires}) or remove (DELETE …/NAME) named keys."""
        if caller.name != MASTER:
            log(f"{request.method} {KEYS_PATH} refused [{caller.name}]")
            return _error(403, f"Only the server's {MASTER} can manage keys.")
        if cfg.keys is None:
            return _error(404, "This server has no key store.")
        action = {("GET", False): _list_keys, ("POST", False): _add_key,
                  ("DELETE", True): _remove_key}.get((request.method, bool(name)))
        if action is None:
            return _error(405, "Use GET or POST on …/_tai/keys, DELETE on …/_tai/keys/NAME.")
        return await action(request, name)

    async def _list_keys(request: web.Request, name: str) -> web.Response:
        return web.json_response({"keys": [k.as_json() for k in cfg.keys.all()]})

    async def _remove_key(request: web.Request, name: str) -> web.Response:
        if not cfg.keys.remove(name):
            return _error(404, f"No key named {name!r}.")
        log(f"removed key {name!r}")
        return web.json_response({"removed": name})

    async def _add_key(request: web.Request, _: str) -> web.Response:
        try:
            body = await request.json()
            name = str(body["name"])
            expires = Expiry.parse(str(body.get("expires") or "never"))
            key = cfg.keys.add(name, expires)
        except (ValueError, KeyError, TypeError) as e:  # KeyProblem is a ValueError
            return _error(400, str(e) if isinstance(e, KeyProblem) else "Send JSON {name, expires}.")
        log(f"added key {name!r}")
        info = next(k for k in cfg.keys.all() if k.name == name)
        return web.json_response({"key": key, **info.as_json()})

    async def _forward(request: web.Request, route: Route, auth: dict) -> web.StreamResponse:
        body = await request.read() if request.can_read_body else None
        host = {"Host": route.host} if route.host else {}
        headers = {**_headers(request.headers, HOP_BY_HOP | {"content-length"}), **auth, **host}
        path = route.shown
        url = route.path + (f"?{request.query_string}" if request.query_string else "")
        async with request.app[DEVICE].request(request.method, url, data=body, headers=headers,
                                                 allow_redirects=False) as upstream:
            resp = web.StreamResponse(status=upstream.status, reason=upstream.reason,
                                      headers=_headers(upstream.headers, HOP_BY_HOP))
            await resp.prepare(request)
            try:
                async for chunk in upstream.content.iter_any():  # as it arrives: SSE stays live
                    await resp.write(chunk)
                await resp.write_eof()
            except ConnectionResetError:
                # The client hung up mid-stream (normal: tai stops reading at [DONE], Ctrl+C,
                # Esc in the agent). Leaving the `async with` also ends the device request.
                log(f"{request.method} {path} client disconnected")
            return resp

    app = web.Application(client_max_size=MAX_REQUEST)
    app.cleanup_ctx.append(session_ctx)
    app.router.add_route("*", "/{tail:.*}", handle)
    return app


def server_version() -> dict:
    from tai import __version__
    from tai.build import build

    return {"version": __version__, "build": build()}


def run(cfg: ServeConfig, port: int, log: Log) -> None:
    v = server_version()
    built = f", {v['build']}" if v["build"] else ""
    here = f"http://127.0.0.1:{port}"
    log(f"tai serve {v['version']}{built} on {here} -> device {cfg.device.device}")
    log(f"Anthropic clients: {here}/anthropic, Ollama clients: {here}/ollama (or under nginx's URL)")
    web.run_app(make_app(cfg, log), host="127.0.0.1", port=port, print=None, access_log=None)
