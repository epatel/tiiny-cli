import base64
import json

import httpx
import pytest
import respx

from tai import imagegen
from tai.client import TiinyClient, TiinyError
from tai.config import Settings

BASE = "http://tiiny.test"
PNG = base64.b64encode(b"\x89PNG").decode()
PREVIEW = base64.b64encode(b"preview").decode()


def frames(*items):
    return [(event, json.dumps(data)) for event, data in items]


def test_body_splits_size_and_keeps_fields():
    assert imagegen.body("m", "cat", {"size": "768x512", "seed": 3, "steps": 8}) == {
        "model": "m", "prompt": "cat", "width": 768, "height": 512, "batch_size": 1, "seed": 3, "steps": 8}


def test_decode_reports_steps_and_returns_the_last_picture():
    steps = []
    image = imagegen.decode(frames(
        ("message", {"step": 1, "total_steps": 3}),
        ("message", {"step": 2, "total_steps": 3, "image": PREVIEW}),
        ("message", {"step": 3, "total_steps": 3, "image": f"data:image/png;base64,{PNG}", "status": "completed"}),
    ), lambda step, total: steps.append((step, total)))
    assert image == b"\x89PNG" and steps == [(1, 3), (2, 3), (3, 3)]


def test_decode_done_on_end_event_or_last_step_with_a_picture():
    assert imagegen.decode(frames(("message", {"image": PNG}), ("end", {}))) == b"\x89PNG"
    assert imagegen.decode(frames(("message", {"step": 4, "total_steps": 4, "image": PNG}))) == b"\x89PNG"


def test_decode_failures():
    with pytest.raises(imagegen.StreamError, match="out of memory"):
        imagegen.decode(frames(("message", {"status": "error", "message": "out of memory"})))
    with pytest.raises(imagegen.StreamError, match="without a picture"):
        imagegen.decode(frames(("message", {"status": "finished"})))
    with pytest.raises(imagegen.StreamError, match="ended before"):
        imagegen.decode(frames(("message", {"step": 1, "total_steps": 9, "image": PREVIEW})))


def sse(*items):
    return "".join(f"event: {e}\ndata: {json.dumps(d)}\n\n" for e, d in items)


@respx.mock
def test_client_streams_an_image():
    route = respx.post(f"{BASE}{imagegen.PATH}").mock(return_value=httpx.Response(200, text=sse(
        ("message", {"step": 9, "total_steps": 9, "image": PNG, "status": "finished"}))))
    client = TiinyClient(Settings(device="tiiny.test", token="tok"))
    assert client.image_stream("m", "cat", {"size": "512x512", "seed": 1}) == b"\x89PNG"
    assert json.loads(route.calls[0].request.content)["width"] == 512


@respx.mock
def test_client_falls_back_when_the_device_has_no_stream_route():
    respx.post(f"{BASE}{imagegen.PATH}").mock(return_value=httpx.Response(404, json={"detail": "Not Found"}))
    old = respx.post(f"{BASE}/v1/images/generations").mock(return_value=httpx.Response(
        200, json={"data": [{"b64_json": PNG}]}))
    client = TiinyClient(Settings(device="tiiny.test", token="tok"))
    assert client.image_stream("m", "cat", {"size": "512x512", "seed": 1}) == b"\x89PNG"
    assert json.loads(old.calls[0].request.content)["size"] == "512x512"


@respx.mock
def test_client_does_not_fall_back_on_a_generation_failure():
    respx.post(f"{BASE}{imagegen.PATH}").mock(return_value=httpx.Response(200, text=sse(
        ("error", {"message": "model not loaded"}))))
    old = respx.post(f"{BASE}/v1/images/generations")
    with pytest.raises(TiinyError, match="model not loaded"):
        TiinyClient(Settings(device="tiiny.test", token="tok")).image_stream("m", "cat", {})
    assert not old.called
