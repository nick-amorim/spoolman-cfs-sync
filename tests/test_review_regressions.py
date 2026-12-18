"""Regression coverage for inventory integrity and recovery."""
import asyncio
from io import BytesIO
import pytest
import main as m

REAL_SAVE_STATE = m.save_state
REAL_LOAD_STATE = m.load_state
from test_print_audits import audit_env, start_audit, completed_audit


@pytest.fixture(autouse=True)
def isolate(monkeypatch, tmp_path):
    for name in ("CONFIG_PATH", "STATE_PATH", "PROFILES_PATH", "AUDITS_PATH"):
        monkeypatch.setattr(m, name, tmp_path / getattr(m, name).name)
    monkeypatch.setattr(m, "DATA_DIR", tmp_path)
    monkeypatch.setattr(m, "urlopen", lambda *a, **kw: pytest.fail("unexpected network"))


def finish(s, total=100):
    m._plan_spoolman_sync_for_finished_job(s, "part.gcode", 10, 20, "complete", "job-1", total)


def retry(key):
    try:
        m.api_ui_spoolman_retry(m.UiSpoolmanRetryRequest(record_key=key))
    except m.HTTPException as exc:
        assert exc.status_code == 409


def failed_print(env, monkeypatch):
    s, cfg, inventory, calls = env
    monkeypatch.setattr(m, "load_state", lambda: s)
    start_audit(s, cfg)
    s.job_track_slot_mm = {"1A": 100}
    def rejected(*a, **kw):
        raise m.SpoolmanHttpError(400, "rejected")
    with monkeypatch.context() as p:
        p.setattr(m, "_spoolman_use_spool", rejected)
        finish(s)
    assert completed_audit()["verdict"] == "needs_attention"
    return next(iter(s.spoolman_sync_records))


def test_retry_after_fix(audit_env, monkeypatch):
    key = failed_print(audit_env, monkeypatch)
    m.api_ui_spoolman_audit_fix(m.UiSpoolmanAuditFixRequest(
        audit_id=completed_audit()["audit_id"], spool_id=1, expected_missing_mm=100))
    assert completed_audit()["verdict"] == "verified"
    retry(key)
    assert audit_env[3] == [(1, 100)]


def test_evicted_audit(audit_env, monkeypatch):
    key = failed_print(audit_env, monkeypatch)
    m.save_audits(m._empty_audit_store())
    audit_env[1]["slot_mappings"]["1A"] = 2
    retry(key)
    assert audit_env[3] == []


def test_restart_after_remote_commit(audit_env, monkeypatch):
    s, cfg, inventory, calls = audit_env
    snapshots = []
    monkeypatch.setattr(m, "save_state", lambda st: snapshots.append(st.model_copy(deep=True)))
    start_audit(s, cfg)
    s.job_track_slot_mm = {"1A": 100}
    real = m._spoolman_use_spool
    def crash(*a, **kw):
        real(*a, **kw)
        raise SystemExit
    with monkeypatch.context() as p:
        p.setattr(m, "_spoolman_use_spool", crash)
        with pytest.raises(SystemExit):
            finish(s)
    finish(snapshots[-1])
    assert calls == [(1, 100)]


def test_first_range(monkeypatch):
    data = b"G1 E10\nG1 E90\n"
    def full(*a, **kw):
        r = BytesIO(data)
        r.status = 200
        return r
    monkeypatch.setattr(m, "urlopen", full)
    assert m._http_get_text_range("http://example.test", 0, 6) == "G1 E10\n"


def test_live_cap(audit_env):
    s, cfg, inventory, calls = audit_env
    cfg.update(sync_mode="live", slot_mappings={"1A": 1, "1B": 2})
    start_audit(s, cfg)
    s.job_track_slot_mm = {"1A": 100}
    s.job_track_printer_used_mm = 100
    m._plan_spoolman_live_sync_for_current_job(s)
    s.job_track_slot_mm["1B"] = 100
    finish(s, 150)
    assert sum(mm for _, mm in calls) <= 150


def test_unmapped_refresh(audit_env, monkeypatch):
    s, cfg, inventory, calls = audit_env
    monkeypatch.setattr(m, "load_state", lambda: s)
    start_audit(s, cfg)
    s.job_track_slot_mm = {"1A": 50, "1B": 50}
    finish(s)
    assert completed_audit()["verdict"] == "inconclusive"
    key = next(k for k,v in s.spoolman_sync_records.items() if v["slot"] == "1B")
    retry(key)
    assert completed_audit()["verdict"] == "inconclusive"


def test_disable_during_validation(audit_env, monkeypatch):
    s, cfg, inventory, calls = audit_env
    start_audit(s, cfg)
    s.job_track_slot_mm = {"1A": 100}
    real = m._spoolman_get_spool
    def disable(*a, **kw):
        audit_env[1]["enabled"] = False
        return real(*a, **kw)
    monkeypatch.setattr(m, "_spoolman_get_spool", disable)
    finish(s)
    assert calls == []


@pytest.mark.parametrize("terminal", ["complete", ""])
def test_missing_evidence(audit_env, monkeypatch, terminal):
    s, cfg, inventory, calls = audit_env
    start_audit(s, cfg)
    s.job_track_slot_mm = {"1A": 40}
    s.job_track_file_path = "part.gcode"
    s.job_track_file_size = 200
    s.job_track_last_file_position = 80
    monkeypatch.setattr(m, "load_config", lambda: {"moonraker_url":"http://example.test", "spoolman":cfg})
    monkeypatch.setattr(m, "load_state", lambda: s)
    monkeypatch.setattr(m, "_moonraker_cfs_objects", lambda *_: [])
    monkeypatch.setattr(m, "_moonraker_detect_native_spoolman", lambda *_: (False, ""))
    monkeypatch.setattr(m, "_moonraker_fetch_history", lambda *_: [])
    ps = {"state": terminal, "filament_used":100} if terminal else {}
    monkeypatch.setattr(m, "_http_get_json", lambda *_: {"result":{"status":{"print_stats":ps}}})
    def unavailable(*args):
        raise TimeoutError
    monkeypatch.setattr(m, "_http_get_text_range", unavailable)
    async def stop(*args):
        raise asyncio.CancelledError
    monkeypatch.setattr(asyncio, "sleep", stop)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(m.moonraker_poll_loop())
    if terminal:
        assert s.job_track_name or completed_audit()["verdict"] == "inconclusive"
    else:
        assert calls == [] and s.job_track_name


def test_retraction(monkeypatch):
    s = m.default_state()
    monkeypatch.setattr(m, "mm_to_g", lambda *a: 0)
    m._parse_gcode_usage_chunk(s, "M83\nT0\nG1 E10\nG1 E-2\nG1 E2\nT1\nG1 E10\n")
    assert m._capped_slot_usage(s, 20)[0] == {"1A":10, "1B":10}


def test_live_restart_between_saves(audit_env, monkeypatch):
    s, cfg, inventory, calls = audit_env
    cfg["sync_mode"] = "live"
    start_audit(s, cfg)
    s.job_track_slot_mm = {"1A": 100}
    s.job_track_printer_used_mm = 100
    snapshots = []
    monkeypatch.setattr(m, "save_state", lambda st: snapshots.append(st.model_copy(deep=True)))
    m._plan_spoolman_live_sync_for_current_job(s)
    first_ack = next(st for st in snapshots if any(
        r["status"] == "synced" for r in st.spoolman_sync_records.values()))
    finish(first_ack)
    assert calls == [(1, 100)]


def test_stale_poll_save():
    poll = m.load_state()
    ui = m.load_state()
    ui.spoolman_sync_records["delivery"] = {"status":"timeout_uncertain"}
    m.save_state(ui)
    poll.printer_connected = True
    m.save_state(poll)
    assert "delivery" in m.load_state().spoolman_sync_records


def test_configured_mid_print(audit_env):
    s, cfg, inventory, calls = audit_env
    cfg.update(enabled=False, dry_run=True, slot_mappings={})
    start_audit(s, cfg)
    s.job_track_slot_mm = {"1A": 100}
    cfg.update(enabled=True, dry_run=False, slot_mappings={"1A":1})
    finish(s)
    assert calls == []


def test_stale_record_merge_preserves_deletion_and_new_record():
    initial = m.load_state()
    initial.spoolman_sync_records["old"] = {"status": "failed"}
    m.save_state(initial)
    stale = m.load_state()
    other = m.load_state()
    other.spoolman_sync_records["new"] = {"status": "timeout_uncertain"}
    m.save_state(other)
    del stale.spoolman_sync_records["old"]
    m.save_state(stale)
    records = m.load_state().spoolman_sync_records
    assert "old" not in records
    assert records["new"]["status"] == "timeout_uncertain"


def test_initially_missing_server_cannot_be_armed_mid_print(audit_env):
    state, cfg, _, calls = audit_env
    cfg["url"] = ""
    start_audit(state, cfg)
    state.job_track_slot_mm = {"1A": 100}
    cfg["url"] = "http://spoolman.test:7912"
    finish(state)
    assert calls == []


def test_corrupt_ledgers_are_not_overwritten():
    m.load_state()
    bad_state = b'{broken state'
    m.STATE_PATH.write_bytes(bad_state)
    with pytest.raises(RuntimeError):
        m.load_state()
    with pytest.raises(RuntimeError):
        m.save_state(m.default_state())
    assert m.STATE_PATH.read_bytes() == bad_state
    bad_audit = b'{broken audit'
    m.AUDITS_PATH.write_bytes(bad_audit)
    with pytest.raises(RuntimeError):
        m.load_audits()
    with pytest.raises(RuntimeError):
        m.save_audits(m._empty_audit_store())
    assert m.AUDITS_PATH.read_bytes() == bad_audit


def test_no_id_crash_recovery_uses_same_durable_record(audit_env, monkeypatch):
    state, cfg, _, calls = audit_env
    monkeypatch.setattr(m, "save_state", REAL_SAVE_STATE)
    start_audit(state, cfg, job_id="")
    state.job_track_slot_mm = {"1A": 100}
    m.save_state(state)
    use = m._spoolman_use_spool
    def committed_then_crash(*args, **kwargs):
        use(*args, **kwargs)
        raise SystemExit
    with monkeypatch.context() as patch:
        patch.setattr(m, "_spoolman_use_spool", committed_then_crash)
        with pytest.raises(SystemExit):
            m._plan_spoolman_sync_for_finished_job(state, "part.gcode", 10, 20, "complete", "", 100)
    recovered = m.load_state()
    assert next(iter(recovered.spoolman_sync_records.values()))["status"] == "sending"
    m._plan_spoolman_sync_for_finished_job(recovered, "part.gcode", 10, 99, "complete", "", 100)
    assert calls == [(1, 100)]


@pytest.mark.parametrize("fix_status", ["sending", "timeout_uncertain", "synced"])
def test_persisted_correction_blocks_original_retry(audit_env, monkeypatch, fix_status):
    state, cfg, _, calls = audit_env
    key = failed_print(audit_env, monkeypatch)
    monkeypatch.setattr(m, "save_state", REAL_SAVE_STATE)
    audit = completed_audit()
    state.spoolman_sync_records["fix"] = {
        "audit_id": audit["audit_id"], "spool_id": 1,
        "sync_phase": "audit_fix", "status": fix_status,
    }
    m.save_state(state)
    monkeypatch.setattr(m, "load_state", REAL_LOAD_STATE)
    with pytest.raises(m.HTTPException) as exc:
        m.api_ui_spoolman_retry(m.UiSpoolmanRetryRequest(record_key=key))
    assert exc.value.status_code == 409
    assert calls == []


def test_late_id_does_not_change_start_permission(audit_env):
    state, cfg, _, calls = audit_env
    cfg.update(enabled=False, dry_run=True)
    start_audit(state, cfg, job_id="")
    state.job_track_slot_mm = {"1A": 100}
    cfg.update(enabled=True, dry_run=False)
    m._plan_spoolman_sync_for_finished_job(state, "part.gcode", 10, 20, "complete", "late-id", 100)
    assert calls == []


def test_retry_and_correction_are_serialized_with_persisted_state(audit_env, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    state, _, _, calls = audit_env
    key = failed_print(audit_env, monkeypatch)
    audit_id = completed_audit()["audit_id"]
    monkeypatch.setattr(m, "save_state", REAL_SAVE_STATE)
    m.save_state(state)
    monkeypatch.setattr(m, "load_state", REAL_LOAD_STATE)
    def apply_retry():
        try:
            m.api_ui_spoolman_retry(m.UiSpoolmanRetryRequest(record_key=key))
        except m.HTTPException as exc:
            assert exc.status_code == 409
    def apply_fix():
        try:
            m.api_ui_spoolman_audit_fix(m.UiSpoolmanAuditFixRequest(audit_id=audit_id, spool_id=1, expected_missing_mm=100))
        except m.HTTPException as exc:
            assert exc.status_code == 409
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(apply_retry), pool.submit(apply_fix)]
        for future in futures:
            future.result()
    assert calls == [(1, 100)]


def test_correction_preserves_completion_evidence(audit_env, monkeypatch):
    key = failed_print(audit_env, monkeypatch)
    original = completed_audit()
    original_snapshots = original["snapshots"]
    original_observed = original["observed"]
    m.api_ui_spoolman_audit_fix(m.UiSpoolmanAuditFixRequest(audit_id=original["audit_id"], spool_id=1, expected_missing_mm=100))
    updated = completed_audit()
    assert updated["snapshots"] == original_snapshots
    assert updated["completion_observed"] == original_observed
    assert updated["reconciliation_observations"][-1]["verdict"] == "verified"
    assert audit_env[0].spoolman_sync_records[key]["settled_by"]


@pytest.mark.parametrize("http_code", [None, 404, 416])
def test_repeated_permanent_range_failure_closes_inconclusive_once(audit_env, monkeypatch, http_code):
    state, cfg, _, calls = audit_env
    start_audit(state, cfg)
    state.job_track_slot_mm = {"1A": 40}
    state.job_track_file_path = "part.gcode"
    state.job_track_file_size = 200
    state.job_track_last_file_position = 80
    monkeypatch.setattr(m, "load_config", lambda: {"moonraker_url": "http://example.test", "poll_interval_sec": 3, "spoolman": cfg})
    monkeypatch.setattr(m, "load_state", lambda: state)
    monkeypatch.setattr(m, "_moonraker_cfs_objects", lambda *_: [])
    monkeypatch.setattr(m, "_moonraker_detect_native_spoolman", lambda *_: (False, ""))
    monkeypatch.setattr(m, "_moonraker_fetch_history", lambda *_: [])
    monkeypatch.setattr(m, "_http_get_json", lambda *_: {"result": {"status": {"print_stats": {"state": "complete", "filename": "part.gcode", "job_id": "job-1", "filament_used": 100}}}})
    def invalid(*args):
        if http_code is not None:
            raise m.HTTPError("http://example.test", http_code, "Server ignored Range", {}, None)
        raise ValueError("Server ignored Range")
    monkeypatch.setattr(m, "_http_get_text_range", invalid)
    sleeps = []
    async def poll_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) >= 3:
            raise asyncio.CancelledError
    monkeypatch.setattr(asyncio, "sleep", poll_sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(m.moonraker_poll_loop())
    assert sleeps == [3, 3, 3]
    assert state.job_track_name == ""
    assert state.job_track_start_key == ""
    assert completed_audit()["verdict"] == "inconclusive"
    assert "Server ignored Range" in " ".join(completed_audit()["warnings"])
    assert calls == []


def test_real_persisted_poll_printing_then_complete(audit_env, monkeypatch):
    _, cfg, _, calls = audit_env
    monkeypatch.setattr(m, "save_state", REAL_SAVE_STATE)
    monkeypatch.setattr(m, "load_state", REAL_LOAD_STATE)
    monkeypatch.setattr(m, "load_config", lambda: {"moonraker_url": "http://example.test", "poll_interval_sec": 1, "spoolman": cfg})
    monkeypatch.setattr(m, "_moonraker_cfs_objects", lambda *_: [])
    monkeypatch.setattr(m, "_moonraker_detect_native_spoolman", lambda *_: (False, ""))
    monkeypatch.setattr(m, "_moonraker_fetch_history", lambda *_: [])
    sequence = iter(["printing", "complete"])
    def status(*_):
        return {"result": {"status": {"print_stats": {"state": next(sequence), "filename": "part.gcode", "job_id": "job-1", "filament_used": 10}, "virtual_sdcard": {"file_position": 7, "file_size": 7}}}}
    monkeypatch.setattr(m, "_http_get_json", status)
    monkeypatch.setattr(m, "_http_get_text_range", lambda url, start, end: "G1 E10\n"[start:end + 1])
    pauses = []
    async def stop_after_second(seconds):
        pauses.append(seconds)
        if len(pauses) == 2:
            raise asyncio.CancelledError
    monkeypatch.setattr(asyncio, "sleep", stop_after_second)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(m.moonraker_poll_loop())
    final = m.load_state()
    assert calls == [(1, 10)]
    assert not final.job_track_name
    assert completed_audit()["verdict"] == "verified"
    assert completed_audit()["expected"]["total_mm"] == 10


def test_original_dry_run_can_be_converted_after_fresh_check(audit_env, monkeypatch):
    state, cfg, _, calls = audit_env
    cfg["dry_run"] = True
    monkeypatch.setattr(m, "load_state", lambda: state)
    start_audit(state, cfg)
    state.job_track_slot_mm = {"1A": 100}
    finish(state)
    key = next(iter(state.spoolman_sync_records))
    audit = completed_audit()
    cfg["dry_run"] = False
    assert m._retry_policy(state.spoolman_sync_records[key], state, cfg, audit)["can_retry"]
    m.api_ui_spoolman_retry(m.UiSpoolmanRetryRequest(record_key=key))
    assert calls == [(1, 100)]


def test_dry_run_conversion_rejects_intervening_inventory(audit_env, monkeypatch):
    state, cfg, inventory, calls = audit_env
    cfg["dry_run"] = True
    monkeypatch.setattr(m, "load_state", lambda: state)
    start_audit(state, cfg)
    state.job_track_slot_mm = {"1A": 100}
    finish(state)
    key = next(iter(state.spoolman_sync_records))
    cfg["dry_run"] = False
    inventory[1]["used_length"] += 10
    with pytest.raises(m.HTTPException) as exc:
        m.api_ui_spoolman_retry(m.UiSpoolmanRetryRequest(record_key=key))
    assert exc.value.status_code == 409
    assert calls == []


@pytest.mark.parametrize("correction_status", ["sending", "timeout_uncertain", "synced"])
def test_dry_run_never_bypasses_correction_record(audit_env, monkeypatch, correction_status):
    state, cfg, _, calls = audit_env
    cfg["dry_run"] = True
    monkeypatch.setattr(m, "load_state", lambda: state)
    start_audit(state, cfg)
    state.job_track_slot_mm = {"1A": 100}
    finish(state)
    audit = completed_audit()
    key = next(iter(state.spoolman_sync_records))
    state.spoolman_sync_records["fix"] = {"audit_id": audit["audit_id"], "spool_id": 1, "sync_phase": "audit_fix", "status": correction_status}
    cfg["dry_run"] = False
    assert not m._retry_policy(state.spoolman_sync_records[key], state, cfg, audit)["can_retry"]
    with pytest.raises(m.HTTPException):
        m.api_ui_spoolman_retry(m.UiSpoolmanRetryRequest(record_key=key))
    assert calls == []


def test_dry_run_record_in_real_print_is_not_conversion(audit_env, monkeypatch):
    key = failed_print(audit_env, monkeypatch)
    state, cfg, _, calls = audit_env
    state.spoolman_sync_records[key]["status"] = "dry_run"
    audit = completed_audit()
    assert not m._retry_policy(state.spoolman_sync_records[key], state, cfg, audit)["can_retry"]
    with pytest.raises(m.HTTPException):
        m.api_ui_spoolman_retry(m.UiSpoolmanRetryRequest(record_key=key))
    assert calls == []


def test_unrelated_activity_on_other_spool_prevents_verified(audit_env, monkeypatch):
    state, cfg, inventory, calls = audit_env
    cfg["slot_mappings"]["1B"] = 2
    monkeypatch.setattr(m, "load_state", lambda: state)
    start_audit(state, cfg)
    state.job_track_slot_mm = {"1A": 50, "1B": 50}
    def rejected(*args, **kwargs):
        raise m.SpoolmanHttpError(400, "rejected")
    with monkeypatch.context() as patch:
        patch.setattr(m, "_spoolman_use_spool", rejected)
        finish(state)
    audit = completed_audit()
    inventory[2]["used_length"] += 50
    m.api_ui_spoolman_audit_fix(m.UiSpoolmanAuditFixRequest(audit_id=audit["audit_id"], spool_id=1, expected_missing_mm=50))
    refreshed = completed_audit()
    assert calls == [(1, 50)]
    assert refreshed["verdict"] == "inconclusive"
    assert "2" in refreshed["reconciliation_observations"][-1]["unattributed_spools"]


def test_audit_detail_eligibility_matches_endpoint(audit_env, monkeypatch):
    key = failed_print(audit_env, monkeypatch)
    state, _, _, _ = audit_env
    audit = completed_audit()
    detail = m.api_ui_audit_detail(audit["audit_id"]).result
    assert detail["retry_eligibility"][key]["can_retry"] is True
    state.spoolman_sync_records[key]["status"] = "timeout_uncertain"
    detail = m.api_ui_audit_detail(audit["audit_id"]).result
    assert detail["retry_eligibility"][key]["can_retry"] is False
    with pytest.raises(m.HTTPException):
        m.api_ui_spoolman_retry(m.UiSpoolmanRetryRequest(record_key=key))


def test_persisted_pending_live_record_blocks_later_chunks(audit_env, monkeypatch):
    state, cfg, _, calls = audit_env
    cfg["sync_mode"] = "live"
    monkeypatch.setattr(m, "save_state", REAL_SAVE_STATE)
    start_audit(state, cfg)
    state.job_track_slot_mm = {"1A": 100}
    record = m._base_spoolman_record(job_key=state.job_track_start_key, job_name="part.gcode", slot_id="1A", spool_id=1, used_mm=100, used_g=0, result="printing")
    record.update(status="pending", attempts=1, sync_phase="live")
    key = m._spoolman_record_key_phase(state.job_track_start_key, "1A", "live:1")
    state.spoolman_sync_records[key] = record
    m.save_state(state)
    recovered = m.load_state()
    for amount in (200, 300):
        recovered.job_track_slot_mm["1A"] = amount
        recovered.job_track_printer_used_mm = amount
        m._plan_spoolman_live_sync_for_current_job(recovered)
    assert calls == []
    assert list(recovered.spoolman_sync_records) == [key]


def test_missing_audit_uses_persisted_start_server_and_mapping(audit_env):
    state, cfg, _, _ = audit_env
    state.job_track_name = "part.gcode"
    state.job_track_id = "job-1"
    state.job_track_started_at = 10
    state.job_track_start_key = m._live_spoolman_print_key("part.gcode", 10, job_id="job-1")
    state.job_track_start_config = m._audit_sync_config(cfg)
    cfg["url"] = "http://different.test"
    cfg["slot_mappings"]["1A"] = 2
    audit = m._audit_ensure_active(state, cfg, "part.gcode", 10, "job-1", late_tracking=True)
    assert audit["config"]["url"] == "http://spoolman.test:7912"
    assert audit["config"]["slot_mappings"]["1A"] == 1
    assert "1" in audit["snapshots"]["before"]


def test_public_ui_state_excludes_frozen_start_config():
    state = m.default_state()
    state.job_track_start_config = {"url": "http://private-spoolman.example", "slot_mappings": {"1A": 123}}
    payload = m._ui_state_dict(state)
    assert "job_track_start_config" not in payload
    assert "private-spoolman.example" not in str(payload)
