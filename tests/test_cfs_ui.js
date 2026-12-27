const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const nodes = new Map();
function node(id) {
  if (!nodes.has(id)) nodes.set(id, {id, hidden: false, disabled: false, value: '', textContent: '', innerHTML: '', children: [],
    setAttribute(k, v) { this[k] = v; }, appendChild(child) { this.children.push(child); }, addEventListener() {}});
  return nodes.get(id);
}
const sandbox = {console, localStorage: {getItem: () => null},
  document: {readyState: 'loading', getElementById: node, createElement: () => node(Symbol()), createTextNode: text => text},
  window: {addEventListener() {}}};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync('static/app.js', 'utf8'), sandbox);
(async () => {
  let resolve;
  sandbox.getJson = () => new Promise(r => { resolve = r; });
  node('cfsMaterialHistory').textContent = 'old';
  const pending = sandbox.openCfsMaterial('1A', 1);
  assert.equal(node('cfsMaterialPreviewButton').disabled, true);
  assert.equal(node('cfsMaterialHistory').textContent, '');
  node('cfsMaterialClose').onclick();
  resolve({result: {slot: {}, profiles: [], history: []}});
  await pending;
  assert.equal(node('cfsMaterialModal').hidden, true);
  assert.equal(node('cfsMaterialPreviewButton').disabled, true);
  assert.equal(node('cfsMaterialHistory').textContent, '');
})().catch(error => { console.error(error); process.exitCode = 1; });
