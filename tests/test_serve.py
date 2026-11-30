"""`tai serve` end to end: a fake device and the server run in a background
thread; the real TiinyClient talks to the server in client mode."""

import asyncio
import json
import socket
import threading
import time

import pytest
from aiohttp import web

from tai.client import TiinyClient, TiinyError
from tai.config import Settings
from tai.apikeys import Expiry, KeyRing
from tai.db import Store
from tai.serve import ServeConfig, make_app

DEVICE_KEY, API_KEY = "device-secret", "client-key"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def sse(request: web.Request, events: list[str], delay: float = 0) -> web.StreamResponse:
    resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
    await resp.prepare(request)
    for data in events:
        await resp.write(f"data: {data}\n\n".encode())
        await asyncio.sleep(delay)
    return resp


def fake_device(seen: list) -> web.Application:
    chat = [json.dumps({"choices": [{"delta": {"content": w}}]}) for w in ("Hel", "lo")] + ["[DONE]"]

    async def handler(request: web.Request) -> web.StreamResponse:
        body = await request.read()
        seen.append({"method": request.method, "path": request.path, "query": request.query_string,
                     "auth": request.headers.get("Authorization"), "host": request.headers.get("Host"),
                     "x-api-key": request.headers.get("x-api-key"), "body": body})
        if request.path == "/v1/chat/completions":
            return await sse(request, chat)
        if request.path == "/v1/slow":  # a long stream the client abandons
            return await sse(request, [str(i) for i in range(20)], delay=0.05)
        if request.path == "/v1/messages" and request.headers.get("Host") == "anthropic.api.tiiny":
            return web.json_response({"type": "message", "content": [{"type": "text", "text": "hi"}]})
        if request.path == "/api/tags" and request.headers.get("Host") == "ollama.api.tiiny":
            return web.json_response({"models": [{"name": "q/Coder"}]})
        if request.path == "/api/v1/models/":
            return web.json_response({"data": [{"id": "q/Coder"}]})
        return web.json_response({"error": {"message": "nope"}}, status=404)

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handler)
    return app


@pytest.fixture
def ring():
    return KeyRing(Store(":memory:").conn)


@pytest.fixture
def stack(ring):
    """(server URL, requests the device saw, server log lines); named keys from ``ring``."""
    seen, logs = [], []
    loop = asyncio.new_event_loop()
    dport, sport = free_port(), free_port()
    cfg = ServeConfig(Settings(f"127.0.0.1:{dport}", DEVICE_KEY), API_KEY, ring)
    runners = []

    async def start():
        for app, port in ((fake_device(seen), dport), (make_app(cfg, logs.append), sport)):
            runner = web.AppRunner(app)
            await runner.setup()
            await web.TCPSite(runner, "127.0.0.1", port).start()
            runners.append(runner)

    ready = threading.Event()

    def run():
        asyncio.set_event_loop(loop)
        loop.run_until_complete(start())
        ready.set()
        loop.run_forever()

    t = threading.Thread(target=run, daemon=True)
    t.start()
    ready.wait(5)
    yield f"http://127.0.0.1:{sport}", seen, logs

    async def stop():
        for r in runners:
            await r.cleanup()
    asyncio.run_coroutine_threadsafe(stop(), loop).result(5)
    loop.call_soon_threadsafe(loop.stop)
    t.join(5)


def client(url, key=API_KEY):
    return TiinyClient(Settings(url, key, via_server=True))


def test_client_mode_forwards_with_the_device_key_under_a_prefix(stack):
    url, seen, logs = stack
    c = client(url + "/tai/")  # as if nginx passed its /tai prefix through unstripped
    assert c.models() == [{"id": "q/Coder"}]
    assert seen[0]["path"] == "/api/v1/models/" and seen[0]["auth"] == f"Bearer {DEVICE_KEY}"
    # the handler logs after the response is written, so the client can be first
    deadline = time.monotonic() + 2
    while not any("/api/v1/models/ 200" in line for line in logs) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert any("/api/v1/models/ 200" in line for line in logs)


def test_streamed_chat_and_post_body_pass_through(stack):
    url, seen, _ = stack
    chunks = list(client(url).chat_stream("q/Coder", [{"role": "user", "content": "hi"}]))
    text = "".join(c["choices"][0]["delta"].get("content", "") for c in chunks if c.get("choices"))
    assert text == "Hello"
    assert json.loads(seen[0]["body"])["messages"][0]["content"] == "hi"


def test_wrong_or_missing_key_is_refused_before_the_device(stack):
    url, seen, _ = stack
    with pytest.raises(TiinyError, match="401.*API key"):
        client(url, key="wrong").models()
    assert seen == []


def test_only_device_routes_are_forwarded_and_healthz_needs_no_key(stack):
    import httpx

    url, seen, _ = stack
    r = httpx.get(url + "/kb/sources", headers={"Authorization": f"Bearer {API_KEY}"})
    assert r.status_code == 404 and seen == []
    assert httpx.get(url + "/tai/healthz").json() == {"ok": True}


def test_query_strings_are_forwarded(stack):
    url, seen, _ = stack
    client(url).http.get("/api/v1/models/", params={"including_downloading": "true"})
    assert seen[0]["query"] == "including_downloading=true"


def test_a_client_hanging_up_mid_stream_is_not_a_device_error(stack):
    import time

    url, _, logs = stack
    c = client(url)
    with c.http.stream("GET", "/v1/slow") as r:
        next(r.iter_lines())  # read one event, then hang up
    for _ in range(100):
        if any("client disconnected" in line for line in logs):
            break
        time.sleep(0.02)
    assert any("/v1/slow client disconnected" in line for line in logs)
    assert not any("unreachable" in line for line in logs)


def test_device_route_ignores_whatever_prefix_nginx_leaves():
    from tai.serve import Route, device_route

    assert device_route("/v1/models") == Route("/v1/models")
    assert device_route("/tai/v1/models") == Route("/v1/models")
    assert device_route("/a/b/api/v1/models/running") == Route("/api/v1/models/running")
    assert device_route("/tai/healthz") == device_route("/healthz") == Route("/healthz")
    assert device_route("/kb/sources") is None and device_route("/") is None


def test_gateway_routes_go_to_their_host_without_the_prefix():
    from tai.serve import Route, device_route

    messages = device_route("/tai/anthropic/v1/messages")
    assert messages == Route("/v1/messages", "anthropic.api.tiiny")
    assert messages.shown == "/anthropic/v1/messages"
    assert device_route("/ollama/api/chat") == Route("/api/chat", "ollama.api.tiiny")
    # the earliest marker wins: a model id that contains "ollama/" stays a device route
    assert device_route("/api/v1/models/x/ollama/start") == Route("/api/v1/models/x/ollama/start")


def test_anthropic_clients_send_the_key_as_x_api_key(stack):
    import httpx

    url, seen, logs = stack
    r = httpx.post(url + "/tai/anthropic/v1/messages", headers={"x-api-key": API_KEY},
                   json={"model": "default", "max_tokens": 8, "messages": [{"role": "user", "content": "hi"}]})
    assert r.json()["content"][0]["text"] == "hi"
    got = seen[0]
    assert (got["path"], got["host"]) == ("/v1/messages", "anthropic.api.tiiny")
    assert got["auth"] == f"Bearer {DEVICE_KEY}" and got["x-api-key"] is None  # the client key stays here
    assert httpx.post(url + "/anthropic/v1/messages", headers={"x-api-key": "wrong"}).status_code == 401
    assert len(seen) == 1


def test_ollama_clients_reach_the_ollama_gateway(stack):
    import httpx

    url, seen, _ = stack
    r = httpx.get(url + "/ollama/api/tags", headers={"Authorization": f"Bearer {API_KEY}"})
    assert r.json() == {"models": [{"name": "q/Coder"}]}
    assert (seen[0]["path"], seen[0]["host"]) == ("/api/tags", "ollama.api.tiiny")
    assert httpx.get(url + "/ollama/api/tags").status_code == 401  # no key, no device


def test_device_errors_come_back_unchanged(stack):
    url, _, _ = stack
    with pytest.raises(TiinyError, match="404.*nope"):
        client(url).task3d("missing")


def test_server_reports_its_version_with_the_key_only(stack, monkeypatch):
    url, seen, _ = stack
    v = client(url + "/tai").server_version()  # under an nginx prefix too
    assert set(v) == {"version", "build"} and seen == []  # answered by the server, not the device
    with pytest.raises(TiinyError):
        client(url, key="wrong").server_version()


def test_version_shows_the_server_in_client_mode(stack, monkeypatch):
    from click.testing import CliRunner

    import tai.build as build_mod
    import tai.cli as cli_mod
    import tai.serve as serve_mod

    url, _, _ = stack
    monkeypatch.setattr(build_mod, "build", lambda: "build 47 (c4251a7)")
    monkeypatch.setenv("TAI_API_KEY", API_KEY)
    out = CliRunner().invoke(cli_mod.cli, ["--url", url, "--version"]).output
    assert out.splitlines()[0].endswith("build 47 (c4251a7)")
    assert out.splitlines()[1].startswith("server: tai serve version ") and url in out
    assert serve_mod.device_route("/tai/_tai/version").path == serve_mod.VERSION_PATH


def test_named_keys_work_until_they_expire_or_are_removed(stack, ring):
    url, seen, logs = stack
    key, old = ring.add("phone", Expiry()), ring.add("old", Expiry(time.time() - 1))
    assert client(url, key).models() == [{"id": "q/Coder"}]
    assert seen[-1]["auth"] == f"Bearer {DEVICE_KEY}"  # the named key never reaches the device
    with pytest.raises(TiinyError, match="401.*'old' has expired"):
        client(url, old).models()
    ring.remove("phone")  # no restart needed
    with pytest.raises(TiinyError, match="401"):
        client(url, key).models()
    deadline = time.monotonic() + 2
    while not any("[phone]" in line for line in logs) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert any("200" in line and "[phone]" in line for line in logs)


def test_only_the_env_key_manages_keys_through_the_server(stack, ring):
    url, _, logs = stack
    master = client(url + "/tai")
    made = master.add_server_key("laptop", "30d")
    assert made["key"].startswith("tai_") and made["name"] == "laptop" and made["expires_at"] > time.time()
    assert [k["name"] for k in master.server_keys()] == ["laptop"]
    assert client(url, made["key"]).models() == [{"id": "q/Coder"}]  # the new key works at once
    named = client(url, made["key"])
    for call in (named.server_keys, lambda: named.add_server_key("x", "never"),
                 lambda: named.remove_server_key("laptop")):
        with pytest.raises(TiinyError, match="403.*Only the server's TAI_API_KEY"):
            call()
    with pytest.raises(TiinyError, match="400.*key name"):
        master.add_server_key("TAI_API_KEY", "never")
    master.remove_server_key("laptop")
    with pytest.raises(TiinyError, match="404"):
        master.remove_server_key("laptop")
    assert ring.all() == []


def test_tai_keys_in_client_mode_goes_through_the_server(stack, monkeypatch, tmp_path):
    from click.testing import CliRunner

    from tai.cli import cli

    url, _, _ = stack
    monkeypatch.setenv("TAI_HOME", str(tmp_path))
    monkeypatch.setenv("TAI_URL", url)
    monkeypatch.setenv("TAI_API_KEY", API_KEY)
    r = CliRunner()
    added = r.invoke(cli, ["keys", "add", "phone", "-e", "2w"])
    assert "on this machine" not in added.stderr  # the hint is for direct mode only
    assert added.exit_code == 0, added.output
    assert "phone" in r.invoke(cli, ["keys"]).stdout
    assert r.invoke(cli, ["keys", "add", "bad/name"]).exit_code == 2
    monkeypatch.setenv("TAI_API_KEY", added.stdout.strip())  # a named key may not manage keys
    refused = r.invoke(cli, ["keys"])
    assert refused.exit_code == 1 and "403" in refused.output
