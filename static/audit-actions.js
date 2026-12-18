/* Shared action messages, also exercised by Node tests. */
(function (root) {
  function correctionMessage(status) {
    if (status === "synced") return "Correction sent. A new inventory observation was recorded.";
    if (status === "not_needed") return "No correction was needed at the latest inventory check.";
    if (status === "sending" || status === "timeout_uncertain") return "The correction outcome is uncertain. Check Spoolman inventory before taking any further action.";
    if (status === "failed" || status === "skipped_invalid_spool" || status === "conflict") return "The correction was not completed. Review the sync event and inventory before trying again.";
    return "The correction did not complete. Review the sync event and inventory.";
  }
  function retryMessage(status) {
    if (status === "synced") return "Sync sent successfully. A new inventory observation was recorded.";
    if (status === "sending" || status === "timeout_uncertain") return "The sync outcome is uncertain. Check Spoolman inventory before taking any further action.";
    if (status === "dry_run") return "No inventory was changed because dry-run is enabled.";
    return "Sync did not complete. Review the sync event and inventory.";
  }
  const actions = { correctionMessage, retryMessage };
  if (typeof module !== "undefined" && module.exports) module.exports = actions;
  else root.AuditActions = actions;
})(typeof window !== "undefined" ? window : globalThis);
