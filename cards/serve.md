# serve

`tai serve` (`src/tai/serve.py`) lets other machines use the device through this one. A **client** is any `tai` with `--url` or `TAI_URL` set (environment, `./.env`, or `~/.config/tai/.env` for every folder): `load_settings` then returns `Settings(via_server=True)` with the server URL as base and `TAI_API_KEY` as the Bearer token, so `TiinyClient` and every command (agent, loader, `/tiiny`, 3D…) work unchanged. **Standalone** (no URL) is the default and is also what the server itself uses (`load_settings(direct=True)` ignores TAI_URL).

```mermaid
graph LR
  C["tai … (client)<br/>TAI_URL + TAI_API_KEY"] -->|Bearer API key| N["nginx /tai/"] --> S["tai serve 127.0.0.1:8798"] -->|Bearer device key| D[Tiiny :80]
```

An alternative to Tailscale for remote use (the device's own Tailscale can't be signed in yet; see card tailscale): clients need no VPN, and the device key stays on the server.

## How the server works

- **Forwards only** paths starting `/v1/` or `/api/v1/` (all tai uses; that includes load/unload/shutdown, as in standalone use). Anything else, `/kb/*` for example, gets 404 without touching the device. `GET /healthz` needs no key. `GET /_tai/version` (needs the key) returns the server's `{version, build}`, read once at startup because after a `git pull` the process still runs the old code; `tai --version` in client mode shows it as a `server:` line (an older server's 404 shows as "an older tai serve"). `--url` is an eager option so it is parsed before `--version`.
- **Anthropic and Ollama gateways:** the device also speaks the Anthropic Messages API and Ollama's API, but picks those gateways by Host name (`anthropic.api.tiiny`, `ollama.api.tiiny`; checked live 2026-11-29: `/v1/models` and `/api/tags` answer 200 with that Host, and the `/anthropic/v1`, `/ollama` paths `tiiny auth key` prints are 404 on this firmware). A client pointed at the device's IP can't send that Host, so the server does: `…/anthropic/<rest>` goes to `<rest>` with `Host: anthropic.api.tiiny`, `…/ollama/<rest>` to `<rest>` with `Host: ollama.api.tiiny` (`device_route` → `Route(path, host)`; the earliest of `/api/v1/`, `/v1/`, `/anthropic/`, `/ollama/` in the path wins, so a model id containing `ollama/` stays a device route). Clients set their base URL to `TAI_URL/anthropic` or `TAI_URL/ollama`. The key may come as `x-api-key` (the Anthropic SDK's header) as well as Bearer; Ollama clients must add `Authorization: Bearer` themselves (most Ollama tools send none). The server doesn't load models: these clients need a loaded chat model, and model `default` lets the device pick one. Text generation through the gateways is not yet checked live.
- **Upgrades:** the server is a byte-level forwarder (method, query, body, headers, streamed response), and all logic lives in the client. A newer client works through an older server unless it needs a route outside `/v1/` and `/api/v1/` (plus the two gateways below), a bigger body than `MAX_REQUEST`, or a fix in the server itself.
- **Keys:** the caller's `Authorization: Bearer` (or `x-api-key`) must be the server's `TAI_API_KEY` (`hmac.compare_digest`; never expires, optional) or a named key from `tai keys add NAME [--expires 30d|12h|2w|YYYY-MM-DD|never]` (`src/tai/apikeys.py`, commands in `src/tai/keys_cli.py`). Named keys live in the server's tai database (migration 5, table `api_key`) as a SHA-256 only (keys are 32 random bytes, so no slow hash is needed); the key is printed once. The server looks each request's key up in sqlite, so `tai keys add`/`rm` take effect without a restart; an expired key gets 401 "API key 'x' has expired", and `last_used_at` is updated per request (skipped if another process holds the lock). The log line ends with the key's name (`[laptop]`, `[TAI_API_KEY]`). `tai serve` refuses to start with neither kind of key. **Managing keys is for `TAI_API_KEY` only:** the server's own routes `GET|POST …/_tai/keys` (POST `{name, expires}`, expiry parsed on the server) and `DELETE …/_tai/keys/NAME` answer 403 to a named key. `tai keys` in client mode (`App.remote`: `--url`/TAI_URL) uses those routes (`RemoteKeys`); on the server it edits the database directly (`LocalKeys`) and asks for no key: whoever has a shell there already has the device key (a check of TAI_API_KEY there would compare the `.env` with itself). Names are 1–64 of `[A-Za-z0-9._-]` (a URL path segment) and never `TAI_API_KEY`, the name the master key shows under in the log. The request is then sent with the device key. `authorization`, `x-api-key` and hop-by-hop headers are dropped both ways, so neither key leaks across.
- **Streaming:** the request body is read whole (`client_max_size` 512 MB, for 3D images and audio). The response is streamed with `iter_any()`, so SSE chat and load progress stay live. `auto_decompress=False` keeps `Content-Encoding`/`Content-Length` valid. The device session has no read/total timeout: loads, 3D stages and long answers take minutes.
- **Client hang-ups** (tai stops reading at `[DONE]`, Ctrl+C, Esc) raise `ConnectionResetError` while writing. That is logged as "client disconnected", not as a device error; the response has already started, so no error can be sent then.
- **Two settings only:** the external URL lives in nginx and in the client's `TAI_URL` (e.g. `https://home.memention.net/tai`). The server knows just its port (`--port`, else `TAI_SERVE_PORT` from the environment or `./.env`, else 8765) and always binds 127.0.0.1.
- **Prefix:** never configured. `device_path` starts the route at the first `/api/v1/` or `/v1/` (checked in that order, since `/api/v1/` contains `/v1/`), so it doesn't matter whether nginx strips `/tai`. httpx joins a base URL with a path (`https://host/tai` + `/v1/x`), so TAI_URL can carry the prefix.
- Keys say who may use the server, not what they may do: every key reaches every forwarded route. No request queue: the device's one-at-a-time limit is left to the user, as in standalone use. Settings and history stay on each client.

## nginx

```nginx
location /tai/ {
    proxy_pass http://127.0.0.1:8798;    # with or without stripping /tai
    proxy_buffering off;                 # stream chat tokens as they come
    proxy_read_timeout 3600s;            # model loads, 3D stages
    proxy_send_timeout 3600s;
    client_max_body_size 512m;
}
```

Make a key per client with `tai keys add NAME` on the server and put it in `TAI_API_KEY` on that client (`tai serve --new-key` still prints a random key for the old single-key setup). nginx should terminate TLS, so the key is never sent in clear text.
