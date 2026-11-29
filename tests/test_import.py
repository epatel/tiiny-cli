"""`tai import`: a Hugging Face model onto the device (inspect, then a streamed import)."""

import json

import httpx
import pytest
import respx
from click.testing import CliRunner

import tai.cli as cli_mod
from tai import hfimport
from tai.client import TiinyClient, TiinyError
from tai.config import Settings
from tai.hfimport import HfModel, ImportChoice, ImportOptions, Inspection, event_state

URL = "https://huggingface.co/acme/Tiny-7B"
SUPPORTED = {"data": {
    "status": "supported",
    "model": {"fullname": "acme/Tiny-7B", "params": "7B", "size_bytes": 14_000_000_000, "hf_revision": "abc123"},
    "import_support": {"supported": True, "toolkit_id": "qwen-converter", "toolkit_revision": "3"},
    "hf": {"base_model_ids": ["Qwen/Qwen3-7B"]},
    "model_task": {"label": "Text Generation"},
}}
NEEDS_BASE = {"data": {
    "status": "action_required", "model": {"fullname": "acme/Lora"},
    "import_support": {"supported": False, "status": "action_required", "reason_code": "CONVERTER_BASE_MODEL_MISSING",
                       "required_base_model": {"model_id": "Qwen/Qwen3-7B", "display_name": "Qwen3-7B"}},
}}
UNSUPPORTED = {"data": {"model": {}, "import_support": {"supported": False, "reason_code": "MODEL_FILE_FORMAT_UNSUPPORTED"}}}


def test_model_given_as_org_name_or_url():
    assert HfModel.parse("acme/Tiny-7B") == HfModel(URL)
    assert HfModel.parse(URL + "/").name == "Tiny-7B"
    with pytest.raises(ValueError):
        HfModel.parse("Tiny-7B")


def test_request_is_filled_from_the_inspection_like_the_app():
    body = Inspection.of(SUPPORTED).request(ImportChoice(HfModel(URL), ImportOptions("Tiny", "a test", reasoning=True)))
    assert body == {"base_model_id": "Qwen/Qwen3-7B", "hf_url": URL, "hf_revision": "abc123",
                    "toolkit_id": "qwen-converter", "toolkit_revision": "3", "model_name": "Tiny",
                    "display_name": "Tiny", "model_desc": "a test", "reasoning_enabled": True}


def test_supported_missing_base_model_and_reasons():
    ok, base, no = Inspection.of(SUPPORTED), Inspection.of(NEEDS_BASE), Inspection.of(UNSUPPORTED)
    assert ok.supported and ok.needs_base_model is None and ok.size == 14_000_000_000 and ok.task == "Text Generation"
    assert not base.supported and base.needs_base_model == {"model_id": "Qwen/Qwen3-7B", "display_name": "Qwen3-7B"}
    assert not no.supported and ".safetensors" in no.why_not()


def test_stream_event_states():
    assert event_state("progress", {"status": "downloading", "progress": 40}) == "progress"
    assert event_state("progress", {"status": "failed"}) == "error"
    assert event_state("done", {"success": False}) == "error"
    assert event_state("done", {"success": True, "status": "completed", "stage_name": "complete", "progress": 100}) == "done"


def test_stream_event_states_since_tiinyos_1_1_1():
    assert event_state("progress", {"import_status": "failed"}) == "error"
    assert event_state("snapshot", {"import_status": "canceled"}) == "error"
    assert event_state("done", {"import_id": "imp-1"}) == "done"
    assert event_state("progress", {"import_status": "completed", "progress": 100}) == "done"
    assert event_state("heartbeat", {"import_status": "converting"}) == "progress"


def sse(*events):
    return "".join(f"event: {name}\ndata: {json.dumps(data)}\n\n" for name, data in events)


@respx.mock
def test_client_streams_an_import_until_done():
    route = respx.post("http://dev/api/v1/models/import").mock(return_value=httpx.Response(200, text=sse(
        ("progress", {"status": "downloading", "stage": "download", "progress": 30}),
        ("done", {"success": True, "status": "completed", "stage": "complete", "progress": 100}))))
    events = list(TiinyClient(Settings("dev", "tok")).import_model({"hf_url": URL}))
    assert [e["progress"] for e in events] == [30, 100]
    assert json.loads(route.calls[0].request.content) == {"hf_url": URL}


@respx.mock
def test_client_import_that_ends_without_done_is_an_error():
    respx.post("http://dev/api/v1/models/import").mock(return_value=httpx.Response(200, text=sse(
        ("progress", {"import_status": "converting", "progress": 60}))))
    with pytest.raises(TiinyError, match="before saying it was done"):
        list(TiinyClient(Settings("dev", "tok")).import_model({"hf_url": URL}))


@respx.mock
def test_client_import_errors_are_in_words():
    respx.post("http://dev/api/v1/models/import").mock(return_value=httpx.Response(200, text=sse(
        ("error", {"status": "failed", "error_code": "HF_AUTH_FAILED", "reason_code": "HF_AUTH_FAILED"}))))
    with pytest.raises(TiinyError, match="must be public"):
        list(TiinyClient(Settings("dev", "tok")).import_model({"hf_url": URL}))
    respx.post("http://dev/api/v1/models/import/inspect").mock(return_value=httpx.Response(
        400, json={"detail": {"code": "INVALID_HF_URL", "message": "bad url"}}))
    with pytest.raises(TiinyError, match="Not a Hugging Face model URL"):
        TiinyClient(Settings("dev", "tok")).import_inspect("https://example.com/x")


class FakeClient:
    def __init__(self, inspection):
        self.inspection = inspection
        self.imported: list[dict] = []

    def models(self):
        return [{"id": "q/Coder", "display_name": "Coder", "type": "Text Generation", "npu_usage": 9, "status": "downloaded"}]

    def running(self):
        return {"instances": {"running": []}}

    def import_inspect(self, url):
        return self.inspection

    def import_model(self, request):
        self.imported.append(request)
        yield {"progress": 50, "stage": "convert"}

    def import_toolkits(self):
        return [{"id": "qwen", "display_name": "Qwen converter"}, {"id": "old", "compatibility": {"compatible": False}}]


def run(fake, monkeypatch, *args, input=None):
    monkeypatch.setattr(cli_mod, "TiinyClient", lambda settings: fake)
    monkeypatch.setattr(cli_mod, "load_settings", lambda **kw: Settings("dev", "tok"))
    return CliRunner().invoke(cli_mod.cli, list(args), input=input)


@pytest.fixture(autouse=True)
def home(monkeypatch, tmp_path):
    monkeypatch.setenv("TAI_HOME", str(tmp_path))
    monkeypatch.setenv("COLUMNS", "200")


def test_import_asks_then_streams(monkeypatch):
    fake = FakeClient(SUPPORTED)
    r = run(fake, monkeypatch, "import", "acme/Tiny-7B", "--name", "Tiny", input="y\n")
    assert r.exit_code == 0, r.output
    assert "7B" in r.output and "14.0 GB" in r.output and "Imported Tiny" in r.output
    assert fake.imported[0]["model_name"] == "Tiny" and fake.imported[0]["toolkit_id"] == "qwen-converter"


def test_check_only_and_refusals(monkeypatch):
    fake = FakeClient(SUPPORTED)
    assert run(fake, monkeypatch, "import", "acme/Tiny-7B", "--check").exit_code == 0 and fake.imported == []
    r = run(FakeClient(NEEDS_BASE), monkeypatch, "import", "acme/Lora")
    assert r.exit_code == 1 and "needs Qwen3-7B" in r.output and "tai download Qwen/Qwen3-7B" in r.output
    r = run(FakeClient(UNSUPPORTED), monkeypatch, "import", "acme/Bin")
    assert r.exit_code == 1 and ".safetensors" in r.output
    r = run(fake, monkeypatch, "import", "acme/Coder")
    assert r.exit_code == 1 and "already on the device" in r.output


def test_no_model_lists_usable_converters(monkeypatch):
    r = run(FakeClient(SUPPORTED), monkeypatch, "import")
    assert "Qwen converter" in r.output and "old" not in r.output and "1 converters" in r.output


def test_hf_token_goes_in_the_import_body(monkeypatch):
    fake = FakeClient(SUPPORTED)
    monkeypatch.setenv("HF_TOKEN", "hf_secret")
    assert run(fake, monkeypatch, "import", "acme/Tiny-7B", input="y\n").exit_code == 0
    assert fake.imported[0]["hf_token"] == "hf_secret"
    monkeypatch.delenv("HF_TOKEN")
    run(fake, monkeypatch, "import", "acme/Tiny-7B", "--name", "Other", input="y\n")
    assert "hf_token" not in fake.imported[1]


CATALOG = [
    {"id": "q/Coder", "display_name": "Coder", "status": "downloaded"},
    {"id": "me/Tiny", "display_name": "Tiny", "import_id": "imp-1", "import_status": "running",
     "stage_name": "converting", "progress": 40},
    {"id": "me/Old", "display_name": "Old", "import_metadata": {"import_id": "imp-0", "import_status": "completed"}},
    {"id": "me/Gone", "display_name": "Gone", "import_metadata": {"import_id": "imp-2", "status": "failed"}},
]


def test_import_jobs_from_the_catalog():
    jobs = hfimport.import_jobs(CATALOG)
    assert [(j.id, j.name, j.status) for j in jobs] == [("imp-1", "Tiny", "running"), ("imp-2", "Gone", "failed")]
    assert hfimport.find_job(jobs, "tiny").id == "imp-1" and hfimport.find_job(jobs, "imp-2").name == "Gone"
    with pytest.raises(ValueError, match="Tiny \\(imp-1\\)"):
        hfimport.find_job(jobs, "Old")


class JobClient(FakeClient):
    def __init__(self):
        super().__init__(SUPPORTED)
        self.controls: list[tuple[str, str]] = []

    def import_jobs(self):
        return hfimport.import_jobs(CATALOG)

    def import_control(self, job_id, action):
        self.controls.append((job_id, action))
        return {"success": True}

    def import_events(self, job_id):
        self.controls.append((job_id, "follow"))
        yield {"progress": 100, "import_status": "completed"}


def test_imports_lists_and_controls_jobs(monkeypatch):
    fake = JobClient()
    r = run(fake, monkeypatch, "imports")
    assert "Tiny" in r.output and "converting" in r.output and "40%" in r.output and "Old" not in r.output
    assert run(fake, monkeypatch, "imports", "cancel", "Tiny").exit_code == 0
    assert run(fake, monkeypatch, "imports", "follow", "imp-2").exit_code == 0
    assert fake.controls == [("imp-1", "cancel"), ("imp-2", "follow")]
    r = run(fake, monkeypatch, "imports", "pause", "nobody")
    assert r.exit_code == 2 and "imports in progress" in r.output


@respx.mock
def test_client_controls_and_follows_an_import():
    route = respx.post("http://dev/api/v1/models/import/imp-1/pause").mock(return_value=httpx.Response(200, json={}))
    respx.get("http://dev/api/v1/models/import/imp-1/events").mock(return_value=httpx.Response(200, text=sse(
        ("snapshot", {"import_id": "imp-1", "import_status": "converting", "progress": 70}),
        ("done", {"import_id": "imp-1"}))))
    client = TiinyClient(Settings("dev", "tok"))
    client.import_control("imp-1", "pause")
    assert route.called
    assert [e.get("progress") for e in client.import_events("imp-1")] == [70, None]
