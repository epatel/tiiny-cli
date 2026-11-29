"""Model catalog: name resolution, task mapping and NPU swap planning.

The device only serves *loaded* models, and loaded models share an NPU budget
(npu_total, 100). Each model has a fixed ``npu_usage``. To use a model that
doesn't fit we unload the idle models that free the least NPU while still making
room (ties: fewer models, then least recently used), never one with active requests. See cards/npu-swapping.md.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from itertools import combinations

# Device "type" strings -> tai task names.
TASK_BY_TYPE = {
    "Text Generation": "chat",
    "Image-Text-to-Text": "chat",
    "Text-to-Image": "image",
    "Image-to-Image": "image",  # the TiinyOS app's name for an imported image-editing model
    "Text-to-Speech": "tts",
    "ASR": "asr",
    "Text Embedding": "embed",
    "Image-to-3D": "3d",
    "Text-to-Video": "video",
    "Music Generation": "music",
}

LOADED = ("running",)
LOADING = ("pending", "starting", "loading", "launching")


CLONE_REFUSED = {"k2-fsa/OmniVoice"}  # catalog says Voice Clone, the device refuses it


@dataclass
class Model:
    id: str
    name: str
    type: str
    npu: int
    status: str
    inputs: list[str] = field(default_factory=list)
    thinking: dict = field(default_factory=dict)
    supported: list[str] = field(default_factory=list)  # e.g. ["Tool Use", "Reasoning"]
    last_used: float = 0.0  # from running instances (use_time); 0 if unknown
    active: int = 0  # active_request_count
    context: int = 0  # context_window in tokens (chat and embedding models); 0 if not reported
    size: int = 0  # total_size: bytes on disk; 0 if not reported
    params: str = ""  # e.g. "35B", as the catalog gives it
    version: str = ""  # version_label of the installed copy, e.g. "20261013"
    update: bool = False  # need_update: the store has a newer version
    efforts: list[str] = field(default_factory=list)  # reasoning_effort levels the catalog lists (TiinyOS 1.1.1)

    @property
    def task(self) -> str:
        return TASK_BY_TYPE.get(self.type, self.type.lower())

    @property
    def loaded(self) -> bool:
        return self.status in LOADED

    @property
    def idle(self) -> bool:
        """Loaded and serving no requests, so safe to unload."""
        return self.loaded and self.active == 0

    @property
    def tools(self) -> bool:
        return "Tool Use" in self.supported

    @property
    def clones(self) -> bool:
        """Can clone a voice from a recording. OmniVoice's catalog row says so, but the device
        refuses it ("voice_clone is not supported by the loaded TTS model", 2026-11-16)."""
        return "Voice Clone" in self.supported and self.id not in CLONE_REFUSED

    @property
    def vision(self) -> bool:
        return "Image" in self.inputs

    @property
    def edits(self) -> bool:
        """Says it takes pictures in (an image model that can edit). Unverified: no edit model seen yet."""
        return self.vision or self.type == "Image-to-Image"

    @classmethod
    def from_api(cls, d: dict) -> Model:
        return cls(
            id=d["id"],
            name=d.get("display_name") or d.get("name") or d["id"].split("/")[-1],
            type=d.get("type", ""),
            npu=_count(d, "npu_usage"),
            status=d.get("status", ""),
            inputs=[s.strip() for s in (d.get("input") or "").split(",") if s.strip()],
            thinking=d.get("thinking") or {},
            supported=list(d.get("supported") or []),
            context=_count(d, "context_window"),
            size=_count(d, "total_size"),
            params=_text(d, "params"),
            version=_text(d, "version_label"),
            update=bool(d.get("need_update")),
            efforts=_efforts(d),
        )


def _efforts(d: Mapping) -> list[str]:
    """Reasoning effort levels: the catalog's ``reasoning_levels``, else ``thinking.levels``."""
    levels = d.get("reasoning_levels") or (d.get("thinking") or {}).get("levels") or []
    return [str(x) for x in levels] if isinstance(levels, list) else []


def _text(d: Mapping, key: str) -> str:
    """A catalog field as text; '' when missing or null."""
    return str(d.get(key) or "")


def _count(d: Mapping, key: str) -> int:
    """A numeric catalog field; 0 when missing or null."""
    return int(d.get(key) or 0)


def short_tokens(n: int) -> str:
    """A token count for a narrow column: 900 -> 900, 1234 -> 1.2K, 131072 -> 131K."""
    if n < 1000:
        return str(n)
    return f"{n / 1000:.1f}K" if n < 10_000 else f"{n // 1000}K"


def gigabytes(n: int | None) -> str:
    """Bytes as GB for a narrow column: 17733116453 -> 17.7 GB; 0 or None (not reported) -> ''."""
    return f"{n / 1e9:.1f} GB" if n else ""


def fit_columns(widths: list[int], drop_order: list[int], room: int) -> set[int]:
    """Which columns to show in ``room`` cells: drop columns in ``drop_order`` until the rest fit.
    ``widths`` are the columns' widest cells; each column also takes 2 cells of padding."""
    shown = set(range(len(widths)))
    for i in drop_order:
        if sum(widths[j] + 2 for j in shown) <= room:
            break
        shown.discard(i)
    return shown


SORTS = ("size", "name")


def in_list_order(models: list[Model], by: str = "size") -> list[Model]:
    """Grouped by type, then smallest first (``by="size"``) or by name."""
    within = (lambda m: (m.size, m.name.lower())) if by == "size" else (lambda m: m.name.lower())
    return sorted(models, key=lambda m: (m.type, within(m)))


class ResolveError(LookupError):
    pass


def build_catalog(models_json: list[dict], running_json: dict | None = None) -> list[Model]:
    models = [Model.from_api(d) for d in models_json]
    if running_json:
        inst = {i["model_id"]: i for i in running_json.get("instances", {}).get("running", [])}
        for m in models:
            i = inst.get(m.id)
            if i:
                m.status = i.get("status", m.status)
                m.last_used = float(i.get("last_inference_time") or i.get("use_time") or 0)
                m.active = int(i.get("active_request_count") or 0)
    return models


def resolve(models: list[Model], query: str | None, task: str | None = None,
            default: str | None = None) -> Model:
    """Find a model by full id, display name, or unique case-insensitive substring.

    With no query: use ``default`` (a stored per-task preference) if given, else
    prefer a loaded model for ``task``, else the one with the smallest NPU cost.
    """
    pool = [m for m in models if task is None or m.task == task]
    query = query or default
    if not query:
        return _pick_default(pool, task)
    model = _match(models, query, pool)
    if task and model.task != task:
        raise ResolveError(f"{model.name} is a {model.type} model, not usable for '{task}'.")
    return model


def _pick_default(pool: list[Model], task: str | None) -> Model:
    if not pool:
        raise ResolveError(f"No installed model can do '{task}'.")
    loaded = [m for m in pool if m.loaded]
    return min(loaded or pool, key=lambda m: m.npu)


def match_store(store: list[dict], query: str) -> dict:
    """The store entry (``online_models``) for ``query``: full id, name, or a unique substring of
    either (store names can differ from ids: Qwen3-VoiceClone-1.7B is Qwen/Qwen3-TTS-12Hz-1.7B-Base)."""
    models = [Model(d["fullname"], d.get("name") or d["fullname"], d.get("type", ""), 0, "") for d in store]
    hit = _match(models, query, models, "In the store")
    return next(d for d in store if d["fullname"] == hit.id)


def _match(models: list[Model], query: str, pool: list[Model], listed: str = "Installed") -> Model:
    """Try exact id, then exact name, then id substring, then name substring; the first unique hit wins."""
    q = query.lower()
    rules = (
        lambda m: m.id.lower() == q,
        lambda m: m.name.lower() == q,
        lambda m: q in m.id.lower(),
        lambda m: q in m.name.lower(),  # names can differ from ids (Qwen3-VoiceClone-1.7B)
    )
    for rule in rules:
        hits = [m for m in models if rule(m)]
        if len(hits) > 1:
            raise ResolveError(f"'{query}' is ambiguous: {', '.join(h.name for h in hits)}")
        if hits:
            return hits[0]
    names = ", ".join(m.name for m in pool or models)
    raise ResolveError(f"No model matches '{query}'. {listed}: {names}")


@dataclass
class SwapPlan:
    target: Model
    unload: list[Model]
    free_before: int


def plan_swap(models: list[Model], target: Model, total: int = 100) -> SwapPlan:
    """Decide which loaded models to unload so ``target`` fits in the NPU budget."""
    free = total - sum(m.npu for m in models if m.loaded or m.status in LOADING)
    if target.loaded:
        return SwapPlan(target, [], free)
    if target.npu > total:
        raise ResolveError(f"{target.name} needs {target.npu}% NPU, more than the device has.")
    victims = _cheapest_victims(models, target, free)
    if free + sum(m.npu for m in victims) < target.npu:
        raise ResolveError(_cannot_free_message(models, target))
    return SwapPlan(target, victims, free)


MAX_EXACT = 16  # idle models searched exhaustively; beyond that, greedy smallest-first


def _cheapest_victims(models: list[Model], target: Model, free: int) -> list[Model]:
    """Idle models whose unloading frees the least NPU while making ``target`` fit.

    Keeping big, expensive-to-reload models loaded matters more than recency, so
    cost is the NPU freed; ties prefer fewer models, then the least recently used.
    """
    need = target.npu - free
    if need <= 0:
        return []
    idle = sorted((m for m in models if m.idle and m.id != target.id), key=lambda m: m.last_used)
    return _greedy_victims(idle, need) if len(idle) > MAX_EXACT else _exact_victims(idle, need)


def _exact_victims(idle: list[Model], need: int) -> list[Model]:
    """Try every combination (the device holds a handful of models)."""
    subsets = (c for size in range(1, len(idle) + 1) for c in combinations(idle, size))
    feasible = (c for c in subsets if sum(m.npu for m in c) >= need)
    return list(min(feasible, key=_swap_cost, default=()))


def _swap_cost(combo: tuple[Model, ...]) -> tuple:
    return sum(m.npu for m in combo), len(combo), max(m.last_used for m in combo)


def _greedy_victims(idle: list[Model], need: int) -> list[Model]:
    victims: list[Model] = []
    for m in sorted(idle, key=lambda m: (m.npu, m.last_used)):
        if need <= 0:
            break
        victims.append(m)
        need -= m.npu
    return victims


def _cannot_free_message(models: list[Model], target: Model) -> str:
    busy = ", ".join(m.name for m in models if m.loaded and m.active)
    return f"Cannot free {target.npu}% NPU for {target.name}" + (f"; busy models: {busy}" if busy else "")
