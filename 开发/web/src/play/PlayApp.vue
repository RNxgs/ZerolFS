<template>
  <div class="wrap">
    <div id="wmain">
      <aside id="minfo" class="card">
        <div class="body" style="padding:12px">
          <div class="muted" style="font-size:12.5px;margin-bottom:8px">视频信息</div>
          <div v-for="(r, i) in boot.rows" :key="i" class="krow">
            <span class="k">{{ r[0] }}</span><span>{{ r[1] }}</span>
          </div>
          <div v-if="boot.with_audio_sel || boot.with_sub_sel" class="trkbox">
            <label v-if="boot.with_audio_sel" class="trkrow">
              <span>音轨</span>
              <select id="asel" v-model="audioSel" @change="chgTrk">
                <option value="">自动（第一条）</option>
                <option v-for="o in boot.audio_opts" :key="o.value" :value="o.value">{{ o.label }}</option>
              </select>
            </label>
            <label v-if="boot.with_sub_sel" class="trkrow">
              <span>字幕</span>
              <select id="ssel" v-model="subSel" @change="chgTrk">
                <option value="">自动</option>
                <option v-for="o in boot.sub_opts" :key="o.value" :value="o.value">{{ o.label }}</option>
              </select>
            </label>
          </div>
        </div>
      </aside>
      <div id="wcol">
        <div class="card" style="overflow:hidden;border-radius:0;margin-bottom:0;background:#000">
          <video id="v" ref="videoEl" class="wv" controls autoplay playsinline></video>
        </div>
        <div class="sub" id="pstat" style="margin:10px 0 0">{{ boot.file }} · 加载中，首屏稍候</div>
        <div class="note" id="perr" :style="{ display: 'none' }"></div>
        <div v-if="boot.sub_note" class="note" style="margin-top:6px">{{ boot.sub_note }}</div>
        <div class="note" style="margin-top:6px">为避免视频播放异常，电脑请用 Chrome / 夸克播放，手机请用 Chrome / 夸克播放，iOS 直接用 Safari 即可。</div>
        <div class="row" style="margin-top:14px">
          <button class="btn ghost" type="button" @click="goBack">返回</button>
        </div>
      </div>
      <aside id="eplist" class="card">
        <div class="body" style="padding:12px">
          <div class="muted" style="font-size:12.5px;margin-bottom:8px">共 {{ boot.eps.length }} 集</div>
          <div id="epbox">
            <a v-for="ep in boot.eps" :key="ep.i" class="ep" :class="{ on: ep.on }" :href="ep.href">
              <span class="epn">{{ String(ep.i).padStart(2, '0') }}</span>
              <span :title="ep.name">{{ ep.name }}</span>
            </a>
          </div>
        </div>
      </aside>
    </div>
    <div class="footer">{{ footer }}</div>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue';
import { readBootstrap } from '../shared/bootstrap';

const boot: any = readBootstrap();
const videoEl = ref<HTMLVideoElement | null>(null);
const statEl = ref<HTMLElement | null>(null);
const audioSel = ref('');
const subSel = ref('');
const footer = computed(() => (boot.owner ? `ZerolFS · 由 ${boot.owner} 分享` : 'ZerolFS · 仅供分享文件使用'));
const BAD = '这台设备解不了这个视频的编码（HEVC / HDR 最常见）：换 Chrome 或手机浏览器，或用「视频转码工具」转成 H.264 再看。';

let hls: any = null;
let switching = false;
let ended = false;
let progTimer: number | null = null;
let subTimer: number | null = null;

(function initSelects() {
  const a = (boot.audio_opts || []).find((o: any) => o.selected);
  audioSel.value = a ? a.value : '';
  const s = (boot.sub_opts || []).find((o: any) => o.selected);
  subSel.value = s ? s.value : '';
})();

function say(msg: string) {
  const err = document.getElementById('perr');
  if (!err) return;
  err.textContent = msg;
  err.style.display = 'block';
}

function goBack() {
  try { history.back(); } catch (_) { location.href = '/?k=' + encodeURIComponent(boot.k || ''); }
}

function bye() {
  if (boot.direct || !boot.sid) return;
  try {
    fetch('/hls/' + boot.sid + '/bye?c=' + encodeURIComponent(boot.tag || ''), { keepalive: true });
  } catch (_) { /* ignore */ }
}

function chgTrk() {
  switching = true;
  bye();
  const x = new URL(location.href);
  if (audioSel.value !== '') x.searchParams.set('audio', audioSel.value);
  else x.searchParams.delete('audio');
  if (subSel.value !== '') x.searchParams.set('sub', subSel.value);
  else x.searchParams.delete('sub');
  location.href = x.toString();
}

function loadHlsLib(): Promise<any> {
  return new Promise((resolve) => {
    if ((window as any).Hls) return resolve((window as any).Hls);
    const sc = document.createElement('script');
    sc.src = '/hlsjs/hls.min.js';
    sc.onload = () => resolve((window as any).Hls || null);
    sc.onerror = () => resolve(null);
    document.head.appendChild(sc);
  });
}

function sendProgress(byeFlag: boolean) {
  const v = videoEl.value;
  if (!v) return;
  try {
    fetch('/vp?k=' + encodeURIComponent(boot.k || ''), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      keepalive: !!byeFlag,
      body: JSON.stringify({
        vt: boot.vt, v: boot.vid, t: v.currentTime || 0,
        d: (isFinite(v.duration) && v.duration > 0) ? v.duration : 0,
        p: !!v.paused, bye: !!byeFlag,
      }),
    }).catch(() => {});
  } catch (_) { /* ignore */ }
}

async function setupPlayer() {
  const v = videoEl.value;
  if (!v) return;
  const url: string = boot.src;
  const nm: string = boot.file;
  const stat = document.getElementById('pstat');
  const err = document.getElementById('perr');
  v.addEventListener('playing', () => {
    if (stat) stat.textContent = nm + ' · 正在播放';
    if (err) err.style.display = 'none';
  });
  let H: any = null;
  if (!boot.direct) H = await loadHlsLib();
  if (H && H.isSupported()) {
    hls = new H({ enableWorker: false, maxBufferLength: 60, backBufferLength: 30 });
    hls.on(H.Events.ERROR, (e: any, d: any) => {
      if (!d || !d.fatal) return;
      if (d.type === 'networkError') {
        fetch(url).then((r) => {
          if (r.status === 404) say('播放会话已经结束（或这一段还没转好）：回到目录页重新点「播放」就行。');
          else say('转码失败：多半是内存 / 显卡不够，或源文件读不了；详情见控制器的日志 zerolfs.log。');
        }).catch(() => { say('网络断了：检查连接后刷新页面。'); });
        return;
      }
      say(BAD);
    });
    hls.loadSource(url);
    hls.attachMedia(v);
  } else {
    v.src = url;
  }
  v.addEventListener('error', () => {
    const e: any = v.error;
    say((e && e.code === 4) ? BAD : '视频加载失败：刷新页面重试；一直不行就换 Chrome / Edge 打开。');
  });
  if (boot.has_sub) {
    const su = url.replace('index.m3u8', 'sub.vtt');
    const waitSub = (n: number) => {
      fetch(su).then((r) => {
        if (r.ok) {
          const ts = v.querySelectorAll('track');
          for (let i = 0; i < ts.length; i++) ts[i].remove();
          const t = document.createElement('track');
          t.kind = 'subtitles';
          t.label = '中文';
          t.srclang = 'zh';
          t.default = true;
          t.src = su;
          v.appendChild(t);
          t.addEventListener('load', () => {
            try { (t as any).track.mode = 'showing'; } catch (_) { /* ignore */ }
          });
          return;
        }
        if (n < 40) subTimer = window.setTimeout(() => waitSub(n + 1), 3000);
      }).catch(() => {
        if (n < 40) subTimer = window.setTimeout(() => waitSub(n + 1), 3000);
      });
    };
    waitSub(0);
  }
  // 观看进度心跳
  const tickProg = () => { if (!ended) sendProgress(false); };
  progTimer = window.setInterval(tickProg, 2000);
  v.addEventListener('play', () => { ended = false; sendProgress(false); });
  v.addEventListener('pause', () => { sendProgress(false); });
  v.addEventListener('ended', () => { ended = true; sendProgress(true); });
  window.addEventListener('pagehide', () => { ended = true; sendProgress(true); });
  sendProgress(false);
}

onMounted(() => {
  if (!boot.direct) {
    window.addEventListener('pagehide', () => { if (!switching) bye(); });
  }
  setupPlayer();
});

onBeforeUnmount(() => {
  if (progTimer) clearInterval(progTimer);
  if (subTimer) clearTimeout(subTimer);
  if (hls) { try { hls.destroy(); } catch (_) { /* ignore */ } }
});
</script>

<style>
body .wrap{max-width:99vw;padding:10px 14px 28px}
.wv{width:100%;height:auto;aspect-ratio:16/9;max-height:calc(100vh - 56px);display:block;background:#000;object-fit:contain;margin:0 auto}
#wmain{display:flex;gap:10px;align-items:flex-start}
#wcol{order:1;flex:1 1 auto;min-width:0}
#minfo{order:0;flex:0 0 clamp(150px,13vw,320px);max-height:calc(100vh - 56px);overflow:auto}
#eplist{order:2;flex:0 0 clamp(150px,13vw,320px);max-height:calc(100vh - 56px);overflow:auto}
@media (max-width:1240px){
  #wmain{flex-wrap:wrap}
  #wcol{order:1;flex:1 1 100%}
  #minfo{order:2;max-height:none}
  #eplist{order:3;max-height:none}
  #minfo,#eplist{flex:1 1 0;min-width:min(100%,280px)}
}
#minfo .krow{display:flex;justify-content:space-between;gap:10px;font-size:13px;line-height:1.7;overflow-wrap:anywhere}
#minfo .krow .k{color:var(--muted);flex:0 0 auto}
.trkbox{margin-top:10px;padding-top:10px;border-top:1px solid var(--border)}
.trkrow{display:flex;align-items:center;gap:8px;margin-top:6px;font-size:12.5px;color:var(--muted)}
.trkrow span{flex:0 0 auto;min-width:34px}
.trkrow select{flex:1 1 auto;min-width:0;font-size:12.5px;padding:4px 6px;background:var(--elev);color:var(--text);border:1px solid var(--border);border-radius:6px}
#epbox{display:grid;gap:4px;grid-template-columns:repeat(auto-fill,minmax(108px,1fr))}
#eplist .ep{display:flex;gap:8px;padding:7px 9px;border-radius:8px;cursor:pointer;font-size:13px;line-height:1.35;overflow-wrap:anywhere;min-width:0;text-decoration:none;color:inherit}
#eplist .ep:hover{background:var(--hover)}
#eplist .ep.on{background:var(--wash);color:var(--link)}
#eplist .epn{flex:0 0 auto;color:var(--muted);font-variant-numeric:tabular-nums}
#eplist .ep.on .epn{color:var(--link)}
video::cue{background:transparent;color:#fff;font-family:"KaiTi","楷体","STKaiti","Kaiti SC",serif;text-shadow:0 0 3px #000,0 0 2px #000,1px 1px 2px #000}
</style>
