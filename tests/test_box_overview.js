const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
function element() { return {attrs:{}, children:[], style:{}, classList:{add(){},remove(){},toggle(){}}, setAttribute(k,v){this.attrs[k]=v}, appendChild(x){this.children.push(x)}, addEventListener(){}}; }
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
