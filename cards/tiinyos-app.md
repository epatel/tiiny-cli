# TiinyOS desktop app as an API reference

The TiinyOS app (`/Applications/TiinyOS.app`, Electron) is the most complete client of the device. When the device's `/openapi.json` and the official CLI don't show how something is done, the app's code does. `tai update`, `tai rm` and downloads in `tai status` came from it. Read at 1.0.3 (2026-11-20) and 1.1.1 (2026-11-29).

## Where the code is

- Since 1.1.1: unpacked, **unminified** JavaScript in `Contents/Resources/app/dist/`. Device calls are in `main/index.js` (6 MB); `renderer/` is the UI. The bundle keeps `// src/main/<module>.ts` markers, so read a whole module by name (split the file on `^// (src/\S+)`). Good starting points: `model-network-routes.ts` (every model route with its method), `model-import-transport.ts`, `model-control-transport.ts`, `chat-network-routes.ts`, `features/vault-settings/device-information-http.ts`.
- The app no longer calls the device directly: it goes through a local "PC Service" at `http://127.0.0.1:60000` that adds `/services/<name>` (`api`, `model`, `kb`, `auth`, `chat-history`, …) in front of the device path. Strip that prefix; the device paths are unchanged.
- 1.0.3 was one `app.asar` (minified, `/out/renderer/js/*.js`); search such an archive as bytes with `mmap` + `re`, since `grep -o` with a long context takes minutes.

- Read around a hit for the HTTP method, the body, and which response fields the app reads (it lists them one by one, which gives the response shape).
- Many hits are not the device: `/out/main/index.js` bundles vendor SDKs (`/v1/agents`, `/v1/libraries`, `/v1/fine_tuning`, Google `:signBlob`), and firmware-upgrade fields are also called `need_update`. Confirm a route against the device before using it.
- The app sends model ids with `encodeURIComponent` (`Qwen%2FQwen3.8-27B`); the plain slash that tai sends works too.
- Probe a write route safely with an id that doesn't exist (`DELETE /api/v1/models/nobody/none` → 200 "already deleted").

## Routes found there (GETs checked live 2026-11-20 unless marked)

Models:
- `GET|POST /api/v1/models/{id}/update`, `DELETE /api/v1/models/{id}`, `?including_downloading=true`: in use by tai.
- `GET /api/v1/models/types` → `data: [{type, label, count}]` (12 types).
- `GET /api/v1/models/storage` → per model `size_bytes`, `docker_name` (image:version), shared/unique layer sizes; totals.
- `GET /api/v1/models/{id}/unload_candidate` → `unload_required`, `candidate`, `npu_required/available/used`: the device's own pick of what to unload for a model.
- `GET /api/v1/model-stats` → `items: [{model_name, downloads, likes, liked}]` for the store.
- `POST /api/v1/models/{id}/pause_download`; `…/download/ws`, `/api/v1/models/running/ws`, `/api/v1/models/npu/status/ws` (WebSocket twins of the streams); `POST /api/v1/models/unload_all`; `POST /api/v1/models/{id}/launch` (no stream). Not tried.
- Hugging Face import, in use by `tai import` (`src/tai/hfimport.py`; from the app's code 2026-11-21, **not yet run live**: the device was off): `GET import/toolkits` → `toolkits: [{id, display_name, compatibility.compatible}]`; `POST import/inspect {hf_url}` → `data: {status, model {fullname, params, size_bytes, hf_revision, toolkit_id}, import_support {supported, status, reason_code, toolkit_id, toolkit_revision, base_model_id, required_base_model}, hf.base_model_ids, model_task, disk_space, error}`, errors as `detail {code, message, reason_code}`; `POST import {base_model_id, hf_url, hf_revision, toolkit_id, toolkit_revision, model_name, display_name, model_desc, reasoning_enabled}` streams SSE (`status`, `stage`/`stage_name`, `progress`, `success`, `error_code`) until `done` with success, status completed, stage complete. The app fills base model, toolkit and revision from the inspection (support first, then model, then `hf.base_model_ids[0]`); `action_required` + `CONVERTER_BASE_MODEL_MISSING` means a store model (`required_base_model`) must be downloaded first. The app's requirements: `.safetensors`, a public license, a `model_index.json` (shown for diffusion models).

System:
- `GET /api/v1/npu/status` → `devices: [{util_percent, mem_used_mb, mem_total_mb, temp_c, power_w, model, sn}]`, `cpu`, `memory`, `npu {status, status_message}`. `temp_c` and `power_w` are **null on our device**, idle and at 100% load (2026-11-20), and no other route has them; `tai top` (NPU panel title) and `tai status` show them only when they are numbers. `util_percent` and `mem_used_mb`/`mem_total_mb` here are the chip's real figures (0% idle, 100% while generating; 39378 / 49024 MB on the 48 GB chip with 92% of the budget loaded) and what the Dashboard shows. `/api/v1/sys/status`'s `npus[0]` is not: it read 20–90% load on an idle device and 4906 / 11946, later 1975 / 9598 MB. `tai top` takes NPU load and memory from this route (falling back to `/sys/status`), and `tai status` prints `Load: NPU …%, SoC …%, RAM …%` from it.
- `GET /api/v1/sys/storage` → `total_bytes, used_bytes, remaining_bytes, details: [{name, size_bytes}]`; `GET /api/v1/sys/storage/agent` → `apps: [{name, size_bytes}]`.
- `GET /api/v1/sys/device_info` → model name, `tiiny_os`, cpu, gpu, dnpu, ram, storage, version.
- `GET|POST /api/v1/sys/ac_power/` → `{status, ac_power}`. `POST /api/v1/sys/shutdown/`, `/api/v1/sys/wifi/*`: not tried.
- `GET /api/v1/statistics/week_usage?start_date=YYYY-MM-DD` (required; the app sends the week's Monday) → seven days, each `{model_id: {prompt_tokens, completion_tokens, total_tokens, request_count}}`. `GET /api/v1/statistics/app_week_usage?start_date=…` → `{default: {total_tokens, models: {model_id: tokens}}}`. This is the app's Dashboard "Weekly Usage" / "Agent Usage" (30.1M tokens for 2026-11-16..22, matching the app). `tai usage` shows `week_usage` (`src/tai/usage.py`); `app_week_usage` is not used.
- The Dashboard's three gauges come from `/api/v1/npu/status`: NPU = `devices[0].util_percent`, SoC = `cpu.total_percent`, RAM = `memory.usage_percent`. It shows no temperature or power.

Services (apps running on the device, separate from models):
- `GET /api/services` → `[{id, name, description, ports, cloud_version, status}]` (2 on ours); `GET /api/services/updates/check` → `[{service_id, current_version, latest_version, update_available}]`.
- `POST /api/services/{id}/start/stream`, `/stop`, `/update/stream`, `DELETE /api/services/{id}`: not tried.

Knowledge base (`/kb`):
- `GET /kb/memory/model` → `{model_id, automatic_summary_enabled}`; `GET|PUT /kb/memory/schedule` → the nightly summary window (23:00–05:00 on ours).
- `GET /kb/sources/files`, `GET /kb/sources/conversations` → paged `items` (`source_id, filename, chunk_count, finalized, vectorize_status`); `GET /kb/user-context` → the profile the device adds to chats.
- `POST /kb/delete-memory`, `PATCH /kb/sources/{id}`, `/kb/upload/stream`, `/kb/finalize/stream`: not tried.

Not on the device gateway (404 there; they belong to the app's local connector server or the cloud): `/v1/backup`, `/v1/restore/sse`, `/v1/config/*`, `/v1/gmail|outlook|calendar|telegram|discord|whatsapp|x/*`, `/v1/credits`, `/v1/status`, `/v1/data/state`, `/api/upgrade/*`, `/api/v2/*`.

New in 1.1.1 (from the code only, 2026-11-29, device off; none tried live). tai uses the import jobs + `hf_token` (`tai imports`, `--hf-token`), the 507, the image stream (`tai image`), `reasoning_effort` (`--effort`) and Tailscale (`tai status`):
- Import jobs: listed from catalog rows with `import_id`/`import_status`/`import_metadata` (`?including_downloading=true`); `GET import/{id}`, `GET import/{id}/events` (SSE, to re-attach), `POST import/{id}/pause|resume|cancel`, `DELETE import/{id}`. `POST import` still streams SSE, now with named events (`init`, `snapshot`, `progress`, `heartbeat`, `done`, `error`), `import_id`, `attached_to_existing`/`actual_import_id`, the status as `import_status` or `status`, and an optional `hf_token` in the body. 409/400/422 with `MODEL_ID_CONFLICT` = the name is taken. The app ends on a `done` event, or on a progress event whose status is completed/failed/error/cancelled. `tai import` follows these rules (status from either field; a stream that closes before done is an error).
- `GET /api/v1/models/{id}/get_progress`; download POST answers 507 when storage is full.
- `POST /v1/image/generate/stream` (SSE): body `{model, prompt, width, height, steps, guidance_scale?, seed, sampling_method: "DPM++ 2M", batch_size, negative_prompt, priority, app_id}`; frames `{step, total_steps, image (base64 or data URI), status}`, done on `status` finished/completed, `type: end`, or the last step with an image. Catalog rows carry the model's `steps` and `guidance_scale` defaults.
- Chat: `thinking_enabled: bool` + `reasoning_effort` (levels from the catalog's `reasoning_levels` or `thinking.levels`) next to `chat_template_kwargs.enable_thinking`. Text-only models with "ocr" in the name get an image-input probe.
- `GET /api/v1/sys/tailscale` → `{status: "ok", backend_state, authenticated, self {online}, ipv4, ipv6}` (an error has `detail`/`error`/`success: false`); `GET /api/v2/sys/network`, `/api/v2/sys/wifi/connection_status` (v1 as fallback); `POST /api/v1/models/trial/activate`; `GET /api/services/resource-usage` (+ `/ws`), `/api/services/apps/metadata`; `GET /api/v1/models/online_models/{id}/icon|desc_icon`; `/kb/retrieve`, `/kb/model/chat/completions`, `PUT /kb/user-context/profile`.

Seen live on the device after its 2026-11-28 update (2026-11-29):
- `GET /api/v1/sys/status` is gone (404). `tai top` needed it for every sample; now it is optional there, and CPU/RAM come from `/api/v1/npu/status`, the disk from `/api/v1/sys/storage` (once a minute).
- `/api/v1/npu/status` answers `hm_smi_available: false, devices: []` while no model is loaded: no NPU load, NPU memory, temperature or power, only `cpu.total_percent` and `memory.usage_percent` (the app then shows NPU 0%). With a model loaded it lists the chip (`util_percent`, `mem_used_mb`/`mem_total_mb`, model `LQ50-48GB`; `temp_c`, `power_w` null), checked 2026-12-24 on driver 1.4.1. Run by hand without a model, `/data/houmo-sdk/tools/hm_smi/hm_smi` fails with "HM Shared Library Not Found". `tai top` leaves out the NPU memory and GPU lines when they are not reported (GPU came only from the removed `/sys/status`). The app has no GPU gauge (Dashboard: NPU, SoC, RAM); it reads NPU load also from the WebSocket `/api/v1/models/npu/status/ws` (and from `devices` nested under `data`/`status`/`result`), not yet probed.
- `/api/v1/sys/storage` is wrapped in `data` (`TiinyClient.storage` unwraps it).
- `/api/v1/sys/tailscale` → `{backend_state: "NeedsLogin", authenticated, enabled, self: null, ipv4: [], ipv6: [], device_name, …}`, no `status` field.
- Catalog `thinking.levels`: Qwen3.6-35B-A3B-Turbo `[low]`, Qwen3.8-27B and its heretic `[low, medium, xhigh]`, gpt-oss-120b `[low, medium, high]` (whether the device acts on `reasoning_effort` is not checked yet).
- A finished import keeps `import_metadata` (hf_url, revision, commit) with `import_id`/`import_status` null.
- The device came back on a new IP (`192.168.68.83`); `tiiny scan` finds it and updates `deviceAddress`.

Recheck after an app update: routes and field names can change, and the bundle file names carry a hash.
