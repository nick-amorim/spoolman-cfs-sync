from pathlib import Path
import pytest
import main as m


def plan(previous, target):
    return {"can_update": True, "current_commit": previous, "remote_commit": target, "branch": "main"}


def test_update_stage_verifies_before_checkout(monkeypatch, tmp_path):
    monkeypatch.setattr(m, "APP_DIR", tmp_path)
    calls = []
    def command(args, **kwargs):
        calls.append(args)
        return "fastapi==1.0" if args[:2] == ["git", "show"] else ""
    monkeypatch.setattr(m, "_app_update_stdout", command)
    stage = m._stage_app_update_env("target-id")
    assert calls[0] == ["git", "show", "target-id:requirements.txt"]
    assert any(args[1:4] == ["-m", "pip", "install"] for args in calls)
    assert any(args[1:4] == ["-m", "pip", "check"] for args in calls)
    assert not any(args[:2] in (["git", "merge"], ["git", "reset"]) for args in calls)
    assert (stage / "requirements.txt").read_text() == "fastapi==1.0\n"


def test_update_activation_failure_rolls_back_clean_target(monkeypatch, tmp_path):
    previous, target = "1" * 40, "2" * 40
    stage = tmp_path / "stage"
    stage.mkdir()
    calls = []
    monkeypatch.setattr(m, "_app_update_check", lambda fetch=True: plan(previous, target))
    monkeypatch.setattr(m, "_stage_app_update_env", lambda _: stage)
    monkeypatch.setattr(m, "_app_update_changed_files", lambda: [])
    def command(args, **kwargs):
        calls.append(args)
        return target if args == ["git", "rev-parse", "HEAD"] else ""
    monkeypatch.setattr(m, "_app_update_stdout", command)
    def fail(_):
        raise OSError("activation failed")
    monkeypatch.setattr(m, "_activate_app_update_env", fail)
    with pytest.raises(OSError, match="activation failed"):
        m._apply_app_update(schedule_restart=False)
    assert ["git", "merge", "--ff-only", target] in calls
    assert ["git", "reset", "--hard", previous] in calls
    assert stage.exists()  # Never destroy a possible environment backup on activation failure.


def test_update_deferred_for_tracked_print(monkeypatch):
    state = m.default_state()
    state.job_track_name = "in-progress.gcode"
    monkeypatch.setattr(m, "load_state", lambda: state)
    monkeypatch.setattr(m, "_app_update_check", lambda **kwargs: pytest.fail("must not fetch while tracking"))
    result = m._apply_app_update(schedule_restart=False)
    assert result["started"] is False
    assert "deferred" in result["message"].lower()


def test_update_rejects_changed_target_after_staging(monkeypatch, tmp_path):
    previous, target = "1" * 40, "2" * 40
    stage = tmp_path / "stage"
    stage.mkdir()
    checks = iter([plan(previous, target), plan(previous, "3" * 40)])
    monkeypatch.setattr(m, "_app_update_check", lambda fetch=True: next(checks))
    monkeypatch.setattr(m, "_stage_app_update_env", lambda _: stage)
    monkeypatch.setattr(m, "_app_update_stdout", lambda *a, **k: pytest.fail("must not mutate checkout"))
    with pytest.raises(RuntimeError, match="target changed"):
        m._apply_app_update(schedule_restart=False)
    assert not stage.exists()
    assert m.APP_UPDATE_LOCK.acquire(blocking=False)
    m.APP_UPDATE_LOCK.release()


def test_environment_activation_preserves_old_environment(monkeypatch, tmp_path):
    monkeypatch.setattr(m, "APP_DIR", tmp_path)
    active = tmp_path / ".venv"
    active.mkdir()
    (active / "old").write_text("old")
    stage = tmp_path / "data" / "update-envs" / "staged"
    (stage / "venv").mkdir(parents=True)
    (stage / "venv" / "new").write_text("new")
    m._activate_app_update_env(stage)
    assert active.is_symlink()
    assert (active / "new").read_text() == "new"
    assert (stage / "previous-venv" / "old").read_text() == "old"


def test_settled_compaction_keeps_dedup_and_unresolved(monkeypatch):
    monkeypatch.setattr(m, "SETTLED_DETAIL_LIMIT", 1)
    state = m.load_state()
    state.spoolman_sync_records = {
        "old": {"status": "synced", "updated_at": 1, "spool_id": 1, "used_mm": 20, "used_g": 1, "audit_id": "a", "spoolman_response": {"large": "x" * 1000}},
        "new": {"status": "synced", "updated_at": 2, "spool_id": 2, "spoolman_response": {"keep": True}},
        "uncertain": {"status": "timeout_uncertain", "updated_at": 0, "error": "must retain"},
    }
    m.save_state(state)
    saved = m.load_state().spoolman_sync_records
    assert saved["old"]["details_archived"] is True
    assert saved["old"]["spool_id"] == 1 and saved["old"]["used_mm"] == 20
    assert "spoolman_response" not in saved["old"]
    assert saved["new"]["spoolman_response"] == {"keep": True}
    assert saved["uncertain"]["error"] == "must retain"
    result = m._spoolman_sync_record(m.load_state(), "old", {"spool_id": 1, "used_mm": 20, "used_g": 1}, {})
    assert result["status"] == "synced"


def test_stage_failure_leaves_checkout_and_unlocks(monkeypatch):
    previous, target = "1" * 40, "2" * 40
    monkeypatch.setattr(m, "_app_update_check", lambda fetch=True: plan(previous, target))
    def fail(_):
        raise RuntimeError("dependency install failed")
    monkeypatch.setattr(m, "_stage_app_update_env", fail)
    monkeypatch.setattr(m, "_app_update_stdout", lambda *a, **k: pytest.fail("checkout must not change"))
    with pytest.raises(RuntimeError, match="dependency install failed"):
        m._apply_app_update(schedule_restart=False)
    assert m.APP_UPDATE_LOCK.acquire(blocking=False)
    m.APP_UPDATE_LOCK.release()


def test_crashed_sending_record_does_not_permanently_block_update():
    state = m.load_state()
    state.spoolman_sync_records["old"] = {"status": "sending"}
    m.save_state(state)
    assert m._update_busy() is False


def test_updater_preserves_systemd_uvicorn_path(monkeypatch, tmp_path):
    monkeypatch.setattr(m, "APP_DIR", tmp_path)
    (tmp_path / ".venv" / "bin").mkdir(parents=True)
    stage = tmp_path / "data" / "update-envs" / "staged"
    (stage / "venv" / "bin").mkdir(parents=True)
    (stage / "venv" / "bin" / "uvicorn").write_text("staged uvicorn")
    m._activate_app_update_env(stage)
    assert (tmp_path / ".venv" / "bin" / "uvicorn").read_text() == "staged uvicorn"
