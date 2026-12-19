# -*- coding: utf-8 -*-
"""页面引导数据构建：分享 / 播放 / 一起看。交互与展示交给 Vue 3 前端。

业务判定（权限、隐藏名、租约、转码、房间）沿用核心模块里的方法与口径，
这里只把结果整理成 JSON，不再拼 HTML。
"""
import collections
import html as html_mod
import itertools
import json
import os
import re
import secrets
import threading
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

import zerolfs as E

PathLike = Path


# ================================================================ 通用小工具

def suffix_of(code: str) -> str:
    return ("?k=" + quote(code)) if code else ""


def href_of(kind, alias, child, is_dir, suffix):
    if kind == "extra":
        return f"/x/{quote(alias)}/{quote(child)}" + suffix
    return ("/b/" if is_dir else "/d/") + quote(child) + suffix


def ext_badge(name: str) -> str:
    ext = (os.path.splitext(name)[1].lower().lstrip(".")[:4] or "file").upper()
    return ext


def watch_src_for(app, p, scope, code):
    """按路径 + 权限范围拼原生播放地址（同旧 _watch_src_for）。"""
    p = Path(p)
    scope = scope or ""
    try:
        if scope == "share":
            url = "/d/" + quote(p.relative_to(app.root).as_posix())
        elif scope.startswith("extra:"):
            root = Path(scope[6:])
            rel = p.relative_to(root).as_posix()
            if rel == ".":
                rel = ""
            alias = ""
            for m in app.mounts:
                if m["root"] == root:
                    alias = m["alias"]
                    break
            if not alias:
                return ""
            url = "/x/%s/%s" % (quote(alias), quote(rel))
        else:
            return ""
    except (ValueError, OSError):
        return ""
    return url + (("?k=" + quote(code)) if code else "")


def room_file_ok(entry, target):
    room = (entry or {}).get("room")
    if not room:
        return True
    try:
        rp = Path(room).resolve()
        tp = Path(target).resolve()
    except (OSError, ValueError):
        return False
    if rp.is_dir():
        return tp.suffix.lower() in E.VIDEO_EXT and tp.is_relative_to(rp)
    return tp == rp


def hidden_blocked(app, entry, root, target):
    if not app.hidden_in(root, target):
        return False
    return not ((entry or {}).get("room") and room_file_ok(entry, target))


def room_owns(room, entry):
    if (entry or {}).get("session"):
        return True
    return (entry or {}).get("code") == room.code


def lease_entry(app, path, code, qs):
    """一次性口令扣过次数后的同文件续传/重连身份（同旧 _lease_entry）。"""
    entry = {"code": "", "uses": 0, "expires": 0, "noplay": None}
    _play = bool(qs and (qs.get("play") or [""])[0] in ("1", "true", "yes"))
    if path.startswith("/d/"):
        raw = path[3:]
        if not raw or raw.endswith("/"):
            return None
        target = E.safe_resolve(app.root, raw)
        if target and target.is_file() and not app.hidden_in(app.root, target):
            if _play and app.tokens.lease_valid(code, app.hls_key(target)):
                return {**entry, "scopes": ["share"]}
            if not app.tokens.lease_valid(code, ("file", str(target))):
                return None
            return {**entry, "scopes": ["share"]}
        if target and target.is_dir() and qs and qs.get("zip"):
            if not app.tokens.lease_valid(code, ("zip", str(target))):
                return None
            return {**entry, "scopes": ["share"]}
        return None
    if path.startswith("/x/"):
        rest = path[3:]
        alias, _, raw = rest.partition("/")
        for m in app.mounts:
            if m["alias"] != alias:
                continue
            if m["kind"] == "file":
                target = m["root"]
            else:
                target = E.safe_resolve(m["root"], raw) if raw else None
            if target and target.is_file() and not app.hidden_in(m["root"], target):
                if _play and app.tokens.lease_valid(code, app.hls_key(target)):
                    return {**entry, "scopes": ["extra:" + str(m["root"])]}
                if not app.tokens.lease_valid(code, ("file", str(target))):
                    return None
                return {**entry, "scopes": ["extra:" + str(m["root"])]}
            if target and target.is_dir() and qs and qs.get("zip"):
                if not app.tokens.lease_valid(code, ("zip", str(target))):
                    return None
                return {**entry, "scopes": ["extra:" + str(m["root"])]}
    return None


# ================================================================ 分享页数据

def _list_dir(app, base, rel, kind, alias, code, can_preview, show_all,
              entry, ua, more_href=""):
    """列一层目录，结构同旧 _dir_table。返回 dict（items / nd / nf / sz / error / deep）。"""
    suffix = suffix_of(code)
    scope = "share" if kind == "share" else "extra:" + str(base)
    play_ok = app.allowed_play(entry, scope)
    if rel.count("/") > 24:
        return {"items": [], "nd": 0, "nf": 0, "sz": 0,
                "error": "目录层级过深，可能是有循环链接，已停止下钻"}
    target = E.safe_resolve(base, rel) if rel else base
    if target is None or not target.is_dir():
        return {"items": [], "nd": 0, "nf": 0, "sz": 0,
                "error": "目录不存在或已被移走"}
    try:
        with os.scandir(target) as scit:
            entries = sorted(
                scit, key=lambda x: (E.category_from(x.name, x.is_dir()),
                                     E.natural_key(x.name)))
    except OSError:
        return {"items": [], "nd": 0, "nf": 0, "sz": 0, "error": "目录无法读取"}
    if show_all:
        limit = 10 ** 9
    else:
        try:
            limit = int(app.cfg.get("list_limit") or 200)
        except (TypeError, ValueError):
            limit = 200
        if limit <= 0:
            limit = 200
    items, ndir, nfile, total, shown, hidden = [], 0, 0, 0, 0, 0
    for idx, e in enumerate(entries):
        if E.is_hidden_name(e.name):
            continue
        if shown >= limit:
            hidden = sum(1 for x in entries[idx:] if not E.is_hidden_name(x.name))
            break
        child = (rel + "/" + e.name).lstrip("/") if rel else e.name
        try:
            is_dir = e.is_dir()
        except OSError:
            continue
        if is_dir:
            try:
                real = Path(e.path).resolve()
                base_real = base.resolve()
            except OSError:
                continue
            if real == base_real or not real.is_relative_to(base_real):
                continue
            try:
                cnt = sum(1 for _ in itertools.islice(
                    (x for x in Path(e.path).iterdir()
                     if not E.is_hidden_name(x.name)), 1001))
                cnt_capped = cnt > 1000
                cnt = min(cnt, 1000)
            except OSError:
                cnt, cnt_capped = 0, False
            ndir += 1
            shown += 1
            href = href_of(kind, alias, child, True, suffix)
            zip_href = href + ("&zip=1" if "?" in href else "?zip=1")
            items.append({
                "type": "dir", "name": e.name, "href": href, "zip_href": zip_href,
                "meta": "文件夹 · %d%s 项" % (cnt, "+" if cnt_capped else ""),
            })
            continue
        try:
            st = e.stat()
        except OSError:
            continue
        nfile += 1
        total += st.st_size
        shown += 1
        href = href_of(kind, alias, child, False, suffix)
        ext_low = os.path.splitext(e.name)[1].lower()
        thumb = None
        if can_preview and ext_low in E.IMAGE_EXT:
            thumb = href + ("&thumb=1" if "?" in href else "?thumb=1")
        dl = href + ("&dl=1" if "?" in href else "?dl=1")
        play = None
        play_hls = ext_low in E.VIDEO_EXT and app._needs_hls_for(e.path, ua)
        if can_preview and ext_low in E.VIDEO_EXT:
            if play_hls:
                if play_ok and app._ffmpeg:
                    play = href + ("&play=1" if "?" in href else "?play=1")
            else:
                play = href + ("&play=1" if "?" in href else "?play=1")
        items.append({
            "type": "file", "name": e.name, "href": href, "dl": dl,
            "thumb": thumb, "play": play, "badge": ext_badge(e.name),
            "meta": "%s · %s" % (E.human_size(st.st_size), E.human_time(st.st_mtime)),
        })
    if hidden:
        if more_href:
            items.append({"type": "more", "href": more_href,
                          "text": "查看全部（还有 %d 项）" % hidden})
        else:
            items.append({"type": "note",
                          "text": "…至少还有 %d 项未显示（可调大 config.json 里的 list_limit）"
                                  % hidden})
    return {"items": items, "nd": ndir, "nf": nfile, "sz": total, "error": ""}


def _single_file_layer(app, path, alias, code, can_preview, entry, ua):
    suffix = suffix_of(code)
    try:
        st = path.stat()
    except OSError:
        return {"items": [], "nd": 0, "nf": 0, "sz": 0, "error": "文件不在了"}
    href = f"/x/{quote(alias)}/" + suffix
    ext_low = path.suffix.lower()
    thumb = None
    if can_preview and ext_low in E.IMAGE_EXT:
        thumb = href + ("&thumb=1" if "?" in href else "?thumb=1")
    dl = href + ("&dl=1" if "?" in href else "?dl=1")
    play = None
    if can_preview and ext_low in E.VIDEO_EXT:
        if app._needs_hls_for(path, ua):
            if app._ffmpeg and app.allowed_play(entry, "extra:" + str(path)):
                play = href + ("&play=1" if "?" in href else "?play=1")
        else:
            play = href + ("&play=1" if "?" in href else "?play=1")
    item = {"type": "file", "name": path.name, "href": href, "dl": dl,
            "thumb": thumb, "play": play, "badge": ext_badge(path.name),
            "meta": "%s · %s" % (E.human_size(st.st_size), E.human_time(st.st_mtime))}
    return {"items": [item], "nd": 0, "nf": 1, "sz": st.st_size, "error": ""}


def _notice_lines(entry):
    notices = []
    if entry and entry.get("expires"):
        notices.append("此链接" + E.human_left(int(entry["expires"] - time.time())))
    if entry and int(entry.get("uses", -1)) > 0:
        notices.append("一次性链接：剩余 %d 次下载，用完后立即失效" % entry["uses"])
    return notices


def _upload_cfg(app, entry, code):
    if entry is not None and (entry.get("session")
                              or "upload" in (entry.get("scopes") or [])):
        return {"action": "/up?k=" + quote(code), "max_chars": E.REPLY_MAX_CHARS}
    return None


def _crumbs(kind, alias, rel, suffix):
    parts = [p for p in (rel or "").split("/") if p]
    if not parts:
        return []
    if kind == "share":
        items = [{"label": "分享目录", "href": "/" + suffix}]
        cur = ""
        for p in parts:
            cur = (cur + "/" + p).lstrip("/")
            items.append({"label": p, "href": "/b/" + quote(cur) + suffix})
    else:
        items = [{"label": alias, "href": f"/x/{quote(alias)}/" + suffix}]
        cur = ""
        for p in parts:
            cur = (cur + "/" + p).lstrip("/")
            items.append({"label": p,
                          "href": f"/x/{quote(alias)}/{quote(cur)}" + suffix})
    return items


SHARE_THEME_KEYS = ("bg", "surface", "elev", "accent", "text", "muted")


def share_boot(app, code, entry, ua, *, view="index", kind="share",
               alias="", base=None, rel="", show_all=False, title=None):
    """构建分享首页 / 目录页的引导数据。"""
    owner = str(app.cfg.get("owner_name") or "")
    can_preview = E.as_bool(app.cfg.get("preview_inline"), True)
    note = (entry.get("note") or "").strip() if entry else ""
    boot = {
        "title": str(app.cfg.get("site_title") or "文件站"),
        "owner": owner,
        "now": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "view": view,
        "heading": str(title or app.cfg.get("site_title") or "文件站"),
        "notices": _notice_lines(entry),
        "note": note,
        "note_only": app.note_only(entry),
        "upload": _upload_cfg(app, entry, code),
        "bg_url": app.background_for("share")[0],
        "theme": dict(E.normalize_theme(app.theme_share)),
        "sections": [],
        "crumbs": [],
        "filter": False,
        "meta_line": "",
        "zip_href": "",
        "section_count": 0,
        "empty": "",
    }
    if view == "dir":
        suffix = suffix_of(code)
        if kind == "share":
            here = "/b/" + quote(rel) + suffix if rel else "/d/" + suffix
        else:
            here = (f'/x/{quote(alias)}/'
                    + (quote(rel) + suffix if rel else suffix))
        more_href = here + ("&all=1" if "?" in here else "?all=1")
        zip_href = here + ("&zip=1" if "?" in here else "?zip=1")
        layer = _list_dir(app, base, rel, kind, alias, code, can_preview,
                          show_all, entry, ua, more_href)
        boot["crumbs"] = _crumbs(kind, alias, rel, suffix)
        boot["filter"] = True
        boot["zip_href"] = zip_href
        boot["meta_line"] = "%d 个文件夹 · %d 个文件 · %s" % (
            layer["nd"], layer["nf"], E.human_size(layer["sz"]))
        boot["sections"] = [{
            "title": "", "meta": "", "items": layer["items"],
            "error": layer["error"], "zip_href": "",
        }]
        return boot

    sections = []
    if app.allowed(entry, "share"):
        share_href = "/d/" + (("?k=" + quote(code)) if code else "")
        more_href = share_href + ("&all=1" if "?" in share_href else "?all=1")
        zip_href = share_href + ("&zip=1" if "?" in share_href else "?zip=1")
        layer = _list_dir(app, app.root, "", "share", "", code, can_preview,
                          show_all, entry, ua, more_href)
        sections.append({
            "title": "分享目录",
            "meta": "%d 个文件夹 · %d 个文件 · %s" % (
                layer["nd"], layer["nf"], E.human_size(layer["sz"])),
            "items": layer["items"], "error": layer["error"], "zip_href": zip_href,
        })
    for m in app.mounts:
        if not app.allowed(entry, "extra", m["root"]):
            continue
        if m["kind"] == "file":
            layer = _single_file_layer(app, m["root"], m["alias"], code,
                                       can_preview, entry, ua)
            sections.append({
                "title": m["root"].name,
                "meta": "单个文件 · %s" % E.human_size(layer["sz"]),
                "items": layer["items"], "error": layer["error"], "zip_href": "",
            })
        else:
            extra_href = f'/x/{quote(m["alias"])}/' + (("?k=" + quote(code)) if code else "")
            more_href = extra_href + ("&all=1" if "?" in extra_href else "?all=1")
            zip_href = extra_href + ("&zip=1" if "?" in extra_href else "?zip=1")
            layer = _list_dir(app, m["root"], "", "extra", m["alias"], code,
                              can_preview, show_all, entry, ua, more_href)
            sections.append({
                "title": m["root"].name,
                "meta": "%d 个文件夹 · %d 个文件 · %s" % (
                    layer["nd"], layer["nf"], E.human_size(layer["sz"])),
                "items": layer["items"], "error": layer["error"], "zip_href": zip_href,
            })
    boot["sections"] = sections
    boot["section_count"] = len(sections)
    boot["filter"] = bool(sections)
    if not sections and not boot["upload"]:
        if boot["note_only"]:
            boot["empty"] = "note_only"
        elif note:
            boot["empty"] = "unavailable"
        else:
            boot["empty"] = "no_access"
    return boot


# ================================================================ 播放页数据

def _fmt_dur(sec):
    sec = max(0, int(sec or 0))
    h, m, s = sec // 3600, sec % 3600 // 60, sec % 60
    return ("%d:%02d:%02d" % (h, m, s)) if h else ("%d:%02d" % (m, s))


def build_play_boot(app, target: Path, code: str, scope: str, qs, ua: str):
    """返回 (boot, error)。error 为 (status, msg) 或 None。"""
    target = Path(target)
    if target.suffix.lower() not in E.VIDEO_EXT:
        return None, (400, "这个文件不是视频，无法在线播放。")

    def _qint(name):
        try:
            return int((qs.get(name) or [""])[0])
        except (TypeError, ValueError):
            return None

    audio_sel = _qint("audio")
    sub_sel = _qint("sub")
    client_tag = secrets.token_hex(8)
    ok, entry = app.auth(code)
    if not ok and code and (
            app.tokens.lease_valid(code, app.hls_key(target))
            or app.tokens.lease_valid(code, ("file", str(target)))):
        ok = True
        entry = {"code": code, "scopes": [], "uses": 0, "expires": 0, "noplay": None}
    if not ok:
        return None, (403, "链接无效或已失效。请向分享者索取新的链接。")
    if not app.allowed_play(entry, scope):
        return None, (403, "分享者关闭了这条链接的在线播放，可以下载后用本地播放器看。")
    _direct = (audio_sel is None and sub_sel is None
               and not app._needs_hls_for(target, ua, deep=True))
    sid = ""
    if _direct:
        src = watch_src_for(app, target, scope, code)
        if not src:
            return None, (404, "这个文件无法直接播放。")
        src += ("&" if "?" in src else "?") + "np=1"
    else:
        ok2, msg, consumed = app.begin_hls(code, target)
        if not ok2:
            return None, (403, msg)
        sid, err = app.start_hls(target, code, audio_index=audio_sel,
                                 sub_index=sub_sel, client_tag=client_tag)
        if not sid:
            if consumed:
                app.tokens.refund(code)
            if code:
                app.tokens.release(code, app.hls_key(target))
            return None, (500, "无法在线播放：" + str(err))
        src = "/hls/%s/index.m3u8" % sid
        if code:
            src += "?k=" + quote(code)
    tracks = app._probe_tracks(target) or {}
    audios = tracks.get("audio") or []
    subs_all = tracks.get("subs") or []
    subs = [t for t in subs_all if t.get("text")]
    pp = app._probe(target)
    if audio_sel is not None:
        pp = app._probe_for_audio(target, audio_sel) or pp
    if sub_sel == -1:
        has_sub = False
    elif sub_sel is not None:
        has_sub = any(int(t.get("index", -1)) == sub_sel and t.get("text")
                      for t in subs_all)
    else:
        has_sub = bool(pp and pp.get("sub_text"))
    sub_note = ""
    if _direct:
        has_sub = False
    elif sub_sel is not None and sub_sel >= 0 and not has_sub:
        sub_note = ("这条字幕是图片格式（PGS / VobSub），在线播放转不成文字；"
                    "要字幕请下载后用本地播放器看。")
    elif (sub_sel is None and pp and pp.get("sub_index") is not None and not has_sub):
        sub_note = ("本片字幕是图片格式（PGS / VobSub），在线播放转不成文字；"
                    "要字幕请下载后用本地播放器看。")
    info = app._media_info(
        collections.namedtuple("_Mi", "src duration")(str(target), 0.0),
        audio_index=audio_sel)
    eps = []
    try:
        for p in app.folder_playlist(target.parent):
            u = watch_src_for(app, p, scope, code)
            if u:
                eps.append((p, u))
    except Exception:
        eps = []
    if not eps:
        u = watch_src_for(app, target, scope, code)
        if u:
            eps = [(target, u)]
    rows = []
    if info.get("w") and info.get("h"):
        rows.append(["分辨率", "%d×%d" % (info["w"], info["h"])])
    if info.get("fps"):
        rows.append(["帧率", "%s fps" % ("%g" % info["fps"])])
    if info.get("color"):
        rows.append(["色彩", info["color"]])
    if info.get("br"):
        rows.append(["码率", "%s Mbps" % ("%g" % info["br"])])
    if info.get("codec"):
        rows.append(["编码", info["codec"]])
    if info.get("ch"):
        rows.append(["声道", info["ch"]])
    if info.get("dur"):
        rows.append(["时长", _fmt_dur(info["dur"])])
    audio_opts = []
    if not _direct and len(audios) > 1:
        for t in audios:
            audio_opts.append({
                "value": str(int(t["index"])),
                "label": E._track_label(t),
                "selected": audio_sel is not None and int(t.get("index", -1)) == audio_sel,
            })
    sub_opts = []
    if not _direct and subs:
        for t in subs:
            sub_opts.append({
                "value": str(int(t["index"])),
                "label": E._track_label(t),
                "selected": sub_sel is not None and int(t.get("index", -1)) == sub_sel,
            })
        sub_opts.append({"value": "-1", "label": "关闭字幕", "selected": sub_sel == -1})
    ep_items = []
    for i, (p, u) in enumerate(eps):
        on = os.path.normcase(str(p)) == os.path.normcase(str(target))
        ep_items.append({
            "i": i + 1, "name": p.name, "on": on,
            "href": u + (("&" if "?" in u else "?") + "play=1"),
        })
    vt = secrets.token_urlsafe(12)
    vid = secrets.token_hex(6)
    try:
        app.viewers.register_page(vt, str(target), target.name)
    except Exception:
        pass
    boot = {
        "file": target.name,
        "src": src,
        "direct": bool(_direct),
        "has_sub": bool(has_sub),
        "sid": sid,
        "tag": client_tag,
        "with_audio_sel": bool(audio_opts),
        "with_sub_sel": bool(sub_opts),
        "audio_opts": audio_opts,
        "sub_opts": sub_opts,
        "rows": rows,
        "eps": ep_items,
        "sub_note": sub_note,
        "vt": vt,
        "vid": vid,
        "k": code or "",
        "owner": str(app.cfg.get("owner_name") or ""),
        "bg_url": app.background_for("share")[0],
        "title": "播放 · " + target.name,
    }
    return boot, None


# ================================================================ 一起看：房间数据

def _room_state(app, room, code, ua, with_ip=False):
    snap = room.snapshot(with_ip=with_ip)
    p = Path(snap.get("src", ""))
    sid = snap.get("sid")
    force_hls = app._needs_hls_for(snap.get("src", ""), ua, deep=True)
    if force_hls or app._needs_remux(p):
        if sid:
            snap["src"], snap["hls"] = "/hls/%s/index.m3u8?k=%s" % (sid, quote(code)), True
        else:
            snap["src"], snap["hls"] = "", True
    else:
        snap["src"] = watch_src_for(app, p, snap.get("scope", ""), code)
        snap["hls"] = False
    snap["info"] = app._media_info(room)
    return snap


def room_body(app, room, code, since, cv, cid, ua):
    ver, closed = room.ver_and_closed()
    body = {"ok": True, "ver": ver, "closed": closed}
    chat = room.chat_since(cv)
    if chat:
        body["chat"] = chat
    body["cver"] = getattr(room, "chat_ver", 0)
    if ver != since and not closed:
        body["state"] = _room_state(app, room, code or room.code, ua)
    if cid:
        vq = room.take_voice(cid)
        if vq:
            body["voice"] = vq
    return body, ver, closed


def room_has_sub(app, room, sess):
    si = getattr(room, "sub_index", None)
    if si is not None:
        try:
            si = int(si)
        except (TypeError, ValueError):
            si = None
    if si == -1:
        return False
    if si is not None:
        tracks = app._probe_tracks(room.src) or {}
        if any(int(t.get("index", -1)) == si and t.get("text")
               for t in (tracks.get("subs") or [])):
            return True
    info = app._probe(room.src) or {}
    if info.get("sub_text"):
        return True
    try:
        return bool(sess is not None
                    and (Path(sess.dir) / "sub.vtt").stat().st_size > 0)
    except OSError:
        return False


def build_watch_boot(app, room, code, entry, ua):
    """一起看页面引导数据：准备 HLS 会话（或原生地址）与页面常量。返回 (boot, error)。"""
    is_hls = app._needs_hls_for(room.src, ua, deep=True)
    if is_hls:
        cur_sid = room.current_sid()
        sess = app.hls_ready(cur_sid) if cur_sid else None
        if sess is None:
            if cur_sid:
                app.stop_hls(cur_sid, keep_lease=True)
            try:
                off = app.keyframe_before(
                    room.src, max(0.0, float(room.expect()) - 10.0))
            except Exception:
                off = 0.0
            _hint = None
            _ep = str(getattr(room, "entry_path", "") or "")
            if _ep.startswith("precache://"):
                try:
                    _hint = (E._precache_root()
                             / _ep[len("precache://"):].replace("\\", "/").strip("/"))
                    if not (_hint / "index.m3u8").is_file():
                        _hint = None
                except OSError:
                    _hint = None
            if _hint is not None:
                off = 0.0
            sid, err = app.start_hls(room.src, code, room=True, start=off,
                                     precache_hint=_hint)
            if not sid:
                return None, (500, "无法开始转码：" + str(err))
            room.set_sid(sid, off, sess=app.get_hls(sid))
            room.bump_gen()
            cur_sid = sid
        src = "/hls/%s/index.m3u8?k=%s" % (cur_sid, quote(code))
    else:
        src = watch_src_for(app, room.src, room.scope, code)
        if not src:
            return None, (400, "这个文件不在分享范围内。")
        # 直连模式 src 要带 np=1 吗？旧一起看页 _watch_src 不带（由播放器自己上报进度）。
    eps = room.playlist
    multi = len(eps) > 1
    cur_sess = None
    if is_hls:
        cur_sess = sess if sess is not None else app.get_hls(cur_sid)
    has_sub = room_has_sub(app, room, cur_sess) if is_hls else False
    try:
        step = float(app.cfg.get("seek_step") or 5)
    except (TypeError, ValueError):
        step = 5.0
    trk_info = {"audio": "自动", "sub": "自动"}
    try:
        tt = app._probe_tracks(room.src) or {}
        for kind, attr in (("audio", "audio_index"), ("sub", "sub_index")):
            want = getattr(room, attr, None)
            if want is None:
                continue
            hit = None
            for t in (tt.get(kind) or []):
                if int(t.get("index", -1)) == int(want):
                    hit = E._track_label(t)
                    break
            trk_info[kind] = hit or ("第 %d 条" % int(want))
    except Exception:
        pass
    label = room.label
    gate_note = (("共 %d 集 · 从第 1 集开始，房主可以随时换集" % len(eps))
                 if multi else "邀请你一起看，进度跟着房主走")
    consts = {
        "rid": room.rid, "k": code, "src": src, "hls": bool(is_hls),
        "dur": room.duration, "start": round(float(getattr(room, "start", 0.0)), 3),
        "ep": room.idx, "multi": multi, "sub": has_sub, "step": step,
        "trk": trk_info, "info": app._media_info(room),
    }
    boot = {
        "label": label,
        "gate_note": gate_note,
        "multi": multi,
        "total_eps": len(eps),
        "owner": str(app.cfg.get("owner_name") or ""),
        "bg_url": app.background_for("party")[0],
        "wr": consts,
        "title": "一起看 · " + label,
    }
    return boot, None
