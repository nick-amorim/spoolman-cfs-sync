import asyncio
import threading
from io import BytesIO

import pytest
import main as m


class Response(BytesIO):
    def __init__(self, data, status=206, content_range="bytes 3-5/6"):
        super().__init__(data)
        self.status = status
        self.headers = {"Content-Range": content_range}
        self.read_sizes = []

    def read(self, size=-1):
        self.read_sizes.append(size)
        return super().read(size)


def test_partial_response_validated(monkeypatch):
    monkeypatch.setattr(m, "urlopen", lambda *a, **k: Response(b"def"))
    assert m._http_get_text_range("http://printer", 3, 5) == "def"
    monkeypatch.setattr(m, "urlopen", lambda *a, **k: Response(b"def", content_range="bytes 0-2/6"))
    with pytest.raises(ValueError, match="Content-Range"):
        m._http_get_text_range("http://printer", 3, 5)
    monkeypatch.setattr(m, "urlopen", lambda *a, **k: Response(b"de"))
    with pytest.raises(ValueError, match="Incomplete"):
        m._http_get_text_range("http://printer", 3, 5)


def test_full_response_is_bounded(monkeypatch):
    response = Response(b"abcdefghij", status=200)
    monkeypatch.setattr(m, "urlopen", lambda *a, **k: response)
    assert m._http_get_text_range("http://printer", 3, 5) == "def"
    assert response.read_sizes == [6]
    with pytest.raises(ValueError, match="download limit"):
        m._http_get_text_range("http://printer", 0, m.MAX_GCODE_RANGE)


def test_exact_commands_and_unknown_tool_fail_closed(monkeypatch):
    state = m.default_state()
    monkeypatch.setattr(m, "mm_to_g", lambda material, mm: mm)
    m._parse_gcode_usage_chunk(state, "M83\nT0\nG10 E99\nG1 E10\nT4\nG1 E20\nT1\nG1 E5\n")
    assert state.job_track_slot_mm == {"1A": 10, "1B": 5}
    assert "T4" in state.job_track_evidence_error


def test_retraction_debt_survives_chunk_boundaries(monkeypatch):
    state = m.default_state()
    monkeypatch.setattr(m, "mm_to_g", lambda material, mm: mm)
    m._parse_gcode_usage_chunk(state, "M83\nT0\nG1 E10\nG1 E-3\nG1 E")
    state = m._model_validate(m.AppState, m._model_dump(state))
    m._parse_gcode_usage_chunk(state, "2\nG1 E2\n")
    assert state.job_track_slot_mm == {"1A": 11}


def test_conversion_is_aggregated_per_material(monkeypatch):
    state = m.default_state()
    state.slots["1A"].material = "PLA"
    state.slots["1B"].material = "ABS"
    calls = []
    def convert(material, mm):
        calls.append(material)
        return mm * {"PLA": 0.2, "ABS": 0.3}[material]
    monkeypatch.setattr(m, "mm_to_g", convert)
    m._parse_gcode_usage_chunk(state, "M83\nT0\n" + "G1 E1\n" * 100 + "T1\n" + "G1 E1\n" * 100)
    assert calls == ["PLA", "ABS"]
    assert state.job_track_slot_g["1A"] == pytest.approx(20)
    assert state.job_track_slot_g["1B"] == pytest.approx(30)


def test_finalization_retries_initial_failed_range(monkeypatch):
    state = m.default_state()
    state.job_track_file_path = "part.gcode"
    state.job_track_file_size = 7
    calls = []
    def get_range(url, start, end):
        calls.append((start, end))
        if len(calls) == 1:
            raise TimeoutError("offline")
        return "G1 E10\n"
    monkeypatch.setattr(m, "_http_get_text_range", get_range)
    with pytest.raises(TimeoutError):
        m._finish_gcode_usage_tracking(state, base_url="http://printer", fallback_slot="1A", completed=True)
    assert state.job_track_last_file_position == 0
    m._finish_gcode_usage_tracking(state, base_url="http://printer", fallback_slot="1A", completed=True)
    assert calls == [(0, 6), (0, 6)]
    assert state.job_track_slot_mm == {"1A": 10}


def test_backwards_position_marks_ambiguous():
    state = m.default_state()
    state.job_track_file_path = "part.gcode"
    state.job_track_last_file_position = 50
    with pytest.raises(ValueError, match="backwards"):
        m._track_usage_from_gcode_file(state, base_url="http://printer", filename="part.gcode", virtual_sdcard={}, file_position=0, fallback_slot="1A")
    assert state.job_track_evidence_error


def test_cancelled_poll_waits_for_worker():
    async def run():
        started, release = threading.Event(), threading.Event()
        def worker():
            started.set()
            release.wait(2)
        task = asyncio.create_task(m._drain_to_thread(worker))
        await asyncio.to_thread(started.wait, 2)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(run())
