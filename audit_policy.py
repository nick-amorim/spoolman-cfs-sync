"""Pure decisions for audit verdicts and user-requested retries."""


def verdict(*, result, missing, discrepancies, total, enabled=True, dry_run=False, original_inconclusive=False):
    if original_inconclusive or str(result or "unknown").lower() in ("interrupted", "standby", "unknown"):
        return "inconclusive", "The print lifecycle or original evidence is insufficient to prove the deduction."
    if missing:
        return "inconclusive", "The available mappings or inventory evidence are insufficient to prove the deduction."
    if discrepancies:
        return "needs_attention", "Inventory evidence shows a missing or excess deduction; external changes may contribute."
    if total <= 0:
        return "no_usage", "No capped filament usage was recorded."
    if not enabled:
        return "sync_disabled", "Spoolman writes were disabled at print start."
    if dry_run:
        return "dry_run", "The print was audited in dry-run mode; no deduction was requested."
    return "verified", "Comparable inventory evidence matches the expected usage within tolerance."


def retry_eligibility(record, audit, related, current_cfg):
    def blocked(reason):
        return {"can_retry": False, "reason": reason}
    status = str(record.get("status") or "")
    if record.get("settled_by"):
        return blocked("This record was settled by a correction.")
    if record.get("sync_phase") == "live":
        return blocked("Live sync records cannot be retried individually.")
    if record.get("sync_phase") == "audit_fix":
        return blocked("Audit corrections require a fresh inventory check and cannot be retried individually.")
    if status in ("sending", "timeout_uncertain", "conflict") or (status == "pending" and int(record.get("attempts") or 0) > 0):
        return blocked("Uncertain delivery records are not automatically retryable; check inventory before taking action.")
    if status not in ("failed", "pending", "skipped_invalid_spool", "skipped_unmapped", "dry_run"):
        return blocked("This record cannot be retried.")
    if not current_cfg.get("enabled") or current_cfg.get("dry_run", True):
        return blocked("Enable real Spoolman sync and turn off dry-run before retrying.")
    if record.get("audit_id") and not isinstance(audit, dict):
        return blocked("The original audit is unavailable.")
    if isinstance(audit, dict):
        frozen = audit.get("config") or {}
        if audit.get("status") != "completed":
            return blocked("The print audit has not completed.")
        if not frozen.get("url"):
            return blocked("The original Spoolman server is unavailable.")
        slot = str(record.get("slot") or "").upper()
        mapped = (frozen.get("slot_mappings") or {}).get(slot)
        if not mapped:
            return blocked("The original print had no mapping for this slot; review allocation manually.")
        if record.get("spool_id") and record.get("spool_id") != mapped:
            return blocked("The saved spool differs from the original mapping.")
        if status == "dry_run" and not frozen.get("dry_run", True):
            return blocked("A dry-run record from a real print needs manual reconciliation.")
        for prior in related:
            phase = prior.get("sync_phase") or prior.get("phase")
            state = prior.get("status")
            if phase == "audit_fix" and (state in ("synced", "sending", "timeout_uncertain", "conflict") or (state == "pending" and int(prior.get("attempts") or 0) > 0)):
                return blocked("A correction already covered or may have covered this spool.")
            if state in ("sending", "timeout_uncertain", "conflict") or (state == "pending" and int(prior.get("attempts") or 0) > 0):
                return blocked("A related delivery may have changed this spool; check inventory.")
            if status == "dry_run" and phase == "live" and state == "synced":
                return blocked("This spool already received a live deduction; reconcile it manually.")
        if audit.get("verdict") == "verified" and status != "dry_run":
            return blocked("The audit is already settled.")
        if any(str(mapped) in (o.get("unattributed_spools") or []) for o in audit.get("reconciliation_observations", []) if isinstance(o, dict)):
            return blocked("Unattributed inventory activity requires review.")
        outstanding = [r for r in related if (r.get("sync_phase") or r.get("phase")) != "audit_fix" and r.get("status") in ("failed", "pending", "skipped_invalid_spool", "dry_run") and not r.get("settled_by")]
        if len(outstanding) > 1:
            return blocked("Multiple records share this spool; reconcile their combined balance.")
    return {"can_retry": True, "reason": "A fresh inventory check is required before sending."}
