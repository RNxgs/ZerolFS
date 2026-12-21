// @ts-nocheck
// 由 2.3.0 控制台页面脚本迁入（Vue 3 工程内模块）：已移除内联脚本与 ?t= 口令，
// 事件改用 data-ev 委托，受控资源改走 X-Token + blob。
import { readBootstrap } from '../shared/bootstrap';
import { ADMIN_TEMPLATE } from './admin-template';

export function mountAdmin(root) {
  const BOOT = readBootstrap();
  root.innerHTML = ADMIN_TEMPLATE.replace('__VERSION__', String(BOOT.version || ''));
const TOKEN = BOOT.token || '';
const H = {'X-Token': TOKEN};

// ---- 页内对话框（替代系统原生 confirm/alert/prompt，配色跟随主题） -------------
function uiDialog(opts){
  opts = opts || {};
  return new Promise(function(resolve){
    if(_uiDlg){ try{ _uiDlg.finish(null); }catch(e){} }
    const mask = document.createElement('div');
    mask.className = 'zfs-dlg-mask';
    const box = document.createElement('div');
    box.className = 'zfs-dlg';
    box.setAttribute('role', 'dialog');
    box.setAttribute('aria-modal', 'true');
    const title = document.createElement('h3');
    title.textContent = opts.title || 'ZerolFS';
    const msg = document.createElement('div');
    msg.className = 'zfs-dlg-msg';
    msg.textContent = String(opts.message == null ? '' : opts.message);
    box.appendChild(title);
    box.appendChild(msg);
    let input = null;
    if(opts.input){
      input = document.createElement('input');
      input.className = 'zfs-dlg-in';
      input.type = 'text';
      input.value = opts.value == null ? '' : String(opts.value);
      input.maxLength = 200;
      box.appendChild(input);
    }
    const acts = document.createElement('div');
    acts.className = 'zfs-dlg-acts';
    let done = false;
    let ctl = null;
    function finish(val){
      if(done) return;
      done = true;
      document.removeEventListener('keydown', onKey, true);
      try{ mask.remove(); }catch(e){}
      if(_uiDlg === ctl) _uiDlg = null;
      resolve(val);
    }
    const okb = document.createElement('button');
    okb.type = 'button';
    okb.className = 'btn' + (opts.danger ? ' warn' : '');
    okb.textContent = opts.okText || '确定';
    okb.addEventListener('click', function(){ finish(input ? input.value : true); });
    acts.appendChild(okb);
    if(opts.cancel !== false){
      const c = document.createElement('button');
      c.type = 'button';
      c.className = 'btn ghost';
      c.textContent = opts.cancelText || '取消';
      c.addEventListener('click', function(){ finish(input ? null : false); });
      acts.appendChild(c);
    }
    box.appendChild(acts);
    mask.appendChild(box);
    mask.addEventListener('mousedown', function(e){
      if(e.target === mask) finish(input ? null : false);
    });
    function onKey(e){
      if(e.key === 'Escape'){
        e.preventDefault(); e.stopPropagation();
        finish(input ? null : false);
      }else if(e.key === 'Enter' && (input ? document.activeElement === input : true)){
        e.preventDefault(); e.stopPropagation();
        finish(input ? input.value : true);
      }
    }
    ctl = { finish: finish };
    _uiDlg = ctl;
    document.addEventListener('keydown', onKey, true);
    document.body.appendChild(mask);
    setTimeout(function(){
      try{ (input || okb).focus(); if(input) input.select(); }catch(e){}
    }, 20);
  });
}
let _uiDlg = null;
function uiConfirm(message, opts){
  return uiDialog(Object.assign({message: message, cancel: true}, opts || {}));
}
function uiAlert(message, opts){
  return uiDialog(Object.assign({message: message, cancel: false, okText: '知道了'}, opts || {})).then(function(){});
}
function uiPrompt(message, value, opts){
  return uiDialog(Object.assign({message: message, input: true, value: value == null ? '' : value, cancel: true}, opts || {}));
}


// 图片悬停预览：事件委托，鼠标停在照片图标上浮出大图
const _authSrcCache = new Map();
function authBlobUrl(path){
  if(_authSrcCache.has(path)) return _authSrcCache.get(path);
  const p = fetch(path, {headers:H}).then(function(r){
    if(!r.ok) throw new Error('HTTP ' + r.status);
    return r.blob();
  }).then(function(b){ const u = URL.createObjectURL(b); _authSrcCache.set(path, u); return u; });
  _authSrcCache.set(path, p);
  return p;
}
function openAuth(path){
  // Electron 壳：由主进程补 X-Token 头打开受控预览窗口（口令不进 URL）。
  try{
    if(window.zerolfsShell && window.zerolfsShell.previewFile){
      window.zerolfsShell.previewFile(path).then(function(r){
        if(r && r.ok === false) uiAlert(r.msg || '打开预览失败');
      }).catch(function(e){ uiAlert('打开预览失败：' + ((e && e.message) || e)); });
      return;
    }
  }catch(e){}
  // 普通浏览器：先同步开新窗口（避免被弹窗拦截），取到 blob 后再把窗口导航过去。
  var w = null;
  try{ w = window.open('', '_blank'); }catch(e){}
  if(w){
    try{ w.document.title = '正在加载…'; w.document.body.textContent = '正在加载…'; }catch(e){}
  }
  Promise.resolve(authBlobUrl(path)).then(function(u){
    if(w && !w.closed){ try{ w.location.href = u; return; }catch(e){} }
    window.open(u, '_blank');
  }).catch(function(e){
    try{ if(w && !w.closed) w.close(); }catch(_e){}
    uiAlert('打开失败：' + ((e && e.message) || e));
  });
}
document.addEventListener('mouseover', function(e){
  const t = e.target.closest ? e.target.closest('.has-thumb') : null;
  if(!t) return;
  const box = document.getElementById('img-preview');
  if(!box) return;
  const r = t.getBoundingClientRect();
  let x = r.right + 10, y = Math.min(r.top - 8, window.innerHeight - 290);
  if(x + 275 > window.innerWidth) x = Math.max(8, r.left - 280);
  box.style.left = x + 'px';
  box.style.top = Math.max(8, y) + 'px';
  box.style.display = 'block';
  const path = t.dataset.authThumb;
  if(!path){ box.innerHTML = ''; return; }
  box.innerHTML = '<div style="padding:12px;color:var(--muted);font-size:12px">加载中…</div>';
  Promise.resolve(authBlobUrl(path)).then(function(u){
    if(box.style.display === 'block') box.innerHTML = '<img src="'+u+'" alt="">';
  }).catch(function(){
    box.innerHTML = '<div style="padding:12px;color:var(--muted);font-size:12px">预览失败</div>';
  });
});
document.addEventListener('mouseout', function(e){
  if(e.target.closest && e.target.closest('.has-thumb')){
    const box = document.getElementById('img-preview');
    if(box) box.style.display = 'none';
  }
});
async function saveOwner(){
  const name = document.getElementById('owner-name').value.trim().slice(0, 30);
  try{
    const r = await fetch('/api/owner', {method:'POST',
      headers:Object.assign({'Content-Type':'application/json'}, H),
      body: JSON.stringify({name: name})});
    const j = await r.json();
    if(!j.ok) uiAlert(j.msg || '保存失败');
    else ownerDirty = false;      // 存好了就允许 tick 回写，否则这里会一直挡住
    tick();
  }catch(e){ uiAlert('请求失败：' + e); }
}
// 防连点：同一个动作 1.5 秒内只认第一次。双击按钮、手抖点两下都不会再弹
// 第二个确认框 / 第二个选目录窗口。
function _once(key, ms){
  const now = Date.now();
  if((window['__once_' + key] || 0) > now) return false;
  window['__once_' + key] = now + (ms || 1500);
  return true;
}
async function act(path){
  try{
    const r = await fetch(path, {method:'POST', headers:H});
    const j = await r.json();
    if(!j.ok) uiAlert(j.msg || '操作失败');
    tick();
  }catch(e){ uiAlert('请求失败：' + e); }
}
async function postJSON(path, body){
  const r = await fetch(path, {method:'POST',
    headers: Object.assign({'Content-Type':'application/json'}, H),
    body: JSON.stringify(body || {})});
  const j = await r.json();
  if(!j.ok) throw new Error(j.msg || '操作失败');
  return j;
}
// 这两个在页面里挂了 onchange，之前一直没有实现（改了域名/双栈会被 tick 弹回去）
async function saveDomain(){
  const el = document.getElementById('n-domain'); if(!el) return;
  const host = el.value.trim();
  try{ await postJSON('/api/set-domain', {host: host}); }
  catch(e){ uiAlert('域名没保存上：' + ((e && e.message) || e)); }
  tick();
}
async function saveDual(){
  const el = document.getElementById('n-dual'); if(!el) return;
  try{ await postJSON('/api/set-dualstack', {on: !!el.checked}); }
  catch(e){ uiAlert('双栈没切换成功：' + ((e && e.message) || e)); }
  tick();
}
let roomVideosAt = 0, roomData = null, ownerName = '';
async function loadRoomVideos(force){
  const sel = document.getElementById('room-video');
  if(!sel) return;
  // 同一时刻只允许一次请求：15 秒节流和「额外分享变了强制刷新」可能撞在一起，
  // 两个响应回来的顺序不定，后到的会把先到的盖掉，下拉就闪一下旧名单
  if(roomVideosBusy){ if(force === true) roomVideosPending = true; return; }
  const now = Date.now();
  // 15 秒刷一次：分享目录里删掉/新加的视频很快就跟上了，
  // 又不会因为每 2.5 秒一轮就狂打接口
  if(!force && roomVideosAt && now - roomVideosAt < 15000) return;
  // 正在下拉里挑就不重建（会把已经展开的列表关掉），但要把节流清掉：
  // 不然用户点过一次下拉、焦点留在 select 上，清单就再也不刷新了——
  // 加了额外分享也看不见，看起来像「一起看列表根本没更新」。
  if(force !== true && document.activeElement === sel){ roomVideosAt = 0; return; }
  roomVideosAt = now;
  const keep = sel.value;
  roomVideosBusy = true;
  try{
    const r = await fetch('/api/room/videos', {headers:H});
    const j = await r.json();
    const items = (j && j.items) || [];
    if(!items.length){ sel.innerHTML = '<option value="">没有可播放的视频文件</option>'; return; }
    sel.innerHTML = items.map(function(it){
      let label;
      if(it.kind === 'precache'){
        // 已经转好的成品：源文件可能都不在了，但分片齐全，选中就能直接播
        label = (it.name || '(已缓存)') + ' · 来自预缓存';
      }else{
        // 来源只写「来自额外分享」：别名和文件名本来就一样，再念一遍纯属废话
        const src = it.where === '分享目录' ? '分享目录' : '来自额外分享';
        // 原生下拉的弹层宽度 = 最宽的一条 option：名称截到 30 字，
        // 否则一个 40+ 字的剧集文件夹名能把弹层横向撑出屏幕
        const base = it.name || it.where || '(未命名)';
        const nm = base.length > 30 ? base.slice(0, 29) + '…' : base;
        // 文件夹 = 整季连播，得让人一眼看出来这是「一整个文件夹」而不是一部片
        const ck = it.cached ? ' · 已缓存' : '';
        label = it.kind === 'dir'
          ? (nm + '（' + (it.count || 0) + ' 个视频）· ' + src + ck)
          : (nm + ' · ' + src + ck);
      }
      return '<option value="' + esc(it.path) + '" data-kind="' + esc(it.kind || '') + '">'
           + esc(label) + '</option>';
    }).join('');
    // 重排后把原来选中的那项选回来，别因为一轮刷新把别人挑好的片顶掉
    if(keep && items.some(function(it){ return it.path === keep; })) sel.value = keep;
    tickCfgBadge();     // 首次加载/选中项变化时，把「已缓存」角标补上
  }catch(e){
    if(!sel.options.length || !sel.value){
      sel.innerHTML = '<option value="">读取失败，刷新页面重试</option>';
    }
    roomVideosAt = 0;
  }finally{
    roomVideosBusy = false;
    // 这期间如果又被要求强制刷新（比如刚改完名），补一次
    if(roomVideosPending){ roomVideosPending = false; loadRoomVideos(true); }
  }
}
function fmtT(s){
  s = Math.max(0, Math.floor(s || 0));
  const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), x = s % 60;
  const p = function(n){ return n < 10 ? '0' + n : '' + n; };
  return h ? h + ':' + p(m) + ':' + p(x) : m + ':' + p(x);
}
// ---- 视频配置：选音轨 / 选字幕 / 预缓存 ----------------------------------
// 一部蓝光常有两条音轨（原音 + 国配）、几条字幕。默认只取第一条，
// 想听哪条、要不要字幕，在这里定；定好还能先整片转好，点播放直接秒开。
let cfgFor = '';      // 当前轨道清单对应哪个下拉值（换文件要重读）
let cfgPoll = 0;      // 预缓存进度轮询
let cfgLastSel = '';  // 上次查过缓存状态的文件（下拉值），用来避免每轮都打接口
let cfgHit = false;   // 当前选中的文件+配置是否已有缓存（决定按钮上的「已缓存」角标）
let cfgRunning = false;  // 是否正在预缓存（决定按钮是「预缓存」还是「取消」）

function cfgEl(){ return document.getElementById('cfg-audio'); }
function cfgSubEl(){ return document.getElementById('cfg-sub'); }
function cfgStEl(){ return document.getElementById('cfg-state'); }

function roomCfgOpen(){
  const box = document.getElementById('room-cfg');
  return !!box && box.style.display !== 'none';
}

// 当前选中的是不是「已缓存的成品」（value 形如 precache://...）
function roomSelectedKind(){
  const sel = document.getElementById('room-video');
  if(!sel || sel.selectedIndex < 0) return '';
  const o = sel.options[sel.selectedIndex];
  return (o && o.getAttribute('data-kind')) || '';
}

// 缓存成品的音轨/字幕在转的时候就已经定死，面板里只读，不能再选
function showCfgFixed(){
  cfgHit = true; cfgRunning = false;
  const a = cfgEl(), s = cfgSubEl(), st = cfgStEl();
  const btn = document.getElementById('cfg-pc');
  const wrap = document.getElementById('cfg-bar-wrap');
  if(a){ a.innerHTML = '<option>音轨已固定</option>'; a.disabled = true; }
  if(s){ s.innerHTML = '<option>字幕已固定</option>'; s.disabled = true; }
  if(btn){ btn.textContent = '已缓存'; btn.disabled = true; }
  if(wrap) wrap.style.display = 'none';
  if(st) st.textContent = '这份是转好的成品，直接建房间就能播（音轨/字幕在转的时候定死了）';
  paintCfgBtn();
}

function restoreCfgControls(){
  const a = cfgEl(), s = cfgSubEl(), btn = document.getElementById('cfg-pc');
  if(a) a.disabled = false;
  if(s) s.disabled = false;
  if(btn){ btn.disabled = false; btn.textContent = '预缓存'; }
}

// 「视频配置」按钮上的角标：面板收起来时也能一眼看出这部片已经缓存好。
// 「已缓存」放在文字**左边**，像状态灯一样先看到，再看按钮本身。
function paintCfgBtn(){
  const btn = document.getElementById('room-cfg-btn');
  if(!btn) return;
  const arrow = roomCfgOpen() ? '▴' : '▾';
  btn.innerHTML = (cfgHit
      ? '<span style="color:var(--ok)">已缓存</span><span style="opacity:.55"> · </span>'
      : '')
    + '视频配置 ' + arrow;
  btn.title = cfgHit
    ? '这部片的当前音轨/字幕已经预缓存，播放秒开'
    : '为这部片选音轨、字幕，也可以提前转好';
}

// 选中的视频变了才查一次（15 秒的清单刷新不会造成反复请求）
function tickCfgBadge(){
  const sel = document.getElementById('room-video');
  if(!sel || !sel.value){ cfgLastSel = ''; cfgHit = false; paintCfgBtn(); return; }
  if(roomSelectedKind() === 'precache'){
    cfgLastSel = sel.value; cfgHit = true; paintCfgBtn();
    if(roomCfgOpen()) showCfgFixed();
    return;
  }
  if(sel.value === cfgLastSel && roomCfgOpen()) return;
  cfgLastSel = sel.value;
  refreshCfgState();
}

function cfgValues(){
  const a = cfgEl(), s = cfgSubEl();
  const ai = a && a.value !== '' ? parseInt(a.value, 10) : null;
  const si = s && s.value !== '' ? parseInt(s.value, 10) : null;
  return {audio_index: (ai === null || isNaN(ai)) ? null : ai,
          sub_index:   (si === null || isNaN(si)) ? null : si};
}

function toggleRoomCfg(){
  const box = document.getElementById('room-cfg');
  const btn = document.getElementById('room-cfg-btn');
  if(!box) return;
  const open = box.style.display !== 'none';
  box.style.display = open ? 'none' : 'block';
  paintCfgBtn();
  if(!open){
    // 已转好的成品：音轨/字幕在转码时就定死了，这里只读展示，**绝不能去探源文件**
    // ——源可能早就改名/搬走了，探出来只会是「文件不存在，或不在分享范围内」。
    // 以前漏了这一支，展开面板要先等 ffprobe 超时，然后两个下拉永远卡在「读取中…」。
    if(roomSelectedKind() === 'precache'){ showCfgFixed(); return; }
    // 同一部片的轨道清单已经读过就不再探一遍（ffprobe 要读文件头）；
    // 但缓存状态每次都重新查——可能刚在别处转完了
    const sel = document.getElementById('room-video');
    if(sel && sel.value && cfgFor === sel.value) refreshCfgState();
    else loadRoomTracks();
  }
}

function roomVideoChanged(){
  // 换片了：轨道清单和选择都要重来（不同片的音轨 index 完全不同）
  cfgFor = '';
  cfgLastSel = '';
  if(roomSelectedKind() === 'precache'){ showCfgFixed(); return; }
  restoreCfgControls();
  if(roomCfgOpen()) loadRoomTracks();
  else refreshCfgState();     // 面板收着也要更新按钮上的「已缓存」角标
}

function cfgAudioLabel(t){
  const langs = {jpn:'日语', chi:'中文', eng:'英语', kor:'韩语', und:'未知语言'};
  const nm = t.title ? t.title : (langs[t.lang] || t.lang || '未知语言');
  const bits = [];
  if(t.codec) bits.push(String(t.codec).toUpperCase());
  if(t.channels) bits.push(t.channels + '声道');
  if(t.bitrate) bits.push(Math.round(t.bitrate / 1000) + 'k');
  return nm + (bits.length ? '（' + bits.join(' · ') + '）' : '');
}

function cfgSubLabel(t){
  const langs = {chi:'中文', jpn:'日语', eng:'英语', und:'未知'};
  const nm = t.title ? t.title : (langs[t.lang] || t.lang || '字幕');
  return nm + '（' + String(t.codec || '').toUpperCase() + '）';
}

async function loadRoomTracks(){
  const sel = document.getElementById('room-video');
  const a = cfgEl(), s = cfgSubEl(), st = cfgStEl();
  if(!a || !s || !st) return;
  const p = sel ? sel.value : '';
  if(!p){
    a.innerHTML = '<option value="">先在上方选一个视频</option>';
    s.innerHTML = '<option value="">—</option>';
    st.textContent = '';
    return;
  }
  // 预缓存条目没有「源文件」可探：音轨/字幕已经定死在缓存里了。
  // 兜在这里，任何调用方（换片、展开面板、刷新）都不会再去等一次 ffprobe。
  if(p.indexOf('precache://') === 0){ showCfgFixed(); return; }
  st.textContent = '正在读取音轨与字幕…';
  a.innerHTML = '<option value="">读取中…</option>';
  s.innerHTML = '<option value="">读取中…</option>';
  try{
    const r = await fetch('/api/media/tracks', {method:'POST',
      headers:Object.assign({'Content-Type':'application/json'}, H),
      body: JSON.stringify({path:p})});
    const j = await r.json();
    if(!j.ok){ st.textContent = j.msg || '读取失败'; return; }
    cfgFor = p;
    const audios = j.audio || [], subs = j.subs || [];
    // 音轨：先给「自动（第一条）」，再逐条列出。选「自动」等于不改任何东西，
    // 这样没动配置时建的房间和以前完全一样（缓存也能复用）。
    const aopts = ['<option value="">自动（第一条）</option>'];
    audios.forEach(function(t, i){
      aopts.push('<option value="' + t.index + '">' + esc(cfgAudioLabel(t))
               + (i === 0 ? ' · 第一条' : '') + '</option>');
    });
    a.innerHTML = aopts.join('');
    const sopts = ['<option value="">自动</option>'];
    subs.forEach(function(t){
      sopts.push('<option value="' + t.index + '"' + (t.text ? '' : ' disabled') + '>'
               + esc(cfgSubLabel(t)) + (t.text ? '' : ' · 图形字幕不可用') + '</option>');
    });
    sopts.push('<option value="-1">不加载字幕</option>');
    s.innerHTML = sopts.join('');
    st.textContent = (j.note ? j.note + ' · ' : '')
      + audios.length + ' 条音轨 · ' + subs.length + ' 条字幕';
    refreshCfgState();
  }catch(e){
    st.textContent = '请求失败：' + e;
  }
}

function cfgChanged(){ refreshCfgState(); }

// 把后端返回的任务状态铺到界面上：进度条、百分比、速度、剩余时间、按钮文字。
// 所有状态只有这一个出口，避免「文字和进度条各说各话」。
// 「第几条音轨 / 第几条字幕」——比「日语 + 第 3 条」直观（那个 3 是流号）
const CN_NUM = ['', '一', '二', '三', '四', '五', '六', '七', '八', '九', '十'];
function cfgOrdText(a, s){
  function one(v, head){
    if(v === 'auto') return head + '默认';
    if(v === 'none') return '不要字幕';
    const n = parseInt(v, 10);
    if(!n) return '';
    return head + '第' + (CN_NUM[n] || n) + '条';
  }
  return [one(a, '音轨'), one(s, '字幕')].filter(Boolean).join(' + ');
}

function applyCfgJob(job){
  const st = cfgStEl();
  const btn = document.getElementById('cfg-pc');
  const wrap = document.getElementById('cfg-bar-wrap');
  const bar = document.getElementById('cfg-bar');
  const state = (job && job.state) || 'none';
  const wasRunning = cfgRunning;
  cfgRunning = (state === 'running');
  if(state === 'running'){
    const pct = Math.max(0, Math.min(100, Number(job.pct) || 0));
    if(wrap) wrap.style.display = 'block';
    if(bar) bar.style.width = pct.toFixed(1) + '%';
    const bits = [pct.toFixed(1) + '%'];
    if(job.mbps) bits.push(job.mbps.toFixed(1) + ' MB/s');
    if(job.eta > 1) bits.push('剩余 ' + fmtT(job.eta));
    let line = '预缓存中：' + bits.join(' · ');
    if(pct < 0.5 && job.msg) line = '预缓存中：' + job.msg;
    if(st) st.textContent = line;
    if(btn) btn.textContent = '取消';
    cfgHit = false;
  }else{
    if(wrap) wrap.style.display = 'none';
    if(bar) bar.style.width = '0%';
    if(btn) btn.textContent = '预缓存';
    if(state === 'done'){
      cfgHit = true;
      // 说明用的是哪一套配置：用「第几条」而不是音轨名，和下拉里的顺序对得上
      const cfgTxt = cfgOrdText(job.a_ord, job.s_ord);
      if(st) st.textContent = '✓ 已缓存'
        + (cfgTxt ? '（' + cfgTxt + '）' : '') + ' · 点播放秒开';
    }else if(state === 'cancelled'){
      cfgHit = false;
      if(st) st.textContent = '已取消（没有留下半截缓存）';
    }else if(state === 'error'){
      cfgHit = false;
      if(st) st.textContent = '预缓存失败：' + (job.msg || '未知原因');
    }else{
      cfgHit = false;
      if(st) st.textContent = '未预缓存（第一次播放要等转码）';
    }
  }
  paintCfgBtn();
  // 刚转完一份：预缓存列表立刻刷新，不用等下一轮定时拉到
  if(state === 'done' && wasRunning) loadPrecacheList(true);
}

function scheduleCfgPoll(){
  if(cfgPoll) return;
  // 1 秒一次：后端 ffmpeg 每 0.5 秒吐一次真实进度，
  // 轮询太慢（原来 2.5 秒）会让进度条一顿一顿的。
  cfgPoll = setInterval(async function(){
    const sel = document.getElementById('room-video');
    if(!sel || !sel.value){ clearInterval(cfgPoll); cfgPoll = 0; return; }
    const v = cfgValues();
    try{
      const r = await fetch('/api/media/precache/status', {method:'POST',
        headers:Object.assign({'Content-Type':'application/json'}, H),
        body: JSON.stringify({path:sel.value, audio_index:v.audio_index, sub_index:v.sub_index})});
      const j = await r.json();
      const job = j.job || {};
      applyCfgJob(job);
      if(job.state !== 'running'){ clearInterval(cfgPoll); cfgPoll = 0; }
    }catch(e){ clearInterval(cfgPoll); cfgPoll = 0; }
  }, 1000);
}

async function refreshCfgState(){
  const sel = document.getElementById('room-video');
  if(!sel || !sel.value){ cfgHit = false; paintCfgBtn(); return; }
  // 已缓存的成品没有源文件可探测，状态就是「已缓存」
  if(roomSelectedKind() === 'precache'){ cfgHit = true; paintCfgBtn(); return; }
  const v = cfgValues();
  try{
    const r = await fetch('/api/media/precache/status', {method:'POST',
      headers:Object.assign({'Content-Type':'application/json'}, H),
      body: JSON.stringify({path:sel.value, audio_index:v.audio_index, sub_index:v.sub_index})});
    const j = await r.json();
    const job = j.job || {};
    applyCfgJob(job);
    if(job.state === 'running') scheduleCfgPoll();
  }catch(e){ cfgHit = false; paintCfgBtn(); }
}

// 同一个按钮两件事：没在转就是「预缓存」，在转就是「取消」
function precacheAction(){
  if(cfgRunning) cancelPrecache();
  else precacheNow();
}

async function cancelPrecache(){
  const sel = document.getElementById('room-video');
  const st = cfgStEl(), btn = document.getElementById('cfg-pc');
  if(!sel || !sel.value) return;
  const v = cfgValues();
  if(btn) btn.disabled = true;
  try{
    if(st) st.textContent = '正在取消…';
    const r = await fetch('/api/media/precache/cancel', {method:'POST',
      headers:Object.assign({'Content-Type':'application/json'}, H),
      body: JSON.stringify({path:sel.value, audio_index:v.audio_index, sub_index:v.sub_index})});
    const j = await r.json();
    if(!j.ok){ uiAlert(j.msg || '取消失败'); if(st) st.textContent = ''; }
  }catch(e){ uiAlert('请求失败：' + e); }
  finally{ if(btn) btn.disabled = false; }
}

async function precacheNow(){
  const sel = document.getElementById('room-video');
  const st = cfgStEl(), btn = document.getElementById('cfg-pc');
  if(!sel || !sel.value){ uiAlert('先在上方选一个视频'); return; }
  const v = cfgValues();
  if(!await uiConfirm('按当前音轨/字幕把整部片先转好？\n\n· 以后点播放秒开，进度条可以随便拖\n· 视频不重编码（画质不变），只转音频和切片\n· 要花几分钟，占的空间接近原片\n\n之后随时可以清掉。')) return;
  if(btn) btn.disabled = true;
  try{
    const r = await fetch('/api/media/precache', {method:'POST',
      headers:Object.assign({'Content-Type':'application/json'}, H),
      body: JSON.stringify({path:sel.value, audio_index:v.audio_index, sub_index:v.sub_index})});
    const j = await r.json();
    if(!j.ok){ uiAlert(j.msg || '启动失败'); return; }
    applyCfgJob({state:'running', pct:0, msg:'准备中…'});
    scheduleCfgPoll();
  }catch(e){ uiAlert('请求失败：' + e); }
  finally{ if(btn) btn.disabled = false; }
}

// ---- 预缓存视频列表：所有已转好的缓存 + 视频信息 + 删除 -----------------
let pcListAt = 0, pcListBusy = false, pcListPending = false, pcListRendered = false;
let pcListSig = '', pcListData = null;
function pcInfoLine(it){
  const f = it.info || {};
  const bits = [];
  if(f.w && f.h) bits.push(f.w + '×' + f.h);
  if(f.codec) bits.push(f.codec);
  if(f.fps) bits.push((Math.round(Number(f.fps) * 100) / 100) + ' fps');
  const dur = Number(it.duration || f.dur || 0);
  if(dur > 0) bits.push(fmtT(dur));
  if(f.ch) bits.push(f.ch + ' 声道');
  if(f.br) bits.push(Number(f.br).toFixed(1) + ' Mbps');
  return bits.length ? bits.join(' · ') : '暂无视频信息';
}
function pcTrackLine(it){
  let s;
  if(it.s_ord === 'none') s = '不加载';
  else if(it.s_ord === 'auto') s = '自动';
  else if(/^\d+$/.test(String(it.s_ord || ''))) s = '第 ' + it.s_ord + ' 条';
  else s = it.sub_label || '-';
  if(it.sub_label && it.sub_label.indexOf('第 ') !== 0 && it.sub_label !== '不加载'){
    s += '（' + it.sub_label + '）';
  }
  return '音轨：' + (it.audio_label || '-') + ' ｜ 字幕：' + s;
}
function renderPrecacheList(j){
  pcListData = j || {items: []};
  const box = document.getElementById('pc-list');
  const sum = document.getElementById('pc-sum');
  if(!box) return;
  const items = (pcListData && pcListData.items) || [];
  const sig = items.map(function(it){
    const f = it.info || {};
    return [it.rel, it.src_state, it.size, it.duration, f.w, f.h, f.br,
            it.audio_label, it.sub_label].join('|');
  }).join(';');
  if(sig === pcListSig && pcListRendered) return;
  pcListSig = sig;
  pcListRendered = true;
  if(!items.length){
    box.innerHTML = '<div class="muted" style="font-size:12.5px">还没有预缓存视频。在「一起看」里选好片，展开「视频配置」点「预缓存」。</div>';
    if(sum) sum.textContent = '';
    return;
  }
  box.innerHTML = items.map(function(it){
    const tags = ['<span class="tag sky">' + esc(humanSize(it.size || 0)) + '</span>'];
    if(it.src_state === 'changed') tags.push('<span class="tag red">源已变 · 会重转</span>');
    else if(it.src_state === 'missing') tags.push('<span class="tag gray">源文件不在</span>');
    const foot = [];
    if(it.src_name) foot.push('源：' + it.src_name);
    if(it.created) foot.push('缓存于 ' + it.created);
    foot.push('目录：' + it.rel);
    return '<div class="pcitem"><div class="pcbody">'
      + '<div class="row" style="gap:6px"><span class="pcname">' + esc(it.film)
      + '</span>' + tags.join('') + '</div>'
      + '<div class="pcmeta">' + esc(pcInfoLine(it)) + '</div>'
      + '<div class="pcmeta">' + esc(pcTrackLine(it)) + '</div>'
      + '<div class="pcmeta">' + esc(foot.join(' · ')) + '</div>'
      + '</div>'
      + '<button class="btn warn" style="flex:0 0 auto;padding:4px 10px" data-rel="'
      + esc(it.rel) + '" data-ev="e1" data-evt="click">删除</button></div>';
  }).join('');
  if(sum) sum.textContent = '共 ' + items.length + ' 份 · 合计 '
    + humanSize(pcListData.total || 0) + ' · 预缓存目录 ' + (pcListData.root || '');
}
async function loadPrecacheList(force){
  if(pcListBusy){ if(force === true) pcListPending = true; return; }
  const now = Date.now();
  if(!force && pcListAt && now - pcListAt < 15000) return;
  pcListAt = now;
  pcListBusy = true;
  try{
    const r = await fetch('/api/media/precache/list', {headers:H});
    const j = await r.json();
    if(!j.ok) throw new Error(j.msg || '读取失败');
    renderPrecacheList(j);
  }catch(e){
    pcListAt = 0;
    const box = document.getElementById('pc-list');
    if(box && !pcListRendered) box.innerHTML = '<div class="muted" style="font-size:12.5px">预缓存列表读取失败，稍后自动重试</div>';
  }finally{
    pcListBusy = false;
    if(pcListPending){ pcListPending = false; loadPrecacheList(true); }
  }
}
async function deletePrecache(rel){
  if(!rel || !_once('pcdelete')) return;
  const it = ((pcListData && pcListData.items) || []).find(function(x){ return x.rel === rel; });
  const nm = it ? (it.film + ' / ' + it.sel) : rel;
  if(!await uiConfirm('删除这份预缓存？\n\n' + nm + '\n\n只删转好的缓存，不会动原视频；以后要秒开需要重新预缓存。')) return;
  try{
    const r = await fetch('/api/media/precache/delete', {method:'POST',
      headers:Object.assign({'Content-Type':'application/json'}, H),
      body: JSON.stringify({rel: rel})});
    const j = await r.json();
    if(!j.ok){ uiAlert(j.msg || '删除失败'); return; }
    loadPrecacheList(true);
    loadRoomVideos(true);     // 源还在的条目摘掉「已缓存」标记；precache:// 条目退场
    refreshCfgState();        // 当前选中这部片的「已缓存」角标跟着更新
  }catch(e){ uiAlert('请求失败：' + e); }
}

async function createRoom(){
  const sel = document.getElementById('room-video');
  const p = sel ? sel.value : '';
  if(!p){ uiAlert('先在左边选一个视频'); return; }
  const ti = document.getElementById('room-title');
  const title = ti ? ti.value.trim().slice(0, 40) : '';
  const cfg = cfgValues();      // 视频配置里选的音轨/字幕（没开面板就是「自动」）
  const norm = v => (v === undefined || v === null || v === '' ? null : v);
  const sameFile = !!(roomData && roomData.path && roomData.path === p);
  // 缓存成品的音轨/字幕是固定的，没有「改了配置」这回事，只比路径
  const sameCfg = sameFile && (roomSelectedKind() === 'precache'
      || (norm(roomData.audio_index) === cfg.audio_index
          && norm(roomData.sub_index) === cfg.sub_index));
  if(sameFile && sameCfg){
    // 同一个条目 + 同一套音轨/字幕：只是改片名，不重建、不换链接、
    // 不打断正在看的人；片名没变就不用动
    const shown = title || (roomData.file || '');
    if(roomData.name === shown){
      uiAlert('现在播的就是这个。要换就选另一个，再点「换成这部」；要改片名就改下面的片名框。');
      return;
    }
    try{
      const r = await fetch('/api/room/rename', {method:'POST',
        headers:Object.assign({'Content-Type':'application/json'}, H),
        body: JSON.stringify({title:title})});
      const j = await r.json();
      if(!j.ok){ uiAlert(j.msg || '改片名失败'); return; }
      tick();
    }catch(e){ uiAlert('请求失败：' + e); }
    return;
  }else if(roomData){
    // 换片、或者换了音轨/字幕：都得重建。换了音轨还走「改片名」那条路，
    // 房间看起来没动、实际声音还是老的——这是最容易踩的坑。
    const why = sameFile
      ? '你改了音轨/字幕，需要重建房间才会生效：正在看的人会断开，旧链接立刻失效。继续？'
      : '换片会结束当前房间：正在看的人会断开，旧链接立刻失效。继续？';
    if(!await uiConfirm(why)) return;
  }
  try{
    const r = await fetch('/api/room/create', {method:'POST',
      headers:Object.assign({'Content-Type':'application/json'}, H),
      body: JSON.stringify({path:p, title:title,
                            audio_index:cfg.audio_index, sub_index:cfg.sub_index})});
    const j = await r.json();
    if(!j.ok){
      // 多半是文件刚被删/改名：立刻重拉清单，把这一项从下拉里去掉
      loadRoomVideos(true);
      uiAlert(j.msg || '创建失败');
      return;
    }
    tick();
  }catch(e){ uiAlert('请求失败：' + e); }
}
function roomText(){
  const R = roomData;
  if(!R || !R.urls) return '';
  return '你好，' + (ownerName ? '「' + ownerName + '」' : '') + '邀请你一起看《' + R.name + '》\n\n'
    + R.urls.watch + '\n\n复制以上链接到浏览器打开。';
}
function openTranscode(){
  var bridge = window.zerolfsShell;
  if(bridge && bridge.openTranscode){
    bridge.openTranscode().then(function(res){
      if(res && res.ok === false) uiAlert(res.msg || '打开转码窗口失败');
    }).catch(function(e){ uiAlert('打开转码窗口失败：' + ((e && e.message) || e)); });
    return;
  }
  window.open('/transcode', '_blank');
}
function openRoom(){
  if(!(roomData && roomData.urls)) return;
  var bridge = window.zerolfsShell;
  if(bridge && bridge.openParty){
    // 桌面壳里：房主一起看开在应用自己的窗口里；观众链接不变。
    bridge.openParty(roomData.urls.local || roomData.urls.host).then(function(res){
      if(res && res.ok === false) uiAlert(res.msg || '打开一起看窗口失败');
    }).catch(function(e){ uiAlert('打开一起看窗口失败：' + ((e && e.message) || e)); });
    return;
  }
  window.open(roomData.urls.host, '_blank');
}
function copyRoom(){
  const t = roomText();
  if(!t) return;
  copyText(t).then(function(ok){
    if(!ok) uiPrompt('复制失败，手动复制这段：', t);
  });
}
async function stopRoom(){
  if(!_once('stoproom')) return;
  if(!await uiConfirm('结束这个房间？链接会立刻失效，正在看的人会断开。')) return;
  try{
    const r = await fetch('/api/room/stop', {method:'POST', headers:H});
    const j = await r.json();
    if(!j.ok) uiAlert(j.msg || '操作失败');
    tick();
  }catch(e){ uiAlert('请求失败：' + e); }
}
let roomSig = '';
function renderRoom(R){
  roomData = R || null;
  const pick = document.getElementById('room-pick');
  const live = document.getElementById('room-live');
  const btn = document.getElementById('room-btn');
  const hint = document.getElementById('room-hint');
  if(!pick || !live) return;
  if(!R){
    roomSig = '';
    live.style.display = 'none';
    live.innerHTML = '';
    if(btn) btn.textContent = '创建房间';
    if(hint) hint.style.display = '';
    if(hint) hint.textContent = '链接发给朋友，他们点开自动跟上你的进度。选文件夹就是整季连播'
      + '（房主进房间后右侧能换集），选单个文件就是一部片。';
    loadRoomVideos(false);
    return;
  }
  live.style.display = '';
  // 房间开着的时候选择框也留着：想换一部就不用先点「结束」再重来
  const ti = document.getElementById('room-title');
  // 刷新页面后把当前片名回填到输入框，换片时不会把自定义片名弄丢
  if(ti && !ti.value && document.activeElement !== ti
     && R.title && R.title !== R.file) ti.value = R.title;
  if(btn) btn.textContent = '换成这部';
  // 房间开着时不再摆那行「正在播《…》」的提醒（占地方，也不常看）
  if(hint){ hint.textContent = ''; hint.style.display = 'none'; }
  loadRoomVideos(false);
  const ms = R.members || [];
  // 成员姓名也进签名：房主/观众改昵称后，在线成员列表要跟着重绘
  const sig = [R.rid, R.ver, R.playing, R.name, R.ep,
               ms.map(function(m){ return m.name + (m.host ? '~' : '') + '|' + (m.ip || ''); }).join(',')].join('|');
  if(sig !== roomSig){
    roomSig = sig;
    live.innerHTML =
      '<div style="word-break:break-all;font-size:13.5px">' + esc(R.name) + '</div>'
      + '<div class="row" style="justify-content:space-between;margin-top:8px">'
        + '<div style="display:flex;align-items:center;gap:7px;font-size:13px">'
          + '<span class="dotblink" style="width:7px;height:7px;border-radius:50%;background:var(--ok);display:inline-block"></span>'
          + '进行中 · ' + ms.length + ' 人在线</div>'
        + '<span class="mono" style="font-size:13px" id="room-clock"></span>'
      + '</div>'
      + ((R.eps && R.eps.length > 1)
          ? '<div class="muted" style="font-size:12.5px;margin-top:2px">第 ' + ((R.ep || 0) + 1)
            + ' 集 / 共 ' + R.eps.length + ' 集 · ' + esc(R.file || '') + '</div>'
          : '')
      + '<div class="muted" style="font-size:12.5px;margin-top:4px">'
        + (ms.length ? ms.map(function(m){
              var t = esc(m.name) + (m.host ? '（房主）' : '');
              if (m.ip) {
                t += ' <span class="mono" style="font-size:11.5px">' + esc(m.ip) +
                     (m.region ? '·' + esc(m.region) : '') + '</span>';
              }
              return t;
            }).join('<br>')
                     : '还没有人进来')
      + '</div>'
      + '<div class="row" style="margin-top:12px">'
        + '<button class="btn" data-ev="e2" data-evt="click">进入房间</button>'
        + '<button class="btn ghost" data-ev="e3" data-evt="click">复制链接</button>'
        + '<button class="btn warn" data-ev="e4" data-evt="click">结束</button>'
      + '</div>';
  }
  const c = document.getElementById('room-clock');
  if(c) c.textContent = fmtT(R.playing ? (R.t + Math.max(0, Date.now()/1000 - R.wall) * R.rate) : R.t);
}
function copyText(t){
  if(window.zerolfsShell && window.zerolfsShell.copyText){
    return window.zerolfsShell.copyText(t).then(function(ok){ return !!ok; },
                                              function(){ return false; });
  }
  if(navigator.clipboard && window.isSecureContext){
    return navigator.clipboard.writeText(t).then(function(){ return true; },
                                                 function(){ return false; });
  }
  try{
    const ta = document.createElement('textarea');
    ta.value = t;
    ta.setAttribute('readonly', '');
    ta.style.position = 'fixed';
    ta.style.top = '-1000px';
    ta.style.opacity = '0';
    document.body.appendChild(ta);
    ta.select();
    ta.setSelectionRange(0, t.length);
    const ok = document.execCommand('copy');
    document.body.removeChild(ta);
    return Promise.resolve(ok);
  }catch(e){
    return Promise.resolve(false);
  }
}
function copyIt(t, el){
  copyText(t).then(function(ok){
    if(!ok){
      uiPrompt('自动复制被浏览器拦截了，请按 Ctrl+C 复制：', t);
      return;
    }
    const b = el || (window.event && window.event.target);
    if(!b || !b.textContent) return;
    const old = b.textContent;
    b.textContent = '已复制';
    setTimeout(function(){ b.textContent = old; }, 1200);
  });
}
async function shareText(code, url){
  // 拿「问候 + 链接 + 文件清单」整段文案；接口不通就退回只复制链接（总比什么都没有强）
  try{
    const r = await fetch('/api/share-text', {method:'POST',
      headers:Object.assign({'Content-Type':'application/json'}, H),
      body: JSON.stringify({code: code || '', url: url || ''})});
    const j = await r.json();
    if(j && j.ok && j.text) return j.text;
  }catch(e){}
  return url || '';
}
function copyShare(code, url, el){
  shareText(code, url).then(function(t){ copyIt(t, el); });
}
const lastHTML = {};
function hasSelectionIn(el){
  // 只有「选区落在这个元素里」才跳过重绘。以前是全页有任何选区就整轮停更，
  // 复制链接后（选区还在）新口令能一直不出现。
  if(!el) return false;
  const sel = window.getSelection && window.getSelection();
  if(!sel || !sel.rangeCount || String(sel).length === 0) return false;
  try{
    const r = sel.getRangeAt(0);
    return el.contains(r.startContainer) || el.contains(r.endContainer);
  }catch(e){ return true; }   // 拿不准就保守跳过这一轮
}
function setHTML(id, html){
  const el = document.getElementById(id);
  if(!el) return false;
  if(lastHTML[id] === html) return false;          // 内容没变，不重绘
  if(hasSelectionIn(el)) return false;             // 正在选这个区域里的文字，这一轮先不动
  el.innerHTML = html;
  lastHTML[id] = html;
  return true;
}
function setText(id, text){
  const el = document.getElementById(id);
  if(!el) return false;
  const t = String(text);
  if(el.textContent === t) return false;
  if(hasSelectionIn(el)) return false;
  el.textContent = t;
  return true;
}
function esc(s){return String(s).replace(/[&<>"']/g,function(c){
  return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];});}
function humanSize(n){
  const u = ['B','KB','MB','GB','TB'];
  let i = 0;
  while(n >= 1024 && i < u.length - 1){ n /= 1024; i++; }
  return (i === 0 ? n.toFixed(0) : n.toFixed(1)) + ' ' + u[i];
}
function fmtSpeed(bps){
  bps = bps || 0;
  if(bps >= 1048576) return (bps/1048576).toFixed(1) + ' MB/s';
  if(bps >= 1024) return (bps/1024).toFixed(0) + ' KB/s';
  return bps.toFixed(0) + ' B/s';
}
function fmtDur(s){
  s = Math.max(0, Number(s) || 0);
  if(s >= 86400) return Math.floor(s/86400) + ' 天 ' + Math.floor((s%86400)/3600) + ' 小时';
  if(s >= 3600) return Math.floor(s/3600) + ' 小时 ' + Math.floor((s%3600)/60) + ' 分';
  if(s >= 60) return Math.floor(s/60) + ' 分 ' + Math.round(s%60) + ' 秒';
  return s.toFixed(1) + ' 秒';
}
function fmtClock(ts){
  try{ return new Date(ts*1000).toLocaleTimeString('zh-CN', {hour12:false}); }catch(e){ return ''; }
}
function fmtLeft(s){
  s = Math.max(0, Number(s) || 0);
  if(s <= 0) return '即将失效';
  if(s < 60) return '不到 1 分钟';
  if(s < 3600) return Math.floor(s/60) + ' 分钟';
  if(s < 86400) return Math.floor(s/3600) + ' 小时';
  return Math.floor(s/86400) + ' 天';
}
function baseName(p){
  const i = Math.max(p.lastIndexOf('/'), p.lastIndexOf(String.fromCharCode(92)));
  return i >= 0 ? p.slice(i + 1) : p;
}
function scopeText(t){
  if(t.session) return '常驻口令 · 全部权限';
  if(!t.scopes || !t.scopes.length){
    // 没有权限但带留言 = 纯文字链接，不是失效
    return (t.note && String(t.note).trim()) ? '仅留言（打开只看到这段话）' : '权限已空（链接失效）';
  }
  const noPlay = t.noplay || [];
  return t.scopes.map(function(s){
    let n;
    if(s === 'share') n = '分享目录';
    else if(s === 'upload') n = '可上传';
    else if(s.indexOf('extra:') === 0) n = baseName(s.slice(6));
    else n = s;
    return n + (noPlay.indexOf(s) >= 0 ? '（禁播）' : '');
  }).join('、');
}
function addrRow(lbl, url){
  return '<div class="addr"><span class="lbl">'+lbl+'</span>'+
    '<span class="val mono">'+esc(url)+'</span>'+
    '<button class="btn ghost" data-u="'+esc(url)+'" data-ev="e5" data-evt="click">复制</button></div>';
}
function tokRow(t, bases, qlimit){
  // 「下载一次」和「有效期」可以同时存在：以前只显示次数，有效期被悄悄藏掉了
  let desc = '固定口令（config.json 里写的）';
  if(!t.session){
    const parts = [];
    if(t.uses > 0) parts.push('剩 ' + t.uses + ' 次');
    if(t.expires) parts.push('剩 ' + fmtLeft(t.left));
    desc = parts.length ? parts.join(' · ') : '永久';
  }
  let links = '';
  bases.forEach(function(b){
    const url = b.url + (t.code ? ('?k=' + encodeURIComponent(t.code)) : '');
    links += '<div class="row" style="margin-top:5px">'+
      '<span class="pill">'+esc(b.short || b.label)+'</span>'+
      '<span class="mono" style="flex:1;min-width:0;font-size:12px">'+esc(url)+'</span>'+
      '<button class="btn ghost" data-u="'+esc(url)+'" data-c="'+esc(t.code || '')+
      '" data-ev="e6" data-evt="click" title="复制整段分享文案（含文件清单）">复制</button></div>';
  });
  return '<div class="tok"><div class="row" style="justify-content:space-between;align-items:flex-start">'+
    '<div style="flex:1;min-width:0">'+
    '<span class="code">'+esc(t.code)+'</span> <span class="tag gray">'+desc+'</span>'+
    (t.label && ['下载一次','永久','自定义'].indexOf(t.label) < 0
      ? ' <span class="tag sky">'+esc(t.label)+'</span>' : '')+
    '<div class="meta">'+esc(scopeText(t))+'</div>'+
    (qlimit && t.today_upload
      ? '<div class="meta">今日上传 ' + humanSize(t.today_upload) + ' / ' + humanSize(qlimit) + '</div>' : '')+
    (t.note ? '<div class="meta" style="white-space:pre-wrap">留言：'+esc(t.note)+'</div>' : '')+
    links+
    '</div><div style="padding-left:8px">'+
    (t.session ? '' :
      '<div class="row" style="justify-content:flex-end">'+
      '<button class="btn ghost" data-c="'+esc(t.code)+'" data-ev="e7" data-evt="click">权限</button>'+
      '<button class="btn warn" data-c="'+esc(t.code)+'" data-ev="e8" data-evt="click">作废</button>'+
      '</div>')+
    '</div></div></div>';
}
const ICO_FOLDER = '<svg class="kindico" viewBox="0 0 16 16" width="15" height="15" aria-hidden="true"><path d="M1.6 4.2A1.2 1.2 0 0 1 2.8 3h3.1l1.3 1.6h5.9a1.2 1.2 0 0 1 1.2 1.2v6A1.2 1.2 0 0 1 13.1 13H2.8A1.2 1.2 0 0 1 1.6 11.8z" fill="var(--link)" stroke="var(--sapphire)" stroke-width=".8"/></svg>';
const ICO_FILE = '<svg class="kindico" viewBox="0 0 16 16" width="15" height="15" aria-hidden="true"><path d="M4 1.5h5.2l3.3 3.3V14a.8.8 0 0 1-.8.8H4a.8.8 0 0 1-.8-.8V2.3A.8.8 0 0 1 4 1.5z" fill="none" stroke="var(--link)" stroke-width="1.1"/><path d="M9.2 1.5v3.3h3.3" fill="none" stroke="var(--link)" stroke-width="1.1"/></svg>';
function extraRow(e){
  const isDir = e.kind !== 'file';
  const miss = !!e.missing;
  // 文件夹照旧；单个文件按类型标：视频文件 / 音频文件 / 图片文件 / 压缩包 / 文档 / 其他文件
  const desc = miss ? '文件不在了（已改名或删除）'
    : (isDir ? ('文件夹 · ' + e.count + ' 个文件') : (e.ftype || '其他文件'));
  let name;
  const dname = shortName(baseName(e.path), 30);
  const deadStyle = miss ? ' style="opacity:.55;text-decoration:line-through"' : '';
  if(isDir){
    name = '<span class="sname" style="cursor:pointer"'+deadStyle+' data-p="'+esc(e.path)+
      '" data-ev="e9" data-evt="click" title="点开浏览内容">'+esc(dname)+'</span>';
  } else {
    name = '<span class="sname" style="cursor:pointer"'+deadStyle+
      ' data-auth="/api/file?path='+esc(encodeURIComponent(e.path))+
      '" data-ev="e10" data-evt="click" title="点开预览">'+esc(dname)+'</span>';
  }
  return '<div class="tok"><div class="row" style="justify-content:space-between">'+
    '<div style="flex:1;min-width:0">'+(isDir?ICO_FOLDER:kindIcon(baseName(e.path), e))+ name + ' '+
    '<span class="tag '+(miss?'red':(isDir?'amber':'blue'))+'">'+desc+'</span>'+
    '<div class="meta mono" style="font-size:12px">'+esc(e.path)+'</div></div>'+
    '<div class="row" style="flex:0 0 auto">'+
    (miss ? '' : '<button class="btn ghost" data-p="'+esc(e.path)+'" data-ev="e11" data-evt="click">打开</button>')+
    '<button class="btn warn" data-p="'+esc(e.path)+'" data-ev="e12" data-evt="click">移除</button>'+
    '</div></div>' + ((isDir && !miss) ? browseRows(e.path, 14) : '');
}
function smooth(hist){
  return hist.map(function(v, i){
    const p = (hist[i-1] !== undefined) ? hist[i-1] : v;
    const n = (hist[i+1] !== undefined) ? hist[i+1] : v;
    return p*0.25 + v*0.5 + n*0.25;
  });
}
function drawCurve(hist){
  const c = document.getElementById('ac-chart');
  if(!c || !c.getContext) return;
  const w = c.clientWidth || 420, h = 70;
  if(c.width !== w) c.width = w;
  if(c.height !== h) c.height = h;
  const g = c.getContext('2d');
  const tok = function(n){ return getComputedStyle(document.documentElement).getPropertyValue(n).trim(); };
  g.clearRect(0, 0, w, h);
  g.strokeStyle = 'rgba(169,211,255,.18)';
  g.beginPath(); g.moveTo(0, h-0.5); g.lineTo(w, h-0.5); g.stroke();
  const pts = smooth(hist || []);
  if(pts.length < 2){
    g.fillStyle = tok('--muted'); g.font = '11px sans-serif';
    g.fillText('速度曲线（开始下载后出现）', 8, 16);
    return;
  }
  const peak = Math.max.apply(null, pts);
  const max = peak * 1.15 || 1;
  const px = function(i){ return i * (w / (pts.length - 1)); };
  const py = function(v){ return h - 6 - (v / max) * (h - 14); };
  g.beginPath();
  pts.forEach(function(v, i){ i ? g.lineTo(px(i), py(v)) : g.moveTo(px(0), py(v)); });
  g.strokeStyle = tok('--link'); g.lineWidth = 1.6; g.stroke();
  g.lineTo(px(pts.length-1), h-6); g.lineTo(0, h-6); g.closePath();
  g.fillStyle = 'rgba(169,211,255,.12)'; g.fill();
  g.font = '10.5px sans-serif';
  g.fillStyle = tok('--muted');
  g.fillText('峰值 ' + fmtSpeed(peak), 4, 12);
  const label = '当前 ' + fmtSpeed(pts[pts.length-1]);
  g.fillText(label, w - g.measureText(label).width - 4, 12);
}
function ipLabel(ip, region){
  // 完整显示（Natter 前缀照常），点击复制的是纯 IP
  const pure = ip.replace(/^(?:Natter|ZerolSTUN)·/, '');
  let s = '<span class="ipfull mono" title="点击复制 IP" data-ip="'+esc(pure)+'" '+
          'data-ev="e13" data-evt="click">'+esc(ip)+'</span>';
  if(region) s += ' <span class="muted">(' + esc(region) + ')</span>';
  return s;
}
function renderShareItems(items){
  let h = '', more = 0;
  (items || []).forEach(function(it){
    if(it.more){ more = it.more; return; }
    if(it.dir){
      h += '<div class="sitem" data-ev="e9" data-evt="click" data-p="'+esc(it.path)+'">'+
        ICO_FOLDER +
        '<span class="sname" style="cursor:pointer">'+esc(it.name)+'</span>'+
        '<span class="meta mono">'+(it.count + (it.count_capped ? '+' : '') + ' 项')+'</span></div>' +
        browseRows(it.path, 14);
    } else {
      h += '<div class="sitem">'+kindIcon(it.name, it)+
        '<span class="sname" style="cursor:pointer" data-auth="/api/file?path='+esc(encodeURIComponent(it.path))+'" data-ev="e10" data-evt="click" >'+esc(shortName(it.name))+'</span>'+
        '<span class="meta mono">'+humanSize(it.size)+'</span></div>';
    }
  });
  if(more) h += '<div class="muted" style="font-size:12px">…还有 ' + more + ' 项未列出</div>';
  setHTML('share-items', h || '<div class="muted" style="font-size:12.5px">分享目录是空的</div>');
}
let browseCache = {};
const browseAt = {};
const expandedDirs = {};
async function toggleBrowse(p, ev){
  if(ev) ev.stopPropagation();
  if(expandedDirs[p]){ expandedDirs[p] = false; tick(); return; }
  expandedDirs[p] = true;
  // 缓存 5 秒过期：以前是「取过一次就永久用」，往目录里加了文件，
  // 收起再展开还是旧列表，只能刷新整页。
  const fresh = browseCache[p] !== undefined && (Date.now() - (browseAt[p] || 0) < 5000);
  if(!fresh){
    browseCache[p] = null;   // 读取中
    tick();                  // 先把「读取中…」画出来，别等请求回来才有反馈
    try{
      const r = await fetch('/api/browse?path=' + encodeURIComponent(p), {headers:H});
      const j = await r.json();
      if(!r.ok || !j.ok){
        // 目录被删/没权限/接口报错：以前一律当空文件夹，看着像文件没了
        browseCache[p] = {err: (j && j.msg) || ('读取失败（HTTP ' + r.status + '）')};
      }else{
        browseCache[p] = j.items || [];
      }
    }catch(e){ browseCache[p] = {err: '读取失败：网络断了？'}; }
    browseAt[p] = Date.now();
  }
  tick();
}
function browseRows(path, depth){
  if(!expandedDirs[path]) return '';
  const items = browseCache[path];
  let h = '<div class="ssub">';
  if(items === null) h += '<div class="muted" style="font-size:12px">读取中…</div>';
  else if(items && items.err) h += '<div class="muted" style="font-size:12px;color:var(--err)">'+esc(items.err)+'</div>';
  else if(!items.length) h += '<div class="muted" style="font-size:12px">（空文件夹）</div>';
  else items.forEach(function(it){
    if(it.note_only){
      h += '<div class="sitem" style="padding-left:'+depth+'px">'+
        '<span class="muted" style="font-size:12px">'+esc(it.name)+'</span></div>';
      return;
    }
    if(it.dir){
      h += '<div class="sitem" style="padding-left:'+depth+'px" data-ev="e9" data-evt="click" data-p="'+esc(it.path)+'">'+
        ICO_FOLDER +
        '<span class="sname" style="cursor:pointer">'+esc(it.name)+'</span>'+
        '<span class="meta mono">文件夹</span></div>' + browseRows(it.path, depth+14);
    } else {
      h += '<div class="sitem" style="padding-left:'+depth+'px">'+kindIcon(it.name, it)+
        '<span class="sname" style="cursor:pointer" data-auth="/api/file?path='+esc(encodeURIComponent(it.path))+'" data-ev="e10" data-evt="click" >'+esc(shortName(it.name))+'</span>'+
        '<span class="meta mono">'+humanSize(it.size)+'</span></div>';
    }
  });
  return h + '</div>';
}
const ICO_PHOTO = '<svg class="kindico" viewBox="0 0 16 16" width="15" height="15" aria-hidden="true">'+
  '<rect x="1.7" y="1.9" width="12.6" height="12.2" rx="1.6" fill="none" stroke="var(--link)" stroke-width="1.1"/>'+
  '<circle cx="5.3" cy="5.5" r="1.35" fill="none" stroke="var(--link)" stroke-width="1"/>'+
  '<path d="M2.5 12.6 L6 9.2 L8.8 11.7 L11 9.7 L13.6 12.2" fill="none" stroke="var(--link)" stroke-width="1.1"/></svg>';
const ICO_VIDEO = '<svg class="kindico" viewBox="0 0 16 16" width="15" height="15" aria-hidden="true">'+
  '<rect x="1.9" y="2.6" width="12.2" height="10.8" rx="1.6" fill="none" stroke="var(--link)" stroke-width="1.1"/>'+
  '<path d="M6.7 5.9 L10.8 8 L6.7 10.1 Z" fill="var(--link)" stroke="none"/></svg>';
const ICO_AUDIO = '<svg class="kindico" viewBox="0 0 16 16" width="15" height="15" aria-hidden="true">'+
  '<path d="M5.8 12.3 V4.7 L11.4 3.7 V11.3" fill="none" stroke="var(--link)" stroke-width="1.1"/>'+
  '<circle cx="4.4" cy="12.3" r="1.45" fill="none" stroke="var(--link)" stroke-width="1.1"/>'+
  '<circle cx="10" cy="11.3" r="1.45" fill="none" stroke="var(--link)" stroke-width="1.1"/></svg>';
const ICO_ARCHIVE = '<svg class="kindico" viewBox="0 0 16 16" width="15" height="15" aria-hidden="true">'+
  '<rect x="3.1" y="1.9" width="9.8" height="12.2" rx="1.3" fill="none" stroke="var(--link)" stroke-width="1.1"/>'+
  '<path d="M8 2.7 V5.6" fill="none" stroke="var(--link)" stroke-width="1.1" stroke-dasharray="1.2 1.2"/>'+
  '<rect x="6.8" y="5.6" width="2.4" height="2.8" rx="0.4" fill="none" stroke="var(--link)" stroke-width="1"/>'+
  '<path d="M5.2 10.2 H10.8 M5.2 12 H9.4" fill="none" stroke="var(--link)" stroke-width="1.1"/></svg>';
const ICO_DOC = '<svg class="kindico" viewBox="0 0 16 16" width="15" height="15" aria-hidden="true">'+
  '<path d="M4 1.5h5.2l3.3 3.3V14a.8.8 0 0 1-.8.8H4a.8.8 0 0 1-.8-.8V2.3A.8.8 0 0 1 4 1.5z" fill="none" stroke="var(--link)" stroke-width="1.1"/>'+
  '<path d="M9.2 1.5v3.3h3.3" fill="none" stroke="var(--link)" stroke-width="1.1"/>'+
  '<path d="M5.6 7.4 H10.4 M5.6 9.6 H10.4 M5.6 11.8 H8.6" fill="none" stroke="var(--link)" stroke-width="1"/></svg>';
function catOf(name){
  const e = (name.slice(name.lastIndexOf('.')+1) || '').toLowerCase();
  if(['jpg','jpeg','png','gif','webp','bmp','avif'].indexOf(e) >= 0) return 'img';
  if(['mp4','mkv','mov','avi','webm','flv','wmv','m4v','ts'].indexOf(e) >= 0) return 'video';
  if(['mp3','flac','wav','ogg','m4a','aac'].indexOf(e) >= 0) return 'audio';
  if(['zip','rar','7z','gz','tar','iso','cab'].indexOf(e) >= 0) return 'archive';
  if(['txt','md','pdf','doc','docx','xls','xlsx','ppt','pptx','csv'].indexOf(e) >= 0) return 'doc';
  return 'other';
}
function kindIcon(name, it){
  const c = catOf(name);
  if(c === 'img') return thumbTag(it || {path: ''});
  if(c === 'video') return ICO_VIDEO;
  if(c === 'audio') return ICO_AUDIO;
  if(c === 'archive') return ICO_ARCHIVE;
  if(c === 'doc') return ICO_DOC;
  return ICO_FILE;
}
function thumbTag(it){
  // 图片：专用照片图标，悬停浮出大图预览（X-Token 取 blob，不走 URL 口令）
  return '<span class="has-thumb" data-auth-thumb="/api/thumb?path='+esc(encodeURIComponent(it.path))+'">'+ICO_PHOTO+'</span>';
}
function fmtDateTime(ts){
  try{
    const d = new Date(ts * 1000);
    const p = function(n){ return (n < 10 ? '0' : '') + n; };
    return d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate()) + ' '
         + p(d.getHours()) + ':' + p(d.getMinutes()) + ':' + p(d.getSeconds());
  }catch(e){ return ''; }
}
let uploadSeen = null, uploadPopupQueue = [], uploadReplyNow = null;
function replySig(u){
  return [u.time, u.ip || '', (u.files || []).join(''), u.text || ''].join('|');
}
function noteUploads(items){
  const list = (items || []).slice().reverse();     // 日志是新→旧，弹窗按到达顺序排队
  const sigs = list.map(replySig);
  if(uploadSeen === null){ uploadSeen = new Set(sigs); return; }  // 首次加载只建基线，旧记录不弹
  let fresh = false;
  list.forEach(function(u, i){
    if(!uploadSeen.has(sigs[i])){ uploadSeen.add(sigs[i]); uploadPopupQueue.push(u); fresh = true; }
  });
  if(uploadSeen.size > 400) uploadSeen = new Set(Array.from(uploadSeen).slice(-200));
  if(fresh && !uploadReplyNow) showNextReplyPopup();
}
function replyRegion(u){
  let loc = u.location || '', isp = u.isp || '';
  if((!loc || !isp) && u.region){
    const parts = String(u.region).split(' · ');
    if(!loc) loc = parts[0] || '';
    if(!isp && parts.length > 1) isp = parts.slice(1).join(' · ');
  }
  if(!loc) loc = (u.ip === '127.0.0.1' || u.ip === '::1') ? '本机' : '未知';
  if(!isp) isp = '未知';
  return {loc: loc, isp: isp};
}
function showNextReplyPopup(){
  if(uploadReplyNow) return;
  const u = uploadPopupQueue.shift();
  if(!u) return;
  uploadReplyNow = u;
  const who = replyRegion(u);
  setText('reply-ip', u.ip || '未知');
  setText('reply-isp', who.isp || '未知');
  setText('reply-loc', who.loc || '未知');
  setText('reply-time', fmtDateTime(u.time));
  const text = String(u.text || '');
  const sec = document.getElementById('reply-text-sec');
  if(sec) sec.style.display = text ? '' : 'none';
  const te = document.getElementById('reply-text');
  if(te) te.textContent = text;
  const files = u.files || [];
  let fh = '';
  if(files.length){
    files.forEach(function(f){
      fh += '<div class="reply-file"><span class="rdot"></span><span>' + esc(f) + '</span></div>';
    });
  }else{
    fh = '<div class="muted" style="font-size:13px">这次没有上传文件</div>';
  }
  const fb = document.getElementById('reply-files');
  if(fb) fb.innerHTML = fh;
  const cp = document.getElementById('reply-copy');
  if(cp){ cp.disabled = !text; cp.title = text ? '' : '这次没有文字回复'; cp.textContent = '复制文字'; }
  const m = document.getElementById('reply-modal');
  if(m) m.style.display = 'block';
}
function closeReplyPopup(){
  const m = document.getElementById('reply-modal');
  if(m) m.style.display = 'none';
  uploadReplyNow = null;
  if(uploadPopupQueue.length) setTimeout(showNextReplyPopup, 160);
}
function copyReplyText(){
  if(!uploadReplyNow || !uploadReplyNow.text) return;
  const text = uploadReplyNow.text;
  const b = document.getElementById('reply-copy');
  copyText(text).then(function(ok){
    if(!ok){
      try{ uiPrompt('自动复制被浏览器拦截了，请按 Ctrl+C 复制：', text); }catch(e){}
      return;
    }
    if(!b) return;
    b.textContent = '已复制';
    setTimeout(function(){ if(b.textContent === '已复制') b.textContent = '复制文字'; }, 1400);
  });
}
function openReplyFiles(){
  if(!uploadReplyNow) return;
  const b = document.getElementById('reply-open');
  if(b && b.disabled) return;
  if(b) b.disabled = true;
  const t = uploadReplyNow.time;
  fetch('/api/uploads/open', {method:'POST',
    headers:Object.assign({'Content-Type':'application/json'}, H),
    body: JSON.stringify({time: t})})
    .then(function(r){ return r.json(); })
    .then(function(j){
      if(!j || !j.ok) uiAlert((j && j.msg) || '打开失败');
    })
    .catch(function(e){ uiAlert('请求失败：' + e); })
    .then(function(){ if(b) b.disabled = false; });
}
function renderUploads(items){
  items = items || [];
  noteUploads(items);
  let h = '';
  items.forEach(function(u){
    const files = (u.files || []).map(function(f){ return esc(f); }).join('、');
    const reg = u.region ? ' (' + esc(u.region) + ')' : '';
    const txt = String(u.text || '');
    let body = '';
    if(txt){
      const shown = txt.length > 140 ? txt.slice(0, 140) + '…' : txt;
      body += '<div class="meta" style="font-size:12.5px;color:var(--text);white-space:pre-wrap;word-break:break-word;margin-top:4px">' + esc(shown) + '</div>';
    }
    if(files) body += '<div class="meta mono" style="font-size:12px">' + files + '</div>';
    if(!txt && !files) body += '<div class="meta" style="font-size:12px">（没有内容）</div>';
    const rec = u.record_file ? ' · 文字记录 ' + esc(u.record_file) : '';
    h += '<div class="tok"><div class="meta">'+
      '<span class="dot on" style="margin-right:6px"></span>'+
      fmtClock(u.time) + ' · ' + esc(u.ip) + reg + body +
      '<div class="meta muted" style="font-size:11.5px">口令 ' + esc(u.code) +
      ' · 已存「下载/' + esc(u.folder || '') + '」' + rec + '</div>'+
      '</div></div>';
  });
  setHTML('up-list', h || '<div class="muted" style="font-size:12.5px">还没有人发送过文字或文件</div>');
}
function renderActivity(a){
  a = a || {active:[], done:[], total_bytes:0, total_count:0};
  setText('ac-now', a.active.length);
  setText('ac-count', a.total_count);
  setText('ac-size', a.total_bytes ? humanSize(a.total_bytes) : '0 B');
  drawCurve(a.rate_hist || []);

  // 按 IP 分组：同一个访问者的多个传输归到一起，标题带上归属地/运营商
  const groups = {};
  a.active.forEach(function(x){ (groups[x.ip] = groups[x.ip] || []).push(x); });
  let h = '';
  Object.keys(groups).forEach(function(ip){
    const rows = groups[ip];
    h += '<div class="tok"><div class="meta" style="margin-bottom:4px">'+
         '<span class="dot on" style="margin-right:6px"></span><b>'+
         ipLabel(ip, rows[0].region)+'</b> · '+rows.length+' 个任务</div>';
    rows.forEach(function(x){
      const total = x.size > 0 ? (' / ' + humanSize(x.size))
        : (x.kind === 'hls' ? ' · 边转边播' : ' · 打包中');
      const pct = x.size > 0 ? Math.max(2, x.pct) : 100;
      h += '<div style="margin:2px 0 6px"><div class="meta mono">'+esc(x.name)+' · '+
           humanSize(x.sent)+total+' · '+fmtSpeed(x.speed)+'</div>'+
           '<div class="bar"><i style="width:'+pct+'%'+(x.size>0?'':';opacity:.45')+'"></i></div></div>';
    });
    h += '</div>';
  });
  if(!a.active.length) h += '<div class="muted" style="font-size:12.5px">现在没人下载</div>';
  if(a.done && a.done.length){
    h += '<div class="muted" style="font-size:12px;margin:12px 0 2px">最近完成</div>';
    a.done.forEach(function(x){
      h += '<div class="tok"><div class="meta">'+
        '<span class="dot '+(x.ok?'on':'err')+'" style="margin-right:6px"></span>'+
        fmtClock(x.end)+' · '+ipLabel(x.ip, x.region)+' · '+esc(x.name)+' · '+
        humanSize(x.sent)+' · '+fmtDur(x.dur)+' · '+fmtSpeed(x.speed)+
        (x.ok ? '' : ' · 未传完')+'</div></div>';
    });
  }
  setHTML('ac-list', h);
}
function fmtWTime(s){
  s = Math.max(0, Math.floor(Number(s) || 0));
  const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), x = s % 60;
  const p = function(n){ return n < 10 ? '0' + n : '' + n; };
  return h ? (h + ':' + p(m) + ':' + p(x)) : (m + ':' + p(x));
}
// 性能计量：ZerolFS 进程组的 CPU/GPU/内存/网络 + 「文件分享 · 谁在看」
function renderPerf(p, w){
  p = p || {}; w = w || {total: 0, groups: []};
  const ok = p.ok !== false;
  setText('pf-cpu', ok ? (Number(p.cpu || 0).toFixed(1) + '%') : '—');
  setText('pf-cpu-sub', ok ? ((p.procs || 0) + ' 个进程 · 占整机') : '进程信息不可用');
  const gpu = p.gpu;
  setText('pf-gpu', (gpu === null || gpu === undefined) ? '—' : (Number(gpu).toFixed(1) + '%'));
  setText('pf-gpu-sub', (gpu === null || gpu === undefined) ? '未检测到显卡计数器' : '显卡占用');
  if(ok){
    setText('pf-mem', humanSize((Number(p.mem_mb) || 0) * 1048576));
    setText('pf-mem-sub', '占整机 ' + (Number(p.mem_pct) || 0).toFixed(2) + '%');
  }else{
    setText('pf-mem', '—');
    setText('pf-mem-sub', '—');
  }
  const netEl = document.getElementById('pf-net');
  if(netEl){
    const html = '↑ ' + esc(fmtSpeed(Number(p.tx_rate) || 0)) + '<br>↓ '
               + esc(fmtSpeed(Number(p.rx_rate) || 0));
    if(netEl.dataset.v !== html){ netEl.dataset.v = html; netEl.innerHTML = html; }
  }
  const groups = w.groups || [];
  const cnt = document.getElementById('pf-watch-cnt');
  if(cnt) cnt.textContent = w.total ? (w.total + ' 人 · ' + groups.length + ' 部') : '';
  if(!groups.length){
    setHTML('pf-watch', '<div class="muted" style="font-size:12.5px">现在没有人看分享视频</div>');
    return;
  }
  let h = '';
  groups.forEach(function(g){
    const vs = g.viewers || [];
    h += '<div class="tok">'
      + '<div class="row" style="justify-content:space-between;gap:8px;align-items:flex-start">'
      + '<b style="font-size:13px;word-break:break-all;min-width:0">' + esc(g.name || '视频') + '</b>'
      + '<span class="tag sky" style="flex:0 0 auto;margin-right:0">' + (g.count || vs.length) + ' 人在看</span>'
      + '</div>';
    vs.forEach(function(v){
      const pct = Math.max(0, Math.min(100, Number(v.pct) || 0));
      const id = String(v.ip || '') + (v.region ? '（' + v.region + '）' : '')
               + (v.who ? ' · ' + v.who : '');
      const dur = Number(v.dur) || 0, t = Number(v.t) || 0;
      const prog = dur > 0 ? (fmtWTime(t) + ' / ' + fmtWTime(dur) + ' · ' + pct.toFixed(1) + '%')
                           : (pct.toFixed(1) + '%');
      const notes = [];
      if(v.approx) notes.push('进度按已加载位置估算');
      if(v.paused) notes.push('已暂停');
      h += '<div class="pw-row">'
        + '<div class="pw-head"><span class="pw-id">' + esc(id) + '</span>'
        + '<span class="pw-pct">' + esc(prog) + '</span></div>'
        + '<div class="pw-bar"><i style="width:' + pct.toFixed(1) + '%"></i></div>'
        + (notes.length ? '<div class="pw-head" style="margin-top:2px"><span class="pw-id">'
             + esc(notes.join(' · ')) + '</span></div>' : '')
        + '</div>';
    });
    h += '</div>';
  });
  setHTML('pf-watch', h);
}
let scopeSig = '';
let lastExtra = [];
let lastTokens = [];
let lastExtraSig = null;
let roomVideosBusy = false;      // 下拉清单是否正在拉取
let roomVideosPending = false;   // 拉取期间又被要求刷新，结束后补一次
function scopeItems(){
  const items = [{v:'upload', n:'允许对方上传'}, {v:'share', n:'分享目录'}];
  (lastExtra||[]).forEach(function(e){
    // 「允许在线播放」只对 mkv 有意义：文件夹要看里面到底有没有 mkv
    // （has_mkv 由后端扫一遍算好），纯图片/文档文件夹不该出现这个开关
    const needsPlay = !!e.has_mkv;
    items.push({v:'extra:' + e.path, n: shortName(baseName(e.path), 26),
                needsPlay: needsPlay, isDir: (e.kind === 'dir')});
  });
  return items;
}
function playChk(v, on, inline, isDir){
  // 只有 mkv / 文件夹需要这个开关；mp4 浏览器直接能播，不加开关
  return '<label class="chk playchk"'+(inline ? ' style="margin-left:2px"' : '')+
    ' title="'+(isDir ? '关闭后对方只能下载，这个文件夹里的视频都不能在线播放'
                     : '关闭后对方只能下载，不能在线播放')+'">'+
    '<input type="checkbox" data-play="'+esc(v)+'"'+(on?' checked':'')+'> 允许在线播放</label>';
}
function shortName(name, max){
  // 长名称中段省略但保留扩展名：xxxx…xxxx.jpeg；短的显示全
  max = max || 34;
  if(!name || name.length <= max) return name;
  const dot = name.lastIndexOf('.');
  const ext = (dot > 0 && name.length - dot <= 10) ? name.slice(dot) : '';
  const tailLen = Math.min(name.length - 1, Math.max(ext.length + 2, 6));
  const head = name.slice(0, Math.max(8, max - tailLen - 1));
  return head + '…' + name.slice(name.length - tailLen);
}
function renderScopes(s){
  const items = scopeItems();
  const sig = items.map(function(i){ return i.v; }).join('|');
  if(sig === scopeSig) return;
  const prev = new Set(Array.from(document.querySelectorAll('#scope-box input:checked')).map(function(i){ return i.value; }));
  const first = (scopeSig === '');
  let h = '<span class="muted" style="font-size:12.5px">允许访问：</span>';
  items.forEach(function(it){
    const on = first ? (it.v === 'share') : prev.has(it.v);
    h += '<label class="chk"><input type="checkbox" value="'+esc(it.v)+'"'+(on?' checked':'')+'>'+
         esc(it.n)+'</label>';
    // 「允许在线播放」不在这里出现：生成时 mkv 一律可播，
    // 要关就去口令列表的「权限」弹窗里关，勾选区只负责「能访问哪些位置」
  });
  // 只有真写进去了才记下签名：setHTML 可能因为「用户正在选字」被跳过，
  // 提前置位会让这组选项永远不再重绘（新加的文件夹就一直不出现在勾选区）。
  if(setHTML('scope-box', h)) scopeSig = sig;
}
let scopeTarget = '';
function editScopes(code){
  scopeTarget = code;
  const t = (lastTokens||[]).find(function(x){ return x.code === code; }) || {};
  const cur = t.scopes || [];
  const noPlay = (t.noplay === null || t.noplay === undefined) ? null : t.noplay;
  let h = '<input class="input" id="modal-note" placeholder="备注：给谁 / 做什么用（只有你能看）" style="width:100%;margin-bottom:8px" value="'+esc(t.label || '')+'">';
  h += '<textarea class="input" id="modal-msg" rows="3" maxlength="300" placeholder="给对方留一段话（对方打开链接时显示，最多 300 字，可留空）" style="width:100%;margin-bottom:8px;resize:vertical">'+esc(t.note || '')+'</textarea>';
  scopeItems().forEach(function(it){
    let row = '<div style="display:flex;align-items:center;gap:10px;margin:4px 0">';
    row += '<label class="chk" style="flex:1;min-width:0">'+
           '<input type="checkbox" value="'+esc(it.v)+'"'+(cur.indexOf(it.v)>=0?' checked':'')+'> '+
           '<span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">'+esc(it.n)+'</span></label>';
    if(it.needsPlay){
      const on = (cur.indexOf(it.v) >= 0) &&
                 (noPlay === null || noPlay.indexOf(it.v) < 0);
      row += '<span style="flex:0 0 auto">'+playChk(it.v, on, false, it.isDir)+'</span>';
    }
    row += '</div>';
    h += row;
  });
  if(!cur.length) h += '<div class="muted" style="font-size:12px">这条口令现在没有可访问的内容：'+
    '只要留言不为空，它就是一条「只发文字」的链接；留言也空着就没法保存</div>';
  // 直接写 innerHTML，不走 setHTML 的差分：弹窗内容没变时 setHTML 会整段跳过，
  // 结果上次被用户改过的勾选状态会留在 DOM 里，第二次打开显示的是错的权限
  const box = document.getElementById('modal-body');
  if(box){ box.innerHTML = h; delete lastHTML['modal-body']; }
  document.getElementById('modal').style.display = 'block';
}
function closeModal(){
  document.getElementById('modal').style.display = 'none';
}
// ---- 配色方案 --------------------------------------------------------
// 六个颜色是全站唯一可调项，其余色阶由 themeVars() 派生，和服务端的
// theme_css() 用同一套算法；面板里改哪个都实时预览，保存后写进 config.json。
const THEME_META = [
  ['bg',      '页面背景',       '整个页面 / 访客页的底色'],
  ['surface', '卡片 / 面板',    '文件列表、控制台卡片'],
  ['elev',    '输入框 / 代码块', '比卡片深一层的底'],
  ['accent',  '主色',           '按钮、链接、选中状态'],
  ['text',    '正文',           '标题和主要文字'],
  ['muted',   '次要文字',       '说明、数字标签'],
];
// 壳窗口（控制台主窗口 / 房主一起看窗口）吃的是同一套六色：只把与顶栏、窗口有关的项说清楚。
const SHELL_THEME_META = {
  bg:      '页面底色；也决定顶栏和窗口底色',
  surface: '卡片、面板底色',
  elev:    '输入框、代码块底色',
  accent:  '按钮、链接；也用于焦点描边、滚动条悬停',
  text:    '标题和主要文字；也决定顶栏品牌字和时钟',
  muted:   '说明、数字标签；也决定顶栏小标和窗口三键',
};
const THEME_SHELL_NOTE = {
  main: '<b>窗口顶栏也跟这套配色走：</b>页面背景 → 顶栏底色和窗口底色；正文 → 品牌字和时钟；次要文字 → 小标和窗口三键；主色 → 焦点描边和滚动条悬停。悬停、边框自动跟着算；拖动时顶栏实时预览，点「保存」才生效。',
  party: '<b>房主一起看窗口也跟这套配色走：</b>页面背景 → 顶栏底色和窗口底色；正文、次要文字 → 顶栏文字、小标和窗口三键；主色 → 焦点描边和滚动条悬停。点「保存」后重新打开房主窗口生效；观众浏览器页也用这套。',
  share: '<b>只影响访客打开的分享 / 下载页面</b>，不会改变窗口顶栏。房主一起看窗口请切到「一起看 · 顶栏」页签。',
};
const THEME_FALLBACK = {bg:'#0A0C10', surface:'#12151D', elev:'#1A1F2B',
                        accent:'#A9D3FF', text:'#F7FAFF', muted:'#8E9AAD'};
const THEME_TARGETS = [['main','控制台 · 顶栏'], ['share','文件分享'], ['party','一起看 · 顶栏']];
let themes = {main: Object.assign({}, THEME_FALLBACK),
              share: Object.assign({}, THEME_FALLBACK),
              party: Object.assign({}, THEME_FALLBACK)};
let themeTarget = 'main';
let themeDraft = null;
let bgUrls = {main:'', share:'', party:''};
let presets = [];   // [{name, theme}]：/api/state 的 theme_presets

function _hexToRgb(h){
  h = String(h || '').replace('#', '');
  if(h.length === 3) h = h[0]+h[0]+h[1]+h[1]+h[2]+h[2];
  if(!/^[0-9a-f]{6}$/i.test(h)) return null;
  return [parseInt(h.slice(0,2),16), parseInt(h.slice(2,4),16), parseInt(h.slice(4,6),16)];
}
function _rgbToHex(r, g, b){
  const p = function(n){
    n = Math.max(0, Math.min(255, Math.round(n)));
    return (n < 16 ? '0' : '') + n.toString(16);
  };
  return ('#' + p(r) + p(g) + p(b)).toUpperCase();
}
function _mixHex(a, b, w){
  const x = _hexToRgb(a) || [0,0,0], y = _hexToRgb(b) || [255,255,255];
  w = Math.max(0, Math.min(1, w));
  return _rgbToHex(x[0]+(y[0]-x[0])*w, x[1]+(y[1]-x[1])*w, x[2]+(y[2]-x[2])*w);
}
function _rgbaHex(h, a){
  const c = _hexToRgb(h) || [0,0,0];
  return 'rgba(' + c[0] + ',' + c[1] + ',' + c[2] + ',' + a + ')';
}
function themeVars(t){
  const c = _hexToRgb(t.accent) || [169,211,255];
  const lum = (0.299*c[0] + 0.587*c[1] + 0.114*c[2]) / 255;
  // 底色是亮是暗决定状态色和阴影，和服务端 theme_css() 同一判断
  const b = _hexToRgb(t.bg) || [10,12,16];
  const light = (0.299*b[0] + 0.587*b[1] + 0.114*b[2]) / 255 > 0.5;
  return {
    '--bg': t.bg, '--surface': t.surface, '--elev': t.elev,
    '--text': t.text, '--muted': t.muted,
    '--accent': t.accent, '--accent-ink': (lum > 0.55 ? '#0A0C10' : '#F7FAFF'),
    '--accent-line': t.accent, '--accent-hover': _mixHex(t.accent, t.text, 0.55),
    '--link': t.accent, '--link-hover': t.text,
    '--ok': light ? '#1B7F46' : '#43D17C',
    '--err': light ? '#C0392B' : '#FF6B5E',
    '--err-bg': light ? 'rgba(192,57,43,.06)' : 'rgba(255,107,94,.10)',
    '--err-line': light ? 'rgba(192,57,43,.30)' : 'rgba(255,107,94,.32)',
    '--wash': _rgbaHex(t.accent, .14), '--hover': _rgbaHex(t.text, .05),
    '--track': _rgbaHex(t.text, .14),
    '--note-bg': _rgbaHex(t.accent, .10), '--note-line': _rgbaHex(t.accent, .30),
    '--note-text': t.accent,
    '--border': _rgbaHex(t.text, .10), '--hairline': _rgbaHex(t.text, .20),
    '--glow': _rgbaHex(t.accent, .12),
    '--shadow': light ? '0 2px 10px rgba(10,12,16,.07)' : '0 2px 10px rgba(0,0,0,.45)',
  };
}
function applyTheme(t){
  const v = themeVars(t);
  for(const k in v) document.documentElement.style.setProperty(k, v[k]);
}
function renderThemeRows(){
  const box = document.getElementById('theme-rows');
  if(!box || !themeDraft) return;
  const shell = (themeTarget === 'main' || themeTarget === 'party');
  box.innerHTML = THEME_META.map(function(m){
    const k = m[0], val = themeDraft[k] || THEME_FALLBACK[k];
    const desc = (shell && SHELL_THEME_META[k]) ? SHELL_THEME_META[k] : m[2];
    return '<div class="trow">'
      + '<div class="tk"><b>' + m[1] + '</b><span>' + desc + '</span></div>'
      + '<input type="color" class="tpick" data-k="' + k + '" value="' + val + '">'
      + '<input class="input thex" data-k="' + k + '" maxlength="7" value="' + val + '">'
      + '</div>';
  }).join('');
}
function renderThemeTabs(){
  const box = document.getElementById('theme-tabs');
  if(!box) return;
  box.innerHTML = THEME_TARGETS.map(function(x){
    return '<button type="button" data-t="' + x[0] + '" class="'
      + (x[0] === themeTarget ? 'on' : '') + '" '
      + 'data-ev="e14" data-evt="click">'
      + x[1] + '</button>';
  }).join('');
  const f = document.getElementById('theme-follow');
  if(f) f.style.display = (themeTarget === 'main') ? 'none' : '';
  const note = document.getElementById('theme-shell-note');
  if(note) note.innerHTML = THEME_SHELL_NOTE[themeTarget] || '';
}
function renderBgBox(){
  const box = document.getElementById('bg-box');
  if(!box) return;
  const url = bgUrls[themeTarget] || '';
  box.innerHTML = '<div class="bgrow">'
    + '<div class="tk"><b>背景图</b><span>铺在页面最底层，卡片自动半透明</span></div>'
    + '<input type="file" id="bg-file" accept="image/*" style="display:none" data-ev="e15" data-evt="change">'
    + '<button type="button" class="btn ghost" data-ev="e16" data-evt="click">选择图片</button>'
    + '<button type="button" class="btn ghost" data-ev="e17" data-evt="click">清除</button>'
    + '</div>'
    + (url ? '<div class="bgthumb"><img src="' + url + '" alt=""></div>' : '');
}
function renderPresetBox(){
  const box = document.getElementById('preset-box');
  if(!box) return;
  const opts = presets.map(function(p){
    return '<option value="' + esc(p.name) + '">' + esc(p.name) + '</option>';
  }).join('');
  box.innerHTML = '<div class="presetrow">'
    + '<div class="tk"><b>预设</b><span>存一套配色，随时套回来</span></div>'
    + '<select class="input" id="preset-sel" data-ev="e18" data-evt="change">'
    + '<option value="">选择…</option>' + opts + '</select>'
    + '<button type="button" class="btn ghost" data-ev="e19" data-evt="click">存为预设</button>'
    + '<button type="button" class="btn ghost" data-ev="e20" data-evt="click">删除</button>'
    + '</div>';
}
function applyPreset(name){
  if(!name || !themeDraft) return;
  const p = presets.find(function(x){ return x.name === name; });
  if(!p) return;
  themeDraft = Object.assign({}, p.theme);
  renderThemeRows();
  applyTheme(themeDraft);
}
async function savePreset(){
  if(!themeDraft) return;
  const name = ((await uiPrompt('预设名称（最多 20 字）', '我的配色')) || '').trim().slice(0, 20);
  if(!name) return;
  postJSON('/api/theme/preset', {action:'save', name:name, theme:themeDraft})
    .then(function(j){
      if(j && j.presets) presets = j.presets;
      renderPresetBox();
      const sel = document.getElementById('preset-sel');
      if(sel) sel.value = name;
    })
    .catch(function(e){ uiAlert('预设没存上：' + e.message); });
}
async function deletePreset(){
  const sel = document.getElementById('preset-sel');
  const name = sel ? sel.value : '';
  if(!name){ uiAlert('先在下拉里选一个预设'); return; }
  if(!await uiConfirm('删除预设「' + name + '」？')) return;
  postJSON('/api/theme/preset', {action:'delete', name:name})
    .then(function(j){
      if(j && j.presets) presets = j.presets;
      renderPresetBox();
    })
    .catch(function(e){ uiAlert('删除失败：' + e.message); });
}
function setThemeTarget(t){
  if(!themes[t]) return;
  themeTarget = t;
  themeDraft = Object.assign({}, themes[t]);
  renderThemeTabs();
  renderThemeRows();
  renderBgBox();
  renderPresetBox();
  applyTheme(themeDraft);
}
function pickBg(el){
  const f = el.files && el.files[0];
  if(!f) return;
  if(f.size > 8 * 1024 * 1024){ uiAlert('图片太大（上限 8MB）'); el.value = ''; return; }
  const rd = new FileReader();
  rd.onload = function(){
    const s = String(rd.result || '');
    const i = s.indexOf(',');
    if(i < 0){ uiAlert('读取图片失败'); return; }
    postJSON('/api/background', {target: themeTarget, data: s.slice(i + 1)})
      .then(function(j){
        if(j && j.url) bgUrls[themeTarget] = j.url;   // 不等下一轮 tick，缩略图立即更新
        if(themeTarget === 'main'){ location.reload(); return; }  // 控制台背景要重渲染
        renderBgBox();
        tick();
      })
      .catch(function(e){ uiAlert('上传失败：' + e.message); });
  };
  rd.readAsDataURL(f);
  el.value = '';
}
async function clearBg(){
  if(!await uiConfirm('清除这张背景图？')) return;
  postJSON('/api/background', {target: themeTarget, clear: true})
    .then(function(){
      bgUrls[themeTarget] = '';
      if(themeTarget === 'main'){ location.reload(); return; }
      renderBgBox(); tick();
    })
    .catch(function(e){ uiAlert('清除失败：' + e.message); });
}
function followTheme(){
  if(themeTarget === 'main') return;
  postJSON('/api/theme', {target: themeTarget, follow: true})
    .then(function(){
      themeDraft = null;
      document.getElementById('theme-modal').style.display = 'none';
      applyTheme(themes.main);
      tick();
    })
    .catch(function(e){ uiAlert('操作失败：' + e.message); });
}
let _themeEvBound = false;
function openTheme(){
  themeTarget = 'main';
  themeDraft = Object.assign({}, themes.main);
  renderThemeTabs();
  renderThemeRows();
  renderBgBox();
  renderPresetBox();
  if(!_themeEvBound){
    const box = document.getElementById('theme-rows');
    if(box){
      _themeEvBound = true;
      box.addEventListener('input', function(e){
        if(e.target && e.target.getAttribute('data-k')) themeEdit(e.target);
      });
    }
  }
  document.getElementById('theme-modal').style.display = 'block';
}
function themeEdit(el){
  const k = el.getAttribute('data-k');
  if(!k || !themeDraft) return;
  let v = String(el.value || '').trim();
  if(el.classList.contains('thex')){
    if(!/^#[0-9a-fA-F]{6}$/.test(v)) return;      // 打到一半先不预览
    v = v.toUpperCase();
    const pick = document.querySelector('.tpick[data-k="' + k + '"]');
    if(pick) pick.value = v;
  }else{
    const hex = document.querySelector('.thex[data-k="' + k + '"]');
    if(hex) hex.value = v.toUpperCase();
  }
  themeDraft[k] = v;
  applyTheme(themeDraft);
}
function closeTheme(){
  themeDraft = null;
  const el = document.getElementById('theme-modal');
  if(el) el.style.display = 'none';
  applyTheme(themes.main);             // 控制台恢复自己的配色，撤掉预览
}
async function saveTheme(){
  if(!themeDraft) return;
  const body = Object.assign({target: themeTarget}, themeDraft);
  try{
    const r = await fetch('/api/theme', {method:'POST',
      headers:Object.assign({'Content-Type':'application/json'}, H),
      body: JSON.stringify(body)});
    const j = await r.json().catch(function(){ return {}; });
    if(!j || j.ok !== true){ uiAlert((j && j.msg) || '保存失败，请重试'); return; }
    themes[themeTarget] = Object.assign({}, THEME_FALLBACK, j.theme || themeDraft);
    themeDraft = null;
    document.getElementById('theme-modal').style.display = 'none';
    applyTheme(themes.main);           // 控制台始终用自己的配色
    tick();
  }catch(e){ uiAlert('请求失败：' + e); }
}
async function saveScopes(){
  const scopes = Array.from(document.querySelectorAll('#modal-body input:checked:not([data-play])')).map(function(i){ return i.value; });
  const play = Array.from(document.querySelectorAll('#modal-body input[data-play]:checked')).map(function(i){ return i.getAttribute('data-play'); });
  const note = (document.getElementById('modal-note') || {}).value || '';
  const msg = (document.getElementById('modal-msg') || {}).value || '';
  // 权限和留言不能同时空：只写留言就是一条纯文字链接，两样都空等于什么都没给
  if(!scopes.length && !msg.trim()){
    uiAlert('权限和留言不能同时空着：想分享内容就勾一项「允许访问」，想只发一段文字就在上面写留言');
    return;
  }
  try{
    const r = await fetch('/api/tokens/scopes', {method:'POST',
      headers:Object.assign({'Content-Type':'application/json'}, H),
      body: JSON.stringify({code: scopeTarget, scopes: scopes, play: play,
        label: note.trim().slice(0, 60), note: msg.trim().slice(0, 300)})});
    const j = await r.json().catch(function(){ return {}; });
    if(!j || j.ok !== true){ uiAlert((j && j.msg) || '保存失败，请重试'); return; }
    // 只有真存成功才关弹窗：网络断了就关掉会让人以为已经保存
    closeModal();
    tick();
  }catch(e){ uiAlert('请求失败：' + e); }
}
function ttlChanged(){
  const v = document.getElementById('ttl').value;
  document.getElementById('custom-wrap').style.display = (v === 'custom') ? '' : 'none';
}
async function createToken(){
  const btn = document.getElementById('gen-btn');
  if(!btn || btn.disabled) return;      // 请求没回来之前不许再点（连点会生成好几条）
  btn.disabled = true;
  let copied = false;
  try{
    const v = document.getElementById('ttl').value;
    const code = document.getElementById('custom-code').value.trim();
    const scopes = Array.from(document.querySelectorAll('#scope-box input:checked:not([data-play])')).map(function(i){ return i.value; });
    // play 传 null = 全部允许：勾选区没有「允许在线播放」开关了，
    // 新口令的 mkv 默认都能播，要关就去「权限」弹窗里关
    // （传 [] 会被当成「一个都不许播」，反而把播放关掉了）
    const play = null;
    const noteEl = document.getElementById('tok-note');
    const note = noteEl ? String(noteEl.value || '').trim() : '';
    const msgEl = document.getElementById('tok-msg');
    const msg = msgEl ? String(msgEl.value || '').trim() : '';
    // 没勾权限时必须有留言：这才是「只留文字」的链接；两样都空就不让生成
    if(!scopes.length && !msg){
      uiAlert('没有勾「允许访问」时，必须写一段留言：这样的链接对方打开只看到这段话。两样都空就没法生成');
      return;
    }
    let body = {code: code, ttl: 0, max_uses: 0, label: '', scopes: scopes, play: play};
    if(v === '-1'){
      body.max_uses = 1; body.label = '下载一次';
    }else if(v === '0'){
      body.label = '永久';
    }else{
      const n = Math.max(1, parseInt(document.getElementById('ttl-num').value || '1'));
      const u = parseInt(document.getElementById('ttl-unit').value || '3600');
      body.ttl = n * u; body.label = '自定义';
    }
    if(note) body.label = note.slice(0, 60);
    if(msg) body.note = msg.slice(0, 300);
    const r = await fetch('/api/tokens/create', {
      method:'POST', headers:Object.assign({'Content-Type':'application/json'}, H),
      body: JSON.stringify(body)});
    const j = await r.json();
    if(!j.ok){ uiAlert(j.msg || '生成失败'); return; }
    document.getElementById('custom-code').value = '';
    if(noteEl) noteEl.value = '';
    if(msgEl) msgEl.value = '';
    // 复制的是「整段分享文案」而不是裸链接：粘到聊天窗口里对方就知道这是什么
    copied = await copyText(await shareText(j.item && j.item.code, j.url));
    if(!copied) uiAlert('链接已生成，但浏览器没让自动复制，请到下面列表里复制');
    else btn.textContent = '已生成 · 已复制';
    tick();
  }catch(e){
    uiAlert('请求失败：' + e);
  }finally{
    // 文案写死，别捕获 textContent（连点后会把「已生成」当成原值存下来，永远回不去）
    if(copied){
      setTimeout(function(){ btn.textContent = '生成链接'; btn.disabled = false; }, 1400);
    }else{
      btn.textContent = '生成链接';
      btn.disabled = false;
    }
  }
}
async function revoke(code){
  if(!_once('revoke')) return;
  if(!await uiConfirm('确定作废口令 ' + code + '？作废后这条链接立刻失效、不能恢复（需要时重新生成即可）。')) return;
  try{
    const r = await fetch('/api/tokens/revoke', {method:'POST',
      headers:Object.assign({'Content-Type':'application/json'}, H),
      body: JSON.stringify({code:code})});
    const j = await r.json().catch(function(){ return {}; });
    if(j && j.ok === false) uiAlert(j.msg || '作废失败');
    tick();
  }catch(e){ uiAlert('请求失败：' + e); }
}
let _fsPickOpen = false;
function openFsPicker(mode){
  if(_fsPickOpen) return;
  _fsPickOpen = true;
  mode = (mode === 'file') ? 'file' : 'folder';
  let curPath = '', parentPath = '', rootsShown = false, placesShown = false;
  const selected = new Set();
  const mask = document.createElement('div');
  mask.className = 'zfs-dlg-mask';
  const box = document.createElement('div');
  box.className = 'zfs-dlg zfs-pick-box';
  box.setAttribute('role', 'dialog');
  box.setAttribute('aria-modal', 'true');
  box.innerHTML =
    '<div class="zfs-pick-head"><h3 style="margin:0">' + (mode === 'file' ? '添加文件' : '添加文件夹') + '</h3>' +
    '<button type="button" class="btn ghost zfs-pick-up" style="padding:4px 10px;font-size:12px">上一级</button></div>' +
    '<div class="zfs-pick-path">' +
    '<input type="text" class="zfs-pick-in" placeholder="粘贴或输入路径，回车前往" spellcheck="false" autocomplete="off">' +
    '<button type="button" class="btn ghost zfs-pick-go" style="padding:4px 10px;font-size:12px">前往</button></div>' +
    '<div class="zfs-pick-places"></div>' +
    '<div class="zfs-pick-drives"></div>' +
    '<div class="zfs-pick-list"></div>' +
    '<div class="zfs-pick-foot"><span class="zfs-pick-sel"></span>' +
    '<span class="row" style="gap:8px;flex:0 0 auto">' +
    '<button type="button" class="btn zfs-pick-ok"></button>' +
    '<button type="button" class="btn ghost zfs-pick-cancel">取消</button></span></div>';
  const elUp = box.querySelector('.zfs-pick-up');
  const elInput = box.querySelector('.zfs-pick-in');
  const elGo = box.querySelector('.zfs-pick-go');
  const elPlaces = box.querySelector('.zfs-pick-places');
  const elDrives = box.querySelector('.zfs-pick-drives');
  const elList = box.querySelector('.zfs-pick-list');
  const elSel = box.querySelector('.zfs-pick-sel');
  const elOk = box.querySelector('.zfs-pick-ok');
  const elCancel = box.querySelector('.zfs-pick-cancel');
  elOk.textContent = mode === 'file' ? '添加所选文件' : '选择此文件夹';
  function closePicker(){
    if(!_fsPickOpen) return;
    _fsPickOpen = false;
    document.removeEventListener('keydown', onKey, true);
    try{ mask.remove(); }catch(e){}
  }
  function onKey(e){
    if(e.key === 'Escape'){ e.preventDefault(); e.stopPropagation(); closePicker(); }
  }
  function renderMeta(){
    elInput.value = curPath || '';
    elUp.disabled = !parentPath;
    elUp.style.opacity = parentPath ? '' : '.45';
    if(mode === 'file'){
      elSel.textContent = selected.size ? ('已选 ' + selected.size + ' 个文件') : '勾选要添加的文件';
      elOk.disabled = selected.size === 0;
    }else{
      elSel.textContent = curPath ? '当前文件夹：' + curPath : '';
      elOk.disabled = !curPath;
    }
    elOk.style.opacity = elOk.disabled ? '.55' : '';
  }
  function toggleFile(p){
    if(selected.has(p)) selected.delete(p); else selected.add(p);
    renderMeta();
  }
  function paintRows(j){
    if(!j || !j.ok){
      elList.innerHTML = '<div class="zfs-pick-empty">' + esc((j && j.msg) || '读取失败') + '</div>';
      return;
    }
    const items = j.items || [];
    if(!items.length){
      elList.innerHTML = '<div class="zfs-pick-empty">（这个文件夹是空的）</div>';
      return;
    }
    let h = '';
    items.forEach(function(it){
      const p = String(it.path || '');
      const badge = it.is_dir ? ICO_FOLDER : kindIcon(it.name, {name: it.name});
      const chk = (mode === 'file' && !it.is_dir)
        ? '<input type="checkbox" class="zfs-pick-chk" data-p="' + esc(p) + '"' + (selected.has(p) ? ' checked' : '') + ' style="margin:0;flex:0 0 auto;accent-color:var(--link)">'
        : '';
      const meta = it.is_dir ? '' : '<span class="sz">' + humanSize(it.size || 0) + '</span>';
      h += '<div class="zfs-pick-row" data-p="' + esc(p) + '" data-dir="' + (it.is_dir ? '1' : '0') + '">' +
        chk + badge + '<span class="nm">' + esc(it.name) + '</span>' + meta + '</div>';
    });
    elList.innerHTML = h;
  }
  async function loadPath(p){
    elList.innerHTML = '<div class="zfs-pick-empty">读取中…</div>';
    elOk.disabled = true;
    try{
      const r = await fetch('/api/fs/list' + (p ? '?path=' + encodeURIComponent(p) : ''), {headers: H});
      const j = await r.json().catch(function(){ return {ok: false, msg: '读取失败（HTTP ' + r.status + '）'}; });
      if(!j || !j.ok){
        paintRows(j);
        renderMeta();
        return;
      }
      if(mode === 'folder' && j.file){
        paintRows({ok: false, msg: '这是一个文件，不是文件夹：' + j.file});
        renderMeta();
        return;
      }
      curPath = j.path || '';
      parentPath = j.parent || '';
      if(!rootsShown && j.roots && j.roots.length){
        rootsShown = true;
        elDrives.innerHTML = j.roots.map(function(d){
          return '<button type="button" class="btn ghost zfs-pick-drive" data-p="' + esc(d.path) + '" style="padding:3px 9px;font-size:12px">' + esc(d.name) + '</button>';
        }).join('');
        elDrives.style.display = 'flex';
      }
      if(!placesShown && j.places && j.places.length){
        placesShown = true;
        elPlaces.innerHTML = j.places.map(function(d){
          return '<button type="button" class="btn ghost zfs-pick-place" data-p="' + esc(d.path) + '" style="padding:3px 9px;font-size:12px">' + esc(d.name) + '</button>';
        }).join('');
        elPlaces.style.display = 'flex';
      }
      selected.clear();
      if(mode === 'file' && j.file && (j.items || []).some(function(it){ return !it.is_dir && it.path === j.file; })){
        selected.add(j.file);
      }
      paintRows(j);
      renderMeta();
    }catch(e){
      elList.innerHTML = '<div class="zfs-pick-empty">读取失败：' + esc(e && e.message ? e.message : e) + '</div>';
      renderMeta();
    }
  }
  function goPath(){
    const v = String(elInput.value || '').trim();
    if(!v) return;
    loadPath(v);
  }
  elGo.addEventListener('click', goPath);
  elInput.addEventListener('keydown', function(e){
    if(e.key === 'Enter'){ e.preventDefault(); e.stopPropagation(); goPath(); }
  });
  elPlaces.addEventListener('click', function(e){
    const t = e.target;
    const b = t && t.closest ? t.closest('.zfs-pick-place') : null;
    if(b) loadPath(b.getAttribute('data-p') || '');
  });
  elList.addEventListener('click', function(e){
    const t = e.target;
    if(!t || !t.closest) return;
    const row = t.closest('.zfs-pick-row');
    if(!row) return;
    const p = row.getAttribute('data-p') || '';
    if(row.getAttribute('data-dir') === '1'){
      loadPath(p);
      return;
    }
    if(mode === 'file'){
      toggleFile(p);
      const c = row.querySelector('.zfs-pick-chk');
      if(c) c.checked = selected.has(p);
    }
  });
  elDrives.addEventListener('click', function(e){
    const t = e.target;
    const b = t && t.closest ? t.closest('.zfs-pick-drive') : null;
    if(b) loadPath(b.getAttribute('data-p') || '');
  });
  elUp.addEventListener('click', function(){ if(parentPath) loadPath(parentPath); });
  elCancel.addEventListener('click', closePicker);
  elOk.addEventListener('click', async function(){
    if(elOk.disabled) return;
    const modeNow = mode;
    const send = modeNow === 'file'
      ? {mode: 'file', paths: Array.from(selected)}
      : {mode: 'folder', path: curPath};
    closePicker();
    try{
      const r = await fetch('/api/extra/add', {method:'POST',
        headers:Object.assign({'Content-Type':'application/json'}, H),
        body: JSON.stringify(send)});
      const j = await r.json();
      if(!j.ok && j.msg) uiAlert(j.msg);
      else if(j.msg && j.msg.indexOf('取消') < 0 && modeNow === 'file' && j.added === undefined) uiAlert(j.msg);
      else if(j.msg && j.msg.indexOf('取消') < 0 && ((j.added !== undefined && j.added < ((send.paths || []).length)) || (modeNow !== 'file' && !j.ok))) uiAlert(j.msg);
      loadRoomVideos(true);
      tick();
    }catch(e){ uiAlert('请求失败：' + e); }
  });
  mask.addEventListener('mousedown', function(e){ if(e.target === mask) closePicker(); });
  document.addEventListener('keydown', onKey, true);
  mask.appendChild(box);
  document.body.appendChild(mask);
  try{ elInput.focus(); }catch(e){}
  loadPath('');
}

async function pickFolder(mode){
  openFsPicker(mode || 'folder');
}
function toggleNatterHint(){
  const t = document.getElementById('nt-hint-text');
  const b = document.getElementById('nt-hint-btn');
  if(!t || !b) return;
  const open = t.getAttribute('data-open') === '1';
  if(open){
    t.setAttribute('data-open', '0');
    t.style.whiteSpace = 'nowrap';
    t.style.overflow = 'hidden';
    t.style.textOverflow = 'ellipsis';
    b.textContent = '展开';
  }else{
    t.setAttribute('data-open', '1');
    t.style.whiteSpace = 'normal';
    t.style.overflow = 'visible';
    t.style.textOverflow = 'clip';
    b.textContent = '收起';
  }
}
async function setUpnp(on){
  upnpDirtyAt = Date.now();
  try{
    const r = await fetch('/api/natter/upnp', {method:'POST',
      headers:Object.assign({'Content-Type':'application/json'}, H),
      body: JSON.stringify({on:on})});
    const j = await r.json();
    if(!j.ok) uiAlert(j.msg || '设置失败');
    else if(j.restarted) uiAlert('设置已保存，ZerolSTUN 已按新设置重启');
    tick();
  }catch(e){ uiAlert('请求失败：' + e); }
}
async function setAuto(on){
  autoDirtyAt = Date.now();      // 别让 tick 在服务端落盘前把勾选状态弹回去
  try{
    const r = await fetch('/api/natter/autostart', {method:'POST',
      headers:Object.assign({'Content-Type':'application/json'}, H),
      body: JSON.stringify({on:on})});
    const j = await r.json();
    if(!j.ok) uiAlert(j.msg || '设置失败');
    tick();
  }catch(e){ uiAlert('请求失败：' + e); }
}
let notifyDirtyAt = 0;
async function toggleNotifyCfg(force){
  const box = document.getElementById('wn-cfg');
  const btn = document.getElementById('wn-cfg-btn');
  if(!box) return;
  const show = (typeof force === 'boolean') ? force : (box.style.display === 'none');
  if(!show){
    box.style.display = 'none';
    if(btn) btn.textContent = '配置 ▾';
    return;
  }
  box.style.display = '';
  if(btn) btn.textContent = '收起 ▴';
  try{
    const r = await fetch('/api/notify-watch', {headers: H});
    const j = await r.json().catch(function(){ return {}; });
    if(!j || j.ok !== true){ uiAlert((j && j.msg) || '读取配置失败'); return; }
    const setV = function(id, v){
      const el = document.getElementById(id);
      if(el) el.value = v == null ? '' : String(v);
    };
    setV('wn-url', j.url);
    setV('wn-secret-file', j.secret_file);
    setV('wn-secret-env', j.secret_env);
    const inc = j.include || {};
    const setC = function(id, k){
      const el = document.getElementById(id);
      if(el) el.checked = inc[k] !== false;
    };
    setC('wn-inc-title', 'title');
    setC('wn-inc-episode', 'episode');
    setC('wn-inc-position', 'position');
    setC('wn-inc-rate', 'rate');
    setC('wn-inc-members', 'members');
    setC('wn-inc-join', 'join_url');
  }catch(e){ uiAlert('请求失败：' + e); }
}
async function saveNotifyCfg(){
  const val = function(id){
    const el = document.getElementById(id);
    return el ? String(el.value || '').trim() : '';
  };
  const chk = function(id){
    const el = document.getElementById(id);
    return !!(el && el.checked);
  };
  const body = {
    url: val('wn-url'),
    secret_file: val('wn-secret-file'),
    secret_env: val('wn-secret-env'),
    include: {
      title: chk('wn-inc-title'),
      episode: chk('wn-inc-episode'),
      position: chk('wn-inc-position'),
      rate: chk('wn-inc-rate'),
      members: chk('wn-inc-members'),
      join_url: chk('wn-inc-join')
    }
  };
  try{
    const r = await fetch('/api/notify-watch/config', {method:'POST',
      headers:Object.assign({'Content-Type':'application/json'}, H),
      body: JSON.stringify(body)});
    const j = await r.json().catch(function(){ return {}; });
    if(!j || j.ok !== true){ uiAlert((j && j.msg) || '保存失败'); return; }
    toggleNotifyCfg(false);
    tick();
  }catch(e){ uiAlert('请求失败：' + e); }
}
async function setWatchNotify(on){
  notifyDirtyAt = Date.now();    // 别让 tick 在服务端落盘前把勾选状态弹回去
  try{
    const r = await fetch('/api/notify-watch', {method:'POST',
      headers:Object.assign({'Content-Type':'application/json'}, H),
      body: JSON.stringify({on:on})});
    const j = await r.json().catch(function(){ return {}; });
    if(!j || j.ok !== true){
      const box = document.getElementById('wn-enabled');
      if(box) box.checked = !on;
      uiAlert((j && j.msg) || '设置失败');
      const cfg = document.getElementById('wn-cfg');
      if((!j || j.configured === false) && cfg && cfg.style.display === 'none'){
        toggleNotifyCfg(true);
      }
    }
    tick();
  }catch(e){
    uiAlert('请求失败：' + e);
    const box = document.getElementById('wn-enabled');
    if(box) box.checked = !on;
  }
}
async function openPath(p){
  try{
    const r = await fetch('/api/open-path', {method:'POST',
      headers:Object.assign({'Content-Type':'application/json'}, H),
      body: JSON.stringify({path:p})});
    const j = await r.json();
    if(!j.ok) uiAlert(j.msg || '打开失败');
  }catch(e){ uiAlert('请求失败：' + e); }
}
async function removeExtra(p){
  if(!_once('removeextra')) return;
  // 误删无风险：随时可以重新添加，所以不再弹确认
  try{
    await fetch('/api/extra/remove', {method:'POST',
      headers:Object.assign({'Content-Type':'application/json'}, H),
      body: JSON.stringify({path:p})});
    loadRoomVideos(true);      // 同理：删掉的挂载里的片子要立刻从清单里退场
    tick();
  }catch(e){ uiAlert('请求失败：' + e); }
}
async function shutdown(){
  if(!(await uiConfirm('确定停止服务？所有分享链接会立即失效。', {danger: true}))) return;
  try{ await fetch('/api/shutdown', {method:'POST', headers:H}); }catch(e){}
  document.body.innerHTML='<div class="wrap"><h1>服务已停止</h1>'+
    '<div class="sub">页面会自动关闭；需要时双击 ZerolFS.exe 重新启动。</div></div>';
  setTimeout(function(){ try{ window.close(); }catch(e){} }, 600);
}
async function tick(){
  let s;
  try{
    const r = await fetch('/api/state', {headers:H});
    if(r.status === 403){
      // 服务在跑，只是这页的控制台口令不对了（admin_token.txt 重建 / 旧标签页）。
      // 403 不能被当成「服务已停止」，否则页面会自己关掉，而服务其实好好的。
      clearInterval(timer);
      setHTML('tok-list', '<div class="muted">控制台口令已失效：关掉这个页面，重新双击 ZerolFS.exe 打开</div>');
      return;
    }
    if(!r.ok){
      // 5xx 当一次性失败：本机反代/安全软件偶尔拦一下，下一轮重试即可，
      // 不能累计 downTicks 把页面自己判死并关掉。
      if(r.status >= 500) return;
      throw new Error('HTTP ' + r.status);
    }
    s = await r.json();
    downTicks = 0;
  }catch(e){
    // 只有「请求不到 / 响应不是 JSON」才算服务没了。
    // 渲染阶段的异常绝不能走到这里——否则页面会自己把自己判死并关掉。
    downTicks++;
    if(downTicks >= 2){
      clearInterval(timer);
      serverGone();
    }else{
      // 第一次失败后马上快速重试，别再等下一个 2.5 秒周期——服务停止后页面要尽快关掉
      setTimeout(function(){ if(downTicks === 1) tick(); }, 400);
    }
    return;
  }
  if(!s || s.ok === false){
    // 服务在，但这一次状态没取到：不停止轮询，下一轮自动恢复
    console.error('控制台状态读取失败（稍后重试）：', s && s.msg);
    return;
  }
  try{
    const v6 = s.v6 || [], lan = s.lan || [];
    setText('n-file', s.files);
    setText('n-size', s.size);
    setText('n-port', s.port);
    const dEl = document.getElementById('n-domain');
    if(dEl && document.activeElement !== dEl){
      dEl.value = s.public_host || '';    // 正在输入时别覆盖
    }
    const bEl = document.getElementById('n-dual');
    if(bEl) bEl.checked = s.dual_stack !== false;
    ownerName = s.owner_name || '';
    if(s.theme) themes.main = Object.assign({}, THEME_FALLBACK, s.theme);
    if(s.theme_share) themes.share = Object.assign({}, THEME_FALLBACK, s.theme_share);
    if(s.theme_party) themes.party = Object.assign({}, THEME_FALLBACK, s.theme_party);
    bgUrls.main = (s.background_url || {}).main || '';
    bgUrls.share = (s.background_url || {}).share || '';
    bgUrls.party = (s.background_url || {}).party || '';
    presets = s.theme_presets || [];
    renderRoom(s.room || null);
    loadPrecacheList(false);
    setText('share-dir', s.share_dir);
    renderShareItems(s.share_items || []);
    renderUploads(s.uploads_log || []);

    let ah = '';
    const blist = s.base_list || [];
    if(blist.length){
      blist.forEach(function(b){ ah += addrRow(b.label, b.url); });
    }else{
      if(v6.length) ah += addrRow('公网 IPv6', v6[0]);
      v6.slice(1).forEach(function(u){ ah += addrRow('IPv6', u); });
      lan.forEach(function(u){ ah += addrRow('局域网', u); });
    }
    setHTML('addrs', ah || '<div class="muted">没有探测到可用地址</div>');

    const oi = document.getElementById('owner-name');
    if(oi && document.activeElement !== oi && !ownerDirty) oi.value = s.owner_name || '';
    lastExtra = s.extra || [];
    renderScopes(s);

    const bases = (s.token_bases && s.token_bases.length)
      ? s.token_bases : [{label:'地址', short:'地址', url:(s.base || '')}];
    let tl = '';
    const qlimit = (s.upload_quota && s.upload_quota.limit) || 0;
    if(s.session_code) tl += tokRow({code:s.session_code, session:true}, bases, qlimit);
    (s.tokens||[]).forEach(function(t){ tl += tokRow(t, bases, qlimit); });
    lastTokens = s.tokens || [];
    // 额外分享路径签名：变了就说明有改名/增删，一起看下拉要立刻重拉
    setHTML('tok-list', tl || '<div class="muted">还没有分享链接</div>');

    let ex = '';
    (s.extra||[]).forEach(function(e){ ex += extraRow(e); });
    setHTML('extra-list', ex || '<div class="muted">还没有额外路径</div>');
    // 挂载改名/增删后，一起看下拉要立刻跟上：否则要等它自己的 15 秒节流，
    // 看起来像「额外分享变了、下拉却还是旧名字」
    const exSig = (s.extra||[]).map(function(e){ return e.path; }).join('|');
    if(exSig !== lastExtraSig){ lastExtraSig = exSig; loadRoomVideos(true); }

    const n = s.natter || {};
    const upnpBox = document.getElementById('nt-upnp');
    const autoBox = document.getElementById('nt-auto');
    // 用户刚点完开关、后端还没落盘的那几轮不要弹回去
    if(upnpBox && Date.now() - upnpDirtyAt > 4000) upnpBox.checked = !!n.upnp;
    if(autoBox && Date.now() - autoDirtyAt > 4000) autoBox.checked = !!n.autostart;
    const wn = s.notify_watch || {};
    const wnBox = document.getElementById('wn-enabled');
    if(wnBox && Date.now() - notifyDirtyAt > 4000) wnBox.checked = !!wn.enabled;
    document.getElementById('nt-dot').className = 'dot ' + (n.running ? 'on' : (n.error ? 'err' : ''));
    document.getElementById('nt-state').textContent =
      n.running ? 'ZerolSTUN 运行中' : (n.error ? 'ZerolSTUN 异常' : 'ZerolSTUN 未启动');
    document.getElementById('nt-start').disabled = !n.available || !!n.running;
    document.getElementById('nt-stop').disabled = !n.running;
    setText('nt-log', (n.log||[]).join('\n') || '（暂无输出）');

    renderActivity(s.activity || {});
    renderPerf(s.perf || {}, s.watching || {});
    const q = s.upload_quota || {};
    const capEl = document.getElementById('up-cap');
    if(capEl) capEl.textContent = q.limit ? humanSize(q.limit) : '不限';
    const concEl = document.getElementById('up-conc');
    if(concEl) concEl.textContent = String(q.concurrency || 2);
  }catch(e){
    // 字段缺了/渲染炸了只是这一轮画不全，下一轮会补，绝不能当服务停了
    console.error('控制台渲染失败（下一轮重试）：', e);
  }
}
let downTicks = 0;
let ownerDirty = false;
let upnpDirtyAt = 0;
let autoDirtyAt = 0;
function serverGone(){
  if(window.__gone) return;
  window.__gone = true;
  document.body.innerHTML = '<div class="wrap"><h1>服务已停止</h1>' +
    '<div class="sub">这个页面会自动关闭；如果没反应，手动关掉标签页即可。</div></div>';
  try{ window.close(); }catch(e){}
  setTimeout(function(){ try{ window.close(); }catch(e){} }, 400);
  setTimeout(function(){ try{ window.close(); }catch(e){} }, 1200);
}
document.addEventListener('keydown', function(e){
  if(e.key !== 'Escape') return;
  const rp = document.getElementById('reply-modal');
  if(rp && rp.style.display === 'block'){ closeReplyPopup(); return; }
  if(themeDraft){ closeTheme(); return; }
  closeModal();
});
const timer = setInterval(tick, 2500);
tick();

const EV_FNS = {
  e1: function(el, ev){ deletePrecache(el.dataset.rel) },
  e2: function(el, ev){ openRoom() },
  e3: function(el, ev){ copyRoom() },
  e4: function(el, ev){ stopRoom() },
  e5: function(el, ev){ copyIt(el.dataset.u, el) },
  e6: function(el, ev){ copyShare(el.dataset.c, el.dataset.u, el) },
  e7: function(el, ev){ editScopes(el.dataset.c) },
  e8: function(el, ev){ revoke(el.dataset.c) },
  e9: function(el, ev){ toggleBrowse(el.dataset.p) },
  e10: function(el, ev){ openAuth(el.dataset.auth) },
  e11: function(el, ev){ openPath(el.dataset.p) },
  e12: function(el, ev){ removeExtra(el.dataset.p) },
  e13: function(el, ev){ copyIt(el.dataset.ip, el) },
  e14: function(el, ev){ setThemeTarget(el.dataset.t) },
  e15: function(el, ev){ pickBg(el) },
  e16: function(el, ev){ el.previousElementSibling.click() },
  e17: function(el, ev){ clearBg() },
  e18: function(el, ev){ applyPreset(el.value) },
  e19: function(el, ev){ savePreset() },
  e20: function(el, ev){ deletePreset() },
  e21: function(el, ev){ openTheme() },
  e22: function(el, ev){ shutdown() },
  e23: function(el, ev){ act('/api/open-share') },
  e24: function(el, ev){ pickFolder('folder') },
  e25: function(el, ev){ pickFolder('file') },
  e26: function(el, ev){ ttlChanged() },
  e27: function(el, ev){ if(ev.key==='Enter'&&!ev.isComposing){ev.preventDefault();createToken();} },
  e28: function(el, ev){ createToken() },
  e29: function(el, ev){ roomVideoChanged() },
  e30: function(el, ev){ createRoom() },
  e31: function(el, ev){ toggleRoomCfg() },
  e32: function(el, ev){ cfgChanged() },
  e33: function(el, ev){ precacheAction() },
  e34: function(el, ev){ saveDomain() },
  e35: function(el, ev){ if(ev.key==='Enter')saveDomain() },
  e36: function(el, ev){ saveDual() },
  e37: function(el, ev){ act('/api/natter/start') },
  e38: function(el, ev){ act('/api/natter/stop') },
  e39: function(el, ev){ setUpnp(el.checked) },
  e40: function(el, ev){ setAuto(el.checked) },
  e41: function(el, ev){ toggleNatterHint() },
  e42: function(el, ev){ ownerDirty=true },
  e43: function(el, ev){ saveOwner() },
  e44: function(el, ev){ if(ev.target===el) closeModal() },
  e45: function(el, ev){ closeModal() },
  e46: function(el, ev){ saveScopes() },
  e47: function(el, ev){ if(ev.target===el) closeTheme() },
  e48: function(el, ev){ followTheme() },
  e49: function(el, ev){ closeTheme() },
  e50: function(el, ev){ saveTheme() },
  e51: function(el, ev){ if(ev.target===el) closeReplyPopup() },
  e52: function(el, ev){ copyReplyText() },
  e53: function(el, ev){ openReplyFiles() },
  e54: function(el, ev){ closeReplyPopup() },
  e55: function(el, ev){ openTranscode() },
  e56: function(el, ev){ setWatchNotify(el.checked) },
  e57: function(el, ev){ toggleNotifyCfg() },
  e58: function(el, ev){ saveNotifyCfg() },
  e59: function(el, ev){ toggleNotifyCfg(false) },
};

  const _evTypes = ["change", "click", "input", "keydown"];
  const _onEv = function(ev){
    const t = ev.target && ev.target.closest ? ev.target.closest('[data-ev]') : null;
    if(!t) return;
    const tp = t.getAttribute('data-evt') || 'click';
    if(tp !== ev.type) return;
    const fn = EV_FNS[t.getAttribute('data-ev')];
    if(fn){
      try{ fn(t, ev); }catch(err){ console.error('event handler failed', err); }
    }
  };
  _evTypes.forEach(function(tp){ root.addEventListener(tp, _onEv); });
  return function cleanup(){
    try{ clearInterval(timer); }catch(e){}
    _evTypes.forEach(function(tp){ root.removeEventListener(tp, _onEv); });
  };
}
