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
let stateAvailable = false;
let latestAuditPayload = { audits: [], legacy_records: [] };
let auditLoadError = false;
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
let settingsBaseline = null;
let settingsInitialValues = null;
let settingsStale = false;
let settingsBusy = false;
let settingsGeneration = 0;
let lastHistoryState = null;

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
  const remote = reportedSlot(state, sid) || {};
  const local  = (state.slots && state.slots[sid]) ? state.slots[sid] : {};
  return {
    present: remote.present ?? local.present ?? true,
    material: String((remote.material ?? local.material) || "").toUpperCase(),
    color: normalizeColor(remote.color ?? remote.color_hex ?? local.color ?? local.color_hex, "#3f3f46"),
    name: String((remote.name ?? local.name) || ""),
    vendor: String((remote.vendor ?? remote.manufacturer ?? local.manufacturer ?? local.vendor) || ""),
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

let selectedSlot = null;
let selectionChosen = false;
let reelSequence = 0;

function reportedSlot(state, sid) {
  if (state.cfs_connected !== true || state.cfs_slots?._boxes?.[sid[0]]?.connected === false) return null;
  return state.cfs_slots?.[sid] || null;
}

// Only compare reported, connected printer values with a loaded Spoolman record.
function reportedActiveSlot(state) {
  const sid = state.cfs_active_slot;
  if (!sid || state.cfs_connected !== true || state.cfs_slots?._boxes?.[sid[0]]?.connected === false) return null;
  return sid;
}

function slotComparison(state, sid, spool, mapped) {
  const actual = reportedSlot(state, sid);
  if (!actual || typeof actual.present !== "boolean") return {label: "Printer unknown", kind: "unknown"};
  if (actual.present === false) return {label: mapped ? "Slot empty · mapped" : "Empty", kind: "empty"};
  if (!mapped) return {label: "Unmapped", kind: "unknown"};
  if (!spool) return {label: "Spool unavailable", kind: "unknown"};
  const printerColor = normalizeColor(actual.color, ""), inventoryColor = spoolColor(spool, "");
  const printerMaterial = String(actual.material || "").trim().toUpperCase();
  const inventoryMaterial = spoolMaterial(spool);
  if (!printerColor || !inventoryColor || !printerMaterial || inventoryMaterial === "—") return {label: "Comparison unavailable", kind: "unknown"};
  const colorDiff = printerColor !== inventoryColor, materialDiff = printerMaterial !== inventoryMaterial;
  if (colorDiff && materialDiff) return {label: "Material and color differ", kind: "diff"};
  if (colorDiff) return {label: "Color differs", kind: "diff"};
  if (materialDiff) return {label: "Material differs", kind: "diff"};
  return {label: "Matches", kind: "match"};
}

function makeReel(color, empty) {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("viewBox", "0 0 240 240");
  svg.setAttribute("class", "reel" ); svg.setAttribute("aria-hidden", "true");
  const add = (tag, attrs) => { const n = document.createElementNS(ns, tag); for (const [k,v] of Object.entries(attrs)) n.setAttribute(k, String(v)); svg.appendChild(n); return n; };
  const id = `reel-shine-${++reelSequence}`;
  const gradient = add("radialGradient", {id, cx:"35%", cy:"23%", r:"85%"});
  for (const [offset, opacity] of [["0%",0.32], ["48%",0.08], ["100%",0]]) {
    const stop = document.createElementNS(ns, "stop"); stop.setAttribute("offset",offset); stop.setAttribute("stop-color","#fff"); stop.setAttribute("stop-opacity",opacity); gradient.appendChild(stop);
  }
  if (empty) {
    add("circle", {cx:120, cy:120, r:108, class:"reel-empty"});
    add("circle", {cx:120, cy:120, r:102, class:"reel-empty"});
    add("circle", {cx:120, cy:120, r:38, class:"reel-empty"});
    add("circle", {cx:120, cy:120, r:32, class:"reel-empty"});
    for (let angle=0; angle<360; angle+=60) add("path", {d:"M120 82 L120 15", transform:`rotate(${angle + 30} 120 120)`, class:"reel-empty-spoke"});
    return svg;
  }
  add("circle", {cx:120, cy:120, r:108, fill:"#191c21", stroke:"#858a92", "stroke-width":2});
  add("circle", {cx:120, cy:120, r:104, fill:"none", stroke:"#d5d9de", "stroke-opacity":0.22, "stroke-width":2});
  add("circle", {cx:120, cy:120, r:99, fill:color || "#515862"});
  add("circle", {cx:120, cy:120, r:99, fill:`url(#${id})`});
  for (let r=43; r<99; r+=3) {
    add("circle", {cx:120, cy:120, r, fill:"none", stroke:"#000", "stroke-opacity":0.32, "stroke-width":1.4});
    add("circle", {cx:120, cy:120, r:r+1, fill:"none", stroke:"#fff", "stroke-opacity":0.17, "stroke-width":0.7});
  }
  for (let angle=0; angle<360; angle+=60) {
    add("path", {d:"M114 86 L111 20 Q120 16 129 20 L126 86 Z", transform:`rotate(${angle + 30} 120 120)`, fill:"#262a30", stroke:"#111318", "stroke-width":2});
    add("path", {d:"M116 74 L113 23", transform:`rotate(${angle + 30} 120 120)`, fill:"none", stroke:"#9ba1aa", "stroke-opacity":0.36, "stroke-width":1.5});
  }
  add("circle", {cx:120, cy:120, r:38, fill:"#252a30", stroke:"#868c95", "stroke-width":2});
  add("circle", {cx:120, cy:120, r:33, fill:"none", stroke:"#c8cdd4", "stroke-opacity":0.3, "stroke-width":2});
  add("circle", {cx:120, cy:120, r:30, fill:"#0b0e13", stroke:"#090a0c", "stroke-width":2});
  add("path", {d:"M96 108 A27 27 0 0 1 139 101", fill:"none", stroke:"#aeb7c3", "stroke-opacity":0.28, "stroke-width":2});
  add("path", {d:"M30 95 A94 94 0 0 1 210 95", fill:"none", stroke:"#fff", "stroke-opacity":0.16, "stroke-width":2});
  return svg;
}

function statusIcon(kind) {
  const ns = "http://www.w3.org/2000/svg", svg = document.createElementNS(ns, "svg");
  svg.setAttribute("viewBox", "0 0 24 24"); svg.setAttribute("class", "status-icon"); svg.setAttribute("aria-hidden", "true");
  const path = document.createElementNS(ns, "path");
  path.setAttribute("d", kind === "diff" ? "M12 3 2 21h20L12 3Zm0 6v5m0 3v1" : "m4 12 5 5L20 6");
  path.setAttribute("fill", "none"); path.setAttribute("stroke", "currentColor"); path.setAttribute("stroke-width", "2");
  path.setAttribute("stroke-linecap", "round"); path.setAttribute("stroke-linejoin", "round"); svg.appendChild(path); return svg;
}

function printerIcon() {
  const ns = "http://www.w3.org/2000/svg", svg = document.createElementNS(ns, "svg"), path = document.createElementNS(ns, "path");
  svg.setAttribute("viewBox", "0 0 24 24"); svg.setAttribute("class", "status-icon"); svg.setAttribute("aria-hidden", "true");
  path.setAttribute("d", "M6 8V3h12v5M6 17H4V9h16v8h-2M6 14h12v7H6zM17 11h1");
  path.setAttribute("fill", "none"); path.setAttribute("stroke", "currentColor"); path.setAttribute("stroke-width", "1.8"); svg.appendChild(path); return svg;
}

function buildSlotCard(state, slots, sid) {
  const mapped = (state.spoolman_config?.slot_mappings || {})[sid];
  const spool = findSpool(mapped), comparison = slotComparison(state, sid, spool, mapped);
  const actual = reportedSlot(state, sid);
  const empty = actual?.present === false;
  const color = spool ? spoolColor(spool, "") : (!mapped && actual?.present === true ? normalizeColor(actual.color, "") : "");
  const card = el("button", {class: "bay" + (sid === selectedSlot ? " is-selected" : ""), attrs: {type:"button", "aria-pressed": String(sid === selectedSlot)}, on: {click: () => { selectedSlot = sid; selectionChosen = true; render(latestState); const detail = $("slotDetail"); detail?.focus({preventScroll:true}); detail?.scrollIntoView({block:"nearest"}); }} });
  card.dataset.slot = sid;
  card.appendChild(el("span", {class:"bay-id", text:sid}));
  if (reportedActiveSlot(state) === sid) card.appendChild(el("span", {class:"bay-active", text:"Active"}));
  const reel = makeReel(color, empty || !color);
  if (!empty && !color) reel.classList.add("reel-unknown");
  card.appendChild(reel);
  if (empty && !mapped) card.appendChild(el("span", {class:"bay-empty", text:"Empty"}));
  else {
    const facts = el("span", {class:"bay-facts"});
    for (const [label, value] of [["Material", spool ? spoolMaterial(spool) : (actual?.present === true ? actual.material || "—" : "—")], ["Spool ID", mapped ? `#${mapped}` : "—"], ["Remaining", spoolRemainingWeight(spool) != null ? fmtG(spoolRemainingWeight(spool)) : "—"]]) {
      facts.appendChild(el("span", {class:"bay-fact"}, [el("span", {text:label}), el("strong", {text:value})]));
    }
    if (spool && spoolRemainingWeight(spool) != null && spoolRemainingWeight(spool) <= 150) facts.classList.add("low-weight");
    const info = el("span", {class:"bay-info"}, [facts]);
    const badge = el("span", {class:`bay-status ${comparison.kind}`});
    if (comparison.kind === "match" || comparison.kind === "diff") badge.appendChild(statusIcon(comparison.kind));
    badge.appendChild(el("span", {text:comparison.label})); info.appendChild(badge);
    card.appendChild(info);
  }
  return card;
}

function sourceDescription(name, material, color) {
  const label = String(name || "").trim();
  const kind = String(material || "").trim();
  const upper = label.toUpperCase(), needle = kind.toUpperCase();
  let present = false;
  if (needle && needle !== "—") {
    let pos = upper.indexOf(needle);
    while (pos !== -1) {
      const before = pos === 0 || !/[A-Z0-9-]/.test(upper[pos - 1]);
      const end = pos + needle.length;
      const after = end === upper.length || !/[A-Z0-9-]/.test(upper[end]);
      if (before && after) { present = true; break; }
      pos = upper.indexOf(needle, pos + 1);
    }
  }
  return [label, present || kind === "—" ? "" : kind, color].filter(Boolean).join(" · ");
}

function printerVendorDetails(state, sid) {
  const actual = reportedSlot(state, sid);
  const reported = actual?.vendor || actual?.manufacturer || "";
  const local = state.slots?.[sid]?.manufacturer || state.slots?.[sid]?.vendor || "";
  return {reported, localReference: reported ? "" : local};
}

function renderSlotDetail(state, slots) {
  const detail = $("slotDetail"); if (!detail || !selectedSlot) return;
  const sid = selectedSlot, mapped = (state.spoolman_config?.slot_mappings || {})[sid], spool = findSpool(mapped);
  const actual = reportedSlot(state, sid);
  const comparison = slotComparison(state, sid, spool, mapped), meta = slotMeta(state, slots, sid);
  const vendor = printerVendorDetails(state, sid);
  detail.innerHTML = ""; detail.tabIndex = -1;
  const sources = el("div", {class:"detail-sources"}, [el("strong", {class:`detail-status ${comparison.kind}`, text:comparison.label})]);
  for (const [label, color, text] of [
    ["Spoolman", spool ? spoolColor(spool, "") : "", spool ? sourceDescription(spoolDisplayName(spool), spoolMaterial(spool), spoolColor(spool, "") || "color unknown") : mapped ? `Spool #${mapped} unavailable` : "No spool mapped"],
    ["Printer (reported)", actual?.color, actual?.present === false ? "Empty" : actual?.present === true ? sourceDescription([vendor.reported, actual.name].filter(Boolean).join(" "), actual.material, actual.color) || "Details unavailable" : "Unavailable"]
  ]) {
    const swatch = el("span", {class:"detail-swatch"}); if (normalizeColor(color, "")) swatch.style.background = normalizeColor(color, "");
    sources.appendChild(el("div", {class:"detail-source"}, [swatch, el("span", {class:"detail-source-label", text:label}), el("strong", {text})]));
  }
  if (vendor.localReference) sources.appendChild(el("div", {class:"detail-source-label", text:`Local manufacturer reference: ${vendor.localReference}`}));
  const facts = el("div", {class:"detail-facts"});
  for (const [label, value] of [["Material", spool ? spoolMaterial(spool) : "—"], ["Spool ID", mapped ? "#" + mapped : "—"], ["Remaining", spool ? spoolWeightText(spool) : "—"]]) {
    facts.appendChild(el("div", {class:"detail-fact"}, [el("span", {text:label}), el("strong", {text:value})]));
  }
  const actions = el("div", {class:"detail-actions"});
  if (mapped) actions.appendChild(el("button", {class:"btn detail-primary", attrs:{type:"button", "data-action":"configure"}, on:{click:()=>openCfsMaterial(sid, Number(mapped), true)}}, [printerIcon(), el("span", {text:"Preview printer change"})]));
  actions.appendChild(el("button", {class:mapped ? "btn btn-secondary" : "btn", text:mapped ? "Change spool" : "Map spool", attrs:{type:"button", "data-action":"map"}, on:{click:()=>openSpoolmanPicker(sid)}}));
  if (mapped) actions.appendChild(el("button", {class:"btn btn-secondary", text:"Unmap", attrs:{type:"button", "data-action":"unmap"}, on:{click:async()=>{await postJson("/api/ui/spoolman/mapping", {slot:sid, spool_id:null}); await tick();}}}));
  actions.appendChild(el("button", {class:"btn btn-ghost", text:"Local weight", attrs:{type:"button", "data-action":"weight"}, on:{click:()=>openSpoolModal(sid, meta)}}));
  detail.appendChild(el("div", {class:"detail-id", text:sid})); detail.appendChild(sources); detail.appendChild(facts); detail.appendChild(actions);
}

function renderLatestPrint() {
  const node = $("latestPrint"); if (!node) return;
  node.innerHTML = "";
  const audits = Array.isArray(latestAuditPayload.audits) ? latestAuditPayload.audits : [];
  const audit = audits.find(a => a.completed_at);
  node.appendChild(el("strong", {text:"Last print"}));
  if (!audit) { node.appendChild(el("span", {text:auditLoadError ? "Print audit unavailable" : "No completed print audit"})); return; }
  node.appendChild(el("span", {text:audit.filename || "(unnamed print)"}));
  node.appendChild(el("span", {text:`Result: ${auditVerdictKind(audit.verdict).label}`}));
  node.appendChild(el("span", {text:fmtDateTime(audit.completed_at)}));
  node.appendChild(el("button", {class:"btn btn-secondary btn-mini", text:"View audit", attrs:{type:"button"}, on:{click:()=>openAuditModal(audit.audit_id)}}));
}

let cfsEditorGeneration = 0;
let invalidateCfsPreview = null;
/* Printer metadata is applied only after a fresh, single-use preview. */
async function openCfsMaterial(slot, spoolId, requestPreview = false) {
  const modal = $("cfsMaterialModal"), profile = $("cfsMaterialProfile");
  const status = $("cfsMaterialStatus"), preview = $("cfsMaterialPreview"), apply = $("cfsMaterialApply");
  const save = $("cfsMaterialSaveProfile"), previewButton = $("cfsMaterialPreviewButton");
  let token = null, revision = 0, busy = true, previewInFlight = false, ready = false, previewAvailable = false, expiryTimer = null, deadline = 0;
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
  invalidateCfsPreview = () => {
    if (!active()) return;
    revision++;
    clearPreview();
    if (!busy || previewInFlight) status.textContent = "Dashboard state unavailable. Preview again after reconnection.";
  };
  const close = () => { clearPreview(); modal.hidden = true; cfsEditorGeneration++; invalidateCfsPreview = null; };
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
    previewAvailable = !data.reason;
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
      if (!stateAvailable) { clearPreview(); status.textContent = "Dashboard state unavailable. Wait for reconnection before previewing."; return; }
      clearPreview(); busy = true; previewInFlight = true; updateControls(); status.textContent = "Checking printer and spool…";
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
      finally { if (active()) { busy = false; previewInFlight = false; updateControls(); } }
    };
    apply.onclick = async () => {
      if (!active() || busy || !token) return;
      if (!stateAvailable) { clearPreview(); status.textContent = "Dashboard state unavailable. Preview again after reconnection."; return; }
      if (Date.now() >= deadline) { clearPreview(); status.textContent = "Preview expired. Preview again."; return; }
      const selected = token; clearPreview(); busy = true; updateControls(); status.textContent = "Applying and checking readback…";
      try { const result = (await postJson("/api/ui/cfs-materials/apply", { token: selected })).result; if (active()) status.textContent = result.message; }
      catch (err) { if (active()) status.textContent = `Could not confirm printer change: ${err.message}`; }
      finally { if (active()) { busy = false; updateControls(); } }
    };
  } catch (err) { if (active()) status.textContent = `Could not load editor: ${err.message}`; }
  finally { if (active()) { busy = false; updateControls(); } }
  if (active() && requestPreview && stateAvailable && previewAvailable && latestState?.printer_config?.cfs_material_writes === true && !latestState?.job_track_name && ready && profile.value && previewButton.onclick) await previewButton.onclick();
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

function settingsConfigKey(state) {
  const p = state?.printer_config, s = state?.spoolman_config;
  if (!p || !s || typeof p !== "object" || typeof s !== "object" || Array.isArray(p) || Array.isArray(s)
      || typeof p.moonraker_url !== "string" || typeof s.url !== "string"
      || !Number.isFinite(p.poll_interval_sec) || !Number.isFinite(p.filament_diameter_mm)
      || typeof p.cfs_autosync !== "boolean" || typeof p.cfs_material_writes !== "boolean"
      || typeof s.enabled !== "boolean" || typeof s.dry_run !== "boolean" || typeof s.auto_fix !== "boolean"
      || !["live", "post_print"].includes(s.sync_mode) || !Number.isFinite(s.live_min_delta_mm)) return null;
  return JSON.stringify([p.moonraker_url, p.poll_interval_sec, p.filament_diameter_mm, p.cfs_autosync, p.cfs_material_writes,
    s.url, s.enabled, s.dry_run, s.auto_fix, s.sync_mode, s.live_min_delta_mm]);
}
function settingsFormKey() {
  return JSON.stringify([$("settingsMoonrakerUrl").value, $("settingsPollInterval").value, $("settingsFilamentDiameter").value,
    $("settingsCfsAutosync").checked, $("settingsCfsMaterialWrites").checked, $("settingsSpoolmanUrl").value,
    $("settingsSpoolmanEnabled").checked, $("settingsSpoolmanDryRun").checked, $("settingsSpoolmanAutoFix").checked,
    $("settingsSpoolmanMode").value, $("settingsSpoolmanLiveDelta").value, $("settingsDebugMode").checked]);
}
function populateSettings(state) {
  const cfg = state.printer_config, scfg = state.spoolman_config;
  $("settingsMoonrakerUrl").value = cfg.moonraker_url || "";
  $("settingsPollInterval").value = cfg.poll_interval_sec ?? 5;
  $("settingsFilamentDiameter").value = cfg.filament_diameter_mm ?? 1.75;
  $("settingsCfsAutosync").checked = cfg.cfs_autosync === true;
  $("settingsCfsMaterialWrites").checked = cfg.cfs_material_writes === true;
  $("settingsDebugMode").checked = isDebugMode();
  $("settingsSpoolmanUrl").value = scfg.url || "";
  $("settingsSpoolmanEnabled").checked = scfg.enabled === true;
  $("settingsSpoolmanDryRun").checked = scfg.dry_run !== false;
  $("settingsSpoolmanAutoFix").checked = scfg.auto_fix === true;
  $("settingsSpoolmanMode").value = scfg.sync_mode === "live" ? "live" : "post_print";
  $("settingsSpoolmanLiveDelta").value = scfg.live_min_delta_mm || 100;
  settingsBaseline = settingsConfigKey(state); settingsStale = false;
  settingsInitialValues = settingsFormKey(); applyDebugVisibility();
}
function settingsCanSubmit() {
  return stateAvailable && !settingsBusy && settingsBaseline !== null && !settingsStale && settingsConfigKey(latestState) === settingsBaseline;
}
function syncOpenSettings() {
  if (!settingsModalOpen) return;
  if (settingsBusy) {
    $("settingsSave").disabled = true; $("settingsSpoolmanTest").disabled = true; $("settingsReload").hidden = true;
    for (const id of ["settingsMoonrakerUrl", "settingsPollInterval", "settingsFilamentDiameter", "settingsCfsAutosync", "settingsCfsMaterialWrites", "settingsSpoolmanUrl", "settingsSpoolmanEnabled", "settingsSpoolmanDryRun", "settingsSpoolmanAutoFix", "settingsSpoolmanMode", "settingsSpoolmanLiveDelta", "settingsDebugMode"]) $(id).disabled = true;
    return;
  }
  $("settingsDebugMode").disabled = false;
  const key = stateAvailable ? settingsConfigKey(latestState) : null;
  if (key && settingsBaseline === null) populateSettings(latestState);
  else if (key && key !== settingsBaseline) {
    if (settingsFormKey() === settingsInitialValues) populateSettings(latestState);
    else settingsStale = true;
  }
  const allowed = settingsCanSubmit();
  for (const id of ["settingsMoonrakerUrl", "settingsPollInterval", "settingsFilamentDiameter", "settingsCfsAutosync", "settingsCfsMaterialWrites", "settingsSpoolmanUrl", "settingsSpoolmanEnabled", "settingsSpoolmanDryRun", "settingsSpoolmanAutoFix", "settingsSpoolmanMode", "settingsSpoolmanLiveDelta"]) $(id).disabled = settingsBaseline === null;
  $("settingsSave").disabled = !allowed; $("settingsSpoolmanTest").disabled = !allowed;
  $("settingsReload").hidden = !settingsStale || !key;
  if (!key) $("settingsStatus").textContent = "Settings unavailable until the dashboard reconnects.";
  else if (settingsStale) $("settingsStatus").textContent = "Settings changed while this form was open. Reload to avoid overwriting them.";
  else if (allowed && /Settings unavailable|Settings changed while/.test($("settingsStatus").textContent)) $("settingsStatus").textContent = "";
}
function openSettingsModal() {
  if (settingsBusy) return;
  settingsModalOpen = true; settingsGeneration++;
  settingsBaseline = null; settingsInitialValues = null; settingsStale = false;
  $("settingsStatus").textContent = ""; $("settingsSpoolmanTestStatus").textContent = "";
  $("settingsModal").hidden = false;
  syncOpenSettings();
}
function closeSettingsModal() {
  if (settingsBusy) { $("settingsStatus").textContent = "Wait for the settings request to finish."; return; }
  settingsModalOpen = false; settingsGeneration++;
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
  $("settingsDebugMode").addEventListener("change", applyDebugVisibility);
  $("settingsReload").onclick = () => { if (stateAvailable && settingsConfigKey(latestState)) { populateSettings(latestState); syncOpenSettings(); $("settingsStatus").textContent = "Settings reloaded."; } };

  $("settingsSpoolmanTest").onclick = async () => {
    const status = $("settingsSpoolmanTestStatus");
    if (!settingsCanSubmit()) { syncOpenSettings(); return; }
    const baselineState = latestState, generation = settingsGeneration;
    let configSaved = false, refreshed = false;
    settingsBusy = true; syncOpenSettings(); status.textContent = "Testing…";
    try {
      // Save URL first so the backend tests the URL in the input.
      const testedUrl = $("settingsSpoolmanUrl").value.trim().replace(/\/+$/, "");
      await postJson("/api/ui/spoolman/config", { url: testedUrl });
      configSaved = true;
      if (generation !== settingsGeneration) return;
      settingsBaseline = settingsConfigKey({...baselineState, spoolman_config: {...baselineState.spoolman_config, url: testedUrl}});
      await postJson("/api/ui/spoolman/test", {});
      await loadSpoolmanSpools(true).catch(() => []);
      await tick(); refreshed = true;
      if (generation !== settingsGeneration) return;
      const ok = latestState?.spoolman_status?.connected;
      status.textContent = ok ? "Reachable." : "Not reachable.";
    } catch (err) {
      if (generation === settingsGeneration) status.textContent = "Failed: " + (err?.message || String(err));
    } finally {
      if (configSaved && !refreshed) await tick();
      settingsBusy = false; syncOpenSettings();
    }
  };

  $("settingsSave").onclick = async () => {
    const status = $("settingsStatus");
    if (!settingsCanSubmit()) { syncOpenSettings(); return; }
    const generation = settingsGeneration;
    settingsBusy = true; syncOpenSettings(); status.textContent = "Saving…";
    try {
      const debugOn = $("settingsDebugMode").checked;
      setDebugMode(debugOn);
      const baselineState = latestState;
      const printerPayload = {
        moonraker_url:        ($("settingsMoonrakerUrl").value || "").trim().replace(/\/+$/, ""),
        poll_interval_sec:    Number($("settingsPollInterval").value || 5),
        filament_diameter_mm: Number($("settingsFilamentDiameter").value || 1.75),
        cfs_autosync:         Boolean($("settingsCfsAutosync").checked),
        cfs_material_writes: Boolean($("settingsCfsMaterialWrites").checked),
      };
      const expectedPrinterKey = settingsConfigKey({...baselineState, printer_config: {...baselineState.printer_config, ...printerPayload}});
      await postJson("/api/ui/printer/config", printerPayload);
      if (generation !== settingsGeneration) { await tick(); return; }
      const observedKey = settingsConfigKey(latestState);
      if (!stateAvailable || (observedKey !== settingsBaseline && observedKey !== expectedPrinterKey)) throw new Error("Dashboard state changed; reload settings before saving the remaining changes.");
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
      if (generation !== settingsGeneration) { await tick(); return; }
      status.textContent = "Saved.";
      settingsBaseline = null; settingsInitialValues = null; settingsStale = false;
      await tick();
    } catch (err) {
      if (generation === settingsGeneration) status.textContent = "Could not save: " + (err?.message || String(err));
    } finally { settingsBusy = false; syncOpenSettings(); }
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
  const active = reportedActiveSlot(state);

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

function printerBadgeText(state) {
  const track = String(state.job_track_last_state || "").toLowerCase();
  if (track === "printing" || track === "paused") return track;
  if (state.job_track_name) return "tracking";
  if (track === "standby") return "idle";
  return "connected";
}

function jobPresentation(state) {
  const track = String(state.job_track_last_state || "").toLowerCase();
  const job = state.job_track_name || ((track === "printing" || track === "paused") ? state.current_job : "") || "";
  const visible = Boolean(job) || track === "printing" || track === "paused";
  const current = state.spoolman_config || {}, frozen = state.job_track_start_config || current;
  let mode = "Sync disabled";
  if (current.enabled === true && frozen.enabled === true) {
    if (current.dry_run !== false || frozen.dry_run !== false) mode = "Dry run";
    else if (!state.job_track_start_config) mode = current.sync_mode === "live" ? "Configured live sync" : "Configured post-print sync";
    else mode = frozen.sync_mode === "live" ? "Live sync" : "Will sync after print";
  }
  return {track, job, visible, mode};
}

function trackedUsage(state) {
  return Object.entries(state.job_track_slot_mm || {}).filter(([, amount]) => Number(amount) > 0).map(([sid, amount]) => {
    const grams = state.job_track_slot_g?.[sid];
    return `${sid}: ${fmtMm(amount)}${typeof grams === "number" && Number.isFinite(grams) && grams >= 0 ? ` · ${fmtG(grams)}` : ""}`;
  }).join(" · ");
}

function renderActiveJob(state, slots, connectedBoxes) {
  const body = $("jobBody"), meta = $("jobMeta"); if (!body) return;
  body.innerHTML = "";
  const {track, job, visible, mode} = jobPresentation(state);
  const active = reportedActiveSlot(state);
  const panel = body.closest(".panel-job");
  if (!visible) {
    if (panel) panel.hidden = true;
    if (meta) meta.textContent = "Idle";
    body.appendChild(el("span", {class:"job-empty", text:"No active print"})); return;
  }
  if (panel) panel.hidden = false;
  if (meta) meta.textContent = track === "paused" ? "Paused" : track === "printing" ? "Printing" : "Finalizing";
  const mapped = active && state.spoolman_config?.slot_mappings?.[active];
  const used = active && state.job_track_slot_mm?.[active];
  const tracked = trackedUsage(state);
  body.appendChild(el("div", {class:"job-summary"}, [el("strong", {text:job || "(unnamed print)"}),
    el("span", {text:active ? `Active slot ${active}${mapped ? ` · spool #${mapped}` : " · unmapped"}` : state.cfs_active_slot ? `Active slot ${state.cfs_active_slot} · printer unavailable` : "Active slot unknown"}),
    el("span", {text:tracked ? `Tracked ${tracked}` : used != null ? `${fmtMm(used)} tracked` : "Usage unavailable"}), el("span", {text:mode})]));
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
    printerOk ? printerBadgeText(state) : ("offline" + (printerErr ? " · " + printerErr : "")));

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
  for (const [sid, mapped] of Object.entries(scfg.slot_mappings || {})) {
    if (mapped && /^[1-4][A-D]$/.test(sid) && !connectedBoxes.includes(sid[0])) connectedBoxes.push(sid[0]);
  }
  if (selectedSlot && !connectedBoxes.includes(selectedSlot[0])) connectedBoxes.push(selectedSlot[0]);
  connectedBoxes.sort();

  ensureSpoolmanSpoolsLoadedForPanel(scfg);

  const cfsMetaNode = $("cfsMeta");
  if (cfsMetaNode) {
    const mappings = scfg.slot_mappings || {};
    const slotIds = buildSlotIds(connectedBoxes);
    const mappedCount = slotIds.filter((sid) => Number(mappings[sid] || 0) > 0).length;
    const candidate = connectedBoxes.length === 1 ? slots?._boxes?.[connectedBoxes[0]] : null;
    const bi = candidate?.connected === false ? null : candidate;
    const climate = [typeof bi?.temperature_c === "number" ? `${Math.round(bi.temperature_c)}°C` : "", typeof bi?.humidity_pct === "number" ? `${Math.round(bi.humidity_pct)}% RH` : ""].filter(Boolean);
    cfsMetaNode.textContent = [`${mappedCount}/${slotIds.length} mapped`, ...climate].join(" · ");
  }

  const grid = $("cfsGrid");
  const selectedIds = buildSlotIds(connectedBoxes);
  if (!selectionChosen && spoolmanSpoolsLoadedAt) {
    const preferred = selectedIds.find(sid => slotComparison(state, sid, findSpool(scfg.slot_mappings?.[sid]), scfg.slot_mappings?.[sid]).kind === "diff");
    selectedSlot = preferred || selectedSlot || selectedIds[0] || null;
    selectionChosen = true;
  }
  if (!selectedSlot || !selectedIds.includes(selectedSlot)) selectedSlot = selectedIds[0] || null;
  const focusedSlot = document.activeElement?.dataset?.slot;
  const focusedAction = $("slotDetail")?.contains(document.activeElement) ? document.activeElement?.dataset?.action : null;
  if (grid) {
    grid.innerHTML = "";
    const boxesInfo = (slots && slots._boxes) ? slots._boxes : {};
    for (const boxNum of connectedBoxes) {
      const boxInfo = boxesInfo[boxNum] || {};
      const bi = boxInfo.connected === false ? {} : boxInfo;
      const env = el("div", { class: "cfs-box-env" });
      if (typeof bi.temperature_c === "number") env.appendChild(el("span", { class: "env", text: `${Math.round(bi.temperature_c)}°C` }));
      if (typeof bi.humidity_pct  === "number") env.appendChild(el("span", { class: "env", text: `${Math.round(bi.humidity_pct)}% RH` }));

      const head = el("div", { class: "cfs-box-head" + (connectedBoxes.length === 1 ? " single-box" : "") }, [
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

  if (focusedSlot && grid) grid.querySelector(`[data-slot="${focusedSlot}"]`)?.focus({preventScroll:true});
  renderSlotDetail(state, slots);
  if (focusedAction) {
    const detail = $("slotDetail"), action = detail?.querySelector(`[data-action="${focusedAction}"]`);
    (action || detail)?.focus({preventScroll:true});
  }
  renderLatestPrint();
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
      auditLoadError = false;
      latestAuditPayload = auditPayload.result || auditPayload;
      renderPrintAudits(latestState || {});
      renderLatestPrint();
    },
    () => { auditLoadError = true; latestAuditPayload = {audits: [], legacy_records: []}; renderAuditUnavailable(); renderLatestPrint(); },
  );
  try {
    const statePayload = await getJson("/api/ui/state");
    stateAvailable = true;
    $("stateError").hidden = true; $("historyStale").hidden = true;
    const prints = $("navPrints").getAttribute("aria-current") === "page";
    $("slotsView").hidden = prints; $("printsView").hidden = !prints;
    render(statePayload.result || statePayload);
    lastHistoryState = latestState;
    syncOpenSettings();
  } catch {
    stateAvailable = false; latestState = null;
    invalidateCfsPreview?.();
    spoolmanSpools = []; spoolmanSpoolsLoadedAt = 0;
    $("stateError").hidden = false; $("slotsView").hidden = true;
    $("printsView").hidden = $("navPrints").getAttribute("aria-current") !== "page";
    $("historyStale").hidden = false;
    $("historyStale").textContent = lastHistoryState ? "Slot and Moonraker history is from the last successful dashboard refresh." : "Slot and Moonraker history is unavailable until the dashboard reconnects.";
    const clear = $("clearAccountingBtn"); if (clear) { clear.disabled = true; clear.title = "Dashboard state unavailable"; }
    syncOpenSettings();
    setCStat("printerBadge", "warn", "—");
    setCStat("cfsBadge", "warn", "—");
    setCStat("spoolmanBadge", "warn", "—");
  }
  await auditPromise;
}

let refreshTimer = null;
let refreshMs = Number(localStorage.getItem("refreshMs") || 10000);
if (!Number.isFinite(refreshMs) || refreshMs < 2000) refreshMs = 10000;
let userRefreshPaused = localStorage.getItem("refreshPaused") === "1";
let refreshPaused = userRefreshPaused;

function applyRefreshTimer() {
  if (refreshTimer) clearInterval(refreshTimer);
  refreshTimer = null;
  if (!refreshPaused) refreshTimer = setInterval(tick, refreshMs);
  const sel = $("refreshSelect");
  const btn = $("refreshToggle");
  const notice = $("refreshPausedNotice");
  if (notice) notice.hidden = !userRefreshPaused;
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
      userRefreshPaused = !userRefreshPaused;
      refreshPaused = userRefreshPaused;
      localStorage.setItem("refreshPaused", userRefreshPaused ? "1" : "0");
      if (!refreshPaused) tick();
      applyRefreshTimer();
    };
  }
  const notice = $("refreshPausedNotice");
  if (notice) notice.onclick = () => { if (userRefreshPaused) btn?.click(); };
  applyRefreshTimer();
}

/* ---------- misc init ---------- */

function initClearAccounting() {
  const btn = $("clearAccountingBtn");
  if (!btn) return;
  btn.onclick = async () => {
    if (!isDebugMode() || !stateAvailable) return;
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
  applyTheme(saved || "dark");
  if (!btn) return;
  btn.onclick = () => {
    const isDark = !document.documentElement.classList.contains("light");
    const next = isDark ? "light" : "dark";
    localStorage.setItem("theme", next);
    applyTheme(next);
  };
}

function boot() {
  const refresh = document.querySelector(".refresh-ctl"), refreshTarget = $("settingsRefreshControls");
  if (refresh && refreshTarget) refreshTarget.appendChild(refresh);
  const selectView = (prints) => {
    $("slotsView").hidden = !stateAvailable || prints; $("printsView").hidden = !prints;
    for (const [id, selected] of [["navSlots", !prints], ["navPrints", prints]]) {
      $(id).classList.toggle("is-selected", selected);
      if (selected) $(id).setAttribute("aria-current", "page"); else $(id).removeAttribute("aria-current");
    }
  };
  $("navSlots").onclick = () => selectView(false);
  $("navPrints").onclick = () => selectView(true);
  $("navSettings").onclick = () => openSettingsModal();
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
