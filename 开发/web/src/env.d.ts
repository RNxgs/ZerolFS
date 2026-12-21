/// <reference types="vite/client" />

declare module '*.vue' {
  import type { DefineComponent } from 'vue';
  const component: DefineComponent<Record<string, unknown>, Record<string, unknown>, unknown>;
  export default component;
}

interface ZerolfsShellBridge {
  isDesktop?: boolean;
  openParty?: (url: string) => Promise<{ ok: boolean; msg?: string }>;
  copyText?: (text: string) => Promise<boolean>;
  previewFile?: (path: string) => Promise<{ ok: boolean; msg?: string }>;
  openTranscode?: () => Promise<{ ok: boolean; msg?: string }>;
  transcodeTakeFiles?: () => Promise<string[]>;
  transcodeStatus?: (running: boolean) => void;
  transcodeForceClose?: () => Promise<{ ok: boolean }>;
  transcodeOnFiles?: (cb: () => void) => void;
  transcodeOnAskClose?: (cb: () => void) => void;
  getPathForFile?: (file: File) => string;
}

interface Window {
  zerolfsShell?: ZerolfsShellBridge;
}
