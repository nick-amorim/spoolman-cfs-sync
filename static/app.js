/* spoolman-cfs-sync — UI behavior (redesigned shell, same backend API)
 *
 * All fetch endpoints, payload shapes and state fields are unchanged.
 * Endpoints used:
 *   GET  /api/ui/state
 *   GET  /api/ui/audits
 *   GET  /api/ui/audits/{audit_id}
 *   GET  /api/ui/spoolman/spools
 *   POST /api/ui/spool/set_start            { slot, start_g }
 *   POST /api/ui/spool/set_remaining        { slot, remaining_g }
 *   POST /api/ui/spoolman/mapping           { slot, spool_id|null }
 *   POST /api/ui/spoolman/config            { url, enabled, dry_run, sync_mode, live_min_delta_mm }
 *   POST /api/ui/spoolman/test              {}
 *   POST /api/ui/spoolman/retry             { record_key }
 *   POST /api/ui/printer/config             { moonraker_url, poll_interval_sec, filament_diameter_mm, cfs_autosync }
 *   POST /api/ui/accounting/clear           {}
 */

"use strict";

const $ = (id) => document.getElementById(id);
const DEBUG_MODE_KEY = "spoolmanCfsSyncDebugMode";

let latestState = null;
let latestAuditPayload = { audits: [], legacy_records: [] };
let spoolmanSpools = [];
let spoolmanSpoolsLoadingPromise = null;
let spoolmanSpoolsLoadedAt = 0;

let spoolmanPickerSlot = null;
let spoolmanPickerFilter = "";
let spoolmanPickerOpen = false;

let spoolModalOpen = false;
let spoolSlotId = null;
let spoolPrevPaused = null;

let settingsModalOpen = false;

/* ---------- helpers ---------- */

function isDebugMode() {
  try { return localStorage.getItem(DEBUG_MODE_KEY) === "1"; }
  catch { return false; }
}
function setDebugMode(enabled) {
  try { localStorage.setItem(DEBUG_MODE_KEY, enabled ? "1" : "0"); }
  catch { /* ignore */ }
}

function fmtTs(ts) {
  if (!ts) return "—";
  try { return new Date(Number(ts) * 1000).toLocaleString(); }
  catch { return "—"; }
}
function fmtAgo(value) {
  if (!value) return "—";
  const d = typeof value === "number" ? new Date(value * 1000) : new Date(value);
  const t = d.getTime();
  if (!Number.isFinite(t)) return "—";
  const sec = Math.max(0, Math.floor((Date.now() - t) / 1000));
  if (sec < 60) return "just now";
  const min = Math.floor(sec / 60);
  if (min < 60) return `${min}m ago`;
  const hrs = Math.floor(min / 60);
  if (hrs < 48) return `${hrs}h ago`;
  return `${Math.floor(hrs / 24)}d ago`;
}
function fmtMm(mm) {
  const m = Number(mm || 0) / 1000.0;
  return (m >= 10 ? m.toFixed(1) : m.toFixed(2)) + " m";
}
function fmtG(g) {
  if (g == null) return "0 g";
  const gg = Number(g);
  if (!Number.isFinite(gg)) return "0 g";
  if (gg >= 100) return gg.toFixed(0) + " g";
  if (gg >= 10) return gg.toFixed(1) + " g";
  return gg.toFixed(2) + " g";
}
function normalizeColor(value, fallback = "#3f3f46") {
  let c = String(value || "").trim();
  if (!c) return fallback;
  if (!c.startsWith("#")) c = "#" + c;
  return /^#[0-9a-fA-F]{6}$/.test(c) ? c.toUpperCase() : fallback;
}
function el(tag, opts = {}, children = []) {
  const node = document.createElement(tag);
  if (opts.class) node.className = opts.class;
  if (opts.text != null) node.textContent = opts.text;
  if (opts.html != null) node.innerHTML = opts.html;
  if (opts.title) node.title = opts.title;
  if (opts.attrs) for (const k in opts.attrs) node.setAttribute(k, opts.attrs[k]);
  if (opts.style) Object.assign(node.style, opts.style);
  if (opts.on) for (const k in opts.on) node.addEventListener(k, opts.on[k]);
  for (const c of [].concat(children)) {
    if (c == null || c === false) continue;
    node.appendChild(typeof c === "string" ? document.createTextNode(c) : c);
  }
  return node;
}

async function postJson(url, payload) {
  const r = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload || {}),
  });
  if (!r.ok) throw new Error(await responseError(r));
  return r.json();
}
async function getJson(url) {
  const r = await fetch(url, { cache: "no-store" });
  if (!r.ok) throw new Error(await responseError(r));
  return r.json();
}

async function responseError(response) {
  const raw = await response.text().catch(() => "");
  try {
    const parsed = JSON.parse(raw);
    if (typeof parsed?.detail === "string" && parsed.detail) return parsed.detail;
  } catch (_) {
    // Keep a non-JSON response as the fallback message below.
  }
  return raw || `HTTP ${response.status}`;
}

/* ---------- slot / spool helpers ---------- */

function buildSlotIds(connectedBoxes) {
  const ids = [];
  for (const b of connectedBoxes || []) for (const l of ["A","B","C","D"]) ids.push(`${b}${l}`);
  return ids;
}
function connectedBoxesFor(slots) {
  const boxesInfo = (slots && slots._boxes) ? slots._boxes : {};
  const boxes = [];
  for (const n of ["1","2","3","4"]) if (boxesInfo[n] && boxesInfo[n].connected === true) boxes.push(n);
  if (!boxes.length) boxes.push("1");
  return boxes;
}
function slotMeta(state, slots, sid) {
  const remote = (slots && slots[sid]) ? slots[sid] : {};
  const local  = (state.slots && state.slots[sid]) ? state.slots[sid] : {};
  return {
    present: remote.present ?? local.present ?? true,
    material: String((remote.material ?? local.material) || "").toUpperCase(),
    color: normalizeColor(remote.color ?? remote.color_hex ?? local.color ?? local.color_hex, "#3f3f46"),
    name: String((remote.name ?? local.name) || ""),
    vendor: String((remote.vendor ?? local.manufacturer) || ""),
    remaining_g: local.remaining_g ?? null,
    spool_remaining_g: local.spool_remaining_g ?? null,
    spool_used_g: local.spool_used_g ?? null,
    spool_consumed_g: local.spool_consumed_g ?? null,
    spool_epoch: local.spool_epoch ?? 0,
  };
}

function spoolColor(spool, fallback = "#6b7280") {
  const fil = spool && typeof spool.filament === "object" ? spool.filament : {};
  return normalizeColor(spool?.color_hex ?? spool?.color ?? fil.color_hex ?? fil.color, fallback);
}
function spoolVendor(spool) {
  const fil = spool && typeof spool.filament === "object" ? spool.filament : {};
  const vendor = fil.vendor;
  if (typeof vendor === "string") return vendor;
  if (vendor && typeof vendor === "object") return vendor.name || vendor.title || "";
  return spool?.vendor || "";
}
function spoolFilamentName(spool) {
  const fil = spool && typeof spool.filament === "object" ? spool.filament : {};
  return spool?.filament_name || spool?.name || fil.name || fil.label || "Filament";
}
function spoolMaterial(spool) {
  const fil = spool && typeof spool.filament === "object" ? spool.filament : {};
  return String(spool?.material || fil.material || "—").toUpperCase();
}
function spoolDisplayName(spool) {
  if (!spool) return "No spool selected";
  return [spoolVendor(spool), spoolFilamentName(spool)].filter(Boolean).join(" ") || `Spool #${spool.id}`;
}
function spoolWeightText(spool) {
  if (!spool) return "—";
  const remaining = spool.remaining_weight ?? spool.remaining_weight_g ?? spool.weight_remaining;
  const initial   = spool.initial_weight   ?? spool.initial_weight_g   ?? spool.weight;
  const left = remaining != null ? fmtG(remaining) : "—";
  return initial != null ? `${left} / ${fmtG(initial)}` : left;
}
function spoolRemainingWeight(spool) {
  if (!spool) return null;
  const value = spool.remaining_weight ?? spool.remaining_weight_g ?? spool.weight_remaining;
  const numeric = Number(value);
  return Number.isFinite(numeric) ? numeric : null;
}
function findSpool(id) {
  const sid = Number(id || 0);
  if (!sid) return null;
  return spoolmanSpools.find((s) => Number(s.id) === sid) || null;
}

async function loadSpoolmanSpools(force = false) {
  if (spoolmanSpoolsLoadingPromise) return spoolmanSpoolsLoadingPromise;
  if (spoolmanSpools.length && !force) return spoolmanSpools;
  const status = $("spoolmanPickerStatus");
  if (status) status.textContent = "Loading spools…";
  spoolmanSpoolsLoadingPromise = (async () => {
    const j = await getJson("/api/ui/spoolman/spools");
    const result = j.result || j;
    spoolmanSpools = Array.isArray(result.spools) ? result.spools : [];
    spoolmanSpoolsLoadedAt = Date.now();
    if (status) status.textContent = `${spoolmanSpools.length} spool${spoolmanSpools.length === 1 ? "" : "s"} available`;
    return spoolmanSpools;
  })();
  try { return await spoolmanSpoolsLoadingPromise; }
  finally { spoolmanSpoolsLoadingPromise = null; }
}
function ensureSpoolmanSpoolsLoadedForPanel(cfg) {
  if (!cfg || !cfg.url) return;
  const mappings = cfg.slot_mappings || {};
  const hasMappedSlot = Object.values(mappings).some((v) => Number(v || 0) > 0);
  if (!hasMappedSlot) return;
  const freshEnough = spoolmanSpools.length && (Date.now() - spoolmanSpoolsLoadedAt) < 60000;
  if (freshEnough || spoolmanSpoolsLoadingPromise) return;
  loadSpoolmanSpools(true)
    .then(() => { if (latestState) render(latestState); })
    .catch(() => { /* ignore */ });
}

/* ---------- connection strip ---------- */

function printerErrorLabel(err) {
  const s = String(err || "").trim().toLowerCase();
  if (!s) return "";
  if (s.includes("timed out") || s.includes("timeout")) return "timed out";
  if (s.includes("connection refused")) return "refused";
  if (s.includes("no route to host") || s.includes("network is unreachable")) return "unreachable";
  if (s.includes("name or service not known") || s.includes("getaddrinfo")) return "host not found";
  return "error";
}
function setCStat(id, state, value) {
  const node = $(id);
  if (!node) return;
  node.dataset.state = state;
  const v = node.querySelector(".cvalue");
  if (v) v.textContent = value;
}

/* ---------- CFS slot rendering ---------- */

function cfsLabel(meta) {
  if (meta.present === false) return "Empty slot";
  return meta.name || meta.material || "Unnamed filament";
}
function cfsSubText(meta) {
  const bits = ["CFS"];
  if (meta.present === false) {
    bits.push("Empty");
  } else {
    if (meta.material && meta.material !== "—") bits.push(meta.material);
    if (meta.vendor) bits.push(meta.vendor);
    if (meta.color) bits.push(meta.color);
  }
  return bits.join(" · ");
}

function buildSlotCard(state, slots, sid) {
  const cfg = state.spoolman_config || {};
  const mappings = cfg.slot_mappings || {};
  const mapped = mappings[sid];
  const spool = findSpool(mapped);
  const meta = slotMeta(state, slots, sid);
  const swatch = el("div", { class: "slot-swatch" + (!spool ? " absent" : "") });
  if (spool) swatch.style.background = spoolColor(spool);

  const main = el("div", { class: "slot-main" });
  const idRow = el("div", { class: "slot-id-row" }, [
    el("span", { class: "slot-id", text: sid }),
    el("span", { class: mapped ? "chip chip-ok" : "chip chip-muted", text: mapped ? "mapped" : "unmapped" }),
  ]);
  const actualCfs = state.cfs_connected === true ? state.cfs_slots?.[sid] : null;
  if (spool && actualCfs?.present === true && normalizeColor(actualCfs.color, "") && spoolColor(spool, "") && actualCfs.material && spoolMaterial(spool) !== "—") {
    const same = normalizeColor(actualCfs.color, "") === spoolColor(spool, "") && String(actualCfs.material).toUpperCase() === spoolMaterial(spool);
    idRow.appendChild(el("span", { class: same ? "chip chip-ok" : "chip chip-muted", text: same ? "CFS matches" : "CFS differs" }));
  }
  main.appendChild(idRow);

  if (spool) {
    main.appendChild(el("div", { class: "slot-name", text: spoolDisplayName(spool) }));
  } else if (mapped) {
    main.appendChild(el("div", { class: "slot-name", text: "Loading Spoolman spool" }));
  } else {
    main.appendChild(el("div", { class: "slot-name", text: "No Spoolman spool" }));
  }

  const subBits = ["Spoolman"];
  if (spool) {
    const mat = spoolMaterial(spool);
    const color = spoolColor(spool);
    if (mat && mat !== "—") subBits.push(mat);
    if (color) subBits.push(color);
  }
  main.appendChild(el("div", { class: "slot-sub", text: subBits.join(" · ") }));

  const mapping = el("div", { class: "slot-mapping" });
  if (mapped) {
    mapping.appendChild(el("span", { class: "spool-tag", text: `#${mapped}` }));
    const cfsSwatchClass = "spool-mini-swatch" + (meta.present === false ? " absent" : "");
    const cfsSwatch = el("span", { class: cfsSwatchClass });
    if (meta.present !== false && meta.color) cfsSwatch.style.background = meta.color;
    mapping.appendChild(cfsSwatch);
    if (meta.present === false) {
      mapping.appendChild(el("span", { class: "slot-mapping-text", text: "CFS empty slot" }));
    } else {
      mapping.appendChild(el("span", { class: "slot-mapping-text", text: cfsSubText(meta) }));
    }
  } else {
    mapping.appendChild(el("span", { class: "spool-unmapped", text: "No spool mapped" }));
  }
  main.appendChild(mapping);

  const spoolmanRem = spoolRemainingWeight(spool);
  const remBox = el("div", { class: "slot-remaining" });
  if (spool) {
    remBox.appendChild(el("div", { class: "slot-remaining-value", text: spoolWeightText(spool) }));
    remBox.appendChild(el("div", { class: "slot-remaining-source", text: "Spoolman" }));
    remBox.title = "Spoolman remaining / initial weight";
    const r = Number(spoolmanRem);
    if (Number.isFinite(r)) {
      if (r <= 50) remBox.classList.add("crit");
      else if (r <= 150) remBox.classList.add("low");
    }
  } else {
    remBox.textContent = "Not mapped";
    remBox.style.color = "var(--text-mute)";
  }

  const actions = el("div", { class: "slot-actions" });
  const mapBtn = el("button", {
    class: "btn btn-secondary btn-mini",
    attrs: { type: "button" },
    text: mapped ? "Change spool" : "Map spool",
    on: { click: (ev) => { ev.stopPropagation(); openSpoolmanPicker(sid); } },
  });
  actions.appendChild(mapBtn);
  if (mapped) {
    const clearBtn = el("button", {
      class: "btn btn-danger btn-mini",
      attrs: { type: "button" },
      text: "Unmap",
      on: { click: async (ev) => {
        ev.stopPropagation();
        await postJson("/api/ui/spoolman/mapping", { slot: sid, spool_id: null });
        await tick();
      } },
    });
    actions.appendChild(clearBtn);
    actions.appendChild(el("button", { class: "btn btn-secondary btn-mini", text: "Configure CFS", attrs: { type: "button" }, on: { click: (ev) => { ev.stopPropagation(); openCfsMaterial(sid, Number(mapped)); } } }));
  }
  const bookBtn = el("button", {
    class: "btn btn-ghost btn-mini",
    attrs: { type: "button" },
    text: "Weight",
    title: "Set local weight reference (does not affect Spoolman or printer)",
    on: { click: (ev) => { ev.stopPropagation(); openSpoolModal(sid, meta); } },
  });
  actions.appendChild(bookBtn);

  const card = el("div", { class: "slot-card" }, [swatch, main, remBox, actions]);
  card.dataset.slot = sid;
  return card;
}

let cfsEditorGeneration = 0;
/* Printer metadata is applied only after a fresh, single-use preview. */
async function openCfsMaterial(slot, spoolId) {
  const modal = $("cfsMaterialModal"), profile = $("cfsMaterialProfile");
  const status = $("cfsMaterialStatus"), preview = $("cfsMaterialPreview"), apply = $("cfsMaterialApply");
  const save = $("cfsMaterialSaveProfile"), previewButton = $("cfsMaterialPreviewButton");
  let token = null, revision = 0, busy = true, ready = false, expiryTimer = null, deadline = 0;
  const generation = ++cfsEditorGeneration;
  const active = () => generation === cfsEditorGeneration && !modal.hidden;
  const updateControls = () => {
    const unavailable = busy || !ready || !profile.value;
    save.disabled = unavailable; previewButton.disabled = unavailable;
    profile.disabled = busy || !ready;
    apply.disabled = busy || !token;
  };
  const clearPreview = () => {
    if (expiryTimer !== null) clearTimeout(expiryTimer);
    expiryTimer = null; token = null; deadline = 0; apply.hidden = true; preview.textContent = "";
    updateControls();
  };
  save.onclick = null; previewButton.onclick = null; apply.onclick = null;
  $("cfsMaterialHistory").textContent = "";
  modal.hidden = false; profile.innerHTML = "";
  $("cfsMaterialTitle").textContent = `Configure CFS ${slot}`;
  $("cfsMaterialSub").textContent = `Mapped spool #${spoolId}`;
  status.textContent = "Loading spool and printer material library…";
  clearPreview(); updateControls();
  const close = () => { clearPreview(); modal.hidden = true; cfsEditorGeneration++; };
  $("cfsMaterialClose").onclick = close; $("cfsMaterialBackdrop").onclick = close;
  profile.onchange = () => { revision++; clearPreview(); status.textContent = "Profile changed; preview before applying."; };
  try {
    // The dashboard can open before its background spool request completes.
    const [, response] = await Promise.all([
      loadSpoolmanSpools(), getJson(`/api/ui/cfs-materials/${encodeURIComponent(slot)}`),
    ]);
    if (!active()) return;
    if (!findSpool(spoolId)) await loadSpoolmanSpools(true);
    if (!active()) return;
    const spool = findSpool(spoolId), filamentId = spool?.filament?.id;
    if (!spool || !filamentId) throw new Error("Mapped spool or filament is unavailable. Close and try again.");
    const data = response.result;
    if (!active()) return;
    const matching = data.profiles.filter(p => p.type.toUpperCase() === spoolMaterial(spool));
    for (const p of matching) profile.appendChild(el("option", { text: `${p.vendor} · ${p.name} (${p.type})`, attrs: { value: p.rfid } }));
    let saved = null;
    try { saved = (await getJson(`/api/ui/cfs-materials/preference/${encodeURIComponent(filamentId)}`)).result.profile_id; } catch (_) { /* Optional preference. */ }
    if (!active()) return;
    const generic = matching.filter(p => p.vendor.toLowerCase() === "generic" && p.name.toLowerCase() === `generic ${p.type.toLowerCase()}`);
    profile.value = matching.some(p => p.rfid === saved) ? saved : (generic.length === 1 ? generic[0].rfid : "");
    if (!profile.value && matching.length) profile.selectedIndex = -1;
    ready = matching.length > 0;
    status.textContent = data.reason || (!matching.length ? "No compatible printer profile found." : !latestState?.printer_config?.cfs_material_writes ? "Enable CFS material changes in Settings before applying." : "Choose a printer profile and preview the change.");
    $("cfsMaterialHistory").textContent = (data.history || []).filter(x => x.slot === slot).slice(-3).reverse().map(x => `${fmtTs(x.at)} · ${x.status}: ${x.message || ""}`).join(" | ");
    save.onclick = async () => {
      if (!active() || busy || !profile.value) return;
      const selectedProfile = profile.value;
      busy = true; updateControls(); status.textContent = "Saving profile preference…";
      try {
        await postJson("/api/ui/cfs-materials/preference", { slot, spool_id: spoolId, filament_id: filamentId, profile_id: selectedProfile });
        if (active()) status.textContent = "Profile preference saved. No printer change was made.";
      } catch (err) { if (active()) status.textContent = `Could not save profile: ${err.message}`; }
      finally { if (active()) { busy = false; updateControls(); } }
    };
    previewButton.onclick = async () => {
      if (!active() || busy || !profile.value) return;
      clearPreview(); busy = true; updateControls(); status.textContent = "Checking printer and spool…";
      const currentRevision = ++revision, started = Date.now();
      try {
        const result = (await postJson("/api/ui/cfs-materials/preview", { slot, spool_id: spoolId, profile_id: profile.value })).result;
        if (!active() || revision !== currentRevision) return;
        deadline = started + 60000;
        if (!result.matches && (typeof result.token !== "string" || !result.token || Date.now() >= deadline)) {
          clearPreview(); status.textContent = "Preview expired or unavailable. Preview again."; return;
        }
        preview.textContent = "";
        for (const [label, value] of [["Current", result.current], ["New", result.desired]]) {
          const color = value.color?.replace(/^#0([0-9a-f]{6})$/i, "#$1") || "";
          const swatch = el("span", { class: "spool-mini-swatch", style: { background: normalizeColor(color, "transparent") } });
          preview.appendChild(el("div", { class: "cfs-preview-row" }, [el("strong", { text: label }), swatch,
            el("span", { text: `${value.vendor || "—"} · ${value.name || "—"} · ${value.type || "—"} · ${color || "—"} · ${value.minTemp}–${value.maxTemp} °C · PA ${value.pressure}` })]));
        }
        status.textContent = result.matches ? "Already matches; no printer change needed." : "Review the change before applying.";
        if (!result.matches) {
          token = result.token; apply.hidden = false;
          expiryTimer = setTimeout(() => { if (active() && revision === currentRevision) { clearPreview(); status.textContent = "Preview expired. Preview again."; } }, Math.max(0, deadline - Date.now()));
        }
      } catch (err) { if (active() && revision === currentRevision) { clearPreview(); status.textContent = `Could not preview: ${err.message}`; } }
      finally { if (active()) { busy = false; updateControls(); } }
    };
    apply.onclick = async () => {
      if (!active() || busy || !token) return;
      if (Date.now() >= deadline) { clearPreview(); status.textContent = "Preview expired. Preview again."; return; }
      const selected = token; clearPreview(); busy = true; updateControls(); status.textContent = "Applying and checking readback…";
      try { const result = (await postJson("/api/ui/cfs-materials/apply", { token: selected })).result; if (active()) status.textContent = result.message; }
      catch (err) { if (active()) status.textContent = `Could not confirm printer change: ${err.message}`; }
      finally { if (active()) { busy = false; updateControls(); } }
    };
  } catch (err) { if (active()) status.textContent = `Could not load editor: ${err.message}`; }
  finally { if (active()) { busy = false; updateControls(); } }
}

/* ---------- modals: spool bookkeeping ---------- */

function openSpoolModal(slotId, meta) {
  const modal = $("spoolModal");
  if (!modal) return;
  spoolModalOpen = true;
  spoolSlotId = slotId;
  if (spoolPrevPaused === null) spoolPrevPaused = refreshPaused;
  refreshPaused = true;
  applyRefreshTimer();

  $("spoolTitle").textContent = `Box ${slotId[0]} · Slot ${slotId[1]}`;
  $("spoolSub").textContent = [meta.name, meta.material, meta.color].filter(Boolean).join(" · ") || "—";

  const rem = meta.spool_remaining_g != null ? meta.spool_remaining_g : meta.remaining_g;
  $("spoolStart").value = "";
  $("spoolRemain").value = rem != null ? String(Math.round(Number(rem))) : "";

  const stats = $("spoolStats");
  if (stats) {
    const used = meta.spool_used_g;
    const total = meta.spool_consumed_g;
    if (rem != null && used != null) stats.textContent = `Remaining ${fmtG(rem)} · Used since last apply ${fmtG(used)} · Current spool total ${fmtG(total || 0)}`;
    else if (rem != null) stats.textContent = `Current remaining ${fmtG(rem)}`;
    else stats.textContent = "No local weight reference set for this slot.";
  }
  modal.hidden = false;
}
function closeSpoolModal() {
  const modal = $("spoolModal");
  if (modal) modal.hidden = true;
  spoolModalOpen = false;
  spoolSlotId = null;
  if (spoolPrevPaused !== null) {
    refreshPaused = spoolPrevPaused;
    spoolPrevPaused = null;
    applyRefreshTimer();
  }
}

/* ---------- modals: spoolman picker ---------- */

async function openSpoolmanPicker(slotId) {
  spoolmanPickerSlot = slotId;
  spoolmanPickerOpen = true;
  const modal = $("spoolmanPickerModal");
  $("cfsConfigureAfterMapping").checked = false;
  $("cfsAutoApplyMapping").checked = localStorage.getItem("cfsAutoApplyMapping") === "1";
  $("cfsAutoApplyMapping").onchange = (e) => localStorage.setItem("cfsAutoApplyMapping", e.target.checked ? "1" : "0");
  $("spoolmanPickerTitle").textContent = "Select Spoolman spool";
  $("spoolmanPickerSub").textContent = `for CFS slot ${slotId}`;
  const search = $("spoolmanPickerSearch");
  if (search) { search.value = ""; spoolmanPickerFilter = ""; }
  $("spoolmanPickerStatus").textContent = "Loading spools…";
  $("spoolmanPickerList").innerHTML = "";
  modal.hidden = false;
  try {
    await loadSpoolmanSpools(true);
    renderSpoolmanPickerList();
  } catch (err) {
    $("spoolmanPickerStatus").textContent = "Could not load Spoolman spools: " + (err?.message || String(err));
  }
  if (search) search.focus();
}
function closeSpoolmanPicker() {
  const modal = $("spoolmanPickerModal");
  if (modal) modal.hidden = true;
  spoolmanPickerSlot = null;
  spoolmanPickerOpen = false;
}
function renderSpoolmanPickerList() {
  const list = $("spoolmanPickerList");
  if (!list) return;
  list.innerHTML = "";
  const q = spoolmanPickerFilter.trim().toLowerCase();
  const rows = spoolmanSpools.filter((spool) => {
    if (!q) return true;
    const hay = [spool.id, spoolDisplayName(spool), spoolMaterial(spool), spoolVendor(spool), spoolFilamentName(spool)].join(" ").toLowerCase();
    return hay.includes(q);
  });
  if (!rows.length) {
    list.appendChild(el("div", { class: "picker-empty", text: spoolmanSpools.length ? "No matching spools." : "No spools available." }));
    return;
  }
  for (const spool of rows) {
    const item = el("button", {
      class: "picker-item",
      attrs: { type: "button", role: "option" },
      on: { click: async () => {
        if (!spoolmanPickerSlot) return;
        const slot = spoolmanPickerSlot;
        const auto = $("cfsAutoApplyMapping").checked;
        const configure = $("cfsConfigureAfterMapping").checked;
        const mappingResult = (await postJson("/api/ui/spoolman/mapping", { slot, spool_id: Number(spool.id) })).result;
        closeSpoolmanPicker();
        await tick();
        if (configure) { await openCfsMaterial(slot, Number(spool.id)); return; }
        if (auto && mappingResult.mapping_changed === true && spool.filament?.id) {
          try {
            const pref = (await getJson(`/api/ui/cfs-materials/preference/${encodeURIComponent(spool.filament.id)}`)).result;
            if (!pref.profile_id) throw new Error("No saved profile for this filament.");
            const result = (await postJson("/api/ui/cfs-materials/preview", { slot, spool_id: Number(spool.id), filament_id: spool.filament.id, profile_id: pref.profile_id })).result;
            if (!result.matches) await postJson("/api/ui/cfs-materials/apply", { token: result.token });
          } catch (err) { alert(`Spool mapped; CFS was not confirmed: ${err.message}`); }
        }
      } },
    }, [
      el("span", { class: "picker-swatch", style: { background: spoolColor(spool) } }),
      el("span", { class: "picker-main" }, [
        el("span", { class: "picker-title", text: `#${spool.id} · ${spoolDisplayName(spool)}` }),
        el("span", { class: "picker-fil", text: spoolFilamentName(spool) }),
      ]),
      el("span", { class: "picker-mat", text: spoolMaterial(spool) }),
      el("span", { class: "picker-last", text: fmtAgo(spool.last_used || spool.last_used_at || spool.updated_at) }),
      el("span", { class: "picker-weight", text: spoolWeightText(spool) }),
    ]);
    list.appendChild(item);
  }
}

/* ---------- modals: settings drawer ---------- */

function openSettingsModal() {
  settingsModalOpen = true;
  const modal = $("settingsModal");
  const cfg  = (latestState && latestState.printer_config) || {};
  const scfg = (latestState && latestState.spoolman_config) || {};
  $("settingsMoonrakerUrl").value      = cfg.moonraker_url || "";
  $("settingsPollInterval").value      = cfg.poll_interval_sec ?? 5;
  $("settingsFilamentDiameter").value  = cfg.filament_diameter_mm ?? 1.75;
  $("settingsCfsAutosync").checked     = cfg.cfs_autosync === true;
  $("settingsCfsMaterialWrites").checked = cfg.cfs_material_writes === true;
  $("settingsDebugMode").checked       = isDebugMode();

  $("settingsSpoolmanUrl").value        = scfg.url || "";
  $("settingsSpoolmanEnabled").checked  = scfg.enabled === true;
  $("settingsSpoolmanDryRun").checked   = scfg.dry_run !== false;
  $("settingsSpoolmanAutoFix").checked  = scfg.auto_fix === true;
  $("settingsSpoolmanMode").value       = scfg.sync_mode === "live" ? "live" : "post_print";
  $("settingsSpoolmanLiveDelta").value  = scfg.live_min_delta_mm || 100;

  applyDebugVisibility();
  $("settingsStatus").textContent = "";
  $("settingsSpoolmanTestStatus").textContent = "";
  modal.hidden = false;
}
function closeSettingsModal() {
  settingsModalOpen = false;
  const modal = $("settingsModal");
  if (modal) modal.hidden = true;
}
function applyDebugVisibility() {
  const on = $("settingsDebugMode").checked;
  $("settingsDryRunRow").hidden = !on;
}

function renderUpdateStatus(info) {
  const status = $("settingsUpdateStatus");
  const apply = $("settingsUpdateApply");
  if (!status || !apply) return;

  const current = info?.current_short ? `Current ${info.current_short}` : "";
  const remote = info?.remote_short ? `Latest ${info.remote_short}` : "";
  const refs = [current, remote].filter(Boolean).join(" · ");
  const message = info?.message || "Unable to read update status.";
  status.textContent = refs ? `${message} ${refs}` : message;
  apply.hidden = !(info?.update_available && info?.can_update);
  apply.disabled = apply.hidden;
}

async function checkAppUpdate() {
  const status = $("settingsUpdateStatus");
  const apply = $("settingsUpdateApply");
  if (status) status.textContent = "Checking for updates...";
  if (apply) {
    apply.hidden = true;
    apply.disabled = true;
  }
  try {
    const j = await postJson("/api/ui/update/check", {});
    renderUpdateStatus(j.result || j);
  } catch (err) {
    if (status) status.textContent = "Could not check for updates: " + (err?.message || String(err));
  }
}

async function applyAppUpdate() {
  const status = $("settingsUpdateStatus");
  const apply = $("settingsUpdateApply");
  if (!confirm("Install the latest version and restart spoolman-cfs-sync?")) return;
  if (status) status.textContent = "Installing update...";
  if (apply) apply.disabled = true;
  try {
    const j = await postJson("/api/ui/update/apply", {});
    const info = j.result || j;
    renderUpdateStatus(info);
    if (info.started) {
      if (status) status.textContent = "Update installed. Restarting service...";
      setTimeout(() => window.location.reload(), 6000);
    }
  } catch (err) {
    if (status) status.textContent = "Could not install update: " + (err?.message || String(err));
    if (apply) apply.disabled = false;
  }
}

function initSettings() {
  $("settingsOpen").onclick   = openSettingsModal;
  $("settingsDebugMode").addEventListener("change", applyDebugVisibility);

  $("settingsSpoolmanTest").onclick = async () => {
    const status = $("settingsSpoolmanTestStatus");
    status.textContent = "Testing…";
    try {
      // Save URL first so the backend tests the URL in the input.
      await postJson("/api/ui/spoolman/config", { url: $("settingsSpoolmanUrl").value });
      await postJson("/api/ui/spoolman/test", {});
      await loadSpoolmanSpools(true).catch(() => []);
      await tick();
      const ok = latestState?.spoolman_status?.connected;
      status.textContent = ok ? "Reachable." : "Not reachable.";
    } catch (err) {
      status.textContent = "Failed: " + (err?.message || String(err));
    }
  };

  $("settingsSave").onclick = async () => {
    const status = $("settingsStatus");
    status.textContent = "Saving…";
    try {
      const debugOn = $("settingsDebugMode").checked;
      setDebugMode(debugOn);
      await postJson("/api/ui/printer/config", {
        moonraker_url:        $("settingsMoonrakerUrl").value || "",
        poll_interval_sec:    Number($("settingsPollInterval").value || 5),
        filament_diameter_mm: Number($("settingsFilamentDiameter").value || 1.75),
        cfs_autosync:         Boolean($("settingsCfsAutosync").checked),
        cfs_material_writes: Boolean($("settingsCfsMaterialWrites").checked),
      });
      const spoolmanPayload = {
        url:               $("settingsSpoolmanUrl").value || "",
        enabled:           Boolean($("settingsSpoolmanEnabled").checked),
        auto_fix:          Boolean($("settingsSpoolmanAutoFix").checked),
        sync_mode:         $("settingsSpoolmanMode").value,
        live_min_delta_mm: Number($("settingsSpoolmanLiveDelta").value || 100),
      };
      if (debugOn) {
        spoolmanPayload.dry_run = Boolean($("settingsSpoolmanDryRun").checked);
      }
      await postJson("/api/ui/spoolman/config", spoolmanPayload);
      status.textContent = "Saved.";
      await tick();
    } catch (err) {
      status.textContent = "Could not save: " + (err?.message || String(err));
    }
  };

  $("settingsUpdateCheck").onclick = checkAppUpdate;
  $("settingsUpdateApply").onclick = applyAppUpdate;
}

/* ---------- generic modal close wiring ---------- */

function initModalCloses() {
  document.querySelectorAll("[data-close]").forEach((node) => {
    const key = node.dataset.close;
    node.addEventListener("click", () => {
      if (key === "spool")    closeSpoolModal();
      if (key === "picker")   closeSpoolmanPicker();
      if (key === "settings") closeSettingsModal();
      if (key === "audit")    closeAuditModal();
    });
  });
  $("spoolClose")?.addEventListener?.("click", closeSpoolModal);
  $("spoolSaveStart").onclick = async () => {
    if (!spoolSlotId) return;
    const v = Number($("spoolStart").value || 0);
    if (!Number.isFinite(v) || v <= 0) return;
    await postJson("/api/ui/spool/set_start", { slot: spoolSlotId, start_g: v });
    closeSpoolModal();
    await tick();
  };
  $("spoolSaveRemain").onclick = async () => {
    if (!spoolSlotId) return;
    const v = Number($("spoolRemain").value || 0);
    if (!Number.isFinite(v) || v < 0) return;
    await postJson("/api/ui/spool/set_remaining", { slot: spoolSlotId, remaining_g: v });
    closeSpoolModal();
    await tick();
  };
  const search = $("spoolmanPickerSearch");
  if (search) {
    search.oninput = () => {
      spoolmanPickerFilter = search.value || "";
      renderSpoolmanPickerList();
    };
  }
}

/* ---------- sync records ---------- */

function syncStatusKind(status) {
  const s = String(status || "");
  if (s === "synced") return { key: "synced", label: "synced" };
  if (s === "dry_run") return { key: "dry_run", label: "dry-run" };
  if (s === "pending") return { key: "pending", label: "pending" };
  if (s === "timeout_uncertain" || s === "conflict") return { key: "timeout", label: "TIMEOUT — UNCERTAIN" };
  if (s === "failed") return { key: "failed", label: "failed" };
  if (s === "skipped_unmapped") return { key: "skipped", label: "unmapped" };
  if (s === "skipped_invalid_spool") return { key: "skipped", label: "invalid spool" };
  if (s.startsWith("skipped")) return { key: "skipped", label: "skipped" };
  return { key: "skipped", label: s || "unknown" };
}

/* ---------- print audits ---------- */

const AUDIT_DEFAULT = 6;
const AUDIT_PAGE_SIZE = 10;
const LEGACY_DEFAULT = 4;
const LEGACY_PAGE_SIZE = 10;
let auditVisibleCount = AUDIT_DEFAULT;
let legacyVisibleCount = LEGACY_DEFAULT;

function auditVerdictKind(verdict) {
  const value = String(verdict || "inconclusive");
  if (value === "verified" || value === "no_usage") return { key: "synced", label: value.replace("_", " ") };
  if (value === "in_progress") return { key: "pending", label: "in progress" };
  if (value === "dry_run") return { key: "dry_run", label: "dry-run" };
  if (value === "sync_disabled") return { key: "skipped", label: "sync disabled" };
  if (value === "needs_attention") return { key: "failed", label: "needs attention" };
  return { key: "timeout", label: "inconclusive" };
}

function fmtDateTime(ts) {
  const value = Number(ts || 0);
  return value > 0 ? new Date(value * 1000).toLocaleString() : "now";
}

function auditMetric(value) {
  const number = Number(value);
  return Number.isFinite(number) ? fmtMm(number) : "—";
}

function auditFixLengthMm(value) {
  const number = Number(value);
  return Number.isFinite(number) ? `${number.toFixed(3)} mm` : "—";
}

const auditModalNotices = new Map();

function closeAuditModal() {
  const modal = $("auditModal");
  if (modal) modal.hidden = true;
}

let auditActionBusy = false;
function setAuditActionBusy(busy) {
  auditActionBusy = busy;
  document.querySelectorAll(".audit-fix-btn, .audit-retry-btn").forEach((button) => { button.disabled = busy; });
}

async function retryAuditRecord(recordKey, auditId, button) {
  if (auditActionBusy) return;
  setAuditActionBusy(true);
  if (button) button.disabled = true;
  let notice;
  try {
    const payload = await postJson("/api/ui/spoolman/retry", { record_key: recordKey });
    const result = payload.result || payload;
    const status = (result.retry || {}).status;
    notice = AuditActions.retryMessage(status);
    try { await tick(); } catch (error) { console.warn("Could not refresh state after sync", error); }
  } catch (error) {
    notice = `Sync could not be completed: ${error?.message || String(error)}`;
  } finally {
    setAuditActionBusy(false);
  }
  if (auditId) {
    auditModalNotices.set(auditId, notice);
    await openAuditModal(auditId);
  } else {
    window.alert(notice);
  }
}

async function fixAuditSpool(audit, spoolId, missingMm, button) {
  const amount = Number(missingMm);
  if (auditActionBusy || !Number.isFinite(amount) || amount <= 0) return;
  if (!confirm(`Deduct the confirmed missing ${auditFixLengthMm(amount)} from Spoolman spool #${spoolId}?\n\nThe app will check its current used_length immediately before sending this correction. If the shortfall changed, it will not write anything.`)) return;
  setAuditActionBusy(true);
  button.disabled = true;
  button.textContent = "Checking…";
  try {
    const payload = await postJson("/api/ui/spoolman/audit-fix", {
      audit_id: audit.audit_id, spool_id: Number(spoolId), expected_missing_mm: amount,
    });
    const correction = (payload.result || payload).correction || {};
    auditModalNotices.set(audit.audit_id, AuditActions.correctionMessage(correction.status));
    try { await tick(); } catch (error) { console.warn("Could not refresh state after correction", error); }
  } catch (error) {
    auditModalNotices.set(audit.audit_id, `Correction could not be completed: ${error?.message || String(error)}`);
  } finally {
    setAuditActionBusy(false);
  }
  await openAuditModal(audit.audit_id);
}

function auditSnapshotValue(snapshot, key, formatter) {
  if (!snapshot || snapshot.available !== true) return "unavailable";
  const value = Number(snapshot[key]);
  return Number.isFinite(value) ? formatter(value) : "—";
}

function renderAuditSpools(audit, remediation) {
  const snapshots = audit.snapshots || {};
  const before = snapshots.before || {};
  const after = snapshots.after || {};
  const observed = (audit.completion_observed || audit.observed || {}).spools || {};
  const checks = Array.isArray(audit.reconciliation_observations) ? audit.reconciliation_observations : [];
  const latest = checks.length ? checks[checks.length - 1] : null;
  const remediationSpools = (remediation || {}).spools || {};
  const mappings = (audit.config || {}).slot_mappings || {};
  const ids = [...new Set([...Object.keys(before), ...Object.keys(after), ...Object.keys(observed)])].sort((a, b) => Number(a) - Number(b));
  if (!ids.length) return el("div", { class: "audit-empty", text: "No mapped spools were captured." });

  const wrap = el("div", { class: "audit-spool-list" });
  for (const id of ids) {
    const first = before[id] || {};
    const last = after[id] || {};
    const identity = Object.keys(first.filament || {}).length ? first.filament : (last.filament || {});
    const slots = Object.entries(mappings).filter(([, spoolId]) => Number(spoolId) === Number(id)).map(([slot]) => slot);
    const metric = observed[id] || {};
    const swatch = el("span", { class: "audit-spool-swatch" });
    swatch.style.background = normalizeColor(identity.color_hex, "#6b7280");
    const title = [identity.vendor, identity.name].filter(Boolean).join(" ") || `Spool #${id}`;
    const head = el("div", { class: "audit-spool-head" }, [
      swatch,
      el("div", { class: "audit-spool-name" }, [
        el("strong", { text: title }),
        el("span", { text: `#${id}${identity.material ? " · " + String(identity.material).toUpperCase() : ""}` }),
      ]),
      el("span", { class: "chip chip-muted", text: slots.length ? slots.join(", ") : "used spool" }),
    ]);
    const grid = el("div", { class: "audit-evidence-grid" }, [
      el("div", {}, [el("span", { text: "Before remaining" }), el("strong", { text: `${auditSnapshotValue(first, "remaining_length_mm", fmtMm)} · ${auditSnapshotValue(first, "remaining_weight_g", fmtG)}` })]),
      el("div", {}, [el("span", { text: "Completion remaining" }), el("strong", { text: `${auditSnapshotValue(last, "remaining_length_mm", fmtMm)} · ${auditSnapshotValue(last, "remaining_weight_g", fmtG)}` })]),
      el("div", {}, [el("span", { text: "Expected deduction" }), el("strong", { text: auditMetric(metric.expected_mm) })]),
      el("div", {}, [el("span", { text: "Completion used_length change" }), el("strong", { text: auditMetric(metric.observed_mm) })]),
    ]);
    const card = el("section", { class: "audit-spool-card" }, [head, grid]);
    if (latest) {
      const checked = (latest.snapshots || {})[id] || {};
      const metric = ((latest.observed || {}).spools || {})[id] || {};
      card.appendChild(el("div", { class: "audit-inline-warning", text: `Latest check ${fmtDateTime(latest.checked_at)}: used_length ${auditSnapshotValue(checked, "used_length_mm", fmtMm)} · change ${auditMetric(metric.observed_mm)}${(latest.unattributed_spools || []).includes(String(id)) ? " · intervening activity requires review" : ""}` }));
    }
    const action = remediationSpools[id] || {};
    if (action.kind === "fixable_missing" && action.can_fix) {
      const button = el("button", {
        class: "btn btn-primary btn-mini audit-fix-btn",
        attrs: { type: "button" },
        text: `Fix missing ${auditFixLengthMm(action.missing_mm)}`,
      });
      button.onclick = () => fixAuditSpool(audit, Number(id), Number(action.missing_mm), button);
      card.appendChild(el("div", { class: "audit-remediation audit-remediation-fix" }, [
        el("span", { text: "A confirmed under-deduction can be completed after one fresh inventory check." }),
        button,
      ]));
    } else if (action.kind === "excess_manual") {
      card.appendChild(el("div", { class: "audit-remediation audit-remediation-manual", text: action.reason }));
    } else if (action.kind === "blocked_missing" || action.kind === "inconclusive") {
      card.appendChild(el("div", { class: "audit-inline-warning", text: action.reason || "This discrepancy cannot be corrected automatically." }));
    }
    const error = first.error || last.error;
    if (error) card.appendChild(el("div", { class: "audit-inline-warning", text: error }));
    wrap.appendChild(card);
  }
  return wrap;
}

function renderAuditTimeline(audit, retryEligibility) {
  const events = Array.isArray(audit.events) ? audit.events : [];
  if (!events.length) return el("div", { class: "audit-empty", text: "No sync events were recorded." });
  const latestByKey = new Map();
  events.forEach((event, index) => latestByKey.set(event.record_key, index));
  const wrap = el("div", { class: "audit-timeline" });
  events.forEach((event, index) => {
    const kind = syncStatusKind(event.status);
    const row = el("div", { class: "audit-event" }, [
      el("time", { text: fmtDateTime(event.at) }),
      el("div", { class: "audit-event-main" }, [
        el("strong", { text: `${event.origin === "automatic" ? "automatic " : ""}${event.phase || "sync"} · ${event.slot || "?"} → ${event.spool_id ? "#" + event.spool_id : "unmapped"} · ${auditMetric(event.used_mm)}` }),
        event.error ? el("span", { text: event.error }) : el("span", { text: `attempt ${event.attempts || 0}` }),
      ]),
      el("span", { class: "status-chip", attrs: { "data-status": kind.key }, text: kind.label }),
    ]);
    const eligibility = (retryEligibility || {})[event.record_key] || {};
    if (latestByKey.get(event.record_key) === index && eligibility.can_retry === true) {
      row.appendChild(el("button", {
        class: "btn btn-secondary btn-mini audit-retry-btn",
        attrs: { type: "button", ...(auditActionBusy ? { disabled: "disabled" } : {}) },
        text: "Sync now",
        on: { click: (clickEvent) => retryAuditRecord(event.record_key, audit.audit_id, clickEvent.currentTarget) },
      }));
    } else if (latestByKey.get(event.record_key) === index && ["failed", "pending", "skipped_invalid_spool", "skipped_unmapped", "dry_run", "sending", "timeout_uncertain", "conflict"].includes(event.status) && event.phase !== "live" && event.phase !== "audit_fix" && eligibility.reason) {
      row.appendChild(el("span", { class: "audit-inline-warning", text: eligibility.reason }));
    }
    wrap.appendChild(row);
  });
  return wrap;
}

async function openAuditModal(auditId) {
  const modal = $("auditModal");
  const body = $("auditModalBody");
  if (!modal || !body) return;
  modal.hidden = false;
  body.innerHTML = "";
  body.appendChild(el("div", { class: "audit-loading", text: "Loading audit…" }));
  try {
    const payload = await getJson(`/api/ui/audits/${encodeURIComponent(auditId)}`);
    const detail = payload.result || payload;
    const audit = detail.audit;
    const retryEligibility = detail.retry_eligibility || {};
    const remediation = detail.remediation || {};
    $("auditModalTitle").textContent = audit.filename || "Print audit";
    $("auditModalSub").textContent = `${audit.result || "printing"} · ${fmtDateTime(audit.completed_at || audit.started_at)}`;
    body.innerHTML = "";
    const verdict = auditVerdictKind(audit.verdict);
    body.appendChild(el("div", { class: "audit-detail-head" }, [
      el("span", { class: "status-chip", attrs: { "data-status": verdict.key }, text: verdict.label }),
      el("p", { text: audit.reasoning || "No verdict reasoning is available yet." }),
      el("a", { class: "btn btn-secondary btn-mini", text: "Download audit report", attrs: { href: `/api/ui/audits/${encodeURIComponent(audit.audit_id)}/export` } }),
    ]));
    const notice = auditModalNotices.get(audit.audit_id);
    if (notice) {
      body.appendChild(el("div", { class: "audit-inline-warning", text: notice }));
      auditModalNotices.delete(audit.audit_id);
    }
    if (audit.automatic_repair) {
      const repair = audit.automatic_repair;
      body.appendChild(el("h4", { class: "audit-section-title", text: "Automatic repair" }));
      body.appendChild(el("p", { text: repair.status === "running" ? "Evaluation began but has not completed. Check inventory before further action." : "Automatic repair evaluation completed." }));
      body.appendChild(el("ul", { class: "audit-warnings" }, (repair.decisions || []).map((decision) => el("li", { text: `${decision.spool_id ? "Spool #" + decision.spool_id + ": " : ""}${decision.status || "unknown"}${decision.amount_mm != null ? " (" + auditFixLengthMm(decision.amount_mm) + ")" : ""} — ${decision.reason || ""}` }))));
    }
    body.appendChild(el("h4", { class: "audit-section-title", text: "Spool evidence" }));
    body.appendChild(renderAuditSpools(audit, remediation));
    if ((audit.warnings || []).length) {
      body.appendChild(el("h4", { class: "audit-section-title", text: "Warnings" }));
      body.appendChild(el("ul", { class: "audit-warnings" }, audit.warnings.map((warning) => el("li", { text: warning }))));
    }
    body.appendChild(el("h4", { class: "audit-section-title", text: "Raw sync-event timeline" }));
    body.appendChild(renderAuditTimeline(audit, retryEligibility));
  } catch (error) {
    body.innerHTML = "";
    body.appendChild(el("div", { class: "audit-inline-warning", text: error?.message || String(error) }));
  }
}

function renderPrintAudits(state) {
  const wrap = $("auditList");
  const meta = $("auditMeta");
  if (!wrap) return;
  wrap.innerHTML = "";
  const audits = Array.isArray(latestAuditPayload.audits) ? latestAuditPayload.audits : [];
  const legacy = Array.isArray(latestAuditPayload.legacy_records) ? latestAuditPayload.legacy_records : [];
  if (meta) meta.textContent = `${audits.length} prints${legacy.length ? ` · ${legacy.length} legacy` : ""}`;

  for (const audit of audits.slice(0, auditVisibleCount)) {
    const verdict = auditVerdictKind(audit.verdict);
    const row = el("button", {
      class: "audit-row",
      attrs: { type: "button" },
      on: { click: () => openAuditModal(audit.audit_id) },
    }, [
      el("div", { class: "audit-row-main" }, [
        el("strong", { text: audit.filename || "(unnamed print)" }),
        el("span", { text: `${audit.result || "printing"} · ${fmtDateTime(audit.completed_at || audit.started_at)}` }),
      ]),
      el("span", { class: "audit-spool-count", text: `${audit.spool_count || 0} spool${audit.spool_count === 1 ? "" : "s"}` }),
      el("span", { class: "audit-usage", text: `${auditMetric(audit.expected_mm)} expected · ${auditMetric(audit.observed_mm)} observed` }),
      el("span", { class: "status-chip", attrs: { "data-status": verdict.key }, text: verdict.label }),
    ]);
    wrap.appendChild(row);
  }

  for (const record of legacy.slice(0, legacyVisibleCount)) {
    const kind = syncStatusKind(record.status);
    const row = el("div", { class: "audit-row audit-row-legacy" }, [
      el("div", { class: "audit-row-main" }, [
        el("strong", { text: record.job || "Legacy sync record" }),
        el("span", { text: `${record.slot || "?"} → ${record.spool_id ? "#" + record.spool_id : "unmapped"} · ${auditMetric(record.used_mm)}` }),
      ]),
      el("span", { class: "chip chip-muted", text: "legacy — no audit verdict" }),
      el("span", { class: "status-chip", attrs: { "data-status": kind.key }, text: kind.label }),
    ]);
    if ((record.retry_eligibility || {}).can_retry === true) {
      row.appendChild(el("button", {
        class: "btn btn-secondary btn-mini audit-retry-btn",
        attrs: { type: "button", ...(auditActionBusy ? { disabled: "disabled" } : {}) },
        text: "Sync now",
        on: { click: (event) => retryAuditRecord(record.record_key, null, event.currentTarget) },
      }));
    } else {
      row.appendChild(el("span", { text: (record.retry_eligibility || {}).reason || "" }));
    }
    wrap.appendChild(row);
  }

  const pager = el("div", { class: "audit-pager" });
  if (auditVisibleCount < audits.length) {
    pager.appendChild(el("button", {
      class: "btn btn-ghost btn-mini",
      attrs: { type: "button" },
      text: `Show more audits (${audits.length - auditVisibleCount} remaining)`,
      on: { click: () => {
        auditVisibleCount += AUDIT_PAGE_SIZE;
        renderPrintAudits(latestState || state);
      } },
    }));
  }
  if (auditVisibleCount > AUDIT_DEFAULT) {
    pager.appendChild(el("button", {
      class: "btn btn-ghost btn-mini",
      attrs: { type: "button" },
      text: "Show fewer audits",
      on: { click: () => {
        auditVisibleCount = AUDIT_DEFAULT;
        renderPrintAudits(latestState || state);
      } },
    }));
  }
  if (legacyVisibleCount < legacy.length) {
    pager.appendChild(el("button", {
      class: "btn btn-ghost btn-mini",
      attrs: { type: "button" },
      text: `Show more legacy (${legacy.length - legacyVisibleCount} remaining)`,
      on: { click: () => {
        legacyVisibleCount += LEGACY_PAGE_SIZE;
        renderPrintAudits(latestState || state);
      } },
    }));
  }
  if (legacyVisibleCount > LEGACY_DEFAULT) {
    pager.appendChild(el("button", {
      class: "btn btn-ghost btn-mini",
      attrs: { type: "button" },
      text: "Show fewer legacy",
      on: { click: () => {
        legacyVisibleCount = LEGACY_DEFAULT;
        renderPrintAudits(latestState || state);
      } },
    }));
  }
  if (pager.childNodes.length) wrap.appendChild(pager);
}

function renderAuditUnavailable() {
  const wrap = $("auditList");
  const meta = $("auditMeta");
  if (meta) meta.textContent = "—";
  if (wrap) {
    wrap.innerHTML = "";
    wrap.appendChild(el("div", { class: "audit-empty", text: "Audit history unavailable" }));
  }
}

/* ---------- history ---------- */

const HIST_DEFAULT = 4;
const histExpanded = new Set(); // slot ids currently expanded

function renderHistory(state, slots, connectedBoxes) {
  const wrap = $("slotHistory");
  if (!wrap) return;
  wrap.innerHTML = "";
  const history = state.slot_history || {};
  const active = state.cfs_active_slot || null;

  for (const sid of buildSlotIds(connectedBoxes)) {
    const meta = slotMeta(state, slots, sid);
    const epoch = Number(meta.spool_epoch || 0);
    const raw = Array.isArray(history[sid]) ? history[sid] : [];
    // All entries for the current spool epoch — never silently hidden.
    const allEntries = raw.filter((e) => Number((e || {}).epoch || 0) === epoch);
    const expanded = histExpanded.has(sid);
    const entries = expanded ? allEntries : allEntries.slice(0, HIST_DEFAULT);
    const totalG = allEntries.reduce((acc, e) => acc + Number(e.used_g || 0), 0);

    const head = el("div", { class: "hist-head" }, [
      el("div", { class: "hist-head-left" }, [
        el("div", { class: "hist-swatch", style: { background: meta.color || "#3f3f46" } }),
        el("span", { class: "hist-title", text: `${sid}${sid === active ? " · ACTIVE" : ""}` }),
      ]),
      el("div", { class: "hist-total", text: allEntries.length ? fmtG(totalG) : "—" }),
    ]);

    const list = el("div", { class: "hist-entries" });
    if (!allEntries.length) {
      list.appendChild(el("div", { class: "hist-empty", text: "No data for current spool." }));
    } else {
      for (const e of entries) {
        list.appendChild(el("div", { class: "hist-entry" }, [
          el("div", { class: "hist-job", text: e.job || "(unnamed job)" }),
          el("div", { class: "hist-nums", text: `${fmtG(e.used_g)} · ${fmtMm(e.used_mm || 0)}` }),
        ]));
      }
    }

    const slotCard = el("div", { class: "hist-slot" }, [head, list]);

    if (allEntries.length > HIST_DEFAULT) {
      const remaining = allEntries.length - HIST_DEFAULT;
      const toggle = el("button", {
        class: "btn btn-ghost btn-mini hist-more",
        attrs: { type: "button" },
        text: expanded ? "Show less" : `Show ${remaining} more`,
        on: { click: () => {
          if (expanded) histExpanded.delete(sid); else histExpanded.add(sid);
          if (latestState) render(latestState);
        } },
      });
      slotCard.appendChild(toggle);
    }
    wrap.appendChild(slotCard);
  }
}

function renderMoonHistory(state) {
  const wrap = $("moonHistory");
  if (!wrap) return;
  wrap.innerHTML = "";
  const hist = Array.isArray(state.moonraker_history) ? state.moonraker_history : [];
  if (!hist.length) {
    wrap.appendChild(el("div", { class: "moon-empty", text: "No Moonraker history data." }));
    return;
  }
  for (const e of hist.slice(0, 12)) {
    const g  = typeof e.filament_used_g_total === "number" ? e.filament_used_g_total : null;
    const mm = typeof e.filament_used_mm === "number" ? e.filament_used_mm : null;
    const nums = g != null ? fmtG(g) : (mm != null ? fmtMm(mm) : "—");
    wrap.appendChild(el("div", { class: "moon-row" }, [
      el("span", { text: e.job || "(unnamed job)" }),
      el("span", { class: "moon-nums", text: nums }),
      el("span", { class: "moon-sub", text: `${fmtTs(e.ts_end || e.ts_start)} · ${e.status || ""}` }),
    ]));
  }
}

/* ---------- active job ---------- */

function buildCfsStripItem(state, slots, sid, isActive) {
  const meta = slotMeta(state, slots, sid);
  const item = el("div", { class: "cfs-strip-item" + (isActive ? " is-active" : "") + (meta.present === false ? " is-empty" : "") });
  const swatch = el("span", { class: "cfs-strip-swatch" + (meta.present === false ? " absent" : "") });
  if (meta.present !== false) swatch.style.background = meta.color;
  item.appendChild(swatch);
  item.appendChild(el("span", { class: "cfs-strip-id", text: sid }));
  item.appendChild(el("span", { class: "cfs-strip-name", text: cfsLabel(meta) }));
  return item;
}

function buildCfsStrip(state, slots, connectedBoxes, active) {
  const strip = el("div", { class: "cfs-strip" });
  for (const sid of buildSlotIds(connectedBoxes)) {
    strip.appendChild(buildCfsStripItem(state, slots, sid, sid === active));
  }
  return strip;
}

function renderActiveJob(state, slots, connectedBoxes) {
  const body = $("jobBody");
  const meta = $("jobMeta");
  if (!body) return;
  body.innerHTML = "";

  const active = state.cfs_active_slot || null;
  const isPrinting = String(state.job_track_last_state || "").toLowerCase() === "printing";
  const jobName = state.job_track_name || state.current_job || "";

  if (!active || !(slots?.[active] || state.slots?.[active])) {
    if (meta) meta.textContent = isPrinting ? "Printing · no CFS slot reported" : "No active CFS slot";
    body.appendChild(el("div", { class: "job-empty", text: isPrinting
      ? `Printing ${jobName || "(unnamed job)"} — CFS has not reported an active slot.`
      : "No active CFS slot selected." }));
    body.appendChild(buildCfsStrip(state, slots, connectedBoxes, active));
    return;
  }

  const m = slotMeta(state, slots, active);
  if (meta) meta.textContent = isPrinting ? "Printing now" : "CFS ready";

  const slotMm = state.job_track_slot_mm && typeof state.job_track_slot_mm === "object" ? Number(state.job_track_slot_mm[active] || 0) : 0;
  const slotG  = state.job_track_slot_g  && typeof state.job_track_slot_g  === "object" ? Number(state.job_track_slot_g[active]  || 0) : 0;

  const swatch = el("div", { class: "job-swatch", style: { background: m.color } });
  const main = el("div", { class: "job-main" }, [
    el("div", { class: "job-slot-id", text: `CFS SLOT ${active}` }),
    el("div", { class: "job-name", text: cfsLabel(m) }),
    el("div", { class: "job-sub", text: cfsSubText(m) }),
    el("div", { class: "job-print", text: isPrinting ? `Printing ${jobName || "(unnamed job)"}` : "No active print" }),
  ]);

  let live = null;
  if (isPrinting && slotMm > 0) {
    live = el("div", { class: "job-live" }, [
      el("span", { class: "pulse" }),
      el("span", { text: `${fmtMm(slotMm)}${slotG > 0 ? ` · ${fmtG(slotG)}` : ""}` }),
    ]);
  }
  body.appendChild(el("div", { class: "job-active" }, [swatch, main, live]));
  body.appendChild(buildCfsStrip(state, slots, connectedBoxes, active));
}

/* ---------- warnings ---------- */

function renderWarnings(state) {
  const bar = $("warnBar");
  if (!bar) return;
  const status = state.spoolman_status || {};
  const warning = [status.moonraker_native_warning, state.job_track_evidence_error, state.job_track_range_error, status.last_error].filter(Boolean).join(" · ");
  if (warning) {
    bar.hidden = false;
    bar.classList.add("danger");
    bar.textContent = warning;
  } else {
    bar.hidden = true;
    bar.classList.remove("danger");
    bar.textContent = "";
  }
}

/* ---------- main render ---------- */

function render(state) {
  latestState = state;

  // Connection strip
  const printerOk = !!state.printer_connected;
  const printerErr = printerErrorLabel(state.printer_last_error);
  setCStat("printerBadge", printerOk ? "ok" : "bad",
    printerOk ? "connected" : ("offline" + (printerErr ? " · " + printerErr : "")));

  const cfsOk = !!state.cfs_connected;
  setCStat("cfsBadge", cfsOk ? "ok" : (printerOk ? "warn" : "idle"),
    cfsOk ? `detected · ${fmtAgo(state.cfs_last_update)}` : (printerOk ? "not detected" : "—"));

  const scfg = state.spoolman_config || {};
  const sstat = state.spoolman_status || {};
  const sEnabled = scfg.enabled === true;
  const sDry = scfg.dry_run !== false;
  const sReach = !!sstat.connected;
  let sState = "idle", sLabel = "disabled";
  if (sEnabled && sReach && !sDry)      { sState = "ok";   sLabel = "writes enabled"; }
  else if (sEnabled && sDry && sReach)  { sState = "warn"; sLabel = "dry-run"; }
  else if (sEnabled && !sReach)         { sState = "bad";  sLabel = "unreachable"; }
  else if (!sEnabled && scfg.url)       { sState = "idle"; sLabel = "off"; }
  setCStat("spoolmanBadge", sState, sLabel);

  // Slots / boxes
  const slots = (state.cfs_slots && Object.keys(state.cfs_slots).length) ? state.cfs_slots : state.slots;
  const connectedBoxes = connectedBoxesFor(slots);

  ensureSpoolmanSpoolsLoadedForPanel(scfg);

  const cfsMetaNode = $("cfsMeta");
  if (cfsMetaNode) {
    const mappings = scfg.slot_mappings || {};
    const slotIds = buildSlotIds(connectedBoxes);
    const mappedCount = slotIds.filter((sid) => Number(mappings[sid] || 0) > 0).length;
    cfsMetaNode.textContent = `${mappedCount}/${slotIds.length} mapped`;
  }

  const grid = $("cfsGrid");
  if (grid) {
    grid.innerHTML = "";
    const boxesInfo = (slots && slots._boxes) ? slots._boxes : {};
    for (const boxNum of connectedBoxes) {
      const bi = boxesInfo[boxNum] || {};
      const env = el("div", { class: "cfs-box-env" });
      if (typeof bi.temperature_c === "number") env.appendChild(el("span", { class: "env", text: `${Math.round(bi.temperature_c)}°C` }));
      if (typeof bi.humidity_pct  === "number") env.appendChild(el("span", { class: "env", text: `${Math.round(bi.humidity_pct)}% RH` }));

      const head = el("div", { class: "cfs-box-head" }, [
        el("span", { class: "cfs-box-title", text: `BOX ${boxNum}` }),
        env.childNodes.length ? env : el("span"),
      ]);
      const slotsWrap = el("div", { class: "cfs-slots" });
      for (const letter of ["A","B","C","D"]) {
        const sid = `${boxNum}${letter}`;
        slotsWrap.appendChild(buildSlotCard(state, slots, sid));
      }
      grid.appendChild(el("div", { class: "cfs-box" }, [head, slotsWrap]));
    }
  }

  renderActiveJob(state, slots, connectedBoxes);
  renderHistory(state, slots, connectedBoxes);
  renderMoonHistory(state);
  renderWarnings(state);

  // Debug-only "Clear data"
  const clearBtn = $("clearAccountingBtn");
  if (clearBtn) {
    clearBtn.hidden = !isDebugMode();
    clearBtn.disabled = !!state.job_track_name;
    clearBtn.title = state.job_track_name ? "A print is being tracked" : "Clear local accounting, sync records, and print audits";
  }
}

/* ---------- polling ---------- */

async function tick() {
  const auditPromise = getJson("/api/ui/audits").then(
    (auditPayload) => {
      latestAuditPayload = auditPayload.result || auditPayload;
      renderPrintAudits(latestState || {});
    },
    () => renderAuditUnavailable(),
  );
  try {
    const statePayload = await getJson("/api/ui/state");
    render(statePayload.result || statePayload);
  } catch {
    setCStat("printerBadge", "warn", "—");
    setCStat("cfsBadge", "warn", "—");
    setCStat("spoolmanBadge", "warn", "—");
  }
  await auditPromise;
}

let refreshTimer = null;
let refreshMs = Number(localStorage.getItem("refreshMs") || 10000);
if (!Number.isFinite(refreshMs) || refreshMs < 2000) refreshMs = 10000;
let refreshPaused = localStorage.getItem("refreshPaused") === "1";

function applyRefreshTimer() {
  if (refreshTimer) clearInterval(refreshTimer);
  refreshTimer = null;
  if (!refreshPaused) refreshTimer = setInterval(tick, refreshMs);
  const sel = $("refreshSelect");
  const btn = $("refreshToggle");
  if (sel) sel.value = String(refreshMs);
  if (btn) {
    btn.classList.toggle("paused", refreshPaused);
    btn.title = refreshPaused ? "Resume auto-refresh" : "Pause auto-refresh";
    btn.setAttribute("aria-label", btn.title);
    btn.innerHTML = refreshPaused
      ? '<svg viewBox="0 0 24 24" width="16" height="16" fill="currentColor"><path d="M8 5v14l11-7z"/></svg>'
      : '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="6" y="5" width="4" height="14"></rect><rect x="14" y="5" width="4" height="14"></rect></svg>';
  }
}
function initRefreshControls() {
  const sel = $("refreshSelect");
  const btn = $("refreshToggle");
  if (sel) {
    sel.value = String(refreshMs);
    sel.onchange = () => {
      refreshMs = Number(sel.value || 10000);
      if (!Number.isFinite(refreshMs) || refreshMs < 2000) refreshMs = 10000;
      localStorage.setItem("refreshMs", String(refreshMs));
      applyRefreshTimer();
    };
  }
  if (btn) {
    btn.onclick = () => {
      refreshPaused = !refreshPaused;
      localStorage.setItem("refreshPaused", refreshPaused ? "1" : "0");
      if (!refreshPaused) tick();
      applyRefreshTimer();
    };
  }
  applyRefreshTimer();
}

/* ---------- misc init ---------- */

function initClearAccounting() {
  const btn = $("clearAccountingBtn");
  if (!btn) return;
  btn.onclick = async () => {
    if (!isDebugMode()) return;
    if (!confirm("Clear local accounting data, sync records, and print audits?\n\nThis only affects local bookkeeping. Spoolman is not touched.")) return;
    await postJson("/api/ui/accounting/clear", {});
    await tick();
  };
}

function initKeyboard() {
  document.addEventListener("keydown", (ev) => {
    if (ev.key !== "Escape") return;
    if (!$('cfsMaterialModal')?.hidden) $('cfsMaterialClose').click();
    else if (spoolmanPickerOpen) closeSpoolmanPicker();
    else if (settingsModalOpen) closeSettingsModal();
    else if (spoolModalOpen) closeSpoolModal();
    else if (!$("auditModal")?.hidden) closeAuditModal();
  });
}

function applyTheme(theme) {
  const root = document.documentElement;
  root.classList.remove("dark", "light");
  if (theme === "dark" || theme === "light") root.classList.add(theme);
}
function initThemeToggle() {
  const btn = $("themeToggle");
  const saved = localStorage.getItem("theme");
  const prefersDark = window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches;
  applyTheme(saved || (prefersDark ? "dark" : "light"));
  if (!btn) return;
  btn.onclick = () => {
    const isDark = document.documentElement.classList.contains("dark") ||
      (!document.documentElement.classList.contains("light") && prefersDark);
    const next = isDark ? "light" : "dark";
    localStorage.setItem("theme", next);
    applyTheme(next);
  };
}

function boot() {
  initThemeToggle();
  initSettings();
  initModalCloses();
  initRefreshControls();
  initClearAccounting();
  initKeyboard();
  tick();
}

if (document.readyState === "loading") {
  window.addEventListener("DOMContentLoaded", boot, { once: true });
} else {
  boot();
}
