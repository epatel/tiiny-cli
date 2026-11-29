# tailscale

What is known about Tailscale on the Tiiny (2026-11-29), and when `tai serve` is the alternative.

## On the device

- The device runs `tailscaled`: `GET /api/v1/sys/tailscale` answers `{backend_state, authenticated, enabled, self, ipv4, ipv6, device_name, …}`. Checked live on 192.168.68.83: `backend_state: "NeedsLogin"`, `self: null`, no addresses: running, never signed in to a tailnet.
- **No way to sign it in is known.** The TiinyOS 1.1.1 app only reads that route (its route allow-list has `GET:core:/api/v1/sys/tailscale` and nothing else for Tailscale; `decodeTailscaleInterface` turns the answer into a `tailscale0` row in the network view). dev.tiiny.ai (SDK v0.0.7) doesn't mention Tailscale; a web search found nothing Tiiny-specific. Probably a later TiinyOS/firmware or the phone app; ask Tiiny support. Don't guess login routes against the device.
- tai shows it in `tai status` (`Tailscale: NeedsLogin`, or `Running, online, 100.x.y.z` once joined); `tailscale_line` in `cli.py`, `TiinyClient.tailscale()` with a 5 s timeout, the line left out when the route is missing or errors.

## Once it is signed in

- The device gets a stable `100.x.y.z` address (and a MagicDNS name) reachable from any machine on the same tailnet, anywhere: `TAI_DEVICE=100.x.y.z tai …` or `deviceAddress` in `~/.local/tiiny/config.json`. Nothing in tai needs to change.
- Traffic is WireGuard-encrypted, which matters because the device API is plain HTTP with a Bearer key.
- The address doesn't move with DHCP (the LAN IP went .78 → .83 after the 2026-11-28 update).
- Untested: whether the device's gateways (the `Host`-routed Anthropic/Ollama ones included) answer on the Tailscale interface, and whether Tailscale's IP shows in `device.json` / `tiiny scan`.

## `tai serve` as the alternative

Works today, without the device joining anything:

| | Tailscale on the device | `tai serve` + nginx |
|---|---|---|
| Needs | the device signed in (not possible yet), Tailscale on every client | one machine near the device running `tai serve`, nginx with TLS |
| Who can reach it | only your tailnet's machines | any machine with `TAI_URL` + `TAI_API_KEY` |
| Device key | on every client | stays on the server; clients use their own key |
| Anthropic / Ollama clients | must send `Host: anthropic.api.tiiny` / `ollama.api.tiiny` themselves | `TAI_URL/anthropic`, `TAI_URL/ollama` set the Host for them |
| Encryption | WireGuard | nginx's TLS |

The two combine: run `tai serve` on a machine that is on the tailnet and point clients at its Tailscale name, without exposing nginx publicly.
