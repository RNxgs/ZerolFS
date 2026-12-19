<template>
  <div ref="root" class="zfs-watch-root"></div>
</template>

<script setup lang="ts">
import { onMounted, ref } from 'vue';
import { readBootstrap } from '../shared/bootstrap';
import { buildWatchHtml } from './watch-template';
import { initWatchLegacy } from './watch-legacy';

const boot: any = readBootstrap();
const root = ref<HTMLElement | null>(null);

function loadScript(src: string): Promise<void> {
  return new Promise((resolve) => {
    if ((window as any).Hls && src.includes('hls')) return resolve();
    const sc = document.createElement('script');
    sc.src = src;
    sc.onload = () => resolve();
    sc.onerror = () => resolve();
    document.head.appendChild(sc);
  });
}

onMounted(async () => {
  const el = root.value;
  if (!el) return;
  el.innerHTML = buildWatchHtml(boot);
  (window as any).WR = boot.wr || {};
  if ((boot.wr || {}).hls) {
    await loadScript('/hlsjs/hls.min.js');
  }
  initWatchLegacy();
  const W: any = window;

  const on = (id: string, ev: string, fn: (e: Event) => void) => {
    const node = el.querySelector('#' + id);
    if (node) node.addEventListener(ev, fn);
  };
  on('join', 'click', () => W.WR_enter && W.WR_enter());
  on('pp', 'click', () => W.WR_toggle && W.WR_toggle());
  on('bk', 'click', () => W.WR_step && W.WR_step(-1));
  on('fw', 'click', () => W.WR_step && W.WR_step(1));
  on('fs', 'click', () => W.WR_full && W.WR_full());
  on('sync', 'click', () => W.WR_sync && W.WR_sync());
  on('chatmin', 'click', () => W.WR_chatmin && W.WR_chatmin());
  on('chatsend', 'click', () => W.WR_chat && W.WR_chat());
  on('chatmin', 'mousedown', (e: Event) => e.preventDefault());
  on('chatsend', 'mousedown', (e: Event) => e.preventDefault());
  on('chatin', 'keydown', (e: any) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      W.WR_chat && W.WR_chat();
    }
  });
  on('vjoin', 'click', () => W.WR_vjoin && W.WR_vjoin());

  // 动态生成的选集 / 观众操作按钮：统一委托，避免内联事件（CSP）
  el.addEventListener('click', (ev) => {
    const t = ev.target as HTMLElement | null;
    const a = t && t.closest ? t.closest('[data-wract]') as HTMLElement | null : null;
    if (!a) return;
    const act = a.getAttribute('data-wract');
    try {
      if (act === 'ep') W.WR_ep && W.WR_ep(a);
      else if (act === 'nickColor') W.WR_nickColor && W.WR_nickColor();
      else if (act === 'rename') W.WR_rename && W.WR_rename();
      else if (act === 'avatarPick') W.WR_avatarPick && W.WR_avatarPick();
    } catch (_) { /* ignore */ }
  });
});
</script>
