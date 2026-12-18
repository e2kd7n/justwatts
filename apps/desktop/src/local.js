// Just Watts desktop, local mode: runs the local server (`justwatts serve`, Python) and shows its page in a window.
// Everything the local server has comes with it: ANT+ sticks (power meters, HR straps), trainers without FTMS
// (Wahoo KICKR, Tacx FE-C), per-reading sensor picks, the device debug log. Rides and settings stay in the local
// data folder (~/.justwatts, or JUSTWATTS_DATA); no account, nothing goes to justwatts.com.
//
//   npm run local                 (from apps/desktop)
//
// Python: JUSTWATTS_PYTHON, else the repo's .venv, else python3 / python / py on PATH (needs `pip install -e .[ant]`).
'use strict';
const path = require('node:path');
const fs = require('node:fs');
const net = require('node:net');
const { spawn } = require('node:child_process');
const http = require('node:http');
const { app, BrowserWindow, Menu, dialog, ipcMain, powerSaveBlocker, shell } = require('electron');

const ROOT = path.join(__dirname, '..');
const REPO = path.join(ROOT, '..', '..');
const PREFERRED_PORT = Number(process.env.JUSTWATTS_PORT) || 8765;
const PROFILE = process.env.JUSTWATTS_DESKTOP_PROFILE;
app.setName('Just Watts (local)');
app.setPath('userData', PROFILE || path.join(app.getPath('appData'), 'Just Watts Local'));

if (!app.requestSingleInstanceLock()) { app.quit(); return; }

let win = null, server = null, base = null, riding = false, blocker = null, quitting = false, poll = null, stravaPending = false;
const out = [];  // the server's last lines, shown if it fails to start
const logFile = () => path.join(app.getPath('userData'), 'local-server.log');  // stays on this computer
const log = m => { try { fs.appendFileSync(logFile(), m.endsWith('\n') ? m : m + '\n'); } catch {} };

function pythonCandidates() {
  const win32 = process.platform === 'win32';
  const venv = d => path.join(d, '.venv', win32 ? 'Scripts' : 'bin', win32 ? 'python.exe' : 'python');
  const list = [];
  if (process.env.JUSTWATTS_PYTHON) list.push([process.env.JUSTWATTS_PYTHON, []]);
  for (const d of [REPO, process.cwd()]) if (fs.existsSync(venv(d))) list.push([venv(d), []]);
  list.push(...(win32 ? [['py', ['-3']], ['python', []]] : [['python3', []], ['python', []]]));
  return list;
}

function portFree(port) {
  return new Promise(res => {
    const s = net.createServer().once('error', () => res(false)).once('listening', () => s.close(() => res(true)));
    s.listen(port, '127.0.0.1');
  });
}
async function pickPort() {
  if (await portFree(PREFERRED_PORT)) return PREFERRED_PORT;
  return new Promise(res => { const s = net.createServer().listen(0, '127.0.0.1', () => { const p = s.address().port; s.close(() => res(p)); }); });
}

// Plain node:http, body always read to the end. (fetch from the main process left bodies unread, and undici then threw
// "assert(!this.paused)" when the local server closed the connection.)
function get(p, ms = 3000) {
  return new Promise(res => {
    const req = http.get(base + p, { headers: { Origin: base, 'X-HW': '1' }, timeout: ms }, r => {
      const chunks = [];
      r.on('data', c => chunks.push(c));
      r.on('end', () => res({ status: r.statusCode, body: Buffer.concat(chunks).toString('utf8') }));
      r.on('error', () => res(null));
    });
    req.on('timeout', () => req.destroy());
    req.on('error', () => res(null));
  });
}

async function waitUp(child, ms = 45000) {
  const t0 = Date.now();
  while (Date.now() - t0 < ms) {
    if (child.exitCode !== null) return false;
    const r = await get('/', 1000); if (r && r.status === 200) return true;
    await new Promise(r => setTimeout(r, 250));
  }
  return false;
}

async function startServer() {
  const port = await pickPort();
  base = `http://127.0.0.1:${port}`;
  const args = ['-m', 'justwatts', 'serve', '--port', String(port)];
  if (process.argv.includes('--debug-devices')) args.push('--debug-devices');
  for (const [exe, pre] of pythonCandidates()) {
    log(`[${new Date().toISOString()}] starting ${exe} ${[...pre, ...args].join(' ')}`);
    let child;
    try {
      child = spawn(exe, [...pre, ...args], { cwd: REPO, env: { ...process.env, PYTHONUNBUFFERED: '1', PYTHONIOENCODING: 'utf-8' }, windowsHide: true });
    } catch (e) { log(`  ${e.message}`); continue; }
    const failed = await new Promise(res => { child.once('error', e => { log(`  ${e.message}`); res(true); }); child.once('spawn', () => res(false)); });
    if (failed) continue;
    const take = b => { const s = b.toString(); log(s); out.push(...s.split(/\r?\n/).filter(Boolean)); out.splice(0, Math.max(0, out.length - 40)); };
    child.stdout.on('data', take); child.stderr.on('data', take);
    child.on('exit', code => { log(`server exited (${code})`); if (!quitting && server === child) serverGone(code); });
    server = child;
    if (await waitUp(child)) return true;
    if (child.exitCode === null) child.kill();
    if (out.some(l => /No module named justwatts/.test(l))) { out.length = 0; server = null; continue; }  // a Python without the package: try the next
    return false;
  }
  return false;
}

function errorPage(title, detail) {
  const esc = s => String(s).replace(/[&<>]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;' })[c]);
  const html = `<!doctype html><meta charset="utf-8"><title>Just Watts</title><body style="background:#0b0d10;color:#e6e8eb;font:14px system-ui;padding:32px;max-width:900px">
<h2>${esc(title)}</h2><p>Start it from a terminal to see why: <code>justwatts serve</code>. Needs Python 3.10+ with
<code>pip install -e ".[ant]"</code> in the Just Watts folder, or set <code>JUSTWATTS_PYTHON</code> to that Python.</p>
<p>Log: <code>${esc(logFile())}</code></p><pre style="white-space:pre-wrap;background:#15181d;padding:12px;border-radius:8px">${esc(detail)}</pre>`;
  win.loadURL('data:text/html;charset=utf-8,' + encodeURIComponent(html));
}

function serverGone(code) {
  setRiding(false);
  if (win && !win.isDestroyed()) errorPage(`The Just Watts server stopped (exit ${code}).`, out.join('\n'));
}

function setRiding(on) {
  riding = on;
  if (on && blocker === null) blocker = powerSaveBlocker.start('prevent-display-sleep');
  if (!on && blocker !== null) { powerSaveBlocker.stop(blocker); blocker = null; }
}

async function state() {
  const r = await get('/api/state'); if (!r || r.status !== 200) return null;
  try { return JSON.parse(r.body).state; } catch { return null; }
}

function watchRide() {  // keep the display awake and ask before closing while a ride runs
  poll = setInterval(async () => { const s = await state(); if (s) setRiding(!!s.ride?.started); }, 5000);
}

const fromPage = e => { try { return e.sender === win?.webContents && new URL(e.senderFrame?.url).origin === base; } catch { return false; } };

function ipc() {
  // "Show folder" next to the device debug log: opens the folder the server reports, nothing else
  ipcMain.handle('open-debug-folder', async e => {
    if (!fromPage(e)) return false;
    const d = (await state())?.devices?.debug_log;
    if (!d || path.basename(d) !== 'debug' || !fs.existsSync(d)) return false;
    return (await shell.openPath(d)) === '';
  });
}

function createWindow() {
  win = new BrowserWindow({
    width: 1360, height: 880, minWidth: 380, minHeight: 500, backgroundColor: '#0b0d10', title: 'Just Watts', autoHideMenuBar: true,
    icon: path.join(ROOT, 'build', 'icon.png'),
    webPreferences: { preload: path.join(__dirname, 'local-preload.js'), contextIsolation: true, sandbox: true, backgroundThrottling: false, spellcheck: false },
  });
  const wc = win.webContents;
  wc.on('will-navigate', (e, url) => {  // the page stays on the local server; other links open in the browser
    let u; try { u = new URL(url); } catch { e.preventDefault(); return; }
    if (u.origin === base && u.pathname === '/api/strava/connect') {
      // Strava sign-in runs in the system browser: its pages can't work inside this window (every link would be
      // sent out), and its callback comes to localhost, a different origin from 127.0.0.1. The server gets the
      // callback either way; this window picks the new status up when it is focused again.
      e.preventDefault(); stravaPending = true;
      shell.openExternal(base.replace('127.0.0.1', 'localhost') + u.pathname + u.search);
      return;
    }
    if (u.origin === base) return;
    e.preventDefault();
    if (/^https?:$/.test(u.protocol)) shell.openExternal(url);
  });
  wc.on('will-redirect', (e, url) => {  // a redirect off the local server (an OAuth page, say) goes to the browser too
    let u; try { u = new URL(url); } catch { e.preventDefault(); return; }
    if (u.origin === base) return;
    e.preventDefault();
    if (/^https?:$/.test(u.protocol)) shell.openExternal(url);
  });
  win.on('focus', async () => {  // back from signing in to Strava in the browser: show it connected
    if (!stravaPending) return;
    const r = await get('/api/strava/status');
    let on = false; try { on = !!JSON.parse(r?.body || '{}').connected; } catch {}
    if (on) { stravaPending = false; if (!riding) wc.reload(); }
  });
  wc.setWindowOpenHandler(({ url }) => {
    try { if (new URL(url).origin === base) return { action: 'allow' }; } catch {}
    if (/^https?:/.test(url)) shell.openExternal(url);
    return { action: 'deny' };
  });
  wc.on('render-process-gone', () => { if (!quitting) setTimeout(() => win && !win.isDestroyed() && win.reload(), 500); });
  win.on('close', e => {
    if (quitting || !riding) return;
    e.preventDefault();
    dialog.showMessageBox(win, { type: 'question', buttons: ['Keep riding', 'Quit'], defaultId: 0, cancelId: 0, message: 'A ride is in progress.', detail: 'It is saved and continues when you open Just Watts again.' })
      .then(({ response }) => { if (response === 1) { quitting = true; app.quit(); } });
  });
  win.on('closed', () => { win = null; app.quit(); });
  win.loadURL('data:text/html;charset=utf-8,' + encodeURIComponent('<body style="background:#0b0d10;color:#8a9099;font:14px system-ui;display:grid;place-items:center;height:90vh">Starting Just Watts…</body>'));
}

function menu() {
  const mac = process.platform === 'darwin';
  Menu.setApplicationMenu(Menu.buildFromTemplate([
    ...(mac ? [{ role: 'appMenu' }] : []),
    { role: 'fileMenu' }, { role: 'editMenu' },
    { label: 'View', submenu: [{ role: 'reload' }, { role: 'toggleDevTools' }, { type: 'separator' }, { role: 'resetZoom' }, { role: 'zoomIn' }, { role: 'zoomOut' }, { type: 'separator' }, { role: 'togglefullscreen' }] },
    { role: 'windowMenu' },
  ]));
}

// a stray error in the app's own code must not interrupt a ride: log it (local-server.log) instead of a dialog
process.on('uncaughtException', e => log(`app error: ${e && e.stack || e}`));

app.on('second-instance', () => { if (win) { if (win.isMinimized()) win.restore(); win.focus(); } });

app.whenReady().then(async () => {
  menu();
  ipc();
  createWindow();
  if (await startServer()) { win?.loadURL(base + '/'); watchRide(); }
  else errorPage('Could not start the Just Watts server.', out.join('\n') || 'No Python with Just Watts installed was found.');
});

function stopServer() {
  clearInterval(poll);
  const c = server; server = null;
  if (c && c.exitCode === null) {
    c.kill();  // SIGTERM (TerminateProcess on Windows); the ride in progress is journaled every second and resumes
  }
}
app.on('before-quit', () => { quitting = true; });
app.on('will-quit', () => { stopServer(); setRiding(false); });
app.on('window-all-closed', () => app.quit());
