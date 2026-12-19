<template>
  <div ref="root" class="zfs-admin"></div>
</template>

<script setup lang="ts">
import { onMounted, onUnmounted, ref } from 'vue';
import { mountAdmin } from './admin-legacy';

const root = ref<HTMLElement | null>(null);
let cleanup: (() => void) | null = null;

onMounted(() => {
  if (root.value) cleanup = mountAdmin(root.value);
});
onUnmounted(() => {
  try { cleanup && cleanup(); } catch (_) { /* ignore */ }
});
</script>
