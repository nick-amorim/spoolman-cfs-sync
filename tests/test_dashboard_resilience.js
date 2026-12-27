const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const nodes = new Map();
function node(id) {
  if (!nodes.has(id)) {
    let value = '';
    nodes.set(id, { id, hidden:false, disabled:false, checked:false, textContent:'', innerHTML:'', children:[], dataset:{}, style:{},
      get value(){ return value; }, set value(v){ value = String(v); },
      classList:{add(){}, remove(){}, toggle(){}}, addEventListener(){}, setAttribute(){}, getAttribute(){return null},
      appendChild(n){this.children.push(n);}, click(){return this.onclick?.();} });
  }
  return nodes.get(id);
}
const store = {refreshPaused:'1'};
const sandbox = {console, setInterval:()=>1, clearInterval(){}, setTimeout(){return 1}, clearTimeout(){},
  localStorage:{getItem:k=>store[k]||null,setItem:(k,v)=>{store[k]=v;}},
  document:{readyState:'loading',getElementById:node,createElement:()=>node(Symbol()),createElementNS:()=>node(Symbol()),createTextNode:t=>t},
  window:{addEventListener(){}}, confirm:()=>true};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync('static/app.js','utf8'), sandbox);
const base = {printer_config:{moonraker_url:'http://printer',poll_interval_sec:5,filament_diameter_mm:1.75,cfs_autosync:false,cfs_material_writes:false},
  spoolman_config:{url:'http://spool',enabled:true,dry_run:true,auto_fix:false,sync_mode:'post_print',live_min_delta_mm:100},spoolman_status:{connected:true}};
sandbox.base = base;
(async () => {
  sandbox.initSettings();
  let calls = [];
  sandbox.postJson = async (url, payload) => {calls.push({url,payload}); return {result:{}};};
  vm.runInContext('stateAvailable=false; latestState=null', sandbox);
  sandbox.openSettingsModal();
  assert.equal(node('settingsSave').disabled,true);
  assert.equal(node('settingsSpoolmanTest').disabled,true);
  assert.equal(node('settingsMoonrakerUrl').disabled,true);
  await node('settingsSave').onclick(); await node('settingsSpoolmanTest').onclick();
  assert.equal(calls.length,0);
  vm.runInContext('stateAvailable=true; latestState=JSON.parse(JSON.stringify(base)); syncOpenSettings()', sandbox);
  assert.equal(node('settingsMoonrakerUrl').value,'http://printer');
  node('settingsSpoolmanUrl').value = 'http://changed';
  node('settingsSpoolmanAutoFix').checked = true;
  vm.runInContext('stateAvailable=false; latestState=null; syncOpenSettings()', sandbox);
  assert.equal(node('settingsSave').disabled,true);
  vm.runInContext('stateAvailable=true; latestState=JSON.parse(JSON.stringify(base)); syncOpenSettings()', sandbox);
  assert.equal(node('settingsSpoolmanUrl').value,'http://changed');
  assert.equal(node('settingsSpoolmanAutoFix').checked,true);
  assert.equal(node('settingsSave').disabled,false);
  // The Test button persists the URL even if the subsequent health test fails.
  sandbox.postJson = async (url,payload) => {calls.push({url,payload}); if (url.endsWith('/test')) throw new Error('503'); return {result:{}};};
  sandbox.tick = async () => { vm.runInContext('latestState=JSON.parse(JSON.stringify(base)); latestState.spoolman_config.url="http://changed"; stateAvailable=true; syncOpenSettings()',sandbox); };
  await node('settingsSpoolmanTest').onclick();
  assert.equal(node('settingsSpoolmanUrl').value,'http://changed');
  assert.equal(node('settingsSpoolmanAutoFix').checked,true);
  assert.equal(node('settingsSave').disabled,false);
  assert.match(node('settingsSpoolmanTestStatus').textContent,/503/);
  // Poll reports our own printer update while its POST remains in flight.
  node('settingsPollInterval').value = 22;
  let finish; calls=[];
  sandbox.postJson = (url,payload) => { calls.push({url,payload}); if (url.endsWith('/printer/config')) return new Promise(r=>{finish=r}); return Promise.resolve({result:{}}); };
  const saving = node('settingsSave').onclick();
  sandbox.closeSettingsModal();
  assert.equal(node('settingsModal').hidden, false);
  assert.match(node('settingsStatus').textContent, /wait/i);
  vm.runInContext('latestState.printer_config.poll_interval_sec=22; syncOpenSettings()', sandbox);
  finish({result:{}}); await saving;
  assert.equal(calls.filter(c=>c.url.endsWith('/spoolman/config')).length,1);
  assert.equal(calls.find(c=>c.url.endsWith('/spoolman/config')).payload.auto_fix,true);
  // Real concurrent configuration changes remain blocked.
  sandbox.closeSettingsModal();
  vm.runInContext('latestState=JSON.parse(JSON.stringify(base)); stateAvailable=true', sandbox); sandbox.openSettingsModal();
  node('settingsSpoolmanUrl').value='http://my-edit';
  vm.runInContext('latestState.spoolman_config.url="http://other"; syncOpenSettings()', sandbox);
  assert.equal(node('settingsSave').disabled,true);
  assert.equal(node('settingsSpoolmanUrl').value,'http://my-edit');
  assert.equal(node('settingsReload').hidden,false);
  assert.equal(sandbox.settingsConfigKey({printer_config:{},spoolman_config:{}}),null);
  // Paused indicator follows persistent user choice, not temporary modal pauses.
  store.spoolmanCfsSyncDebugMode = '1';
  vm.runInContext('stateAvailable=false', sandbox);
  sandbox.initClearAccounting(); calls=[]; await node('clearAccountingBtn').onclick(); assert.equal(calls.length,0);
  sandbox.initRefreshControls(); assert.equal(node('refreshPausedNotice').hidden,false);
  vm.runInContext('userRefreshPaused=false; refreshPaused=true; applyRefreshTimer()',sandbox);
  assert.equal(node('refreshPausedNotice').hidden,true);
  vm.runInContext('userRefreshPaused=true; refreshPaused=true; applyRefreshTimer()',sandbox);
  assert.equal(node('refreshPausedNotice').hidden,false);
  assert.match(sandbox.trackedUsage({job_track_slot_mm:{'1B':2000},job_track_slot_g:{'1B':6.7}}),/1B: 2\.00 m · 6\.70 g/);
  assert.equal(sandbox.jobPresentation({job_track_last_state:'printing',current_job:'test.gcode'}).job,'test.gcode');
  assert.equal(sandbox.jobPresentation({job_track_last_state:'paused',current_job:'test.gcode'}).job,'test.gcode');
  assert.equal(sandbox.jobPresentation({job_track_last_state:'standby',current_job:'old.gcode'}).job,'');
  const disconnected = {cfs_connected:true,cfs_active_slot:'2A',cfs_slots:{_boxes:{'2':{connected:false}},'2A':{present:false,material:'PLA',color:'#000000'}},slots:{'2A':{manufacturer:'Local Vendor'}}};
  assert.equal(sandbox.reportedSlot(disconnected,'2A'),null);
  assert.equal(sandbox.reportedActiveSlot(disconnected),null);
  assert.equal(sandbox.slotComparison(disconnected,'2A',null,22).label,'Printer unknown');
  assert.equal(sandbox.printerVendorDetails(disconnected,'2A').localReference,'Local Vendor');
  disconnected.cfs_slots._boxes['2'].connected=true;
  disconnected.cfs_slots['2A']={present:true,manufacturer:'Reported Vendor'};
  assert.equal(sandbox.reportedActiveSlot(disconnected),'2A');
  assert.equal(sandbox.printerVendorDetails(disconnected,'2A').reported,'Reported Vendor');
  delete disconnected.cfs_slots['2A'];
  assert.equal(sandbox.reportedActiveSlot(disconnected),'2A');
  const bay = sandbox.buildSlotCard(disconnected,{},'2A');
  assert.ok(bay.children.some(n => n.textContent === 'Active'));
})().catch(error=>{console.error(error);process.exitCode=1;});
