"""Streamed image generation: ``POST /v1/image/generate/stream`` (TiinyOS 1.1.1, see cards/tiinyos-app.md).

Not in the device's OpenAPI; read from the TiinyOS app's chat code. Checked live 2026-11-29: events
``start`` (``total_steps``), ``completed`` (the picture, ``step == total_steps``), ``end``; errors come as
an ``error`` event in a 200 answer. Per-step frames (``preview``) come only when the body asks for them with
``stream_return_steps: [steps]``: Z-Image-Turbo sends them (and takes ~2.5x longer), HiDream refuses
them. tai doesn't ask, so its step bar only fills at the end. The body names
width and height instead of ``size``; each SSE frame is ``{step, total_steps, image, status}``, where
``image`` is base64 or a data URI (a preview while it works, the picture at the end). The app counts it
done on ``status`` finished/completed, an ``end`` event, or the last step with an image; an ``error``
event or ``status: error`` is a failure.

``tai image`` uses it for text-to-image and falls back to ``/v1/images/generations`` when the device
rejects the route or the body (``FALLBACK``), so a device without it works as before.
"""

from __future__ import annotations

# The device's stream frames are plain JSON fields.
# aihealth: disable=primitive_obsession

import base64
import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass

PATH = "/v1/image/generate/stream"
FALLBACK = {400, 404, 405, 422}  # route missing or body not accepted: use /v1/images/generations
DONE = {"finished", "completed"}

OnStep = Callable[[int, int], None]


class StreamError(RuntimeError):
    """The device reported a failure in the stream, or it ended without a picture."""


def body(model: str, prompt: str, fields: dict) -> dict:
    """The stream request: ``size`` (``WIDTHxHEIGHT``, default 1024x1024) becomes width and height;
    other fields as given."""
    rest = {k: v for k, v in fields.items() if k != "size"}
    width, _, height = str(fields.get("size") or "1024x1024").lower().partition("x")
    return {"model": model, "prompt": prompt, "width": int(width), "height": int(height or width),
            "batch_size": 1, **rest}


def decode(frames: Iterable[tuple[str, str]], on_step: OnStep | None = None) -> bytes:
    """The finished picture from the stream's (event, data) frames; ``on_step(step, total)`` per step."""
    image = None
    for event, data in frames:
        frame = Frame.parse(event, data)
        frame.check()
        image = frame.image or image
        if frame.progress and on_step:
            on_step(*frame.progress)
        if frame.ends(image):
            return _final(image)
    raise StreamError("the image stream ended before the picture was done")


@dataclass(frozen=True)
class Frame:
    """One stream frame: its event name, status (lower case), picture and (step, total_steps)."""
    event: str
    status: str
    fields: dict
    image: bytes | None = None
    progress: tuple[int, int] | None = None

    @classmethod
    def parse(cls, event: str, data: str) -> Frame:
        fields = _json(data)
        step, total = fields.get("step"), fields.get("total_steps")
        counted = isinstance(step, int) and isinstance(total, int)
        return cls(event, str(fields.get("status") or "").lower(), fields or {"message": data},
                   _picture(fields.get("image")), (step, total) if counted and total > 0 else None)

    def check(self) -> None:
        if self.event == "error" or self.status == "error":
            raise StreamError(str(self.fields.get("message") or self.fields.get("error") or self.fields))

    def ends(self, image: bytes | None) -> bool:
        """Done: an ``end`` event, a finished status, or the last step once there is a picture."""
        last_step = self.progress is not None and self.progress[0] >= self.progress[1]
        return self.event == "end" or self.status in DONE or (last_step and image is not None)


def _final(image: bytes | None) -> bytes:
    if image is None:
        raise StreamError("the device finished without a picture")
    return image


def _json(data: str) -> dict:
    try:
        value = json.loads(data)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _picture(value) -> bytes | None:
    if not isinstance(value, str) or not value:
        return None
    return base64.b64decode(value.split(",", 1)[1] if value.startswith("data:") else value)
