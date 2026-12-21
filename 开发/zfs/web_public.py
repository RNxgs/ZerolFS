# -*- coding: utf-8 -*-
"""公网侧 FastAPI 应用（监听 [::]:port，IPv6 双栈；可选仅 IPv4）。

页面（分享 / 播放 / 一起看）由 Vue 3 前端构建产物提供；文件下载、HLS 分片、
SSE、上传等流式路径都是 FastAPI 原生实现，业务判定沿用核心模块。
"""
import json
import os
import queue
import re
import secrets
import threading
import time
import zipfile
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from starlette.concurrency import run_in_threadpool

import zerolfs as E
from . import pages as P
from . import util as U

ENGINE = None

CSP_PUBLIC = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; media-src 'self' blob:; connect-src 'self'; "
    "worker-src 'self' blob:; font-src 'self'; object-src 'none'; "
    "base-uri 'self'; form-action 'self'; frame-ancestors 'self'"
)

# 失败/滥用限流（宽厚阈值，只挡明显异常，不碰正常看片与下载）
_RL_LOCK = threading.Lock()
_RL_STATE = {}          # key -> [window_start, count]


def _rl_hit(key: str, limit: int, window: float) -> bool:
    """固定窗口计数：返回 True 表示已超限。"""
    now = time.time()
    with _RL_LOCK:
        st = _RL_STATE.get(key)
        if not st or now - st[0] > window:
            _RL_STATE[key] = [now, 1]
            if len(_RL_STATE) > 20000:
                for k in list(_RL_STATE.keys())[:5000]:
                    _RL_STATE.pop(k, None)
            return False
        st[1] += 1
        return st[1] > limit


def _rl_reset(key: str):
    with _RL_LOCK:
        _RL_STATE.pop(key, None)


def create_public_app(engine=None) -> FastAPI:
    global ENGINE
    if engine is not None:
        ENGINE = engine
    app = FastAPI(title="ZerolFS", docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def _headers_and_log(request: Request, call_next):
        path = request.url.path
        eng = ENGINE
        fail_key = None
        try:
            if eng is not None and not path.startswith("/assets/"):
                fail_key = "fail:" + U.client_ip(eng, request)
                with _RL_LOCK:
                    st = _RL_STATE.get(fail_key)
                    if st and time.time() - st[0] <= 600 and st[1] > 150:
                        resp = U.legacy_error_html(eng, 429, "请求过于频繁，请稍后再试。")
                        resp.headers["X-Content-Type-Options"] = "nosniff"
                        resp.headers["Referrer-Policy"] = "no-referrer"
                        resp.headers["Content-Security-Policy"] = CSP_PUBLIC
                        resp.headers["Retry-After"] = "60"
                        return resp
        except Exception:
            fail_key = None
        try:
            resp = await call_next(request)
        except Exception:
            E.log("公网请求异常：\n" + __import__("traceback").format_exc())
            resp = JSONResponse({"ok": False, "msg": "服务器内部错误"}, status_code=500)
        if fail_key and resp.status_code in (403, 429):
            try:
                _rl_hit(fail_key, 150, 600)
            except Exception:
                pass
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        resp.headers.setdefault("Content-Security-Policy", CSP_PUBLIC)
        resp.headers["Permissions-Policy"] = "camera=(), microphone=(self), geolocation=()"
        if request.url.scheme == "https":
            resp.headers["Strict-Transport-Security"] = "max-age=15552000"
        try:
            U.access_log(eng, request, resp.status_code)
        except Exception:
            pass
        return resp

    # ------------------------------------------------------------ 静态资源
    @app.get("/favicon.ico")
    def favicon():
        return Response(status_code=204)

    @app.get("/robots.txt")
    def robots():
        return Response("User-agent: *\nDisallow: /\n", media_type="text/plain")

    @app.get("/assets/{rest:path}")
    def assets(rest: str):
        base = (U.web_dist_dir() / "assets").resolve()
        try:
            p = (base / rest).resolve()
        except OSError:
            return Response(status_code=404)
        if base not in p.parents or not p.is_file():
            return Response(status_code=404)
        return FileResponse(str(p), headers={"Cache-Control": "public, max-age=31536000, immutable"})

    @app.get("/hlsjs/hls.min.js")
    def hlsjs():
        f = E.res_path("hls.min.js")
        try:
            data = f.read_bytes()
        except OSError:
            return public_error(403, "缺少 hls.min.js，播放页无法加载。")
        return Response(data, media_type="application/javascript; charset=utf-8",
                        headers={"Cache-Control": "public, max-age=86400"})

    @app.get("/theme.css")
    def theme_css(target: str = "share"):
        eng = ENGINE
        if target == "party":
            theme = eng.theme_party
            bg = eng.background_for("party")[0]
        else:
            theme = eng.theme_share
            bg = eng.background_for("share")[0]
        css = E.theme_css(theme, glass=bool(bg))
        if bg:
            css += E.bg_rule_css(theme, bg)
        return Response(css, media_type="text/css; charset=utf-8",
                        headers={"Cache-Control": "no-store"})

    @app.get("/bg/{target}")
    def serve_bg(target: str):
        if target not in ("share", "party"):
            return public_error(404, "背景图不存在。")
        _url, p = ENGINE.background_for(target)
        if not p:
            return public_error(404, "背景图不存在。")
        try:
            data = p.read_bytes()
        except OSError:
            return public_error(404, "背景图读不了。")
        ctype = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
                 ".webp": "image/webp", ".gif": "image/gif"}.get(
                     p.suffix.lower(), "application/octet-stream")
        return Response(data, media_type=ctype,
                        headers={"Cache-Control": "public, max-age=86400"})

    @app.get("/a/{vid}")
    def serve_avatar(vid: str):
        vid = vid.strip("/").lower()
        if not E.vid_ok(vid):
            return public_error(404, "没有这张头像。")
        try:
            data = E.avatar_path(vid).read_bytes()
        except OSError:
            return public_error(404, "没有这张头像。")
        return Response(data, media_type="image/jpeg",
                        headers={"Cache-Control": "public, max-age=604800, immutable"})

    @app.get("/oa")
    def serve_owner_avatar():
        try:
            data = E.OWNER_AVATAR.read_bytes()
        except OSError:
            return public_error(404, "还没有设置站长头像。")
        return Response(data, media_type="image/jpeg",
                        headers={"Cache-Control": "public, max-age=604800, immutable"})

    def public_error(code: int, msg: str, *, target: str = "share",
                     json_msg: bool = False, json_code: int = None) -> Response:
        if json_msg:
            return Response(json.dumps({"ok": False, "msg": msg}, ensure_ascii=False),
                            status_code=json_code or code,
                            media_type="application/json; charset=utf-8",
                            headers={"Cache-Control": "no-store"})
        return U.legacy_error_html(ENGINE, code, msg, target)

    # ------------------------------------------------------------ HLS 分片
    @app.api_route("/hls/{rest:path}", methods=["GET", "HEAD"])
    def serve_hls(rest: str, request: Request):
        eng = ENGINE
        path = "/hls/" + rest
        sid, _, fname = rest.partition("/")
        qs = parse_qs(urlsplit(str(request.url)).query)
        if fname == "bye":
            tag = (qs.get("c") or [""])[0]
            keep = (qs.get("keep") or [""])[0] == "1"
            eng.detach_hls_client(sid, tag, keep_lease=keep)
            return Response(status_code=204)
        code = (qs.get("k") or [""])[0]
        sess = eng.get_hls(sid)
        if sess is None:
            return public_error(404, "播放会话不存在或已结束，请回到页面重新点播放。")
        if not eng.hls_allowed(sess, code):
            return public_error(403, "链接无效或已失效。")
        if fname != "index.m3u8" and not re.fullmatch(
                r"(seg_?\d+\.(ts|m4s)|init\.mp4|sub\.vtt)", fname):
            return public_error(404, "文件不存在。")
        target = sess.dir / fname
        sess.last_access = time.time()
        if fname == "index.m3u8":
            deadline = time.time() + 25
            while time.time() < deadline:
                try:
                    if target.stat().st_size > 0:
                        break
                except OSError:
                    pass
                if sess.proc is not None and sess.proc.poll() is not None:
                    tail = " / ".join(list(sess.err_lines)[-3:])
                    E.log(f"HLS 转码失败 {sess.src.name}（会话 {sess.sid[:8]}）：{tail or '无 stderr 输出'}")
                    return public_error(500, "转码失败：" + (tail or "ffmpeg 没有输出原因，详情见 logs\\zerolfs.log"))
                time.sleep(0.2)
        if fname == "sub.vtt":
            _has = False
            try:
                _has = target.stat().st_size > 0
            except OSError:
                _has = False
            if not _has:
                try:
                    _cached = eng._sub_cache_path(
                        sess.src, float(getattr(sess, "src_start", 0.0) or 0.0),
                        getattr(sess, "sub_index", None))
                    if _cached.stat().st_size > 0:
                        target = _cached
                except (OSError, TypeError, ValueError):
                    pass
            try:
                if target.stat().st_size == 0:
                    return public_error(404, "字幕还没准备好，请稍后重试。")
            except OSError:
                pass
        try:
            size = target.stat().st_size
        except OSError:
            return public_error(404, "分片还没准备好，请稍后重试。")
        if fname.endswith(".m3u8"):
            ctype = "application/vnd.apple.mpegurl"
        elif fname.endswith(".ts"):
            ctype = "video/mp2t"
        elif fname.endswith(".vtt"):
            ctype = "text/vtt; charset=utf-8"
        else:
            ctype = "video/mp4"
        headers = {"Content-Length": str(size), "Cache-Control": "no-store"}
        if request.method == "HEAD":
            return Response(status_code=200, media_type=ctype, headers=headers)

        def gen():
            sent = 0
            try:
                with open(target, "rb") as f:
                    while True:
                        chunk = f.read(1 << 20)
                        if not chunk:
                            break
                        sent += len(chunk)
                        yield chunk
            except OSError:
                pass
            finally:
                if fname != "index.m3u8" and sent:
                    try:
                        sess.note_traffic(eng, U.client_ip(eng, request), sent)
                    except Exception:
                        pass
        return StreamingResponse(gen(), media_type=ctype, headers=headers)

    # ------------------------------------------------------------ 分享 / 目录 / 下载
    def _auth_for(eng, path, code, qs):
        ok, entry = eng.auth(code)
        if not ok and code and eng.tokens.has_lease(code):
            entry = P.lease_entry(eng, path, code, qs)
            ok = entry is not None
        return ok, entry

    def _file_headers(st, mime, inline, disp, name, rng):
        hdrs = {}
        if rng:
            start, end = rng
            length = end - start + 1
            status = 206
            hdrs["Content-Range"] = "bytes %d-%d/%d" % (start, end, st.st_size)
        else:
            length = st.st_size
            status = 200
        hdrs["Content-Type"] = mime if inline else "application/octet-stream"
        hdrs["Content-Length"] = str(length)
        hdrs["Accept-Ranges"] = "bytes"
        hdrs["Content-Disposition"] = (
            "%s; filename=\"%s\"; filename*=UTF-8''%s"
            % (disp, re.sub(r'[^\x20-\x7e]|["\\]', "_", name), quote(name)))
        hdrs["Cache-Control"] = "no-store"
        if not inline:
            hdrs["X-Download-Options"] = "noopen"
        return status, length, hdrs

    def serve_file(request: Request, path: Path, name: str, code: str, entry,
                   force_download=False, thumb=False) -> Response:
        eng = ENGINE
        try:
            st = path.stat()
        except OSError:
            return public_error(404, "文件无法读取。")
        if thumb and path.suffix.lower() in E.IMAGE_EXT:
            data = E.make_thumb(path)
            if data:
                return Response(data, media_type="image/jpeg",
                                headers={"Cache-Control": "private, max-age=60"})
        try:
            fh = open(path, "rb")
        except OSError:
            return public_error(404, "文件无法读取。")
        mime = E.preview_mime(path)
        inline = bool(mime) and E.as_bool(eng.cfg.get("preview_inline"), True) \
            and not force_download
        disp = "inline" if inline else "attachment"
        rng = U.parse_range(request.headers.get("range") or "", st.st_size)
        if rng is False:
            fh.close()
            return Response(status_code=416, headers={
                "Content-Range": "bytes */%d" % st.st_size,
                "Content-Length": "0", "Accept-Ranges": "bytes",
            })
        if rng:
            start, length = rng
        else:
            start, length = 0, st.st_size
        status, length, hdrs = _file_headers(st, mime, inline, disp, name, rng)
        if request.method == "HEAD":
            fh.close()
            return Response(status_code=status, headers=hdrs)
        key = ("file", str(path))
        ok, msg = eng.begin_transfer(code, key)
        if not ok:
            fh.close()
            return public_error(403, msg)
        ip = U.client_ip(eng, request)
        aid = eng.activity.start(ip, name, length)
        qs = parse_qs(urlsplit(str(request.url)).query)
        _track = (inline and not thumb and not force_download
                  and path.suffix.lower() in E.VIDEO_EXT
                  and (qs.get("np") or [""])[0] != "1")
        v_dur = 0.0
        if _track:
            try:
                v_dur = eng.watch_duration(path)
                eng.viewers.report_direct(ip, str(path), name,
                                          (start / st.st_size) if st.st_size else 0.0,
                                          v_dur, code)
            except Exception:
                _track = False

        def gen():
            sent = 0
            ok_flag = True
            completed = False
            last_report = time.monotonic()
            v_d = v_dur
            try:
                if rng:
                    fh.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = fh.read(min(256 * 1024, remaining))
                    if not chunk:
                        break
                    sent += len(chunk)
                    remaining -= len(chunk)
                    yield chunk
                    eng.activity.progress(aid, sent)
                    if _track and time.monotonic() - last_report >= 1.0:
                        last_report = time.monotonic()
                        if not v_d:
                            try:
                                v_d = eng.watch_duration(path)
                            except Exception:
                                v_d = 0.0
                        try:
                            eng.viewers.report_direct(
                                ip, str(path), name,
                                ((start + sent) / st.st_size) if st.st_size else 1.0,
                                v_d, code)
                        except Exception:
                            pass
                if _track:
                    try:
                        eng.viewers.report_direct(
                            ip, str(path), name,
                            ((start + sent) / st.st_size) if st.st_size else 1.0,
                            v_d or 0.0, code)
                    except Exception:
                        pass
                completed = sent >= length and (rng is None or rng[1] >= st.st_size - 1)
            except (BrokenPipeError, ConnectionResetError, GeneratorExit):
                ok_flag = False
                raise
            except OSError as exc:
                ok_flag = False
                E.log(f"传输中断 {name}：{exc}")
            finally:
                try:
                    fh.close()
                except Exception:
                    pass
                eng.end_transfer(code, key, completed and ok_flag)
                eng.activity.finish(aid, ok_flag, sent=sent)
        return StreamingResponse(gen(), status_code=status, headers=hdrs)

    class _ZipStopped(Exception):
        pass

    class _QueueWriter:
        def __init__(self, q, state):
            self.q = q
            self.state = state

        def write(self, b):
            if not b:
                return 0
            if self.state["stop"]:
                self.state["broken"] = True
                raise _ZipStopped()
            self.q.put(bytes(b))
            self.state["n"] += len(b)
            return len(b)

        def flush(self):
            pass

    def zip_response(request: Request, target: Path, top: str, code: str) -> Response:
        eng = ENGINE
        zip_name = re.sub(r"[^\w\-. ()\u4e00-\u9fff]", "_", (top + ".zip"), flags=re.UNICODE)
        key = ("zip", str(target))
        if request.method != "HEAD":
            ok, msg = eng.begin_transfer(code, key)
            if not ok:
                return public_error(403, msg)
        hdrs = {
            "Content-Disposition": "attachment; filename=\"%s\"; filename*=UTF-8''%s"
            % (re.sub(r"[^\x20-\x7e]", "_", zip_name), quote(zip_name)),
            "Cache-Control": "no-store",
            "X-Download-Options": "noopen",
        }
        if request.method == "HEAD":
            return Response(status_code=200, media_type="application/zip", headers=hdrs)
        ip = U.client_ip(eng, request)
        aid = eng.activity.start(ip, f"{top}（文件夹打包）", 0)
        q = queue.Queue(maxsize=8)
        state = {"stop": False, "broken": False, "n": 0}

        def worker():
            ok_flag = True
            try:
                with zipfile.ZipFile(_QueueWriter(q, state), "w",
                                     zipfile.ZIP_DEFLATED, allowZip64=True) as zf:
                    for p, relname in E.iter_zip_files(target):
                        if state["stop"]:
                            ok_flag = False
                            break
                        try:
                            zf.write(p, relname)
                            if state["broken"]:
                                raise BrokenPipeError("zip write failed")
                        except OSError:
                            if state["broken"]:
                                ok_flag = False
                                raise
                            continue
                        eng.activity.progress(aid, state["n"])
            except (_ZipStopped, BrokenPipeError, ConnectionResetError):
                ok_flag = False
            except Exception as exc:
                E.log(f"打包失败 {target}：{exc}")
                ok_flag = False
            finally:
                try:
                    q.put(None)
                except Exception:
                    pass
                eng.end_transfer(code, key, completed=(ok_flag and not state["broken"]))
                eng.activity.finish(aid, ok_flag, size=state["n"], sent=state["n"])

        threading.Thread(target=worker, daemon=True).start()

        def gen():
            try:
                while True:
                    try:
                        chunk = q.get(timeout=1.0)
                    except queue.Empty:
                        continue
                    if chunk is None:
                        break
                    yield chunk
            finally:
                state["stop"] = True
                state["broken"] = True
                try:
                    while True:
                        q.get_nowait()
                except queue.Empty:
                    pass
        return StreamingResponse(gen(), media_type="application/zip", headers=hdrs)

    def download_flow(request: Request, root: Path, rel: str, code: str, entry,
                      scope: str, force_dl: bool, thumb: bool, play: bool) -> Response:
        eng = ENGINE
        target = E.safe_resolve(root, rel)
        if target is None:
            return public_error(403, "路径越界。")
        if P.hidden_blocked(eng, entry, root, target):
            return public_error(404, "文件不存在，可能已被移走。")
        if not target.exists():
            return public_error(404, "文件不存在，可能已被移走。")
        if target.is_dir():
            return public_error(404, "这是一个目录，请打开具体文件。")
        if play:
            return play_page_response(request, target, code, scope)
        ua = request.headers.get("user-agent") or ""
        if not force_dl and not thumb and target.suffix.lower() in E.VIDEO_EXT \
                and eng._needs_hls_for(target, ua, deep=True):
            loc = P.watch_src_for(eng, target, scope, code)
            if loc:
                return RedirectResponse(loc + ("&" if "?" in loc else "?") + "play=1",
                                        status_code=302)
        return serve_file(request, target, target.name, code, entry, force_dl, thumb)

    def play_page_response(request: Request, target: Path, code: str, scope: str) -> Response:
        eng = ENGINE
        qs = parse_qs(urlsplit(str(request.url)).query)
        boot, err = P.build_play_boot(eng, target, code, scope, qs,
                                      request.headers.get("user-agent") or "")
        if err:
            status, msg = err
            return public_error(status, msg)
        return U.html_page_response("play", boot["title"], boot, bg_url=boot["bg_url"])

    @app.get("/")
    def index_page(request: Request):
        eng = ENGINE
        code = U.code_of(request)
        qs = parse_qs(urlsplit(str(request.url)).query)
        ok, entry = _auth_for(eng, "/", code, qs)
        if not ok:
            return public_error(403, "链接无效或已失效。请向分享者索取新的链接。")
        if (entry or {}).get("room"):
            room = eng.rooms.current()
            if room is not None and P.room_file_ok(entry, room.src):
                return RedirectResponse("/watch/%s?k=%s" % (room.rid, quote(code)),
                                        status_code=302)
            return public_error(403, "这条链接是「一起看」专用的，请用房间链接打开。")
        if not eng.note_only(entry) and not E.as_bool(eng.cfg.get("list_public"), True):
            return public_error(403, "本站未开放目录浏览，请使用直接下载链接。")
        boot = P.share_boot(eng, code, entry, request.headers.get("user-agent") or "",
                            view="index", show_all=U.want_flag(request, "all"))
        return U.html_page_response("share", str(eng.cfg.get("site_title") or "文件站"),
                                    boot, bg_url=boot["bg_url"])

    def _serve_dir_page(request: Request, kind: str, alias: str, base: Path, rel: str,
                        code: str, entry, title: str) -> Response:
        eng = ENGINE
        boot = P.share_boot(eng, code, entry, request.headers.get("user-agent") or "",
                            view="dir", kind=kind, alias=alias, base=base, rel=rel,
                            show_all=U.want_flag(request, "all"), title=title)
        return U.html_page_response("share", str(title), boot, bg_url=boot["bg_url"])

    @app.api_route("/b/{rel:path}", methods=["GET", "HEAD"])
    def browse_share(rel: str, request: Request):
        eng = ENGINE
        path = unquote(urlsplit(str(request.url)).path)
        raw = path[3:]
        code = U.code_of(request)
        qs = parse_qs(urlsplit(str(request.url)).query)
        ok, entry = _auth_for(eng, path, code, qs)
        if not ok:
            return public_error(403, "链接无效或已失效。请向分享者索取新的链接。")
        if not eng.allowed(entry, "share"):
            return public_error(403, "这个链接没有访问分享目录的权限。")
        target = E.safe_resolve(eng.root, raw) if raw else eng.root
        if target is not None and P.hidden_blocked(eng, entry, eng.root, target):
            return public_error(404, "文件不存在，可能已被移走。")
        if target is not None and not P.room_file_ok(entry, target):
            return public_error(403, "这条链接是「一起看」专用的，只能看那一部片。")
        if target is not None and target.is_dir():
            if not E.as_bool(eng.cfg.get("list_public"), True):
                return public_error(403, "本站未开放目录浏览，请使用直接下载链接。")
            if U.want_flag(request, "zip"):
                return zip_response(request, target, target.name or
                                    (eng.cfg.get("site_title") or "分享"), code)
            return _serve_dir_page(request, "share", "", eng.root, raw, code, entry,
                                   eng.cfg.get("site_title") or "文件站")
        return public_error(404, "目录不存在。")

    @app.api_route("/d/{rel:path}", methods=["GET", "HEAD"])
    def download_share(rel: str, request: Request):
        eng = ENGINE
        path = unquote(urlsplit(str(request.url)).path)
        raw = path[3:]
        code = U.code_of(request)
        qs = parse_qs(urlsplit(str(request.url)).query)
        ok, entry = _auth_for(eng, path, code, qs)
        if not ok:
            return public_error(403, "链接无效或已失效。请向分享者索取新的链接。")
        if not eng.allowed(entry, "share"):
            return public_error(403, "这个链接没有访问分享目录的权限。")
        target = E.safe_resolve(eng.root, raw) if raw else eng.root
        if target is not None and P.hidden_blocked(eng, entry, eng.root, target):
            return public_error(404, "文件不存在，可能已被移走。")
        if target is not None and not P.room_file_ok(entry, target):
            return public_error(403, "这条链接是「一起看」专用的，只能看那一部片。")
        if target is not None and target.is_dir():
            if not E.as_bool(eng.cfg.get("list_public"), True):
                return public_error(403, "本站未开放目录浏览，请使用直接下载链接。")
            if U.want_flag(request, "zip"):
                return zip_response(request, target, target.name or
                                    (eng.cfg.get("site_title") or "分享"), code)
            return _serve_dir_page(request, "share", "", eng.root, raw, code, entry,
                                   eng.cfg.get("site_title") or "文件站")
        return download_flow(request, eng.root, raw, code, entry, "share",
                             U.want_flag(request, "dl"), U.want_flag(request, "thumb"),
                             U.want_flag(request, "play"))

    @app.api_route("/x/{alias}", methods=["GET", "HEAD"])
    @app.api_route("/x/{alias}/{rel:path}", methods=["GET", "HEAD"])
    def extra_route(alias: str, request: Request, rel: str = ""):
        eng = ENGINE
        path = unquote(urlsplit(str(request.url)).path)
        rest = path[3:]
        _alias, _, raw = rest.partition("/")
        code = U.code_of(request)
        qs = parse_qs(urlsplit(str(request.url)).query)
        ok, entry = _auth_for(eng, path, code, qs)
        if not ok:
            return public_error(403, "链接无效或已失效。请向分享者索取新的链接。")
        for m in eng.mounts:
            if m["alias"] != _alias:
                continue
            if not eng.allowed(entry, "extra", m["root"]):
                return public_error(403, "这个链接没有访问该目录的权限。")
            force_dl = U.want_flag(request, "dl")
            thumb = U.want_flag(request, "thumb")
            play = U.want_flag(request, "play")
            zipq = U.want_flag(request, "zip")
            if m["kind"] == "file":
                target = m["root"]
                if P.hidden_blocked(eng, entry, m["root"], m["root"]):
                    return public_error(404, "文件不存在，可能已被移走。")
                if play:
                    return play_page_response(request, target, code, "extra:" + str(m["root"]))
                ua = request.headers.get("user-agent") or ""
                if not force_dl and not thumb and target.suffix.lower() in E.VIDEO_EXT \
                        and eng._needs_hls_for(target, ua, deep=True):
                    loc = P.watch_src_for(eng, target, "extra:" + str(m["root"]), code)
                    if loc:
                        return RedirectResponse(loc + ("&" if "?" in loc else "?") + "play=1",
                                                status_code=302)
                return serve_file(request, target, target.name, code, entry, force_dl, thumb)
            sub = E.safe_resolve(m["root"], raw) if raw else m["root"]
            if sub is not None and P.hidden_blocked(eng, entry, m["root"], sub):
                return public_error(404, "文件不存在，可能已被移走。")
            if sub is not None and not P.room_file_ok(entry, sub):
                return public_error(403, "这条链接是「一起看」专用的，只能看那一部片。")
            if sub is not None and sub.is_dir():
                if not E.as_bool(eng.cfg.get("list_public"), True):
                    return public_error(403, "本站未开放目录浏览，请使用直接下载链接。")
                if zipq:
                    return zip_response(request, sub, sub.name or m["alias"], code)
                return _serve_dir_page(request, "extra", m["alias"], m["root"], raw,
                                       code, entry, m["root"].name)
            return download_flow(request, m["root"], raw, code, entry,
                                 "extra:" + str(m["root"]), force_dl, thumb, play)
        return public_error(404, "该挂载点不存在。")

    # ------------------------------------------------------------ 播放进度 / 资料 / 头像
    @app.post("/vp")
    async def post_view_progress(request: Request):
        eng = ENGINE
        raw = await request.body()
        if len(raw) <= 0 or len(raw) > 4096:
            return JSONResponse({"ok": False}, status_code=400)
        try:
            d = json.loads(raw or b"{}")
            if not isinstance(d, dict):
                d = {}
        except Exception:
            return JSONResponse({"ok": False}, status_code=400)
        vt = str(d.get("vt") or "")
        vid = str(d.get("v") or "")
        if not vt or not vid:
            return JSONResponse({"ok": False}, status_code=400)
        bye = bool(d.get("bye"))
        if not bye and eng.viewers.page_target(vt) is None:
            return JSONResponse({"ok": False}, status_code=404)
        ok = eng.viewers.report_page(
            vt, vid[:32], U.client_ip(eng, request), U.code_of(request),
            d.get("t"), d.get("d"), bool(d.get("p")), bye=bye)
        return JSONResponse({"ok": bool(ok)})

    @app.post("/api/profile")
    async def post_profile(request: Request):
        eng = ENGINE
        code = U.code_of(request)
        ok, entry = eng.auth(code)
        if not ok or entry is None:
            return JSONResponse({"ok": False, "msg": "链接已失效"}, status_code=403)
        raw = await request.body()
        try:
            d = json.loads(raw or b"{}")
            if not isinstance(d, dict):
                d = {}
        except Exception:
            d = {}
        vid = str(d.get("vid") or "").strip().lower()
        if not E.vid_ok(vid):
            return JSONResponse({"ok": False, "msg": "身份无效，刷新页面再试"}, status_code=400)
        if not E.check_profile_key(vid, d.get("vkey") or request.headers.get("x-vkey")):
            return JSONResponse({"ok": False, "msg": "身份校验失败，刷新页面再试"}, status_code=403)
        patch = {}
        if "name" in d:
            n = E.clean_nick(d.get("name"))
            if not n:
                return JSONResponse({"ok": False, "msg": "昵称不能为空"}, status_code=400)
            patch["name"] = n
        if "color" in d:
            c = str(d.get("color") or "").lower()
            if not re.fullmatch(r"#[0-9a-f]{6}", c):
                return JSONResponse({"ok": False, "msg": "颜色格式不对"}, status_code=400)
            patch["color"] = c
        if "nick_color" in d:
            c = str(d.get("nick_color") or "").strip().lower()
            if c and not re.fullmatch(r"#[0-9a-f]{6}", c):
                return JSONResponse({"ok": False, "msg": "昵称颜色格式不对"}, status_code=400)
            patch["nick_color"] = c
        prof = E.save_profile(vid, patch)
        if prof is None:
            return JSONResponse({"ok": False, "msg": "资料没存上，稍后再试"}, status_code=500)
        room = eng.rooms.current()
        hit = room.apply_profile(vid, prof) if room is not None else 0
        E.log("个人资料已更新：%s（房间内 %d 条同步）" % (vid[:8], hit))
        return JSONResponse({"ok": True, "profile": prof, "avatar": E.avatar_url(vid)})

    @app.post("/avatar")
    async def post_avatar(request: Request):
        eng = ENGINE
        code = U.code_of(request)
        ok, entry = eng.auth(code)
        if not ok or entry is None:
            return JSONResponse({"ok": False, "msg": "链接已失效"}, status_code=403)
        vid = (request.headers.get("x-vid") or "").strip().lower()
        if not E.vid_ok(vid):
            return JSONResponse({"ok": False, "msg": "身份无效，刷新页面再试"}, status_code=400)
        if not E.check_profile_key(vid, request.headers.get("x-vkey") or ""):
            return JSONResponse({"ok": False, "msg": "身份校验失败，刷新页面再试"}, status_code=403)
        try:
            n = int(request.headers.get("content-length") or 0)
        except (TypeError, ValueError):
            n = 0
        if n <= 0:
            return JSONResponse({"ok": False, "msg": "没有收到图片"}, status_code=400)
        if n > E.AVATAR_MAX:
            return JSONResponse({"ok": False, "msg": "图片太大了（上限 96KB）"}, status_code=413)
        data = await request.body()
        if not E.image_ok_jpeg(data):
            return JSONResponse({"ok": False, "msg": "只收 JPEG 图片"}, status_code=400)
        _own = (request.headers.get("x-owner") or "").strip()
        _room = eng.rooms.current()
        _is_owner = bool(_own and _room is not None and E.host_key_match(_own, _room.host_key))
        target = E.OWNER_AVATAR if _is_owner else E.avatar_path(vid)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_suffix(".tmp")
            tmp.write_bytes(data)
            os.replace(tmp, target)
        except OSError as exc:
            return JSONResponse({"ok": False, "msg": "存不下头像：%s" % exc}, status_code=500)
        if _is_owner:
            if _room is not None:
                _room.set_owner_avatar(E.owner_avatar_url())
            E.log("站长头像已更新（%d 字节）" % len(data))
            return JSONResponse({"ok": True, "avatar": E.owner_avatar_url(), "owner": True})
        prof = E.load_profile(vid)
        room = eng.rooms.current()
        hit = room.apply_profile(vid, prof) if room is not None else 0
        E.log("头像已更新：%s（%d 字节，房间内 %d 条同步）" % (vid[:8], len(data), hit))
        return JSONResponse({"ok": True, "avatar": E.avatar_url(vid), "synced": hit})

    # ------------------------------------------------------------ 访客上传 / 文字回复
    @app.post("/up")
    async def upload(request: Request):
        eng = ENGINE
        code = U.code_of(request)
        ajax = (request.headers.get("x-zerolfs-ajax") or "") == "1"

        def err(status, msg):
            return public_error(status, msg, json_msg=ajax)

        ok, entry = eng.auth(code)
        if not ok or entry is None:
            return err(403, "链接无效或已失效。请向分享者索取新的链接。")
        if not (entry.get("session") or "upload" in (entry.get("scopes") or [])):
            return err(403, "这个链接没有上传权限。")
        ct = request.headers.get("content-type") or ""
        if "multipart/form-data" not in ct or "boundary=" not in ct:
            return err(400, "请通过网页里的上传按钮提交。")
        try:
            max_bytes = int(float(eng.cfg.get("upload_max_gb") or 2) * 1024 ** 3)
        except (TypeError, ValueError):
            max_bytes = 2 * 1024 ** 3
        try:
            length = int(request.headers.get("content-length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return err(400, "请求里没有内容，请重试。")
        if length > max_bytes:
            return err(400, "上传体积超出限制（最大 %d GB）。" % max(1, max_bytes // 1024 ** 3))
        if not eng.upload_slots.acquire(blocking=False):
            return err(429, "现在有别的上传正在进行，请过一会儿再试。")
        try:
            return await _receive_upload(request, eng, code, length, ct, ajax)
        finally:
            eng.upload_slots.release()

    async def _receive_upload(request: Request, eng, code: str, length: int,
                              ct: str, ajax: bool) -> Response:
        def err(status, msg):
            return public_error(status, msg, json_msg=ajax)

        recv_start = time.time()
        qok, used, limit = eng.upload_quota_check(code, length)
        if not qok:
            return err(429, "这个口令今天的上传额度用完了（上限 %s，已用 %s）。"
                            "明天自动恢复；需要更多就让分享者调大 config.json 里的 upload_daily_gb。"
                            % (E.human_size(limit), E.human_size(used)))
        reserved = length
        boundary = ct.split("boundary=")[-1].strip().strip('"').encode()
        ip = U.client_ip(eng, request)
        folder = eng.upload_folder_name(ip)
        dest = Path(eng.get_downloads_dir()) / folder
        saved_out = []
        fields = {}

        def _check_fields(f):
            raw_text = str(f.get("text") or "")
            if len(raw_text) > E.REPLY_MAX_CHARS:
                raise ValueError(f"文字回复太长了（最多 {E.REPLY_MAX_CHARS} 字）。")

        tmp = dest / (".fsup-" + secrets.token_hex(6) + ".part")
        try:
            dest.mkdir(parents=True, exist_ok=True)
            received = 0
            with open(tmp, "wb") as f:
                async for chunk in request.stream():
                    if not chunk:
                        continue
                    if received + len(chunk) > length:
                        chunk = chunk[:max(0, length - received)]
                    if not chunk:
                        break
                    f.write(chunk)
                    received += len(chunk)
                    eng.activity.rx_add(len(chunk))
                    if received >= length:
                        break
            if received < length:
                eng.upload_quota_release(code, reserved)
                return err(400, "上传中断，数据不完整，请重试。")
            saved = await run_in_threadpool(
                lambda: E.extract_multipart_files(
                    tmp, boundary, dest, saved_out=saved_out, fields_out=fields,
                    fields_validator=_check_fields, reserved_names=(E.REPLY_LOG_NAME,)))
        except (ValueError, OSError) as exc:
            written = 0
            for _name in saved_out:
                try:
                    written += (dest / _name).stat().st_size
                except OSError:
                    pass
            if written:
                eng.upload_quota_settle(code, reserved, min(written, reserved))
            else:
                eng.upload_quota_release(code, reserved)
            if isinstance(exc, OSError):
                E.log(f"上传写盘失败：{exc}")
                return err(500, "服务器保存失败（可能是磁盘空间不足），请稍后重试或联系分享者。")
            return err(400, str(exc))
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass
        reply_text = str(fields.get("text") or "").replace("\r\n", "\n").replace("\r", "\n").strip()
        if len(reply_text) > E.REPLY_MAX_CHARS:
            eng.upload_quota_release(code, reserved)
            return err(400, f"文字回复太长了（最多 {E.REPLY_MAX_CHARS} 字）。")
        if not saved and not reply_text:
            eng.upload_quota_release(code, reserved)
            return err(400, "请填写文字回复或选择文件。")
        total_saved = 0
        for fname in saved:
            try:
                total_saved += (dest / fname).stat().st_size
            except OSError:
                pass
        record_name = ""
        if reply_text:
            try:
                appended = eng.append_reply_text(folder, reply_text, when=recv_start)
                record_name = E.REPLY_LOG_NAME
                total_saved += appended
            except OSError as exc:
                E.log(f"文字回复记录写入失败：{exc}")
                eng.upload_quota_settle(code, reserved,
                                        min(total_saved, reserved) if total_saved else 0)
                if saved:
                    eng.record_upload(ip, code, saved, folder, when=recv_start)
                return err(500, "文字回复保存失败（可能是磁盘空间不足）；上传的文件已保留，请稍后重试文字。")
        eng.upload_quota_settle(code, reserved, total_saved or length)
        eng.record_upload(ip, code, saved, folder, text=reply_text,
                          record_file=record_name, when=recv_start)
        E.log(f"收到访客发送：文字 {len(reply_text)} 字，文件 {'、'.join(saved) or '无'}")
        if ajax:
            return JSONResponse({"ok": True, "files": saved, "text": reply_text},
                                headers={"Cache-Control": "no-store"})
        lis = "".join("<li>%s</li>" % __import__("html").escape(s) for s in saved)
        if saved and reply_text:
            summary = f"已发送文字回复和 {len(saved)} 个文件"
        elif saved:
            summary = f"收到 {len(saved)} 个文件"
        else:
            summary = "已发送文字回复"
        files_html = (f'<ul style="text-align:left;display:inline-block;margin:10px 0 0">{lis}</ul>'
                      if saved else "")
        back = "/?k=" + quote(code)
        body = (f'<h1>发送成功</h1>'
                f'<div class="card"><div class="empty">'
                f'<b>{summary}</b>{files_html}'
                f'<div style="margin-top:14px"><a class="btn" href="{back}">返回文件页</a></div>'
                f'</div></div>')
        doc = E.page("发送成功", body, palette=eng.theme_share,
                     bg_url=eng.background_for("share")[0])
        return HTMLResponse(doc, headers={"Cache-Control": "no-store"})

    # ------------------------------------------------------------ 一起看
    def _revive_member(eng, room, cid, qs, request):
        name = (qs.get("n") or [""])[0]
        hkey = (qs.get("h") or [""])[0]
        if not name and not hkey:
            return
        ip = U.client_ip(eng, request)
        try:
            region = E.ip_region(ip) if ip and ip != "本机" else ""
        except Exception:
            region = ""
        vid = (qs.get("vid") or [""])[0]
        prof = E.load_profile(vid) if E.vid_ok(vid) else {}
        room.join(cid, bool(hkey), hkey, ip, region,
                  eng.cfg.get("owner_name") or "", name, vid, prof)
        E.log("成员 %s 断线后重新登记（%s）" % (cid[:6], E.clean_nick(name) or "房主"))
        eng.kick_watch_notify()

    def _watch_guard(eng, rid, request, mode: str):
        """返回 (room, code, entry, err_response)。mode: page / poll / post。"""
        room = eng.rooms.get(rid)
        if room is None:
            if mode == "poll":
                return None, "", None, JSONResponse({"ok": True, "closed": True, "ver": 0})
            if mode == "post":
                return None, "", None, JSONResponse({"ok": False, "msg": "房间已经结束了"},
                                                    status_code=404)
            return None, "", None, public_error(404, "这个房间已经结束了，或者房间号不对。",
                                                target="party")
        code = U.code_of(request)
        ok, entry = eng.auth(code)
        if not ok or entry is None:
            if mode == "poll":
                return None, code, None, JSONResponse(
                    {"ok": False, "ver": 0,
                     "msg": "链接已失效（口令过期或被作废），请向分享者索取新链接"}, status_code=403)
            if mode == "post":
                return None, code, None, JSONResponse({"ok": False, "msg": "链接无效或已失效"},
                                                      status_code=403)
            return None, code, None, public_error(403, "链接无效或已失效。请向分享者索取新的链接。",
                                                  target="party")
        if not P.room_owns(room, entry):
            if mode == "poll":
                return None, code, None, JSONResponse(
                    {"ok": False, "ver": 0, "msg": "这条链接不属于这个房间"}, status_code=403)
            if mode == "post":
                return None, code, None, JSONResponse({"ok": False, "msg": "这条链接不属于这个房间"},
                                                      status_code=403)
            return None, code, None, public_error(403, "这条链接不属于这个房间。", target="party")
        return room, code, entry, None

    @app.get("/watch/{rid}")
    def watch_page(rid: str, request: Request):
        eng = ENGINE
        room, code, entry, err = _watch_guard(eng, rid, request, mode="page")
        if err:
            return err
        boot, werr = P.build_watch_boot(eng, room, code, entry,
                                        request.headers.get("user-agent") or "")
        if werr:
            status, msg = werr
            return public_error(status, msg, target="party")
        return U.html_page_response("watch", boot["title"], boot, bg_url=boot["bg_url"])

    @app.get("/watch/{rid}/poll")
    def watch_poll(rid: str, request: Request):
        eng = ENGINE
        room, code, entry, err = _watch_guard(eng, rid, request, mode="poll")
        if err:
            return err
        qs = parse_qs(urlsplit(str(request.url)).query)
        cid = (qs.get("c") or [""])[0]
        try:
            since = int((qs.get("v") or ["0"])[0])
        except (TypeError, ValueError):
            since = 0
        try:
            cv = int((qs.get("cv") or ["0"])[0])
        except (TypeError, ValueError):
            cv = 0
        if cid:
            if not room.touch(cid):
                _revive_member(eng, room, cid, qs, request)
        hold = E.POLL_SLOTS.acquire(False)
        try:
            if hold:
                room.wait_change(since, room.POLL_HOLD, cid)
            body, _ver, _closed = P.room_body(
                eng, room, code, since, cv, cid,
                request.headers.get("user-agent") or "")
            return JSONResponse(body, headers={"Cache-Control": "no-store"})
        finally:
            if hold:
                E.POLL_SLOTS.release()

    @app.get("/watch/{rid}/events")
    def watch_events(rid: str, request: Request):
        eng = ENGINE
        room, code, entry, err = _watch_guard(eng, rid, request, mode="poll")
        if err:
            return err
        qs = parse_qs(urlsplit(str(request.url)).query)
        cid = (qs.get("c") or [""])[0]
        try:
            since = int((qs.get("v") or ["0"])[0])
        except (TypeError, ValueError):
            since = 0
        try:
            cv = int((qs.get("cv") or ["0"])[0])
        except (TypeError, ValueError):
            cv = 0
        if not E.POLL_SLOTS.acquire(False):
            return public_error(503, "现在同时在看的人太多，稍后再试。", target="party")
        ua = request.headers.get("user-agent") or ""

        def gen():
            try:
                deadline = time.time() + E.SSE_MAX_SEC
                last_write = time.time()
                nonlocal since, cv
                while time.time() < deadline:
                    if cid:
                        if not room.touch(cid):
                            _revive_member(eng, room, cid, qs, request)
                    body, ver, closed = P.room_body(eng, room, code, since, cv, cid, ua)
                    if body.get("chat"):
                        cv = body["cver"]
                    if ver != since or closed or body.get("chat") or body.get("voice"):
                        since = ver
                        yield "data: " + json.dumps(body, ensure_ascii=False) + "\n\n"
                        last_write = time.time()
                    if closed:
                        break
                    room.wait_change(ver, 12, cid)
                    if time.time() - last_write > 12:
                        yield ": ping\n\n"
                        last_write = time.time()
            except Exception as exc:
                if not E.client_gone(exc):
                    E.log("状态推送（SSE）异常：%s" % exc)
            finally:
                E.POLL_SLOTS.release()

        return StreamingResponse(
            gen(), media_type="text/event-stream; charset=utf-8",
            headers={"Cache-Control": "no-cache, no-store", "X-Accel-Buffering": "no"})

    @app.post("/watch/{rid}/{action}")
    async def watch_post(rid: str, action: str, request: Request):
        eng = ENGINE
        room, code, entry, err = _watch_guard(eng, rid, request, mode="post")
        if err:
            return err
        raw = await request.body()
        try:
            d = json.loads(raw or b"{}")
            if not isinstance(d, dict):
                d = {}
        except Exception:
            d = {}

        def js(obj, code=200):
            return JSONResponse(obj, status_code=code, headers={"Cache-Control": "no-store"})

        if action == "join":
            _wish = str(d.get("c") or "").strip()
            _vid = str(d.get("vid") or "").strip()
            _reuse = bool(8 <= len(_wish) <= 32 and E.vid_ok(_vid)
                          and room.member_vid(_wish) == _vid)
            cid = _wish if _reuse else secrets.token_urlsafe(8)
            ip = U.client_ip(eng, request)
            try:
                region = E.ip_region(ip) if ip and ip != "本机" else ""
            except Exception:
                region = ""
            _prof = E.load_profile(_vid) if E.vid_ok(_vid) else {}
            if E.vid_ok(_vid) and not (_prof or {}).get("name"):
                _nm = E.clean_nick(str(d.get("name") or ""))
                if _nm:
                    _p2 = E.save_profile(_vid, {"name": _nm})
                    if _p2:
                        _prof = _p2
            host, name, sec = room.join(cid, True, str(d.get("h") or ""), ip, region,
                                        eng.cfg.get("owner_name") or "",
                                        str(d.get("name") or ""), _vid, _prof)
            eng.kick_watch_notify()
            ua = request.headers.get("user-agent") or ""
            return js({"ok": True, "cid": cid, "host": host, "sec": sec,
                       "name": name, "vid": _vid if E.vid_ok(_vid) else "",
                       "color": E.profile_color(_prof, _vid) if E.vid_ok(_vid) else "",
                       "avatar": (E.owner_avatar_url() or E.avatar_url(_vid))
                                 if host else E.avatar_url(_vid),
                       "state": P._room_state(eng, room, code, ua)})
        if action == "ctl":
            if not room.check_sec(str(d.get("c") or ""), d.get("s")):
                return js({"ok": False, "msg": "身份校验失败，刷新页面再试"}, 403)
            hk = str(d.get("h") or "")
            is_host = bool(hk and E.host_key_match(hk, room.host_key))
            op = str(d.get("op") or "")
            note = ""
            if op == "seek" and is_host:
                _rok, _why = True, "no_need"
                try:
                    _rok, _why = eng.rebuild_for_seek(room, float(d.get("t")), code)
                except (TypeError, ValueError):
                    _rok, _why = True, "no_need"
                except Exception as exc:
                    E.log("拖动重建异常：%s" % exc)
                    _rok, _why = False, "failed"
                if not _rok:
                    _note = {"throttled": "刚刚定位过，稍等一下再拖",
                             "no_capacity": "现在同时在播的人太多，这一下先不重建，稍后再拖",
                             "fallback": "重新转码失败，已经退回到原来的位置",
                             "failed": "转码出错了，刷新页面重试"}.get(_why, "这一下没拖动，稍后再试")
                    ua = request.headers.get("user-agent") or ""
                    return js({"ok": False, "msg": _note, "note": _note, "ver": room.ver,
                               "state": P._room_state(eng, room, code, ua)})
            ok2, msg = room.control(str(d.get("c") or ""), is_host, op, d.get("t"), d.get("rate"))
            if ok2 and op in ("play", "pause", "seek", "rate"):
                eng.kick_watch_notify()
            ua = request.headers.get("user-agent") or ""
            return js({"ok": ok2, "msg": msg, "note": note, "ver": room.ver,
                       "state": P._room_state(eng, room, code, ua)})
        if action == "ep":
            hk = str(d.get("h") or "")
            if not (hk and E.host_key_match(hk, room.host_key)):
                return js({"ok": False, "msg": "只有房主能换集"}, 403)
            try:
                idx = int(d.get("i"))
            except (TypeError, ValueError):
                return js({"ok": False, "msg": "集数不对"}, 400)
            ok2, msg = await run_in_threadpool(lambda: eng.room_set_episode(room, idx))
            ua = request.headers.get("user-agent") or ""
            return js({"ok": ok2, "msg": msg, "ver": room.ver,
                       "state": P._room_state(eng, room, code, ua) if ok2 else None})
        if action == "leave":
            _c = str(d.get("c") or "")
            if not room.check_sec(_c, d.get("s")):
                return js({"ok": False, "msg": "身份校验失败"}, 403)
            room.leave(_c)
            eng.kick_watch_notify()
            return js({"ok": True})
        if action == "nick":
            _c = str(d.get("c") or "")
            if not room.check_sec(_c, d.get("s")):
                return js({"ok": False, "msg": "身份校验失败，刷新页面再试"}, 403)
            ok2 = room.rename_member(_c, str(d.get("name") or ""))
            return js({"ok": ok2, "msg": "" if ok2 else "没找到这个成员"})
        if action == "voice":
            cid = str(d.get("c") or "").strip()
            op = str(d.get("op") or "")
            if not room.has_member(cid):
                return js({"ok": False, "msg": "不在房间里"}, 403)
            if not room.check_sec(cid, d.get("s")):
                return js({"ok": False, "msg": "身份校验失败，刷新页面再试"}, 403)
            if op == "join":
                room.voice_on(cid)
                return js({"ok": True, "peers": room.voice_peers(cid)})
            if op == "leave":
                room.voice_off(cid)
                return js({"ok": True})
            if op == "level":
                room.set_speaking(cid, bool(d.get("on")))
                return js({"ok": True})
            if op == "av":
                room.set_av(cid, d.get("mic"), d.get("spk"))
                return js({"ok": True})
            if op == "signal":
                kind = str(d.get("kind") or "")
                if kind not in ("offer", "answer", "cand"):
                    return js({"ok": False, "msg": "未知信令"}, 400)
                sent = room.push_voice(str(d.get("to") or ""),
                                       {"from": cid, "kind": kind, "data": d.get("data")})
                return js({"ok": sent, "msg": "" if sent else "对方已经离开"})
            return js({"ok": False, "msg": "未知操作"}, 404)
        return js({"ok": False, "msg": "未知操作"}, 404)

    # ------------------------------------------------------------ 兜底 404
    @app.api_route("/{rest:path}", methods=["GET", "POST", "HEAD"])
    def fallback(rest: str, request: Request):
        if request.method == "POST":
            return public_error(404, "未知操作。", json_msg=(
                (request.headers.get("x-zerolfs-ajax") or "") == "1"))
        return public_error(404, "页面不存在。")

    return app
