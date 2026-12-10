const fs = require('node:fs');
const vm = require('node:vm');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const location = new URL(input.page || 'http://127.0.0.1:51595/');
const requests = [];
const overrides = new Map();
let clock = Date.now();
class FixtureDate extends Date {static now() {return clock;}}
function response(body, path, status = 200, target = '') {
  return {ok: status >= 200 && status < 300, status, url: target || new URL(path, location).href,
    json: async () => structuredClone(body), clone() { return response(body, path, status, target); }};
}
const originalFetch = async (url, options = {}) => {
  const path = new URL(typeof url === 'string' || url instanceof URL ? url : url.url, location).pathname;
  let id;
  if(path.endsWith('/api/caller-keys/copy-key')) {
    try {id = JSON.parse(options.body).key;} catch {}
  }
  requests.push({path, method: options.method || 'GET', credentials: options.credentials,
    redirect: options.redirect, ...(id ? {copy_id: id, content_type: options.headers?.['Content-Type']} : {})});
  const value = overrides.get(path) || (id && input.copyResponses?.[id]) || input.responses?.[path] || {body: {}, status: 404};
  if(value.reject) throw new Error('synthetic network failure');
  return response(value.body, path, value.status ?? 200, value.url);
};
class XHR {
  open(method, url) {this.method = method; this.url = url;}
  addEventListener(event, listener) {if(event === 'load') this.loaded = listener;}
  send() {
    const path = new URL(this.url, location).pathname;
    const value = overrides.get(path) || input.responses?.[path] || {body: {}, status: 404};
    this.status = value.status ?? 200;
    this.responseURL = value.url || new URL(path, location).href;
    this.responseText = JSON.stringify(value.body);
    this.response = value.body;
    this.loaded?.();
  }
}
const window = {fetch: originalFetch, XMLHttpRequest: XHR};
const context = vm.createContext({window, location, URL, Date: FixtureDate, AbortController, setTimeout, clearTimeout});
const flush = async () => {for(let i = 0; i < 12; i++) await new Promise(resolve => setImmediate(resolve));};
(async () => {
  vm.runInContext(input.script, context);
  await flush();
  const snapshots = [JSON.parse(JSON.stringify(window.__magpieImportCapture || {}))];
  let thirdParty;
  for(const step of input.steps || []) {
    for(const [path, response] of Object.entries(step.responses || {})) overrides.set(path, response);
    if(step.response) overrides.set(step.path, step.response);
    if(step.op === 'advance') {
      clock += step.milliseconds ?? 4000;
      vm.runInContext(input.script, context);
    } else if(step.op === 'restart') {
      window.__magpieImportCapture?.cleanup?.();
      vm.runInContext(input.script, context);
    } else if(step.op === 'replace_hooks') {
      thirdParty = {fetch: async () => response({}, '/synthetic'), open() {}, send() {}};
      window.fetch = thirdParty.fetch;
      XHR.prototype.open = thirdParty.open;
      XHR.prototype.send = thirdParty.send;
    } else if(step.transport === 'xhr') {
      const xhr = new window.XMLHttpRequest();
      xhr.open(step.method || 'GET', step.path);
      xhr.send(step.body);
    } else {
      await window.fetch(step.path, {method: step.method || 'GET', body: step.body});
    }
    await flush();
    snapshots.push(JSON.parse(JSON.stringify(window.__magpieImportCapture || {})));
  }
  const result = snapshots.at(-1);
  const state = window.__magpieImportCapture;
  state?.cleanup?.();
  process.stdout.write(JSON.stringify({result, snapshots, requests,
    cleanup: window.fetch === (thirdParty?.fetch || originalFetch),
    stateRemoved: window.__magpieImportCapture === undefined,
    secretsCleared: !state?.keys && !state?.base_url,
    hooksPreserved: !thirdParty || (XHR.prototype.open === thirdParty.open && XHR.prototype.send === thirdParty.send)}));
})().catch(error => {process.stderr.write(String(error)); process.exitCode = 1;});
