"""tai top: parsing the device's answers, the drawing (Unicode and ASCII), polling and keys (no curses, no device)."""

from tai.top import ASCII, UNICODE, Box, Poller, Readings, Sample, View, _meters, bar, graph, handle_key, parse, render

STATUS = {"cpu": {"total_percent": 14.7, "per_core_percent": [100.0, 40.9, 0.0, 35.0]},
          "memory": {"used_bytes": 14772576256, "total_bytes": 33342308352, "usage_percent": 44.31},
          "gpu": {"name": "GPU-0 (synthetic)", "utilization_percent": 27.65},
          "npus": [{"name": "NPU-0", "utilization_percent": 99.19, "memory_used_mb": 7835, "memory_total_mb": 12372}],
          "disk": {"total_bytes": 921123848192, "used_bytes": 301382225920}}
NPU = {"npu_total": 100, "npu_used": 52, "npu_available": 48}
RUNNING = {"instances": {"running": [{"model_id": "Qwen/Qwen3.8-27B", "display_name": "Qwen3.8-27B", "npu_usage": 52,
                                      "active_request_count": 1, "last_inference_time": 1000}]}}


def sample(now=1030.0):
    return parse(Readings(STATUS, NPU, RUNNING), now)


def test_parse_reads_every_field():
    s = sample()
    assert (s.npu, s.gpu, s.budget, len(s.cores)) == (99.19, 27.65, 52, 4)
    assert round(s.cpu, 2) == 43.98  # the mean of the cores: the device's total_percent is unreliable
    assert round(s.npu_mem) == 63 and round(s.disk) == 33
    assert s.models[0].name == "Qwen3.8-27B" and s.models[0].active == 1 and s.models[0].idle == 30


def test_npu_temperature_and_power_show_only_when_the_device_reports_them():
    hot = parse(Readings(STATUS, NPU, RUNNING, {"temp_c": 54.4, "power_w": 31.2}), 1030.0)
    assert (hot.temp, hot.power) == (54.4, 31.2)
    assert "NPU  99.2%  54°C  31 W" in "\n".join(render(View([hot], "x"), Box(80, 30)))
    lines = render(View([hot], "x", glyphs=ASCII), Box(80, 30))
    assert "NPU  99.2%  54 C  31 W" in "\n".join(lines) and all(ln.isascii() for ln in lines)
    silent = parse(Readings(STATUS, NPU, RUNNING, {"temp_c": None, "power_w": None}), 1030.0)  # our device
    text = "\n".join(render(View([silent], "x"), Box(80, 30)))
    assert "NPU  99.2% ─" in text and "°C" not in text and " W" not in text


def test_npu_load_and_memory_come_from_the_chip_when_it_reports_them():
    s = parse(Readings(STATUS, NPU, RUNNING, {"util_percent": 0.0, "mem_used_mb": 39378.0, "mem_total_mb": 49024.0}), 1030.0)
    assert (s.npu, s.npu_mem_used, s.npu_mem_total) == (0.0, 39378, 49024)  # not /sys/status's 99.19, 7835, 12372
    partial = parse(Readings(STATUS, NPU, RUNNING, {"util_percent": 100.0}), 1030.0)
    assert (partial.npu, partial.npu_mem_used) == (100.0, 7835)


def test_parse_tolerates_missing_fields():
    s = parse(Readings({}, {}, {}), 0)
    assert s.npu == 0 and s.npu_mem == 0 and s.models == []


def test_bar():
    assert bar(50, 10) == "█████░░░░░"
    assert bar(55, 10) == "█████▌░░░░"  # 5.5 cells: a half block
    assert bar(99.9, 10) == "██████████" and bar(150, 4) == "████" and bar(-5, 4) == "░░░░"
    assert bar(50, 12, ASCII) == "[#####.....]"
    assert bar(150, 7, ASCII) == "[#####]" and bar(-5, 7, ASCII) == "[.....]"


def test_graph_columns_grow_from_the_bottom_newest_right():
    rows = graph([100, 50, 0, 75], Box(5, 4))
    assert rows == [" █   ", " █  █", " ██ █", " ██ █"]
    assert graph([50], Box(1, 3)) == [" ", "▄", "█"]  # 1.5 cells: one full, a half on top
    assert graph([50], Box(1, 3), ASCII) == [" ", ":", "#"]


def test_render_fills_the_screen():
    lines = render(View([sample(), sample()], "direct 10.0.0.2"), Box(80, 30))
    assert len(lines) == 30 and all(len(ln) <= 80 for ln in lines)
    text = "\n".join(lines)
    assert "direct 10.0.0.2" in text and "NPU  99.2%" in text and "CPU  44.0%" in text
    assert "Qwen3.8-27B" in text and "busy x1" in text and "52%" in text


def test_render_ascii_has_no_unicode():
    lines = render(View([sample()], "x", glyphs=ASCII), Box(80, 30))
    assert all(ln.isascii() for ln in lines)


def test_render_small_terminal_and_no_data():
    assert "needs at least" in render(View([]), Box(30, 10))[0]
    lines = render(View([], error="device unreachable: timeout"), Box(80, 20))
    assert "device unreachable" in lines[1]


class FakeClient:
    def __init__(self, fail=False):
        self.fail = fail
        self.storage_reads = 0

    def sys_status(self):
        if self.fail == "status":
            raise OSError("404")
        return STATUS

    def npu(self):
        if self.fail is True:
            raise OSError("no route")
        return NPU

    def running(self):
        return RUNNING

    def npu_hardware(self):
        if self.fail == "chip":
            raise OSError("404")
        if self.fail == "status":  # the device after its 2026-11-28 update
            return {"hm_smi_available": False, "devices": [], "cpu": {"total_percent": 11.4},
                    "memory": {"usage_percent": 15.8}}
        return {"devices": [{"temp_c": 61.0, "power_w": None}]}

    def storage(self):
        self.storage_reads += 1
        return {"total_bytes": 1000, "used_bytes": 250}


def test_poller_keeps_history_and_reports_errors():
    p = Poller(FakeClient(), 1.0)
    p.poll_once()
    p.client = FakeClient(fail=True)
    p.poll_once()
    view = p.view("x")
    assert len(view.samples) == 1 and "no route" in view.error
    assert view.samples[0].temp == 61.0 and view.samples[0].power is None


def test_poller_samples_without_the_chip_route():
    p = Poller(FakeClient(fail="chip"), 1.0)
    p.poll_once()
    assert len(p.samples) == 1 and p.samples[0].temp is None and p.error == ""


def test_poller_samples_without_sys_status():
    fake = FakeClient(fail="status")
    p = Poller(fake, 1.0)
    p.poll_once()
    p.poll_once()
    s = p.samples[-1]
    assert p.error == "" and (s.cpu, s.mem, s.gpu, s.disk, s.budget) == (11.4, 15.8, None, 25.0, 52)
    assert fake.storage_reads == 1  # once a minute
    text = "\n".join(render(p.view("x"), Box(80, 30)))
    assert "15.8%" in text and "0 B / 0 B" not in text
    assert "GPU" not in text and "not reported" not in text  # unreported figures get no empty bar


def test_meters_leave_out_npu_memory_the_device_does_not_report():
    s = Sample(0.0, 5.0, [], 10.0, 0, 0, None, 0.0, 0, 0, 1, 2, 30)
    text = "\n".join(_meters(s, Box(80, 30), UNICODE))
    assert "NPU mem" not in text and "GPU" not in text and "Memory" in text and "Disk" in text


def test_keys():
    p = Poller(FakeClient(), 1.0)
    assert handle_key(p, ord("p")) and p.paused
    handle_key(p, ord("+"))
    assert p.interval == 0.5
    handle_key(p, ord("-"))
    handle_key(p, ord("-"))
    assert p.interval == 2.0
    assert handle_key(p, -1) and not handle_key(p, ord("q"))


def test_tai_top_command_runs_the_monitor_with_the_app_client(monkeypatch):
    from click.testing import CliRunner

    from tai import cli as cli_mod, top as top_mod

    seen = {}
    monkeypatch.setattr(top_mod, "run", lambda client, interval, ascii_only: seen.update(i=interval, a=ascii_only))
    monkeypatch.setattr(cli_mod.App, "client", "the-client")
    result = CliRunner().invoke(cli_mod.cli, ["top", "-i", "2", "--ascii"])
    assert result.exit_code == 0, result.output
    assert seen == {"i": 2.0, "a": True}
