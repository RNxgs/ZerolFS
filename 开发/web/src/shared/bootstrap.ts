// 读取后端注入到页面里的引导数据（<script type="application/json" id="zfs-bootstrap">）。
export type Bootstrap = Record<string, any>;

export function readBootstrap<T extends Bootstrap = Bootstrap>(): T {
  const el = document.getElementById('zfs-bootstrap');
  if (!el) return {} as T;
  try {
    return JSON.parse(el.textContent || '{}') as T;
  } catch (_) {
    return {} as T;
  }
}
