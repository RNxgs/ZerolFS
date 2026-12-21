import { defineConfig } from 'vite';
import vue from '@vitejs/plugin-vue';
import { resolve } from 'node:path';

// 多页应用：控制台 / 分享 / 播放 / 一起看 各一份 HTML 入口，
// 产物（dist/）由 FastAPI 直接读取并注入页面引导数据。
export default defineConfig({
  base: '/',
  plugins: [vue()],
  build: {
    outDir: 'dist',
    emptyOutDir: true,
    assetsDir: 'assets',
    target: 'es2022',
    sourcemap: false,
    rollupOptions: {
      input: {
        admin: resolve(__dirname, 'admin.html'),
        share: resolve(__dirname, 'share.html'),
        play: resolve(__dirname, 'play.html'),
        watch: resolve(__dirname, 'watch.html'),
        transcode: resolve(__dirname, 'transcode.html'),
      },
    },
  },
});
