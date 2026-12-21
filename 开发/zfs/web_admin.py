# -*- coding: utf-8 -*-
"""控制台侧 FastAPI 应用（只监听 127.0.0.1:<admin_port>）。

所有 /api/* 只认 X-Token 头（常量时间比较）并校验 Host；页面由 Vue 3 前端提供，
口令通过页面内 <script type="application/json"> 引导块下发，不再拼进内联脚本。
"""
import base64
import json
import os
import re
import secrets
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from starlette.concurrency import run_in_threadpool

import zerolfs as E
from . import util as U
from . import transcode_api

ENGINE = None          # 由 zfs.server 在启动时注入 engine.App
TOKEN = ""
_LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")


def _host_ok(request: Request) -> bool:
    host = (request.headers.get("host") or "").strip()
    if host.startswith("["):
        host = host[1:host.index("]")] if "]" in host else host[1:]
    else:
        host = host.split(":", 1)[0]
        if "@" in host or "/" in host or "\\" in host:
            return False
    return host.lower() in _LOCAL_HOSTS


def _token_ok(request: Request) -> bool:
    got = request.headers.get("x-token") or ""
    try:
        return bool(TOKEN) and secrets.compare_digest(got, TOKEN)
    except (TypeError, ValueError):
        return False


def _json(obj, code: int = 200) -> JSONResponse:
    return JSONResponse(obj, status_code=code, headers={"Cache-Control": "no-store"})


_WIN_KNOWN_FOLDERS = (
    ("桌面", "{B4BFCC3A-DB2C-424C-B029-7FE99A87C641}", "Desktop"),
    ("文档", "{FDD39AD0-238F-46AF-ADB4-6C85480369C7}", "Documents"),
    ("下载", "{374DE290-123F-4565-9164-39C4925E467B}", "Downloads"),
    ("视频", "{18989B1D-99B5-455B-841C-AB7C74E4DDFC}", "Videos"),
    ("图片", "{33E28130-4E1E-4676-835A-98395C3BC3BB}", "Pictures"),
    ("音乐", "{4BD8D571-6D19-48D3-BE97-422220080E43}", "Music"),
)


def _win_known_folder_path(guid: str) -> str:
    """Windows 已知文件夹的真实路径（处理了「桌面/文档/视频」被挪到别的盘的情况）。"""
    try:
        import ctypes
        import uuid
        from ctypes import wintypes

        class _GUID(ctypes.Structure):
            _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                        ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]

        g = _GUID.from_buffer_copy(uuid.UUID(guid).bytes_le)
        shell32 = ctypes.windll.shell32
        ole32 = ctypes.windll.ole32
        shell32.SHGetKnownFolderPath.argtypes = [
            ctypes.POINTER(_GUID), wintypes.DWORD, wintypes.HANDLE,
            ctypes.POINTER(ctypes.c_void_p)]
        shell32.SHGetKnownFolderPath.restype = ctypes.c_long
        ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
        ole32.CoTaskMemFree.restype = None
        out = ctypes.c_void_p()
        hr = shell32.SHGetKnownFolderPath(ctypes.byref(g), 0, None, ctypes.byref(out))
        if hr != 0 or not out.value:
            return ""
        try:
            return ctypes.wstring_at(out.value)
        finally:
            ole32.CoTaskMemFree(out)
    except Exception:
        return ""


def _quick_places():
    """页内选择器的快捷位置：桌面 / 文档 / 下载 / 视频 / 图片 / 音乐。"""
    out = []
    seen = set()
    try:
        home = Path.home()
    except Exception:
        home = None
    for name, guid, fallback in _WIN_KNOWN_FOLDERS:
        p = _win_known_folder_path(guid) if os.name == "nt" else ""
        if not p and home is not None:
            try:
                p = str(home / fallback)
            except Exception:
                p = ""
        if not p:
            continue
        try:
            rp = Path(p)
            if not rp.is_dir():
                continue
            key = os.path.normcase(str(rp))
            if key in seen:
                continue
            seen.add(key)
            out.append({"name": name, "path": str(rp)})
        except OSError:
            continue
    return out


async def _body(request: Request, limit: int = 1024 * 1024) -> dict:
    try:
        n = int(request.headers.get("content-length") or 0)
    except (TypeError, ValueError):
        n = 0
    if n > limit:
        return {}
    raw = await request.body()
    if not raw:
        return {}
    try:
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def create_admin_app(engine=None, token: str = "") -> FastAPI:
    global ENGINE, TOKEN
    if engine is not None:
        ENGINE = engine
    if token:
        TOKEN = token

    app = FastAPI(title="ZerolFS Admin", docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def _guard(request: Request, call_next):
        if not _host_ok(request):
            return _json({"ok": False, "msg": "forbidden"}, 403)
        path = request.url.path
        if path.startswith("/api/") and not _token_ok(request):
            if path == "/api/shutdown":
                try:
                    E.log("拒绝了一次 /api/shutdown（口令不对，来源 %s，UA=%s）"
                          % ((request.client.host if request.client else "?"),
                             request.headers.get("user-agent") or "-"))
                except Exception:
                    pass
            resp = _json({"ok": False, "msg": "forbidden"}, 403)
        else:
            resp = await call_next(request)
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: blob:; media-src 'self' blob:; connect-src 'self'; "
            "font-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        )
        if request.url.scheme == "https":
            resp.headers["Strict-Transport-Security"] = "max-age=15552000"
        return resp

    # ------------------------------------------------------------ 页面与静态内容
    @app.get("/favicon.ico")
    def favicon():
        return Response(status_code=204)

    @app.get("/assets/{rest:path}")
    def admin_assets(rest: str):
        base = (U.web_dist_dir() / "assets").resolve()
        try:
            p = (base / rest).resolve()
        except OSError:
            return Response(status_code=404)
        if base not in p.parents or not p.is_file():
            return Response(status_code=404)
        return FileResponse(str(p), headers={
            "Cache-Control": "public, max-age=31536000, immutable"})

    @app.get("/")
    def console_page():
        boot = {"token": TOKEN, "version": U.APP_VERSION}
        bg = ENGINE.background_for("main")[0]
        doc = U.inject_page("admin", "ZerolFS 控制台", boot, bg_url=bg)
        if not doc:
            return HTMLResponse(
                "<!DOCTYPE html><meta charset=\"utf-8\"><title>ZerolFS 控制台</title>"
                "<body style=\"font-family:system-ui;padding:24px\"><h2>控制台前端尚未构建</h2>"
                "<p>缺少 web_dist/admin.html，请先构建 开发\\web。</p></body>",
                status_code=503)
        return HTMLResponse(doc, headers={"Cache-Control": "no-store", "X-Zerolfs": "1"})

    @app.get("/transcode")
    def transcode_page():
        """视频转码工具页面（应用内窗口 / 窗体入口由桌面壳打开，也可本机浏览器直开）。"""
        boot = {"token": TOKEN, "version": U.APP_VERSION}
        doc = U.inject_page("transcode", "视频转码工具", boot)
        if not doc:
            return HTMLResponse(
                "<!DOCTYPE html><meta charset=\"utf-8\"><title>视频转码工具</title>"
                "<body style=\"font-family:system-ui;padding:24px\"><h2>转码前端尚未构建</h2>"
                "<p>缺少 web_dist/transcode.html，请先构建 开发\\web。</p></body>",
                status_code=503)
        return HTMLResponse(doc, headers={"Cache-Control": "no-store"})

    @app.get("/theme.css")
    def theme_css():
        eng = ENGINE
        bg = eng.background_for("main")[0]
        css = E.theme_css(eng.theme, glass=bool(bg))
        if bg:
            css += E.bg_rule_css(eng.theme, bg)
        return Response(css, media_type="text/css; charset=utf-8",
                        headers={"Cache-Control": "no-store"})

    @app.get("/bg/{target}")
    def serve_bg(target: str):
        if target not in ("main", "share", "party"):
            return _json({"ok": False, "msg": "not found"}, 404)
        _url, p = ENGINE.background_for(target)
        if not p:
            return _json({"ok": False, "msg": "not found"}, 404)
        try:
            data = p.read_bytes()
        except OSError:
            return _json({"ok": False, "msg": "not found"}, 404)
        ctype = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
                 ".webp": "image/webp", ".gif": "image/gif"}.get(
                     p.suffix.lower(), "application/octet-stream")
        return Response(data, media_type=ctype,
                        headers={"Cache-Control": "public, max-age=86400"})

    # ------------------------------------------------------------ GET 接口
    @app.get("/api/state")
    def api_state():
        try:
            return _json(ENGINE.state())
        except Exception as exc:
            E.log(f"/api/state 生成失败：{exc}")
            return _json({"ok": False, "msg": "状态读取失败，详情见 logs\\zerolfs.log"})

    @app.get("/api/room/videos")
    def api_room_videos():
        return _json({"ok": True, "items": ENGINE.room_videos()})

    @app.get("/api/media/precache/list")
    def api_precache_list():
        res = ENGINE.precache_list()
        res["ok"] = True
        return _json(res)

    @app.get("/api/browse")
    def api_browse(path: str = ""):
        items, msg = ENGINE.browse_dir(path)
        return _json({"ok": not msg, "msg": msg, "items": items or []})

    @app.get("/api/fs/list")
    async def api_fs_list(path: str = ""):
        """控制台页内目录浏览：给「添加文件夹/添加文件」用（仅本机控制台端口 + X-Token）。"""
        def work():
            roots = []
            if os.name == "nt":
                for ch in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
                    rp = Path(ch + ":\\")
                    try:
                        if rp.exists():
                            roots.append({"name": ch + ":\\", "path": str(rp)})
                    except OSError:
                        pass
            else:
                roots.append({"name": "/", "path": "/"})
            places = _quick_places()
            raw = str(path or "").strip()
            # 资源管理器「复制文件地址」会带一对引号，顺手去掉
            if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
                raw = raw[1:-1].strip()
            cur = None
            target_file = ""
            miss = False
            if raw:
                try:
                    p = Path(raw).expanduser()
                    if p.is_dir():
                        cur = p.resolve()
                    elif p.is_file():
                        rp = p.resolve()
                        cur = rp.parent
                        target_file = str(rp)
                    else:
                        miss = True
                except (OSError, ValueError):
                    miss = True
            if miss:
                return {"ok": False, "msg": "找不到这个路径：" + raw, "path": "",
                        "parent": "", "roots": roots, "places": places,
                        "items": [], "file": ""}
            if cur is None:
                try:
                    home = Path.home()
                    if home.is_dir():
                        cur = home.resolve()
                except Exception:
                    cur = None
            if cur is None:
                try:
                    cur = Path(roots[0]["path"]).resolve() if roots else Path(APP_ROOT).resolve()
                except Exception:
                    cur = Path(".")
            items = []
            err = ""
            try:
                with os.scandir(cur) as sc:
                    for e in sc:
                        try:
                            is_dir = e.is_dir()
                        except OSError:
                            continue
                        size = 0
                        if not is_dir:
                            try:
                                size = e.stat().st_size
                            except OSError:
                                pass
                        items.append({"name": e.name, "path": e.path,
                                      "is_dir": is_dir, "size": size})
            except OSError as exc:
                err = "无法读取这个文件夹：" + str(exc)
            items.sort(key=lambda x: (not x["is_dir"], E.natural_key(x["name"])))
            picked = ""
            if target_file:
                want = os.path.normcase(target_file)
                for it in items:
                    if not it["is_dir"] and os.path.normcase(it["path"]) == want:
                        picked = it["path"]
                        break
                if not picked:
                    picked = target_file
            parent = ""
            try:
                par = cur.parent
                if str(par) != str(cur):
                    parent = str(par)
            except OSError:
                pass
            return {"ok": not err, "msg": err, "path": str(cur), "parent": parent,
                    "roots": roots, "places": places, "items": items, "file": picked}
        return _json(await run_in_threadpool(work))

    @app.get("/api/thumb")
    def api_thumb(path: str = ""):
        p = ENGINE.verified_console_path(path)
        if p is None or not p.is_file():
            return _json({"ok": False, "msg": "文件不存在。"}, 404)
        data = E.make_thumb(p)
        if data is None:
            return _json({"ok": False, "msg": "缩略图生成失败。"}, 404)
        return Response(data, media_type="image/jpeg",
                        headers={"Cache-Control": "private, max-age=60"})

    @app.get("/api/file")
    def api_file(path: str = ""):
        p = ENGINE.verified_console_path(path)
        if p is None or not p.is_file():
            return _json({"ok": False, "msg": "文件不存在。"}, 404)
        mime = E.preview_mime(p) or "application/octet-stream"
        try:
            fh = open(p, "rb")
            fh.close()
        except OSError:
            return _json({"ok": False, "msg": "文件无法读取。"}, 404)
        return FileResponse(
            str(p), media_type=mime,
            headers={
                "Content-Disposition": "inline; filename*=UTF-8''" + quote(p.name),
                "Cache-Control": "no-store",
            })

    # ------------------------------------------------------------ POST 接口
    @app.post("/api/media/tracks")
    async def api_media_tracks(request: Request):
        d = await _body(request)
        eng = ENGINE

        def work():
            p = eng.verified_console_path(str(d.get("path") or ""))
            if p is None:
                return {"ok": False, "msg": "文件不存在，或不在分享范围内"}
            if p.is_dir():
                pl = eng.folder_playlist(p)
                if not pl:
                    return {"ok": False, "msg": "这个文件夹里没有可以播放的视频"}
                p = pl[0]
                note = "按第一集读取（整季通常是同一套音轨/字幕）"
            else:
                note = ""
            if p.suffix.lower() not in E.VIDEO_EXT:
                return {"ok": False, "msg": "只有视频文件可以配置"}
            tr = eng._probe_tracks(p)
            if not tr:
                return {"ok": False, "msg": "读不出这个文件的音轨信息（ffprobe 失败）"}
            info = eng._probe(p) or {}
            return {"ok": True, "file": p.name, "note": note,
                    "audio": tr.get("audio") or [],
                    "subs": tr.get("subs") or [],
                    "duration": info.get("duration") or 0,
                    "auto_sub": info.get("sub_index")}
        return _json(await run_in_threadpool(work))

    @app.post("/api/media/precache")
    async def api_precache(request: Request):
        d = await _body(request)
        ok, msg, job = await run_in_threadpool(
            lambda: ENGINE.precache_start(str(d.get("path") or ""),
                                         d.get("audio_index"), d.get("sub_index")))
        return _json({"ok": ok, "msg": msg, "job": job})

    @app.post("/api/media/precache/cancel")
    async def api_precache_cancel(request: Request):
        d = await _body(request)
        ok, msg = await run_in_threadpool(
            lambda: ENGINE.precache_cancel(str(d.get("path") or ""),
                                          d.get("audio_index"), d.get("sub_index")))
        return _json({"ok": ok, "msg": msg})

    @app.post("/api/media/precache/status")
    async def api_precache_status(request: Request):
        d = await _body(request)
        job = await run_in_threadpool(
            lambda: ENGINE.precache_status(str(d.get("path") or ""),
                                          d.get("audio_index"), d.get("sub_index")))
        return _json({"ok": True, "job": job})

    @app.post("/api/media/precache/delete")
    async def api_precache_delete(request: Request):
        d = await _body(request)
        ok, msg = await run_in_threadpool(
            lambda: ENGINE.precache_delete(str(d.get("rel") or "")))
        return _json({"ok": ok, "msg": msg})

    @app.post("/api/room/create")
    async def api_room_create(request: Request):
        d = await _body(request)
        room, err = await run_in_threadpool(
            lambda: ENGINE.room_create(str(d.get("path") or ""),
                                      d.get("ttl_min") or 360,
                                      str(d.get("title") or ""),
                                      d.get("audio_index"), d.get("sub_index")))
        if err:
            return _json({"ok": False, "msg": err})
        return _json({"ok": True, "room": ENGINE.room_snapshot()})

    @app.post("/api/room/stop")
    async def api_room_stop(request: Request):
        await _body(request)
        ok, msg = await run_in_threadpool(ENGINE.room_stop)
        return _json({"ok": ok, "msg": msg})

    @app.post("/api/room/rename")
    async def api_room_rename(request: Request):
        d = await _body(request)
        ok, msg = await run_in_threadpool(
            lambda: ENGINE.room_rename(str(d.get("title") or "")))
        return _json({"ok": ok, "msg": msg, "room": ENGINE.room_snapshot()})

    @app.post("/api/owner")
    async def api_owner(request: Request):
        d = await _body(request)
        if "name" not in d:
            return _json({"ok": False, "msg": "缺少 name 字段"}, 400)
        name = str(d.get("name") or "").strip()[:30]
        ENGINE.cfg["owner_name"] = name
        try:
            await run_in_threadpool(ENGINE.save_config)
        except Exception as exc:
            return _json({"ok": False, "msg": "配置没存上：%s" % exc}, 500)
        E.log(f"站长署名：{name or '（空）'}")
        return _json({"ok": True, "name": name})

    @app.get("/api/notify-watch")
    async def api_notify_watch_get():
        return _json(ENGINE.watch_notify_config())

    @app.post("/api/notify-watch")
    async def api_notify_watch(request: Request):
        d = await _body(request)
        ok, msg = await run_in_threadpool(lambda: ENGINE.set_watch_notify(bool(d.get("on"))))
        return _json({"ok": ok, "msg": msg,
                      "on": bool(ENGINE.watch_notify.enabled),
                      "configured": bool(ENGINE.watch_notify.configured)})

    @app.post("/api/notify-watch/config")
    async def api_notify_watch_config(request: Request):
        d = await _body(request)
        ok, msg = await run_in_threadpool(lambda: ENGINE.set_watch_notify_config(d))
        return _json({"ok": ok, "msg": msg,
                      "configured": bool(ENGINE.watch_notify.configured),
                      "enabled": bool(ENGINE.watch_notify.enabled)})

    @app.post("/api/set-dualstack")
    async def api_set_dualstack(request: Request):
        body = await _body(request)
        on = bool(body.get("on"))
        ENGINE.cfg["dual_stack"] = on
        try:
            await run_in_threadpool(ENGINE.save_config)
        except Exception as exc:
            return _json({"ok": False, "msg": "配置没存上：%s" % exc}, 500)
        try:
            def toggle():
                if on:
                    ENGINE.natter.on_outer = ENGINE._mirror
                    ENGINE._mirror(ENGINE._cur_outer_port())
                else:
                    ENGINE.natter.on_outer = None
                    ENGINE._mirror(0)
            toggle()
        except Exception as exc:
            return _json({"ok": False, "msg": "切换失败：%s" % exc}, 500)
        E.log(f"双栈开关：{'开' if on else '关'}")
        return _json({"ok": True, "on": on})

    @app.post("/api/set-domain")
    async def api_set_domain(request: Request):
        body = await _body(request)
        host = str(body.get("host") or "").strip()
        if host:
            host = re.sub(r"^https?://", "", host, flags=re.I).split("/")[0].split(":")[0]
            host = host.rstrip(".")
            if not re.fullmatch(r"(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}", host):
                return _json({"ok": False, "msg": "域名格式不对，像 example.com 这样填"}, 400)
        ENGINE.cfg["public_host"] = host
        try:
            await run_in_threadpool(ENGINE.save_config)
        except Exception as exc:
            return _json({"ok": False, "msg": "配置没存上：%s" % exc}, 500)
        E.log(f"公网域名已设为 {host or '（清空，改用 IP 链接）'}")
        return _json({"ok": True, "host": host})

    @app.post("/api/theme")
    async def api_theme(request: Request):
        body = await _body(request)
        eng = ENGINE
        target = str(body.get("target") or "main")
        attr, key = {"main": ("theme", "theme"),
                     "share": ("theme_share", "theme_share"),
                     "party": ("theme_party", "theme_party")}.get(target, (None, None))
        if not attr:
            return _json({"ok": False, "msg": "target 不对"}, 400)
        if target != "main" and body.get("follow"):
            with eng._cfg_lock:
                eng.cfg.pop(key, None)
                setattr(eng, attr, E.normalize_theme(eng.cfg.get("theme")))
                saved = eng.save_config()
            if not saved:
                return _json({"ok": False, "msg": "配色没存上（config.json 可能只读或被占用）"})
            E.log("配色方案：%s 改为跟随控制台" % target)
            return _json({"ok": True, "follow": True, "theme": getattr(eng, attr)})
        cur = getattr(eng, attr)
        if body.get("reset"):
            theme = dict(E.THEME_DEFAULTS)
        else:
            merged = dict(cur)
            got = False
            for ck in E.THEME_DEFAULTS:
                v = body.get(ck)
                if isinstance(v, str) and E._HEX_RE.match(v.strip()):
                    merged[ck] = v
                    got = True
            if not got:
                return _json({"ok": False, "msg": "没有可保存的颜色"}, 400)
            theme = E.normalize_theme(merged)
        with eng._cfg_lock:
            setattr(eng, attr, theme)
            eng.cfg[key] = dict(theme)
            saved = eng.save_config()
        if not saved:
            return _json({"ok": False, "msg": "配色没存上（config.json 可能只读或被占用）"})
        E.log("配色方案（%s）已更新：" % target + " ".join(
            "%s=%s" % (k, theme[k]) for k in E.THEME_DEFAULTS))
        return _json({"ok": True, "theme": theme, "target": target})

    @app.post("/api/theme/preset")
    async def api_theme_preset(request: Request):
        body = await _body(request)
        eng = ENGINE
        action = str(body.get("action") or "save")
        name = str(body.get("name") or "").strip()[:20]
        if not name:
            return _json({"ok": False, "msg": "预设名称不能为空"}, 400)
        if action not in ("save", "delete"):
            return _json({"ok": False, "msg": "action 不对"}, 400)
        with eng._cfg_lock:
            presets = [dict(p) for p in (eng.cfg.get("theme_presets") or [])
                       if isinstance(p, dict) and p.get("name")]
            presets = [p for p in presets if p.get("name") != name]
            if action == "save":
                if len(presets) >= 30:
                    return _json({"ok": False, "msg": "预设最多 30 套，先删几套"}, 400)
                presets.append({"name": name, "theme": E.normalize_theme(body.get("theme"))})
            eng.cfg["theme_presets"] = presets
            saved = eng.save_config()
        if not saved:
            return _json({"ok": False, "msg": "预设没存上"}, 500)
        E.log("配色预设（%s）已%s" % (name, "保存" if action == "save" else "删除"))
        return _json({"ok": True, "presets": [
            {"name": p["name"], "theme": dict(p["theme"])} for p in presets]})

    @app.post("/api/background")
    async def api_background(request: Request):
        body = await _body(request, limit=12 * 1024 * 1024)
        eng = ENGINE
        target = str(body.get("target") or "")
        if target not in ("main", "share", "party"):
            return _json({"ok": False, "msg": "target 不对"}, 400)
        bg_dir = E.DATA_DIR / "bg"
        if body.get("clear"):
            try:
                bg_dir.mkdir(parents=True, exist_ok=True)
                for old in bg_dir.glob(target + ".*"):
                    old.unlink(missing_ok=True)
            except OSError:
                pass
            with eng._cfg_lock:
                eng.cfg.setdefault("background", {})[target] = ""
                saved = eng.save_config()
            if not saved:
                return _json({"ok": False, "msg": "配置没存上"}, 500)
            E.log("背景图（%s）已清除" % target)
            return _json({"ok": True, "url": ""})
        data = str(body.get("data") or "")
        if not data:
            return _json({"ok": False, "msg": "没有收到图片"}, 400)
        if len(data) > 12 * 1024 * 1024:
            return _json({"ok": False, "msg": "图片太大（上限 8MB）"}, 400)
        try:
            raw = base64.b64decode(data, validate=False)
        except Exception:
            return _json({"ok": False, "msg": "图片数据损坏"}, 400)
        if len(raw) > 8 * 1024 * 1024:
            return _json({"ok": False, "msg": "图片太大（上限 8MB）"}, 400)
        ext = ""
        if raw[:3] == b"\xff\xd8\xff":
            ext = "jpg"
        elif raw[:8] == b"\x89PNG\r\n\x1a\n":
            ext = "png"
        elif raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
            ext = "webp"
        elif raw[:6] in (b"GIF87a", b"GIF89a"):
            ext = "gif"
        if not ext:
            return _json({"ok": False, "msg": "只支持 JPG / PNG / WebP / GIF"}, 400)
        name = "%s.%s" % (target, ext)
        try:
            bg_dir.mkdir(parents=True, exist_ok=True)
            for old in bg_dir.glob(target + ".*"):
                if old.name != name:
                    old.unlink(missing_ok=True)
            (bg_dir / name).write_bytes(raw)
        except OSError as exc:
            return _json({"ok": False, "msg": "图片没存上：%s" % exc}, 500)
        with eng._cfg_lock:
            eng.cfg.setdefault("background", {})[target] = name
            saved = eng.save_config()
        if not saved:
            return _json({"ok": False, "msg": "配置没存上"}, 500)
        E.log("背景图（%s）已更新：%s，%d KB" % (target, name, len(raw) // 1024))
        return _json({"ok": True, "url": eng.background_for(target)[0]})

    @app.post("/api/open-share")
    async def api_open_share(request: Request):
        await _body(request)
        try:
            if os.name == "nt":
                os.startfile(str(ENGINE.root))
            else:
                subprocess.Popen(["xdg-open", str(ENGINE.root)])
            return _json({"ok": True})
        except Exception as exc:
            return _json({"ok": False, "msg": str(exc)})

    @app.post("/api/natter/start")
    async def api_natter_start(request: Request):
        await _body(request)
        ok, msg = await run_in_threadpool(ENGINE.natter.start)
        return _json({"ok": ok, "msg": msg})

    @app.post("/api/natter/stop")
    async def api_natter_stop(request: Request):
        await _body(request)
        ok, msg = await run_in_threadpool(ENGINE.natter.stop)
        return _json({"ok": ok, "msg": msg})

    @app.post("/api/natter/upnp")
    async def api_natter_upnp(request: Request):
        d = await _body(request)
        if "on" not in d:
            return _json({"ok": False, "msg": "缺少 on 字段"}, 400)
        ok, msg = await run_in_threadpool(lambda: ENGINE.set_upnp(E.as_bool(d.get("on"))))
        restarted = False
        if ok and ENGINE.natter.running():
            rok, rmsg = await run_in_threadpool(ENGINE.natter.restart)
            restarted = rok
            if not rok:
                ok = False
                msg = f"设置已保存，但 ZerolSTUN 重启失败：{rmsg}"
        return _json({"ok": ok, "msg": msg, "restarted": restarted,
                      "note": "ZerolSTUN 已重启使设置生效" if restarted else ""})

    @app.post("/api/natter/autostart")
    async def api_natter_autostart(request: Request):
        d = await _body(request)
        if "on" not in d:
            return _json({"ok": False, "msg": "缺少 on 字段"}, 400)
        ok, msg = await run_in_threadpool(lambda: ENGINE.set_autostart(E.as_bool(d.get("on"))))
        return _json({"ok": ok, "msg": msg, "note": "下次启动生效，本次 ZerolSTUN 不受影响"})

    @app.post("/api/tokens/create")
    async def api_tokens_create(request: Request):
        d = await _body(request)
        eng = ENGINE
        if "scopes" in d and not isinstance(d.get("scopes"), list):
            return _json({"ok": False, "msg": "scopes 必须是数组"}, 400)
        if "play" in d and d.get("play") is not None and not isinstance(d.get("play"), list):
            return _json({"ok": False, "msg": "play 必须是数组或 null"}, 400)
        code_raw = str(d.get("code") or "")
        code_norm = re.sub(r"[^\w\-]", "", code_raw)[:32]
        if code_norm and code_norm == eng.session_code:
            return _json({"ok": False, "msg": "这个口令和 config 里的常驻口令重名，会被它挡住，换一个"})
        try:
            ttl = int(float(d.get("ttl") or 0))
            max_uses = int(float(d.get("max_uses") or 0))
        except (TypeError, ValueError, OverflowError):
            return _json({"ok": False, "msg": "ttl / max_uses 必须是数字"})
        ttl = max(0, min(ttl, 10 * 365 * 86400))
        max_uses = -1 if max_uses < 0 else min(max_uses, 100000)
        scopes = eng.valid_scopes(d.get("scopes") or [])
        play = eng.valid_play(d.get("play"), scopes)
        noplay = eng.compute_noplay(scopes, play)
        item, err = await run_in_threadpool(
            lambda: eng.tokens.create(ttl, max_uses, str(d.get("label") or ""),
                                      str(d.get("code") or ""), scopes,
                                      str(d.get("note") or "").strip()[:300],
                                      noplay=noplay))
        if err:
            return _json({"ok": False, "msg": err})
        E.log(f"生成分享口令 {item['code']}")
        return _json({"ok": True, "item": item, "url": eng.make_url(item["code"])})

    @app.post("/api/share-text")
    async def api_share_text(request: Request):
        d = await _body(request)
        text = ENGINE.share_text(str(d.get("code") or ""), str(d.get("url") or ""))
        return _json({"ok": True, "text": text})

    @app.post("/api/tokens/revoke")
    async def api_tokens_revoke(request: Request):
        d = await _body(request)
        ok = await run_in_threadpool(lambda: ENGINE.tokens.revoke(str(d.get("code") or "")))
        return _json({"ok": ok, "msg": "" if ok else "该口令不存在"})

    @app.post("/api/open-path")
    async def api_open_path(request: Request):
        d = await _body(request)
        ok, msg = await run_in_threadpool(lambda: ENGINE.open_path(str(d.get("path") or "")))
        return _json({"ok": ok, "msg": msg})

    @app.post("/api/uploads/open")
    async def api_uploads_open(request: Request):
        d = await _body(request)
        ok, msg = await run_in_threadpool(lambda: ENGINE.open_upload_location(d.get("time")))
        return _json({"ok": ok, "msg": msg})

    @app.post("/api/tokens/scopes")
    async def api_tokens_scopes(request: Request):
        d = await _body(request)
        eng = ENGINE
        if "scopes" in d and not isinstance(d.get("scopes"), list):
            return _json({"ok": False, "msg": "scopes 必须是数组"}, 400)
        if "play" in d and d.get("play") is not None and not isinstance(d.get("play"), list):
            return _json({"ok": False, "msg": "play 必须是数组或 null"}, 400)
        code = str(d.get("code") or "")
        scopes = eng.valid_scopes(d.get("scopes") or [])
        play = eng.valid_play(d.get("play"), scopes) if "play" in d else None
        noplay = eng.compute_noplay(scopes, play) if play is not None else None
        label = str(d.get("label") or "").strip()[:60] if "label" in d else None
        note = str(d.get("note") or "").strip()[:300] if "note" in d else None
        ok, msg = await run_in_threadpool(
            lambda: eng.tokens.set_scopes(code, scopes, noplay, label, note))
        if ok:
            play_txt = ("未动" if noplay is None
                        else ("全部开启" if not noplay else f"关闭 {noplay}"))
            E.log(f"口令 {code} 更新：权限 {scopes}，在线播放 {play_txt}，"
                  f"备注 {'未动' if label is None else repr(label)}，"
                  f"留言 {'未动' if note is None else '已改'}")
        else:
            E.log(f"口令 {code} 更新被拒绝：{msg}")
        return _json({"ok": ok, "msg": msg})

    @app.post("/api/extra/add")
    async def api_extra_add(request: Request):
        d = await _body(request)
        eng = ENGINE
        mode = str(d.get("mode") or "folder")
        if mode == "file":
            paths_in = d.get("paths")
            if isinstance(paths_in, list) and paths_in:
                paths = [str(x) for x in paths_in if isinstance(x, str) and x.strip()]
                err = None
            else:
                paths, err = await run_in_threadpool(eng.pick_file)
            if err:
                return _json({"ok": False, "msg": err})
            if not paths:
                return _json({"ok": True, "msg": "已取消", "added": 0})
            added, fail = 0, []
            for pth in paths:
                ok, m = await run_in_threadpool(lambda p=pth: eng.add_extra(p))
                if ok:
                    added += 1
                elif m:
                    fail.append(f"{Path(pth).name}：{m}")
            return _json({"ok": True, "added": added,
                          "msg": "" if not fail else "；".join(fail)})
        picked = str(d.get("path") or "").strip()
        if not picked:
            picked, err = await run_in_threadpool(eng.pick_folder)
            if err:
                return _json({"ok": False, "msg": err})
            if not picked:
                return _json({"ok": True, "msg": "已取消"})
        ok, msg = await run_in_threadpool(lambda: eng.add_extra(picked))
        return _json({"ok": ok, "msg": msg, "path": picked})

    @app.post("/api/extra/remove")
    async def api_extra_remove(request: Request):
        d = await _body(request)
        ok, msg = await run_in_threadpool(
            lambda: ENGINE.remove_extra(str(d.get("path") or "")))
        return _json({"ok": ok, "msg": msg})

    @app.post("/api/shutdown")
    async def api_shutdown(request: Request):
        ip = request.client.host if request.client else "-"
        cport = request.client.port if request.client else 0
        if ip.startswith("::ffff:"):
            ip = ip[7:]
        E.log("收到停止指令（来源 %s:%s，UA=%s，Referer=%s）"
              % (ip, cport, request.headers.get("user-agent") or "-",
                 request.headers.get("referer") or "-"))
        try:
            transcode_api.abort_all()
        except Exception:
            pass
        threading.Timer(0.3, ENGINE.shutdown).start()
        return _json({"ok": True})

    transcode_api.register(app)
    return app
