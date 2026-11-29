# device-api

The Tiiny device's HTTP API as `tai` uses it: endpoints, payloads and their quirks. The device has no published API docs, so everything here was worked out by probing the device directly.

## Access

- Everything goes through an nginx gateway on **port 80** of the device (`deviceAddress` in `~/.local/tiiny/config.json`).
- Auth: `Authorization: Bearer <token>` (or `x-api-key`). The token is `account.authKey` from that same config, written by `tiiny login`. `src/tai/config.py` reads it. Overrides, highest first: real env, then `./.env` (`TAI_DEVICE`; token from `TAI_TOKEN`, then `TIINY_API_KEY`). Empty values count as unset.
- Single connection attempts to the device sometimes fail with `[Errno 65] No route to host` and work a moment later (seen twice on 2026-11-20). `TiinyClient` retries the connect twice (5 s connect timeout, so a device that is off is reported after ~15 s); `TaiGroup` prints any `httpx.TransportError` as `error: can't reach <host>: …`.
- `GET /` needs no auth and returns the server version. `GET /openapi.json` covers only the system/account routes, not models or inference.
- Errors come in several shapes: `{"error": {"message": …}}` (OpenAI style), `{"error": "…", "error_code": …}` (model containers), and `{"detail": …}` (FastAPI). `client._err` flattens all of them.

## Management (`/api/v1/models`)

| Call | Purpose |
|---|---|
| `GET /api/v1/models/` | **Every installed model**, loaded or not: `id`, `display_name`, `type`, `npu_usage`, `status` (`running`/`downloaded`), `input` ("Text,Image,Video"), `thinking` |
| `GET /api/v1/models/running` | Loaded instances with `use_time`, `last_inference_time`, `active_request_count`, internal `port` |
| `GET /api/v1/models/npu/status` | `npu_total` (100), `npu_used`, `npu_available` |
| `POST /api/v1/models/{id}/launch/stream` | Load. SSE stream of `event: progress` then `event: done`; on failure `done` has `success: false`, plus `startup_error` and a `toast.message` |
| `POST /api/v1/models/{id}/stop` | Unload |
| `GET /api/v1/models/online_models` | The Tiiny store: a list of `{name, fullname (= id), type, desc, …}`. Store names can differ from ids (`Qwen3-VoiceClone-1.7B` = `Qwen/Qwen3-TTS-12Hz-1.7B-Base`) |
| `POST /api/v1/models/{id}/download/stream` | Download from the store (`tai download`). Not in `/openapi.json`; found in the official CLI's binary. SSE: `init` (`result.message`), `progress` every ~1 s (`status` downloading → downloaded, `progress` %, `stage` downloading / loading_image, `downloaded_bytes`/`total_bytes`, `speed_human`, `error`), then `done`. Kokoro-82M (235 MB): 17 s. Also in the binary, not tried: `/pause_download`, `/api/v1/models/storage` (per-model disk use) |
| `GET /api/v1/models/{id}/update` | Update check for an installed model: `{need_update, local_version, cloud_version, update_title, update_desc, disk_ok, required_bytes, available_bytes}` |
| `POST /api/v1/models/{id}/update` | Update (`tai update`): the device deletes its copy and starts downloading the store's version (`{message, delete_result, download_result}`); follow it with `download/stream`. Kokoro-82M 20261029 → 20261119 took 6 min (2026-11-20; stages downloading → verifying → loading_image). Not tried on a loaded model: `tai update` refuses those |
| `DELETE /api/v1/models/{id}` | Delete from disk (`tai rm`), JSON body `{model_id}` as the TiinyOS app sends it. An unknown id gives 200 "already deleted". Only that case was run live; `tai rm` refuses a loaded model |
| `GET /api/v1/models/?including_downloading=true` | The catalog including models being downloaded (`status: downloading`, `progress` %); `tai status` lists those |
| `GET /api/v1/sys/status` | `cpu {total_percent, per_core_percent[12]}`, `memory {used_bytes, total_bytes, usage_percent}`, `gpu {utilization_percent}` ("synthetic"), `npus[0] {utilization_percent, memory_used_mb, memory_total_mb}`, `disk`. `total_percent` disagrees with the per-core figures (0.0 next to cores at ~40%), so `tai top` graphs the per-core mean. `memory_total_mb` varies between calls (12372, then ~9400) |

Model updates (2026-11-20): each row of `GET /api/v1/models/` has `need_update` (true when the store has a newer version) and `version_label` (the installed version, e.g. `20261013`); `tai models` shows them as the Version column with `↑`. The same model's row in `online_models` has the available `version_label` (e.g. `20261119`). `update_title`/`update_desc` are also set on up-to-date models, so they don't mark an update. `version` (an older number), `udpate_time` (sic) and `build_id` are not used. `download/stream` on an installed model answers "already downloaded" and changes nothing; updating is `POST …/update` (above). These routes come from the TiinyOS desktop app's code (`/Applications/TiinyOS.app/Contents/Resources/app.asar`).

Model ids contain a slash (`Qwen/Qwen3-Coder-Next`), and the slash goes straight into the path.

## Inference (`/v1`): only *loaded* models answer

`GET /v1/models` lists only loaded models. Calling one that isn't loaded returns 404 `model_not_found`.

| Task | Call | Notes |
|---|---|---|
| chat / vision | `POST /v1/chat/completions` | OpenAI format, SSE streaming. Images go in as `image_url` data URLs. Reasoning streams in `delta.reasoning_content`. Thinking is toggled with `chat_template_kwargs: {enable_thinking: bool}`; `reasoning_effort` was ignored on the models tested (2026-11); TiinyOS 1.1.1 sends it with `thinking_enabled: true` for models whose catalog lists `reasoning_levels` or `thinking.levels`, so `--effort` (ask, chat) is accepted only for those (`Model.efforts`) and refused otherwise. The last chunk has `usage` + llama.cpp `timings` (no `stream_options` needed). With `return_progress: true`, chunks carry `prompt_progress {total, cache, processed, time_ms}` every 1–4 s while the prompt is read (checked on Qwen3.8; ~475 tok/s, so 24K uncached tokens = 52 s of silence). The prompt cache is reused between requests that share a prefix |
| embeddings | `POST /v1/embeddings` | OpenAI format; Qwen3-Embedding returns 1024 dims |
| image | `POST /v1/images/generations` | OpenAI format, returns `b64_json`, `size: "WxH"`. Also takes `seed`, `steps`, `guidance_scale`, `negative_prompt`. The seed used is not returned, so `tai image` always sends one (random by default) and prints it. `POST /v1/image/generate` returns raw PNG bytes instead. `tai image` without `-i` first tries `POST /v1/image/generate/stream` (TiinyOS 1.1.1, `src/tai/imagegen.py`; checked live 2026-11-29 with HiDream and Z-Image-Turbo: `start` → `completed` with the picture → `end`, step frames only with `stream_return_steps`, which HiDream refuses and which made Z-Image 7.9 → 19.6 s) and falls back to this route on HTTP 400/404/405/422 |
| tts | `POST /v1/synthesize` `{model, text, config?}` | Returns JSON `{audio_data: base64 WAV 24 kHz mono, duration, …}`. Voice design goes in as `config: {instruct: "female, british accent"}`; a top-level `instruct` is rejected. **`/v1/audio/speech` returns 500 "upstream TTS model failed" for OmniVoice, so don't use it.** Valid instruct words: `male/female`, age groups, `low/high pitch`, `whisper`, accents |
| asr | `POST /v1/audio/transcriptions` | multipart `model`, `file`, optional `language`; returns `{text}` |
| video | `POST /v1/videos` → `GET /v1/videos/{id}` → `GET /v1/videos/{id}/content` | MiniMax-H3-Turbo. OpenAI-style job; see "Video" below |
| music | `POST /v1/music/generate/wav` (loops) · `POST /v1/music/generate[/preview\|/resume]` (songs) | Foundation-1 loops; YuE2, AceStep, SongGeneration songs. See "Music" below; not run live yet |
| 3d | `/v1/3d/*` | The gateway maps this onto the TRELLIS container's `/v1/*`. Multi-stage pipeline: shape → texture → (simplify) → export, polled per task. Any 5xx during polling (e.g. 504) is transient |

### Asking a model for its options (`tai info`)

Only some models describe themselves, and only while loaded (checked 2026-11-09). `src/tai/info.py` maps task → endpoint:

- chat and TTS: `GET /v1/capabilities?model=<id>`. Chat gives modalities, `supported`, `thinking` (no sampling params; those are plain OpenAI fields). OmniVoice gives `capabilities`, `duration` limits, `instruct_list` and `instruct_exclusive_groups` (pick at most one per group).
- 3D: `GET /v1/3d/capabilities` (`?model=` when two 3D models are loaded): stages, qualities, inputs and params per stage, `stage_specs`.
- Image, ASR, embedding: none. `/v1/capabilities` answers 400 "Model … does not support tts", so `tai info` doesn't call it for them. Not loaded → 404 "is not loaded".
- Music: `GET /v1/music/info?model=<id>` (`service_name`, `config_schema`, `default_config`, per-task `defaults`; Tiiny Studio, unchecked).
- Video: `GET /v1/video/info?model=<id>` (canvases, step options, fps, keyframes, audio).

`tai info` asks before loading a model to query it (`-y` loads, `--no-load` never does).

**VoxCPM2** (`openbmb/VoxCPM2`, 7%, 2026-11-16): Swedish and 29 more languages with no language tag, 48 kHz output, cloning with `ref_audio` and optional `ref_text` (clip only drifted on one phrase, with the transcript it was right), ~2.5 s per sentence. `support_instruct: false`. Of the installed models, only OmniVoice (`-x language=sv`, no cloning) and VoxCPM2 speak Swedish.

**Qwen3-ASR on 48 kHz WAV returns nothing or invented text** (e.g. English for a Swedish clip); the same audio at 16 kHz (`afconvert -f WAVE -d LEI16@16000 in.wav out.wav`) transcribes correctly. 24 kHz (OmniVoice) was fine. `tai asr` sends the file as is.

Voice cloning (2026-11-16, `tai tts --clone FILE [--clone-text WORDS]`): `config.ref_audio` = base64 of a WAV (a data URI works too) on `/v1/synthesize`. **Qwen3-VoiceClone-1.7B** (`Qwen/Qwen3-TTS-12Hz-1.7B-Base`, 5%) needs `ref_text` too (500 "voice_clone requires ref_audio and ref_text"; 400 "custom_voice is not supported" without any reference); ~2 s for a short line. **VibeVoice-1.5B** (8%) refuses `ref_text` (400 "VibeVoice uses ref_audio without a reference transcript"). `Model.clones` = catalog "Voice Clone" minus `CLONE_REFUSED` (OmniVoice, below); `--clone` without `-m` picks such a model, a loaded one first, and drops `instruct`.

OmniVoice voice cloning (2026-11-16): the catalog lists "Voice Clone", but the device refuses it. `/v1/capabilities` says `support_voice_clone: false` (`support_custom_voice: true`). `config.ref_audio` + `ref_text` → 400 "voice_clone is not supported by the loaded TTS model"; `prompt_audio` → 400 "OmniVoice server supports text and instruct without reference audio or history"; other key names are silently ignored (same audio). Only voice design (`instruct`) works. Check again after a device update.

OmniVoice language: `config.language` on `/v1/synthesize` (`tai tts -x language=sv`); `auto` is the same as leaving it out. Output is deterministic for the same text and config, so audio hashes compare settings: `sv` and `en` change the audio. Unknown codes (`nonsense-xx`) are accepted silently and change it too, so check against `supported_languages` (647 codes) yourself.

`-x KEY=VALUE` (`src/tai/options.py`: `extra_option`, `parse_extras`, `merge`) is the generic way to reach fields like these; each command decides where they go (body, TTS `config`, ASR form fields) and they're deep-merged over tai's own, so `-x` wins.

### 3D pipeline details

Implemented in `src/tai/mesh.py`: `Mesh3D.generate` runs the stages, `run` submits and polls one stage (retrying gateway 5xx), and `StageResult.ref` builds input references.

- `POST /v1/3d/tasks` (form fields): `stage`, `image` (file), `params` (JSON string), `input_refs` (JSON string of `{input_name: {task_id, artifact_id}}`).
- `GET /v1/3d/tasks/{id}` → `data.status` (`queued`/`running`/`completed`/`failed`), `progress`, `message`; when completed, `result.output.artifacts[]`, each with `artifact_id`, `artifact_type` and `filename`.
- `GET /v1/3d/tasks/{id}/artifacts/{artifact_id}` downloads an artifact. `GET /v1/3d/capabilities` lists the stages and their params. TRELLIS rejects params a stage doesn't list in `stage_specs[stage]` (`params` keys + `controls`), so `tai 3d` filters `inference_quality`/`seed` per stage (`MeshOptions.controls_for`).
- Inputs per stage: shape takes `image`; texture and simplify take `shape_artifact`; export takes `shape_artifact` + `material_artifact` (texture's output), optionally `geometry_artifact` (simplify's output), and returns `mesh_glb`.
- Rough timings: shape ≈ 4 min, texture ≈ 2 min, export ≈ 8 min (`inference_quality: fast`: shape 2:30, texture 1:14, export 4:34, 8m22s in all, 2026-11-08). An unsimplified GLB is about 120 MB. With simplify (`target_faces: 200000`, ≈ 25 s) export drops to ≈ 25 s and the GLB to about 16 MB. Simplify outputs an artifact of type `geometry…`.

### Video (`tai video`, `src/tai/video.py`)

MiniMax-H3-Turbo (type Text-to-Video, 49% NPU, text or a start image → MP4 with AAC audio). From the community notes (tested there on 0.1.38) and our own run:

- `POST /v1/videos` JSON `{model, prompt, size: "WxH", seconds: "2" (a string), steps, seed, image}`; `image` is a start frame as a data URL. Answers `{id, status: queued}`.
- Poll `GET /v1/videos/{id}`: `status` queued → in_progress → completed / failed, `progress` 0-100, `error {code, message}`. `GET …/content` is the MP4.
- `/v1/video/info` (checked 2026-11-09): `canvases` is a list of `{width, height}` objects (not "WxH" strings, as the notes suggested; `video.sizes` converts), `step_options` 4-8, `default_steps` 7, `fps` 24, `max_keyframes` 2, `audio {channels: 2, sample_rate: 32000}`, and `default_guidance_scale` / `default_shift` (-1 = the model's own; untested as request fields, try `-x`).
- The model is compiled for fixed shapes: only the sizes in `canvases` (1344x768, 768x1344, 832x480, 480x832) and at most 7 s. The submit accepts anything and the job fails later, so `VideoOptions.problems` checks `seconds` before loading and size/steps against `/v1/video/info` after.
- Times: 2 s at 832x480 with 4 steps ≈ 7 min (7m17s on ours, 2026-11-09: a 2.37 s clip, H.264 24 fps + 32 kHz stereo AAC); 5 s at 1344x768 ≈ 32 min. **The gateway fails a job after 1 hour** (`GENERATION_TIMEOUT`) but the NPU keeps rendering; `DELETE /v1/videos/{id}` doesn't stop it, unloading the model does (slowly, and the next launch may answer 409 `cleanup_failed`: just retry). Ctrl-C in `tai video` says so.
- tai always sends a seed (random unless `--seed`) and prints it, as for images.

### Music (`tai music`, `src/tai/music.py`)

From Tiiny Studio's code (`rust/studio-core/src/media/music.rs`, read 2026-11-22); **not yet run on our device**, so check these when it first runs.
- Loop models (Foundation-1, by id): `POST /v1/music/generate/wav {model, prompt, config {seconds_total, steps, cfg_scale, seed}}` answers with the WAV bytes.
- Song models: `config {caption, lyrics, generation_type: mixed|bgm|…, seconds_total, seed, steps, temperature, top_k, top_p, reference_audio_base64}`; AceStep's own settings go nested in `config.ace_step {bpm, key_scale, time_signature, vocal_language, negative_prompt}` (at the top level: "Extra inputs are not permitted"). Answer: `{success, audio_data (base64 WAV), session_id}`, sometimes `audio_outputs {name: base64}` stems (tai ignores them).
- YuE2 and AceStep: one plain `POST /v1/music/generate` writes the whole song at `seconds_total` (no preview/resume: "preview generation is not implemented"). YuE2 only makes the full mix: `generation_type` must be `mixed`, so lyrics are required.
- SongGeneration (`service_name` starts with `SongGeneration`): the gateway's plain `/generate` fails ("Session not found", 0.1.35), so `/generate/preview` with `preview_seconds` = the length (default 60); from 240 s an 8-second preview, then `/generate/resume {session_id}` renders the full arrangement (`/resume` ignores `seconds_total`). Tiiny Studio uses the model's own port directly over Wi-Fi instead; tai doesn't.
- A song takes many minutes; a quiet connection can drop before the answer comes. `GET /v1/music/sessions` lists `{session_id, model_id, status, created_at, progress}`, and `GET /v1/music/sessions/{id}/download?format=mp3` gives the finished song, so `MusicJob` waits there (every 30 s, up to 1 h) after a dropped answer. `-o x.mp3` downloads the session's MP3 too.

## Rediscovering the API

Each loaded model runs in a container whose port shows up in `/api/v1/models/running`. Those ports are reachable on the LAN without auth, and `GET http://<ip>:<port>/` or `/openapi.json` usually lists that container's real routes. Use them to discover endpoints, but call through the gateway in code. Strings in the official `tiiny` binary (`~/.local/tiiny/bin/tiiny-cli-*`) also reveal route templates.
