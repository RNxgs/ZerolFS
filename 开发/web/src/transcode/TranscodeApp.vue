<template>
  <div
    class="tr-app"
    @dragenter.prevent="onDragEnter"
    @dragover.prevent="onDragOver"
    @dragleave.prevent="onDragLeave"
    @drop.prevent="onDrop"
  >
    <div v-if="!st" class="tr-loading">正在准备转码窗口…</div>
    <template v-else>
      <header class="tr-head">
        <div class="tr-title">
          <div class="tr-title-line">
            <h1>视频转码</h1>
            <span class="tr-badge mono">LOCAL</span>
          </div>
          <p>把视频转成指定平台都能播放的格式<span class="sep">·</span>全程本地处理，不上传</p>
        </div>
        <div class="tr-head-actions">
          <button type="button" class="btn ghost" :class="{ on: panel === 'standards' }" @click="togglePanel('standards')">各平台播放要求</button>
          <button type="button" class="btn ghost" :class="{ on: panel === 'help' }" @click="togglePanel('help')">说明</button>
        </div>
      </header>

      <div class="tr-body" :class="{ 'has-panel': !!panel }">
        <!-- ① 文件 -->
        <section class="tr-left card">
          <div class="card-head">
            <span class="step mono">01</span>
            <h2>选择视频</h2>
            <span class="count mono">{{ st.count }} 个文件</span>
          </div>
          <div class="dropzone" :class="{ over: dragging, off: locked }" @click="!locked && openPicker('file')">
            <div class="dz-plus">＋</div>
            <div class="dz-title">{{ adding ? '正在读取视频信息…' : '把视频或文件夹拖到这里' }}</div>
            <div class="dz-sub">也可以点下面的按钮挑文件</div>
          </div>
          <div class="btn-row">
            <button type="button" class="btn" :disabled="locked" @click="openPicker('file')">添加文件</button>
            <button type="button" class="btn" :disabled="locked" @click="openPicker('folder')">添加文件夹</button>
            <button type="button" class="btn ghost" :disabled="locked || !st.count" @click="clearAll">清空</button>
          </div>
          <div class="file-list">
            <div v-if="!st.files.length" class="file-empty">
              还没有文件。<br>
              把片子拖进这个窗口就行，<br>
              文件夹也可以整个拖进来。
            </div>
            <button
              v-for="f in st.files"
              :key="f.path"
              type="button"
              class="file-row"
              :class="{ sel: f.selected, off: locked }"
              :title="f.path"
              @click="selectFile(f.path)"
            >
              <span class="fr-main">
                <span class="fr-line">
                  <span class="fr-name">{{ f.name }}</span>
                  <span v-if="f.custom" class="chip">单独</span>
                </span>
                <span class="fr-desc">{{ f.describe }}</span>
              </span>
              <span class="fr-side">
                <span class="fr-state" :class="stateClass(f.state)">{{ f.state }}</span>
                <span class="mini" role="button" tabindex="0" @click.stop="showInfo(f.path)" @keydown.enter.stop="showInfo(f.path)">信息</span>
                <span class="mini danger" role="button" tabindex="0" :class="{ dis: locked }" @click.stop="!locked && removeFile(f.path)" @keydown.enter.stop="!locked && removeFile(f.path)">移出</span>
              </span>
            </button>
          </div>
          <div class="left-foot">mp4 / mkv / mov / avi / webm / ts 等</div>
        </section>

        <!-- ② / ③ 标准与细节 -->
        <section class="tr-right">
          <div class="tr-right-scroll">
            <div class="card">
              <div class="card-head">
                <span class="step mono">02</span>
                <h2>转换标准</h2>
              </div>
              <div class="presets">
                <button
                  v-for="p in PRESETS"
                  :key="p.key"
                  type="button"
                  class="preset"
                  :class="{ sel: st.preset_key === p.key, off: locked }"
                  :disabled="locked"
                  @click="choosePreset(p.key)"
                >
                  <span class="preset-title">{{ p.title }}</span>
                  <span class="preset-desc">{{ p.desc }}</span>
                </button>
              </div>
            </div>

            <div v-if="!st.custom_panel" class="card guide-card">
              <div class="card-head">
                <span class="step mono">✓</span>
                <h2>谁都能播</h2>
              </div>
              <div class="guide-body">
                <p>MP4 + H.264（8-bit SDR）+ AAC，任何设备、任何浏览器打开就能播。</p>
                <p>源本身就是 H.264 且不是 HDR 时只换封装、不重压，画面零损失；不能直接播的才重压，HDR 转成 SDR，高色深压成 8-bit。</p>
                <p>声音：AAC / MP3 原样带走；AC-3 / E-AC-3 / DTS / TrueHD / ALAC 与带 PCE 的 AAC 一律转 AAC，声道跟随源（最多 5.1）。</p>
                <p class="guide-tip">需要自己定容器、编码、显卡加速、画质、分辨率、HDR 与字幕时，点上面的「自定义」。</p>
              </div>
            </div>

            <div v-show="st.custom_panel" class="card">
              <div class="card-head">
                <span class="step mono">03</span>
                <h2>细节</h2>
                <span class="target mono" :title="st.target_label">{{ st.target_label }}</span>
              </div>
              <div class="detail-panel" :class="{ dim: locked }">
                <div class="dgroup">
                  <div class="dgroup-title">输出</div>
                  <div class="drow">
                    <span class="dlbl">容器</span>
                    <div class="seg">
                      <button
                        v-for="o in [{ k: 'mp4', t: 'MP4' }, { k: 'mkv', t: 'MKV' }]"
                        :key="o.k"
                        type="button"
                        :class="{ on: st.display.container === o.k }"
                        :disabled="locked"
                        @click="setSeg('container', o.k)"
                      >{{ o.t }}</button>
                    </div>
                  </div>
                  <div class="drow">
                    <span class="dlbl">视频编码</span>
                    <div class="vcodec-wrap">
                      <div class="seg">
                        <button
                          v-for="lbl in st.options.vcodec"
                          :key="lbl"
                          type="button"
                          :class="{ on: st.display.vcodec === lbl }"
                          :disabled="locked"
                          @click="setSeg('vcodec', VCODE_CODE[lbl])"
                        >{{ lbl }}</button>
                      </div>
                      <button
                        type="button"
                        class="hwbox"
                        :class="{ on: hwOn, dis: !st.ui.hw_enabled || locked }"
                        :disabled="!st.ui.hw_enabled || locked"
                        title="有 N 卡时把编码交给显卡（NVENC），快 10 倍以上"
                        @click="toggleHw"
                      >
                        <span class="sw-track"><span class="sw-dot"></span></span>
                        <span>显卡加速</span>
                      </button>
                    </div>
                  </div>
                  <div class="drow" v-show="st.visible.tag">
                    <span class="dlbl">标签</span>
                    <div class="seg">
                      <button
                        v-for="o in [{ k: 'hvc1', t: 'hvc1' }, { k: 'hev1', t: 'hev1' }]"
                        :key="o.k"
                        type="button"
                        :class="{ on: st.display.tag === o.k }"
                        :disabled="locked"
                        @click="setSeg('tag', o.k)"
                      >{{ o.t }}</button>
                    </div>
                  </div>
                </div>

                <div class="dgroup" v-show="st.visible.quality_group">
                  <div class="dgroup-title">画质</div>
                  <div class="drow" v-show="st.visible.crf">
                    <span class="dlbl">画质</span>
                    <div class="crf-wrap">
                      <input
                        type="range"
                        min="16"
                        max="30"
                        step="1"
                        class="slider"
                        :value="crfLocal"
                        :disabled="locked"
                        @input="onCrfInput"
                        @change="commitCrf"
                      >
                      <span class="crf-label mono">{{ crfLocal }} · {{ crfWordText }}</span>
                    </div>
                  </div>
                  <div class="drow" v-show="st.visible.speed">
                    <span class="dlbl">速度</span>
                    <div class="seg">
                      <button
                        v-for="o in SPEED_OPTS"
                        :key="o.k"
                        type="button"
                        :class="{ on: st.display.speed === o.t }"
                        :disabled="locked"
                        @click="setSeg('speed', o.k)"
                      >{{ o.t }}</button>
                    </div>
                  </div>
                  <div class="drow" v-show="st.visible.height">
                    <span class="dlbl">分辨率</span>
                    <div class="seg">
                      <button
                        v-for="lbl in st.options.height"
                        :key="lbl"
                        type="button"
                        :class="{ on: st.display.height === lbl }"
                        :disabled="locked"
                        @click="setSeg('height', HEIGHT_CODE[lbl])"
                      >{{ lbl }}</button>
                    </div>
                  </div>
                  <div class="drow" v-show="st.visible.color">
                    <span class="dlbl">色彩</span>
                    <div class="seg">
                      <button
                        v-for="lbl in st.options.color"
                        :key="lbl"
                        type="button"
                        :class="{ on: st.display.color === lbl }"
                        :disabled="locked"
                        @click="setSeg('color', COLOR_CODE[lbl])"
                      >{{ lbl }}</button>
                    </div>
                  </div>
                </div>

                <div class="dgroup" v-show="st.visible.sound_group">
                  <div class="dgroup-title">声音</div>
                  <div class="drow">
                    <span class="dlbl">声音</span>
                    <div class="sound-wrap">
                      <select class="tsel" :value="st.display.acodec" :disabled="locked" @change="onAudioCodec">
                        <option v-for="lbl in st.options.audio" :key="lbl" :value="lbl">{{ lbl }}</option>
                      </select>
                      <input
                        v-show="st.visible.br"
                        ref="brEl"
                        class="inp br-inp mono"
                        list="tr-br-opts"
                        :value="brInput"
                        :disabled="st.ui.br_disabled || locked"
                        autocomplete="off"
                        title="可以直接输入码率（例如 512k），或选「原码率」跟源一样"
                        @input="onBrInput"
                        @change="commitBr"
                        @blur="commitBr"
                        @keydown.enter.prevent="commitBr"
                      >
                      <datalist id="tr-br-opts">
                        <option v-for="b in st.options.audio_br" :key="b" :value="b"></option>
                      </datalist>
                      <div class="seg grow" v-show="st.visible.ch">
                        <button
                          v-for="lbl in st.options.ch"
                          :key="lbl"
                          type="button"
                          :class="{ on: st.display.chmode === lbl }"
                          :disabled="locked"
                          @click="setSeg('chmode', CH_CODE[lbl])"
                        >{{ lbl }}</button>
                      </div>
                    </div>
                  </div>
                  <div class="drow" v-show="st.visible.sub">
                    <span class="dlbl">字幕</span>
                    <div class="seg">
                      <button
                        v-for="lbl in st.options.sub"
                        :key="lbl"
                        type="button"
                        :class="{ on: st.display.sub === lbl }"
                        :disabled="locked"
                        @click="setSeg('sub', SUB_CODE[lbl])"
                      >{{ lbl }}</button>
                    </div>
                  </div>
                </div>
              </div>
            </div>
          </div>
        </section>

        <!-- 非模态侧边说明：开着也能继续操作 -->
        <aside v-if="panel" class="tr-side card">
          <div class="side-head">
            <h2>{{ panel === 'help' ? '说明' : '各平台播放要求' }}</h2>
            <button type="button" class="mini" @click="panel = ''">关闭</button>
          </div>
          <div class="side-scroll">
            <template v-if="panel === 'help'">
              <div v-for="sec in HELP_SECTIONS" :key="sec.title" class="help-card">
                <h3>{{ sec.title }}</h3>
                <div v-for="(it, i) in sec.items" :key="i" class="help-row">
                  <span v-if="it[0]" class="term">{{ it[0] }}</span>
                  <p :class="{ 'no-term': !it[0] }">{{ it[1] }}</p>
                </div>
              </div>
            </template>
            <template v-else>
              <div class="plat-list">
                <div v-for="p in PLATFORM_ROWS" :key="p[0]" class="plat-row">
                  <div class="plat-name">{{ p[0] }}</div>
                  <div class="plat-desc">
                    <p>{{ p[1] }}</p>
                    <p>{{ p[2] }}</p>
                  </div>
                </div>
              </div>
              <div class="tipbox">
                <h3>怎么选</h3>
                <p v-for="(t, i) in HOW_TO_PICK" :key="i">· {{ t }}</p>
              </div>
              <p class="side-note">依据：Apple 支持文档、Chromium 硬解限制，以及本机实测</p>
            </template>
          </div>
        </aside>
      </div>

      <!-- 底部：流水线 / 警告 / 进度 / 操作 -->
      <footer class="dock card">
        <div v-if="st.warnings && !isRunning" class="warnbox">⚠ {{ st.warnings }}</div>
        <div class="dock-row">
          <div class="dock-info">
            <div class="summary" :class="{ muted: st.summary_muted && !showFinish }">{{ st.summary }}</div>
            <div class="detail">{{ displayDetail }}</div>
          </div>
          <div class="dock-actions">
            <template v-if="isRunning">
              <button type="button" class="btn" @click="togglePause">{{ st.job.paused ? '继续' : '暂停' }}</button>
              <button type="button" class="btn ghost" @click="cancelJob">取消</button>
            </template>
            <template v-else>
              <button v-if="hasOutputs" type="button" class="btn ghost" @click="openFolder">打开输出文件夹</button>
              <button type="button" class="btn primary" :disabled="!st.can_start || adding" @click="startJob">开始转码</button>
            </template>
          </div>
        </div>
        <div v-if="showProgress" class="prog-wrap">
          <div class="prog"><div class="prog-bar" :style="{ width: pct + '%' }"></div></div>
          <div class="prog-line">
            <span class="prog-status">{{ progressStatus }}</span>
            <span v-if="noteText" class="prog-note">{{ noteText }}</span>
          </div>
        </div>
      </footer>
    </template>

    <!-- 拖入提示 -->
    <div v-if="dragging && st && !locked" class="drop-veil">
      <div class="drop-veil-box">松手添加视频或文件夹</div>
    </div>

    <!-- 视频信息 -->
    <div v-if="infoData" class="mask" @mousedown.self="closeInfo">
      <div class="modal info-modal" role="dialog" aria-modal="true">
        <div class="modal-head">
          <h3 :title="infoData.name">视频信息 - {{ infoData.name }}</h3>
          <button type="button" class="mini" @click="closeInfo">关闭</button>
        </div>
        <div
          ref="infoRef"
          class="info-scroll"
          tabindex="0"
          @contextmenu.prevent="showInfoCtx"
        >
          <div v-for="b in infoData.blocks" :key="b.title" class="info-block">
            <h4>{{ b.title }}</h4>
            <div v-for="(r, i) in b.rows" :key="i" class="info-row">
              <span class="info-term">{{ r[0] }}</span>
              <span class="info-val">{{ r[1] }}</span>
            </div>
          </div>
        </div>
        <div class="modal-foot">
          <span class="foot-note">整块文字都能拖选，Ctrl+A 全选 / Ctrl+C 复制，右键也有菜单</span>
          <div class="row-gap">
            <button type="button" class="btn ghost" @click="copyInfoAll">复制全部</button>
            <button type="button" class="btn primary" @click="closeInfo">关闭</button>
          </div>
        </div>
      </div>
      <div v-if="infoCtx" class="ctx-menu" :style="{ left: infoCtx.x + 'px', top: infoCtx.y + 'px' }">
        <button type="button" @click="ctxCopy">复制</button>
        <button type="button" @click="ctxSelectAll">全选</button>
      </div>
    </div>

    <!-- 页内文件/文件夹选择器 -->
    <div v-if="picker" class="mask" @mousedown.self="closePicker">
      <div class="modal pick-modal" role="dialog" aria-modal="true">
        <div class="modal-head">
          <h3>{{ picker.mode === 'file' ? '添加文件' : '添加文件夹' }}</h3>
          <button type="button" class="mini" @click="closePicker">关闭</button>
        </div>
        <div class="pk-drives">
          <button
            v-for="d in picker.places"
            :key="'pl-' + d.path"
            type="button"
            class="btn ghost pk-drive"
            :class="{ on: picker.cur === d.path }"
            @click="pkLoad(d.path)"
          >{{ d.name }}</button>
          <button
            v-for="d in picker.roots"
            :key="d.path"
            type="button"
            class="btn ghost pk-drive"
            :class="{ on: picker.cur === d.path }"
            @click="pkLoad(d.path)"
          >{{ d.name }}</button>
          <button type="button" class="btn ghost pk-drive" :disabled="!picker.parent" @click="pkLoad(picker.parent)">上一级</button>
        </div>
        <div class="pk-path">
          <input
            ref="pkInEl"
            v-model="pkInput"
            type="text"
            class="pk-in mono"
            placeholder="粘贴或输入路径，回车前往"
            spellcheck="false"
            autocomplete="off"
            @keydown.enter.prevent="pkGo"
          >
          <button type="button" class="btn ghost pk-go" @click="pkGo">前往</button>
        </div>
        <div class="pk-list">
          <div v-if="picker.loading" class="pk-empty">读取中…</div>
          <div v-else-if="picker.error" class="pk-empty">{{ picker.error }}</div>
          <div v-else-if="!pkItems.length" class="pk-empty">（这个文件夹是空的）</div>
          <button
            v-for="it in pkItems"
            :key="it.path"
            type="button"
            class="pk-row"
            :class="{ dir: it.is_dir, sel: picker.selected.includes(it.path) }"
            @click="pkClick(it)"
          >
            <span v-if="picker.mode === 'file' && !it.is_dir" class="pk-chk mono">{{ picker.selected.includes(it.path) ? '✓' : '' }}</span>
            <span class="pk-ico" :class="{ dir: it.is_dir }">{{ it.is_dir ? '▸' : '·' }}</span>
            <span class="pk-name">{{ it.name }}</span>
            <span v-if="!it.is_dir" class="pk-size mono">{{ humanSize(it.size || 0) }}</span>
          </button>
        </div>
        <div class="modal-foot">
          <span class="foot-note pk-sel">{{ pickerHint }}</span>
          <div class="row-gap">
            <button type="button" class="btn primary" :disabled="!pkCanOk" @click="pkConfirm">
              {{ picker.mode === 'file' ? '添加所选文件' : '选择此文件夹' }}
            </button>
            <button type="button" class="btn ghost" @click="closePicker">取消</button>
          </div>
        </div>
      </div>
    </div>

    <!-- 转码完成：打开输出文件夹 -->
    <div v-if="offerOpen" class="mask" @mousedown.self="offerOpen = null">
      <div class="modal sm-modal" role="dialog" aria-modal="true">
        <div class="modal-head"><h3>完成</h3></div>
        <div class="modal-body">
          <p>转好了 {{ offerOpen.count }} 个。要打开输出文件夹看看吗？</p>
        </div>
        <div class="modal-foot end">
          <button type="button" class="btn primary" @click="offerYes">打开文件夹</button>
          <button type="button" class="btn ghost" @click="offerOpen = null">不用了</button>
        </div>
      </div>
    </div>

    <!-- 还在转码：关闭确认 -->
    <div v-if="askClose" class="mask" @mousedown.self="askClose = false">
      <div class="modal sm-modal" role="dialog" aria-modal="true">
        <div class="modal-head"><h3>还在转码</h3></div>
        <div class="modal-body">
          <p>正在转码，确定要中断并退出吗？<br>已转好的部分会留着，下次接着转。</p>
        </div>
        <div class="modal-foot end">
          <button type="button" class="btn warn" @click="confirmClose">中断并退出</button>
          <button type="button" class="btn ghost" @click="askClose = false">取消</button>
        </div>
      </div>
    </div>

    <div v-if="toast" class="toast">{{ toast }}</div>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue';
import { readBootstrap } from '../shared/bootstrap';
import { HELP_SECTIONS, HOW_TO_PICK, PLATFORM_ROWS, PRESETS } from './content';

const token = String(readBootstrap<{ token?: string }>().token || '');

const VCODE_CODE: Record<string, string> = { '直接复制': 'copy', 'H.264': 'h264', 'HEVC': 'h265', 'AV1': 'av1' };
const SPEED_OPTS = [
  { k: 'veryfast', t: '快' },
  { k: 'medium', t: '均衡' },
  { k: 'slow', t: '慢' },
];
const HEIGHT_CODE: Record<string, number> = { '保持': 0, '1080p': 1080, '720p': 720, '480p': 480 };
const COLOR_CODE: Record<string, string> = { '自动': 'auto', '转 SDR': 'sdr', '保留 HDR': 'hdr', '杜比视界': 'dv' };
const CH_CODE: Record<string, string> = { '跟随源': 'keep', '5.1': '5.1', '立体声': 'stereo' };
const SUB_CODE: Record<string, string> = { '保留': 'copy', '只留中文': 'zh', '烧进画面': 'burn', '不保留': 'none' };
const AUDIO_CODE: Record<string, string> = {
  '直接复制': 'copy', 'AAC': 'aac', 'AC-3': 'ac3', 'E-AC-3': 'eac3', 'DTS': 'dts',
  'TrueHD': 'truehd', 'FLAC': 'flac', 'ALAC': 'alac', 'Opus': 'opus', 'MP3': 'mp3',
  'PCM': 'pcm', '去掉': 'none',
};
const CRF_WORDS: [number, string][] = [
  [16, '接近原片'], [18, '视觉无损'], [20, '很清晰'], [22, '略有损失'],
  [24, '明显变小'], [26, '画质一般'], [28, '能看就行'],
];

function crfWordOf(v: number): string {
  let best = '';
  for (const [thr, word] of CRF_WORDS) if (v >= thr) best = word;
  return best;
}

const st = ref<any>(null);
const loading = ref(true);
const adding = ref(false);
const panel = ref<'' | 'help' | 'standards'>('');
const toast = ref('');
let toastTimer: any = null;
function showToast(msg: string) {
  if (!msg) return;
  toast.value = msg;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { toast.value = ''; }, 3200);
}

async function api(path: string, body?: any) {
  const opt: any = { method: body === undefined ? 'GET' : 'POST', headers: { 'X-Token': token } };
  if (body !== undefined) {
    opt.headers['Content-Type'] = 'application/json';
    opt.body = JSON.stringify(body);
  }
  const r = await fetch(path, opt);
  return await r.json().catch(() => ({ ok: false, msg: 'HTTP ' + r.status }));
}

const isRunning = computed(() => !!(st.value && st.value.job && st.value.job.running));
const locked = computed(() => isRunning.value || adding.value);
const showFinish = computed(() => !!(st.value && st.value.job && st.value.job.finish));
const hasOutputs = computed(() => {
  const f = st.value && st.value.job && st.value.job.finish;
  return !!(f && f.outputs && f.outputs.length);
});
const hwOn = computed(() => !!(st.value && st.value.display.hwaccel && st.value.ui.hw_enabled));
const showProgress = computed(() => isRunning.value || showFinish.value);
const pct = computed(() => {
  if (!st.value) return 0;
  return Math.max(0, Math.min(100, Math.round(Number(st.value.job.progress || 0) * 100)));
});
const progressStatus = computed(() => {
  if (!st.value) return '';
  if (isRunning.value) return st.value.job.status || '';
  const f = st.value.job.finish;
  return f ? (f.status || '') : '';
});
const noteText = computed(() => (isRunning.value && st.value ? (st.value.job.last_note || '') : ''));
const displayDetail = computed(() => {
  if (!st.value) return '';
  if (isRunning.value) return st.value.job.last_note || st.value.detail || '';
  const f = st.value.job.finish;
  if (f) return f.detail || '';
  return st.value.detail || '';
});

function stateClass(s: string) {
  if (!s) return '';
  if (s.indexOf('完成') >= 0) return 'ok';
  if (s.indexOf('失败') >= 0) return 'bad';
  return 'run';
}

// ---------------- 本地输入状态
const brInput = ref('');
const brEl = ref<HTMLInputElement | null>(null);
const crfLocal = ref(18);
let crfDragging = false;
const crfWordText = computed(() => crfWordOf(crfLocal.value));

function syncLocalFromState() {
  if (!st.value) return;
  if (document.activeElement !== brEl.value) {
    brInput.value = st.value.display.abitrate_text || '原码率';
  }
  if (!crfDragging) {
    crfLocal.value = Number(st.value.display.crf ?? 18);
  }
  const br = st.value.ui && st.value.ui.br_disabled;
  if (br && brEl.value) brEl.value.blur();
}

function applyState(j: any, silent = false) {
  if (j && j.state) {
    st.value = j.state;
    syncLocalFromState();
  }
  if (j && j.ok === false && j.msg && !silent) showToast(j.msg);
  handleFinish();
  return j;
}

// ---------------- 任务轮询与完成提示
let pollTimer: any = null;
let pollBusy = false;
let lastOfferSeq = 0;
const offerOpen = ref<{ count: number; folder: string } | null>(null);
const askClose = ref(false);

function syncCloseGuard() {
  const b = window.zerolfsShell;
  if (b && b.transcodeStatus) {
    try { b.transcodeStatus(!!(st.value && st.value.job && st.value.job.running)); } catch (_) { /* ignore */ }
  }
}

function handleFinish() {
  if (!st.value) return;
  const job = st.value.job || {};
  const f = job.finish;
  if (f && job.done_seq !== lastOfferSeq) {
    lastOfferSeq = job.done_seq;
    if (f.offer_open) offerOpen.value = { count: f.ok, folder: f.folder || '' };
  }
  if (!job.running) stopPoll();
  syncCloseGuard();
}

function startPoll() {
  if (pollTimer) return;
  pollTimer = setInterval(pollState, 150);
}
function stopPoll() {
  if (pollTimer) {
    clearInterval(pollTimer);
    pollTimer = null;
  }
}
async function pollState() {
  if (pollBusy) return;
  pollBusy = true;
  try {
    const j = await api('/api/transcode/state');
    if (j && j.state) {
      st.value = j.state;
      syncLocalFromState();
      handleFinish();
    }
  } catch (_) { /* 下次再试 */ }
  pollBusy = false;
}

watch(isRunning, (run) => {
  if (run) startPoll(); else stopPoll();
  syncCloseGuard();
});

// ---------------- 文件与设置操作
async function addPaths(paths: string[]) {
  if (!paths || !paths.length || locked.value) return;
  adding.value = true;
  try {
    const j = await api('/api/transcode/workspace/add', { paths });
    applyState(j);
  } catch (e: any) {
    showToast('添加失败：' + ((e && e.message) || e));
  } finally {
    adding.value = false;
  }
}

async function removeFile(path: string) {
  if (locked.value) return;
  try { applyState(await api('/api/transcode/workspace/remove', { path })); } catch (e: any) { showToast('操作失败：' + ((e && e.message) || e)); }
}
async function clearAll() {
  if (locked.value) return;
  try { applyState(await api('/api/transcode/workspace/clear', {})); } catch (e: any) { showToast('操作失败：' + ((e && e.message) || e)); }
}
async function selectFile(path: string) {
  if (locked.value) return;
  try { applyState(await api('/api/transcode/workspace/select', { path }), true); } catch (_) { /* ignore */ }
}
async function choosePreset(key: string) {
  if (locked.value) return;
  try { applyState(await api('/api/transcode/workspace/preset', { key }), true); } catch (_) { /* ignore */ }
}
async function update(changes: Record<string, any>) {
  if (locked.value) return;
  try { applyState(await api('/api/transcode/workspace/update', { changes }), true); } catch (_) { /* ignore */ }
}
function setSeg(field: string, code: any) {
  if (code === undefined || code === null) return;
  update({ [field]: code });
}
function toggleHw() {
  if (locked.value || !st.value.ui.hw_enabled) return;
  update({ hwaccel: !hwOn.value });
}
function onAudioCodec(e: Event) {
  const lbl = (e.target as HTMLSelectElement).value;
  const code = AUDIO_CODE[lbl];
  if (code) update({ acodec: code });
}
function onBrInput(e: Event) {
  brInput.value = (e.target as HTMLInputElement).value;
}
function commitBr() {
  if (!st.value || locked.value || !st.value.visible.br || st.value.ui.br_disabled) {
    if (st.value) brInput.value = st.value.display.abitrate_text || '原码率';
    return;
  }
  const raw = brEl.value ? brEl.value.value : brInput.value;
  brInput.value = raw;
  update({ abitrate: raw }).then(() => {
    if (st.value) brInput.value = st.value.display.abitrate_text || '原码率';
  });
}
function onCrfInput(e: Event) {
  crfDragging = true;
  crfLocal.value = Number((e.target as HTMLInputElement).value);
}
function commitCrf() {
  crfDragging = false;
  const v = crfLocal.value;
  update({ crf: v }).then(() => {
    if (st.value) crfLocal.value = Number(st.value.display.crf ?? v);
  });
}

async function startJob() {
  if (!st.value || !st.value.can_start || locked.value) return;
  try {
    const j = await api('/api/transcode/start', {});
    applyState(j);
  } catch (e: any) { showToast('启动失败：' + ((e && e.message) || e)); }
}
async function togglePause() {
  try { applyState(await api('/api/transcode/pause', {})); } catch (_) { /* ignore */ }
}
async function cancelJob() {
  try { applyState(await api('/api/transcode/cancel', {})); } catch (_) { /* ignore */ }
}
async function openFolder() {
  try {
    const j = await api('/api/transcode/open_folder', {});
    if (j && j.ok === false) showToast(j.msg || '打开输出文件夹失败');
  } catch (e: any) { showToast('打开输出文件夹失败：' + ((e && e.message) || e)); }
}
async function offerYes() {
  offerOpen.value = null;
  await openFolder();
}

async function confirmClose() {
  askClose.value = false;
  const b = window.zerolfsShell;
  try { await api('/api/transcode/abort', {}); } catch (_) { /* ignore */ }
  if (b && b.transcodeForceClose) {
    try { await b.transcodeForceClose(); } catch (_) { /* ignore */ }
  }
}

// ---------------- 文本复制
async function copyText(text: string): Promise<boolean> {
  const b = window.zerolfsShell;
  if (b && b.copyText) {
    try { return !!(await b.copyText(text)); } catch (_) { /* fallthrough */ }
  }
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch (_) {
    return false;
  }
}

// ---------------- 视频信息
const infoData = ref<any>(null);
const infoRef = ref<HTMLElement | null>(null);
const infoCtx = ref<{ x: number; y: number } | null>(null);

async function showInfo(path: string) {
  try {
    const j = await api('/api/transcode/workspace/info', { path });
    if (j && j.ok) {
      infoData.value = { name: j.name, blocks: j.blocks || [] };
      infoCtx.value = null;
    } else {
      showToast((j && j.msg) || '读不出这个文件的信息（可能不是能解析的视频）。');
    }
  } catch (e: any) {
    showToast('读取信息失败：' + ((e && e.message) || e));
  }
}
function closeInfo() {
  infoData.value = null;
  infoCtx.value = null;
}
function infoText(): string {
  const d = infoData.value;
  if (!d) return '';
  const out: string[] = [];
  for (const b of d.blocks) {
    out.push('【' + b.title + '】');
    for (const r of b.rows || []) out.push(String(r[0]) + '\t' + String(r[1]));
    out.push('');
  }
  return out.join('\n').trimEnd();
}
async function copyInfoAll() {
  const ok = await copyText(infoText());
  showToast(ok ? '已复制全部信息' : '复制失败，请手动选择文字复制');
}
function showInfoCtx(e: MouseEvent) {
  infoCtx.value = { x: e.clientX, y: e.clientY };
}
function ctxCopy() {
  const sel = window.getSelection ? window.getSelection()!.toString() : '';
  infoCtx.value = null;
  copyText(sel || infoText()).then((ok) => showToast(ok ? '已复制' : '复制失败，请手动选择文字复制'));
}
function ctxSelectAll() {
  infoCtx.value = null;
  if (infoRef.value && window.getSelection) {
    const range = document.createRange();
    range.selectNodeContents(infoRef.value);
    const sel = window.getSelection()!;
    sel.removeAllRanges();
    sel.addRange(range);
  }
}

// ---------------- 页内文件/文件夹选择器
function extOf(name: string): string {
  const i = String(name || '').lastIndexOf('.');
  return i >= 0 ? String(name).slice(i).toLowerCase() : '';
}
function humanSize(n: number): string {
  const v = Number(n) || 0;
  if (v >= 1024 * 1024 * 1024) return (v / 1024 / 1024 / 1024).toFixed(2) + ' GB';
  if (v >= 1024 * 1024) return (v / 1024 / 1024).toFixed(1) + ' MB';
  if (v >= 1024) return (v / 1024).toFixed(0) + ' KB';
  return v + ' B';
}

const picker = ref<any>(null);
const pkInput = ref('');
const pkInEl = ref<HTMLInputElement | null>(null);
const pkItems = computed(() => {
  if (!picker.value) return [];
  const exts = new Set<string>((st.value && st.value.caps && st.value.caps.video_ext) || []);
  return (picker.value.items || []).filter((it: any) => {
    if (it.is_dir) return true;
    if (picker.value.mode !== 'file') return false;
    return exts.has(extOf(it.name));
  });
});
const pkCanOk = computed(() => {
  if (!picker.value || picker.value.loading) return false;
  if (picker.value.mode === 'file') return picker.value.selected.length > 0;
  return !!picker.value.cur;
});
const pickerHint = computed(() => {
  if (!picker.value) return '';
  if (picker.value.mode === 'file') {
    return picker.value.selected.length ? ('已选 ' + picker.value.selected.length + ' 个文件') : '勾选要添加的文件';
  }
  return picker.value.cur ? ('当前文件夹：' + picker.value.cur) : '';
});

function openPicker(mode: 'file' | 'folder') {
  if (locked.value) return;
  pkInput.value = '';
  picker.value = {
    mode, cur: '', parent: '', roots: [], places: [], items: [], selected: [],
    loading: true, error: '',
  };
  nextTick(() => { try { pkInEl.value && pkInEl.value.focus(); } catch (_) { /* ignore */ } });
  pkLoad('');
}
function closePicker() {
  picker.value = null;
}
function pkGo() {
  const v = String(pkInput.value || '').trim();
  if (v) pkLoad(v);
}
async function pkLoad(p: string) {
  const pk = picker.value;
  if (!pk) return;
  const raw = String(p || '').trim();
  pk.loading = true;
  pk.error = '';
  try {
    const opt: any = { headers: { 'X-Token': token } };
    const r = await fetch('/api/fs/list' + (raw ? '?path=' + encodeURIComponent(raw) : ''), opt);
    const j = await r.json().catch(() => ({ ok: false, msg: '读取失败（HTTP ' + r.status + '）' }));
    if (!picker.value) return;
    if (!j || !j.ok) {
      pk.error = (j && j.msg) || '读取失败';
      pk.loading = false;
      pkInput.value = pk.cur || '';
      return;
    }
    if (pk.mode === 'folder' && j.file) {
      pk.error = '这是一个文件，不是文件夹：' + j.file;
      pk.loading = false;
      pkInput.value = pk.cur || '';
      return;
    }
    pk.cur = j.path || '';
    pk.parent = j.parent || '';
    if (j.roots && j.roots.length) pk.roots = j.roots;
    if (j.places && j.places.length) pk.places = j.places;
    pk.items = j.items || [];
    pk.selected = [];
    if (pk.mode === 'file' && j.file) {
      const exts = new Set<string>((st.value && st.value.caps && st.value.caps.video_ext) || []);
      const hit = pk.items.find((it: any) => !it.is_dir && it.path === j.file && exts.has(extOf(it.name)));
      if (hit) pk.selected.push(hit.path);
    }
    pkInput.value = pk.cur;
  } catch (e: any) {
    if (picker.value) {
      pk.error = '读取失败：' + ((e && e.message) || e);
      pkInput.value = pk.cur || '';
    }
  } finally {
    if (picker.value) picker.value.loading = false;
  }
}
function pkClick(it: any) {
  const pk = picker.value;
  if (!pk) return;
  if (it.is_dir) { pkLoad(it.path); return; }
  if (pk.mode === 'file') {
    const i = pk.selected.indexOf(it.path);
    if (i >= 0) pk.selected.splice(i, 1); else pk.selected.push(it.path);
  }
}
async function pkConfirm() {
  const pk = picker.value;
  if (!pk || !pkCanOk.value) return;
  const mode = pk.mode;
  const paths = mode === 'file' ? pk.selected.slice() : [pk.cur];
  closePicker();
  await addPaths(paths);
}

// ---------------- 拖拽
const dragging = ref(false);
let dragDepth = 0;
function onDragEnter() {
  if (locked.value) return;
  dragDepth += 1;
  dragging.value = true;
}
function onDragOver(e: DragEvent) {
  if (e.dataTransfer) e.dataTransfer.dropEffect = 'copy';
}
function onDragLeave() {
  dragDepth = Math.max(0, dragDepth - 1);
  if (!dragDepth) dragging.value = false;
}
async function onDrop(e: DragEvent) {
  dragDepth = 0;
  dragging.value = false;
  if (locked.value) {
    showToast('正在转码，不能添加文件');
    return;
  }
  const files = Array.from((e.dataTransfer && e.dataTransfer.files) || []);
  const bridge = window.zerolfsShell;
  const paths: string[] = [];
  for (const f of files) {
    let p = '';
    if (bridge && bridge.getPathForFile) {
      try { p = bridge.getPathForFile(f) || ''; } catch (_) { /* ignore */ }
    }
    if (!p) {
      try { p = (f as any).path || ''; } catch (_) { /* ignore */ }
    }
    if (p) paths.push(p);
  }
  if (!paths.length) {
    if (files.length) showToast('拖入文件需要在 ZerolFS 转码窗口里使用；可以点「添加文件」挑选');
    return;
  }
  await addPaths(paths);
}

// ---------------- 初始与清理
async function takeFiles() {
  const b = window.zerolfsShell;
  if (!b || !b.transcodeTakeFiles) return;
  try {
    const files = await b.transcodeTakeFiles();
    if (files && files.length && st.value) await addPaths(files);
  } catch (_) { /* ignore */ }
}

function onGlobalKey(e: KeyboardEvent) {
  if (e.key === 'Escape') {
    if (infoCtx.value) { infoCtx.value = null; e.preventDefault(); return; }
    if (infoData.value) { closeInfo(); e.preventDefault(); return; }
    if (picker.value) { closePicker(); e.preventDefault(); return; }
    if (offerOpen.value) { offerOpen.value = null; e.preventDefault(); return; }
    if (askClose.value) { askClose.value = false; e.preventDefault(); return; }
    if (panel.value) { panel.value = ''; e.preventDefault(); return; }
  }
  if (infoData.value && (e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'a') {
    const active = document.activeElement;
    if (active && infoRef.value && infoRef.value.contains(active)) {
      e.preventDefault();
      ctxSelectAll();
    }
  }
}
function togglePanel(p: 'help' | 'standards') {
  panel.value = panel.value === p ? '' : p;
}

onMounted(async () => {
  window.addEventListener('keydown', onGlobalKey);
  const b = window.zerolfsShell;
  if (b && b.transcodeOnFiles) b.transcodeOnFiles(() => { takeFiles(); });
  if (b && b.transcodeOnAskClose) b.transcodeOnAskClose(() => { askClose.value = true; });
  try {
    const r = await api('/api/transcode/workspace/reset', {});
    if (r && r.state) {
      st.value = r.state;
      lastOfferSeq = (r.state.job && r.state.job.done_seq) || 0;
      syncLocalFromState();
    } else {
      const s = await api('/api/transcode/state');
      if (s && s.state) st.value = s.state;
    }
  } catch (e: any) {
    showToast('连接后台失败：' + ((e && e.message) || e));
  }
  loading.value = false;
  if (isRunning.value) startPoll();
  await takeFiles();
  await nextTick();
  syncCloseGuard();
});

onUnmounted(() => {
  window.removeEventListener('keydown', onGlobalKey);
  stopPoll();
  clearTimeout(toastTimer);
});
</script>
