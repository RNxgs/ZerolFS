<template>
  <div class="wrap">
    <template v-if="boot.view !== 'dir'">
      <template v-if="boot.empty">
        <h1>{{ boot.title }}</h1>
        <template v-if="boot.empty === 'note_only'">
          <div class="sub">分享者给您留了一段话<span v-if="boot.owner"> · 分享者：{{ boot.owner }}</span></div>
          <div v-for="(n, i) in boot.notices" :key="i" class="note">{{ n }}</div>
          <div v-if="boot.note" class="card"><div class="body"><div class="msg"><b>分享者的话</b>{{ boot.note }}</div></div></div>
        </template>
        <template v-else-if="boot.empty === 'unavailable'">
          <div v-if="boot.note" class="card"><div class="body"><div class="msg"><b>分享者的话</b>{{ boot.note }}</div></div></div>
          <div class="sub">这个链接对应的内容暂时不可用，可能已被移出分享；上面是分享者的话。</div>
        </template>
        <template v-else>
          <div class="card"><div class="empty"><b>这个链接没有可访问的目录</b>请联系分享者重新生成带权限的链接。</div></div>
        </template>
      </template>
      <template v-else>
        <h1>{{ boot.title }}</h1>
        <div class="sub">{{ headCount }}<span v-if="boot.owner"> · 分享者：{{ boot.owner }}</span> · <span>{{ boot.now }}</span></div>
        <div v-for="(n, i) in boot.notices" :key="i" class="note">{{ n }}</div>
        <div v-if="boot.filter" class="card">
          <div class="body" style="padding-bottom:8px">
            <input class="input" v-model="q" placeholder="在当前页筛选…" autocomplete="off">
          </div>
        </div>
        <div v-if="boot.note" class="card"><div class="body"><div class="msg"><b>分享者的话</b>{{ boot.note }}</div></div></div>
        <div v-for="(sec, si) in boot.sections" :key="si" class="card">
          <div class="body" style="padding-bottom:8px">
            <div class="row" style="justify-content:space-between">
              <span class="sec-title">{{ sec.title }}</span>
              <span class="row" style="gap:10px">
                <span class="muted" style="font-size:12.5px">{{ sec.meta }}</span>
                <a v-if="sec.zip_href" class="btn ghost" :href="sec.zip_href">整包下载</a>
              </span>
            </div>
          </div>
          <div v-if="sec.error" class="empty"><b>{{ sec.error }}</b></div>
          <div v-else-if="visible(sec).length" class="list">
            <div v-for="(it, ii) in visible(sec)" :key="ii" class="item">
              <template v-if="it.type === 'dir'">
                <span class="ibox">
                  <svg class="ico" viewBox="0 0 16 16" width="15" height="15" aria-hidden="true"><path d="M1.6 4.2A1.2 1.2 0 0 1 2.8 3h3.1l1.3 1.6h5.9a1.2 1.2 0 0 1 1.2 1.2v6A1.2 1.2 0 0 1 13.1 13H2.8A1.2 1.2 0 0 1 1.6 11.8z" fill="var(--sky)" stroke="var(--sapphire)" stroke-width=".8"/></svg>
                </span>
                <div class="iname">
                  <a :href="it.href">{{ it.name }}</a>
                  <div class="imeta">{{ it.meta }}</div>
                </div>
                <div class="iact">
                  <a class="btn ghost" :href="it.zip_href">打包</a>
                  <a class="btn" :href="it.href">进入</a>
                </div>
              </template>
              <template v-else-if="it.type === 'file'">
                <img v-if="it.thumb" class="thumb" loading="lazy" alt="" :src="it.thumb">
                <span v-else class="badge">{{ it.badge }}</span>
                <div class="iname">
                  <a :href="it.href">{{ it.name }}</a>
                  <div class="imeta">{{ it.meta }}</div>
                </div>
                <div class="iact">
                  <a v-if="it.play" class="btn ghost" :href="it.play">播放</a>
                  <a class="btn ghost" :href="it.dl">下载</a>
                </div>
              </template>
              <template v-else-if="it.type === 'more'">
                <div class="iname"><a :href="it.href">{{ it.text }}</a></div>
              </template>
              <template v-else>
                <div class="iname"><span class="muted" style="font-size:12.5px">{{ it.text }}</span></div>
              </template>
            </div>
          </div>
          <div v-else-if="q.trim()" class="empty"><b>没有匹配的文件</b>换个关键字试试</div>
          <div v-else class="empty"><b>这个目录是空的</b></div>
        </div>
        <div v-if="boot.filter && q.trim() && totalVisible === 0" class="card">
          <div class="empty"><b>没有匹配的文件</b>换个关键字试试</div>
        </div>
        <div v-if="boot.upload" class="card" id="reply-card">
          <div class="body" style="padding-bottom:10px">
            <div class="row" style="justify-content:space-between">
              <span class="sec-title">给分享者发消息</span>
              <span class="muted" style="font-size:12.5px">文字回复和文件只有分享者能看到</span>
            </div>
            <form id="reply-form" :action="boot.upload.action" method="post" enctype="multipart/form-data"
                  style="margin-top:10px" @submit.prevent="sendReply">
              <textarea class="input" id="reply-text" ref="replyTextEl" v-model="replyText" name="text" rows="3"
                        :maxlength="boot.upload.max_chars" placeholder="写点想说的…（可不填）"
                        style="resize:vertical;min-height:86px;line-height:1.7"></textarea>
              <div class="row" style="margin-top:10px;gap:10px;justify-content:space-between;align-items:center">
                <input class="input" id="reply-files" ref="replyFilesEl" type="file" name="file" multiple
                       style="flex:1 1 200px;min-width:0;padding:7px 10px">
                <button class="btn" id="reply-send" type="submit" style="min-width:88px" :disabled="sending">
                  {{ sending ? '发送中…' : '发送' }}
                </button>
              </div>
              <div id="reply-msg" :style="{ fontSize: '13px', lineHeight: 1.5, marginTop: '8px', color: replyMsg.ok ? 'var(--ok)' : 'var(--err)' }">{{ replyMsg.text }}</div>
            </form>
          </div>
        </div>
      </template>
    </template>

    <template v-else>
      <h1>{{ boot.heading }}</h1>
      <div class="sub" style="margin-bottom:8px"><span v-if="boot.owner" class="muted" style="margin-left:10px">分享者：{{ boot.owner }}</span></div>
      <div v-if="boot.crumbs.length" class="crumb">
        <template v-for="(c, i) in boot.crumbs" :key="i">
          <template v-if="Number(i) > 0"> <span class="sep">/</span> </template><a :href="c.href">{{ c.label }}</a>
        </template>
      </div>
      <div class="card">
        <div class="body" style="padding-bottom:8px">
          <input class="input" v-model="q" placeholder="在当前页筛选…" autocomplete="off">
        </div>
      </div>
      <div class="row" style="justify-content:space-between;margin-bottom:12px">
        <span class="sub" style="margin:0">{{ boot.meta_line }}</span>
        <a class="btn ghost" :href="boot.zip_href">整包下载</a>
      </div>
      <div class="card">
        <div v-if="boot.sections[0].error" class="empty"><b>{{ boot.sections[0].error }}</b></div>
        <div v-else-if="visible(boot.sections[0]).length" class="list">
          <div v-for="(it, ii) in visible(boot.sections[0])" :key="ii" class="item">
            <template v-if="it.type === 'dir'">
              <span class="ibox">
                <svg class="ico" viewBox="0 0 16 16" width="15" height="15" aria-hidden="true"><path d="M1.6 4.2A1.2 1.2 0 0 1 2.8 3h3.1l1.3 1.6h5.9a1.2 1.2 0 0 1 1.2 1.2v6A1.2 1.2 0 0 1 13.1 13H2.8A1.2 1.2 0 0 1 1.6 11.8z" fill="var(--sky)" stroke="var(--sapphire)" stroke-width=".8"/></svg>
              </span>
              <div class="iname">
                <a :href="it.href">{{ it.name }}</a>
                <div class="imeta">{{ it.meta }}</div>
              </div>
              <div class="iact">
                <a class="btn ghost" :href="it.zip_href">打包</a>
                <a class="btn" :href="it.href">进入</a>
              </div>
            </template>
            <template v-else-if="it.type === 'file'">
              <img v-if="it.thumb" class="thumb" loading="lazy" alt="" :src="it.thumb">
              <span v-else class="badge">{{ it.badge }}</span>
              <div class="iname">
                <a :href="it.href">{{ it.name }}</a>
                <div class="imeta">{{ it.meta }}</div>
              </div>
              <div class="iact">
                <a v-if="it.play" class="btn ghost" :href="it.play">播放</a>
                <a class="btn ghost" :href="it.dl">下载</a>
              </div>
            </template>
            <template v-else-if="it.type === 'more'">
              <div class="iname"><a :href="it.href">{{ it.text }}</a></div>
            </template>
            <template v-else>
              <div class="iname"><span class="muted" style="font-size:12.5px">{{ it.text }}</span></div>
            </template>
          </div>
        </div>
        <div v-else-if="q.trim()" class="empty"><b>没有匹配的文件</b>换个关键字试试</div>
        <div v-else class="empty"><b>这个目录是空的</b></div>
      </div>
    </template>

    <div class="footer">{{ footer }}</div>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, ref } from 'vue';
import { readBootstrap } from '../shared/bootstrap';

const boot: any = readBootstrap();
const q = ref('');
const replyText = ref('');
const replyTextEl = ref<HTMLTextAreaElement | null>(null);
const replyFilesEl = ref<HTMLInputElement | null>(null);
const sending = ref(false);
const replyMsg = ref({ text: '', ok: true });

const headCount = computed(() => {
  if (boot.sections && boot.sections.length) return `${boot.sections.length} 个位置`;
  return '只允许发送文字或上传文件';
});
const footer = computed(() => (boot.owner ? `ZerolFS · 由 ${boot.owner} 分享` : 'ZerolFS · 仅供分享文件使用'));

function visible(sec: any) {
  const kw = q.value.trim().toLowerCase();
  if (!kw) return sec.items || [];
  return (sec.items || []).filter((it: any) => {
    const hay = ((it.name || '') + ' ' + (it.meta || '') + ' ' + (it.text || '')).toLowerCase();
    return hay.includes(kw);
  });
}
const totalVisible = computed(() => {
  let n = 0;
  for (const sec of boot.sections || []) n += visible(sec).filter((it: any) => it.type !== 'note' && it.type !== 'more').length;
  return n;
});

async function sendReply() {
  const ta = replyText.value.trim();
  const fi = replyFilesEl.value;
  const hasFiles = !!(fi && fi.files && fi.files.length);
  if (!ta && !hasFiles) {
    replyMsg.value = { text: '请填写文字回复或选择文件。', ok: false };
    replyTextEl.value && replyTextEl.value.focus();
    return;
  }
  if (sending.value) return;
  sending.value = true;
  replyMsg.value = { text: '', ok: true };
  try {
    const fd = new FormData();
    fd.append('text', replyText.value);
    if (fi && fi.files) {
      for (const f of Array.from(fi.files)) fd.append('file', f, f.name);
    }
    const r = await fetch(boot.upload.action, {
      method: 'POST', body: fd, headers: { 'X-Zerolfs-Ajax': '1' },
    });
    const j: any = await r.json().catch(() => ({ ok: false, msg: `发送失败（HTTP ${r.status}），请稍后重试。` }));
    if (!j || !j.ok) {
      replyMsg.value = { text: (j && j.msg) || '发送失败，请稍后重试。', ok: false };
      return;
    }
    const n = (j.files || []).length;
    replyText.value = '';
    if (fi) fi.value = '';
    const what = ta && n ? `文字回复和 ${n} 个文件` : (n ? ` ${n} 个文件` : (ta ? '文字回复' : ''));
    replyMsg.value = { text: `已发送${what} ✓`, ok: true };
    await nextTick();
    replyTextEl.value && replyTextEl.value.focus();
  } catch (e) {
    replyMsg.value = { text: '发送失败，请检查网络后重试；已填的文字和文件还在。', ok: false };
  } finally {
    sending.value = false;
  }
}
</script>
