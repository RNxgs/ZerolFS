# -*- coding: utf-8 -*-
"""一起看状态通知（可选、通用、默认关闭）。

按通用状态推送协议主动 POST 全量快照：地址、密钥（文件路径或环境变量名）、
开关全部来自 config.json 的 ``notify_watch``，默认关闭；未启用时不会发出任何
外部请求，代码里也不写死任何域名、路径或密钥。

安全约定：
· 密钥只在发送时读入内存，不写日志、不进界面、不进配置导出；
· 日志只记录简单错误类别（如 HTTP 401 / 连接失败），不打印密钥、签名、
  完整请求地址、房间口令或 join_url；
· 发送在独立后台线程完成，失败按 1/2/4/8/16/30 秒退避，不阻塞房间与播放。
"""
import hashlib
import hmac
import json
import os
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

MAX_BODY = 64 * 1024
_MIN_INTERVAL = 5.0
_MAX_INTERVAL = 60.0


def _err_text(exc):
    """把异常收敛成不含 URL/密钥/口令的短描述。"""
    if isinstance(exc, urllib.error.HTTPError):
        return "HTTP %d" % int(exc.code or 0)
    if isinstance(exc, (TimeoutError,)):
        return "超时"
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", None)
        if isinstance(reason, (TimeoutError,)):
            return "超时"
        return "连接失败"
    if isinstance(exc, (KeyError, OSError)):
        return "读取密钥失败" if isinstance(exc, OSError) else "数据不完整"
    return "发送出错"


class WatchNotifier:
    """把一起看快照推到配置的 HTTP 地址；默认关闭，配置齐全才启动线程。"""

    def __init__(self, cfg, payload_fn, log_fn=None, base_dir=None):
        cfg = cfg if isinstance(cfg, dict) else {}
        self.url = str(cfg.get("url") or "").strip()
        self.secret_file = str(cfg.get("secret_file") or "").strip()
        self.secret_env = str(cfg.get("secret_env") or "").strip()
        self.source = str(cfg.get("source") or "watch").strip() or "watch"
        try:
            self.interval = max(_MIN_INTERVAL, min(_MAX_INTERVAL,
                                                   float(cfg.get("interval_sec") or 10)))
        except (TypeError, ValueError, OverflowError):
            self.interval = 10.0
        try:
            self.timeout = max(1.0, min(15.0, float(cfg.get("timeout_sec") or 5)))
        except (TypeError, ValueError, OverflowError):
            self.timeout = 5.0
        self._base_dir = Path(base_dir) if base_dir else None
        self._payload_fn = payload_fn
        self._log = log_fn or (lambda _msg: None)
        self._ev = threading.Event()
        self._lock = threading.Lock()
        self._thread = None
        self._stop = False
        self._dirty = False
        self._gen = 0
        self._next_hb = 0.0
        self._retry_at = 0.0
        self._fails = 0
        self._warned = False
        # 开关开着但缺地址/密钥来源：视为未启用，启动时给一条明确提示（不含路径/密钥）
        self._raw_enabled = bool(cfg.get("enabled"))
        self._configured = bool(self.url and (self.secret_file or self.secret_env))
        self.enabled = self._raw_enabled and self._configured

    @property
    def configured(self):
        """地址与密钥来源是否已配置（不含密钥内容本身）。"""
        return self._configured

    def update_config(self, cfg):
        """控制台保存配置后热更新地址/密钥来源（密钥本身仍只在发送时读取）。"""
        cfg = cfg if isinstance(cfg, dict) else {}
        with self._lock:
            self.url = str(cfg.get("url") or "").strip()
            self.secret_file = str(cfg.get("secret_file") or "").strip()
            self.secret_env = str(cfg.get("secret_env") or "").strip()
            self.source = str(cfg.get("source") or "watch").strip() or "watch"
            self._configured = bool(self.url and (self.secret_file or self.secret_env))
            if not self._configured:
                self._raw_enabled = False
                self.enabled = False
                self._stop = True
                self._ev.set()
            elif self._raw_enabled:
                self.enabled = True
                # 新配置可能修好了之前的地址/密钥：清掉退避，立刻按新配置重试
                self._retry_at = 0.0
                self._fails = 0
                self._dirty = True
                self._gen += 1
                self._ev.set()

    # ---- 生命周期
    def start(self):
        """启动后台心跳线程（未启用时什么都不做）。"""
        if not self.enabled:
            if self._raw_enabled and not self._warned:
                self._warned = True
                self._log("一起看状态通知未启用：缺少 url 或密钥来源"
                          "（notify_watch.secret_file / secret_env）")
            return
        with self._lock:
            alive = self._thread is not None and self._thread.is_alive()
            if alive and not self._stop:
                return
            self._stop = False
            self._next_hb = 0.0
            self._retry_at = 0.0
            self._fails = 0
            self._dirty = True
            self._gen += 1
            self._ev.set()
            if not alive:
                self._thread = threading.Thread(target=self._run,
                                                name="watch-notify", daemon=True)
                self._thread.start()
        self._log("一起看状态通知已启用（每 %g 秒心跳）" % self.interval)

    def set_enabled(self, on):
        """运行中开关（控制台勾选/取消）：返回 (ok, msg)。关闭时尽量发一次 offline。"""
        on = bool(on)
        if on:
            if not self._configured:
                return False, ("请先点「配置」填写推送地址和密钥来源"
                               "（密钥文件或环境变量），保存后再开启")
            self._raw_enabled = True
            self.enabled = True
            self._warned = False
            self.start()
            return True, ""
        was = self.enabled
        self._raw_enabled = False
        self.enabled = False
        self._stop = True
        self._ev.set()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=1.0)
        if was:
            try:
                self._send_once({"state": "offline"}, timeout=min(self.timeout, 2.0))
            except Exception:
                pass
            self._log("一起看状态通知已关闭")
        return True, ""

    def kick(self):
        """房间状态变了：尽快发一次最新快照（不阻塞调用方）。"""
        if not self.enabled:
            return
        with self._lock:
            self._dirty = True
            self._gen += 1
        self._ev.set()
        if self._thread is None or not self._thread.is_alive():
            self.start()

    def shutdown(self):
        """退出前尽量发一次 offline，并停掉心跳线程。"""
        if not self.enabled:
            return
        self._stop = True
        self._ev.set()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=1.0)
        try:
            self._send_once({"state": "offline"}, timeout=min(self.timeout, 2.0))
        except Exception:
            pass

    # ---- 发送
    def _read_secret(self):
        raw = ""
        if self.secret_env:
            raw = os.environ.get(self.secret_env, "") or ""
        if not raw.strip() and self.secret_file:
            p = Path(self.secret_file).expanduser()
            if not p.is_absolute() and self._base_dir is not None:
                p = self._base_dir / p
            raw = p.read_text(encoding="utf-8-sig")
        raw = raw.strip()
        if not raw:
            raise OSError("密钥为空")
        return raw.encode("utf-8")

    def _send_once(self, payload, timeout=None):
        secret = self._read_secret()
        body = json.dumps(payload, ensure_ascii=False,
                          separators=(",", ":")).encode("utf-8")
        if len(body) > MAX_BODY:
            raise ValueError("请求体超过上限")
        ts = str(int(time.time()))
        sig = hmac.new(secret, (ts + ".").encode("utf-8") + body,
                       hashlib.sha256).hexdigest()
        req = urllib.request.Request(
            self.url, data=body, method="POST",
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "X-Zerol-Source": self.source,
                "X-Zerol-Timestamp": ts,
                "X-Zerol-Signature": sig,
                "User-Agent": "ZerolFS-WatchNotify/1",
            })
        with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
            raw = resp.read(2048)
            if int(getattr(resp, "status", 200) or 200) != 200:
                raise urllib.error.HTTPError(self.url, int(resp.status),
                                             "bad status", None, None)
        try:
            obj = json.loads(raw.decode("utf-8", errors="replace"))
        except Exception:
            obj = None
        if not (isinstance(obj, dict) and obj.get("ok") is True):
            raise ValueError("响应不是 ok")

    def _try_send(self, payload=None):
        if payload is None:
            try:
                payload = self._payload_fn()
            except Exception:
                self._note_fail("数据不完整")
                return False
        try:
            self._send_once(payload)
        except Exception as exc:
            self._note_fail(_err_text(exc))
            return False
        if self._fails:
            self._log("一起看状态通知已恢复")
        self._fails = 0
        self._retry_at = 0.0
        return True

    def _note_fail(self, text):
        self._fails += 1
        delay = min(30.0, 2.0 ** min(self._fails - 1, 4))
        self._retry_at = time.time() + delay
        if self._fails == 1:
            self._log("一起看状态通知发送失败：%s（稍后自动重试）" % text)

    def _run(self):
        while not self._stop:
            now = time.time()
            if self._dirty:
                if self._retry_at > now:
                    self._ev.wait(min(self._retry_at - now, 0.5))
                    self._ev.clear()
                    continue
                gen = self._gen
                ok = self._try_send()
                if ok:
                    with self._lock:
                        if self._gen == gen:
                            self._dirty = False
                    self._next_hb = time.time() + self.interval
                else:
                    self._ev.wait(min(max(0.05, self._retry_at - time.time()), 0.5))
                    self._ev.clear()
                continue
            if now >= self._next_hb:
                if self._try_send():
                    self._next_hb = time.time() + self.interval
                else:
                    # 心跳失败：保留最新状态，按退避重试（不额外刷请求）
                    with self._lock:
                        self._dirty = True
                        self._gen += 1
                continue
            self._ev.wait(min(self._next_hb - now, 0.5))
            self._ev.clear()
