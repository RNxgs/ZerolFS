# -*- coding: utf-8 -*-
"""FastAPI 层公共小工具：页面外壳注入、客户端 IP、Range 解析、旧页兜底适配等。"""
import email.message
import html as html_mod
import io
import json
import re
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, quote, urlsplit

from fastapi.responses import HTMLResponse, Response

import zerolfs as E

APP_VERSION = "3.0.0"


def web_dist_dir() -> Path:
    """前端构建产物目录：优先包内 zfs/web_dist（打包后），源码期回退 开发/web/dist。"""
    here = Path(__file__).resolve().parent
    cands = [here / "web_dist"]
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            cands.append(Path(meipass) / "zfs" / "web_dist")
    cands.append(here.parent / "web" / "dist")
    for c in cands:
        if c.is_dir():
            return c
    return cands[0]


_PAGE_CACHE = {}


def read_page_html(page: str) -> str:
    """读 Vite 产出的页面 HTML（缓存文件内容；重建前端后重启进程刷新）。"""
    p = web_dist_dir() / f"{page}.html"
    try:
        st = p.stat()
        key = (str(p), st.st_mtime_ns)
        hit = _PAGE_CACHE.get(page)
        if hit and hit[0] == key:
            return hit[1]
        txt = p.read_text(encoding="utf-8")
        _PAGE_CACHE[page] = (key, txt)
        return txt
    except OSError:
        return ""


def inject_page(page: str, title: str, bootstrap: dict, bg_url: str = "",
                has_bg: bool = False) -> str:
    """把引导数据（JSON 非执行块）注入 Vite 产出的 HTML，并按需加 has-bg 类。"""
    doc = read_page_html(page)
    if not doc:
        return ""
    t = html_mod.escape(str(title or ""), quote=False)
    doc = re.sub(r"<title>.*?</title>", "<title>" + t + "</title>", doc, count=1, flags=re.S)
    payload = json.dumps(bootstrap, ensure_ascii=False).replace("<", "\\u003c")
    script = ('<script id="zfs-bootstrap" type="application/json">'
              + payload + "</script>")
    doc = doc.replace("</head>", script + "</head>", 1)
    if has_bg or bg_url:
        doc = re.sub(r"<body([^>]*)>", lambda m: '<body class="has-bg">'
                     if 'class=' not in m.group(1) else m.group(0), doc, count=1)
    return doc


def html_page_response(page: str, title: str, bootstrap: dict, bg_url: str = "",
                       status_code: int = 200) -> HTMLResponse:
    doc = inject_page(page, title, bootstrap, bg_url=bg_url)
    if not doc:
        return HTMLResponse(
            "<!DOCTYPE html><meta charset=\"utf-8\"><title>ZerolFS</title>"
            "<body style=\"font-family:system-ui;padding:24px\"><h2>前端页面尚未构建</h2>"
            "<p>缺少 <code>web_dist/%s.html</code>，请先构建 开发\\web。</p></body>"
            % html_mod.escape(page), status_code=503)
    return HTMLResponse(doc, status_code=status_code,
                        headers={"Cache-Control": "no-store"})


def json_body_error(msg: str, status: int = 400) -> Response:
    return Response(
        json.dumps({"ok": False, "msg": msg}, ensure_ascii=False),
        status_code=status, media_type="application/json; charset=utf-8",
        headers={"Cache-Control": "no-store"},
    )


def client_ip(app, request) -> str:
    """和旧 PublicHandler._client_ip 同一口径：经 Natter 转发时按对端端口还原真实 IP。"""
    cl = getattr(request, "client", None)
    ip = (cl.host if cl else "") or "-"
    if ip.startswith("::ffff:"):
        ip = ip[7:]
    if ip in app.local_ips:
        if not app.natter.running():
            return "本机"
        port = cl.port if cl else 0
        exact = app.natter.by_port(port)
        if exact:
            return f"ZerolSTUN·{exact}"
        hint = app.natter.peer_hint()
        return f"ZerolSTUN·{hint}" if hint else "本机"
    return ip


def parse_range(header: str, total: int):
    """解析 Range（语义与旧 PublicHandler._parse_range 完全一致）。"""
    h = (header or "").strip()
    if not h.startswith("bytes="):
        return None
    spec = h[6:].strip()
    if "," in spec:
        return None
    if total <= 0:
        return False
    try:
        a, _, b = spec.partition("-")
        if not a:
            n = int(b)
            if n <= 0:
                return False
            return (max(0, total - n), total - 1)
        start = int(a)
        if start < 0 or start >= total:
            return False
        end = int(b) if b else total - 1
        if end < start:
            return None
        return (start, min(end, total - 1))
    except ValueError:
        return None


def legacy_error_html(app, code: int, msg: str, target: str = "share") -> Response:
    """和旧 _error 同样的错误卡片页（无脚本，CSP 安全）。"""
    palette = app.theme_share if target == "share" else app.theme_party
    bg = app.background_for(target)[0]
    body = ('<div class="card"><div class="empty">'
            f'<b>{int(code)}</b>{html_mod.escape(msg)}</div></div>')
    doc = E.page(str(code), body, palette=palette, bg_url=bg)
    return HTMLResponse(doc, status_code=code, headers={"Cache-Control": "no-store"})


def public_error(app, request, code: int, msg: str, target: str = "share",
                 json_code: int = None) -> Response:
    """公开侧错误响应：带 X-Zerolfs-Ajax: 1 的请求回 JSON，其余回错误卡片页。"""
    if (request.headers.get("x-zerolfs-ajax") or "") == "1":
        return Response(
            json.dumps({"ok": False, "msg": msg}, ensure_ascii=False),
            status_code=json_code or code, media_type="application/json; charset=utf-8",
            headers={"Cache-Control": "no-store"},
        )
    return legacy_error_html(app, code, msg, target)


def access_log(app, request, status: int):
    """复刻旧 log_message：只记外部访问，口令脱敏，控制本机请求不记。"""
    try:
        ip = client_ip(app, request)
    except Exception:
        return
    if not ip or ip.startswith("127.") or ip in ("本机", "-"):
        return
    path = request.url.path
    if request.url.query:
        path += "?" + request.url.query
    msg = f'"{request.method} {path} HTTP/{request.scope.get("http_version", "1.1")}" {status}'
    msg = re.sub(r"([?&]k=)[^&\s\"]*", r"\1***", msg)
    msg = "".join(ch if 32 <= ord(ch) < 127 else "." for ch in msg)[:800]
    E.log(f"访问 {ip} {msg}")


# ---------------------------------------------------------------- 旧页兜底适配
# 迁移期/极端情况（前端产物缺失）时可把旧 handler 的页面生成能力直接包成 ASGI 响应；
# 只用于非流式响应（页面 / JSON / 上传结果），流式下载、HLS、SSE 都由 FastAPI 原生实现。

class _CapPublicHandler(E.PublicHandler):
    def __init__(self, app, method, raw_path, headers, client_addr, body):
        self.app = app
        self.command = method
        self.path = raw_path
        self.request_version = "HTTP/1.1"
        self.protocol_version = "HTTP/1.1"
        self.close_connection = False
        self.headers = headers
        self.client_address = client_addr
        self.rfile = io.BytesIO(body)
        self.wfile = io.BytesIO()
        self._headers_sent = False
        self._status = 200
        self._hdrs = []
        self.server = SimpleNamespace(server_port=0, server_name="127.0.0.1")

    def send_response(self, code, message=None):
        self._headers_sent = True
        self._status = code

    def send_header(self, k, v):
        self._hdrs.append((k, v))

    def end_headers(self):
        pass

    def log_message(self, fmt, *args):
        pass

    def handle_error(self, request, client_address):
        pass


def legacy_public_response(app, request, body: bytes = b"") -> Response:
    """用旧 PublicHandler 的非流式逻辑生成响应（兜底用）。"""
    raw = request.url.path
    if request.url.query:
        raw += "?" + request.url.query
    hdrs = email.message.Message()
    for k, v in request.headers.items():
        hdrs[k] = v
    addr = (request.client.host if request.client else "127.0.0.1",
            request.client.port if request.client else 0)
    h = _CapPublicHandler(app, request.method, raw, hdrs, addr, body or b"")
    if request.method in ("GET", "HEAD"):
        h._do_GET()
    else:
        h._do_POST()
    res = Response(content=h.wfile.getvalue(), status_code=h._status)
    for k, v in h._hdrs:
        kl = k.lower()
        if kl in ("content-length", "transfer-encoding", "connection"):
            continue
        res.headers.append(k, v)
    return res


def qs_get(request, key: str, default: str = "") -> str:
    v = request.query_params.get(key)
    return v if v is not None else default


def code_of(request) -> str:
    return request.query_params.get("k") or ""


def want_flag(request, key: str) -> bool:
    return (request.query_params.get(key) or "") in ("1", "true", "yes")
