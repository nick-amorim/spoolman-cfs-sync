# spoolman-cfs-sync

Creality CFS-aware filament tracking with direct Spoolman synchronization.

This project is based on
[`jkef80/Filament-Management`](https://github.com/jkef80/Filament-Management).
It keeps the original idea of local CFS slot accounting, then adds a
slot-aware Spoolman reconciliation layer for printers where one print can use
multiple CFS slots.

The main use case is a rooted Creality K-series printer with CFS, Moonraker, and
Spoolman.

## Why This Exists

Moonraker's native Spoolman integration tracks one active spool. That works well
for single-filament prints, but it becomes unreliable for CFS prints because the
CFS can switch slots during the job. If Moonraker only knows the spool selected
at the beginning, all usage can be deducted from the wrong Spoolman spool.

`spoolman-cfs-sync` solves that by:

- tracking print usage per CFS slot
- mapping each CFS slot to a Spoolman spool
- sending Spoolman usage updates per used slot, either after the print or during the print
- skipping slots that are not mapped
- preserving local history and safety records to avoid duplicate deductions

## Current Status

This is a working prototype validated against a rooted Creality K1-SE with CFS.

The implementation is intentionally conservative:

- sync can run post-print or in live chunks
- the app sends filament length only, not calculated weight
- Spoolman remains the source of truth for weight calculations
- timeout-uncertain writes are never retried automatically
- unmapped slots never send anything to Spoolman

## Features

- Moonraker polling for printer, job, virtual SD, and CFS state
- CFS slot display for connected boxes
- active CFS slot display
- local history by slot
- local spool weight reference tracking
- Spoolman URL configuration from the UI
- Spoolman connectivity test
- searchable Spoolman spool picker
- per-slot Spoolman spool mapping
- clear mapping button for empty CFS slots
- post-print or live Spoolman usage sync
- automatic print-level audit history with downloadable JSON reports
- manual retry for safe retryable records
- guarded per-spool correction for confirmed missing audit deductions
- debug mode for dry-run and local test-data cleanup controls
- warning when Moonraker's native Spoolman integration appears to be enabled
- tests for sync safety, parser behavior, and failure handling

## How It Works

During a print, the app reads the executed G-code stream using Moonraker's
`virtual_sdcard.file_position`. It attributes extrusion to the selected tool or
CFS slot. Retraction creates a per-slot debt; subsequent reprime first pays that
debt, while extrusion beyond it counts as filament use. The tracker handles
relative and absolute extrusion, G92 resets, and split lines.

Common Orca/Creality tool mapping:

```text
T0 -> 1A
T1 -> 1B
T2 -> 1C
T3 -> 1D
```

Direct slot-style tool commands such as `T1A` are also supported. An unknown
tool command or an unexplained backwards file position makes the print's
accounting inconclusive and stops automatic deductions; check the recorded
warnings and inventory before recovery. Verify slicer-specific behavior with
captured traces before relying on an unfamiliar format.

G-code reads request at most 1 MiB per range and validate partial responses. If
a server ignores Range, the app reads only a bounded prefix; it refuses a read
that would require more than an 8 MiB prefix. Missing reads are retried without
advancing coverage. After three permanent finalization failures, including HTTP
404 or 416, the app closes an inconclusive audit without a final deduction and
reports the error. Transient failures continue to be retried at the poll interval.

In post-print mode, the app creates one sync record per used CFS slot when the
print finishes. Each record is keyed by the print identity and slot id so the
same slot/job is not sent twice.

In live mode, the app sends usage in chunks while a print is running. The
default chunk threshold is `100 mm` of new filament per mapped slot. When the
print finishes, the app sends only the unsynced remainder for each slot.

For a mapped slot, the app calls Spoolman:

```http
PUT /api/v1/spool/{spool_id}/use
Content-Type: application/json

{
  "use_length": 2345.949
}
```

Only `use_length` is sent. Spoolman calculates weight from its own filament and
spool metadata.

## Safety Model

The sync layer is designed to avoid accidental inventory damage.

Important statuses:

| Status | Meaning |
| --- | --- |
| `pending` | The record awaits delivery. A pending record with an earlier attempt is treated as uncertain after recovery. |
| `sending` | The app durably recorded that a usage request may be in flight. Its outcome is uncertain after a restart. |
| `dry_run` | Usage was recorded locally but not sent to Spoolman. |
| `synced` | Usage was successfully sent to Spoolman. |
| `skipped_unmapped` | The slot had no Spoolman spool mapping. No request was sent. |
| `skipped_invalid_spool` | The mapped Spoolman spool id did not validate. No usage request was sent. |
| `failed` | A clean retryable failure happened before the usage result became uncertain. |
| `timeout_uncertain` | The usage request result is unknown. Spoolman may already have deducted usage. |
| `conflict` | An existing record for the same print/slot has different usage. The app refuses to resend. |

`timeout_uncertain` is intentionally not retryable from the UI. Check Spoolman
inventory manually before deciding what to do.

Run a single app process with one server worker. Delivery and settings locks are
process-local and do not coordinate multiple workers or separate app instances.
Do not run a second sync service against the same state or printer.

## Automatic Print Audits

When a Spoolman URL and at least one slot mapping are configured, the app
automatically opens a print audit. Before the first possible write it freezes
the Spoolman server URL, slot mappings, and sync settings, then snapshots each
distinct mapped spool. This means server or mapping changes made during a print
cannot redirect that print's automatic deductions.

Current safety controls remain authoritative in the safer direction: disabling
sync or enabling dry-run immediately stops real writes for an active print.
Re-enabling sync or disabling dry-run cannot arm a print that began disabled or
in dry-run mode.

After the print completes, is cancelled, or fails, the app runs the normal
final reconciliation first and then captures final inventory. Expected usage is
the per-slot parser result capped by Moonraker's raw
`print_stats.filament_used`. Slots sharing one spool are aggregated. The audit
compares expected usage with the change in Spoolman's `used_length`; weight is
shown only as supporting evidence.

Audit verdicts:

| Verdict | Meaning |
| --- | --- |
| `in_progress` | The print is active and final evidence is not available yet. |
| `verified` | Each spool's observed `used_length` change matches expected capped usage within 1 mm. |
| `needs_attention` | Complete evidence shows a missing or excess deduction. External inventory changes may be involved. |
| `inconclusive` | Snapshots, frozen mappings, or lifecycle evidence are insufficient. |
| `dry_run` | The print was audited while dry-run mode prevented writes. |
| `sync_disabled` | Sync was disabled in the configuration frozen at print start. |
| `no_usage` | No capped filament usage was reported for the print. |

A timeout-uncertain event remains visible as a warning, but the final verdict
can still be `verified` when before/after inventory proves the correct result.
Interrupted prints are preserved as inconclusive instead of being overwritten
when a new job starts.

Audits are stored separately from `data/state.json` in the ignored runtime file
`data/print_audits.json`. The latest 100 completed audits plus any active audit
are retained using atomic writes. Each audit retains the latest state for up to
1,000 sync-record events. If older events are omitted, the audit includes an
`events_dropped` count and a final warning describing the truncation. Verdicts
and inventory evidence are calculated independently of this bounded raw event
timeline. The compact **Print Audits** panel initially
shows recent rows and provides incremental controls for older audits and legacy
records. It opens a detailed spool/evidence/event view and offers a
**Download audit report** action. Exported
JSON contains the frozen evidence, reasoning, warnings, and compact sync events;
configured URLs and raw CFS payloads are excluded.

Completion snapshots remain unchanged. Later checks appear as dated observations;
changes on another spool that cannot be attributed to this print require manual
review. A send left in `sending`, an uncertain response, or an attempted pending
record is never replayed automatically. Check the original spool's inventory
before taking recovery action. A correction settles the covered spool's records;
individual retries are blocked when coverage is uncertain or shared.

The state ledger keeps all unresolved records and durable deduplication keys.
After 500 settled records, older settled details are compacted while their
identity, result, spool, usage, and correction links remain. The key ledger can
still grow over time. Back up both state and audit files together. If either is
unreadable, the app refuses ledger writes; preserve the files and reconcile
inventory and backups before recovery. Never replace a damaged ledger with an
empty one without checking outstanding deliveries.

When a completed audit has complete evidence of a missing deduction, its spool
card can offer **Fix missing ... mm**. The action is manual and per spool: it
first reads `used_length` from the audit's frozen Spoolman server, then sends
only the still-missing length if it exactly matches the amount the user
confirmed. A changed discrepancy requires a new confirmation and makes no
write. Timeout-uncertain or conflict records, missing evidence, disabled sync,
and dry-run all block the action. Excess deductions are never reversed by the
app because their source cannot be proved; correct those manually in Spoolman.

**Sync now** is available only when the server considers the individual record
eligible. An original dry-run print may be converted manually after enabling
real sync, provided its frozen mapping exists and a fresh inventory check still
matches the recorded evidence. A dry-run record from a print that began with
real writes enabled is not eligible for this conversion. Corrections, uncertain
requests, shared balances, or intervening inventory activity can block a retry;
review the spool manually when the app cannot attribute a change.

The **Automatically repair proven post-print shortfalls** setting is opt-in
and off by default. It must be enabled both when a print starts and immediately
before the correction; real sync must remain enabled with dry-run off. After a
completed print, the app attempts at most one automatic correction per spool
only when complete G-code coverage, frozen mappings, matching spool identity,
current inventory, and clean failed final or post-print deductions prove the
exact missing amount. It checks Moonraker's native Spoolman status and skips
when that status is active or cannot be established. It never guesses from an
inventory discrepancy or reverses excess use. Automatic decisions and their
reasons appear in the audit. An uncertain or interrupted attempt requires
manual inventory review and is never automatically replayed.

## Requirements

- Python 3.11 or 3.12
- Moonraker reachable from the machine running this app
- Spoolman reachable from the machine running this app
- Rooted Creality K-series printer with Moonraker access
- CFS installed and visible through Moonraker/Creality objects

Python 3.12 is the recommended local development version for the current pinned
dependencies.

## Quick Start

Clone your fork or this repository:

```powershell
git clone https://github.com/nick-amorim/spoolman-cfs-sync.git
cd spoolman-cfs-sync
```

Create a virtual environment:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
```

Install dependencies:

```powershell
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

Start the app:

```powershell
python -m uvicorn main:app --host 0.0.0.0 --port 8005
```

Open:

```text
http://localhost:8005
```

If running on another machine, replace `localhost` with that machine's IP.

## Linux / Printer-Adjacent Start

Example manual setup on Linux:

```bash
git clone https://github.com/nick-amorim/spoolman-cfs-sync.git
cd spoolman-cfs-sync
python3 -m venv venv
source venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
python -m uvicorn main:app --host 0.0.0.0 --port 8005
```

Manual startup is useful for development or non-Proxmox Linux installs. For an
always-on deployment, prefer the Proxmox LXC helper below.

## Proxmox LXC Deployment

For an always-on install near your printer, use the Proxmox LXC helper script.
Run this from the Proxmox host shell as `root`:

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/nick-amorim/spoolman-cfs-sync/main/scripts/proxmox/install-lxc.sh)
```

The installer suggests the next available CTID and default resources. Accept the
default install or choose advanced mode to change CTID, memory, storage, network,
and related settings.

With initial printer and Spoolman URLs:

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/nick-amorim/spoolman-cfs-sync/main/scripts/proxmox/install-lxc.sh) \
  --moonraker-url http://PRINTER_IP:7125 \
  --spoolman-url http://SPOOLMAN_IP:7912
```

The installer creates a Debian LXC and installs the app as a systemd service.
For normal updates, open the web UI, go to **Settings**, click **Check for
updates**, then click **Install update** when a new version is available. The
app requires a clean `main` checkout, stages and verifies a new Python
environment against the exact fetched commit, then fast-forwards to that commit.
It defers installation and restart while a print or delivery is active. The
service continues to use `.venv/bin/uvicorn`; after an update `.venv` points to
the staged environment under `data/update-envs/`.

The prior environment is retained as `previous-venv` in that staged update
directory. If activation fails, the updater attempts to restore the previous
checkout and environment. If recovery reports that the checkout changed, stop
the service and inspect the checkout and retained environment before making
manual changes. Back up `data/` and review local Git changes before restoring;
do not reset a modified checkout blindly.

The installer also adds update helpers inside the container:

```bash
update
```

`spoolman-cfs-sync-update` is also available as the explicit app-specific
updater. These installer-provided helpers use a separate update path that resets
the configured branch and reinstalls dependencies in place; they do not use the
in-app updater's staging, rollback, or print/delivery deferral checks. If the short `update` command is not available in the container shell,
use the Settings update flow or run `/usr/local/bin/spoolman-cfs-sync-update`.

From the Proxmox host, update an existing container with:

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/nick-amorim/spoolman-cfs-sync/main/scripts/proxmox/install-lxc.sh) --update 120
```

`120` is the CTID of the existing LXC. Replace it with the container ID shown
after install.

See [scripts/proxmox/README.md](scripts/proxmox/README.md) for advanced options,
static IP configuration, service commands, and safety notes.

## First Configuration

The app creates `data/config.json` on first run. You can configure most settings
from the web UI.

Open **Settings** and set:

- Moonraker URL, for example `http://PRINTER_IP:7125`
- Poll interval, usually `5`
- Filament diameter, usually `1.75`
- whether to import CFS material, color, and name into local slots

Then use the **Spoolman Sync** panel:

1. Enter your Spoolman base URL, for example `http://SPOOLMAN_IP:7912`.
2. Click **Test**.
3. Enable sync.
4. For each CFS slot, click **Select Spool**.
5. Pick the matching Spoolman spool from the searchable list.
6. Use **Clear** if the CFS slot becomes empty or should not sync.

The app expects the base Spoolman URL only. It appends `/api/v1` internally.

## Example Config

```json
{
  "moonraker_url": "http://PRINTER_IP:7125",
  "poll_interval_sec": 5.0,
  "filament_diameter_mm": 1.75,
  "cfs_autosync": true,
  "spoolman": {
    "enabled": true,
    "dry_run": false,
    "url": "http://SPOOLMAN_IP:7912",
    "sync_mode": "live",
    "live_min_delta_mm": 100.0,
    "timeout_sec": 5.0,
    "slot_mappings": {
      "1A": 16,
      "1B": 7,
      "1C": 1,
      "1D": 10,
      "2A": null,
      "2B": null,
      "2C": null,
      "2D": null
    }
  }
}
```

Do not commit `data/config.json`. It is intentionally ignored by Git.

## UI Guide

### Slots and active print

The Slots view shows four physical bays per box. Select a bay to compare its mapped Spoolman spool with the printer's reported material and color, change or remove its mapping, configure printer metadata, or open its local weight reference. Missing data, empty slots, and confirmed differences are labeled separately. The active print panel appears while a print is tracked and identifies an unknown active slot explicitly. A paused auto-refresh indicator stays visible in the header until resumed. Usage is based on parsed executed G-code.

### History By Slot

The Prints view shows recent local usage entries per slot, print audits, and Moonraker history. Local history is separate from Spoolman inventory. If dashboard state is unavailable, Prints and independently loaded audits remain accessible; any previously loaded slot and Moonraker history is marked as stale.

### Local Spool Weight

Select a slot and choose **Local weight** to open the local spool editor:

- **Current weight (g)** updates the local remaining-weight reference.
- **New spool (g)** starts a new local spool epoch for that slot.

This is local display/accounting only. Spoolman inventory is changed only by the
sync operations represented in Print Audits and their underlying safety records.

### Spoolman Sync and Print Audits

Controls Spoolman integration:

- Spoolman URL
- enable sync
- sync mode: Post-print or Live
- live sync threshold in millimeters
- connection test
- slot-to-spool mappings
- compact print-level audit rows with expected and observed usage
- detailed before/after spool evidence, warnings, and raw sync-event timeline
- report download, safe retry controls for eligible non-live records, and a
  guarded per-spool **Fix missing** control for proven under-deductions

Mapped rows display spool color, id, name, material, and remaining weight when
Spoolman details are available. Records created before Print Audits remain
visible as legacy records without an invented verdict. Live sync records are
informational and are not manually retryable; later live chunks or the final
record handle reconciliation. Audit-correction records are also never retried
through **Sync now**: each correction must begin with a fresh inventory check.

### Debug Mode

Open **Settings** and enable **Debug mode** to reveal:

- Dry-run toggle
- Clear data button, which clears local history, sync records, and audit history

Normal use should keep debug mode off.

## Native Moonraker Spoolman Warning

If Moonraker's native Spoolman integration has an active spool selected at the
same time as this app, filament can be deducted twice:

1. Moonraker deducts from its single active spool.
2. `spoolman-cfs-sync` deducts from each mapped CFS slot.

The app shows a warning only when Moonraker reports an active native Spoolman
spool. If the component is installed but no spool is selected in Moonraker, no
warning is shown.

## Testing

Install dev dependencies:

```powershell
python -m pip install -r requirements-dev.txt
```

Run tests:

```powershell
python -m pytest tests
node tests/test_audit_actions.js
node --check static/app.js
```

The tests use temporary app data and reject unmocked network requests.

Run Python compile checks:

```powershell
python -m py_compile main.py models\schemas.py audit_policy.py gcode_utils.py
```

GitHub Actions also runs the test suite on pull requests and pushes.

## Development Workflow

Recommended flow:

```powershell
git switch -c feature/my-change origin/main
# make changes
python -m pytest tests
git add .
git commit -m "Describe the change"
git push -u origin feature/my-change
```

Open a pull request into your fork's `main`. The repository is configured for:

- squash merge only
- protected `main`
- required `pytest` check
- force-push and deletion protection on `main`

## Important Files

| Path | Purpose |
| --- | --- |
| `main.py` | FastAPI app, Moonraker polling, CFS tracking, Spoolman sync logic. |
| `models/schemas.py` | Pydantic request/state models. |
| `audit_policy.py` | Pure audit-verdict and retry-eligibility decisions. |
| `gcode_utils.py` | G-code command and range-validation helpers. |
| `static/index.html` | Main UI shell. |
| `static/app.js` | Browser UI behavior. |
| `static/audit-actions.js` | Audit action outcome messages. |
| `static/style.css` | UI styling. |
| `scripts/proxmox/` | Proxmox LXC installer and update helper scripts. |
| `data/config.json` | Local runtime config, ignored by Git. |
| `data/state.json` | Local runtime state, ignored by Git. |
| `data/print_audits.json` | Atomic print-audit history, ignored by Git. |
| `tests/test_spoolman_sync.py` | Regression tests for sync and parser behavior. |
| `tests/test_print_audits.py` | Regression tests for audit lifecycle, verdicts, retention, and export. |
| `tests/test_review_regressions.py` | Delivery, recovery, and audit-integrity regression tests. |
| `tests/test_gcode_boundaries.py` | Range, parser, and worker-drain tests. |
| `tests/test_update_retention.py` | Update recovery and ledger-compaction tests. |
| `tests/test_auto_fix.py` | Opt-in automatic correction and safety-gate tests. |
| `tests/test_audit_actions.js` | Browser action and message tests run with Node. |
| `tests/conftest.py` | Temporary app data and unexpected-network isolation. |
| `.github/workflows/tests.yml` | CI workflow. |

## Current Limitations

- No automatic spool creation in Spoolman.
- No automatic spool matching by color/material/name.
- Live sync is chunked by filament length threshold, not every extrusion move.
- No automatic compensation for Moonraker native Spoolman deductions.

## Credits

Based on
[`jkef80/Filament-Management`](https://github.com/jkef80/Filament-Management).

Spoolman:

- https://github.com/Donkie/Spoolman
- https://donkie.github.io/Spoolman/

### CFS material configuration

The selected slot's **Preview printer change** action reads the printer material library and previews changes to its material and color. Enable **Allow CFS material changes** in Settings to permit applying a preview; it is off by default and independent of Spoolman synchronization. Applying changes only printer slot metadata, not Spoolman inventory, feeder motion, or temperatures. The printer must report idle, the feeder must be stationary, and the connected slot must contain an editable non-RFID spool. The app checks the mapping, spool, profile, and printer state again before sending one command, then checks a fresh printer readback. If confirmation is uncertain, check the printer before trying again. Recent changes and errors appear in the slot editor.

**Save profile for filament** stores the selected preference only. **Preview** checks and displays the proposed printer change; **Apply to printer** sends it after review. A profile can be saved per Spoolman filament. The picker offers an opt-in to apply that saved profile when mapping a different spool; this is off by default and still requires the printer-write setting and all safety checks. Mapping continues independently when the printer is unavailable. The feature uses the Creality LAN WebSocket on port 9999 of the configured Moonraker host and requires a single RGB spool color and a matching material type. Printer firmware and network configurations vary; the protocol is based on [Creality LAN protocol documentation](https://github.com/heydemoura/creality-orca-integration/blob/main/docs/protocol.md).
