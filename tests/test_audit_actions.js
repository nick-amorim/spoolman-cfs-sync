const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const AuditActions = require('../static/audit-actions.js');

assert.match(AuditActions.correctionMessage('synced'), /sent/i);
assert.match(AuditActions.correctionMessage('not_needed'), /no correction.*needed/i);
for (const status of ['sending', 'timeout_uncertain']) assert.match(AuditActions.correctionMessage(status), /uncertain.*inventory/i);
for (const status of ['failed', 'conflict', 'skipped_invalid_spool', 'unexpected']) assert.match(AuditActions.correctionMessage(status), /not completed|did not complete/i);
assert.match(AuditActions.retryMessage('synced'), /success/i);
assert.match(AuditActions.retryMessage('timeout_uncertain'), /uncertain.*inventory/i);
assert.match(AuditActions.retryMessage('failed'), /did not complete/i);

const button = {disabled: false, textContent: ''};
const sandbox = {
  AuditActions, console, localStorage: {getItem: () => null}, confirm: () => true,
  document: {readyState: 'loading', querySelectorAll: () => [button]},
  window: {addEventListener() {}, alert() {}},
};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync('static/app.js', 'utf8'), sandbox);
(async () => {
  let finish;
  sandbox.postJson = () => new Promise(resolve => { finish = resolve; });
  sandbox.tick = async () => {};
  sandbox.openAuditModal = async () => {};
  const task = sandbox.fixAuditSpool({audit_id: 'a'}, 1, 12, button);
  assert.equal(button.disabled, true);
  finish({result: {correction: {status: 'timeout_uncertain'}}});
  await task;
  assert.equal(button.disabled, false);
  assert.match(vm.runInContext('auditModalNotices.get("a")', sandbox), /uncertain/i);
  sandbox.postJson = async () => { throw new Error('network unavailable'); };
  await sandbox.retryAuditRecord('key', 'a', button);
  assert.equal(button.disabled, false);
  assert.match(vm.runInContext('auditModalNotices.get("a")', sandbox), /network unavailable/i);
})().catch(error => { console.error(error); process.exitCode = 1; });

const appSource = fs.readFileSync('static/app.js', 'utf8');
const htmlSource = fs.readFileSync('static/index.html', 'utf8');
assert.match(htmlSource, /id="settingsSpoolmanAutoFix"/);
assert.match(appSource, /settingsSpoolmanAutoFix.*scfg\.auto_fix === true/);
assert.match(appSource, /auto_fix:.*settingsSpoolmanAutoFix/);
assert.match(appSource, /Automatic repair/);
assert.match(appSource, /event\.origin === "automatic"/);
