const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
function element() { const classes = new Set(); return {attrs:{}, children:[], dataset:{}, style:{}, classList:{add(x){classes.add(x)},remove(x){classes.delete(x)},toggle(){},contains(x){return classes.has(x)}}, setAttribute(k,v){this.attrs[k]=v}, appendChild(x){this.children.push(x)}, addEventListener(){}}; }
const sandbox = {console, localStorage:{getItem:()=>null}, document:{readyState:'loading',createElement:element,createElementNS:element}, window:{addEventListener(){}}};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync('static/app.js','utf8'), sandbox);
const spool = {filament:{material:'PLA',color_hex:'FFD10E'}};
const state = {cfs_connected:true,cfs_slots:{'1B':{present:true,material:'PLA',color:'#000000'}}};
assert.equal(sandbox.slotComparison(state,'1B',spool,6).label, 'Color differs');
state.cfs_slots['1B'].color = '#ffd10e';
assert.equal(sandbox.slotComparison(state,'1B',spool,6).label, 'Matches');
state.cfs_connected = false;
assert.equal(sandbox.slotComparison(state,'1B',spool,6).label, 'Printer unknown');
state.cfs_connected = true; state.cfs_slots['1B'].present = false;
assert.equal(sandbox.slotComparison(state,'1B',spool,6).label, 'Slot empty · mapped');
state.cfs_slots['1B'] = {present:true,material:'PLA'};
assert.equal(sandbox.slotComparison(state,'1B',spool,6).label, 'Comparison unavailable');
const reel = sandbox.makeReel('#000000',false), empty = sandbox.makeReel('',true);
assert.ok(reel.children.length > 30);
assert.equal(empty.children.filter(n => n.attrs.class === 'reel-empty-spoke').length, 6);
const css = fs.readFileSync('static/style.css','utf8');
assert.match(css, /\.cfs-slots\s*\{\s*grid-template-columns:repeat\(4/);
assert.match(css, /\.cfs-slots\s*\{\s*grid-template-columns:repeat\(2/);
assert.match(css, /\[hidden\]\s*\{\s*display:none\s*!important/);

const idle = sandbox.jobPresentation({current_job:'finished.gcode',spoolman_config:{enabled:true,dry_run:false}});
assert.equal(idle.visible, false);
assert.equal(sandbox.jobPresentation({job_track_name:'x',job_track_last_state:'paused',spoolman_config:{enabled:false}}).mode, 'Sync disabled');
assert.equal(sandbox.jobPresentation({job_track_name:'x',spoolman_config:{enabled:true,dry_run:true,sync_mode:'live'}}).mode, 'Dry run');
assert.equal(sandbox.jobPresentation({job_track_name:'x',spoolman_config:{enabled:true,dry_run:false,sync_mode:'post_print'}}).mode, 'Configured post-print sync');
assert.equal(sandbox.jobPresentation({job_track_name:'x',spoolman_config:{enabled:true,dry_run:false,sync_mode:'live'},job_track_start_config:{enabled:true,dry_run:false,sync_mode:'post_print'}}).mode, 'Will sync after print');

assert.equal(sandbox.printerBadgeText({job_track_last_state:'printing'}), 'printing');
assert.equal(sandbox.printerBadgeText({job_track_last_state:'paused'}), 'paused');
assert.equal(sandbox.printerBadgeText({job_track_last_state:''}), 'connected');
assert.equal(sandbox.printerBadgeText({job_track_last_state:'standby'}), 'idle');

assert.equal(sandbox.sourceDescription('Generic PLA', 'PLA', '#FFD10E'), 'Generic PLA · #FFD10E');
assert.equal(sandbox.sourceDescription('Hyper PLA-CF', 'PLA-CF', '#000000'), 'Hyper PLA-CF · #000000');
assert.equal(sandbox.sourceDescription('Generic PLA-CF', 'PLA', '#000000'), 'Generic PLA-CF · PLA · #000000');
assert.equal(sandbox.sourceDescription('Generic PETG', 'PLA', '#FFFFFF'), 'Generic PETG · PLA · #FFFFFF');
assert.ok(reel.children.some(n => n.attrs.d && n.attrs.d.startsWith('M114 86')));

// Mapped reels use the inventory color even when the printer disagrees.
const loaded = {id:6, remaining_weight:34, filament:{material:'PLA',color_hex:'aabbcc'}};
sandbox.findSpool = id => Number(id) === 6 ? loaded : null;
const cardState = {cfs_connected:true,cfs_slots:{'1B':{present:true,material:'PLA',color:'#112233'}},spoolman_config:{slot_mappings:{'1B':6}}};
function facts(card) { return card.children.find(n => n.className === 'bay-info'); }
function rowValues(info) { return info.children[0].children.map(row => row.children.map(child => child.textContent)); }
const card = () => sandbox.buildSlotCard(cardState, cardState.cfs_slots, '1B');
function reelFill(bay) {
  const reel = bay.children.find(n => n.attrs.class === 'reel');
  return reel.children.find(n => n.attrs.r === '99')?.attrs.fill;
}
const info = facts(card());
assert.equal(reelFill(card()), '#AABBCC');
assert.deepEqual(rowValues(info), [['Material','PLA'],['Spool ID','#6'],['Remaining','34.0 g']]);
assert.equal(info.children[1].className, 'bay-status diff');
assert.equal(info.children[0].classList.contains('low-weight'), true);
loaded.filament.color_hex = null;
assert.equal(reelFill(card()), undefined);
cardState.spoolman_config.slot_mappings['1B'] = null;
assert.equal(reelFill(card()), '#112233');
cardState.spoolman_config.slot_mappings['1B'] = 999;
assert.equal(reelFill(card()), undefined);
assert.match(css, /\.bay-info\s*\{[^}]*flex-direction:column[^}]*width:100%/);
assert.match(css, /\.bay-facts\s*\{[^}]*width:100%/);
assert.doesNotMatch(css, /\.bay-info\s*\{[^}]*align-items:flex-start;\s*gap:8px/);
