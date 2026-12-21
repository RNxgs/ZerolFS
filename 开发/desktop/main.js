'use strict';
// ZerolFS 桌面壳：薄壳，不重做页面。
// 壳负责：单实例、托盘、主窗口（控制台）、一起看房主窗口、后端进程启停。
// 页面仍然由 Python 后端提供：观众用浏览器打开同一份页面，不经过壳。
const { app, BrowserWindow, Tray, Menu, nativeImage, ipcMain, shell, session, clipboard } = require('electron');
const path = require('node:path');
const fs = require('node:fs');
const http = require('node:http');
const { spawn } = require('node:child_process');

const APP_VERSION = require('./package.json').version;
const IS_PACKAGED = app.isPackaged;
const APP_ROOT = process.env.ZEROLFS_APP_DIR
  ? path.resolve(process.env.ZEROLFS_APP_DIR)
  : (IS_PACKAGED ? path.dirname(process.execPath) : path.resolve(__dirname, '..', '..'));
const ICON_PATH = path.join(__dirname, 'assets', 'zerolfs.ico');
const LOG_DIR = path.join(APP_ROOT, 'data', 'logs');
const LOG_FILE = path.join(LOG_DIR, 'zerolfs-desktop.log');

function shellLog(msg) {
  const line = '[' + new Date().toISOString() + '] ' + String(msg).replace(/[\r\n]+/g, ' | ');
  try {
    fs.mkdirSync(LOG_DIR, { recursive: true });
    fs.appendFileSync(LOG_FILE, line + '\n', 'utf8');
  } catch (_) { /* 日志写不进去不影响主流程 */ }
  if (!IS_PACKAGED) console.log(line);
}

function readSettings() {
  let cfg = {};
  try { cfg = JSON.parse(fs.readFileSync(path.join(APP_ROOT, 'config.json'), 'utf8')); } catch (_) { cfg = {}; }
  let adminPort = Number(parseInt(cfg.admin_port, 10));
  if (!(adminPort > 0 && adminPort < 65536)) adminPort = 411;
  if (process.env.ZEROLFS_ADMIN_PORT && /^\d+$/.test(process.env.ZEROLFS_ADMIN_PORT)) adminPort = parseInt(process.env.ZEROLFS_ADMIN_PORT, 10);
  let publicPort = Number(parseInt(cfg.port, 10));
  if (!(publicPort > 0 && publicPort < 65536)) publicPort = 328;
  const shareDir = path.resolve(APP_ROOT, String(cfg.share_dir || 'share'));
  return { adminPort, publicPort, shareDir };
}
const settings = readSettings();

// 视频转码工具复用同一个 ZerolFS 壳：`ZerolFS.exe --transcode [视频/文件夹...]`
// 只打开转码窗口（关窗口即退出）；已有一个 ZerolFS 在运行时，第二次启动只把窗口/文件送进已有实例。
function parseTranscodeArgs(argv) {
  const list = Array.isArray(argv) ? argv : [];
  const files = [];
  let seen = false;
  for (const raw of list) {
    const a = String(raw || '');
    if (a === '--transcode') { seen = true; continue; }
    if (!seen) continue;
    if (!a || a.startsWith('--')) continue;
    files.push(a);
  }
  return { transcode: list.indexOf('--transcode') >= 0, files };
}
const LAUNCH = parseTranscodeArgs(process.argv);

function readTheme() {
  let cfg = {};
  try { cfg = JSON.parse(fs.readFileSync(path.join(APP_ROOT, 'config.json'), 'utf8')); } catch (_) { cfg = {}; }
  const t = (cfg && typeof cfg.theme === 'object' && cfg.theme) || {};
  const pick = (k, d) => (typeof t[k] === 'string' && /^#[0-9a-fA-F]{6}$/.test(t[k])) ? t[k] : d;
  return {
    bg: pick('bg', '#10141C'), surface: pick('surface', '#171C27'),
    elev: pick('elev', '#1F2634'), accent: pick('accent', '#7FB6FF'),
    text: pick('text', '#F2F6FC'), muted: pick('muted', '#93A0B4'),
  };
}

const state = {
  adminBase: 'http://127.0.0.1:' + settings.adminPort + '/',
  adminOrigin: '',
  localOrigin: '',
  backendProc: null,
  backendReady: false,
  backendExited: false,
  backendExit: null,
  backendSpawnError: null,
  quitting: false,
  stopping: false,
  backendStopped: false,
  mainWin: null,
  partyWin: null,
  partyUrl: '',
  transcodeWin: null,
  transcodeRunning: false,
  transcodeCloseForced: false,
  transcodeOnly: !!LAUNCH.transcode,
  transcodeQueue: [],
  tray: null,
  loadedMainOnce: false,
};
try {
  state.adminOrigin = new URL(state.adminBase).origin;
  state.localOrigin = 'http://127.0.0.1:' + settings.publicPort;
} catch (_) {}

// 一起看走 HEVC/HDR 片源时尽量让 Chromium 用系统硬件解码（能否生效取决于系统和片源）。
app.commandLine.appendSwitch('enable-features', 'PlatformHEVCDecoderSupport');

function sleep(ms) { return new Promise((resolve) => setTimeout(resolve, ms)); }

function probeAdmin(timeoutMs) {
  return new Promise((resolve) => {
    let done = false;
    function finish(v) { if (!done) { done = true; resolve(v); } }
    const req = http.get(state.adminBase, { headers: { 'Accept': 'text/html' } }, (res) => {
      const ok = String(res.headers['x-zerolfs'] || '') === '1';
      res.resume();
      res.on('end', () => finish(ok));
      res.on('error', () => finish(ok));
    });
    req.setTimeout(timeoutMs || 900, () => { req.destroy(); finish(false); });
    req.on('error', () => finish(false));
  });
}

function readAdminToken() {
  const env = process.env.ZEROLFS_ADMIN_TOKEN || process.env.FILESHARE_ADMIN_TOKEN;
  if (env) return String(env);
  try { return fs.readFileSync(path.join(APP_ROOT, 'data', 'admin_token.txt'), 'utf8').trim(); } catch (_) { return ''; }
}

function requestShutdown() {
  return new Promise((resolve) => {
    const token = readAdminToken();
    const body = '{}';
    const req = http.request({
      host: '127.0.0.1', port: settings.adminPort, path: '/api/shutdown', method: 'POST',
      headers: { 'Content-Type': 'application/json', 'Content-Length': Buffer.byteLength(body), 'X-Token': token },
      timeout: 3000,
    }, (res) => { res.resume(); res.on('end', resolve); res.on('error', resolve); });
    req.on('timeout', () => { req.destroy(); resolve(); });
    req.on('error', () => resolve());
    req.end(body);
  });
}

function logTail() {
  try {
    const p = path.join(LOG_DIR, 'zerolfs.log');
    const txt = fs.readFileSync(p, 'utf8');
    const lines = txt.trimEnd().split(/\r?\n/);
    return lines.slice(-12).join('\n');
  } catch (_) { return ''; }
}

function stopBackend() {
  return new Promise(async (resolve) => {
    if (!state.backendProc && !state.backendReady) return resolve();
    shellLog('请求后端停止服务');
    await requestShutdown();
    const deadline = Date.now() + 16000;
    while (Date.now() < deadline) {
      if (!state.backendProc && !state.backendReady) return resolve();
      if (!state.backendProc) {
        // 接手的是外部已在跑的后端（没有子进程句柄）：等它把端口放掉
        if (!(await probeAdmin(500))) { state.backendReady = false; return resolve(); }
      }
      await sleep(200);
    }
    if (state.backendProc) {
      shellLog('后端超时未退出，强制结束');
      try { state.backendProc.kill(); } catch (_) {}
      await sleep(800);
    }
    state.backendReady = false;
    resolve();
  });
}

function startBackend() {
  return new Promise(async (resolve) => {
    const serverExe = path.join(APP_ROOT, 'resources', 'server', 'ZerolFS-server.exe');
    if (await probeAdmin(1200)) {
      shellLog('发现已在运行的后端，直接使用');
      state.backendReady = true;
      return resolve({ ok: true });
    }
    if (!fs.existsSync(serverExe)) {
      return resolve({ ok: false, msg: '找不到后台服务程序：\n' + serverExe });
    }
    const env = Object.assign({}, process.env, {
      ZEROLFS_APP_DIR: APP_ROOT,
      ZEROLFS_DESKTOP: '1',
      ZEROLFS_NO_BROWSER: '1',
      ZEROLFS_NO_TRAY: '1',
      ZEROLFS_NO_DIALOG: '1',
    });
    try {
      state.backendProc = spawn(serverExe, [], { cwd: APP_ROOT, env, windowsHide: true, stdio: 'ignore' });
    } catch (err) {
      return resolve({ ok: false, msg: '后台服务启动失败：' + err.message });
    }
    state.backendProc.on('error', (err) => { state.backendSpawnError = err; shellLog('后端进程错误：' + err.message); });
    state.backendProc.on('exit', (code, signal) => {
      shellLog('后端退出 code=' + code + ' signal=' + (signal || '-'));
      const wasReady = state.backendReady;
      state.backendExited = true;
      state.backendExit = { code, signal };
      state.backendProc = null;
      const owned = state.stopping || state.quitting;
      state.backendReady = false;
      if (owned) return;
      // 启动阶段就退出：交给 startBackend 的轮询返回失败，再由核心流程弹「无法启动」错误窗。
      if (!wasReady) return;
      // 不是壳发起的退出：用户点了控制台里的「停止服务」（正常退出），或后端崩了。
      if (state.backendExited && app.isReady()) {
        if (code && code !== 0 && !state.errorWin) {
          showErrorWindow('后台文件服务意外退出', '退出码 ' + code + '。分享和一起看已经停止。',
            '日志：' + path.join(LOG_DIR, 'zerolfs.log'))
            .catch(() => {}).then(() => hardQuit());
          return;
        }
        hardQuit();
      }
    });
    shellLog('已启动后端 pid=' + (state.backendProc && state.backendProc.pid));
    const deadline = Date.now() + 60000;
    while (Date.now() < deadline) {
      if (await probeAdmin(900)) { state.backendReady = true; return resolve({ ok: true }); }
      if (state.backendSpawnError) return resolve({ ok: false, msg: '后台服务启动失败：' + state.backendSpawnError.message });
      if (state.backendExited) {
        const tail = logTail();
        return resolve({ ok: false, msg: '后台服务没有成功启动。\n\n' + (tail || '（没有取到日志内容）') + '\n\n完整日志：' + path.join(LOG_DIR, 'zerolfs.log') });
      }
      await sleep(280);
    }
    try { if (state.backendProc) state.backendProc.kill(); } catch (_) {}
    return resolve({ ok: false, msg: '后台服务 60 秒内没有就绪。\n日志：' + path.join(LOG_DIR, 'zerolfs.log') });
  });
}

function notifyMax(win) {
  try { win.webContents.send('win:maximized', win.isMaximized()); } catch (_) {}
}

// 控制台文件预览：独立内存分区，由主进程给发往 /api/file 的请求补 X-Token 头，
// 口令不出现在 URL / 页面脚本里。
let previewSessionReady = false;
function openPreviewWindow(relPath) {
  if (typeof relPath !== 'string' || relPath.indexOf('/api/file?') !== 0) {
    return { ok: false, msg: '预览地址不对' };
  }
  const ses = session.fromPartition('zfs-preview');
  if (!previewSessionReady) {
    previewSessionReady = true;
    ses.webRequest.onBeforeSendHeaders((details, callback) => {
      try {
        const u = new URL(details.url);
        if (u.origin === state.adminOrigin && u.pathname === '/api/file') {
          details.requestHeaders['X-Token'] = readAdminToken();
        }
      } catch (_) {}
      callback({ requestHeaders: details.requestHeaders });
    });
  }
  const theme = readTheme();
  const w = new BrowserWindow({
    width: 960, height: 720, minWidth: 420, minHeight: 320, show: true, title: '预览',
    frame: false, backgroundColor: theme.bg,
    icon: fs.existsSync(ICON_PATH) ? ICON_PATH : undefined,
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true, nodeIntegration: false, sandbox: true, partition: 'zfs-preview',
    },
  });
  w.on('maximize', () => notifyMax(w));
  w.on('unmaximize', () => notifyMax(w));
  w.loadURL(state.adminOrigin + relPath).catch((e) => shellLog('预览窗口加载失败：' + e.message));
  return { ok: true };
}

function escHtml(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, (c) => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]
  ));
}

// 应用内样式的错误窗（替代系统 MessageBox）；主窗口/托盘均未就绪时也能独立显示。
let errorWinSeq = 0;
function showErrorWindow(title, message, detail) {
  return new Promise((resolve) => {
    const theme = readTheme();
    const isDark = (() => {
      try {
        const m = /^#([0-9a-f]{2})([0-9a-f]{2})([0-9a-f]{2})$/i.exec(theme.bg);
        if (!m) return true;
        const lum = (0.299 * parseInt(m[1], 16) + 0.587 * parseInt(m[2], 16) + 0.114 * parseInt(m[3], 16)) / 255;
        return lum <= 0.5;
      } catch (_) { return true; }
    })();
    const html = `<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'">
<style>
*{box-sizing:border-box}
html,body{margin:0;height:100%;overflow:hidden}
body{background:${theme.bg};color:${theme.text};font-family:system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI","Microsoft YaHei UI","Microsoft YaHei",sans-serif;font-size:14px;line-height:1.65;display:flex;flex-direction:column}
.bar{height:38px;flex:0 0 38px;display:flex;align-items:center;justify-content:space-between;background:${theme.bg};color:${theme.text};border-bottom:1px solid ${theme.elev};-webkit-app-region:drag;user-select:none;padding-left:12px}
.brand{font-family:Georgia,"Times New Roman",serif;font-size:15px;font-weight:600;letter-spacing:.045em;display:flex;align-items:center;gap:7px}
.x{-webkit-app-region:no-drag;appearance:none;border:0;background:transparent;color:${theme.muted};width:44px;height:38px;font-size:15px;cursor:pointer}
.x:hover{background:${theme.elev};color:${theme.text}}
.x.close:hover{background:#d64545;color:#fff}
.box{flex:1 1 auto;min-height:0;display:flex;flex-direction:column;padding:14px 18px;overflow:hidden}
h1{margin:0 0 6px;font-size:15px;font-weight:600;color:${theme.text};flex:0 0 auto}
.msg{font-size:13.5px;color:${theme.text};white-space:pre-wrap;overflow-wrap:anywhere;flex:0 0 auto}
pre{flex:1 1 auto;min-height:44px;margin:10px 0 0;overflow:auto;background:${theme.surface};border:1px solid ${theme.elev};border-radius:8px;padding:9px 10px;font-family:"Cascadia Code","Consolas",ui-monospace,monospace;font-size:12px;line-height:1.55;color:${theme.muted};white-space:pre-wrap;overflow-wrap:anywhere;user-select:text}
.acts{display:flex;justify-content:flex-end;margin-top:12px;flex:0 0 auto}
.ok{appearance:none;border:0;border-radius:8px;background:${theme.accent};color:${isDark ? '#0A0C10' : '#F7FAFF'};font:inherit;font-size:13px;padding:6px 18px;cursor:pointer;outline:none}
.ok:hover{filter:brightness(1.06)}
</style></head><body>
<div class="bar"><span class="brand">ZerolFS</span><button class="x close" id="x" title="关闭" aria-label="关闭">✕</button></div>
<div class="box"><h1>${escHtml(title)}</h1><div class="msg">${escHtml(message)}</div>${detail ? '<pre>' + escHtml(detail) + '</pre>' : ''}
<div class="acts"><button class="ok" id="ok">知道了</button></div></div>
<script>
function closeNow(){ try{ window.close(); }catch(e){} }
document.getElementById('x').addEventListener('click', closeNow);
document.getElementById('ok').addEventListener('click', closeNow);
window.addEventListener('keydown', function(e){
  if(e.key === 'Escape' || e.key === 'Enter'){ e.preventDefault(); closeNow(); }
});
setTimeout(function(){ try{ document.getElementById('ok').focus(); }catch(e){} }, 30);
</script></body></html>`;
    errorWinSeq += 1;
    const win = new BrowserWindow({
      width: 470, height: detail ? 300 : 220, useContentSize: true,
      resizable: false, minimizable: false, maximizable: false, fullscreenable: false,
      frame: false, show: false, alwaysOnTop: true, skipTaskbar: false, title: title || 'ZerolFS',
      icon: fs.existsSync(ICON_PATH) ? ICON_PATH : undefined, backgroundColor: theme.bg,
      webPreferences: { contextIsolation: true, nodeIntegration: false, sandbox: true },
    });
    state.errorWin = win;
    win.once('ready-to-show', () => { try { win.show(); win.focus(); } catch (_) {} });
    win.on('closed', () => {
      if (state.errorWin === win) state.errorWin = null;
      resolve();
    });
    win.loadURL('data:text/html;charset=utf-8,' + encodeURIComponent(html))
      .catch((e) => shellLog('错误窗加载失败：' + e.message));
  });
}

function isLocalOrigin(origin) {
  return origin === state.adminOrigin || origin === state.localOrigin;
}

function wireWindow(win, kind) {
  const wc = win.webContents;
  wc.setWindowOpenHandler(({ url }) => {
    let u;
    try { u = new URL(url); } catch (_) { return { action: 'deny' }; }
    // 页面里的外链交给系统浏览器；本机控制台/一起看的地址（带口令）绝不丢给外部浏览器。
    if (!isLocalOrigin(u.origin) && /^https?:$/.test(u.protocol)) {
      shell.openExternal(u.href).catch(() => {});
    }
    return { action: 'deny' };
  });
  wc.on('will-navigate', (event, url) => {
    let u;
    try { u = new URL(url); } catch (_) { event.preventDefault(); return; }
    if (isLocalOrigin(u.origin)) return;
    event.preventDefault();
    if (/^https?:$/.test(u.protocol)) shell.openExternal(u.href).catch(() => {});
  });
  wc.on('will-attach-webview', (event) => event.preventDefault());
}

function createMainWindow() {
  const win = new BrowserWindow({
    width: 1240, height: 900, minWidth: 820, minHeight: 560,
    show: false, frame: false, backgroundColor: '#0a0c10',
    title: 'ZerolFS', icon: fs.existsSync(ICON_PATH) ? ICON_PATH : undefined,
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true, nodeIntegration: false, sandbox: true,
    },
  });
  state.mainWin = win;
  wireWindow(win, 'main');
  let tried = 0;
  function loadPage() {
    tried += 1;
    win.loadURL(state.adminBase).catch((e) => shellLog('控制台加载失败：' + (e && e.message)));
  }
  win.webContents.on('did-fail-load', (_e, code, desc, _url, isMainFrame) => {
    if (!isMainFrame) return;
    shellLog('控制台 did-fail-load code=' + code + ' ' + desc + ' try=' + tried);
    if (tried < 8) setTimeout(loadPage, 800);
  });
  win.once('ready-to-show', () => { try { win.show(); } catch (_) {} });
  win.webContents.on('did-finish-load', () => {
    state.loadedMainOnce = true;
    shellLog('控制台页面已加载');
    try { win.show(); } catch (_) {}
  });
  win.on('maximize', () => notifyMax(win));
  win.on('unmaximize', () => notifyMax(win));
  win.on('close', (event) => {
    if (!state.quitting) { event.preventDefault(); win.hide(); }
  });
  win.on('closed', () => { if (state.mainWin === win) state.mainWin = null; });
  loadPage();
  return win;
}

function showMainWindow() {
  if (state.mainWin && !state.mainWin.isDestroyed()) {
    const w = state.mainWin;
    if (w.isMinimized()) w.restore();
    w.show();
    w.focus();
    return;
  }
  if (state.backendReady) createMainWindow();
}

function createTray() {
  let img = nativeImage.createFromPath(ICON_PATH);
  if (img.isEmpty()) {
    shellLog('托盘图标读取失败：' + ICON_PATH);
    img = nativeImage.createEmpty();
  }
  const tray = new Tray(img);
  tray.setToolTip('ZerolFS v' + APP_VERSION + ' · 运行中');
  tray.setContextMenu(Menu.buildFromTemplate([
    { label: '打开主界面', click: () => showMainWindow() },
    { label: '视频转码工具', click: () => { openTranscodeWindow([]); } },
    { label: '打开分享目录', click: () => { shell.openPath(settings.shareDir).catch(() => {}); } },
    { type: 'separator' },
    { label: '退出（停止服务）', click: () => hardQuit() },
  ]));
  tray.on('click', () => showMainWindow());
  tray.on('double-click', () => showMainWindow());
  state.tray = tray;
  shellLog('托盘已就绪');
}

function hardQuit() {
  if (state.quitting && state.backendStopped) { app.quit(); return; }
  state.quitting = true;
  if (app.isReady()) app.quit(); else app.exit(0);
}

function validatePartyUrl(raw) {
  let u;
  try { u = new URL(String(raw || '')); } catch (_) { return { ok: false, msg: '房间链接无效' }; }
  if (u.protocol !== 'http:' || u.hostname !== '127.0.0.1' || u.port !== String(settings.publicPort)) {
    return { ok: false, msg: '房主窗口只接受本机的房间地址' };
  }
  if (u.username || u.password || u.pathname.indexOf('/watch/') !== 0) return { ok: false, msg: '房间链接无效' };
  if (!u.hash || u.hash.indexOf('#h=') !== 0 || u.hash.length < 8) return { ok: false, msg: '房间链接缺少房主凭证' };
  return { ok: true, url: u.href };
}

function openPartyWindow(raw) {
  if (!state.backendReady) return { ok: false, msg: '服务还没就绪，请稍等再试' };
  const v = validatePartyUrl(raw);
  if (!v.ok) { shellLog('拒绝房主窗口请求：' + v.msg); return v; }
  const url = v.url;
  let win = state.partyWin;
  if (win && !win.isDestroyed()) {
    if (state.partyUrl !== url) {
      state.partyUrl = url;
      win.loadURL(url).catch((e) => shellLog('一起看窗口加载失败：' + (e && e.message)));
    }
    if (win.isMinimized()) win.restore();
    win.show();
    win.focus();
    return { ok: true };
  }
  win = new BrowserWindow({
    width: 1280, height: 800, minWidth: 900, minHeight: 600,
    show: false, frame: false, backgroundColor: '#0a0c10',
    title: 'ZerolFS · 一起看', icon: fs.existsSync(ICON_PATH) ? ICON_PATH : undefined,
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true, nodeIntegration: false, sandbox: true,
    },
  });
  state.partyWin = win;
  state.partyUrl = url;
  wireWindow(win, 'party');
  win.webContents.on('did-fail-load', (_e, code, desc, _u, isMainFrame) => {
    if (isMainFrame) shellLog('一起看窗口 did-fail-load code=' + code + ' ' + desc);
  });
  win.webContents.on('did-finish-load', () => shellLog('一起看窗口已加载'));
  win.once('ready-to-show', () => { try { win.show(); } catch (_) {} });
  win.webContents.on('did-finish-load', () => { try { win.show(); } catch (_) {} });
  win.on('maximize', () => notifyMax(win));
  win.on('unmaximize', () => notifyMax(win));
  win.on('closed', () => {
    if (state.partyWin === win) { state.partyWin = null; state.partyUrl = ''; }
    shellLog('一起看窗口已关闭');
  });
  win.loadURL(url).catch((e) => shellLog('一起看窗口加载失败：' + (e && e.message)));
  shellLog('已打开房主一起看窗口（本机地址）');
  return { ok: true };
}

function openTranscodeWindow(files) {
  if (!state.backendReady) return { ok: false, msg: '服务还没就绪，请稍等再试' };
  const add = Array.isArray(files) ? files.map(String).filter(Boolean) : [];
  if (add.length) {
    state.transcodeQueue.push(...add);
  }
  let win = state.transcodeWin;
  if (win && !win.isDestroyed()) {
    if (win.isMinimized()) win.restore();
    win.show();
    win.focus();
    if (add.length) {
      try { win.webContents.send('transcode:wake-files'); } catch (_) {}
    }
    return { ok: true };
  }
  win = new BrowserWindow({
    width: 1260, height: 900, minWidth: 1020, minHeight: 680,
    show: false, frame: false, backgroundColor: '#070b13',
    title: '视频转码工具', icon: fs.existsSync(ICON_PATH) ? ICON_PATH : undefined,
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true, nodeIntegration: false, sandbox: true,
    },
  });
  state.transcodeWin = win;
  state.transcodeRunning = false;
  state.transcodeCloseForced = false;
  wireWindow(win, 'transcode');
  let tried = 0;
  const pageUrl = state.adminBase + 'transcode';
  function loadPage() {
    tried += 1;
    win.loadURL(pageUrl).catch((e) => shellLog('转码窗口加载失败：' + (e && e.message)));
  }
  win.webContents.on('did-fail-load', (_e, code, desc, _url, isMainFrame) => {
    if (!isMainFrame) return;
    shellLog('转码窗口 did-fail-load code=' + code + ' ' + desc + ' try=' + tried);
    if (tried < 8) setTimeout(loadPage, 800);
  });
  win.once('ready-to-show', () => { try { win.show(); } catch (_) {} });
  win.webContents.on('did-finish-load', () => {
    shellLog('转码窗口已加载');
    try { win.show(); } catch (_) {}
  });
  win.on('maximize', () => notifyMax(win));
  win.on('unmaximize', () => notifyMax(win));
  win.on('close', (event) => {
    if (state.quitting) return;
    if (state.transcodeRunning && !state.transcodeCloseForced) {
      event.preventDefault();
      try { win.webContents.send('transcode:ask-close'); } catch (_) {}
    }
  });
  win.on('closed', () => {
    if (state.transcodeWin === win) state.transcodeWin = null;
    state.transcodeRunning = false;
    state.transcodeCloseForced = false;
    shellLog('转码窗口已关闭');
    // 用 视频转码工具.exe / --transcode 单独拉起的窗口：关掉就把后台服务一起收掉；
    // 从控制台/托盘打开的（ZerolFS 本来就在运行）则只关窗口，服务继续。
    if (state.transcodeOnly && !state.mainWin && !state.quitting) {
      hardQuit();
    }
  });
  loadPage();
  shellLog('已打开视频转码窗口');
  return { ok: true };
}

function setupPermissions() {
  const ses = session.defaultSession;
  const trusted = (wc) => {
    if (!wc) return false;
    if (state.mainWin && !state.mainWin.isDestroyed() && wc === state.mainWin.webContents) return true;
    if (state.partyWin && !state.partyWin.isDestroyed() && wc === state.partyWin.webContents) return true;
    return false;
  };
  function trustedOrigin(wc) {
    try { return new URL(wc.getURL()).origin === state.localOrigin; } catch (_) { return false; }
  }
  ses.setPermissionRequestHandler((wc, permission, callback, details) => {
    if (permission === 'media' && trusted(wc) && trustedOrigin(wc)) {
      const types = (details && details.mediaTypes) || [];
      if (types.indexOf('video') >= 0) return callback(false);
      return callback(true);
    }
    if (permission === 'fullscreen' && trusted(wc)) return callback(true);
    callback(false);
  });
  ses.setPermissionCheckHandler((wc, permission, _origin, details) => {
    if (!trusted(wc)) return false;
    if (permission === 'media') {
      const t = details && details.mediaType;
      return t !== 'video' && trustedOrigin(wc);
    }
    if (permission === 'fullscreen') return true;
    return false;
  });
}

ipcMain.on('win:action', (event, action) => {
  const win = BrowserWindow.fromWebContents(event.sender);
  if (!win) return;
  if (action === 'min') win.minimize();
  else if (action === 'max') { if (win.isMaximized()) win.unmaximize(); else win.maximize(); }
  else if (action === 'close') win.close();
});

ipcMain.on('win:bg', (event, color) => {
  const win = BrowserWindow.fromWebContents(event.sender);
  if (!win || typeof color !== 'string' || !/^#[0-9a-fA-F]{6}$/.test(color)) return;
  try { win.setBackgroundColor(color); } catch (_) {}
});

ipcMain.handle('clipboard:write', (event, text) => {
  const win = BrowserWindow.fromWebContents(event.sender);
  const trusted = win && ((state.mainWin && win === state.mainWin) ||
    (state.transcodeWin && !state.transcodeWin.isDestroyed() && win === state.transcodeWin));
  if (!trusted || typeof text !== 'string') return false;
  try { clipboard.writeText(text); return true; } catch (_) { return false; }
});

ipcMain.handle('transcode:open', async (event) => {
  if (!state.mainWin || event.sender !== state.mainWin.webContents) {
    return { ok: false, msg: '只能从控制台打开转码窗口' };
  }
  try { return openTranscodeWindow([]); } catch (err) {
    shellLog('打开转码窗口异常：' + (err && err.message));
    return { ok: false, msg: '打开转码窗口失败：' + (err && err.message) };
  }
});

ipcMain.handle('transcode:take-files', (event) => {
  if (!state.transcodeWin || event.sender !== state.transcodeWin.webContents) return [];
  const files = state.transcodeQueue.slice();
  state.transcodeQueue = [];
  return files;
});

ipcMain.on('transcode:status', (event, running) => {
  if (!state.transcodeWin || event.sender !== state.transcodeWin.webContents) return;
  const next = !!running;
  if (state.transcodeRunning !== next) shellLog('转码窗口状态：' + (next ? '转码中' : '空闲'));
  state.transcodeRunning = next;
});

ipcMain.handle('transcode:force-close', (event) => {
  if (!state.transcodeWin || event.sender !== state.transcodeWin.webContents) {
    return { ok: false };
  }
  const win = state.transcodeWin;
  state.transcodeCloseForced = true;
  state.transcodeRunning = false;
  try { win.close(); } catch (_) {}
  return { ok: true };
});

ipcMain.handle('preview:open', async (event, rawPath) => {
  if (!state.mainWin || event.sender !== state.mainWin.webContents) {
    return { ok: false, msg: '只能从控制台打开预览' };
  }
  try { return openPreviewWindow(rawPath); } catch (err) {
    shellLog('打开预览异常：' + (err && err.message));
    return { ok: false, msg: '打开预览失败：' + (err && err.message) };
  }
});

ipcMain.handle('party:open', async (event, raw) => {
  if (!state.mainWin || event.sender !== state.mainWin.webContents) {
    return { ok: false, msg: '只能从控制台打开一起看' };
  }
  try { return openPartyWindow(raw); } catch (err) {
    shellLog('打开一起看异常：' + (err && err.message));
    return { ok: false, msg: '打开一起看窗口失败：' + (err && err.message) };
  }
});

const gotLock = app.requestSingleInstanceLock();
if (!gotLock) {
  app.quit();
} else {
  app.on('second-instance', (_event, argv) => {
    const tr = parseTranscodeArgs(argv);
    shellLog('收到第二次启动：' + (tr.transcode ? '打开转码窗口' : '唤起已有窗口') + '，文件数=' + tr.files.length);
    if (!app.isReady()) return;
    if (tr.transcode) openTranscodeWindow(tr.files);
    else showMainWindow();
  });

  app.on('before-quit', (event) => {
    if (state.backendStopped) return;
    if (state.quitting && !state.backendProc && !state.backendReady) { state.backendStopped = true; return; }
    event.preventDefault();
    if (state.stopping) return;
    state.stopping = true;
    state.quitting = true;
    stopBackend().then(() => {
      state.stopping = false;
      state.backendStopped = true;
      app.quit();
    }).catch(() => { state.backendStopped = true; app.quit(); });
  });

  app.on('window-all-closed', () => { /* 主窗口只是隐藏到托盘，服务继续；退出走托盘/停止服务 */ });

  app.whenReady().then(async () => {
    if (process.platform === 'win32') app.setAppUserModelId('ZerolFS');
    Menu.setApplicationMenu(Menu.buildFromTemplate([
      { label: '编辑', submenu: [{ role: 'undo' }, { role: 'redo' }, { type: 'separator' }, { role: 'cut' }, { role: 'copy' }, { role: 'paste' }, { role: 'selectAll' }] },
    ]));
    setupPermissions();
    shellLog('ZerolFS 桌面壳 v' + APP_VERSION + ' 启动；应用根=' + APP_ROOT + '；控制台端口=' + settings.adminPort);
    const r = await startBackend();
    if (!r.ok) {
      shellLog('启动失败：' + r.msg);
      state.quitting = true;
      state.backendStopped = true;
      try { await showErrorWindow('ZerolFS 无法启动', '后台文件服务没有成功启动。', r.msg); } catch (_) {}
      app.quit();
      return;
    }
    createTray();
    if (LAUNCH.transcode) openTranscodeWindow(LAUNCH.files);
    else createMainWindow();
  }).catch((err) => {
    shellLog('壳启动异常：' + (err && err.stack || err));
    showErrorWindow('ZerolFS 启动失败', '启动失败：' + ((err && err.message) || err), '')
      .catch(() => {}).then(() => app.exit(1));
  });
}
