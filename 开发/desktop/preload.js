'use strict';
// 壳的页面桥：自绘标题栏（颜色只用页面自己的 CSS 变量）+ 开一起看/转码窗口的入口。
// 沙箱预加载里只有 DOM 与 electron 的渲染进程 API，不向页面暴露 Node。
const { contextBridge, ipcRenderer, webUtils } = require('electron');

// 壳注入的窄桥：普通浏览器打开同一页面时 window.zerolfsShell 不存在，页面自动回退旧行为。
contextBridge.exposeInMainWorld('zerolfsShell', {
  isDesktop: true,
  openParty: (url) => ipcRenderer.invoke('party:open', String(url || '')),
  copyText: (text) => ipcRenderer.invoke('clipboard:write', String(text || '')),
  previewFile: (path) => ipcRenderer.invoke('preview:open', String(path || '')),
  openTranscode: () => ipcRenderer.invoke('transcode:open'),
  transcodeTakeFiles: () => ipcRenderer.invoke('transcode:take-files'),
  transcodeStatus: (running) => ipcRenderer.send('transcode:status', !!running),
  transcodeForceClose: () => ipcRenderer.invoke('transcode:force-close'),
  transcodeOnFiles: (cb) => { if (typeof cb === 'function') ipcRenderer.on('transcode:wake-files', () => cb()); },
  transcodeOnAskClose: (cb) => { if (typeof cb === 'function') ipcRenderer.on('transcode:ask-close', () => cb()); },
  getPathForFile: (file) => { try { return webUtils.getPathForFile(file) || ''; } catch (_) { return ''; } },
});

const ICONS = {
  min: '<svg width="12" height="12" viewBox="0 0 12 12" aria-hidden="true"><path d="M1.5 6h9" fill="none" stroke="currentColor" stroke-width="1.15" stroke-linecap="round"/></svg>',
  max: '<svg class="zl-ico-max" width="12" height="12" viewBox="0 0 12 12" aria-hidden="true"><rect x="1.8" y="1.8" width="8.4" height="8.4" rx="1" fill="none" stroke="currentColor" stroke-width="1.1"/></svg>',
  restore: '<svg class="zl-ico-restore" width="12" height="12" viewBox="0 0 12 12" aria-hidden="true"><path d="M3.6 3.4V2.2c0-.5.4-.9.9-.9h5.3c.5 0 .9.4.9.9v5.3c0 .5-.4.9-.9.9H8.6" fill="none" stroke="currentColor" stroke-width="1.05"/><rect x="1.4" y="3.6" width="7" height="7" rx="1" fill="none" stroke="currentColor" stroke-width="1.05"/></svg>',
  close: '<svg width="12" height="12" viewBox="0 0 12 12" aria-hidden="true"><path d="M2 2l8 8M10 2l-8 8" fill="none" stroke="currentColor" stroke-width="1.15" stroke-linecap="round"/></svg>',
};

const MARK_DATA = 'data:image/png;base64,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';

const BAR_CSS = [
  // 固定顶栏横跨整个窗口（盖住滚动条最上面一段），页面用 padding-top 让出 38px。
  '#zl-shell-bar{display:grid;grid-template-columns:minmax(0,1fr) auto minmax(0,1fr);align-items:center;height:38px;padding:0;box-sizing:border-box;',
  'background:var(--bg,#0a0c10);color:var(--text,#f7faff);border-bottom:1px solid var(--border,rgba(255,255,255,.10));',
  '-webkit-app-region:drag;-webkit-user-select:none;user-select:none;position:fixed;top:0;left:0;width:100vw;z-index:2147483000;line-height:1;',
  'font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","Microsoft YaHei",sans-serif;}',
  // 滚动交给 body：body 从顶栏下方开始、自己滚，滚动条只出现在标题栏下面那段。
  // （直接在根窗口滚会把滑块画到顶栏高度上，压住顶栏右边。）
  'html.zl-shell-has-bar{overflow:hidden !important;background:var(--bg,#0a0c10) !important;}',
  'html.zl-shell-has-bar body{margin-top:38px !important;height:calc(100vh - 38px) !important;box-sizing:border-box !important;',
  'overflow-y:auto !important;overflow-x:hidden !important;padding-top:0 !important;}',
  '.zl-left{justify-self:start;display:flex;align-items:center;gap:7px;min-width:0;padding-left:12px;overflow:hidden;white-space:nowrap;}',
  '.zl-mark{width:23px;height:23px;border-radius:6px;flex:0 0 auto;display:block;object-fit:contain;-webkit-user-drag:none;user-select:none;box-shadow:0 0 10px var(--glow,rgba(76,141,255,.25));}',
  '.zl-brand{font-family:Georgia,"Times New Roman","Noto Serif",serif;font-size:15px;font-weight:600;letter-spacing:.045em;color:var(--text,#f7faff);}',
  '.zl-sub{font-family:inherit;font-size:11.5px;letter-spacing:.02em;color:var(--muted,#8e9aad);margin-left:1px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}',
  '.zl-clock{justify-self:center;font-family:var(--mono,"Cascadia Code","Consolas",ui-monospace,monospace);font-size:12px;letter-spacing:.06em;color:var(--muted,#8e9aad);font-variant-numeric:tabular-nums;white-space:nowrap;}',
  '.zl-clock b{font-weight:500;color:var(--text,#f7faff);}',
  '.zl-ctl{justify-self:end;align-self:stretch;display:flex;}',
  '#zl-shell-bar .zl-wbtn{appearance:none;-webkit-appearance:none;margin:0;padding:0;border:0;border-radius:0;background:transparent;color:var(--muted,#8e9aad);',
  'width:46px;height:38px;display:flex;align-items:center;justify-content:center;cursor:pointer;box-shadow:none;font:inherit;line-height:1;',
  'transition:background .15s ease,color .15s ease;-webkit-app-region:no-drag;outline:none;}',
  '#zl-shell-bar .zl-wbtn:hover{background:var(--hover,rgba(255,255,255,.06));color:var(--text,#f7faff);}',
  '#zl-shell-bar .zl-wbtn:active{background:var(--wash,rgba(76,141,255,.14));}',
  '#zl-shell-bar .zl-wbtn.zl-close:hover{background:#d64545;color:#fff;}',
  '#zl-shell-bar .zl-wbtn:focus-visible{outline:2px solid var(--accent,#4c8dff);outline-offset:-3px;}',
  '#zl-shell-bar .zl-wbtn svg{display:block;pointer-events:none;flex:0 0 auto;}',
  '#zl-shell-bar .zl-wbtn .zl-ico-restore{display:none;}',
  '#zl-shell-bar[data-max="1"] .zl-wbtn[data-act="max"] .zl-ico-max{display:none;}',
  '#zl-shell-bar[data-max="1"] .zl-wbtn[data-act="max"] .zl-ico-restore{display:block;}',
  '@media (max-width:640px){#zl-shell-bar{grid-template-columns:minmax(0,1fr) auto}.zl-clock{display:none}}',
  // 原生滚动条在深浅/自定义配色下都是系统灰白条，很抢眼；壳窗口里统一成细的、跟主题走的圆角条。
  // 只作用于 Electron 窗口（普通浏览器观众页不受影响）；一起看聊天记录原有的隐藏滚动条规则优先级更高，保持隐藏。
  'html.zl-shell-has-bar ::-webkit-scrollbar{width:10px;height:10px;background:transparent;}',
  'html.zl-shell-has-bar ::-webkit-scrollbar-track{background:transparent;}',
  'html.zl-shell-has-bar ::-webkit-scrollbar-thumb{background-color:var(--hairline,rgba(247,250,255,.2));',
  'background-color:color-mix(in srgb,var(--text,#f7faff) 22%,transparent);border-radius:999px;border:2px solid transparent;background-clip:content-box;}',
  'html.zl-shell-has-bar ::-webkit-scrollbar-thumb:hover{background-color:var(--accent,#4c8dff);}',
  'html.zl-shell-has-bar ::-webkit-scrollbar-thumb:active{background-color:var(--accent,#4c8dff);}',
  'html.zl-shell-has-bar ::-webkit-scrollbar-corner{background:transparent;}',
  'html.zl-shell-has-bar ::-webkit-scrollbar-button{display:none;width:0;height:0;}',
].join('\n');

function makeButton(label, act, svg, onClick) {
  const b = document.createElement('button');
  b.type = 'button';
  b.className = 'zl-wbtn' + (act === 'close' ? ' zl-close' : '');
  b.dataset.act = act;
  b.title = label;
  b.setAttribute('aria-label', label);
  b.innerHTML = svg;
  b.addEventListener('click', function (e) {
    e.preventDefault();
    e.stopPropagation();
    onClick();
  });
  return b;
}

function initTitlebar() {
  if (document.getElementById('zl-shell-bar') || !document.body) return;
  const path = location.pathname || '';
  const isWatch = path.indexOf('/watch/') === 0;
  const isTranscode = path.indexOf('/transcode') === 0;

  const style = document.createElement('style');
  style.id = 'zl-shell-style';
  style.textContent = BAR_CSS;
  (document.head || document.documentElement).appendChild(style);
  document.documentElement.classList.add('zl-shell-has-bar');

  const bar = document.createElement('div');
  bar.id = 'zl-shell-bar';
  bar.dataset.max = '0';

  const left = document.createElement('div');
  left.className = 'zl-left';
  const mark = document.createElement('img');
  mark.className = 'zl-mark';
  mark.alt = '';
  mark.draggable = false;
  mark.src = MARK_DATA;
  const brand = document.createElement('span');
  brand.className = 'zl-brand';
  brand.textContent = 'ZerolFS';
  left.appendChild(mark);
  left.appendChild(brand);
  if (isWatch || isTranscode) {
    const sub = document.createElement('span');
    sub.className = 'zl-sub';
    sub.textContent = isWatch ? '一起看' : '视频转码';
    left.appendChild(sub);
  }

  const clock = document.createElement('div');
  clock.className = 'zl-clock';
  const clockText = document.createElement('b');
  clock.appendChild(clockText);
  function paintClock() {
    const d = new Date();
    const p = function (n) { return (n < 10 ? '0' : '') + n; };
    clockText.textContent = p(d.getHours()) + ':' + p(d.getMinutes()) + ':' + p(d.getSeconds());
    clock.title = d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate());
  }
  paintClock();
  setInterval(paintClock, 1000);

  const ctl = document.createElement('div');
  ctl.className = 'zl-ctl';
  ctl.appendChild(makeButton('最小化', 'min', ICONS.min, function () { ipcRenderer.send('win:action', 'min'); }));
  const maxBtn = makeButton('最大化', 'max', ICONS.max + ICONS.restore, function () { ipcRenderer.send('win:action', 'max'); });
  ctl.appendChild(maxBtn);
  ctl.appendChild(makeButton('关闭', 'close', ICONS.close, function () { ipcRenderer.send('win:action', 'close'); }));

  bar.appendChild(left);
  bar.appendChild(clock);
  bar.appendChild(ctl);
  document.body.insertBefore(bar, document.body.firstChild);

  // 壳里也保证 Esc 能退出全屏（某些情况下 Chromium 的浏览器级 Esc 处理不走渲染进程）。
  document.addEventListener('keydown', function (e) {
    if (e.key !== 'Escape') return;
    const fe = document.fullscreenElement || document.webkitFullscreenElement;
    if (fe && fe.exitFullscreen) {
      e.preventDefault();
      try { fe.exitFullscreen().catch(function () {}); } catch (_) {}
    }
  }, true);

  ipcRenderer.on('win:maximized', function (_e, isMax) {
    bar.dataset.max = isMax ? '1' : '0';
    maxBtn.title = isMax ? '还原' : '最大化';
    maxBtn.setAttribute('aria-label', isMax ? '还原' : '最大化');
  });

  // 壳的底色跟着页面的 --bg 走：控制台在配色面板里拖颜色时也会实时变。
  let last = '';
  let timer = null;
  function sendBg() {
    clearTimeout(timer);
    timer = setTimeout(function () {
      const v = getComputedStyle(document.documentElement).getPropertyValue('--bg').trim();
      if (v && v !== last && /^#[0-9a-fA-F]{6}$/.test(v)) {
        last = v;
        ipcRenderer.send('win:bg', v);
      }
    }, 30);
  }
  new MutationObserver(sendBg).observe(document.documentElement, { attributes: true, attributeFilter: ['style', 'class'] });
  window.addEventListener('load', sendBg);
  sendBg();
}

if (document.readyState === 'loading') {
  window.addEventListener('DOMContentLoaded', initTitlebar);
} else {
  initTitlebar();
}
