"""Automatic repair uses only isolated inventory and ledger data."""
import pytest
import main as m
from test_print_audits import audit_env, start_audit, completed_audit

REAL_SAVE = m.save_state
REAL_LOAD = m.load_state


def arm(state, cfg, monkeypatch, *, mappings=None, mode="post_print"):
    cfg.update(enabled=True, dry_run=False, auto_fix=True, sync_mode=mode, live_min_delta_mm=1)
    if mappings:
        cfg["slot_mappings"].update(mappings)
    monkeypatch.setattr(m, "load_state", lambda: state)
    monkeypatch.setattr(m, "_auto_native_spoolman_safe", lambda _: (True, ""))
    start_audit(state, cfg)
    state.job_track_finalizing = True
    state.job_track_file_size = 100
    state.job_track_last_file_position = 100


def finish(state, total=100):
    m._plan_spoolman_sync_for_finished_job(state, "part.gcode", 10, 20, "complete", "job-1", total)


def fail_first_n(monkeypatch, n):
    real = m._spoolman_use_spool
    seen = []
    def use(spool, amount, cfg=None):
        seen.append((spool, amount))
        if len(seen) <= n:
            raise m.SpoolmanHttpError(400, "clean rejection")
        return real(spool, amount, cfg)
    monkeypatch.setattr(m, "_spoolman_use_spool", use)
    return seen


def test_auto_repairs_clean_failure_once(audit_env, monkeypatch):
    state, cfg, _, calls = audit_env
    arm(state, cfg, monkeypatch)
    state.job_track_slot_mm = {"1A": 100}
    attempts = fail_first_n(monkeypatch, 1)
    finish(state)
    audit = completed_audit()
    assert calls == [(1, 100)]
    assert attempts == [(1, 100), (1, 100)]
    assert audit["completion_verdict"] == "needs_attention"
    assert audit["verdict"] == "verified"
    assert audit["automatic_repair"]["decisions"][0]["status"] == "verified"
    assert any(record.get("origin") == "automatic" for record in state.spoolman_sync_records.values())
    finish(state)
    assert len(attempts) == 2
    assert completed_audit()["audit_id"] == audit["audit_id"]


def test_shared_spool_clean_failures_are_aggregated(audit_env, monkeypatch):
    state, cfg, _, calls = audit_env
    arm(state, cfg, monkeypatch, mappings={"1B": 1})
    state.job_track_slot_mm = {"1A": 50, "1B": 50}
    attempts = fail_first_n(monkeypatch, 2)
    finish(state)
    assert attempts == [(1, 50), (1, 50), (1, 100)]
    assert calls == [(1, 100)]
    assert completed_audit()["verdict"] == "verified"


def test_partial_live_deduction_repairs_only_clean_failed_remainder(audit_env, monkeypatch):
    state, cfg, _, calls = audit_env
    arm(state, cfg, monkeypatch, mode="live")
    cfg["live_min_delta_mm"] = 1
    state.job_track_slot_mm = {"1A": 40}
    state.job_track_printer_used_mm = 40
    m._plan_spoolman_live_sync_for_current_job(state)
    state.job_track_slot_mm = {"1A": 100}
    seen = fail_first_n(monkeypatch, 1)
    finish(state)
    assert seen == [(1, 60), (1, 60)]
    assert calls == [(1, 40), (1, 60)]
    assert completed_audit()["verdict"] == "verified"


def test_auto_fix_off_at_start_cannot_be_enabled_mid_print(audit_env, monkeypatch):
    state, cfg, _, calls = audit_env
    arm(state, cfg, monkeypatch)
    state.job_track_start_config["auto_fix"] = False
    store = m.load_audits()
    store["active"]["config"]["auto_fix"] = False
    m.save_audits(store)
    state.job_track_slot_mm = {"1A": 100}
    fail_first_n(monkeypatch, 1)
    finish(state)
    assert calls == []
    assert "automatic_repair" not in completed_audit()


def test_uncertain_correction_is_inconclusive_and_not_replayed(audit_env, monkeypatch):
    state, cfg, _, calls = audit_env
    arm(state, cfg, monkeypatch)
    state.job_track_slot_mm = {"1A": 100}
    real = m._spoolman_use_spool
    attempts = []
    def use(spool, amount, cfg=None):
        attempts.append(amount)
        if len(attempts) == 1:
            raise m.SpoolmanHttpError(400, "clean")
        real(spool, amount, cfg)
        raise m.SpoolmanTimeoutError("uncertain")
    monkeypatch.setattr(m, "_spoolman_use_spool", use)
    finish(state)
    assert calls == [(1, 100)]
    assert completed_audit()["verdict"] == "inconclusive"
    assert completed_audit()["automatic_repair"]["decisions"][0]["status"] == "timeout_uncertain"
    finish(state)
    assert attempts == [100, 100]


def test_controls_rechecked_after_native_validation(audit_env, monkeypatch):
    state, cfg, _, calls = audit_env
    arm(state, cfg, monkeypatch)
    state.job_track_slot_mm = {"1A": 100}
    attempts = fail_first_n(monkeypatch, 1)
    seen = []
    def native(_):
        seen.append(1)
        if len(seen) == 2:
            cfg["auto_fix"] = False
        return True, ""
    monkeypatch.setattr(m, "_auto_native_spoolman_safe", native)
    finish(state)
    assert attempts == [(1, 100)]
    assert calls == []
    assert completed_audit()["automatic_repair"]["decisions"][0]["status"] == "failed"


def test_changed_inventory_on_last_check_stops_automatic_write(audit_env, monkeypatch):
    state, cfg, inventory, calls = audit_env
    arm(state, cfg, monkeypatch)
    state.job_track_slot_mm = {"1A": 100}
    attempts = fail_first_n(monkeypatch, 1)
    seen = []
    def native(_):
        seen.append(1)
        if len(seen) == 2:
            inventory[1]["used_length"] += 10
        return True, ""
    monkeypatch.setattr(m, "_auto_native_spoolman_safe", native)
    finish(state)
    assert attempts == [(1, 100)]
    assert calls == []


def test_real_persisted_stale_poll_save_and_reentry(audit_env, monkeypatch):
    state, cfg, _, calls = audit_env
    arm(state, cfg, monkeypatch)
    monkeypatch.setattr(m, "save_state", REAL_SAVE)
    monkeypatch.setattr(m, "load_state", REAL_LOAD)
    state.job_track_slot_mm = {"1A": 100}
    m.save_state(state)
    stale = m.load_state()
    attempts = fail_first_n(monkeypatch, 1)
    finish(state)
    stale.printer_connected = True
    m.save_state(stale)
    recovered = m.load_state()
    assert any(r.get("origin") == "automatic" and r.get("status") == "synced" for r in recovered.spoolman_sync_records.values())
    finish(recovered)
    assert attempts == [(1, 100), (1, 100)]
    assert calls == [(1, 100)]
    assert completed_audit()["verdict"] == "verified"


def test_auto_fix_defaults_false_and_rejects_string_boolean():
    from pydantic import ValidationError
    from models.schemas import UiSpoolmanConfigRequest
    assert m._default_spoolman_config()["auto_fix"] is False
    assert m._normalize_spoolman_config({"auto_fix": "true"})["auto_fix"] is False
    with pytest.raises(ValidationError):
        UiSpoolmanConfigRequest(auto_fix="true")


@pytest.mark.parametrize("control", ["enabled", "dry_run", "auto_fix"])
def test_current_control_can_cancel_automatic_correction(audit_env, monkeypatch, control):
    state, cfg, _, calls = audit_env
    arm(state, cfg, monkeypatch)
    state.job_track_slot_mm = {"1A": 100}
    attempts = []
    def rejected(spool, amount, cfg=None):
        attempts.append(amount)
        audit_env[1][control] = control == "dry_run"
        raise m.SpoolmanHttpError(400, "clean rejection")
    monkeypatch.setattr(m, "_spoolman_use_spool", rejected)
    finish(state)
    assert calls == []
    assert attempts == [100]
    assert completed_audit()["automatic_repair"]["decisions"][0]["status"] == "skipped"


@pytest.mark.parametrize("reason", ["native", "unknown"])
def test_native_tracking_or_unknown_status_skips(audit_env, monkeypatch, reason):
    state, cfg, _, calls = audit_env
    arm(state, cfg, monkeypatch)
    state.job_track_slot_mm = {"1A": 100}
    fail_first_n(monkeypatch, 1)
    monkeypatch.setattr(m, "_auto_native_spoolman_safe", lambda _: (False, f"native {reason}"))
    finish(state)
    assert calls == []
    assert reason in completed_audit()["automatic_repair"]["decisions"][0]["reason"]


def test_coverage_missing_blocks_automatic_repair(audit_env, monkeypatch):
    state, cfg, _, calls = audit_env
    arm(state, cfg, monkeypatch)
    state.job_track_last_file_position = 80
    state.job_track_slot_mm = {"1A": 100}
    fail_first_n(monkeypatch, 1)
    finish(state)
    assert calls == []
    assert "coverage" in completed_audit()["automatic_repair"]["decisions"][0]["reason"]


def test_external_change_cannot_explain_clean_failure(audit_env, monkeypatch):
    state, cfg, inventory, calls = audit_env
    arm(state, cfg, monkeypatch)
    state.job_track_slot_mm = {"1A": 100}
    def rejected(spool, amount, cfg=None):
        inventory[1]["used_length"] += 10
        raise m.SpoolmanHttpError(400, "rejected")
    monkeypatch.setattr(m, "_spoolman_use_spool", rejected)
    finish(state)
    assert calls == []
    assert "exactly explain" in completed_audit()["automatic_repair"]["decisions"][0]["reason"]


@pytest.mark.parametrize("change", ["url", "mapping", "filament"])
def test_last_validation_rejects_changed_destination_or_filament(audit_env, monkeypatch, change):
    state, cfg, inventory, calls = audit_env
    arm(state, cfg, monkeypatch)
    state.job_track_slot_mm = {"1A": 100}
    attempts = fail_first_n(monkeypatch, 1)
    checks = []
    def native(_):
        checks.append(1)
        if len(checks) == 2:
            if change == "url": cfg["url"] = "http://other.test"
            if change == "mapping": cfg["slot_mappings"]["1A"] = 2
            if change == "filament": inventory[1]["filament"]["id"] = 99
        return True, ""
    monkeypatch.setattr(m, "_auto_native_spoolman_safe", native)
    finish(state)
    assert attempts == [(1, 100)]
    assert calls == []
    assert completed_audit()["automatic_repair"]["decisions"][0]["status"] == "failed"


def test_post_repair_identity_change_is_not_reported_verified(audit_env, monkeypatch):
    state, cfg, inventory, calls = audit_env
    arm(state, cfg, monkeypatch)
    state.job_track_slot_mm = {"1A": 100}
    real = m._spoolman_use_spool
    attempts = []
    def use(spool, amount, cfg=None):
        attempts.append(amount)
        if len(attempts) == 1:
            raise m.SpoolmanHttpError(400, "clean")
        response = real(spool, amount, cfg)
        inventory[1]["filament"]["id"] = 99
        return response
    monkeypatch.setattr(m, "_spoolman_use_spool", use)
    finish(state)
    assert calls == [(1, 100)]
    audit = completed_audit()
    assert audit["verdict"] == "inconclusive"
    assert audit["automatic_repair"]["decisions"][0]["status"] == "synced"
    assert "not verified" in audit["automatic_repair"]["decisions"][0]["reason"]


def test_competing_settings_change_takes_effect_during_native_check(audit_env, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    state, cfg, _, calls = audit_env
    arm(state, cfg, monkeypatch)
    state.job_track_slot_mm = {"1A": 100}
    attempts = fail_first_n(monkeypatch, 1)
    in_check, release = threading.Event(), threading.Event()
    checks = []
    def native(_):
        checks.append(1)
        if len(checks) == 2:
            in_check.set()
            assert release.wait(3)
        return True, ""
    monkeypatch.setattr(m, "_auto_native_spoolman_safe", native)
    m._ensure_data_files()
    write = m._write_json_atomic
    def intercept(path, data):
        if path == m.CONFIG_PATH:
            cfg.update(data["spoolman"])
        else:
            write(path, data)
    monkeypatch.setattr(m, "_write_json_atomic", intercept)
    with ThreadPoolExecutor(max_workers=2) as pool:
        worker = pool.submit(finish, state)
        if not in_check.wait(3):
            worker.result(timeout=1)
            pytest.fail(f"automatic native validation not reached: {checks} {completed_audit()}")
        try:
            writer = pool.submit(m._update_spoolman_config, {"auto_fix": False})
            writer.result(timeout=2)
        finally:
            release.set()
        worker.result(timeout=3)
    assert attempts == [(1, 100)]
    assert calls == []
    assert cfg["auto_fix"] is False


def test_intervening_change_to_balanced_inventory_does_not_verify(audit_env, monkeypatch):
    state, cfg, inventory, calls = audit_env
    arm(state, cfg, monkeypatch)
    state.job_track_slot_mm = {"1A": 100}
    attempts = fail_first_n(monkeypatch, 1)
    real_get = m._spoolman_get_spool
    armed = []
    native_checks = []
    def native(_):
        native_checks.append(1)
        if len(native_checks) == 1:
            armed.append(0)
        return True, ""
    def get(spool, cfg=None):
        if armed:
            armed[0] += 1
            if armed[0] == 2:
                inventory[1]["used_length"] += 100
        return real_get(spool, cfg)
    monkeypatch.setattr(m, "_auto_native_spoolman_safe", native)
    monkeypatch.setattr(m, "_spoolman_get_spool", get)
    finish(state)
    assert attempts == [(1, 100)]
    assert calls == []
    assert completed_audit()["verdict"] == "needs_attention"
    assert completed_audit()["automatic_repair"]["decisions"][0]["status"] == "failed"


def test_healthy_print_does_not_start_automatic_repair(audit_env, monkeypatch):
    state, cfg, _, calls = audit_env
    arm(state, cfg, monkeypatch)
    state.job_track_slot_mm = {"1A": 100}
    monkeypatch.setattr(m, "_auto_native_spoolman_safe", lambda _: pytest.fail("healthy print needs no repair check"))
    finish(state)
    assert calls == [(1, 100)]
    assert "automatic_repair" not in completed_audit()


def test_completed_print_reentry_without_id_does_not_reopen(audit_env, monkeypatch):
    state, cfg, _, calls = audit_env
    arm(state, cfg, monkeypatch)
    state.job_track_slot_mm = {"1A": 100}
    attempts = fail_first_n(monkeypatch, 1)
    finish(state)
    audit = completed_audit()
    m._plan_spoolman_sync_for_finished_job(state, "part.gcode", 10, 999, "complete", "", 100)
    assert calls == [(1, 100)]
    assert attempts == [(1, 100), (1, 100)]
    assert completed_audit() == audit


@pytest.mark.parametrize("payload,allowed", [
    ({"result": {"components": []}}, True),
    ({"result": {}}, False),
    ({"result": {"components": [], "failed_components": ["spoolman"]}}, False),
])
def test_native_status_requires_authoritative_response(monkeypatch, payload, allowed):
    monkeypatch.setattr(m, "_http_get_json", lambda *a, **k: payload)
    assert m._auto_native_spoolman_safe({"moonraker_url": "http://example.test"})[0] is allowed


def test_snapshot_rejects_wrong_spool_id(audit_env, monkeypatch):
    _, cfg, _, _ = audit_env
    monkeypatch.setattr(m, "_spoolman_get_spool", lambda *_: {"id": 999, "used_length": 100})
    assert m._audit_snapshot_spool(1, cfg)["available"] is False
