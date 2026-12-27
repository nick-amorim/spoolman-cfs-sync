from __future__ import annotations

import asyncio
import hashlib
import secrets
import cfs_materials
from pydantic import BaseModel, StrictBool
import heapq
import json
import math
import os
import re
import socket
import subprocess
import sys
import threading
import logging
from contextlib import asynccontextmanager
from gcode_utils import command_token, tool_slot, validate_content_range
from audit_policy import verdict as audit_verdict, retry_eligibility
import tempfile
import shutil
from functools import wraps
import copy
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.error import HTTPError, URLError
from urllib.request import Request as UrlRequest, urlopen
from urllib.parse import quote, urlencode

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from models.schemas import (
    ApiResponse,
    AppState,
    FeedRequest,
    JobSetRequest,
    JobUpdateRequest,
    MoonrakerAllocateRequest,
    RetractRequest,
    SelectSlotRequest,
    SetAutoRequest,
    SlotState,
    SpoolApplyUsageRequest,
    SpoolResetRequest,
    UiSetColorRequest,
    UiSpoolSetRemainingRequest,
    UiSpoolSetStartRequest,
    UiSlotResetRequest,
    UiSlotUpdateRequest,
    UiPrinterConfigRequest,
    UiSpoolmanConfigRequest,
    UiSpoolmanAuditFixRequest,
    UiSpoolmanMappingRequest,
    UiSpoolmanRetryRequest,
    UpdateSlotRequest,
)


# ---- Pydantic v1/v2 compatibility helpers ----

def _model_dump(obj) -> dict:
    """Return a plain dict for both Pydantic v1 and v2 models."""
    if hasattr(obj, "model_dump"):
        return obj.model_dump()
    return obj.dict()


def _model_validate(cls, data):
    """Validate/parse a dict into a Pydantic model (v1/v2 compatible)."""
    if hasattr(cls, "model_validate"):
        return cls.model_validate(data)
    return cls.parse_obj(data)


def _req_dump(obj, *, exclude_unset: bool = False) -> dict:
    """Dump request models (v1/v2 compatible) with optional exclude_unset."""
    if hasattr(obj, "model_dump"):
        return obj.model_dump(exclude_unset=exclude_unset)
    return obj.dict(exclude_unset=exclude_unset)


APP_DIR = Path(__file__).resolve().parent
DATA_DIR = APP_DIR / "data"
STATIC_DIR = APP_DIR / "static"
STATE_PATH = DATA_DIR / "state.json"
PROFILES_PATH = DATA_DIR / "profiles.json"
CONFIG_PATH = DATA_DIR / "config.json"
AUDITS_PATH = DATA_DIR / "print_audits.json"
MOONRAKER_POLL_TASK: Optional[asyncio.Task] = None
APP_UPDATE_LOCK = threading.Lock()
AUDIT_LOCK = threading.RLock()
# Serializes the read-check-write sequence for manual audit corrections without
# holding the audit persistence lock during Spoolman network calls.
DELIVERY_LOCK = threading.RLock()
CONTROL_LOCK = threading.RLock()
AUDIT_FIX_LOCK = DELIVERY_LOCK

def _serialized(lock):
    def decorate(fn):
        @wraps(fn)
        def wrapped(*args, **kwargs):
            with lock:
                return fn(*args, **kwargs)
        return wrapped
    return decorate

AUDIT_RETENTION = 100
AUDIT_EVENT_RETENTION = 1000
UI_SYNC_RECORD_LIMIT = 50
AUDIT_TOLERANCE_MM = 1.0

DEFAULT_SLOTS = [
    "1A", "1B", "1C", "1D",
    "2A", "2B", "2C", "2D",
    "3A", "3B", "3C", "3D",
    "4A", "4B", "4C", "4D",
]

SPOOLMAN_SYNC_STATUSES = {
    "pending",
    "dry_run",
    "synced",
    "skipped_unmapped",
    "skipped_invalid_spool",
    "failed",
    "timeout_uncertain",
    "sending",
    "conflict",
}


def _now() -> float:
    return time.time()


def _default_spoolman_config() -> dict:
    return {
        "enabled": False,
        "dry_run": True,
        "auto_fix": False,
        "url": "",
        "sync_mode": "post_print",
        "live_min_delta_mm": 100.0,
        "timeout_sec": 5,
        "slot_mappings": {sid: None for sid in DEFAULT_SLOTS},
    }


def _default_spoolman_status() -> dict:
    return {
        "connected": False,
        "last_check_at": 0.0,
        "last_error": "",
        "dry_run": True,
        "sync_mode": "post_print",
        "moonraker_native_detected": False,
        "moonraker_native_warning": "",
    }


def _normalize_spoolman_config(cfg: dict) -> dict:
    out = _default_spoolman_config()
    raw = None
    if isinstance(cfg, dict):
        raw = cfg.get("spoolman") if isinstance(cfg.get("spoolman"), dict) else cfg
    if isinstance(raw, dict):
        out.update({k: v for k, v in raw.items() if k != "slot_mappings"})

        mappings = dict(out["slot_mappings"])
        raw_map = raw.get("slot_mappings")
        if isinstance(raw_map, dict):
            for sid, val in raw_map.items():
                sid_s = str(sid).strip().upper()
                if sid_s not in mappings:
                    continue
                try:
                    iv = int(val) if val not in (None, "") else None
                    mappings[sid_s] = iv if iv and iv > 0 else None
                except Exception:
                    mappings[sid_s] = None
        out["slot_mappings"] = mappings

    out["auto_fix"] = out.get("auto_fix") is True
    out["enabled"] = bool(out.get("enabled", False))
    out["dry_run"] = bool(out.get("dry_run", True))
    out["url"] = str(out.get("url") or "").strip().rstrip("/")
    try:
        timeout = float(out.get("timeout_sec", 5) or 5)
        out["timeout_sec"] = max(1.0, min(timeout, 30.0))
    except Exception:
        out["timeout_sec"] = 5.0
    sync_mode = str(out.get("sync_mode") or "post_print").strip().lower()
    if sync_mode not in ("post_print", "live"):
        out["sync_mode"] = "post_print"
    else:
        out["sync_mode"] = sync_mode
    try:
        live_min = float(out.get("live_min_delta_mm", 100.0) or 100.0)
        out["live_min_delta_mm"] = max(1.0, min(live_min, 5000.0))
    except Exception:
        out["live_min_delta_mm"] = 100.0
    return out


def _spoolman_public_config() -> dict:
    cfg = _normalize_spoolman_config(load_config())
    return {
        "enabled": cfg["enabled"],
        "dry_run": cfg["dry_run"],
        "auto_fix": cfg["auto_fix"],
        "url": cfg["url"],
        "sync_mode": cfg["sync_mode"],
        "live_min_delta_mm": cfg["live_min_delta_mm"],
        "timeout_sec": cfg["timeout_sec"],
        "slot_mappings": cfg["slot_mappings"],
    }


def _normalize_printer_config(cfg: dict) -> dict:
    raw = cfg if isinstance(cfg, dict) else {}
    out = {
        "moonraker_url": str(raw.get("moonraker_url") or "").strip().rstrip("/"),
        "poll_interval_sec": 5.0,
        "filament_diameter_mm": 1.75,
        "cfs_autosync": bool(raw.get("cfs_autosync", False)),
        "cfs_material_writes": raw.get("cfs_material_writes") is True,
    }
    try:
        poll_raw = raw.get("poll_interval_sec", 5)
        out["poll_interval_sec"] = max(1.0, min(float(poll_raw if poll_raw is not None else 5), 60.0))
    except Exception:
        out["poll_interval_sec"] = 5.0
    try:
        diameter_raw = raw.get("filament_diameter_mm", 1.75)
        out["filament_diameter_mm"] = max(0.5, min(float(diameter_raw if diameter_raw is not None else 1.75), 5.0))
    except Exception:
        out["filament_diameter_mm"] = 1.75
    return out


def _printer_public_config() -> dict:
    return _normalize_printer_config(load_config())


def _spoolman_record_key(job_key: str, slot_id: str) -> str:
    return f"{str(job_key or '').strip()}:{str(slot_id or '').strip().upper()}"


def _stable_print_key(job_name: str, start_ts: float, end_ts: float, job_id: Optional[str] = None) -> str:
    """Build a stable print-instance key for idempotent per-slot sync records."""
    jid = str(job_id or "").strip()
    if jid:
        return f"moonraker:{jid}"
    safe_name = str(job_name or "").strip() or "unknown-job"
    try:
        start_i = int(float(start_ts or 0))
    except Exception:
        start_i = 0
    try:
        end_i = int(float(end_ts or 0))
    except Exception:
        end_i = 0
    return f"local:{safe_name}:{start_i}:0"


def _moonraker_current_job_id(print_stats: dict, virtual_sdcard: dict) -> str:
    """Best-effort current job id extraction across Moonraker/Creality variants."""
    candidates = []
    if isinstance(print_stats, dict):
        candidates.extend([print_stats.get("job_id"), print_stats.get("uid"), print_stats.get("id")])
    if isinstance(virtual_sdcard, dict):
        candidates.extend([virtual_sdcard.get("job_id"), virtual_sdcard.get("uid"), virtual_sdcard.get("id")])
        cpd = virtual_sdcard.get("cur_print_data")
        if isinstance(cpd, dict):
            candidates.extend([cpd.get("job_id"), cpd.get("uid"), cpd.get("id")])
    for val in candidates:
        s = str(val or "").strip()
        if s:
            return s
    return ""


def _parse_iso_ts(val: str) -> Optional[float]:
    try:
        # Accept "Z" and timezone offsets
        if val.endswith("Z"):
            dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
        else:
            dt = datetime.fromisoformat(val)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def _write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_name = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", delete=False) as tmp:
            tmp_name = tmp.name
            json.dump(data, tmp, indent=2, ensure_ascii=False)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_name, path)
    finally:
        if tmp_name and os.path.exists(tmp_name):
            os.unlink(tmp_name)


def _ensure_data_files() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    STATIC_DIR.mkdir(parents=True, exist_ok=True)

    if not PROFILES_PATH.exists():
        _write_json_atomic(
            PROFILES_PATH,
            {
                "PLA": {"density_g_cm3": 1.24, "notes": "Default profile"},
                "ABS": {"density_g_cm3": 1.04, "notes": "Default profile"},
                "PETG": {"density_g_cm3": 1.27, "notes": "Default profile"},
                "TPU": {"density_g_cm3": 1.20, "notes": "Default profile"},
                "ASA": {"density_g_cm3": 1.07, "notes": "Default profile"},
                "PA": {"density_g_cm3": 1.15, "notes": "Default profile"},
                "PC": {"density_g_cm3": 1.20, "notes": "Default profile"},
                "OTHER": {"density_g_cm3": 1.20, "notes": "Fallback"},
            },
        )

    if not CONFIG_PATH.exists():
        _write_json_atomic(
            CONFIG_PATH,
            {
                # Optional: set this to enable automatic job usage reading from Moonraker
                # Example: "http://PRINTER_IP:7125"
                "moonraker_url": "",
                "poll_interval_sec": 5,
                # Filament diameter used for mm->g conversion
                "filament_diameter_mm": 1.75,
                # If true, import material/color/name from detected CFS objects into local slots (read-only to printer)
                "cfs_autosync": False,
                "spoolman": _default_spoolman_config(),
            },
        )

    if not STATE_PATH.exists():
        slots: Dict[str, dict] = {}
        for s in DEFAULT_SLOTS:
            slots[s] = _model_dump(SlotState(slot=s))
        state = {
            "active_slot": "1A",
            "auto_mode": False,
            "slots": slots,
            "current_job": "",
            "current_job_filament_mm": 0,
            "current_job_filament_g": 0.0,
            "last_accounted_job_mm": 0,
            "last_accounted_slot": None,
            # per-slot usage history (newest first)
            "slot_history": {},
            # in-flight job attribution (persisted so a restart doesn't lose the active print)
            "job_track_name": "",
            "job_track_id": "",
            "job_track_started_at": 0.0,
            "job_track_last_mm": 0,
            "job_track_printer_used_mm": 0.0,
            "job_track_slot_mm": {},
            "job_track_slot_g": {},
            "job_track_last_state": "",
            "job_track_file_path": "",
            "job_track_last_file_position": 0,
            "job_track_file_size": 0,
            "job_track_extruder_mode": "relative",
            "job_track_last_e": 0.0,
            "job_track_parser_slot": "",
            "job_track_parser_tail": "",
            "job_track_spoolman_live_synced_mm": {},
            "job_track_spoolman_live_last_attempt_mm": {},
            "job_track_spoolman_live_seq": {},
            "job_track_spoolman_live_blocked": {},
            # snapshot from Moonraker history (global list)
            "moonraker_history": [],
            # local manual allocations for Moonraker history -> slots
            "moonraker_allocations": {},
            "spoolman_status": _default_spoolman_status(),
            "spoolman_sync_records": {},
            "updated_at": _now(),
        }
        _write_json_atomic(STATE_PATH, state)


def load_profiles() -> dict:
    _ensure_data_files()
    try:
        return json.loads(PROFILES_PATH.read_text())
    except Exception:
        return {}


def load_config() -> dict:
    _ensure_data_files()
    try:
        return json.loads(CONFIG_PATH.read_text())
    except Exception:
        return {
            "moonraker_url": "",
            "poll_interval_sec": 5,
            "filament_diameter_mm": 1.75,
            "cfs_autosync": False,
            "spoolman": _default_spoolman_config(),
        }


def _migrate_state_dict(data: dict) -> dict:
    """Make state.json tolerant to older/hand-edited formats."""
    if not isinstance(data, dict):
        return data

    # updated_at: allow ISO string
    if isinstance(data.get("updated_at"), str):
        ts = _parse_iso_ts(data["updated_at"])
        if ts is not None:
            data["updated_at"] = ts

    # Some users wrote last_update instead of updated_at
    if "updated_at" not in data and "last_update" in data:
        if data["last_update"] is None:
            data["updated_at"] = 0.0
        elif isinstance(data["last_update"], str):
            data["updated_at"] = _parse_iso_ts(data["last_update"]) or 0.0
        else:
            try:
                data["updated_at"] = float(data["last_update"])
            except Exception:
                data["updated_at"] = 0.0

    # Ensure new fields exist
    data.setdefault("current_job", data.get("job", {}).get("name", ""))
    data.setdefault("current_job_filament_mm", int(data.get("job", {}).get("used_mm", 0) or 0))
    data.setdefault("current_job_filament_g", float(data.get("job", {}).get("used_g", 0.0) or 0.0))
    data.setdefault("last_accounted_job_mm", int(data.get("last_accounted_job_mm", 0) or 0))
    data.setdefault("last_accounted_slot", data.get("last_accounted_slot"))

    # Slots: allow keys like "2A": {material,color,...} without slot field
    slots = data.get("slots", {}) or {}
    if isinstance(slots, dict):
        for slot_id, sd in list(slots.items()):
            if not isinstance(sd, dict):
                continue
            sd.setdefault("slot", slot_id)
            # allow 'color' key
            if "color" in sd and "color_hex" not in sd:
                sd["color_hex"] = sd.pop("color")
            # legacy key 'vendor' -> 'manufacturer'
            if "vendor" in sd and "manufacturer" not in sd:
                sd["manufacturer"] = sd.pop("vendor")
            # tolerate placeholders for material
            mat = sd.get("material")
            if isinstance(mat, str) and mat.strip() in ("", "-", "\u2014", "\u2013"):
                sd["material"] = "OTHER"
            # allow 'remaining_g' as int
            if "remaining_g" in sd and sd["remaining_g"] is not None:
                try:
                    sd["remaining_g"] = float(sd["remaining_g"])
                except Exception:
                    sd["remaining_g"] = None
            slots[slot_id] = sd
        # ensure all CFS banks exist (1A-4D)
        for sid in (
            "1A", "1B", "1C", "1D",
            "2A", "2B", "2C", "2D",
            "3A", "3B", "3C", "3D",
            "4A", "4B", "4C", "4D",
        ):
            if sid not in slots:
                slots[sid] = {
                    "slot": sid,
                    "material": "OTHER",
                    "color_hex": "#00aaff",
                    "name": "",
                    "manufacturer": "",
                    "remaining_g": 0.0,
                    "notes": "",
                }
        data["slots"] = slots

    data.setdefault("printer_connected", False)
    data.setdefault("printer_last_error", "")

    data.setdefault("cfs_connected", False)
    data.setdefault("cfs_last_update", 0.0)
    data.setdefault("cfs_active_slot", None)
    data.setdefault("cfs_slots", {})
    data.setdefault("cfs_raw", {})

    # --- history defaults ---
    data.setdefault("slot_history", {})
    data.setdefault("job_track_name", "")
    data.setdefault("job_track_id", "")
    data.setdefault("job_track_started_at", 0.0)
    data.setdefault("job_track_last_mm", 0)
    data.setdefault("job_track_printer_used_mm", 0.0)
    data.setdefault("job_track_slot_mm", {})
    data.setdefault("job_track_slot_g", {})
    data.setdefault("job_track_last_state", "")
    data.setdefault("job_track_file_path", "")
    data.setdefault("job_track_last_file_position", 0)
    data.setdefault("job_track_file_size", 0)
    data.setdefault("job_track_extruder_mode", "relative")
    data.setdefault("job_track_last_e", 0.0)
    data.setdefault("job_track_parser_slot", "")
    data.setdefault("job_track_parser_tail", "")
    data.setdefault("job_track_spoolman_live_synced_mm", {})
    data.setdefault("job_track_spoolman_live_last_attempt_mm", {})
    data.setdefault("job_track_spoolman_live_seq", {})
    data.setdefault("job_track_spoolman_live_blocked", {})

    # Moonraker history snapshot
    data.setdefault("moonraker_history", [])
    data.setdefault("moonraker_allocations", {})

    # Spoolman sync state
    status = data.get("spoolman_status")
    if not isinstance(status, dict):
        status = {}
    merged_status = _default_spoolman_status()
    merged_status.update(status)
    data["spoolman_status"] = merged_status

    records = data.get("spoolman_sync_records")
    if not isinstance(records, dict):
        records = {}
    for key, rec in list(records.items()):
        if not isinstance(rec, dict):
            records.pop(key, None)
            continue
        status_val = str(rec.get("status") or "").strip()
        if status_val not in SPOOLMAN_SYNC_STATUSES:
            rec["status"] = "failed" if status_val else "pending"
        records[key] = rec
    data["spoolman_sync_records"] = records

    return data


STATE_LOCK = threading.RLock()


def load_state() -> AppState:
    _ensure_data_files()
    try:
        data = json.loads(STATE_PATH.read_text())
        data = _migrate_state_dict(data)
        state = _model_validate(AppState, data)
        state._loaded_snapshot = _model_dump(state)
        return state
    except Exception as e:
        raise RuntimeError(f"State ledger is unreadable; preserve and reconcile {STATE_PATH}: {e}") from e


def _job_key(job_id: str, ts_end: Optional[float], job: str) -> str:
    """Build a stable key for a job in our local allocation store."""
    j = (job_id or "").strip() or (job or "").strip()
    try:
        te = float(ts_end) if ts_end is not None else 0.0
    except Exception:
        te = 0.0
    return f"{j}:{te:.0f}"


SETTLED_DETAIL_LIMIT = 500
_SETTLED_KEEP = {"status", "used_mm", "used_g", "spool_id", "job_key", "sync_phase", "audit_id", "attempts", "created_at", "updated_at", "synced_at", "total_mm_after", "settled_by", "slot"}


def _compact_settled_records(records: dict) -> dict:
    """Keep every deduplication key and unresolved record, bounding old settled details."""
    settled = [(key, rec) for key, rec in records.items() if isinstance(rec, dict)
               and not rec.get("details_archived") and (rec.get("status") == "synced" or rec.get("settled_by"))]
    if len(settled) <= SETTLED_DETAIL_LIMIT:
        return records
    newest = {key for key, _ in heapq.nlargest(SETTLED_DETAIL_LIMIT, settled, key=lambda item: float(item[1].get("updated_at") or item[1].get("created_at") or 0))}
    result = dict(records)
    for key, rec in settled:
        if key not in newest:
            result[key] = {field: value for field, value in rec.items() if field in _SETTLED_KEEP}
            result[key]["details_archived"] = True
    return result


def save_state(state: AppState) -> None:
    with STATE_LOCK:
        state.updated_at = _now()
        current = _model_dump(state)
        baseline = state._loaded_snapshot
        if baseline is not None and STATE_PATH.exists():
            latest = _model_dump(load_state())
            for field, value in current.items():
                if field == "spoolman_sync_records":
                    prior = baseline.get(field) or {}
                    merged = dict(latest.get(field) or {})
                    for key in prior.keys() | value.keys():
                        if prior.get(key) != value.get(key) or (key in prior) != (key in value):
                            if key in value:
                                merged[key] = value[key]
                            else:
                                merged.pop(key, None)
                    latest[field] = merged
                elif value != baseline.get(field):
                    latest[field] = value
            current = latest
            state.spoolman_sync_records = dict(current.get("spoolman_sync_records") or {})
        if baseline is None and STATE_PATH.exists():
            load_state()
        current["spoolman_sync_records"] = _compact_settled_records(current.get("spoolman_sync_records") or {})
        state.spoolman_sync_records = dict(current["spoolman_sync_records"])
        _write_json_atomic(STATE_PATH, current)
        state._loaded_snapshot = copy.deepcopy(_model_dump(state))


# --- Printer adapter (Dummy) ---
# Keep it minimal: this project is about material management.
# You can later replace these functions with real Moonraker/CFS actions.

def adapter_feed(mm: float) -> None:
    print(f"[ADAPTER] feed {mm}mm")


def adapter_retract(mm: float) -> None:
    print(f"[ADAPTER] retract {mm}mm")


# --- Conversion helpers ---

def mm_to_g(material: str, mm: float) -> float:
    cfg = load_config()
    d_mm = float(cfg.get("filament_diameter_mm", 1.75) or 1.75)
    profiles = load_profiles()
    density = float((profiles.get(material) or {}).get("density_g_cm3", 1.20))

    # grams = density(g/cm^3) * volume(cm^3)
    # volume = area * length
    # area(mm^2) = pi*(d/2)^2 ; to cm^2 => /100
    # length(mm) to cm => /10
    area_cm2 = math.pi * (d_mm / 2.0) ** 2 / 100.0
    length_cm = mm / 10.0
    g = density * area_cm2 * length_cm
    return float(max(0.0, g))


def _apply_job_usage(state: AppState, job_name: str, total_used_mm: int, slot_override: Optional[str] = None) -> None:
    """Update job counters.

    Note: We intentionally do NOT decrement remaining_g here anymore.
    Creality K2's CFS can change slots mid-print (multi-color). Accurate
    remaining deduction is handled by the per-slot tracker finalized at
    print end.
    """
    total_used_mm = int(max(0, total_used_mm))

    # Decide which slot to account against
    slot_id = slot_override or state.last_accounted_slot or state.active_slot

    # If job name changed, reset delta baseline
    if job_name != (state.current_job or ""):
        state.last_accounted_job_mm = 0

    delta_mm = max(0, total_used_mm - int(state.last_accounted_job_mm or 0))

    material = state.slots[slot_id].material

    # Update state
    state.current_job = job_name
    state.current_job_filament_mm = total_used_mm
    state.current_job_filament_g = mm_to_g(material, float(total_used_mm))
    state.last_accounted_job_mm = total_used_mm
    state.last_accounted_slot = slot_id


def _hist_push(state: AppState, slot_id: str, entry: dict, keep: int = 50) -> None:
    """Append a history entry for a slot (newest first)."""
    try:
        # Tag entries with the current spool epoch so UI can hide old-roll prints
        try:
            entry.setdefault("epoch", int(getattr(state.slots.get(slot_id), "spool_epoch", 0) or 0))
        except Exception:
            entry.setdefault("epoch", 0)
        h = state.slot_history.get(slot_id)
        if not isinstance(h, list):
            h = []
        h.insert(0, entry)
        state.slot_history[slot_id] = h[:keep]
    except Exception:
        # never fail the poll loop due to history
        pass


def _hist_upsert_by_src(state: AppState, slot_id: str, src: str, entry: dict, keep: int = 50) -> None:
    """Insert or replace a history entry identified by a stable _src marker.

    Used to show a "live" (in-progress) entry per slot during printing without
    spamming the history list.
    """
    try:
        if not src:
            _hist_push(state, slot_id, entry, keep=keep)
            return

        entry["_src"] = src

        # Tag entries with the current spool epoch so UI can hide old-roll prints
        try:
            entry.setdefault("epoch", int(getattr(state.slots.get(slot_id), "spool_epoch", 0) or 0))
        except Exception:
            entry.setdefault("epoch", 0)

        h = state.slot_history.get(slot_id)
        if not isinstance(h, list):
            h = []

        # Drop existing entries with same source marker
        h = [e for e in h if not (isinstance(e, dict) and e.get("_src") == src)]
        h.insert(0, entry)
        state.slot_history[slot_id] = h[:keep]
    except Exception:
        # never fail the poll loop due to history
        pass


def _inc_slot_epoch_consumed(state: AppState, slot_id: str, delta_g: float) -> None:
    """Increment the running consumed-total for the current spool epoch."""
    try:
        s = state.slots.get(slot_id)
        if not s:
            return
        s.spool_epoch_consumed_g_total = float(getattr(s, "spool_epoch_consumed_g_total", 0.0) or 0.0) + float(delta_g)
        state.slots[slot_id] = s
    except Exception:
        return


# --- Minimal Moonraker polling (optional) ---

def _http_get_json(url: str, timeout: float = 2.5) -> dict:
    # NOTE: FastAPI also exports a Request type; avoid name clash by using
    # UrlRequest for outbound HTTP requests.
    req = UrlRequest(url, headers={"User-Agent": "filament-manager/1.0"})
    with urlopen(req, timeout=timeout) as r:
        raw = r.read().decode("utf-8", errors="replace")
    return json.loads(raw)


_GCODE_E_RE = re.compile(r"(?:^|\s)E([-+]?(?:\d+(?:\.\d*)?|\.\d+))", re.IGNORECASE)
_GCODE_TOOL_DIRECT_RE = re.compile(r"^T([1-4])([A-D])(?:\s|$)", re.IGNORECASE)
_GCODE_TOOL_INDEX_RE = re.compile(r"^T([0-3])(?:\s|$)", re.IGNORECASE)


def _job_track_total_mm(state: AppState) -> int:
    try:
        return int(round(sum(float(v or 0) for v in (state.job_track_slot_mm or {}).values())))
    except Exception:
        return 0


def _moonraker_gcode_path(filename: str, virtual_sdcard: dict) -> str:
    candidates = []
    if isinstance(virtual_sdcard, dict):
        candidates.append(virtual_sdcard.get("file_path"))
        cpd = virtual_sdcard.get("cur_print_data")
        if isinstance(cpd, dict):
            candidates.extend([cpd.get("file_path"), cpd.get("filename"), cpd.get("name")])
    candidates.append(filename)
    for val in candidates:
        raw = str(val or "").strip()
        if not raw:
            continue
        raw = raw.replace("\\", "/")
        marker = "/gcodes/"
        if marker in raw:
            raw = raw.split(marker, 1)[1]
        elif raw.startswith("/"):
            raw = raw.rsplit("/", 1)[-1]
        return raw.lstrip("/")
    return ""


def _moonraker_file_url(base: str, gcode_path: str) -> str:
    base = str(base or "").strip().rstrip("/")
    safe_path = "/".join(quote(part, safe="") for part in str(gcode_path or "").split("/") if part)
    return f"{base}/server/files/gcodes/{safe_path}"


MAX_GCODE_RANGE = 1024 * 1024
MAX_GCODE_FULL_RESPONSE_PREFIX = 8 * 1024 * 1024
LOGGER = logging.getLogger(__name__)


def _http_get_text_range(url: str, start: int, end: int, timeout: float = 10.0) -> str:
    start_i = max(0, int(start or 0))
    end_i = max(start_i, int(end or 0))
    headers = {
        "User-Agent": "filament-manager/1.0",
        "Range": f"bytes={start_i}-{end_i}",
    }
    if end_i - start_i + 1 > MAX_GCODE_RANGE:
        raise ValueError("G-code range exceeds the download limit")
    req = UrlRequest(url, headers=headers)
    with urlopen(req, timeout=timeout) as r:
        status = int(getattr(r, "status", 200) or 200)
        length = end_i - start_i + 1
        if status == 200:
            if end_i + 1 > MAX_GCODE_FULL_RESPONSE_PREFIX:
                raise ValueError("Server ignored Range for a file beyond the safe prefix limit")
            data = r.read(end_i + 1)[start_i:end_i + 1]
        elif status == 206:
            headers = getattr(r, "headers", {})
            if not validate_content_range(headers.get("Content-Range", ""), start_i, end_i):
                raise ValueError("Invalid G-code Content-Range")
            data = r.read(length + 1)
        else:
            raise ValueError(f"Unexpected G-code HTTP status {status}")
    if len(data) != length:
        raise ValueError("Incomplete or oversized G-code range response")
    return data.decode("utf-8", errors="replace")


def _gcode_tool_to_slot(command: str) -> Optional[str]:
    return tool_slot(command_token(str(command or "").strip()))


def _parse_gcode_usage_chunk(
    state: AppState,
    text: str,
    *,
    fallback_slot: str = "",
    final: bool = False,
) -> int:
    chunk = f"{state.job_track_parser_tail or ''}{text or ''}"
    if not chunk:
        return 0
    if len(chunk) > 2 * MAX_GCODE_RANGE and "\n" not in chunk and "\r" not in chunk:
        state.job_track_evidence_error = "G-code line exceeds the parser limit"
        raise ValueError(state.job_track_evidence_error)

    lines = chunk.splitlines(keepends=True)
    if lines and not (chunk.endswith("\n") or chunk.endswith("\r")) and not final:
        state.job_track_parser_tail = lines.pop()
    else:
        state.job_track_parser_tail = ""

    current_slot = str(state.job_track_parser_slot or fallback_slot or state.cfs_active_slot or state.active_slot or "").strip().upper()
    mode = str(state.job_track_extruder_mode or "relative").strip().lower()
    if mode not in ("relative", "absolute"):
        mode = "relative"
    last_e = float(state.job_track_last_e or 0.0)
    retractions = dict(state.job_track_retractions or {})
    added_total = 0
    chunk_mm = {}

    for raw_line in lines:
        line = raw_line.split(";", 1)[0].strip()
        if not line:
            continue
        upper = line.upper()

        token = command_token(upper)
        slot = tool_slot(token)
        if slot:
            current_slot = slot
            continue
        if token.startswith("T") or (not token and upper.startswith("T")):
            current_slot = "?"
            state.job_track_evidence_error = f"Unsupported tool command: {token or upper.split()[0]}"
            continue

        if token == "M83":
            mode = "relative"
            continue
        if token == "M82":
            mode = "absolute"
            continue
        if token == "G92":
            e_match = _GCODE_E_RE.search(upper)
            if e_match:
                try:
                    last_e = float(e_match.group(1))
                except Exception:
                    last_e = 0.0
            continue
        if token not in ("G0", "G1"):
            continue

        e_match = _GCODE_E_RE.search(upper)
        if not e_match:
            continue
        try:
            e_val = float(e_match.group(1))
        except Exception:
            continue

        if mode == "absolute":
            delta = e_val - last_e
            last_e = e_val
        else:
            delta = e_val
        slot_id = current_slot if current_slot in DEFAULT_SLOTS else ("" if current_slot == "?" else fallback_slot)
        if delta < 0 and slot_id:
            retractions[slot_id] = retractions.get(slot_id, 0.0) - delta
            continue
        if delta > 0 and slot_id:
            repaid = min(delta, retractions.get(slot_id, 0.0))
            delta -= repaid
            retractions[slot_id] = retractions.get(slot_id, 0.0) - repaid
        if delta <= 0:
            continue
        if not slot_id:
            continue
        delta_mm = float(delta)
        if delta_mm <= 0:
            continue
        state.job_track_slot_mm[slot_id] = float(state.job_track_slot_mm.get(slot_id, 0.0)) + delta_mm
        added_total += int(round(delta_mm))
        chunk_mm[slot_id] = chunk_mm.get(slot_id, 0.0) + delta_mm

    # Conversion is linear; aggregate moves and compute each material once per chunk.
    factors = {}
    for slot_id, amount in chunk_mm.items():
        try:
            mat = state.slots.get(slot_id).material if slot_id in state.slots else "OTHER"
            if mat not in factors:
                factors[mat] = float(mm_to_g(str(mat), 1.0))
            g_delta = factors[mat] * amount
        except Exception:
            LOGGER.exception("G-code conversion failed for slot %s", slot_id)
            state.job_track_evidence_error = f"Conversion failed for slot {slot_id}"
            continue
        if g_delta > 0:
            state.job_track_slot_g[slot_id] = float(state.job_track_slot_g.get(slot_id, 0.0)) + g_delta
            _inc_slot_epoch_consumed(state, slot_id, float(g_delta))

    state.job_track_retractions = retractions
    state.job_track_parser_slot = current_slot
    state.job_track_extruder_mode = mode
    state.job_track_last_e = float(last_e)
    return added_total


def _track_usage_from_gcode_file(
    state: AppState,
    *,
    base_url: str,
    filename: str,
    virtual_sdcard: dict,
    file_position: int,
    fallback_slot: str,
) -> bool:
    gcode_path = _moonraker_gcode_path(filename, virtual_sdcard)
    if not gcode_path:
        return False

    if state.job_track_file_path and state.job_track_file_path != gcode_path:
        state.job_track_evidence_error = "G-code file changed during the tracked print"
        raise ValueError(state.job_track_evidence_error)
    state.job_track_file_path = gcode_path

    last_pos = int(state.job_track_last_file_position or 0)
    curr_pos = int(max(0, file_position or 0))
    if curr_pos < last_pos:
        state.job_track_evidence_error = "G-code position moved backwards; print identity is ambiguous"
        raise ValueError(state.job_track_evidence_error)
    if curr_pos == last_pos:
        return True

    url = _moonraker_file_url(base_url, gcode_path)
    while last_pos < curr_pos:
        next_pos = min(curr_pos, last_pos + MAX_GCODE_RANGE)
        chunk = _http_get_text_range(url, last_pos, next_pos - 1)
        _parse_gcode_usage_chunk(state, chunk, fallback_slot=fallback_slot)
        last_pos = next_pos
        state.job_track_last_file_position = last_pos
    state.job_track_last_mm = _job_track_total_mm(state)
    return True


def _finish_gcode_usage_tracking(
    state: AppState,
    *,
    base_url: str,
    fallback_slot: str,
    completed: bool,
) -> None:
    if not completed:
        _parse_gcode_usage_chunk(state, "", fallback_slot=fallback_slot, final=True)
        state.job_track_last_mm = _job_track_total_mm(state)
        return
    gcode_path = str(state.job_track_file_path or "").strip()
    file_size = int(state.job_track_file_size or 0)
    last_pos = int(state.job_track_last_file_position or 0)
    if not gcode_path or file_size <= 0:
        raise ValueError("Final G-code path or size is unavailable; accounting is waiting for complete evidence")
    if last_pos > file_size:
        raise ValueError("Parsed G-code position exceeds the reported file size")
    url = _moonraker_file_url(base_url, gcode_path)
    while last_pos < file_size:
        next_pos = min(file_size, last_pos + MAX_GCODE_RANGE)
        chunk = _http_get_text_range(url, last_pos, next_pos - 1)
        _parse_gcode_usage_chunk(state, chunk, fallback_slot=fallback_slot, final=next_pos == file_size)
        last_pos = next_pos
        state.job_track_last_file_position = last_pos
    _parse_gcode_usage_chunk(state, "", fallback_slot=fallback_slot, final=True)
    state.job_track_last_mm = _job_track_total_mm(state)


class SpoolmanTimeoutError(Exception):
    pass


class SpoolmanHttpError(Exception):
    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code


def _spoolman_build_url(path: str, cfg: Optional[dict] = None) -> str:
    scfg = _normalize_spoolman_config(cfg or load_config())
    base = scfg.get("url") or ""
    if not base:
        raise SpoolmanHttpError(0, "Spoolman URL is not configured")
    p = str(path or "").strip()
    if not p.startswith("/"):
        p = "/" + p
    if not p.startswith("/api/v1/") and p != "/api/v1":
        p = "/api/v1" + p
    return base.rstrip("/") + p


def _spoolman_request_json(path: str, *, method: str = "GET", payload: Optional[dict] = None, cfg: Optional[dict] = None) -> dict:
    scfg = _normalize_spoolman_config(cfg or load_config())
    url = _spoolman_build_url(path, scfg)
    data = None
    headers = {"User-Agent": "spoolman-cfs-sync/0.1"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = UrlRequest(url, data=data, headers=headers, method=method.upper())
    try:
        with urlopen(req, timeout=float(scfg.get("timeout_sec", 5) or 5)) as r:
            raw = r.read().decode("utf-8", errors="replace")
        return json.loads(raw) if raw.strip() else {}
    except (socket.timeout, TimeoutError) as e:
        raise SpoolmanTimeoutError(str(e) or "Spoolman request timed out") from e
    except HTTPError as e:
        try:
            body = e.read().decode("utf-8", errors="replace")
        except Exception:
            body = ""
        raise SpoolmanHttpError(int(e.code or 0), body or str(e)) from e
    except URLError as e:
        reason = getattr(e, "reason", "")
        if isinstance(reason, socket.timeout):
            raise SpoolmanTimeoutError(str(reason) or "Spoolman request timed out") from e
        raise SpoolmanHttpError(0, str(reason or e)) from e


def _spoolman_health(cfg: Optional[dict] = None) -> dict:
    return _spoolman_request_json("/health", cfg=cfg)


def _spoolman_get_spool(spool_id: int, cfg: Optional[dict] = None) -> dict:
    return _spoolman_request_json(f"/spool/{int(spool_id)}", cfg=cfg)


def _spoolman_list_spools(cfg: Optional[dict] = None) -> list:
    data = _spoolman_request_json("/spool", cfg=cfg)
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("items", "results", "spools", "data"):
            val = data.get(key)
            if isinstance(val, list):
                return val
    return []


def _spoolman_use_spool(spool_id: int, used_mm: float, cfg: Optional[dict] = None) -> dict:
    return _spoolman_request_json(
        f"/spool/{int(spool_id)}/use",
        method="PUT",
        payload={"use_length": float(max(0.0, used_mm))},
        cfg=cfg,
    )


# ---- Print audit persistence and evidence ----

def _empty_audit_store() -> dict:
    return {"version": 1, "active": None, "completed": []}


def _audit_bound_event_history(audit: dict) -> dict:
    events = audit.get("events") if isinstance(audit.get("events"), list) else []
    latest_index_by_key = {
        str(event.get("record_key")): index
        for index, event in enumerate(events)
        if isinstance(event, dict) and str(event.get("record_key") or "")
    }
    events = [
        event for index, event in enumerate(events)
        if not isinstance(event, dict)
        or not str(event.get("record_key") or "")
        or latest_index_by_key[str(event.get("record_key"))] == index
    ]
    try:
        dropped = max(0, int(audit.get("events_dropped") or 0))
    except Exception:
        dropped = 0
    if len(events) > AUDIT_EVENT_RETENTION:
        dropped += len(events) - AUDIT_EVENT_RETENTION
        events = events[-AUDIT_EVENT_RETENTION:]
    audit["events"] = events
    audit["events_dropped"] = dropped
    return audit


def load_audits() -> dict:
    with AUDIT_LOCK:
        try:
            raw = json.loads(AUDITS_PATH.read_text())
        except FileNotFoundError:
            return _empty_audit_store()
        except Exception as e:
            raise RuntimeError(f"Audit ledger is unreadable; preserve and reconcile {AUDITS_PATH}: {e}") from e
        if not isinstance(raw, dict):
            raise RuntimeError(f"Audit ledger has invalid contents: {AUDITS_PATH}")
        completed = raw.get("completed")
        if not isinstance(completed, list):
            completed = []
        active = raw.get("active") if isinstance(raw.get("active"), dict) else None
        if isinstance(active, dict):
            _audit_bound_event_history(active)
        bounded_completed = []
        for audit in completed[:AUDIT_RETENTION]:
            if isinstance(audit, dict):
                bounded_completed.append(_audit_bound_event_history(audit))
        return {"version": 1, "active": active, "completed": bounded_completed}


def save_audits(store: dict) -> None:
    with AUDIT_LOCK:
        if AUDITS_PATH.exists():
            load_audits()
        completed = store.get("completed") if isinstance(store, dict) else []
        active = store.get("active") if isinstance(store.get("active"), dict) else None
        if isinstance(active, dict):
            _audit_bound_event_history(active)
        bounded_completed = []
        for audit in list(completed if isinstance(completed, list) else [])[:AUDIT_RETENTION]:
            if isinstance(audit, dict):
                bounded_completed.append(_audit_bound_event_history(audit))
        payload = {
            "version": 1,
            "active": active,
            "completed": bounded_completed,
        }
        _write_json_atomic(AUDITS_PATH, payload)


def _audit_configured(cfg: dict) -> bool:
    mappings = cfg.get("slot_mappings") if isinstance(cfg.get("slot_mappings"), dict) else {}
    return bool(str(cfg.get("url") or "").strip()) and any(
        isinstance(v, int) and not isinstance(v, bool) and v > 0 for v in mappings.values()
    )


def _audit_sync_config(cfg: dict) -> dict:
    mappings = cfg.get("slot_mappings") if isinstance(cfg.get("slot_mappings"), dict) else {}
    return {
        "url": str(cfg.get("url") or "").strip().rstrip("/"),
        "enabled": bool(cfg.get("enabled", False)),
        "dry_run": bool(cfg.get("dry_run", True)),
        "auto_fix": cfg.get("auto_fix") is True,
        "sync_mode": "live" if str(cfg.get("sync_mode") or "") == "live" else "post_print",
        "live_min_delta_mm": float(cfg.get("live_min_delta_mm", 100.0) or 100.0),
        "timeout_sec": float(cfg.get("timeout_sec", 5.0) or 5.0),
        "slot_mappings": {
            sid: (int(value) if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None)
            for sid, value in mappings.items()
            if sid in DEFAULT_SLOTS
        },
    }


def _audit_number(value: Any) -> Optional[float]:
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except Exception:
        return None


def _audit_first_number(data: dict, *keys: str) -> Optional[float]:
    for key in keys:
        if key in data:
            value = _audit_number(data.get(key))
            if value is not None:
                return value
    return None


def _audit_spool_identity(spool: dict) -> dict:
    filament = spool.get("filament") if isinstance(spool.get("filament"), dict) else {}
    vendor = filament.get("vendor")
    if isinstance(vendor, dict):
        vendor = vendor.get("name") or vendor.get("title")
    return {
        "filament_id": filament.get("id") or spool.get("filament_id"),
        "name": spool.get("filament_name") or spool.get("name") or filament.get("name") or filament.get("label") or "",
        "material": spool.get("material") or filament.get("material") or "",
        "vendor": vendor if isinstance(vendor, str) else (spool.get("vendor") or ""),
        "color_hex": spool.get("color_hex") or spool.get("color") or filament.get("color_hex") or filament.get("color") or "",
    }


def _audit_snapshot_spool(spool_id: int, cfg: dict) -> dict:
    captured_at = _now()
    try:
        spool = _spoolman_get_spool(int(spool_id), cfg)
        if not isinstance(spool, dict):
            raise ValueError("Spoolman returned a non-object spool response")
        if _audit_first_number(spool, "id") != int(spool_id):
            raise ValueError("Spoolman returned an unexpected spool identity")
        return {
            "spool_id": int(spool_id),
            "captured_at": captured_at,
            "available": True,
            "error": "",
            "used_length_mm": _audit_first_number(spool, "used_length", "used_length_mm"),
            "remaining_length_mm": _audit_first_number(spool, "remaining_length", "remaining_length_mm", "length_remaining"),
            "used_weight_g": _audit_first_number(spool, "used_weight", "used_weight_g"),
            "remaining_weight_g": _audit_first_number(spool, "remaining_weight", "remaining_weight_g", "weight_remaining"),
            "filament": _audit_spool_identity(spool),
        }
    except Exception as e:
        return {
            "spool_id": int(spool_id),
            "captured_at": captured_at,
            "available": False,
            "error": str(e),
            "used_length_mm": None,
            "remaining_length_mm": None,
            "used_weight_g": None,
            "remaining_weight_g": None,
            "filament": {},
        }


def _audit_snapshot_spools(spool_ids: Any, cfg: dict) -> dict:
    """Capture distinct spools concurrently so one unreachable server does not serialize timeouts."""
    normalized_ids = set()
    for spool_id in spool_ids or []:
        try:
            value = int(spool_id)
        except Exception:
            continue
        if value > 0:
            normalized_ids.add(value)
    ids = sorted(normalized_ids)
    if not ids:
        return {}
    if len(ids) == 1:
        return {str(ids[0]): _audit_snapshot_spool(ids[0], cfg)}
    with ThreadPoolExecutor(max_workers=min(8, len(ids)), thread_name_prefix="audit-snapshot") as executor:
        futures = {spool_id: executor.submit(_audit_snapshot_spool, spool_id, cfg) for spool_id in ids}
        return {str(spool_id): futures[spool_id].result() for spool_id in ids}


def _audit_id(print_key: str) -> str:
    digest = hashlib.sha256(str(print_key).encode("utf-8", errors="replace")).hexdigest()[:20]
    return f"audit-{digest}"


def _audit_matches(active: dict, job_name: str, start_ts: float, job_id: str) -> bool:
    active_job_id = str(active.get("job_id") or "").strip()
    if active_job_id and job_id:
        return active_job_id == job_id
    try:
        same_start = abs(float(active.get("started_at") or 0.0) - float(start_ts or 0.0)) < 1.0
    except Exception:
        same_start = False
    return same_start and str(active.get("filename") or "") == str(job_name or "")


def _audit_complete_in_store(store: dict, audit: dict) -> None:
    completed = [a for a in (store.get("completed") or []) if isinstance(a, dict) and a.get("audit_id") != audit.get("audit_id")]
    completed.insert(0, audit)
    store["completed"] = completed[:AUDIT_RETENTION]
    store["active"] = None


def _audit_interrupt_active(store: dict, reason: str) -> None:
    active = store.get("active")
    if not isinstance(active, dict):
        return
    active["status"] = "completed"
    active["result"] = "interrupted"
    active["completed_at"] = _now()
    active["verdict"] = "inconclusive"
    active["reasoning"] = "The print lifecycle was interrupted before final reconciliation and snapshots could complete."
    warnings = list(active.get("warnings") or [])
    if reason not in warnings:
        warnings.append(reason)
    dropped = int(active.get("events_dropped") or 0)
    if dropped > 0:
        warnings.append(f"Audit event retention omitted {dropped} oldest event{'s' if dropped != 1 else ''}.")
    active["warnings"] = warnings
    _audit_complete_in_store(store, active)


def _audit_ensure_active(
    state: AppState,
    cfg: dict,
    job_name: str,
    start_ts: float,
    job_id: str = "",
    *,
    late_tracking: bool = False,
) -> Optional[dict]:
    if not str(job_name or "").strip():
        return None
    late_tracking = bool(late_tracking or _job_track_total_mm(state) > 0)
    start_key = _live_spoolman_print_key(job_name, start_ts, job_id=job_id)
    if not state.job_track_start_key and not late_tracking:
        state.job_track_start_key = start_key
        state.job_track_start_config = _audit_sync_config(cfg)
    if isinstance(state.job_track_start_config, dict) and state.job_track_name == job_name and abs(float(state.job_track_started_at or 0) - float(start_ts or 0)) < 1:
        cfg = {**cfg, **state.job_track_start_config}
    with AUDIT_LOCK:
        store = load_audits()
        active = store.get("active")
        if isinstance(active, dict) and _audit_matches(active, job_name, start_ts, job_id):
            if job_id and not str(active.get("job_id") or "").strip():
                active["job_id"] = job_id
                active["print_key"] = _stable_print_key(job_name, start_ts, 0.0, job_id=job_id)
                store["active"] = active
                save_audits(store)
            return active
        if isinstance(active, dict):
            _audit_interrupt_active(store, "A new print started before this audit could be finalized.")
            if not _audit_configured(cfg):
                save_audits(store)
                return None
        elif not _audit_configured(cfg):
            return None

        print_key = _stable_print_key(job_name, start_ts, 0.0, job_id=job_id)
        frozen = _audit_sync_config(cfg)
        spool_ids = sorted({int(v) for v in frozen["slot_mappings"].values() if v})
        before = _audit_snapshot_spools(spool_ids, cfg)
        warnings = []
        if late_tracking:
            warnings.append("Tracking began after the print had already started; the initial inventory snapshot may be late.")
        for snapshot in before.values():
            if not snapshot.get("available"):
                warnings.append(f"Starting snapshot for spool #{snapshot.get('spool_id')} was unavailable: {snapshot.get('error')}")
            elif snapshot.get("used_length_mm") is None:
                warnings.append(f"Starting snapshot for spool #{snapshot.get('spool_id')} has no used_length field.")
        audit = {
            "audit_id": _audit_id(print_key),
            "print_key": print_key,
            "job_id": str(job_id or ""),
            "filename": str(job_name),
            "started_at": float(start_ts or _now()),
            "completed_at": None,
            "result": "printing",
            "status": "active",
            "verdict": "in_progress",
            "reasoning": "The print is active; final reconciliation and inventory evidence are pending.",
            "config": frozen,
            "snapshots": {"before": before, "after": {}},
            "expected": {"slots": {}, "spools": {}, "total_mm": 0.0, "moonraker_cap_mm": 0.0},
            "observed": {"spools": {}, "total_mm": None},
            "events": [],
            "events_dropped": 0,
            "warnings": warnings,
            "late_tracking": bool(late_tracking),
        }
        store["active"] = audit
        save_audits(store)
        return audit


def _audit_cfg_for_print(state: AppState, cfg: dict, job_name: str, start_ts: float, job_id: str = "") -> tuple[dict, Optional[dict]]:
    active = _audit_ensure_active(state, cfg, job_name, start_ts, job_id, late_tracking=False)
    frozen = state.job_track_start_config if state.job_track_start_key else None
    if not isinstance(frozen, dict):
        out = dict(cfg)
        out["enabled"] = False
        out["dry_run"] = True
        out["slot_mappings"] = {}
        return out, active
    out = dict(cfg)
    if isinstance(active, dict) and not str((active.get("config") or {}).get("url") or "").strip():
        frozen = dict(frozen, url="")
    frozen_url = str(frozen.get("url") or "").strip().rstrip("/")
    out["url"] = frozen_url
    for key in ("sync_mode", "live_min_delta_mm", "timeout_sec"):
        if key in frozen:
            out[key] = frozen[key]
    out["slot_mappings"] = dict(frozen.get("slot_mappings") or {})
    # Current controls may only reduce write authority. A print that started
    # disabled/dry-run cannot be armed mid-print, while either current safety
    # control immediately stops real writes.
    out["enabled"] = bool(frozen_url) and bool(frozen.get("enabled", False)) and bool(cfg.get("enabled", False))
    out["dry_run"] = not bool(frozen_url) or bool(frozen.get("dry_run", True)) or bool(cfg.get("dry_run", True))
    return out, active


def _audit_compact_response(value: Any) -> Any:
    if isinstance(value, dict):
        allowed = ("id", "used_length", "remaining_length", "used_weight", "remaining_weight", "message", "detail")
        return {k: _audit_compact_response(value[k]) for k in allowed if k in value}
    if isinstance(value, list):
        return [_audit_compact_response(v) for v in value[:10]]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _audit_record_event(key: str, record: dict) -> None:
    audit_id = str(record.get("audit_id") or "").strip()
    if not audit_id:
        return
    with AUDIT_LOCK:
        store = load_audits()
        target = store.get("active")
        location = "active"
        if not isinstance(target, dict) or target.get("audit_id") != audit_id:
            target = next((a for a in store.get("completed", []) if isinstance(a, dict) and a.get("audit_id") == audit_id), None)
            location = "completed"
        if not isinstance(target, dict):
            return
        event = {
            "record_key": key,
            "at": float(record.get("updated_at") or _now()),
            "phase": str(record.get("sync_phase") or "post_print"),
            "origin": str(record.get("origin") or "manual"),
            "slot": str(record.get("slot") or ""),
            "spool_id": record.get("spool_id"),
            "used_mm": float(record.get("used_mm") or 0.0),
            "status": str(record.get("status") or ""),
            "attempts": int(record.get("attempts") or 0),
            "error": str(record.get("error") or ""),
        }
        if "spoolman_response" in record:
            event["spoolman_response"] = _audit_compact_response(record.get("spoolman_response"))
        if "spoolman_validation" in record:
            event["spoolman_validation"] = _audit_compact_response(record.get("spoolman_validation"))
        events = [
            existing for existing in (target.get("events") or [])
            if not isinstance(existing, dict) or str(existing.get("record_key") or "") != key
        ]
        events.append(event)
        dropped = max(0, len(events) - AUDIT_EVENT_RETENTION)
        if dropped:
            events = events[-AUDIT_EVENT_RETENTION:]
        target["events"] = events
        target["events_dropped"] = int(target.get("events_dropped") or 0) + dropped
        if location == "active":
            store["active"] = target
        save_audits(store)


def _capped_slot_usage(state: AppState, printer_total_mm: Optional[float] = None) -> tuple[dict, float, float]:
    slot_mm = getattr(state, "job_track_slot_mm", {}) if isinstance(getattr(state, "job_track_slot_mm", {}), dict) else {}
    parsed_total = sum(max(0.0, float(v or 0.0)) for v in slot_mm.values())
    try:
        printer_total = float(printer_total_mm if printer_total_mm is not None else getattr(state, "job_track_printer_used_mm", 0.0) or 0.0)
    except Exception:
        printer_total = 0.0
    scale = 1.0
    if parsed_total > 0 and printer_total > 0 and parsed_total > printer_total:
        scale = max(0.0, min(1.0, printer_total / parsed_total))
    capped = {}
    for sid, value in slot_mm.items():
        try:
            amount = max(0.0, float(value or 0.0) * scale)
        except Exception:
            amount = 0.0
        if amount > 0 and str(sid).upper() in DEFAULT_SLOTS:
            capped[str(sid).upper()] = float(round(amount, 3))
    return capped, float(round(parsed_total, 3)), float(round(max(0.0, printer_total), 3))


def _audit_finalize(
    state: AppState,
    cfg: dict,
    job_name: str,
    start_ts: float,
    end_ts: float,
    result: str,
    job_id: str = "",
    printer_total_mm: Optional[float] = None,
) -> Optional[dict]:
    with AUDIT_LOCK:
        store = load_audits()
        audit = store.get("active")
        if not isinstance(audit, dict):
            completed = next((a for a in store.get("completed", []) if isinstance(a, dict) and _audit_matches(a, job_name, start_ts, job_id)), None)
            if completed is not None:
                return completed
        if not isinstance(audit, dict) or not _audit_matches(audit, job_name, start_ts, job_id):
            audit = _audit_ensure_active(state, cfg, job_name, start_ts, job_id, late_tracking=True)
            store = load_audits()
        if not isinstance(audit, dict):
            return None

        frozen = audit.get("config") if isinstance(audit.get("config"), dict) else {}
        mappings = frozen.get("slot_mappings") if isinstance(frozen.get("slot_mappings"), dict) else {}
        enabled = bool(frozen.get("enabled", False))
        dry_run = bool(frozen.get("dry_run", True))
        slot_expected, parsed_total, cap_total = _capped_slot_usage(state, printer_total_mm)
        spool_expected: dict[str, float] = {}
        evidence_missing = bool(audit.get("late_tracking"))
        warnings = list(audit.get("warnings") or [])
        for sid, amount in slot_expected.items():
            spool_id = mappings.get(sid)
            if not spool_id:
                evidence_missing = True
                warnings.append(f"CFS slot {sid} used {amount:.3f} mm but had no frozen Spoolman mapping.")
                continue
            key = str(int(spool_id))
            spool_expected[key] = spool_expected.get(key, 0.0) + amount

        current_cfg = _normalize_spoolman_config(load_config())
        current_mappings = current_cfg.get("slot_mappings") if isinstance(current_cfg.get("slot_mappings"), dict) else {}
        changed_slots = [sid for sid in DEFAULT_SLOTS if current_mappings.get(sid) != mappings.get(sid)]
        if changed_slots:
            warnings.append("Mappings changed during the print; reconciliation used the frozen mappings for: " + ", ".join(changed_slots))

        sync_records = getattr(state, "spoolman_sync_records", {})
        audit_records = []
        audit_record_keys = set()
        if isinstance(sync_records, dict):
            for record_key, record in sync_records.items():
                if not isinstance(record, dict) or str(record.get("audit_id") or "") != str(audit.get("audit_id") or ""):
                    continue
                audit_records.append(record)
                audit_record_keys.add(str(record_key))
        for event in audit.get("events", []):
            record_key = str(event.get("record_key") or "") if isinstance(event, dict) else ""
            if not record_key or record_key in audit_record_keys:
                continue
            fallback_record = dict(event)
            fallback_record["sync_phase"] = event.get("phase")
            audit_records.append(fallback_record)
        event_spools = {
            int(record.get("spool_id")) for record in audit_records
            if isinstance(record.get("spool_id"), int) and record.get("spool_id") > 0
        }
        before = audit.get("snapshots", {}).get("before", {}) if isinstance(audit.get("snapshots"), dict) else {}
        snapshot_ids = {int(k) for k in before.keys() if str(k).isdigit()} | event_spools | {int(k) for k in spool_expected.keys()}
        after = _audit_snapshot_spools(snapshot_ids, cfg)

        observed_spools = {}
        observed_total = 0.0
        comparable_count = 0
        discrepancies = []
        for spool_id in sorted(snapshot_ids):
            key = str(spool_id)
            b = before.get(key) if isinstance(before, dict) else None
            a = after.get(key)
            expected = float(spool_expected.get(key, 0.0) or 0.0)
            inventory_expected = expected if enabled and not dry_run else 0.0
            observed = None
            if isinstance(b, dict) and isinstance(a, dict) and b.get("available") and a.get("available"):
                before_used = _audit_number(b.get("used_length_mm"))
                after_used = _audit_number(a.get("used_length_mm"))
                if before_used is not None and after_used is not None:
                    observed = float(round(after_used - before_used, 3))
                    observed_total += observed
                    comparable_count += 1
            if observed is None:
                evidence_missing = True
                warnings.append(f"Spool #{spool_id} lacks comparable before/after used_length evidence.")
            elif abs(observed - inventory_expected) > 1.0:
                discrepancies.append((spool_id, inventory_expected, observed))
            observed_spools[key] = {
                "expected_mm": float(round(expected, 3)),
                "expected_inventory_change_mm": float(round(inventory_expected, 3)),
                "observed_mm": observed,
                "difference_mm": (float(round(observed - inventory_expected, 3)) if observed is not None else None),
            }

        for record in audit_records:
            status = str(record.get("status") or "")
            if status in ("timeout_uncertain", "conflict", "failed", "skipped_invalid_spool", "skipped_unmapped"):
                warning = f"{record.get('sync_phase')} record for slot {record.get('slot')} ended as {status}."
                if record.get("error"):
                    warning += " " + str(record.get("error"))
                warnings.append(warning)
            if status == "skipped_invalid_spool":
                evidence_missing = True

        dropped = int(audit.get("events_dropped") or 0)
        if dropped > 0:
            warnings.append(f"Audit event retention omitted {dropped} oldest event{'s' if dropped != 1 else ''}.")

        total_expected = float(round(sum(slot_expected.values()), 3))
        normalized_result = str(result or "unknown").lower()
        verdict, reasoning = audit_verdict(
            result=normalized_result, missing=evidence_missing or comparable_count < len(snapshot_ids),
            discrepancies=bool(discrepancies), total=total_expected, enabled=enabled, dry_run=dry_run,
        )
        if discrepancies and verdict == "needs_attention":
            parts = [f"spool #{sid}: expected inventory change {expected:.3f} mm, observed {observed:.3f} mm" for sid, expected, observed in discrepancies]
            reasoning += " (" + "; ".join(parts) + ")."

        audit["completion_verdict"] = verdict
        if state.job_track_evidence_error:
            warnings.append(state.job_track_evidence_error)
        audit["completed_at"] = float(end_ts or _now())
        audit["result"] = normalized_result
        audit["status"] = "completed"
        audit["verdict"] = verdict
        audit["reasoning"] = reasoning
        audit["warnings"] = list(dict.fromkeys(warnings))
        audit["snapshots"] = {"before": before, "after": after}
        audit["expected"] = {
            "slots": slot_expected,
            "spools": {k: float(round(v, 3)) for k, v in spool_expected.items()},
            "total_mm": total_expected,
            "parsed_total_mm": parsed_total,
            "moonraker_cap_mm": cap_total,
        }
        audit["observed"] = {
            "spools": observed_spools,
            "total_mm": (float(round(observed_total, 3)) if comparable_count else None),
        }
        _audit_complete_in_store(store, audit)
        save_audits(store)
        return audit


def _audit_summary(audit: dict) -> dict:
    before = audit.get("snapshots", {}).get("before", {}) if isinstance(audit.get("snapshots"), dict) else {}
    expected = audit.get("expected") if isinstance(audit.get("expected"), dict) else {}
    observed = audit.get("observed") if isinstance(audit.get("observed"), dict) else {}
    return {
        "audit_id": audit.get("audit_id"),
        "filename": audit.get("filename"),
        "result": audit.get("result"),
        "started_at": audit.get("started_at"),
        "completed_at": audit.get("completed_at"),
        "spool_count": len(before),
        "expected_mm": expected.get("total_mm", 0.0),
        "observed_mm": observed.get("total_mm"),
        "verdict": audit.get("verdict", "in_progress"),
        "warning_count": len(audit.get("warnings") or []),
    }


def _audit_expected_inventory_change(audit: dict, spool_id: int) -> Optional[float]:
    """Return the audited inventory delta for one spool, preserving old audits."""
    key = str(int(spool_id))
    observed = audit.get("observed") if isinstance(audit.get("observed"), dict) else {}
    metrics = observed.get("spools") if isinstance(observed.get("spools"), dict) else {}
    metric = metrics.get(key) if isinstance(metrics.get(key), dict) else {}
    recorded = _audit_number(metric.get("expected_inventory_change_mm"))
    if recorded is not None:
        return float(round(recorded, 3))

    expected = audit.get("expected") if isinstance(audit.get("expected"), dict) else {}
    spools = expected.get("spools") if isinstance(expected.get("spools"), dict) else {}
    raw_expected = _audit_number(spools.get(key))
    if raw_expected is None:
        return None
    frozen = audit.get("config") if isinstance(audit.get("config"), dict) else {}
    return float(round(raw_expected if bool(frozen.get("enabled")) and not bool(frozen.get("dry_run")) else 0.0, 3))


def _audit_source_slots(audit: dict, spool_id: int) -> list[str]:
    frozen = audit.get("config") if isinstance(audit.get("config"), dict) else {}
    mappings = frozen.get("slot_mappings") if isinstance(frozen.get("slot_mappings"), dict) else {}
    slots = []
    for slot, mapped_id in mappings.items():
        try:
            if int(mapped_id) == int(spool_id):
                slots.append(str(slot).upper())
        except Exception:
            continue
    return sorted(set(slots))


def _audit_spool_records(audit: dict, state: Optional[AppState], spool_id: int) -> list[dict]:
    """Read current records plus retained audit events for one audited spool."""
    audit_id = str(audit.get("audit_id") or "")
    records = []
    known_keys = set()
    stored = getattr(state, "spoolman_sync_records", {}) if state is not None else {}
    if isinstance(stored, dict):
        for record_key, record in stored.items():
            if not isinstance(record, dict) or str(record.get("audit_id") or "") != audit_id:
                continue
            try:
                matches_spool = int(record.get("spool_id")) == int(spool_id)
            except Exception:
                matches_spool = False
            if matches_spool:
                records.append(record)
                known_keys.add(str(record_key))
    for event in audit.get("events", []):
        if not isinstance(event, dict):
            continue
        record_key = str(event.get("record_key") or "")
        if record_key and record_key in known_keys:
            continue
        try:
            matches_spool = int(event.get("spool_id")) == int(spool_id)
        except Exception:
            matches_spool = False
        if not matches_spool:
            continue
        fallback = dict(event)
        fallback["sync_phase"] = event.get("phase")
        records.append(fallback)
    return records


def _audit_blocking_records(audit: dict, state: Optional[AppState], spool_id: int) -> list[dict]:
    return [
        record for record in _audit_spool_records(audit, state, spool_id)
        if str(record.get("status") or "") in {"timeout_uncertain", "sending", "conflict"} or (record.get("status") == "pending" and int(record.get("attempts") or 0) > 0)
    ]


def _audit_remediation(audit: dict, state: Optional[AppState], current_cfg: dict) -> dict:
    """Describe safe, per-spool audit remediation without performing any write."""
    expected = audit.get("expected") if isinstance(audit.get("expected"), dict) else {}
    expected_spools = expected.get("spools") if isinstance(expected.get("spools"), dict) else {}
    observed = audit.get("observed") if isinstance(audit.get("observed"), dict) else {}
    observed_spools = observed.get("spools") if isinstance(observed.get("spools"), dict) else {}
    snapshots = audit.get("snapshots") if isinstance(audit.get("snapshots"), dict) else {}
    before = snapshots.get("before") if isinstance(snapshots.get("before"), dict) else {}
    after = snapshots.get("after") if isinstance(snapshots.get("after"), dict) else {}
    ids = sorted(
        {str(value) for value in [*expected_spools, *observed_spools, *before, *after] if str(value).isdigit()},
        key=int,
    )
    frozen = audit.get("config") if isinstance(audit.get("config"), dict) else {}
    frozen_url = str(frozen.get("url") or "").strip().rstrip("/")
    current_enabled = bool(current_cfg.get("enabled", False))
    current_dry_run = bool(current_cfg.get("dry_run", True))
    completed_attention = (
        str(audit.get("status") or "") == "completed"
        and str(audit.get("verdict") or "") == "needs_attention"
    )
    remediation = {}
    for key in ids:
        spool_id = int(key)
        metric = observed_spools.get(key) if isinstance(observed_spools.get(key), dict) else {}
        before_snapshot = before.get(key) if isinstance(before.get(key), dict) else {}
        before_used_mm = _audit_number(before_snapshot.get("used_length_mm"))
        expected_mm = _audit_expected_inventory_change(audit, spool_id)
        observed_mm = _audit_number(metric.get("observed_mm"))
        difference_mm = (
            float(round(observed_mm - expected_mm, 3))
            if observed_mm is not None and expected_mm is not None else None
        )
        missing_mm = float(round(max(0.0, -difference_mm), 3)) if difference_mm is not None else None
        excess_mm = float(round(max(0.0, difference_mm), 3)) if difference_mm is not None else None
        item = {
            "spool_id": spool_id,
            "source_slots": _audit_source_slots(audit, spool_id),
            "expected_inventory_change_mm": expected_mm,
            "observed_mm": observed_mm,
            "missing_mm": missing_mm,
            "excess_mm": excess_mm,
            "kind": "not_actionable",
            "can_fix": False,
            "reason": "This spool does not need a correction.",
        }
        if before_used_mm is None:
            item.update({"kind": "inconclusive", "reason": "The starting used_length evidence is unavailable."})
        elif observed_mm is None or expected_mm is None:
            item.update({"kind": "inconclusive", "reason": "Comparable before/after used_length evidence is unavailable."})
        elif expected_mm <= AUDIT_TOLERANCE_MM:
            item.update({"kind": "not_actionable", "reason": "This audit has no positive expected inventory deduction for the spool."})
        elif observed_mm < -AUDIT_TOLERANCE_MM:
            item.update({"kind": "inconclusive", "reason": "Spoolman used_length decreased during the audit; correct it manually after review."})
        elif excess_mm is not None and excess_mm > AUDIT_TOLERANCE_MM:
            item.update({"kind": "excess_manual", "reason": "The spool was deducted too much. Correct excess deductions manually in Spoolman."})
        elif missing_mm is None or missing_mm <= AUDIT_TOLERANCE_MM:
            item.update({"kind": "balanced", "reason": "The current evidence is within the 1 mm audit tolerance."})
        elif not completed_attention:
            item.update({"kind": "not_actionable", "reason": "Only completed audits marked Needs attention can be corrected."})
        else:
            blockers = _audit_blocking_records(audit, state, spool_id)
            if blockers:
                statuses = ", ".join(sorted({str(record.get("status")) for record in blockers}))
                item.update({"kind": "blocked_missing", "reason": f"A {statuses} sync record may already have changed inventory; verify Spoolman manually."})
            elif not frozen_url:
                item.update({"kind": "blocked_missing", "reason": "The audit did not retain its original Spoolman server; correction is blocked."})
            elif not current_enabled or current_dry_run:
                item.update({"kind": "blocked_missing", "reason": "Enable real Spoolman sync and turn off dry-run before correcting this audit."})
            else:
                item.update({"kind": "fixable_missing", "can_fix": True, "reason": "A fresh inventory check is required before the correction is sent."})
        remediation[key] = item
    return {"audit_id": str(audit.get("audit_id") or ""), "spools": remediation}


def _audit_fix_record_key(audit_id: str, spool_id: int, before_used_mm: float, checked_used_mm: float, missing_mm: float) -> str:
    basis = f"{audit_id}:{int(spool_id)}:{before_used_mm:.3f}:{checked_used_mm:.3f}:{missing_mm:.3f}"
    digest = hashlib.sha256(basis.encode("utf-8", errors="replace")).hexdigest()[:20]
    return f"audit-fix:{audit_id}:{int(spool_id)}:{digest}"


def _audit_refresh_after_retry(
    audit_id: str,
    cfg: dict,
    *,
    refresh_note: str = "Final inventory evidence was refreshed after a user-requested safe retry.",
    acted_spool_id: Optional[int] = None,
) -> None:
    """Refresh completed inventory evidence after an explicitly requested manual action."""
    with AUDIT_LOCK:
        store = load_audits()
        audit = next(
            (a for a in store.get("completed", []) if isinstance(a, dict) and a.get("audit_id") == audit_id),
            None,
        )
        if not isinstance(audit, dict):
            return
        snapshots = audit.get("snapshots") if isinstance(audit.get("snapshots"), dict) else {}
        before = snapshots.get("before") if isinstance(snapshots.get("before"), dict) else {}
        expected = audit.get("expected", {}).get("spools", {}) if isinstance(audit.get("expected"), dict) else {}
        event_ids = {
            int(event.get("spool_id")) for event in audit.get("events", [])
            if isinstance(event, dict) and isinstance(event.get("spool_id"), int) and event.get("spool_id") > 0
        }
        spool_ids = {int(k) for k in before if str(k).isdigit()} | {int(k) for k in expected if str(k).isdigit()} | event_ids
        after = _audit_snapshot_spools(spool_ids, cfg)
        observations = audit.get("reconciliation_observations") or []
        previous = observations[-1].get("snapshots", {}) if observations else snapshots.get("after", {})
        unattributed = set()
        for spool_id in spool_ids:
            key = str(spool_id)
            if acted_spool_id is not None and spool_id == int(acted_spool_id):
                continue
            old = previous.get(key, {}) if isinstance(previous, dict) else {}
            new = after.get(key, {})
            old_used = _audit_number(old.get("used_length_mm")) if isinstance(old, dict) else None
            new_used = _audit_number(new.get("used_length_mm")) if isinstance(new, dict) else None
            if old_used is None or new_used is None or abs(new_used - old_used) > AUDIT_TOLERANCE_MM:
                unattributed.add(key)
        for previous_observation in observations:
            unattributed.update(previous_observation.get("unattributed_spools") or [])
        observed_spools = {}
        discrepancies = []
        missing = bool(unattributed) or bool(audit.get("late_tracking")) or any(
            event.get("status") == "skipped_unmapped" for event in audit.get("events", []) if isinstance(event, dict)
        )
        total_observed = 0.0
        compared = 0
        for spool_id in sorted(spool_ids):
            key = str(spool_id)
            b = before.get(key)
            a = after.get(key)
            expected_mm = float(expected.get(key, 0.0) or 0.0)
            observed_mm = None
            if isinstance(b, dict) and isinstance(a, dict) and b.get("available") and a.get("available"):
                b_used = _audit_number(b.get("used_length_mm"))
                a_used = _audit_number(a.get("used_length_mm"))
                if b_used is not None and a_used is not None:
                    observed_mm = float(round(a_used - b_used, 3))
            if observed_mm is None:
                missing = True
            else:
                compared += 1
                total_observed += observed_mm
                if abs(observed_mm - expected_mm) > 1.0:
                    discrepancies.append((spool_id, expected_mm, observed_mm))
            observed_spools[key] = {
                "expected_mm": expected_mm,
                "expected_inventory_change_mm": expected_mm,
                "observed_mm": observed_mm,
                "difference_mm": (float(round(observed_mm - expected_mm, 3)) if observed_mm is not None else None),
            }
        verdict, reasoning = audit_verdict(
            result=audit.get("result"), missing=missing or compared < len(spool_ids),
            discrepancies=bool(discrepancies), total=float(audit.get("expected", {}).get("total_mm", 0.0) or 0.0),
            original_inconclusive=audit.get("completion_verdict") == "inconclusive",
        )
        audit.setdefault("completion_observed", copy.deepcopy(audit.get("observed") or {}))
        observation = {
            "checked_at": _now(), "snapshots": after,
            "observed": {"spools": observed_spools, "total_mm": (float(round(total_observed, 3)) if compared else None)},
            "verdict": verdict, "reasoning": reasoning, "note": refresh_note,
            "unattributed_spools": sorted(unattributed),
        }
        audit.setdefault("reconciliation_observations", []).append(observation)
        audit["observed"] = observation["observed"]
        audit["verdict"] = verdict
        audit["reasoning"] = reasoning
        warnings = list(audit.get("warnings") or [])
        warnings.append(refresh_note)
        audit["warnings"] = list(dict.fromkeys(warnings))
        save_audits(store)


def _find_audit(audit_id: str) -> Optional[dict]:
    store = load_audits()
    active = store.get("active")
    if isinstance(active, dict) and active.get("audit_id") == audit_id:
        return active
    return next((a for a in store.get("completed", []) if isinstance(a, dict) and a.get("audit_id") == audit_id), None)


def _audit_preserve_interrupted(reason: str) -> None:
    with AUDIT_LOCK:
        store = load_audits()
        if isinstance(store.get("active"), dict):
            _audit_interrupt_active(store, reason)
            save_audits(store)


def _set_spoolman_status(state: AppState, **updates) -> None:
    status = dict(getattr(state, "spoolman_status", {}) or {})
    merged = _default_spoolman_status()
    merged.update(status)
    merged.update(updates)
    state.spoolman_status = merged


def _mark_spoolman_use_uncertain(state: AppState, record: dict, spool_id: int, reason: str) -> None:
    record["status"] = "timeout_uncertain"
    record["error"] = (
        "Spoolman usage request result is uncertain. Spoolman may already have "
        f"deducted this usage from spool {spool_id}. Verify Spoolman inventory before retrying. {reason}"
    )
    _set_spoolman_status(state, connected=False, last_check_at=_now(), last_error=record["error"])


def _record_usage_matches(existing: dict, used_mm: float, used_g: float, spool_id: Optional[int]) -> bool:
    try:
        return (
            abs(float(existing.get("used_mm") or 0.0) - float(used_mm or 0.0)) < 0.001
            and abs(float(existing.get("used_g") or 0.0) - float(used_g or 0.0)) < 0.001
            and (existing.get("spool_id") == spool_id or (existing.get("spool_id") is None and existing.get("status") == "skipped_unmapped" and not existing.get("audit_id")))
        )
    except Exception:
        return False


def _base_spoolman_record(
    *,
    job_key: str,
    job_name: str,
    slot_id: str,
    spool_id: Optional[int],
    used_mm: float,
    used_g: float,
    result: str,
    status: str = "pending",
    error: str = "",
) -> dict:
    now = _now()
    return {
        "job_key": job_key,
        "job": job_name,
        "slot": slot_id,
        "spool_id": int(spool_id) if spool_id else None,
        "used_mm": float(round(float(used_mm or 0.0), 3)),
        "used_g": float(round(float(used_g or 0.0), 3)),
        "result": result,
        "status": status,
        "attempts": 0,
        "last_attempt_at": 0.0,
        "synced_at": None,
        "created_at": now,
        "updated_at": now,
        "error": error,
    }


def _spoolman_record_key_phase(job_key: str, slot_id: str, phase: str) -> str:
    return f"{_spoolman_record_key(job_key, slot_id)}:{str(phase or '').strip()}"


def _save_spoolman_record(state: AppState, key: str, record: dict) -> None:
    record["updated_at"] = _now()
    records = dict(getattr(state, "spoolman_sync_records", {}) or {})
    records[key] = record
    state.spoolman_sync_records = records
    save_state(state)
    _audit_record_event(key, record)


@_serialized(DELIVERY_LOCK)
def _spoolman_sync_record(state: AppState, key: str, record: dict, cfg: dict) -> dict:
    # Re-read the durable ledger while holding the delivery lock.
    if STATE_PATH.exists():
        durable = load_state()
        latest_record = (durable.spoolman_sync_records or {}).get(key)
        if isinstance(latest_record, dict):
            state.spoolman_sync_records[key] = latest_record
    load_audits()
    existing = (getattr(state, "spoolman_sync_records", {}) or {}).get(key)
    if isinstance(existing, dict):
        existing_status = str(existing.get("status") or "")
        if existing.get("settled_by") or existing_status in ("synced", "conflict"):
            return existing
        if existing_status in ("timeout_uncertain", "sending") or (existing_status == "pending" and int(existing.get("attempts") or 0) > 0):
            return existing
        if not _record_usage_matches(existing, record["used_mm"], record["used_g"], record.get("spool_id")):
            conflict = dict(existing)
            conflict["status"] = "conflict"
            conflict["error"] = "Existing sync record has different usage; refusing to resend."
            _save_spoolman_record(state, key, conflict)
            return conflict
        record["attempts"] = int(existing.get("attempts") or 0)
        record["created_at"] = existing.get("created_at") or record.get("created_at")

    spool_id = record.get("spool_id")
    if not spool_id:
        record["status"] = "skipped_unmapped"
        record["error"] = "No Spoolman spool id is mapped for this CFS slot."
        _save_spoolman_record(state, key, record)
        return record

    if bool(cfg.get("dry_run", True)):
        record["status"] = "dry_run"
        record["error"] = ""
        _save_spoolman_record(state, key, record)
        return record

    if not bool(cfg.get("enabled", False)):
        record["status"] = "pending"
        record["error"] = "Spoolman sync is disabled."
        _save_spoolman_record(state, key, record)
        return record

    record["status"] = "pending"
    record["attempts"] = int(record.get("attempts") or 0) + 1
    record["last_attempt_at"] = _now()
    _save_spoolman_record(state, key, record)

    try:
        validation_response = _spoolman_get_spool(int(spool_id), cfg)
        record["spoolman_validation"] = _audit_compact_response(validation_response)
        _set_spoolman_status(state, connected=True, last_check_at=_now(), last_error="")
    except SpoolmanHttpError as e:
        if e.status_code == 404:
            record["status"] = "skipped_invalid_spool"
            record["error"] = f"Spoolman spool id {spool_id} was not found."
        else:
            record["status"] = "failed"
            record["error"] = str(e)
            _set_spoolman_status(state, connected=False, last_check_at=_now(), last_error=str(e))
        _save_spoolman_record(state, key, record)
        return record
    except Exception as e:
        record["status"] = "failed"
        record["error"] = str(e)
        _set_spoolman_status(state, connected=False, last_check_at=_now(), last_error=str(e))
        _save_spoolman_record(state, key, record)
        return record

    if record.get("origin") == "automatic":
        try:
            validation_used = _audit_first_number(validation_response, "used_length", "used_length_mm") if isinstance(validation_response, dict) else None
            validation_id = _audit_first_number(validation_response, "id") if isinstance(validation_response, dict) else None
            validation_filament = _audit_spool_identity(validation_response).get("filament_id") if isinstance(validation_response, dict) else None
            expected_used = _audit_number(record.get("audit_checked_used_length_mm"))
            expected_filament = record.get("auto_filament_id")
            if validation_id != int(spool_id) or validation_used is None or validation_used < 0 or expected_used is None or expected_used < 0 or abs(validation_used - expected_used) > 0.0005 or not expected_filament or validation_filament != expected_filament:
                raise ValueError("Spool identity or inventory changed during validation.")
            safe, reason = _auto_native_spoolman_safe(load_config())
            if not safe:
                raise ValueError(reason)
            fresh = _spoolman_get_spool(int(spool_id), cfg)
            identity = _audit_first_number(fresh, "id") if isinstance(fresh, dict) else None
            used = _audit_first_number(fresh, "used_length", "used_length_mm") if isinstance(fresh, dict) else None
            filament = _audit_spool_identity(fresh).get("filament_id") if isinstance(fresh, dict) else None
            if identity != int(spool_id) or filament != expected_filament or used is None or used < 0 or abs(used - expected_used) > 0.0005:
                raise ValueError("Spool identity or inventory changed before automatic correction.")
        except Exception as e:
            record["status"] = "failed"
            record["error"] = str(e)
            _save_spoolman_record(state, key, record)
            return record

    with CONTROL_LOCK:
        current_cfg = _normalize_spoolman_config(load_config())
        if not current_cfg.get("enabled") or current_cfg.get("dry_run", True):
            record["status"] = "pending"
            record["attempts"] = 0
            record["error"] = "Sync controls changed before dispatch."
            _save_spoolman_record(state, key, record)
            return record
        if record.get("origin") == "automatic":
            original_mappings = record.get("auto_expected_mappings") or {}
            if current_cfg.get("auto_fix") is not True or current_cfg.get("url") != cfg.get("url") or any((current_cfg.get("slot_mappings") or {}).get(slot) != value for slot, value in original_mappings.items()):
                record["status"] = "failed"
                record["error"] = "Automatic correction controls or destination changed before dispatch."
                _save_spoolman_record(state, key, record)
                return record
        record["status"] = "sending"
        _save_spoolman_record(state, key, record)
        try:
            response = _spoolman_use_spool(int(spool_id), float(record.get("used_mm") or 0.0), cfg)
            record["spoolman_response"] = _audit_compact_response(response)
            record["status"] = "synced"
            if record.get("sync_phase") == "live":
                sid = str(record.get("slot") or "")
                totals = dict(state.job_track_spoolman_live_synced_mm or {})
                totals[sid] = float(record.get("total_mm_after") or 0)
                state.job_track_spoolman_live_synced_mm = totals
                seqs = dict(state.job_track_spoolman_live_seq or {})
                try:
                    seqs[sid] = int(key.rsplit(":", 1)[1])
                except (ValueError, IndexError):
                    pass
                state.job_track_spoolman_live_seq = seqs
            record["synced_at"] = _now()
            record["error"] = ""
            _set_spoolman_status(state, connected=True, last_check_at=_now(), last_error="")
        except SpoolmanTimeoutError as e:
            _mark_spoolman_use_uncertain(state, record, int(spool_id), str(e) or "Request timed out.")
        except SpoolmanHttpError as e:
            if e.status_code and 400 <= int(e.status_code) < 500 and int(e.status_code) != 408:
                record["status"] = "failed"
                record["error"] = str(e)
                _set_spoolman_status(state, connected=False, last_check_at=_now(), last_error=str(e))
            else:
                _mark_spoolman_use_uncertain(
                    state,
                    record,
                    int(spool_id),
                    f"HTTP status {e.status_code}: {e}",
                )
        except Exception as e:
            _mark_spoolman_use_uncertain(state, record, int(spool_id), str(e))

    _save_spoolman_record(state, key, record)
    return record


def _live_spoolman_print_key(job_name: str, start_ts: float, job_id: Optional[str] = None) -> str:
    if str(job_id or "").strip():
        return _stable_print_key(job_name, start_ts, 0, job_id=job_id)
    return _stable_print_key(job_name, start_ts, 0, job_id=None)


def _live_spoolman_maps(state: AppState) -> tuple[dict, dict, dict, dict]:
    synced = getattr(state, "job_track_spoolman_live_synced_mm", {})
    attempted = getattr(state, "job_track_spoolman_live_last_attempt_mm", {})
    seqs = getattr(state, "job_track_spoolman_live_seq", {})
    blocked = getattr(state, "job_track_spoolman_live_blocked", {})
    if not isinstance(synced, dict):
        synced = {}
    if not isinstance(attempted, dict):
        attempted = {}
    if not isinstance(seqs, dict):
        seqs = {}
    if not isinstance(blocked, dict):
        blocked = {}
    return synced, attempted, seqs, blocked


def _slot_used_g_for_mm(state: AppState, slot_id: str, used_mm: float, slot_g_total: dict, slot_mm_total: dict) -> float:
    try:
        total_mm = float(slot_mm_total.get(slot_id, 0.0) or 0.0)
        total_g = float(slot_g_total.get(slot_id, 0.0) or 0.0)
        if total_mm > 0 and total_g > 0:
            return float(used_mm) * (total_g / total_mm)
    except Exception:
        pass
    try:
        mat = state.slots.get(slot_id).material if slot_id in state.slots else "OTHER"
        return float(mm_to_g(str(mat), float(used_mm)))
    except Exception:
        return 0.0


def _has_blocking_live_spoolman_record(state: AppState, job_key: str, slot_id: str) -> Optional[dict]:
    prefix = f"{_spoolman_record_key(job_key, slot_id)}:live:"
    records = getattr(state, "spoolman_sync_records", {}) or {}
    if not isinstance(records, dict):
        return None
    for key, rec in records.items():
        if not str(key).startswith(prefix) or not isinstance(rec, dict):
            continue
        if str(rec.get("status") or "") in ("timeout_uncertain", "sending", "conflict") or (rec.get("status") == "pending" and int(rec.get("attempts") or 0) > 0):
            return rec
    return None


def _plan_spoolman_live_sync_for_current_job(state: AppState) -> None:
    if state.job_track_evidence_error or state.job_track_range_error:
        return
    cfg = _normalize_spoolman_config(load_config())
    job_name = str(getattr(state, "job_track_name", "") or "").strip()
    if not job_name:
        return
    start_ts = float(getattr(state, "job_track_started_at", 0.0) or 0.0)
    job_id = str(getattr(state, "job_track_id", "") or "").strip()
    cfg, audit = _audit_cfg_for_print(state, cfg, job_name, start_ts, job_id)
    if str(cfg.get("sync_mode") or "") != "live":
        return
    if not (bool(cfg.get("dry_run", True)) or bool(cfg.get("enabled", False))):
        return
    job_key = state.job_track_start_key or _live_spoolman_print_key(job_name, start_ts, job_id=job_id)

    slot_mm = getattr(state, "job_track_slot_mm", {}) if isinstance(getattr(state, "job_track_slot_mm", {}), dict) else {}
    slot_g = getattr(state, "job_track_slot_g", {}) if isinstance(getattr(state, "job_track_slot_g", {}), dict) else {}
    mappings = cfg.get("slot_mappings") if isinstance(cfg.get("slot_mappings"), dict) else {}
    synced, attempted, seqs, blocked = _live_spoolman_maps(state)
    min_delta = float(cfg.get("live_min_delta_mm", 100.0) or 100.0)
    scale = 1.0
    try:
        parsed_total_mm = sum(max(0.0, float(v or 0.0)) for v in slot_mm.values())
        printer_total_mm = float(getattr(state, "job_track_printer_used_mm", 0.0) or 0.0)
        if parsed_total_mm > 0 and 0 < printer_total_mm < parsed_total_mm:
            scale = printer_total_mm / parsed_total_mm
    except Exception:
        scale = 1.0
    changed = False
    if any(float(amount or 0) > float(slot_mm.get(sid, 0) or 0) * scale + 0.001 for sid, amount in synced.items()):
        return

    for sid, total_val in slot_mm.items():
        sid_s = str(sid).strip().upper()
        if sid_s not in DEFAULT_SLOTS:
            continue
        if sid_s in blocked or _has_blocking_live_spoolman_record(state, job_key, sid_s):
            continue
        spool_id = mappings.get(sid_s)
        if not spool_id:
            continue
        try:
            total_mm = float(total_val or 0.0) * scale
            synced_mm = float(synced.get(sid_s, 0.0) or 0.0)
            attempted_mm = float(attempted.get(sid_s, 0.0) or 0.0)
        except Exception:
            continue
        if total_mm <= 0 or total_mm <= synced_mm:
            continue
        if (total_mm - attempted_mm) < min_delta:
            continue

        used_mm = float(max(0.0, total_mm - synced_mm))
        used_g = _slot_used_g_for_mm(state, sid_s, used_mm, slot_g, slot_mm)
        seq = int(seqs.get(sid_s, 0) or 0) + 1
        record = _base_spoolman_record(
            job_key=job_key,
            job_name=job_name,
            slot_id=sid_s,
            spool_id=spool_id,
            used_mm=used_mm,
            used_g=used_g,
            result="printing",
        )
        record["sync_phase"] = "live"
        record["total_mm_after"] = float(round(total_mm, 3))
        if isinstance(audit, dict):
            record["audit_id"] = audit.get("audit_id")
        key = _spoolman_record_key_phase(job_key, sid_s, f"live:{seq}")

        rec = _spoolman_sync_record(state, key, record, cfg)
        status = str(rec.get("status") or "")
        attempted[sid_s] = total_mm
        seqs[sid_s] = seq
        changed = True
        if status == "synced":
            synced[sid_s] = total_mm
        elif status in ("timeout_uncertain", "sending", "conflict"):
            blocked[sid_s] = {
                "record_key": key,
                "status": status,
                "error": rec.get("error", ""),
                "at_mm": total_mm,
            }

    state.job_track_spoolman_live_synced_mm = synced
    state.job_track_spoolman_live_last_attempt_mm = attempted
    state.job_track_spoolman_live_seq = seqs
    state.job_track_spoolman_live_blocked = blocked
    if changed:
        save_state(state)


@_serialized(DELIVERY_LOCK)
def _plan_spoolman_sync_for_finished_job(
    state: AppState,
    job_name: str,
    start_ts: float,
    end_ts: float,
    result: str,
    job_id: Optional[str] = None,
    printer_total_mm: Optional[float] = None,
) -> None:
    cfg = _normalize_spoolman_config(load_config())
    store = load_audits()
    if any(isinstance(item, dict) and _audit_matches(item, job_name, start_ts, str(job_id or "")) for item in store.get("completed", [])):
        return
    if state.job_track_evidence_error:
        _audit_finalize(state, cfg, job_name, start_ts, end_ts, "interrupted", str(job_id or ""), printer_total_mm)
        return
    cfg, audit = _audit_cfg_for_print(state, cfg, job_name, start_ts, str(job_id or ""))
    if not (bool(cfg.get("dry_run", True)) or bool(cfg.get("enabled", False))):
        _audit_finalize(state, cfg, job_name, start_ts, end_ts, result, str(job_id or ""), printer_total_mm)
        return

    slot_mm = getattr(state, "job_track_slot_mm", {}) if isinstance(getattr(state, "job_track_slot_mm", {}), dict) else {}
    slot_g = getattr(state, "job_track_slot_g", {}) if isinstance(getattr(state, "job_track_slot_g", {}), dict) else {}
    mappings = cfg.get("slot_mappings") if isinstance(cfg.get("slot_mappings"), dict) else {}
    job_key = state.job_track_start_key or _stable_print_key(job_name, start_ts, end_ts, job_id=job_id)
    live_mode = str(cfg.get("sync_mode") or "") == "live"
    live_job_key = state.job_track_start_key or _live_spoolman_print_key(job_name, start_ts, job_id=job_id)
    live_synced, _, _, live_blocked = _live_spoolman_maps(state)
    capped_slots, _, _ = _capped_slot_usage(state, printer_total_mm)
    if live_mode and any(float(amount or 0) > float(capped_slots.get(sid, 0) or 0) + 0.001 for sid, amount in live_synced.items()):
        _audit_finalize(state, cfg, job_name, start_ts, end_ts, "interrupted", str(job_id or ""), printer_total_mm)
        return

    for sid, total_mm in capped_slots.items():
        sid_s = str(sid).strip().upper()
        if total_mm <= 0:
            continue

        if live_mode:
            if sid_s in live_blocked or _has_blocking_live_spoolman_record(state, live_job_key, sid_s):
                record = _base_spoolman_record(
                    job_key=job_key,
                    job_name=job_name,
                    slot_id=sid_s,
                    spool_id=mappings.get(sid_s),
                    used_mm=max(0.0, total_mm - float(live_synced.get(sid_s, 0.0) or 0.0)),
                    used_g=_slot_used_g_for_mm(
                        state,
                        sid_s,
                        max(0.0, total_mm - float(live_synced.get(sid_s, 0.0) or 0.0)),
                        slot_g,
                        slot_mm,
                    ),
                    result=result,
                    status="timeout_uncertain",
                    error="Live Spoolman sync for this slot has an uncertain record. Verify Spoolman inventory before final reconciliation.",
                )
                record["sync_phase"] = "final"
                if isinstance(audit, dict):
                    record["audit_id"] = audit.get("audit_id")
                _save_spoolman_record(state, _spoolman_record_key_phase(job_key, sid_s, "final"), record)
                continue
            try:
                used_mm = max(0.0, total_mm - float(live_synced.get(sid_s, 0.0) or 0.0))
            except Exception:
                used_mm = total_mm
        else:
            used_mm = total_mm
        if used_mm <= 0:
            continue
        used_g = _slot_used_g_for_mm(state, sid_s, used_mm, slot_g, slot_mm)

        spool_id = mappings.get(sid_s)
        record = _base_spoolman_record(
            job_key=job_key,
            job_name=job_name,
            slot_id=sid_s,
            spool_id=spool_id,
            used_mm=used_mm,
            used_g=used_g,
            result=result,
        )
        record["sync_phase"] = "final" if live_mode else "post_print"
        if isinstance(audit, dict):
            record["audit_id"] = audit.get("audit_id")
        key = _spoolman_record_key_phase(job_key, sid_s, "final") if live_mode else _spoolman_record_key(job_key, sid_s)
        _spoolman_sync_record(state, key, record, cfg)

    completed = _audit_finalize(state, cfg, job_name, start_ts, end_ts, result, str(job_id or ""), printer_total_mm)
    if isinstance(completed, dict) and completed.get("verdict") == "needs_attention" and (completed.get("config") or {}).get("auto_fix") is True:
        _auto_fix_after_print(state, completed)


@_serialized(CONTROL_LOCK)
def _update_spoolman_config(update: dict) -> dict:
    cfg = load_config()
    if not isinstance(cfg, dict):
        cfg = {}
    spool_cfg = _normalize_spoolman_config(cfg)
    raw = cfg.get("spoolman") if isinstance(cfg.get("spoolman"), dict) else {}
    raw = dict(raw)
    raw.update(spool_cfg)
    for key in ("enabled", "dry_run", "auto_fix", "url", "timeout_sec", "sync_mode", "live_min_delta_mm"):
        if key in update and update[key] is not None:
            raw[key] = update[key]
    cfg["spoolman"] = _normalize_spoolman_config({"spoolman": raw})
    if cfg["spoolman"]["url"] != spool_cfg["url"]:
        cfg.pop("cfs_profile_preferences", None)
    _write_json_atomic(CONFIG_PATH, cfg)
    return _normalize_spoolman_config(cfg)


@_serialized(CONTROL_LOCK)
def _update_printer_config(update: dict) -> dict:
    cfg = load_config()
    if not isinstance(cfg, dict):
        cfg = {}
    raw = dict(cfg)
    for key in ("moonraker_url", "poll_interval_sec", "filament_diameter_mm", "cfs_autosync", "cfs_material_writes"):
        if key in update and update[key] is not None:
            raw[key] = update[key]
    normalized = _normalize_printer_config(raw)
    if normalized["moonraker_url"] != _normalize_printer_config(cfg)["moonraker_url"]:
        cfg.pop("cfs_profile_preferences", None)
    cfg.update(normalized)
    cfg.setdefault("spoolman", _default_spoolman_config())
    _write_json_atomic(CONFIG_PATH, cfg)
    return normalized


@_serialized(CONTROL_LOCK)
def _update_spoolman_mapping(slot_id: str, spool_id: Optional[int]) -> dict:
    cfg = load_config()
    spool_cfg = _normalize_spoolman_config(cfg)
    mappings = dict(spool_cfg.get("slot_mappings") or {})
    sid = str(slot_id or "").strip().upper()
    if sid not in mappings:
        raise HTTPException(status_code=404, detail="Unknown slot")
    mappings[sid] = int(spool_id) if spool_id else None
    raw = cfg.get("spoolman") if isinstance(cfg.get("spoolman"), dict) else {}
    raw = dict(raw)
    raw["slot_mappings"] = mappings
    cfg["spoolman"] = _normalize_spoolman_config({"spoolman": raw})
    _write_json_atomic(CONFIG_PATH, cfg)
    return _normalize_spoolman_config(cfg)


def _short_commit(value: str) -> str:
    return str(value or "").strip()[:8]


def _app_update_env() -> dict[str, str]:
    env = os.environ.copy()
    home = APP_DIR / "data" / "home"
    try:
        home.mkdir(parents=True, exist_ok=True)
        env["HOME"] = str(home)
    except OSError:
        pass
    return env


def _run_app_update_cmd(args: list[str], *, timeout: float = 30.0, check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        args,
        cwd=str(APP_DIR),
        capture_output=True,
        text=True,
        timeout=timeout,
        env=_app_update_env(),
    )
    if check and proc.returncode != 0:
        output = "\n".join(part.strip() for part in (proc.stdout, proc.stderr) if part and part.strip())
        raise RuntimeError(output or f"{' '.join(args)} failed with exit code {proc.returncode}")
    return proc


def _app_update_stdout(args: list[str], *, timeout: float = 30.0) -> str:
    proc = _run_app_update_cmd(args, timeout=timeout, check=True)
    return str(proc.stdout or "").strip()


def _app_update_success(args: list[str], *, timeout: float = 30.0) -> bool:
    proc = _run_app_update_cmd(args, timeout=timeout, check=False)
    return proc.returncode == 0


def _app_update_changed_files() -> list[str]:
    proc = _run_app_update_cmd(["git", "status", "--porcelain", "--untracked-files=no"], timeout=10, check=True)
    status = str(proc.stdout or "")
    changed: list[str] = []
    for line in status.splitlines():
        if not line:
            continue
        path = line[3:].strip()
        if " -> " in path:
            path = path.rsplit(" -> ", 1)[-1]
        if path:
            changed.append(path)
    return changed


def _trust_app_update_dir() -> None:
    _app_update_stdout(["git", "config", "--global", "--add", "safe.directory", str(APP_DIR)], timeout=10)


def _app_update_check(fetch: bool = True) -> dict:
    if not (APP_DIR / ".git").exists():
        return {
            "supported": False,
            "update_available": False,
            "can_update": False,
            "message": "This install is not a Git checkout.",
        }

    _trust_app_update_dir()
    _app_update_stdout(["git", "rev-parse", "--is-inside-work-tree"], timeout=10)
    if fetch:
        _app_update_stdout(["git", "fetch", "--quiet", "origin", "main"], timeout=90)

    current = _app_update_stdout(["git", "rev-parse", "HEAD"], timeout=10)
    remote = _app_update_stdout(["git", "rev-parse", "origin/main"], timeout=10)
    branch = _app_update_stdout(["git", "rev-parse", "--abbrev-ref", "HEAD"], timeout=10)
    changed_files = _app_update_changed_files()
    dirty = bool(changed_files)
    update_available = bool(current and remote and current != remote)
    current_is_ancestor = _app_update_success(["git", "merge-base", "--is-ancestor", current, remote], timeout=10)

    can_update = bool(branch == "main" and update_available and current_is_ancestor and not dirty)
    if branch != "main":
        message = "Switch to the main branch before using the in-app updater."
    elif not update_available:
        message = "Already up to date."
    elif dirty:
        message = "Update available, but tracked local changes are present."
    elif not current_is_ancestor:
        message = "Update available, but the local checkout has diverged from origin/main."
    else:
        message = "Update available."

    return {
        "supported": True,
        "branch": branch,
        "current_commit": current,
        "current_short": _short_commit(current),
        "remote_commit": remote,
        "remote_short": _short_commit(remote),
        "update_available": update_available,
        "can_update": can_update,
        "dirty": dirty,
        "changed_files": changed_files,
        "diverged": bool(update_available and not current_is_ancestor),
        "checked_at": _now(),
        "message": message,
    }


def _update_busy() -> bool:
    state = load_state()
    return bool(state.job_track_name)


def _schedule_app_restart(delay_sec: float = 2.0) -> None:
    def restart() -> None:
        if not DELIVERY_LOCK.acquire(blocking=False):
            LOGGER.warning("Deferring update restart while a delivery is active")
            _schedule_app_restart(30)
            return
        try:
            with STATE_LOCK:
                if _update_busy():
                    LOGGER.warning("Deferring update restart while a print or delivery is active")
                    _schedule_app_restart(30)
                    return
                os._exit(0)
        finally:
            DELIVERY_LOCK.release()

    t = threading.Timer(float(delay_sec), restart)
    t.daemon = True
    t.start()


def _stage_app_update_env(target: str) -> Path:
    """Build and verify a separate environment before modifying the checkout."""
    root = APP_DIR / "data" / "update-envs"
    root.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix="env-", dir=root))
    try:
        requirements = _app_update_stdout(["git", "show", f"{target}:requirements.txt"], timeout=10)
        req_path = stage / "requirements.txt"
        req_path.write_text(requirements + "\n")
        env_path = stage / "venv"
        _app_update_stdout([sys.executable, "-m", "venv", str(env_path)], timeout=120)
        python = str(env_path / "bin" / "python")
        _app_update_stdout([python, "-m", "pip", "install", "--quiet", "-r", str(req_path)], timeout=180)
        _app_update_stdout([python, "-m", "pip", "check"], timeout=60)
        _app_update_stdout([python, "-c", "import fastapi, uvicorn, pydantic"], timeout=30)
        return stage
    except Exception:
        shutil.rmtree(stage, ignore_errors=True)
        raise


def _activate_app_update_env(stage: Path) -> None:
    active = APP_DIR / ".venv"
    if not active.exists() and not active.is_symlink():
        raise RuntimeError("The existing app virtual environment is missing; update was not activated.")
    backup = stage / "previous-venv"
    link = APP_DIR / f".venv-next-{stage.name}"
    os.symlink(str(stage / "venv"), link)
    try:
        os.replace(active, backup)
        try:
            os.replace(link, active)
        except Exception:
            os.replace(backup, active)
            raise
    finally:
        if link.is_symlink():
            link.unlink()


def _apply_app_update(*, schedule_restart: bool = True) -> dict:
    if not APP_UPDATE_LOCK.acquire(blocking=False):
        return {"started": False, "restart_scheduled": False, "message": "An update is already running."}
    stage = None
    preserve_stage = False
    try:
        if _update_busy():
            return {"started": False, "restart_scheduled": False, "message": "Update deferred while a print or delivery is active."}
        before = _app_update_check(fetch=True)
        if not before.get("can_update"):
            before.update({"started": False, "restart_scheduled": False})
            return before
        target = str(before["remote_commit"])
        previous = str(before["current_commit"])
        stage = _stage_app_update_env(target)
        if not DELIVERY_LOCK.acquire(blocking=False):
            return {"started": False, "restart_scheduled": False, "message": "Update deferred while a delivery is active."}
        try:
            with STATE_LOCK:
                if _update_busy():
                    return {"started": False, "restart_scheduled": False, "message": "Update deferred while a print or delivery is active."}
                recheck = _app_update_check(fetch=False)
                if not recheck.get("can_update") or recheck.get("current_commit") != previous or recheck.get("remote_commit") != target or recheck.get("branch") != "main":
                    raise RuntimeError("Checkout or update target changed during preparation; update stopped.")
                _app_update_stdout(["git", "merge", "--ff-only", target], timeout=60)
                try:
                    preserve_stage = True
                    _activate_app_update_env(stage)
                except Exception:
                    head = _app_update_stdout(["git", "rev-parse", "HEAD"], timeout=10)
                    if head != target or _app_update_changed_files():
                        raise RuntimeError("Environment activation failed; checkout changed and requires manual recovery.")
                    _app_update_stdout(["git", "reset", "--hard", previous], timeout=60)
                    raise
                stage = None  # Activated environment and previous environment are retained for rollback.
        finally:
            DELIVERY_LOCK.release()
        after = _app_update_check(fetch=False)
        after.update({"started": True, "restart_scheduled": bool(schedule_restart), "previous_commit": previous,
                      "previous_short": _short_commit(previous), "message": "Update installed. Restarting when no print or delivery is active."})
        if schedule_restart:
            _schedule_app_restart()
        return after
    finally:
        if stage is not None and not preserve_stage:
            shutil.rmtree(stage, ignore_errors=True)
        APP_UPDATE_LOCK.release()


def _moonraker_fetch_history(base: str, limit: int = 20) -> list[dict]:
    """Fetch Moonraker job history list (best effort).

    Moonraker provides this at:
      GET /server/history/list?limit=<n>&order=desc
    Note: Creality firmware usually exposes the history component, but
    per-slot attribution is not guaranteed.
    """
    try:
        url = base.rstrip("/") + "/server/history/list?" + urlencode({"limit": int(limit), "order": "desc"})
        data = _http_get_json(url, timeout=3.5)
        jobs = (((data or {}).get("result") or {}).get("jobs") or [])
        out: list[dict] = []
        for j in jobs:
            if not isinstance(j, dict):
                continue
            fn = j.get("filename") or ""
            if isinstance(fn, str) and "/" in fn:
                fn = fn.rsplit("/", 1)[-1]
            # Moonraker reports filament_used as float; documentation says mm,
            # however some frontends treat it as meters. We keep both a raw
            # value and a derived mm estimate.
            fu = j.get("filament_used")
            fu_raw = None
            fu_mm = None
            try:
                fu_raw = float(fu)
                # Heuristic: if the value is small (< 200) it's likely meters.
                # Otherwise treat it as mm.
                fu_mm = fu_raw * 1000.0 if fu_raw < 200 else fu_raw
            except Exception:
                pass

            meta = j.get("metadata") or {}
            fu_g_list = None
            try:
                lst = meta.get("filament_used_g")
                if isinstance(lst, list) and lst:
                    fu_g_list = [float(x) for x in lst]
            except Exception:
                fu_g_list = None

            # If firmware didn't provide grams, compute a best-effort estimate from mm + filament_type
            fu_g_total = None
            try:
                if isinstance(fu_g_list, list) and fu_g_list:
                    fu_g_total = float(sum(fu_g_list))
                elif fu_mm is not None:
                    mat = None
                    if isinstance(meta, dict):
                        mat = meta.get("filament_type")
                    mat_s = str(mat).strip().upper() if mat else "OTHER"
                    fu_g_total = float(mm_to_g(mat_s, float(fu_mm)))
            except Exception:
                fu_g_total = None

            out.append(
                {
                    "job_id": j.get("job_id") or j.get("uid") or "",
                    "ts_start": j.get("start_time"),
                    "ts_end": j.get("end_time"),
                    "status": j.get("status") or "",
                    "job": fn,
                    "filament_used_raw": fu_raw,
                    "filament_used_mm": fu_mm,
                    "filament_used_g": fu_g_list,
                    "filament_used_g_total": (float(round(fu_g_total, 2)) if fu_g_total is not None else None),
                    "filament_type": (meta.get("filament_type") if isinstance(meta, dict) else None),
                    "colors": (meta.get("default_filament_colour") if isinstance(meta, dict) else None),
                }
            )
        return out
    except Exception:
        return []

def _moonraker_build_url(base: str, objects: list[str]) -> str:
    """Build Moonraker objects/query URL.

    Moonraker supports multiple syntaxes depending on version/vendor fork.
    Creality K-series firmware reliably supports the ampersand form:
      /printer/objects/query?print_stats&virtual_sdcard&box&filament_rack

    Some upstream versions also accept `objects=toolhead,print_stats`, but that
    isn't consistently supported on Creality firmware. For maximum compatibility
    we use the ampersand form.
    """
    safe = [quote(str(o).strip(), safe="") for o in (objects or []) if str(o).strip()]
    qs = "&".join(safe)
    return base.rstrip("/") + "/printer/objects/query?" + qs


def _moonraker_list_objects(base: str) -> list[str]:
    data = _http_get_json(base.rstrip("/") + "/printer/objects/list")
    return list((((data or {}).get("result") or {}).get("objects") or []))


def _moonraker_cfs_objects(base: str) -> list[str]:
    cfs_objects: list[str] = []
    objs = _moonraker_list_objects(base)
    for o in objs:
        lo = str(o).lower()
        if any(x in lo for x in ("cfs", "ams", "mmu", "spool", "filament_box", "filamentbox")):
            cfs_objects.append(str(o))
        # Creality K-series / CFS objects
        if lo in ("box", "filament_rack"):
            cfs_objects.append(str(o))
    seen: set[str] = set()
    out: list[str] = []
    for obj in cfs_objects:
        if obj in seen:
            continue
        seen.add(obj)
        out.append(obj)
    return out[:12]


def _clear_cfs_connection(state: AppState) -> None:
    state.cfs_connected = False
    state.cfs_active_slot = None
    state.cfs_slots = {}
    state.cfs_raw = {}


def _moonraker_detect_native_spoolman(base: str) -> tuple[bool, str]:
    """Best-effort detection of Moonraker's native Spoolman component.

    Moonraker can have the Spoolman component installed without an active spool
    selected. That is useful to report internally, but it is not a
    double-accounting risk until Moonraker has a spool associated.
    """
    warning = (
        "Moonraker Spoolman integration has an active spool selected. This may "
        "cause double-accounting if Moonraker and spoolman-cfs-sync both deduct "
        "filament usage."
    )
    detected = False

    try:
        info = _http_get_json(base.rstrip("/") + "/server/info", timeout=2.5)
        result = (info or {}).get("result") or {}
        comps = result.get("components")
        if isinstance(comps, list) and any(str(c).lower() == "spoolman" for c in comps):
            detected = True
    except Exception:
        pass

    try:
        cfg = _http_get_json(base.rstrip("/") + "/server/config", timeout=2.5)
        raw = json.dumps(cfg or {}).lower()
        if '"spoolman"' in raw or "[spoolman]" in raw:
            detected = True
    except Exception:
        pass

    if not detected:
        return False, ""

    try:
        status = _http_get_json(base.rstrip("/") + "/server/spoolman/status", timeout=2.5)
        result = (status or {}).get("result") or {}
        spool_id = result.get("spool_id")
        if spool_id not in (None, "", 0, "0"):
            return True, warning
        return True, ""
    except Exception:
        return True, ""


def _walk(obj, path=""):
    # generator over (path, value) for nested dict/list
    if isinstance(obj, dict):
        for k, v in obj.items():
            p = f"{path}.{k}" if path else str(k)
            yield p, v
            yield from _walk(v, p)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            p = f"{path}[{i}]"
            yield p, v
            yield from _walk(v, p)


_SLOT_RE = __import__("re").compile(r"^[1-4][A-D]$")


def _extract_cfs_slot_data(status: dict) -> tuple[Optional[str], dict]:
    """Best-effort extraction of CFS slot metadata from Moonraker status.

    Creality's firmware is not standardized, so we try heuristics:
    - Any dict key that looks like '1A', '2D', ... is treated as a slot.
    - Any nested dict with fields like slot/id/index and color/material/name.
    Returns (active_slot, slots_dict).
    """
    active = None
    slots: dict[str, dict] = {}

    # --- Creality K-series "box" + "filament_rack" objects (CFS) ---
    # Firmware exposes:
    #   box.T1..T4 with arrays: color_value/material_type/remain_len, and box.<Tn>.filament = "A".."D"
    #   filament_rack.remain_material_color/type
    # We normalize to internal slot ids: "1A".."4D".
    try:
        box = (status or {}).get("box")
        rack = (status or {}).get("filament_rack")
        if isinstance(box, dict):
            # Build lookups from box.same_material: [material_code, color_code, ["T2D"], "ABS"]
            mat_name_by_code: dict[str, str] = {}
            sm = box.get("same_material")
            if isinstance(sm, list):
                for row in sm:
                    if not isinstance(row, list) or len(row) < 4:
                        continue
                    mcode, _ccode, _slots_list, mname = row[0], row[1], row[2], row[3]
                    if isinstance(mcode, str) and isinstance(mname, str):
                        mat_name_by_code[mcode] = mname.strip().upper()

            def _hex_color(creality_val: str) -> Optional[str]:
                if not isinstance(creality_val, str):
                    return None
                v = creality_val.strip().lower()
                # values look like "0ffa800" or "00a2989"; take last 6 hex chars
                hex6 = v[-6:]
                if len(hex6) == 6 and all(ch in "0123456789abcdef" for ch in hex6):
                    return f"#{hex6}".lower()
                return None

            boxes: dict[str, dict] = {}

            for ti in ("T1", "T2", "T3", "T4"):
                t = box.get(ti)
                if not isinstance(t, dict):
                    continue

                # Box connection state: "connect" when a CFS is present.
                bnum = str(ti[1])
                bstate = str(t.get("state") or "")
                is_conn = (bstate.lower() == "connect")
                boxes[bnum] = {
                    "connected": is_conn,
                    "state": bstate,
                    # Best-effort environmental info per CFS box (Creality)
                    "temperature_c": None,
                    "humidity_pct": None,
                }

                # Temperature / humidity are often strings like "32" and "31"
                try:
                    tval = t.get("temperature")
                    hval = t.get("dry_and_humidity")
                    if tval is not None and str(tval).strip().lower() != "none":
                        boxes[bnum]["temperature_c"] = float(str(tval).strip())
                    if hval is not None and str(hval).strip().lower() != "none":
                        boxes[bnum]["humidity_pct"] = float(str(hval).strip())
                except Exception:
                    pass

                # If the box isn't connected, mark its slots as not present and continue.
                if not is_conn:
                    for letter in ("A", "B", "C", "D"):
                        sid = f"{bnum}{letter}"
                        slots[sid] = {"present": False}
                    continue
                colors = t.get("color_value")
                mats = t.get("material_type")
                if not (isinstance(colors, list) and isinstance(mats, list)):
                    continue

                for idx, letter in enumerate(("A", "B", "C", "D")):
                    sid = f"{ti[1]}{letter}"  # "1A".."4D"
                    raw_color = colors[idx] if idx < len(colors) else None
                    raw_mat = mats[idx] if idx < len(mats) else None
                    out: dict = {"present": True}

                    # Creality uses "-1" to signal an empty slot
                    if isinstance(raw_mat, str) and raw_mat.strip() == "-1":
                        slots[sid] = {"present": False, "material": "", "color": ""}
                        continue

                    col = _hex_color(str(raw_color)) if raw_color is not None else None
                    if col:
                        out["color"] = col
                    if isinstance(raw_mat, str):
                        out["material"] = mat_name_by_code.get(raw_mat, raw_mat).strip().upper()

                    slots[sid] = out

                fil = t.get("filament")
                if isinstance(fil, str) and fil in ("A", "B", "C", "D"):
                    active = f"{ti[1]}{fil}"

            if active is None and isinstance(rack, dict):
                rc = rack.get("remain_material_color")
                rt = rack.get("remain_material_type")
                rc_hex = _hex_color(str(rc)) if rc is not None else None
                rt_norm = mat_name_by_code.get(rt, rt).strip().upper() if isinstance(rt, str) else None
                if rc_hex and rt_norm:
                    for sid, meta in slots.items():
                        if meta.get("color") == rc_hex and meta.get("material") == rt_norm:
                            active = sid
                            break

            if slots:
                mp = box.get("map")
                if isinstance(mp, dict):
                    slots["_map"] = {"raw": mp}
                # Add box connection metadata for the frontend
                if boxes:
                    slots["_boxes"] = boxes
                return active, slots
    except Exception:
        pass

    # 1) Direct keys
    for k, v in (status or {}).items():
        if isinstance(k, str) and _SLOT_RE.match(k) and isinstance(v, dict):
            slots[k] = v

    # 2) Walk nested structures to find slot-like dicts
    for p, v in _walk(status or {}):
        if not isinstance(v, dict):
            continue
        # Active slot hints
        for ak in ("active_slot", "current_slot", "slot", "cfs_slot", "ams_slot"):
            if ak in v and isinstance(v[ak], str) and _SLOT_RE.match(v[ak]):
                active = v[ak]
        # Slot dictionaries keyed by slot id
        if any(key in p.lower() for key in ("cfs", "ams", "mmu", "filament", "spool")):
            for kk, vv in v.items():
                if isinstance(kk, str) and _SLOT_RE.match(kk) and isinstance(vv, dict):
                    slots.setdefault(kk, vv)

    # Normalize fields we care about
    norm: dict[str, dict] = {}
    for sid, raw in slots.items():
        if not isinstance(raw, dict):
            continue
        out = {}
        # presence / loaded flags
        for pk in ("present", "loaded", "has_filament", "is_loaded", "enabled"):
            if pk in raw and isinstance(raw[pk], (bool, int)):
                out["present"] = bool(raw[pk])
                break
        # material
        for mk in ("material", "type", "filament_type"):
            if mk in raw and isinstance(raw[mk], str):
                out["material"] = raw[mk].strip().upper()
                break
        # color
        for ck in ("color", "color_hex", "colour", "rgb"):
            if ck in raw:
                out["color"] = raw[ck]
                break
        # name/vendor
        for nk in ("name", "label", "spool_name"):
            if nk in raw and isinstance(raw[nk], str):
                out["name"] = raw[nk]
                break
        for vk in ("vendor", "manufacturer", "brand"):
            if vk in raw and isinstance(raw[vk], str):
                out["manufacturer"] = raw[vk]
                break

        norm[sid] = out or {"raw": raw}

    return active, norm




def _record_unconfigured_inconclusive(state: AppState) -> dict:
    """Keep evidence even when no audit could be armed at print start."""
    with AUDIT_LOCK:
        store = load_audits()
        key = state.job_track_start_key or _stable_print_key(state.job_track_name, state.job_track_started_at, 0, state.job_track_id)
        existing = next((a for a in store.get("completed", []) if isinstance(a, dict) and a.get("print_key") == key), None)
        if existing:
            return existing
        audit = {
            "audit_id": _audit_id(key), "print_key": key, "job_id": state.job_track_id,
            "filename": state.job_track_name, "started_at": state.job_track_started_at,
            "completed_at": _now(), "status": "completed", "result": "interrupted",
            "verdict": "inconclusive", "completion_verdict": "inconclusive",
            "reasoning": "G-code evidence was unavailable; no automatic inventory deduction was made.",
            "warnings": [state.job_track_evidence_error], "config": state.job_track_start_config or {},
            "snapshots": {"before": {}, "after": {}},
            "expected": {"slots": dict(state.job_track_slot_mm), "spools": {}, "total_mm": 0.0},
            "observed": {"spools": {}, "total_mm": None}, "events": [], "events_dropped": 0,
        }
        _audit_complete_in_store(store, audit)
        save_audits(store)
        return audit


def _reset_finished_tracking(state: AppState, terminal_state: str) -> None:
    state.job_track_name = ""
    state.job_track_id = ""
    state.job_track_started_at = 0.0
    state.job_track_last_mm = 0
    state.job_track_printer_used_mm = 0.0
    state.job_track_slot_mm = {}
    state.job_track_slot_g = {}
    state.job_track_last_state = terminal_state
    state.job_track_file_path = ""
    state.job_track_last_file_position = 0
    state.job_track_file_size = 0
    state.job_track_extruder_mode = "relative"
    state.job_track_last_e = 0.0
    state.job_track_retractions = {}
    state.job_track_evidence_error = ""
    state.job_track_range_error = ""
    state.job_track_finalizing = False
    state.job_track_parser_slot = ""
    state.job_track_parser_tail = ""
    state.job_track_spoolman_live_synced_mm = {}
    state.job_track_spoolman_live_last_attempt_mm = {}
    state.job_track_spoolman_live_seq = {}
    state.job_track_spoolman_live_blocked = {}
    state.job_track_start_key = ""
    state.job_track_start_config = None
    state.job_track_finalization_failures = 0


async def _drain_to_thread(fn, *args, **kwargs):
    task = asyncio.create_task(asyncio.to_thread(fn, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        try:
            await task
        except Exception:
            LOGGER.exception("Poll worker failed while shutting down")
        raise


async def moonraker_poll_loop() -> None:
    cfg = load_config()
    base = (cfg.get("moonraker_url") or "").strip()
    if not base:
        return

    interval = float(cfg.get("poll_interval_sec", 5) or 5)
    if interval < 1:
        interval = 1

    # Always query job usage
    base_objects = ["print_stats", "virtual_sdcard"]

    # Best-effort: discover CFS-related objects once, then include them in polling.
    cfs_objects: list[str] = []
    try:
        cfs_objects = await _drain_to_thread(_moonraker_cfs_objects, base)
    except Exception:
        cfs_objects = []

    poll_objects = base_objects + cfs_objects
    url = _moonraker_build_url(base, poll_objects)
    last_cfs_discovery = _now()

    native_spoolman_detected, native_spoolman_warning = await _drain_to_thread(_moonraker_detect_native_spoolman, base)

    # Optional: if enabled, we import material/color/name from CFS objects into our local slots.
    cfs_autosync = bool(cfg.get("cfs_autosync", False))

    # Pull Moonraker's global history occasionally (read-only).
    last_hist_fetch = 0.0
    hist_every_sec = 60.0

    while True:
        try:
            if not cfs_objects and (_now() - last_cfs_discovery) >= 30.0:
                last_cfs_discovery = _now()
                try:
                    cfs_objects = await _drain_to_thread(_moonraker_cfs_objects, base)
                    poll_objects = base_objects + cfs_objects
                    url = _moonraker_build_url(base, poll_objects)
                except Exception:
                    cfs_objects = []

            data = await _drain_to_thread(_http_get_json, url)
            status = (((data or {}).get("result") or {}).get("status") or {})
            ps = status.get("print_stats") or {}
            vsd = status.get("virtual_sdcard") or {}

            ps_state = str(ps.get("state") or "").lower()

            filename = ps.get("filename") or vsd.get("file_path") or ""
            if isinstance(filename, str) and "/" in filename:
                filename = filename.rsplit("/", 1)[-1]
            job_id = _moonraker_current_job_id(ps, vsd)
            used = ps.get("filament_used")
            if used is None:
                printer_used_mm = 0.0
                used_mm = 0
            else:
                printer_used_mm = float(max(0.0, float(used)))
                used_mm = int(printer_used_mm)
            try:
                file_position = int(float(vsd.get("file_position") or 0))
            except Exception:
                file_position = 0
            try:
                file_size = int(float(vsd.get("file_size") or 0))
            except Exception:
                file_size = 0

            used_g = 0.0
            try:
                meta = ((vsd.get("cur_print_data") or {}).get("metadata") or {})
                lst = meta.get("filament_used_g")
                if isinstance(lst, list) and lst:
                    used_g = float(sum(float(x) for x in lst if x is not None))
            except Exception:
                used_g = 0.0

            st = load_state()
            st.printer_connected = True
            st.printer_last_error = ""
            spoolman_cfg_now = _normalize_spoolman_config(load_config())
            _set_spoolman_status(
                st,
                dry_run=bool(spoolman_cfg_now.get("dry_run", True)),
                sync_mode=str(spoolman_cfg_now.get("sync_mode") or "post_print"),
                moonraker_native_detected=bool(native_spoolman_detected),
                moonraker_native_warning=native_spoolman_warning,
            )

            # --- CFS read-only extraction (best effort) ---
            cfs_status = {k: v for k, v in (status or {}).items() if k not in ("print_stats", "virtual_sdcard")}
            if cfs_status:
                active_slot, slots_meta = _extract_cfs_slot_data(cfs_status)
                st.cfs_connected = True
                st.cfs_last_update = _now()
                st.cfs_active_slot = active_slot
                st.cfs_slots = slots_meta
                # store a small raw snapshot for debugging in the UI
                st.cfs_raw = {k: cfs_status[k] for k in list(cfs_status)[:4]}

                # If the printer reports an active slot, we can reflect it locally (no POST to printer)
                if active_slot and active_slot in st.slots:
                    st.active_slot = active_slot

                # Optional: import metadata into local slots (still read-only to printer)
                if cfs_autosync and slots_meta:
                    for sid, meta in slots_meta.items():
                        if sid not in st.slots:
                            continue
                        s = st.slots[sid]
                        mat = meta.get("material")
                        if isinstance(mat, str) and mat.strip():
                            # unknown material will be normalized to OTHER by schema
                            s.material = mat.strip().upper()  # type: ignore
                        col = meta.get("color")
                        if isinstance(col, str) and col.startswith("#") and len(col) == 7:
                            s.color_hex = col.lower()
                        name = meta.get("name")
                        if isinstance(name, str):
                            s.name = name
                        mfg = meta.get("manufacturer")
                        if isinstance(mfg, str):
                            s.manufacturer = mfg
                        st.slots[sid] = s
            else:
                _clear_cfs_connection(st)

            # --- Per-slot history tracking (read-only) ---
            # Attribute delta filament_used(mm) to the currently active slot during a print.
            # This enables per-slot history (and later accurate remaining_g calculations) even
            # for multi-color prints.
            try:
                is_printing = ps_state in ("printing", "paused")
                tracking = bool(st.job_track_name)
                curr_slot = (st.cfs_active_slot or st.active_slot or "").strip()

                # Start tracking when a print begins
                if is_printing and filename:
                    tracked_job_id = str(getattr(st, "job_track_id", "") or "").strip()
                    new_instance = bool(
                        tracking
                        and (
                            st.job_track_name != filename
                            or (job_id and tracked_job_id and job_id != tracked_job_id)
                        )
                    )
                    if (not tracking) or new_instance:
                        if new_instance:
                            _audit_preserve_interrupted(
                                "Moonraker started a new print instance before the previous lifecycle was finalized."
                            )
                        st.job_track_name = filename
                        st.job_track_id = job_id
                        st.job_track_started_at = _now()
                        st.job_track_start_key = _live_spoolman_print_key(filename, st.job_track_started_at, job_id=job_id)
                        st.job_track_start_config = _audit_sync_config(spoolman_cfg_now)
                        st.job_track_last_mm = 0
                        st.job_track_printer_used_mm = 0.0
                        st.job_track_slot_mm = {}
                        st.job_track_slot_g = {}
                        st.job_track_last_state = ps_state
                        st.job_track_file_path = ""
                        st.job_track_last_file_position = 0
                        st.job_track_file_size = 0
                        st.job_track_extruder_mode = "relative"
                        st.job_track_last_e = 0.0
                        st.job_track_retractions = {}
                        st.job_track_evidence_error = ""
                        st.job_track_range_error = ""
                        st.job_track_finalizing = False
                        st.job_track_finalization_failures = 0
                        st.job_track_parser_slot = curr_slot
                        st.job_track_parser_tail = ""
                        st.job_track_spoolman_live_synced_mm = {}
                        st.job_track_spoolman_live_last_attempt_mm = {}
                        st.job_track_spoolman_live_seq = {}
                        st.job_track_spoolman_live_blocked = {}
                        save_state(st)
                        try:
                            await _drain_to_thread(
                                _audit_ensure_active,
                                st,
                                spoolman_cfg_now,
                                filename,
                                float(st.job_track_started_at),
                                job_id,
                                late_tracking=False,
                            )
                        except Exception as e:
                            _set_spoolman_status(st, last_error=f"Print audit start failed: {e}")
                    elif job_id and not str(getattr(st, "job_track_id", "") or "").strip():
                        st.job_track_id = job_id

                    st.job_track_printer_used_mm = printer_used_mm

                    if file_size > 0:
                        st.job_track_file_size = max(int(st.job_track_file_size or 0), file_size)

                    # Attribute executed G-code extrusion to slots. Creality's
                    # print_stats.filament_used follows the live E position and
                    # can move backwards during retractions/tool changes, so it
                    # is not safe as an accumulated counter.
                    if "file_position" in vsd and curr_slot and (file_position > 0 or st.job_track_last_file_position > 0):
                        try:
                            await _drain_to_thread(
                                _track_usage_from_gcode_file, st,
                                base_url=base,
                                filename=filename,
                                virtual_sdcard=vsd,
                                file_position=file_position,
                                fallback_slot=curr_slot,
                            )
                            st.job_track_range_error = ""
                        except Exception as e:
                            st.job_track_range_error = str(e)
                            LOGGER.exception("G-code tracking failed for print %s at byte %s", st.job_track_name, st.job_track_last_file_position)
                            _set_spoolman_status(st, last_error=f"G-code usage parser failed: {e}")
                    st.job_track_last_mm = _job_track_total_mm(st)
                    st.job_track_last_state = ps_state

                    try:
                        await _drain_to_thread(_plan_spoolman_live_sync_for_current_job, st)
                    except Exception as e:
                        _set_spoolman_status(st, last_error=f"Live Spoolman sync failed: {e}")

                    # Publish a single "live" history entry per slot for the current job.
                    # This makes the right-hand "History by Slot" useful during
                    # multi-color prints (usage is attributed while printing, not only at the end).
                    try:
                        now_ts = _now()
                        slot_mm_live = st.job_track_slot_mm if isinstance(st.job_track_slot_mm, dict) else {}
                        for sid, mm_live in slot_mm_live.items():
                            try:
                                mm_i = int(round(float(mm_live or 0)))
                                if mm_i <= 0:
                                    continue
                                mat = st.slots.get(sid).material if sid in st.slots else "OTHER"
                                g_live = float(round(mm_to_g(str(mat), float(mm_i)), 2))
                                src = f"live:{st.job_track_started_at}:{st.job_track_name}:{sid}"
                                _hist_upsert_by_src(
                                    st,
                                    sid,
                                    src,
                                    {
                                        "ts": float(now_ts),
                                        "job": st.job_track_name,
                                        "used_mm": mm_i,
                                        "used_g": g_live,
                                        "result": "printing",
                                    },
                                )
                            except Exception:
                                continue
                    except Exception:
                        pass

                # Finalize when printing ends (complete/cancel/error/standby)
                if ps_state in ("complete", "completed", "cancelled", "canceled", "error", "failed") and tracking and st.job_track_name:
                    tracked_id = str(st.job_track_id or "")
                    identity_error = ""
                    if (job_id and tracked_id and job_id != tracked_id) or (filename and filename != st.job_track_name):
                        identity_error = "Terminal status refers to a different print; reconciliation is required"
                    elif not job_id and tracked_id:
                        try:
                            history = await _drain_to_thread(_moonraker_fetch_history, base, 20)
                            match = next((entry for entry in history if str(entry.get("job_id") or "") == tracked_id), None)
                            if not match or str(match.get("status") or "").lower() not in ("complete", "completed", "cancelled", "canceled", "error", "failed"):
                                identity_error = "Terminal print identity is unavailable in Moonraker history"
                        except Exception:
                            LOGGER.exception("Could not reconcile terminal print identity for %s", tracked_id)
                            identity_error = "Moonraker history is unavailable for terminal identity reconciliation"
                    elif not filename and not job_id:
                        identity_error = "Terminal print identity is unavailable"
                    if identity_error:
                        _set_spoolman_status(st, last_error=identity_error)
                        save_state(st)
                        await asyncio.sleep(interval)
                        continue
                    try:
                        st.job_track_finalizing = True
                        if not st.job_track_file_path:
                            st.job_track_file_path = _moonraker_gcode_path(st.job_track_name, vsd)
                        if file_size > 0:
                            st.job_track_file_size = max(st.job_track_file_size, file_size)
                        save_state(st)
                        if ps_state not in ("complete", "completed"):
                            if "file_position" not in vsd:
                                raise ValueError("Terminal file position is unavailable for this interrupted print")
                            await _drain_to_thread(
                                _track_usage_from_gcode_file, st, base_url=base,
                                filename=st.job_track_name, virtual_sdcard=vsd,
                                file_position=file_position, fallback_slot=curr_slot,
                            )
                        await _drain_to_thread(
                            _finish_gcode_usage_tracking, st,
                            base_url=base,
                            fallback_slot=curr_slot,
                            completed=ps_state in ("complete", "completed"),
                        )
                        st.job_track_range_error = ""
                    except Exception as e:
                        st.job_track_range_error = str(e)
                        LOGGER.exception("Finalization failed for print %s at byte %s", st.job_track_name, st.job_track_last_file_position)
                        _set_spoolman_status(st, last_error=f"G-code usage finalization failed: {e}")

                        if isinstance(e, ValueError) or (isinstance(e, HTTPError) and e.code in (404, 416)):
                            st.job_track_finalization_failures += 1
                        if st.job_track_finalization_failures >= 3:
                            st.job_track_evidence_error = f"Final evidence unavailable after repeated reads: {e}"
                            _set_spoolman_status(st, last_error=st.job_track_evidence_error)
                            audit = await _drain_to_thread(
                                _audit_finalize, st, spoolman_cfg_now, st.job_track_name,
                                float(st.job_track_started_at or 0), _now(), "interrupted",
                                str(st.job_track_id or ""), float(st.job_track_printer_used_mm or 0),
                            )
                            if audit is None:
                                await _drain_to_thread(_record_unconfigured_inconclusive, st)
                            _reset_finished_tracking(st, ps_state)
                        save_state(st)
                        await asyncio.sleep(interval)
                        continue

                    # Determine an end timestamp from Creality virtual_sdcard if available
                    end_ts = _now()
                    try:
                        cpd = (vsd.get("cur_print_data") or {})
                        et = cpd.get("end_time")
                        if et is not None:
                            end_ts = float(et)
                    except Exception:
                        pass

                    # Create history entries per slot (only if we have consumption)
                    slot_mm = st.job_track_slot_mm if isinstance(st.job_track_slot_mm, dict) else {}
                    for sid, mm in slot_mm.items():
                        try:
                            mm_i = int(round(float(mm)))
                            if mm_i <= 0:
                                continue
                            mat = st.slots.get(sid).material if sid in st.slots else "OTHER"
                            g = float(round(mm_to_g(str(mat), float(mm_i)), 2))

                            # Remove any live entry for this job/slot (so we don't show duplicates)
                            try:
                                live_src = f"live:{st.job_track_started_at}:{st.job_track_name}:{sid}"
                                h0 = st.slot_history.get(sid)
                                if isinstance(h0, list):
                                    st.slot_history[sid] = [e for e in h0 if not (isinstance(e, dict) and e.get("_src") == live_src)]
                            except Exception:
                                pass

                            _hist_push(
                                st,
                                sid,
                                {
                                    "ts": float(end_ts),
                                    "job": st.job_track_name,
                                    "used_mm": mm_i,
                                    "used_g": g,
                                    "result": ps_state,
                                },
                            )
                        except Exception:
                            continue

                    try:
                        await _drain_to_thread(
                            _plan_spoolman_sync_for_finished_job,
                            st,
                            st.job_track_name,
                            float(st.job_track_started_at or 0.0),
                            float(end_ts),
                            ps_state,
                            str(getattr(st, "job_track_id", "") or ""),
                            float(used_mm or 0.0),
                        )
                    except Exception as e:
                        _set_spoolman_status(st, last_error=f"Spoolman sync planning failed: {e}")
                        await asyncio.sleep(interval)
                        continue

                    _reset_finished_tracking(st, ps_state)
            except Exception:
                LOGGER.exception("Print tracking failed for %s", st.job_track_name)
                raise

            # --- Job usage accounting ---
            if filename or used_mm:
                display_used_mm = _job_track_total_mm(st) if st.job_track_name else used_mm
                _apply_job_usage(st, filename or st.current_job or "", display_used_mm)
                if used_g > 0.0:
                    st.current_job_filament_g = float(round(used_g, 2))

            # --- Moonraker history snapshot (global) ---
            # This is useful to show past jobs even if our per-slot tracker
            # wasn't running.  It won't reliably attribute usage to CFS slots,
            # so the UI shows it separately.
            try:
                now = _now()
                if (now - last_hist_fetch) >= hist_every_sec:
                    hist = await _drain_to_thread(_moonraker_fetch_history, base, 20)
                    if hist:
                        st.moonraker_history = hist
                    last_hist_fetch = now
            except Exception:
                pass

            save_state(st)
        except Exception as e:
            LOGGER.exception("Moonraker polling failed")
            st = load_state()
            st.printer_connected = False
            st.printer_last_error = str(e)
            _clear_cfs_connection(st)
            st.updated_at = time.time()
            save_state(st)

        await asyncio.sleep(interval)


async def _restart_moonraker_poll_task() -> None:
    global MOONRAKER_POLL_TASK
    if MOONRAKER_POLL_TASK and not MOONRAKER_POLL_TASK.done():
        MOONRAKER_POLL_TASK.cancel()
        try:
            await MOONRAKER_POLL_TASK
        except asyncio.CancelledError:
            pass
    MOONRAKER_POLL_TASK = None
    cfg = load_config()
    if (cfg.get("moonraker_url") or "").strip():
        MOONRAKER_POLL_TASK = asyncio.create_task(moonraker_poll_loop())



@asynccontextmanager
async def _lifespan(_app):
    global MOONRAKER_POLL_TASK
    _ensure_data_files()
    await _restart_moonraker_poll_task()
    try:
        yield
    finally:
        if MOONRAKER_POLL_TASK and not MOONRAKER_POLL_TASK.done():
            MOONRAKER_POLL_TASK.cancel()
            try:
                await MOONRAKER_POLL_TASK
            except asyncio.CancelledError:
                pass
        MOONRAKER_POLL_TASK = None


app = FastAPI(title="spoolman-cfs-sync", version="0.1.1", lifespan=_lifespan)


@app.middleware("http")
async def _no_cache_static(request: Request, call_next):
    """Disable browser caching for /static assets.

    This project is frequently updated in-place on the host. Some browsers keep
    serving an older /static/app.js via 304 responses unless caching is
    explicitly disabled. Prevent that.
    """
    response = await call_next(request)
    path = request.url.path or ""
    if path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-store, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response

# Static UI on /
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
def index():
    return FileResponse(str(STATIC_DIR / "index.html"))


# --- Public API ---
@app.get("/api/state", response_model=AppState)
def api_state():
    return load_state()


@app.post("/api/moonraker/allocate", response_model=AppState)
def api_moonraker_allocate(req: MoonrakerAllocateRequest):
    """Store local per-slot allocation for a Moonraker history job.

    This never talks to the printer. It only enriches our local per-slot history.
    """
    st = load_state()
    key = (req.job_key or "").strip() or _job_key(req.job_key, req.ts, req.job)

    # Normalize alloc_g: drop zeros/negatives
    alloc: Dict[str, float] = {}
    for sid, g in (req.alloc_g or {}).items():
        try:
            gv = float(g)
            if gv > 0:
                alloc[str(sid)] = float(round(gv, 2))
        except Exception:
            continue

    if not alloc:
        raise HTTPException(status_code=400, detail="alloc_g must contain at least one positive value")

    # Persist allocation
    st.moonraker_allocations[key] = {"job": req.job, "ts": float(req.ts), "alloc_g": alloc}

    # Push entries into per-slot history (and replace previous pushes for this key)
    # We keep a marker so we can de-duplicate.
    marker = f"moonraker:{key}"
    for sid in alloc.keys():
        h = st.slot_history.get(sid)
        if isinstance(h, list):
            # Remove previous entries for this marker and adjust epoch totals accordingly.
            new_h = []
            removed_g = 0.0
            for e in h:
                if isinstance(e, dict) and e.get("_src") == marker:
                    try:
                        removed_g += float(e.get("used_g") or 0.0)
                    except Exception:
                        pass
                    continue
                new_h.append(e)
            st.slot_history[sid] = new_h
            if removed_g > 0:
                try:
                    s = st.slots.get(sid)
                    if s:
                        # Only subtract from current epoch total if the marker entries
                        # were added in the current epoch.
                        # (Older epochs should not affect current totals.)
                        # We approximate by checking the current slot epoch matches the
                        # epoch on the first removed entry if available.
                        s.spool_epoch_consumed_g_total = max(0.0, float(getattr(s, "spool_epoch_consumed_g_total", 0.0) or 0.0) - float(removed_g))
                        st.slots[sid] = s
                except Exception:
                    pass

    for sid, g in alloc.items():
        _hist_push(
            st,
            sid,
            {
                "ts": float(req.ts),
                "job": req.job,
                "used_mm": 0,
                "used_g": float(round(float(g), 2)),
                "result": "history",
                "_src": marker,
            },
        )
        _inc_slot_epoch_consumed(st, sid, float(g))

    save_state(st)
    return st


def _ui_state_dict(state: AppState) -> dict:
    """Convert internal AppState to the UI payload the static frontend expects."""
    d = state.model_dump(exclude={"spoolman_sync_records", "job_track_start_config"})
    slots_in = d.get("slots", {}) or {}
    slots_out: Dict[str, dict] = {}
    for slot_id, sd in slots_in.items():
        if not isinstance(sd, dict):
            sd = _model_dump(sd)
        out = dict(sd)
        if "color_hex" in out and "color" not in out:
            out["color"] = out.pop("color_hex")
        if "manufacturer" in out and "vendor" not in out:
            out["vendor"] = out.get("manufacturer", "")

        # Derived spool metrics (purely local)
        # - spool_consumed_g: running total for current epoch (stable even if UI history is trimmed)
        # - spool_used_g: consumption since the last "Apply" reference
        # - spool_remaining_g: computed remaining weight
        try:
            consumed = float(out.get("spool_epoch_consumed_g_total") or 0.0)
            out["spool_consumed_g"] = round(consumed, 2)

            ref_rem = out.get("spool_ref_remaining_g")
            ref_cons = out.get("spool_ref_consumed_g")
            if ref_rem is not None and ref_cons is not None:
                # Remaining decreases only by consumption since reference point
                since = max(0.0, consumed - float(ref_cons))
                remaining = max(0.0, float(ref_rem) - since)
                out["spool_remaining_g"] = round(remaining, 1)
                out["spool_used_g"] = round(since, 1)
        except Exception:
            pass

        slots_out[slot_id] = out
    d["slots"] = slots_out

    # UI expects job info as flat fields
    d.setdefault("current_job", "")
    d.setdefault("current_job_filament_mm", 0)
    d.setdefault("current_job_filament_g", 0.0)

    # printer connection info for header badge
    d.setdefault("printer_connected", False)
    d.setdefault("printer_last_error", "")

    d.setdefault("cfs_connected", False)
    d.setdefault("cfs_last_update", 0.0)
    d.setdefault("cfs_active_slot", None)
    d.setdefault("cfs_slots", {})
    d.setdefault("cfs_raw", {})
    d.setdefault("spoolman_status", _default_spoolman_status())
    records = state.spoolman_sync_records or {}
    recent_records = heapq.nlargest(
        UI_SYNC_RECORD_LIMIT, records.items(),
        key=lambda item: float(item[1].get("updated_at") or item[1].get("created_at") or 0.0) if isinstance(item[1], dict) else 0.0,
    )
    d["spoolman_sync_records"] = dict(recent_records)
    d["printer_config"] = _printer_public_config()
    d["spoolman_config"] = _spoolman_public_config()

    return d


def _slot_consumed_g_epoch(state: AppState, slot: str) -> float:
    try:
        s = state.slots.get(slot)
        return float(getattr(s, "spool_epoch_consumed_g_total", 0.0) or 0.0)
    except Exception:
        return 0.0


def _clear_local_accounting(state: AppState) -> AppState:
    if str(getattr(state, "job_track_name", "") or "").strip():
        raise HTTPException(status_code=409, detail="Cannot clear local accounting while a print is being tracked.")

    state.slot_history = {}
    state.moonraker_allocations = {}
    state.spoolman_sync_records = {}

    state.current_job = ""
    state.current_job_filament_mm = 0
    state.current_job_filament_g = 0.0
    state.last_accounted_job_mm = 0
    state.last_accounted_slot = None

    state.job_track_name = ""
    state.job_track_id = ""
    state.job_track_started_at = 0.0
    state.job_track_last_mm = 0
    state.job_track_printer_used_mm = 0.0
    state.job_track_slot_mm = {}
    state.job_track_slot_g = {}
    state.job_track_last_state = ""
    state.job_track_file_path = ""
    state.job_track_last_file_position = 0
    state.job_track_file_size = 0
    state.job_track_extruder_mode = "relative"
    state.job_track_last_e = 0.0
    state.job_track_retractions = {}
    state.job_track_evidence_error = ""
    state.job_track_range_error = ""
    state.job_track_finalizing = False
    state.job_track_start_key = ""
    state.job_track_start_config = None
    state.job_track_parser_slot = ""
    state.job_track_parser_tail = ""
    state.job_track_spoolman_live_synced_mm = {}
    state.job_track_spoolman_live_last_attempt_mm = {}
    state.job_track_spoolman_live_seq = {}
    state.job_track_spoolman_live_blocked = {}

    for sid, slot in list((state.slots or {}).items()):
        try:
            slot.spool_epoch_consumed_g_total = 0.0
            if slot.spool_ref_consumed_g is not None:
                slot.spool_ref_consumed_g = 0.0
            state.slots[sid] = slot
        except Exception:
            continue

    save_state(state)
    save_audits(_empty_audit_store())
    return state


# --- UI API (static frontend uses /api/ui/* and expects {"result": ...}) ---
@app.post("/api/ui/update/check", response_model=ApiResponse)
def api_ui_update_check() -> ApiResponse:
    try:
        return ApiResponse(result=_app_update_check(fetch=True))
    except Exception as e:
        return ApiResponse(
            result={
                "supported": False,
                "update_available": False,
                "can_update": False,
                "message": f"Could not check for updates: {e}",
                "checked_at": _now(),
            }
        )


@app.post("/api/ui/update/apply", response_model=ApiResponse)
def api_ui_update_apply() -> ApiResponse:
    try:
        return ApiResponse(result=_apply_app_update(schedule_restart=True))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Could not apply update: {e}") from e


@app.get("/api/ui/state", response_model=ApiResponse)
def api_ui_state() -> ApiResponse:
    return ApiResponse(result=_ui_state_dict(load_state()))


_AUDIT_UNSET = object()


def _retry_policy(record: dict, state: AppState, cfg: dict, audit=_AUDIT_UNSET) -> dict:
    audit_id = str(record.get("audit_id") or "")
    if audit is _AUDIT_UNSET:
        audit = _find_audit(audit_id) if audit_id else None
    initial = retry_eligibility(record, audit, [], cfg)
    if not initial["can_retry"]:
        return initial
    spool_id = record.get("spool_id")
    if not spool_id and isinstance(audit, dict):
        spool_id = ((audit.get("config") or {}).get("slot_mappings") or {}).get(str(record.get("slot") or "").upper())
    related = _audit_spool_records(audit, state, spool_id) if isinstance(audit, dict) and spool_id else []
    return retry_eligibility(record, audit, related, cfg)


@app.get("/api/ui/audits", response_model=ApiResponse)
def api_ui_audits() -> ApiResponse:
    store = load_audits()
    audits = []
    if isinstance(store.get("active"), dict):
        audits.append(_audit_summary(store["active"]))
    audits.extend(_audit_summary(a) for a in store.get("completed", []) if isinstance(a, dict))
    state = load_state()
    records = state.spoolman_sync_records or {}
    cfg = _normalize_spoolman_config(load_config())
    legacy = [
        {"record_key": key, **record, "retry_eligibility": _retry_policy(record, state, cfg)}
        for key, record in sorted(
            ((k, v) for k, v in records.items() if isinstance(v, dict) and not v.get("audit_id") and not v.get("details_archived")),
            key=lambda item: float(item[1].get("updated_at") or item[1].get("created_at") or 0.0),
            reverse=True,
        )[:UI_SYNC_RECORD_LIMIT]
    ]
    return ApiResponse(result={"audits": audits, "legacy_records": legacy, "retention": AUDIT_RETENTION})


@app.get("/api/ui/audits/{audit_id}", response_model=ApiResponse)
def api_ui_audit_detail(audit_id: str) -> ApiResponse:
    audit = _find_audit(str(audit_id or "").strip())
    if not isinstance(audit, dict):
        raise HTTPException(status_code=404, detail="Unknown print audit")
    state = load_state()
    cfg = _normalize_spoolman_config(load_config())
    eligibility = {key: _retry_policy(record, state, cfg, audit) for key, record in (state.spoolman_sync_records or {}).items() if isinstance(record, dict) and record.get("audit_id") == audit_id}
    return ApiResponse(result={"audit": audit, "remediation": _audit_remediation(audit, state, cfg), "retry_eligibility": eligibility})


def _sanitized_audit_export(value: Any) -> Any:
    if isinstance(value, dict):
        blocked = {"url", "spoolman_url", "moonraker_url", "cfs_raw", "raw_cfs_payload"}
        return {str(k): _sanitized_audit_export(v) for k, v in value.items() if str(k).lower() not in blocked}
    if isinstance(value, list):
        return [_sanitized_audit_export(v) for v in value]
    if isinstance(value, str):
        return re.sub(r"https?://[^\s\"'<>]+", "[redacted-url]", value, flags=re.IGNORECASE)
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return str(value)


@app.get("/api/ui/audits/{audit_id}/export")
def api_ui_audit_export(audit_id: str):
    audit = _find_audit(str(audit_id or "").strip())
    if not isinstance(audit, dict):
        raise HTTPException(status_code=404, detail="Unknown print audit")
    payload = _sanitized_audit_export(
        {
            "schema": "spoolman-cfs-sync.print-audit.v1",
            "exported_at": _now(),
            "audit": audit,
        }
    )
    safe_id = re.sub(r"[^A-Za-z0-9._-]+", "-", str(audit_id))
    return JSONResponse(
        content=payload,
        headers={"Content-Disposition": f'attachment; filename="print-audit-{safe_id}.json"'},
    )


@app.post("/api/ui/printer/config", response_model=ApiResponse)
async def api_ui_printer_config(req: UiPrinterConfigRequest) -> ApiResponse:
    update = _req_dump(req, exclude_unset=True)
    _update_printer_config(update)
    await _restart_moonraker_poll_task()
    return ApiResponse(result=_ui_state_dict(load_state()))


@app.get("/api/ui/spoolman/status", response_model=ApiResponse)
def api_ui_spoolman_status() -> ApiResponse:
    st = load_state()
    payload = {
        "config": _spoolman_public_config(),
        "status": st.spoolman_status,
        "records": st.spoolman_sync_records,
    }
    return ApiResponse(result=payload)


@app.post("/api/ui/spoolman/config", response_model=ApiResponse)
def api_ui_spoolman_config(req: UiSpoolmanConfigRequest) -> ApiResponse:
    update = _req_dump(req, exclude_unset=True)
    cfg = _update_spoolman_config(update)
    st = load_state()
    _set_spoolman_status(
        st,
        dry_run=bool(cfg.get("dry_run", True)),
        sync_mode=str(cfg.get("sync_mode") or "post_print"),
    )
    save_state(st)
    return ApiResponse(result=_ui_state_dict(st))


# Tokens are process-local, single-use, and expire quickly. A restart invalidates previews.
CFS_PREVIEWS = {}
CFS_OPERATION_LOCK = threading.RLock()
CFS_HISTORY_PATH = DATA_DIR / "cfs_material_history.json"

class CfsPreviewRequest(BaseModel):
    slot: str
    spool_id: int
    profile_id: str
    filament_id: Optional[int] = None

class CfsPreferenceRequest(BaseModel):
    slot: str
    spool_id: int
    filament_id: int
    profile_id: str


def _cfs_save_preference(req: CfsPreferenceRequest) -> ApiResponse:
    if req.filament_id <= 0 or not req.profile_id or len(req.profile_id) > 128:
        raise HTTPException(status_code=400, detail="Invalid filament or profile")
    with CFS_OPERATION_LOCK:
        cfg = load_config()
        base, spool_url, spool, color = _cfs_check_context(cfg, req.slot, req.spool_id)
        if spool["filament"]["id"] != req.filament_id:
            raise HTTPException(status_code=400, detail="Filament changed")
        ws = cfs_materials.connect(_normalize_printer_config(cfg)["moonraker_url"])
        try:
            data = cfs_materials.snapshot(ws)
        finally:
            ws.close()
        desired = cfs_materials.target(data, req.slot, req.profile_id, color)
        if str(spool["filament"].get("material") or "").strip().upper() != desired["type"].strip().upper():
            raise HTTPException(status_code=400, detail="Material does not match")
        with CONTROL_LOCK:
            cfg = load_config()
            current_spool = _normalize_spoolman_config(cfg)
            if (current_spool["slot_mappings"].get(req.slot) != req.spool_id
                    or current_spool["url"] != spool_url
                    or _normalize_printer_config(cfg)["moonraker_url"] != base
                    or cfg.get("cfs_material_writes") is not True):
                raise HTTPException(status_code=400, detail="Printer or mapping changed")
            prefs = cfg.get("cfs_profile_preferences")
            prefs = dict(prefs) if isinstance(prefs, dict) else {}
            prefs[str(req.filament_id)] = req.profile_id
            cfg["cfs_profile_preferences"] = prefs
            _write_json_atomic(CONFIG_PATH, cfg)
    return ApiResponse(result={"saved": True})


@app.post("/api/ui/cfs-materials/preference", response_model=ApiResponse)
def api_cfs_preference(req: CfsPreferenceRequest) -> ApiResponse:
    try:
        return _cfs_save_preference(req)
    except HTTPException:
        raise
    except Exception as exc:
        message = str(exc) if isinstance(exc, cfs_materials.CfsError) else "Printer or network communication failed"
        raise HTTPException(status_code=400, detail=message) from exc


@app.get("/api/ui/cfs-materials/preference/{filament_id}", response_model=ApiResponse)
def api_cfs_get_preference(filament_id: int) -> ApiResponse:
    cfg = load_config()
    prefs = cfg.get("cfs_profile_preferences")
    return ApiResponse(result={"profile_id": prefs.get(str(filament_id)) if isinstance(prefs, dict) else None})


class CfsApplyRequest(BaseModel):
    token: str


def _cfs_load_history():
    try:
        value = json.loads(CFS_HISTORY_PATH.read_text())
        return value if isinstance(value, list) else []
    except (OSError, ValueError):
        return []


def _cfs_history(entry):
    entry = dict(entry)
    for key in ("before", "after"):
        if isinstance(entry.get(key), dict):
            entry[key] = {k: v for k, v in entry[key].items() if k in ("rfid", "vendor", "type", "name", "color", "minTemp", "maxTemp", "pressure")}
    history = _cfs_load_history()
    if not isinstance(history, list):
        history = []
    if entry.get("operation_id"):
        history = [item for item in history if item.get("operation_id") != entry["operation_id"]]
    history.append({"at": _now(), **entry})
    _write_json_atomic(CFS_HISTORY_PATH, history[-100:])


def _cfs_check_context(cfg, slot, spool_id):
    if cfg.get("cfs_material_writes") is not True:
        raise cfs_materials.CfsError("Printer material writes are disabled in Settings")
    scfg = _normalize_spoolman_config(cfg)
    if scfg["slot_mappings"].get(slot) != spool_id:
        raise cfs_materials.CfsError("Slot mapping changed")
    if load_state().job_track_name:
        raise cfs_materials.CfsError("A print is being tracked")
    base = _normalize_printer_config(cfg)["moonraker_url"]
    status = _http_get_json(_moonraker_build_url(base, ["print_stats"]))
    if not isinstance(status, dict) or status.get("error"):
        raise cfs_materials.CfsError("Moonraker print state unavailable")
    ps = ((status.get("result") or {}).get("status") or {}).get("print_stats") or {}
    if ps.get("state") not in ("standby", "complete", "cancelled"):
        raise cfs_materials.CfsError("Moonraker print state is not confirmed idle")
    spool = _spoolman_get_spool(spool_id, scfg)
    if not isinstance(spool, dict) or spool.get("id") != spool_id:
        raise cfs_materials.CfsError("Mapped spool is unavailable")
    filament = spool.get("filament") or {}
    if spool.get("archived") is True or not isinstance(filament, dict) or not isinstance(filament.get("id"), int) or isinstance(filament.get("id"), bool):
        raise cfs_materials.CfsError("Spool or filament is unavailable")
    if filament.get("multi_color_hex") or filament.get("multi_color_hexes"):
        raise cfs_materials.CfsError("Multicolor filament is not supported")
    color = filament.get("color_hex")
    if isinstance(color, str) and not color.startswith("#"):
        color = "#" + color
    if not isinstance(color, str):
        raise cfs_materials.CfsError("Spool has no single RGB color")
    return base, scfg["url"], spool, color


@app.get("/api/ui/cfs-materials/{slot}", response_model=ApiResponse)
def api_cfs_materials(slot: str) -> ApiResponse:
    try:
        cfg = load_config()
        ws = cfs_materials.connect(_normalize_printer_config(cfg)["moonraker_url"])
        try:
            data = cfs_materials.snapshot(ws)
        finally:
            ws.close()
        box, material = cfs_materials.select(data, slot)
        try:
            cfs_materials.editable(data, slot)
            reason = ""
        except cfs_materials.CfsError as exc:
            reason = str(exc)
        return ApiResponse(result={"slot": {k: material.get(k) for k in ("id", "state", "rfid", "vendor", "type", "name", "color", "minTemp", "maxTemp", "pressure")}, "profiles": cfs_materials.profiles(data), "reason": reason,
                                   "history": [h for h in _cfs_load_history() if h.get("slot") == slot][-20:]})
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc) if isinstance(exc, cfs_materials.CfsError) else "Printer status unavailable") from exc


@app.post("/api/ui/cfs-materials/preview", response_model=ApiResponse)
def api_cfs_preview(req: CfsPreviewRequest) -> ApiResponse:
    try:
        with CFS_OPERATION_LOCK:
            cfg = load_config()
            base, spool_url, spool, color = _cfs_check_context(cfg, req.slot, req.spool_id)
            if req.filament_id is not None and spool["filament"]["id"] != req.filament_id:
                raise cfs_materials.CfsError("Filament changed")
            ws = cfs_materials.connect(base)
            try:
                data = cfs_materials.snapshot(ws)
            finally:
                ws.close()
            desired = cfs_materials.target(data, req.slot, req.profile_id, color)
            current = cfs_materials.select(data, req.slot)[1]
            if str((spool.get("filament") or {}).get("material") or "").strip().upper() != desired["type"].strip().upper():
                raise cfs_materials.CfsError("Printer profile material does not match the spool")
            token = secrets.token_urlsafe(32)
            now = _now()
            for key in list(CFS_PREVIEWS):
                if CFS_PREVIEWS[key]["expires"] < now:
                    del CFS_PREVIEWS[key]
            CFS_PREVIEWS[token] = {"expires": now + 60, "base": base, "spool_url": spool_url,
                "slot": req.slot, "spool_id": req.spool_id, "profile_id": req.profile_id,
                "spool": cfs_materials.fingerprint(spool), "current": cfs_materials.fingerprint(current), "desired": desired}
            return ApiResponse(result={"token": token, "current": current, "desired": desired,
                                       "matches": cfs_materials.matches(current, desired)})
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc) if isinstance(exc, cfs_materials.CfsError) else "Printer or network communication failed") from exc


@app.post("/api/ui/cfs-materials/apply", response_model=ApiResponse)
def api_cfs_apply(req: CfsApplyRequest) -> ApiResponse:
    entry = {"status": "error", "operation_id": secrets.token_hex(12)}
    update_locked = False
    try:
        with CFS_OPERATION_LOCK:
            update_locked = APP_UPDATE_LOCK.acquire(blocking=False)
            if not update_locked:
                raise cfs_materials.CfsError("Application update in progress")
            preview = CFS_PREVIEWS.pop(req.token, None)
            if not preview or preview["expires"] < _now():
                raise cfs_materials.CfsError("Preview expired; preview again")
            entry.update(slot=preview["slot"], spool_id=preview["spool_id"])
            cfg = load_config()
            base, spool_url, spool, color = _cfs_check_context(cfg, preview["slot"], preview["spool_id"])
            if base != preview["base"] or spool_url != preview["spool_url"] or cfs_materials.fingerprint(spool) != preview["spool"]:
                raise cfs_materials.CfsError("Printer or spool changed; preview again")
            ws = cfs_materials.connect(base)
            try:
                data = cfs_materials.snapshot(ws)
                snapshot_at = time.monotonic()
                desired = cfs_materials.target(data, preview["slot"], preview["profile_id"], color)
                current = cfs_materials.select(data, preview["slot"])[1]
                if str((spool.get("filament") or {}).get("material") or "").strip().upper() != desired["type"].strip().upper():
                    raise cfs_materials.CfsError("Printer profile material does not match the spool")
                if desired != preview["desired"] or cfs_materials.fingerprint(current) != preview["current"]:
                    raise cfs_materials.CfsError("Slot or material profile changed; preview again")
                # Serialize the final local checks and dispatch against configuration changes.
                with CONTROL_LOCK, STATE_LOCK:
                    latest = load_config()
                    latest_spool = _normalize_spoolman_config(latest)
                    if (time.monotonic() - snapshot_at > 1 or _now() >= preview["expires"] or latest.get("cfs_material_writes") is not True
                            or _normalize_printer_config(latest)["moonraker_url"] != base
                            or latest_spool["url"] != spool_url
                            or latest_spool["slot_mappings"].get(preview["slot"]) != preview["spool_id"]
                            or load_state().job_track_name):
                        raise cfs_materials.CfsError("Printer, mapping, or tracking changed; preview again")
                    if cfs_materials.matches(current, desired):
                        entry.update(status="unchanged", message="Already matches")
                    else:
                        entry.update(status="uncertain", message="Write may be sent; confirmation unavailable", before=current, after=desired)
                        _cfs_history(entry)
                        cfs_materials.send(ws, desired)
                if entry["status"] == "uncertain":
                    confirmed = False
                    for attempt in range(3):
                        if attempt:
                            time.sleep(0.25)
                        verify_ws = cfs_materials.connect(base)
                        try:
                            fresh = cfs_materials.snapshot(verify_ws)
                        finally:
                            verify_ws.close()
                        if cfs_materials.matches(cfs_materials.editable(fresh, preview["slot"]), desired):
                            confirmed = True
                            break
                    if not confirmed:
                        raise cfs_materials.CfsError("Write sent but readback does not match")
                    entry.update(status="applied", message="Confirmed by printer", before=current, after=desired)
            finally:
                ws.close()
            _cfs_history(entry)
            return ApiResponse(result=entry)
    except Exception as exc:
        message = str(exc) if isinstance(exc, cfs_materials.CfsError) else "Printer or network communication failed"
        entry["message"] = message if entry["status"] != "uncertain" else "Write may have been sent; check printer before trying again: " + message
        _cfs_history(entry)
        raise HTTPException(status_code=400, detail=entry["message"]) from exc
    finally:
        if update_locked:
            APP_UPDATE_LOCK.release()


@app.post("/api/ui/spoolman/mapping", response_model=ApiResponse)
def api_ui_spoolman_mapping(req: UiSpoolmanMappingRequest) -> ApiResponse:
    with CONTROL_LOCK:
        previous = _normalize_spoolman_config(load_config())["slot_mappings"].get(req.slot)
        _update_spoolman_mapping(req.slot, req.spool_id)
        result = _ui_state_dict(load_state())
        result["mapping_changed"] = previous != req.spool_id
    return ApiResponse(result=result)


@app.post("/api/ui/spoolman/test", response_model=ApiResponse)
def api_ui_spoolman_test() -> ApiResponse:
    st = load_state()
    cfg = _normalize_spoolman_config(load_config())
    try:
        _spoolman_health(cfg)
        _set_spoolman_status(
            st,
            connected=True,
            last_check_at=_now(),
            last_error="",
            dry_run=bool(cfg.get("dry_run", True)),
            sync_mode=str(cfg.get("sync_mode") or "post_print"),
        )
    except Exception as e:
        _set_spoolman_status(
            st,
            connected=False,
            last_check_at=_now(),
            last_error=str(e),
            dry_run=bool(cfg.get("dry_run", True)),
            sync_mode=str(cfg.get("sync_mode") or "post_print"),
        )
    save_state(st)
    return ApiResponse(result=_ui_state_dict(st))


@app.get("/api/ui/spoolman/spools", response_model=ApiResponse)
def api_ui_spoolman_spools() -> ApiResponse:
    st = load_state()
    cfg = _normalize_spoolman_config(load_config())
    try:
        spools = _spoolman_list_spools(cfg)
        _set_spoolman_status(
            st,
            connected=True,
            last_check_at=_now(),
            last_error="",
            dry_run=bool(cfg.get("dry_run", True)),
            sync_mode=str(cfg.get("sync_mode") or "post_print"),
        )
        save_state(st)
        return ApiResponse(result={"spools": spools, "status": st.spoolman_status})
    except Exception as e:
        _set_spoolman_status(
            st,
            connected=False,
            last_check_at=_now(),
            last_error=str(e),
            dry_run=bool(cfg.get("dry_run", True)),
            sync_mode=str(cfg.get("sync_mode") or "post_print"),
        )
        save_state(st)
        raise HTTPException(status_code=502, detail=str(e))


@app.post("/api/ui/spoolman/retry", response_model=ApiResponse)
@_serialized(DELIVERY_LOCK)
def api_ui_spoolman_retry(req: UiSpoolmanRetryRequest) -> ApiResponse:
    st = load_state()
    key = (req.record_key or "").strip()
    rec = (st.spoolman_sync_records or {}).get(key)
    if not isinstance(rec, dict):
        raise HTTPException(status_code=404, detail="Unknown Spoolman sync record")
    status = str(rec.get("status") or "")
    cfg = _normalize_spoolman_config(load_config())
    audit_id = str(rec.get("audit_id") or "").strip()
    audit = _find_audit(audit_id) if audit_id else None
    policy = _retry_policy(rec, st, cfg, audit)
    if not policy["can_retry"]:
        raise HTTPException(status_code=409, detail=policy["reason"])
    retry_record = dict(rec)
    sid = str(retry_record.get("slot") or "").strip().upper()
    frozen = audit.get("config") if isinstance(audit, dict) and isinstance(audit.get("config"), dict) else {}
    if isinstance(audit, dict):
        frozen_url = str(frozen.get("url") or "").strip().rstrip("/")
        if not frozen_url:
            raise HTTPException(status_code=409, detail="This audit did not record its original Spoolman server; retry is blocked.")
        cfg["url"] = frozen_url
    mappings = frozen.get("slot_mappings") if isinstance(frozen.get("slot_mappings"), dict) else cfg.get("slot_mappings")
    if not isinstance(mappings, dict):
        mappings = {}
    if sid in mappings:
        retry_record["spool_id"] = mappings.get(sid)
    if isinstance(audit, dict) and retry_record.get("spool_id"):
        spool_id = int(retry_record["spool_id"])
        records = _audit_spool_records(audit, st, spool_id)
        outstanding = [r for r in records if r.get("sync_phase") != "audit_fix" and r.get("status") in ("failed", "pending", "skipped_invalid_spool") and not r.get("settled_by")]
        if len(outstanding) > 1:
            raise HTTPException(status_code=409, detail="Multiple records share this spool; reconcile the combined balance before retrying.")
        snapshots = audit.get("snapshots") or {}
        observations = audit.get("reconciliation_observations") or []
        latest = observations[-1].get("snapshots", {}) if observations else snapshots.get("after", {})
        prior = latest.get(str(spool_id), {}) if isinstance(latest, dict) else {}
        expected_used = _audit_number(prior.get("used_length_mm")) if isinstance(prior, dict) else None
        try:
            fresh = _spoolman_get_spool(spool_id, cfg)
            current_used = _audit_first_number(fresh, "used_length", "used_length_mm")
        except Exception as e:
            raise HTTPException(status_code=409, detail=f"Cannot establish current inventory for retry: {e}") from e
        before = (snapshots.get("before") or {}).get(str(spool_id), {})
        before_used = _audit_number(before.get("used_length_mm")) if isinstance(before, dict) else None
        expected = _audit_expected_inventory_change(audit, spool_id)
        if expected_used is None or current_used is None or before_used is None or expected is None or abs(current_used - expected_used) > AUDIT_TOLERANCE_MM:
            raise HTTPException(status_code=409, detail="Inventory evidence changed or is unavailable; review before retrying.")
        if status == "dry_run":
            if abs(current_used - before_used) > AUDIT_TOLERANCE_MM:
                raise HTTPException(status_code=409, detail="Inventory changed since the dry-run print began; review before conversion.")
        else:
            missing = max(0.0, expected - (current_used - before_used))
            if float(retry_record.get("used_mm") or 0.0) > missing + AUDIT_TOLERANCE_MM:
                raise HTTPException(status_code=409, detail="The individual retry exceeds the remaining spool balance.")
    delivered = _spoolman_sync_record(st, key, retry_record, cfg)
    if audit_id:
        _audit_refresh_after_retry(audit_id, cfg, acted_spool_id=retry_record.get("spool_id"))
    result = _ui_state_dict(load_state())
    result["retry"] = {"record_key": key, "status": delivered.get("status"), "error": delivered.get("error", "")}
    return ApiResponse(result=result)


def _auto_native_spoolman_safe(config: dict) -> tuple[bool, str]:
    """Require a current, authoritative native-integration check for auto repair."""
    base = str((config or {}).get("moonraker_url") or "").strip().rstrip("/")
    if not base:
        return False, "Moonraker URL is unavailable for the native integration check."
    try:
        info = _http_get_json(base + "/server/info", timeout=2.5)
        result = info.get("result") if isinstance(info, dict) else None
        components = result.get("components") if isinstance(result, dict) else None
        if not isinstance(components, list):
            return False, "Moonraker native integration status is unavailable."
        failed_components = result.get("failed_components") or []
        if isinstance(failed_components, list) and any(str(component).lower() == "spoolman" for component in failed_components):
            return False, "Moonraker native Spoolman component failed to load."
        if not any(str(component).lower() == "spoolman" for component in components):
            return True, ""
        status = _http_get_json(base + "/server/spoolman/status", timeout=2.5)
        result = status.get("result") if isinstance(status, dict) else None
        if not isinstance(result, dict) or "spool_id" not in result:
            return False, "Moonraker native Spoolman status is unavailable."
        if result["spool_id"] not in (None, "", 0, "0"):
            return False, "Moonraker native Spoolman has an active spool."
        return True, ""
    except Exception:
        return False, "Moonraker native integration status could not be verified."


def _auto_fix_candidate(state: AppState, audit: dict, spool_id: int) -> tuple[Optional[float], str]:
    frozen = audit.get("config") or {}
    if frozen.get("auto_fix") is not True or frozen.get("enabled") is not True or frozen.get("dry_run") is not False:
        return None, "Automatic repair was not authorized for real writes at print start."
    if str(audit.get("result") or "").lower() not in ("complete", "completed") or audit.get("completion_verdict") != "needs_attention" or audit.get("late_tracking"):
        return None, "The completed print does not have reliable discrepancy evidence."
    if not state.job_track_finalizing or state.job_track_evidence_error or state.job_track_range_error or state.job_track_file_size <= 0 or state.job_track_last_file_position != state.job_track_file_size:
        return None, "The complete executed G-code byte coverage is unavailable."
    if (state.spoolman_status or {}).get("moonraker_native_warning"):
        return None, "Moonraker native Spoolman tracking may be active."
    expected = audit.get("expected") or {}
    slots = expected.get("slots") or {}
    mappings = frozen.get("slot_mappings") or {}
    for slot, amount in slots.items():
        parsed = _audit_number(amount)
        if parsed is None or parsed < 0 or (parsed > 0 and not mappings.get(slot)):
            return None, "A used slot has invalid usage or no original mapping."
    spool_expected = _audit_number((expected.get("spools") or {}).get(str(spool_id)))
    metric = ((audit.get("completion_observed") or audit.get("observed") or {}).get("spools") or {}).get(str(spool_id), {})
    observed = _audit_number(metric.get("observed_mm"))
    if spool_expected is None or spool_expected <= 0 or observed is None or observed < 0:
        return None, "Spool usage or inventory evidence is invalid."
    snapshots = audit.get("snapshots") or {}
    first = (snapshots.get("before") or {}).get(str(spool_id), {})
    last = (snapshots.get("after") or {}).get(str(spool_id), {})
    first_filament = (first.get("filament") or {}).get("filament_id")
    last_filament = (last.get("filament") or {}).get("filament_id")
    first_used = _audit_number(first.get("used_length_mm"))
    last_used = _audit_number(last.get("used_length_mm"))
    if first_used is None or last_used is None or first_used < 0 or last_used < 0:
        return None, "The recorded inventory length is unavailable or invalid."
    if not first.get("available") or not last.get("available") or first.get("spool_id") != spool_id or last.get("spool_id") != spool_id or not first_filament or first_filament != last_filament:
        return None, "The original spool identity cannot be verified."
    records = _audit_spool_records(audit, state, spool_id)
    failed = 0.0
    synced = 0.0
    for record in records:
        phase = record.get("sync_phase") or record.get("phase")
        status = record.get("status")
        amount = _audit_number(record.get("used_mm"))
        if amount is None or amount <= 0 or phase == "audit_fix":
            return None, "The spool has ambiguous or prior correction records."
        if status == "failed" and phase in ("post_print", "final"):
            failed += amount
        elif status == "synced" and phase in ("post_print", "final", "live"):
            synced += amount
        else:
            return None, "The spool has an uncertain, incomplete, or unsupported delivery record."
    missing = spool_expected - observed
    if missing <= AUDIT_TOLERANCE_MM:
        return None, "There is no proven positive shortfall for this spool."
    if abs((failed + synced) - spool_expected) > 0.001 or abs(synced - observed) > 0.001 or abs(failed - missing) > 0.001:
        return None, "Clean failures do not exactly explain the recorded shortfall."
    return float(round(missing, 3)), ""


def _auto_fix_note(audit_id: str, *, status: str, reason: str, spool_id: Optional[int] = None, amount_mm: Optional[float] = None, complete: bool = False) -> None:
    with AUDIT_LOCK:
        store = load_audits()
        audit = next((item for item in store.get("completed", []) if isinstance(item, dict) and item.get("audit_id") == audit_id), None)
        if not audit:
            raise RuntimeError("Automatic correction audit disappeared")
        repair = audit.setdefault("automatic_repair", {"started_at": _now(), "status": "running", "decisions": []})
        if status != "finished":
            repair["decisions"].append({"at": _now(), "spool_id": spool_id, "amount_mm": amount_mm, "status": status, "reason": reason})
        if complete:
            repair["status"] = "completed"
            repair["completed_at"] = _now()
        save_audits(store)


def _mark_automatic_unverified(audit_id: str) -> None:
    with AUDIT_LOCK:
        store = load_audits()
        audit = next((item for item in store.get("completed", []) if isinstance(item, dict) and item.get("audit_id") == audit_id), None)
        if not audit:
            raise RuntimeError("Automatic correction audit disappeared")
        reason = "The automatic correction was sent but the resulting inventory could not be verified."
        audit["verdict"] = "inconclusive"
        audit["reasoning"] = reason
        audit.setdefault("warnings", []).append(reason)
        if audit.get("reconciliation_observations"):
            audit["reconciliation_observations"][-1].update(verdict="inconclusive", reasoning=reason)
        save_audits(store)


@_serialized(DELIVERY_LOCK)
def _auto_fix_after_print(state: AppState, completed: dict) -> None:
    audit_id = str(completed.get("audit_id") or "")
    with AUDIT_LOCK:
        store = load_audits()
        audit = next((item for item in store.get("completed", []) if isinstance(item, dict) and item.get("audit_id") == audit_id), None)
        if not audit or "automatic_repair" in audit:
            return
        audit["automatic_repair"] = {"started_at": _now(), "status": "running", "decisions": []}
        save_audits(store)
    current = _normalize_spoolman_config(load_config())
    if current.get("auto_fix") is not True or not current.get("enabled") or current.get("dry_run"):
        _auto_fix_note(audit_id, status="skipped", reason="Automatic repair or real writes are disabled.", complete=True)
        return
    frozen = audit.get("config") or {}
    relevant_slots = [slot for slot, amount in (audit.get("expected", {}).get("slots") or {}).items() if (_audit_number(amount) or 0) > 0]
    if current.get("url") != frozen.get("url") or any((current.get("slot_mappings") or {}).get(slot) != (frozen.get("slot_mappings") or {}).get(slot) for slot in relevant_slots):
        _auto_fix_note(audit_id, status="skipped", reason="Spoolman server or a used slot mapping changed during the print.", complete=True)
        return
    safe, reason = _auto_native_spoolman_safe(load_config())
    if not safe:
        _auto_fix_note(audit_id, status="skipped", reason=reason, complete=True)
        return
    spool_keys = sorted((audit.get("expected", {}).get("spools") or {}).keys())
    if not spool_keys:
        _auto_fix_note(audit_id, status="skipped", reason="No mapped spool has complete correction evidence.", complete=True)
        return
    for key in spool_keys:
        try:
            spool_id = int(key)
            amount, reason = _auto_fix_candidate(state, audit, spool_id)
            if amount is None:
                _auto_fix_note(audit_id, spool_id=spool_id, status="skipped", reason=reason)
                continue
            result = _correct_audit_spool(UiSpoolmanAuditFixRequest(audit_id=audit_id, spool_id=spool_id, expected_missing_mm=amount), origin="automatic").result
            outcome = result.get("correction", {}).get("status") or "unknown"
            refreshed = result.get("audit") or {}
            observations = refreshed.get("reconciliation_observations") or []
            last = observations[-1] if observations else {}
            metric = ((last.get("observed") or {}).get("spools") or {}).get(key, {})
            difference = _audit_number(metric.get("difference_mm"))
            observed_spool = (last.get("snapshots") or {}).get(key, {})
            expected_filament = (((audit.get("snapshots") or {}).get("before") or {}).get(key, {}).get("filament") or {}).get("filament_id")
            observed_filament = (observed_spool.get("filament") or {}).get("filament_id")
            observed_used = _audit_number(observed_spool.get("used_length_mm"))
            verified = outcome == "synced" and difference is not None and abs(difference) <= 0.001 and not last.get("unattributed_spools") and observed_spool.get("available") and observed_spool.get("spool_id") == spool_id and bool(expected_filament) and observed_filament == expected_filament and observed_used is not None and observed_used >= 0
            if outcome in ("synced", "sending", "timeout_uncertain") and not verified:
                _mark_automatic_unverified(audit_id)
            _auto_fix_note(audit_id, spool_id=spool_id, amount_mm=amount, status="verified" if verified else outcome, reason="Automatic repair verified against Spoolman." if verified else "Automatic repair was not verified; inspect the correction record and inventory.")
            if outcome in ("sending", "timeout_uncertain"):
                break
            audit = _find_audit(audit_id) or audit
        except Exception as e:
            LOGGER.exception("Automatic audit repair failed for audit %s spool %s", audit_id, key)
            _auto_fix_note(audit_id, spool_id=int(key) if str(key).isdigit() else None, status="failed", reason=str(e))
    _auto_fix_note(audit_id, status="finished", reason="Automatic repair evaluation finished.", complete=True)


@app.post("/api/ui/spoolman/audit-fix", response_model=ApiResponse)
def api_ui_spoolman_audit_fix(req: UiSpoolmanAuditFixRequest) -> ApiResponse:
    return _correct_audit_spool(req, origin="manual")


def _correct_audit_spool(req: UiSpoolmanAuditFixRequest, *, origin: str) -> ApiResponse:
    """Apply one audit shortfall after a fresh Spoolman read.

    This intentionally never reverses an excess deduction.  An audit cannot
    prove whether excess use_length came from this app or another inventory
    actor, while a positive shortfall can be safely completed with one fresh,
    explicitly confirmed length-only deduction.
    """
    audit_id = str(req.audit_id or "").strip()
    spool_id = int(req.spool_id)
    submitted_missing_mm = float(round(float(req.expected_missing_mm), 3))
    with AUDIT_FIX_LOCK:
        state = load_state()
        audit = _find_audit(audit_id)
        if not isinstance(audit, dict):
            raise HTTPException(status_code=404, detail="Unknown print audit")

        current_cfg = _normalize_spoolman_config(load_config())
        remediation = _audit_remediation(audit, state, current_cfg)
        item = remediation.get("spools", {}).get(str(spool_id))
        if not isinstance(item, dict) or not bool(item.get("can_fix")):
            detail = item.get("reason") if isinstance(item, dict) else "This spool is not part of a correctable audit discrepancy."
            raise HTTPException(status_code=409, detail=detail)

        expected_mm = _audit_expected_inventory_change(audit, spool_id)
        snapshots = audit.get("snapshots") if isinstance(audit.get("snapshots"), dict) else {}
        before = snapshots.get("before") if isinstance(snapshots.get("before"), dict) else {}
        before_snapshot = before.get(str(spool_id)) if isinstance(before.get(str(spool_id)), dict) else {}
        before_used_mm = _audit_number(before_snapshot.get("used_length_mm"))
        if expected_mm is None or expected_mm <= AUDIT_TOLERANCE_MM or before_used_mm is None:
            raise HTTPException(status_code=409, detail="This audit lacks the positive expected usage and starting used_length needed for a correction.")

        frozen = audit.get("config") if isinstance(audit.get("config"), dict) else {}
        frozen_url = str(frozen.get("url") or "").strip().rstrip("/")
        if not frozen_url:
            raise HTTPException(status_code=409, detail="This audit did not retain its original Spoolman server; correction is blocked.")

        evidence_cfg = dict(current_cfg)
        evidence_cfg["url"] = frozen_url
        if _audit_number(frozen.get("timeout_sec")) is not None:
            evidence_cfg["timeout_sec"] = float(frozen["timeout_sec"])
        evidence_cfg["slot_mappings"] = dict(frozen.get("slot_mappings") or {})
        try:
            spool = _spoolman_get_spool(spool_id, evidence_cfg)
            if not isinstance(spool, dict):
                raise ValueError("Spoolman returned a non-object spool response")
            checked_used_mm = _audit_first_number(spool, "used_length", "used_length_mm")
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"Could not read fresh Spoolman inventory evidence: {e}") from e
        if checked_used_mm is None:
            raise HTTPException(status_code=409, detail="Spoolman did not return used_length for this spool; correction is blocked.")

        observations = audit.get("reconciliation_observations") or []
        last_snapshots = observations[-1].get("snapshots", {}) if observations else snapshots.get("after", {})
        last_snapshot = last_snapshots.get(str(spool_id), {}) if isinstance(last_snapshots, dict) else {}
        last_used = _audit_number(last_snapshot.get("used_length_mm")) if isinstance(last_snapshot, dict) else None
        if last_used is None or abs(checked_used_mm - last_used) > AUDIT_TOLERANCE_MM:
            raise HTTPException(status_code=409, detail="Inventory changed since the last recorded evidence; review intervening activity before correction.")

        fresh_observed_mm = float(round(checked_used_mm - before_used_mm, 3))
        fresh_difference_mm = float(round(fresh_observed_mm - expected_mm, 3))
        if fresh_observed_mm < -AUDIT_TOLERANCE_MM:
            _audit_refresh_after_retry(
                audit_id,
                evidence_cfg,
                acted_spool_id=spool_id,
                refresh_note="Final inventory evidence was refreshed after an audit correction check found an unexpected used_length decrease.",
            )
            raise HTTPException(status_code=409, detail="Spoolman used_length decreased since the audit; correct it manually after review.")
        if fresh_difference_mm > AUDIT_TOLERANCE_MM:
            _audit_refresh_after_retry(
                audit_id,
                evidence_cfg,
                acted_spool_id=spool_id,
                refresh_note="Final inventory evidence was refreshed after an audit correction check found an excess deduction.",
            )
            raise HTTPException(status_code=409, detail="Spoolman now shows an excess deduction; corrections only address confirmed shortfalls.")
        fresh_missing_mm = float(round(max(0.0, -fresh_difference_mm), 3))
        if fresh_missing_mm <= AUDIT_TOLERANCE_MM:
            _audit_refresh_after_retry(
                audit_id,
                evidence_cfg,
                acted_spool_id=spool_id,
                refresh_note="Final inventory evidence was refreshed after an audit correction check found no remaining shortfall.",
            )
            refreshed = _find_audit(audit_id) or audit
            return ApiResponse(result={
                "audit": refreshed,
                "remediation": _audit_remediation(refreshed, state, current_cfg),
                "correction": {"status": "not_needed", "missing_mm": fresh_missing_mm},
            })
        if abs(submitted_missing_mm - fresh_missing_mm) > 0.0005:
            _audit_refresh_after_retry(
                audit_id,
                evidence_cfg,
                acted_spool_id=spool_id,
                refresh_note="Final inventory evidence was refreshed after an audit correction check found a changed shortfall.",
            )
            raise HTTPException(
                status_code=409,
                detail=f"The shortfall changed from {submitted_missing_mm:.3f} mm to {fresh_missing_mm:.3f} mm. Review the refreshed audit before correcting it.",
            )

        # Re-read the user-controlled safety gates immediately before the write;
        # the frozen URL/mapping still determines the correction destination.
        latest_cfg = _normalize_spoolman_config(load_config())
        if not bool(latest_cfg.get("enabled", False)) or bool(latest_cfg.get("dry_run", True)):
            raise HTTPException(status_code=409, detail="Enable real Spoolman sync and turn off dry-run before correcting this audit.")
        write_cfg = dict(latest_cfg)
        write_cfg["url"] = frozen_url
        write_cfg["slot_mappings"] = dict(frozen.get("slot_mappings") or {})
        if _audit_number(frozen.get("timeout_sec")) is not None:
            write_cfg["timeout_sec"] = float(frozen["timeout_sec"])

        source_slots = _audit_source_slots(audit, spool_id)
        key = _audit_fix_record_key(audit_id, spool_id, before_used_mm, checked_used_mm, fresh_missing_mm)
        record = _base_spoolman_record(
            job_key=f"audit-fix:{audit_id}",
            job_name=str(audit.get("filename") or "Print audit correction"),
            slot_id=",".join(source_slots) or "audit",
            spool_id=spool_id,
            used_mm=fresh_missing_mm,
            used_g=0.0,
            result=str(audit.get("result") or "completed"),
        )
        record.update({
            "sync_phase": "audit_fix",
            "origin": origin,
            "auto_filament_id": ((before_snapshot.get("filament") or {}).get("filament_id") if origin == "automatic" else None),
            "auto_expected_mappings": ({slot: (frozen.get("slot_mappings") or {}).get(slot) for slot in source_slots} if origin == "automatic" else {}),
            "audit_id": audit_id,
            "source_slots": source_slots,
            "audit_expected_mm": float(round(expected_mm, 3)),
            "audit_observed_before_fix_mm": fresh_observed_mm,
            "audit_missing_mm": fresh_missing_mm,
            "audit_before_used_length_mm": float(round(before_used_mm, 3)),
            "audit_checked_used_length_mm": float(round(checked_used_mm, 3)),
        })
        corrected = _spoolman_sync_record(state, key, record, write_cfg)
        if corrected.get("status") == "synced":
            for prior in state.spoolman_sync_records.values():
                if isinstance(prior, dict) and prior.get("audit_id") == audit_id and prior.get("spool_id") == spool_id and prior.get("sync_phase") != "audit_fix" and prior.get("status") != "synced":
                    prior["settled_by"] = key
            save_state(state)
        if origin != "automatic" or corrected.get("status") in ("synced", "sending", "timeout_uncertain"):
            _audit_refresh_after_retry(
                audit_id,
                write_cfg,
                acted_spool_id=spool_id,
                refresh_note=f"Final inventory evidence was refreshed after {origin} audit correction.",
            )
        refreshed = _find_audit(audit_id) or audit
        return ApiResponse(result={
            "audit": refreshed,
            "remediation": _audit_remediation(refreshed, state, latest_cfg),
            "correction": {"record_key": key, "status": corrected.get("status"), "missing_mm": fresh_missing_mm},
        })


@app.post("/api/ui/accounting/clear", response_model=ApiResponse)
def api_ui_accounting_clear() -> ApiResponse:
    st = _clear_local_accounting(load_state())
    return ApiResponse(result=_ui_state_dict(st))


@app.post("/api/ui/moonraker/allocate", response_model=ApiResponse)
def api_ui_moonraker_allocate(req: MoonrakerAllocateRequest) -> ApiResponse:
    st = api_moonraker_allocate(req)
    return ApiResponse(result=_ui_state_dict(st))


@app.post("/api/select_slot", response_model=AppState)
def api_select_slot(req: SelectSlotRequest):
    state = load_state()
    if req.slot not in state.slots:
        raise HTTPException(status_code=404, detail="Unknown slot")
    state.active_slot = req.slot
    save_state(state)
    return state


@app.post("/api/ui/select_slot", response_model=ApiResponse)
def api_ui_select_slot(req: SelectSlotRequest) -> ApiResponse:
    state = api_select_slot(req)
    return ApiResponse(result=_ui_state_dict(state))


@app.post("/api/set_auto", response_model=AppState)
def api_set_auto(req: SetAutoRequest):
    state = load_state()
    state.auto_mode = bool(req.enabled)
    save_state(state)
    return state


@app.post("/api/ui/set_auto", response_model=ApiResponse)
def api_ui_set_auto(req: SetAutoRequest) -> ApiResponse:
    state = api_set_auto(req)
    return ApiResponse(result=_ui_state_dict(state))


@app.patch("/api/slots/{slot}", response_model=AppState)
def api_update_slot(slot: str, req: UpdateSlotRequest):
    state = load_state()
    if slot not in state.slots:
        raise HTTPException(status_code=404, detail="Unknown slot")

    s = state.slots[slot]
    update = _req_dump(req, exclude_unset=True)
    for k, v in update.items():
        setattr(s, k, v)

    state.slots[slot] = s
    save_state(state)
    return state


@app.post("/api/ui/slot/update", response_model=ApiResponse)
def api_ui_slot_update(req: UiSlotUpdateRequest) -> ApiResponse:
    state = load_state()
    slot = req.slot
    if slot not in state.slots:
        raise HTTPException(status_code=404, detail="Unknown slot")

    s = state.slots[slot]
    upd = _req_dump(req, exclude_unset=True)

    # UI uses 'color' but internal uses 'color_hex'
    if "color" in upd:
        s.color_hex = upd.pop("color")

    upd.pop("slot", None)

    # vendor -> manufacturer
    if "vendor" in upd and upd.get("vendor") is not None:
        upd["manufacturer"] = upd.pop("vendor")

    for k, v in upd.items():
        if v is None:
            continue
        if hasattr(s, k):
            setattr(s, k, v)

    state.slots[slot] = s
    save_state(state)
    return ApiResponse(result=_ui_state_dict(state))


@app.post("/api/ui/slot/reset", response_model=ApiResponse)
def api_ui_slot_reset(req: UiSlotResetRequest) -> ApiResponse:
    state = load_state()
    slot = req.slot
    if slot not in state.slots:
        raise HTTPException(status_code=404, detail="Unknown slot")
    state.slots[slot].remaining_g = float(req.remaining_g)
    save_state(state)
    return ApiResponse(result=_ui_state_dict(state))


@app.post("/api/ui/spool/set_start", response_model=ApiResponse)
def api_ui_spool_set_start(req: UiSpoolSetStartRequest) -> ApiResponse:
    """Roll change: set new spool baseline (local only).

    Historical entries are kept, but hidden by incrementing the slot's spool_epoch.
    The new spool's remaining weight is set as the reference point.
    """
    state = load_state()
    slot = req.slot
    if slot not in state.slots:
        raise HTTPException(status_code=404, detail="Unknown slot")

    start_g = float(req.start_g)
    s = state.slots[slot]
    # New roll => new epoch
    try:
        s.spool_epoch = int(getattr(s, "spool_epoch", 0) or 0) + 1
    except Exception:
        s.spool_epoch = 1

    # Reset accounting for the new epoch
    s.spool_epoch_consumed_g_total = 0.0
    s.spool_ref_remaining_g = start_g
    s.spool_ref_consumed_g = 0.0
    s.spool_ref_set_at = time.time()
    # keep legacy fields for debugging only
    s.spool_start_g = start_g
    s.remaining_g = start_g
    state.slots[slot] = s
    save_state(state)
    return ApiResponse(result=_ui_state_dict(state))


@app.post("/api/ui/spool/set_remaining", response_model=ApiResponse)
def api_ui_spool_set_remaining(req: UiSpoolSetRemainingRequest) -> ApiResponse:
    """Apply measured remaining weight as the new reference (local only).

    Does NOT reset epoch and does not delete history. Remaining is computed as:
      remaining = ref_remaining - (consumed_epoch - ref_consumed)
    """
    state = load_state()
    slot = req.slot
    if slot not in state.slots:
        raise HTTPException(status_code=404, detail="Unknown slot")

    rem_g = float(req.remaining_g)
    s = state.slots[slot]
    consumed_now = _slot_consumed_g_epoch(state, slot)
    s.spool_ref_remaining_g = rem_g
    s.spool_ref_consumed_g = float(round(consumed_now, 4))
    s.spool_ref_set_at = time.time()
    # legacy
    s.remaining_g = rem_g
    state.slots[slot] = s
    save_state(state)
    return ApiResponse(result=_ui_state_dict(state))


@app.post("/api/ui/set_color", response_model=ApiResponse)
def api_ui_set_color(req: UiSetColorRequest) -> ApiResponse:
    state = load_state()
    if req.slot not in state.slots:
        raise HTTPException(status_code=404, detail="Unknown slot")
    state.slots[req.slot].color_hex = req.color
    save_state(state)
    return ApiResponse(result=_ui_state_dict(state))


@app.post("/api/spool/reset", response_model=AppState)
def api_spool_reset(req: SpoolResetRequest):
    state = load_state()
    if req.slot not in state.slots:
        raise HTTPException(status_code=404, detail="Unknown slot")
    state.slots[req.slot].remaining_g = float(req.remaining_g)
    save_state(state)
    return state


@app.post("/api/spool/apply_usage", response_model=AppState)
def api_spool_apply_usage(req: SpoolApplyUsageRequest):
    state = load_state()
    if req.slot not in state.slots:
        raise HTTPException(status_code=404, detail="Unknown slot")

    current = state.slots[req.slot].remaining_g
    if current is None:
        raise HTTPException(status_code=409, detail="remaining_g is not set for this slot")

    new_val = max(0.0, float(current) - float(req.used_g))
    state.slots[req.slot].remaining_g = new_val
    save_state(state)
    return state


@app.post("/api/job/set", response_model=AppState)
def api_job_set(req: JobSetRequest):
    state = load_state()
    state.current_job = req.name
    state.current_job_filament_mm = 0
    state.current_job_filament_g = 0.0
    state.last_accounted_job_mm = 0
    state.last_accounted_slot = state.active_slot
    save_state(state)
    return state


@app.post("/api/ui/job/set", response_model=ApiResponse)
def api_ui_job_set(req: JobSetRequest) -> ApiResponse:
    state = api_job_set(req)
    return ApiResponse(result=_ui_state_dict(state))


@app.post("/api/job/update", response_model=AppState)
def api_job_update(req: JobUpdateRequest):
    state = load_state()
    _apply_job_usage(state, state.current_job or "", int(req.used_mm), slot_override=req.slot)
    save_state(state)
    return state


@app.post("/api/ui/job/update", response_model=ApiResponse)
def api_ui_job_update(req: JobUpdateRequest) -> ApiResponse:
    state = api_job_update(req)
    return ApiResponse(result=_ui_state_dict(state))


@app.post("/api/feed")
def api_feed(req: FeedRequest):
    adapter_feed(req.mm)
    return {"ok": True}


@app.post("/api/ui/feed", response_model=ApiResponse)
def api_ui_feed(req: FeedRequest) -> ApiResponse:
    api_feed(req)
    return ApiResponse(result={"ok": True})


@app.post("/api/retract")
def api_retract(req: RetractRequest):
    adapter_retract(req.mm)
    return {"ok": True}


@app.post("/api/ui/retract", response_model=ApiResponse)
def api_ui_retract(req: RetractRequest) -> ApiResponse:
    api_retract(req)
    return ApiResponse(result={"ok": True})


@app.get("/api/ui/help", response_model=ApiResponse)
def api_ui_help() -> ApiResponse:
    text = (
        "Click a slot to open its local spool editor.\n"
        "Color and material data are read from CFS when available.\n"
        "Feed/retract actions are adapter hooks for future hardware integration.\n"
        "Job usage: when Moonraker is configured in data/config.json, job and filament_used values are imported automatically.\n"
        "Alternatively, you can update usage manually through /api/ui/job/update."
    )
    return ApiResponse(result={"text": text})


# Health
@app.get("/api/health")
def api_health():
    return {"ok": True, "ts": _now()}



def default_state() -> AppState:
    """Safe defaults if state.json is missing/broken.

    Must always include all 4x4 CFS slots so the UI never crashes, even if the
    state file is corrupted.
    """
    slots: Dict[str, SlotState] = {}
    for sid in DEFAULT_SLOTS:
        slots[sid] = SlotState(slot=sid, material="OTHER", color_hex="#00aaff", remaining_g=0.0)

    # Sensible demo defaults for a single CFS box.
    slots["1A"].material = "ABS"
    slots["1A"].color_hex = "#4b0082"  # indigo-ish
    slots["1A"].remaining_g = 1000.0

    return AppState(
        active_slot="1A",
        auto_mode=False,
        updated_at=_now(),
        slots=slots,  # type: ignore[arg-type]
        current_job="",
        current_job_filament_mm=0,
        current_job_filament_g=0.0,
        printer_connected=False,
        printer_last_error="",
        cfs_connected=False,
        cfs_last_update=0.0,
        cfs_active_slot=None,
        cfs_slots={},
        cfs_raw={},
        job_track_spoolman_live_synced_mm={},
        job_track_spoolman_live_last_attempt_mm={},
        job_track_spoolman_live_seq={},
        job_track_spoolman_live_blocked={},
        spoolman_status=_default_spoolman_status(),
        spoolman_sync_records={},
    )
