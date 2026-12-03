const vm = require('node:vm');
const {TextEncoder, TextDecoder} = require('node:util');
const input = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
const requests = [], snapshots = [], timers = new Map(), deferred = [];
const page = new URL(input.page);
const managementKey = 'fixture-management';
const defaultBody = {access: {'api-keys': ['fixture-client']},
  management: {'secret-key': 'fixture-private-management'}};
let saved = input.saved, storageReads = 0, now = 0, nextTimer = 0;
let responseIndex = 0, configRequests = 0;
const flush = () => new Promise(resolve => setImmediate(resolve));
const response = spec => ({
  ok: (spec.status ?? 200) >= 200 && (spec.status ?? 200) < 300,
  status: spec.status ?? 200,
  url: spec.url,
  json: async () => {
    if (spec.json_error) throw new SyntaxError('fixture-private-management');
    if (spec.body_hang) return new Promise((resolve, reject) =>
      spec.signal.addEventListener('abort', () => reject(new Error('fixture-aborted')), {once: true}));
    if (spec.body_defer) return new Promise(resolve => deferred.push(() => resolve(spec.body ?? defaultBody)));
    return spec.body ?? defaultBody;
  },
  clone() {return response(spec);}
});
class FixtureHeaders {
  constructor(headers = {}) {
    const entries = headers instanceof FixtureHeaders ? headers.values :
      Array.isArray(headers) ? headers : Object.entries(headers);
    this.values = new Map([...entries].map(([key, value]) => [key.toLowerCase(), value]));
  }
  get(key) {return this.values.get(key.toLowerCase()) ?? null;}
}
class FixtureXHR {
  constructor() {this.listeners = {};}
  open() {}
  setRequestHeader() {}
  addEventListener(name, handler) {this.listeners[name] = handler;}
  send() {
    this.status = 200;
    this.responseType = input.xhr_json ? 'json' : '';
    this.responseURL = input.xhr_response_url;
    this.response = input.xhr_body ?? defaultBody;
    this.responseText = JSON.stringify(this.response);
    if (input.xhr_defer) deferred.push(() => this.listeners.load?.());
    else queueMicrotask(() => this.listeners.load?.());
  }
}
const context = {
  location: {origin: page.origin, host: page.host, href: page.href, hash: '#/login'},
  navigator: {userAgent: input.user_agent},
  localStorage: {getItem: () => {
    storageReads++;
    if (input.storage_error) throw new Error('fixture-private-management');
    return saved;
  }},
  XMLHttpRequest: FixtureXHR, Headers: FixtureHeaders,
  URL, TextEncoder, TextDecoder, AbortController,
  Date: class extends Date {static now() {return now;}},
  atob: value => {
    if (!/^[a-zA-Z0-9+/]*={0,2}$/.test(value) || value.length % 4 === 1) throw new Error();
    return Buffer.from(value, 'base64').toString('binary');
  },
  setTimeout: (callback, delay) => {const id = ++nextTimer; timers.set(id, {at: now + delay, callback}); return id;},
  clearTimeout: id => timers.delete(id),
  fetch: async (url, options = {}) => {
    const parsed = new URL(typeof url === 'string' || url instanceof URL ? String(url) : url.url, page);
    const headers = new FixtureHeaders(options.headers ?? url.headers);
    const internal = !!options.signal;
    requests.push({origin: parsed.origin, path: parsed.pathname,
      authorized: headers.get('Authorization') === 'Bearer ' + managementKey,
      credentials: options.credentials, redirect: options.redirect, internal});
    if (!internal) {
      const spec = {body: input.page_body ?? defaultBody, url: input.page_response_url,
        body_defer: input.page_body_defer};
      if (input.page_defer) return new Promise(resolve => deferred.push(() => resolve(response(spec))));
      return response(spec);
    }
    configRequests++;
    const spec = input.responses?.[responseIndex++] ??
      (input.fallback && parsed.pathname.includes('/v8/') ? {status: 404} : {});
    spec.signal = options.signal;
    if (spec.require_auth && headers.get('Authorization') !== 'Bearer ' + managementKey) spec.status = 401;
    if (spec.reject) throw new Error('fixture-private-management');
    if (spec.hang || spec.defer) return new Promise((resolve, reject) => {
      options.signal.addEventListener('abort', () => reject(new Error('fixture-aborted')), {once: true});
      if (spec.defer) deferred.push(() => resolve(response(spec)));
    });
    return response(spec);
  }
};
context.window = context;
const sandbox = vm.createContext(context);
let expectedFetch = context.fetch, expectedOpen = FixtureXHR.prototype.open;
let expectedSend = FixtureXHR.prototype.send, expectedHeader = FixtureXHR.prototype.setRequestHeader;
const run = () => JSON.parse(vm.runInContext(input.script, sandbox, {timeout: 1000}));
const snapshot = fallback => JSON.parse(JSON.stringify(context.__cliproxyCapture ?? fallback));
(async () => {
  const initial = run();
  await flush();
  snapshots.push(snapshot(initial));
  for (const step of input.steps ?? []) {
    if (step.op === 'saved') saved = step.value;
    if (step.op === 'poll') run();
    if (step.op === 'advance') {
      now += step.ms;
      for (const [id, timer] of [...timers]) if (timer.at <= now) {
        timers.delete(id);
        timer.callback();
      }
    }
    if (step.op === 'resolve') deferred.shift()?.();
    if (step.op === 'fetch') {
      const headers = {Authorization: 'Bearer ' + (step.authorization ?? managementKey)};
      const url = step.url ?? input.origin + '/v8/management/models';
      const request = step.input === 'url' ? new URL(url) : step.input === 'request' ? {url, headers} : url;
      const fetching = context.fetch(request, step.input === 'request' ? undefined : {headers});
      if (!step.defer) await fetching;
    }
    if (step.op === 'xhr') {
      const xhr = new context.XMLHttpRequest();
      xhr.open('GET', step.url ?? input.origin + '/v8/management/config');
      xhr.setRequestHeader('Authorization', 'Bearer ' + (step.authorization ?? managementKey));
      xhr.send();
    }
    if (step.op === 'other_hooks') {
      context.fetch = expectedFetch = async () => response({});
      FixtureXHR.prototype.open = expectedOpen = function () {};
      FixtureXHR.prototype.send = expectedSend = function () {};
      FixtureXHR.prototype.setRequestHeader = expectedHeader = function () {};
    }
    if (step.op === 'cleanup') context.__cliproxyCapture?.cleanup();
    await flush();
    snapshots.push(snapshot(initial));
  }
  const state = context.__cliproxyCapture;
  const result = snapshot(initial);
  state?.cleanup();
  await flush();
  const cleanup = !context.__cliproxyCapture && context.fetch === expectedFetch &&
    FixtureXHR.prototype.open === expectedOpen && FixtureXHR.prototype.send === expectedSend &&
    FixtureXHR.prototype.setRequestHeader === expectedHeader && timers.size === 0;
  process.stdout.write(JSON.stringify({result, requests, configRequests, snapshots, storageReads, cleanup}));
})().catch(() => {process.stderr.write('capture fixture failed'); process.exitCode = 1;});
