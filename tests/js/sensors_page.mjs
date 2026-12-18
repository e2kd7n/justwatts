// The Sensors parts of the real app/js/app.js with a stubbed DOM, against a test server whose trainer is a
// fake Bluetooth one and whose power meter is on a fake ANT+ stick (tests/test_ant_page.py feeds both).
// Usage: node sensors_page.mjs <port>. Prints what the page showed, as JSON.
const BASE = `http://127.0.0.1:${process.argv[2]}`;
const realFetch = globalThis.fetch;

// ---------- DOM stub (as in page_controls.mjs) ----------
class ClassList { constructor() { this.s = new Set(); } add(c) { this.s.add(c); } remove(c) { this.s.delete(c); } toggle(c, on) { (on ?? !this.s.has(c)) ? this.s.add(c) : this.s.delete(c); return this.s.has(c); } contains(c) { return this.s.has(c); } }
const ctx = new Proxy({}, { get: (t, k) => k in t ? t[k] : k === 'measureText' ? () => ({ width: 40 }) : () => {}, set: (t, k, v) => { t[k] = v; return true; } });
class El {
  constructor(sel, data = {}) { this.sel = sel; this.dataset = data; this.style = { props: {}, setProperty(k, v) { this.props[k] = v; } }; this.classList = new ClassList(); this.kids = {}; this.value = ''; this.textContent = ''; this.innerHTML = ''; this.tagName = 'DIV'; this.offsetHeight = 50; this.checked = false; }
  querySelector(s) { return this.kids[s] ??= new El(s); }
  get parentElement() { return this._p ??= new El('parent'); }
  appendChild(c) { (this.children ??= []).push(c); } scrollIntoView() {} addEventListener() {} setAttribute(k, v) { (this.attrs ??= {})[k] = v; }
  getBoundingClientRect() { return { width: 300, height: 100 }; }
  getContext() { return ctx; }
  click() { this.onclick?.(); }
}
const els = {};
const M = {
  'nav button': ['workouts', 'ride', 'history', 'settings'].map(v => new El('nav', { v })),
  '.view': ['workouts', 'ride', 'history', 'settings'].map(v => Object.assign(new El('view'), { id: 'v-' + v })),
  '#jrMode button': ['g', 'w', 'r'].map(m => new El('jr', { m })),
  '#aMode button': ['e', 'w', 'g', 'r'].map(v => new El('mode', { v })),
  '.wk': [new El('wk'), new El('wk')],
  '[data-tab]': ['workouts', 'courses'].map(t => new El('tab', { tab: t })),
};
globalThis.document = { querySelector: s => els[s] ??= new El(s), querySelectorAll: s => M[s] || [], createElement: () => new El('new'),
  addEventListener() {}, documentElement: new El('html'), body: new El('body'), activeElement: { tagName: 'BODY' }, hidden: false };
globalThis.window = globalThis;
globalThis.addEventListener = () => {};
globalThis.devicePixelRatio = 1;
globalThis.requestAnimationFrame = f => setTimeout(f, 0);
globalThis.getComputedStyle = () => ({ getPropertyValue: () => '#38bdf8' });
const mem = new Map();
globalThis.localStorage = { getItem: k => mem.get(k) ?? null, setItem: (k, v) => mem.set(k, String(v)), removeItem: k => mem.delete(k) };
globalThis.Image = class {};
globalThis.fetch = (path, opt = {}) => {
  const headers = { ...(opt.headers || {}) };
  if (opt.method === 'POST') headers.Origin = BASE; else headers['Sec-Fetch-Site'] = 'same-origin';
  return realFetch(BASE + path, { ...opt, headers });
};
const streams = [];
globalThis.EventSource = class {
  constructor(url) {
    streams.push(this); this.ctl = new AbortController();
    (async () => {
      const r = await realFetch(BASE + url, { signal: this.ctl.signal });
      const rd = r.body.getReader(), dec = new TextDecoder(); let buf = '';
      for (;;) {
        const { value, done } = await rd.read(); if (done) break;
        buf += dec.decode(value, { stream: true }); let i;
        while ((i = buf.indexOf('\n\n')) >= 0) {
          const chunk = buf.slice(0, i); buf = buf.slice(i + 2);
          this.onmessage?.({ data: chunk.split('\n').filter(l => l.startsWith('data: ')).map(l => l.slice(6)).join('\n') });
        }
      }
    })().catch(e => { if (e.name !== 'AbortError') this.onerror?.(e); });
  }
  close() { this.ctl.abort(); }
};

const sleep = ms => new Promise(r => setTimeout(r, ms));
const $ = s => document.querySelector(s);
async function until(fn, what, ms = 20000) { const t0 = Date.now(); while (!fn()) { if (Date.now() - t0 > ms) throw new Error('timeout: ' + what + ' ' + JSON.stringify(hw?.state()?.devices?.sources)); await sleep(10); } }

await import(new URL('../../app/js/app.js', import.meta.url).href);
const hw = window.__hw;
await until(() => hw.state(), 'first state');
const dev = () => hw.state().devices, live = () => hw.state().live;
const out = {};

// 1. both sources sending: the power meter row, the Sensors table, the cadence tile
await until(() => dev().sources?.list?.length === 2 && dev().power_state === 'connected' && live().cadence === 90, 'power meter cadence');
await until(() => $('#srcTable').innerHTML.includes('ANT+ power meter 4321'), 'table rendered');
out.first = { pmTxt: $('#pmTxt').textContent, pmMeta: $('#pmMeta').innerHTML, tMeta: $('#tMeta').innerHTML, pmDot: $('#pmDot').innerHTML, tDot: $('#tDot').innerHTML, pmTitle: $('#pmTxt').title, btnPM: $('#btnPM').textContent, table: $('#srcTable').innerHTML,
  pick: $('#srcCadence').value, lCs: $('#lCs').textContent, lC: $('#lC').textContent, ant: $('#antTxt').textContent };

// 2. the rider picks the power meter for cadence (as the select would), then it goes quiet
$('#srcCadence').value = 'power';
$('#srcCadence').onchange({ target: $('#srcCadence') });
await until(() => dev().sources.pick.cadence === 'power', 'pick saved');
await until(() => dev().sources.fallback.cadence && live().cadence === 60, 'fallback to the trainer');
await until(() => /quiet/.test($('#lCs').textContent), 'tile says so');
out.fallback = { lCs: $('#lCs').textContent, lC: $('#lC').textContent, table: $('#srcTable').innerHTML, pmTxt: $('#pmTxt').textContent };

// 2b. the power meter's Options panel: what it sends, where each reading is recorded from, change it there
out.opts = { btnPM: $('#btnPM').textContent, btnTrainer: $('#btnTrainer').textContent, btnHR: $('#btnHR').textContent };
$('#btnPM').onclick();
await until(() => $('#sensModal').classList.contains('on') && $('#sensBody').innerHTML.includes('sens-cadence'), 'panel open');
out.panel = { title: $('#sensTitle').textContent, sub: $('#sensSub').textContent, body: $('#sensBody').innerHTML, cad: $('#sens-cadence').value };
$('#sens-cadence').value = 'trainer';
$('#sens-cadence').onchange({ target: $('#sens-cadence') });
await until(() => dev().sources.pick.cadence === 'trainer', 'pick saved from the panel');
$('#sensDone').onclick();
out.closed = !$('#sensModal').classList.contains('on');
$('#btnTrainer').onclick();  // the trainer's panel: spin-down, step by step
await until(() => $('#sensModal').classList.contains('on') && $('#sensBody').innerHTML.includes('Spin-down'), 'trainer panel');
out.tpanel = $('#sensBody').innerHTML;
$('#sensDone').onclick();
$('#srcCadence').value = 'power';
$('#srcCadence').onchange({ target: $('#srcCadence') });
await until(() => dev().sources.pick.cadence === 'power', 'pick back');

// 3. the debug log switch: on, the page says where; the trainer says how it is controlled
out.dbgOff = { txt: $('#dbgTxt').textContent, val: $('#dbgOn').value, open: $('#dbgOpen').style.display, tTitle: $('#tTxt').title };
$('#dbgOn').value = '1';
$('#dbgOn').onchange({ target: $('#dbgOn') });
await until(() => dev().debug_log && /^On\./.test($('#dbgTxt').textContent), 'debug log on');
out.dbgOn = { txt: $('#dbgTxt').textContent, val: $('#dbgOn').value, open: $('#dbgOpen').style.display };
window.JustWattsLocal = { openDebugFolder: () => { out.opened = true; } };
await until(() => $('#dbgOpen').style.display === '', 'show folder in the desktop app');
$('#dbgOpen').onclick({ preventDefault() {} });

for (const s of streams) s.close();
process.stdout.write(JSON.stringify(out));
process.exit(0);
