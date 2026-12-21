#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 初柊
# 本程序是自由软件，按 GNU 通用公共许可证第 3 版或更高版本分发；不提供任何担保。
# 详见 licenses\zerolfs.LICENSE 文件（程序目录下的 licenses\ 文件夹）。
"""
ZerolFS —— 把本机一个目录变成网页下载站

  公网侧  http://[IPv6]:<port>/      只读：文件列表 + 下载（IPv6 / 局域网都能开）
  本机侧  http://127.0.0.1:411/     控制台：地址、统计、分享口令、Natter 启停

运行方式
  · 直接双击 ZerolFS.exe，托盘运行、无控制台窗口
  · 停止用托盘右键「退出」，或控制台里的「停止服务」

安全边界
  · 公网侧只有 GET/HEAD，所有路径 resolve 后校验在允许根目录内
  · 控制台只监听 127.0.0.1；所有 /api/* 要求 X-Token 自定义头 + Host 校验
    （跨站请求带不上自定义头，预检也拿不到 CORS 许可，防 DNS 重绑定与 CSRF）
  · 对外口令支持时效与一次性，过期/用尽即失效
"""

import base64
import html
import collections
import ctypes
import hashlib
import json
import locale
import os
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
import webbrowser
import zipfile
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

try:
    import psutil          # 控制台「性能计量」：进程 CPU/内存；缺失时对应项显示 —
except Exception:
    psutil = None

from zfs.watch_notify import WatchNotifier   # 一起看状态通知（默认关闭，配置齐全才发）

# 绿色版（PyInstaller 打包）时，配置/日志/缓存/外置数据都在 exe 旁边；
# 开发时直接跑脚本，仍然用脚本所在目录。
if getattr(sys, "frozen", False):
    # 桌面壳把后端放在 resources\server\，运行数据（config/share/data/precache）
    # 仍在程序根目录：壳会传 ZEROLFS_APP_DIR；直接跑后端时也认 resources\server 布局。
    _exe_dir = Path(sys.executable).resolve().parent
    _env_dir = os.environ.get("ZEROLFS_APP_DIR")
    if _env_dir:
        APP_DIR = Path(_env_dir).resolve()
    elif _exe_dir.name.lower() == "server" and _exe_dir.parent.name.lower() == "resources":
        APP_DIR = _exe_dir.parent.parent
    else:
        APP_DIR = _exe_dir
else:
    # 开发时脚本在 开发\ 里，而配置/分享目录在上一层：开发\run.bat 会设这个变量，
    # 让脚本按「打包后的目录结构」跑，不用往 开发\ 里也放一份 config.json
    _env_dir = os.environ.get("ZEROLFS_APP_DIR")
    APP_DIR = Path(_env_dir).resolve() if _env_dir else Path(__file__).resolve().parent

# ---- 目录约定（便于一眼看懂这个文件夹里都是什么）
#   顶层      ZerolFS.exe / 使用说明.md / config.json /
#             share\ bin\ data\ 开发\ _internal\
#   bin\      程序依赖：ffmpeg.exe ffprobe.exe hls.min.js ip2region_v4.xdb ip2region\ zerolstun\
#   data\     运行数据：tokens.json admin_token.txt logs\ mkv_cache\ uploads_log.json upload_quota.json *.pid runtime.json
#   开发\     开发文件：zerolfs.py zerolfs.spec zerolfs.ico 等
# 老布局（这些依赖直接躺在 exe 旁边）照样认：res_path() 会兜底，升级不用手动搬也能跑。
APP_VERSION = "3.1.0"         # 发版时改这里，exe 版本资源见 开发\file_version.txt

# 访客发送：文字回复和文件同一次提交。文字回复按来源 IP 追加进各来源文件夹里的
# 同一个文本记录（REPLY_LOG_NAME），不按每次发送新建文件。
REPLY_MAX_CHARS = 5000
REPLY_LOG_NAME = "文字回复记录.txt"

BIN_DIR = APP_DIR / "bin"
DATA_DIR = APP_DIR / "data"
TLS_DIR = DATA_DIR / "tls"        # cert.pem + key.pem；有就自动开 HTTPS
try:
    DATA_DIR.mkdir(exist_ok=True)          # 运行数据目录，第一次启动自动建
except OSError:
    pass


def res_path(name):
    """依赖文件定位：bin\\ 优先，老布局（exe 旁边）兜底。"""
    p = BIN_DIR / name
    try:
        if p.exists():
            return p
    except OSError:
        pass
    return APP_DIR / name


# 打包后 sys.path 不含程序目录：bin\（ip2region 包在这）和 exe 目录都要能 import
for _p in (BIN_DIR, APP_DIR):
    try:
        if _p.is_dir() and str(_p) not in sys.path:
            sys.path.insert(0, str(_p))
    except OSError:
        pass

CONFIG_PATH = APP_DIR / "config.json"
LOG_PATH = DATA_DIR / "logs" / "zerolfs.log"
PID_PATH = DATA_DIR / "zerolfs.pid"
TOKENS_PATH = DATA_DIR / "tokens.json"

DEFAULT_CONFIG = {
    "port": 328,
    "admin_port": 411,
    "share_dir": "share",
    "site_title": "文件站",
    "list_public": True,
    "open_access": False,
    "token": "",
    "extra_paths": [],
    "max_list_depth": 4,
    "list_limit": 200,
    "preview_inline": True,
    "natter": {
        "enabled": True,
        "script": "natter.py",
        "bind_port": 8792,
        "keep_alive": 15,
        "upnp": False,
        "extra_args": [],
    },
    # 一起看状态通知（可选、通用、默认关闭）：主动向配置的地址 POST 全量状态快照。
    # 地址、密钥文件路径/环境变量、开关都在这里配；默认空 = 不发任何外部请求。
    "notify_watch": {
        "enabled": False,
        "url": "",
        "secret_file": "",
        "secret_env": "",
        "source": "watch",
        "interval_sec": 10,
        "timeout_sec": 5,
        # 推送内容（状态 state 始终发送；其余可按需关掉）
        "include": {
            "title": True, "episode": True, "position": True,
            "rate": True, "members": True, "join_url": True,
        },
    },
    "upload_max_gb": 2,
    "upload_daily_gb": 5,        # 每个口令每天最多传多少 GB；0 = 不限
    # 配了域名就优先用它当公网入口（配合 data/tls 证书自动走 https）；
    # public_port 填 0 表示沿用 Natter 实际端口
    "public_host": "",
    "public_port": 0,
    # 双栈：IPv6 也跟着 Natter 的端口监听，v4/v6 用同一个端口号
    "dual_stack": True,
    "upload_concurrency": 2,     # 同时允许多少个上传（超过的直接 429）
    "owner_name": "",
    "hls_max_sessions": 3,       # 同时在线转码播放的路数上限
    "hls_bitrate": "6M",         # 转码目标码率（手机端 4M–8M 比较稳）
    "seek_step": 5,              # 一起看「前进 / 后退」按钮一次跳几秒（默认 5）
    # 背景图：控制台 / 分享页 / 一起看各自可选，存 data\bg\ 下的文件名；空 = 不用
    "background": {"main": "", "share": "", "party": ""},
    # 内置的配色预设（用户可自己增删改名）；新配置默认带这两套
    "theme_presets": [
        {"name": "初始", "theme": {
            "bg": "#0A0C10", "surface": "#12151D", "elev": "#1A1F2B",
            "accent": "#A9D3FF", "text": "#F7FAFF", "muted": "#8E9AAD"}},
        {"name": "少女粉", "theme": {
            "bg": "#FBF4EF", "surface": "#FFFFFF", "elev": "#F6EAE3",
            "accent": "#C2557A", "text": "#3D3238", "muted": "#7C6B70"}},
    ],
}

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

# ---- 转码滤镜链（启动探测和真正转码共用同一份，免得「探测用 A、跑起来用 B」）
SCALE_1080 = "scale='min(1920,iw)':-2"
# HDR/DV → SDR：先缩到 1080p 再做 tone mapping。
# 先缩后映射（2.9 倍速）比先映射后缩（1.2 倍速）快一倍多，画面上看不出差别。
TONEMAP_ZSCALE = (SCALE_1080 + ":flags=bilinear,format=yuv420p10le,"
                  "zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,"
                  "tonemap=tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv,"
                  "format=yuv420p")
# 备选：libplacebo（要 Vulkan）。这台机器的驱动上 4K 片源经常直接
# VK_ERROR_OUT_OF_DEVICE_MEMORY，一个包都写不出来，所以只在没有 zscale 时才用。
TONEMAP_LIBPLACEBO = ("libplacebo=tonemapping=hable:colorspace=bt709:"
                      "color_primaries=bt709:color_trc=bt709:format=yuv420p,"
                      + SCALE_1080)
# 最后的兜底：只做 BT.2020 → BT.709 矩阵转换（不压高光，画面偏灰但能看）
TONEMAP_MATRIX = ("scale='min(1920,iw)':-2:in_color_matrix=bt2020nc:"
                  "out_color_matrix=bt709:in_range=tv:out_range=tv,format=yuv420p")

# 浏览器里可以直接看的类型；其余一律强制下载（尤其排除 html/svg/js，防脚本执行）
PREVIEW_MIME = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
    ".avif": "image/avif", ".ico": "image/x-icon",
    ".pdf": "application/pdf",
    ".mp4": "video/mp4", ".webm": "video/webm",
    ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".wav": "audio/wav",
    ".flac": "audio/flac", ".ogg": "audio/ogg", ".aac": "audio/aac",
    ".txt": "text/plain; charset=utf-8", ".md": "text/plain; charset=utf-8",
    ".log": "text/plain; charset=utf-8", ".csv": "text/plain; charset=utf-8",
    ".json": "text/plain; charset=utf-8",
}

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".avif"}
VIDEO_EXT = {".mp4", ".mkv", ".mov", ".avi", ".webm", ".flv", ".wmv", ".m4v", ".ts"}
AUDIO_EXT = {".mp3", ".flac", ".wav", ".ogg", ".m4a", ".aac"}
ARCHIVE_EXT = {".zip", ".rar", ".7z", ".gz", ".tar", ".iso", ".cab"}
DOC_EXT = {".txt", ".md", ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".csv"}


SYSTEM_FILES = {"desktop.ini", "thumbs.db", "folder.gif", "folder.jpg"}


def is_hidden_name(name):
    """清单与打包统一跳过：点/下划线开头 + Windows 自动生成的系统文件。"""
    return name.startswith((".", "_")) or name.lower() in SYSTEM_FILES


def category_from(name, is_dir):
    """按文件名与类型给排序类别（0 文件夹 → 1 图片 → 2 视频 → 3 音频
    → 4 压缩包 → 5 文档 → 9 其他），兼容 Path 与 os.scandir 的 DirEntry。"""
    if is_dir:
        return 0
    ext = os.path.splitext(name)[1].lower()
    if ext in IMAGE_EXT:
        return 1
    if ext in VIDEO_EXT:
        return 2
    if ext in AUDIO_EXT:
        return 3
    if ext in ARCHIVE_EXT:
        return 4
    if ext in DOC_EXT:
        return 5
    return 9


def file_category(p) -> int:
    if is_dir := getattr(p, "is_dir", None):
        return category_from(getattr(p, "name", os.path.basename(str(p))), is_dir())
    return 9


# 控制台里给单个文件挂载点用的「人话类型」：视频文件 / 音频文件 / …，
# 比笼统的「文件 · 单个文件」有用——一眼能看出这条分享的是什么东西
CAT_LABEL = {1: "图片文件", 2: "视频文件", 3: "音频文件",
             4: "压缩包", 5: "文档", 9: "其他文件"}


def file_kind_label(name) -> str:
    return CAT_LABEL.get(category_from(str(name), False), "其他文件")


def natural_key(name):
    """剧集排序用：EP2 要排在 EP10 前面，不能按字符串比。"""
    return [int(t) if t.isdigit() else str(t).lower()
            for t in re.split(r"(\d+)", str(name))]


def host_key_match(a, b):
    """恒时比较房主凭证。非 ASCII 输入（恶意构造）直接判不等——
    `secrets.compare_digest` 只支持 ASCII str，传 unicode 会抛 TypeError 导致 500。"""
    try:
        return secrets.compare_digest(str(a), str(b))
    except (TypeError, ValueError):
        return False

_THUMB_CACHE = {}


def make_thumb(path: Path, max_side=200):
    """生成缩略图字节；没有 Pillow 或失败时返回 None（调用方回退原图）。"""
    try:
        key = (str(path), path.stat().st_mtime_ns)
    except OSError:
        return None
    if key in _THUMB_CACHE:
        return _THUMB_CACHE[key]
    try:
        from PIL import Image
        import io
    except Exception:
        return None
    try:
        from PIL import ImageOps
        with Image.open(path) as im:
            # 先看像素数再解码：一张 10000×10000 的图解码成 RGB 要 300–400 MB，
            # PIL 默认只在 8900 万像素发警告（不报错），挡不住内存炸弹
            w, h = im.size
            if w * h > 40_000_000:
                return None
            im = ImageOps.exif_transpose(im)   # 手机竖拍照片按 EXIF 转正，缩略图不再躺倒
            im.thumbnail((max_side, max_side))
            if im.mode not in ("RGB", "L"):
                im = im.convert("RGB")
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=82)
            data = buf.getvalue()
    except Exception:
        return None
    if len(_THUMB_CACHE) > 120:
        _THUMB_CACHE.clear()
    _THUMB_CACHE[key] = data
    return data


def preview_mime(path: Path):
    return PREVIEW_MIME.get(path.suffix.lower())


# ---------------------------------------------------------------- 在线播放（HLS 转码）

def find_ffmpeg():
    """定位 ffmpeg.exe：环境变量 ZEROLFS_FFMPEG → 程序目录 → PATH → 本机固定位置。"""
    cands = []
    env = os.environ.get("ZEROLFS_FFMPEG")
    if env:
        cands.append(Path(env))
    cands.append(res_path("ffmpeg.exe"))
    exe = shutil.which("ffmpeg")
    if exe:
        cands.append(Path(exe))
    for c in cands:
        try:
            if c.is_file():
                return str(c)
        except OSError:
            continue
    return None


# 能转成 WebVTT 的字幕编码。PGS / VobSub / DVB 是图片，抽不出文字：
# 认出来也没用，只会让播放页白等 30 秒重试，所以从选轨这一步就分开。
TEXT_SUB_CODECS = frozenset({"subrip", "ass", "ssa", "mov_text", "webvtt", "text"})
ZH_SUB_LANGS = frozenset({"chi", "zho", "zh", "zh-cn", "zh-hans", "zh-tw", "zh-hant"})


def pick_subtitle(subs):
    """从 ffprobe 的字幕流里挑一条给浏览器用，没字幕返回 None。

    顺序：文本+简体中文 → 文本+中文 → 文本任意 → 图形+中文 → 图形任意。
    文本一律排在图形前面：原盘片源常常先放 PGS 中字、后面才是外挂文本中字，
    按「第几条」选就会挑中播不了的那条。同分时保留原顺序（min 取第一个）。
    """
    if not subs:
        return None

    def rank(st):
        tags = st.get("tags") or {}
        codec = (st.get("codec_name") or "").lower()
        if codec not in TEXT_SUB_CODECS:
            # 图形字幕照样能选中（至少让调用方知道「这片有字幕，但是图片」）
            zh = (tags.get("language") or "").lower() in ZH_SUB_LANGS
            return 3 if zh else 4
        lang = (tags.get("language") or "").lower()
        title = (tags.get("title") or "").lower()
        if lang in ZH_SUB_LANGS:
            # 简体：标题写明 Simplified / 简 / CHS；其余中文（如 Traditional）退一格
            if "simplified" in title or "简" in title or "chs" in title:
                return 0
            return 1
        return 2

    return min(subs, key=rank)


def aac_config_is_pce(extradata):
    """源里的 AAC 是不是用 PCE 描述声道的（ASC 的 channel_config 位 = 0）。

    ffprobe 会把 PCE 解析成「5.1」照常报出来，光看 channel_layout 看不出来，
    所以直接读 extradata（`-show_data` 的十六进制串，前 4 字节就是 ASC 开头）。
    这种流**不能 copy**：copy 进 fMP4 还是 PCE，Chromium 一样拒收整段 init。
    读不到就返回 False（不影响正常文件）。"""
    if not extradata:
        return False
    hexpart = ""
    for line in str(extradata).splitlines():
        if ":" in line:
            hexpart = line.split(":", 1)[1].split("  ")[0]
            break
    hexstr = re.sub(r"[^0-9a-fA-F]", "", hexpart)
    if len(hexstr) < 8:
        return False
    try:
        raw = bytes.fromhex(hexstr[:8])
    except ValueError:
        return False
    bits = "".join(format(b, "08b") for b in raw)
    aot = int(bits[0:5], 2)
    off = 15 if aot == 31 else 9          # AOT 31 后面还跟着 6 位扩展
    return int(bits[off:off + 4], 2) == 0


def probe_media(ffmpeg_path, src):
    """读主视频/音频流的编码信息；失败返回 None（调用方按转码处理）。"""
    if not ffmpeg_path:
        return None
    probe = Path(ffmpeg_path).with_name("ffprobe.exe")
    if not probe.is_file():
        alt = shutil.which("ffprobe")
        probe = Path(alt) if alt else probe
    if not probe.is_file():
        return None

    def run(sel, data=False):
        cmd = [str(probe), "-v", "error", "-select_streams", sel]
        if data:
            # 只有音频要 extradata（AAC 的 ASC 就在里面），视频的 hvcC 抄出来没用
            cmd.append("-show_data")
        cmd += ["-show_entries",
                "stream=index,codec_name,codec_tag_string,pix_fmt,color_primaries,"
                "color_transfer,"
                "r_frame_rate,has_b_frames,width,height,bit_rate,channels,"
                "channel_layout,sample_rate,extradata"
                ":stream_tags=language,title:format=duration",
                "-of", "json", str(src)]
        # 输出一律是 UTF-8（ffprobe 不跟 Windows 代码页走），必须显式指定。
        # 用 text=True 让它按系统默认编码解（中文 Windows 是 GBK）时，片源里
        # 的中文 track title（如「上译公映国配」「公映国配中字」）会让读取线程
        # 抛 UnicodeDecodeError，stdout 拿不全 → probe 返回空 → 一连串静默降级：
        # 音频变 -c:a copy（浏览器没有声音）、字幕索引丢失（没字幕）、
        # hev1/hvc1 判定和 has_b_frames 全丢（Safari 黑屏、字幕偏移补偿失效）。
        # errors="replace" 保证真有脏字节时也不会整个崩掉。
        return subprocess.run(cmd, capture_output=True, text=True, timeout=20,
                              encoding="utf-8", errors="replace",
                              creationflags=CREATE_NO_WINDOW)

    try:
        vraw = json.loads(run("v:0").stdout or "{}")
        v = (vraw.get("streams") or [{}])[0]
        a = (json.loads(run("a:0", True).stdout or "{}").get("streams") or [{}])[0]
        subs = (json.loads(run("s").stdout or "{}").get("streams") or [])
    except Exception:
        return None
    sub = pick_subtitle(subs)
    _sub_codec = ((sub or {}).get("codec_name") or "").lower()
    # 帧率拿来做 HLS 的 GOP：ffmpeg 的 -force_key_frames 在 h264_nvenc 上不生效，
    # 分片时长实际由 -g（关键帧间隔，单位帧）决定。24fps 默认 GOP 250 → 10.4 秒一片，
    # 这就是「明明写了 -hls_time 4 却切出 10 秒分片」的原因。
    fps = 0.0
    raw_fps = str(v.get("r_frame_rate") or "")
    try:
        if "/" in raw_fps:
            num, den = raw_fps.split("/", 1)
            if float(den):
                fps = float(num) / float(den)
        elif raw_fps:
            fps = float(raw_fps)
    except (ValueError, ZeroDivisionError):
        fps = 0.0
    dur = 0.0
    try:
        dur = float(vraw.get("format", {}).get("duration") or 0)
    except (TypeError, ValueError):
        dur = 0.0
    return {
        "vcodec": (v.get("codec_name") or "").lower(),
        # 容器里的四字符码：HEVC 是 hvc1 还是 hev1，直接决定 Safari 放不放
        "vtag": (v.get("codec_tag_string") or "").lower(),
        "acodec": (a.get("codec_name") or "").lower(),
        "pix_fmt": (v.get("pix_fmt") or "").lower(),
        "primaries": (v.get("color_primaries") or "").lower(),
        "transfer": (v.get("color_transfer") or "").lower(),
        "fps": fps if 1 <= fps <= 240 else 0.0,
        # B 帧数：`-c:v copy` 转 fMP4 时 ffmpeg 会把视频时间轴前移 has_b_frames 帧
        # （B 帧重排的 composition delay），字幕要跟着加同样偏移才对得上嘴型
        "has_b_frames": int(v.get("has_b_frames") or 0),
        "duration": dur,
        "width": int(v.get("width") or 0),
        "height": int(v.get("height") or 0),
        "bit_rate": int(v.get("bit_rate") or 0),
        # 音频码率：转 AAC 时要按「min(源, 声道档上限)」定目标，
        # 不能一律给 640k（128k 的音轨抬到 640k 只是浪费）
        "abitrate": int(a.get("bit_rate") or 0),
        "channels": int(a.get("channels") or 0),
        "channel_layout": (a.get("channel_layout") or "").lower(),
        # 采样率：转 AAC 时要原样带过去，别让编码器自己挑
        "sample_rate": int(a.get("sample_rate") or 0),
        # 源 AAC 自己就是 PCE 的话不能直接 copy（见 aac_config_is_pce）
        "aac_pce": aac_config_is_pce(a.get("extradata")),
        "sub_index": sub.get("index") if sub else None,
        "sub_codec": _sub_codec,
        # 只有文本字幕能抽成 sub.vtt；图形字幕(TEXT 为假)别当有字幕用
        "sub_text": bool(sub) and _sub_codec in TEXT_SUB_CODECS,
    }


def probe_tracks(ffmpeg_path, src):
    """列出这个文件的**全部**音轨与字幕轨（给控制台「视频配置」用）。

    和 probe_media 分开：那个只取第一条音轨 + 自动挑一条字幕，是播放判定的口径；
    这里要把所有候选都摆出来让人选——一部蓝光常见两条音轨（原音 + 国配）、
    两三条字幕（简中 / 繁中 / PGS 图形），不列出来就只能听第一条。
    """
    if not ffmpeg_path:
        return None
    probe = Path(ffmpeg_path).with_name("ffprobe.exe")
    if not probe.is_file():
        alt = shutil.which("ffprobe")
        probe = Path(alt) if alt else probe
    if not probe.is_file():
        return None
    cmd = [str(probe), "-v", "error",
           "-show_entries",
           "stream=index,codec_type,codec_name,channels,channel_layout,"
           "sample_rate,bit_rate:stream_tags=language,title"
           ":stream_disposition=default,forced",
           "-of", "json", str(src)]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=20,
                           encoding="utf-8", errors="replace",
                           creationflags=CREATE_NO_WINDOW)
        raw = json.loads(r.stdout or "{}")
    except Exception:
        return None
    audio, subs = [], []
    for s in raw.get("streams") or []:
        ct = s.get("codec_type")
        tags = s.get("tags") or {}
        disp = s.get("disposition") or {}
        lang = (tags.get("language") or "").lower()
        title = (tags.get("title") or "").strip()
        if ct == "audio":
            audio.append({
                "index": int(s.get("index") or 0),
                "lang": lang,
                "title": title,
                "codec": (s.get("codec_name") or "").lower(),
                "channels": int(s.get("channels") or 0),
                "layout": (s.get("channel_layout") or "").lower(),
                "sample_rate": int(s.get("sample_rate") or 0),
                "bitrate": int(s.get("bit_rate") or 0),
                "default": bool(disp.get("default")),
            })
        elif ct == "subtitle":
            codec = (s.get("codec_name") or "").lower()
            subs.append({
                "index": int(s.get("index") or 0),
                "lang": lang,
                "title": title,
                "codec": codec,
                # 图形字幕（PGS / VobSub）转不成文本，只能提示用户
                "text": codec in TEXT_SUB_CODECS,
                "default": bool(disp.get("default")),
            })
    return {"audio": audio, "subs": subs}


def color_label(info):
    """pix_fmt / primaries / transfer → 一句人话：HDR10 · 10bit / SDR · 8bit。

    用户遇到「画面发灰 / 过曝」时，这一行能直接告诉他是不是 HDR 片源 +
    设备没做 tone mapping，不用去翻 ffprobe。
    """
    info = info or {}
    pf = (info.get("pix_fmt") or "").lower()
    pr = (info.get("primaries") or "").lower()
    tr = (info.get("transfer") or "").lower()
    depth = "10bit" if "10" in pf else ("12bit" if "12" in pf else "8bit")
    if tr in ("smpte2084", "smpte-st-2084"):
        return "HDR10 · " + depth
    if tr in ("arib-std-b67", "arib_std_b67"):
        return "HLG · " + depth
    if pr in ("bt2020", "bt2020nc", "bt2020c") and depth != "8bit":
        return "HDR10 · " + depth
    return "SDR · " + depth


def _track_label(t):
    """分享页「音轨 / 字幕」下拉里的一行：标题优先，其次语言，再补声道。"""
    t = t or {}
    parts = []
    title = str(t.get("title") or "").strip()
    if title:
        parts.append(title)
    lang = str(t.get("lang") or "").strip()
    if lang:
        parts.append(lang)
    if t.get("layout"):
        parts.append(str(t["layout"]))
    elif t.get("channels"):
        parts.append("%d 声道" % int(t["channels"]))
    if not parts:
        parts.append("第 %d 条" % int(t.get("index") or 0))
    return " · ".join(parts)


# AAC 的 AudioSpecificConfig 里只有 1~8 声道的几个「标准布局」有编号
# （mono / stereo / 3.0 / 4.0 / 5.0 / 5.1 / 7.1），其余布局只能写成
# channel_config=0 + PCE（program_config_element）。Chromium 的 MSE 见到
# channel_config=0 直接拒收 init 段，hls.js 立刻报
# CHUNK_DEMUXER_ERROR_APPEND_FAILED —— 一个音频 sample 都进不去，整片黑屏。
# 实测（本机 ffmpeg 63）：5.1(side) / 5.0(side) / 2.1 / quad / 6.1 / 7.1(wide) /
# 5.1.2 / 7.1.4 全在 PCE 一侧，而 DDP / TrueHD 的 5.1(side) 恰恰是最常见的一种。
AAC_NATIVE_LAYOUTS = {"mono", "stereo", "3.0", "4.0", "5.0", "5.1", "7.1"}

# AAC 编码器支持的采样率。转音频时把源的采样率原样带过去（-ar），
# 不在这个表里的（比如 192 kHz）才让编码器自己降到最近的一档。
AAC_SAMPLE_RATES = {8000, 11025, 12000, 16000, 22050, 24000, 32000,
                    44100, 48000, 64000, 88200, 96000}


# ---- 转码「上限表」：一律取 min(源, 上限)，不做无意义的拉高 ----------------
# 1080p 的片子不会因为配置写了 4K 就被放大，128k 的音轨也不必为了凑整抬到
# 640k——数字好看对画质音质没有任何帮助，只是白白多吃带宽、多吃磁盘。
# 音频按声道分档：立体声套用 5.1 才需要的码率是纯浪费（2.0 在 256k 已接近透明）。
AUDIO_BR_MAX = {1: 128000, 2: 256000, 3: 384000, 4: 384000,
                5: 640000, 6: 640000}
AUDIO_BR_FALLBACK = 640000   # 连声道数都探测不到时的上限
AUDIO_CH_MAX = 6             # 超过 6 声道降到 5.1（AAC 的 7.1 标号 Chromium 不认）
AUDIO_SR_MAX = 96000         # AAC 的顶格采样率


def audio_target_bitrate(info):
    """转 AAC 时该给的目标码率，返回 "640k" 这种形式。

    规则只有一条：**min(源码率, 该声道档上限)**。
    - 源码率低于上限 → 照源给（AC-3 192k 出来还是 192k，不往上抬）
    - 源码率高于上限 → 截到上限（DTS 1536k 出来 640k）
    - 源码率未知（部分 mkv 的 VBR 不写 bit_rate）→ 用该声道档上限：
      信息不足时宁可给足，也不要凭空算出一个偏低的值让音质缩水
    """
    info = info or {}
    try:
        ch = int(info.get("channels") or 0)
    except (TypeError, ValueError):
        ch = 0
    try:
        src = int(info.get("abitrate") or 0)
    except (TypeError, ValueError):
        src = 0
    if ch > 0:
        cap = AUDIO_BR_MAX.get(min(ch, AUDIO_CH_MAX), AUDIO_BR_FALLBACK)
    else:
        cap = AUDIO_BR_FALLBACK
    if src > 0:
        target = min(src, cap)
    else:
        # 地板只对「码率未知」生效：源码率已知时一律不往上抬
        target = max(cap, 32000)
    return "%dk" % max(1, target // 1000)



def aac_target_layout(info):
    """转 AAC 时要钉成的声道布局；None = 源布局本来就带编号，不用动。

    钉成标准布局后 side/back 是一对一映射（实测各声道电平差 < 0.05 dB），
    内容不丢，只是别让 ffmpeg 自己写成 PCE 把浏览器毒死。

    超过 6 声道的一律降到 5.1：AAC 的 8 声道是扩展标号（实测 ffmpeg 给 7.1
    写的是 12，不在标准的 1~7 里），Chromium 不认——保 8 声道等于保一个放不
    出来的文件。Atmos 的 5.1.2 / 7.1.4 本来也没有任何浏览器能还原。"""
    info = info or {}
    lay = (info.get("channel_layout") or "").strip().lower()
    try:
        ch = int(info.get("channels") or 0)
    except (TypeError, ValueError):
        ch = 0
    if ch > AUDIO_CH_MAX:
        return "5.1"
    if lay in AAC_NATIVE_LAYOUTS:
        return None
    if ch <= 0:
        return None
    if lay.startswith("2.1"):
        # AAC 没有 2.1 的编号；LFE 折进立体声，比塞进中置声道干净
        return "stereo"
    std = {3: "3.0", 4: "4.0", 5: "5.0", 6: "5.1"}.get(ch)
    if std:
        return std
    # 6.1 / 7.1(wide) / 带天空声道的 Atmos 解出来 8~12 声道：一律降到 5.1
    return "5.1"


# ---------------------------------------------------------------- 日志

_LOG_LOCK = threading.Lock()


def client_gone(exc):
    """这个异常是不是「对方自己走了」：关页面、切走视频、手机锁屏、半路断网。

    这类断开每天都在发生，属于正常现象；以前一律按「服务器异常」记一整段
    traceback，日志一天就被刷掉几百行，真问题反而不好找了。
    """
    return isinstance(exc, (ConnectionError, TimeoutError, socket.timeout))


def log(msg):
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    with _LOG_LOCK:
        try:
            LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
            if LOG_PATH.exists() and LOG_PATH.stat().st_size > 5 * 1024 * 1024:
                old_path = LOG_PATH.with_suffix(".old.log")
                old_path.unlink(missing_ok=True)
                LOG_PATH.replace(old_path)          # 轮转：只留上一份，当前重新起头
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass
    try:
        if sys.stdout:
            print(line, flush=True)
    except Exception:
        pass


# ---------------------------------------------------------------- 配置

def deep_merge(base, override):
    out = dict(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config():
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))     # 深拷贝：后面会改嵌套的 natter
    if CONFIG_PATH.exists():
        try:
            # utf-8-sig：用记事本另存常带 BOM，按 utf-8 读会直接解析失败
            cfg = deep_merge(cfg, json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig")))
        except Exception as exc:
            # 解析失败绝不能「静默用默认值接着跑」：之后任何一次保存都会把原文件盖掉。
            # 先把原文件留一份（config.json.bad-时间戳），再重写一份干净的默认配置。
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            bad = CONFIG_PATH.with_name(f"config.json.bad-{stamp}")
            raw = ""
            try:
                raw = CONFIG_PATH.read_text(encoding="utf-8-sig", errors="replace")
            except OSError:
                pass
            fallback = json.loads(json.dumps(DEFAULT_CONFIG))
            kept = []
            # 至少把端口捡回来：否则防火墙规则（328/8792）和已发出去的链接会一起失效
            for key in ("port", "admin_port"):
                m = re.search(r'"%s"\s*:\s*(\d{1,5})' % key, raw)
                if m:
                    try:
                        v = int(m.group(1))
                        if 1 <= v <= 65535:
                            fallback[key] = v
                            kept.append(f"{key}={v}")
                    except ValueError:
                        pass
            m = re.search(r'"enabled"\s*:\s*(true|false)', raw, re.I)
            if m:
                fallback["natter"]["enabled"] = (m.group(1).lower() == "true")
                kept.append("natter.enabled=" + m.group(1).lower())
            try:
                shutil.copy2(CONFIG_PATH, bad)
                log(f"config.json 解析失败（{exc}），原文件已备份为 {bad.name}，"
                    f"改用默认配置（保留 {('、'.join(kept)) or '无'}）")
            except OSError as exc2:
                log(f"config.json 解析失败（{exc}），备份也失败（{exc2}），"
                    f"改用默认配置（保留 {('、'.join(kept)) or '无'}）")
            try:
                CONFIG_PATH.write_text(
                    json.dumps(fallback, ensure_ascii=False, indent=2), encoding="utf-8")
            except OSError:
                pass
            cfg = fallback
    else:
        try:
            CONFIG_PATH.write_text(
                json.dumps(DEFAULT_CONFIG, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except OSError as exc:
            log(f"config.json 无法写入（{exc}），本次使用默认配置")
    cfg, warns = normalize_config(cfg)
    for w in warns:
        log(f"config.json 字段修正：{w}")
    return cfg


# ---------------------------------------------------------------- 小工具

def as_bool(v, default=False):
    """把 config.json 里读出来的值当布尔看。

    直接 bool("false") 是 True——手改配置忘了去引号，`open_access` 就会被误开，
    等于把整站公开（这是安全边界，不能靠 truthiness 判断）。
    """
    if isinstance(v, bool):
        return v
    if v is None:
        return default
    if isinstance(v, (int, float)):
        return bool(v)
    if isinstance(v, str):
        s = v.strip().lower()
        if s in ("1", "true", "yes", "on", "y"):
            return True
        if s in ("0", "false", "no", "off", "n", ""):
            return False
    return default


def normalize_config(cfg):
    """把 config.json 里合法 JSON 但类型不对的值逐项归一化。

    返回 (新配置, 修正说明列表)。不能让 `"token": 123` 这类手滑把整个程序
    在窗口模式下弹一个英文 traceback、或者让 owner_name 是数字时公网页全站断连。
    """
    cfg = dict(cfg)
    warns = []

    def _num(key, default, lo=None, hi=None, cast=int):
        raw = cfg.get(key, default)
        try:
            if isinstance(raw, bool):
                raw = int(raw)
            n = cast(float(raw))
        except (TypeError, ValueError, OverflowError):
            warns.append(f"{key}={raw!r} 不是数字，回退 {default}")
            n = default
        if lo is not None and n < lo or hi is not None and n > hi:
            warns.append(f"{key}={n} 超出范围，回退 {default}")
            n = default
        cfg[key] = n

    _num("port", 328, 1, 65535)
    _num("admin_port", 411, 1, 65535)
    _num("max_list_depth", 4, 0, 64)
    _num("list_limit", 200, 1, 100000)
    _num("upload_concurrency", 2, 1, 16)
    _num("hls_max_sessions", 3, 1, 32)
    _num("upload_max_gb", 2.0, 0.0001, 1024, float)
    _num("upload_daily_gb", 5.0, 0, 1024, float)
    _num("seek_step", 5.0, 1, 600, float)      # 一起看快进/快退秒数

    for key, default in (("share_dir", "share"), ("site_title", "文件站"),
                         ("owner_name", ""), ("hls_bitrate", "6M")):
        v = cfg.get(key, default)
        if not isinstance(v, str):
            warns.append(f"{key}={v!r} 不是字符串，回退默认值")
            v = default
        v = v.strip() if key != "owner_name" else v
        if key == "share_dir" and not v:
            v = "share"
        if key == "site_title" and not v:
            v = "文件站"
        if key == "hls_bitrate" and not v:
            v = "6M"
        cfg[key] = v[:60] if key == "owner_name" else v

    tok = cfg.get("token", "")
    if not isinstance(tok, str):
        warns.append(f"token={tok!r} 不是字符串，按空口令处理")
        tok = ""
    cfg["token"] = tok.strip()

    for key, default in (("list_public", True), ("open_access", False),
                         ("preview_inline", True)):
        cfg[key] = as_bool(cfg.get(key), default)

    items = cfg.get("extra_paths")
    if not isinstance(items, list):
        warns.append("extra_paths 不是数组，按空列表处理")
        items = []
    clean = []
    for it in items:
        if isinstance(it, str):
            if it.strip():
                clean.append(it.strip())
            continue
        if isinstance(it, dict) and isinstance(it.get("path"), str) and it["path"].strip():
            entry = {"path": it["path"].strip()}
            if isinstance(it.get("alias"), str) and it["alias"].strip():
                entry["alias"] = it["alias"].strip()
            # 文件身份必须留着：改名跟随全靠它。这里曾经把它过滤掉，
            # 导致「改了名再重启」的分享被当成已删除直接清掉。
            ident = it.get("ident")
            if (isinstance(ident, (list, tuple)) and len(ident) == 2
                    and all(isinstance(v, int) for v in ident)):
                entry["ident"] = [int(ident[0]), int(ident[1])]
            clean.append(entry)
            continue
        warns.append(f"extra_paths 里有一条记录类型不对，已跳过：{it!r}")
    cfg["extra_paths"] = clean

    node = cfg.get("natter")
    if not isinstance(node, dict):
        warns.append("natter 不是对象，按默认值处理")
        node = {}
    node = dict(node)
    node["enabled"] = as_bool(node.get("enabled"), True)
    node["upnp"] = as_bool(node.get("upnp"), False)
    try:
        node["bind_port"] = int(float(node.get("bind_port") or 8792))
    except (TypeError, ValueError, OverflowError):
        warns.append("natter.bind_port 不是数字，回退 8792")
        node["bind_port"] = 8792
    if not (1 <= node["bind_port"] <= 65535):
        warns.append("natter.bind_port 超出范围，回退 8792")
        node["bind_port"] = 8792
    try:
        node["keep_alive"] = int(float(node.get("keep_alive") or 15))
    except (TypeError, ValueError, OverflowError):
        warns.append("natter.keep_alive 不是数字，回退 15")
        node["keep_alive"] = 15
    if not (1 <= node["keep_alive"] <= 86400):
        node["keep_alive"] = 15
    script = node.get("script") or "natter.py"
    if not isinstance(script, str) or not script.strip():
        warns.append("natter.script 不是字符串，回退 natter.py")
        script = "natter.py"
    node["script"] = script.strip()
    extra = node.get("extra_args")
    if not isinstance(extra, (list, tuple)):
        warns.append("natter.extra_args 不是数组，按空处理")
        extra = []
    node["extra_args"] = [str(x) for x in extra if isinstance(x, (str, int, float))]
    cfg["natter"] = node

    # 一起看状态通知（可选、默认关闭）：地址/密钥/开关都来自本地配置，
    # 默认全空 = 不发任何请求；密钥内容不在这里出现，只认文件路径或环境变量名。
    nw = cfg.get("notify_watch")
    if not isinstance(nw, dict):
        if nw is not None:
            warns.append("notify_watch 不是对象，按默认值处理")
        nw = {}
    nw = dict(nw)
    nw["enabled"] = as_bool(nw.get("enabled"), False)
    for _k in ("url", "secret_file", "secret_env"):
        _v = nw.get(_k, "")
        if not isinstance(_v, str):
            warns.append(f"notify_watch.{_k} 不是字符串，按空处理")
            _v = ""
        nw[_k] = _v.strip()[:512]
    _src = nw.get("source", "watch")
    if not isinstance(_src, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,16}", _src.strip() or ""):
        warns.append("notify_watch.source 不合法，回退 watch")
        _src = "watch"
    nw["source"] = _src.strip()
    try:
        _iv = float(nw.get("interval_sec") or 10)
    except (TypeError, ValueError, OverflowError):
        _iv = 10.0
    if not (5 <= _iv <= 60):
        warns.append("notify_watch.interval_sec 超出范围，回退 10")
        _iv = 10.0
    nw["interval_sec"] = int(_iv) if float(_iv).is_integer() else round(_iv, 2)
    try:
        _to = float(nw.get("timeout_sec") or 5)
    except (TypeError, ValueError, OverflowError):
        _to = 5.0
    if not (1 <= _to <= 15):
        warns.append("notify_watch.timeout_sec 超出范围，回退 5")
        _to = 5.0
    nw["timeout_sec"] = int(_to) if float(_to).is_integer() else round(_to, 2)
    _inc = nw.get("include")
    if not isinstance(_inc, dict):
        _inc = {}
    nw["include"] = {k: as_bool(_inc.get(k), True)
                     for k in ("title", "episode", "position", "rate", "members", "join_url")}
    cfg["notify_watch"] = nw

    # 配色：六个 #RRGGBB；写坏了就逐项回默认，不让一个错色号把整站样式带崩
    cfg["theme"] = normalize_theme(cfg.get("theme"))
    # 分享页 / 一起看可以单独配色；没有这个键就继承全局 theme
    for _key in ("theme_share", "theme_party"):
        if isinstance(cfg.get(_key), dict):
            cfg[_key] = normalize_theme(cfg[_key])
        else:
            cfg.pop(_key, None)
    # 背景图：只认 data\bg\ 下的安全文件名，手改路径/斜杠一律清掉
    _bg = cfg.get("background")
    if not isinstance(_bg, dict):
        _bg = {}
    _clean_bg = {}
    for _key in ("main", "share", "party"):
        _v = _bg.get(_key)
        _v = _v.strip() if isinstance(_v, str) else ""
        _clean_bg[_key] = _v if re.fullmatch(r"[A-Za-z0-9._-]{1,64}", _v or "") else ""
    cfg["background"] = _clean_bg
    # 配色预设：用户自己存的几套配色。没有预设时给两套内置预设（「初始」深色
    # 与「少女粉」浅色）；已有预设的用户保持自己的，不覆盖。
    _presets = cfg.get("theme_presets")
    if not isinstance(_presets, list):
        _presets = []
    _clean_presets, _seen = [], set()
    for _p in _presets[:30]:
        if not isinstance(_p, dict):
            continue
        _name = str(_p.get("name") or "").strip()[:20]
        if not _name or _name in _seen:
            continue
        _seen.add(_name)
        _clean_presets.append({"name": _name,
                               "theme": normalize_theme(_p.get("theme"))})
    if not _clean_presets:
        _clean_presets = [
            {"name": "初始", "theme": normalize_theme({
                "bg": "#0A0C10", "surface": "#12151D", "elev": "#1A1F2B",
                "accent": "#A9D3FF", "text": "#F7FAFF", "muted": "#8E9AAD"})},
            {"name": "少女粉", "theme": normalize_theme({
                "bg": "#FBF4EF", "surface": "#FFFFFF", "elev": "#F6EAE3",
                "accent": "#C2557A", "text": "#3D3238", "muted": "#7C6B70"})},
        ]
    cfg["theme_presets"] = _clean_presets
    return cfg, warns


def human_size(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024.0


def human_time(ts):
    try:
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return "-"


def human_left(sec):
    sec = int(sec)
    if sec <= 0:
        return "已过期"
    if sec < 3600:
        return f"{sec // 60 or 1} 分钟后失效"
    if sec < 86400:
        return f"{sec // 3600} 小时后失效"
    return f"{sec // 86400} 天后失效"


def run_hidden(cmd):
    try:
        r = subprocess.run(
            cmd, capture_output=True, text=True, encoding="utf-8",
            errors="replace", creationflags=CREATE_NO_WINDOW, timeout=8,
        )
        return r.stdout or ""
    except Exception:
        return ""


VIRTUAL_IF = re.compile(
    r"vEthernet|VMware|VirtualBox|Loopback|Bluetooth|Teredo|WSL|Tailscale"
    r"|Easytier|Clash|ZeroTier|Hyper-V|Npcap"
    r"|Wi-?Fi\s*Direct|本地连接\s*\*"
    # 加速器/组网/VPN 的虚拟网卡：它们 Up 时会拿到 198.18.x 之类的假地址，
    # 混进「局域网」入口里会让人对着打不开的地址发链接。
    r"|TAP-Windows|TAP-Win32|QMTAP|Netease|UU 加速|WireGuard|Wintun|OpenVPN"
    r"|Radmin|Hamachi|Sangfor|AnyConnect|Fortinet|SSTP|PPP\s*Adapter",
    re.I,
)

# 取 IP 时一并带上适配器状态：Windows 会为「已断开」的网卡（比如坏掉的无线网卡）
# 保留上一次的 DHCP 地址，这些地址实际打不通，不能拿去当分享链接。
# 下面这段 PowerShell 只在原生 API 调用失败时兜底（见 _adapters_powershell）。
_PS_IP_SCRIPT = (
    "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
    "$st=@{}; Get-NetAdapter -ErrorAction SilentlyContinue | "
    "ForEach-Object { $st[[string]$_.ifIndex]=[string]$_.Status }; "
    "Get-NetIPAddress -ErrorAction SilentlyContinue | "
    "ForEach-Object { $_.IPAddress + '|' + $_.InterfaceAlias + '|' + $_.SuffixOrigin + "
    "'|' + [int64][double]($_.PreferredLifetime.TotalMinutes) + '|' + "
    "$st[[string]$_.InterfaceIndex] }"
)


# ---- 直接问 Windows 要网卡和地址（GetAdaptersAddresses）
# 以前每次探测都起一个 PowerShell 跑 Get-NetAdapter/Get-NetIPAddress：
# PowerShell 冷启动 + 加载 NetTCPIP 模块固定 1.5 秒，那是启动慢的第一大头。
# 原生 API 只要几毫秒，字段还更全（后缀来源、首选生存期、链路状态一次拿全）。
_AF_UNSPEC = 0
_AF_INET = 2
_AF_INET6 = 23
_ERROR_BUFFER_OVERFLOW = 234
_GAA_FLAGS = 0x2 | 0x4 | 0x8      # SKIP_ANYCAST | SKIP_MULTICAST | SKIP_DNS_SERVER
_IP_SUFFIX = {0: "other", 1: "manual", 2: "wellknown", 3: "dhcp",
              4: "linklayer", 5: "random"}


class _SOCKET_ADDRESS(ctypes.Structure):
    _fields_ = [("lpSockaddr", ctypes.c_void_p),
                ("iSockaddrLength", ctypes.c_int)]


class _UNICAST(ctypes.Structure):
    pass


_UNICAST._fields_ = [
    ("Length", ctypes.c_ulong),
    ("Flags", ctypes.c_ulong),
    ("Next", ctypes.POINTER(_UNICAST)),
    ("Address", _SOCKET_ADDRESS),
    ("PrefixOrigin", ctypes.c_int),
    ("SuffixOrigin", ctypes.c_int),
    ("DadState", ctypes.c_int),
    ("ValidLifetime", ctypes.c_ulong),
    ("PreferredLifetime", ctypes.c_ulong),
    ("LeaseLifetime", ctypes.c_ulong),
    ("OnLinkPrefixLength", ctypes.c_ubyte),
]


class _ADAPTER(ctypes.Structure):
    pass


_ADAPTER._fields_ = [
    ("Length", ctypes.c_ulong),
    ("IfIndex", ctypes.c_ulong),
    ("Next", ctypes.POINTER(_ADAPTER)),
    ("AdapterName", ctypes.c_char_p),
    ("FirstUnicastAddress", ctypes.POINTER(_UNICAST)),
    ("FirstAnycastAddress", ctypes.c_void_p),
    ("FirstMulticastAddress", ctypes.c_void_p),
    ("FirstDnsServerAddress", ctypes.c_void_p),
    ("DnsSuffix", ctypes.c_wchar_p),
    ("Description", ctypes.c_wchar_p),
    ("FriendlyName", ctypes.c_wchar_p),
    ("PhysicalAddress", ctypes.c_ubyte * 8),
    ("PhysicalAddressLength", ctypes.c_ulong),
    ("Flags", ctypes.c_ulong),
    ("Mtu", ctypes.c_ulong),
    ("IfType", ctypes.c_ulong),
    ("OperStatus", ctypes.c_int),
    ("Ipv6IfIndex", ctypes.c_ulong),
]


def _adapters_native():
    """返回 [(ip, 网卡名, 后缀来源, 首选生存期分钟, 链路状态)]；不可用返回 None。

    只读前面几个字段，结构体尾部省略——Next 指针在前部，偏移对得上就够。
    """
    if os.name != "nt":
        return None
    try:
        api = ctypes.windll.iphlpapi.GetAdaptersAddresses
        api.argtypes = [ctypes.c_ulong, ctypes.c_ulong, ctypes.c_void_p,
                        ctypes.POINTER(_ADAPTER), ctypes.POINTER(ctypes.c_ulong)]
        api.restype = ctypes.c_ulong
        size = ctypes.c_ulong(32 * 1024)
        buf = None
        for _ in range(4):
            buf = ctypes.create_string_buffer(size.value)
            ret = api(_AF_UNSPEC, _GAA_FLAGS, None,
                      ctypes.cast(buf, ctypes.POINTER(_ADAPTER)),
                      ctypes.byref(size))
            if ret == 0:
                break
            if ret != _ERROR_BUFFER_OVERFLOW:
                return None
        else:
            return None

        rows = []
        node = ctypes.cast(buf, ctypes.POINTER(_ADAPTER))
        while node:
            ad = node.contents
            alias = ad.FriendlyName or ""
            # IF_OPER_STATUS：1=Up 4=Unknown（不是 0/3，容易记错）
            if ad.OperStatus == 1:
                state = "up"
            elif ad.OperStatus == 4:
                state = "unknown"
            else:
                state = "down"
            uni = ad.FirstUnicastAddress
            while uni:
                u = uni.contents
                ip = ""
                try:
                    raw = ctypes.string_at(u.Address.lpSockaddr,
                                           u.Address.iSockaddrLength)
                    fam = int.from_bytes(raw[0:2], "little")
                    if fam == _AF_INET6 and len(raw) >= 24:
                        ip = socket.inet_ntop(socket.AF_INET6, raw[8:24])
                    elif fam == _AF_INET and len(raw) >= 8:
                        ip = socket.inet_ntop(socket.AF_INET, raw[4:8])
                except Exception:
                    ip = ""
                if ip:
                    life = u.PreferredLifetime
                    # 0xFFFFFFFF = 无限生存期（静态/手动配置）
                    pref_min = "99999999" if life == 0xFFFFFFFF else str(life // 60)
                    rows.append((ip, alias, _IP_SUFFIX.get(u.SuffixOrigin, ""),
                                 pref_min, state))
                uni = u.Next
            node = ad.Next
        return rows
    except Exception:
        return None


def _adapters_powershell():
    """兜底：原生 API 不可用（系统太老/被限制）时才起 PowerShell，慢但能用。"""
    if os.name != "nt":
        return []
    txt = run_hidden(["powershell", "-NoProfile", "-Command", _PS_IP_SCRIPT])
    rows = []
    for ln in txt.splitlines():
        if "|" not in ln:
            continue
        parts = ln.strip().split("|")
        if len(parts) < 2:
            continue
        rows.append((parts[0].strip(), parts[1],
                     parts[2].strip() if len(parts) > 2 else "",
                     parts[3] if len(parts) > 3 else "",
                     parts[4].strip() if len(parts) > 4 else ""))
    return rows


def local_addresses():
    """返回 (公网IPv6列表, 其他IPv6列表, 局域网IPv4列表, 临时IPv6个数)。

    公网 IPv6 里，Windows 临时隐私地址（SuffixOrigin=Random，几小时轮换一次）
    排在列表末尾；稳定的 DHCPv6/SLAAC 地址排前面。分享链接取第一个，
    必须用稳定那个——否则链接发出去几小时后就打不开了。
    """
    v6_pub, v6_other, v4_lan = [], [], []
    rows = _adapters_native()
    if rows is None:
        rows = _adapters_powershell()

    seen = set()
    v6_tmp = []  # 临时隐私地址，几小时就轮换，不能拿来当分享链接
    for ip, alias, suffix, pref_min, link_state in rows:
        ip = ip.split("%")[0]
        if not ip or ip in seen or VIRTUAL_IF.search(alias or ""):
            continue
        # 网卡没连上（Disconnected / Not Present / Disabled）时，地址是上一次留下的，
        # 这种「残留地址」发出去对方一定打不开，直接丢掉。
        if link_state and link_state.lower() not in ("up", "unknown"):
            continue
        low = ip.lower()
        if low in ("::1", "::") or low.startswith("fe80") or low.startswith("2001:0"):
            continue
        seen.add(ip)
        if ":" in ip:
            if low[0] not in "23":
                v6_other.append(ip)
            else:
                try:
                    pref = int(pref_min) if pref_min else 0
                except ValueError:
                    pref = 0
                # Windows 临时隐私地址：SuffixOrigin=Random，或首选生存期不到 24 小时
                # （默认 4 小时就轮换）。静态/无限生存期会是个天文数字，不受影响。
                if suffix.lower() == "random" or (pref < 1440):
                    v6_tmp.append(ip)
                else:
                    v6_pub.append(ip)
        else:
            if low.startswith(("127.", "169.254.")):
                continue
            v4_lan.append(ip)

    key = lambda ip: [int(x, 16) for x in ip.split(":") if x][:2]
    try:
        v6_pub.sort(key=key)
        v6_tmp.sort(key=key)
    except Exception:
        pass
    return v6_pub + v6_tmp, v6_other, v4_lan, len(v6_tmp)



def find_chromium():
    """找一个 Chromium 内核浏览器，用来以「应用窗口」方式打开控制台。"""
    bases = []
    for env in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432", "LOCALAPPDATA"):
        base = os.environ.get(env)
        if base:
            bases.append(Path(base))
    # Chrome 优先（HEVC/HDR 渲染更稳），没装 Chrome 再用 Edge。
    # 按「浏览器→安装根」两层循环，保证 Chrome 永远优先、不被目录位置打乱。
    for exe in ("Google/Chrome/Application/chrome.exe",
                "Microsoft/Edge/Application/msedge.exe"):
        for base in bases:
            try:
                c = base / exe
                if c.is_file():
                    return c
            except OSError:
                continue
    for name in ("chrome", "msedge"):
        w = shutil.which(name)
        if w:
            return Path(w)
    return None


def open_console(url):
    """优先用 --app 打开一个没有地址栏的独立窗口，这样关闭服务时页面能自己关掉。"""
    exe = find_chromium()
    if exe:
        try:
            subprocess.Popen(
                [str(exe), f"--app={url}", "--window-size=1240,900"],
                creationflags=CREATE_NO_WINDOW,
            )
            return True
        except Exception as exc:
            log(f"--app 方式打开失败，回退默认浏览器：{exc}")
    try:
        webbrowser.open(url)
        return True
    except Exception:
        return False


def iter_files(root: Path, max_depth: int, cap=None):
    """遍历 root 下的文件（用于统计/托盘计数）。

    与浏览页、整包下载保持一致：不进入指向分享根外的 junction/软链接，
    也不重复进入同一个真实目录（A→B→A 的环只算一次）。旧实现在 share 里
    放一个 `loop -> share` 就能把“309 个文件 / 27.3 MB”统计出来。
    """
    out = []
    try:
        root_res = root.resolve()
    except OSError:
        root_res = root
    visited = {root_res}
    stack = [(root, 0)]
    while stack:
        d, depth = stack.pop()
        if depth > max_depth:
            continue
        if cap is not None and len(out) >= cap:
            break
        try:
            entries = sorted(d.iterdir(), key=lambda x: (file_category(x), natural_key(x.name)))
        except OSError:
            continue
        for e in entries:
            if is_hidden_name(e.name):
                continue
            try:
                if e.is_dir():
                    real = e.resolve()
                    if real == root_res or not real.is_relative_to(root_res):
                        continue
                    if real in visited:
                        continue
                    visited.add(real)
                    stack.append((e, depth + 1))
                elif e.is_file():
                    try:
                        real = e.resolve()
                    except OSError:
                        continue
                    if not real.is_relative_to(root_res):
                        continue
                    out.append((e, e.stat()))
                    if cap is not None and len(out) >= cap:
                        break
            except OSError:
                continue
    return out


def safe_resolve(root: Path, rel: str):
    """拼出 root 下的真实路径并校验没越界。

    注意：rel 必须是【已经 URL 解码过一次】的相对路径（do_GET 统一解码），
    这里不再重复 unquote——文件名里含 % 时双重解码会解出另一个文件。
    """
    rel = rel.replace("\\", "/").lstrip("/")
    try:
        target = (root / rel).resolve()
    except (OSError, ValueError):   # 路径含 \x00 空字节等非法内容
        return None
    if target != root and root not in target.parents:
        return None
    return target


def clean_alias(s: str) -> str:
    """别名：去掉路径分隔符与非法字符，保留中文等字符。"""
    s = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "", s or "").strip()
    # %/#/& 会被 URL 解析吃掉或截断，`.`/`..` 会被浏览器规范化成别的路径
    s = s.replace("%", "_").replace("#", "_").replace("&", "_")
    if s in (".", ".."):
        s = "_" * len(s)
    return s[:24]


def _path_key(p) -> str:
    """路径比较用的规范化键：分隔符、盘符大小写、`.`/`..` 都不再影响相等判断。

    只做 normpath/normcase，**不 resolve**——resolve 会碰磁盘（可移动盘没插时卡住/抛错），
    这里只用于「是不是同一个挂载点」的比对。Windows 上 Path 相等本来就大小写不敏感，
    但对 `extra:` 这种存成字符串的权限值必须自己归一。"""
    try:
        return os.path.normcase(os.path.normpath(str(Path(p).expanduser())))
    except (OSError, ValueError):
        return ""


# ---------------------------------------------------------------- IP 归属地

_IP2R_SEARCHER = None
_IP2R_LOCK = threading.Lock()
_REGION_CACHE = {}


def _format_region(region):
    """把 ip2region 的 国家|省|市|运营商|代码 格式化成「归属地 · 运营商」。"""
    parts = [p.strip() for p in str(region).split("|")]
    while len(parts) < 4:
        parts.append("")
    country, province, city, isp = parts[0], parts[1], parts[2], parts[3]
    if country in ("", "0"):
        return ""
    if country == "Reserved":
        return "内网/保留"
    if country == "中国":
        location = ""
        for item in (province, city):
            if item and item != "0" and not location.endswith(item):
                location += item
        location = location or "中国"
    else:
        location = " ".join(x for x in (country, province, city) if x and x != "0")
    if isp and isp != "0" and not isp.endswith(("区", "县", "旗")):
        return f"{location} · {isp}"
    return location


def split_region_label(region):
    """把 _format_region 的「归属地 · 运营商」拆成 (归属地, 运营商)；缺运营商时第二项为空。"""
    text = str(region or "").strip()
    if not text:
        return "", ""
    if " · " in text:
        loc, isp = text.rsplit(" · ", 1)
        return loc.strip(), isp.strip()
    return text, ""


def _is_private_v4(ip):
    """IPv4 内网/保留段精确判断（127/10/172.16-31/192.168/169.254/0/100.64 CGNAT）。

    旧写法按首段前缀一刀切（"172"），把 172.0-15/32-255 这些公网地址也误杀，
    导致归属地查询被跳过、控制台看不到来源。"""
    try:
        octs = [int(x) for x in str(ip).split(".")]
    except ValueError:
        return True
    if len(octs) != 4 or any(x < 0 or x > 255 for x in octs):
        return True
    a, b = octs[0], octs[1]
    return (a in (0, 10, 127)
            or (a == 100 and 64 <= b < 128)
            or (a == 169 and b == 254)
            or (a == 172 and 16 <= b <= 31)
            or (a == 192 and b == 168))


def ip_region(ip):
    """查询 IP 归属地/运营商，带缓存；拿不到返回 ""。复用 ip2region 离线库。"""
    if not ip:
        return ""
    # 「Natter·1.2.3.4」这种展示用前缀先剥掉，否则查库必然失败
    ip = ip.replace("ZerolSTUN·", "").replace("Natter·", "").replace("中转·", "")
    if ":" in ip:
        return ""
    if "." in ip and _is_private_v4(ip):
        return ""
    got = _REGION_CACHE.get(ip)
    if got is not None:
        return got
    global _IP2R_SEARCHER
    text = ""
    try:
        if _IP2R_SEARCHER is None:
            with _IP2R_LOCK:
                if _IP2R_SEARCHER is None:
                    for _p in (BIN_DIR, APP_DIR):
                        if str(_p) not in sys.path:
                            sys.path.insert(0, str(_p))
                    from ip2region.searcher import new_with_buffer
                    from ip2region import util
                    with open(res_path("ip2region_v4.xdb"), "rb") as f:
                        _IP2R_SEARCHER = new_with_buffer(util.IPv4, f.read())
        text = _format_region(_IP2R_SEARCHER.search(ip))
    except Exception:
        text = ""
    if len(_REGION_CACHE) > 1000:
        _REGION_CACHE.clear()
    _REGION_CACHE[ip] = text
    return text


def extract_multipart_files(raw_path: Path, boundary: bytes, dest_dir: Path,
                            max_files=100, saved_out=None, fields_out=None,
                            fields_validator=None, reserved_names=()):
    """从已落盘的 multipart 原始 body 中抽出所有文件部分，存到 dest_dir。

    两遍法：先扫描所有“行首”边界偏移（分块+重叠，不占内存），再逐段取头部与内容，
    二进制安全。只认 `\\r\\n--boundary`（以及 body 最开头的 `--boundary`），
    文件内容里恰好出现 `--boundary` 不再被误当分隔符。
    """
    delim = b"--" + boundary
    delim_len = len(delim)
    crlf_delim = b"\r\n" + delim
    data_size = raw_path.stat().st_size
    offs = []
    CH = 1 << 20
    overlap = len(crlf_delim) + 4
    with open(raw_path, "rb") as f:
        first = f.read(min(data_size, delim_len + 2))
        if first.startswith(delim):
            offs.append(0)
    pos = 0
    carry = b""
    with open(raw_path, "rb") as f:
        while True:
            chunk = f.read(CH)
            if not chunk:
                break
            buf = carry + chunk
            base = pos - len(carry)
            start = 0
            while True:
                i = buf.find(crlf_delim, start)
                if i < 0:
                    break
                offs.append(base + i + 2)     # +2：跳过 CRLF，指向 --
                start = i + 1
            pos += len(chunk)
            carry = buf[-overlap:]
    # 去重并只保留“边界后面紧跟 \\r\\n 或 --”的位置
    valid = []
    with open(raw_path, "rb") as f:
        for a in sorted(set(offs)):
            if a + delim_len + 2 > data_size:
                continue
            f.seek(a)
            if f.read(delim_len) != delim:
                continue
            f.seek(a + delim_len)
            if f.read(2) not in (b"\r\n", b"--"):
                continue
            valid.append(a)
    # 先只读普通表单字段（文字回复），在写任何上传文件之前交给调用方校验长度。
    # 这样文字超长时不会已经落盘了文件再报错。
    if fields_out is not None:
        with open(raw_path, "rb") as f:
            for a, b in zip(valid, valid[1:]):
                hdr_start = a + delim_len
                f.seek(hdr_start)
                if f.read(2) == b"--":
                    continue
                f.seek(hdr_start)
                head = f.read(65536)
                hdr_end = head.find(b"\r\n\r\n")
                if hdr_end < 0:
                    continue
                headers = head[:hdr_end].decode("utf-8", "replace")
                disp = ""
                for line in headers.split("\r\n"):
                    if line.lower().startswith("content-disposition"):
                        disp = line
                if re.search(r'filename\*?\s*=\s*(?:"([^"]*)"|([^;\s]*))', disp, re.I):
                    continue                   # 文件部分交给下面的写盘逻辑
                mname = re.search(r'(?:^|;)\s*name\s*=\s*(?:"([^"]*)"|([^;\s]*))', disp, re.I)
                if not mname:
                    continue
                fname = (mname.group(1) if mname.group(1) is not None else mname.group(2) or "").strip()
                if not fname:
                    continue
                content_start = hdr_start + hdr_end + 4
                content_end = b - 2
                size = content_end - content_start
                if size < 0:
                    continue
                if size > 65536:
                    raise ValueError(f"文字回复太长了（最多 {REPLY_MAX_CHARS} 字）。")
                f.seek(content_start)
                fields_out[fname] = f.read(size).decode("utf-8", "replace")
        if fields_validator is not None:
            fields_validator(fields_out)
    saved = saved_out if saved_out is not None else []
    reserved = set(reserved_names or ())
    with open(raw_path, "rb") as f:
        for a, b in zip(valid, valid[1:]):
            hdr_start = a + delim_len
            f.seek(hdr_start)
            if f.read(2) == b"--":        # 结束标记
                continue
            # 读头部（头部必然很小）
            f.seek(hdr_start)
            head = f.read(65536)
            hdr_end = head.find(b"\r\n\r\n")
            if hdr_end < 0:
                continue
            headers = head[:hdr_end].decode("utf-8", "replace")
            disp = ""
            for line in headers.split("\r\n"):
                if line.lower().startswith("content-disposition"):
                    disp = line
            # filename 三种写法都认：带引号 / 不带引号 / RFC5987（filename*=UTF-8''...）
            m = re.search(r'filename\*?\s*=\s*(?:"([^"]*)"|([^;\s]*))', disp, re.I)
            if not m:
                continue                      # 非文件字段（如普通表单项）
            raw_name = (m.group(1) if m.group(1) is not None else m.group(2) or "").strip()
            if "''" in raw_name:              # filename*=UTF-8''<名>，取 '' 后面
                raw_name = unquote(raw_name.split("''", 1)[1])
            if not raw_name:
                continue
            raw_name = raw_name.replace("\\", "/")
            # 先把冒号等非法字符换掉，再取 basename：
            # 否则 `a:b.txt` 会被 ntpath 当成“盘符 a:”截成 b.txt
            raw_name = re.sub(r'[:*?"<>|\x00-\x1f]', "_", raw_name)
            name = os.path.basename(raw_name).strip()
            name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name).strip(" .")
            if not name:
                continue
            # 给 Windows 的 260 路径留余量：来源文件夹名本身可能很长
            budget = max(24, 240 - len(str(dest_dir)))
            if len(name) > budget:
                stem, ext = os.path.splitext(name)
                ext = ext[:16]
                name = stem[:max(1, budget - len(ext))] + ext
            stem_up = os.path.splitext(name)[0].upper()
            if stem_up in ("CON", "PRN", "AUX", "NUL") or \
                    (stem_up.startswith(("COM", "LPT")) and stem_up[3:].isdigit()):
                name = "file-" + name
            content_start = hdr_start + hdr_end + 4
            content_end = b - 2               # 去掉边界前的 \r\n
            if content_end < content_start:
                continue
            if len(saved) >= max_files:
                raise ValueError(f"一次最多上传 {max_files} 个文件；超出的没保存，前 {len(saved)} 个已存进下载文件夹")
            target = dest_dir / name
            stem, ext = os.path.splitext(name)
            n = 1
            # 排他创建防 TOCTOU：两个人同时传同名文件时不会互相覆盖
            while True:
                if target.name in reserved:
                    target = dest_dir / f"{stem}-{n}{ext}"
                    n += 1
                    continue
                try:
                    out = open(target, "xb")          # x = 不存在才创建
                    break
                except FileExistsError:
                    target = dest_dir / f"{stem}-{n}{ext}"
                    n += 1
            with out:
                f.seek(content_start)
                remaining = content_end - content_start
                while remaining > 0:
                    block = f.read(min(1 << 20, remaining))
                    if not block:
                        break
                    out.write(block)
                    remaining -= len(block)
            saved.append(target.name)
    return saved


def file_ident(p):
    """文件/目录的稳定身份：[卷号, NTFS 文件序号]。

    实测（同卷）改名和移动这两个值都不变，所以能拿它把「改了名的文件」和
    「原来那条记录」精确对上；而内容相同、大小相同、连 mtime 都相同的另一个
    文件，身份也不同，不会认错。跨盘移动会变（等于换了个卷）。
    """
    try:
        st = Path(p).stat()
        return [int(st.st_dev), int(st.st_ino)]
    except (OSError, AttributeError, ValueError):
        return None


def find_by_ident(parent, ident):
    """在 parent 这一层里找身份匹配的条目（改名/同卷移动后用）。"""
    if not ident or not isinstance(ident, (list, tuple)) or len(ident) != 2:
        return None
    want = (int(ident[0]), int(ident[1]))
    try:
        with os.scandir(parent) as it:
            for e in it:
                # 注意：Windows 上 DirEntry.stat() 不填 st_dev/st_ino（拿到的是 0,0），
                # 必须用 os.stat(完整路径) 才有真实的文件 ID
                try:
                    st = os.stat(e.path)
                except OSError:
                    continue
                if (int(st.st_dev), int(st.st_ino)) == want:
                    return Path(e.path)
    except OSError:
        pass
    return None


def extra_mounts(cfg):
    mounts = []
    for item in cfg.get("extra_paths") or []:
        if isinstance(item, str):
            path, alias = item, ""
        elif isinstance(item, dict):
            path, alias = item.get("path", ""), item.get("alias", "")
        else:
            continue
        if not path:
            continue
        p = Path(path).expanduser()
        if not p.is_absolute():
            p = APP_DIR / p
        try:
            p = p.resolve()
        except OSError:
            continue
        if not p.exists():
            log(f"extra_paths 路径不存在，已跳过：{path}")
            continue
        alias = clean_alias(alias) or clean_alias(p.stem) or f"x{len(mounts) + 1}"
        used = {m["alias"] for m in mounts}
        if alias in used:
            base, i = alias, 2
            while f"{base}{i}" in used:
                i += 1
            alias = f"{base}{i}"
        mounts.append({"alias": alias, "root": p,
                       "kind": "dir" if p.is_dir() else "file"})
    return mounts


def _kill_tree(pid):
    """连子进程一起杀掉。单文件版打包的程序会分裂成 bootloader + 子进程两层，
    terminate() 只杀外层，里层会留在后台继续跑。"""
    try:
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=CREATE_NO_WINDOW, timeout=8,
        )
    except Exception:
        pass


def _kill_orphan_natter():
    """杀掉残留的 zerolstun.exe 进程（上次 zerolfs 被强杀时留下的孤儿）。

    只清理本程序 bin\\zerolstun 目录下的进程——按路径校验，避免误杀用户自己开的、
    或同一台机器上另一份 zerolfs 的内核。拿不到路径时保守不动。
    """
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Get-CimInstance Win32_Process -Filter \"Name='zerolstun.exe'\" "
             "| ForEach-Object { $_.ProcessId.ToString() + '|' + $_.ExecutablePath }"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
            encoding="utf-8", errors="replace",
            creationflags=CREATE_NO_WINDOW, timeout=15)
    except Exception:
        return
    try:
        prefix = os.path.normcase(str((BIN_DIR / "zerolstun").resolve())) + os.sep
    except Exception:
        return
    for line in (out.stdout or "").splitlines():
        line = line.strip()
        if "|" not in line:
            continue
        pid_s, _, exe = line.partition("|")
        if not pid_s.strip().isdigit() or not exe:
            continue
        if os.path.normcase(exe).startswith(prefix):
            _kill_tree(int(pid_s))
            log(f"清理残留内核进程 {pid_s.strip()}（zerolstun.exe）")


def _join_kill_on_close_job():
    """把当前进程挂进一个 KILL_ON_JOB_CLOSE 的 Windows Job Object，返回句柄。

    用途：Windows 上父进程被杀，子进程（ffmpeg）不会自动退出，会变成孤儿继续
    转码到底（实测：命令行强杀 zerolfs 后，ffmpeg 还占着 GPU 转一个没人看的片）。
    挂进 Job 之后，zerolfs 进程无论正常退出、被任务管理器强杀还是崩溃，内核都会
    在进程结束时关闭 job 句柄，从而把 job 里所有子进程一起终止，不再留孤儿。

    返回的句柄必须**一直持有到进程结束**：KILL_ON_JOB_CLOSE 在 job 的最后一个句柄
    关闭时触发，所以这里绝不能在运行中途 CloseHandle（否则会立刻杀掉自己）。
    挂不进去（比如进程已经在别的 job 里）就返回 None，兜底失效但不影响功能。"""
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)

        class _IO_COUNTERS(ctypes.Structure):
            _fields_ = [("ReadOperationCount", ctypes.c_ulonglong),
                        ("WriteOperationCount", ctypes.c_ulonglong),
                        ("OtherOperationCount", ctypes.c_ulonglong),
                        ("ReadTransferCount", ctypes.c_ulonglong),
                        ("WriteTransferCount", ctypes.c_ulonglong),
                        ("OtherTransferCount", ctypes.c_ulonglong)]

        class _JOB_BASIC_LIMIT(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong),
                        ("PerJobUserTimeLimit", ctypes.c_longlong),
                        ("LimitFlags", wintypes.DWORD),
                        ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t),
                        ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t),
                        ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class _JOB_EXTENDED_LIMIT(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", _JOB_BASIC_LIMIT),
                        ("IoInfo", _IO_COUNTERS),
                        ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed", ctypes.c_size_t)]

        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
        JobObjectExtendedLimitInformation = 9

        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        k32.SetInformationJobObject.restype = wintypes.BOOL
        # GetCurrentProcess 返回伪句柄 (HANDLE)-1，必须用 HANDLE(c_void_p) 接，
        # 否则被截成 32 位、AssignProcessToJobObject 报 ERROR_INVALID_HANDLE(6)
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        k32.AssignProcessToJobObject.restype = wintypes.BOOL
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL

        job = k32.CreateJobObjectW(None, None)
        if not job:
            return None
        info = _JOB_EXTENDED_LIMIT()
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not k32.SetInformationJobObject(job, JobObjectExtendedLimitInformation,
                                           ctypes.byref(info), ctypes.sizeof(info)):
            k32.CloseHandle(job)
            return None
        if not k32.AssignProcessToJobObject(job, k32.GetCurrentProcess()):
            k32.CloseHandle(job)
            return None
        return job
    except Exception:
        return None

def prune_missing_extras(cfg):
    """启动时整理 extra_paths：改名了的跟着改，真没了才剔除。

    返回 (是否有改动, 被剔除的路径列表)，原地改 cfg。

    这种记录留在 config.json 里最麻烦：控制台只列当前存在的挂载点，所以它既看不见、
    也点不到「移除」，却每次启动都往日志里写一行「路径不存在，已跳过」。

    只清「盘还在、路径没了」的：移动硬盘没插、网络盘没连时盘符本身就不存在，
    这时保留记录，等设备接回来重启就能直接用，不至于因为一次没插就丢配置。
    """
    items = cfg.get("extra_paths")
    if not isinstance(items, list) or not items:
        return False, [], []
    kept, dropped = [], []
    changed = False
    renames = []          # (旧路径, 新路径)：启动时跟随的改名，口令权限要一起换
    for item in items:
        if isinstance(item, str):
            raw = item
        elif isinstance(item, dict):
            raw = item.get("path") or ""
        else:
            continue
        raw = str(raw).strip()
        if not raw:
            # 空记录判断不了是「路径没了」还是「手改坏了」：留着，
            # 不然会变成「没被 dropped 记账、却从 config.json 里悄悄消失」
            kept.append(item)
            continue
        try:
            p = Path(raw).expanduser()
            if not p.is_absolute():
                p = APP_DIR / p
            p = p.resolve()
        except (OSError, ValueError):
            kept.append(item)               # 判断不了的留着，别因为解析失败就删配置
            continue
        if p.exists():
            kept.append(item)
            continue
        anchor = Path(raw).anchor           # "D:\" 或 "\\NAS\share"
        if anchor and not os.path.exists(anchor):
            kept.append(item)               # 盘不在：多半是移动硬盘/网络盘没连上
            continue
        # 盘还在、路径却没了：先用文件身份在原目录找一遍。
        # 少了这一步，用户改个名再重启，这条分享就会被当成「已删除」删掉。
        ident = item.get("ident") if isinstance(item, dict) else None
        found = find_by_ident(p.parent, ident) if ident else None
        if found is not None:
            log("额外分享跟随改名（启动）：%s → %s" % (p.name, found.name))
            renames.append((str(p), str(found)))
            kept.append({"path": str(found),
                         "alias": ((item.get("alias") or "") if isinstance(item, dict) else ""),
                         "ident": file_ident(found)})
            changed = True
            continue
        dropped.append(str(p))
    if len(kept) != len(items):
        changed = True
    cfg["extra_paths"] = kept
    return changed, dropped, renames


# ---------------------------------------------------------------- 分享口令

CODE_ALPHABET = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKMNPQRSTUVWXYZ23456789"


class TokenStore:
    """时效 / 一次性 分享口令，持久化到 tokens.json。"""

    def __init__(self, path: Path):
        self.path = path
        self.items = []
        self.lock = threading.Lock()
        # 进行中的传输租约：code -> {"key", "exp", "active"}
        # 用于「下载一次」的续传/多段，不写进 tokens.json（重启即失效）
        self.leases = {}
        self._load()

    def _load(self):
        try:
            # utf-8-sig：手改用记事本存过的 tokens.json 常带 BOM，
            # 按 utf-8 读会直接解析失败 → 全部口令被判作废
            data = json.loads(self.path.read_text(encoding="utf-8-sig"))
            if not isinstance(data, list):
                raise ValueError("tokens.json 顶层不是数组")
            items = []
            for x in data:
                if not isinstance(x, dict) or not x.get("code"):
                    continue
                # 手改 tokens.json 把 expires 写成 "2026-12-01"、uses 写成 "abc" 是常见事，
                # 不归一的话 _dead()/listing() 每轮抛异常，整个控制台跟着坏掉
                try:
                    item = dict(x)
                    item["code"] = str(item["code"])[:32]
                    item["created"] = int(float(item.get("created") or 0))
                    item["expires"] = int(float(item.get("expires") or 0))
                    item["uses"] = int(float(item.get("uses", -1)))
                    item["scopes"] = [str(s) for s in (item.get("scopes") or [])
                                      if isinstance(s, (str, int, float))][:20]
                    item["label"] = str(item.get("label") or "")[:60]
                    item["note"] = str(item.get("note") or "")[:300]
                    # 允许在线播放的补充权限：noplay = 被关闭播放的路径。
                    # 旧口令没有这个字段（None）= 默认允许，不做迁移也安全。
                    noplay_raw = item.get("noplay")
                    item["noplay"] = (None if noplay_raw is None else
                                      [str(s) for s in (noplay_raw or [])
                                       if isinstance(s, (str, int, float))][:20])
                except (TypeError, ValueError, OverflowError):
                    log(f"tokens.json 里有一条字段类型不对，已跳过：{x.get('code')!r}")
                    continue
                items.append(item)
            self.items = items
        except Exception as exc:
            if self.path.exists():
                log(f"tokens.json 解析失败（{exc}），全部口令作废处理；"
                    f"原始文件保留在 tokens.json.bak 备查")
                try:
                    shutil.copy2(self.path, self.path.with_suffix(".json.bak"))
                except OSError:
                    pass
            self.items = []

    def _save(self):
        try:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.items, ensure_ascii=False, indent=1),
                           encoding="utf-8")
            tmp.replace(self.path)
        except OSError as exc:
            log(f"口令文件写入失败：{exc}")

    @staticmethod
    def _dead(x, now):
        if int(x.get("uses", -1)) == 0:
            return True
        exp = float(x.get("expires") or 0)
        return bool(exp and exp <= now)

    def create(self, ttl, max_uses, label="", code="", scopes=None, note="",
               noplay=None, room=None):
        """建一条口令。code 非空表示用户自己指定，否则随机生成。返回 (条目, 错误)。

        noplay：被关闭「在线播放」的路径列表（只有 mkv 文件会出现在这里）；
        None 表示全部允许（默认）。
        room：一起看房间的口令，记下房间指向的那个文件，用来把权限收到单文件
        （否则为了看一部片，等于把整个分享目录都给出去了）。"""
        now = time.time()
        if code:
            # 自定义口令允许中文等文字字符（\w 在 Python3 默认按 Unicode 匹配），
            # 空白和标点仍去掉，URL 里会按 UTF-8 百分号编码，链接照常可用
            code = re.sub(r"[^\w\-]", "", code)[:32]
            if len(code) < 2:
                return None, "自定义口令至少 2 位，只能用文字（含中文）、数字、_ 和 -"
        else:
            code = self._new_code()
        scope_list = []
        for s in (scopes or []):
            s = str(s).strip()
            if s and s not in scope_list:
                scope_list.append(s[:260])
        # 2026-11-23 按要求放开「只留文字」：一项权限都不勾时，只要有留言就成立，
        # 这位访客打开链接只会看到这段话，任何目录 / 文件都进不去。
        if not scope_list and not str(note or "").strip():
            return None, ("权限和留言不能同时空着：勾一项「允许访问」分享内容，"
                          "或者写一段留言做纯文字链接")
        if not scope_list and int(max_uses) > 0:
            return None, ("只留文字的口令没有下载动作可以计数，「下载一次后失效」"
                          "用不上；改成按有效期失效，或者选「永久」")
        item = {
            "code": code,
            "created": int(now),
            "expires": int(now + ttl) if ttl > 0 else 0,
            "uses": int(max_uses) if max_uses else -1,
            "label": str(label or "")[:60],
            "scopes": scope_list,
            "note": str(note or "")[:300],
            "noplay": (None if noplay is None else
                       [s for s in noplay if s in scope_list]),
        }
        if room:
            item["room"] = str(room)[:1024]
        with self.lock:
            self.items = [x for x in self.items if not self._dead(x, now)]
            if any(x["code"] == code for x in self.items):
                return None, "这个口令已经存在了，换一个"
            self.items.append(item)
            self._save()
        return item, ""

    def _new_code(self):
        with self.lock:
            while True:
                code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(8))
                if not any(x["code"] == code for x in self.items):
                    return code

    def find(self, code):
        now = time.time()
        with self.lock:
            for x in self.items:
                if x["code"] == code and not self._dead(x, now):
                    return dict(x)
        return None

    def set_scopes(self, code, scopes, noplay=None, label=None, note=None):
        """改写口令的权限范围、控制台备注与给访客的留言。返回 (是否成功, 错误)。

        权限可以为空，但空权限必须配一段留言，成一条「只留文字」的链接；
        权限和留言同时空着才算什么都没给，直接拒绝（2026-11-23 放开纯文字口令）。
        空权限的口令没有下载动作，「下载一次」计时归到不限次，只能按有效期失效。
        noplay 为 None 表示这次不动「在线播放」开关（沿用旧值并取交集）。"""
        scope_list = []
        for s in (scopes or []):
            s = str(s).strip()
            if s and s not in scope_list:
                scope_list.append(s[:260])
        with self.lock:
            now = time.time()
            for x in self.items:
                if x["code"] == code and not self._dead(x, now):
                    # 这条留言是「改完以后」的那份：本次没传 note 就沿用旧值，
                    # 否则清空权限的同时也清空留言会得到一条什么都没有的链接。
                    final_note = (x.get("note") or "") if note is None else note
                    if not scope_list and not str(final_note).strip():
                        return False, ("权限和留言不能同时空着：想分享内容就勾一项，"
                                       "想只发文字就写一段留言")
                    x["scopes"] = scope_list
                    if not scope_list:
                        x["uses"] = -1
                        x["noplay"] = None
                    elif noplay is not None:
                        x["noplay"] = [s for s in noplay if s in scope_list]
                    elif x.get("noplay") is not None:
                        x["noplay"] = [s for s in (x.get("noplay") or [])
                                       if s in scope_list]
                    if label is not None:
                        x["label"] = label
                    if note is not None:
                        x["note"] = note
                    self._save()
                    return True, ""
        return False, "该口令不存在"

    def exists(self, code):
        """口令是否还存在（不看到期/次数），用于正在播放的会话鉴权。"""
        if not code:
            return False
        with self.lock:
            return any(x["code"] == code for x in self.items)

    def reserve_transfer(self, code, key, ttl=600):
        """下载/打包的「一次传输」预占。返回 (ok, reason, left)。

        reason: consumed / lease / unlimited / busy / exhausted / missing
        - 同一 key 正在传输：busy（并发第二个请求直接拒绝）
        - 同一 key 之前中断：lease（允许断点续传，不再扣次数）
        - 传完之后租约会删除，下一次下载才会重新扣次数
        """
        now = time.time()
        with self.lock:
            item = next((x for x in self.items if x["code"] == code), None)
            if item is None:
                return False, "missing", None
            lease = self.leases.get(code)
            if lease and (lease["exp"] <= now or lease["key"] != key):
                self.leases.pop(code, None)
                lease = None
            if lease:
                if lease.get("active"):
                    return False, "busy", int(item.get("uses", -1))
                lease["active"] = True
                # 续期：租约原本只在第一次预占时给 600 秒，大文件传到第 11 分钟
                # 或断线重连时就变成「链接无效」——正好卡在最大的文件上。
                lease["exp"] = now + ttl
                return True, "lease", int(item.get("uses", -1))
            uses = int(item.get("uses", -1))
            if uses == 0:
                return False, "exhausted", 0
            if uses > 0:
                item["uses"] = uses - 1
                self._save()
                self.leases[code] = {"key": key, "exp": now + ttl, "active": True}
                return True, "consumed", item["uses"]
            return True, "unlimited", None

    def finish_transfer(self, code, key, completed):
        if not code:
            return
        with self.lock:
            lease = self.leases.get(code)
            if not lease or lease["key"] != key:
                return
            if completed:
                self.leases.pop(code, None)
            else:
                lease["active"] = False
                # 中断的传输保留租约（一次性口令还能续传），同样要续期
                lease["exp"] = time.time() + 600

    def reserve_hls(self, code, key, ttl=6 * 3600):
        """在线播放按「一次播放」预占；同一文件的会话内分片不再扣。"""
        now = time.time()
        with self.lock:
            item = next((x for x in self.items if x["code"] == code), None)
            if item is None:
                return False, "missing"
            lease = self.leases.get(code)
            if lease and lease["key"] == key and lease["exp"] > now:
                return True, "lease"
            uses = int(item.get("uses", -1))
            if uses == 0:
                return False, "exhausted"
            if uses > 0:
                item["uses"] = uses - 1
                self._save()
            self.leases[code] = {"key": key, "exp": now + ttl, "active": False}
            return True, "unlimited" if uses < 0 else "consumed"

    def lease_valid(self, code, key):
        now = time.time()
        with self.lock:
            lease = self.leases.get(code)
            return bool(lease and lease["key"] == key and lease["exp"] > now)

    def has_lease(self, code):
        """该口令是否还有未过期的传输租约（用于放行续传请求的鉴权阶段）。"""
        now = time.time()
        with self.lock:
            lease = self.leases.get(code)
            return bool(lease and lease["exp"] > now)

    def release(self, code, key=None):
        if not code:
            return
        with self.lock:
            lease = self.leases.get(code)
            if lease and (key is None or lease["key"] == key):
                self.leases.pop(code, None)

    def refund(self, code):
        """起步失败时把刚扣掉的一次还回去（只对有限次口令有效）。"""
        if not code:
            return
        with self.lock:
            for x in self.items:
                if x["code"] == code and int(x.get("uses", -1)) >= 0:
                    x["uses"] = int(x["uses"]) + 1
                    self._save()
                    return

    def prune_leases(self):
        now = time.time()
        with self.lock:
            dead = [c for c, l in self.leases.items()
                    if l["exp"] <= now or not any(x["code"] == c for x in self.items)]
            for c in dead:
                self.leases.pop(c, None)

    def revoke(self, code):
        with self.lock:
            before = len(self.items)
            self.items = [x for x in self.items if x["code"] != code]
            if len(self.items) != before:
                self.leases.pop(code, None)
                self._save()
                return True
        return False

    def listing(self):
        now = time.time()
        out = []
        with self.lock:
            for idx, x in enumerate(self.items):
                if self._dead(x, now):
                    continue
                item = dict(x)
                item["left"] = int(x["expires"] - now) if x.get("expires") else 0
                out.append((item, idx))
        # 新的在前。created 只精确到秒，连点生成两条会撞同一秒——
        # 用写入顺序（items 是 append 的）兜底，否则看起来像旧的排前面。
        out.sort(key=lambda p: (p[0].get("created") or 0, p[1]), reverse=True)
        return [p[0] for p in out]


class Activity:
    """记录谁在下载、传到哪、多快。公网侧每次传输都过这里。"""

    def __init__(self, keep=40):
        self.lock = threading.Lock()
        self.active = {}
        self.done = []
        self.keep = keep
        self.total_bytes = 0
        self.total_count = 0
        self._seq = 0
        # 全局速度历史（B/s），每秒采一个点，供控制台画曲线。
        # 由独立线程采样：不开控制台时曲线也是连续的，不依赖页面轮询。
        self.rate_hist = collections.deque(maxlen=600)
        self._last_rate_t = 0.0
        # 应用层网络流量（控制台性能卡片的上行/下行）：发出=下载/播放/打包，
        # 收到=访客上传；和进程树 CPU/内存一样每秒算一次速率
        self.tx_total = 0
        self.rx_total = 0
        self.tx_rate = 0.0
        self.rx_rate = 0.0
        self._net_t = time.monotonic()
        self._net_tx = 0
        self._net_rx = 0
        threading.Thread(target=self._sampler, daemon=True).start()

    def _sampler(self):
        while True:
            time.sleep(1.0)
            try:
                with self.lock:
                    now = time.time()
                    total = 0.0
                    for it in self.active.values():
                        # 传输停了一段时间就把速度归零：progress() 只在有数据时更新
                        # speed，播放暂停/停止后它就不再被调，speed 会卡在最后一次的
                        # 值（网速曲线一直挂 55.3MB/s 那种）。这里按「距上次传输」衰减
                        # 归零，让曲线在真正停传后回落到 0。
                        if now - it.get("_lt", now) > 2.0:
                            it["speed"] = 0.0
                        total += it.get("speed", 0.0)
                    self.rate_hist.append(int(total))
                    self._last_rate_t = now
                    mono = time.monotonic()
                    dt = mono - self._net_t
                    if dt > 0.2:
                        self.tx_rate = max(0.0, (self.tx_total - self._net_tx) / dt)
                        self.rx_rate = max(0.0, (self.rx_total - self._net_rx) / dt)
                        self._net_t = mono
                        self._net_tx = self.tx_total
                        self._net_rx = self.rx_total
            except Exception:
                pass

    def rx_add(self, n):
        """记一笔「从访客收到的字节」（上传）。"""
        try:
            n = int(n)
        except (TypeError, ValueError):
            return
        if n <= 0:
            return
        with self.lock:
            self.rx_total += n

    def net_rates(self):
        with self.lock:
            return {"tx_rate": round(self.tx_rate, 1),
                    "rx_rate": round(self.rx_rate, 1)}

    def start(self, ip, name, size, kind=""):
        """kind："hls" = 在线播放（总量未知，边转边播）；空 = 普通下载/打包。"""
        with self.lock:
            self._seq += 1
            i = self._seq
            now = time.time()
            self.active[i] = {"id": i, "ip": ip, "name": name, "size": size,
                              "kind": kind, "sent": 0, "t0": now,
                              "_lt": now, "_lb": 0, "speed": 0.0}
            return i

    def progress(self, i, sent):
        with self.lock:
            it = self.active.get(i)
            if not it:
                return
            now = time.time()
            if sent > it.get("sent", 0):
                self.tx_total += sent - it.get("sent", 0)
            it["sent"] = sent
            dt = now - it["_lt"]
            if dt >= 0.3:
                it["speed"] = max(0.0, (sent - it["_lb"]) / dt)
                it["_lt"], it["_lb"] = now, sent

    def finish(self, i, ok=True, size=None, sent=None):
        with self.lock:
            it = self.active.pop(i, None)
            if not it:
                return
            if sent is not None:
                if sent > it.get("sent", 0):
                    self.tx_total += sent - it.get("sent", 0)
                it["sent"] = sent
            if size is not None:
                it["size"] = size
            dt = max(0.001, time.time() - it["t0"])
            it["dur"] = dt
            it["speed"] = it["sent"] / dt
            it["ok"] = ok and (it["size"] == 0 or it["sent"] >= it["size"])
            it["end"] = time.time()
            for k in ("_lt", "_lb"):
                it.pop(k, None)
            self.done.append(it)
            self.done = self.done[-self.keep:]
            if it["sent"] > 0:
                self.total_bytes += it["sent"]
                self.total_count += 1

    def snapshot(self):
        now = time.time()
        with self.lock:
            act, done = [], []
            for it in self.active.values():
                d = {k: v for k, v in it.items() if not k.startswith("_")}
                d["elapsed"] = round(now - it["t0"], 1)
                d["pct"] = int(it["sent"] * 100 / it["size"]) if it["size"] else 0
                act.append(d)
            done = [{k: v for k, v in x.items() if not k.startswith("_")}
                    for x in reversed(self.done[-12:])]
            # rate_hist 由独立线程每秒 append：必须在锁内拷贝，
            # 否则迭代 deque 途中被 append 会抛 RuntimeError（deque mutated）
            rate = list(self.rate_hist)[-180:]
            total_bytes, total_count = self.total_bytes, self.total_count
        # 归属地查询有磁盘 IO（首次加载 11MB xdb），放到锁外做，
        # 否则传输线程的 progress() 会被 snapshot 卡住
        for d in act:
            d["region"] = ip_region(d["ip"])
        for d in done:
            d["region"] = ip_region(d["ip"])
        return {"active": act, "done": done,
                "total_bytes": total_bytes, "total_count": total_count,
                "rate_hist": rate}


class Viewers:
    """「文件分享」里谁在看视频、看到哪（控制台「性能计量」卡片用）。

    两种来源：
    · 播放页（_play_page，直连 mp4 与 HLS 都会走这里）：页面 JS 每 2 秒上报
      currentTime / duration，进度准确；每个页面一个 viewer id，同一 IP 多开也分开统计。
    · 浏览器原生直连打开的视频（直接点 /d/xxx.mp4、/x/...）：没有页面脚本可上报，
      服务端按 Range / 已发送字节推算进度，标 approx；同一 IP 同一文件算一个。
    超过 TTL 没心跳的自动清掉（暂停时播放页仍在发心跳，会保留并标「已暂停」）。"""

    PAGE_TTL = 15.0
    DIRECT_TTL = 20.0
    MAX_ITEMS = 200

    def __init__(self):
        self.lock = threading.Lock()
        self.items = {}      # key -> entry
        self.pages = {}      # vt -> {"path", "name", "ts"}

    def register_page(self, vt, path, name):
        now = time.time()
        with self.lock:
            if len(self.pages) > 200:
                self.pages = {k: v for k, v in self.pages.items()
                              if now - float(v.get("ts") or 0) < 86400}
            self.pages[vt] = {"path": str(path), "name": str(name), "ts": now}

    def page_target(self, vt):
        with self.lock:
            rec = self.pages.get(str(vt or ""))
        if not rec:
            return None
        if time.time() - float(rec.get("ts") or 0) > 86400:
            return None
        return rec

    def _put(self, key, entry):
        with self.lock:
            if len(self.items) >= self.MAX_ITEMS and key not in self.items:
                now = time.time()
                for k in [k for k, v in self.items.items()
                          if now - float(v.get("updated") or 0) > 60]:
                    self.items.pop(k, None)
                if len(self.items) >= self.MAX_ITEMS:
                    return
            self.items[key] = entry

    def report_page(self, vt, vid, ip, code, t, dur, paused, bye=False):
        key = "p|%s|%s" % (vt, vid)
        if bye:
            # 先按 key 摘掉：页面令牌过期/被清理时也要能收尾，别留幽灵条目
            with self.lock:
                self.items.pop(key, None)
            return True
        target = self.page_target(vt)
        if not target:
            return False
        try:
            t = max(0.0, float(t or 0.0))
            dur = max(0.0, float(dur or 0.0))
        except (TypeError, ValueError):
            t, dur = 0.0, 0.0
        if dur > 48 * 3600:
            dur = 0.0
        self._put(key, {
            "key": key, "path": target["path"], "name": target["name"],
            "ip": ip, "code": str(code or ""),
            "t": t, "dur": dur, "pos": (t / dur) if dur > 0 else 0.0,
            "paused": bool(paused), "approx": False, "updated": time.time(),
            "mode": "page",
        })
        return True

    def report_direct(self, ip, path, name, pos, dur, code):
        try:
            pos = min(1.0, max(0.0, float(pos or 0.0)))
            dur = max(0.0, float(dur or 0.0))
        except (TypeError, ValueError):
            pos, dur = 0.0, 0.0
        if dur > 48 * 3600:
            dur = 0.0
        key = "d|%s|%s" % (ip, str(path))
        self._put(key, {
            "key": key, "path": str(path), "name": str(name),
            "ip": ip, "code": str(code or ""),
            "t": pos * dur if dur > 0 else 0.0, "dur": dur, "pos": pos,
            "paused": False, "approx": True, "updated": time.time(),
            "mode": "direct",
        })

    def snapshot(self, label_of=None, dur_of=None):
        now = time.time()
        with self.lock:
            if len(self.pages) > 200:
                self.pages = {k: v for k, v in self.pages.items()
                              if now - float(v.get("ts") or 0) < 86400}
            raw, dead = [], []
            for k, it in self.items.items():
                ttl = self.PAGE_TTL if it.get("mode") == "page" else self.DIRECT_TTL
                if now - float(it.get("updated") or 0) > ttl:
                    dead.append(k)
                    continue
                raw.append(dict(it))
            for k in dead:
                self.items.pop(k, None)
        groups = {}
        total = 0
        for it in raw:
            # 归属地查询有磁盘 IO（首次读 xdb），放锁外
            it["region"] = ip_region(it.get("ip") or "")
            who = ""
            if label_of is not None:
                try:
                    who = str(label_of(it.get("code") or "") or "")
                except Exception:
                    who = ""
            dur = float(it.get("dur") or 0.0)
            pos = float(it.get("pos") or 0.0)
            # 直连视频的时长是后台 ffprobe 补的：探出来之前先按百分比；
            # 快照时再从缓存里补一次，下一轮就能显示「时间 / 总时长」
            if dur <= 0 and it.get("mode") == "direct" and dur_of is not None:
                try:
                    dur = float(dur_of(it.get("path") or "") or 0.0)
                except Exception:
                    dur = 0.0
            if dur > 0:
                if it.get("mode") == "direct" and float(it.get("t") or 0.0) <= 0:
                    t = min(dur, max(0.0, pos * dur))
                else:
                    t = min(dur, max(0.0, float(it.get("t") or 0.0)))
                pos = min(1.0, max(0.0, t / dur))
                pct = round(pos * 100.0, 1)
            else:
                t = 0.0
                pct = round(min(1.0, max(0.0, pos)) * 100.0, 1)
            gkey = it["path"]
            g = groups.get(gkey)
            if g is None:
                g = groups[gkey] = {"path": gkey, "name": it["name"],
                                    "viewers": []}
            g["viewers"].append({
                "ip": it.get("ip") or "", "region": it.get("region") or "",
                "who": who, "t": round(t, 1), "dur": round(dur, 1),
                "pct": pct, "paused": bool(it.get("paused")),
                "approx": bool(it.get("approx")),
                "mode": it.get("mode") or "",
            })
            total += 1
        glist = sorted(groups.values(),
                       key=lambda g: (-len(g["viewers"]), g["name"]))
        for g in glist:
            g["viewers"].sort(key=lambda v: (v["ip"], -v["t"]))
            g["count"] = len(g["viewers"])
        return {"total": total, "groups": glist}


class _GpuMeter:
    """Windows PDH 的 GPU Engine 计数器，按 PID 统计显卡利用率（0~100%）。

    没有该计数器（老系统 / 虚拟机 / 部分驱动）或非 Windows 时 util() 返回 None，
    面板显示「—」。PdhAddEnglishCounterW 让中文系统也能按英文计数名添加。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._ok = False
        self._lib = None
        self._q = None
        self._c = None
        self._item_cls = None
        self._init()

    def _init(self):
        if os.name != "nt":
            return
        try:
            import ctypes as C
            lib = C.WinDLL("pdh")
            H, D = C.c_void_p, C.c_ulong
            lib.PdhOpenQueryW.argtypes = [C.c_wchar_p, C.c_size_t, C.POINTER(H)]
            lib.PdhOpenQueryW.restype = D
            lib.PdhAddEnglishCounterW.argtypes = [H, C.c_wchar_p, C.c_size_t,
                                                  C.POINTER(H)]
            lib.PdhAddEnglishCounterW.restype = D
            lib.PdhCollectQueryData.argtypes = [H]
            lib.PdhCollectQueryData.restype = D
            lib.PdhGetFormattedCounterArrayW.argtypes = [
                H, D, C.POINTER(D), C.POINTER(D), C.c_void_p]
            lib.PdhGetFormattedCounterArrayW.restype = D
            lib.PdhCloseQuery.argtypes = [H]
            lib.PdhCloseQuery.restype = D

            class _Val(C.Structure):
                class _U(C.Union):
                    _fields_ = [("doubleValue", C.c_double),
                                ("largeValue", C.c_longlong),
                                ("longValue", C.c_long),
                                ("AnsiStringValue", C.c_char_p),
                                ("WideStringValue", C.c_wchar_p)]
                _anonymous_ = ("u",)
                _fields_ = [("CStatus", D), ("u", _U)]

            class _Item(C.Structure):
                _fields_ = [("szName", C.c_wchar_p), ("FmtValue", _Val)]

            q, c = H(), H()
            if lib.PdhOpenQueryW(None, 0, C.byref(q)) != 0:
                return
            if lib.PdhAddEnglishCounterW(
                    q, r"\GPU Engine(*)\Utilization Percentage", 0,
                    C.byref(c)) != 0:
                lib.PdhCloseQuery(q)
                return
            if lib.PdhCollectQueryData(q) != 0:
                lib.PdhCloseQuery(q)
                return
            self._lib, self._q, self._c = lib, q, c
            self._item_cls = _Item
            self._ok = True
        except Exception:
            self._ok = False

    def util(self, pids):
        if not self._ok:
            return None
        pids = {int(x) for x in pids}
        with self._lock:
            try:
                import ctypes as C
                lib = self._lib
                if lib.PdhCollectQueryData(self._q) != 0:
                    return None
                size, cnt = C.c_ulong(0), C.c_ulong(0)
                rc = lib.PdhGetFormattedCounterArrayW(
                    self._c, 0x00000200, C.byref(size), C.byref(cnt), None)
                # 0x800007D2 = PDH_MORE_DATA：先问大小，再取数组
                if rc != 0x800007D2:
                    return 0.0 if rc == 0 else None
                if size.value <= 0:
                    return 0.0
                buf = C.create_string_buffer(size.value)
                rc = lib.PdhGetFormattedCounterArrayW(
                    self._c, 0x00000200, C.byref(size), C.byref(cnt), buf)
                if rc != 0:
                    return None
                arr = C.cast(buf, C.POINTER(self._item_cls))
                total = 0.0
                for i in range(int(cnt.value)):
                    it = arr[i]
                    m = re.match(r"pid_(\d+)_", it.szName or "")
                    if not m or int(m.group(1)) not in pids:
                        continue
                    v = float(it.FmtValue.doubleValue)
                    if v > 0:
                        total += v
                return round(min(100.0, total), 1)
            except Exception:
                return None


class SysPerf:
    """ZerolFS 进程组（桌面壳 + 后端 + ffmpeg/natter 等子进程）资源占用。

    后台每秒采样一次：CPU%（按整机 100% 折算）、GPU%（PDH，多引擎求和封顶 100）、
    内存 RSS 合计。网络上下行由 Activity 的发送/接收字节计数提供。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._snap = {"ok": False, "cpu": 0.0, "gpu": None,
                      "mem_mb": 0.0, "mem_pct": 0.0, "procs": 0}
        self._ps = psutil
        self._prev_cpu = {}
        self._prev_t = None
        self._gpu = _GpuMeter()
        self._mem_total = 0
        if self._ps is not None:
            try:
                self._mem_total = int(self._ps.virtual_memory().total)
            except Exception:
                self._mem_total = 0
        threading.Thread(target=self._loop, daemon=True).start()

    def _procs(self):
        ps = self._ps
        if ps is None:
            return []
        try:
            me = ps.Process()
            root = me
            try:
                par = me.parent()
                if par is not None and (par.name() or "").lower() in (
                        "zerolfs.exe", "zerolfs-server.exe"):
                    root = par          # 壳拉起的后端：从壳主进程算整棵进程树
            except Exception:
                pass
            seen = {root.pid: root}
            try:
                for p in root.children(recursive=True):
                    seen[p.pid] = p
            except Exception:
                pass
            return list(seen.values())
        except Exception:
            return []

    def _loop(self):
        while True:
            try:
                self._sample()
            except Exception:
                pass
            time.sleep(1.0)

    def _sample(self):
        ps = self._ps
        now = time.monotonic()
        procs = self._procs()
        pids = {os.getpid()}
        rss = 0
        cpu_now = {}
        for p in procs:
            try:
                ct = p.cpu_times()
                cpu_now[p.pid] = float(ct.user) + float(ct.system)
            except Exception:
                continue
            pids.add(p.pid)
            try:
                rss += int(p.memory_info().rss)
            except Exception:
                pass
        cpu = 0.0
        pt = self._prev_t
        if pt is not None and now > pt and cpu_now:
            delta = 0.0
            for pid, v in cpu_now.items():
                old = self._prev_cpu.get(pid)
                if old is not None:
                    d = v - old
                    if d > 0:
                        delta += d
            ncpu = 1
            if ps is not None:
                try:
                    ncpu = ps.cpu_count() or 1
                except Exception:
                    ncpu = 1
            cpu = delta / (now - pt) * 100.0 / ncpu
        self._prev_cpu = cpu_now
        self._prev_t = now
        gpu = self._gpu.util(pids) if self._gpu is not None else None
        mem_pct = (rss * 100.0 / self._mem_total) if self._mem_total > 0 else 0.0
        snap = {"ok": ps is not None,
                "cpu": round(min(100.0, max(0.0, cpu)), 1),
                "gpu": gpu, "mem_mb": round(rss / 1048576.0, 1),
                "mem_pct": round(mem_pct, 2), "procs": len(pids)}
        with self._lock:
            self._snap = snap

    def snapshot(self):
        with self._lock:
            return dict(self._snap)


# ---------------------------------------------------------------- 样式

# ---- 全站配色 ----
# 只有这六个「同类控件」颜色可调，其余深浅色阶、透明层都从它们派生：
# 改一个颜色，按钮 / 链接 / 卡片 / 文字会一起协调地变，不会出现「按钮变了、
# 悬停还是旧色」的半截配色。配置存 config.json 的 theme 字段；
# 控制台顶部的「配色方案」按钮负责读取和保存。
THEME_DEFAULTS = {
    "bg":      "#0A0C10",   # 页面底色
    "surface": "#12151D",   # 卡片 / 面板
    "elev":    "#1A1F2B",   # 输入框、代码块、图标底
    "accent":  "#A9D3FF",   # 主色：按钮、链接、选中态
    "text":    "#F7FAFF",   # 正文
    "muted":   "#8E9AAD",   # 次要文字
}

_HEX_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")


def _hex_rgb(s):
    """'#abc' / '#AABBCC' → (r, g, b)；不是合法颜色返回 None。"""
    s = str(s or "").strip()
    if not _HEX_RE.match(s):
        return None
    s = s[1:]
    if len(s) == 3:
        s = "".join(c * 2 for c in s)
    return tuple(int(s[i:i + 2], 16) for i in (0, 2, 4))


def _rgb_hex(rgb):
    return "#%02X%02X%02X" % tuple(max(0, min(255, int(round(c)))) for c in rgb)


def _mix(a, b, w):
    """把 a 往 b 混 w（0=a，1=b），用来派生悬停色、描边色。"""
    ra = _hex_rgb(a) or (0, 0, 0)
    rb = _hex_rgb(b) or (255, 255, 255)
    w = max(0.0, min(1.0, float(w)))
    return _rgb_hex(tuple(ra[i] + (rb[i] - ra[i]) * w for i in range(3)))


def _rgba(hexcolor, alpha):
    rgb = _hex_rgb(hexcolor) or (0, 0, 0)
    return "rgba(%d,%d,%d,%s)" % (rgb[0], rgb[1], rgb[2], alpha)


def normalize_theme(raw):
    """把 config / 接口里的 theme 收成「只有六个合法颜色」的 dict。

    这些值最后会原样拼进 CSS，必须逐个校验成 #RGB/#RRGGBB 再落盘：
    否则 "bg": "red;}…</style><script>…" 就能在访客页面上执行脚本。
    """
    src = raw if isinstance(raw, dict) else {}
    out = {}
    for key, default in THEME_DEFAULTS.items():
        v = src.get(key)
        if not isinstance(v, str) or not _HEX_RE.match(v.strip()):
            out[key] = default
            continue
        v = v.strip()
        if len(v) == 4:                     # #abc → #AABBCC
            v = "#" + "".join(c * 2 for c in v[1:])
        out[key] = v.upper()
    return out


def theme_css(theme=None, glass=False):
    """把六个颜色展开成全站 CSS 变量（分享页 / 一起看 / 播放页共用）。

    glass=True 用在「有背景图」的页面：卡片和输入框底色改成半透明，
    背景图能从面板下面透出来；文字和边框不变，保证可读。
    """
    t = normalize_theme(theme)
    text, accent = t["text"], t["accent"]
    rgb_a = _hex_rgb(accent) or (169, 211, 255)
    lum = (0.299 * rgb_a[0] + 0.587 * rgb_a[1] + 0.114 * rgb_a[2]) / 255.0
    # 主色上的字：主色够亮配深字，够暗配浅字，避免按钮文字和底色糊在一起
    accent_ink = "#0A0C10" if lum > 0.55 else "#F7FAFF"
    # 底色是亮是暗决定「成功/错误」这组状态色和阴影：用户可以把背景改成
    # 浅色，亮红 #FF6B5E 放在白底上会刺眼且看不清，所以跟着换深一档。
    bg_rgb = _hex_rgb(t["bg"]) or (10, 12, 16)
    light = (0.299 * bg_rgb[0] + 0.587 * bg_rgb[1] + 0.114 * bg_rgb[2]) / 255.0 > 0.5
    ok = "#1B7F46" if light else "#43D17C"
    err = "#C0392B" if light else "#FF6B5E"
    err_bg = "rgba(192,57,43,.06)" if light else "rgba(255,107,94,.10)"
    err_line = "rgba(192,57,43,.30)" if light else "rgba(255,107,94,.32)"
    shadow = ("0 2px 10px rgba(10,12,16,.07)" if light
              else "0 2px 10px rgba(0,0,0,.45)")
    surface = _rgba(t["surface"], .72) if glass else t["surface"]
    elev = _rgba(t["elev"], .82) if glass else t["elev"]
    # 压在视频画面上的文字（一起看的 gate / 控制条）永远用浅色：
    # 浅色主题的 --text 是深色，放在黑色渐变上会看不见。
    on_media = "#F7FAFF" if light else text
    return (":root{\n"
            "  color-scheme:%s;\n"
            "  --bg:%s; --surface:%s; --elev:%s;\n"
            "  --text:%s; --muted:%s; --on-media:%s;\n"
            "  --accent:%s; --accent-ink:%s; --accent-line:%s;\n"
            "  --accent-hover:%s;\n"
            "  --link:%s; --link-hover:%s;\n"
            "  --ok:%s; --err:%s;\n"
            "  --wash:%s; --hover:%s; --track:%s;\n"
            "  --note-bg:%s; --note-line:%s; --note-text:%s;\n"
            "  --err-bg:%s; --err-line:%s;\n"
            "  --border:%s; --hairline:%s;\n"
            "  --glow:%s;\n"
            "  --shadow:%s;\n"
            '  --mono:"Cascadia Code","Consolas",ui-monospace,monospace;\n'
            "  --ease:cubic-bezier(.16,1,.3,1);\n"
            '  --sans:system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI","Microsoft YaHei UI","Microsoft YaHei",sans-serif;\n'
            "}\n") % (
                "light" if light else "dark",
                t["bg"], surface, elev,
                text, t["muted"], on_media,
                accent, accent_ink, accent,
                _mix(accent, text, 0.55),
                accent, text,
                ok, err,
                _rgba(accent, .14), _rgba(text, .05), _rgba(text, .14),
                _rgba(accent, .10), _rgba(accent, .30), accent,
                err_bg, err_line,
                _rgba(text, .10), _rgba(text, .20),
                _rgba(accent, .12),
                shadow,
            )


BASE_CSS = """*{box-sizing:border-box}
/* 正文用系统默认界面字体（system-ui 系）；只有 code/.mono/日志/路径等特殊固定内容才用 --mono。 */
body{margin:0;background:var(--bg);color:var(--text);font-family:var(--sans);
 font-size:14px;line-height:1.65}
button,input,select,textarea{font-family:inherit}
a{color:var(--link);text-decoration:none}
a:hover{color:var(--link-hover);text-decoration:underline}
.wrap{max-width:920px;margin:0 auto;padding:28px 18px 60px}
h1{font-size:20px;margin:0 0 4px;letter-spacing:.2px;
 padding-left:14px;border-left:3px solid var(--link)}
.sub{color:var(--muted);font-size:13px;margin-bottom:22px}
.card{background:var(--surface);border:1px solid var(--border);border-radius:12px;
 box-shadow:var(--shadow);margin-bottom:16px;overflow:hidden}
.card h2{font-size:13px;font-weight:600;color:var(--muted);letter-spacing:.4px;
 margin:0;padding:12px 16px;border-bottom:1px solid var(--border);text-transform:uppercase}
.card .body{padding:14px 16px}
th{font-size:12px;color:var(--muted);font-weight:600;text-align:left;padding:8px 10px;
 border-bottom:1px solid var(--border);white-space:nowrap}
td{padding:9px 10px;border-bottom:1px solid var(--border);vertical-align:middle}
tr:last-child td{border-bottom:none}
tr:hover td{background:var(--hover)}
.name{word-break:break-all}
.thumb{width:38px;height:38px;object-fit:cover;border-radius:6px;border:1px solid var(--hairline);
 vertical-align:middle;margin-right:9px;background:var(--elev)}
.ico{vertical-align:-2px;margin-right:8px}
.ibox{width:38px;height:38px;flex:0 0 38px;border-radius:6px;background:var(--wash);
 display:flex;align-items:center;justify-content:center}
.ibox .ico{margin:0}
.badge{width:38px;height:38px;flex:0 0 38px;border-radius:6px;background:var(--elev);
 color:var(--muted);display:flex;align-items:center;justify-content:center;
 font:600 10.5px/1 var(--mono);letter-spacing:.3px}
.list{display:block}
.item{display:flex;align-items:center;gap:12px;padding:11px 16px;
 border-bottom:1px solid var(--border)}
.item:last-child{border-bottom:none}
.item:hover{background:var(--hover)}
.iname{flex:1 1 auto;min-width:0}
.iname a{word-break:break-all;display:inline-block;color:var(--text)}
.iname a:hover{color:var(--link-hover)}
.imeta{font-size:12px;color:var(--muted);margin-top:2px;font-variant-numeric:tabular-nums}
.iact{display:flex;gap:6px;flex:0 0 auto;align-items:center}
@media (max-width:420px){
 .item{padding:10px 12px;gap:9px}
 .iact .btn{padding:5px 9px;font-size:12.5px}
}
.crumb{font-size:13px;color:var(--muted);margin:2px 0 12px}
.crumb a{color:var(--link)}
.crumb .sep{color:var(--muted);opacity:.5;margin:0 2px}
.size,.time{white-space:nowrap;color:var(--muted);font-variant-numeric:tabular-nums}
.btn{display:inline-block;padding:4px 11px;border-radius:7px;background:var(--accent);
 color:var(--accent-ink);border:1px solid var(--accent-line);
 font-size:13px;cursor:pointer;white-space:nowrap}
.btn:hover{background:var(--accent-hover);border-color:var(--accent-hover);color:var(--accent-ink);text-decoration:none}
.btn.ghost{background:transparent;color:var(--text);border:1px solid var(--hairline)}
.btn.ghost:hover{border-color:var(--link);color:var(--link);background:transparent}
.btn.warn{background:transparent;color:var(--err);border:1px solid var(--err-line)}
.btn.warn:hover{background:var(--err-bg)}
.btn:disabled{opacity:.45;cursor:not-allowed}
.input{width:100%;padding:9px 12px;border:1px solid var(--hairline);border-radius:9px;
 font-size:14px;outline:none;background:var(--elev);color:var(--text)}
.input:focus{border-color:var(--link);box-shadow:0 0 0 3px var(--wash)}
select.input{width:auto;min-width:150px;padding:7px 10px}
@media (max-width:480px){ .input,textarea{font-size:16px} }
.muted{color:var(--muted)}
/* 「提醒」卡片的分组要点列表 */
.empty{padding:38px 16px;text-align:center;color:var(--muted)}
.empty b{display:block;color:var(--text);margin-bottom:6px;font-size:15px}
code{background:var(--elev);padding:1px 5px;border-radius:5px;font-size:12.5px;color:var(--text);
 font-family:var(--mono)}
.row{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.mono{font-family:var(--mono);font-size:13px;word-break:break-all;overflow-wrap:anywhere}
.tag{display:inline-block;font-size:11.5px;padding:1px 8px;border-radius:99px;
 background:var(--wash);color:var(--link);margin-right:6px}
.tag.gray{background:var(--elev);color:var(--muted)}
.footer{margin-top:26px;color:var(--muted);font-size:12px;text-align:center}
.note{background:var(--note-bg);border:1px solid var(--note-line);color:var(--note-text);
 border-radius:8px;padding:9px 12px;font-size:12.5px;margin-top:10px}
.msg{background:var(--err-bg);border:1px solid var(--err-line);border-radius:12px;
 padding:18px 20px;margin-bottom:16px;color:var(--text);white-space:pre-wrap;word-break:break-word}
.msg b{display:block;font-size:12px;letter-spacing:.4px;color:var(--err);margin-bottom:8px}
"""


WATCH_JS = r'''
(function(){
'use strict';
var W=window.WR||{};
var v=document.getElementById('v');
var hls=null, cid=null, st=null, lastVer=-1, lastPver=-1, lastCv=0;
// 上一次收到的状态锚点时间（服务端 wall）：它一变就说明锚点被重设过
var lastWall=null;
var isHost=false, drag=false, dragT=0, entering=false, ended=false, joined=false;
var SEG=2, lastGen=0, epSig='', subGen=0;
// 这一路转码是从源的第几秒开始转的（房主拖到没转好的地方时服务端会重建一路，
// 新的一路从目标前 2 秒起转，<video> 的 currentTime 又从 0 算起）。
// 所以：绝对位置 = currentTime + off，currentTime = 绝对位置 - off。
var off=(typeof W.start==='number')?W.start:0;
// 片头倒计时
var cdInt=null, cdUntil=0;
// 状态同步：优先 SSE，连不上退回长轮询
var es=null, esOpened=false, esFails=0, syncStarted=false, esRetryT=null;
// 服务端认下来的名字（房主就是署名，观众是填的昵称）；断线重连时要带回去，
// 不然在服务端眼里是个没名字的陌生人，只能显示成「访客N」
var myName='';
// 这台设备的身份（32 位 hex）：昵称、头像、配色都挂在它下面，换房间也认得。
// 存两处：localStorage（主）+ cookie（1 年，兜底）。只存 localStorage 的话，
// 用户一「清除浏览数据」（哪怕只清了本地存储）身份就没了，昵称头像全丢。
function ckGet(k){
  try{
    var m=document.cookie.match(new RegExp('(?:^|; )'+k+'=([^;]*)'));
    return m?decodeURIComponent(m[1]):'';
  }catch(e){ return ''; }
}
function ckSet(k,v){
  try{ document.cookie=k+'='+encodeURIComponent(v)+';path=/;max-age=31536000;samesite=lax'; }catch(e){}
}
function devId(lsKey){
  try{
    var v=localStorage.getItem(lsKey)||ckGet(lsKey);
    if(!/^[0-9a-f]{32}$/.test(v||'')){
      var a=new Uint8Array(16);
      (window.crypto||window.msCrypto).getRandomValues(a);
      v=Array.prototype.map.call(a,function(b){
        return ('0'+b.toString(16)).slice(-2);
      }).join('');
    }
    try{ localStorage.setItem(lsKey,v); }catch(e){}
    ckSet(lsKey,v);
    return v;
  }catch(e){ return ckGet(lsKey)||''; }
}
var VID=devId('fs_vid');
// 设备私钥：资料/头像写入时要它。和 VID 分开存——VID 会广播出去，这个不会。
var VKEY=devId('fs_vkey');

function $(id){return document.getElementById(id);}
function sleep(ms){return new Promise(function(r){setTimeout(r,ms);});}
function toAbs(local){ return (local||0)+off; }
function toLocal(abs){ var t=(abs||0)-off; return t>0?t:0; }
// 播放头换算一律以「本地收到 state 的时刻」为基准（见 onState 里的 lw）。
// 以前拿 state.wall 当「服务端现在几点」来估时钟，可那个字段是「上次开播/拖动的
// 锚点时间」，估着估着目标位置就冻在锚点上，画面每隔几秒往回跳一次。
function pad(n){return n<10?'0'+n:''+n;}
function fmt(s){
  s=Math.max(0,Math.floor(s||0));
  var h=Math.floor(s/3600), m=Math.floor(s%3600/60), x=s%60;
  return h? h+':'+pad(m)+':'+pad(x) : m+':'+pad(x);
}
// 步长文案：5 / 7.5（别显示成 5.0）
function fmtStep(s){
  s=+s||5;
  return (Math.abs(s*10-Math.round(s)*10)>0.5)?s.toFixed(1):String(Math.round(s));
}
var _ht=null, _playWarnT=0;
// 自己刚按过暂停的时刻：这之后两秒内别自动续播，否则会和手上的操作抢
var userPauseAt=0;
function hint(msg){
  var el=$('hint');
  if(!el) return;
  el.textContent=msg||'';
  el.style.display=msg?'block':'none';
  if(_ht) clearTimeout(_ht);
  if(msg){
    _ht=setTimeout(function(){el.style.display='none';},5000);
    // 提示挂在控制条里，而全屏时控制条会自动淡出——淡出状态下弹出的
    // 「正在定位…」「这段还没转好」等于没弹，先把控制条叫回来
    ctlShow();
  }
}
function hkey(){
  var h=location.hash||'';
  return h.indexOf('#h=')===0?h.slice(3):'';
}
// 观众昵称：存 localStorage，填过一次以后刷新/重进都不再弹。
// 只在「非房主」时调用——房主就是 owner，不用填。
function nick(){
  var k='fs_nick';
  try{
    var old=localStorage.getItem(k);
    if(old&&old.trim()) return old.trim().slice(0,16);
  }catch(e){}
  var n='';
  try{ n=(prompt('给自己起个昵称，房主能看到是谁进来了','')||'').trim(); }catch(e){}
  n=n.slice(0,16)||'观众';
  try{ localStorage.setItem(k,n); }catch(e){}
  return n;
}
// 改了昵称要能同步到所有人：服务端更新成员名 + ver+1，其他人 poll 后实时看到。
// 以前用 window.prompt()，部分浏览器会静默忽略（点了没反应），改成页内小弹层。
function renameMe(){
  if(!cid||!joined) return;
  if(_pop){ closePop(); return; }        // 已经开着 → 再点一次收起
  var old='';
  try{ old=localStorage.getItem('fs_nick')||''; }catch(e){}
  var me=meMember();
  if(me && me.name) old=me.name;
  var btn=document.querySelector('#peers .pacts [data-act="rename"]');
  openPop(btn||document.body, function(box){
    box.innerHTML='<div class="popttl">改昵称</div>'
      +'<input class="popin" id="popName" maxlength="16" value="'+escHtml(old)+'">'
      +'<div class="popfoot"><button class="pbtn" id="popOk">确定</button></div>';
    var inp=box.querySelector('#popName');
    setTimeout(function(){ try{ inp.focus(); inp.select(); }catch(e){} },20);
    function ok(){
      var n=(inp.value||'').trim().slice(0,16);
      if(!n){ hint('昵称不能为空'); return; }
      closePop();
      if(n!==old) renameSave(n);
    }
    box.querySelector('#popOk').onclick=ok;
    inp.onkeydown=function(e){
      if(e.key==='Enter'){ e.preventDefault(); ok(); }
      else if(e.key==='Escape'){ e.preventDefault(); closePop(); }
    };
  });
}
function renameSave(n){
  try{ localStorage.setItem('fs_nick',n); }catch(e){}
  // 走个人资料：改完存到这台设备名下，换房间、下次再来都还是这个名字
  var url = VID ? '/api/profile?k='+encodeURIComponent(W.k)
                : '/watch/'+W.rid+'/nick?k='+encodeURIComponent(W.k);
  var body = VID ? {vid:VID,name:n,vkey:VKEY} : {c:cid,name:n,s:memberSec};
  fetch(url,{
    method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify(body)
  }).then(function(r){return r.json();}).then(function(j){
    if(!j.ok){ hint(j.msg||'改名没生效'); return; }
    myName=n;
    hint('昵称已改成「'+n+'」');
  }).catch(function(){ hint('网络断了，改名可能没生效'); });
}
// 观众手动对齐一次房主进度（进度条只有房主能拖，这里给观众一个主动同步的口子）
function syncNow(){
  if(!st||ended) return;
  applyPlayback(st,true);
  hint('已同步到房主当前进度');
}
function loadMedia(src,isHls){
  if(hls){ try{hls.destroy();}catch(e){} hls=null; }
  try{ var _ts=v.querySelectorAll('track'); for(var _i=0;_i<_ts.length;_i++) _ts[_i].remove(); }catch(e){}
  W.src=src; W.hls=!!isHls;
  if(!src) return;
  if(isHls&&W.sub&&src.indexOf('index.m3u8')>=0){
    var subUrl=W.src.replace('index.m3u8','sub.vtt');
    // 代次标记：频繁拖动会连续重建多路，每一路都起一个 fetch 轮询去等它自己的
    // sub.vtt。字幕文件扫全片要十几秒，多路并发时旧一路的字幕可能比新一路还晚
    // 生成——若让旧轮询把旧字幕挂上去，它的时间戳基准（旧起点）和当前这路视频
    // 对不上，字幕就永远匹配不到 currentTime，表现为「一直没字幕」。只认最新代次。
    var myGen=++subGen;
    (function waitSub(n){
      fetch(subUrl).then(function(r){
        if(r.ok){ if(myGen===subGen) attachSub(subUrl); return; }
        if(myGen===subGen&&n<40) setTimeout(function(){waitSub(n+1);},3000);
      }).catch(function(){ if(myGen===subGen&&n<40) setTimeout(function(){waitSub(n+1);},3000); });
    })(0);
  }
  // Safari / iOS 用引擎自带的 HLS：hls.js 走 MSE，Safari 的 MSE 解不了 HEVC，
  // 原生 HLS 反而能硬解，还支持 AirPlay
  var _saf=/safari/i.test(navigator.userAgent)
    &&!/chrome|chromium|edg|crios|fxios/i.test(navigator.userAgent);
  if(isHls&&!_saf&&window.Hls&&window.Hls.isSupported()){
    hls=new window.Hls({enableWorker:false,maxBufferLength:60,backBufferLength:30,startPosition:0});
    hls.on(window.Hls.Events.ERROR,function(e,d){
      if(!d||!d.fatal) return;
      // 正在拖进度条时出现 404 属于正常：松手后服务端会重建那一段
      if(drag) return;
      if(d.type==='networkError'){
        // 分片 404 = 这段还没转到这里，或者会话已经空闲被清理；
        // m3u8 5xx = 转码整个挂了（内存/显卡不够最常见）。
        // 以前一律说「内存或显卡不够」，明明刷新一下就能恢复的情况也被吓一跳。
        fetch(W.src).then(function(r){
          if(r.ok){ hint('这段还没转好，等一会儿，或者让房主往回拖一点'); return; }
          if(r.status===404||r.status===403){
            hint('播放会话已经结束（长时间没请求会自动清理）：刷新页面就能接着看');
            return;
          }
          hint('转码失败：这台机器的内存或显卡不够，详情看控制器的日志');
        }).catch(function(){ hint('播放出错（'+d.type+'）'); });
        return;
      }
      hint('播放出错（'+d.type+'）');
    });
    hls.loadSource(src);
    hls.attachMedia(v);
  }else{ v.src=src; }
}
// 字幕文件确认就绪后，把它挂成一个默认显示的 <track>。sub.vtt 的时间轴是源片的
// 绝对时间（从片头起算）；拖动重建换流后视频 currentTime 会从新起点重新走，字幕
// 会因此偏一个 off —— 这是 <track> 的固有行为，属已知限制（重建那一下字幕短暂错位，
// 回到片头或下一集就恢复）
function attachSub(u){
  var _ts=v.querySelectorAll('track');for(var _i=0;_i<_ts.length;_i++)_ts[_i].remove();
  var _t2=document.createElement('track');
  _t2.kind='subtitles';_t2.label='中文';_t2.srclang='zh';_t2.default=true;
  _t2.addEventListener('load',function(){try{_t2.track.mode='showing';}catch(e){}});
  _t2.src=u; v.appendChild(_t2);
  // 兜底：个别浏览器/时序下 load 事件不触发或 default 不生效，字幕会一直停在
  // disabled。这里延迟再强制切到「显示」，保证 track 一定进入 showing。
  setTimeout(function(){
    try{ if(_t2.track && _t2.track.mode!=='showing') _t2.track.mode='showing'; }catch(e){}
  }, 800);
}
function initPlayer(){ loadMedia(W.src,W.hls); }
function ctl(d){
  var body={op:d.op};
  if(d.t!=null) body.t=d.t;
  // 服务端靠 cid 认出「这句话是谁说的」，不发的话聊天一律显示「访客」
  if(cid) body.c=cid;
  if(memberSec) body.s=memberSec;
  body.h=hkey();
  return fetch('/watch/'+W.rid+'/ctl?k='+encodeURIComponent(W.k),{
    method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify(body)
  }).then(function(r){return r.json();}).then(function(j){
    if(j&&!j.ok){ hint(j.msg||'操作没生效'); return; }
    if(j&&j.note) hint(j.note);
    if(j&&j.state){ lastVer=j.state.ver; onState(j.state); }
  }).catch(function(){ hint('网络断了，操作可能没生效'); });
}
function WR_step(dir){
  if(!st||ended) return;
  // 以本地播放头为准：st.t 是「上一次操作时的锚点」，用它加减会跳回老位置
  var cur=toAbs((typeof v.currentTime==='number'&&!isNaN(v.currentTime))?v.currentTime:0);
  var step=(W.step||5);
  var dur=st.duration||(isFinite(v.duration)?v.duration:0)||0;
  var t=Math.max(0,Math.min(dur||1e9, cur+dir*step));
  if(isHost){
    // 先本地跳，再广播：服务端回来的状态不会再纠正房主的播放头，等他回包才有反应就迟了
    try{ v.currentTime=toLocal(t); }catch(e){}
    ctl({op:'seek', t:t});
    return;
  }
  // 观众：只动自己这台（不打扰别人），点「同步」再回到房主进度。
  // 5 秒内不自动纠偏：否则每秒的对齐循环会立刻把人拉回去，看起来像按坏了。
  window.__localSkip = Date.now()/1000 + 5;
  try{ v.currentTime=toLocal(t); }catch(e){}
  hint('本地'+(dir>0?'前进':'后退')+' '+fmtStep(step)+' 秒（5 秒后自动跟随），点「同步」立刻回到房主进度');
}
window.WR_step=WR_step;
// 聊天里那一行的头像：和观众列表同一套素材（上传过的用图，没传过用首字）
function chatAvatar(m){
  // 用 Array.from 取第一个「字符」：slice(0,1) 会把 emoji 切成半个代理对，头像位置显示成乱码
  var ini=escHtml((Array.from(m.name||'?')[0])||'?');
  if(m.avatar) return '<img class="cav" src="'+escHtml(m.avatar)+'" alt="">';
  return '<span class="cav cav-t" style="background:'
    +escHtml(m.color||'#59616e')+'">'+ini+'</span>';
}
function renderChat(m){
  var box=$('chatlog'); if(!box) return;
  var div=document.createElement('div');
  div.className='cline';
  // 昵称色跟着发消息的人走（他自己挑的，默认白）；消息里带的是当时的头像/颜色，
  // 所以中途改名换色也不会把历史消息一起改掉。
  div.innerHTML=chatAvatar(m)
    +'<span class="ctext"><span class="cname" style="color:'
    +escHtml(m.nick_color||'#ffffff')+'">'+escHtml(m.name||'')+':</span>'
    +escHtml(m.text||'')+'</span>';
  if(fsNow()){
    // 全屏浮层：老消息在上、新消息往下长，最新的贴着底部输入栏
    box.appendChild(div);
    box.scrollTop=box.scrollHeight;
    fitFsChat();
    return;
  }
  // 非全屏：从新往旧，新消息插到最上面，最新一条紧贴输入栏。
  // 正在往上翻历史的时候别把它拽回顶部——按插入高度补一次 scrollTop，
  // 视觉上位置不动（否则老消息会「跳」一下）。
  var atTop=box.scrollTop<8;
  var h0=box.scrollHeight;
  box.insertBefore(div, box.firstChild);
  if(atTop) box.scrollTop=0;
  else box.scrollTop=box.scrollTop+(box.scrollHeight-h0);
}
// 全屏浮层只露最近 10 条，更早的往上滚轮翻——消息一多整块就压在画面上。
// 十行的高度不是常量（每条可能折行），所以按实际 DOM 量一次，窗口变了再量。
function fitFsChat(){
  var box=$('chatlog'); if(!box) return;
  if(!fsNow()){ if(box.style.maxHeight) box.style.maxHeight=''; return; }
  var kids=box.children, n=kids.length;
  if(n<=10){                       // 十条以内不限高，交给 flex 撑满
    if(box.style.maxHeight) box.style.maxHeight='';
    box.scrollTop=box.scrollHeight;
    return;
  }
  var first=kids[n-10], last=kids[n-1];
  // offsetTop 已经带上了条目之间的 margin，第一个再补 3px 的上边距
  var h=(last.offsetTop+last.offsetHeight)-first.offsetTop+6;
  box.style.maxHeight=Math.max(48,Math.round(h))+'px';
  box.scrollTop=box.scrollHeight;
}
// 进出全屏时聊天顺序是反的（非全屏新→旧，全屏旧→新）：把现有节点翻一次，
// 否则已经显示的消息会一直保持进门时的顺序。
function flipChatOrder(){
  var box=$('chatlog'); if(!box) return;
  var kids=Array.prototype.slice.call(box.children);
  for(var i=0;i<kids.length;i++) box.insertBefore(kids[i], box.firstChild);
  box.scrollTop=fsNow()?box.scrollHeight:0;
  fitFsChat();
}
function focusChatInput(){
  var inp=$('chatin'); if(!inp) return;
  // preventScroll：别让浏览器为了露出输入框去滚页面——
  // 以前按下回车整块聊天会「往上跳一下」，就是这一下自动滚动造成的
  try{ inp.focus({preventScroll:true}); }
  catch(e){ try{ inp.focus(); }catch(_e){} }
}
function WR_chat(){
  if(!joined) return;
  var inp=$('chatin'), cc=$('chatcard');
  if(!inp||!cc) return;
  var t=(inp.value||'').trim();
  if(!t){
    // 没打字再按一次回车 = 取消输入：全屏下整行收起（非全屏常驻，nocode 不生效）
    cc.classList.remove('typing');
    try{ if(document.activeElement===inp) inp.blur(); }catch(e){}
    cc.classList.add('nocode');
    idleRestart(1200);
    return;
  }
  inp.value='';
  ctl({op:'chat', t:t});
  // 发完就收：全屏下输入栏收回去（占位留着，记录不动）
  // 想接着说再按一下回车就回来
  cc.classList.remove('typing');
  try{ if(document.activeElement===inp) inp.blur(); }catch(e){}
  cc.classList.add('nocode');
  idleRestart(1200);
}
window.WR_chat=WR_chat;
// 回车的第一下：把光标送进聊天框（收起着的先展开）
function chatFocus(){
  var cc=$('chatcard');
  if(!cc) return;
  // 只把聊天区叫回来，**不碰控制条**：以前这里调 ctlShow()，
  // 结果按下回车想打字，进度条/控制条先弹出来挡一下
  if(cc.classList.contains('mini')) WR_chatmin();
  // 全屏空闲态下 .hide 还挂着：这里不去摘它——让它继续压着「聊天」标题和
  // 「收起」按钮（画面干净），只给输入栏那一行挂 .typing 让它显形。
  // 占位是常驻的，所以显形／隐身都不会再顶动上面的聊天记录。
  cc.classList.add('typing');
  // 先把样式算一遍：visibility:hidden → visible 是同一帧改的，不等一次重排
  // 直接 focus 会落空（光标进不去）。**别用 setTimeout 再 focus 一次**——
  // 那样发完消息 40ms 后焦点又被拽回输入框，空格/F 这些快捷键全被输入框吃掉，
  // 而且 hideBar 看成「还在打字」，标题和「收起」就永远藏不下去了。
  try{ void cc.offsetHeight; }catch(e){}
  focusChatInput();
  // 叫醒即重新计时：打完字（失焦）就收回去，不会一直杵着
  idleRestart(4000);                   // 打字期间由 hideBar 的 typing 判断兜住
}
window.WR_chatFocus=chatFocus;
// 全屏时把聊天收成一个小按钮，免得挡住画面
function WR_chatmin(){
  var cc=$('chatcard'); if(!cc) return;
  var mini=!cc.classList.contains('mini');
  if(mini) cc.classList.add('mini'); else cc.classList.remove('mini');
  var b=$('chatmin'); if(b) b.textContent=mini?'聊天':'收起';
  placeChat();
  // 从「聊天」小按钮展开：就当用户是想说话，直接进打字态（光标进输入框）
  if(!mini){ setTimeout(chatFocus,20); }
}
window.WR_chatmin=WR_chatmin;
function toggle(){
  if(!st||ended) return;
  var wasPlaying=st.playing;
  if(wasPlaying){ userPauseAt=Date.now()/1000; try{v.pause();}catch(e){} }
  else{ v.play().catch(function(){}); }
  ctl({op:wasPlaying?'pause':'play'});
}
function applyPlayback(s,force){
  var _n=Date.now()/1000;
  var exp=s.t+(s.playing?(_n-(s.lw||_n))*s.rate:0);
  // 不再按 2 秒网格取整：remux copy 的分片按源关键帧切（可能 5~10 秒），
  // 按 2 秒网格 seek 会反复对不齐、卡死黑屏。hls.js 自己会对齐到分片边界。
  var tgt=toLocal(exp);
  if(!(tgt>=0)) tgt=0;
  // 片头倒计时没走完：先在原地数 3-2-1，到点大家一起开画面
  if(s.playing&&s.cd&&s.cd>0.05){
    cdStart(s.cd);
    try{ if(!v.paused) v.pause(); }catch(e){}
    return;
  }
  cdStop();
  var d=v.currentTime-tgt;
  // 房主就是基准：他自己的播放头永远不自动纠正（递进/回退都会让画面突跳），
  // 观众才需要对齐。force 只用于「主动点同步」「换集」这类明确操作。
  if(force||(!isHost&&Math.abs(d)>0.7)){
    try{ v.currentTime=tgt; }catch(e){}
  }
  if(s.playing){
    if(v.paused) v.play().catch(function(){
      var _t=Date.now()/1000;
      if(_t-_playWarnT>10){ _playWarnT=_t; hint('浏览器拦了自动播放，点一下画面'); }
    });
  }else if(!v.paused){ try{ v.pause(); }catch(e){} }
  try{ v.playbackRate=s.rate; }catch(e){}
}
// 片头 3-2-1：服务端只告诉我们「还剩几秒」，倒计时按本地时钟走，
// 这样对端时钟差几分钟也不影响。数完自己 play()，不需要再等一次网络往返。
function cdStart(left){
  if(cdInt) return;
  var el=$('cd');
  cdUntil=Date.now()/1000+left;
  function step(){
    var rest=cdUntil-Date.now()/1000;
    if(el){
      if(rest>0.05){
        // 3.4 秒要显示「3」不是「4」：先减半秒再向上取整，每个数字停 1 秒左右
        el.style.display='flex';
        el.textContent=String(Math.max(1,Math.ceil(rest-0.5)));
      }else{
        el.style.display='none'; el.textContent='';
      }
    }
    if(rest<=0.05){
      cdStop();
      if(st&&st.playing){ try{ v.play().catch(function(){}); }catch(e){} }
    }
  }
  step();
  cdInt=setInterval(step,100);
}
function cdStop(){
  if(cdInt){ clearInterval(cdInt); cdInt=null; }
  var el=$('cd');
  if(el&&el.style.display!=='none'){ el.style.display='none'; el.textContent=''; }
}
function onState(s,first){
  var prevEp=(st&&typeof st.ep==='number')?st.ep:-1;
  var nowS=Date.now()/1000;
  var changed=first||s.ver!==lastVer;
  // pver 没变 = 只是有人说话/进出房间：状态照样刷新，但别去动播放头
  var pchg=(typeof s.pver!=='number')||first||s.pver!==lastPver;
  // lw（本地收到锚点的时刻）什么时候重设？
  // 判据不是 pver，而是「锚点本身被重设过」——服务端 pause/play/seek/rate/tick
  // 都会把 wall 推到当时，wall 变 = 新锚点。房主每 8 秒 tick 一次是**只抬 ver、
  // 不抬 pver** 的软更新，以前只认 pver 就会拿「新的 t」配「几分钟前的 lw」，
  // exp 一路超前，观众那边每秒往前跳一点，看起来就是「一秒秒地快进」，
  // 房主自己（不自动纠偏）完全没事。age 是服务端算好的「锚点已建立多久」，
  // 拿它回推 lw 还不吃两台机器的时钟差。
  var wallOk=(typeof s.wall==='number');
  var anchorChg=first||pchg||(wallOk&&lastWall!==null&&s.wall!==lastWall);
  // 兜底：wall 没变却和本地推算差出好几秒（同一个 wall 撞两回的极端情况）
  if(!anchorChg && st && typeof st.t==='number' && typeof st.lw==='number'){
    var _guess=st.t+(st.playing?(nowS-st.lw)*((typeof st.rate==='number')?st.rate:1):0);
    if(typeof s.t==='number' && Math.abs(s.t-_guess)>2) anchorChg=true;
  }
  if(wallOk) lastWall=s.wall;
  s.lw=anchorChg
    ?(nowS-(typeof s.age==='number'?Math.max(0,s.age):0))
    :((st&&typeof st.lw==='number')?st.lw:nowS);
  if(typeof s.pver==='number') lastPver=s.pver;
  var gen=(typeof s.gen==='number')?s.gen:0;
  var genChanged=gen!==lastGen;
  st=s;
  if(changed) lastVer=s.ver;
  if(s.info) renderInfo(s.info);
  if(genChanged){
    // 换集 / 拖动重建：服务端换了流，所有人换源、按新时间轴重新对齐
    lastGen=gen;
    if(typeof s.start==='number') off=s.start;
    if(s.src) loadMedia(s.src,s.hls);
    // 集数没变却换了流 = 房主拖到了还没转出来的地方，服务端正在重新转
    if(!first&&prevEp>=0&&s.ep===prevEp) hint('正在定位…');
    applyPlayback(s,true);
  }else if(pchg&&!drag){
    applyPlayback(s,first);
  }
  render();
}
function escHtml(s){
  return String(s).replace(/[&<>"]/g,function(c){
    return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c];
  });
}
function epNo(i){ i=i+1; return (i<10?'0':'')+i; }
function renderEps(){
  var box=$('epbox');
  if(!box||!st) return;
  var eps=st.eps||[];
  if(eps.length<1) return;
  var sig=(st.gen||0)+'|'+st.ep+'|'+eps.length;
  if(sig===epSig) return;          // 同一集就不重建，免得每秒刷新把滚动位置也弄没了
  var keep=box.scrollTop;
  epSig=sig;
  var html='';
  for(var i=0;i<eps.length;i++){
    // 两集一排时格子窄，长文件名会折行/看不全，补个 title 悬停能看全
    html+='<div class="ep'+(i===st.ep?' on':'')+'" data-i="'+i+'" onclick="WR_ep(this)">'
      +'<span class="epn">'+epNo(i)+'</span><span title="'+escHtml(eps[i])+'">'
      +escHtml(eps[i])+'</span></div>';
  }
  box.innerHTML=html;
  box.scrollTop=keep;
}
function switchEp(i){
  if(!joined||ended||!st) return;
  if(!isHost){ hint('只有房主能换集'); return; }
  if(st.ep===i) return;
  hint('正在换到第 '+(i+1)+' 集…');
  fetch('/watch/'+W.rid+'/ep?k='+encodeURIComponent(W.k),{method:'POST',
    headers:{'Content-Type':'application/json'},
    body:JSON.stringify({i:i,h:hkey()})
  }).then(function(r){return r.json();}).then(function(j){
    if(!j.ok){ hint(j.msg||'换集失败'); return; }
    if(j.state) onState(j.state,true);
  }).catch(function(){ hint('网络断了，换集可能没生效'); });
}
function epClick(el){
  var i=parseInt(el.getAttribute('data-i'),10);
  if(!isNaN(i)) switchEp(i);
}
window.WR_ep=epClick;
function render(){
  if(!st) return;
  var wt=$('wtitle'); if(wt&&st.title) wt.textContent='《'+st.title+'》';
  var dur=st.duration||(isFinite(v.duration)?v.duration:0)||0;
  // 拖动时 dragT 已经是绝对位置；平时把本地播放头换算回绝对位置再显示
  var cur=drag?dragT:toAbs(v.currentTime||0);
  var c=$('clock'); if(c) c.textContent=fmt(cur)+' / '+fmt(dur);
  var f=$('fill'); if(f) f.style.width=(dur?Math.min(100,cur/dur*100):0)+'%';
  var p=$('pp');
  if(p){ p.textContent=st.playing?'暂停':'继续'; p.disabled=ended; }
  var ms=st.members||[];
  // innerHTML 插入闪烁绿点：昵称先 escHtml 再拼，别把 textContent 的免疫弄丢
  // 这里只列昵称：IP/归属地会显示成「Natter·x.x.x.x·中国 广东 电信」一长串，
  // 挤在人数后面既难读，又像把「运营商」也当成了一个观众。要查 IP 去控制台看。
  var names=ms.map(function(m){
    return escHtml(m.name)+(m.host?'（房主）':'');
  }).join(' · ');
  var whoHtml=ms.length?('<span class="wdot"></span>'+(ms.length+' 人在线 · '+names)):'还没有人';
  var w=$('who'); if(w && w.__who!==whoHtml){ w.innerHTML=whoHtml; w.__who=whoHtml; }
  var _st=fmtStep(W.step);
  var _sb=$('bksec'); if(_sb) _sb.textContent=_st;
  var _sf=$('fwsec'); if(_sf) _sf.textContent=_st;
  // 快进/快退只有房主能用，观众那边就别摆两个按不动的按钮
  var _bk=$('bk'); if(_bk) _bk.style.display=isHost?'':'none';
  var _fw=$('fw'); if(_fw) _fw.style.display=isHost?'':'none';
  var r=$('role'); if(r) r.textContent=isHost?'你是房主，进度由你控制':'跟随中，进度由房主控制';
  var aud=joined&&!isHost;
  var sb=$('sync'); if(sb) sb.style.display=aud?'':'none';
  var rn=$('rn'); if(rn) rn.style.display=aud?'':'none';
  renderEps();
  renderPeers();
  placeChat();
}
// 观众列表：一行一个人（头像 + 昵称 + 麦克风/扬声器状态），房主名字橙色；
// 正在说话的头像外圈亮绿。全屏浮层里同一份数据渲染成聊天上方那一竖列。
function avatarTag(m,cls){
  // 用 Array.from 取第一个「字符」：slice(0,1) 会把 emoji 切成半个代理对，头像位置显示成乱码
  var ini=escHtml((Array.from(m.name||'?')[0])||'?');
  if(m.avatar){
    return '<img class="'+cls+'" src="'+escHtml(m.avatar)+'" alt="">';
  }
  return '<span class="'+cls+' pav-t" style="background:'
    +escHtml(m.color||'#9aa4b2')+'">'+ini+'</span>';
}
// 麦克风 / 扬声器：只分「开」「关」，关的时候图标灰下去并划一道叉
function avIcons(m){
  var micOn=!!m.mic, spkOn=!!m.spk;
  var M='<svg class="pico'+(micOn?' on':'')+'" viewBox="0 0 24 24">'
    +'<path d="M12 3.6a2.7 2.7 0 0 1 2.7 2.7v5.1a2.7 2.7 0 0 1-5.4 0V6.3A2.7 2.7 0 0 1 12 3.6z"/>'
    +'<path d="M6.6 11a5.4 5.4 0 0 0 10.8 0M12 16.4V19.6"/>'
    +(micOn?'':'<path d="M4.2 4.2l15.6 15.6"/>')+'</svg>';
  var S='<svg class="pico'+(spkOn?' on':'')+'" viewBox="0 0 24 24">'
    +'<path d="M4.5 9.2h3.2L12.4 6v12L7.7 14.8H4.5z"/>'
    +(spkOn?'<path d="M15.6 9.4a4.2 4.2 0 0 1 0 5.2M18 7a7.4 7.4 0 0 1 0 10"/>'
            :'<path d="M15.4 9.6l4.2 4.8M19.6 9.6l-4.2 4.8"/>')
    +'</svg>';
  return '<span class="pavs" title="麦克风'+(micOn?'开':'关')+' · 扬声器'
    +(spkOn?'开':'关')+'">'+M+S+'</span>';
}
// 自己那三个按钮（色块 / 改名 / 换头像）：**不跟在自己那一行里**，
// 单独放在观众列表最后一行靠右——也就是卡片的右下角。名字和图标那行本来
// 就挤，再塞三个按钮会把「换头像」挤出卡片。
function myActions(ms){
  var me=null;
  for(var i=0;i<ms.length;i++){ if(ms[i].cid===cid){ me=ms[i]; break; } }
  if(!me) return '';
  return '<div class="pacts">'
    // 颜色选择器放在「改名」左边：改的是聊天里自己昵称的字色（默认白）
    + '<button class="pbtn psw" data-act="color" onclick="WR_nickColor()"'
    + ' title="聊天里的昵称颜色（默认白色）"'
    + '><span class="swatch" style="background:'
    + escHtml(me.nick_color||'#ffffff')+'"></span></button>'
    + (me.host ? '' : '<button class="pbtn" data-act="rename"'
                + ' onclick="WR_rename()">改名</button>')
    + '<button class="pbtn" data-act="avatar" onclick="WR_avatarPick()">换头像</button>'
    + '</div>';
}
function renderPeers(){
  var ms=(st&&st.members)||[];
  // 开头这个 V/v 是「自己进没进语音」：它变了也要重绘（下面全屏那一列看它）
  var sig=(vOn?'V':'v')+'|'+ms.map(function(m){
    return [m.cid,m.name,m.avatar||'',m.color||'',m.nick_color||'',
            m.host?1:0,m.speaking?1:0,m.mic?1:0,m.spk?1:0,m.voice?1:0].join('|');
  }).join('~');
  var box=$('peers');
  if(box&&box.__sig!==sig){
    box.__sig=sig;
    box.innerHTML=(ms.length?ms.map(function(m){
      // 昵称跟着自己挑的颜色走（没设过就是普通文字色），列表里能直接预览效果
      var nc=m.nick_color?' style="color:'+escHtml(m.nick_color)+'"':'';
      return '<div class="prow'+(m.host?' host':'')+(m.speaking?' speaking':'')+'">'
        + avatarTag(m,'pav')
        + '<span class="pn"'+nc+'>'+escHtml(m.name)+(m.host?'（房主）':'')+'</span>'
        + avIcons(m)
        + '</div>';
    }).join(''):'<div class="muted" style="font-size:12.5px">还没有人</div>')
      + myActions(ms);
  }
  var fb=$('fspeers');
  if(fb&&fb.__sig!==sig){
    fb.__sig=sig;
    // **只有自己进了语音才显示**：没进语音时你听不到任何人，
    // 别人在不在语音跟你没关系，头像挂在那儿纯属挡视线。
    // 进了语音就只列语音里的人（说话的外圈亮绿），没进语音的也不列。
    fb.innerHTML = vOn ? ms.filter(function(m){ return m.voice; }).map(function(m){
      return avatarTag(m,'fsp'+(m.speaking?' on':''));
    }).join('') : '';
  }
  vSyncPeers();
}
// ---- 语音：WebRTC 两两直连，服务端只转发信令
// 音频不走服务器：延迟 120~200ms，而且不占上行带宽。
var memberSec='';          // join 响应里下发的私有凭证：改昵称/退出/语音都靠它
var vOn=false, vMic=null, vCtx=null, vLocal=null, vMicGain=null, vMixGain=null;
var vPeers={}, vAnalyser=null, vSpeakOn=false, vSpeakT=null, vLastLvl=0, vLastState=0;
var vMixLevel=100;
var vMicLevel=0;          // 麦克风拉条位置，默认 0 = 静音

// 拉条吸附：拖到这几个刻度附近时"粘"上去，方便精确停在常用值
var V_SNAP_MIC=[0,50,100,150,200], V_SNAP_MIX=[0,50,100];
function vSnap(v,pts,tol){
  for(var i=0;i<pts.length;i++){ if(Math.abs(v-pts[i])<=tol) return pts[i]; }
  return v;
}

// 百分比改成可点击输入：想传 66% 不用拿鼠标一点点对
function vBindPct(el,max,onSet){
  if(!el||el.__bound) return;
  el.__bound=true;
  el.style.cursor='text'; el.title='点一下输入数值';
  el.onclick=function(){
    if(el.tagName==='INPUT') return;
    var inp=document.createElement('input');
    inp.type='text'; inp.value=parseInt(el.textContent,10)||0;
    inp.className=el.className;
    inp.style.cssText='width:40px;text-align:right;font-size:11px;color:var(--link);'
      +'background:var(--surface);border:1px solid var(--link);border-radius:4px;padding:0 2px';
    el.replaceWith(inp); inp.focus(); inp.select();
    function done(commit){
      var v=commit?parseInt(String(inp.value).replace(/[^0-9]/g,''),10):null;
      inp.replaceWith(el);
      if(v!==null&&!isNaN(v)){
        v=Math.max(0,Math.min(max,v));
        onSet(v); el.textContent=v+'%';
      }
    }
    inp.onblur=function(){ done(true); };
    inp.onkeydown=function(ev){
      if(ev.key==='Enter'){ ev.preventDefault(); inp.blur(); }
      else if(ev.key==='Escape'){ ev.preventDefault(); done(false); }
    };
  };
}

// 拉条位置 → 发送音量。track.enabled 也要跟着切：
// 音频引擎没跑起来时发送走的是原始麦克风流，那条路不经过 GainNode。
function vApplyMic(){
  if(vMicGain) vMicGain.gain.value=vMicLevel/100;
  if(vMic) vMic.getAudioTracks().forEach(function(t){ t.enabled = vMicLevel>0; });
}
// 国内可用的公共 STUN；两边都是全锥型 NAT 时直接打洞，失败会提示但不会崩
var V_ICE=[
  {urls:'stun:stun.miwifi.com:3478'},
  {urls:'stun:stun.l.google.com:19302'}
];
// 没配 TURN：openrelay 那个公共中继已经停服（域名解析到 192.0.2.1 这种占位地址），
// 留着只会让 ICE 白白多等几秒。同 WiFi / 能打洞的场景本身不需要中继。

function vBtn(){
  var b=$('vjoin'); if(!b) return;
  b.textContent=vOn?'退出':'加入';
  if(vOn) b.classList.add('on'); else b.classList.remove('on');
}
async function WR_vjoin(){
  if(vOn){ vLeave(); return; }
  if(!joined){ hint('先加入房间'); return; }
  if(!navigator.mediaDevices||!navigator.mediaDevices.getUserMedia){
    hint('这个地址拿不到麦克风：浏览器要求 HTTPS 或 localhost（127.0.0.1）');
    return;
  }
  // AudioContext 必须在这里就建：iOS Safari 只认"用户点击的同步栈"，
  // 放到 await getUserMedia 之后创建会一直 suspended —— 表现就是完全没声音
  try{
    vCtx=new (window.AudioContext||window.webkitAudioContext)();
    if(vCtx.state==='suspended'){ vCtx.resume(); }
  }catch(e){ vCtx=null; }
  if(!vCtx){ hint('这个浏览器不支持网页音频'); return; }
  try{
    vMic=await navigator.mediaDevices.getUserMedia({audio:{
      echoCancellation:true, noiseSuppression:true, autoGainControl:true,
      channelCount:1}});
  }catch(e){
    try{ vCtx.close(); }catch(e2){}
    vCtx=null;
    hint('麦克风打不开：'+(e&&e.name==='NotAllowedError'
      ?'你拒绝了权限，点地址栏左边的图标可以改':'设备被别的程序占用了'));
    return;
  }
  try{ await vCtx.resume(); }catch(e){}
  var src=vCtx.createMediaStreamSource(vMic);
  // 麦克风音量：自己听不到自己，但对方听到的大小由这里决定
  vMicGain=vCtx.createGain(); vMicGain.gain.value=1;
  var dest=vCtx.createMediaStreamDestination();
  src.connect(vMicGain); vMicGain.connect(dest);
  vLocal=dest.stream;
  // 其他人的总音量：所有远端音源最后汇到这一个 GainNode
  vMixGain=vCtx.createGain(); vMixGain.gain.value=1;
  vMixGain.connect(vCtx.destination);
  vAnalyser=vCtx.createAnalyser(); vAnalyser.fftSize=512;
  // 接在音量条之后：拉到 0 就不该再亮头像了（以前接的是原始麦克风，静音照样亮）
  vMicGain.connect(vAnalyser);
  // 发送端兜底：引擎没跑起来时上面那张图是哑的，对方一点声音都收不到。
  // 宁可退回原始麦克风流——先保证出声，音量条的事后面再说。
  if(vCtx.state!=='running'){
    vLocal=vMic;
    hint('音频引擎未启动，已改用原始麦克风发送（音量条暂不生效）');
  }
  // 默认静音：进来先只听。要说话把麦克风拉条往右拉
  vMicLevel=0;
  vApplyMic();
  if($('vmicpct')) $('vmicpct').textContent='0%';
  if($('vmic')) $('vmic').value=0;
  vOn=true; vBtn();
  vAvLast='';                            // 新的一次入语音：让下面这报真的发出去
  if($('vpanel')) $('vpanel').style.display='';
  if($('vmic')) $('vmic').oninput=function(e){
    var raw=+e.target.value||0, v=vSnap(raw,V_SNAP_MIC,4);
    if(v!==raw) e.target.value=v;          // 粘住常用刻度
    vMicLevel=v;
    vApplyMic();
    vReportAv();
    if($('vmicpct')) $('vmicpct').textContent=v+'%';
  };
  vBindPct($('vmicpct'),200,function(v){
    vMicLevel=v; vApplyMic(); vReportAv();
    if($('vmic')) $('vmic').value=v;
  });
  if($('vmix')) $('vmix').oninput=function(e){
    var raw=+e.target.value||0, v=vSnap(raw,V_SNAP_MIX,4);
    if(v!==raw) e.target.value=v;
    vMixLevel=v;
    vReportAv();
    if($('vmixpct')) $('vmixpct').textContent=v+'%';
    Object.keys(vPeers).forEach(vApplyVol);
  };
  vBindPct($('vmixpct'),100,function(v){
    vMixLevel=v;
    vReportAv();
    if($('vmix')) $('vmix').value=v;
    Object.keys(vPeers).forEach(vApplyVol);
  });
  var d={};
  try{
    var r=await fetch('/watch/'+W.rid+'/voice?k='+encodeURIComponent(W.k),{
      method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({c:cid,op:'join',s:memberSec})});
    d=await r.json();
  }catch(e){ d={}; }
  // 只有 cid 大的一边主动发 offer：两边判断一致，不会同时 offer 打架
  (d.peers||[]).forEach(function(pid){
    if(String(cid)>String(pid)) vOffer(pid);
  });
  vSpeakStart();
  vReportAv();          // 进来先静音、扬声器是开的：让列表里一开始就显示对
  renderPeers();        // 进语音：全屏那列要出现语音里的人
}
window.WR_vjoin=WR_vjoin;

var vIceBusy={};
// 重启 ICE：重新收集候选并重新协商。切网后唯一的自救手段。
function vRestartIce(pid){
  var P=vPeers[pid];
  if(!P||vIceBusy[pid]) return;
  if(P.pc.connectionState==='connected') return;
  vIceBusy[pid]=1;
  setTimeout(function(){ vIceBusy[pid]=0; },6000);
  try{
    P.pc.restartIce();
    P.pc.createOffer({iceRestart:true}).then(function(off){
      return P.pc.setLocalDescription(off);
    }).then(function(){
      var d=P.pc.localDescription;
      vSignal(pid,'offer',{type:d.type,sdp:d.sdp});
    }).catch(function(){ vIceBusy[pid]=0; });
  }catch(e){ vIceBusy[pid]=0; }
}

function vSignal(to,kind,data){
  if(!to) return;
  try{
    fetch('/watch/'+W.rid+'/voice?k='+encodeURIComponent(W.k),{
      method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({c:cid,op:'signal',to:to,kind:kind,data:data,s:memberSec})
    }).catch(function(){});
  }catch(e){}
}
function vPc(pid){
  if(vPeers[pid]) return vPeers[pid];
  var pc=new RTCPeerConnection({iceServers:V_ICE});
  var P={pc:pc,gain:null,pending:[]};
  vPeers[pid]=P;
  if(vLocal) vLocal.getTracks().forEach(function(t){ pc.addTrack(t,vLocal); });
  pc.onicecandidate=function(e){
    if(e.candidate) vSignal(pid,'cand',e.candidate.toJSON());
  };
  pc.ontrack=function(e){
    var stream=e.streams&&e.streams[0];
    if(!stream) return;
    // 用 <audio> 直接播：不经过 AudioContext。AudioContext 一旦是 suspended，
    // 整张音频图都不出声，而且 iOS/部分安卓上很难保证恢复。audio 元素只受
    // 自动播放策略约束，点了按钮之后一定放得出来。
    var a=P.audio;
    if(!a){
      a=document.createElement('audio');
      a.autoplay=true; a.playsInline=true;
      document.body.appendChild(a);
      P.audio=a;
    }
    a.srcObject=stream;
    P.gain={gain:{value:1}};      // 兼容旧引用/状态判断
    vApplyVol(pid);
    a.play().catch(function(){
      hint('浏览器拦住了音频播放，点一下页面任意位置即可');
    });
    vRenderPeerGains();
  };
  pc.onconnectionstatechange=function(){
    // 断线（典型场景：手机从 WiFi 切到移动数据，IP 变了，原来那条链路整个作废）
    // 必须重启 ICE 重新收集候选，否则会一直卡在 connecting 直到手动退出重进
    if(pc.connectionState==='failed'||pc.connectionState==='disconnected'){
      hint('网络变了，正在重连语音…');
      var wait=pc.connectionState==='failed'?0:2500;   // disconnected 先等它自愈
      setTimeout(function(){ vRestartIce(pid); },wait+Math.random()*1200);
    }
    if(pc.connectionState==='failed'){
    }
  };
  return P;
}
async function vOffer(pid){
  var P=vPc(pid);
  try{
    var offer=await P.pc.createOffer();
    await P.pc.setLocalDescription(offer);
    vSignal(pid,'offer',offer);
  }catch(e){}
}
async function vFlushCand(pid){
  var P=vPeers[pid]; if(!P||!P.pending||!P.pending.length) return;
  var list=P.pending; P.pending=[];
  for(var i=0;i<list.length;i++){
    try{ await P.pc.addIceCandidate(list[i]); }catch(e){}
  }
}
async function vOnSignal(msg){
  if(!vOn||!msg||!msg.from) return;
  var pid=msg.from;
  if(msg.kind==='offer'){
    var P=vPc(pid);
    try{ await P.pc.setRemoteDescription(new RTCSessionDescription(msg.data)); }
    catch(e){ return; }
    await vFlushCand(pid);
    try{
      var ans=await P.pc.createAnswer();
      await P.pc.setLocalDescription(ans);
      vSignal(pid,'answer',ans);
    }catch(e){}
    return;
  }
  if(msg.kind==='answer'){
    var P2=vPeers[pid]; if(!P2) return;
    try{ await P2.pc.setRemoteDescription(new RTCSessionDescription(msg.data)); }
    catch(e){ return; }
    await vFlushCand(pid);
    return;
  }
  if(msg.kind==='cand'){
    var P3=vPeers[pid]||vPc(pid);
    if(!P3.pc.remoteDescription){ P3.pending.push(msg.data); return; }
    try{ await P3.pc.addIceCandidate(msg.data); }catch(e){}
  }
}
// 状态里谁的 voice 变了，就补连/断开——两端都按 cid 大小分工，不会重复建连
function vSyncPeers(){
  if(!vOn) return;
  var ms=(st&&st.members)||[];
  ms.forEach(function(m){
    if(m.cid===cid||!m.voice) return;
    if(!vPeers[m.cid]&&String(cid)>String(m.cid)) vOffer(m.cid);
  });
  Object.keys(vPeers).forEach(function(pid){
    var m=null;
    for(var i=0;i<ms.length;i++) if(ms[i].cid===pid){ m=ms[i]; break; }
    if(!m||!m.voice){
      // 连 <audio> 一起收掉：只 close 不删元素，反复进出语音会一直往 DOM 里堆
      var _P=vPeers[pid];
      try{ _P.pc.close(); }catch(e){}
      try{ if(_P.audio){ _P.audio.srcObject=null; _P.audio.remove(); } }catch(e){}
      delete vPeers[pid];
    }
  });
  vRenderPeerGains();
}
// 语音连接状态：每秒刷一次，卡在哪一步一眼能看出来
function vRefreshStates(){
  var box=$('vper'); if(!box) return;
  Array.prototype.forEach.call(box.querySelectorAll('[data-peer]'),function(row){
    var pid=row.getAttribute('data-peer'), P=vPeers[pid], el=row.querySelector('.vst');
    if(!el) return;
    if(!P){ el.textContent='—'; el.style.color='var(--muted)'; return; }
    var st=P.pc.connectionState;
    var heard=!!P.gain;
    var txt='连接中', col='var(--sky)';
    if(st==='connected'){ txt=heard?'有声':'已连·无音轨'; col=heard?'var(--ok)':'var(--sky)'; }
    else if(st==='failed'){ txt='连不上'; col='var(--err)'; }
    else if(st==='disconnected'){ txt='断了'; col='var(--err)'; }
    else if(st==='closed'){ txt='已关闭'; col='var(--muted)'; }
    el.textContent=txt; el.style.color=col;
  });
}
// 按当前两个拉条给某个人算音量（0~1）：总音量 × 他自己的比例
function vApplyVol(pid){
  var P=vPeers[pid];
  if(!P||!P.audio) return;
  var mix=(vMixLevel||100)/100;
  var own=(P.level==null?100:P.level)/100;
  P.audio.volume=Math.max(0,Math.min(1,mix*own));
}
function vRenderPeerGains(){
  var box=$('vper'); if(!box) return;
  var ids=[];
  Object.keys(vPeers).forEach(function(p){ if(vPeers[p].gain) ids.push(p); });
  var sig=ids.join(',');
  if(box.__sig===sig) return;
  box.__sig=sig;
  var ms=(st&&st.members)||[];
  box.innerHTML=ids.map(function(pid){
    var nm='观众';
    for(var i=0;i<ms.length;i++) if(ms[i].cid===pid){ nm=ms[i].name; break; }
    return '<div class="vrow" data-peer="'+escHtml(pid)+'">'
      +'<span style="min-width:0;flex:0 1 auto;overflow:hidden;text-overflow:ellipsis;'
      +'white-space:nowrap">'+escHtml(nm)+'</span>'
      +'<span class="vst" style="font-size:10.5px;flex:0 0 auto">…</span>'
      +'<input type="range" min="0" max="150" value="100" data-pid="'+escHtml(pid)+'"'
      +' style="flex:0 0 54px">'
      +'<span class="vpct" data-pct="'+escHtml(pid)+'">100%</span></div>';
  }).join('');
  Array.prototype.forEach.call(box.querySelectorAll('input'),function(inp){
    inp.oninput=function(){
      var pid=inp.getAttribute('data-pid'), P=vPeers[pid];
      if(!P) return;
      P.level=+inp.value||0;
      vApplyVol(pid);
      var pc=box.querySelector('[data-pct="'+pid+'"]');
      if(pc) pc.textContent=P.level+'%';
    };
  });
}
// 说话检测：只看本地麦克风的 RMS，状态变化时才报（最多 400ms 一次）
function vSpeakStart(){
  if(vSpeakT) clearInterval(vSpeakT);
  var buf=new Uint8Array(512);
  vSpeakT=setInterval(function(){
    if(!vOn||!vAnalyser) return;
    vAnalyser.getByteTimeDomainData(buf);
    var sum=0;
    for(var i=0;i<buf.length;i++){ var x=(buf[i]-128)/128; sum+=x*x; }
    var on=Math.sqrt(sum/buf.length)>0.045;
    var now=Date.now();
    if(now-vLastState>1000){ vLastState=now; vRefreshStates(); }
    if(on!==vSpeakOn&&(now-vLastLvl>400)){
      vSpeakOn=on; vLastLvl=now;
      try{
        fetch('/watch/'+W.rid+'/voice?k='+encodeURIComponent(W.k),{
          method:'POST',headers:{'Content-Type':'application/json'},
          body:JSON.stringify({c:cid,op:'level',on:on,s:memberSec})
        }).catch(function(){});
      }catch(e){}
    }
  },250);
}
function vLeave(){
  if(vOn){
    Object.keys(vPeers).forEach(function(pid){
      try{ vPeers[pid].pc.close(); }catch(e){}
      try{ if(vPeers[pid].audio) vPeers[pid].audio.remove(); }catch(e){}
    });
    vPeers={};
    if(vMic) vMic.getTracks().forEach(function(t){ try{ t.stop(); }catch(e){} });
    try{ if(vCtx) vCtx.close(); }catch(e){}
    vMic=null; vCtx=null; vLocal=null; vMicGain=null; vMixGain=null; vAnalyser=null;
    vMicLevel=0;                     // 下次进来还是先静音
    if(vSpeakT){ clearInterval(vSpeakT); vSpeakT=null; }
    vSpeakOn=false;
    if($('vper')){ $('vper').innerHTML=''; $('vper').__sig=''; }
    if($('vpanel')) $('vpanel').style.display='none';
    try{
      fetch('/watch/'+W.rid+'/voice?k='+encodeURIComponent(W.k),{
        method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({c:cid,op:'leave',s:memberSec})
      }).catch(function(){});
    }catch(e){}
  }
  vOn=false; vBtn();
  renderPeers();          // 退出语音：全屏那列头像要跟着清掉
}
// ---- 小弹层：色板和改名共用 ------------------------------------------------
// 以前色块用「隐藏的 input[type=color] + click()」，改名用 window.prompt()。
// 这两个在部分浏览器/企业策略下会被静默拦掉（点下去什么都不发生），
// 用户看到的就是「按钮是死的」。这里全部改成页内自绘，原生取色器只当
// 「自定义」的兜底。
var _pop=null, _popOff=null, _popAnchor=null;
function closePop(){
  if(_pop){ try{ _pop.remove(); }catch(e){} _pop=null; }
  if(_popOff){ document.removeEventListener('mousedown',_popOff,true); _popOff=null; }
  _popAnchor=null;
}
function openPop(anchor, build){
  closePop();
  var el=document.createElement('div');
  el.className='pop';
  document.body.appendChild(el);
  build(el);
  var r=anchor.getBoundingClientRect();
  var w=el.offsetWidth, h=el.offsetHeight;
  var left=Math.max(8, Math.min(r.left, window.innerWidth-w-8));
  var top=r.bottom+6;
  if(top+h>window.innerHeight-8) top=Math.max(8, r.top-h-6);
  el.style.left=left+'px'; el.style.top=top+'px';
  _pop=el; _popAnchor=anchor;
  _popOff=function(ev){
    if(!_pop) return;
    if(_pop.contains(ev.target)) return;
    // 点的是「触发它的那个按钮」：不在这里关，交给按钮的 onclick 去 toggle，
    // 否则永远是「一关就又被点开」，用户会觉得弹层收不起来。
    if(_popAnchor && _popAnchor.contains(ev.target)) return;
    closePop();
  };
  setTimeout(function(){ document.addEventListener('mousedown',_popOff,true); },0);
  return el;
}
// 常用色：白（默认）、暖黄、粉、紫、蓝、青、绿、橙、金、灰
var NICK_COLORS=['#ffffff','#ffd166','#ff8fa3','#c58cff','#7fb3ff',
                 '#5ad2c8','#5ec97b','#ff9f43','#e0c060','#9aa4b2'];
function meMember(){
  var ms=(st&&st.members)||[];
  for(var i=0;i<ms.length;i++){ if(ms[i].cid===cid) return ms[i]; }
  return null;
}
// 聊天里昵称的字色：点色块弹一块小色板，选完立刻存（默认白）
function WR_nickColor(){
  if(!joined){ hint('先加入房间'); return; }
  if(_pop){ closePop(); return; }        // 已经开着 → 再点一次收起
  var btn=document.querySelector('#peers .pacts [data-act="color"]');
  var me=meMember();
  var cur=(me&&me.nick_color)||'#ffffff';
  openPop(btn||document.body, function(box){
    var html='<div class="popttl">聊天里的昵称颜色</div><div class="swrow">';
    for(var i=0;i<NICK_COLORS.length;i++){
      var c=NICK_COLORS[i];
      html+='<button class="sw2'+(c===cur?' on':'')+'" data-c="'+c+'"'
          + ' style="background:'+c+'" title="'+c+'"></button>';
    }
    html+='</div><div class="popfoot">'
        + '<button class="pbtn" data-custom="1">自定义…</button></div>';
    box.innerHTML=html;
    box.addEventListener('click', function(ev){
      var t=ev.target;
      if(t.getAttribute('data-custom')){
        nativeColor(cur);
        return;
      }
      var c=t.getAttribute('data-c');
      if(c){ closePop(); if(c!==cur) nickColorSave(c); }
    });
  });
}
window.WR_nickColor=WR_nickColor;
// 自定义颜色：这里才用原生取色器。showPicker() 是 Chrome 99+ 的专用接口，
// 比 click() 稳（不受元素在不在视口里影响），失败再退回 click()。
function nativeColor(cur){
  var inp=document.createElement('input');
  inp.type='color';
  inp.value=cur;
  inp.style.cssText='position:fixed;left:0;top:0;width:1px;height:1px;'
                   +'opacity:0;pointer-events:none';
  document.body.appendChild(inp);
  var done=false;
  inp.addEventListener('change', function(){
    done=true;
    var c=String(inp.value||'').toLowerCase();
    try{ inp.remove(); }catch(e){}
    if(/^#[0-9a-f]{6}$/.test(c) && c!==cur) nickColorSave(c);
  });
  // 取消选色：Chrome 会发 cancel，用它收拾临时元素。
  // 不用定时器——用户要是开着取色器想了半分钟，定时器一到元素就没了，选完也不生效。
  inp.addEventListener('cancel', function(){ try{ inp.remove(); }catch(e){} });
  try{ if(inp.showPicker) inp.showPicker(); else inp.click(); }
  catch(e){ try{ inp.click(); }catch(_e){ hint('这个浏览器不让调取色器，用上面的预设色吧'); } }
}
function nickColorSave(c){
  fetch('/api/profile?k='+encodeURIComponent(W.k),{
    method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({vid:VID,nick_color:c,vkey:VKEY})
  }).then(function(r){return r.json();}).then(function(j){
    if(j&&j.ok) hint('聊天里的昵称颜色改好了');
    else hint((j&&j.msg)||'颜色没存上');
  }).catch(function(){ hint('网络断了，颜色可能没存上'); });
}
// 麦克风 / 扬声器开没开：只报「开」「关」两个布尔值。
// 别人不需要知道你把音量拖到多少，而且服务端只在状态真变了才广播。
var vAvLast='';
function vReportAv(){
  if(!vOn||!cid) return;
  var mic=vMicLevel>0, spk=vMixLevel>0;
  var key=(mic?'1':'0')+(spk?'1':'0');
  if(key===vAvLast) return;
  vAvLast=key;
  try{
    fetch('/watch/'+W.rid+'/voice?k='+encodeURIComponent(W.k),{
      method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({c:cid,op:'av',mic:mic,spk:spk,s:memberSec})
    }).catch(function(){});
  }catch(e){}
}
// 换头像：选图 → canvas 居中裁成正方形 → 128×128 jpeg（约 10KB）→ 上传。
// 在浏览器里压好再传，服务端就不用装任何图像处理库。
function WR_avatarPick(){  if(!VID){ hint('这个浏览器存不下身份（可能禁了 localStorage），换一个试试'); return; }
  if(!joined){ hint('先加入房间'); return; }
  var inp=document.createElement('input');
  inp.type='file';
  inp.accept='image/*';
  inp.onchange=function(){
    var f=inp.files&&inp.files[0];
    if(f) cropAvatar(f);
  };
  inp.click();
}
window.WR_avatarPick=WR_avatarPick;
function cropAvatar(file){
  if(file.size>8*1024*1024){ hint('原图太大了，8MB 以内'); return; }
  var url=URL.createObjectURL(file);
  var img=new Image();
  img.onload=function(){
    try{
      var s=Math.min(img.width||0,img.height||0);
      if(!s){ hint('这张图尺寸读不出来，换一张'); URL.revokeObjectURL(url); return; }
      var c=document.createElement('canvas');
      c.width=c.height=128;
      var g=c.getContext('2d');
      g.drawImage(img,(img.width-s)/2,(img.height-s)/2,s,s,0,0,128,128);
      c.toBlob(function(b){
        URL.revokeObjectURL(url);
        if(!b){ hint('这张图转不成 JPEG，换一张'); return; }
        uploadAvatar(b);
      },'image/jpeg',0.86);
    }catch(e){
      URL.revokeObjectURL(url);
      hint('这张图处理不了，换一张');
    }
  };
  img.onerror=function(){ URL.revokeObjectURL(url); hint('这张图读不出来，换一张'); };
  img.src=url;
}
function uploadAvatar(blob){
  hint('正在上传头像…');
  var hdrs={'Content-Type':'image/jpeg','X-Vid':VID,'X-Vkey':VKEY};
  // 房主上传的是「站长头像」：存服务端一份，换浏览器/清缓存都还在
  if(isHost && hkey()) hdrs['X-Owner']=hkey();
  fetch('/avatar?k='+encodeURIComponent(W.k),{
    method:'POST',
    headers:hdrs,
    body:blob
  }).then(function(r){return r.json();}).then(function(j){
    if(j&&j.ok) hint(j.owner?'站长头像换好了（以后都记着）':'头像换好了');
    else hint((j&&j.msg)||'头像没换成功');
  }).catch(function(){ hint('网络断了，头像没传上去'); });
}
// 左侧「视频信息」面板：分辨率/编码/码率/帧率/声道/时长，
// 全部是观众实际看到的（转码后）数字
function renderInfo(nfo){
  var box=$('minfobox');
  if(!box||!nfo) return;
  var rows=[];
  if(nfo.w&&nfo.h) rows.push(['分辨率', nfo.w+'×'+nfo.h]);
  if(nfo.fps) rows.push(['帧率', (+nfo.fps)+' fps']);
  if(nfo.color) rows.push(['色彩', nfo.color]);
  if(nfo.br) rows.push(['码率', nfo.br+' Mbps']);
  if(nfo.codec) rows.push(['编码', nfo.codec]);
  if(nfo.ch) rows.push(['声道', nfo.ch]);
  if(nfo.dur) rows.push(['时长', fmt(nfo.dur)]);
  if(W.trk){
    if(W.trk.audio) rows.push(['音轨', W.trk.audio]);
    if(W.trk.sub) rows.push(['字幕', W.trk.sub]);
  }
  box.innerHTML = rows.map(function(r){
    return '<div class="krow"><span class="k">'+r[0]+'</span><span>'+r[1]+'</span></div>';
  }).join('');
}
function endRoom(msg,title){
  ended=true;
  if(cdInt){ cdStop(); }
  if(st) st.playing=false;          // 倒计时结束时就不该再 play()
  closeSync();
  if(hls){ try{hls.destroy();}catch(e){} }
  try{v.pause();}catch(e){}
  var g=$('gate');
  if(g){
    g.style.display='flex';
    g.innerHTML='<div style="font-size:16px;color:var(--text)">'+escHtml(title||'房间已结束')+'</div>'
      +'<div class="sub" style="margin:0">'+escHtml(msg||'')+'</div>';
  }
  render();
}
function initTrack(){
  var tr=$('track');
  if(!tr) return;
  function at(e){
    var r=tr.getBoundingClientRect();
    var p=(e.clientX-r.left)/Math.max(1,r.width);
    p=Math.min(1,Math.max(0,p));
    var dur=st&&st.duration?st.duration:(isFinite(v.duration)?v.duration:0)||0;
    dragT=p*dur;                       // 绝对位置（进度条画的是整片）
    var t=W.hls?Math.floor(dragT/SEG)*SEG:dragT;
    try{ v.currentTime=toLocal(t); }catch(err){}
    render();
  }
  tr.addEventListener('pointerdown',function(e){
    if(!isHost){ hint('进度由房主控制'); return; }
    if(!st||ended) return;
    drag=true;
    try{ tr.setPointerCapture(e.pointerId); }catch(err){}
    at(e);
  });
  tr.addEventListener('pointermove',function(e){ if(drag) at(e); });
  tr.addEventListener('pointerup',function(){
    if(!drag) return;
    drag=false;
    ctl({op:'seek',t:dragT});
  });
  tr.addEventListener('pointercancel',function(){ drag=false; });
}
async function join(){
  var body={h:hkey()};
  if(!hkey()) body.name=nick();
  if(VID) body.vid=VID;            // 有身份就带上：昵称/头像从服务端资料取
  // 刷新页面会重新 join：带上这一页原来的 cid，服务端认出来就是同一个人，
  // 不会在「在线人数」里多算一个（以前刷三次就变成 3 人）
  try{
    var old=sessionStorage.getItem('fs_cid_'+W.rid);
    if(old) body.c=old;
  }catch(e){}
  var r=await fetch('/watch/'+W.rid+'/join?k='+encodeURIComponent(W.k),{
    method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify(body)
  });
  var d={};
  try{ d=await r.json(); }
  catch(e){
    // 房间结束/口令失效走的是 HTML 错误页，r.json() 会抛
    // "Unexpected token '<'"。这里换成一句人话。
    throw new Error(r.status===404?'房间已经结束了'
      :(r.status===403?'这条链接已失效，找分享者要新的':'加入失败（HTTP '+r.status+'）'));
  }
  if(!d.ok) throw new Error(d.msg||'房间已结束');
  cid=d.cid; isHost=!!d.host; joined=true; memberSec=d.sec||'';
  myName=d.name||'';
  try{ sessionStorage.setItem('fs_cid_'+W.rid,cid); }catch(e){}
  $('gate').style.display='none';
  var wb=$('wbox'); if(wb) wb.classList.remove('prejoin');
  if(d.state) onState(d.state,true);
  render();
  startSync();
}
// 状态同步：优先 SSE（一条长连接，服务端有变化就推），连不上再退回长轮询。
// 长轮询每轮都要重新建一次请求，观众端延迟 0.3~1 秒；SSE 能压到 0.2 秒以内。
function startSync(){
  if(syncStarted||ended) return;
  syncStarted=true;
  if(window.EventSource){
    try{
      es=new EventSource('/watch/'+W.rid+'/events?c='+encodeURIComponent(cid||'')
        +'&v='+lastVer+'&cv='+lastCv+'&k='+encodeURIComponent(W.k)
        +'&n='+encodeURIComponent(myName||'')+'&h='+encodeURIComponent(hkey()||'')
        +'&vid='+encodeURIComponent(VID||''));
    }catch(e){ es=null; }
  }
  if(!es){ loop(); return; }
  es.onopen=function(){ esOpened=true; esFails=0; };
  es.onmessage=function(ev){
    var d=null;
    try{ d=JSON.parse(ev.data); }catch(e){ return; }
    if(handlePayload(d)) closeSync();
  };
  es.onerror=function(){
    if(ended) return;
    // readyState=2（CLOSED）：服务端回了非 200 / 内容类型不对，或者房间已经关了。
    // 这时不要再让 EventSource 自己重连，直接退成长轮询。
    if(es&&es.readyState===2){ closeSync(); loop(); return; }
    // 一直连不上（代理不认 SSE）：两次失败就退
    esFails++;
    if(!esOpened&&esFails>=2){ closeSync(); loop(); return; }
    // 正常断线（服务端每 30 分钟主动收尾一次 / 网络抖一下）：自己重连，
    // **带上最新的 v/cv**。交给 EventSource 自动重连的话它用的是最初那条 URL，
    // v/cv 停在开局，服务端会把聊天消息从头再推一遍 —— 表现是聊天记录
    // 每隔半小时整段重复一次。
    closeSync();
    esRetryT=setTimeout(function(){
      esRetryT=null;
      startSync();
    },1200);
  };
}
function closeSync(){
  if(esRetryT){ clearTimeout(esRetryT); esRetryT=null; }
  if(es){ try{es.close();}catch(e){} es=null; }
  syncStarted=false;
}
// 一份状态/聊天增量怎么落地：长轮询和 SSE 共用这一段，免得两套逻辑各错各的。
// 返回 true 表示「这个房间到此为止了」。
function handlePayload(d){
  if(!d) return false;
  if(d.closed){ endRoom('房主结束了这个房间'); return true; }
  if(d.ok===false){ endRoom(d.msg||'链接已失效', '无法继续观看'); return true; }
  if(d.chat){ d.chat.forEach(renderChat); if(typeof d.cver==='number') lastCv=d.cver; }
  if(d.voice){ d.voice.forEach(function(m){ try{ vOnSignal(m); }catch(e){} }); }
  if(d.state){ onState(d.state); }
  return false;
}
async function loop(){
  while(!ended){
    try{
      var r=await fetch('/watch/'+W.rid+'/poll?c='+cid+'&v='+lastVer+'&cv='+lastCv
        +'&k='+encodeURIComponent(W.k)
        +'&n='+encodeURIComponent(myName||'')+'&h='+encodeURIComponent(hkey()||'')
        +'&vid='+encodeURIComponent(VID||''));
      var d=await r.json();
      if(handlePayload(d)) return;
    }catch(e){
      await sleep(1500);
    }
    await sleep(30);
  }
}
function enter(){
  if(entering||ended) return;
  entering=true;
  var b=$('join');
  if(b){ b.disabled=true; b.textContent='正在加入…'; }
  var w=$('wait'); if(w) w.textContent='正在连接…';
  initPlayer();
  v.play().catch(function(){});
  join().catch(function(e){
    if(w) w.textContent='加入失败：'+(e&&e.message?e.message:e);
    if(b){ b.disabled=false; b.textContent='重试'; }
    entering=false;
  });
}
v.addEventListener('click',function(){
  if(!joined) return;
  if(st&&st.playing&&v.paused) v.play().catch(function(){});
});
// 元数据就绪之前设 currentTime 会被播放器丢掉（HLS 尤其如此），
// 所以载入完成后必须再对齐一次，否则「加入房间」会停在片头。
v.addEventListener('loadedmetadata',function(){
  if(st) applyPlayback(st,true);
});
// 解不了的时候给个说人话的解释（Safari 碰上 hev1 的 HEVC 就是这种黑屏），
// 别让人一直对着黑屏点。
v.addEventListener('error',function(){
  var e=v.error;
  if(e&&e.code===4){
    hint('这台设备解不了这个视频的编码（HEVC/HDR 最常见）：换台设备，'
       + '或用目录里的「视频转码工具」转成 H.264 再看');
  }else{
    hint('视频加载失败，点一下画面重试；一直不行就换 Chrome 打开');
  }
});
setInterval(function(){
  if(!st||drag||v.seeking||ended) return;
  render();
  // 房间在播、这台却停着：补一次 play()。倒计时结束那一下画面常常还没就绪
  // （hls.js 首片没到、或者浏览器拦了自动播放），以前没有任何地方会再叫它，
  // 房主就一直停在暂停状态自己不知道，观众却在跟着服务端往下走。
  if(st.playing&&v.paused&&!cdInt&&v.readyState>=2
     &&Date.now()/1000-userPauseAt>2){
    v.play().catch(function(){});
  }
  // 房主是全屋的基准：他的画面绝不自动纠正——一纠正就是肉眼可见的倒退。
  // 反过来由他定期把真实播放头报上去（见下面的 tick），让观众照着对齐。
  if(isHost) return;
  if(Date.now()/1000 < (window.__localSkip||0)) return;   // 刚手动步进过：先让人看 5 秒
  if(cdInt||!st.playing||v.readyState<3) return;   // 倒计时中别去纠
  var exp=st.t+(Date.now()/1000-(st.lw||Date.now()/1000))*st.rate;
  var tgt=toLocal(exp);          // 本地播放头 = 绝对位置 - 这一路的起点
  var d=v.currentTime-tgt;
  // 误差大了直接 seek（会跳一下，但音画永远对齐）；只对 0.7~1.5 秒的小误差
  // 用 playbackRate 平滑追——超过 1.5 秒还靠变速追，MSE 下音轨重采样容易和画面
  // 越拉越开（音画不同步），而且追得久，不如跳一下干脆。
  if(d>1.5||d<-1.5){ try{ v.currentTime=tgt; }catch(e){} }
  else if(Math.abs(d)>0.7){ try{ v.playbackRate=st.rate*(d>0?0.97:1.03); }catch(e){} }
  else if(Math.abs(v.playbackRate-st.rate)>0.001){ try{ v.playbackRate=st.rate; }catch(e){} }
},1000);
// 房主每 8 秒汇报一次真实播放头：服务端锚点跟着他的画面走，观众才有准确参照
// （不吃这一口的话，房主一卡顿，服务端还以为大家该在更后面，观众就全飘了）
setInterval(function(){
  if(!isHost||!joined||ended||drag||!st||!st.playing) return;
  if(!v||v.paused||v.seeking||v.readyState<2) return;
  ctl({op:'tick', t:toAbs(v.currentTime)});
},8000);
// 全屏：铺满的是「画面 + 控制条」那一整块（#wbox），这样全屏里还能暂停、拖进度。
// 只给 <video> 全屏的话，自定义控制条会被挡在外面，看片时连暂停都按不到。
function fullToggle(){
  var d=document;
  var fe=d.fullscreenElement||d.webkitFullscreenElement||d.mozFullScreenElement;
  if(fe){
    (d.exitFullscreen||d.webkitExitFullscreen||d.mozCancelFullScreen||function(){}).call(d);
    return;
  }
  var box=$('wbox');
  if(!box) return;
  var rq=box.requestFullscreen||box.webkitRequestFullscreen||box.mozRequestFullScreen;
  if(rq){
    // 新版浏览器返回 Promise：不给全屏时是 reject，不是 throw，得单独兜住，
    // 否则控制台里会留一条吓人的未捕获异常
    try{
      var pr=rq.call(box);
      if(pr&&pr.catch) pr.catch(function(){ hint('浏览器拦了这次全屏，再点一次试试'); });
    }catch(e){ hint('这个浏览器不让全屏'); }
    return;
  }
  if(v.webkitEnterFullscreen){ v.webkitEnterFullscreen(); return; }   // iOS Safari：只能让播放器自己全屏
  hint('这个浏览器不支持全屏');
}
function fsLabel(){
  var b=$('fs');
  if(!b) return;
  b.textContent=(document.fullscreenElement||document.webkitFullscreenElement
                 ||document.mozFullScreenElement)?'缩小':'全屏';
}
document.addEventListener('fullscreenchange',fsLabel);
document.addEventListener('webkitfullscreenchange',fsLabel);
document.addEventListener('mozfullscreenchange',fsLabel);

// 全屏时控制条自动淡出：鼠标 2.5 秒不动就藏起来，一动就出来（暂停时保持可见）
var idleT=null;
function fsNow(){
  return !!(document.fullscreenElement||document.webkitFullscreenElement
            ||document.mozFullScreenElement);
}
function ctlShow(){
  var c=$('wctl'), b=$('wbox'), cc0=$('chatcard');
  if(c) c.classList.remove('hide');
  if(cc0) cc0.classList.remove('hide');
  if(b) b.classList.remove('idle');
  idleRestart(2500);
}
// 重新起一次「多久没动就淡出」的计时。chatFocus/发送完都要来一下：
// 以前按下回车只是把 .hide 摘掉，却没人重新排这个计时器，
// 于是「聊天」标题和「收起」按钮就永远挂在画面上了（用户反馈的那个）。
function idleRestart(ms){
  if(idleT) clearTimeout(idleT);
  idleT=setTimeout(hideBar,ms||2500);
}
function hideBar(){
  if(!joined) return;                  // 还没进房间就别藏，免得找不到「加入」
  if(st&&!st.playing) return;          // 暂停着就别藏，不然想按继续都找不到
  // 有提示正显示着（「正在定位…」「这段还没转好」）就先别藏：
  // 提示文字挂在控制条里，条一淡出等于把提示也藏了
  var hp=$('hint');
  if(hp&&hp.style.display!=='none'){
    idleT=setTimeout(hideBar,1500);
    return;
  }
  var c2=$('wctl'), bb=$('wbox'), cc=$('chatcard'), inp=$('chatin');
  // 正在打字：控制条照样淡出，鼠标也别藏（要能点发送）。聊天卡片整块进
  // 「隐身」态也没关系——输入栏靠 .typing 显形（CSS），标题和收起按钮跟着藏，
  // 画面更干净；占位一直留着，所以显形/隐身都不会顶动聊天记录。
  var typing=!!(inp&&document.activeElement===inp);
  if(c2) c2.classList.add('hide');
  if(cc&&fsNow()) cc.classList.add('hide');
  if(bb&&fsNow()&&!typing) bb.classList.add('idle');
}
// 全屏时聊天区贴住控制条上沿：控制条高度会随「提示/在线人数」变，
// 写死 bottom 会压住进度条，所以按实际高度算一次。
function placeChat(){
  var c=$('wctl'), cc=$('chatcard');
  if(!cc) return;
  // 进出全屏时聊天是两套顺序（非全屏新→旧、全屏旧→新），切换的一瞬间翻一次
  var _fs=fsNow();
  if(cc.__fs===undefined){ cc.__fs=_fs; }
  else if(cc.__fs!==_fs){ cc.__fs=_fs; flipChatOrder(); }
  if(!_fs){
    cc.style.bottom=''; cc.style.maxHeight=''; cc.__auto=0;
    fitFsChat();                     // 把全屏时加在记录区上的限高摘掉
    // 退出全屏要把「收起」复位，否则窗口模式里聊天还是缩着的
    if(cc.classList.contains('mini')){
      cc.classList.remove('mini');
      var b2=$('chatmin'); if(b2) b2.textContent='收起';
    }
    return;
  }
  // 全屏默认把输入栏收起来（占位照留）：画面干净，按回车随时叫出来。
  // 只加类不动布局——.nocode 在全屏里是 visibility:hidden，行高一直在。
  if(!cc.classList.contains('nocode')) cc.classList.add('nocode');
  // 手机（竖屏横屏都算）：聊天块往画面上一压就是半个屏，进全屏先收成
  // 「聊天」小按钮，想看再点开；电脑/平板够大就照常摆着
  if(Math.min(window.innerWidth,window.innerHeight)<640){
    if(!cc.__auto){
      cc.__auto=1;
      if(!cc.classList.contains('mini')) WR_chatmin();
    }
  }else if(cc.__auto){
    cc.__auto=0;
    if(cc.classList.contains('mini')) WR_chatmin();
  }
  var h=Math.round((c&&c.getBoundingClientRect().height)||0);
  // 和控制条留出空隙：贴太近时输入框下沿几乎顶在「暂停」上
  var b=h+24;
  // 高度必须设上限：消息一多，滚动条能一路拉满、直接压在画面上
  var mh=Math.max(140, Math.min(Math.round(window.innerHeight*0.42),
                                Math.round(window.innerHeight-b-24)));
  if(cc.__b!==b){ cc.style.bottom=b+'px'; cc.__b=b; }
  if(cc.__mh!==mh){ cc.style.maxHeight=mh+'px'; cc.__mh=mh; }
  fitFsChat();                       // 卡片高度定了，才知道记录区该露几行
}
window.addEventListener('resize',placeChat);
window.WR_placeChat=placeChat;
// 空格 暂停/继续，← / → 前进后退，F 全屏，回车 打字/发送；在输入框里打字时不拦
document.addEventListener('keydown',function(e){
  var t=e.target||{};
  var tag=(t.tagName||'').toUpperCase();
  if(tag==='INPUT'||tag==='TEXTAREA'||tag==='SELECT'||t.isContentEditable) return;
  if(e.altKey||e.ctrlKey||e.metaKey) return;
  // 回车：看片时按一下，光标就进聊天框、可以打字；打完在框里再按一次回车发送
  // （发送走输入框自己的 Enter；没打字就不发）
  if(e.key==='Enter'){
    if(!joined) return;              // 还没加入房间：别抢「加入一起看」的回车
    e.preventDefault();
    chatFocus();
    return;
  }
  if(e.key===' '||e.code==='Space'){
    e.preventDefault();
    if(joined&&!ended) toggle();
    return;
  }
  if(e.key==='ArrowLeft'){ e.preventDefault(); WR_step(-1); return; }
  if(e.key==='ArrowRight'){ e.preventDefault(); WR_step(1); return; }
  if(e.key==='f'||e.key==='F'){ e.preventDefault(); WR_full(); return; }
});
document.addEventListener('mousemove',ctlShow);
document.addEventListener('touchstart',function(){ ctlShow(); },{passive:true});
document.addEventListener('fullscreenchange',function(){ if(fsNow()) ctlShow(); placeChat(); });
document.addEventListener('webkitfullscreenchange',function(){ if(fsNow()) ctlShow(); placeChat(); });
window.WR_show=ctlShow;
window.WR_full=fullToggle;
window.WR_enter=enter;
window.WR_toggle=toggle;
window.WR_rename=renameMe;
window.WR_sync=syncNow;
window.addEventListener('pagehide',function(){
  if(!cid) return;
  try{ vLeave(); }catch(e){}
  try{
    navigator.sendBeacon('/watch/'+W.rid+'/leave?k='+encodeURIComponent(W.k),
      new Blob([JSON.stringify({c:cid,s:memberSec})],{type:'application/json'}));
  }catch(e){}
});
// 输入框失焦（点了画面、按 Esc、发送完）：退出 .typing 并重新排空闲计时，
// 全屏下很快就会把输入栏收回去。延迟 140ms 是给「点按钮」留的余地：
// mousedown 引起失焦、mouseup 才派 click，中间那一瞬不能先把这一行藏掉。
(function(){
  var inp=$('chatin');
  if(!inp) return;
  var offT=null;
  inp.addEventListener('blur',function(){
    if(offT) clearTimeout(offT);
    offT=setTimeout(function(){
      offT=null;
      var cc=$('chatcard');
      if(cc) cc.classList.remove('typing');
      idleRestart(1500);
    },140);
  });
  inp.addEventListener('focus',function(){
    if(offT){ clearTimeout(offT); offT=null; }
  });
})();
initTrack();
})();
'''


def bg_rule_css(palette, bg_url):
    """有背景图时的页面规则：铺图 + 压暗 + 卡片毛玻璃 + 文字阴影。

    page()（公开页）和控制台共用。bg_url 只认服务端生成的
    /bg/<main|share|party>?v=<mtime>，别的写法一律返回空。
    """
    t = normalize_theme(palette)
    bg_url = str(bg_url or "")
    if not re.fullmatch(r"/bg/(main|share|party)\?v=\d+", bg_url):
        return ""
    # 用页面底色压（暗主题压黑、浅主题压白），两种配色都不会让文字糊在图上；
    # 浅色压得轻一点（0.42），否则背景图被米白糊成水印；暗色 0.55。
    bg_rgb = _hex_rgb(t["bg"]) or (10, 12, 16)
    light = (0.299 * bg_rgb[0] + 0.587 * bg_rgb[1] + 0.114 * bg_rgb[2]) / 255.0 > 0.5
    overlay = _rgba(t["bg"], .42 if light else .55)
    shade = "rgba(0,0,0,.30)" if light else _rgba(t["bg"], .85)
    return ('body.has-bg{background:linear-gradient(%s,%s),url("%s") '
            'center/cover no-repeat fixed}'
            'body.has-bg .card{backdrop-filter:blur(10px);'
            '-webkit-backdrop-filter:blur(10px)}'
            # 控制条压在视频画面上：它一模糊，进度条下面的画面也跟着糊。
            'body.has-bg #wctl{backdrop-filter:none;'
            '-webkit-backdrop-filter:none}'
            # 全屏聊天是透明浮层：backdrop-filter 会让里面半透明的输入框
            # 在 Chromium 上出现边缘裁切 / 圆角断裂，整块也一起去掉。
            'body.has-bg #wbox:fullscreen #chatcard,'
            'body.has-bg #wbox:-webkit-full-screen #chatcard{'
            'backdrop-filter:none;-webkit-backdrop-filter:none}'
            'body.has-bg h1,body.has-bg .sub,body.has-bg .crumb,'
            'body.has-bg .footer,body.has-bg #wtitle{'
            'text-shadow:0 1px 7px %s}'
            'body.has-bg .sub,body.has-bg .crumb,body.has-bg .footer{'
            'color:var(--text);opacity:.9}'
            'body.has-bg .btn.ghost{background:%s}'
            % (overlay, overlay, bg_url, shade, overlay))


def page(title, body, owner=None, theme="dark", palette=None, bg_url=""):
    """公开页外壳。全站统一暗底，和控制台 / 一起看共用同一套配色变量。

    theme 参数只为兼容旧调用保留（现在只有一套主题）；
    palette 是调用方传入的六个可调颜色；bg_url 非空时页面铺背景图，
    卡片自动变半透明（glass），让背景透出来。
    """
    footer = (f'ZerolFS · 由 {html.escape(owner)} 分享' if owner
              else 'ZerolFS · 仅供分享文件使用')
    t = normalize_theme(palette)
    theme_color = t["bg"]
    # 背景图地址只可能是服务端自己生成的 /bg/<target>?v=<mtime>；
    # 任何别的写法一律忽略（避免把任意字符串拼进 CSS 的 url()）。
    bg_url = str(bg_url or "")
    if not re.fullmatch(r"/bg/(main|share|party)\?v=\d+", bg_url):
        bg_url = ""
    glass = bool(bg_url)
    body_cls = ' class="has-bg"' if glass else ''
    bg_rule = bg_rule_css(t, bg_url)
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="theme-color" content="{theme_color}">
<meta name="color-scheme" content="dark">
<meta name="robots" content="noindex,nofollow">
<title>{html.escape(title)}</title>
<style>{theme_css(t, glass=glass)}{BASE_CSS}{bg_rule}</style>
</head><body{body_cls}><div class="wrap">{body}
<div class="footer">{footer}</div>
</div></body></html>"""


# ---------------------------------------------------------------- 公网侧

class _ChunkedWriter:
    """把写入转成 HTTP chunked 分块，并统计已发出的字节（流式 zip 用）。

    用 chunked 而不是「关连接界长度」，是为了让浏览器/中转一收到结束块就知道下载完了，
    否则经 Natter 之类的中转转发时，FIN 可能迟迟不传，下载会一直转圈。
    """

    def __init__(self, wfile):
        self.wfile = wfile
        self.n = 0
        self.done = False
        self.broken = False

    def write(self, b):
        if not b:
            return 0
        try:
            self.wfile.write(b"%X\r\n" % len(b))
            self.wfile.write(b)
            self.wfile.write(b"\r\n")
        except Exception:
            self.broken = True
            raise
        self.n += len(b)
        return len(b)

    def flush(self):
        try:
            self.wfile.flush()
        except Exception:
            self.broken = True

    def finish(self):
        if self.done or self.broken:
            return
        self.done = True
        try:
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except Exception:
            self.broken = True


def iter_zip_files(root: Path):
    """迭代遍历目录产出 (文件, 相对名)，供整包 zip 使用。

    junction/软链接跟随进入（与浏览页行为一致，机器主人自己建的链接是有意分享），
    循环防护用「已解析路径去重」：任何循环必然重复经过同一个真实目录，去重即免疫。
    . _ 开头的隐藏项跳过。"""
    root_res = root.resolve()
    visited = {root_res}
    stack = [(root, "", 0)]
    while stack:
        d, prefix, depth = stack.pop()
        try:
            entries = sorted(d.iterdir(), key=lambda x: x.name.lower())
        except OSError:
            continue
        for e in entries:
            if is_hidden_name(e.name):
                continue
            try:
                is_dir = e.is_dir()
            except OSError:
                continue
            rel = prefix + e.name
            if is_dir:
                if depth >= 16:
                    continue
                try:
                    resolved = e.resolve()
                except OSError:
                    continue
                if not resolved.is_relative_to(root_res):
                    continue                  # 指向分享范围外的链接：跳过（与浏览一致）
                if resolved in visited:       # 指向范围内的自指循环：去重拦下
                    continue
                visited.add(resolved)
                stack.append((e, rel + "/", depth + 1))
            else:
                # 文件软链接也要校验：指向分享范围外的文件不能被打进 zip。
                # 以前只有目录做校验，结果浏览页点它是 403，整包下载却能把它塞进去。
                try:
                    fres = e.resolve()
                except OSError:
                    continue
                if not fres.is_relative_to(root_res):
                    continue
                yield e, rel


# 转码会话空闲多久算「没人看了」，由 janitor 收掉。
# 不能太短：播放器**暂停**时是不发分片请求的（hls.js 缓冲到 maxBufferLength 就停手），
# 以前给 45 秒，暂停一分钟回来点「继续」，会话早被删了 → 分片 404、hls.js 报
# 「这段还没转好」，只能整页刷新。5 分钟足够人接个水、回条消息，又不至于
# 让一次没看完的转码长期占着 data\mkv_cache。房间有人时另有豁免（holds_sid）。
HLS_IDLE_SEC = 300

# 一起看「拖动重建转码」：两次重建之间至少隔这么久。
# 房主往往会连着拖几下，每拖一下都杀一路 ffmpeg 再起一路，容易把机器拖垮；
# 1.5 秒够 ffmpeg 把首片吐出来，又能让人正常连拖。
REBUILD_MIN_GAP = 1.5

# 片头倒计时：房主点开播后，全屋一起数 3-2-1 再开画面。
# 各设备按自己的缓冲速度起播，不数这一下开局常差 1~2 秒。
COUNTDOWN_SEC = 3.5


class HlsSession:
    """一次「在线播放」会话：ffmpeg 把源文件切成 HLS 分片，播放页按 m3u8 拉流。

    会话按需启动、空闲超时清理；同一个 sid 的 m3u8 与分片放在自己目录里，
    相对路径天然成立，播放器不用额外配置。
    """

    def __init__(self, sid, src, code, workdir, start=0.0):
        self.sid = sid
        self.src = Path(src)
        self.code = code
        self.dir = Path(workdir)
        # 这一路是从源的第几秒开始转的（拖动重建会用到）：
        # ffmpeg 用 -ss 前置于 -i，输出时间轴从 0 重新开始，所以
        # 客户端看到的 currentTime 是「相对本会话」的，要加上它才是绝对位置。
        # 名字不能叫 start：这个类有个 start(ffmpeg, cmd) 方法，会被盖掉。
        self.src_start = float(start or 0.0)
        self.proc = None
        self.created = time.time()
        self.last_access = time.time()
        self.error = ""
        self.key = None            # (真实路径, mtime, 大小)：同文件多人播放时复用同一路转码
        self.room_mode = False     # 一起看房间发起的会话（2 秒分片，强制重编码）
        self.codes = set()         # 创建/复用这个会话的口令；分片按这个集合鉴权
        self.public = False        # open_access/无口令发起的播放会话
        self.err_lines = collections.deque(maxlen=80)   # ffmpeg stderr 最后几行
        # 流量统计：一次播放会话算一条「传输」，分片的字节累加进同一条，
        # 会话结束（stop_hls）时才落进「最近完成」，否则每 4 秒一个分片会刷满列表。
        self.aid = None
        self.sent = 0
        self.closed = False        # 会话已归档：之后迟到的分片请求不许再开新条目
        # 目录是「预转码缓存」而不是本会话自己造的：分片是只读共享的，可能同时
        # 有好几路会话指着同一份，stop() 绝不能 rmtree，否则一个人看完就把大家
        # 共用的缓存删了（下次又得从头转一遍）。
        self.persist = False
        # 控制台「视频配置」选的音轨/字幕（源的全局 stream index）。
        # sub_index=-1 表示明确不要字幕；None 表示按 pick_subtitle 自动挑。
        self.audio_index = None
        self.sub_index = None
        # 这个会话被哪些「播放页实例」拉着：播放页切换音轨/字幕或关页面时，
        # 只摘掉自己那个随机 tag，等一个 tag 都不剩才真正停——同一个会话
        # 可能被同音轨/字幕的多个观众复用，不能按口令直接停。
        self.client_tags = set()
        self.act_lock = threading.Lock()

    def note_traffic(self, app, ip, nbytes):
        with self.act_lock:
            # 会话被 janitor 停掉时，可能还有一个分片正在写出（它先拿到了 sess 引用）。
            # 这时再 start() 会造出一条永远 finish 不了的记录，「正在传输」里挂到重启。
            if self.closed:
                return
            if self.aid is None:
                self.aid = app.activity.start(
                    ip, self.src.name + "（在线播放）", 0, kind="hls")
            self.sent += nbytes
            app.activity.progress(self.aid, self.sent)

    def finish_traffic(self, activity):
        with self.act_lock:
            self.closed = True
            aid, self.aid = self.aid, None
            sent = self.sent
        if aid is not None:
            activity.finish(aid, ok=True, sent=sent)

    def start(self, ffmpeg, cmd):
        self.dir.mkdir(parents=True, exist_ok=True)
        try:
            self.proc = subprocess.Popen(
                cmd, cwd=str(self.dir), stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                creationflags=CREATE_NO_WINDOW)
        except OSError as exc:
            self.error = "无法启动 ffmpeg：%s" % exc
            return False
        # 必须把 stderr 读掉：否则错误输出多了会把管道写满，ffmpeg 反向卡死，
        # 而且失败时控制台/日志里一个字的原因都没有。
        threading.Thread(target=self._read_stderr,
                         args=(self.proc,), daemon=True).start()
        return True

    def _read_stderr(self, proc):
        try:
            for line in proc.stderr:
                text = line.decode("utf-8", "replace").rstrip()
                if text:
                    self.err_lines.append(text)
        except Exception:
            pass
        finally:
            try:
                proc.stderr.close()
            except Exception:
                pass

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def finished_ok(self):
        """ffmpeg 是正常转完退出的（退出码 0）。

        区分「转完了」和「中途死了」必须看退出码，不能看「有没有 m3u8」：
        中途被杀/出错时 m3u8 里已经写了一部分分片，文件非空——按「非空就算
        转完」判，这间房会永远停在那一段，拖也拖不动、刷新也没用。
        """
        p = self.proc
        return bool(p is not None and p.poll() == 0)

    def stop(self):
        proc = self.proc
        self.proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    # kill 之后也要 wait：不回收的话进程句柄会一直挂到 GC，
                    # 频繁拖动重建时能攒出一堆没释放的句柄
                    try:
                        proc.wait(timeout=2)
                    except Exception:
                        pass
            except Exception:
                pass
        if self.persist:
            # 预转码缓存：只解除会话，不动磁盘（别把大家共用的那份删了）
            return
        try:
            shutil.rmtree(self.dir, ignore_errors=True)
        except Exception:
            pass


def clean_nick(name):
    """观众昵称：去首尾空白、压缩连续空白、限 16 字符。空了返回空串。"""
    return " ".join(str(name or "").split())[:16]


# -- 观众身份（vid）与个人资料 ------------------------------------------------
# 没有账号体系，就用「这台设备」当身份：浏览器首次访问生成 32 位随机 hex，
# 之后的昵称/头像/配色都挂在它下面。vid 是客户端自称的，猜不到就够了，
# 不做签名（小圈子，不值得为此让每台设备多存一份密钥）。
VID_RE = re.compile(r"^[0-9a-f]{32}$")
PROFILE_DIR = DATA_DIR / "profiles"
AVATAR_DIR = DATA_DIR / "avatars"
AVATAR_MAX = 96 * 1024            # 前端会压到 ~10KB，留点余量给别的编码参数
PROFILE_COLORS = ("#7FB3FF", "#5ec97b", "#6aa9ff", "#c58cff",
                  "#ff8fa3", "#5ad2c8", "#e0c060", "#9aa4b2")


def vid_ok(vid):
    return bool(VID_RE.match(str(vid or "")))


def profile_path(vid):
    return PROFILE_DIR / (vid + ".json")


def load_profile(vid):
    """读一个人的资料：{name, color, updated}。没有就返回空 dict。"""
    if not vid_ok(vid):
        return {}
    try:
        raw = profile_path(vid).read_text(encoding="utf-8")
        d = json.loads(raw)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_profile(vid, patch):
    """合并写回；vid 非法或写盘失败返回 None。

    nick_color 是「聊天里昵称的字色」，和 color（头像底/标识色）分开存：
    前者默认是白（聊天区是暗底），后者默认由 vid 推出来，不互相打架。
    """
    if not vid_ok(vid):
        return None
    p = load_profile(vid)
    for k, v in (patch or {}).items():
        if k in ("name", "color", "nick_color", "key"):
            p[k] = v
    p["vid"] = vid
    p["updated"] = int(time.time())
    try:
        PROFILE_DIR.mkdir(parents=True, exist_ok=True)
        profile_path(vid).write_text(json.dumps(p, ensure_ascii=False),
                                     encoding="utf-8")
    except OSError:
        return None
    return p


def profile_key(vkey):
    """设备私钥的摘要：只存摘要，不存原文。"""
    return hashlib.sha256(str(vkey or "").encode("utf-8")).hexdigest()


def check_profile_key(vid, vkey):
    """这台设备的私钥对不对。

    资料第一次写的时候把 key 绑上；之后必须一致。vid 会随房间状态广播，
    光凭它就能把别人的昵称/头像换掉，所以写接口必须验这个。
    """
    vkey = str(vkey or "").strip()
    if not vid_ok(vid) or len(vkey) < 16:
        return False
    prof = load_profile(vid)
    want = str(prof.get("key") or "")
    got = profile_key(vkey)
    if want:
        return secrets.compare_digest(want, got)
    # 老资料没有 key：第一次写时绑定，之后按绑定值校验
    return save_profile(vid, {"key": got}) is not None


def profile_color(prof, vid):
    """没设过就给一个由 vid 推出来的固定色，同一个人到哪儿都是一个颜色。"""
    c = str((prof or {}).get("color") or "")
    if re.fullmatch(r"#[0-9a-fA-F]{6}", c):
        return c.lower()
    try:
        h = int(str(vid)[:8], 16)
    except ValueError:
        h = 0
    return PROFILE_COLORS[h % len(PROFILE_COLORS)]


def avatar_path(vid):
    return AVATAR_DIR / (vid + ".jpg")


def avatar_url(vid):
    """带头像的版本号：换过头像 URL 立刻变，没换就一直是同一串（可强缓存）。"""
    if not vid_ok(vid):
        return ""
    try:
        st = avatar_path(vid).stat()
    except OSError:
        return ""
    if st.st_size <= 0:
        return ""
    return "/a/%s?v=%d" % (vid, int(st.st_mtime))


# -- 站长头像：跟着「署名」走，不跟着浏览器 -----------------------------------
# 普通人的头像挂在设备 vid 上（换浏览器就没了）；房主的头像要长期不变，
# 所以单独存一份在 data\owner_avatar.jpg，任何浏览器进来都是这张。
OWNER_AVATAR = DATA_DIR / "owner_avatar.jpg"


def owner_avatar_url():
    try:
        st = OWNER_AVATAR.stat()
    except OSError:
        return ""
    if st.st_size <= 0:
        return ""
    return "/oa?v=%d" % int(st.st_mtime)


def image_ok_jpeg(data):
    """只收真 JPEG：魔数不对的一律拒（伪装成图片的 html/svg 就是 XSS 入口）。"""
    return bool(data) and len(data) >= 4 and data[:3] == b"\xff\xd8\xff"


# ---------------------------------------------------------------- DDNS
# 家宽是动态 IP，域名要跟着走，否则哪天 IP 一换，域名就指到别人家去了。
# 配置放 data\dns.json：{"provider":"ali","key":"…","secret":"…",
#                        "domain":"example.com","rr":"@","ttl":600}
#
# 默认不启用：没有 dns.json 时静默跳过；一个域名同时只管 A 或 AAAA 其中一条，
# 避免多个程序互相覆盖记录。
DNS_CFG = DATA_DIR / "dns.json"


def _ali_enc(s):
    return quote(str(s), safe="~")


def ali_dns(cfg, action, extra=None):
    """阿里云 DNS 的 RPC 调用：手写签名，不引任何 SDK。

    签名规则：参数按名字排序拼成 query → "GET&%2F&" + 转义后的 query
    → HMAC-SHA1(AccessKeySecret + "&") → Base64。"""
    import base64
    import hashlib
    import hmac
    import uuid
    p = {
        "Format": "JSON",
        "Version": "2015-01-09",
        "AccessKeyId": cfg["key"],
        "SignatureMethod": "HMAC-SHA1",
        "SignatureVersion": "1.0",
        "SignatureNonce": uuid.uuid4().hex,
        "Timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "Action": action,
    }
    for k, v in (extra or {}).items():
        p[k] = v
    q = "&".join("%s=%s" % (_ali_enc(k), _ali_enc(p[k])) for k in sorted(p))
    sign = base64.b64encode(
        hmac.new((str(cfg["secret"]) + "&").encode(),
                 ("GET&%2F&" + _ali_enc(q)).encode(),
                 hashlib.sha1).digest()).decode()
    url = "https://alidns.aliyuncs.com/?Signature=" + _ali_enc(sign) + "&" + q
    req = urllib.request.Request(url, headers={"User-Agent": "zerolfs-ddns"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode("utf-8"))


class Ddns:
    """把域名 A 记录跟着公网 IP 走，5 分钟核对一次。"""

    def __init__(self, app):
        self.app = app
        self.last = ""
        self.last_err = ""
        try:
            self.cfg = json.loads(DNS_CFG.read_text(encoding="utf-8"))
            if not isinstance(self.cfg, dict):
                self.cfg = {}
        except (OSError, ValueError):
            self.cfg = {}

    def enabled(self):
        c = self.cfg
        return bool(c.get("key") and c.get("secret") and c.get("domain"))

    def fqdn(self):
        rr = str(self.cfg.get("rr") or "@")
        d = str(self.cfg.get("domain") or "")
        return d if rr in ("", "@") else rr + "." + d

    def public_ip(self):
        """先问 Natter（它已经在跟公网打交道），拿不到再问公共服务。"""
        try:
            o = self.app.natter.outer_url() or ""
        except Exception:
            o = ""
        if o:
            try:
                host = urlsplit(o).hostname or ""
                if re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", host):
                    return host
            except ValueError:
                pass
        for u in ("https://api.ipify.org", "https://ipinfo.io/ip"):
            try:
                with urllib.request.urlopen(u, timeout=8) as r:
                    ip = r.read().decode().strip()
                if re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", ip):
                    return ip
            except Exception:
                continue
        return ""

    def sync(self, force=False):
        """核对一次：记录不存在就建，值不对就改。返回是否真的动了手。"""
        if not self.enabled():
            return False
        ip = self.public_ip()
        if not ip:
            raise RuntimeError("取不到公网 IP")
        if ip == self.last and not force:
            return False
        rr = str(self.cfg.get("rr") or "@")
        domain = str(self.cfg["domain"])
        ttl = str(self.cfg.get("ttl") or 600)
        recs = ali_dns(self.cfg, "DescribeDomainRecords",
                       {"DomainName": domain, "RRKeyWord": rr, "Type": "A"})
        hit = None
        for r0 in (recs.get("DomainRecords") or {}).get("Record") or []:
            if r0.get("RR") == rr:
                hit = r0
                break
        if hit:
            if hit.get("Value") == ip and str(hit.get("TTL")) == ttl:
                self.last = ip
                self.last_err = ""
                return False
            ali_dns(self.cfg, "UpdateDomainRecord",
                    {"RecordId": hit["RecordId"], "RR": rr, "Type": "A",
                     "Value": ip, "TTL": ttl})
        else:
            ali_dns(self.cfg, "AddDomainRecord",
                    {"DomainName": domain, "RR": rr, "Type": "A",
                     "Value": ip, "TTL": ttl})
        self.last = ip
        self.last_err = ""
        log("DDNS：%s → %s" % (self.fqdn(), ip))
        return True

    def state(self):
        return {"enabled": self.enabled(), "domain": self.fqdn(),
                "ip": self.last, "error": self.last_err}

    def start(self):
        if not self.enabled():
            return
        def loop():
            while True:
                try:
                    self.sync()
                except Exception as exc:
                    self.last_err = str(exc)
                    log("DDNS 出错：%s" % exc)
                time.sleep(300)
        threading.Thread(target=loop, daemon=True).start()
        log("DDNS 已启动：每 5 分钟核对 %s" % self.fqdn())


# 同时挂起的一起看长轮询数上限。每一条 poll 挂约 20 秒占一个线程，
# 持有房间链接即可开任意多连接把线程池耗尽（Slowloris 变种）。超出上限的
# poll 这轮不再挂起，直接返回当前状态——客户端 30ms 后又会再问，等价于降级成快轮询。
POLL_SLOTS = threading.BoundedSemaphore(32)

# 一条 SSE 连接最多挂多久：到点主动收尾，让浏览器自己重连（EventSource 自带重连）。
# 不设上限的话，某个观众页面卡死/休眠后，服务端会留一条永远不结束的线程。
SSE_MAX_SEC = 30 * 60


class WatchRoom:
    """一起看房间：一路 HLS 会话 + 一份共享的播放锚点。

    服务端**不推流**，只维护「房间时间轴走到哪了」；各人浏览器自己对齐。
    好处是同一部片只转一路，人多人少吃的显卡一样，代价只是上行带宽随人数涨。

    权限按「共享遥控器」定：暂停/继续谁都能按，拖动和倍速只有房主能发。
    这不是为了管控，而是——允许各人自己拖，就必然对不上。
    """

    POLL_HOLD = 20        # 长轮询最长挂多久（比 handler 的 30 秒空闲超时短）
    MEMBER_TTL = 12       # 成员多久没心跳算掉线。手机直接关浏览器不会发离开，
                          # 只能靠这个兜；25 秒太长，用户看着像"人还在房间里"
    IDLE_CLOSE = 30 * 60  # 房间一个人都没有、且空转这么久就自动解散

    def __init__(self, rid, src, scope, code, host_key, duration=0.0,
                 playlist=None, title=""):
        self.rid = rid
        # playlist：房间要放的片子。单个文件就是一项；选了一个文件夹时
        # 是里面排好序的若干集，房主可以在房间页里换集。
        self.playlist = [Path(x) for x in (playlist or [src])] or [Path(src)]
        self.idx = 0
        self.scope = scope          # "share" 或 "extra:<绝对路径>"
        self.code = code
        self.host_key = host_key
        self.title = (title or "").strip()[:60]
        self.duration = float(duration or 0)
        self.sid = None             # 复用的 HLS 会话 id
        self.start = 0.0            # 当前这一路转码是从源的第几秒开始的（拖动重建会变）
        self.last_rebuild = 0.0     # 上次拖动重建的时刻（防连拖把 ffmpeg 反复杀掉）
        self.gen = 0                # 换流代号（换集 / 拖动重建时 +1，客户端据此换源）
        self.ver = 1                # 每次状态变化 +1，客户端靠它判断要不要重新对齐
        # 语音信令的定向队列：cid -> [msg]。offer/answer/candidate 只该被
        # 目标那个人看到，不能混进广播状态里
        self._voice_q = {}
        self.t = 0.0                # 锚点媒体时间（绝对位置）
        self.wall = time.time()     # 锚点时的服务器时间
        self.start_at = 0.0         # 片头倒计时的结束时刻（0 = 没有倒计时）
        self.played_once = False    # 倒计时只在「这一集第一次开播」时数
        self.playing = False
        self.rate = 1.0
        self.created = time.time()
        # 最后一次「有人在这里」的时刻：房间空转解散要按它算，不能按创建时间。
        # 按创建时间算的话，看了 40 分钟的房间里最后一个人一关页面（或者手机
        # 切后台 30 秒心跳断掉、成员被清），下一轮 janitor 立刻就把房间解散了——
        # 表现为「刚还在看，再打开链接就失效」。
        self.last_seen = self.created
        self.closed = False
        self._seq = 0               # 访客编号用
        self.members = {}           # cid -> {...}
        self._lock = threading.Lock()
        self._cv = threading.Condition(self._lock)
        self.chat = []              # 聊天消息 [{name, text, ts}]
        self.chat_ver = 0           # 聊天版本（客户端增量拉取用）
        # 只随「播放状态」变的版本号：聊天/进出房间不该让客户端重新对进度，
        # 否则发一条消息观众画面就跳一下
        self.pver = 0

    @property
    def src(self):
        """当前这一集的路径（房间只有一个文件时就一直是它）。"""
        return self.playlist[min(self.idx, len(self.playlist) - 1)]

    @property
    def label(self):
        """房间对外显示的名字：填了片名就用片名，否则用目录名/文件名。"""
        if self.title:
            return self.title
        return self.playlist[0].stem if len(self.playlist) > 1 else self.playlist[0].name

    def notify_snapshot(self):
        """给状态通知用的轻量快照：只要协议字段，不含成员名单/IP/口令。"""
        with self._lock:
            now = time.time()
            dur = float(self.duration or 0.0)
            if dur != dur or dur < 0:       # NaN / 负数按未知处理
                dur = 0.0
            pos = self._expect_locked(now) if self.playing else self.t
            try:
                pos = float(pos)
            except (TypeError, ValueError):
                pos = 0.0
            if pos != pos or pos < 0:
                pos = 0.0
            pos = min(pos, dur) if dur > 0 else 0.0
            try:
                rate = float(self.rate or 1.0)
            except (TypeError, ValueError):
                rate = 1.0
            rate = min(4.0, max(0.25, rate))
            return {
                "playing": bool(self.playing),
                "played_once": bool(self.played_once),
                "title": self.label,
                "ep": int(self.idx) + 1,
                "eps": max(1, len(self.playlist)),
                "position": pos,
                "duration": dur,
                "rate": rate,
                "members": sum(1 for m in self.members.values()
                               if now - m["last"] <= self.MEMBER_TTL),
            }

    def set_episode(self, idx, sid, duration=0.0):
        """换集：换源、回到片头、清掉旧会话 id，并通知所有客户端。"""
        with self._lock:
            if not (0 <= idx < len(self.playlist)):
                return False
            self.idx = idx
            self.sid = sid
            self.start = 0.0            # 新的一集从 0 开始转
            self.last_rebuild = 0.0
            self.duration = float(duration or 0)
            self.t = 0.0
            self.wall = time.time()
            self.playing = False
            self.start_at = 0.0          # 新的一集重新数 3-2-1
            self.played_once = False
            self.gen += 1
            self.ver += 1
            self._cv.notify_all()
            return True

    def set_sid(self, sid, start=0.0, sess=None):
        """在锁内更新 HLS 会话 id 和它的起点（_watch_page 重起会话后用它）。

        sess 是调用方手里已有的会话对象（可选）：传了就**以会话真实起点为准**，
        start 只作兜底。预缓存会话恒为 0；拖动重建/keyframe 对齐后两者应一致。
        不一致说明客户端会被按错的时间轴换算，记一条日志并以会话为准。"""
        start = float(start or 0.0)
        if sess is not None:
            real = float(getattr(sess, "src_start", start) or 0.0)
            if abs(real - start) > 0.05:
                log("房间会话起点不一致（记录 %.2fs / 实际 %.2fs），以实际为准"
                    % (start, real))
            start = real
        with self._lock:
            self.sid = sid
            self.start = start

    def bump_gen(self):
        """换了一路转码（拖动重建）：gen 变了，客户端据此重新载入 m3u8 并重新对齐。

        pver 一起抬：这不是「有人说话」那种软更新，播放头必须按新的时间轴重算。"""
        with self._lock:
            self.gen += 1
            self.pver += 1
            self.ver += 1
            self._cv.notify_all()

    def current_sid(self):
        """锁内读取当前 HLS 会话 id。"""
        with self._lock:
            return self.sid

    def ver_and_closed(self):
        """锁内读 (ver, closed)：poll/ctl 应答用，避免无锁读到的值跨版本错乱。"""
        with self._lock:
            return self.ver, self.closed

    def rename(self, title):
        """改片名：只改显示名，不换源、不换链接、不打断播放。

        片名框里填什么，复制链接/房间页就显示什么；清空则回退文件名/文件夹名。"""
        title = " ".join(str(title or "").split())[:40]
        with self._lock:
            self.title = title
            self.ver += 1
            self._cv.notify_all()

    # ---- 时间轴
    def _expect_locked(self, now=None):
        now = time.time() if now is None else now
        if not self.playing:
            return self.t
        # 片头倒计时没走完时，位置冻在锚点上（全屋都在数 3-2-1，谁也没开始看）
        base = self.start_at if self.start_at > self.wall else self.wall
        if now <= base:
            return self.t
        return self.t + (now - base) * self.rate

    def expect(self):
        with self._lock:
            return self._expect_locked()

    def snapshot(self, with_ip=False):
        """房间快照。with_ip=False 时不带成员 IP/归属地——这些只有控制台要用，
        观众页不渲染它们，放进每一条 poll/SSE 响应等于把大家的公网 IP 发给所有观众。"""
        with self._lock:
            now = time.time()
            members = []
            for m in self.members.values():
                if now - m["last"] > self.MEMBER_TTL:
                    continue
                members.append({"cid": m["cid"], "name": m["name"],
                                "host": m["host"],
                                "region": m["region"] if with_ip else "",
                                # 只有控制台会渲染 IP（看片页按 isHost 判断也不显示它）
                                "ip": m["ip"] if with_ip else "",
                                # 个人资料：头像 URL（带版本号，换头像即失效缓存）、
                                # 昵称配色、聊天昵称色、是否正在说话
                                "vid": m.get("vid") or "",
                                "avatar": m.get("avatar") or "",
                                "color": m.get("color") or "",
                                "nick_color": m.get("nick_color") or "",
                                "speaking": bool(m.get("speaking")),
                                "mic": bool(m.get("mic")),
                                "spk": bool(m.get("spk")),
                                "voice": bool(m.get("voice"))})
            members.sort(key=lambda x: (not x["host"], x["name"]))
            return {
                "rid": self.rid,
                "ver": self.ver,
                "pver": self.pver,
                "gen": self.gen,
                "t": round(self.t, 3),
                "wall": round(self.wall, 3),
                # 这个锚点是多久以前建立的（秒）。客户端拿它回推「本地收到时刻 -
                # age」当作 lw，就不用去比两台机器的时钟，也不会把旧锚点当新位置
                "age": round(max(0.0, now - self.wall), 3),
                "playing": self.playing,
                "rate": self.rate,
                "duration": round(self.duration, 3),
                "sid": self.sid,
                # 当前这一路转码的起点（绝对秒）：客户端算「绝对位置」要加上它
                "start": round(float(getattr(self, "start", 0.0)), 3),
                # 片头倒计时还剩几秒。不给绝对时刻：客户端和本机时钟可能差几分钟，
                # 换算成「还剩多少秒」让它按自己收到的时刻倒着数，不受时差影响。
                "cd": round(max(0.0, self.start_at - now), 2) if self.playing else 0.0,
                "members": members,
                "closed": self.closed,
                "ep": self.idx,
                "eps": [p.name for p in self.playlist],
                "title": self.label,
                # src/scope 与上面的 sid/ep/gen/t 同锁读取：换集并发时不会拿错流
                "src": str(self.src),
                "scope": self.scope,
            }

    def alive_members(self):
        """在线人数（心跳在 MEMBER_TTL 内）。janitor 靠它决定要不要豁免转码会话。"""
        now = time.time()
        with self._lock:
            return sum(1 for m in self.members.values()
                       if now - m["last"] <= self.MEMBER_TTL)

    def idle_seconds(self):
        """多久没有人在线了。房间自动解散看这个数。

        没人时从「最后一次有人在」算起（不是从建房算起）：否则房间开了一个小时
        之后，最后一个人一关页面/掉线，下一轮 janitor 就立刻解散，链接当场失效。"""
        with self._lock:
            now = time.time()
            if self.members:
                return now - max(m["last"] for m in self.members.values())
            return now - self.last_seen

    # ---- 成员
    def join(self, cid, want_host, host_key, ip, region, owner, name="",
             vid="", prof=None):
        """登记一个成员。

        vid 是「这台设备」的身份（浏览器里的 32 位 hex），prof 是由它查出来的
        个人资料（昵称/配色/头像）。有 vid 就用资料里的昵称和配色，客户端
        临时传的 name 只在没资料时兜底——这样刷新、换房间都不会变回「访客N」。"""
        with self._lock:
            is_host = bool(want_host and host_key and
                           host_key_match(host_key, self.host_key))
            if is_host:
                name = owner or "房主"
            else:
                name = clean_nick((prof or {}).get("name") or name)
                if not name:
                    self._seq += 1
                    name = "访客%d" % self._seq
            now = time.time()
            _vid = vid if vid_ok(vid) else ""
            # 同一台设备只占一个位置：多标签页/重复 join 会把旧的那条顶掉，
            # 否则列表里会出现两个「同一个头像同一个名字」的人
            if _vid:
                for _c in [c for c, m in self.members.items()
                           if m.get("vid") == _vid and c != cid]:
                    self.members.pop(_c, None)
            sec = secrets.token_hex(8)
            self.members[cid] = {"cid": cid, "name": name, "ip": ip,
                                 "region": region, "last": now,
                                 "host": is_host,
                                 "vid": _vid,
                                 "sec": sec,
                                 "color": profile_color(prof, _vid) if _vid else "",
                                 # 聊天里昵称的字色：没设过就是空，前端按白色画
                                 "nick_color": (prof or {}).get("nick_color") or "",
                                 # 房主优先用「站长头像」（跟着署名走，换浏览器也在），
                                 # 没设过就退回他自己设备的头像
                                 "avatar": ((owner_avatar_url() or avatar_url(_vid))
                                            if is_host else avatar_url(_vid)),
                                 "speaking": False,
                                 # 麦克风 / 扬声器只有开、关两种状态（未进语音都是关）
                                 "mic": False,
                                 "spk": False}
            self.last_seen = now
            self.ver += 1
            self._cv.notify_all()
            return is_host, name, sec

    def has_member(self, cid):
        """这个 cid 是不是还在这间房里（刷新页面时用来判断能不能沿用）。"""
        with self._lock:
            return bool(cid) and cid in self.members

    def check_sec(self, cid, sec):
        """cid + 私有 sec 是不是同一个人。

        cid 会随房间状态广播给每个观众，只凭它能改别人昵称、把人踢下线；
        sec 只在 join 的响应里给本人，不广播。老页面没带 sec 时按「这条成员
        没有 sec」放行（正常流程下都会有），避免升级瞬间把人锁在门外。
        """
        with self._lock:
            m = self.members.get(cid)
            if m is None:
                return False
            want = m.get("sec") or ""
            return (not want) or (str(sec or "") == want)

    def member_vid(self, cid):
        """这个 cid 对应的设备身份（没有就空串）。

        「刷新沿用旧 cid」必须验这个：cid 会随房间状态广播给每个观众，
        只凭 cid 就能顶掉别人的成员条目（踢人 / 冒名）。
        """
        with self._lock:
            m = self.members.get(cid)
            return (m.get("vid") or "") if m else ""

    def apply_profile(self, vid, prof):
        """有人改了昵称/头像/昵称色：把房间里所有属于这个 vid 的成员当场刷新。

        ver 抬一下，SSE/长轮询立刻推出去——别人那边几乎同时看到新头像，
        不用等下一轮心跳。返回改到了几条。"""
        if not vid_ok(vid):
            return 0
        name = clean_nick((prof or {}).get("name") or "")
        color = profile_color(prof, vid)
        nc = (prof or {}).get("nick_color") or ""
        av = avatar_url(vid)
        # 房主的头像在 owner_avatar.jpg 里，不在 avatars\<vid>.jpg。这里要是照搬
        # avatar_url(vid)，房主改一次颜色就会把自己的头像清成空（原来就踩过）。
        owner_av = owner_avatar_url()
        with self._lock:
            hit = 0
            for m in self.members.values():
                if m.get("vid") != vid:
                    continue
                if name and not m.get("host"):
                    m["name"] = name
                m["color"] = color
                m["nick_color"] = nc
                m["avatar"] = (owner_av or av) if m.get("host") else av
                hit += 1
            if hit:
                self.ver += 1
                self._cv.notify_all()
            return hit

    def set_speaking(self, cid, on):
        """谁在说话：只在真的切换时抬 ver（前端也做了节流，最多两秒一跳），
        不然每帧都推一次状态，整份 members 会被重绘几十次。"""
        with self._lock:
            m = self.members.get(cid)
            if m is None:
                return False
            if bool(m.get("speaking")) == bool(on):
                return False
            m["speaking"] = bool(on)
            self.ver += 1
            self._cv.notify_all()
            return True

    def set_av(self, cid, mic=None, spk=None):
        """麦克风 / 扬声器开关。只记「开」「关」，不记音量。

        值没变就不抬 ver：拉条一拖会连发几十条，每条都广播会把整份成员表
        重绘几十次（前端图标跟着闪）。"""
        with self._lock:
            m = self.members.get(cid)
            if m is None:
                return False
            chg = False
            if mic is not None and bool(m.get("mic")) != bool(mic):
                m["mic"] = bool(mic)
                chg = True
            if spk is not None and bool(m.get("spk")) != bool(spk):
                m["spk"] = bool(spk)
                chg = True
            if not chg:
                return False
            self.ver += 1
            self._cv.notify_all()
            return True

    def set_owner_avatar(self, url):
        """站长换了头像：把房间里房主那条当场换掉（ver+1 让所有人刷新）。"""
        with self._lock:
            hit = 0
            for m in self.members.values():
                if m.get("host"):
                    m["avatar"] = url or ""
                    hit += 1
            if hit:
                self.ver += 1
                self._cv.notify_all()
            return hit

    # ---- 语音（信令）
    def voice_on(self, cid):
        """把某人标记成「在语音里」。只有语音里的人之间才两两建连。"""
        with self._lock:
            m = self.members.get(cid)
            if m is None or m.get("voice"):
                return False
            m["voice"] = True
            m["speaking"] = False
            self.ver += 1
            self._cv.notify_all()
            return True

    def voice_off(self, cid):
        with self._lock:
            m = self.members.get(cid)
            if m is None or not m.get("voice"):
                return False
            m["voice"] = False
            m["speaking"] = False
            # 人已经离开语音了，麦克风/扬声器一律回到「关」，别在列表里留个假绿点
            m["mic"] = False
            m["spk"] = False
            self.ver += 1
            self._cv.notify_all()
            return True

    def voice_peers(self, cid):
        """这个人在语音里的话，房间里还有谁也在语音（用来决定和谁两两建连）。"""
        with self._lock:
            me = self.members.get(cid)
            if me is None or not me.get("voice"):
                return []
            return [c for c, m in self.members.items()
                    if c != cid and m.get("voice")]

    def push_voice(self, cid, msg):
        """把一条信令塞进某个人的队列——定向投递，别人收不到。

        WebRTC 的 offer/answer/candidate 就这么过：走已有的长连接，
        不用为信令单开一条通道。"""
        if not cid:
            return False
        with self._lock:
            if cid not in self.members:
                return False
            self._voice_q.setdefault(cid, []).append(msg)
            if len(self._voice_q[cid]) > 64:      # 收端卡死时别无限攒
                del self._voice_q[cid][:-64]
            self._cv.notify_all()
            return True

    def take_voice(self, cid):
        """取走这个人的待发信令（取完即清）。"""
        with self._lock:
            return self._voice_q.pop(cid, [])

    def rename_member(self, cid, name):
        """改成员昵称：房主和其他观众页面实时看到（ver+1 → 所有人 poll 刷新）。"""
        name = clean_nick(name)
        if not name:
            return False
        with self._lock:
            m = self.members.get(cid)
            if m is None:
                return False
            m["name"] = name
            self.ver += 1
            self._cv.notify_all()
            return True

    def touch(self, cid):
        """心跳；顺带告诉调用方「这个 cid 还在不在成员表里」。"""
        with self._lock:
            m = self.members.get(cid)
            if m is None:
                return False
            now = time.time()
            m["last"] = now
            self.last_seen = now
            return True

    def leave(self, cid):
        with self._lock:
            m = self.members.pop(cid, None)
            if m is not None:
                # 从这里开始算「没人了」，还给他留够 IDLE_CLOSE 的宽限
                self.last_seen = max(self.last_seen, m["last"])
                self.ver += 1
                self._cv.notify_all()

    def prune_members(self):
        """清掉掉线的成员（心跳超过 MEMBER_TTL）。

        掉线成员一直留在字典里会越攒越多（反复刷新 = 每次 join 一个新 cid）。
        真清掉了才抬 ver：不抬的话前端拿不到推送，人走了头像还挂在那儿
        （用户看到的"关掉浏览器了还在房间里"）。返回清掉的人数。"""
        now = time.time()
        with self._lock:
            stale = [cid for cid, m in self.members.items()
                     if now - m["last"] > self.MEMBER_TTL]
            if not stale:
                return 0
            for cid in stale:
                m = self.members.pop(cid, None)
                if m is not None and m["last"] > self.last_seen:
                    self.last_seen = m["last"]
            self.ver += 1
            self._cv.notify_all()
            return len(stale)

    # ---- 控制
    def control(self, cid, is_host, op, t=None, rate=None):
        """返回 (ok, 错误文案)。暂停/继续谁都行，拖动/倍速只有房主。"""
        with self._lock:
            now = time.time()
            if op == "pause":
                if self.playing:
                    # 冻结在「服务端算出来的当前位置」，不取操作者本地时间——
                    # 否则一个落后 3 秒的观众一按，全屋都倒回去 3 秒。
                    self.t = self._expect_locked(now)
                    self.wall = now
                    self.playing = False
                    self.start_at = 0.0      # 倒计时中途暂停：这一下作废
            elif op == "play":
                if not self.playing:
                    self.playing = True
                    self.wall = now
                    self.start_at = 0.0
                    # 片头第一次开播：全屋一起数 3-2-1 再出画面。
                    # 只在「这一集还没播过、且还停在片头」时数——中途暂停/继续、
                    # 或者从 40 分钟处开始看，都不该再数一遍。
                    if not self.played_once and self.t < 1.0:
                        self.start_at = now + COUNTDOWN_SEC
                    self.played_once = True
            elif op == "seek":
                if not is_host:
                    return False, "只有房主能拖动进度"
                try:
                    self.t = max(0.0, float(t))
                except (TypeError, ValueError):
                    return False, "位置不合法"
                self.wall = now
                self.start_at = 0.0          # 拖动之后倒计时没意义了
            elif op == "chat":
                text = " ".join(str(t or "").split())[:300]
                if not text:
                    return False, "空消息"
                m = self.members.get(cid)
                name = (m.get("name") if m else "") or "访客"
                # 头像和昵称色跟着消息走：聊天里就能看到是谁在说，
                # 不用再去左边列表里对名字。老消息没有这两个字段，前端兜底。
                self.chat.append({"name": name, "text": text, "ts": now,
                                  "avatar": (m.get("avatar") if m else "") or "",
                                  "nick_color": (m.get("nick_color") if m else "") or "",
                                  "color": (m.get("color") if m else "") or ""})
                self.chat_ver += 1
                self.ver += 1
                self._cv.notify_all()
                return True, ""
            elif op == "rate":
                if not is_host:
                    return False, "只有房主能调倍速"
                try:
                    r = float(rate)
                except (TypeError, ValueError):
                    return False, "倍速不合法"
                self.t = self._expect_locked(now)
                self.wall = now
                self.rate = min(4.0, max(0.25, r))
            elif op == "tick":
                # 房主汇报真实播放头：锚点挪到他画面上，观众才有准确参照。
                # 只抬 ver、不抬 pver——观众按自己的误差平滑对齐，不要被强制跳一下。
                if not is_host:
                    return False, "只有房主能报进度"
                try:
                    self.t = max(0.0, float(t))
                except (TypeError, ValueError):
                    return False, "位置不合法"
                self.wall = now
                self.ver += 1
                self._cv.notify_all()
                return True, ""
            else:
                return False, "未知操作"
            if op != "chat":
                self.pver += 1          # 只有真动了播放才让客户端重新对齐
            self.ver += 1
            self._cv.notify_all()
            return True, ""

    def chat_since(self, cv):
        """返回 cv 之后的新聊天消息（增量）。"""
        with self._lock:
            if 0 <= cv <= len(self.chat):
                return list(self.chat[cv:])
            return list(self.chat)

    def wait_change(self, since_ver, timeout, cid=""):
        """长轮询挂起：状态变了、或这个 cid 有待收的语音信令时立刻返回。

        语音信令（offer/answer/candidate）不抬 ver（抬了会让全屋重新对齐一次状态），
        所以必须单独把「队列里有我的信令」当成变化，否则要等满 12/20 秒超时——
        实测两人开语音要 24 秒才连上，就是这里等出来的。
        """
        deadline = time.time() + max(0.5, min(timeout, self.POLL_HOLD))
        with self._cv:
            while (self.ver == since_ver and not self.closed
                   and not (cid and self._voice_q.get(cid))):
                left = deadline - time.time()
                if left <= 0:
                    break
                self._cv.wait(min(left, 5.0))
            return self.ver

    def close(self):
        with self._cv:
            self.closed = True
            self.ver += 1
            self._cv.notify_all()


class RoomStore:
    """同时只允许一间房。创建新的会先把旧的关掉——
    「多房间」对单人使用的分享站没有意义，只会让控制台和转码配额更难管。"""

    def __init__(self):
        self._lock = threading.Lock()
        self.rooms = {}

    def create(self, src, scope, code, host_key, duration=0.0,
               playlist=None, title=""):
        rid = secrets.token_urlsafe(9)[:12]
        room = WatchRoom(rid, src, scope, code, host_key, duration,
                         playlist=playlist, title=title)
        with self._lock:
            for old in self.rooms.values():
                old.close()
            self.rooms = {rid: room}
        return room

    def get(self, rid):
        with self._lock:
            r = self.rooms.get(rid)
            if r is None or r.closed:
                return None
            return r

    def current(self):
        with self._lock:
            for r in self.rooms.values():
                if not r.closed:
                    return r
        return None

    def close(self, rid=None):
        with self._lock:
            if rid is not None:
                # 传了具体 rid：只关这间；不存在就不再动别的（以前无条件清空全部）
                if rid not in self.rooms:
                    return 0
                targets = [self.rooms.pop(rid)]
            else:
                targets = list(self.rooms.values())
                self.rooms = {}
        for r in targets:
            r.close()
        return len(targets)

    def holds_sid(self, sid):
        """这个 HLS 会话是不是被某个有人看的房间占着（janitor 豁免用）。"""
        with self._lock:
            for r in self.rooms.values():
                if not r.closed and r.sid == sid and r.alive_members() > 0:
                    return True
        return False


class PublicHandler(BaseHTTPRequestHandler):
    server_version = "ZerolFS"
    protocol_version = "HTTP/1.1"
    # 单个连接最多等 30 秒没动静就断开：公网 IPv6 是敞开的，
    # 不设超时的话一堆「连上不说话」的慢连接能把线程全占住（Slowloris）。
    timeout = 30
    app = None

    def log_message(self, fmt, *args):
        """只记录外部访问。

        排查「对方到底连上没有」时这是唯一线索：包没到电脑（路由器/防火墙挡）
        和服务回了错（口令失效）在日志里长得完全不一样。
        本机和控制台的请求太多，不记；口令做脱敏。
        """
        try:
            ip = self._client_ip()
        except Exception:
            return
        if not ip or ip.startswith("127.") or ip in ("本机", "-"):
            return
        try:
            msg = (fmt % args) if args else str(fmt)
        except Exception:
            msg = str(fmt)
        if msg.startswith("Request timed out"):
            # keep-alive 连接空闲 30 秒自己断开：正常现象，每条都记只会淹掉真日志
            return
        msg = re.sub(r"([?&]k=)[^&\s\"]*", r"\1***", msg)
        # 请求行只保留可打印 ASCII：TLS 握手/二进制探测不能再往日志里灌乱码与换行
        msg = "".join(ch if 32 <= ord(ch) < 127 else "." for ch in msg)[:800]
        log(f"访问 {ip} {msg}")

    def _send(self, code, body=b"", ctype="text/html; charset=utf-8", headers=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        if code != 204:                   # RFC：204 不允许携带 Content-Length
            self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD" and body:
            self.wfile.write(body)

    def _redirect(self, location):
        """302 到另一个地址。location 必须是已 URL 编码的 ASCII（header 不能带中文）。"""
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def _client_ip(self):
        """经 Natter 的 socket 转发来的连接，源地址被换成本机地址。

        真实客户端 IP 只有 Natter 自己 accept 得到（它日志里的 [PEER] join）。
        定制版 Natter 的 join 还带了 local:端口 —— 那个端口就是本服务 accept 到的
        对端端口，等于把「这条转发连接对应哪个真实客户端」直接告诉了我们。所以优先
        用「本请求的来源端口」精确匹配，命中即真实 IP（零猜测，多观众也能区分）；
        旧版 Natter 没这字段时才退回活跃集合去猜。
        """
        ip = (self.client_address[0] if self.client_address else "") or "-"
        if ip.startswith("::ffff:"):
            ip = ip[7:]
        if ip not in self.app.local_ips:
            return ip
        if not self.app.natter.running():
            return "本机"
        port = self.client_address[1] if self.client_address else 0
        exact = self.app.natter.by_port(port)
        if exact:
            return f"ZerolSTUN·{exact}"
        hint = self.app.natter.peer_hint()
        return f"ZerolSTUN·{hint}" if hint else "本机"

    def _error(self, code, msg):
        if (self.headers.get("X-Zerolfs-Ajax") or "") == "1":
            body = json.dumps({"ok": False, "msg": msg}, ensure_ascii=False).encode("utf-8")
            self._send(code, body, ctype="application/json; charset=utf-8")
            return
        body = page(str(code), f'<div class="card"><div class="empty">'
                               f'<b>{code}</b>{html.escape(msg)}</div></div>',
                    palette=self.app.theme_share,
                    bg_url=self.app.background_for("share")[0]).encode()
        self._send(code, body)

    def _error_nokeep(self, code, msg):
        """请求体还没读就拒绝：先把响应发出去，再尽量把 body 吃掉。

        直接关连接会让客户端正在写的数据被 RST 打断，浏览器只显示
        「连接被重置」，看不到我们想说的原因。大 body 超过 drain 上限时
        仍然会断，但响应已经先到了。
        """
        self.close_connection = True
        self._error(code, msg)
        self._drain_body()

    def _drain_body(self, limit=64 * 1024 ** 2):
        """把还没读的请求体读掉再回错误。

        大 body 被提前拒绝时如果直接关连接，客户端正在写的数据会被 RST 打断，
        浏览器只显示「连接被重置」，看不到我们想说的「稍后再试 / 额度用完」。
        超过 limit 的不读——不值得为了一条拒绝消息白等几个 GB。
        """
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n <= 0:
            return
        if n > limit:
            self.close_connection = True
            return
        left = n
        try:
            while left > 0:
                chunk = self.rfile.read(min(65536, left))
                if not chunk:
                    break
                left -= len(chunk)
        except OSError:
            self.close_connection = True

    def do_HEAD(self):
        self.do_GET()

    def _read_json(self, limit=64 * 1024):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            n = 0
        if n <= 0 or n > limit:
            return {}
        try:
            obj = json.loads(self.rfile.read(n).decode("utf-8", "replace") or "{}")
            # 只认对象：`[]`、"x"、123 都是合法 JSON 但不是对象，直接给 {}，
            # 否则每一处 d.get() 都会抛 AttributeError，好好的请求变成 500
            return obj if isinstance(obj, dict) else {}
        except Exception:
            return {}

    def _json_send(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode(),
                   "application/json; charset=utf-8")

    def _watch_post(self, path, qs):
        rid, _, tail = path[len("/watch/"):].partition("/")
        room = self.app.rooms.get(rid)
        if room is None:
            self._json_send({"ok": False, "msg": "房间已经结束了"}, 404)
            return
        code = (qs.get("k") or [""])[0]
        ok, entry = self.app.auth(code)
        if not ok or entry is None:
            self._json_send({"ok": False, "msg": "链接无效或已失效"}, 403)
            return
        if not self._room_owns(room, entry):
            self._json_send({"ok": False, "msg": "这条链接不属于这个房间"}, 403)
            return
        action = tail.strip("/")
        d = self._read_json()
        if action == "join":
            # 刷新页面会再 join 一次：前端把上一份 cid 带回来，只要它还在成员表里
            # 就沿用它——否则每刷一次页面，在线人数就多一个「自己」。
            # 只认已存在的 cid，凭空编一个还是发新的（不会把别人挤掉）。
            _wish = str(d.get("c") or "").strip()
            _vid = str(d.get("vid") or "").strip()
            # 只有同一个 vid 才允许沿用旧 cid：cid 是公开的（随状态广播），
            # 光凭它就能顶掉别人的成员条目、把人踢下线。
            _reuse = bool(8 <= len(_wish) <= 32 and vid_ok(_vid)
                          and room.member_vid(_wish) == _vid)
            cid = _wish if _reuse else secrets.token_urlsafe(8)
            ip = self._client_ip()
            try:
                region = ip_region(ip) if ip and ip != "本机" else ""
            except Exception:
                region = ""
            _prof = load_profile(_vid) if vid_ok(_vid) else {}
            # 观众第一次进来填的昵称也记进这台设备的资料：以后 localStorage 被清、
            # 身份靠 cookie 找回来时，名字还能跟着回来（不然会退回「访客N」）。
            if vid_ok(_vid) and not (_prof or {}).get("name"):
                _nm = clean_nick(str(d.get("name") or ""))
                if _nm:
                    _p2 = save_profile(_vid, {"name": _nm})
                    if _p2:
                        _prof = _p2
            host, name, sec = room.join(cid, True, str(d.get("h") or ""), ip,
                                        region, self.app.cfg.get("owner_name") or "",
                                        str(d.get("name") or ""), _vid, _prof)
            self.app.kick_watch_notify()
            self._json_send({"ok": True, "cid": cid, "host": host, "sec": sec,
                             "name": name, "vid": _vid if vid_ok(_vid) else "",
                             "color": profile_color(_prof, _vid) if vid_ok(_vid) else "",
                             "avatar": (owner_avatar_url() or avatar_url(_vid))
                                       if host else avatar_url(_vid),
                             "state": self._room_state(room, code)})
            return
        if action == "ctl":
            if not room.check_sec(str(d.get("c") or ""), d.get("s")):
                self._json_send({"ok": False, "msg": "身份校验失败，刷新页面再试"}, 403)
                return
            hk = str(d.get("h") or "")
            # 必须用 host_key_match：compare_digest 只吃 ASCII，凭证里混进中文
            # （手改链接、被中间设备转码）就会抛 TypeError，整个请求变 500
            is_host = bool(hk and host_key_match(hk, room.host_key))
            op = str(d.get("op") or "")
            note = ""
            if op == "seek" and is_host:
                # 拖到这一路还没转出来的位置：先就地换一路从目标附近开始的转码，
                # 成功后才写锚点。重建没成（连拖被限速 / 名额满 / ffmpeg 起不来）
                # 时**不能**把锚点改到目标上：转码流还停在旧位置，全屋 seek 过去
                # 只会分片 404、hls.js fatal 黑屏，而且不会自愈。
                _rok, _why = True, "no_need"
                try:
                    _rok, _why = self.app.rebuild_for_seek(
                        room, float(d.get("t")), code)
                except (TypeError, ValueError):
                    _rok, _why = True, "no_need"
                except Exception as exc:      # 重建出岔子不该让拖动整个失败
                    log("拖动重建异常：%s" % exc)
                    _rok, _why = False, "failed"
                if not _rok:
                    _note = {
                        "throttled": "刚刚定位过，稍等一下再拖",
                        "no_capacity": "现在同时在播的人太多，这一下先不重建，稍后再拖",
                        "fallback": "重新转码失败，已经退回到原来的位置",
                        "failed": "转码出错了，刷新页面重试",
                    }.get(_why, "这一下没拖动，稍后再试")
                    self._json_send({"ok": False, "msg": _note, "note": _note,
                                     "ver": room.ver,
                                     "state": self._room_state(room, code)})
                    return
            ok2, msg = room.control(
                str(d.get("c") or ""), is_host, op,
                d.get("t"), d.get("rate"))
            if ok2 and op in ("play", "pause", "seek", "rate"):
                self.app.kick_watch_notify()
            self._json_send({"ok": ok2, "msg": msg, "note": note, "ver": room.ver,
                             "state": self._room_state(room, code)})
            return
        if action == "ep":
            # 换集：只有房主能按（观众按了会被拉回，前面「拖动只有房主」同理）
            hk = str(d.get("h") or "")
            if not (hk and host_key_match(hk, room.host_key)):
                self._json_send({"ok": False, "msg": "只有房主能换集"}, 403)
                return
            try:
                idx = int(d.get("i"))
            except (TypeError, ValueError):
                self._json_send({"ok": False, "msg": "集数不对"}, 400)
                return
            ok2, msg = self.app.room_set_episode(room, idx)
            self._json_send({"ok": ok2, "msg": msg, "ver": room.ver,
                             "state": self._room_state(room, code) if ok2 else None})
            return
        if action == "leave":
            _c = str(d.get("c") or "")
            if not room.check_sec(_c, d.get("s")):
                self._json_send({"ok": False, "msg": "身份校验失败"}, 403)
                return
            room.leave(_c)
            self.app.kick_watch_notify()
            self._json_send({"ok": True})
            return
        if action == "nick":
            _c = str(d.get("c") or "")
            if not room.check_sec(_c, d.get("s")):
                self._json_send({"ok": False, "msg": "身份校验失败，刷新页面再试"}, 403)
                return
            ok2 = room.rename_member(_c, str(d.get("name") or ""))
            self._json_send({"ok": ok2, "msg": "" if ok2 else "没找到这个成员"})
            return
        if action == "voice":
            self._watch_voice(room, d)
            return
        self._json_send({"ok": False, "msg": "未知操作"}, 404)

    def _watch_voice(self, room, d):
        """语音：加入/退出、说话标记、WebRTC 信令。

        信令只做一件事——把 offer/answer/candidate 定向塞进对方的队列，
        由对方那条已有的 SSE/长轮询带过去。服务端不碰音频，音视频走 P2P。"""
        cid = str(d.get("c") or "").strip()
        op = str(d.get("op") or "")
        if not room.has_member(cid):
            self._json_send({"ok": False, "msg": "不在房间里"}, 403)
            return
        if not room.check_sec(cid, d.get("s")):
            self._json_send({"ok": False, "msg": "身份校验失败，刷新页面再试"}, 403)
            return
        if op == "join":
            room.voice_on(cid)
            self._json_send({"ok": True, "peers": room.voice_peers(cid)})
            return
        if op == "leave":
            room.voice_off(cid)
            self._json_send({"ok": True})
            return
        if op == "level":
            room.set_speaking(cid, bool(d.get("on")))
            self._json_send({"ok": True})
            return
        if op == "av":
            # 麦克风/扬声器只报「开还是关」：具体音量是别人的耳朵决定的，
            # 广播出去没意义，反而让人以为能远程调别人的音量。
            room.set_av(cid, d.get("mic"), d.get("spk"))
            self._json_send({"ok": True})
            return
        if op == "signal":
            kind = str(d.get("kind") or "")
            if kind not in ("offer", "answer", "cand"):
                self._json_send({"ok": False, "msg": "未知信令"}, 400)
                return
            sent = room.push_voice(str(d.get("to") or ""),
                                   {"from": cid, "kind": kind, "data": d.get("data")})
            self._json_send({"ok": sent, "msg": "" if sent else "对方已经离开"})
            return
        self._json_send({"ok": False, "msg": "未知操作"}, 404)

    def _post_profile(self, qs):
        """改昵称 / 配色：body {vid, name, color}，口令校验后落盘。

        落盘就当场更新房间里所有属于这个 vid 的成员，并抬 ver——
        其他人那边 SSE 立刻收到，不用等下一轮心跳。"""
        code = (qs.get("k") or [""])[0]
        ok, entry = self.app.auth(code)
        if not ok or entry is None:
            self._json_send({"ok": False, "msg": "链接已失效"}, 403)
            return
        d = self._read_json()
        vid = str(d.get("vid") or "").strip().lower()
        if not vid_ok(vid):
            self._json_send({"ok": False, "msg": "身份无效，刷新页面再试"}, 400)
            return
        if not check_profile_key(vid, d.get("vkey") or self.headers.get("X-Vkey")):
            self._json_send({"ok": False, "msg": "身份校验失败，刷新页面再试"}, 403)
            return
        patch = {}
        if "name" in d:
            n = clean_nick(d.get("name"))
            if not n:
                self._json_send({"ok": False, "msg": "昵称不能为空"}, 400)
                return
            patch["name"] = n
        if "color" in d:
            c = str(d.get("color") or "").lower()
            if not re.fullmatch(r"#[0-9a-f]{6}", c):
                self._json_send({"ok": False, "msg": "颜色格式不对"}, 400)
                return
            patch["color"] = c
        if "nick_color" in d:
            # 空串 = 恢复默认（聊天里显示白色）
            c = str(d.get("nick_color") or "").strip().lower()
            if c and not re.fullmatch(r"#[0-9a-f]{6}", c):
                self._json_send({"ok": False, "msg": "昵称颜色格式不对"}, 400)
                return
            patch["nick_color"] = c
        prof = save_profile(vid, patch)
        if prof is None:
            self._json_send({"ok": False, "msg": "资料没存上，稍后再试"}, 500)
            return
        room = self.app.rooms.current()
        hit = room.apply_profile(vid, prof) if room is not None else 0
        log("个人资料已更新：%s（房间内 %d 条同步）" % (vid[:8], hit))
        self._json_send({"ok": True, "profile": prof, "avatar": avatar_url(vid)})

    def _post_avatar(self, qs):
        """换头像：raw body 就是 JPEG（前端 canvas 压到 128×128、~10KB）。

        只认 JPEG 魔数，别的一律拒——伪装成图片的 html/svg 是现成的 XSS 入口。
        文件名由服务端按 vid 拼，绝不用客户端传的名字（防路径穿越）。"""
        code = (qs.get("k") or [""])[0]
        ok, entry = self.app.auth(code)
        if not ok or entry is None:
            self._json_send({"ok": False, "msg": "链接已失效"}, 403)
            return
        vid = (self.headers.get("X-Vid") or "").strip().lower()
        if not vid_ok(vid):
            self._json_send({"ok": False, "msg": "身份无效，刷新页面再试"}, 400)
            return
        if not check_profile_key(vid, self.headers.get("X-Vkey") or ""):
            self._json_send({"ok": False, "msg": "身份校验失败，刷新页面再试"}, 403)
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            n = 0
        if n <= 0:
            self._json_send({"ok": False, "msg": "没有收到图片"}, 400)
            return
        if n > AVATAR_MAX:
            self._json_send({"ok": False, "msg": "图片太大了（上限 96KB）"}, 413)
            return
        data = self.rfile.read(n)
        if not image_ok_jpeg(data):
            self._json_send({"ok": False, "msg": "只收 JPEG 图片"}, 400)
            return
        # 房主换头像：带 X-Owner（房间的 host key）。存成「站长头像」，
        # 以后任何浏览器进来都是这张，不用每次重新设。
        _own = (self.headers.get("X-Owner") or "").strip()
        _room = self.app.rooms.current()
        _is_owner = bool(_own and _room is not None
                         and host_key_match(_own, _room.host_key))
        target = OWNER_AVATAR if _is_owner else avatar_path(vid)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_suffix(".tmp")
            tmp.write_bytes(data)
            os.replace(tmp, target)
        except OSError as exc:
            self._json_send({"ok": False, "msg": "存不下头像：%s" % exc}, 500)
            return
        if _is_owner:
            if _room is not None:
                _room.set_owner_avatar(owner_avatar_url())
            log("站长头像已更新（%d 字节）" % len(data))
            self._json_send({"ok": True, "avatar": owner_avatar_url(), "owner": True})
            return
        prof = load_profile(vid)
        room = self.app.rooms.current()
        hit = room.apply_profile(vid, prof) if room is not None else 0
        log("头像已更新：%s（%d 字节，房间内 %d 条同步）" % (vid[:8], len(data), hit))
        self._json_send({"ok": True, "avatar": avatar_url(vid), "synced": hit})

    def _serve_avatar(self, path):
        """GET /a/<vid>?v=<版本>：小图 + 强缓存（换头像会换 URL，不会看到旧图）。"""
        vid = path[len("/a/"):].strip("/").lower()
        if not vid_ok(vid):
            self._error(404, "没有这张头像。")
            return
        try:
            data = avatar_path(vid).read_bytes()
        except OSError:
            self._error(404, "没有这张头像。")
            return
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(data)))
        # URL 里带版本号：同一版本永远不变，可以让浏览器一直缓存
        self.send_header("Cache-Control", "public, max-age=604800, immutable")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(data)
            except OSError:
                self.close_connection = True

    def _serve_owner_avatar(self):
        """GET /oa?v=<版本>：站长头像。和 /a/<vid> 一样强缓存。"""
        try:
            data = OWNER_AVATAR.read_bytes()
        except OSError:
            self._error(404, "还没有设置站长头像。")
            return
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "public, max-age=604800, immutable")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(data)
            except OSError:
                self.close_connection = True

    def _post_view_progress(self, qs):
        """播放页进度心跳（POST /vp?k=<口令>）：只更新内存里的「谁在看」，不落盘。

        vt 是渲染播放页时发的随机页令牌（映射到正在播的文件），页面每 2 秒
        上报 currentTime / duration / paused；bye=1 表示页面关了/播完了，立刻摘掉。"""
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            n = 0
        if n <= 0 or n > 4096:
            self._json_send({"ok": False}, 400)
            return
        try:
            d = json.loads(self.rfile.read(n) or b"{}")
            if not isinstance(d, dict):
                d = {}
        except Exception:
            self._json_send({"ok": False}, 400)
            return
        code = (qs.get("k") or [""])[0]
        vt = str(d.get("vt") or "")
        vid = str(d.get("v") or "")
        if not vt or not vid:
            self._json_send({"ok": False}, 400)
            return
        bye = bool(d.get("bye"))
        # bye 只按 key 摘除，页令牌过期/清理了也要能收尾
        if not bye and self.app.viewers.page_target(vt) is None:
            self._json_send({"ok": False}, 404)
            return
        ok = self.app.viewers.report_page(
            vt, vid[:32], self._client_ip(), code,
            d.get("t"), d.get("d"), bool(d.get("p")), bye=bye)
        self._json_send({"ok": bool(ok)})

    def _do_POST(self):
        """访客上传：POST /up?k=<带上传权限的口令>，multipart/form-data。"""
        parts = urlsplit(self.path)
        qs = parse_qs(parts.query)
        if parts.path.startswith("/watch/"):
            self._watch_post(parts.path, qs)
            return
        if parts.path == "/vp":
            self._post_view_progress(qs)
            return
        if parts.path == "/api/profile":
            self._post_profile(qs)
            return
        if parts.path == "/avatar":
            self._post_avatar(qs)
            return
        if parts.path != "/up":
            self._error_nokeep(404, "未知操作。")
            return
        code = (qs.get("k") or [""])[0]
        ok, entry = self.app.auth(code)
        if not ok or entry is None:
            self._error_nokeep(403, "链接无效或已失效。请向分享者索取新的链接。")
            return
        if not (entry.get("session") or "upload" in (entry.get("scopes") or [])):
            self._error_nokeep(403, "这个链接没有上传权限。")
            return
        ct = self.headers.get("Content-Type") or ""
        if "multipart/form-data" not in ct or "boundary=" not in ct:
            self._error_nokeep(400, "请通过网页里的上传按钮提交。")
            return
        try:
            max_bytes = int(float(self.app.cfg.get("upload_max_gb") or 2) * 1024 ** 3)
        except (TypeError, ValueError):
            max_bytes = 2 * 1024 ** 3
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            self._error_nokeep(400, "请求里没有内容，请重试。")
            return
        if length > max_bytes:
            self._error_nokeep(400, "上传体积超出限制（最大 %d GB）。"
                               % max(1, max_bytes // 1024 ** 3))
            return
        # 并发闸门：同时最多 upload_concurrency 个上传，超了直接回，不占线程读 body
        if not self.app.upload_slots.acquire(blocking=False):
            # 先发响应再丢 body：反过来的话，客户端正在写的几 MB 会被
            # RST 打断，浏览器根本读不到「稍后再试」
            self._error(429, "现在有别的上传正在进行，请过一会儿再试。")
            self._drain_body()
            return
        try:
            self._receive_upload(code, entry, length, ct)
        finally:
            self.app.upload_slots.release()

    def _receive_upload(self, code, entry, length, ct):
        """真正收文件（已过鉴权、体积校验，且已占住一个上传槽）。"""
        # 上传是低频的一次性请求：处理完直接关连接，避免客户端多发/少发字节时
        # 残留的内容污染 keep-alive 的下一条请求
        self.close_connection = True
        recv_start = time.time()          # 发送时间以服务端开始收到这次请求为准
        # 每口令的今日额度：原子地「检查并预留」（请求体大小是保守估计，含 multipart 开销）。
        # 预留成功后失败路径要 release 回滚、成功路径 settle 成精确值。
        qok, used, limit = self.app.upload_quota_check(code, length)
        if not qok:
            # 先发响应，再尽量把 body 读掉（大 body 可能读不完，但提示已经发出）
            self._error(
                429, "这个口令今天的上传额度用完了（上限 %s，已用 %s）。"
                     "明天自动恢复；需要更多就让分享者调大 config.json 里的 upload_daily_gb。"
                     % (human_size(limit), human_size(used)))
            self._drain_body()
            return
        reserved = length
        boundary = ct.split("boundary=")[-1].strip().strip('"').encode()
        # 文件直接保存到系统「下载」里以「来源 IP + 归属地/运营商」命名的文件夹
        # （Known Folder API，下载被重定向到别的盘也能跟对）；
        # 原始 body 先落到**目标盘**的临时文件（同盘才不跨盘双写，也不占用程序所在盘）
        ip = self._client_ip()
        folder = self.app.upload_folder_name(ip)
        dest = Path(self.app.get_downloads_dir()) / folder
        saved_out = []
        fields = {}
        def _check_fields(f):
            raw_text = str(f.get("text") or "")
            if len(raw_text) > REPLY_MAX_CHARS:
                raise ValueError(f"文字回复太长了（最多 {REPLY_MAX_CHARS} 字）。")
        try:
            dest.mkdir(parents=True, exist_ok=True)
            # 临时文件用可识别的前缀：强杀进程后残留的 .fsup-*.part 会在下次启动时清理
            tmp = dest / (".fsup-" + secrets.token_hex(6) + ".part")
            received = 0
            with open(tmp, "wb") as f:
                while received < length:
                    chunk = self.rfile.read(min(262144, length - received))
                    if not chunk:
                        break
                    f.write(chunk)
                    received += len(chunk)
                    self.app.activity.rx_add(len(chunk))
            if received < length:
                self.app.upload_quota_release(code, reserved)
                self._error(400, "上传中断，数据不完整，请重试。")
                return
            saved = extract_multipart_files(
                tmp, boundary, dest, saved_out=saved_out, fields_out=fields,
                fields_validator=_check_fields, reserved_names=(REPLY_LOG_NAME,))
        except (ValueError, OSError) as exc:
            # 关键：抛异常时前面的文件可能已经落盘（典型是「第 101 个文件」——
            # 前 100 个已写进「下载」目录）。这时整笔退回额度，重复发就能无限
            # 写盘绕过每日配额。按「已写出的字节」结算，没写出去才全额退回。
            written = 0
            for _name in saved_out:
                try:
                    written += (dest / _name).stat().st_size
                except OSError:
                    pass
            if written:
                self.app.upload_quota_settle(code, reserved, min(written, reserved))
            else:
                self.app.upload_quota_release(code, reserved)
            if isinstance(exc, OSError):
                # 页面只给固定文案：exc 里带着服务器绝对路径和用户名，不能回显给公网访客
                log(f"上传写盘失败：{exc}")
                self._error(500, "服务器保存失败（可能是磁盘空间不足），请稍后重试或联系分享者。")
            else:
                self._error(400, str(exc))
            return
        finally:
            try:
                tmp.unlink()
            except (OSError, UnboundLocalError):
                pass
        reply_text = str(fields.get("text") or "").replace("\r\n", "\n").replace("\r", "\n").strip()
        if len(reply_text) > REPLY_MAX_CHARS:
            self.app.upload_quota_release(code, reserved)
            self._error(400, f"文字回复太长了（最多 {REPLY_MAX_CHARS} 字）。")
            return
        if not saved and not reply_text:
            self.app.upload_quota_release(code, reserved)
            self._error(400, "请填写文字回复或选择文件。")
            return
        # 按实际落盘大小记账（拿不到 stat 就按请求体大小，别让额度漏记）
        total_saved = 0
        for fname in saved:
            try:
                total_saved += (dest / fname).stat().st_size
            except OSError:
                pass
        record_name = ""
        if reply_text:
            try:
                appended = self.app.append_reply_text(folder, reply_text, when=recv_start)
                record_name = REPLY_LOG_NAME
                total_saved += appended
            except OSError as exc:
                log(f"文字回复记录写入失败：{exc}")
                self.app.upload_quota_settle(code, reserved, min(total_saved, reserved) if total_saved else 0)
                if saved:
                    self.app.record_upload(ip, code, saved, folder, when=recv_start)
                self._error(500, "文字回复保存失败（可能是磁盘空间不足）；上传的文件已保留，请稍后重试文字。")
                return
        self.app.upload_quota_settle(code, reserved, total_saved or length)
        self.app.record_upload(ip, code, saved, folder, text=reply_text,
                               record_file=record_name, when=recv_start)
        log(f"收到访客发送：文字 {len(reply_text)} 字，文件 {'、'.join(saved) or '无'}")
        if (self.headers.get("X-Zerolfs-Ajax") or "") == "1":
            payload = json.dumps({"ok": True, "files": saved, "text": reply_text},
                                 ensure_ascii=False).encode("utf-8")
            self._send(200, payload, ctype="application/json; charset=utf-8")
            return
        lis = "".join("<li>%s</li>" % html.escape(s) for s in saved)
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
        self._send(200, page("发送成功", body, palette=self.app.theme_share,
                             bg_url=self.app.background_for("share")[0]).encode())

    def send_response(self, code, message=None):
        self._headers_sent = True
        super().send_response(code, message)

    def handle_error(self, request, client_address):
        log("公网请求未捕获异常：\n" + traceback.format_exc())

    def do_GET(self):
        try:
            self._do_GET()
        except Exception as exc:
            self.close_connection = True
            if client_gone(exc):
                return
            log("公网请求异常：\n" + traceback.format_exc())
            if not getattr(self, "_headers_sent", False):
                try:
                    self._error(500, "服务器内部错误，详情见 logs\\zerolfs.log。")
                except Exception:
                    pass

    def do_POST(self):
        try:
            self._do_POST()
        except Exception as exc:
            self.close_connection = True
            if client_gone(exc):
                return
            log("公网上传请求异常：\n" + traceback.format_exc())
            if not getattr(self, "_headers_sent", False):
                try:
                    self._error(500, "服务器内部错误，详情见 logs\\zerolfs.log。")
                except Exception:
                    pass

    def _do_GET(self):
        parts = urlsplit(self.path)
        path = unquote(parts.path)
        qs = parse_qs(parts.query)

        if path in ("/favicon.ico", "/robots.txt"):
            self._send(204 if path.endswith("ico") else 200, b"", "text/plain")
            return

        code = (qs.get("k") or [""])[0]
        force_dl = (qs.get("dl") or [""])[0] in ("1", "true", "yes")
        want_thumb = (qs.get("thumb") or [""])[0] in ("1", "true", "yes")
        want_zip = (qs.get("zip") or [""])[0] in ("1", "true", "yes")
        want_play = (qs.get("play") or [""])[0] in ("1", "true", "yes")
        want_all = (qs.get("all") or [""])[0] in ("1", "true", "yes")

        # 在线播放：播放页脚本与 HLS 流。必须放在口令校验之前——
        # m3u8 里的分片是相对 URL，播放器请求分片时不会带上 ?k，
        # 由 _serve_hls 用会话里记住的口令校验，否则分片全 403。
        if path == "/hlsjs/hls.min.js":
            self._serve_hlsjs()
            return
        if path.startswith("/bg/"):
            # 背景图：分享页 / 一起看的装饰图，公开可读（本来就要给访客看）
            self._serve_bg(path)
            return
        if path.startswith("/hls/"):
            self._serve_hls(path, code)
            return
        # 观众头像：小图、公开可读（vid 是 32 位随机，猜不到），
        # 不校验口令——<img> 标签带不了 header，带上 k 又会把口令写进图片 URL。
        if path.startswith("/a/"):
            self._serve_avatar(path)
            return
        # 站长头像：同样公开可读（文件名固定，没有猜不猜的问题——本来就要给所有人看）
        if path == "/oa":
            self._serve_owner_avatar()
            return
        # 一起看：房间页与长轮询。跟 /hls 同理放在口令校验之前，
        # 由 _watch_get 自己验房间口令（房间 URL 的 k 和普通口令是同一套）。
        if path.startswith("/watch/"):
            self._watch_get(path, qs)
            return

        ok, entry = self.app.auth(code)
        if not ok and code and self.app.tokens.has_lease(code):
            # 一次性口令已经扣过但传输中断：允许同一文件的续传/重连
            entry = self._lease_entry(path, code, qs)
            ok = entry is not None
        if not ok:
            self._error(403, "链接无效或已失效。请向分享者索取新的链接。")
            return

        if path in ("", "/"):
            # 纯文字口令本来就没有目录可浏览，不受「不开放目录浏览」影响：
            # 否则关了目录浏览，连分享者留的那段话都看不到了。
            if not self.app.note_only(entry) and \
                    not as_bool(self.app.cfg.get("list_public"), True):
                self._error(403, "本站未开放目录浏览，请使用直接下载链接。")
                return
            self._index(code, entry)
            return

        if path.startswith("/d/") or path.startswith("/b/"):
            if not self.app.allowed(entry, "share"):
                self._error(403, "这个链接没有访问分享目录的权限。")
                return
            raw = path[3:]          # 已在上面统一解码过一次
            rel = raw
            target = safe_resolve(self.app.root, raw) if raw else self.app.root
            if target is not None and self._hidden_blocked(entry, self.app.root, target):
                self._error(404, "文件不存在，可能已被移走。")
                return
            if target is not None and not self._room_file_ok(entry, target):
                self._error(403, "这条链接是「一起看」专用的，只能看那一部片。")
                return
            if target is not None and target.is_dir():
                # 关了目录浏览，zip 整棵树也不能打包下发（否则等于绕过限制）
                if not as_bool(self.app.cfg.get("list_public"), True):
                    self._error(403, "本站未开放目录浏览，请使用直接下载链接。")
                    return
                if want_zip:
                    self._zip_dir(self.app.root, raw, code, entry,
                                  target.name or (self.app.cfg.get("site_title") or "分享"))
                    return
                self._dir_page("share", "", self.app.root, rel, code,
                               self.app.cfg.get("site_title") or "文件站",
                               show_all=want_all, entry=entry)
                return
            if path.startswith("/b/"):
                self._error(404, "目录不存在。")
                return
            self._download(self.app.root, raw, code, entry, force_dl,
                           want_thumb, want_play, "share")
            return

        if path.startswith("/x/"):
            rest = path[3:]         # 已在上面统一解码过一次
            alias, _, raw = rest.partition("/")
            rel = raw
            for m in self.app.mounts:
                if m["alias"] == alias:
                    if not self.app.allowed(entry, "extra", m["root"]):
                        self._error(403, "这个链接没有访问该目录的权限。")
                        return
                    if m["kind"] == "file":
                        if self._hidden_blocked(entry, m["root"], m["root"]):
                            self._error(404, "文件不存在，可能已被移走。")
                            return
                        if want_play:
                            self._play_page(m["root"], code,
                                            "extra:" + str(m["root"]))
                            return
                        # 和分享目录里的单个文件同一个待遇：容器/音频浏览器不认的
                        # （mkv、avi、AC-3 之类），点文件名就直接去播放页。
                        # 以前这里只有 _serve_file，单文件挂载的 mkv 一点就变下载。
                        if not force_dl and not want_thumb \
                                and m["root"].suffix.lower() in VIDEO_EXT \
                                and self.app._needs_hls_for(
                                    m["root"], self.headers.get("User-Agent") or "",
                                    deep=True):
                            loc = self._watch_src_for(
                                m["root"], "extra:" + str(m["root"]), code)
                            if loc:
                                self._redirect(
                                    loc + ("&" if "?" in loc else "?") + "play=1")
                                return
                        self._serve_file(m["root"], m["root"].name, code, entry,
                                         force_dl, want_thumb)
                        return
                    sub = safe_resolve(m["root"], rel) if rel else m["root"]
                    if sub is not None and self._hidden_blocked(entry, m["root"], sub):
                        self._error(404, "文件不存在，可能已被移走。")
                        return
                    if sub is not None and not self._room_file_ok(entry, sub):
                        self._error(403, "这条链接是「一起看」专用的，只能看那一部片。")
                        return
                    if sub is not None and sub.is_dir():
                        if not as_bool(self.app.cfg.get("list_public"), True):
                            self._error(403, "本站未开放目录浏览，请使用直接下载链接。")
                            return
                        if want_zip:
                            self._zip_dir(m["root"], raw, code, entry,
                                          sub.name or m["alias"])
                            return
                        self._dir_page("extra", m["alias"], m["root"], rel, code,
                                       m["root"].name, show_all=want_all, entry=entry)
                        return
                    self._download(m["root"], raw, code, entry, force_dl,
                                   want_thumb, want_play, "extra:" + str(m["root"]))
                    return
            self._error(404, "该挂载点不存在。")
            return

        self._error(404, "页面不存在。")

    # -- 目录视图
    FOLDER_SVG = ('<svg class="ico" viewBox="0 0 16 16" width="15" height="15" aria-hidden="true">'
                  '<path d="M1.6 4.2A1.2 1.2 0 0 1 2.8 3h3.1l1.3 1.6h5.9a1.2 1.2 0 0 1 1.2 1.2v6'
                  'A1.2 1.2 0 0 1 13.1 13H2.8A1.2 1.2 0 0 1 1.6 11.8z" '
                  'fill="var(--sky)" stroke="var(--sapphire)" stroke-width=".8"/></svg>')

    def _href(self, kind, alias, child, is_dir, suffix):
        if kind == "extra":
            return f'/x/{quote(alias)}/{quote(child)}' + suffix
        return ("/b/" if is_dir else "/d/") + quote(child) + suffix

    def _crumbs(self, kind, alias, rel, suffix):
        parts = [p for p in (rel or "").split("/") if p]
        if not parts:
            return ""
        if kind == "share":
            items = [("分享目录", "/" + suffix)]
            cur = ""
            for p in parts:
                cur = (cur + "/" + p).lstrip("/")
                items.append((p, "/b/" + quote(cur) + suffix))
        else:
            items = [(alias, f'/x/{quote(alias)}/' + suffix)]
            cur = ""
            for p in parts:
                cur = (cur + "/" + p).lstrip("/")
                items.append((p, f'/x/{quote(alias)}/{quote(cur)}' + suffix))
        links = " <span class=\"sep\">/</span> ".join(
            f'<a href="{h}">{html.escape(n)}</a>' for n, h in items)
        return f'<div class="crumb">{links}</div>'

    def _ext_badge(self, path):
        name = getattr(path, "name", str(path))
        ext = (os.path.splitext(name)[1].lower().lstrip(".")[:4] or "file").upper()
        return f'<span class="badge">{html.escape(ext)}</span>'

    def _dir_table(self, base, rel, kind, alias, code, can_preview, limit=None,
                   show_all=False, more_href="", entry=None):
        """列出一层：文件夹在前、文件在后；超过 limit 只显示前 limit 项。
        返回 (html, 目录数, 文件数, 总大小)。"""
        suffix = ("?k=" + quote(code)) if code else ""
        ua = self.headers.get("User-Agent") or ""
        # 这条口令被关了「在线播放」时（控制台里取消勾选），就别再摆播放按钮：
        # 点进去只会收到 403「分享者关闭了在线播放」，按钮摆着反而像坏了。
        scope = "share" if kind == "share" else "extra:" + str(base)
        play_ok = self.app.allowed_play(entry, scope)
        if rel.count("/") > 24:
            # junction 互指（A→B→A）时 real == base 拦不住，用绝对层级兜底
            return ('<div class="empty"><b>目录层级过深</b>，可能是有循环链接，已停止下钻</div>',
                    0, 0, 0)
        target = safe_resolve(base, rel) if rel else base
        if target is None or not target.is_dir():
            return ('<div class="empty"><b>目录不存在或已被移走</b></div>', 0, 0, 0)
        try:
            with os.scandir(target) as scit:
                entries = sorted(
                    scit, key=lambda x: (category_from(x.name, x.is_dir()), natural_key(x.name)))
        except OSError:
            return ('<div class="empty"><b>目录无法读取</b></div>', 0, 0, 0)

        if show_all:
            limit = 10 ** 9
        elif limit is None:
            try:
                limit = int(self.app.cfg.get("list_limit") or 200)
            except (TypeError, ValueError):
                limit = 200
            if limit <= 0:
                limit = 200
        items, ndir, nfile, total, shown, hidden = [], 0, 0, 0, 0, 0
        for idx, e in enumerate(entries):
            if is_hidden_name(e.name):
                continue
            if shown >= limit:
                # 超限立即停：不再逐条 stat，超大目录渲染不能等它；
                # 但剩余条目按名字数一遍（纯内存无 IO），否则「还有 N 项」永远是 1
                hidden = sum(1 for x in entries[idx:]
                             if not is_hidden_name(x.name))
                break
            child = (rel + "/" + e.name).lstrip("/") if rel else e.name
            try:
                is_dir = e.is_dir()
            except OSError:
                continue
            if is_dir:
                # 越界链接不列；指向自己的 junction（循环）也不列，否则能无限点下去
                try:
                    real = Path(e.path).resolve()
                    base_real = base.resolve()
                except OSError:
                    continue
                if real == base_real or not real.is_relative_to(base_real):
                    continue
                try:
                    import itertools
                    cnt = sum(1 for _ in itertools.islice(
                        (x for x in Path(e.path).iterdir()
                         if not is_hidden_name(x.name)), 1001))
                    cnt_capped = cnt > 1000
                    cnt = min(cnt, 1000)
                except OSError:
                    cnt, cnt_capped = 0, False
                ndir += 1
                shown += 1
                href = self._href(kind, alias, child, True, suffix)
                zip_href = href + ("&zip=1" if "?" in href else "?zip=1")
                items.append(
                    '<div class="item">'
                    f'<span class="ibox">{self.FOLDER_SVG}</span>'
                    '<div class="iname">'
                    f'<a href="{href}">{html.escape(e.name)}</a>'
                    f'<div class="imeta">文件夹 · {cnt}{"+" if cnt_capped else ""} 项</div>'
                    '</div>'
                    '<div class="iact">'
                    f'<a class="btn ghost" href="{zip_href}">打包</a>'
                    f'<a class="btn" href="{href}">进入</a>'
                    '</div></div>')
                continue
            try:
                st = e.stat()          # Windows 上 scandir 自带 stat 缓存，无额外系统调用
            except OSError:
                continue
            nfile += 1
            total += st.st_size
            shown += 1
            href = self._href(kind, alias, child, False, suffix)
            ext_low = os.path.splitext(e.name)[1].lower()
            if can_preview and ext_low in IMAGE_EXT:
                thumb = ('<img class="thumb" loading="lazy" alt="" src="'
                         + href + ("&thumb=1" if "?" in href else "?thumb=1") + '">')
            else:
                thumb = self._ext_badge(e)
            dl = href + ("&dl=1" if "?" in href else "?dl=1")
            play_btn = ""
            # 能不能直出原文件，判定跟「一起看」共用一份：容器不认（mkv/avi…）、
            # Safari 上 HEVC 标记不是 hvc1，都必须换成边转边播，否则前者一律黑屏、
            # 后者只有 iPad 黑屏。非 Safari 请求这一行是纯字符串判断，不碰磁盘。
            play_hls = ext_low in VIDEO_EXT and self.app._needs_hls_for(e.path, ua)
            if can_preview and ext_low in VIDEO_EXT:
                if play_hls:
                    # mkv/avi 要边转边播：受「允许在线播放」开关控制，关了只下载
                    if play_ok and self.app._ffmpeg:
                        play_btn = ('<a class="btn ghost" href="' + href
                                    + ("&play=1" if "?" in href else "?play=1")
                                    + '">播放</a>')
                else:
                    # mp4/webm 浏览器原生能放：播放页仍用原文件地址（零转码、不占名额），
                    # 但走同一个播放页，页面脚本才能上报「谁在看 / 看到哪」
                    play_btn = ('<a class="btn ghost" href="' + href
                                + ("&play=1" if "?" in href else "?play=1")
                                + '">播放</a>')
            items.append(
                '<div class="item">'
                f'{thumb}'
                '<div class="iname">'
                f'<a href="{href}">{html.escape(e.name)}</a>'
                f'<div class="imeta">{human_size(st.st_size)} · {human_time(st.st_mtime)}</div>'
                '</div>'
                f'<div class="iact">{play_btn}<a class="btn ghost" href="{dl}">下载</a></div>'
                '</div>')

        if hidden:
            if more_href:
                items.append(
                    '<div class="item"><div class="iname">'
                    f'<a href="{more_href}">查看全部（还有 {hidden} 项）</a>'
                    '</div></div>')
            else:
                items.append('<div class="item"><div class="iname">'
                             '<span class="muted" style="font-size:12.5px">'
                             f'…至少还有 {hidden} 项未显示（可调大 config.json 里的 list_limit）'
                             '</span></div></div>')
        if not items:
            return ('<div class="empty"><b>这个目录是空的</b></div>', 0, 0, 0)
        return ('<div class="list">' + "".join(items) + '</div>', ndir, nfile, total)

    def _single_file_table(self, path: Path, alias, code, can_preview, entry=None):
        suffix = ("?k=" + quote(code)) if code else ""
        try:
            st = path.stat()
        except OSError:
            return '<div class="empty"><b>文件不在了</b></div>', 0
        href = f'/x/{quote(alias)}/' + suffix
        if can_preview and path.suffix.lower() in IMAGE_EXT:
            thumb = ('<img class="thumb" loading="lazy" alt="" src="'
                     + href + ("&thumb=1" if "?" in href else "?thumb=1") + '">')
        else:
            thumb = self._ext_badge(path)
        dl = href + ("&dl=1" if "?" in href else "?dl=1")
        play_btn = ""
        ext = path.suffix.lower()
        if can_preview and ext in VIDEO_EXT:
            # 与目录列表、「一起看」同一份判定（见 _needs_hls_for）
            if self.app._needs_hls_for(
                    path, self.headers.get("User-Agent") or ""):
                # mkv 要边转边播：受「允许在线播放」开关控制，关了只下载
                if self.app._ffmpeg and self.app.allowed_play(
                        entry, "extra:" + str(path)):
                    play_btn = ('<a class="btn ghost" href="' + href
                                + ("&play=1" if "?" in href else "?play=1")
                                + '">播放</a>')
            else:
                # mp4/webm 浏览器原生能放：走播放页（直连原文件，同样上报观看进度）
                play_btn = ('<a class="btn ghost" href="' + href
                            + ("&play=1" if "?" in href else "?play=1")
                            + '">播放</a>')
        item = ('<div class="list"><div class="item">'
                f'{thumb}'
                '<div class="iname">'
                f'<a href="{href}">{html.escape(path.name)}</a>'
                f'<div class="imeta">{human_size(st.st_size)} · {human_time(st.st_mtime)}</div>'
                '</div>'
                f'<div class="iact">{play_btn}<a class="btn ghost" href="{dl}">下载</a></div>'
                '</div></div>')
        return item, st.st_size

    def _dir_page(self, kind, alias, base, rel, code, title, show_all=False,
                  entry=None):
        owner = str(self.app.cfg.get("owner_name") or "")
        title = str(title)
        can_preview = as_bool(self.app.cfg.get("preview_inline"), True)
        suffix = ("?k=" + quote(code)) if code else ""
        crumbs = self._crumbs(kind, alias, rel, suffix)
        if kind == "share":
            here = "/b/" + quote(rel) + suffix if rel else "/d/" + suffix
        else:
            here = f'/x/{quote(alias)}/' + (quote(rel) + suffix if rel else suffix)
        more_href = here + ("&all=1" if "?" in here else "?all=1")
        table, nd, nf, sz = self._dir_table(
            base, rel, kind, alias, code, can_preview,
            show_all=show_all, more_href=more_href, entry=entry)
        zip_href = here + ("&zip=1" if "?" in here else "?zip=1")
        sharer = ('<span class="muted" style="margin-left:10px">'
                  f'分享者：{html.escape(owner)}</span>') if owner else ''
        body = (f'<h1>{html.escape(title)}</h1>'
                f'<div class="sub" style="margin-bottom:8px">{sharer}</div>'
                f'{crumbs}'
                '<div class="card"><div class="body" style="padding-bottom:8px">'
                '<input class="input" id="q" placeholder="在当前页筛选…" autocomplete="off">'
                '</div></div>'
                '<div class="row" style="justify-content:space-between;margin-bottom:12px">'
                f'<span class="sub" style="margin:0">{nd} 个文件夹 · {nf} 个文件'
                f' · {human_size(sz)}</span>'
                f'<a class="btn ghost" href="{zip_href}">整包下载</a></div>'
                f'<div class="card">{table}</div>'
                '<script>'
                'const q=document.getElementById("q");'
                'q&&q.addEventListener("input",()=>{const v=q.value.toLowerCase();let n=0;'
                'document.querySelectorAll(".item").forEach(tr=>{'
                'const hit=!v||tr.textContent.toLowerCase().includes(v);'
                'tr.style.display=hit?"":"none";if(hit)n++});'
                'let e=document.getElementById("q-nohit");'
                'if(!e){e=document.createElement("div");e.id="q-nohit";e.className="empty";'
                'e.innerHTML="<b>没有匹配的文件</b>换个关键字试试";'
                'const cs=document.querySelectorAll(".card");'
                'if(cs.length)cs[cs.length-1].appendChild(e)}'
                'e.style.display=(v&&n===0)?"":"none"});'
                '</script>')
        self._send(200, page(title, body, owner, palette=self.app.theme_share,
                                     bg_url=self.app.background_for("share")[0]).encode())

    def _index(self, code, entry):
        app = self.app
        # 房间口令只该看到「一起看」那一部片。首页是整站入口，拿房间口令打
        # 开等于把整个分享根的文件名/大小列出来——点进去虽然会被 _room_file_ok
        # 挡住，清单已经泄露了。这里直接送回房间页；房间不在了就明确拒绝。
        if (entry or {}).get("room"):
            room = app.rooms.current()
            if room is not None and self._room_file_ok(entry, room.src):
                self._redirect("/watch/%s?k=%s" % (room.rid, quote(code)))
            else:
                self._error(403, "这条链接是「一起看」专用的，请用房间链接打开。")
            return
        title = str(app.cfg.get("site_title") or "文件站")
        owner = str(app.cfg.get("owner_name") or "")
        can_preview = as_bool(app.cfg.get("preview_inline"), True)
        sections = []

        if app.allowed(entry, "share"):
            share_href = "/d/" + (("?k=" + quote(code)) if code else "")
            more_href = share_href + ("&all=1" if "?" in share_href else "?all=1")
            table, nd, nf, sz = self._dir_table(
                app.root, "", "share", "", code, can_preview, more_href=more_href,
                entry=entry)
            sections.append({
                "title": "分享目录",
                "table": table,
                "meta": f"{nd} 个文件夹 · {nf} 个文件 · {human_size(sz)}",
                "href": share_href,
            })

        for m in app.mounts:
            if not app.allowed(entry, "extra", m["root"]):
                continue
            if m["kind"] == "file":
                table, sz = self._single_file_table(m["root"], m["alias"], code, can_preview,
                                                entry=entry)
                sections.append({
                    "title": m["root"].name,
                    "table": table,
                    "meta": f"单个文件 · {human_size(sz)}",
                    "href": "",
                })
            else:
                extra_href = f'/x/{quote(m["alias"])}/' + (("?k=" + quote(code)) if code else "")
                more_href = extra_href + ("&all=1" if "?" in extra_href else "?all=1")
                table, nd, nf, sz = self._dir_table(
                    m["root"], "", "extra", m["alias"], code, can_preview,
                    more_href=more_href, entry=entry)
                sections.append({
                    "title": m["root"].name,
                    "table": table,
                    "meta": f"{nd} 个文件夹 · {nf} 个文件 · {human_size(sz)}",
                    "href": extra_href,
                })

        # 分享者留言：挂在口令上，跟文件一起出现；也可以是一条只有留言、没有内容的
        # 「纯文字链接」（2026-11-23 按要求放开），那种页面只显示这段话。
        msg_html = ""
        note = (entry.get("note") or "").strip() if entry else ""
        if note:
            msg_html = ('<div class="card"><div class="body">'
                        '<div class="msg"><b>分享者的话</b>'
                        + html.escape(note) + '</div></div>')
        note_only = app.note_only(entry)

        up_html = ""
        if entry is not None and (entry.get("session")
                                  or "upload" in (entry.get("scopes") or [])):
            action = "/up?k=" + quote(code)
            up_html = (
                '<div class="card" id="reply-card"><div class="body" style="padding-bottom:10px">'
                '<div class="row" style="justify-content:space-between">'
                '<span class="sec-title">给分享者发消息</span>'
                '<span class="muted" style="font-size:12.5px">'
                '文字回复和文件只有分享者能看到</span>'
                '</div>'
                '<form id="reply-form" action="%s" method="post" enctype="multipart/form-data" style="margin-top:10px">'
                '<textarea class="input" id="reply-text" name="text" rows="3" maxlength="%d" '
                'placeholder="写点想说的…（可不填）" style="resize:vertical;min-height:86px;line-height:1.7"></textarea>'
                '<div class="row" style="margin-top:10px;gap:10px;justify-content:space-between;align-items:center">'
                '<input class="input" id="reply-files" type="file" name="file" multiple '
                'style="flex:1 1 200px;min-width:0;padding:7px 10px">'
                '<button class="btn" id="reply-send" type="submit" style="min-width:88px">发送</button>'
                '</div>'
                '<div id="reply-msg" style="font-size:13px;line-height:1.5;margin-top:8px"></div>'
                '</form>'
                '<script>(function(){'
                'var form=document.getElementById("reply-form");if(!form||!window.fetch||!window.FormData)return;'
                'var ta=document.getElementById("reply-text"),fi=document.getElementById("reply-files"),'
                'btn=document.getElementById("reply-send"),msg=document.getElementById("reply-msg");'
                'function say(t,ok){msg.textContent=t;msg.style.color=ok?"var(--ok)":"var(--err)";}'
                'form.addEventListener("submit",function(e){'
                'e.preventDefault();'
                'var text=(ta.value||"").trim();var hasFiles=!!(fi.files&&fi.files.length);'
                'if(!text&&!hasFiles){say("请填写文字回复或选择文件。",false);ta.focus();return;}'
                'if(btn.disabled)return;'
                'var old=btn.textContent;btn.disabled=true;btn.textContent="发送中…";say("",true);'
                'fetch(form.action,{method:"POST",body:new FormData(form),headers:{"X-Zerolfs-Ajax":"1"}})'
                '.then(function(r){return r.json().catch(function(){return {ok:false,msg:"发送失败（HTTP "+r.status+"），请稍后重试。"};});})'
                '.then(function(j){'
                'if(!j||!j.ok){say((j&&j.msg)||"发送失败，请稍后重试。",false);return;}'
                'var n=(j.files||[]).length;ta.value="";fi.value="";'
                'say("已发送"+(text&&n?("文字回复和 "+n+" 个文件"):(n?(" "+n+" 个文件"):(text?"文字回复":"")))+" ✓",true);'
                'ta.focus();'
                '})'
                '.catch(function(){say("发送失败，请检查网络后重试；已填的文字和文件还在。",false);})'
                '.then(function(){btn.disabled=false;btn.textContent=old;});'
                '});'
                '})();</script>'
                '</div></div>' % (action, REPLY_MAX_CHARS))

        # 有效期和一次性可能同时存在（比如「1 小时内、只许下一次」），两条都要提示，
        # 不能像以前那样只显示有效期、把更关键的一次性藏掉。
        notices = []
        if entry and entry.get("expires"):
            notices.append(f'此链接{human_left(int(entry["expires"] - time.time()))}')
        if entry and int(entry.get("uses", -1)) > 0:
            notices.append(f'一次性链接：剩余 {entry["uses"]} 次下载，用完后立即失效')
        notice = "".join(f'<div class="note">{html.escape(t)}</div>' for t in notices)

        if not sections and not up_html:
            who = (f' · 分享者：{html.escape(owner)}' if owner else '')
            if note_only:
                # 纯文字口令：本来就没有内容页，别写成「内容暂时不可用」
                body = (f'<h1>{html.escape(title)}</h1>'
                        f'<div class="sub">分享者给您留了一段话{who}</div>'
                        f'{notice}{msg_html}')
                self._send(200, page(title, body, owner, palette=self.app.theme_share,
                                     bg_url=self.app.background_for("share")[0]).encode())
                return
            if msg_html:
                # 权限还在、但对应目录已经没有可用内容（被移出分享或删了）：
                # 这时留言还值得显示，但要说明内容不可用。
                body = (f'<h1>{html.escape(title)}</h1>{msg_html}'
                        '<div class="sub">这个链接对应的内容暂时不可用，'
                        '可能已被移出分享；上面是分享者的话。</div>')
                self._send(200, page(title, body, owner, palette=self.app.theme_share,
                                     bg_url=self.app.background_for("share")[0]).encode())
                return
            body = (f'<h1>{html.escape(title)}</h1>'
                    '<div class="card"><div class="empty"><b>这个链接没有可访问的目录</b>'
                    '请联系分享者重新生成带权限的链接。</div></div>')
            self._send(200, page(title, body, owner, palette=self.app.theme_share,
                                     bg_url=self.app.background_for("share")[0]).encode())
            return

        sharer = (f' · 分享者：{html.escape(owner)}' if owner else '')
        cards = []
        for sec in sections:
            zip_btn = ""
            href = sec.get("href") or ""
            if href:
                zip_btn = ('<a class="btn ghost" href="%s%s">整包下载</a>'
                           % (href, "&zip=1" if "?" in href else "?zip=1"))
            cards.append('<div class="card">'
                         '<div class="body" style="padding-bottom:8px">'
                         '<div class="row" style="justify-content:space-between">'
                         f'<span class="sec-title">{html.escape(sec["title"])}</span>'
                         '<span class="row" style="gap:10px">'
                         f'<span class="muted" style="font-size:12.5px">{sec["meta"]}</span>'
                         f'{zip_btn}</span>'
                         '</div></div>'
                         f'{sec["table"]}</div>')

        # 只有上传权限的口令没有「位置」可列，写「0 个位置」会让人以为是坏的
        head_cnt = (f"{len(sections)} 个位置" if sections else "只允许发送文字或上传文件")
        filter_box = (
            '<div class="card"><div class="body" style="padding-bottom:8px">'
            '<input class="input" id="q" placeholder="在当前页筛选…" autocomplete="off">'
            '</div></div>') if sections else ''
        body = (
            f'<h1>{html.escape(title)}</h1>'
            f'<div class="sub">{head_cnt}'
            f'{sharer}'
            f' · <span>{datetime.now().strftime("%Y-%m-%d %H:%M")}</span></div>'
            f'{notice}'
            f'{filter_box}'
            f'{msg_html}'
            f'{"".join(cards)}'
            f'{up_html}'
            '<script>'
            'const q=document.getElementById("q");'
            'q&&q.addEventListener("input",()=>{const v=q.value.toLowerCase();let n=0;'
            'document.querySelectorAll(".item").forEach(tr=>{'
            'const hit=!v||tr.textContent.toLowerCase().includes(v);'
            'tr.style.display=hit?"":"none";if(hit)n++});'
            'let e=document.getElementById("q-nohit");'
            'if(!e){e=document.createElement("div");e.id="q-nohit";e.className="empty";'
            'e.innerHTML="<b>没有匹配的文件</b>换个关键字试试";'
            'const cs=document.querySelectorAll(".card");'
            'if(cs.length)cs[cs.length-1].appendChild(e)}'
            'e.style.display=(v&&n===0)?"":"none"});'
            '</script>'
        )
        self._send(200, page(title, body, owner, palette=self.app.theme_share,
                                     bg_url=self.app.background_for("share")[0]).encode())

    # -- 整包下载（流式 zip，边压边传）
    def _zip_dir(self, base: Path, rel: str, code, entry, top_name: str):
        target = safe_resolve(base, rel) if rel else base
        if target is None or not target.is_dir() or self.app.hidden_in(base, target):
            self._error(404, "目录不存在。")
            return
        top = (top_name or target.name or "folder").rstrip("/")
        # site_title / 目录名可能带引号或反斜杠，会把 Content-Disposition 头打坏
        zip_name = re.sub(r'[^\w\-. ()\u4e00-\u9fff]', "_",
                          (top + ".zip"), flags=re.UNICODE)
        key = ("zip", str(target))
        if self.command != "HEAD":
            ok, msg = self.app.begin_transfer(code, key)
            if not ok:
                self._error(403, msg)
                return
        self.send_response(200)
        self.send_header("Content-Type", "application/zip")
        self.send_header(
            "Content-Disposition",
            "attachment; filename=\"%s\"; filename*=UTF-8''%s"
            % (re.sub(r'[^\x20-\x7e]', "_", zip_name), quote(zip_name)),
        )
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Download-Options", "noopen")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        if self.command == "HEAD":
            return

        ip = self._client_ip()
        aid = self.app.activity.start(ip, f"{top}（文件夹打包）", 0)
        out = _ChunkedWriter(self.wfile)
        ok = True
        try:
            with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as zf:
                for p, relname in iter_zip_files(target):
                    try:
                        zf.write(p, relname)
                        out.flush()
                        if out.broken:
                            raise BrokenPipeError("zip write failed")
                    except OSError:
                        if out.broken:
                            # 写客户端失败（对方断开）：不能再继续压缩，也不能记成功
                            ok = False
                            raise
                        continue                    # 单个源文件读不了：跳过
                    self.app.activity.progress(aid, out.n)
        except (BrokenPipeError, ConnectionResetError):
            ok = False
        except Exception as exc:
            log(f"打包失败 {target}：{exc}")
            ok = False
        finally:
            out.finish()
            # 只有完整压缩且客户端没断才算「完成」：中断保留租约，
            # 一次性口令可以重试，不会像以前那样烧掉次数还清掉租约
            self.app.end_transfer(code, key, completed=(ok and not out.broken))
            self.app.activity.finish(aid, ok, size=out.n, sent=out.n)

    # -- 下载
    def _lease_entry(self, path, code, qs=None):
        """一次性口令已扣次数、但还有同文件租约时，给续传/重连请求一个临时身份。

        只放行「租约指向的那个文件」；否则可以借一个过期未删的租约读别的文件
        （尤其 ?thumb=1 不走 begin_transfer，租约校验会被跳过）。
        """
        entry = {"code": "", "uses": 0, "expires": 0, "noplay": None}
        # 一次性口令看在线播放：扣过次数、租约还在，刷新播放页要能重连。
        # 这条路径的租约 key 是 ("hls", 文件)，和下载的 ("file", 文件) 不同。
        _play = bool(qs and (qs.get("play") or [""])[0] in ("1", "true", "yes"))
        if path.startswith("/d/"):
            raw = path[3:]
            if not raw or raw.endswith("/"):
                return None
            target = safe_resolve(self.app.root, raw)
            if target and target.is_file() and not self.app.hidden_in(
                    self.app.root, target):
                if _play and self.app.tokens.lease_valid(
                        code, self.app.hls_key(target)):
                    return {**entry, "scopes": ["share"]}
                if not self.app.tokens.lease_valid(code, ("file", str(target))):
                    return None
                return {**entry, "scopes": ["share"]}
            if target and target.is_dir() and qs and qs.get("zip"):
                # 整包下载中断过：租约用的是 ("zip", 目录)，续传要能对上
                if not self.app.tokens.lease_valid(code, ("zip", str(target))):
                    return None
                return {**entry, "scopes": ["share"]}
            return None
        if path.startswith("/x/"):
            rest = path[3:]
            alias, _, raw = rest.partition("/")
            for m in self.app.mounts:
                if m["alias"] != alias:
                    continue
                if m["kind"] == "file":
                    target = m["root"]
                else:
                    target = safe_resolve(m["root"], raw) if raw else None
                if target and target.is_file() and \
                        not self.app.hidden_in(m["root"], target):
                    if _play and self.app.tokens.lease_valid(
                            code, self.app.hls_key(target)):
                        return {**entry, "scopes": ["extra:" + str(m["root"])]}
                    if not self.app.tokens.lease_valid(code, ("file", str(target))):
                        return None
                    return {**entry, "scopes": ["extra:" + str(m["root"])]}
                if target and target.is_dir() and qs and qs.get("zip"):
                    if not self.app.tokens.lease_valid(code, ("zip", str(target))):
                        return None
                    return {**entry, "scopes": ["extra:" + str(m["root"])]}
        return None

    def _download(self, root: Path, rel: str, code, entry, force_dl=False,
                  thumb=False, play=False, scope="share"):
        target = safe_resolve(root, rel)
        if target is None:
            self._error(403, "路径越界。")
            return
        if self._hidden_blocked(entry, root, target):
            self._error(404, "文件不存在，可能已被移走。")
            return
        if not target.exists():
            self._error(404, "文件不存在，可能已被移走。")
            return
        if target.is_dir():
            self._error(404, "这是一个目录，请打开具体文件。")
            return
        if play:
            self._play_page(target, code, scope)
            return
        # 原生直出在这台设备上播不了（容器不认 / Safari 上 HEVC 标记不是 hvc1 /
        # 音频是浏览器解不了的 AC-3、DTS 之类）：跟「一起看」共用 _needs_hls_for
        # 这一份判定，转到播放页走换容器那条路。
        # 只拦 inline 预览：?dl=1 明确要下载、缩略图请求都不该被改写。
        # **必须先确认它真是视频**：_needs_remux 对一切非 mp4/webm 都返回 True，
        # 少了这层判断，图片 / 文本 / PDF / 压缩包点开都会被 302 到播放页，
        # 然后收到「这个文件不是视频，无法在线播放」——等于分享页上除了 mp4
        # 什么都点不开（图看不了、文档打不开）。
        # deep=True：这里已经是「点了某一个文件」，值得为它跑一次 ffprobe。
        if not force_dl and not thumb \
                and target.suffix.lower() in VIDEO_EXT \
                and self.app._needs_hls_for(
                    target, self.headers.get("User-Agent") or "", deep=True):
            loc = self._watch_src_for(target, scope, code)
            if loc:
                self._redirect(loc + ("&" if "?" in loc else "?") + "play=1")
                return
        self._serve_file(target, target.name, code, entry, force_dl, thumb)

    # -- 一起看（房间页与长轮询）
    def _hidden_blocked(self, entry, root, target):
        """隐藏名拦截；但「一起看」房间自己放行的文件除外。

        用户把 `.videos` 这种点开头的文件夹挂进额外分享、又从里面开房间时，
        房间页的原生地址走 /x/，再按「隐藏的挂载根」拦一次就没法播了。
        房间口令本身已经收窄到这一部片/这个文件夹，这里可以放行。"""
        if not self.app.hidden_in(root, target):
            return False
        return not ((entry or {}).get("room") and self._room_file_ok(entry, target))

    def _room_file_ok(self, entry, target):
        """一起看口令只认房间自己的东西。

        房间口令的 scope 只能是目录级（现有权限模型如此），不加这道闸，
        为了看一部片就等于把整个分享目录给出去了。

        房间可能是「一部片」也可能是「一个文件夹（整季连播）」：
        后者只放行这个文件夹里的视频，别的文件照样拿不到。"""
        room = (entry or {}).get("room")
        if not room:
            return True
        try:
            rp = Path(room).resolve()
            tp = Path(target).resolve()
        except (OSError, ValueError):
            return False
        if rp.is_dir():
            return tp.suffix.lower() in VIDEO_EXT and tp.is_relative_to(rp)
        return tp == rp

    def _room_owns(self, room, entry):
        """这条口令是不是这个房间自己的。

        不加这道闸，手里随便一条有效口令就能进任何房间——房间号虽然不好猜，
        但它是会出现在链接、转发、截图里的东西，不能当密码用。"""
        if (entry or {}).get("session"):
            return True
        return (entry or {}).get("code") == room.code

    def _watch_src(self, room, code):
        """原生播放用的地址（mp4/webm 才用；其余走 HLS）。"""
        return self._watch_src_for(room.src, room.scope, code)

    def _watch_src_for(self, p, scope, code):
        """按路径 + 权限范围拼原生播放地址（不依赖 room 实时状态）。"""
        p = Path(p)
        scope = scope or ""
        try:
            if scope == "share":
                url = "/d/" + quote(p.relative_to(self.app.root).as_posix())
            elif scope.startswith("extra:"):
                root = Path(scope[6:])
                rel = p.relative_to(root).as_posix()
                # 单文件挂载：文件本身就是挂载根，relative_to 得到的是 "."
                # 拼进 URL 会变成 /x/别名/.，既难看也容易被中间的代理规范化掉
                if rel == ".":
                    rel = ""
                alias = ""
                for m in self.app.mounts:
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

    def _src_for(self, src_path, sid, scope, code, force_hls=False):
        """用锁内一次读到的 src/sid/scope 拼当前播放地址，避免换集竞态。"""
        p = Path(src_path)
        if force_hls or self.app._needs_remux(p):
            if not sid:
                return "", True
            return "/hls/%s/index.m3u8?k=%s" % (sid, quote(code)), True
        return self._watch_src_for(p, scope, code), False

    def _room_state(self, room, code):
        """房间状态 + 当前集的播放地址：snapshot 在锁内读齐，客户端据此判断换源。"""
        snap = room.snapshot(with_ip=False)
        snap["src"], snap["hls"] = self._src_for(
            snap.get("src", ""), snap.get("sid"), snap.get("scope", ""), code,
            # deep=True：房间就这一部片，音频是 AC-3/DTS 的 mp4 也得走 HLS，
            # 否则观众那台 Chrome 里画面正常但一声不出
            self.app._needs_hls_for(snap.get("src", ""),
                                    self.headers.get("User-Agent") or "",
                                    deep=True))
        snap["info"] = self.app._media_info(room)
        return snap

    def _watch_get(self, path, qs):
        rest = path[len("/watch/"):]
        rid, _, tail = rest.partition("/")
        action = tail.strip("/")
        # 长轮询这条接口只回 JSON：前端拿 r.json() 解析，回了 HTML 它只会当
        # 「网络错误」无限重试，页面永远停在最后一帧，也不告诉人为什么。
        # 以前口令到期/被作废时就是这样静默卡死，只能靠刷新页面发现。
        room = self.app.rooms.get(rid)
        if room is None:
            if action == "poll":
                self._json_send({"ok": True, "closed": True, "ver": 0})
                return
            self._error(404, "这个房间已经结束了，或者房间号不对。")
            return
        code = (qs.get("k") or [""])[0]
        ok, entry = self.app.auth(code)
        if not ok or entry is None:
            if action == "poll":
                self._json_send({"ok": False, "ver": 0,
                                 "msg": "链接已失效（口令过期或被作废），请向分享者索取新链接"},
                                403)
                return
            self._error(403, "链接无效或已失效。请向分享者索取新的链接。")
            return
        if not self._room_owns(room, entry):
            if action == "poll":
                self._json_send({"ok": False, "ver": 0, "msg": "这条链接不属于这个房间"},
                                403)
                return
            self._error(403, "这条链接不属于这个房间。")
            return
        if action == "poll":
            self._room_poll(room, qs, code)
            return
        if action == "events":
            self._room_events(room, qs, code)
            return
        if action:
            self._error(404, "页面不存在。")
            return
        self._watch_page(room, code, entry)

    def _room_body(self, room, code, since, cv, cid=""):
        """拼一份「当前状态 + 新聊天 + 给我的语音信令」。长轮询和 SSE 共用。

        返回 (body, ver, closed)。ver==since 且没有新聊天/信令时，body 里只有版本号。"""
        ver, closed = room.ver_and_closed()
        body = {"ok": True, "ver": ver, "closed": closed}
        chat = room.chat_since(cv)
        if chat:
            body["chat"] = chat
        body["cver"] = getattr(room, "chat_ver", 0)
        if ver != since and not closed:
            body["state"] = self._room_state(room, code or room.code)
        # 语音信令：只取给这个 cid 的，取走即清（丢一条就永远建不上连，所以要可靠）
        if cid:
            vq = room.take_voice(cid)
            if vq:
                body["voice"] = vq
        return body, ver, closed

    def _revive_member(self, room, cid, qs):
        """心跳带的 cid 已经不在成员表里了——断网 / 手机锁屏超过 MEMBER_TTL
        就会被清掉。这时凭 cid + 昵称（+ 房主凭证）重新登记，
        否则他一辈子「不被统计」，名字还会退化成「访客N」。

        这两个参数只有页面里拿得到：n 是服务端自己发下来的最终昵称，
        h 是房主的 host key。都没有就别乱建条目（老页面/爬虫）。"""
        name = (qs.get("n") or [""])[0]
        hkey = (qs.get("h") or [""])[0]
        if not name and not hkey:
            return
        ip = self._client_ip()
        try:
            region = ip_region(ip) if ip and ip != "本机" else ""
        except Exception:
            region = ""
        # 带上 vid：恢复回来的人和断线前是同一个人、同一张头像
        vid = (qs.get("vid") or [""])[0]
        prof = load_profile(vid) if vid_ok(vid) else {}
        room.join(cid, bool(hkey), hkey, ip, region,
                  self.app.cfg.get("owner_name") or "", name, vid, prof)
        log("成员 %s 断线后重新登记（%s）" % (cid[:6], clean_nick(name) or "房主"))
        self.app.kick_watch_notify()

    def _room_poll(self, room, qs, code=""):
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
            # poll 本身就是心跳；表里没有他说明断线太久被清了，就地补回来
            if not room.touch(cid):
                self._revive_member(room, cid, qs)
        # 挂起的 poll 数有上限：超限这轮不挂 20 秒，直接回当前状态（见 POLL_SLOTS）
        hold = POLL_SLOTS.acquire(False)
        try:
            if hold:
                room.wait_change(since, WatchRoom.POLL_HOLD, cid)
            body, _ver, _closed = self._room_body(room, code, since, cv, cid)
            self._send(200, json.dumps(body, ensure_ascii=False).encode(),
                       "application/json; charset=utf-8")
        finally:
            if hold:
                POLL_SLOTS.release()

    def _room_events(self, room, qs, code=""):
        """SSE：一条长连接把状态推给观众，不用每轮重建一次请求。

        前端用 EventSource 连；连不上（代理不认 SSE、并发额度满了）会自己退回长轮询，
        所以这条路径坏了也只是慢一点，不会变成看不了。"""
        cid = (qs.get("c") or [""])[0]
        try:
            since = int((qs.get("v") or ["0"])[0])
        except (TypeError, ValueError):
            since = 0
        try:
            cv = int((qs.get("cv") or ["0"])[0])
        except (TypeError, ValueError):
            cv = 0
        # 并发额度：和长轮询共用一份，超了直接 503，前端退成长轮询（那边会降级）
        if not POLL_SLOTS.acquire(False):
            self._error(503, "现在同时在看的人太多，稍后再试。")
            return
        self.close_connection = True          # 这条连接只服务这一路推送
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-store")
            # nginx 之类的中间设备默认会把响应攒起来，SSE 就变成「一次到一大块」
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            out = _ChunkedWriter(self.wfile)
            deadline = time.time() + SSE_MAX_SEC
            last_write = time.time()
            while time.time() < deadline:
                if cid:
                    # 这条连接也算心跳；表里没有他（断线超过 TTL）就当场补回来
                    if not room.touch(cid):
                        self._revive_member(room, cid, qs)
                body, ver, closed = self._room_body(room, code, since, cv, cid)
                if body.get("chat"):
                    cv = body["cver"]
                if ver != since or closed or body.get("chat") or body.get("voice"):
                    since = ver
                    out.write(("data: " + json.dumps(body, ensure_ascii=False)
                               + "\n\n").encode("utf-8"))
                    out.flush()
                    last_write = time.time()
                if closed:
                    break
                # 有变化立刻回到循环顶部再发一轮；没变化就挂着等，超时发注释保活
                room.wait_change(ver, 12, cid)
                if time.time() - last_write > 12:
                    out.write(b": ping\n\n")
                    out.flush()
                    last_write = time.time()
            out.finish()
        except Exception as exc:
            if not client_gone(exc):
                log("状态推送（SSE）异常：%s" % exc)
        finally:
            POLL_SLOTS.release()

    def _room_has_sub(self, room, sess):
        """这间房的播放流到底带不带字幕——决定看片页要不要挂 <track>。

        判据必须和 start_hls 里「选哪条字幕」那段一致，否则会出现「转了字幕
        却没人挂」或者「挂了却是空的」：

        - 房主明确选了「不要字幕」（sub_index = -1）→ 没有；
        - 选了某一条：那条是文本轨才算（选中的可能是 PGS/VobSub，抽不成 VTT，
          start_hls 遇到这种会退回「自动挑」，所以继续往下判）；
        - 没选 / 选中的轨不存在 → 按 pick_subtitle 的结果（_probe 的 sub_text）；
        - 最后兜底：当前会话目录里已经有非空的 sub.vtt 就算有。
          这一条是「用预缓存开播」必须的——那种房间挂的是 precache 目录，
          **源文件往往早被搬走/改名了**，_probe 直接返回 None，只看 probe 就会
          把一份带字幕的缓存判成「没字幕」：前端压根不去请求 sub.vtt，
          观众看到的就是整片没字幕，而字幕文件其实就躺在缓存目录里。
        """
        si = getattr(room, "sub_index", None)
        if si is not None:
            try:
                si = int(si)
            except (TypeError, ValueError):
                si = None
        if si == -1:
            return False
        if si is not None:
            tracks = self.app._probe_tracks(room.src) or {}
            if any(int(t.get("index", -1)) == si and t.get("text")
                   for t in (tracks.get("subs") or [])):
                return True
        info = self.app._probe(room.src) or {}
        if info.get("sub_text"):
            return True
        try:
            return bool(sess is not None
                        and (Path(sess.dir) / "sub.vtt").stat().st_size > 0)
        except OSError:
            return False

    def _watch_page(self, room, code, entry):
        is_hls = self.app._needs_hls_for(room.src,
                                         self.headers.get("User-Agent") or "",
                                         deep=True)
        if is_hls:
            # 会话可能已经被 janitor 收走（比如建了房间但一直没人进来，
            # 空闲超过 HLS_IDLE_SEC 后那一路会话就被清掉了），发现没了就重新起一路。
            cur_sid = room.current_sid()
            sess = self.app.hls_ready(cur_sid) if cur_sid else None
            if sess is None:
                if cur_sid:
                    # 那一路已经废了（转码失败/被强杀）：先清掉再起一路。
                    # 不清的话它一直留在表里，页面每次刷新都会捡到同一个死会话。
                    self.app.stop_hls(cur_sid, keep_lease=True)
                # 从房间当前位置前 10 秒重起，别让「刷一下页面」又从片头走一遍。
                # 房间刚建好、还停在片头时 off 就是 0。
                try:
                    off = self.app.keyframe_before(
                        room.src, max(0.0, float(room.expect()) - 10.0))
                except Exception:
                    off = 0.0
                # 用预缓存开的房间：源文件经常已经不在了（被搬走/改名），
                # 照原路重起会直接卡在「无法开始转码」。这里认出缓存目录，
                # 直接挂上去重起，和建房间时走同一条路。
                _hint = None
                _ep = str(getattr(room, "entry_path", "") or "")
                if _ep.startswith("precache://"):
                    try:
                        _hint = (_precache_root()
                                 / _ep[len("precache://"):].replace("\\", "/").strip("/"))
                        if not (_hint / "index.m3u8").is_file():
                            _hint = None
                    except OSError:
                        _hint = None
                if _hint is not None:
                    # 缓存是整片从 0 开始的：房间记的偏移量在这里必须归零。
                    # 否则客户端按「本地 0 秒 = 全片第 off 秒」换算，画面和
                    # 进度条会整体差 off 秒，而且不会自愈。
                    off = 0.0
                sid, err = self.app.start_hls(room.src, code, room=True,
                                              start=off, precache_hint=_hint)
                if not sid:
                    self._error(500, "无法开始转码：" + err)
                    return
                # 起点以会话实际值为准（缓存会话恒为 0；普通重建应等于 off）
                room.set_sid(sid, off, sess=self.app.get_hls(sid))
                # 别人的那一份也没了（同一路会话），gen 抬一下让他们一起换源
                room.bump_gen()
                cur_sid = sid
            src = "/hls/%s/index.m3u8?k=%s" % (cur_sid, quote(code))
        else:
            src = self._watch_src(room, code)
            if not src:
                self._error(400, "这个文件不在分享范围内。")
                return
        eps = room.playlist
        multi = len(eps) > 1
        # 字幕判定不能只看 probe：缓存开播时源文件已经不在了（见 _room_has_sub）
        _cur_sess = None
        if is_hls:
            _cur_sess = sess if sess is not None else self.app.get_hls(cur_sid)
        _has_sub = self._room_has_sub(room, _cur_sess) if is_hls else False
        try:
            _step = float(self.app.cfg.get("seek_step") or 5)
        except (TypeError, ValueError):
            _step = 5.0
        # 房主定的音轨/字幕摘要：观众不能自己选，信息面板得让他知道听的是哪条。
        _trk_info = {"audio": "自动", "sub": "自动"}
        try:
            _tt = self.app._probe_tracks(room.src) or {}
            for _kind, _attr in (("audio", "audio_index"), ("sub", "sub_index")):
                _want = getattr(room, _attr, None)
                if _want is None:
                    continue
                _hit = None
                for _t in (_tt.get(_kind) or []):
                    if int(_t.get("index", -1)) == int(_want):
                        _hit = _track_label(_t)
                        break
                _trk_info[_kind] = _hit or ("第 %d 条" % int(_want))
        except Exception:
            pass
        consts = json.dumps({"rid": room.rid, "k": code, "src": src,
                             "hls": bool(is_hls), "dur": room.duration,
                             # 当前这路转码的起点：绝对位置 = currentTime + start
                             "start": round(float(getattr(room, "start", 0.0)), 3),
                             "ep": room.idx, "multi": multi, "sub": _has_sub,
                             "step": _step, "trk": _trk_info,
                             "info": self.app._media_info(room)},
                            ensure_ascii=False).replace("</", "<\\/")
        hls_tag = '<script src="/hlsjs/hls.min.js"></script>' if is_hls else ""
        head = ('<style>'
                # 看片页别挤在 920px 的窄栏里：宽屏上画面要能吃满。
                # 上下左右留白一起收紧，把宽度和高度都让给画面。
                # 宽屏（2K/4K）之前被 1980px 卡住，两边各留一条空带，
                # 选集右边看着就是「一大片空白」。看片页直接用满窗口。
                '.wrap{max-width:99vw;padding:10px 14px 28px}'
                # 画面按宽度铺满，高度只受「一屏」约束；object-fit 保证不变形。
                # aspect-ratio 是「元数据还没到」时的占位比例：不写的话 <video> 没源
                # 时高度是 0，整个画面区会塌掉（遮罩文字挤成一行）
                '.wv{width:100%;height:auto;aspect-ratio:16/9;'
                'max-height:calc(100vh - 56px);'
                'display:block;background:#000;object-fit:contain;margin:0 auto}'
                '#wtitle{font-size:15px;font-weight:600;color:var(--text);text-align:center;'
                'margin:0 0 8px;word-break:break-all}'
                # 控制条压在画面下沿（半透明渐变压底），不再单独占一条；
                # 鼠标不动 2.5 秒自动淡出，画面就是满屏的
                '#wbox{position:relative}'
                '#wctl{position:absolute;left:0;right:0;bottom:0;margin:0;z-index:5;'
                'border-radius:0;border:none;box-shadow:none;'
                'background:linear-gradient(transparent,rgba(0,0,0,.8))}'
                '#wctl .body{padding:8px 12px 10px}'
                '#wbox>.card{margin-bottom:10px}'
                '#chatcard .body{padding:10px 12px}'
                '#chathead{justify-content:space-between;margin-bottom:6px}'
                '#chatmin{display:none}'
                '.cname{color:var(--muted)}'
                # 聊天一行：头像 + 正文。头像 18px，跟 13px 字的第一行对齐
                '.cline{display:flex;gap:6px;align-items:flex-start;margin:4px 0}'
                '.cav{width:18px;height:18px;border-radius:50%;flex:0 0 auto;'
                'object-fit:cover;display:flex;align-items:center;justify-content:center;'
                'font-size:10px;font-weight:600;margin-top:1px;background:var(--elev)}'
                '.cav-t{color:#1a1815}'
                '.ctext{flex:1 1 auto;min-width:0;overflow-wrap:anywhere}'
                # 观众列表：头像 + 昵称 + 麦克风/扬声器；说话的人头像外圈亮绿环
                '#peers{display:flex;flex-direction:column;gap:7px}'
                '.prow{display:flex;align-items:center;gap:9px;font-size:13px;'
                'line-height:1.25;min-width:0}'
                '.pav{width:26px;height:26px;border-radius:50%;flex:0 0 auto;'
                'object-fit:cover;background:var(--elev);display:block}'
                '.pav-t{display:flex;align-items:center;justify-content:center;'
                'font-size:12px;font-weight:600;color:#1a1815}'
                '.prow .pn{min-width:0;overflow:hidden;text-overflow:ellipsis;'
                'white-space:nowrap;color:var(--text)}'
                '.prow.host .pn{color:var(--link)}'
                '.prow.speaking .pav{box-shadow:0 0 0 2px var(--ok)}'
                # 麦克风/扬声器：开着是绿的，关着灰下去并在图标上划一道
                '.pavs{display:flex;gap:4px;align-items:center;flex:0 0 auto;margin-left:2px}'
                '.pico{width:14px;height:14px;fill:none;stroke:var(--muted);'
                'stroke-width:1.7;stroke-linecap:round;stroke-linejoin:round;opacity:.42}'
                '.pico.on{stroke:var(--ok);opacity:1}'
                # 自己那三个按钮：单独一行、靠右，也就是卡片的右下角
                '.pacts{display:flex;gap:6px;justify-content:flex-end;'
                'flex-wrap:wrap;margin-top:4px;align-items:center}'
                '.pbtn{margin-left:auto;flex:0 0 auto;font-size:11.5px;padding:2px 7px;'
                'border-radius:6px;border:1px solid var(--border);'
                'background:transparent;color:var(--muted);cursor:pointer;white-space:nowrap}'
                '.pbtn:hover{color:var(--text);border-color:var(--hairline)}'
                '.pacts .pbtn{margin-left:0}'
                '.pbtn.psw{padding:3px 5px;display:inline-flex;align-items:center}'
                '.swatch{display:block;width:11px;height:11px;border-radius:3px;'
                'border:1px solid var(--hairline);box-shadow:0 0 0 1px rgba(0,0,0,.4)}'
                # 页内小弹层（色板 / 改名）：跟着按钮走，点外面自动关
                '.pop{position:fixed;z-index:60;background:var(--surface);'
                'border:1px solid var(--hairline);border-radius:10px;'
                'padding:10px 11px;box-shadow:var(--shadow);min-width:190px}'
                '.popttl{font-size:12px;color:var(--muted);margin-bottom:8px}'
                '.swrow{display:grid;grid-template-columns:repeat(5,1fr);gap:6px}'
                '.sw2{width:100%;height:22px;border-radius:6px;padding:0;cursor:pointer;'
                'border:1px solid rgba(0,0,0,.4)}'
                '.sw2.on{outline:2px solid var(--link);outline-offset:1px}'
                '.popfoot{display:flex;justify-content:flex-end;margin-top:9px}'
                '.popin{width:100%;box-sizing:border-box;background:var(--elev);'
                'border:1px solid var(--border);color:var(--text);border-radius:6px;'
                'padding:6px 8px;font-size:13px;font-family:inherit}'
                # 全屏浮层里聊天上方的头像竖列：不说话是灰的，说话才亮 + 绿圈
                '#fspeers{display:none}'
                '#wbox:fullscreen #fspeers,#wbox:-webkit-full-screen #fspeers{'
                'display:flex;flex-direction:column;align-items:flex-start;'
                'align-self:flex-start;gap:6px;margin-bottom:8px}'
                # 不说话时只是「暗」，不要真抽成灰的——彩色头像暗下去才有
                # 「人在这儿但没出声」的感觉，灰掉就变成另一个人了
                '#fspeers .fsp{width:34px;height:34px;border-radius:50%;'
                'object-fit:cover;background:var(--elev);opacity:.5;'
                'transition:opacity .15s,box-shadow .15s;'
                'display:flex;align-items:center;justify-content:center;'
                'font-size:13px;font-weight:600;color:var(--muted)}'
                '#fspeers .fsp.on{opacity:1;box-shadow:0 0 0 2px var(--ok)}'
                # 输入栏在记录上方：上面留一点、下面贴住记录区
                # 非全屏时输入栏**常驻**（用户要求）：不再随「收起」缩掉，
                # 想打字直接点，省得每次都先按一次回车。
                # 全屏里收起的那套规则见下面 .nocode / .typing 那组。
                '#chatrow{margin:0 0 6px}'
                # 输入框的基础样式（非全屏）：全屏时由下面的 #wbox:fullscreen
                # 规则换成带 --hairline 描边的主题色；写在 inline 里会覆盖掉那些规则。
                '#chatin{background:var(--elev);border:1px solid var(--border);'
                'color:var(--text);border-radius:8px;padding:7px 9px;font-size:13px}'
                '#chatin::placeholder{color:var(--muted)}'
                # 聊天记录区：滚动条整个藏掉。消息一多它就是一整条灰杠压在画面上，
                # 全屏看片时特别碍眼；滚轮/拖动照样能滚，只是不画出来。
                # 注意用 standard 写法（scrollbar-width:none）——它和 ::-webkit-scrollbar
                # 同时存在时，Chrome 会优先用 standard，::-webkit 那套直接失效。
                '#chatlog{max-height:clamp(96px,15vh,210px);overflow:auto;'
                'font-size:13px;line-height:1.55;overflow-wrap:anywhere;'
                'scrollbar-width:none;-ms-overflow-style:none}'
                '#chatlog::-webkit-scrollbar{width:0;height:0;display:none}'
                # 全屏时控制条会自己淡出，鼠标一动再出来
                '#wctl{transition:opacity .22s ease}'
                '#wctl.hide{opacity:0;pointer-events:none}'
                '#wbox.idle{cursor:none}'
                # 在线人数前的绿点：匀速呼吸闪烁，一眼看出房间是活的
                '.wdot{display:inline-block;width:10px;height:10px;border-radius:50%;'
                'background:var(--ok);margin-right:8px;vertical-align:middle;'
                'animation:wdotblink 1.4s ease-in-out infinite}'
                '@keyframes wdotblink{0%,100%{opacity:1}50%{opacity:.35}}'
                '#track{position:relative;height:8px;border-radius:4px;'
                'background:var(--track);margin-top:12px;cursor:pointer;touch-action:none}'
                '#fill{position:absolute;left:0;top:0;bottom:0;border-radius:4px;'
                'background:var(--link);width:0}'
                '#gate{position:absolute;inset:0;background:rgba(10,12,16,.92);display:flex;'
                'flex-direction:column;align-items:center;justify-content:center;gap:14px;'
                'text-align:center;padding:24px;overflow:auto}'
                # 压在视频画面上的文字永远用浅色（--on-media）：浅色主题的正文是
                # 深色，放在 gate / 黑色控制条渐变上会看不见。
                '#wctl,#gate{color:var(--on-media)}'
                '#wctl #clock,#wctl .mono,#wctl .muted,#wctl #role,#wctl #who,'
                '#wctl .ptip{color:var(--on-media)}'
                '#wctl .btn.ghost{color:var(--on-media);'
                'border-color:rgba(247,250,255,.28)}'
                '#wctl .btn.ghost:hover{color:#fff;border-color:#fff}'
                # 视频上的进度条轨道固定为浅色，深色主题的 --track 在黑渐变上会消失
                '#wctl #track{background:rgba(247,250,255,.22)}'
                '#gate .sub,#gate .muted{color:var(--on-media);opacity:.85}'
                # 片头 3-2-1：盖在画面上，只显示数字，不挡点击（pointer-events:none）
                '#cd{position:absolute;inset:0;display:none;align-items:center;'
                'justify-content:center;z-index:6;pointer-events:none;'
                'font:700 min(26vh,200px)/1 var(--sans);'
                'color:#fff;text-shadow:0 6px 30px rgba(0,0,0,.85)}'
                # 还没进房间时控制条全是 0:00、暂停也按不动，小屏上还会压住「加入一起看」
                '#wbox.prejoin #wctl{display:none}'
                # 全屏铺的是「画面 + 控制条」这一整块，不是单给 <video>：
                # 只全屏 video 的话，暂停/进度条全被挡在外面，看片时没法停。
                # 控制条叠在画面下沿（半透明渐变压底），不单独占一条黑边。
                # 尺寸用 height:100%（相对全屏元素=整个屏幕）而不用 100vh：
                # 个别浏览器/驱动上 100vh 和实际视口对不上，出现过全屏白屏；
                # 视频不用 object-fit，靠 width/height 自动约束保持比例，绕开
                # 「全屏 + object-fit」在部分驱动上的合成白屏问题。
                '#wbox:fullscreen,#wbox:-webkit-full-screen{background:#000;'
                'display:flex;align-items:center;justify-content:center;'
                'height:100%;width:100%;overflow:hidden;position:relative}'
                '#wbox:fullscreen #vcard,'
                '#wbox:-webkit-full-screen #vcard{margin:0;border-radius:0;'
                'border:none;box-shadow:none;'
                'height:100%;overflow:hidden;position:relative;background:#000;'
                'display:flex;align-items:center;justify-content:center;'
                'min-width:0;flex:1 1 auto}'
                '#wbox:fullscreen .wv,#wbox:-webkit-full-screen .wv{'
                'max-width:100%;max-height:100%;width:auto;height:100%;'
                'object-fit:contain}'
                '#wbox:fullscreen #wctl,#wbox:-webkit-full-screen #wctl{'
                'position:absolute;left:0;right:0;bottom:0;margin:0;border-radius:0;'
                'border:none;box-shadow:none;'
                'background:linear-gradient(transparent,rgba(0,0,0,.78))}'
                '#wbox:fullscreen #wctl .body,#wbox:-webkit-full-screen #wctl .body{'
                'padding:12px 18px 16px}'
                # 全屏下屏幕大，12.5px 的字太小，按钮和进度条都放大一档
                '#wbox:fullscreen #pp,#wbox:fullscreen #fs,#wbox:fullscreen #clock{font-size:14px}'
                '#wbox:fullscreen #track{height:10px;margin-top:10px}'
                '#wbox:fullscreen #who,#wbox:fullscreen #role{font-size:13px}'
                '#wbox:fullscreen #sync,#wbox:fullscreen #rn{font-size:13px}'
                # 三栏：视频信息 | 画面 | 选集，画面居中吃满中间剩下的宽度；
                # 窗口太窄（手机 / 小窗）时两栏自动掉到画面下方
                '#wmain{display:flex;gap:10px;align-items:flex-start}'
                '#wcol{order:1;flex:1 1 auto;min-width:0}'
                # 左侧一列装「视频信息」和「在线观众」两张独立卡片，
                # 右侧一列装「选集」和「语音」——各自成块，不再塞进同一个 body
                '#lside{order:0;flex:0 0 clamp(150px,13vw,320px);'
                'display:flex;flex-direction:column;max-height:calc(100vh - 56px);'
                'overflow:auto}'
                '#rside{order:2;flex:0 0 clamp(150px,13vw,320px);'
                'display:flex;flex-direction:column;max-height:calc(100vh - 56px);'
                'overflow:auto}'
                '#lside>.card,#rside>.card{margin-bottom:10px;flex:0 0 auto}'
                '#lside>.card:last-child,#rside>.card:last-child{margin-bottom:0}'
                '@media (max-width:1240px){'
                '#wmain{flex-wrap:wrap}'
                '#wcol{order:1;flex:1 1 100%}'
                '#lside{order:2;max-height:none}'
                '#rside{order:3;max-height:none}'
                # 掉到下方时左右两列仍按 1:1 分，别一宽一窄
                '#lside,#rside{flex:1 1 0;min-width:min(100%,280px)}}'
                '#minfo .krow{display:flex;justify-content:space-between;gap:10px;'
                'font-size:13px;line-height:1.7;overflow-wrap:anywhere}'
                '#minfo .krow .k{color:var(--muted);flex:0 0 auto}'
                # 栏够宽（≥~240px）就一排放两集，窄了就自动退回一列
                '#epbox{display:grid;gap:4px;'
                'grid-template-columns:repeat(auto-fill,minmax(108px,1fr))}'
                # 语音卡片（独立板块，右侧选集下面）
                '.vrow{display:flex;align-items:center;gap:8px;margin-top:7px;'
                'font-size:12.5px;color:var(--muted)}'
                '.vrow span{flex:0 0 auto;min-width:44px}'
                '.vrow input[type=range]{flex:1 1 auto;min-width:0;accent-color:var(--link)}'
                '.vrow .vpct{flex:0 0 auto;min-width:34px;text-align:right;font-size:11px;'
                'color:var(--muted);font-variant-numeric:tabular-nums}'
                '#vjoin.on{background:var(--err-bg);color:var(--err);'
                'border-color:var(--err-line)}'
                '#eplist .ep{display:flex;gap:8px;padding:7px 9px;border-radius:8px;'
                'cursor:pointer;font-size:13px;line-height:1.35;overflow-wrap:anywhere;'
                'min-width:0}'
                '#eplist .ep:hover{background:var(--hover)}'
                '#eplist .ep.on{background:var(--wash);color:var(--link)}'
                '#eplist .epn{flex:0 0 auto;color:var(--muted);font-variant-numeric:tabular-nums}'
                '#eplist .ep.on .epn{color:var(--link)}'
                'video::cue{background:transparent;color:#fff;'
                'font-family:"KaiTi","楷体","STKaiti","Kaiti SC",serif;'
                'text-shadow:0 0 3px #000,0 0 2px #000,1px 1px 2px #000}'
                # 全屏时聊天浮在左下角、进度条上方：整块透明，只靠文字描边保证可读，
                # 不压画面；点「收起」缩成一个「聊天」小按钮
                '#wbox:fullscreen #chatcard,#wbox:-webkit-full-screen #chatcard{'
                'position:absolute;left:16px;right:auto;bottom:144px;'
                'width:min(340px,calc(100% - 32px));'
                'max-height:52vh;display:flex;flex-direction:column;overflow:hidden;'
                'background:transparent;border:none;box-shadow:none}'
                # 左右留 2px：输入框贴着卡片边缘时，overflow:hidden 会裁掉
                # 左边框那 1px（表现就是「最左边缺一点」）。
                '#wbox:fullscreen #chatcard .body,'
                '#wbox:-webkit-full-screen #chatcard .body{display:flex;'
                'flex-direction:column;min-height:0;padding:0 2px 4px;'
                'background:transparent}'
                '#wbox:fullscreen #chatlog,#wbox:-webkit-full-screen #chatlog{'
                'max-height:none;flex:1 1 auto;min-height:0;color:#fff;'
                'text-shadow:0 0 5px #000,0 0 2px #000,0 1px 3px rgba(0,0,0,.95)}'
                # 全屏是浮层：消息在上、输入栏贴在最下面（跟非全屏相反），
                # 消息本身也是从旧到新往下排。用 order 摆，DOM 只留一份。
                '#wbox:fullscreen #chathead,#wbox:-webkit-full-screen #chathead{'
                'order:1;justify-content:flex-start;gap:8px;margin-bottom:4px}'
                '#wbox:fullscreen #chatlog,#wbox:-webkit-full-screen #chatlog{order:2}'
                '#wbox:fullscreen #chatrow,#wbox:-webkit-full-screen #chatrow{'
                'order:3;margin:6px 0 0}'
                # 昵称色不再统一成天蓝：每个人自己挑（默认白），颜色跟着消息走，
                # 所以这里没有 `.cname{color:…}` 的全屏覆盖规则了。
                '#wbox:fullscreen #chatlog .cav,'
                '#wbox:-webkit-full-screen #chatlog .cav{'
                'box-shadow:0 0 0 1px rgba(255,255,255,.25)}'
                '#wbox:fullscreen #chathead,#wbox:-webkit-full-screen #chathead{'
                'justify-content:flex-start;gap:8px;margin-bottom:4px}'
                '#wbox:fullscreen #chatlabel,'
                '#wbox:-webkit-full-screen #chatlabel{color:var(--text);text-shadow:0 0 5px #000}'
                '#wbox:fullscreen #chatmin,#wbox:-webkit-full-screen #chatmin{'
                'display:inline-block;font-size:12px;padding:3px 10px;'
                'background:rgba(0,0,0,.42)}'
                # 全屏输入框保持主题的 --elev：浅色主题是浅粉米底 + 深字，
                # 不是纯黑；边框加一档到 --hairline，压在视频上才看得出轮廓。
                '#wbox:fullscreen #chatin,#wbox:-webkit-full-screen #chatin{'
                'background:var(--elev);border-color:var(--hairline);'
                'color:var(--text)}'
                # 收起状态：整块只剩那个按钮
                '#wbox:fullscreen #chatcard.mini,'
                '#wbox:-webkit-full-screen #chatcard.mini{width:auto;max-height:none}'
                # 控制条淡出时，聊天输入框/发送/收起一起藏（日志留着）。
                # 用 visibility 而不是 display：**占位必须留着**——整块卡片是
                # bottom 固定、高度随内容长的，一 display:none 高度就矮一截，
                # 卡片底板不动，聊天文字自己往上跳（用户反馈的「文字会上调」）。
                '#wbox:fullscreen #chatcard.hide #chatrow,'
                '#wbox:fullscreen #chatcard.hide #chathead,'
                '#wbox:-webkit-full-screen #chatcard.hide #chatrow,'
                '#wbox:-webkit-full-screen #chatcard.hide #chathead{visibility:hidden}'
                # 全屏收起输入栏（nocode）：同样只隐身、不挪位置。
                '#wbox:fullscreen #chatcard.nocode #chatrow,'
                '#wbox:-webkit-full-screen #chatcard.nocode #chatrow{visibility:hidden}'
                # 正在打字（.typing）：不管是不是空闲淡出态，输入栏那一行都要看得见；
                # 「聊天」标题和「收起」按钮仍然按 .hide 隐身，画面保持干净。
                '#wbox:fullscreen #chatcard.typing #chatrow,'
                '#wbox:-webkit-full-screen #chatcard.typing #chatrow{visibility:visible}'
                '#wbox:fullscreen #chatcard.mini #chatlog,'
                '#wbox:fullscreen #chatcard.mini #chatrow,'
                '#wbox:fullscreen #chatcard.mini #chatlabel,'
                '#wbox:-webkit-full-screen #chatcard.mini #chatlog,'
                '#wbox:-webkit-full-screen #chatcard.mini #chatrow,'
                '#wbox:-webkit-full-screen #chatcard.mini #chatlabel{display:none}'
                # 手机：画面就那么高，按钮和说明缩一档，别把 16:9 挤没。
                # 必须放在整段 CSS 最末尾，才盖得住上面那几条更「重」的全屏选择器
                '@media (max-width:560px),(max-height:560px){'
                '#gate{gap:10px;padding:14px}'
                '#wctl .body,#wbox:fullscreen #wctl .body,'
                '#wbox:-webkit-full-screen #wctl .body{padding:8px 12px 10px}'
                '#wctl .note,#wctl .ptip{display:none}'
                '#chatcard .body{padding:8px 10px}'
                '#wbox:fullscreen #pp,#wbox:fullscreen #fs,#wbox:fullscreen #clock{font-size:13px}'
                '#wbox:fullscreen #who,#wbox:fullscreen #role{font-size:12px}'
                '}'
                '</style>')
        label = room.label          # 填了自定义片名就是片名，否则是文件名
        gate_note = ('共 %d 集 · 从第 1 集开始，房主可以随时换集' % len(eps)) if multi else '邀请你一起看，进度跟着房主走'
        # 右侧选集面板：单集房间也显示（和左侧信息面板对称，宽都是 236px）
        aside = ('<aside id="eplist" class="card"><div class="body" style="padding:12px">'
                 '<div class="muted" style="font-size:12.5px;margin-bottom:8px">'
                 + ('共 %d 集' % len(eps)) + '</div>'
                 '<div id="epbox"><div class="muted" style="font-size:12.5px">'
                 '加入房间后显示剧集</div></div></div></aside>')
        # 语音：独立成块，排在右侧选集卡片下面
        voice_aside = ('<aside id="voicecard" class="card"><div class="body" '
                       'style="padding:12px">'
                       '<div class="row" style="justify-content:space-between">'
                       '<span class="muted" style="font-size:12.5px">语音</span>'
                       '<button class="btn" id="vjoin" onclick="WR_vjoin()"'
                       ' style="font-size:12px;padding:4px 12px">加入</button></div>'
                       '<div id="vpanel" style="display:none">'
                       # 麦克风默认拉在最左：进房只是听，要说话自己往右拉
                       # （拉到 0 就是真静音，不是调小）
                       # 拉条旁边挂百分比：麦克风最大是 200（不是 100），
                       # 不写数字的话别人会以为拉满是"满音量"
                       '<div class="vrow"><span>麦克风</span>'
                       '<input type="range" id="vmic" min="0" max="200" value="0">'
                       '<span class="vpct" id="vmicpct">0%</span></div>'
                       '<div class="vrow"><span>扬声器</span>'
                       '<input type="range" id="vmix" min="0" max="100" value="100">'
                       '<span class="vpct" id="vmixpct">100%</span></div>'
                       '<div id="vper"></div>'
                       '<div class="muted" id="vhint" style="font-size:11.5px;margin-top:6px;'
                       'line-height:1.5">戴耳机最好；双方都外放会听到回声</div>'
                       '</div></div></aside>')
        # 左侧信息面板：和右侧选集列表同宽（236px），视觉对称
        minfo_aside = ('<aside id="minfo" class="card"><div class="body" style="padding:12px">'
                       '<div class="muted" style="font-size:12.5px;margin-bottom:8px">视频信息</div>'
                       '<div id="minfobox"><div class="muted" style="font-size:12.5px">'
                       '加入房间后显示</div></div></div></aside>')
        # 在线观众：独立成块（用户要求不和视频信息挤在一起）
        peercard_aside = ('<aside id="peercard" class="card"><div class="body" '
                          'style="padding:12px">'
                          '<div class="muted" style="font-size:12.5px;margin-bottom:8px">'
                          '在线观众</div>'
                          '<div id="peers"><div class="muted" style="font-size:12.5px">'
                          '加入房间后显示</div></div></div></aside>')
        body = head + (
            '<div id="wtitle">《' + html.escape(label) + '》</div>'
            '<div id="wmain"><div id="lside">' + minfo_aside + peercard_aside + '</div><div id="wcol">'
            '<div id="wbox" class="prejoin">'
            '<div class="card" id="vcard" style="overflow:hidden;position:relative;'
            'margin-bottom:0;border-radius:0;background:#000">'
            '<video id="v" class="wv" playsinline preload="auto"></video>'
            '<div id="cd"></div>'
            '<div id="gate">'
            # 片名上面已经单独占一行了，这里不再重复一遍（手机上尤其占地方）
            '<div class="sub" id="wait" style="margin:0">' + html.escape(gate_note) + '</div>'
            '<button class="btn" id="join" onclick="WR_enter()">加入一起看</button>'
            '<div class="muted" style="font-size:12px;max-width:340px;line-height:1.6">'
            '暂停谁都能按，会一起停；拖动进度只有房主能做</div>'
            '</div>'
            # 控制条放进画面卡片里（绝对定位贴底），这样画面能用满整屏高度
            '<div class="card" id="wctl"><div class="body">'
            '<div class="row">'
            '<button class="btn" id="pp" onclick="WR_toggle()" disabled>暂停</button>'
            '<button class="btn ghost" id="bk" onclick="WR_step(-1)" title="后退"'
            ' style="font-size:12.5px;padding:4px 8px">« <span id="bksec">5</span>s</button>'
            '<button class="btn ghost" id="fw" onclick="WR_step(1)" title="前进"'
            ' style="font-size:12.5px;padding:4px 8px"><span id="fwsec">5</span>s »</button>'
            '<span class="mono" id="clock">0:00 / 0:00</span>'
            '<button class="btn" id="fs" onclick="WR_full()"'
            ' style="margin-left:auto">全屏</button>'
            '</div>'
            '<div id="track"><div id="fill"></div></div>'
            '<div class="row" style="margin-top:8px">'
            '<span class="muted" id="role" style="font-size:12.5px">连接中…</span>'
            '<button class="btn ghost" id="sync" onclick="WR_sync()"'
            ' style="font-size:12.5px;padding:4px 8px;display:none;margin-left:auto">同步</button>'
            '</div>'
            '<div class="row" style="margin-top:6px;align-items:center">'
            '<div class="muted" id="who" style="font-size:12.5px">正在连接房间…</div>'
            '</div>'
            '<div id="hint" class="note" style="display:none;margin-top:8px"></div>'
            '<div class="ptip" style="margin-top:6px;font-size:11.5px;color:var(--muted)">'
            '为避免视频播放异常，电脑请用 Chrome / 夸克播放，手机请用 Chrome / 夸克播放，'
            'iOS 直接用 Safari 即可。</div>'
            '</div></div></div>'
            # 聊天区：视频正下方（视频尺寸不因此改变）；全屏时由 CSS 挪到左下角浮层
            '<div class="card" id="chatcard"><div class="body">'
            # 全屏时聊天上方的头像竖列（非全屏不显示，那边看左侧观众列表）
            '<div id="fspeers"></div>'
            '<div class="row" id="chathead">'
            '<span class="muted" id="chatlabel" style="font-size:12px">聊天</span>'
            '<button class="btn ghost" id="chatmin" onclick="WR_chatmin()"'
            # 同理：点「收起」不该先失焦（否则这一行先隐身，点击又一次落空）
            ' onmousedown="event.preventDefault()">收起</button>'
            '</div>'
            # 输入栏固定在记录**上方**：消息再多、聚焦与否位置都不变，
            # 聊天记录不会因为「按下回车」被挤走
            '<div class="row" id="chatrow">'
            '<input id="chatin" placeholder="说点什么…"'
            ' maxlength="300" autocomplete="off"'
            ' title="按一下回车就能直接打字，打完再按一次回车发送；没打字再按一次就收起"'
            # 背景/边框/文字色都放 CSS：#chatin 的规则和全屏覆盖要走同一份，
            # 写在 inline 里会压过 #wbox:fullscreen #chatin 的主题色 + 描边样式。
            ' style="flex:1;min-width:0;border-radius:8px;padding:7px 9px;font-size:13px"'
            " onkeydown=\"if(event.key==='Enter'){event.preventDefault();WR_chat();}\">"
            '<button class="btn" id="chatsend" onclick="WR_chat()" '
            # 按下时不抢焦点：全屏空闲态下输入栏一行是靠 .typing 显形的，
            # 一点按钮就先失焦 → 那一行立刻隐身 → 按钮从鼠标底下消失，click 根本发不出来
            'onmousedown="event.preventDefault()" '
            'style="padding:7px 14px">发送</button>'
            '</div>'
            # 记录区：新消息插到最上面（从新往旧），最新一条永远紧贴输入栏
            '<div id="chatlog"></div>'
            '</div></div>'
            '</div></div><div id="rside">' + aside + voice_aside + '</div></div>' + hls_tag +
            '<script>window.WR=' + consts + ';</script>'
            '<script>' + WATCH_JS + '</script>'
        )
        self._send(200, page("一起看 · " + label, body,
                             self.app.cfg.get("owner_name") or "",
                             palette=self.app.theme_party,
                             bg_url=self.app.background_for("party")[0]).encode())

    # -- 在线播放（HLS）
    def _play_page(self, target, code, scope="share"):
        if target.suffix.lower() not in VIDEO_EXT:
            self._error(400, "这个文件不是视频，无法在线播放。")
            return
        qs = parse_qs(urlsplit(self.path).query)

        def _qint(name):
            try:
                return int((qs.get(name) or [""])[0])
            except (TypeError, ValueError):
                return None

        audio_sel = _qint("audio")
        sub_sel = _qint("sub")
        # 每次加载页面都生成新的随机 tag：切换音轨/关页面时只摘自己的，
        # 不会把「同一组合、别人也在看」的会话一起停掉。不沿用 URL 里的 c——
        # 刷新时旧页面 pagehide 的 bye 可能晚于新页面到达，同 tag 会把新会话误停。
        client_tag = secrets.token_hex(8)
        ok, entry = self.app.auth(code)
        if not ok and code and (
                self.app.tokens.lease_valid(code, self.app.hls_key(target))
                # 直连模式（mp4/webm）走的是 file 租约：一次性口令扣过后刷新
                # 播放页也要能重连，否则会 403「链接无效」
                or self.app.tokens.lease_valid(code, ("file", str(target)))):
            # 一次性口令已经扣过，但同一部片子的播放会话还在：允许刷新/重连
            ok = True
            entry = {"code": code, "scopes": [], "uses": 0, "expires": 0,
                     "noplay": None}
        if not ok:
            self._error(403, "链接无效或已失效。请向分享者索取新的链接。")
            return
        if not self.app.allowed_play(entry, scope):
            self._error(403, "分享者关闭了这条链接的在线播放，可以下载后用本地播放器看。")
            return
        # 浏览器原生就能放的 mp4/webm（容器对、音频不用转）：不占转码名额、不起
        # ffmpeg，直接给原文件地址，但页面仍是这个播放页（带视频信息/选集），
        # 这样「谁在看、看到哪」能靠页面脚本精确上报。选了音轨/字幕参数时必须
        # 走 HLS，否则切不了轨。
        _direct = (audio_sel is None and sub_sel is None
                   and not self.app._needs_hls_for(
                       target, self.headers.get("User-Agent") or "", deep=True))
        sid = ""
        if _direct:
            src = self._watch_src_for(target, scope, code)
            if not src:
                self._error(404, "这个文件无法直接播放。")
                return
            # np=1：告诉文件服务「这是播放页里的 <video>，进度由页面上报，别重复记直连」
            src += ("&" if "?" in src else "?") + "np=1"
        else:
            ok, msg, consumed = self.app.begin_hls(code, target)
            if not ok:
                self._error(403, msg)
                return
            sid, err = self.app.start_hls(target, code,
                                          audio_index=audio_sel,
                                          sub_index=sub_sel,
                                          client_tag=client_tag)
            if not sid:
                if consumed:
                    self.app.tokens.refund(code)
                if code:
                    self.app.tokens.release(code, self.app.hls_key(target))
                body = ('<div class="card"><div class="empty"><b>无法在线播放</b>'
                        f'{html.escape(err)}</div></div>')
                self._send(500, page("播放 · " + target.name, body,
                                     palette=self.app.theme_share,
                                     bg_url=self.app.background_for("share")[0]).encode())
                return
            src = "/hls/%s/index.m3u8" % sid
            if code:
                src += "?k=" + quote(code)
        _tracks = self.app._probe_tracks(target) or {}
        _audios = _tracks.get("audio") or []
        _subs = [t for t in (_tracks.get("subs") or []) if t.get("text")]
        _pp = self.app._probe(target)
        if audio_sel is not None:
            _pp = self.app._probe_for_audio(target, audio_sel) or _pp
        # 字幕状态按「这次选的」判：
        #   sub_sel = None → 自动挑一条（老行为）
        #   sub_sel = -1   → 明确关闭
        #   sub_sel >= 0   → 指定那条；不是文本轨就别挂 track
        if sub_sel == -1:
            _has_sub = False
        elif sub_sel is not None:
            _has_sub = any(int(t.get("index", -1)) == sub_sel and t.get("text")
                           for t in (_tracks.get("subs") or []))
        else:
            _has_sub = bool(_pp and _pp.get("sub_text"))
        # 图形字幕（PGS / VobSub）是图片，抽不成文字。判成「有字幕」只会让前端
        # 挂个空 <track> 空转 30 秒，不如直接不挂，并说清楚为什么没字幕。
        # 直连模式不放外挂字幕（原文件里没有单独的 vtt），也不显示切轨下拉。
        _sub_note = ''
        if _direct:
            _has_sub = False
        elif sub_sel is not None and sub_sel >= 0 and not _has_sub:
            _sub_note = ('<div class="note" style="margin-top:6px">'
                         '这条字幕是图片格式（PGS / VobSub），在线播放转不成文字；'
                         '要字幕请下载后用本地播放器看。</div>')
        elif (sub_sel is None and _pp and _pp.get("sub_index") is not None
              and not _has_sub):
            _sub_note = ('<div class="note" style="margin-top:6px">'
                         '本片字幕是图片格式（PGS / VobSub），在线播放转不成文字；'
                         '要字幕请下载后用本地播放器看。</div>')
        # 视频信息 + 选集：对齐「一起看」页——左侧信息面板、右侧选集栏、
        # 画面吃满窗口，只是没有聊天、进度同步这些房间功能。
        info = self.app._media_info(
            collections.namedtuple("_Mi", "src duration")(str(target), 0.0),
            audio_index=audio_sel)
        eps = []
        try:
            for _p in self.app.folder_playlist(target.parent):
                _u = self._watch_src_for(_p, scope, code)
                if _u:
                    eps.append((_p, _u))
        except Exception:
            eps = []
        if not eps:
            # 极端情况（folder_playlist 把当前文件也过滤掉了）：至少列当前这一集
            _u = self._watch_src_for(target, scope, code)
            if _u:
                eps = [(target, _u)]

        def _fmt_dur(sec):
            sec = max(0, int(sec or 0))
            h, m, s = sec // 3600, sec % 3600 // 60, sec % 60
            return ("%d:%02d:%02d" % (h, m, s)) if h else ("%d:%02d" % (m, s))

        # 顺序按用户定的：分辨率 → 帧率 → 色彩 → 码率 → 编码 → 声道 → 时长，
        # 音轨 / 字幕下拉紧跟在后面（见 _trk_html）。
        _rows = []
        if info.get("w") and info.get("h"):
            _rows.append(("分辨率", "%d×%d" % (info["w"], info["h"])))
        if info.get("fps"):
            _rows.append(("帧率", "%s fps" % ("%g" % info["fps"])))
        if info.get("color"):
            _rows.append(("色彩", info["color"]))
        if info.get("br"):
            _rows.append(("码率", "%s Mbps" % ("%g" % info["br"])))
        if info.get("codec"):
            _rows.append(("编码", info["codec"]))
        if info.get("ch"):
            _rows.append(("声道", info["ch"]))
        if info.get("dur"):
            _rows.append(("时长", _fmt_dur(info["dur"])))
        # 音轨 / 字幕选择：只有「多于一条」时才出现，不占地方。
        # 值用源的全局 stream index（和 start_hls 同一套口径）；空 = 自动。
        _trk_parts = []
        if not _direct and len(_audios) > 1:
            _a_opts = []
            for t in _audios:
                _sel = (' selected' if audio_sel is not None
                        and int(t.get("index", -1)) == audio_sel else '')
                _a_opts.append('<option value="%d"%s>%s</option>'
                               % (int(t["index"]), _sel,
                                  html.escape(_track_label(t))))
            _trk_parts.append(
                '<label class="trkrow"><span>音轨</span><select id="asel" '
                'onchange="chgTrk()"><option value="">自动（第一条）</option>%s'
                '</select></label>' % ''.join(_a_opts))
        if not _direct and _subs:
            _s_opts = []
            for t in _subs:
                _sel = (' selected' if sub_sel is not None
                        and int(t.get("index", -1)) == sub_sel else '')
                _s_opts.append('<option value="%d"%s>%s</option>'
                               % (int(t["index"]), _sel,
                                  html.escape(_track_label(t))))
            _s_opts.append('<option value="-1"%s>关闭字幕</option>'
                           % (' selected' if sub_sel == -1 else ''))
            _trk_parts.append(
                '<label class="trkrow"><span>字幕</span><select id="ssel" '
                'onchange="chgTrk()"><option value="">自动</option>%s'
                '</select></label>' % ''.join(_s_opts))
        _trk_html = ('<div class="trkbox">' + ''.join(_trk_parts) + '</div>'
                     if _trk_parts else '')
        _minfo_html = (
            '<aside id="minfo" class="card"><div class="body" style="padding:12px">'
            '<div class="muted" style="font-size:12.5px;margin-bottom:8px">视频信息</div>'
            + ''.join('<div class="krow"><span class="k">%s</span><span>%s</span></div>'
                      % (html.escape(k), html.escape(str(v))) for k, v in _rows)
            + _trk_html
            + '</div></aside>')
        # 选集栏始终显示（哪怕只有一集）：左右对称，画面才居中；不显示的话
        # 三栏 flex 里右边少一块，画面会往右挤、看起来是歪的。
        _items = []
        for _i, (_p, _u) in enumerate(eps):
            _on = ' on' if os.path.normcase(str(_p)) == os.path.normcase(str(target)) else ''
            _href = _u + (("&" if "?" in _u else "?") + "play=1")
            _items.append(
                '<a class="ep%s" href="%s"><span class="epn">%02d</span>'
                '<span title="%s">%s</span></a>'
                % (_on, html.escape(_href), _i + 1,
                   html.escape(_p.name), html.escape(_p.name)))
        _eplist_html = (
            '<aside id="eplist" class="card"><div class="body" style="padding:12px">'
            '<div class="muted" style="font-size:12.5px;margin-bottom:8px">'
            '共 %d 集</div><div id="epbox">' % len(eps)
            + ''.join(_items) + '</div></div></aside>')
        # 播放页以前什么错都不报：会话被清掉、转码失败、设备解不了编码，
        # 表现统一是「一直转圈 + 加载中」，人只能猜。这里给一条看得懂的话，
        # 并把「加载中」在真的开播后换成「正在播放」。
        _name_js = json.dumps(target.name, ensure_ascii=False).replace("</", "<\\/")
        _player_js = (
            '(function(){'
            'var v=document.getElementById("v"),url=' + json.dumps(src) + ','
            'nm=' + _name_js + ';'
            'var stat=document.getElementById("pstat"),err=document.getElementById("perr");'
            'function say(m){if(!err)return;err.textContent=m;err.style.display="block";}'
            'v.addEventListener("playing",function(){'
            ' if(stat)stat.textContent=nm+" · 正在播放";'
            ' if(err)err.style.display="none";'
            '});'
            'var H=window.Hls;'
            'var BAD="这台设备解不了这个视频的编码（HEVC / HDR 最常见）：'
            '换 Chrome 或手机浏览器，或用「视频转码工具」转成 H.264 再看。";'
            'if(H&&H.isSupported()){'
            ' var h=new H({enableWorker:false,maxBufferLength:60,backBufferLength:30});'
            ' h.on(H.Events.ERROR,function(e,d){'
            '  if(!d||!d.fatal)return;'
            '  if(d.type==="networkError"){'
            '   fetch(url).then(function(r){'
            '    if(r.status===404)say("播放会话已经结束（或这一段还没转好）：'
            '回到目录页重新点「播放」就行。");'
            '    else say("转码失败：多半是内存 / 显卡不够，或源文件读不了；'
            '详情见控制器的日志 zerolfs.log。");'
            '   }).catch(function(){say("网络断了：检查连接后刷新页面。");});'
            '   return;'
            '  }'
            '  say(BAD);'
            ' });'
            ' h.loadSource(url);h.attachMedia(v);'
            '}else{v.src=url;}'
            'v.addEventListener("error",function(){'
            ' var e=v.error;'
            ' say((e&&e.code===4)?BAD:"视频加载失败：刷新页面重试；'
            '一直不行就换 Chrome / Edge 打开。");'
            '});'
            'if(' + ('true' if _has_sub else 'false') + '){'
            ' var su=url.replace("index.m3u8","sub.vtt");'
            ' (function waitSub(n){'
            '  fetch(su).then(function(r){'
            '   if(r.ok){'
            '    var ts=v.querySelectorAll("track");for(var i=0;i<ts.length;i++)ts[i].remove();'
            '    var t=document.createElement("track");t.kind="subtitles";t.label="中文";'
            't.srclang="zh";t.default=true;t.src=su;v.appendChild(t);'
            '    t.addEventListener("load",function(){try{t.track.mode="showing";}catch(e){}});'
            '    return;'
            '   }'
            '   if(n<40)setTimeout(function(){waitSub(n+1);},3000);'
            '  }).catch(function(){if(n<40)setTimeout(function(){waitSub(n+1);},3000);});'
            ' })(0);'
            '}'
            '})();')
        # 音轨 / 字幕切换：改地址重新打开这一页，服务端按新参数开（或复用）
        # 会话。切走前先把自己的 tag 从旧会话里摘掉，别让旧会话白占一路名额。
        _trk_js = ''
        if not _direct:
            _typ_js = json.dumps({"sid": sid, "tag": client_tag},
                                 ensure_ascii=False).replace("</", "<\\/")
            _trk_js = (
                '(function(){'
                'var T=' + _typ_js + ';'
                'var switching=false;'
                'function bye(){'
                ' try{fetch("/hls/"+T.sid+"/bye?c="+encodeURIComponent(T.tag)'
                '+"&keep=1",{keepalive:true});}catch(e){}'
                '}'
                'window.chgTrk=function(){'
                ' switching=true;bye();'
                ' var a=document.getElementById("asel"),s=document.getElementById("ssel");'
                ' var x=new URL(location.href);'
                ' if(a&&a.value!=="")x.searchParams.set("audio",a.value);'
                ' else x.searchParams.delete("audio");'
                ' if(s&&s.value!=="")x.searchParams.set("sub",s.value);'
                ' else x.searchParams.delete("sub");'
                ' location.href=x.toString();'
                '};'
                'window.addEventListener("pagehide",function(){ if(!switching) bye(); });'
                '})();')
        # 进度心跳：控制台「文件分享 · 谁在看」靠它按视频统计每个人看到哪。
        # vt 是随机页令牌（服务端映射到文件），页面关闭/播完发 bye 立即摘掉；
        # 暂停时继续上报，控制台会显示「已暂停」。
        _vt = secrets.token_urlsafe(12)
        _vid = secrets.token_hex(6)
        try:
            self.app.viewers.register_page(_vt, str(target), target.name)
        except Exception:
            pass
        _prog_consts = json.dumps({"vt": _vt, "v": _vid, "k": code or ""},
                                  ensure_ascii=False).replace("</", "<\\/")
        _prog_js = (
            '(function(){'
            'var v=document.getElementById("v");if(!v)return;'
            'var P=' + _prog_consts + ';'
            'var ended=false;'
            'function send(bye){'
            ' try{'
            '  fetch("/vp?k="+encodeURIComponent(P.k),{method:"POST",'
            '   headers:{"Content-Type":"application/json"},keepalive:!!bye,'
            '   body:JSON.stringify({vt:P.vt,v:P.v,t:v.currentTime||0,'
            '    d:(isFinite(v.duration)&&v.duration>0)?v.duration:0,'
            '    p:!!v.paused,bye:!!bye})}).catch(function(){});'
            ' }catch(e){}'
            '}'
            'setInterval(function(){if(!ended)send(false);},2000);'
            'v.addEventListener("play",function(){ended=false;send(false);});'
            'v.addEventListener("pause",function(){send(false);});'
            'v.addEventListener("ended",function(){ended=true;send(true);});'
            'window.addEventListener("pagehide",function(){ended=true;send(true);});'
            'send(false);'
            '})();')
        body = (
            '<style>'
            '.wrap{max-width:99vw;padding:10px 14px 28px}'
            '.wv{width:100%;height:auto;aspect-ratio:16/9;'
            'max-height:calc(100vh - 56px);display:block;background:#000;'
            'object-fit:contain;margin:0 auto}'
            '#wmain{display:flex;gap:10px;align-items:flex-start}'
            '#wcol{order:1;flex:1 1 auto;min-width:0}'
            '#minfo{order:0;flex:0 0 clamp(150px,13vw,320px);'
            'max-height:calc(100vh - 56px);overflow:auto}'
            '#eplist{order:2;flex:0 0 clamp(150px,13vw,320px);'
            'max-height:calc(100vh - 56px);overflow:auto}'
            '@media (max-width:1240px){'
            '#wmain{flex-wrap:wrap}'
            '#wcol{order:1;flex:1 1 100%}'
            '#minfo{order:2;max-height:none}'
            '#eplist{order:3;max-height:none}'
            '#minfo,#eplist{flex:1 1 0;min-width:min(100%,280px)}}'
            '#minfo .krow{display:flex;justify-content:space-between;gap:10px;'
            'font-size:13px;line-height:1.7;overflow-wrap:anywhere}'
            '#minfo .krow .k{color:var(--muted);flex:0 0 auto}'
            '.trkbox{margin-top:10px;padding-top:10px;border-top:1px solid var(--border)}'
            '.trkrow{display:flex;align-items:center;gap:8px;margin-top:6px;'
            'font-size:12.5px;color:var(--muted)}'
            '.trkrow span{flex:0 0 auto;min-width:34px}'
            '.trkrow select{flex:1 1 auto;min-width:0;font-size:12.5px;padding:4px 6px;'
            'background:var(--elev);color:var(--text);border:1px solid var(--border);'
            'border-radius:6px}'
            '#epbox{display:grid;gap:4px;'
            'grid-template-columns:repeat(auto-fill,minmax(108px,1fr))}'
            '#eplist .ep{display:flex;gap:8px;padding:7px 9px;border-radius:8px;'
            'cursor:pointer;font-size:13px;line-height:1.35;overflow-wrap:anywhere;'
            'min-width:0;text-decoration:none;color:inherit}'
            '#eplist .ep:hover{background:var(--hover)}'
            '#eplist .ep.on{background:var(--wash);color:var(--link)}'
            '#eplist .epn{flex:0 0 auto;color:var(--muted);font-variant-numeric:tabular-nums}'
            '#eplist .ep.on .epn{color:var(--link)}'
            'video::cue{background:transparent;color:#fff;'
            'font-family:"KaiTi","楷体","STKaiti","Kaiti SC",serif;'
            'text-shadow:0 0 3px #000,0 0 2px #000,1px 1px 2px #000}'
            '</style>'
            '<div id="wmain">'
            + _minfo_html
            + '<div id="wcol">'
            '<div class="card" style="overflow:hidden;border-radius:0;'
            'margin-bottom:0;background:#000">'
            '<video id="v" class="wv" controls autoplay playsinline></video>'
            '</div>'
            f'<div class="sub" id="pstat" style="margin:10px 0 0">'
            f'{html.escape(target.name)} · 加载中，首屏稍候</div>'
            '<div class="note" id="perr" style="display:none"></div>'
            + _sub_note
            + '<div class="note" style="margin-top:6px">'
            '为避免视频播放异常，电脑请用 Chrome / 夸克播放，手机请用 Chrome / 夸克播放，'
            'iOS 直接用 Safari 即可。</div>'
            '<div class="row" style="margin-top:14px">'
            '<a class="btn ghost" href="javascript:history.back()">返回</a></div>'
            '</div>'
            + _eplist_html
            + '</div>'
            + ('' if _direct else '<script src="/hlsjs/hls.min.js"></script>')
            + '<script>' + _player_js + _trk_js + _prog_js + '</script>')
        self._send(200, page("播放 · " + target.name, body,
                            self.app.cfg.get("owner_name") or "",
                            palette=self.app.theme_share,
                            bg_url=self.app.background_for("share")[0]).encode())

    def _serve_hlsjs(self):
        f = res_path("hls.min.js")
        try:
            data = f.read_bytes()
        except OSError:
            self._error(404, "缺少 hls.min.js，播放页无法加载。")
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/javascript; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "public, max-age=86400")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _serve_bg(self, path):
        """背景图：只认 share / party 两张，文件由控制台上传时写进 data\\bg\\。"""
        target = path[len("/bg/"):].strip("/").split("?")[0]
        if target not in ("share", "party"):
            self._error(404, "背景图不存在。")
            return
        _url, p = self.app.background_for(target)
        if not p:
            self._error(404, "背景图不存在。")
            return
        try:
            data = p.read_bytes()
        except OSError:
            self._error(404, "背景图读不了。")
            return
        ctype = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
                 ".webp": "image/webp", ".gif": "image/gif"}.get(
                     p.suffix.lower(), "application/octet-stream")
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        # 文件名带 ?v=<mtime>，换图后地址会变，可以放心长缓存
        self.send_header("Cache-Control", "public, max-age=86400")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _serve_hls(self, path, code):
        rest = path[len("/hls/"):]
        sid, _, fname = rest.partition("/")
        if fname == "bye":
            # 播放页自己发来的「这一页走了/要换音轨了」：不需要口令，
            # 只认随机 sid + 本页随机 tag；别人拿不到 tag，停不了你的会话。
            qs = parse_qs(urlsplit(self.path).query)
            tag = (qs.get("c") or [""])[0]
            keep = (qs.get("keep") or [""])[0] == "1"
            self.app.detach_hls_client(sid, tag, keep_lease=keep)
            self._send(204)
            return
        sess = self.app.get_hls(sid)
        if sess is None:
            self._error(404, "播放会话不存在或已结束，请回到页面重新点播放。")
            return
        ok = self.app.hls_allowed(sess, code)
        if not ok:
            self._error(403, "链接无效或已失效。")
            return
        if fname != "index.m3u8" and not re.fullmatch(r"(seg_?\d+\.(ts|m4s)|init\.mp4|sub\.vtt)", fname):
            self._error(404, "文件不存在。")
            return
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
                # 进程已经退出但 m3u8 还没内容：转码失败了，别让播放器空等
                if sess.proc is not None and sess.proc.poll() is not None:
                    tail = " / ".join(list(sess.err_lines)[-3:])
                    log(f"HLS 转码失败 {sess.src.name}（会话 {sess.sid[:8]}）：{tail or '无 stderr 输出'}")
                    self._error(500, "转码失败：" + (tail or "ffmpeg 没有输出原因，详情见 logs\\zerolfs.log"))
                    return
                time.sleep(0.2)
        if fname == "sub.vtt":
            # 字幕现在抽在共享缓存里（同一文件、同一起点全站一份），会话目录里
            # 通常没有这个文件；这里先换到缓存路径，再走后面的「0 字节回 404」判定。
            # 老会话目录里可能还留着 sub.vtt，那份优先用（兼容）。
            _has = False
            try:
                _has = target.stat().st_size > 0
            except OSError:
                _has = False
            if not _has:
                try:
                    _cached = self.app._sub_cache_path(
                        sess.src, float(getattr(sess, "src_start", 0.0) or 0.0),
                        getattr(sess, "sub_index", None))
                    if _cached.stat().st_size > 0:
                        target = _cached
                except (OSError, TypeError, ValueError):
                    pass
            # ffmpeg 刚建文件时是 0 字节。这时回 200 空内容，<track> 拿到的是
            # 不合法 VTT：浏览器可能直接判「加载完但没字幕」，不再重试 → 整片没字幕。
            # 回 404 让它继续重试，和分片没转好时一个待遇。
            try:
                if target.stat().st_size == 0:
                    self._error(404, "字幕还没准备好，请稍后重试。")
                    return
            except OSError:
                pass
        try:
            size = target.stat().st_size
        except OSError:
            self._error(404, "分片还没准备好，请稍后重试。")
            return
        if fname.endswith(".m3u8"):
            ctype = "application/vnd.apple.mpegurl"
        elif fname.endswith(".ts"):
            ctype = "video/mp2t"
        elif fname.endswith(".vtt"):
            ctype = "text/vtt; charset=utf-8"
        else:
            ctype = "video/mp4"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        sent = 0
        if self.command != "HEAD":
            # 流式发送：以前是 read_bytes() 整块读进内存再写。4K 的 2 秒分片能有
            # 几十 MB，几个人同时拖进度条，服务端内存就会被这些分片堆起来。
            # 按 CH（1MB）分块转发，常驻内存只占一个块。
            try:
                with open(target, "rb") as f:
                    while True:
                        chunk = f.read(1 << 20)     # 1MB 一块
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        sent += len(chunk)
            except OSError:
                # 播放器切走/网络断了：连接已不可用，不让 traceback 刷屏
                self.close_connection = True
        if fname != "index.m3u8" and sent:
            sess.note_traffic(self.app, self._client_ip(), sent)

    def _parse_range(self, total):
        """解析 Range 头：返回 (start, end) / None / False。

        - (start, end)：可用的单段范围（含端点）
        - None：没有 Range，或语法不支持（多段、乱写）→ 按整份 200 返回
        - False：合法写法但越界（start >= 文件大小）→ 按 RFC 应回 416，
          否则播放器/下载器会以为拿到的 200 就是它要的那一段
        """
        h = (self.headers.get("Range") or "").strip()
        if not h.startswith("bytes="):
            return None
        spec = h[6:].strip()
        if "," in spec:                     # 多段不支持，回退整份
            return None
        if total <= 0:                      # 空文件没有可分段
            return False
        try:
            a, _, b = spec.partition("-")
            if not a:                       # bytes=-500：最后 500 字节
                n = int(b)
                if n <= 0:
                    return False
                return (max(0, total - n), total - 1)
            start = int(a)
            if start < 0 or start >= total:
                return False
            end = int(b) if b else total - 1
            if end < start:
                return None             # 无效区间（如 bytes=5-3）：忽略 Range，回整份
            return (start, min(end, total - 1))
        except ValueError:
            return None

    def _serve_file(self, path: Path, name: str, code, entry,
                    force_download=False, thumb=False):
        try:
            st = path.stat()
        except OSError:
            self._error(404, "文件无法读取。")
            return
        if thumb and path.suffix.lower() in IMAGE_EXT:
            data = make_thumb(path)
            if data:
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "private, max-age=60")
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(data)
                return
        try:
            fh = open(path, "rb")
        except OSError:
            self._error(404, "文件无法读取。")
            return
        mime = preview_mime(path)
        inline = bool(mime) and as_bool(self.app.cfg.get("preview_inline"), True) \
            and not force_download
        disp = "inline" if inline else "attachment"
        rng = self._parse_range(st.st_size)
        if rng is False:                    # 越界：必须 416，并告知真实大小
            fh.close()
            self.send_response(416)
            self.send_header("Content-Range", "bytes */%d" % st.st_size)
            self.send_header("Content-Length", "0")
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            return
        if rng:
            start, end = rng
            length = end - start + 1
        else:
            start, length = 0, st.st_size
        key = ("file", str(path))
        if self.command == "HEAD":
            with fh:
                self._file_headers(st, mime, inline, disp, name, rng)
            return
        # 扣次数发生在发响应头之前：并发第二个请求拿不到，失败也不会先发半个 200
        ok, msg = self.app.begin_transfer(code, key)
        if not ok:
            fh.close()
            self._error(403, msg)
            return
        completed = False
        aid, sent, ok = None, 0, True
        # 直连打开的视频（没有走播放页）：按 Range/已发送字节估算「谁在看、看到哪」。
        # 播放页里的 <video> 会带 np=1，进度由页面脚本精确上报，这里不重复记。
        _track = False
        if (inline and not thumb and not force_download and self.command != "HEAD"
                and path.suffix.lower() in VIDEO_EXT):
            try:
                _np = (parse_qs(urlsplit(self.path).query).get("np") or [""])[0]
                _track = (_np != "1")
            except Exception:
                _track = True
        _v_ip, _v_name, _v_dur, _v_last = None, None, 0.0, 0.0
        try:
            with fh:
                self._file_headers(st, mime, inline, disp, name, rng)
                aid = self.app.activity.start(self._client_ip(), name, length)
                if _track:
                    try:
                        _v_ip = self._client_ip()
                        _v_name = name
                        _v_dur = self.app.watch_duration(path)
                        _v_last = time.monotonic()
                        self.app.viewers.report_direct(
                            _v_ip, str(path), _v_name,
                            (start / st.st_size) if st.st_size else 0.0,
                            _v_dur, code)
                    except Exception:
                        _track = False
                if rng:
                    fh.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = fh.read(min(256 * 1024, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    sent += len(chunk)
                    remaining -= len(chunk)
                    self.app.activity.progress(aid, sent)
                    if _track and time.monotonic() - _v_last >= 1.0:
                        _v_last = time.monotonic()
                        if not _v_dur:
                            try:
                                _v_dur = self.app.watch_duration(path)
                            except Exception:
                                _v_dur = 0.0
                        try:
                            self.app.viewers.report_direct(
                                _v_ip, str(path), _v_name,
                                ((start + sent) / st.st_size) if st.st_size else 1.0,
                                _v_dur, code)
                        except Exception:
                            _track = False
                if _track:
                    try:
                        self.app.viewers.report_direct(
                            _v_ip, str(path), _v_name,
                            ((start + sent) / st.st_size) if st.st_size else 1.0,
                            _v_dur or 0.0, code)
                    except Exception:
                        pass
                if sent < length:
                    # 文件在传输中被改小：实际字节 < 声明的 Content-Length，
                    # 连接状态已不可信，关闭它避免污染下一个请求
                    self.close_connection = True
                # 只有“一直传到文件末尾”才算这次传输完成；中途断开保留租约给续传
                completed = sent >= length and (rng is None or rng[1] >= st.st_size - 1)
        except OSError as exc:
            # 断管、连接重置、慢客户端读写超时都是 OSError 子类，统一按「没传完」记
            ok = False
            if not isinstance(exc, (BrokenPipeError, ConnectionResetError)):
                log(f"传输中断 {name}：{exc}")
        finally:
            self.app.end_transfer(code, key, completed)
            if aid is not None:
                self.app.activity.finish(aid, ok, sent=sent)

    def _file_headers(self, st, mime, inline, disp, name, rng):
        """文件/HEAD 共用的响应头；返回实际发送长度。"""
        if rng:
            start, end = rng
            length = end - start + 1
            self.send_response(206)
            self.send_header("Content-Range",
                             "bytes %d-%d/%d" % (start, end, st.st_size))
        else:
            length = st.st_size
            self.send_response(200)
        self.send_header("Content-Type", mime if inline else "application/octet-stream")
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header(
            "Content-Disposition",
            "%s; filename=\"%s\"; filename*=UTF-8''%s"
            # 引号和反斜杠也要换掉：本地 NTFS 文件名不允许这两个字符，
            # 但 SMB/网络盘上可以有，不处理会把 filename="…" 截断甚至打坏头
            % (disp, re.sub(r'[^\x20-\x7e]|["\\]', "_", name), quote(name)),
        )
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if not inline:
            self.send_header("X-Download-Options", "noopen")
        self.end_headers()
        return length


# ---------------------------------------------------------------- Natter

class Natter:
    def __init__(self, cfg, target_port):
        raw = cfg.get("natter")
        # 手改 config.json 把 natter 写成字符串/数字时，后面每一次 .get 都会炸，
        # 而 state() 每 2.5 秒被调用一次——整个控制台会跟着一起坏。
        self.cfg = raw if isinstance(raw, dict) else {}
        self.target_port = target_port
        self.proc = None
        self.lines = []
        self.outer = None
        # 拿到/丢掉公网映射端口时通知外面（zerolfs 靠它同步 IPv6 监听端口）
        self.on_outer = None
        self.error = ""
        self.started_at = 0.0
        self.peers = []
        self._active = {}      # 真实客户端 IP -> 当前活跃连接数（join +1 / leave -1）
        # 内部连接端口 -> (真实IP, 记录时间)。内核的 peer_join 带 local_port，
        # 那个端口正是本服务 accept 到的对端端口，靠它把「转发来的请求」精确对回真实 IP。
        self._port_map = {}
        self.last_stat = {}
        self.lock = threading.Lock()
        self._op_lock = threading.Lock()
        self._gen = 0        # 每次启动/停止自增，用来让上一轮的 _pump 闭嘴

    def _int_opt(self, key, default):
        try:
            return int(self.cfg.get(key) or default)
        except (TypeError, ValueError):
            log(f"config.json 的 natter.{key} 不是数字，回退 {default}")
            return default

    def _kernel(self):
        """返回 (可执行文件, 类型)：内核固定为 zerolstun.exe。"""
        for cand in (BIN_DIR / "zerolstun" / "zerolstun.exe",
                     APP_DIR / "zerolstun" / "zerolstun.exe"):
            if cand.is_file():
                return cand
        return None

    def _natter_exe(self):
        """兼容旧调用：返回当前可用的内核路径。"""
        return self._kernel()

    def available(self):
        try:
            if not as_bool(self.cfg.get("enabled"), False):
                return False
            return bool(self._kernel())
        except Exception:
            return False

    def running(self):
        return self.proc is not None and self.proc.poll() is None

    def _launch_cmd(self):
        """返回 (cmd, cwd, 错误信息)。错误信息非空表示根本没法启动。

        内核：bin\\zerolstun\\zerolstun.exe（契约 v1：map --proto tcp + JSONL 事件）。
        """
        extra = self.cfg.get("extra_args")
        if not isinstance(extra, (list, tuple)):
            extra = []
        bind_port = self._int_opt("bind_port", 8792)
        keep_alive = self._int_opt("keep_alive", 15)
        upnp = as_bool(self.cfg.get("upnp"), False)
        exe = self._kernel()
        if not exe:
            return [], "", ("找不到内核可执行文件：zerolstun.exe 应放在程序目录的 "
                            "bin\\zerolstun\\ 子目录里（绿色版自带，别单独拷走 exe）")
        args = [
            "map", "--proto", "tcp",
            "--bind-port", str(bind_port),
            "--target", f"127.0.0.1:{self.target_port}",
            "--interval", str(keep_alive),
            "--upnp", "auto" if upnp else "off",
        ] + [str(x) for x in extra]
        return [str(exe)] + args, str(exe.parent), ""

    def start(self):
        with self._op_lock:
            return self._start_locked()

    def _start_locked(self):
        if self.running():
            return True, "已在运行"
        # 先清掉上次被强杀后残留的 zerolstun.exe 孤儿，否则它占着 8792，本次启动会失败
        _kill_orphan_natter()
        cmd, cwd, err = self._launch_cmd()
        if err:
            return False, err
        try:
            # 契约 v1：stdout 只有 JSONL；stderr 是普通文本日志；stdin 用于优雅退出
            self.proc = subprocess.Popen(
                cmd, cwd=cwd, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, encoding="utf-8", errors="replace", bufsize=1,
                creationflags=CREATE_NO_WINDOW,
            )
        except Exception as exc:
            self.proc = None
            return False, f"启动失败：{exc}"
        with self.lock:
            self.lines = [f"$ {' '.join(cmd)}"]
            self.outer = None
            self.error = ""
            if self.on_outer:
                threading.Thread(target=lambda: self.on_outer(0), daemon=True).start()
            self.started_at = time.time()
            self.peers = []
            self._active = {}
            self._port_map = {}
            self.last_stat = {}
            self._gen += 1
            gen = self._gen
        threading.Thread(target=self._pump, args=(gen,), daemon=True).start()
        # Popen 成功只代表「进程创建了」：端口被占之类的错误是子进程启动后才打印的。
        # 所以等一小会儿——要么它死给我们看（把最后几行输出当失败原因带回去），
        # 要么等它打出映射地址。以前只 sleep 0.35 秒就宣布成功，而那份「子进程」
        # 其实是又一份 zerolfs（要花两秒探测 ffmpeg 才退出），于是永远报假成功。
        deadline = time.time() + 2.0
        while time.time() < deadline:
            proc = self.proc
            if proc is None or proc.poll() is not None:
                break
            with self.lock:
                if self.outer:
                    break
            time.sleep(0.1)
        proc = self.proc
        if proc is not None and proc.poll() is not None:
            time.sleep(0.15)
            with self.lock:
                tail = " / ".join(self.lines[-3:]) or f"退出码 {proc.returncode}"
                self.error = tail
                self._gen += 1          # 让刚起的 pump 闭嘴
            self.proc = None
            log(f"ZerolSTUN 启动后立刻退出：{tail}")
            return False, f"启动失败：{tail}"
        log("ZerolSTUN 已启动")
        return True, "已启动"

    def _pump(self, gen):
        proc = self.proc
        if proc is None or proc.stdout is None:
            return
        self._pump_zerolstun(gen, proc)

    def _append_log_locked(self, line):
        self.lines.append(line)
        if len(self.lines) > 300:
            self.lines = self.lines[-300:]

    def _pump_stderr(self, gen, proc):
        """zerolstun 的 stderr 是普通文本日志；只入日志，不当事件解析。"""
        try:
            for line in proc.stderr:
                line = line.rstrip()
                if not line:
                    continue
                with self.lock:
                    if gen != self._gen:
                        continue      # 继续排空管道，避免进程在退出时写满管道阻塞
                    self._append_log_locked(line)
        except Exception:
            pass

    def _pump_zerolstun(self, gen, proc):
        """读 zerolstun.exe 的 stdout JSONL 事件（契约 v1）。"""
        err_thread = None
        if proc.stderr is not None:
            err_thread = threading.Thread(target=self._pump_stderr,
                                          args=(gen, proc), daemon=True)
            err_thread.start()
        for line in proc.stdout:
            line = line.rstrip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except Exception:
                ev = None
            with self.lock:
                if gen != self._gen:
                    continue
                if isinstance(ev, dict):
                    try:
                        self._apply_event_locked(ev)
                    except Exception as exc:
                        self._append_log_locked(f"[事件解析异常] {exc}: {line[:160]}")
                else:
                    # 契约要求 stdout 只有 JSON；意外文本也记日志
                    self._append_log_locked(line)
        if err_thread is not None:
            err_thread.join(timeout=1.5)
        self._finish_pump(gen, proc)

    def _finish_pump(self, gen, proc):
        """子进程输出关闭（= 内核退出）：清映射并记下原因。"""
        try:
            rc = proc.wait(timeout=1.0)
        except Exception:
            try:
                rc = proc.poll()
            except Exception:
                rc = None
        died = ""
        with self.lock:
            if gen != self._gen:              # stop/重启已经接管状态，别插手
                return
            # 进程自己退出：映射地址立即作废，否则控制台还挂着一个打不开的公网地址
            self.outer = None
            if not self.error:
                self.error = f"ZerolSTUN 已退出（退出码 {rc}），公网映射已失效"
            died = self.error
        if died:
            log(died)

    def _set_outer_locked(self, ip, port):
        ip = str(ip or "").strip()
        try:
            port = int(port)
        except (TypeError, ValueError):
            return False
        if not ip or not (1 <= port <= 65535):
            return False
        old = self.outer
        self.outer = (ip, port)
        self.error = ""
        if self.on_outer and (not old or old[1] != port):
            threading.Thread(target=lambda p=port: self.on_outer(p),
                             daemon=True).start()
        return True

    def _peer_join_locked(self, ip, peer_port=None, local_port=None):
        ip = str(ip or "").strip()
        if not ip or _is_private_v4(ip):
            return
        now = time.time()
        self.peers.append((now, ip))
        if len(self.peers) > 60:
            self.peers = self.peers[-60:]
        self._active[ip] = self._active.get(ip, 0) + 1
        try:
            lport = int(local_port) if local_port not in (None, "", 0, "0") else 0
        except (TypeError, ValueError):
            lport = 0
        if lport > 0:
            # local_port = 内核连本服务时的本地源端口 = 本服务 accept 到的对端端口。
            # 记「端口 -> 真实IP」，请求进来时按来源端口精确对回，不再靠猜。
            self._port_map[lport] = (ip, now)
            cutoff = now - 120
            for _lp in [k for k, v in self._port_map.items() if v[1] < cutoff]:
                del self._port_map[_lp]

    def _peer_leave_locked(self, ip, local_port=None):
        ip = str(ip or "").strip()
        try:
            lport = int(local_port) if local_port not in (None, "", 0, "0") else 0
        except (TypeError, ValueError):
            lport = 0
        if lport > 0:
            hit = self._port_map.get(lport)
            if hit and (not ip or hit[0] == ip):
                self._port_map.pop(lport, None)
        if ip and ip in self._active:
            self._active[ip] -= 1
            if self._active[ip] <= 0:
                del self._active[ip]

    def _apply_event_locked(self, ev):
        """处理 zerolstun 的 JSON 事件（调用方持有 self.lock）。"""
        typ = str(ev.get("type") or "")
        if typ == "mapping":
            ip, port = ev.get("ip"), ev.get("port")
            if self._set_outer_locked(ip, port):
                extra = " · UPnP" if ev.get("upnp") else ""
                self._append_log_locked(
                    f"[映射] {ip}:{port}（{ev.get('local') or ''} → "
                    f"{ev.get('target') or ''}）{extra}")
            return
        if typ == "peer_join":
            self._peer_join_locked(ev.get("ip"), ev.get("peer_port"),
                                   ev.get("local_port"))
            self._append_log_locked(
                f"[PEER] join tcp://{ev.get('ip')}:{ev.get('peer_port')} "
                f"local:{ev.get('local_port')}")
            return
        if typ == "peer_leave":
            self._peer_leave_locked(ev.get("ip"), ev.get("local_port"))
            reason = ev.get("reason")
            suffix = f" ({reason})" if reason else ""
            self._append_log_locked(
                f"[PEER] leave tcp://{ev.get('ip')}:{ev.get('peer_port')} "
                f"local:{ev.get('local_port')}{suffix}")
            return
        if typ == "stat":
            self.last_stat = {
                "tcp": ev.get("tcp"), "tcp_max": ev.get("tcp_max"),
                "udp": ev.get("udp"), "udp_max": ev.get("udp_max"),
                "rx": ev.get("rx"), "tx": ev.get("tx"),
                "drop": ev.get("drop"), "beat": ev.get("beat"),
                "ts": ev.get("ts"),
            }
            self._append_log_locked(
                f"[STAT] tcp={ev.get('tcp')}/{ev.get('tcp_max')} "
                f"udp={ev.get('udp')}/{ev.get('udp_max')} "
                f"rx={ev.get('rx')} tx={ev.get('tx')} "
                f"drop={ev.get('drop')} beat={ev.get('beat')}")
            return
        if typ == "error":
            msg = str(ev.get("message") or "").strip()
            code = str(ev.get("code") or "").strip()
            lvl = str(ev.get("level") or "error").strip().lower()
            if not msg:
                msg = code or "内核报告未知错误"
            fatal = bool(ev.get("fatal"))
            # warn 只在尚无有效映射时占错误位（避免运行中 UPnP 回退显示成异常）；
            # error/fatal 一律更新错误状态，新的 mapping 到达后会清掉。
            if lvl != "warn" or fatal or not self.outer:
                self.error = msg
            tail = f"（{code}）" if code and code not in msg else ""
            retry = ev.get("retry_in")
            if isinstance(retry, (int, float)) and retry > 0:
                tail += f" 重试间隔 {retry:g}s"
            self._append_log_locked(f"[{lvl}] {msg}{tail}")
            return
        if typ == "upnp":
            st = str(ev.get("state") or "")
            detail = str(ev.get("detail") or "").strip()
            if st or detail:
                self._append_log_locked(f"[UPnP] {st} {detail}".strip())
            return
        if typ == "exiting":
            self._append_log_locked(
                f"[内核退出] code={ev.get('code')} reason={ev.get('reason')}")
            return
        # peer_rtt / peer_alive / probe / state 及未来新增事件：契约允许忽略

    def stop(self):
        with self._op_lock:
            return self._stop_locked()

    def _stop_locked(self):
        if not self.running():
            # 进程早就不在了（崩溃/被杀）：状态也一起清干净，
            # 否则旧 error 会让控制台一直显示红点「Natter 异常」。
            with self.lock:
                self._gen += 1
                self.outer = None
                self.error = ""
                self.started_at = 0.0
                self.peers = []
                self._active = {}
                self._port_map = {}
                self.last_stat = {}
            return True, "未在运行"
        try:
            pid = self.proc.pid
            with self.lock:
                self._gen += 1          # 停止期间先让 pump 闭嘴，避免误报「已退出（0）」
            # 契约 v1：stdin "quit" 或 EOF 触发优雅停止（关连接、尽力删 UPnP、释放端口）
            try:
                if self.proc.stdin is not None:
                    self.proc.stdin.write("quit\n")
                    self.proc.stdin.flush()
                    self.proc.stdin.close()
            except Exception:
                pass
            try:
                self.proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                self.proc.kill()
            # 兜底杀整棵进程树；进程已经没了 taskkill 会返回非 0，忽略。
            _kill_tree(pid)
        except Exception as exc:
            return False, f"停止失败：{exc}"
        with self.lock:
            self.outer = None
            self.error = ""
            self.started_at = 0.0
            self.peers = []
            self._active = {}
            self._port_map = {}
            self.last_stat = {}
        log("ZerolSTUN 已停止")
        return True, "已停止"

    def restart(self):
        """按当前配置重启；返回 (ok, msg)。stop 没成功就不硬启，免得起第二个进程。"""
        with self._op_lock:
            ok1, m1 = self._stop_locked()
            if not ok1:
                return False, m1
            time.sleep(0.2)          # 给端口一点释放时间
            ok2, m2 = self._start_locked()
            return ok2, ("" if ok2 else m2)

    def by_port(self, port):
        """按「本服务 accept 到的对端端口」精确对回真实 IP。

        内核的 peer_join 带 local_port —— 那个端口就是内核发起、连到本服务的那条
        内部连接的本地端口，等于亲口告诉我们「这条转发连接对应哪个真实客户端」。
        """
        if not port:
            return ""
        with self.lock:
            hit = self._port_map.get(int(port))
        return hit[0] if hit else ""

    def peer_hint(self, window=90.0):
        """Natter accept 到的真实客户端 IP。

        Natter 的 socket 转发会把所有外部连接的源地址都变成本机，认得不准就会把
        A 的上传记到 B 名下（还会建错下载子文件夹），所以只有「恰好只有一个候选」
        时才敢用。

        分两级：
        1. 优先「当前还连着（join 过、没 leave）」的唯一外部 IP——扫描器 join 一下
           就 leave，会被连接数自然过滤掉，不再污染识别。
        2. 没有活跃连接时（刚 join、或连接已断），退回最近 window 秒内 join 过的
           唯一 IP。
        """
        now = time.time()
        with self.lock:
            active = [ip for ip, cnt in self._active.items() if cnt > 0]
            uniq = list(dict.fromkeys(active))
            if len(uniq) == 1:
                return uniq[0]
            if len(uniq) > 1:
                return ""          # 多个外部地址同时活跃，认不准，宁可不标
            recent = [ip for t, ip in self.peers if now - t <= window]
        uniq = list(dict.fromkeys(recent))
        return uniq[0] if len(uniq) == 1 else ""

    def outer_url(self):
        """锁内读取映射地址，避免与置 None 的线程竞态。"""
        with self.lock:
            o = self.outer
        return f"http://{o[0]}:{o[1]}/" if o else ""

    def state(self):
        with self.lock:
            log_tail = self.lines[-14:]
            error = self.error
            started = self.started_at
        return {
            "available": self.available(),
            "running": self.running(),
            "upnp": as_bool(self.cfg.get("upnp"), False),
            "autostart": as_bool(self.cfg.get("autostart"), False),
            "outer": self.outer_url(),
            "error": error,
            "log": log_tail,
            "uptime": int(time.time() - started) if started else 0,
        }


# ---------------------------------------------------------------- 控制台页面

# 控制台专用样式：工业实用风（等宽数字、发丝边框、单一强调色）。
# 主题变量由 theme_css() 注入（和分享页 / 一起看同一份），这里只写布局与质感，
# 不再自己定义颜色，避免「控制台改了、访客页没改」。
# 字体：正文一律用系统默认界面字体（--sans，system-ui）；只有数字/端口/路径/日志/
# 口令代码/十六进制等特殊固定内容才用等宽字体（--mono）。不依赖在线字体。
ADMIN_CSS = """
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font-family:var(--sans);font-size:14px;line-height:1.65}
button,input,select,textarea{font-family:inherit}
/* 氛围层：顶部主色余光 + 颗粒，压到很低不抢信息 */
body::before{content:"";position:fixed;inset:0;pointer-events:none;z-index:0;
  background:radial-gradient(56rem 30rem at 8% -12%,var(--glow),transparent 60%),
             radial-gradient(40rem 26rem at 108% 4%,var(--glow),transparent 55%)}
body::after{content:"";position:fixed;inset:0;pointer-events:none;z-index:0;opacity:.05;
  background-image:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg'%3E%3Cfilter id='n'%3E%3CfeTurbulence type='fractalNoise' baseFrequency='.8'/%3E%3C/filter%3E%3Crect width='100%25' height='100%25' filter='url(%23n)'/%3E%3C/svg%3E")}
.wrap{position:relative;z-index:1;max-width:960px;margin:0 auto;padding:28px 20px 48px}
.wrap.wide{max-width:1520px}
.topbar{display:flex;align-items:flex-end;justify-content:space-between;gap:12px;
  flex-wrap:wrap;border-bottom:1px solid var(--border);padding-bottom:16px;margin-bottom:20px}
.topbar h1{margin-bottom:6px}
.topbar .sub{margin-bottom:0}
h1{font:600 21px/1.3 var(--sans);letter-spacing:.02em;margin:0 0 6px;
  padding-left:14px;border-left:3px solid var(--link)}
h1 .ver{font:500 11px/1 var(--sans);letter-spacing:.04em;color:var(--muted);
  border:1px solid var(--border);border-radius:99px;padding:3px 8px;
  vertical-align:3px;margin-left:6px;white-space:nowrap}
.sub{color:var(--muted);font-size:12.5px;margin-bottom:24px}
.grid{display:block}
.col{min-width:0}
@media (min-width:980px){
  /* 三列布局：左（分享内容/口令）、中（上传/下载在看/一起看）、右（公网入口/性能计量） */
  .grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:14px;align-items:stretch}
  .col{min-width:0;display:flex;flex-direction:column;gap:14px}
  .col>.card{margin-bottom:0}
  /* 末尾卡片允许伸展，把三列的底边拉齐（左中右等高） */
  .col>.card:last-child{flex:1 1 auto;min-height:0}
}
/* 卡片：发丝边框 + 左上工业铭牌编号（.card 计数器） */
.card{background:var(--surface);border:1px solid var(--border);border-radius:10px;
  margin-bottom:14px;counter-reset:none;box-shadow:0 2px 8px rgba(0,0,0,.24);
  animation:rise .45s var(--ease) both}
.card:nth-child(1){animation-delay:0ms}.card:nth-child(2){animation-delay:70ms}
.card:nth-child(3){animation-delay:140ms}.card:nth-child(4){animation-delay:210ms}
@keyframes rise{from{opacity:0;transform:translateY(14px)}to{opacity:1;transform:none}}
.card h2{font:600 11px/1 var(--sans);letter-spacing:.14em;color:var(--muted);
  text-transform:uppercase;margin:0;padding:11px 16px;border-bottom:1px solid var(--border);
  display:flex;align-items:center;gap:10px}
.card h2::before{counter-increment:deck;content:"0" counter(deck);
  color:var(--link);font-size:11px;letter-spacing:.08em}
.grid{counter-reset:deck}
.card .body{padding:14px 16px}
.row{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.muted{color:var(--muted)}
/* 「提醒」卡片：整块用和别处一样的淡灰，不用亮白（亮白在深色底上太扎眼） */
.tips{margin:0;padding-left:17px;color:var(--muted)}
.tips li{margin:3px 0}
.tips b{color:var(--muted);font-weight:500}
.tips code{background:var(--hover);padding:1px 5px;border-radius:4px;font-size:11.5px;color:var(--muted)}
.tips-h{color:var(--muted);font-weight:500;letter-spacing:.02em}
.mono{font-family:var(--mono);font-variant-numeric:tabular-nums;
  word-break:break-all;overflow-wrap:anywhere}
a{color:var(--link)}
/* 按钮：克莱因蓝主按钮 / 发丝幽灵按钮 / 警示红 */
.btn{display:inline-block;padding:6px 14px;border-radius:6px;background:var(--accent);
  color:var(--accent-ink);font-weight:600;font-size:12.5px;line-height:1.4;
  font-family:inherit;border:1px solid var(--accent-line);
  cursor:pointer;white-space:nowrap;transition:transform 160ms ease-out,filter 160ms ease-out}
.btn:hover{background:var(--accent-hover);border-color:var(--accent-hover)}
.btn:active{transform:translateY(1px)}
.btn.ghost{background:transparent;color:var(--text);border:1px solid var(--hairline)}
.btn.ghost:hover{border-color:var(--link);color:var(--link)}
.btn.warn{background:transparent;color:var(--err);border:1px solid var(--err-line)}
.btn.warn:hover{background:var(--err-bg)}
.btn:disabled{opacity:.4;cursor:not-allowed;transform:none}
.btn:focus-visible,.input:focus-visible,.chk input:focus-visible{
  outline:2px solid var(--link);outline-offset:2px}
.input{background:var(--elev);border:1px solid var(--hairline);color:var(--text);
  border-radius:6px;padding:6px 10px;font-size:13px;line-height:1.4;font-family:inherit}
select.input{font-family:inherit;font-size:12.5px}
textarea.input{line-height:1.55;resize:vertical;min-height:56px}
/* 一起看卡片：下拉框、片名框、右边按钮同高（原生 select 和 input 的默认高度
   差 1~2px，一行里看着就一高一矮；钉死 32px 让它们和按钮完全齐平） */
#room-pick .input{height:32px;box-sizing:border-box}
/* 仪表数字 */
.stat{display:flex;gap:26px;flex-wrap:wrap}
.stat div{font-size:11px;color:var(--muted);letter-spacing:.06em}
/* 公网入口顶部：服务端口和域名固定同一行，窄列也允许域名框收缩 */
.stat.netstat{flex-wrap:nowrap;align-items:flex-start;gap:16px}
.stat.netstat>div:first-child{flex:0 0 auto;white-space:nowrap}
.stat.netstat>div:last-child{flex:1 1 auto;min-width:0}
/* 域名那格：平时就是一行纯文字（和左边的数字同字体同字号），
   点进去才出现光标和下划线，不想要输入框的方框感 */
.statinput{font:600 20px/1.3 var(--mono);font-variant-numeric:tabular-nums;
  color:var(--text);background:transparent;border:0;padding:0;width:100%;
  outline:none;cursor:text;letter-spacing:normal}
.statinput:focus{box-shadow:0 1px 0 var(--link)}
.statinput::placeholder{color:var(--muted);font-weight:400}
.stat b{display:block;font:600 20px/1.3 var(--mono);color:var(--text);
  font-variant-numeric:tabular-nums}
/* 状态灯：运行中呼吸，异常闪烁 */
.dot{display:inline-block;width:8px;height:8px;border-radius:50%;background:#39424F;
  margin-right:7px;vertical-align:0}
.dot.on{background:var(--ok);box-shadow:0 0 0 0 rgba(67,209,124,.5);animation:pulse 2.4s ease-out infinite}
.dot.err{background:var(--err);animation:blink 1s steps(2) infinite}
@keyframes pulse{0%{box-shadow:0 0 0 0 rgba(67,209,124,.45)}70%{box-shadow:0 0 0 7px rgba(67,209,124,0)}100%{box-shadow:0 0 0 0 rgba(67,209,124,0)}}
@keyframes blink{50%{opacity:.35}}
.addr{display:flex;align-items:center;gap:8px;padding:8px 0;border-bottom:1px solid var(--border)}
.addr:last-child{border-bottom:none}
.addr .lbl{flex:0 0 112px;font-size:11px;color:var(--muted);letter-spacing:.08em}
.addr .val{flex:1;min-width:0}
.tok{padding:10px 0;border-bottom:1px solid var(--border)}
.tok:last-child{border-bottom:none}
.tok .meta{font-size:12px;color:var(--muted);margin-top:3px;
  word-break:break-all;overflow-wrap:anywhere}
.tok .code{font-family:var(--mono);font-weight:600;letter-spacing:.5px;color:var(--text)}
/* 预缓存视频列表：每条一份转好的缓存，左边信息右边删除 */
.pcitem{display:flex;gap:10px;align-items:flex-start;padding:10px 0;
  border-bottom:1px solid var(--border)}
.pcitem:last-child{border-bottom:none}
.pcitem .pcbody{flex:1;min-width:0}
.pcitem .pcname{font-size:13.5px;font-weight:600;color:var(--text);word-break:break-all}
.pcitem .pcmeta{font-size:12px;color:var(--muted);margin-top:3px;line-height:1.55;
  font-family:var(--mono);word-break:break-all;overflow-wrap:anywhere}
.chk{display:inline-flex;align-items:center;gap:6px;font-size:13px;margin:0 12px 6px 0;
  cursor:pointer;user-select:none}
.chk input{margin:0;cursor:pointer;accent-color:var(--link)}
/* 性能计量卡片：CPU/GPU/内存/网络四格 + 「文件分享 · 谁在看」 */
.perf-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px}
.pcell{background:var(--elev);border:1px solid var(--border);border-radius:9px;
  padding:8px 10px;min-width:0}
.pcell .pk{display:block;font-size:11px;color:var(--muted);letter-spacing:.05em}
.pcell b{display:block;font:600 18px/1.25 var(--mono);color:var(--text);margin-top:3px;
  font-variant-numeric:tabular-nums;word-break:break-all}
.pcell .ps{display:block;font-size:11px;color:var(--muted);margin-top:2px;line-height:1.45}
.pw-row{padding:6px 0 2px}
.pw-head{display:flex;justify-content:space-between;gap:8px;align-items:baseline;
  font-size:11.5px;color:var(--muted)}
.pw-id{min-width:0;overflow-wrap:anywhere;line-height:1.45}
.pw-pct{flex:0 0 auto;font-family:var(--mono);color:var(--text)}
.pw-bar{height:4px;border-radius:2px;background:var(--track);overflow:hidden;margin-top:4px}
.pw-bar i{display:block;height:100%;border-radius:2px;background:var(--link);width:0}
.bar{height:5px;background:var(--elev);border-radius:3px;overflow:hidden;margin-top:7px}
.bar i{display:block;height:100%;width:0;background:linear-gradient(90deg,var(--accent-hover),var(--sky));
  border-radius:3px;transition:width .4s var(--ease)}
.hr{height:1px;background:var(--border);border-bottom:1px dashed var(--hairline);margin:12px 0}
.pill{font:600 11px/1.6 var(--sans);padding:1px 9px;border-radius:99px;
  background:var(--wash);color:var(--link);border:1px solid var(--note-line)}
.tag{display:inline-block;font-size:11px;padding:1px 8px;border-radius:99px;
  margin-right:6px;vertical-align:1px}
.tag.gray{background:var(--elev);color:var(--muted)}
.tag.sky{background:var(--wash);color:var(--link);border:1px solid var(--note-line)}
.tag.blue{background:var(--wash);color:var(--link);border:1px solid var(--note-line)}
.tag.red{background:var(--err-bg);color:var(--err);border:1px solid var(--err-line)}
.kindico{vertical-align:-2px;margin-right:7px}
.sitem{display:flex;align-items:center;gap:8px;padding:5px 0;border-bottom:1px solid var(--border)}
.sitem:last-child{border-bottom:none}
.sitem .sname{flex:1;min-width:0;font-size:13px}
.sitem .meta{margin:0;white-space:nowrap}
.ipfull{cursor:pointer;border-bottom:1px dashed var(--hairline);word-break:break-all}
.ipfull:hover{color:var(--link);border-bottom-color:var(--link)}
.ssub{margin-top:4px;padding-left:2px}
.has-thumb{display:inline-flex;vertical-align:-2px;cursor:zoom-in}
#img-preview{position:fixed;z-index:60;pointer-events:none;display:none}
#img-preview img{max-width:260px;max-height:260px;display:block;border-radius:8px;
  border:1px solid var(--hairline);box-shadow:0 8px 28px rgba(0,0,0,.5);
  background:var(--elev)}
.sitem .sname{color:var(--text);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.sitem .sname:hover{color:var(--link)}
pre.log{background:#07090D;color:#B9C2D0;border:1px solid var(--border);border-radius:8px;
  padding:9px 11px;font:11.5px/1.55 var(--mono);max-height:150px;overflow:auto;
  margin:8px 0 0;white-space:pre-wrap;word-break:break-all}
#nt-log{font-family:var(--mono)}
#share-dir{font-family:var(--mono);font-size:12.5px;color:var(--muted);word-break:break-all}
canvas#ac-chart{border-bottom:1px solid var(--border)}
/* 配色方案弹层 */
#theme-modal{position:fixed;inset:0;background:rgba(0,0,0,.62);z-index:70;
  display:none;padding:6vh 16px;overflow:auto}
.tbox{background:var(--surface);border:1px solid var(--border);border-radius:12px;
  max-width:520px;margin:0 auto;padding:14px 16px;box-shadow:var(--shadow)}
.tbox h3{margin:0 0 3px;font-size:15px;color:var(--text)}
.ttabs{display:flex;gap:6px;margin:8px 0 4px}
.ttabs button{flex:1;padding:6px 8px;border:1px solid var(--border);background:transparent;
  color:var(--muted);border-radius:7px;font-size:12.5px;cursor:pointer;font-family:inherit}
.ttabs button.on{background:var(--wash);color:var(--link);border-color:var(--note-line)}
.tshellnote{margin:6px 0 0;padding:7px 10px;border:1px solid var(--border);border-radius:8px;
  background:var(--hover);color:var(--text);font-size:12px;line-height:1.6}
.tshellnote b{color:var(--link);font-weight:600}
/* 访客发送后的提醒弹窗 */
.reply-overlay{position:fixed;inset:0;background:rgba(0,0,0,.62);z-index:85;
  display:none;padding:6vh 16px;overflow:auto}
.reply-box{background:var(--surface);border:1px solid var(--border);border-radius:14px;
  max-width:540px;margin:0 auto;padding:18px 20px;box-shadow:var(--shadow)}
.reply-head{display:flex;align-items:baseline;justify-content:space-between;gap:12px;flex-wrap:wrap}
.reply-head h3{margin:0;font-size:17px;color:var(--text)}
.reply-time{font:12px/1.4 var(--mono);color:var(--muted)}
.reply-sender{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:8px;margin-top:14px}
.reply-kv{background:var(--elev);border:1px solid var(--border);border-radius:9px;padding:8px 10px;min-width:0}
.reply-k{display:block;font-size:11.5px;color:var(--muted);margin-bottom:2px}
.reply-v{display:block;font-size:13.5px;color:var(--text);word-break:break-all;overflow-wrap:anywhere;line-height:1.5}
.reply-sec{margin-top:14px}
.reply-label{font-size:12px;color:var(--muted);margin-bottom:6px}
.reply-text{white-space:pre-wrap;word-break:break-word;overflow-wrap:anywhere;background:var(--elev);
  border:1px solid var(--border);border-radius:10px;padding:11px 13px;color:var(--text);
  font-size:14px;line-height:1.75;max-height:34vh;overflow:auto}
.reply-files{display:flex;flex-direction:column;gap:6px}
.reply-file{display:flex;gap:8px;align-items:flex-start;font:13px/1.6 var(--sans);color:var(--text);
  word-break:break-all;overflow-wrap:anywhere;background:var(--hover);border-radius:8px;padding:7px 10px}
.reply-file .rdot{width:6px;height:6px;border-radius:50%;background:var(--accent);margin-top:7px;flex:0 0 auto}
.reply-actions{display:flex;gap:8px;justify-content:flex-end;flex-wrap:wrap;margin-top:16px}
@media (max-width:520px){.reply-sender{grid-template-columns:1fr}}
.trow{display:flex;align-items:center;gap:10px;padding:8px 0;border-bottom:1px solid var(--border)}
.trow:last-child{border-bottom:none}
.tk{flex:1;min-width:0;display:flex;flex-direction:column;gap:1px}
.tk b{font-size:13px;font-weight:600;color:var(--text)}
.tk span{font-size:11.5px;color:var(--muted)}
.tpick{width:40px;height:30px;padding:2px;border:1px solid var(--hairline);
  border-radius:6px;background:var(--elev);cursor:pointer;flex:0 0 auto;
  appearance:none;-webkit-appearance:none}
.tpick::-webkit-color-swatch-wrapper{padding:0}
.tpick::-webkit-color-swatch{border:0;border-radius:4px}
.tpick::-moz-color-swatch{border:0;border-radius:4px}
.thex{width:94px;font-family:var(--mono);text-transform:uppercase;text-align:center}
.bgrow{display:flex;align-items:center;gap:8px;margin-top:10px;padding-top:10px;
  border-top:1px solid var(--border);flex-wrap:wrap}
.bgrow .tk{flex:1 1 140px}
.bgthumb{margin-top:8px}
.bgthumb img{max-width:100%;max-height:100px;border-radius:8px;
  border:1px solid var(--border);display:block}
.presetrow{display:flex;align-items:center;gap:8px;margin-top:10px;
  padding-top:10px;border-top:1px solid var(--border);flex-wrap:wrap}
.presetrow .tk{flex:1 1 120px}
.presetrow select{flex:1 1 120px;min-width:0}
.presetrow .btn{padding:5px 9px;font-size:12px}
@media (prefers-reduced-motion:reduce){
  .card{animation:none}.dot.on,.dot.err{animation:none}
  .bar i,.btn,.btn.ghost{transition:none}
}
.dotblink{animation:dotblink 1.6s ease-in-out infinite}
@keyframes dotblink{0%,100%{opacity:1}50%{opacity:.2}}
"""

ADMIN_HTML = """<!DOCTYPE html>
<html lang="zh-CN"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="theme-color" content="__THEME_BG__">
<meta name="color-scheme" content="dark">
<title>ZerolFS 控制台</title>
<style>__CSS__</style></head><body><div class="wrap wide">
<div class="topbar">
  <div style="min-width:0">
    <h1>ZerolFS 控制台 <span class="ver">v__VERSION__</span></h1>
    <div class="sub">只有本机能打开。服务在托盘里，右键托盘图标可以退出（退出即停服）。</div>
  </div>
  <div class="row" style="flex:0 0 auto">
    <button class="btn ghost" onclick="openTheme()" title="调整全站配色">配色方案</button>
    <button class="btn warn" onclick="shutdown()">停止服务</button>
  </div>
</div>

<div class="grid">
<div class="col">

<div class="card"><h2>分享目录 · 额外分享</h2><div class="body">
<div class="stat">
  <div><b id="n-file">-</b>文件数</div>
  <div><b id="n-size">-</b>占用空间</div>
</div>
<div class="row" style="margin-top:12px">
  <code class="mono" id="share-dir">-</code>
  <button class="btn ghost" onclick="act('/api/open-share')">打开目录</button>
</div>
<div id="share-items" style="margin-top:10px"></div>

<div class="hr"></div>
<div class="muted" style="font-size:12.5px;margin-bottom:6px">额外分享</div>
<div class="row">
    <button class="btn" onclick="pickFolder('folder')">添加文件夹…</button>
    <button class="btn" onclick="pickFolder('file')">添加文件…</button>
  </div>
  <div id="extra-list" style="margin-top:8px"></div>
</div></div>

<div class="card"><h2>分享链接 · 手动生成</h2><div class="body">
  <div class="row">
    <select class="input" id="ttl" onchange="ttlChanged()">
      <option value="custom" selected>自定义有效期</option>
      <option value="0">永久有效</option>
      <option value="-1">下载一次后失效</option>
    </select>
    <span id="custom-wrap" class="row">
      <input class="input" id="ttl-num" type="number" min="1" value="1" style="width:66px">
      <select class="input" id="ttl-unit">
        <option value="60">分钟</option>
        <option value="3600" selected>小时</option>
        <option value="86400">天</option>
      </select>
    </span>
  </div>
  <div class="row" style="margin-top:8px">
    <input class="input" id="custom-code" type="text" autocomplete="off" autocapitalize="off"
           spellcheck="false" maxlength="32" placeholder="自定义口令（可留空）"
           onkeydown="if(event.key==='Enter'&&!event.isComposing){event.preventDefault();createToken();}"
           style="flex:1 1 120px;min-width:0;max-width:none">
    <button class="btn" id="gen-btn" onclick="createToken()">生成链接</button>
  </div>
  <div class="row" id="scope-box" style="margin-top:10px">
    <span class="muted" style="font-size:12.5px">允许访问：</span>
  </div>
  <input class="input" id="tok-note" placeholder="备注：这个口令给谁 / 做什么用（只有你能看，可留空）" style="width:100%;margin-top:10px">
  <textarea class="input" id="tok-msg" rows="2" maxlength="300" placeholder="给对方留一段话（生成出来的链接自带这段话，对方打开时置顶显示，最多 300 字，可留空）" style="width:100%;margin-top:8px;resize:vertical"></textarea>
  <div id="tok-list" style="margin-top:8px"><div class="muted">还没有分享链接</div></div>
</div></div>

</div>
<div class="col">

<div class="card"><h2>收到的上传与回复</h2><div class="body">
  <div id="up-list"><div class="muted" style="font-size:12.5px">还没有人发送过文字或文件</div></div>
  <div class="muted" style="font-size:11.5px;margin-top:8px">
    文件直接保存到系统「下载」里，按「来源 IP + 归属地」分文件夹；同一个 IP 的文字回复都记在该文件夹的同一个「文字回复记录.txt」里，按发送时间分段。
  </div>
</div></div>

<div class="card"><h2>谁在下载 · 谁在看</h2><div class="body">
  <div class="stat" style="margin-bottom:6px">
    <div><b id="ac-now">0</b>正在传输</div>
    <div><b id="ac-count">0</b>累计次数</div>
    <div><b id="ac-size">0 B</b>累计流量</div>
  </div>
  <canvas id="ac-chart" height="70" style="width:100%;height:70px;display:block;margin-bottom:8px"></canvas>
  <div id="ac-list"><div class="muted" style="font-size:12.5px">现在没人下载</div></div>

  <div class="hr"></div>
  <div class="row" style="justify-content:space-between;margin-bottom:2px">
    <span class="muted" style="font-size:12.5px">文件分享 · 谁在看</span>
    <span class="muted mono" id="pf-watch-cnt" style="font-size:11.5px"></span>
  </div>
  <div id="pf-watch"><div class="muted" style="font-size:12.5px">现在没有人看分享视频</div></div>
</div></div>

<div class="card"><h2>一起看</h2><div class="body">
  <div id="room-pick">
    <div class="row">
      <select class="input" id="room-video" onchange="roomVideoChanged()" style="flex:1 1 180px;min-width:0;max-width:none">
        <option value="">正在读取视频清单…</option>
      </select>
      <button class="btn" id="room-btn" onclick="createRoom()" style="min-width:96px">创建房间</button>
    </div>
    <!-- 片名和「视频配置」同一行：两者都是「对这部片的设置」，
         右列按钮宽度跟上一行的「创建房间 / 换成这部」对齐 -->
    <div class="row" style="margin-top:8px">
      <input class="input" id="room-title" maxlength="40" placeholder="片名（可选，留空就用文件名）"
             style="flex:1 1 180px;min-width:0;max-width:none">
      <button class="btn ghost" id="room-cfg-btn" onclick="toggleRoomCfg()"
              title="为这部片选音轨、字幕，也可以提前转好"
              style="min-width:96px">视频配置 ▾</button>
    </div>
    <div class="muted" id="room-hint" style="font-size:12.5px;margin-top:10px;line-height:1.6">
      链接发给朋友，他们点开自动跟上你的进度。同一部片只转一路，人多人少一样吃显卡。
    </div>
    <div id="room-cfg" style="display:none;margin-top:8px;padding:10px 12px;border:1px solid var(--border);border-radius:10px;background:var(--hover)">
      <div class="row">
        <span class="muted" style="font-size:12.5px;min-width:32px">音轨</span>
        <select class="input" id="cfg-audio" onchange="cfgChanged()" style="flex:1 1 160px;min-width:0;max-width:none"></select>
      </div>
      <div class="row" style="margin-top:8px">
        <span class="muted" style="font-size:12.5px;min-width:32px">字幕</span>
        <select class="input" id="cfg-sub" onchange="cfgChanged()" style="flex:1 1 160px;min-width:0;max-width:none"></select>
      </div>
      <div class="row" style="margin-top:10px;justify-content:space-between">
        <span class="muted" id="cfg-state" style="font-size:12px;line-height:1.5;flex:1 1 auto"></span>
        <button class="btn ghost" id="cfg-pc" onclick="precacheAction()">预缓存</button>
      </div>
      <div id="cfg-bar-wrap" style="display:none;margin-top:8px">
        <div style="height:6px;border-radius:3px;background:var(--track);overflow:hidden">
          <div id="cfg-bar" style="height:100%;width:0;border-radius:3px;background:var(--link);transition:width .35s ease"></div>
        </div>
      </div>
    </div>
  </div>
  <div id="room-live" style="display:none"></div>
  <div style="margin-top:12px;padding-top:10px;border-top:1px solid var(--border)">
    <div class="muted" style="font-size:12.5px;margin-bottom:2px">预缓存视频</div>
    <div id="pc-list"><div class="muted">正在读取预缓存…</div></div>
    <div class="muted mono" id="pc-sum" style="font-size:11px;margin-top:6px"></div>
  </div>
</div></div>

</div>
<div class="col">

<div class="card"><h2>公网入口</h2><div class="body">
  <div class="stat netstat" style="margin-bottom:12px">
  <div><b id="n-port">-</b>服务端口</div>
    <div>
      <input class="statinput" id="n-domain" placeholder="未设置"
        onchange="saveDomain()" onkeydown="if(event.key==='Enter')saveDomain()">
      <div style="font-size:11px;color:var(--muted);display:flex;align-items:center;gap:10px">
        <span>域名</span>
        <label title="让 IPv6 也监听 ZerolSTUN 打出来的端口，v4/v6 就能共用同一个端口"
          style="display:flex;align-items:center;gap:3px;cursor:pointer;white-space:nowrap">
          <input type="checkbox" id="n-dual" onchange="saveDual()" style="cursor:pointer;accent-color:var(--link)">双栈
        </label>
      </div>
    </div>
</div>
  <div id="addrs"><div class="muted">正在探测…</div></div>
  <div class="hr"></div>
  <div class="row" style="justify-content:space-between">
    <div><span class="dot" id="nt-dot"></span><span id="nt-state">ZerolSTUN 未启动</span></div>
    <div class="row">
      <button class="btn ghost" id="nt-start" onclick="act('/api/natter/start')">启动</button>
      <button class="btn ghost" id="nt-stop" onclick="act('/api/natter/stop')">停止</button>
    </div>
  </div>
  <div class="row" style="margin-top:6px;gap:14px">
    <label class="chk" style="font-size:12.5px"><input type="checkbox" id="nt-upnp"
      onchange="setUpnp(this.checked)"> UPnP</label>
    <label class="chk" style="font-size:12.5px"><input type="checkbox" id="nt-auto"
      onchange="setAuto(this.checked)"> 自启</label>
  </div>
  <div class="muted" id="nt-hint" style="margin-top:8px;font-size:12px;display:flex;gap:10px;align-items:flex-start">
    <div id="nt-hint-text" style="flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">对方没有 IPv6 时才需要：运营商公网 IPv4 + 全锥型 NAT（NAT1）才稳，其他 NAT 类型也可能成功；即便是 NAT1，也至少需要开启 UPnP 或把路由器 DMZ 指向本机，否则端口进不来。UPnP：在路由器上映射端口，开关后 ZerolSTUN 自动重启。</div>
    <a href="javascript:void(0)" id="nt-hint-btn" onclick="toggleNatterHint()" style="flex:0 0 auto;color:var(--link);font-size:12px;text-decoration:none">展开</a>
  </div>
  <pre class="log" id="nt-log">-</pre>
  <div class="row" style="margin-top:10px">
    <span class="muted" style="font-size:12.5px">站长署名：</span>
    <input class="input" id="owner-name" style="width:150px" placeholder="你的名字（留空不显示）" oninput="ownerDirty=true">
    <button class="btn ghost" onclick="saveOwner()">保存</button>
  </div>
</div></div>

<div class="card"><h2>性能计量</h2><div class="body">
  <div class="perf-grid">
    <div class="pcell"><span class="pk">CPU</span><b id="pf-cpu">—</b><span class="ps" id="pf-cpu-sub">占整机</span></div>
    <div class="pcell"><span class="pk">GPU</span><b id="pf-gpu">—</b><span class="ps" id="pf-gpu-sub">显卡占用</span></div>
    <div class="pcell"><span class="pk">内存</span><b id="pf-mem">—</b><span class="ps" id="pf-mem-sub">—</span></div>
    <div class="pcell"><span class="pk">网络 上行 / 下行</span><b id="pf-net" style="font-size:13px;line-height:1.6">—</b><span class="ps" id="pf-net-sub">发给访客 / 访客上传</span></div>
  </div>
</div></div>

</div>
</div>

</div>
</div>

<script>
const TOKEN = '__TOKEN__';
const H = {'X-Token': TOKEN};

// 图片悬停预览：事件委托，鼠标停在照片图标上浮出大图
document.addEventListener('mouseover', function(e){
  const t = e.target.closest ? e.target.closest('.has-thumb') : null;
  if(!t) return;
  const box = document.getElementById('img-preview');
  if(!box) return;
  box.innerHTML = '<img src="'+t.dataset.thumb+'" alt="">';
  const r = t.getBoundingClientRect();
  let x = r.right + 10, y = Math.min(r.top - 8, window.innerHeight - 290);
  if(x + 275 > window.innerWidth) x = Math.max(8, r.left - 280);
  box.style.left = x + 'px';
  box.style.top = Math.max(8, y) + 'px';
  box.style.display = 'block';
});
document.addEventListener('mouseout', function(e){
  if(e.target.closest && e.target.closest('.has-thumb')){
    const box = document.getElementById('img-preview');
    if(box) box.style.display = 'none';
  }
});
async function saveOwner(){
  const name = document.getElementById('owner-name').value.trim().slice(0, 30);
  try{
    const r = await fetch('/api/owner', {method:'POST',
      headers:Object.assign({'Content-Type':'application/json'}, H),
      body: JSON.stringify({name: name})});
    const j = await r.json();
    if(!j.ok) alert(j.msg || '保存失败');
    else ownerDirty = false;      // 存好了就允许 tick 回写，否则这里会一直挡住
    tick();
  }catch(e){ alert('请求失败：' + e); }
}
// 防连点：同一个动作 1.5 秒内只认第一次。双击按钮、手抖点两下都不会再弹
// 第二个确认框 / 第二个选目录窗口。
function _once(key, ms){
  const now = Date.now();
  if((window['__once_' + key] || 0) > now) return false;
  window['__once_' + key] = now + (ms || 1500);
  return true;
}
async function act(path){
  try{
    const r = await fetch(path, {method:'POST', headers:H});
    const j = await r.json();
    if(!j.ok) alert(j.msg || '操作失败');
    tick();
  }catch(e){ alert('请求失败：' + e); }
}
async function postJSON(path, body){
  const r = await fetch(path, {method:'POST',
    headers: Object.assign({'Content-Type':'application/json'}, H),
    body: JSON.stringify(body || {})});
  const j = await r.json();
  if(!j.ok) throw new Error(j.msg || '操作失败');
  return j;
}
// 这两个在页面里挂了 onchange，之前一直没有实现（改了域名/双栈会被 tick 弹回去）
async function saveDomain(){
  const el = document.getElementById('n-domain'); if(!el) return;
  const host = el.value.trim();
  try{ await postJSON('/api/set-domain', {host: host}); }
  catch(e){ alert('域名没保存上：' + ((e && e.message) || e)); }
  tick();
}
async function saveDual(){
  const el = document.getElementById('n-dual'); if(!el) return;
  try{ await postJSON('/api/set-dualstack', {on: !!el.checked}); }
  catch(e){ alert('双栈没切换成功：' + ((e && e.message) || e)); }
  tick();
}
let roomVideosAt = 0, roomData = null, ownerName = '';
async function loadRoomVideos(force){
  const sel = document.getElementById('room-video');
  if(!sel) return;
  // 同一时刻只允许一次请求：15 秒节流和「额外分享变了强制刷新」可能撞在一起，
  // 两个响应回来的顺序不定，后到的会把先到的盖掉，下拉就闪一下旧名单
  if(roomVideosBusy){ if(force === true) roomVideosPending = true; return; }
  const now = Date.now();
  // 15 秒刷一次：分享目录里删掉/新加的视频很快就跟上了，
  // 又不会因为每 2.5 秒一轮就狂打接口
  if(!force && roomVideosAt && now - roomVideosAt < 15000) return;
  // 正在下拉里挑就不重建（会把已经展开的列表关掉），但要把节流清掉：
  // 不然用户点过一次下拉、焦点留在 select 上，清单就再也不刷新了——
  // 加了额外分享也看不见，看起来像「一起看列表根本没更新」。
  if(force !== true && document.activeElement === sel){ roomVideosAt = 0; return; }
  roomVideosAt = now;
  const keep = sel.value;
  roomVideosBusy = true;
  try{
    const r = await fetch('/api/room/videos', {headers:H});
    const j = await r.json();
    const items = (j && j.items) || [];
    if(!items.length){ sel.innerHTML = '<option value="">没有可播放的视频文件</option>'; return; }
    sel.innerHTML = items.map(function(it){
      let label;
      if(it.kind === 'precache'){
        // 已经转好的成品：源文件可能都不在了，但分片齐全，选中就能直接播
        label = (it.name || '(已缓存)') + ' · 来自预缓存';
      }else{
        // 来源只写「来自额外分享」：别名和文件名本来就一样，再念一遍纯属废话
        const src = it.where === '分享目录' ? '分享目录' : '来自额外分享';
        // 原生下拉的弹层宽度 = 最宽的一条 option：名称截到 30 字，
        // 否则一个 40+ 字的剧集文件夹名能把弹层横向撑出屏幕
        const base = it.name || it.where || '(未命名)';
        const nm = base.length > 30 ? base.slice(0, 29) + '…' : base;
        // 文件夹 = 整季连播，得让人一眼看出来这是「一整个文件夹」而不是一部片
        const ck = it.cached ? ' · 已缓存' : '';
        label = it.kind === 'dir'
          ? (nm + '（' + (it.count || 0) + ' 个视频）· ' + src + ck)
          : (nm + ' · ' + src + ck);
      }
      return '<option value="' + esc(it.path) + '" data-kind="' + esc(it.kind || '') + '">'
           + esc(label) + '</option>';
    }).join('');
    // 重排后把原来选中的那项选回来，别因为一轮刷新把别人挑好的片顶掉
    if(keep && items.some(function(it){ return it.path === keep; })) sel.value = keep;
    tickCfgBadge();     // 首次加载/选中项变化时，把「已缓存」角标补上
  }catch(e){
    if(!sel.options.length || !sel.value){
      sel.innerHTML = '<option value="">读取失败，刷新页面重试</option>';
    }
    roomVideosAt = 0;
  }finally{
    roomVideosBusy = false;
    // 这期间如果又被要求强制刷新（比如刚改完名），补一次
    if(roomVideosPending){ roomVideosPending = false; loadRoomVideos(true); }
  }
}
function fmtT(s){
  s = Math.max(0, Math.floor(s || 0));
  const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), x = s % 60;
  const p = function(n){ return n < 10 ? '0' + n : '' + n; };
  return h ? h + ':' + p(m) + ':' + p(x) : m + ':' + p(x);
}
// ---- 视频配置：选音轨 / 选字幕 / 预缓存 ----------------------------------
// 一部蓝光常有两条音轨（原音 + 国配）、几条字幕。默认只取第一条，
// 想听哪条、要不要字幕，在这里定；定好还能先整片转好，点播放直接秒开。
let cfgFor = '';      // 当前轨道清单对应哪个下拉值（换文件要重读）
let cfgPoll = 0;      // 预缓存进度轮询
let cfgLastSel = '';  // 上次查过缓存状态的文件（下拉值），用来避免每轮都打接口
let cfgHit = false;   // 当前选中的文件+配置是否已有缓存（决定按钮上的「已缓存」角标）
let cfgRunning = false;  // 是否正在预缓存（决定按钮是「预缓存」还是「取消」）

function cfgEl(){ return document.getElementById('cfg-audio'); }
function cfgSubEl(){ return document.getElementById('cfg-sub'); }
function cfgStEl(){ return document.getElementById('cfg-state'); }

function roomCfgOpen(){
  const box = document.getElementById('room-cfg');
  return !!box && box.style.display !== 'none';
}

// 当前选中的是不是「已缓存的成品」（value 形如 precache://...）
function roomSelectedKind(){
  const sel = document.getElementById('room-video');
  if(!sel || sel.selectedIndex < 0) return '';
  const o = sel.options[sel.selectedIndex];
  return (o && o.getAttribute('data-kind')) || '';
}

// 缓存成品的音轨/字幕在转的时候就已经定死，面板里只读，不能再选
function showCfgFixed(){
  cfgHit = true; cfgRunning = false;
  const a = cfgEl(), s = cfgSubEl(), st = cfgStEl();
  const btn = document.getElementById('cfg-pc');
  const wrap = document.getElementById('cfg-bar-wrap');
  if(a){ a.innerHTML = '<option>音轨已固定</option>'; a.disabled = true; }
  if(s){ s.innerHTML = '<option>字幕已固定</option>'; s.disabled = true; }
  if(btn){ btn.textContent = '已缓存'; btn.disabled = true; }
  if(wrap) wrap.style.display = 'none';
  if(st) st.textContent = '这份是转好的成品，直接建房间就能播（音轨/字幕在转的时候定死了）';
  paintCfgBtn();
}

function restoreCfgControls(){
  const a = cfgEl(), s = cfgSubEl(), btn = document.getElementById('cfg-pc');
  if(a) a.disabled = false;
  if(s) s.disabled = false;
  if(btn){ btn.disabled = false; btn.textContent = '预缓存'; }
}

// 「视频配置」按钮上的角标：面板收起来时也能一眼看出这部片已经缓存好。
// 「已缓存」放在文字**左边**，像状态灯一样先看到，再看按钮本身。
function paintCfgBtn(){
  const btn = document.getElementById('room-cfg-btn');
  if(!btn) return;
  const arrow = roomCfgOpen() ? '▴' : '▾';
  btn.innerHTML = (cfgHit
      ? '<span style="color:var(--ok)">已缓存</span><span style="opacity:.55"> · </span>'
      : '')
    + '视频配置 ' + arrow;
  btn.title = cfgHit
    ? '这部片的当前音轨/字幕已经预缓存，播放秒开'
    : '为这部片选音轨、字幕，也可以提前转好';
}

// 选中的视频变了才查一次（15 秒的清单刷新不会造成反复请求）
function tickCfgBadge(){
  const sel = document.getElementById('room-video');
  if(!sel || !sel.value){ cfgLastSel = ''; cfgHit = false; paintCfgBtn(); return; }
  if(roomSelectedKind() === 'precache'){
    cfgLastSel = sel.value; cfgHit = true; paintCfgBtn();
    if(roomCfgOpen()) showCfgFixed();
    return;
  }
  if(sel.value === cfgLastSel && roomCfgOpen()) return;
  cfgLastSel = sel.value;
  refreshCfgState();
}

function cfgValues(){
  const a = cfgEl(), s = cfgSubEl();
  const ai = a && a.value !== '' ? parseInt(a.value, 10) : null;
  const si = s && s.value !== '' ? parseInt(s.value, 10) : null;
  return {audio_index: (ai === null || isNaN(ai)) ? null : ai,
          sub_index:   (si === null || isNaN(si)) ? null : si};
}

function toggleRoomCfg(){
  const box = document.getElementById('room-cfg');
  const btn = document.getElementById('room-cfg-btn');
  if(!box) return;
  const open = box.style.display !== 'none';
  box.style.display = open ? 'none' : 'block';
  paintCfgBtn();
  if(!open){
    // 已转好的成品：音轨/字幕在转码时就定死了，这里只读展示，**绝不能去探源文件**
    // ——源可能早就改名/搬走了，探出来只会是「文件不存在，或不在分享范围内」。
    // 以前漏了这一支，展开面板要先等 ffprobe 超时，然后两个下拉永远卡在「读取中…」。
    if(roomSelectedKind() === 'precache'){ showCfgFixed(); return; }
    // 同一部片的轨道清单已经读过就不再探一遍（ffprobe 要读文件头）；
    // 但缓存状态每次都重新查——可能刚在别处转完了
    const sel = document.getElementById('room-video');
    if(sel && sel.value && cfgFor === sel.value) refreshCfgState();
    else loadRoomTracks();
  }
}

function roomVideoChanged(){
  // 换片了：轨道清单和选择都要重来（不同片的音轨 index 完全不同）
  cfgFor = '';
  cfgLastSel = '';
  if(roomSelectedKind() === 'precache'){ showCfgFixed(); return; }
  restoreCfgControls();
  if(roomCfgOpen()) loadRoomTracks();
  else refreshCfgState();     // 面板收着也要更新按钮上的「已缓存」角标
}

function cfgAudioLabel(t){
  const langs = {jpn:'日语', chi:'中文', eng:'英语', kor:'韩语', und:'未知语言'};
  const nm = t.title ? t.title : (langs[t.lang] || t.lang || '未知语言');
  const bits = [];
  if(t.codec) bits.push(String(t.codec).toUpperCase());
  if(t.channels) bits.push(t.channels + '声道');
  if(t.bitrate) bits.push(Math.round(t.bitrate / 1000) + 'k');
  return nm + (bits.length ? '（' + bits.join(' · ') + '）' : '');
}

function cfgSubLabel(t){
  const langs = {chi:'中文', jpn:'日语', eng:'英语', und:'未知'};
  const nm = t.title ? t.title : (langs[t.lang] || t.lang || '字幕');
  return nm + '（' + String(t.codec || '').toUpperCase() + '）';
}

async function loadRoomTracks(){
  const sel = document.getElementById('room-video');
  const a = cfgEl(), s = cfgSubEl(), st = cfgStEl();
  if(!a || !s || !st) return;
  const p = sel ? sel.value : '';
  if(!p){
    a.innerHTML = '<option value="">先在上方选一个视频</option>';
    s.innerHTML = '<option value="">—</option>';
    st.textContent = '';
    return;
  }
  // 预缓存条目没有「源文件」可探：音轨/字幕已经定死在缓存里了。
  // 兜在这里，任何调用方（换片、展开面板、刷新）都不会再去等一次 ffprobe。
  if(p.indexOf('precache://') === 0){ showCfgFixed(); return; }
  st.textContent = '正在读取音轨与字幕…';
  a.innerHTML = '<option value="">读取中…</option>';
  s.innerHTML = '<option value="">读取中…</option>';
  try{
    const r = await fetch('/api/media/tracks', {method:'POST',
      headers:Object.assign({'Content-Type':'application/json'}, H),
      body: JSON.stringify({path:p})});
    const j = await r.json();
    if(!j.ok){ st.textContent = j.msg || '读取失败'; return; }
    cfgFor = p;
    const audios = j.audio || [], subs = j.subs || [];
    // 音轨：先给「自动（第一条）」，再逐条列出。选「自动」等于不改任何东西，
    // 这样没动配置时建的房间和以前完全一样（缓存也能复用）。
    const aopts = ['<option value="">自动（第一条）</option>'];
    audios.forEach(function(t, i){
      aopts.push('<option value="' + t.index + '">' + esc(cfgAudioLabel(t))
               + (i === 0 ? ' · 第一条' : '') + '</option>');
    });
    a.innerHTML = aopts.join('');
    const sopts = ['<option value="">自动</option>'];
    subs.forEach(function(t){
      sopts.push('<option value="' + t.index + '"' + (t.text ? '' : ' disabled') + '>'
               + esc(cfgSubLabel(t)) + (t.text ? '' : ' · 图形字幕不可用') + '</option>');
    });
    sopts.push('<option value="-1">不加载字幕</option>');
    s.innerHTML = sopts.join('');
    st.textContent = (j.note ? j.note + ' · ' : '')
      + audios.length + ' 条音轨 · ' + subs.length + ' 条字幕';
    refreshCfgState();
  }catch(e){
    st.textContent = '请求失败：' + e;
  }
}

function cfgChanged(){ refreshCfgState(); }

// 把后端返回的任务状态铺到界面上：进度条、百分比、速度、剩余时间、按钮文字。
// 所有状态只有这一个出口，避免「文字和进度条各说各话」。
// 「第几条音轨 / 第几条字幕」——比「日语 + 第 3 条」直观（那个 3 是流号）
const CN_NUM = ['', '一', '二', '三', '四', '五', '六', '七', '八', '九', '十'];
function cfgOrdText(a, s){
  function one(v, head){
    if(v === 'auto') return head + '默认';
    if(v === 'none') return '不要字幕';
    const n = parseInt(v, 10);
    if(!n) return '';
    return head + '第' + (CN_NUM[n] || n) + '条';
  }
  return [one(a, '音轨'), one(s, '字幕')].filter(Boolean).join(' + ');
}

function applyCfgJob(job){
  const st = cfgStEl();
  const btn = document.getElementById('cfg-pc');
  const wrap = document.getElementById('cfg-bar-wrap');
  const bar = document.getElementById('cfg-bar');
  const state = (job && job.state) || 'none';
  const wasRunning = cfgRunning;
  cfgRunning = (state === 'running');
  if(state === 'running'){
    const pct = Math.max(0, Math.min(100, Number(job.pct) || 0));
    if(wrap) wrap.style.display = 'block';
    if(bar) bar.style.width = pct.toFixed(1) + '%';
    const bits = [pct.toFixed(1) + '%'];
    if(job.mbps) bits.push(job.mbps.toFixed(1) + ' MB/s');
    if(job.eta > 1) bits.push('剩余 ' + fmtT(job.eta));
    let line = '预缓存中：' + bits.join(' · ');
    if(pct < 0.5 && job.msg) line = '预缓存中：' + job.msg;
    if(st) st.textContent = line;
    if(btn) btn.textContent = '取消';
    cfgHit = false;
  }else{
    if(wrap) wrap.style.display = 'none';
    if(bar) bar.style.width = '0%';
    if(btn) btn.textContent = '预缓存';
    if(state === 'done'){
      cfgHit = true;
      // 说明用的是哪一套配置：用「第几条」而不是音轨名，和下拉里的顺序对得上
      const cfgTxt = cfgOrdText(job.a_ord, job.s_ord);
      if(st) st.textContent = '✓ 已缓存'
        + (cfgTxt ? '（' + cfgTxt + '）' : '') + ' · 点播放秒开';
    }else if(state === 'cancelled'){
      cfgHit = false;
      if(st) st.textContent = '已取消（没有留下半截缓存）';
    }else if(state === 'error'){
      cfgHit = false;
      if(st) st.textContent = '预缓存失败：' + (job.msg || '未知原因');
    }else{
      cfgHit = false;
      if(st) st.textContent = '未预缓存（第一次播放要等转码）';
    }
  }
  paintCfgBtn();
  // 刚转完一份：预缓存列表立刻刷新，不用等下一轮定时拉到
  if(state === 'done' && wasRunning) loadPrecacheList(true);
}

function scheduleCfgPoll(){
  if(cfgPoll) return;
  // 1 秒一次：后端 ffmpeg 每 0.5 秒吐一次真实进度，
  // 轮询太慢（原来 2.5 秒）会让进度条一顿一顿的。
  cfgPoll = setInterval(async function(){
    const sel = document.getElementById('room-video');
    if(!sel || !sel.value){ clearInterval(cfgPoll); cfgPoll = 0; return; }
    const v = cfgValues();
    try{
      const r = await fetch('/api/media/precache/status', {method:'POST',
        headers:Object.assign({'Content-Type':'application/json'}, H),
        body: JSON.stringify({path:sel.value, audio_index:v.audio_index, sub_index:v.sub_index})});
      const j = await r.json();
      const job = j.job || {};
      applyCfgJob(job);
      if(job.state !== 'running'){ clearInterval(cfgPoll); cfgPoll = 0; }
    }catch(e){ clearInterval(cfgPoll); cfgPoll = 0; }
  }, 1000);
}

async function refreshCfgState(){
  const sel = document.getElementById('room-video');
  if(!sel || !sel.value){ cfgHit = false; paintCfgBtn(); return; }
  // 已缓存的成品没有源文件可探测，状态就是「已缓存」
  if(roomSelectedKind() === 'precache'){ cfgHit = true; paintCfgBtn(); return; }
  const v = cfgValues();
  try{
    const r = await fetch('/api/media/precache/status', {method:'POST',
      headers:Object.assign({'Content-Type':'application/json'}, H),
      body: JSON.stringify({path:sel.value, audio_index:v.audio_index, sub_index:v.sub_index})});
    const j = await r.json();
    const job = j.job || {};
    applyCfgJob(job);
    if(job.state === 'running') scheduleCfgPoll();
  }catch(e){ cfgHit = false; paintCfgBtn(); }
}

// 同一个按钮两件事：没在转就是「预缓存」，在转就是「取消」
function precacheAction(){
  if(cfgRunning) cancelPrecache();
  else precacheNow();
}

async function cancelPrecache(){
  const sel = document.getElementById('room-video');
  const st = cfgStEl(), btn = document.getElementById('cfg-pc');
  if(!sel || !sel.value) return;
  const v = cfgValues();
  if(btn) btn.disabled = true;
  try{
    if(st) st.textContent = '正在取消…';
    const r = await fetch('/api/media/precache/cancel', {method:'POST',
      headers:Object.assign({'Content-Type':'application/json'}, H),
      body: JSON.stringify({path:sel.value, audio_index:v.audio_index, sub_index:v.sub_index})});
    const j = await r.json();
    if(!j.ok){ alert(j.msg || '取消失败'); if(st) st.textContent = ''; }
  }catch(e){ alert('请求失败：' + e); }
  finally{ if(btn) btn.disabled = false; }
}

async function precacheNow(){
  const sel = document.getElementById('room-video');
  const st = cfgStEl(), btn = document.getElementById('cfg-pc');
  if(!sel || !sel.value){ alert('先在上方选一个视频'); return; }
  const v = cfgValues();
  if(!confirm('按当前音轨/字幕把整部片先转好？\\n\\n· 以后点播放秒开，进度条可以随便拖\\n· 视频不重编码（画质不变），只转音频和切片\\n· 要花几分钟，占的空间接近原片\\n\\n之后随时可以清掉。')) return;
  if(btn) btn.disabled = true;
  try{
    const r = await fetch('/api/media/precache', {method:'POST',
      headers:Object.assign({'Content-Type':'application/json'}, H),
      body: JSON.stringify({path:sel.value, audio_index:v.audio_index, sub_index:v.sub_index})});
    const j = await r.json();
    if(!j.ok){ alert(j.msg || '启动失败'); return; }
    applyCfgJob({state:'running', pct:0, msg:'准备中…'});
    scheduleCfgPoll();
  }catch(e){ alert('请求失败：' + e); }
  finally{ if(btn) btn.disabled = false; }
}

// ---- 预缓存视频列表：所有已转好的缓存 + 视频信息 + 删除 -----------------
let pcListAt = 0, pcListBusy = false, pcListPending = false, pcListRendered = false;
let pcListSig = '', pcListData = null;
function pcInfoLine(it){
  const f = it.info || {};
  const bits = [];
  if(f.w && f.h) bits.push(f.w + '×' + f.h);
  if(f.codec) bits.push(f.codec);
  if(f.fps) bits.push((Math.round(Number(f.fps) * 100) / 100) + ' fps');
  const dur = Number(it.duration || f.dur || 0);
  if(dur > 0) bits.push(fmtT(dur));
  if(f.ch) bits.push(f.ch + ' 声道');
  if(f.br) bits.push(Number(f.br).toFixed(1) + ' Mbps');
  return bits.length ? bits.join(' · ') : '暂无视频信息';
}
function pcTrackLine(it){
  let s;
  if(it.s_ord === 'none') s = '不加载';
  else if(it.s_ord === 'auto') s = '自动';
  else if(/^\\d+$/.test(String(it.s_ord || ''))) s = '第 ' + it.s_ord + ' 条';
  else s = it.sub_label || '-';
  if(it.sub_label && it.sub_label.indexOf('第 ') !== 0 && it.sub_label !== '不加载'){
    s += '（' + it.sub_label + '）';
  }
  return '音轨：' + (it.audio_label || '-') + ' ｜ 字幕：' + s;
}
function renderPrecacheList(j){
  pcListData = j || {items: []};
  const box = document.getElementById('pc-list');
  const sum = document.getElementById('pc-sum');
  if(!box) return;
  const items = (pcListData && pcListData.items) || [];
  const sig = items.map(function(it){
    const f = it.info || {};
    return [it.rel, it.src_state, it.size, it.duration, f.w, f.h, f.br,
            it.audio_label, it.sub_label].join('|');
  }).join(';');
  if(sig === pcListSig && pcListRendered) return;
  pcListSig = sig;
  pcListRendered = true;
  if(!items.length){
    box.innerHTML = '<div class="muted" style="font-size:12.5px">还没有预缓存视频。在「一起看」里选好片，展开「视频配置」点「预缓存」。</div>';
    if(sum) sum.textContent = '';
    return;
  }
  box.innerHTML = items.map(function(it){
    const tags = ['<span class="tag sky">' + esc(humanSize(it.size || 0)) + '</span>'];
    if(it.src_state === 'changed') tags.push('<span class="tag red">源已变 · 会重转</span>');
    else if(it.src_state === 'missing') tags.push('<span class="tag gray">源文件不在</span>');
    const foot = [];
    if(it.src_name) foot.push('源：' + it.src_name);
    if(it.created) foot.push('缓存于 ' + it.created);
    foot.push('目录：' + it.rel);
    return '<div class="pcitem"><div class="pcbody">'
      + '<div class="row" style="gap:6px"><span class="pcname">' + esc(it.film)
      + '</span>' + tags.join('') + '</div>'
      + '<div class="pcmeta">' + esc(pcInfoLine(it)) + '</div>'
      + '<div class="pcmeta">' + esc(pcTrackLine(it)) + '</div>'
      + '<div class="pcmeta">' + esc(foot.join(' · ')) + '</div>'
      + '</div>'
      + '<button class="btn warn" style="flex:0 0 auto;padding:4px 10px" data-rel="'
      + esc(it.rel) + '" onclick="deletePrecache(this.dataset.rel)">删除</button></div>';
  }).join('');
  if(sum) sum.textContent = '共 ' + items.length + ' 份 · 合计 '
    + humanSize(pcListData.total || 0) + ' · 预缓存目录 ' + (pcListData.root || '');
}
async function loadPrecacheList(force){
  if(pcListBusy){ if(force === true) pcListPending = true; return; }
  const now = Date.now();
  if(!force && pcListAt && now - pcListAt < 15000) return;
  pcListAt = now;
  pcListBusy = true;
  try{
    const r = await fetch('/api/media/precache/list', {headers:H});
    const j = await r.json();
    if(!j.ok) throw new Error(j.msg || '读取失败');
    renderPrecacheList(j);
  }catch(e){
    pcListAt = 0;
    const box = document.getElementById('pc-list');
    if(box && !pcListRendered) box.innerHTML = '<div class="muted" style="font-size:12.5px">预缓存列表读取失败，稍后自动重试</div>';
  }finally{
    pcListBusy = false;
    if(pcListPending){ pcListPending = false; loadPrecacheList(true); }
  }
}
async function deletePrecache(rel){
  if(!rel || !_once('pcdelete')) return;
  const it = ((pcListData && pcListData.items) || []).find(function(x){ return x.rel === rel; });
  const nm = it ? (it.film + ' / ' + it.sel) : rel;
  if(!confirm('删除这份预缓存？\\n\\n' + nm + '\\n\\n只删转好的缓存，不会动原视频；以后要秒开需要重新预缓存。')) return;
  try{
    const r = await fetch('/api/media/precache/delete', {method:'POST',
      headers:Object.assign({'Content-Type':'application/json'}, H),
      body: JSON.stringify({rel: rel})});
    const j = await r.json();
    if(!j.ok){ alert(j.msg || '删除失败'); return; }
    loadPrecacheList(true);
    loadRoomVideos(true);     // 源还在的条目摘掉「已缓存」标记；precache:// 条目退场
    refreshCfgState();        // 当前选中这部片的「已缓存」角标跟着更新
  }catch(e){ alert('请求失败：' + e); }
}

async function createRoom(){
  const sel = document.getElementById('room-video');
  const p = sel ? sel.value : '';
  if(!p){ alert('先在左边选一个视频'); return; }
  const ti = document.getElementById('room-title');
  const title = ti ? ti.value.trim().slice(0, 40) : '';
  const cfg = cfgValues();      // 视频配置里选的音轨/字幕（没开面板就是「自动」）
  const norm = v => (v === undefined || v === null || v === '' ? null : v);
  const sameFile = !!(roomData && roomData.path && roomData.path === p);
  // 缓存成品的音轨/字幕是固定的，没有「改了配置」这回事，只比路径
  const sameCfg = sameFile && (roomSelectedKind() === 'precache'
      || (norm(roomData.audio_index) === cfg.audio_index
          && norm(roomData.sub_index) === cfg.sub_index));
  if(sameFile && sameCfg){
    // 同一个条目 + 同一套音轨/字幕：只是改片名，不重建、不换链接、
    // 不打断正在看的人；片名没变就不用动
    const shown = title || (roomData.file || '');
    if(roomData.name === shown){
      alert('现在播的就是这个。要换就选另一个，再点「换成这部」；要改片名就改下面的片名框。');
      return;
    }
    try{
      const r = await fetch('/api/room/rename', {method:'POST',
        headers:Object.assign({'Content-Type':'application/json'}, H),
        body: JSON.stringify({title:title})});
      const j = await r.json();
      if(!j.ok){ alert(j.msg || '改片名失败'); return; }
      tick();
    }catch(e){ alert('请求失败：' + e); }
    return;
  }else if(roomData){
    // 换片、或者换了音轨/字幕：都得重建。换了音轨还走「改片名」那条路，
    // 房间看起来没动、实际声音还是老的——这是最容易踩的坑。
    const why = sameFile
      ? '你改了音轨/字幕，需要重建房间才会生效：正在看的人会断开，旧链接立刻失效。继续？'
      : '换片会结束当前房间：正在看的人会断开，旧链接立刻失效。继续？';
    if(!confirm(why)) return;
  }
  try{
    const r = await fetch('/api/room/create', {method:'POST',
      headers:Object.assign({'Content-Type':'application/json'}, H),
      body: JSON.stringify({path:p, title:title,
                            audio_index:cfg.audio_index, sub_index:cfg.sub_index})});
    const j = await r.json();
    if(!j.ok){
      // 多半是文件刚被删/改名：立刻重拉清单，把这一项从下拉里去掉
      loadRoomVideos(true);
      alert(j.msg || '创建失败');
      return;
    }
    tick();
  }catch(e){ alert('请求失败：' + e); }
}
function roomText(){
  const R = roomData;
  if(!R || !R.urls) return '';
  return '你好，' + (ownerName ? '「' + ownerName + '」' : '') + '邀请你一起看《' + R.name + '》\\n\\n'
    + R.urls.watch + '\\n\\n复制以上链接到浏览器打开。';
}
function openRoom(){
  if(!(roomData && roomData.urls)) return;
  var bridge = window.zerolfsShell;
  if(bridge && bridge.openParty){
    // 桌面壳里：房主一起看开在应用自己的窗口里；观众链接不变。
    bridge.openParty(roomData.urls.local || roomData.urls.host).then(function(res){
      if(res && res.ok === false) alert(res.msg || '打开一起看窗口失败');
    }).catch(function(e){ alert('打开一起看窗口失败：' + ((e && e.message) || e)); });
    return;
  }
  window.open(roomData.urls.host, '_blank');
}
function copyRoom(){
  const t = roomText();
  if(!t) return;
  copyText(t).then(function(ok){
    if(!ok) prompt('复制失败，手动复制这段：', t);
  });
}
async function stopRoom(){
  if(!_once('stoproom')) return;
  if(!confirm('结束这个房间？链接会立刻失效，正在看的人会断开。')) return;
  try{
    const r = await fetch('/api/room/stop', {method:'POST', headers:H});
    const j = await r.json();
    if(!j.ok) alert(j.msg || '操作失败');
    tick();
  }catch(e){ alert('请求失败：' + e); }
}
let roomSig = '';
function renderRoom(R){
  roomData = R || null;
  const pick = document.getElementById('room-pick');
  const live = document.getElementById('room-live');
  const btn = document.getElementById('room-btn');
  const hint = document.getElementById('room-hint');
  if(!pick || !live) return;
  if(!R){
    roomSig = '';
    live.style.display = 'none';
    live.innerHTML = '';
    if(btn) btn.textContent = '创建房间';
    if(hint) hint.style.display = '';
    if(hint) hint.textContent = '链接发给朋友，他们点开自动跟上你的进度。选文件夹就是整季连播'
      + '（房主进房间后右侧能换集），选单个文件就是一部片。';
    loadRoomVideos(false);
    return;
  }
  live.style.display = '';
  // 房间开着的时候选择框也留着：想换一部就不用先点「结束」再重来
  const ti = document.getElementById('room-title');
  // 刷新页面后把当前片名回填到输入框，换片时不会把自定义片名弄丢
  if(ti && !ti.value && document.activeElement !== ti
     && R.title && R.title !== R.file) ti.value = R.title;
  if(btn) btn.textContent = '换成这部';
  // 房间开着时不再摆那行「正在播《…》」的提醒（占地方，也不常看）
  if(hint){ hint.textContent = ''; hint.style.display = 'none'; }
  loadRoomVideos(false);
  const ms = R.members || [];
  // 成员姓名也进签名：房主/观众改昵称后，在线成员列表要跟着重绘
  const sig = [R.rid, R.ver, R.playing, R.name, R.ep,
               ms.map(function(m){ return m.name + (m.host ? '~' : '') + '|' + (m.ip || ''); }).join(',')].join('|');
  if(sig !== roomSig){
    roomSig = sig;
    live.innerHTML =
      '<div style="word-break:break-all;font-size:13.5px">' + esc(R.name) + '</div>'
      + '<div class="row" style="justify-content:space-between;margin-top:8px">'
        + '<div style="display:flex;align-items:center;gap:7px;font-size:13px">'
          + '<span class="dotblink" style="width:7px;height:7px;border-radius:50%;background:var(--ok);display:inline-block"></span>'
          + '进行中 · ' + ms.length + ' 人在线</div>'
        + '<span class="mono" style="font-size:13px" id="room-clock"></span>'
      + '</div>'
      + ((R.eps && R.eps.length > 1)
          ? '<div class="muted" style="font-size:12.5px;margin-top:2px">第 ' + ((R.ep || 0) + 1)
            + ' 集 / 共 ' + R.eps.length + ' 集 · ' + esc(R.file || '') + '</div>'
          : '')
      + '<div class="muted" style="font-size:12.5px;margin-top:4px">'
        + (ms.length ? ms.map(function(m){
              var t = esc(m.name) + (m.host ? '（房主）' : '');
              if (m.ip) {
                t += ' <span class="mono" style="font-size:11.5px">' + esc(m.ip) +
                     (m.region ? '·' + esc(m.region) : '') + '</span>';
              }
              return t;
            }).join('<br>')
                     : '还没有人进来')
      + '</div>'
      + '<div class="row" style="margin-top:12px">'
        + '<button class="btn" onclick="openRoom()">进入房间</button>'
        + '<button class="btn ghost" onclick="copyRoom()">复制链接</button>'
        + '<button class="btn warn" onclick="stopRoom()">结束</button>'
      + '</div>';
  }
  const c = document.getElementById('room-clock');
  if(c) c.textContent = fmtT(R.playing ? (R.t + Math.max(0, Date.now()/1000 - R.wall) * R.rate) : R.t);
}
function copyText(t){
  if(window.zerolfsShell && window.zerolfsShell.copyText){
    return window.zerolfsShell.copyText(t).then(function(ok){ return !!ok; },
                                              function(){ return false; });
  }
  if(navigator.clipboard && window.isSecureContext){
    return navigator.clipboard.writeText(t).then(function(){ return true; },
                                                 function(){ return false; });
  }
  try{
    const ta = document.createElement('textarea');
    ta.value = t;
    ta.setAttribute('readonly', '');
    ta.style.position = 'fixed';
    ta.style.top = '-1000px';
    ta.style.opacity = '0';
    document.body.appendChild(ta);
    ta.select();
    ta.setSelectionRange(0, t.length);
    const ok = document.execCommand('copy');
    document.body.removeChild(ta);
    return Promise.resolve(ok);
  }catch(e){
    return Promise.resolve(false);
  }
}
function copyIt(t, el){
  copyText(t).then(function(ok){
    if(!ok){
      window.prompt('自动复制被浏览器拦截了，请按 Ctrl+C 复制：', t);
      return;
    }
    const b = el || (window.event && window.event.target);
    if(!b || !b.textContent) return;
    const old = b.textContent;
    b.textContent = '已复制';
    setTimeout(function(){ b.textContent = old; }, 1200);
  });
}
async function shareText(code, url){
  // 拿「问候 + 链接 + 文件清单」整段文案；接口不通就退回只复制链接（总比什么都没有强）
  try{
    const r = await fetch('/api/share-text', {method:'POST',
      headers:Object.assign({'Content-Type':'application/json'}, H),
      body: JSON.stringify({code: code || '', url: url || ''})});
    const j = await r.json();
    if(j && j.ok && j.text) return j.text;
  }catch(e){}
  return url || '';
}
function copyShare(code, url, el){
  shareText(code, url).then(function(t){ copyIt(t, el); });
}
const lastHTML = {};
function hasSelectionIn(el){
  // 只有「选区落在这个元素里」才跳过重绘。以前是全页有任何选区就整轮停更，
  // 复制链接后（选区还在）新口令能一直不出现。
  if(!el) return false;
  const sel = window.getSelection && window.getSelection();
  if(!sel || !sel.rangeCount || String(sel).length === 0) return false;
  try{
    const r = sel.getRangeAt(0);
    return el.contains(r.startContainer) || el.contains(r.endContainer);
  }catch(e){ return true; }   // 拿不准就保守跳过这一轮
}
function setHTML(id, html){
  const el = document.getElementById(id);
  if(!el) return false;
  if(lastHTML[id] === html) return false;          // 内容没变，不重绘
  if(hasSelectionIn(el)) return false;             // 正在选这个区域里的文字，这一轮先不动
  el.innerHTML = html;
  lastHTML[id] = html;
  return true;
}
function setText(id, text){
  const el = document.getElementById(id);
  if(!el) return false;
  const t = String(text);
  if(el.textContent === t) return false;
  if(hasSelectionIn(el)) return false;
  el.textContent = t;
  return true;
}
function esc(s){return String(s).replace(/[&<>"']/g,function(c){
  return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];});}
function humanSize(n){
  const u = ['B','KB','MB','GB','TB'];
  let i = 0;
  while(n >= 1024 && i < u.length - 1){ n /= 1024; i++; }
  return (i === 0 ? n.toFixed(0) : n.toFixed(1)) + ' ' + u[i];
}
function fmtSpeed(bps){
  bps = bps || 0;
  if(bps >= 1048576) return (bps/1048576).toFixed(1) + ' MB/s';
  if(bps >= 1024) return (bps/1024).toFixed(0) + ' KB/s';
  return bps.toFixed(0) + ' B/s';
}
function fmtDur(s){
  s = Math.max(0, Number(s) || 0);
  if(s >= 86400) return Math.floor(s/86400) + ' 天 ' + Math.floor((s%86400)/3600) + ' 小时';
  if(s >= 3600) return Math.floor(s/3600) + ' 小时 ' + Math.floor((s%3600)/60) + ' 分';
  if(s >= 60) return Math.floor(s/60) + ' 分 ' + Math.round(s%60) + ' 秒';
  return s.toFixed(1) + ' 秒';
}
function fmtClock(ts){
  try{ return new Date(ts*1000).toLocaleTimeString('zh-CN', {hour12:false}); }catch(e){ return ''; }
}
function fmtLeft(s){
  s = Math.max(0, Number(s) || 0);
  if(s <= 0) return '即将失效';
  if(s < 60) return '不到 1 分钟';
  if(s < 3600) return Math.floor(s/60) + ' 分钟';
  if(s < 86400) return Math.floor(s/3600) + ' 小时';
  return Math.floor(s/86400) + ' 天';
}
function baseName(p){
  const i = Math.max(p.lastIndexOf('/'), p.lastIndexOf(String.fromCharCode(92)));
  return i >= 0 ? p.slice(i + 1) : p;
}
function scopeText(t){
  if(t.session) return '常驻口令 · 全部权限';
  if(!t.scopes || !t.scopes.length){
    // 没有权限但带留言 = 纯文字链接，不是失效
    return (t.note && String(t.note).trim()) ? '仅留言（打开只看到这段话）' : '权限已空（链接失效）';
  }
  const noPlay = t.noplay || [];
  return t.scopes.map(function(s){
    let n;
    if(s === 'share') n = '分享目录';
    else if(s === 'upload') n = '可上传';
    else if(s.indexOf('extra:') === 0) n = baseName(s.slice(6));
    else n = s;
    return n + (noPlay.indexOf(s) >= 0 ? '（禁播）' : '');
  }).join('、');
}
function addrRow(lbl, url){
  return '<div class="addr"><span class="lbl">'+lbl+'</span>'+
    '<span class="val mono">'+esc(url)+'</span>'+
    '<button class="btn ghost" data-u="'+esc(url)+'" onclick="copyIt(this.dataset.u, this)">复制</button></div>';
}
function tokRow(t, bases, qlimit){
  // 「下载一次」和「有效期」可以同时存在：以前只显示次数，有效期被悄悄藏掉了
  let desc = '固定口令（config.json 里写的）';
  if(!t.session){
    const parts = [];
    if(t.uses > 0) parts.push('剩 ' + t.uses + ' 次');
    if(t.expires) parts.push('剩 ' + fmtLeft(t.left));
    desc = parts.length ? parts.join(' · ') : '永久';
  }
  let links = '';
  bases.forEach(function(b){
    const url = b.url + (t.code ? ('?k=' + encodeURIComponent(t.code)) : '');
    links += '<div class="row" style="margin-top:5px">'+
      '<span class="pill">'+esc(b.short || b.label)+'</span>'+
      '<span class="mono" style="flex:1;min-width:0;font-size:12px">'+esc(url)+'</span>'+
      '<button class="btn ghost" data-u="'+esc(url)+'" data-c="'+esc(t.code || '')+
      '" onclick="copyShare(this.dataset.c, this.dataset.u, this)" title="复制整段分享文案（含文件清单）">复制</button></div>';
  });
  return '<div class="tok"><div class="row" style="justify-content:space-between;align-items:flex-start">'+
    '<div style="flex:1;min-width:0">'+
    '<span class="code">'+esc(t.code)+'</span> <span class="tag gray">'+desc+'</span>'+
    (t.label && ['下载一次','永久','自定义'].indexOf(t.label) < 0
      ? ' <span class="tag sky">'+esc(t.label)+'</span>' : '')+
    '<div class="meta">'+esc(scopeText(t))+'</div>'+
    (qlimit && t.today_upload
      ? '<div class="meta">今日上传 ' + humanSize(t.today_upload) + ' / ' + humanSize(qlimit) + '</div>' : '')+
    (t.note ? '<div class="meta" style="white-space:pre-wrap">留言：'+esc(t.note)+'</div>' : '')+
    links+
    '</div><div style="padding-left:8px">'+
    (t.session ? '' :
      '<div class="row" style="justify-content:flex-end">'+
      '<button class="btn ghost" data-c="'+esc(t.code)+'" onclick="editScopes(this.dataset.c)">权限</button>'+
      '<button class="btn warn" data-c="'+esc(t.code)+'" onclick="revoke(this.dataset.c)">作废</button>'+
      '</div>')+
    '</div></div></div>';
}
const ICO_FOLDER = '<svg class="kindico" viewBox="0 0 16 16" width="15" height="15" aria-hidden="true"><path d="M1.6 4.2A1.2 1.2 0 0 1 2.8 3h3.1l1.3 1.6h5.9a1.2 1.2 0 0 1 1.2 1.2v6A1.2 1.2 0 0 1 13.1 13H2.8A1.2 1.2 0 0 1 1.6 11.8z" fill="var(--link)" stroke="var(--sapphire)" stroke-width=".8"/></svg>';
const ICO_FILE = '<svg class="kindico" viewBox="0 0 16 16" width="15" height="15" aria-hidden="true"><path d="M4 1.5h5.2l3.3 3.3V14a.8.8 0 0 1-.8.8H4a.8.8 0 0 1-.8-.8V2.3A.8.8 0 0 1 4 1.5z" fill="none" stroke="var(--link)" stroke-width="1.1"/><path d="M9.2 1.5v3.3h3.3" fill="none" stroke="var(--link)" stroke-width="1.1"/></svg>';
function extraRow(e){
  const isDir = e.kind !== 'file';
  const miss = !!e.missing;
  // 文件夹照旧；单个文件按类型标：视频文件 / 音频文件 / 图片文件 / 压缩包 / 文档 / 其他文件
  const desc = miss ? '文件不在了（已改名或删除）'
    : (isDir ? ('文件夹 · ' + e.count + ' 个文件') : (e.ftype || '其他文件'));
  let name;
  const dname = shortName(baseName(e.path), 30);
  const deadStyle = miss ? ' style="opacity:.55;text-decoration:line-through"' : '';
  if(isDir){
    name = '<span class="sname" style="cursor:pointer"'+deadStyle+' data-p="'+esc(e.path)+
      '" onclick="toggleBrowse(this.dataset.p)" title="点开浏览内容">'+esc(dname)+'</span>';
  } else {
    const src = '/api/file?path=' + encodeURIComponent(e.path) + '&t=' + encodeURIComponent(TOKEN);
    name = '<span class="sname" style="cursor:pointer"'+deadStyle+' data-src="'+esc(src)+
      '" onclick="window.open(this.dataset.src)" title="点开预览">'+esc(dname)+'</span>';
  }
  return '<div class="tok"><div class="row" style="justify-content:space-between">'+
    '<div style="flex:1;min-width:0">'+(isDir?ICO_FOLDER:kindIcon(baseName(e.path), e))+ name + ' '+
    '<span class="tag '+(miss?'red':(isDir?'amber':'blue'))+'">'+desc+'</span>'+
    '<div class="meta mono" style="font-size:12px">'+esc(e.path)+'</div></div>'+
    '<div class="row" style="flex:0 0 auto">'+
    (miss ? '' : '<button class="btn ghost" data-p="'+esc(e.path)+'" onclick="openPath(this.dataset.p)">打开</button>')+
    '<button class="btn warn" data-p="'+esc(e.path)+'" onclick="removeExtra(this.dataset.p)">移除</button>'+
    '</div></div>' + ((isDir && !miss) ? browseRows(e.path, 14) : '');
}
function smooth(hist){
  return hist.map(function(v, i){
    const p = (hist[i-1] !== undefined) ? hist[i-1] : v;
    const n = (hist[i+1] !== undefined) ? hist[i+1] : v;
    return p*0.25 + v*0.5 + n*0.25;
  });
}
function drawCurve(hist){
  const c = document.getElementById('ac-chart');
  if(!c || !c.getContext) return;
  const w = c.clientWidth || 420, h = 70;
  if(c.width !== w) c.width = w;
  if(c.height !== h) c.height = h;
  const g = c.getContext('2d');
  const tok = function(n){ return getComputedStyle(document.documentElement).getPropertyValue(n).trim(); };
  g.clearRect(0, 0, w, h);
  g.strokeStyle = 'rgba(169,211,255,.18)';
  g.beginPath(); g.moveTo(0, h-0.5); g.lineTo(w, h-0.5); g.stroke();
  const pts = smooth(hist || []);
  if(pts.length < 2){
    g.fillStyle = tok('--muted'); g.font = '11px sans-serif';
    g.fillText('速度曲线（开始下载后出现）', 8, 16);
    return;
  }
  const peak = Math.max.apply(null, pts);
  const max = peak * 1.15 || 1;
  const px = function(i){ return i * (w / (pts.length - 1)); };
  const py = function(v){ return h - 6 - (v / max) * (h - 14); };
  g.beginPath();
  pts.forEach(function(v, i){ i ? g.lineTo(px(i), py(v)) : g.moveTo(px(0), py(v)); });
  g.strokeStyle = tok('--link'); g.lineWidth = 1.6; g.stroke();
  g.lineTo(px(pts.length-1), h-6); g.lineTo(0, h-6); g.closePath();
  g.fillStyle = 'rgba(169,211,255,.12)'; g.fill();
  g.font = '10.5px sans-serif';
  g.fillStyle = tok('--muted');
  g.fillText('峰值 ' + fmtSpeed(peak), 4, 12);
  const label = '当前 ' + fmtSpeed(pts[pts.length-1]);
  g.fillText(label, w - g.measureText(label).width - 4, 12);
}
function ipLabel(ip, region){
  // 完整显示（Natter 前缀照常），点击复制的是纯 IP
  const pure = ip.replace(/^Natter\u00b7/, '');
  let s = '<span class="ipfull mono" title="点击复制 IP" data-ip="'+esc(pure)+'" '+
          'onclick="copyIt(this.dataset.ip, this)">'+esc(ip)+'</span>';
  if(region) s += ' <span class="muted">(' + esc(region) + ')</span>';
  return s;
}
function renderShareItems(items){
  let h = '', more = 0;
  (items || []).forEach(function(it){
    if(it.more){ more = it.more; return; }
    if(it.dir){
      h += '<div class="sitem" onclick="toggleBrowse(this.dataset.p)" data-p="'+esc(it.path)+'">'+
        ICO_FOLDER +
        '<span class="sname" style="cursor:pointer">'+esc(it.name)+'</span>'+
        '<span class="meta mono">'+(it.count + (it.count_capped ? '+' : '') + ' 项')+'</span></div>' +
        browseRows(it.path, 14);
    } else {
      const src = '/api/file?path=' + encodeURIComponent(it.path) + '&t=' + encodeURIComponent(TOKEN);
      h += '<div class="sitem">'+kindIcon(it.name, it)+
        '<span class="sname" style="cursor:pointer" data-src="'+esc(src)+'" onclick="window.open(this.dataset.src)">'+esc(shortName(it.name))+'</span>'+
        '<span class="meta mono">'+humanSize(it.size)+'</span></div>';
    }
  });
  if(more) h += '<div class="muted" style="font-size:12px">…还有 ' + more + ' 项未列出</div>';
  setHTML('share-items', h || '<div class="muted" style="font-size:12.5px">分享目录是空的</div>');
}
let browseCache = {};
const browseAt = {};
const expandedDirs = {};
async function toggleBrowse(p, ev){
  if(ev) ev.stopPropagation();
  if(expandedDirs[p]){ expandedDirs[p] = false; tick(); return; }
  expandedDirs[p] = true;
  // 缓存 5 秒过期：以前是「取过一次就永久用」，往目录里加了文件，
  // 收起再展开还是旧列表，只能刷新整页。
  const fresh = browseCache[p] !== undefined && (Date.now() - (browseAt[p] || 0) < 5000);
  if(!fresh){
    browseCache[p] = null;   // 读取中
    tick();                  // 先把「读取中…」画出来，别等请求回来才有反馈
    try{
      const r = await fetch('/api/browse?path=' + encodeURIComponent(p), {headers:H});
      const j = await r.json();
      if(!r.ok || !j.ok){
        // 目录被删/没权限/接口报错：以前一律当空文件夹，看着像文件没了
        browseCache[p] = {err: (j && j.msg) || ('读取失败（HTTP ' + r.status + '）')};
      }else{
        browseCache[p] = j.items || [];
      }
    }catch(e){ browseCache[p] = {err: '读取失败：网络断了？'}; }
    browseAt[p] = Date.now();
  }
  tick();
}
function browseRows(path, depth){
  if(!expandedDirs[path]) return '';
  const items = browseCache[path];
  let h = '<div class="ssub">';
  if(items === null) h += '<div class="muted" style="font-size:12px">读取中…</div>';
  else if(items && items.err) h += '<div class="muted" style="font-size:12px;color:var(--err)">'+esc(items.err)+'</div>';
  else if(!items.length) h += '<div class="muted" style="font-size:12px">（空文件夹）</div>';
  else items.forEach(function(it){
    if(it.note_only){
      h += '<div class="sitem" style="padding-left:'+depth+'px">'+
        '<span class="muted" style="font-size:12px">'+esc(it.name)+'</span></div>';
      return;
    }
    if(it.dir){
      h += '<div class="sitem" style="padding-left:'+depth+'px" onclick="toggleBrowse(this.dataset.p)" data-p="'+esc(it.path)+'">'+
        ICO_FOLDER +
        '<span class="sname" style="cursor:pointer">'+esc(it.name)+'</span>'+
        '<span class="meta mono">文件夹</span></div>' + browseRows(it.path, depth+14);
    } else {
      const src = '/api/file?path=' + encodeURIComponent(it.path) + '&t=' + encodeURIComponent(TOKEN);
      h += '<div class="sitem" style="padding-left:'+depth+'px">'+kindIcon(it.name, it)+
        '<span class="sname" style="cursor:pointer" data-src="'+esc(src)+'" onclick="window.open(this.dataset.src)">'+esc(shortName(it.name))+'</span>'+
        '<span class="meta mono">'+humanSize(it.size)+'</span></div>';
    }
  });
  return h + '</div>';
}
const ICO_PHOTO = '<svg class="kindico" viewBox="0 0 16 16" width="15" height="15" aria-hidden="true">'+
  '<rect x="1.7" y="1.9" width="12.6" height="12.2" rx="1.6" fill="none" stroke="var(--link)" stroke-width="1.1"/>'+
  '<circle cx="5.3" cy="5.5" r="1.35" fill="none" stroke="var(--link)" stroke-width="1"/>'+
  '<path d="M2.5 12.6 L6 9.2 L8.8 11.7 L11 9.7 L13.6 12.2" fill="none" stroke="var(--link)" stroke-width="1.1"/></svg>';
const ICO_VIDEO = '<svg class="kindico" viewBox="0 0 16 16" width="15" height="15" aria-hidden="true">'+
  '<rect x="1.9" y="2.6" width="12.2" height="10.8" rx="1.6" fill="none" stroke="var(--link)" stroke-width="1.1"/>'+
  '<path d="M6.7 5.9 L10.8 8 L6.7 10.1 Z" fill="var(--link)" stroke="none"/></svg>';
const ICO_AUDIO = '<svg class="kindico" viewBox="0 0 16 16" width="15" height="15" aria-hidden="true">'+
  '<path d="M5.8 12.3 V4.7 L11.4 3.7 V11.3" fill="none" stroke="var(--link)" stroke-width="1.1"/>'+
  '<circle cx="4.4" cy="12.3" r="1.45" fill="none" stroke="var(--link)" stroke-width="1.1"/>'+
  '<circle cx="10" cy="11.3" r="1.45" fill="none" stroke="var(--link)" stroke-width="1.1"/></svg>';
const ICO_ARCHIVE = '<svg class="kindico" viewBox="0 0 16 16" width="15" height="15" aria-hidden="true">'+
  '<rect x="3.1" y="1.9" width="9.8" height="12.2" rx="1.3" fill="none" stroke="var(--link)" stroke-width="1.1"/>'+
  '<path d="M8 2.7 V5.6" fill="none" stroke="var(--link)" stroke-width="1.1" stroke-dasharray="1.2 1.2"/>'+
  '<rect x="6.8" y="5.6" width="2.4" height="2.8" rx="0.4" fill="none" stroke="var(--link)" stroke-width="1"/>'+
  '<path d="M5.2 10.2 H10.8 M5.2 12 H9.4" fill="none" stroke="var(--link)" stroke-width="1.1"/></svg>';
const ICO_DOC = '<svg class="kindico" viewBox="0 0 16 16" width="15" height="15" aria-hidden="true">'+
  '<path d="M4 1.5h5.2l3.3 3.3V14a.8.8 0 0 1-.8.8H4a.8.8 0 0 1-.8-.8V2.3A.8.8 0 0 1 4 1.5z" fill="none" stroke="var(--link)" stroke-width="1.1"/>'+
  '<path d="M9.2 1.5v3.3h3.3" fill="none" stroke="var(--link)" stroke-width="1.1"/>'+
  '<path d="M5.6 7.4 H10.4 M5.6 9.6 H10.4 M5.6 11.8 H8.6" fill="none" stroke="var(--link)" stroke-width="1"/></svg>';
function catOf(name){
  const e = (name.slice(name.lastIndexOf('.')+1) || '').toLowerCase();
  if(['jpg','jpeg','png','gif','webp','bmp','avif'].indexOf(e) >= 0) return 'img';
  if(['mp4','mkv','mov','avi','webm','flv','wmv','m4v','ts'].indexOf(e) >= 0) return 'video';
  if(['mp3','flac','wav','ogg','m4a','aac'].indexOf(e) >= 0) return 'audio';
  if(['zip','rar','7z','gz','tar','iso','cab'].indexOf(e) >= 0) return 'archive';
  if(['txt','md','pdf','doc','docx','xls','xlsx','ppt','pptx','csv'].indexOf(e) >= 0) return 'doc';
  return 'other';
}
function kindIcon(name, it){
  const c = catOf(name);
  if(c === 'img') return thumbTag(it || {path: ''});
  if(c === 'video') return ICO_VIDEO;
  if(c === 'audio') return ICO_AUDIO;
  if(c === 'archive') return ICO_ARCHIVE;
  if(c === 'doc') return ICO_DOC;
  return ICO_FILE;
}
function thumbTag(it){
  // 图片：专用照片图标，悬停浮出大图预览；点击文件名看原图
  const src = '/api/thumb?path=' + encodeURIComponent(it.path) + '&t=' + encodeURIComponent(TOKEN);
  return '<span class="has-thumb" data-thumb="'+esc(src)+'">'+ICO_PHOTO+'</span>';
}
function fmtDateTime(ts){
  try{
    const d = new Date(ts * 1000);
    const p = function(n){ return (n < 10 ? '0' : '') + n; };
    return d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate()) + ' '
         + p(d.getHours()) + ':' + p(d.getMinutes()) + ':' + p(d.getSeconds());
  }catch(e){ return ''; }
}
let uploadSeen = null, uploadPopupQueue = [], uploadReplyNow = null;
function replySig(u){
  return [u.time, u.ip || '', (u.files || []).join('\u0001'), u.text || ''].join('|');
}
function noteUploads(items){
  const list = (items || []).slice().reverse();     // 日志是新→旧，弹窗按到达顺序排队
  const sigs = list.map(replySig);
  if(uploadSeen === null){ uploadSeen = new Set(sigs); return; }  // 首次加载只建基线，旧记录不弹
  let fresh = false;
  list.forEach(function(u, i){
    if(!uploadSeen.has(sigs[i])){ uploadSeen.add(sigs[i]); uploadPopupQueue.push(u); fresh = true; }
  });
  if(uploadSeen.size > 400) uploadSeen = new Set(Array.from(uploadSeen).slice(-200));
  if(fresh && !uploadReplyNow) showNextReplyPopup();
}
function replyRegion(u){
  let loc = u.location || '', isp = u.isp || '';
  if((!loc || !isp) && u.region){
    const parts = String(u.region).split(' · ');
    if(!loc) loc = parts[0] || '';
    if(!isp && parts.length > 1) isp = parts.slice(1).join(' · ');
  }
  if(!loc) loc = (u.ip === '127.0.0.1' || u.ip === '::1') ? '本机' : '未知';
  if(!isp) isp = '未知';
  return {loc: loc, isp: isp};
}
function showNextReplyPopup(){
  if(uploadReplyNow) return;
  const u = uploadPopupQueue.shift();
  if(!u) return;
  uploadReplyNow = u;
  const who = replyRegion(u);
  setText('reply-ip', u.ip || '未知');
  setText('reply-isp', who.isp || '未知');
  setText('reply-loc', who.loc || '未知');
  setText('reply-time', fmtDateTime(u.time));
  const text = String(u.text || '');
  const sec = document.getElementById('reply-text-sec');
  if(sec) sec.style.display = text ? '' : 'none';
  const te = document.getElementById('reply-text');
  if(te) te.textContent = text;
  const files = u.files || [];
  let fh = '';
  if(files.length){
    files.forEach(function(f){
      fh += '<div class="reply-file"><span class="rdot"></span><span>' + esc(f) + '</span></div>';
    });
  }else{
    fh = '<div class="muted" style="font-size:13px">这次没有上传文件</div>';
  }
  const fb = document.getElementById('reply-files');
  if(fb) fb.innerHTML = fh;
  const cp = document.getElementById('reply-copy');
  if(cp){ cp.disabled = !text; cp.title = text ? '' : '这次没有文字回复'; cp.textContent = '复制文字'; }
  const m = document.getElementById('reply-modal');
  if(m) m.style.display = 'block';
}
function closeReplyPopup(){
  const m = document.getElementById('reply-modal');
  if(m) m.style.display = 'none';
  uploadReplyNow = null;
  if(uploadPopupQueue.length) setTimeout(showNextReplyPopup, 160);
}
function copyReplyText(){
  if(!uploadReplyNow || !uploadReplyNow.text) return;
  const text = uploadReplyNow.text;
  const b = document.getElementById('reply-copy');
  copyText(text).then(function(ok){
    if(!ok){
      try{ window.prompt('自动复制被浏览器拦截了，请按 Ctrl+C 复制：', text); }catch(e){}
      return;
    }
    if(!b) return;
    b.textContent = '已复制';
    setTimeout(function(){ if(b.textContent === '已复制') b.textContent = '复制文字'; }, 1400);
  });
}
function openReplyFiles(){
  if(!uploadReplyNow) return;
  const b = document.getElementById('reply-open');
  if(b && b.disabled) return;
  if(b) b.disabled = true;
  const t = uploadReplyNow.time;
  fetch('/api/uploads/open', {method:'POST',
    headers:Object.assign({'Content-Type':'application/json'}, H),
    body: JSON.stringify({time: t})})
    .then(function(r){ return r.json(); })
    .then(function(j){
      if(!j || !j.ok) alert((j && j.msg) || '打开失败');
    })
    .catch(function(e){ alert('请求失败：' + e); })
    .then(function(){ if(b) b.disabled = false; });
}
function renderUploads(items){
  items = items || [];
  noteUploads(items);
  let h = '';
  items.forEach(function(u){
    const files = (u.files || []).map(function(f){ return esc(f); }).join('、');
    const reg = u.region ? ' (' + esc(u.region) + ')' : '';
    const txt = String(u.text || '');
    let body = '';
    if(txt){
      const shown = txt.length > 140 ? txt.slice(0, 140) + '…' : txt;
      body += '<div class="meta" style="font-size:12.5px;color:var(--text);white-space:pre-wrap;word-break:break-word;margin-top:4px">' + esc(shown) + '</div>';
    }
    if(files) body += '<div class="meta mono" style="font-size:12px">' + files + '</div>';
    if(!txt && !files) body += '<div class="meta" style="font-size:12px">（没有内容）</div>';
    const rec = u.record_file ? ' · 文字记录 ' + esc(u.record_file) : '';
    h += '<div class="tok"><div class="meta">'+
      '<span class="dot on" style="margin-right:6px"></span>'+
      fmtClock(u.time) + ' · ' + esc(u.ip) + reg + body +
      '<div class="meta muted" style="font-size:11.5px">口令 ' + esc(u.code) +
      ' · 已存「下载/' + esc(u.folder || '') + '」' + rec + '</div>'+
      '</div></div>';
  });
  setHTML('up-list', h || '<div class="muted" style="font-size:12.5px">还没有人发送过文字或文件</div>');
}
function renderActivity(a){
  a = a || {active:[], done:[], total_bytes:0, total_count:0};
  setText('ac-now', a.active.length);
  setText('ac-count', a.total_count);
  setText('ac-size', a.total_bytes ? humanSize(a.total_bytes) : '0 B');
  drawCurve(a.rate_hist || []);

  // 按 IP 分组：同一个访问者的多个传输归到一起，标题带上归属地/运营商
  const groups = {};
  a.active.forEach(function(x){ (groups[x.ip] = groups[x.ip] || []).push(x); });
  let h = '';
  Object.keys(groups).forEach(function(ip){
    const rows = groups[ip];
    h += '<div class="tok"><div class="meta" style="margin-bottom:4px">'+
         '<span class="dot on" style="margin-right:6px"></span><b>'+
         ipLabel(ip, rows[0].region)+'</b> · '+rows.length+' 个任务</div>';
    rows.forEach(function(x){
      const total = x.size > 0 ? (' / ' + humanSize(x.size))
        : (x.kind === 'hls' ? ' · 边转边播' : ' · 打包中');
      const pct = x.size > 0 ? Math.max(2, x.pct) : 100;
      h += '<div style="margin:2px 0 6px"><div class="meta mono">'+esc(x.name)+' · '+
           humanSize(x.sent)+total+' · '+fmtSpeed(x.speed)+'</div>'+
           '<div class="bar"><i style="width:'+pct+'%'+(x.size>0?'':';opacity:.45')+'"></i></div></div>';
    });
    h += '</div>';
  });
  if(!a.active.length) h += '<div class="muted" style="font-size:12.5px">现在没人下载</div>';
  if(a.done && a.done.length){
    h += '<div class="muted" style="font-size:12px;margin:12px 0 2px">最近完成</div>';
    a.done.forEach(function(x){
      h += '<div class="tok"><div class="meta">'+
        '<span class="dot '+(x.ok?'on':'err')+'" style="margin-right:6px"></span>'+
        fmtClock(x.end)+' · '+ipLabel(x.ip, x.region)+' · '+esc(x.name)+' · '+
        humanSize(x.sent)+' · '+fmtDur(x.dur)+' · '+fmtSpeed(x.speed)+
        (x.ok ? '' : ' · 未传完')+'</div></div>';
    });
  }
  setHTML('ac-list', h);
}
function fmtWTime(s){
  s = Math.max(0, Math.floor(Number(s) || 0));
  const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), x = s % 60;
  const p = function(n){ return n < 10 ? '0' + n : '' + n; };
  return h ? (h + ':' + p(m) + ':' + p(x)) : (m + ':' + p(x));
}
// 性能计量：ZerolFS 进程组的 CPU/GPU/内存/网络 + 「文件分享 · 谁在看」
function renderPerf(p, w){
  p = p || {}; w = w || {total: 0, groups: []};
  const ok = p.ok !== false;
  setText('pf-cpu', ok ? (Number(p.cpu || 0).toFixed(1) + '%') : '—');
  setText('pf-cpu-sub', ok ? ((p.procs || 0) + ' 个进程 · 占整机') : '进程信息不可用');
  const gpu = p.gpu;
  setText('pf-gpu', (gpu === null || gpu === undefined) ? '—' : (Number(gpu).toFixed(1) + '%'));
  setText('pf-gpu-sub', (gpu === null || gpu === undefined) ? '未检测到显卡计数器' : '显卡占用');
  if(ok){
    setText('pf-mem', humanSize((Number(p.mem_mb) || 0) * 1048576));
    setText('pf-mem-sub', '占整机 ' + (Number(p.mem_pct) || 0).toFixed(2) + '%');
  }else{
    setText('pf-mem', '—');
    setText('pf-mem-sub', '—');
  }
  const netEl = document.getElementById('pf-net');
  if(netEl){
    const html = '↑ ' + esc(fmtSpeed(Number(p.tx_rate) || 0)) + '<br>↓ '
               + esc(fmtSpeed(Number(p.rx_rate) || 0));
    if(netEl.dataset.v !== html){ netEl.dataset.v = html; netEl.innerHTML = html; }
  }
  const groups = w.groups || [];
  const cnt = document.getElementById('pf-watch-cnt');
  if(cnt) cnt.textContent = w.total ? (w.total + ' 人 · ' + groups.length + ' 部') : '';
  if(!groups.length){
    setHTML('pf-watch', '<div class="muted" style="font-size:12.5px">现在没有人看分享视频</div>');
    return;
  }
  let h = '';
  groups.forEach(function(g){
    const vs = g.viewers || [];
    h += '<div class="tok">'
      + '<div class="row" style="justify-content:space-between;gap:8px;align-items:flex-start">'
      + '<b style="font-size:13px;word-break:break-all;min-width:0">' + esc(g.name || '视频') + '</b>'
      + '<span class="tag sky" style="flex:0 0 auto;margin-right:0">' + (g.count || vs.length) + ' 人在看</span>'
      + '</div>';
    vs.forEach(function(v){
      const pct = Math.max(0, Math.min(100, Number(v.pct) || 0));
      const id = String(v.ip || '') + (v.region ? '（' + v.region + '）' : '')
               + (v.who ? ' · ' + v.who : '');
      const dur = Number(v.dur) || 0, t = Number(v.t) || 0;
      const prog = dur > 0 ? (fmtWTime(t) + ' / ' + fmtWTime(dur) + ' · ' + pct.toFixed(1) + '%')
                           : (pct.toFixed(1) + '%');
      const notes = [];
      if(v.approx) notes.push('进度按已加载位置估算');
      if(v.paused) notes.push('已暂停');
      h += '<div class="pw-row">'
        + '<div class="pw-head"><span class="pw-id">' + esc(id) + '</span>'
        + '<span class="pw-pct">' + esc(prog) + '</span></div>'
        + '<div class="pw-bar"><i style="width:' + pct.toFixed(1) + '%"></i></div>'
        + (notes.length ? '<div class="pw-head" style="margin-top:2px"><span class="pw-id">'
             + esc(notes.join(' · ')) + '</span></div>' : '')
        + '</div>';
    });
    h += '</div>';
  });
  setHTML('pf-watch', h);
}
let scopeSig = '';
let lastExtra = [];
let lastTokens = [];
let lastExtraSig = null;
let roomVideosBusy = false;      // 下拉清单是否正在拉取
let roomVideosPending = false;   // 拉取期间又被要求刷新，结束后补一次
function scopeItems(){
  const items = [{v:'upload', n:'允许对方上传'}, {v:'share', n:'分享目录'}];
  (lastExtra||[]).forEach(function(e){
    // 「允许在线播放」只对 mkv 有意义：文件夹要看里面到底有没有 mkv
    // （has_mkv 由后端扫一遍算好），纯图片/文档文件夹不该出现这个开关
    const needsPlay = !!e.has_mkv;
    items.push({v:'extra:' + e.path, n: shortName(baseName(e.path), 26),
                needsPlay: needsPlay, isDir: (e.kind === 'dir')});
  });
  return items;
}
function playChk(v, on, inline, isDir){
  // 只有 mkv / 文件夹需要这个开关；mp4 浏览器直接能播，不加开关
  return '<label class="chk playchk"'+(inline ? ' style="margin-left:2px"' : '')+
    ' title="'+(isDir ? '关闭后对方只能下载，这个文件夹里的视频都不能在线播放'
                     : '关闭后对方只能下载，不能在线播放')+'">'+
    '<input type="checkbox" data-play="'+esc(v)+'"'+(on?' checked':'')+'> 允许在线播放</label>';
}
function shortName(name, max){
  // 长名称中段省略但保留扩展名：xxxx…xxxx.jpeg；短的显示全
  max = max || 34;
  if(!name || name.length <= max) return name;
  const dot = name.lastIndexOf('.');
  const ext = (dot > 0 && name.length - dot <= 10) ? name.slice(dot) : '';
  const tailLen = Math.min(name.length - 1, Math.max(ext.length + 2, 6));
  const head = name.slice(0, Math.max(8, max - tailLen - 1));
  return head + '…' + name.slice(name.length - tailLen);
}
function renderScopes(s){
  const items = scopeItems();
  const sig = items.map(function(i){ return i.v; }).join('|');
  if(sig === scopeSig) return;
  const prev = new Set(Array.from(document.querySelectorAll('#scope-box input:checked')).map(function(i){ return i.value; }));
  const first = (scopeSig === '');
  let h = '<span class="muted" style="font-size:12.5px">允许访问：</span>';
  items.forEach(function(it){
    const on = first ? (it.v === 'share') : prev.has(it.v);
    h += '<label class="chk"><input type="checkbox" value="'+esc(it.v)+'"'+(on?' checked':'')+'>'+
         esc(it.n)+'</label>';
    // 「允许在线播放」不在这里出现：生成时 mkv 一律可播，
    // 要关就去口令列表的「权限」弹窗里关，勾选区只负责「能访问哪些位置」
  });
  // 只有真写进去了才记下签名：setHTML 可能因为「用户正在选字」被跳过，
  // 提前置位会让这组选项永远不再重绘（新加的文件夹就一直不出现在勾选区）。
  if(setHTML('scope-box', h)) scopeSig = sig;
}
let scopeTarget = '';
function editScopes(code){
  scopeTarget = code;
  const t = (lastTokens||[]).find(function(x){ return x.code === code; }) || {};
  const cur = t.scopes || [];
  const noPlay = (t.noplay === null || t.noplay === undefined) ? null : t.noplay;
  let h = '<input class="input" id="modal-note" placeholder="备注：给谁 / 做什么用（只有你能看）" style="width:100%;margin-bottom:8px" value="'+esc(t.label || '')+'">';
  h += '<textarea class="input" id="modal-msg" rows="3" maxlength="300" placeholder="给对方留一段话（对方打开链接时显示，最多 300 字，可留空）" style="width:100%;margin-bottom:8px;resize:vertical">'+esc(t.note || '')+'</textarea>';
  scopeItems().forEach(function(it){
    let row = '<div style="display:flex;align-items:center;gap:10px;margin:4px 0">';
    row += '<label class="chk" style="flex:1;min-width:0">'+
           '<input type="checkbox" value="'+esc(it.v)+'"'+(cur.indexOf(it.v)>=0?' checked':'')+'> '+
           '<span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">'+esc(it.n)+'</span></label>';
    if(it.needsPlay){
      const on = (cur.indexOf(it.v) >= 0) &&
                 (noPlay === null || noPlay.indexOf(it.v) < 0);
      row += '<span style="flex:0 0 auto">'+playChk(it.v, on, false, it.isDir)+'</span>';
    }
    row += '</div>';
    h += row;
  });
  if(!cur.length) h += '<div class="muted" style="font-size:12px">这条口令现在没有可访问的内容：'+
    '只要留言不为空，它就是一条「只发文字」的链接；留言也空着就没法保存</div>';
  // 直接写 innerHTML，不走 setHTML 的差分：弹窗内容没变时 setHTML 会整段跳过，
  // 结果上次被用户改过的勾选状态会留在 DOM 里，第二次打开显示的是错的权限
  const box = document.getElementById('modal-body');
  if(box){ box.innerHTML = h; delete lastHTML['modal-body']; }
  document.getElementById('modal').style.display = 'block';
}
function closeModal(){
  document.getElementById('modal').style.display = 'none';
}
// ---- 配色方案 --------------------------------------------------------
// 六个颜色是全站唯一可调项，其余色阶由 themeVars() 派生，和服务端的
// theme_css() 用同一套算法；面板里改哪个都实时预览，保存后写进 config.json。
const THEME_META = [
  ['bg',      '页面背景',       '整个页面 / 访客页的底色'],
  ['surface', '卡片 / 面板',    '文件列表、控制台卡片'],
  ['elev',    '输入框 / 代码块', '比卡片深一层的底'],
  ['accent',  '主色',           '按钮、链接、选中状态'],
  ['text',    '正文',           '标题和主要文字'],
  ['muted',   '次要文字',       '说明、数字标签'],
];
// 壳窗口（控制台主窗口 / 房主一起看窗口）吃的是同一套六色：只把与顶栏、窗口有关的项说清楚。
const SHELL_THEME_META = {
  bg:      '页面底色；也决定顶栏和窗口底色',
  surface: '卡片、面板底色',
  elev:    '输入框、代码块底色',
  accent:  '按钮、链接；也用于焦点描边、滚动条悬停',
  text:    '标题和主要文字；也决定顶栏品牌字和时钟',
  muted:   '说明、数字标签；也决定顶栏小标和窗口三键',
};
const THEME_SHELL_NOTE = {
  main: '<b>窗口顶栏也跟这套配色走：</b>页面背景 → 顶栏底色和窗口底色；正文 → 品牌字和时钟；次要文字 → 小标和窗口三键；主色 → 焦点描边和滚动条悬停。悬停、边框自动跟着算；拖动时顶栏实时预览，点「保存」才生效。',
  party: '<b>房主一起看窗口也跟这套配色走：</b>页面背景 → 顶栏底色和窗口底色；正文、次要文字 → 顶栏文字、小标和窗口三键；主色 → 焦点描边和滚动条悬停。点「保存」后重新打开房主窗口生效；观众浏览器页也用这套。',
  share: '<b>只影响访客打开的分享 / 下载页面</b>，不会改变窗口顶栏。房主一起看窗口请切到「一起看 · 顶栏」页签。',
};
const THEME_FALLBACK = {bg:'#0A0C10', surface:'#12151D', elev:'#1A1F2B',
                        accent:'#A9D3FF', text:'#F7FAFF', muted:'#8E9AAD'};
const THEME_TARGETS = [['main','控制台 · 顶栏'], ['share','文件分享'], ['party','一起看 · 顶栏']];
let themes = {main: Object.assign({}, THEME_FALLBACK),
              share: Object.assign({}, THEME_FALLBACK),
              party: Object.assign({}, THEME_FALLBACK)};
let themeTarget = 'main';
let themeDraft = null;
let bgUrls = {main:'', share:'', party:''};
let presets = [];   // [{name, theme}]：/api/state 的 theme_presets

function _hexToRgb(h){
  h = String(h || '').replace('#', '');
  if(h.length === 3) h = h[0]+h[0]+h[1]+h[1]+h[2]+h[2];
  if(!/^[0-9a-f]{6}$/i.test(h)) return null;
  return [parseInt(h.slice(0,2),16), parseInt(h.slice(2,4),16), parseInt(h.slice(4,6),16)];
}
function _rgbToHex(r, g, b){
  const p = function(n){
    n = Math.max(0, Math.min(255, Math.round(n)));
    return (n < 16 ? '0' : '') + n.toString(16);
  };
  return ('#' + p(r) + p(g) + p(b)).toUpperCase();
}
function _mixHex(a, b, w){
  const x = _hexToRgb(a) || [0,0,0], y = _hexToRgb(b) || [255,255,255];
  w = Math.max(0, Math.min(1, w));
  return _rgbToHex(x[0]+(y[0]-x[0])*w, x[1]+(y[1]-x[1])*w, x[2]+(y[2]-x[2])*w);
}
function _rgbaHex(h, a){
  const c = _hexToRgb(h) || [0,0,0];
  return 'rgba(' + c[0] + ',' + c[1] + ',' + c[2] + ',' + a + ')';
}
function themeVars(t){
  const c = _hexToRgb(t.accent) || [169,211,255];
  const lum = (0.299*c[0] + 0.587*c[1] + 0.114*c[2]) / 255;
  // 底色是亮是暗决定状态色和阴影，和服务端 theme_css() 同一判断
  const b = _hexToRgb(t.bg) || [10,12,16];
  const light = (0.299*b[0] + 0.587*b[1] + 0.114*b[2]) / 255 > 0.5;
  return {
    '--bg': t.bg, '--surface': t.surface, '--elev': t.elev,
    '--text': t.text, '--muted': t.muted,
    '--accent': t.accent, '--accent-ink': (lum > 0.55 ? '#0A0C10' : '#F7FAFF'),
    '--accent-line': t.accent, '--accent-hover': _mixHex(t.accent, t.text, 0.55),
    '--link': t.accent, '--link-hover': t.text,
    '--ok': light ? '#1B7F46' : '#43D17C',
    '--err': light ? '#C0392B' : '#FF6B5E',
    '--err-bg': light ? 'rgba(192,57,43,.06)' : 'rgba(255,107,94,.10)',
    '--err-line': light ? 'rgba(192,57,43,.30)' : 'rgba(255,107,94,.32)',
    '--wash': _rgbaHex(t.accent, .14), '--hover': _rgbaHex(t.text, .05),
    '--track': _rgbaHex(t.text, .14),
    '--note-bg': _rgbaHex(t.accent, .10), '--note-line': _rgbaHex(t.accent, .30),
    '--note-text': t.accent,
    '--border': _rgbaHex(t.text, .10), '--hairline': _rgbaHex(t.text, .20),
    '--glow': _rgbaHex(t.accent, .12),
    '--shadow': light ? '0 2px 10px rgba(10,12,16,.07)' : '0 2px 10px rgba(0,0,0,.45)',
  };
}
function applyTheme(t){
  const v = themeVars(t);
  for(const k in v) document.documentElement.style.setProperty(k, v[k]);
}
function renderThemeRows(){
  const box = document.getElementById('theme-rows');
  if(!box || !themeDraft) return;
  const shell = (themeTarget === 'main' || themeTarget === 'party');
  box.innerHTML = THEME_META.map(function(m){
    const k = m[0], val = themeDraft[k] || THEME_FALLBACK[k];
    const desc = (shell && SHELL_THEME_META[k]) ? SHELL_THEME_META[k] : m[2];
    return '<div class="trow">'
      + '<div class="tk"><b>' + m[1] + '</b><span>' + desc + '</span></div>'
      + '<input type="color" class="tpick" data-k="' + k + '" value="' + val + '">'
      + '<input class="input thex" data-k="' + k + '" maxlength="7" value="' + val + '">'
      + '</div>';
  }).join('');
}
function renderThemeTabs(){
  const box = document.getElementById('theme-tabs');
  if(!box) return;
  box.innerHTML = THEME_TARGETS.map(function(x){
    return '<button type="button" data-t="' + x[0] + '" class="'
      + (x[0] === themeTarget ? 'on' : '') + '" '
      + 'onclick="setThemeTarget(this.dataset.t)">'
      + x[1] + '</button>';
  }).join('');
  const f = document.getElementById('theme-follow');
  if(f) f.style.display = (themeTarget === 'main') ? 'none' : '';
  const note = document.getElementById('theme-shell-note');
  if(note) note.innerHTML = THEME_SHELL_NOTE[themeTarget] || '';
}
function renderBgBox(){
  const box = document.getElementById('bg-box');
  if(!box) return;
  const url = bgUrls[themeTarget] || '';
  box.innerHTML = '<div class="bgrow">'
    + '<div class="tk"><b>背景图</b><span>铺在页面最底层，卡片自动半透明</span></div>'
    + '<input type="file" id="bg-file" accept="image/*" style="display:none" onchange="pickBg(this)">'
    + '<button type="button" class="btn ghost" onclick="this.previousElementSibling.click()">选择图片</button>'
    + '<button type="button" class="btn ghost" onclick="clearBg()">清除</button>'
    + '</div>'
    + (url ? '<div class="bgthumb"><img src="' + url + '" alt=""></div>' : '');
}
function renderPresetBox(){
  const box = document.getElementById('preset-box');
  if(!box) return;
  const opts = presets.map(function(p){
    return '<option value="' + esc(p.name) + '">' + esc(p.name) + '</option>';
  }).join('');
  box.innerHTML = '<div class="presetrow">'
    + '<div class="tk"><b>预设</b><span>存一套配色，随时套回来</span></div>'
    + '<select class="input" id="preset-sel" onchange="applyPreset(this.value)">'
    + '<option value="">选择…</option>' + opts + '</select>'
    + '<button type="button" class="btn ghost" onclick="savePreset()">存为预设</button>'
    + '<button type="button" class="btn ghost" onclick="deletePreset()">删除</button>'
    + '</div>';
}
function applyPreset(name){
  if(!name || !themeDraft) return;
  const p = presets.find(function(x){ return x.name === name; });
  if(!p) return;
  themeDraft = Object.assign({}, p.theme);
  renderThemeRows();
  applyTheme(themeDraft);
}
function savePreset(){
  if(!themeDraft) return;
  const name = (prompt('预设名称（最多 20 字）', '我的配色') || '').trim().slice(0, 20);
  if(!name) return;
  postJSON('/api/theme/preset', {action:'save', name:name, theme:themeDraft})
    .then(function(j){
      if(j && j.presets) presets = j.presets;
      renderPresetBox();
      const sel = document.getElementById('preset-sel');
      if(sel) sel.value = name;
    })
    .catch(function(e){ alert('预设没存上：' + e.message); });
}
function deletePreset(){
  const sel = document.getElementById('preset-sel');
  const name = sel ? sel.value : '';
  if(!name){ alert('先在下拉里选一个预设'); return; }
  if(!confirm('删除预设「' + name + '」？')) return;
  postJSON('/api/theme/preset', {action:'delete', name:name})
    .then(function(j){
      if(j && j.presets) presets = j.presets;
      renderPresetBox();
    })
    .catch(function(e){ alert('删除失败：' + e.message); });
}
function setThemeTarget(t){
  if(!themes[t]) return;
  themeTarget = t;
  themeDraft = Object.assign({}, themes[t]);
  renderThemeTabs();
  renderThemeRows();
  renderBgBox();
  renderPresetBox();
  applyTheme(themeDraft);
}
function pickBg(el){
  const f = el.files && el.files[0];
  if(!f) return;
  if(f.size > 8 * 1024 * 1024){ alert('图片太大（上限 8MB）'); el.value = ''; return; }
  const rd = new FileReader();
  rd.onload = function(){
    const s = String(rd.result || '');
    const i = s.indexOf(',');
    if(i < 0){ alert('读取图片失败'); return; }
    postJSON('/api/background', {target: themeTarget, data: s.slice(i + 1)})
      .then(function(j){
        if(j && j.url) bgUrls[themeTarget] = j.url;   // 不等下一轮 tick，缩略图立即更新
        if(themeTarget === 'main'){ location.reload(); return; }  // 控制台背景要重渲染
        renderBgBox();
        tick();
      })
      .catch(function(e){ alert('上传失败：' + e.message); });
  };
  rd.readAsDataURL(f);
  el.value = '';
}
function clearBg(){
  if(!confirm('清除这张背景图？')) return;
  postJSON('/api/background', {target: themeTarget, clear: true})
    .then(function(){
      bgUrls[themeTarget] = '';
      if(themeTarget === 'main'){ location.reload(); return; }
      renderBgBox(); tick();
    })
    .catch(function(e){ alert('清除失败：' + e.message); });
}
function followTheme(){
  if(themeTarget === 'main') return;
  postJSON('/api/theme', {target: themeTarget, follow: true})
    .then(function(){
      themeDraft = null;
      document.getElementById('theme-modal').style.display = 'none';
      applyTheme(themes.main);
      tick();
    })
    .catch(function(e){ alert('操作失败：' + e.message); });
}
let _themeEvBound = false;
function openTheme(){
  themeTarget = 'main';
  themeDraft = Object.assign({}, themes.main);
  renderThemeTabs();
  renderThemeRows();
  renderBgBox();
  renderPresetBox();
  if(!_themeEvBound){
    const box = document.getElementById('theme-rows');
    if(box){
      _themeEvBound = true;
      box.addEventListener('input', function(e){
        if(e.target && e.target.getAttribute('data-k')) themeEdit(e.target);
      });
    }
  }
  document.getElementById('theme-modal').style.display = 'block';
}
function themeEdit(el){
  const k = el.getAttribute('data-k');
  if(!k || !themeDraft) return;
  let v = String(el.value || '').trim();
  if(el.classList.contains('thex')){
    if(!/^#[0-9a-fA-F]{6}$/.test(v)) return;      // 打到一半先不预览
    v = v.toUpperCase();
    const pick = document.querySelector('.tpick[data-k="' + k + '"]');
    if(pick) pick.value = v;
  }else{
    const hex = document.querySelector('.thex[data-k="' + k + '"]');
    if(hex) hex.value = v.toUpperCase();
  }
  themeDraft[k] = v;
  applyTheme(themeDraft);
}
function closeTheme(){
  themeDraft = null;
  const el = document.getElementById('theme-modal');
  if(el) el.style.display = 'none';
  applyTheme(themes.main);             // 控制台恢复自己的配色，撤掉预览
}
async function saveTheme(){
  if(!themeDraft) return;
  const body = Object.assign({target: themeTarget}, themeDraft);
  try{
    const r = await fetch('/api/theme', {method:'POST',
      headers:Object.assign({'Content-Type':'application/json'}, H),
      body: JSON.stringify(body)});
    const j = await r.json().catch(function(){ return {}; });
    if(!j || j.ok !== true){ alert((j && j.msg) || '保存失败，请重试'); return; }
    themes[themeTarget] = Object.assign({}, THEME_FALLBACK, j.theme || themeDraft);
    themeDraft = null;
    document.getElementById('theme-modal').style.display = 'none';
    applyTheme(themes.main);           // 控制台始终用自己的配色
    tick();
  }catch(e){ alert('请求失败：' + e); }
}
async function saveScopes(){
  const scopes = Array.from(document.querySelectorAll('#modal-body input:checked:not([data-play])')).map(function(i){ return i.value; });
  const play = Array.from(document.querySelectorAll('#modal-body input[data-play]:checked')).map(function(i){ return i.getAttribute('data-play'); });
  const note = (document.getElementById('modal-note') || {}).value || '';
  const msg = (document.getElementById('modal-msg') || {}).value || '';
  // 权限和留言不能同时空：只写留言就是一条纯文字链接，两样都空等于什么都没给
  if(!scopes.length && !msg.trim()){
    alert('权限和留言不能同时空着：想分享内容就勾一项「允许访问」，想只发一段文字就在上面写留言');
    return;
  }
  try{
    const r = await fetch('/api/tokens/scopes', {method:'POST',
      headers:Object.assign({'Content-Type':'application/json'}, H),
      body: JSON.stringify({code: scopeTarget, scopes: scopes, play: play,
        label: note.trim().slice(0, 60), note: msg.trim().slice(0, 300)})});
    const j = await r.json().catch(function(){ return {}; });
    if(!j || j.ok !== true){ alert((j && j.msg) || '保存失败，请重试'); return; }
    // 只有真存成功才关弹窗：网络断了就关掉会让人以为已经保存
    closeModal();
    tick();
  }catch(e){ alert('请求失败：' + e); }
}
function ttlChanged(){
  const v = document.getElementById('ttl').value;
  document.getElementById('custom-wrap').style.display = (v === 'custom') ? '' : 'none';
}
async function createToken(){
  const btn = document.getElementById('gen-btn');
  if(!btn || btn.disabled) return;      // 请求没回来之前不许再点（连点会生成好几条）
  btn.disabled = true;
  let copied = false;
  try{
    const v = document.getElementById('ttl').value;
    const code = document.getElementById('custom-code').value.trim();
    const scopes = Array.from(document.querySelectorAll('#scope-box input:checked:not([data-play])')).map(function(i){ return i.value; });
    // play 传 null = 全部允许：勾选区没有「允许在线播放」开关了，
    // 新口令的 mkv 默认都能播，要关就去「权限」弹窗里关
    // （传 [] 会被当成「一个都不许播」，反而把播放关掉了）
    const play = null;
    const noteEl = document.getElementById('tok-note');
    const note = noteEl ? String(noteEl.value || '').trim() : '';
    const msgEl = document.getElementById('tok-msg');
    const msg = msgEl ? String(msgEl.value || '').trim() : '';
    // 没勾权限时必须有留言：这才是「只留文字」的链接；两样都空就不让生成
    if(!scopes.length && !msg){
      alert('没有勾「允许访问」时，必须写一段留言：这样的链接对方打开只看到这段话。两样都空就没法生成');
      return;
    }
    let body = {code: code, ttl: 0, max_uses: 0, label: '', scopes: scopes, play: play};
    if(v === '-1'){
      body.max_uses = 1; body.label = '下载一次';
    }else if(v === '0'){
      body.label = '永久';
    }else{
      const n = Math.max(1, parseInt(document.getElementById('ttl-num').value || '1'));
      const u = parseInt(document.getElementById('ttl-unit').value || '3600');
      body.ttl = n * u; body.label = '自定义';
    }
    if(note) body.label = note.slice(0, 60);
    if(msg) body.note = msg.slice(0, 300);
    const r = await fetch('/api/tokens/create', {
      method:'POST', headers:Object.assign({'Content-Type':'application/json'}, H),
      body: JSON.stringify(body)});
    const j = await r.json();
    if(!j.ok){ alert(j.msg || '生成失败'); return; }
    document.getElementById('custom-code').value = '';
    if(noteEl) noteEl.value = '';
    if(msgEl) msgEl.value = '';
    // 复制的是「整段分享文案」而不是裸链接：粘到聊天窗口里对方就知道这是什么
    copied = await copyText(await shareText(j.item && j.item.code, j.url));
    if(!copied) alert('链接已生成，但浏览器没让自动复制，请到下面列表里复制');
    else btn.textContent = '已生成 · 已复制';
    tick();
  }catch(e){
    alert('请求失败：' + e);
  }finally{
    // 文案写死，别捕获 textContent（连点后会把「已生成」当成原值存下来，永远回不去）
    if(copied){
      setTimeout(function(){ btn.textContent = '生成链接'; btn.disabled = false; }, 1400);
    }else{
      btn.textContent = '生成链接';
      btn.disabled = false;
    }
  }
}
async function revoke(code){
  if(!_once('revoke')) return;
  if(!confirm('确定作废口令 ' + code + '？作废后这条链接立刻失效、不能恢复（需要时重新生成即可）。')) return;
  try{
    const r = await fetch('/api/tokens/revoke', {method:'POST',
      headers:Object.assign({'Content-Type':'application/json'}, H),
      body: JSON.stringify({code:code})});
    const j = await r.json().catch(function(){ return {}; });
    if(j && j.ok === false) alert(j.msg || '作废失败');
    tick();
  }catch(e){ alert('请求失败：' + e); }
}
async function pickFolder(mode){
  if(!_once('pickfolder')) return;
  try{
    const r = await fetch('/api/extra/add', {method:'POST', headers:H,
      body: JSON.stringify({mode: mode || 'folder'})});
    const j = await r.json();
    if(!j.ok && j.msg) alert(j.msg);
    else if(j.msg && j.msg.indexOf('取消') < 0) alert(j.msg);   // 部分文件添加失败时后端会把原因放 msg 里
    // 额外分享一变，一起看清单要立刻重拉：等 15 秒的自动刷新会让人以为「添加没生效」，
    // 更糟的是下一次刷新要等他随后做了别的操作才看见（看起来像删除之后才冒出条目）
    loadRoomVideos(true);
    tick();
  }catch(e){ alert('请求失败：' + e); }
}
function toggleNatterHint(){
  const t = document.getElementById('nt-hint-text');
  const b = document.getElementById('nt-hint-btn');
  if(!t || !b) return;
  const open = t.getAttribute('data-open') === '1';
  if(open){
    t.setAttribute('data-open', '0');
    t.style.whiteSpace = 'nowrap';
    t.style.overflow = 'hidden';
    t.style.textOverflow = 'ellipsis';
    b.textContent = '展开';
  }else{
    t.setAttribute('data-open', '1');
    t.style.whiteSpace = 'normal';
    t.style.overflow = 'visible';
    t.style.textOverflow = 'clip';
    b.textContent = '收起';
  }
}
async function setUpnp(on){
  upnpDirtyAt = Date.now();
  try{
    const r = await fetch('/api/natter/upnp', {method:'POST',
      headers:Object.assign({'Content-Type':'application/json'}, H),
      body: JSON.stringify({on:on})});
    const j = await r.json();
    if(!j.ok) alert(j.msg || '设置失败');
    else if(j.restarted) alert('设置已保存，ZerolSTUN 已按新设置重启');
    tick();
  }catch(e){ alert('请求失败：' + e); }
}
async function setAuto(on){
  autoDirtyAt = Date.now();      // 别让 tick 在服务端落盘前把勾选状态弹回去
  try{
    const r = await fetch('/api/natter/autostart', {method:'POST',
      headers:Object.assign({'Content-Type':'application/json'}, H),
      body: JSON.stringify({on:on})});
    const j = await r.json();
    if(!j.ok) alert(j.msg || '设置失败');
    else hint('自启已' + (on?'开启':'关闭') + '，下次启动生效');
    tick();
  }catch(e){ alert('请求失败：' + e); }
}
async function openPath(p){
  try{
    const r = await fetch('/api/open-path', {method:'POST',
      headers:Object.assign({'Content-Type':'application/json'}, H),
      body: JSON.stringify({path:p})});
    const j = await r.json();
    if(!j.ok) alert(j.msg || '打开失败');
  }catch(e){ alert('请求失败：' + e); }
}
async function removeExtra(p){
  if(!_once('removeextra')) return;
  // 误删无风险：随时可以重新添加，所以不再弹确认
  try{
    await fetch('/api/extra/remove', {method:'POST',
      headers:Object.assign({'Content-Type':'application/json'}, H),
      body: JSON.stringify({path:p})});
    loadRoomVideos(true);      // 同理：删掉的挂载里的片子要立刻从清单里退场
    tick();
  }catch(e){ alert('请求失败：' + e); }
}
async function shutdown(){
  if(!confirm('确定停止服务？所有分享链接会立即失效。')) return;
  try{ await fetch('/api/shutdown', {method:'POST', headers:H}); }catch(e){}
  document.body.innerHTML='<div class="wrap"><h1>服务已停止</h1>'+
    '<div class="sub">页面会自动关闭；需要时双击 ZerolFS.exe 重新启动。</div></div>';
  setTimeout(function(){ try{ window.close(); }catch(e){} }, 600);
}
async function tick(){
  let s;
  try{
    const r = await fetch('/api/state', {headers:H});
    if(r.status === 403){
      // 服务在跑，只是这页的控制台口令不对了（admin_token.txt 重建 / 旧标签页）。
      // 403 不能被当成「服务已停止」，否则页面会自己关掉，而服务其实好好的。
      clearInterval(timer);
      setHTML('tok-list', '<div class="muted">控制台口令已失效：关掉这个页面，重新双击 ZerolFS.exe 打开</div>');
      return;
    }
    if(!r.ok){
      // 5xx 当一次性失败：本机反代/安全软件偶尔拦一下，下一轮重试即可，
      // 不能累计 downTicks 把页面自己判死并关掉。
      if(r.status >= 500) return;
      throw new Error('HTTP ' + r.status);
    }
    s = await r.json();
    downTicks = 0;
  }catch(e){
    // 只有「请求不到 / 响应不是 JSON」才算服务没了。
    // 渲染阶段的异常绝不能走到这里——否则页面会自己把自己判死并关掉。
    downTicks++;
    if(downTicks >= 2){
      clearInterval(timer);
      serverGone();
    }else{
      // 第一次失败后马上快速重试，别再等下一个 2.5 秒周期——服务停止后页面要尽快关掉
      setTimeout(function(){ if(downTicks === 1) tick(); }, 400);
    }
    return;
  }
  if(!s || s.ok === false){
    // 服务在，但这一次状态没取到：不停止轮询，下一轮自动恢复
    console.error('控制台状态读取失败（稍后重试）：', s && s.msg);
    return;
  }
  try{
    const v6 = s.v6 || [], lan = s.lan || [];
    setText('n-file', s.files);
    setText('n-size', s.size);
    setText('n-port', s.port);
    const dEl = document.getElementById('n-domain');
    if(dEl && document.activeElement !== dEl){
      dEl.value = s.public_host || '';    // 正在输入时别覆盖
    }
    const bEl = document.getElementById('n-dual');
    if(bEl) bEl.checked = s.dual_stack !== false;
    ownerName = s.owner_name || '';
    if(s.theme) themes.main = Object.assign({}, THEME_FALLBACK, s.theme);
    if(s.theme_share) themes.share = Object.assign({}, THEME_FALLBACK, s.theme_share);
    if(s.theme_party) themes.party = Object.assign({}, THEME_FALLBACK, s.theme_party);
    bgUrls.main = (s.background_url || {}).main || '';
    bgUrls.share = (s.background_url || {}).share || '';
    bgUrls.party = (s.background_url || {}).party || '';
    presets = s.theme_presets || [];
    renderRoom(s.room || null);
    loadPrecacheList(false);
    setText('share-dir', s.share_dir);
    renderShareItems(s.share_items || []);
    renderUploads(s.uploads_log || []);

    let ah = '';
    const blist = s.base_list || [];
    if(blist.length){
      blist.forEach(function(b){ ah += addrRow(b.label, b.url); });
    }else{
      if(v6.length) ah += addrRow('公网 IPv6', v6[0]);
      v6.slice(1).forEach(function(u){ ah += addrRow('IPv6', u); });
      lan.forEach(function(u){ ah += addrRow('局域网', u); });
    }
    setHTML('addrs', ah || '<div class="muted">没有探测到可用地址</div>');

    const oi = document.getElementById('owner-name');
    if(oi && document.activeElement !== oi && !ownerDirty) oi.value = s.owner_name || '';
    lastExtra = s.extra || [];
    renderScopes(s);

    const bases = (s.token_bases && s.token_bases.length)
      ? s.token_bases : [{label:'地址', short:'地址', url:(s.base || '')}];
    let tl = '';
    const qlimit = (s.upload_quota && s.upload_quota.limit) || 0;
    if(s.session_code) tl += tokRow({code:s.session_code, session:true}, bases, qlimit);
    (s.tokens||[]).forEach(function(t){ tl += tokRow(t, bases, qlimit); });
    lastTokens = s.tokens || [];
    // 额外分享路径签名：变了就说明有改名/增删，一起看下拉要立刻重拉
    setHTML('tok-list', tl || '<div class="muted">还没有分享链接</div>');

    let ex = '';
    (s.extra||[]).forEach(function(e){ ex += extraRow(e); });
    setHTML('extra-list', ex || '<div class="muted">还没有额外路径</div>');
    // 挂载改名/增删后，一起看下拉要立刻跟上：否则要等它自己的 15 秒节流，
    // 看起来像「额外分享变了、下拉却还是旧名字」
    const exSig = (s.extra||[]).map(function(e){ return e.path; }).join('|');
    if(exSig !== lastExtraSig){ lastExtraSig = exSig; loadRoomVideos(true); }

    const n = s.natter || {};
    const upnpBox = document.getElementById('nt-upnp');
    const autoBox = document.getElementById('nt-auto');
    // 用户刚点完开关、后端还没落盘的那几轮不要弹回去
    if(upnpBox && Date.now() - upnpDirtyAt > 4000) upnpBox.checked = !!n.upnp;
    if(autoBox && Date.now() - autoDirtyAt > 4000) autoBox.checked = !!n.autostart;
    document.getElementById('nt-dot').className = 'dot ' + (n.running ? 'on' : (n.error ? 'err' : ''));
    document.getElementById('nt-state').textContent =
      n.running ? 'ZerolSTUN 运行中' : (n.error ? 'ZerolSTUN 异常' : 'ZerolSTUN 未启动');
    document.getElementById('nt-start').disabled = !n.available || !!n.running;
    document.getElementById('nt-stop').disabled = !n.running;
    setText('nt-log', (n.log||[]).join('\\n') || '（暂无输出）');

    renderActivity(s.activity || {});
    renderPerf(s.perf || {}, s.watching || {});
    const q = s.upload_quota || {};
    const capEl = document.getElementById('up-cap');
    if(capEl) capEl.textContent = q.limit ? humanSize(q.limit) : '不限';
    const concEl = document.getElementById('up-conc');
    if(concEl) concEl.textContent = String(q.concurrency || 2);
  }catch(e){
    // 字段缺了/渲染炸了只是这一轮画不全，下一轮会补，绝不能当服务停了
    console.error('控制台渲染失败（下一轮重试）：', e);
  }
}
let downTicks = 0;
let ownerDirty = false;
let upnpDirtyAt = 0;
let autoDirtyAt = 0;
function serverGone(){
  if(window.__gone) return;
  window.__gone = true;
  document.body.innerHTML = '<div class="wrap"><h1>服务已停止</h1>' +
    '<div class="sub">这个页面会自动关闭；如果没反应，手动关掉标签页即可。</div></div>';
  try{ window.close(); }catch(e){}
  setTimeout(function(){ try{ window.close(); }catch(e){} }, 400);
  setTimeout(function(){ try{ window.close(); }catch(e){} }, 1200);
}
document.addEventListener('keydown', function(e){
  if(e.key !== 'Escape') return;
  const rp = document.getElementById('reply-modal');
  if(rp && rp.style.display === 'block'){ closeReplyPopup(); return; }
  if(themeDraft){ closeTheme(); return; }
  closeModal();
});
const timer = setInterval(tick, 2500);
tick();
</script>
<div id="img-preview"></div>
<div id="modal" style="display:none;position:fixed;inset:0;background:rgba(10,9,7,.6);z-index:50"
     onclick="if(event.target===this) closeModal()">
  <div style="background:var(--surface);border:1px solid var(--border);border-radius:12px;max-width:420px;margin:10vh auto 0;padding:16px">
    <h3 style="margin:0 0 4px;font-size:15px;color:var(--text)">编辑口令权限</h3>
    <div class="muted" style="font-size:12px;margin-bottom:8px">
      勾选这条口令能访问的位置；新加的额外分享随时可以补勾进来，不用重新生成口令。
    </div>
    <div id="modal-body"></div>
    <div style="text-align:right;margin-top:12px">
      <button class="btn ghost" onclick="closeModal()">取消</button>
      <button class="btn" onclick="saveScopes()">保存</button>
    </div>
  </div>
</div>
<div id="theme-modal" onclick="if(event.target===this) closeTheme()">
  <div class="tbox">
    <h3>配色方案</h3>
    <div class="ttabs" id="theme-tabs"></div>
    <div class="tshellnote" id="theme-shell-note"></div>
    <div id="theme-rows"></div>
    <div id="bg-box"></div>
    <div id="preset-box"></div>
    <div class="row" style="justify-content:flex-end;margin-top:14px;gap:6px">
      <button class="btn ghost" id="theme-follow" style="display:none"
              onclick="followTheme()">跟随控制台</button>
      <button class="btn ghost" onclick="closeTheme()">取消</button>
      <button class="btn" onclick="saveTheme()">保存</button>
    </div>
  </div>
</div>
<div id="reply-modal" class="reply-overlay" role="dialog" aria-modal="true" aria-labelledby="reply-title"
     onclick="if(event.target===this) closeReplyPopup()">
  <div class="reply-box">
    <div class="reply-head">
      <h3 id="reply-title">收到新的回复</h3>
      <span class="reply-time" id="reply-time"></span>
    </div>
    <div class="reply-sender">
      <div class="reply-kv"><span class="reply-k">发送者 IP</span><span class="reply-v mono" id="reply-ip"></span></div>
      <div class="reply-kv"><span class="reply-k">运营商</span><span class="reply-v" id="reply-isp"></span></div>
      <div class="reply-kv"><span class="reply-k">归属地</span><span class="reply-v" id="reply-loc"></span></div>
    </div>
    <div class="reply-sec" id="reply-text-sec">
      <div class="reply-label">文字回复</div>
      <div class="reply-text" id="reply-text"></div>
    </div>
    <div class="reply-sec">
      <div class="reply-label">发送的文件</div>
      <div class="reply-files" id="reply-files"></div>
    </div>
    <div class="reply-actions">
      <button type="button" class="btn ghost" id="reply-copy" onclick="copyReplyText()">复制文字</button>
      <button type="button" class="btn ghost" id="reply-open" onclick="openReplyFiles()">跳转文件路径</button>
      <button type="button" class="btn" onclick="closeReplyPopup()">关闭</button>
    </div>
  </div>
</div>
</div></body></html>"""


# ---------------------------------------------------------------- 公网侧

class AdminHandler(BaseHTTPRequestHandler):
    server_version = "ZerolFS-admin"
    protocol_version = "HTTP/1.1"
    timeout = 30
    app = None
    token = ""

    def log_message(self, fmt, *args):
        pass

    def handle_error(self, request, client_address):
        log("控制台请求未捕获异常：\n" + traceback.format_exc())

    def _host_ok(self):
        host = (self.headers.get("Host") or "").strip()
        if host.startswith("["):                      # IPv6 字面量 [::1]:8791
            host = host[1:host.index("]")] if "]" in host else host[1:]
        else:
            host = host.split(":", 1)[0]
            if "@" in host or "/" in host or "\\" in host:
                return False
        return host.lower() in ("127.0.0.1", "localhost", "::1")

    def _token_ok(self):
        """只认自定义头 X-Token：所有写操作（POST）都用它，跨站带不上，防 CSRF。"""
        return (self.headers.get("X-Token") or "") == self.token

    def _token_ok_get(self):
        """GET 专用：先认 X-Token，再允许 ?t= 查询参数。
        <img>/<a> 标签带不了自定义请求头，缩略图/预览要用 ?t=。"""
        if self._token_ok():
            return True
        try:
            qs = parse_qs(urlsplit(self.path).query)
        except Exception:
            return False
        return (qs.get("t") or [""])[0] == self.token

    def send_response(self, code, message=None):
        # 控制台只给本机用，但页面里按钮是「真能做事」的（停止服务、作废口令），
        # 挡住 iframe 点击劫持：即使 Host 校验被绕过，也套不进别人的页面里点按钮
        super().send_response(code, message)
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "frame-ancestors 'none'")

    def _error(self, code, msg):
        self._json({"ok": False, "msg": msg}, code)

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _serve_bg(self, path):
        """控制台的背景图 / 缩略图；读的是 data\\bg\\ 下同一张图。"""
        target = path[len("/bg/"):].strip("/").split("?")[0]
        if target not in ("main", "share", "party"):
            self._json({"ok": False, "msg": "not found"}, 404)
            return
        _url, p = self.app.background_for(target)
        if not p:
            self._json({"ok": False, "msg": "not found"}, 404)
            return
        try:
            data = p.read_bytes()
        except OSError:
            self._json({"ok": False, "msg": "not found"}, 404)
            return
        ctype = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
                 ".webp": "image/webp", ".gif": "image/gif"}.get(
                     p.suffix.lower(), "application/octet-stream")
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "public, max-age=86400")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def do_HEAD(self):
        self.do_GET()

    def _body(self, limit=1024 * 1024):
        """读 JSON 请求体。

        只返回 dict：`[]`、`"5"`、`null` 这些合法 JSON 不是对象，直接给 {}，
        否则调用方的 d.get 会抛 AttributeError，连接被掐断、前端只看到 Failed to fetch。

        limit 默认 1MB（普通配置请求足够）；背景图上传是 base64，单独放宽——
        默认值把它挡掉时前端只会看到「连接被中止」，非常难排查。
        """
        self._body_seen = True          # 供 do_POST 判断这条连接能不能复用
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0:
                return {}
            if n > limit:
                self.close_connection = True
                return {}
            obj = json.loads(self.rfile.read(n) or b"{}")
            return obj if isinstance(obj, dict) else {}
        except Exception:
            # body 没读完（超时/畸形）：这条连接不能再复用，否则残留字节会被当请求行解析
            self.close_connection = True
            return {}

    def do_GET(self):
        if not self._host_ok():
            self._json({"ok": False, "msg": "forbidden"}, 403)
            return
        path = urlsplit(self.path).path
        if path.startswith("/bg/"):
            # 控制台「配色方案」里的背景图缩略图：和公网侧读同一张图
            self._serve_bg(path)
            return
        if path.startswith("/api/"):
            if not self._token_ok_get():
                self._json({"ok": False, "msg": "forbidden"}, 403)
                return
            if path == "/api/state":
                try:
                    self._json(self.app.state())
                except Exception as exc:
                    # 单个字段坏掉不该让整页判死（前端会据 ok:false 显示 msg）
                    log(f"/api/state 生成失败：{exc}")
                    self._json({"ok": False, "msg": "状态读取失败，详情见 logs\\zerolfs.log"})
                return
            if path == "/api/room/videos":
                self._json({"ok": True, "items": self.app.room_videos()})
                return
            if path == "/api/media/precache/list":
                res = self.app.precache_list()
                res["ok"] = True
                self._json(res)
                return
            if path == "/api/browse":
                qs = parse_qs(urlsplit(self.path).query)
                items, msg = self.app.browse_dir((qs.get("path") or [""])[0])
                self._json({"ok": not msg, "msg": msg, "items": items or []})
                return
            if path == "/api/thumb":
                qs = parse_qs(urlsplit(self.path).query)
                p = self.app.verified_console_path((qs.get("path") or [""])[0])
                if p is None or not p.is_file():
                    self._error(404, "文件不存在。")
                    return
                data = make_thumb(p)
                if data is None:
                    self._error(404, "缩略图生成失败。")
                    return
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "private, max-age=60")
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(data)
                return
            if path == "/api/file":
                qs = parse_qs(urlsplit(self.path).query)
                p = self.app.verified_console_path((qs.get("path") or [""])[0])
                if p is None or not p.is_file():
                    self._error(404, "文件不存在。")
                    return
                try:
                    st = p.stat()
                    fh = open(p, "rb")
                except OSError:
                    self._error(404, "文件无法读取。")
                    return
                mime = preview_mime(p) or "application/octet-stream"
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(st.st_size))
                self.send_header("Content-Disposition",
                                 "inline; filename*=UTF-8''" + quote(p.name))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                if self.command != "HEAD":
                    with fh:
                        while True:
                            block = fh.read(262144)
                            if not block:
                                break
                            self.wfile.write(block)
                else:
                    fh.close()
                return
            self._json({"ok": False, "msg": "unknown"}, 404)
            return
        if path not in ("/", "/index.html"):
            if path == "/favicon.ico":
                self.send_response(204)
                self.end_headers()
                return
            self._json({"ok": False, "msg": "not found"}, 404)
            return
        # 口令要按 JSON 字符串注入：ZEROLFS_ADMIN_TOKEN 是用户随便填的，
        # 带单引号/反斜杠时直接拼进 '...' 会把整页脚本打断（页面白屏、控制台全哑）
        # 控制台也可以有自己的背景图：glass 变量 + body.has-bg 规则
        _bg_url = self.app.background_for("main")[0]
        _css = theme_css(self.app.theme, glass=bool(_bg_url)) + ADMIN_CSS
        if _bg_url:
            _css += bg_rule_css(self.app.theme, _bg_url)
        body = ADMIN_HTML.replace(
            "__CSS__", _css
        ).replace("__THEME_BG__", normalize_theme(self.app.theme)["bg"]
        ).replace("__VERSION__", APP_VERSION)
        if _bg_url:
            body = body.replace("<body>", '<body class="has-bg">', 1)
        tpl = "const TOKEN = '__TOKEN__';"
        token_js = json.dumps(self.token).replace("</", "<\\/")
        if tpl in body:
            body = body.replace(tpl, "const TOKEN = " + token_js + ";")
        else:
            # 模板里的写法改了也不能把口令弄丢：退回粗替换
            body = body.replace("__TOKEN__", self.token.replace("</", "<\\/"))

        raw = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Zerolfs", "1")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(raw)

    def do_POST(self):
        """统一兜底：任何分支的意外异常都回一个 JSON，别让连接被直接掐断。"""
        self._body_seen = False
        try:
            self._post_impl()
        except Exception as exc:
            log(f"控制台接口异常：{exc}")
            try:
                self._json({"ok": False, "msg": "服务器内部错误"}, 500)
            except Exception:
                self.close_connection = True
        # 有些分支（如 /api/natter/start）不看请求体：body 没读就留在 socket 里，
        # 这条 keep-alive 连接的下一个请求会被拼成 "{}GET ..." → 501。
        # 没读就干脆不复用这条连接。
        if not getattr(self, "_body_seen", False):
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except (TypeError, ValueError):
                n = 0
            if n > 0:
                self.close_connection = True

    def _post_impl(self):
        if not self._host_ok() or not self._token_ok():
            # 旧控制台标签页/外部脚本用过期口令调停机接口时，留一条痕迹：
            # 本机出现过「所有实例每隔一阵被自动停掉」，就是旧页面的定时器干的。
            try:
                if urlsplit(self.path).path == "/api/shutdown":
                    _ip = str((self.client_address or ("?",))[0] or "-")
                    if _ip.startswith("::ffff:"):
                        _ip = _ip[7:]
                    log("拒绝了一次 /api/shutdown（口令不对，来源 %s，UA=%s）"
                        % (_ip, self.headers.get("User-Agent") or "-"))
            except Exception:
                pass
            self.close_connection = True     # 带 body 的请求没读，留着会污染 keep-alive
            self._json({"ok": False, "msg": "forbidden"}, 403)
            return
        path = urlsplit(self.path).path
        if path == "/api/media/tracks":
            # 「视频配置」：列出选中文件的全部音轨与字幕轨
            d = self._body()
            p = self.app.verified_console_path(str(d.get("path") or ""))
            if p is None:
                self._json({"ok": False, "msg": "文件不存在，或不在分享范围内"})
                return
            # 选文件夹时看第一集：整季的文件通常编码一致，够用来做配置
            if p.is_dir():
                pl = self.app.folder_playlist(p)
                if not pl:
                    self._json({"ok": False, "msg": "这个文件夹里没有可以播放的视频"})
                    return
                p = pl[0]
                note = "按第一集读取（整季通常是同一套音轨/字幕）"
            else:
                note = ""
            if p.suffix.lower() not in VIDEO_EXT:
                self._json({"ok": False, "msg": "只有视频文件可以配置"})
                return
            tr = self.app._probe_tracks(p)
            if not tr:
                self._json({"ok": False, "msg": "读不出这个文件的音轨信息（ffprobe 失败）"})
                return
            info = self.app._probe(p) or {}
            self._json({"ok": True, "file": p.name, "note": note,
                        "audio": tr.get("audio") or [],
                        "subs": tr.get("subs") or [],
                        "duration": info.get("duration") or 0,
                        "auto_sub": info.get("sub_index")})
            return
        if path == "/api/media/precache":
            # 「预缓存」：把当前音轨/字幕组合整片转好，后台跑，前台轮询进度
            d = self._body()
            ok, msg, job = self.app.precache_start(
                str(d.get("path") or ""),
                d.get("audio_index"), d.get("sub_index"))
            self._json({"ok": ok, "msg": msg, "job": job})
            return
        if path == "/api/media/precache/cancel":
            d = self._body()
            ok, msg = self.app.precache_cancel(
                str(d.get("path") or ""),
                d.get("audio_index"), d.get("sub_index"))
            self._json({"ok": ok, "msg": msg})
            return
        if path == "/api/media/precache/status":
            d = self._body()
            self._json({"ok": True,
                        "job": self.app.precache_status(str(d.get("path") or ""),
                                                        d.get("audio_index"),
                                                        d.get("sub_index"))})
            return
        if path == "/api/media/precache/delete":
            d = self._body()
            ok, msg = self.app.precache_delete(str(d.get("rel") or ""))
            self._json({"ok": ok, "msg": msg})
            return
        if path == "/api/room/create":
            d = self._body()
            room, err = self.app.room_create(str(d.get("path") or ""),
                                             d.get("ttl_min") or 360,
                                             str(d.get("title") or ""),
                                             d.get("audio_index"),
                                             d.get("sub_index"))
            if err:
                self._json({"ok": False, "msg": err})
                return
            self._json({"ok": True, "room": self.app.room_snapshot()})
            return
        if path == "/api/room/stop":
            self._body()
            ok, msg = self.app.room_stop()
            self._json({"ok": ok, "msg": msg})
            return
        if path == "/api/room/rename":
            d = self._body()
            ok, msg = self.app.room_rename(str(d.get("title") or ""))
            self._json({"ok": ok, "msg": msg, "room": self.app.room_snapshot()})
            return
        if path == "/api/owner":
            d = self._body()
            if "name" not in d:
                # 空 body 直接把署名清空并落盘，等于「截断的请求 = 删掉署名」
                self._json({"ok": False, "msg": "缺少 name 字段"}, 400)
                return
            name = str(d.get("name") or "").strip()[:30]
            self.app.cfg["owner_name"] = name
            try:
                self.app.save_config()
            except Exception as exc:
                self._json({"ok": False, "msg": "配置没存上：%s" % exc}, 500)
                return
            log(f"站长署名：{name or '（空）'}")
            self._json({"ok": True, "name": name})
            return
        if path == "/api/set-dualstack":
            body = self._body()
            on = bool(body.get("on"))
            self.app.cfg["dual_stack"] = on
            try:
                self.app.save_config()
            except Exception as exc:
                self._json({"ok": False, "msg": "配置没存上：%s" % exc}, 500)
                return
            try:
                if on:
                    self.app.natter.on_outer = self.app._mirror
                    self.app._mirror(self.app._cur_outer_port())
                else:
                    self.app.natter.on_outer = None
                    self.app._mirror(0)
            except Exception as exc:
                self._json({"ok": False, "msg": "切换失败：%s" % exc}, 500)
                return
            log(f"双栈开关：{'开' if on else '关'}")
            self._json({"ok": True, "on": on})
            return
        if path == "/api/set-domain":
            body = self._body()
            # 大小写照原样保留：DNS 本身不区分大小写，但用户填什么样就该显示什么样，
            # 复制出去的链接也跟着他的写法走（以前这里 .lower() 会把大写直接吞掉）
            host = str(body.get("host") or "").strip()
            if host:
                # 容错：有人会把 https:// 或结尾斜杠一起粘进来
                host = re.sub(r"^https?://", "", host, flags=re.I).split("/")[0].split(":")[0]
                host = host.rstrip(".")                 # 结尾的点（FQDN 写法）去掉
                if not re.fullmatch(r"(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}", host):
                    self._json({"ok": False, "msg": "域名格式不对，像 example.com 这样填"}, 400)
                    return
            self.app.cfg["public_host"] = host
            try:
                self.app.save_config()
            except Exception as exc:
                self._json({"ok": False, "msg": "配置没存上：%s" % exc}, 500)
                return
            log(f"公网域名已设为 {host or '（清空，改用 IP 链接）'}")
            self._json({"ok": True, "host": host})
            return
        if path == "/api/theme":
            # 控制台「配色方案」：target 选 main（控制台）/ share（分享页）/
            # party（一起看），六个颜色逐项校验后落盘。reset=true 恢复出厂；
            # follow=true（分享页/一起看）删掉单独配色，改回跟控制台走。
            # 只传一部分颜色时以当前配色为底覆盖，空 body 不会把配色重置掉。
            body = self._body()
            target = str(body.get("target") or "main")
            attr, key = {"main": ("theme", "theme"),
                         "share": ("theme_share", "theme_share"),
                         "party": ("theme_party", "theme_party")}.get(
                             target, (None, None))
            if not attr:
                self._json({"ok": False, "msg": "target 不对"}, 400)
                return
            if target != "main" and body.get("follow"):
                with self.app._cfg_lock:
                    self.app.cfg.pop(key, None)
                    setattr(self.app, attr,
                            normalize_theme(self.app.cfg.get("theme")))
                    saved = self.app.save_config()
                if not saved:
                    self._json({"ok": False,
                                "msg": "配色没存上（config.json 可能只读或被占用）"})
                    return
                log("配色方案：%s 改为跟随控制台" % target)
                self._json({"ok": True, "follow": True,
                            "theme": getattr(self.app, attr)})
                return
            cur = getattr(self.app, attr)
            if body.get("reset"):
                theme = dict(THEME_DEFAULTS)
            else:
                merged = dict(cur)
                got = False
                for ck in THEME_DEFAULTS:
                    v = body.get(ck)
                    if isinstance(v, str) and _HEX_RE.match(v.strip()):
                        merged[ck] = v
                        got = True
                if not got:
                    self._json({"ok": False, "msg": "没有可保存的颜色"}, 400)
                    return
                theme = normalize_theme(merged)
            with self.app._cfg_lock:
                setattr(self.app, attr, theme)
                self.app.cfg[key] = dict(theme)
                saved = self.app.save_config()
            if not saved:
                self._json({"ok": False,
                            "msg": "配色没存上（config.json 可能只读或被占用）"})
                return
            log("配色方案（%s）已更新：" % target + " ".join(
                "%s=%s" % (k, theme[k]) for k in THEME_DEFAULTS))
            self._json({"ok": True, "theme": theme, "target": target})
            return
        if path == "/api/theme/preset":
            # 配色预设：save 存一套、delete 删一套；「应用」由前端把六色
            # 填进面板、再走 /api/theme 保存到目标页面，不需要单独接口。
            body = self._body()
            action = str(body.get("action") or "save")
            name = str(body.get("name") or "").strip()[:20]
            if not name:
                self._json({"ok": False, "msg": "预设名称不能为空"}, 400)
                return
            if action not in ("save", "delete"):
                self._json({"ok": False, "msg": "action 不对"}, 400)
                return
            with self.app._cfg_lock:
                presets = [dict(p) for p in (self.app.cfg.get("theme_presets") or [])
                           if isinstance(p, dict) and p.get("name")]
                presets = [p for p in presets if p.get("name") != name]
                if action == "save":
                    if len(presets) >= 30:
                        self._json({"ok": False, "msg": "预设最多 30 套，先删几套"}, 400)
                        return
                    presets.append({"name": name,
                                    "theme": normalize_theme(body.get("theme"))})
                self.app.cfg["theme_presets"] = presets
                saved = self.app.save_config()
            if not saved:
                self._json({"ok": False, "msg": "预设没存上"}, 500)
                return
            log("配色预设（%s）已%s" % (name, "保存" if action == "save" else "删除"))
            self._json({"ok": True, "presets": [
                {"name": p["name"], "theme": dict(p["theme"])} for p in presets]})
            return
        if path == "/api/background":
            # 背景图上传：控制台用 FileReader 读成 base64 发过来，这里解码、
            # 校验图片头、写 data\bg\<target>.<ext>，再更新 config。
            # 单张上限 8MB（base64 后约 11MB）：必须放宽 _body 的默认 1MB，
            # 否则大于 750KB 的原图会被直接掐连接，前端只看到「连接被中止」。
            body = self._body(limit=12 * 1024 * 1024)
            target = str(body.get("target") or "")
            if target not in ("main", "share", "party"):
                self._json({"ok": False, "msg": "target 不对"}, 400)
                return
            bg_dir = DATA_DIR / "bg"
            if body.get("clear"):
                try:
                    bg_dir.mkdir(parents=True, exist_ok=True)
                    for old in bg_dir.glob(target + ".*"):
                        old.unlink(missing_ok=True)
                except OSError:
                    pass
                with self.app._cfg_lock:
                    self.app.cfg.setdefault("background", {})[target] = ""
                    saved = self.app.save_config()
                if not saved:
                    self._json({"ok": False, "msg": "配置没存上"}, 500)
                    return
                log("背景图（%s）已清除" % target)
                self._json({"ok": True, "url": ""})
                return
            data = str(body.get("data") or "")
            if not data:
                self._json({"ok": False, "msg": "没有收到图片"}, 400)
                return
            if len(data) > 12 * 1024 * 1024:
                self._json({"ok": False, "msg": "图片太大（上限 8MB）"}, 400)
                return
            try:
                raw = base64.b64decode(data, validate=False)
            except Exception:
                self._json({"ok": False, "msg": "图片数据损坏"}, 400)
                return
            if len(raw) > 8 * 1024 * 1024:
                self._json({"ok": False, "msg": "图片太大（上限 8MB）"}, 400)
                return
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
                self._json({"ok": False, "msg": "只支持 JPG / PNG / WebP / GIF"}, 400)
                return
            name = "%s.%s" % (target, ext)
            try:
                bg_dir.mkdir(parents=True, exist_ok=True)
                for old in bg_dir.glob(target + ".*"):
                    if old.name != name:
                        old.unlink(missing_ok=True)
                (bg_dir / name).write_bytes(raw)
            except OSError as exc:
                self._json({"ok": False, "msg": "图片没存上：%s" % exc}, 500)
                return
            with self.app._cfg_lock:
                self.app.cfg.setdefault("background", {})[target] = name
                saved = self.app.save_config()
            if not saved:
                self._json({"ok": False, "msg": "配置没存上"}, 500)
                return
            log("背景图（%s）已更新：%s，%d KB" % (target, name, len(raw) // 1024))
            self._json({"ok": True, "url": self.app.background_for(target)[0]})
            return
        if path == "/api/open-share":
            self._body()                 # 读掉可能的 body，别让残留字节污染 keep-alive
            try:
                if os.name == "nt":
                    os.startfile(str(self.app.root))
                else:
                    subprocess.Popen(["xdg-open", str(self.app.root)])
                self._json({"ok": True})
            except Exception as exc:
                self._json({"ok": False, "msg": str(exc)})
            return
        if path == "/api/natter/start":
            self._body()
            ok, msg = self.app.natter.start()
            self._json({"ok": ok, "msg": msg})
            return
        if path == "/api/natter/stop":
            self._body()
            ok, msg = self.app.natter.stop()
            self._json({"ok": ok, "msg": msg})
            return
        if path == "/api/natter/upnp":
            d = self._body()
            if "on" not in d:
                # 缺字段时如果宽容成 False，一个空 POST 就会静默关掉 UPnP 并重启 Natter
                self._json({"ok": False, "msg": "缺少 on 字段"}, 400)
                return
            ok, msg = self.app.set_upnp(as_bool(d.get("on")))
            restarted = False
            if ok and self.app.natter.running():
                # stop/start 都要看真实结果：以前无论成败都回「已重启」，
                # 用户会以为 -U 已经生效，其实旧进程还在跑。
                rok, rmsg = self.app.natter.restart()
                restarted = rok
                if not rok:
                    ok = False
                    msg = f"设置已保存，但 ZerolSTUN 重启失败：{rmsg}"
            self._json({"ok": ok, "msg": msg,
                        "restarted": restarted,
                        "note": "ZerolSTUN 已重启使设置生效" if restarted else ""})
            return

        if path == "/api/natter/autostart":
            d = self._body()
            if "on" not in d:
                self._json({"ok": False, "msg": "缺少 on 字段"}, 400)
                return
            ok, msg = self.app.set_autostart(as_bool(d.get("on")))
            self._json({"ok": ok, "msg": msg,
                        "note": "下次启动生效，本次 ZerolSTUN 不受影响"})
            return
        if path == "/api/tokens/create":
            d = self._body()
            if "scopes" in d and not isinstance(d.get("scopes"), list):
                self._json({"ok": False, "msg": "scopes 必须是数组"}, 400)
                return
            if "play" in d and d.get("play") is not None and \
                    not isinstance(d.get("play"), list):
                self._json({"ok": False, "msg": "play 必须是数组或 null"}, 400)
                return
            code_raw = str(d.get("code") or "")
            code_norm = re.sub(r"[^\w\-]", "", code_raw)[:32]
            if code_norm and code_norm == self.app.session_code:
                self._json({"ok": False,
                            "msg": "这个口令和 config 里的常驻口令重名，会被它挡住，换一个"})
                return
            try:
                ttl = int(float(d.get("ttl") or 0))
                max_uses = int(float(d.get("max_uses") or 0))
            except (TypeError, ValueError, OverflowError):
                # OverflowError：json 默认接受 Infinity / 1e400，int(float('inf')) 会抛
                self._json({"ok": False, "msg": "ttl / max_uses 必须是数字"})
                return
            # 夹到合理区间：负数次数会被当成「不限次」，超大 ttl 会让 expires 溢出
            ttl = max(0, min(ttl, 10 * 365 * 86400))
            max_uses = -1 if max_uses < 0 else min(max_uses, 100000)
            # 权限值必须过 valid_scopes：否则随便塞个 "bogus" 也算一项权限。
            # 一项都没有时，create() 只接受「带留言」的纯文字口令。
            scopes = self.app.valid_scopes(d.get("scopes") or [])
            play = self.app.valid_play(d.get("play"), scopes)
            noplay = self.app.compute_noplay(scopes, play)
            item, err = self.app.tokens.create(
                ttl, max_uses,
                str(d.get("label") or ""), str(d.get("code") or ""),
                scopes,
                str(d.get("note") or "").strip()[:300],
                noplay=noplay,
            )
            if err:
                self._json({"ok": False, "msg": err})
                return
            log(f"生成分享口令 {item['code']}")
            self._json({"ok": True, "item": item, "url": self.app.make_url(item["code"])})
            return
        if path == "/api/share-text":
            # 控制台「复制」用：返回整段可以直接发给对方的文案
            d = self._body()
            text = self.app.share_text(str(d.get("code") or ""), str(d.get("url") or ""))
            self._json({"ok": True, "text": text})
            return
        if path == "/api/tokens/revoke":
            d = self._body()
            ok = self.app.tokens.revoke(str(d.get("code") or ""))
            self._json({"ok": ok, "msg": "" if ok else "该口令不存在"})
            return
        if path == "/api/open-path":
            d = self._body()
            ok, msg = self.app.open_path(str(d.get("path") or ""))
            self._json({"ok": ok, "msg": msg})
            return
        if path == "/api/uploads/open":
            d = self._body()
            ok, msg = self.app.open_upload_location(d.get("time"))
            self._json({"ok": ok, "msg": msg})
            return
        if path == "/api/tokens/scopes":
            d = self._body()
            if "scopes" in d and not isinstance(d.get("scopes"), list):
                self._json({"ok": False, "msg": "scopes 必须是数组"}, 400)
                return
            if "play" in d and d.get("play") is not None and \
                    not isinstance(d.get("play"), list):
                self._json({"ok": False, "msg": "play 必须是数组或 null"}, 400)
                return
            code = str(d.get("code") or "")
            scopes = self.app.valid_scopes(d.get("scopes") or [])
            play = (self.app.valid_play(d.get("play"), scopes)
                    if "play" in d else None)
            noplay = (self.app.compute_noplay(scopes, play)
                      if play is not None else None)
            label = str(d.get("label") or "").strip()[:60] if "label" in d else None
            note = str(d.get("note") or "").strip()[:300] if "note" in d else None
            ok, msg = self.app.tokens.set_scopes(code, scopes, noplay, label, note)
            # 只在真正改成功时记「更新」，否则日志里会出现一条看起来改成功、其实被拒的记录
            if ok:
                play_txt = ("未动" if noplay is None
                            else ("全部开启" if not noplay else f"关闭 {noplay}"))
                log(f"口令 {code} 更新：权限 {scopes}，在线播放 {play_txt}，"
                    f"备注 {'未动' if label is None else repr(label)}，"
                    f"留言 {'未动' if note is None else '已改'}")
            else:
                log(f"口令 {code} 更新被拒绝：{msg}")
            self._json({"ok": ok, "msg": msg})
            return
        if path == "/api/extra/add":
            d = self._body()
            mode = str(d.get("mode") or "folder")
            if mode == "file":
                paths, err = self.app.pick_file()
                if err:
                    self._json({"ok": False, "msg": err})
                    return
                if not paths:
                    self._json({"ok": True, "msg": "已取消", "added": 0})
                    return
                added, fail = 0, []
                for pth in paths:
                    ok, m = self.app.add_extra(pth)
                    if ok:
                        added += 1
                    elif m:
                        fail.append(f"{Path(pth).name}：{m}")
                self._json({"ok": True, "added": added,
                            "msg": "" if not fail else "；".join(fail)})
                return
            picked = str(d.get("path") or "").strip()
            if not picked:
                picked, err = self.app.pick_folder()
                if err:
                    self._json({"ok": False, "msg": err})
                    return
                if not picked:
                    self._json({"ok": True, "msg": "已取消"})
                    return
            ok, msg = self.app.add_extra(picked)
            self._json({"ok": ok, "msg": msg, "path": picked})
            return
        if path == "/api/extra/remove":
            d = self._body()
            ok, msg = self.app.remove_extra(str(d.get("path") or ""))
            self._json({"ok": ok, "msg": msg})
            return
        if path == "/api/shutdown":
            # 服务正常不该被莫名其妙停掉。把调用方写进日志（IP:端口、UA、
            # 本机对应进程），出现「隔一阵就自己停」时能直接揪出是谁。
            # 只在下线时多跑一次 netstat/tasklist，平时没有开销。
            # netstat/tasklist 在中文 Windows 上按 GBK 输出（不是 UTF-8）：
            # 显式指定编码 + replace，否则读输出的线程会抛 UnicodeDecodeError。
            ip, cport = (self.client_address or ("?", "?"))[:2]
            ip = str(ip or "-")
            if ip.startswith("::ffff:"):
                ip = ip[7:]
            try:
                cport = int(cport or 0)
            except (TypeError, ValueError):
                cport = 0
            log("收到停止指令（来源 %s:%s，UA=%s，Referer=%s）"
                % (ip, cport,
                   self.headers.get("User-Agent") or "-",
                   self.headers.get("Referer") or "-"))
            try:
                who = ""
                try:
                    out = subprocess.run(
                        ["netstat", "-ano", "-p", "tcp"],
                        capture_output=True, timeout=3,
                        encoding="gbk", errors="replace",
                        creationflags=CREATE_NO_WINDOW).stdout or ""
                    for line in out.splitlines():
                        if "ESTABLISHED" not in line:
                            continue
                        parts = line.split()
                        if len(parts) < 5:
                            continue
                        # 回环连接在 netstat 里有两行（服务端一行、客户端一行），
                        # 只认「本地端口 = 请求方端口、对端端口 = 本服务端口」那行，
                        # 否则拿到的是自己的 pid（python.exe），不是调用方。
                        lport = parts[1].rsplit(":", 1)[-1]
                        rport = parts[2].rsplit(":", 1)[-1]
                        if lport == str(cport) \
                                and rport == str(getattr(self.server,
                                                         "server_port", -1)):
                            cpid = parts[-1]
                            tl = subprocess.run(
                                ["tasklist", "/FI", "PID eq " + cpid,
                                 "/FO", "CSV", "/NH"],
                                capture_output=True, timeout=3,
                                encoding="gbk", errors="replace",
                                creationflags=CREATE_NO_WINDOW).stdout or ""
                            cname = (tl.strip().split(",")[0].strip('"')
                                     if tl.strip() else "?")
                            who = "pid=%s %s" % (cpid, cname)
                            break
                except Exception as exc:
                    who = "查询失败：%s" % exc
                if who:
                    log("停止指令的客户端进程：%s" % who)
            except Exception:
                pass
            self._json({"ok": True})
            threading.Thread(target=self.app.shutdown, daemon=True).start()
            return
        # 未知路径：body 没读，不能让这条连接继续复用（残留字节会被当请求行）
        self.close_connection = True
        self._json({"ok": False, "msg": "unknown"}, 404)


# ---------------------------------------------------------------- 主程序

class App:
    def __init__(self, cfg):
        self.cfg = cfg
        # 全站配色：只有六个可调颜色，其余色阶由 theme_css() 从它们派生。
        # 存 config.json 的 theme 字段；控制台「配色方案」保存后这里同步更新。
        # 分享页 / 一起看可以各自覆盖（theme_share / theme_party），没设就继承。
        self.theme = normalize_theme(cfg.get("theme"))
        self.theme_share = normalize_theme(cfg.get("theme_share") or cfg.get("theme"))
        self.theme_party = normalize_theme(cfg.get("theme_party") or cfg.get("theme"))
        # 进程组兜底：把当前进程挂进 KILL_ON_JOB_CLOSE 的 Job，zerolfs 退出（含被强杀）
        # 时内核自动终止所有 ffmpeg 子进程，不留孤儿。句柄要一直持有，绝不 close。
        self._job = _join_kill_on_close_job()
        # 可重入：add_extra/remove_extra 要把「读-判-改-存」整段锁住，
        # 里面又调 save_config（同一把锁），用 Lock 会自己把自己锁死。
        # 放最前面是因为启动清理可能马上要写配置。
        self._cfg_lock = threading.RLock()
        # config.json 是手改的文件，类型写坏不能让 pythonw 无声无息地死掉：
        # 每个关键字段都兜底回默认值并写日志
        share_dir = str(cfg.get("share_dir") or "share")
        self.root = Path(share_dir) if Path(share_dir).is_absolute() \
            else APP_DIR / share_dir
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            self.root = self.root.resolve()
        except OSError as exc:
            raise StartupError(f"分享目录无法创建：{self.root}（{exc}）") from exc
        # 启动清理：已经不存在的额外分享记录，别留在 config.json 里当哑巴（见函数注释）
        _changed, dropped, _startup_renames = prune_missing_extras(cfg)
        if _changed:
            self.save_config()
        for d in dropped:
            log(f"启动清理：额外分享已不存在，记录已移除 {d}")
        self.mounts = extra_mounts(cfg)
        try:
            self.port = int(cfg["port"])
        except (TypeError, ValueError):
            self.port = 328
            log("config.json 的 port 无效，回退默认 328")
        try:
            self.admin_port = int(cfg["admin_port"])
        except (TypeError, ValueError):
            self.admin_port = 411
            log("config.json 的 admin_port 无效，回退默认 411")
        self.natter = Natter(cfg, self.port)
        self.tokens = TokenStore(TOKENS_PATH)
        # 启动时跟随过改名的，权限范围也要跟着换——否则发了的链接会突然打不开。
        # 放在这里是因为 prune 跑在 TokenStore 之前，那时还没法读写口令。
        if _startup_renames:
            self._retarget_scopes(_startup_renames)
        self.activity = Activity()
        # 控制台「性能计量」：文件分享谁在看 + 进程资源占用
        self.viewers = Viewers()
        self._watch_dur_lock = threading.Lock()
        self._watch_dur = {}
        self._watch_dur_busy = set()
        self.perf = SysPerf()
        # 上传闸门：同时最多 N 个，超过直接回 429；每口令每天累计上限（跨重启保留）
        self.upload_slots = threading.Semaphore(self.upload_concurrency())
        self._quota_lock = threading.Lock()
        self._quota_date, self._quota = self._load_quota()
        # 注意：残留临时文件的清理放在 serve() 里、确认自己是唯一实例之后再做。
        # 以前放在这里，重复双击一次就会把正在跑的那一份的上传临时文件和
        # data\mkv_cache 一起删掉——正在看的人当场黑屏。
        self.open_access = as_bool(cfg.get("open_access"), False)
        self.session_code = self._session_code()
        self.admin_token = os.environ.get("ZEROLFS_ADMIN_TOKEN") or self._admin_token()
        self.v6, self.v6_other, self.lan, self._v6_tmp_n = local_addresses()
        self.local_ips = set(self.v6 + self.v6_other + self.lan + ["127.0.0.1", "::1"])
        self._addr_lock = threading.Lock()
        self._pub = None
        self._adm = None
        self._tray = None
        self._uplog_lock = threading.Lock()
        self._reply_log_lock = threading.Lock()
        self._scan_cache = None
        # 控制台每 2.5 秒拉一次 /api/state，里头含「分享目录根层清单」。
        # 每次现扫一遍根目录（每个文件夹还要数到 1000 项）在挂了几个大目录之后
        # 会白吃一份 CPU：给它一个几秒的短缓存，刷新感不变、闲时几乎不扫盘。
        self._items_cache = None
        # 挂载同步（改名跟随 / 删除同步）放后台，别占着 state 请求
        self._start_heal_loop()
        # ---- 在线播放（HLS 转码）
        self._ffmpeg = find_ffmpeg()
        # 以前这里跑三项探测（nvenc / zscale / libplacebo，各起一次 ffmpeg 空跑），
        # 合计 1.5 秒——而在线播放的视频**一律 `-c:v copy`**，不重编码、不做 tone
        # mapping，这三个结果只影响下面那句启动日志，纯粹是白等。
        # 现在全去掉；以后真要做服务端转码，再按需单独测（_detect_* 方法还在）。
        self._kf_cache = {}               # 关键帧探测结果（拖动重建用）
        self.hls = {}                     # sid -> HlsSession
        self.hls_lock = threading.RLock() # 可重入：start_hls 持锁时会调 stop_hls
        self.rooms = RoomStore()          # 一起看（同时最多一间）
        # 一起看状态通知（可选、通用、默认关闭）：配置齐全才在启动后发心跳与事件
        self.watch_notify = WatchNotifier(
            self.cfg.get("notify_watch") or {},
            self._watch_notify_payload, log_fn=log, base_dir=APP_DIR)
        self._probe_lock = threading.Lock()
        self._probe_cache = {}
        # 字幕抽取的共享缓存：抽一份给「同一个文件 + 同一个起点」的所有会话用。
        # 以前每个会话各抽一遍，频繁拖动重建时会同时跑好几个 ffmpeg 扫完整的
        # 大文件，把磁盘吃满、还让主转码跟着卡。
        self._sub_lock = threading.Lock()
        self._sub_jobs = {}               # 缓存路径 -> True（正在抽）
        # 预缓存（整片提前转好）的后台任务：key 与 _precache_dir 同一套，
        # 前端按「文件 + 音轨 + 字幕」轮询进度
        self._pc_lock = threading.Lock()
        self._pc_jobs = {}
        # 取消标志：输出目录 -> threading.Event（不塞进 job，job 要能直接序列化）
        self._pc_stop = {}
        # 先把目录建出来：和 share 并排，打开程序文件夹就能看见缓存放哪儿了
        # （首次预缓存也会自动建，这里只是让它提前存在）
        try:
            _precache_root().mkdir(exist_ok=True)
        except OSError:
            pass
        self.hls_max = self._int_cfg("hls_max_sessions", 3)
        if self._ffmpeg:
            log("在线播放已就绪：%s（视频直通 copy，不重编码）" % self._ffmpeg)
        else:
            log("未找到 ffmpeg：视频只能下载，不能在线转码播放")

    def _int_cfg(self, key, default):
        try:
            return max(1, int(self.cfg.get(key) or default))
        except (TypeError, ValueError):
            return default

    def _detect_nvenc(self):
        if not self._ffmpeg:
            return False
        try:
            r = subprocess.run([self._ffmpeg, "-hide_banner", "-encoders"],
                               capture_output=True, text=True, timeout=15,
                               encoding="utf-8", errors="replace",
                               creationflags=CREATE_NO_WINDOW)
            return "h264_nvenc" in (r.stdout or "")
        except Exception:
            return False

    def _detect_filter(self, vf):
        """空跑一帧确认某个滤镜链真的能跑（只看滤镜列表里有没有是不够的：
        libplacebo 在 320x180 黑帧上能过，换成 4K 片源就 VK_ERROR_OUT_OF_DEVICE_MEMORY）。"""
        if not self._ffmpeg:
            return False
        try:
            r = subprocess.run(
                [self._ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error",
                 "-f", "lavfi", "-i", "color=c=black:s=320x180:d=0.1",
                 "-vf", vf, "-frames:v", "1", "-f", "null", os.devnull],
                capture_output=True, text=True, timeout=30,
                encoding="utf-8", errors="replace",
                creationflags=CREATE_NO_WINDOW)
            return r.returncode == 0
        except Exception:
            return False

    def _detect_zscale(self):
        """zimg 的 tone mapping：拿一帧「带 HDR10 元数据」的合成画面空跑一遍。

        直接拿普通 SDR 黑帧试会报 no path between colorspaces（合成帧没有
        primaries/trc 信息，zscale 认不出输入），会误判成不可用。"""
        vf = ("scale=out_color_matrix=bt2020nc:out_range=tv,format=yuv420p10le,"
              "setparams=color_primaries=bt2020:color_trc=smpte2084"
              ":colorspace=bt2020nc," + TONEMAP_ZSCALE)
        return self._detect_filter(vf)

    def _detect_libplacebo(self):
        return self._detect_filter(TONEMAP_LIBPLACEBO)

    def notify(self, title, msg):
        """托盘气泡通知（pystray 可用时）；失败只写日志，不影响功能。"""
        log(f"{title}：{msg}")
        try:
            if self._tray is not None:
                self._tray.notify(msg, title)
        except Exception:
            pass

    def get_downloads_dir(self):
        """系统「下载」文件夹（Known Folder API），任何 Windows 机器都成立。"""
        # 测试隔离用；正常使用不设置，仍取系统「下载」。
        _override = os.environ.get("ZEROLFS_DOWNLOADS_DIR")
        if _override:
            return _override
        try:
            import ctypes
            from ctypes import wintypes

            class _GUID(ctypes.Structure):
                _fields_ = [("d1", ctypes.c_ulong), ("d2", ctypes.c_ushort),
                            ("d3", ctypes.c_ushort), ("d4", ctypes.c_ubyte * 8)]
            # FOLDERID_Downloads = {374DE290-123F-4565-9164-39C4925E467B}
            g = _GUID(0x374DE290, 0x123F, 0x4565,
                      (ctypes.c_ubyte * 8)(0x91, 0x64, 0x39, 0xC4, 0x92, 0x5E, 0x46, 0x7B))
            ptr = wintypes.LPWSTR()
            if ctypes.windll.shell32.SHGetKnownFolderPath(
                    ctypes.byref(g), 0, None, ctypes.byref(ptr)) == 0:
                path = ptr.value
                ctypes.windll.ole32.CoTaskMemFree(ptr)
                if path:
                    return path
        except Exception:
            pass
        return os.path.join(os.path.expanduser("~"), "Downloads")

    def _clean_stale_uploads(self):
        """启动时清掉强杀进程后残留的上传临时文件（.fsup-*.part）。

        临时文件落在「下载/<来源IP归属地>/」里，只扫一层子目录；文件名带
        可识别前缀 .fsup-、后缀 .part，不会误删别人家程序的未完成下载。
        """
        try:
            root = Path(self.get_downloads_dir())
        except Exception:
            return
        try:
            for sub in root.iterdir():
                if not sub.is_dir():
                    continue
                try:
                    for f in sub.iterdir():
                        if f.name.startswith(".fsup-") and f.name.endswith(".part"):
                            try:
                                f.unlink()
                                log(f"启动清理：删除残留上传临时文件 {f.name}")
                            except OSError:
                                pass
                except OSError:
                    continue
        except OSError:
            pass

    def uploads_log(self, limit=30):
        """最近的上传记录（新→旧），供控制台「收到的上传」卡片展示。"""
        try:
            p = DATA_DIR / "uploads_log.json"
            items = json.loads(p.read_text(encoding="utf-8")) if p.exists() else []
            return list(reversed(items))[:limit]
        except Exception:
            return []

    def upload_folder_name(self, ip):
        """下载文件夹里按来源建的文件夹名：IP + 归属地/运营商。
        ZerolSTUN 前缀照常保留；IPv6 的半角冒号换成全角冒号（Windows 文件夹名
        不允许半角冒号，全角「：」合法且视觉一致）。"""
        region = ip_region(ip)
        name = ip if not region else f"{ip} {region}"
        name = name.replace(":", "：")
        name = re.sub(r'[\\/:*?"<>|]', ' ', name).strip()
        return name or "未知来源"

    def append_reply_text(self, folder, text, when=None):
        """把一条文字回复追加进该来源文件夹里的同一个记录文件，返回写入字节数。

        同一个 IP 的每次文字回复都进同一个 REPLY_LOG_NAME 文件，以发送时间分段；
        不会为每次发送新建 txt/md。"""
        dest = Path(self.get_downloads_dir()) / folder
        dest.mkdir(parents=True, exist_ok=True)
        stamp = datetime.fromtimestamp(when if when is not None else time.time())
        # 带毫秒：同一秒里连续发多条也能靠时间区分开
        ts = stamp.strftime("%Y-%m-%d %H:%M:%S") + (".%03d" % (stamp.microsecond // 1000))
        block = f"[{ts}]\n{text}\n\n"
        raw = block.encode("utf-8")
        with self._reply_log_lock:
            with open(dest / REPLY_LOG_NAME, "ab") as f:
                f.write(raw)
                f.flush()
                try:
                    os.fsync(f.fileno())
                except OSError:
                    pass
        return len(raw)

    def record_upload(self, ip, code, saved, folder, text="", record_file="", when=None):
        """登记一次访客发送（文字和/或文件）：写控制台日志 + 托盘通知。
        文件本体已由上传处理直接存进下载文件夹的来源子文件夹。"""
        region = ip_region(ip)
        location, isp = split_region_label(region)
        if not location:
            location = "本机/内网" if (ip in ("127.0.0.1", "::1", "本机") or ip in getattr(self, "local_ips", ())) else "未知"
        if not isp:
            isp = "未知"
        entry = {
            "time": when if when is not None else time.time(),
            "ip": ip,
            "region": region,
            "location": location,
            "isp": isp,
            "code": code,
            "folder": folder,
            "files": list(saved or []),
            "text": text or "",
            "record_file": record_file or "",
        }
        try:
            log_path = DATA_DIR / "uploads_log.json"
            with self._uplog_lock:
                items = []
                if log_path.exists():
                    try:
                        items = json.loads(log_path.read_text(encoding="utf-8"))
                    except Exception:
                        items = []
                items.append(entry)
                items = items[-200:]
                tmp = log_path.with_suffix(".tmp")
                tmp.write_text(json.dumps(items, ensure_ascii=False, indent=1),
                               encoding="utf-8")
                tmp.replace(log_path)
        except Exception as exc:
            # 文件本体已经存好了，这里只是控制台那条记录没写进去——
            # 一定要留痕，否则「收到的上传」少一条会完全无从排查。
            log(f"上传记录写入失败（文件已保存，仅记录缺失）：{exc}")
        nfiles = len(entry["files"])
        if entry["text"] and nfiles:
            what = f"文字回复和 {nfiles} 个文件"
        elif entry["text"]:
            what = "文字回复"
        else:
            what = f"{nfiles} 个文件"
        self.notify("收到访客发送",
                    f"{entry['region'] or ip} 发来了{what}，"
                    f"已存到「下载/{folder}」")

    def open_upload_location(self, when):
        """在资源管理器里定位一次访客发送的文件：优先选中上传的文件，其次是文字记录，最后打开文件夹。"""
        try:
            want = float(when)
        except (TypeError, ValueError):
            return False, "记录无效"
        entry = None
        for u in self.uploads_log(200):
            try:
                if abs(float(u.get("time", 0)) - want) < 1e-6:
                    entry = u
                    break
            except (TypeError, ValueError):
                continue
        if entry is None:
            return False, "找不到这次发送的记录"
        folder = str(entry.get("folder") or "")
        if (not folder) or folder in (".", "..") or any(c in folder for c in "/\\:") or "\x00" in folder:
            return False, "记录里的文件夹名无效"
        dest = Path(self.get_downloads_dir()) / folder
        if not dest.is_dir():
            return False, "上传文件夹不存在（可能已被移动或删除）"
        target = dest
        for fname in entry.get("files") or []:
            p = dest / str(fname)
            if p.is_file():
                target = p
                break
        else:
            rec = str(entry.get("record_file") or "")
            if rec and (dest / rec).is_file():
                target = dest / rec
        try:
            if os.name == "nt":
                if target.is_dir():
                    os.startfile(str(target))
                else:
                    subprocess.Popen(["explorer", "/select," + str(target)],
                                     creationflags=CREATE_NO_WINDOW)
            else:
                subprocess.Popen(["xdg-open", str(target if target.is_dir() else target.parent)])
            return True, ""
        except Exception as exc:
            return False, f"打开失败：{exc}"

    # -- 上传闸门与每日配额（防止有人拿到上传权限后反复传把盘写满）

    def upload_concurrency(self):
        try:
            n = int(self.cfg.get("upload_concurrency") or 2)
        except (TypeError, ValueError):
            n = 2
        return n if 1 <= n <= 16 else 2

    def upload_daily_limit(self):
        """每个口令每天最多可以传多少字节；0 表示不限。"""
        try:
            gb = float(self.cfg.get("upload_daily_gb") or 0)
        except (TypeError, ValueError):
            gb = 5.0
        return int(gb * 1024 ** 3) if gb > 0 else 0

    def _quota_path(self):
        return DATA_DIR / "upload_quota.json"

    def _load_quota(self):
        today = datetime.now().strftime("%Y-%m-%d")
        try:
            data = json.loads(self._quota_path().read_text(encoding="utf-8-sig"))
            if data.get("date") == today and isinstance(data.get("items"), dict):
                return today, {str(k): int(float(v)) for k, v in data["items"].items()}
        except Exception:
            pass
        return today, {}

    def _quota_save_locked(self):
        try:
            p = self._quota_path()
            tmp = p.with_suffix(".tmp")
            tmp.write_text(
                json.dumps({"date": self._quota_date, "items": self._quota},
                           ensure_ascii=False), encoding="utf-8")
            tmp.replace(p)          # 原子替换，崩溃/掉电不会把配额文件写坏
        except OSError as exc:
            log(f"上传配额写入失败：{exc}")

    def _quota_roll(self):
        """跨天清零（调用方必须已持 _quota_lock）。"""
        today = datetime.now().strftime("%Y-%m-%d")
        if today != self._quota_date:
            self._quota_date, self._quota = today, {}
            self._quota_save_locked()

    def upload_quota_snapshot(self):
        with self._quota_lock:
            self._quota_roll()
            return dict(self._quota)

    def upload_quota_check(self, code, add_bytes):
        """原子地「检查并预留」额度。返回 (ok, used, limit)；limit=0 表示不限。

        检查与累加在同一把锁里完成：以前 check 释放锁、add 才累加，并发两路
        请求可以同时通过预检、合计突破单口令日配额。现在超限就直接拒，不预留；
        预留成功后调用方要 upload_quota_settle 精确结算，失败则 upload_quota_release 回滚。
        """
        limit = self.upload_daily_limit()
        add = int(add_bytes)
        with self._quota_lock:
            self._quota_roll()
            used = int(self._quota.get(code, 0))
            if limit and used + add > limit:
                return False, used, limit
            self._quota[code] = used + add
            self._quota_save_locked()
        return True, used, limit

    def upload_quota_settle(self, code, reserved, actual):
        """结算：把 check 时预留的 reserved 改成实际落盘字节 actual。"""
        with self._quota_lock:
            self._quota_roll()
            cur = int(self._quota.get(code, 0))
            self._quota[code] = max(0, cur - int(reserved) + int(actual))
            self._quota_save_locked()

    def upload_quota_release(self, code, reserved):
        """上传失败：回滚 check 时预留的额度。"""
        self.upload_quota_settle(code, reserved, 0)

    # -- 口令
    def _session_code(self):
        """不再自动生成口令：只有 config 里显式写死 token 时才有一个常驻口令。"""
        return (self.cfg.get("token") or "").strip()

    def _admin_token(self):
        f = DATA_DIR / "admin_token.txt"
        try:
            if f.exists():
                t = f.read_text(encoding="utf-8").strip()
                if len(t) >= 8:
                    return t
        except OSError:
            pass
        t = secrets.token_urlsafe(16)
        try:
            f.write_text(t, encoding="utf-8")
        except OSError:
            pass
        return t

    def auth(self, code):
        """返回 (是否放行, 口令条目)。

        先按口令解析，再落到 open_access：这样开着“完全放开”时，带 k 的
        纯文字口令/留言仍然按它自己的权限显示，不会突然变成整站公开。
        """
        if code:
            if self.session_code and code == self.session_code:
                return True, {"code": code, "session": True, "uses": -1, "expires": 0}
            item = self.tokens.find(code)
            if item:
                # 权限为空的口令只有一种合法形态：带留言的「只留文字」链接。
                # 两样都空（旧数据 / 手改坏了）一律当无效链接，避免亮出一个空页面。
                if not (item.get("scopes") or []) and not self.note_only(item):
                    return False, None
                return True, item
        if self.open_access:
            return True, None
        return False, None

    @staticmethod
    def note_only(entry):
        """这条口令是不是「只留文字」：没有可访问权限，只有一段留言。"""
        if not entry or entry.get("session"):
            return False
        if entry.get("scopes"):
            return False
        return bool((entry.get("note") or "").strip())

    def allowed(self, entry, kind, path=None):
        """检查这条口令能不能访问某个范围。entry 为 None（open_access）时全放行。"""
        if entry is None:
            return True
        if entry.get("session"):
            return True                      # config 里写死的常驻口令 = 信任
        scopes = entry.get("scopes") or []
        if not scopes:
            return False                     # 权限全部收回 = 一律拒绝（2026-11-22 语义修正）
        if kind == "share":
            return "share" in scopes
        for s in scopes:
            if not isinstance(s, str) or not s.startswith("extra:"):
                continue
            try:
                if Path(s[6:]) == path:
                    return True
            except Exception:
                continue
        return False

    def hidden_in(self, root, target):
        """目标路径里是否含隐藏名（`.`/`_` 开头）。

        挂载根**自己的名字不算**：额外分享是主人显式加进来的，`_音轨测试`、
        `.Lanshare` 这种名字一样得能点开。以前这里连 root.name 一起判，
        结果整个挂载被当成隐藏目录——目录页进得去，里面每个文件都 404
        （同一个目录如果按「单个文件」挂进来反而正常，就是这么来的）。
        根底下再藏的隐藏文件照样拦。"""
        try:
            root = Path(root)
            target = Path(target)
            if target == root:
                return False
            # relative_to 不含 root 自己，root 的名字天然被排除在外
            return any(is_hidden_name(p) for p in target.relative_to(root).parts)
        except (ValueError, OSError):
            return False

    def _scope_needs_play(self, scope):
        """这个权限范围要不要「允许在线播放」这个开关。

        - 单个 .mkv 文件要：浏览器放不了，必须转码，所以要能给个「只让下载」。
        - **文件夹也算**：文件夹的开关管它底下所有视频（在线播放走到
          `/x/<别名>/…` 时 scope 就是挂载根，一句 `scope in noplay` 就够）。
          控制台只在「文件夹里真有 mkv」时才把这个开关显示出来
          （state 的 `has_mkv`），这里不重复扫盘。
        - mp4 不在这个开关的判据里，但文件夹里的 mp4 走 `?play=1`（转码版）
          同样会被这条拦住——「关掉在线播放」就是只能下载，口径一致。
        """
        if not isinstance(scope, str) or not scope.startswith("extra:"):
            return False
        try:
            p = Path(scope[6:])
            if p.is_dir():
                return True
            return p.suffix.lower() == ".mkv" and p.is_file()
        except Exception:
            return False

    def valid_play(self, play, scopes):
        """把前端提交的「允许播放」列表收敛到 scopes 里。None 表示没改。"""
        if play is None:
            return None
        if not isinstance(play, (list, tuple)):
            return []
        allowed = set(scopes or [])
        return [str(s) for s in play if str(s) in allowed]

    def compute_noplay(self, scopes, play):
        """允许播放列表 → 禁止播放列表。

        play 为 None（旧接口 / 没传）= 全部允许，返回 None。
        只有「带开关的范围」会进 noplay：单个 mkv、以及文件夹（管整个挂载）；
        mp4 和分享目录没有开关，永远可播。"""
        if play is None:
            return None
        allow = set(play or [])
        return [s for s in (scopes or [])
                if self._scope_needs_play(s) and s not in allow]

    def allowed_play(self, entry, scope):
        """这条口令能不能在线播放某个范围（只拦 mkv 转码播放）。"""
        if entry is None or entry.get("session"):
            return True
        noplay = entry.get("noplay")
        if not noplay:
            return True                      # 旧口令 / 没关过 = 默认允许
        return scope not in noplay

    def begin_transfer(self, code, key):
        """下载/打包开始前预占一次；返回 (ok, 错误文案)。"""
        if not code or self.open_access or code == self.session_code:
            return True, ""
        ok, reason, left = self.tokens.reserve_transfer(code, key)
        if ok:
            return True, ""
        msg = {
            "busy": "这条链接正在传输中，请等当前下载结束（或稍后重试）。",
            "exhausted": "这条链接的下载次数已经用完了，请向分享者索取新链接。",
            "missing": "链接无效或已失效。",
        }.get(reason, "链接无效或已失效。")
        return False, msg

    def end_transfer(self, code, key, completed):
        if not code or self.open_access or code == self.session_code:
            return
        self.tokens.finish_transfer(code, key, completed)

    def hls_key(self, src):
        try:
            return ("hls", str(Path(src).resolve()))
        except OSError:
            return ("hls", str(src))

    def begin_hls(self, code, src):
        """在线播放开始前预占一次；返回 (ok, 错误文案, 是否真的扣了次数)。"""
        if not code or self.open_access or code == self.session_code:
            return True, "", False
        ok, reason = self.tokens.reserve_hls(code, self.hls_key(src))
        if ok:
            return True, "", reason == "consumed"
        msg = {
            "exhausted": "这条链接的下载次数已经用完了，请向分享者索取新链接。",
            "missing": "链接无效或已失效。",
        }.get(reason, "链接无效或已失效。")
        return False, msg, False

    def hls_allowed(self, sess, code):
        """HLS 分片鉴权：只认创建/加入过这个会话的口令，且口令仍在。"""
        if getattr(sess, "public", False):
            return True
        if code:
            if code == self.session_code:
                return True
            if code not in getattr(sess, "codes", ()):
                return False
            codes = [code]
        else:
            codes = list(getattr(sess, "codes", ()) or ())
        for c in codes:
            if not c:
                continue
            if c == self.session_code:
                return True
            if not self.tokens.exists(c):
                continue
            if self.tokens.lease_valid(c, self.hls_key(sess.src)):
                return True
            item = self.tokens.find(c)
            if item:
                return True
        return False

    def _end_hls_leases(self, sess, only_code=None):
        """清掉会话相关的播放租约。

        only_code 给「只结束本次调用方那一路」用：只释放这一个口令的租约，
        别把共用同一路转码的其他口令一起作废（否则他们会 403 / 一次性链接被锁死）。
        """
        if only_code:
            codes = [only_code]
        else:
            codes = list(getattr(sess, "codes", ()) or ())
        for c in codes:
            self.tokens.release(c, self.hls_key(sess.src))

    # -- 一起看
    def scope_of(self, p):
        """这个路径属于哪个权限范围：share / extra:<根> / None（不在范围内）。"""
        p = Path(p)
        try:
            if p.is_relative_to(self.root):
                return "share"
        except OSError:
            pass
        for m in self.mounts:
            try:
                if p.is_relative_to(m["root"]):
                    return "extra:" + str(m["root"])
            except OSError:
                continue
        return None

    def folder_playlist(self, folder, cap=500):
        """一个文件夹里的视频，按「集数顺序」排好（EP2 在 EP10 前面）。

        一起看选文件夹就是「整季连播」：房间里放这个列表，房主在房间页右侧点着换集。
        只收这一层，不递归——电视剧是一集一个文件，混进子目录反而会把花絮/字幕也拉进来。"""
        out = []
        try:
            with os.scandir(folder) as it:
                for e in it:
                    if len(out) >= cap:
                        break
                    if is_hidden_name(e.name):
                        continue
                    try:
                        if e.is_file() and Path(e.name).suffix.lower() in VIDEO_EXT:
                            out.append(Path(e.path))
                    except OSError:
                        continue
        except OSError:
            return []
        out.sort(key=lambda p: natural_key(p.name))
        return out

    def video_folder_entry(self, folder, where):
        """文件夹 → 选片条目（没视频就返回 None）。

        判据和房间实际能播的东西必须一致：`folder_playlist` 只收这一层的视频，
        所以「视频全在子目录里」的父目录不算——选中它就是空房间。"""
        eps = self.folder_playlist(folder)
        if not eps:
            return None
        return {"path": str(Path(folder)), "name": Path(folder).name,
                "where": where, "kind": "dir", "count": len(eps)}

    def room_videos(self, limit=200):
        """控制台「一起看」下拉：跟「额外分享」一一对应。

        · 单个文件：是视频才列（非视频文件不列）
        · 文件夹：自己有视频（这一层）才列，选它就播这一层里的视频，不列里面的单集
        · 顺序：分享目录那部分在前，然后严格按 config 里额外分享的顺序

        一条挂载只出一个条目：一个文件夹不会既以「文件夹」出现、又把里面的
        每一集再列一遍——那样列表会翻好几倍，也和他心里「额外分享里有几样」对不上。"""
        out = []

        # 先把「已经转好」的缓存按源路径索引起来：
        # 源还在的条目要标「已缓存」，源已经不在的则单独作为一条出现
        cached = {}
        # 同一份内容换了文件名（源改名）时，路径对不上但指纹对得上，
        # 所以两个索引都建：列表里既认路径，也认「大小 + 修改时间」
        cached_fp = {}
        for _d, _m in _precache_ready_dirs():
            _src = str(_m.get("src") or "")
            if _src:
                try:
                    cached[str(Path(_src).resolve())] = (_d, _m)
                except OSError:
                    cached[_src] = (_d, _m)
            _fp = (_m.get("size"), _m.get("mtime_ns"))
            if _fp[0] is not None and _fp[1] is not None:
                cached_fp[_fp] = (_d, _m)

        # 分享目录：根层的文件夹 + 根层的视频（子目录里的东西不单独列，免得和文件夹条目重复）
        try:
            with os.scandir(self.root) as scit:
                entries = [e for e in scit if not is_hidden_name(e.name)]
        except OSError:
            entries = []
        dirs = sorted((e for e in entries if e.is_dir()), key=lambda e: natural_key(e.name))
        files = sorted((e for e in entries if not e.is_dir()),
                       key=lambda e: natural_key(e.name))
        for e in dirs:
            item = self.video_folder_entry(Path(e.path), "分享目录")
            if item is not None:
                out.append(item)
                if len(out) >= limit:
                    return out
        for e in files:
            if len(out) >= limit:
                return out
            if Path(e.name).suffix.lower() in VIDEO_EXT:
                out.append({"path": str(Path(e.path)), "name": e.name,
                            "where": "分享目录"})

        # 额外分享：一个挂载一个条目，顺序照 config
        for m in self.mounts:
            if len(out) >= limit:
                break
            if m["kind"] == "file":
                # 记录还挂在 config 里、文件已经被删掉的，不许再出现在下拉里
                try:
                    if not m["root"].is_file():
                        continue
                except OSError:
                    continue
                if m["root"].suffix.lower() in VIDEO_EXT:
                    out.append({"path": str(m["root"]), "name": m["root"].name,
                                "where": m["alias"], "kind": "file", "count": 1})
            else:
                item = self.video_folder_entry(m["root"], m["alias"])
                if item is not None:
                    out.append(item)

        # 已转好的缓存：源文件改名/移走/删掉以后，缓存本身还是完整可播的，
        # 也让它出现在下拉里（否则转了几十分钟的片子改个名就白转了）。
        # 源还在的跳过——那种情况上面已经按文件列出来了，不重复。
        # 列表里已有的文件（哪怕改了名），按指纹认出来，别再单独列一条
        listed_fp = set()
        for it in out:
            try:
                _st = Path(it.get("path") or "").stat()
                if _st.st_size:
                    listed_fp.add((_st.st_size, _st.st_mtime_ns))
            except (OSError, TypeError):
                pass
        for d, m in _precache_ready_dirs():
            if len(out) >= limit:
                break
            _fp = (m.get("size"), m.get("mtime_ns"))
            if _fp in listed_fp:
                continue        # 这份缓存对应的文件已经在上面列出来了
            src = str(m.get("src") or "")
            try:
                if src and Path(src).is_file():
                    continue
            except OSError:
                pass
            try:
                rel = d.relative_to(_precache_root()).as_posix()
            except (ValueError, OSError):
                continue
            # 优先用缓存自己的目录名：用户可能把它改成了更顺眼的中文片名
            stem = d.parent.name or Path(src).stem or "视频"
            if len(stem) > 26:
                stem = stem[:25] + "…"
            # 名字只用片名：同一部片有多种音轨/字幕时不加后缀，
            # 下拉里靠「来自预缓存」区分来源就够了
            out.append({"path": "precache://" + rel,
                        "name": stem,
                        "where": "已缓存", "kind": "precache",
                        "count": 1})

        # 标注 + 排序：源文件还在、但已经转好缓存的条目，也要让人一眼看见。
        # （之前只在源文件不在了才单独列出来，导致「我明明缓存了，下拉里却看不出来」）
        # 用 path 反查缓存索引，命中就打 cached 标记；已缓存的排到最前面，
        # 且是稳定排序，组内原有顺序不变。
        for it in out:
            p = it.get("path") or ""
            if p.startswith("precache://"):
                it["cached"] = True
                continue
            try:
                key = str(Path(p).resolve())
            except OSError:
                key = p
            hit = cached.get(key)
            if hit is None and cached_fp:
                try:
                    _st = Path(p).stat()
                    hit = cached_fp.get((_st.st_size, _st.st_mtime_ns))
                except OSError:
                    hit = None
            if hit is not None:
                it["cached"] = True
                it["cache_dir"] = str(hit[0])
        out.sort(key=lambda x: 0 if x.get("cached") else 1)
        return out

    @staticmethod
    def _public_url_ok(u):
        """状态通知里的链接只能用公开 http/https 地址：不带凭证/片段，不用本机回环。"""
        try:
            sp = urlsplit(str(u or ""))
        except ValueError:
            return False
        if sp.scheme not in ("http", "https") or not sp.hostname:
            return False
        if sp.username or sp.password or sp.fragment:
            return False
        h = sp.hostname.lower()
        if h == "localhost":
            return False
        try:
            import ipaddress
            ip = ipaddress.ip_address(h)
            if ip.is_loopback or ip.is_unspecified:
                return False
        except ValueError:
            pass
        return True

    def _watch_notify_join_url(self, room):
        """观众可加入的公开链接：不含房主凭证、不用本机回环；没有公开入口就返回空串。"""
        try:
            base = ""
            for b in (self.token_bases() or []):
                u = str(b.get("url") or "").strip()
                if self._public_url_ok(u):
                    base = u
                    break
            if not base:
                return ""
            if not base.endswith("/"):
                base += "/"
            url = "%swatch/%s?k=%s" % (base, quote(room.rid), quote(room.code))
            if len(url) > 512 or not self._public_url_ok(url):
                return ""
            return url
        except Exception:
            return ""

    def _watch_notify_payload(self):
        """当前一起看状态快照；没有房间 = idle。字段严格按通用推送协议。"""
        room = self.rooms.current()
        if room is None:
            return {"state": "idle"}
        info = room.notify_snapshot()
        # 刚开房 / 刚换集还没点播放时按协议算「放映中」；播过之后暂停才算 paused
        state = "playing" if (info["playing"] or not info["played_once"]) else "paused"
        pos = round(float(info["position"]), 3)
        dur = round(float(info["duration"]), 3)
        if dur > 0:
            pos = min(pos, dur)
        else:
            pos = 0.0
        node = self.cfg.get("notify_watch")
        inc = node.get("include") if isinstance(node, dict) else None
        if not isinstance(inc, dict):
            inc = {}

        def _on(k):
            return as_bool(inc.get(k), True)

        payload = {"state": state}
        if _on("title"):
            payload["title"] = str(info["title"] or "")[:60]
        if _on("episode"):
            payload["ep"] = int(info["ep"])
            payload["eps"] = int(info["eps"])
        if _on("position"):
            payload["position"] = pos
            payload["duration"] = dur
        if _on("rate"):
            payload["rate"] = round(float(info["rate"]), 3)
        if _on("members"):
            payload["members"] = int(info["members"])
        if _on("join_url"):
            join = self._watch_notify_join_url(room)
            if join:
                payload["join_url"] = join
        return payload

    def kick_watch_notify(self):
        """房间状态变化后尽快推送（后台线程发送，不阻塞播放/房间逻辑）。"""
        try:
            self.watch_notify.kick()
        except Exception:
            pass

    def watch_notify_config(self):
        """控制台配置面板读取：只返回配置字段，不返回密钥内容。"""
        node = self.cfg.get("notify_watch")
        node = node if isinstance(node, dict) else {}
        inc = node.get("include") if isinstance(node.get("include"), dict) else {}
        return {
            "ok": True,
            "url": str(node.get("url") or ""),
            "secret_file": str(node.get("secret_file") or ""),
            "secret_env": str(node.get("secret_env") or ""),
            "include": {k: as_bool(inc.get(k), True)
                        for k in ("title", "episode", "position", "rate",
                                  "members", "join_url")},
            "enabled": bool(self.watch_notify.enabled),
            "configured": bool(self.watch_notify.configured),
        }

    def set_watch_notify_config(self, data):
        """控制台保存通知配置：地址/密钥来源/推送内容，写回 config.json 并立即生效。"""
        data = data if isinstance(data, dict) else {}
        def _clean(v):
            s = str(v or "").strip()
            # 资源管理器「复制文件地址」会带一对引号，顺手去掉
            if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'":
                s = s[1:-1].strip()
            return s[:512]

        url = _clean(data.get("url"))
        secret_file = _clean(data.get("secret_file"))
        secret_env = _clean(data.get("secret_env"))
        if url:
            try:
                sp = urlsplit(url)
            except ValueError:
                return False, "推送地址格式不对，要以 http:// 或 https:// 开头"
            if (sp.scheme not in ("http", "https") or not sp.netloc
                    or any(ch in url for ch in "\r\n\t ")):
                return False, "推送地址格式不对，要以 http:// 或 https:// 开头"
        inc_in = data.get("include")
        inc_in = inc_in if isinstance(inc_in, dict) else {}
        include = {k: as_bool(inc_in.get(k), True)
                   for k in ("title", "episode", "position", "rate",
                             "members", "join_url")}
        with self._cfg_lock:
            node = self.cfg.get("notify_watch")
            if not isinstance(node, dict):
                node = {}
                self.cfg["notify_watch"] = node
            enabled = as_bool(node.get("enabled"), False)
            if enabled and not (url and (secret_file or secret_env)):
                return False, "状态通知已开启，请先关闭开关再清空推送地址或密钥来源"
            old = {k: node.get(k) for k in
                   ("url", "secret_file", "secret_env", "include")}
            node["url"] = url
            node["secret_file"] = secret_file
            node["secret_env"] = secret_env
            node["include"] = include
            if not self.save_config():
                for k, v in old.items():
                    node[k] = v
                return False, "配置保存失败（config.json 可能只读或被占用）"
        try:
            self.watch_notify.update_config(node)
        except Exception:
            pass
        if enabled:
            self.kick_watch_notify()
        log("一起看状态通知配置已保存")
        return True, ""

    def set_watch_notify(self, on):
        """控制台开关：切换一起看状态通知并写入 config.json（立即生效，不用重启）。"""
        on = bool(on)
        if on and not self.watch_notify.configured:
            return False, ("请先点「配置」填写推送地址和密钥来源"
                           "（密钥文件或环境变量），保存后再开启")
        with self._cfg_lock:
            node = self.cfg.get("notify_watch")
            if not isinstance(node, dict):
                node = {}
                self.cfg["notify_watch"] = node
            old = bool(node.get("enabled"))
            node["enabled"] = on
            if not self.save_config():
                node["enabled"] = old
                return False, "配置保存失败（config.json 可能只读或被占用）"
        ok, msg = self.watch_notify.set_enabled(on)
        if not ok:
            with self._cfg_lock:
                node = self.cfg.get("notify_watch")
                if isinstance(node, dict):
                    node["enabled"] = old
                    self.save_config()
            return False, msg
        return True, ""

    def room_urls(self, room):
        """观众链接与房主链接。房主凭证放在 # 后面，浏览器不会把它发给服务器，
        也不会出现在任何日志里。"""
        base = ""
        for b in (self.token_bases() or self.base_list()):
            if b.get("url"):
                base = b["url"]
                break
        if not base:
            base = "http://127.0.0.1:%d/" % self.port
        if not base.endswith("/"):
            base += "/"
        watch = "%swatch/%s?k=%s" % (base, room.rid, quote(room.code))
        # 桌面壳里的房主窗口直接连本机回环，别绕公网/域名一圈；观众链接仍用 watch。
        local_watch = "http://127.0.0.1:%d/watch/%s?k=%s" % (
            self.port, room.rid, quote(room.code))
        return {"watch": watch, "host": watch + "#h=" + room.host_key,
                "local": local_watch + "#h=" + room.host_key}

    def room_create(self, raw_path, ttl_min=360, title="",
                    audio_index=None, sub_index=None):
        """从控制台建一间一起看。返回 (房间, 错误)。

        title 是自定义片名（控制台里可留空）：填了以后房间页、卡片、复制文案都用它，
        不再暴露文件名。

        audio_index / sub_index 来自「视频配置」：源里有多条音轨/字幕时，
        选哪条由用户定（None = 老行为：第一条音轨 + 自动挑字幕；-1 = 不要字幕）。"""
        # 下拉里「已缓存」那类条目的 path 是 precache://<相对目录>：
        # 源文件可能已经改名/移走了，直接拿缓存目录当播放源
        if str(raw_path).startswith("precache://"):
            return self.room_create_from_cache(raw_path, ttl_min, title)
        p = self.verified_console_path(raw_path)
        if p is None:
            return None, "文件不存在，或不在分享范围内"
        # 选文件夹 = 整季连播：房间的播放列表 = 这个文件夹里的视频（按集数排）
        playlist = None
        if p.is_dir():
            playlist = self.folder_playlist(p)
            if not playlist:
                return None, "这个文件夹里没有可以播放的视频"
            target = playlist[0]
            title = title or p.name
        elif p.is_file():
            target = p
        else:
            return None, "文件不存在，或不在分享范围内"
        if target.suffix.lower() not in VIDEO_EXT:
            return None, "只有视频文件可以开「一起看」"
        # 范围按「选中的那个条目」算，不按第一集：
        # 第一集常常同时是「额外分享里单独挂的那个文件」，那样算出来的 scope 是那个文件，
        # 后面换到别的集就没有合法地址了（现象：房间页 400/黑屏）
        scope = self.scope_of(p)
        if scope is None:
            return None, "这个文件不在分享范围内"
        try:
            ttl = max(600, min(int(float(ttl_min or 360) * 60), 24 * 3600))
        except (TypeError, ValueError, OverflowError):
            # OverflowError：json 默认接受 Infinity / 1e400，int(float('inf')) 会炸
            ttl = 6 * 3600
        info = self._probe(target)
        title = " ".join(str(title or "").split())[:40]      # 片名：去掉换行、限长
        item, err = self.tokens.create(
            ttl, -1, label=("一起看 · " + (title or target.name))[:60],
            scopes=[scope], note="", room=str(p))
        if err:
            return None, err
        # 新片要转码就先把转码起起来：起不来（配额满/文件坏）就直接失败，
        # 旧房间原样不动——否则「先关旧房再建新房」会让换片失败变成双输：
        # 新片没建成，旧片也被关掉了。
        pre_sid = None
        if (self._needs_remux(target)
                or self._audio_needs_remux(target, audio_index)):
            pre_sid, herr = self.start_hls(target, item["code"], room=True,
                                           audio_index=audio_index,
                                           sub_index=sub_index)
            if not pre_sid:
                self.tokens.revoke(item["code"])
                return None, herr
        # 新片就绪，才去收旧房间。旧房间不收拾干净会留下
        # 一路没人用的转码会话（占 hls_max_sessions），旧口令也还通着。
        old = self.rooms.current()
        if old is not None:
            old_sid = old.current_sid()
            self.rooms.close(old.rid)
            # 同一个文件再开一间房时，start_hls 会把旧房的一路会话直接复用过来
            # （pre_sid == old_sid）。这时再 stop_hls 等于把新房刚接手的流杀掉，
            # 观众看到的是一块黑屏，只能靠刷新页面重建。
            if old_sid and old_sid != pre_sid:
                # 只摘掉旧房间的口令：这一路可能正被分享页的普通播放复用，
                # 整个停掉会让那个观众分片 404、一次性口令被锁死。
                self.stop_hls(old_sid, keep_lease=True, only_code=old.code)
            self.tokens.revoke(old.code)
            log("一起看房间 %s 换片，已结束" % old.rid[:6])
        room = self.rooms.create(target, scope, item["code"],
                                 secrets.token_urlsafe(16),
                                 (info or {}).get("duration") or 0,
                                 playlist=playlist, title=title)
        room.entry_path = str(p)      # 控制台用来比对「选中的还是不是当前这间房」
        # 记下这间房用的音轨/字幕：换集（room_set_episode）要沿用同一套，
        # 控制台也靠它判断「只是改片名」还是「换了音轨要重建房间」
        room.audio_index = audio_index
        room.sub_index = sub_index
        if pre_sid:
            room.set_sid(pre_sid, sess=self.get_hls(pre_sid))
        log("创建一起看房间 %s：%s%s" % (room.rid[:6], target.name,
                                        ("（共 %d 集）" % len(playlist)) if playlist else ""))
        self.kick_watch_notify()
        return room, ""

    def room_create_from_cache(self, url, ttl_min=360, title=""):
        """用一份已经转好的缓存开房间：源文件改名/移走了也照样能播。

        不碰源文件——会话直接挂到 precache 目录（分片和 m3u8 都是现成的），
        开房间是毫秒级，也不会再占一路转码名额。
        """
        rel = url[len("precache://"):].replace("\\", "/").strip("/")
        root = _precache_root()
        try:
            rs = str(root.resolve())
            d = (root / rel).resolve()
            # 只认 precache 根目录下面的东西，防止 rel 里塞 ../ 跑到别处
            if not (str(d) == rs or str(d).startswith(rs + os.sep)):
                return None, "缓存路径不合法"
        except OSError:
            return None, "缓存路径不合法"
        if not d.is_dir():
            return None, "这份缓存已经不在了"
        m = _precache_meta(d)
        if not m.get("done") or not (d / "index.m3u8").is_file():
            return None, "这份缓存不完整（可能没转完）"
        src = Path(m.get("src") or (d.parent.name + ".mkv"))
        title = " ".join(str(title or "").split())[:40]
        try:
            ttl = max(600, min(int(float(ttl_min or 360) * 60), 24 * 3600))
        except (TypeError, ValueError, OverflowError):
            ttl = 6 * 3600
        name = title or src.stem or d.parent.name
        item, err = self.tokens.create(
            ttl, -1, label=("一起看 · " + name)[:60],
            scopes=["share"], note="", room=url)
        if err:
            return None, err
        sid, herr = self.start_hls(src, item["code"], room=True, precache_hint=d)
        if not sid:
            self.tokens.revoke(item["code"])
            return None, herr
        old = self.rooms.current()
        if old is not None:
            old_sid = old.current_sid()
            self.rooms.close(old.rid)
            if old_sid and old_sid != sid:
                # 同上：旧缓存会话可能还有普通播放在用，只摘房间口令
                self.stop_hls(old_sid, keep_lease=True, only_code=old.code)
            self.tokens.revoke(old.code)
            log("一起看房间 %s 换片，已结束" % old.rid[:6])
        # 时长：早期版本的 meta.json 没写 duration，那就数 m3u8 里的 #EXTINF。
        # 少了它，房间进度条和对时都按 0 算，观众看到「0:00 / 0:00」。
        _dur = float(m.get("duration") or 0.0)
        if _dur <= 0:
            _dur = _m3u8_duration(d / "index.m3u8")
        room = self.rooms.create(src, "share", item["code"],
                                 secrets.token_urlsafe(16),
                                 _dur,
                                 playlist=None, title=title)
        room.entry_path = url
        # 「视频信息」面板靠它：源文件不在时直接从缓存目录里读（见 _cache_media_info）
        room.cache_dir = d
        # 缓存是「某一种音轨/字幕组合」的成品，房间如实记下来（控制台比对用）
        _ai = m.get("audio_index")
        _si = m.get("sub_index")
        room.audio_index = None if _ai in (None, -1) else _ai
        room.sub_index = None if _si in (None, -1) else _si
        if sid:
            room.set_sid(sid, sess=self.get_hls(sid))
        log("用已转好的缓存开房间 %s：%s（%s）"
            % (room.rid[:6], src.name, d.name))
        self.kick_watch_notify()
        return room, ""

    def room_set_episode(self, room, idx):
        """房主换集：先给新一集起好转码，再把房间切过去。

        顺序很关键：新会话起不来（配额满/文件坏）就保持原样，房间不会变成黑屏。"""
        if room is None:
            return False, "房间已经结束了"
        if len(room.playlist) < 2:
            return False, "这间房只有一部片"
        if not (0 <= idx < len(room.playlist)):
            return False, "没有这一集"
        p = room.playlist[idx]
        dur = (self._probe(p) or {}).get("duration") or 0
        sid = None
        # 换集沿用房间里选定的音轨/字幕（不同集的音轨 index 通常一致，
        # 万一不一致就退回该集的默认，不会因为找不到而黑屏）
        _ai = getattr(room, "audio_index", None)
        _si = getattr(room, "sub_index", None)
        if (self._needs_remux(p)
                or self._audio_needs_remux(p, _ai)):
            sid, err = self.start_hls(p, room.code, room=True,
                                      audio_index=_ai, sub_index=_si)
            if not sid:
                return False, err
        old = room.current_sid()
        room.set_episode(idx, sid, dur)
        if old and old != sid:
            # 换集只收走房间自己的口令；同一路转码可能还有别人在看
            self.stop_hls(old, keep_lease=True, only_code=room.code)
        log("一起看房间 %s 换到第 %d 集：%s" % (room.rid[:6], idx + 1, p.name))
        self.kick_watch_notify()
        return True, ""

    def room_stop(self):
        room = self.rooms.current()
        if room is None:
            return False, "当前没有房间"
        self.rooms.close(room.rid)
        if room.sid:
            # 只摘房间口令：分享页的普通播放可能正复用这一路，别一起杀掉
            self.stop_hls(room.sid, only_code=room.code)
        # 口令一并作废：房间结束后，拿着旧链接的人也进不来
        self.tokens.revoke(room.code)
        log("一起看房间 %s 已结束" % room.rid[:6])
        self.kick_watch_notify()
        return True, ""

    def room_rename(self, title):
        """改当前房间的片名（不重建、不换链接、不打断播放）。"""
        room = self.rooms.current()
        if room is None:
            return False, "当前没有房间"
        room.rename(title)
        self.kick_watch_notify()
        return True, ""

    def room_snapshot(self):
        """给控制台卡片用；没有房间返回 None。"""
        room = self.rooms.current()
        if room is None:
            return None
        snap = room.snapshot(with_ip=True)   # 控制台的成员列表要显示 IP/归属地
        # 卡片、复制文案都用 label：填了自定义片名就是片名，否则才是文件名
        snap["name"] = room.label
        snap["file"] = room.src.name
        # path 是「这间房是从哪个条目开的」（文件夹房间就是文件夹），
        # 控制台拿它和下拉里选中的值比对，决定要不要提示「现在播的就是这一部」
        snap["path"] = getattr(room, "entry_path", str(room.src))
        # 这间房用的音轨/字幕：控制台据此区分「同片改个片名」和「换音轨要重建」
        snap["audio_index"] = getattr(room, "audio_index", None)
        snap["sub_index"] = getattr(room, "sub_index", None)
        snap["idle"] = int(room.idle_seconds())
        snap["urls"] = self.room_urls(room)
        return snap

    # -- 在线播放（MKV 转码缓存）
    # -- 预缓存（控制台「视频配置」里点一下，整片先转好）
    def _pc_sel(self, audio_index, sub_index):
        """把前端传来的选择规范化：'' / 'auto' / None 都算「按默认」，
        -1 是有效值（明确不要字幕），不能当成「没选」。"""
        def _i(v):
            if v is None or v == "" or v == "auto":
                return None
            try:
                return int(v)
            except (TypeError, ValueError):
                return None
        return _i(audio_index), _i(sub_index)

    def _pc_tracks(self, src):
        """轨道清单（拼缓存目录名要用「第几条」，必须知道轨的排序）。

        拿不到时返回 None，目录名就退回按全局流号命名，不会因此出错。
        """
        try:
            return self._probe_tracks(src) or None
        except Exception:
            return None

    def _pc_resolve(self, raw_path):
        """把「控制台选中的条目」换成要转的那个文件（文件夹取第一集）。"""
        p = self.verified_console_path(raw_path)
        if p is None:
            return None, "文件不存在，或不在分享范围内"
        if p.is_dir():
            pl = self.folder_playlist(p)
            if not pl:
                return None, "这个文件夹里没有可以播放的视频"
            p = pl[0]
        if p.suffix.lower() not in VIDEO_EXT:
            return None, "只有视频文件可以预缓存"
        return Path(p), ""

    def precache_start(self, raw_path, audio_index=None, sub_index=None):
        """按当前音轨/字幕选择把整片转好，后台跑。返回 (ok, msg, job)。"""
        p, err = self._pc_resolve(raw_path)
        if p is None:
            return False, err, None
        ai, si = self._pc_sel(audio_index, sub_index)
        # 任务用「输出目录」当 key：一个目录对应一份产物，和磁盘上看到的完全一致
        key = str(_precache_dir(p, ai, si, self._pc_tracks(p)))
        if not self._ffmpeg:
            return False, "这台机器上没找到 ffmpeg", None
        job = {"state": "running", "key": key, "file": p.name,
               "msg": "准备中…", "started": time.time(),
               "pct": 0.0, "bytes": 0, "mbps": 0.0, "eta": 0.0,
               "elapsed": 0.0, "speed": "",
               "audio_index": ai, "sub_index": si}
        ev = threading.Event()
        # 「检查是否在跑」和「占位」必须在同一个锁里：分开写的话，两个请求
        # 可以同时通过检查，各自起一个 ffmpeg 往同一个 .part 目录里写 ——
        # 轻则白转一遍，重则两个进程互相删对方的分片。
        with self._pc_lock:
            j = self._pc_jobs.get(key)
            if j and j.get("state") == "running":
                return True, "已经在转了", dict(j)
            if any(x.get("state") == "running" for x in self._pc_jobs.values()):
                return False, "已经有一个预缓存任务在跑，等它转完再点", None
            # 已完成/失败的记录只留最近 20 条，长期开着的控制台不会越攒越多
            if len(self._pc_jobs) > 20:
                stale = [k for k, v in self._pc_jobs.items() if v.get("state") != "running"]
                for k in stale[:max(0, len(self._pc_jobs) - 20)]:
                    self._pc_jobs.pop(k, None)
            self._pc_jobs[key] = job
            self._pc_stop[key] = ev
        # 磁盘检查放锁外（读 meta.json 是 IO）
        d = _precache_lookup(p, ai, si, self._pc_tracks(p))
        if d is not None:
            with self._pc_lock:
                self._pc_jobs.pop(key, None)
                self._pc_stop.pop(key, None)
            return True, "已经转好，直接可用", {"state": "done", "dir": str(d),
                                                "msg": "已就绪"}
        threading.Thread(target=self._pc_worker, args=(p, ai, si, key, ev),
                         daemon=True).start()
        return True, "已开始预缓存", dict(job)

    def precache_cancel(self, raw_path, audio_index=None, sub_index=None):
        """取消正在跑的预缓存。返回 (ok, msg)。

        只是置一个标志：真正 terminate 进程由 _pc_worker 里每半秒的检查来做，
        这样不会出现「外面杀了进程、里面还在写 meta」的竞态。
        """
        p, err = self._pc_resolve(raw_path)
        if p is None:
            return False, err
        ai, si = self._pc_sel(audio_index, sub_index)
        key = str(_precache_dir(p, ai, si, self._pc_tracks(p)))
        with self._pc_lock:
            ev = self._pc_stop.get(key)
            job = self._pc_jobs.get(key)
        if ev is None or not job or job.get("state") != "running":
            # 小文件可能几秒就转完了，用户点取消时其实已经结束——要如实说，
            # 否则他以为取消了、回头发现缓存还在，会觉得按钮没生效
            if job and job.get("state") == "done":
                return False, "这一份已经转完了，没来得及取消"
            return False, "这个配置现在没有在预缓存"
        ev.set()
        job["msg"] = "正在取消…"
        return True, "正在取消"

    def _pc_worker(self, src, ai, si, key, stop_ev):
        job = self._pc_jobs.get(key) or {}

        def on_prog(d):
            # precache_build 每半秒回调一次：直接铺到 job 上，前端画进度条
            job.update(d)
            job["msg"] = ""

        handle = {}
        try:
            d, msg = precache_build(self._ffmpeg, src, room=True, force=False,
                                    audio_index=ai, sub_index=si,
                                    handle=handle, should_stop=stop_ev.is_set,
                                    on_progress=on_prog)
            if d is None and msg == "已取消":
                job["state"] = "cancelled"
                job["msg"] = "已取消，没有留下半截缓存"
                job["pct"] = 0.0
            else:
                job["state"] = "done" if d else "error"
                job["msg"] = msg
                if d:
                    job["dir"] = str(d)
                    job["pct"] = 100.0
        except Exception as exc:
            job["state"] = "error"
            job["msg"] = "预缓存失败：%s" % exc
        finally:
            job["finished"] = time.time()
            with self._pc_lock:
                self._pc_stop.pop(key, None)

    def precache_status(self, raw_path, audio_index=None, sub_index=None):
        p, _err = self._pc_resolve(raw_path)
        if p is None:
            return {"state": "none", "msg": ""}
        ai, si = self._pc_sel(audio_index, sub_index)
        key = str(_precache_dir(p, ai, si, self._pc_tracks(p)))
        with self._pc_lock:
            j = self._pc_jobs.get(key)
        # 只有「正在跑」才以内存为准；done 必须以磁盘为准 ——
        # 内存里记着 done，但用户可能已经把源文件替换了（同名同路径），
        # 这时候还报「已缓存」，播放就会放上一版的内容。
        if j and j.get("state") == "running":
            return dict(j)
        d = _precache_lookup(p, ai, si, self._pc_tracks(p))
        if d is not None:
            _a_ord, _s_ord = _sel_ordinals(d.name)
            return {"state": "done", "dir": str(d), "msg": "已就绪",
                    "hit_audio": ai, "hit_sub": si, "exact": True,
                    "a_ord": _a_ord, "s_ord": _s_ord}
        # 当前配置没缓存，但这部片可能缓存过别的音轨/字幕组合。
        # 只在「用户没指定」时才回退过去：他要是明确选了国配、而缓存是日语，
        # 面板就得老实说「未缓存」，否则提示和实际播放（会重转国配）对不上。
        if ai is None and si is None:
            alt = _precache_alt_for(p, ai, si)
            if alt is not None:
                return dict(alt, state="done", msg="已就绪", exact=False)
        if j and j.get("state") in ("error", "cancelled"):
            return dict(j)      # 失败/取消的结论保留给前端显示提示
        return {"state": "none", "msg": ""}

    def precache_list(self):
        """控制台「预缓存视频」列表：所有转好的缓存 + 视频信息 + 占盘大小。

        和 --precache-list 口径一致：源被替换过标「变」（会重转），源找不到
        标「缺」（改名/挪走了，缓存本身仍能播）。"""
        items = []
        total = 0
        for d, m in _precache_ready_dirs():
            try:
                rel = d.relative_to(_precache_root()).as_posix()
            except (ValueError, OSError):
                continue
            sz = 0
            try:
                for f in d.rglob("*"):
                    try:
                        if f.is_file():
                            sz += f.stat().st_size
                    except OSError:
                        pass
            except OSError:
                pass
            total += sz
            src = str(m.get("src") or "")
            src_state = "missing"
            if src:
                try:
                    st = Path(src).stat()
                    if (m.get("size") not in (None, st.st_size)
                            or m.get("mtime_ns") not in (None, st.st_mtime_ns)):
                        src_state = "changed"
                    else:
                        src_state = "ok"
                except OSError:
                    src_state = "missing"
            try:
                info = self._cache_media_info(d) or {}
            except Exception:
                info = {}
            a_ord, s_ord = _sel_ordinals(d.name)
            dur = info.get("dur") or m.get("duration") or 0.0
            items.append({
                "rel": rel,
                "film": d.parent.name,
                "sel": d.name,
                "size": sz,
                "created": m.get("created") or "",
                "src_name": Path(src).name if src else "",
                "src_state": src_state,
                "duration": float(dur or 0.0),
                "info": info,
                "audio_label": m.get("audio_label") or "",
                "sub_label": m.get("sub_label") or "",
                "a_ord": a_ord,
                "s_ord": s_ord,
            })
        items.sort(key=lambda x: (x["film"], x["sel"]))
        return {"items": items, "total": total, "root": str(_precache_root())}

    def precache_delete(self, rel):
        """删掉一份预转码缓存（只删 precache\\<片名>\\<配置>，不动源文件）。"""
        rel = str(rel or "").replace("\\", "/").strip("/")
        parts = [p for p in rel.split("/") if p]
        if len(parts) != 2 or any(p in (".", "..") for p in parts):
            return False, "缓存路径不合法"
        root = _precache_root()
        try:
            rs = str(root.resolve())
            d = (root / parts[0] / parts[1]).resolve()
        except OSError:
            return False, "缓存路径不合法"
        if not str(d).startswith(rs + os.sep):
            return False, "缓存路径不合法"
        if not d.is_dir():
            return False, "这份缓存已经不在了"
        # 正在一起看里播 / 有人正在拉这份缓存的分片：删了画面立刻断，先拦住
        room = self.rooms.current()
        try:
            if (room is not None and getattr(room, "cache_dir", None)
                    and Path(room.cache_dir).resolve() == d):
                return False, "这份缓存正在一起看里播放，先结束房间再删"
        except OSError:
            pass
        with self.hls_lock:
            for s in self.hls.values():
                try:
                    if Path(s.dir).resolve() != d:
                        continue
                except OSError:
                    continue
                if s.codes or s.public or s.client_tags:
                    return False, "这份缓存正在播放中，等播放结束再删"
        with self._pc_lock:
            for k, j in self._pc_jobs.items():
                if j.get("state") != "running":
                    continue
                try:
                    if Path(k).resolve() == d:
                        return False, "这份缓存正在预缓存，先取消再删"
                except OSError:
                    pass
        try:
            shutil.rmtree(d)
        except OSError as exc:
            return False, "删除失败：%s" % exc
        # 片名那一级空了就一起收掉，不留空文件夹
        try:
            d.parent.rmdir()
        except OSError:
            pass
        with self._pc_lock:
            for k in list(self._pc_jobs):
                try:
                    if Path(k).resolve() == d:
                        self._pc_jobs.pop(k, None)
                except OSError:
                    pass
        log("删除预缓存：%s" % rel)
        return True, "已删除"

    def _hls_workdir(self):
        return DATA_DIR / "mkv_cache"

    def _sub_cache_path(self, src, start=0.0, sub_index=None):
        """字幕的共享落点：同一个文件 + 同一个起点 + 同一条字幕轨只抽一次。

        以前字幕写进各自的会话目录，换一路会话（拖动重建、刷新页面重起）就得
        把整部片重扫一遍。大文件上是一次十几秒的满盘 IO，频繁拖动还会几路同时
        在扫，把磁盘吃满、连主转码都跟着卡。现在按 (文件, 起点, 字幕轨) 算哈希名，
        抽一次全站复用。

        sub_index 参与哈希：一部片常有简中/繁中两条字幕，选了不同的轨道
        必须各存一份，否则选了繁中却拿到简中的缓存。None 表示「自动挑」
        （pick_subtitle 的结果），和显式指定某条区分开。
        """
        try:
            st = max(0.0, float(start or 0.0))
        except (TypeError, ValueError):
            st = 0.0
        sel = "auto" if sub_index is None else str(int(sub_index))
        try:
            key = "%s|%.3f|%s" % (Path(src).resolve(), st, sel)
        except OSError:
            key = "%s|%.3f|%s" % (str(src), st, sel)
        name = hashlib.sha1(key.encode("utf-8", "replace")).hexdigest()[:20]
        d = self._hls_workdir() / "_subs"
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        return d / (name + ".vtt")

    def _sub_watch(self, proc, path):
        """等字幕进程结束；没产出就撤掉「正在抽」标记，下次请求还能再试。"""
        try:
            proc.wait()
        except Exception:
            pass
        try:
            good = path.stat().st_size > 0
        except OSError:
            good = False
        if not good:
            with self._sub_lock:
                self._sub_jobs.pop(path.name, None)

    def _bitrate_bytes(self):
        raw = str(self.cfg.get("hls_bitrate") or "6M").strip().upper()
        try:
            if raw.endswith("M"):
                return int(float(raw[:-1]) * 1024 * 1024)
            if raw.endswith("K"):
                return int(float(raw[:-1]) * 1024)
            return int(float(raw))
        except ValueError:
            return 6 * 1024 * 1024

    def _probe(self, src):
        try:
            st = Path(src).stat()
        except OSError:
            return None
        key = (str(src), st.st_mtime_ns, st.st_size)
        with self._probe_lock:
            if key in self._probe_cache:
                return self._probe_cache[key]
        info = probe_media(self._ffmpeg, src)
        if info is not None:
            with self._probe_lock:
                if len(self._probe_cache) > 200:
                    self._probe_cache.clear()
                self._probe_cache[key] = info
        return info

    def _probe_tracks(self, src):
        """全部音轨/字幕轨清单，带缓存（控制台「视频配置」每次选文件都会问）。"""
        try:
            st = Path(src).stat()
        except OSError:
            return None
        key = (str(src), st.st_mtime_ns, st.st_size, "|tracks")
        with self._probe_lock:
            if key in self._probe_cache:
                return self._probe_cache[key]
        info = probe_tracks(self._ffmpeg, src)
        if info is not None:
            with self._probe_lock:
                if len(self._probe_cache) > 200:
                    self._probe_cache.clear()
                self._probe_cache[key] = info
        return info

    def _probe_for_audio(self, src, audio_index):
        """把 probe 里「第一条音轨」的参数换成选中那条。

        选国配/日语时码率、声道、采样率都可能不同（甚至编码都不同：一条 DTS
        一条 AAC），沿用第一条的参数会把目标码率算错、把该转的当能 copy 的，
        结果就是没声音。这里按全局 index 找到那条轨再覆盖。
        """
        probe = self._probe(src)
        if audio_index is None:
            return probe
        tracks = self._probe_tracks(src) or {}
        for t in tracks.get("audio") or []:
            if int(t.get("index", -1)) != int(audio_index):
                continue
            p = dict(probe or {})
            if t.get("channels"):
                p["channels"] = int(t["channels"])
            if t.get("bitrate"):
                p["abitrate"] = int(t["bitrate"])
            if t.get("sample_rate"):
                p["sample_rate"] = int(t["sample_rate"])
            if t.get("layout"):
                p["channel_layout"] = str(t["layout"]).lower()
            if t.get("codec"):
                p["acodec"] = str(t["codec"]).lower()
            # 选中这条是 AAC 时，PCE 判定只探测过第一条，不能沿用：
            # 保守当成「可能带 PCE」强制转一遍，比冒黑屏的风险划算
            if (t.get("codec") or "").lower() == "aac":
                p["aac_pce"] = True
            return p
        return probe

    def _audio_needs_remux(self, src, audio_index=None):
        """源音频是不是「谁都能解」的编码——不是就得转 AAC 才能保证有声音。

        直链播放是浏览器自己解：AC-3 / E-AC-3 / DTS / TrueHD / ALAC 这些
        Chrome 解不了（安卓的 mp4 通道同样解不了），表现是**画面正常、完全没声音、
        也不报错**。判据和 `_build_ffmpeg_cmd` 里「能不能 `-c:a copy`」是同一条：
        能 copy 的才允许直链，要转的一律走 HLS。

        audio_index 指定了别的音轨时按那条判——「第一条是 AAC、第二条是 DTS」
        的片源，选了 DTS 那条就必须转。

        只看视频文件；音频文件（.m4a 里的 ALAC 之类）不参与这个判定。"""
        p = Path(src)
        if p.suffix.lower() not in VIDEO_EXT:
            return False
        info = self._probe_for_audio(p, audio_index) or {}
        acodec = (info.get("acodec") or "").lower()
        if not acodec:
            return False
        if acodec in ("aac", "mp3"):
            # 源 AAC 自己带 PCE（channel_config=0）：直链给浏览器照样整段拒收，
            # 所以这种也要转一遍才干净（判据和 _build_ffmpeg_cmd 一致）
            return bool(info.get("aac_pce"))
        return True

    def _needs_remux(self, src):
        """是否需要走 HLS（remux 换容器）。

        mp4/webm 浏览器原生支持（不管里面是 H.264 还是 HEVC，解码交给装好
        HEVC 扩展的浏览器）；mkv/ts/avi 等容器浏览器不认，需要 -c copy 换容器，
        **不重编码**。"""
        return Path(src).suffix.lower() not in (".mp4", ".webm")

    def _needs_hls_for(self, src, ua="", deep=False):
        """这台浏览器能不能直接播这个文件——**全站唯一的播放方式判据**。

        分享页的播放按钮（_dir_table / _single_file_table）、直链兜底
        （_download 的 302）和「一起看」房间（_room_state）都调这一份，
        别再各写一套：以前 mp4 那条路绕过了 Safari 的判定，iPad 上就是
        一帧不出的黑屏。

        判定只有两条：
        - 容器不认（mkv/avi/ts…）一律换容器；
        - Safari / iPad **只认标成 hvc1 的 HEVC**，源是 hev1 的 mp4 直接黑屏
          （Chrome / Edge 走系统解码器反而能放）。所以对 Safari 也走一遍
          「只换容器、不重编码」的 HLS，顺手把标记改成 hvc1。

        两处必须同源：只要「一起看」房间能播的设备，分享页点播放也必须能播，
        反过来也一样。差别只该在上层（一起看有进度同步、房间页有自己的控制条），
        不该是「同一个片子在一边能放、另一边黑屏」。

        非 Safari 的 UA 在前面就返回，不碰磁盘——目录页几百个文件也不会
        为此多跑 ffprobe。

        deep=True 时再查一次音频（`_audio_needs_remux`）：mp4 里装 AC-3 /
        E-AC-3 / DTS 的，直链播出来是「有画无声」且不报错，必须转成 AAC。
        只有点播放/进房间这种「就一个文件」的时机才传 deep，目录列表不传
        （否则一部片一次 ffprobe，几百个文件会把目录页拖死）——列表里给的
        直链点到手时会在 `_download` 里 302 到播放页，行为一样，只多一跳。"""
        if self._needs_remux(src):
            return True
        if deep and self._audio_needs_remux(src):
            return True
        u = (ua or "").lower()
        if "safari" not in u:
            return False
        if any(k in u for k in ("chrome", "chromium", "edg/", "edgios",
                                "crios", "fxios", "android")):
            return False
        if Path(src).suffix.lower() not in (".mp4", ".m4v", ".mov", ".webm"):
            return False
        info = self._probe(src) or {}
        return (info.get("vcodec") or "").lower() == "hevc" and \
            (info.get("vtag") or "") != "hvc1"

    def _media_info(self, room, audio_index=None):
        """当前集给观众看的关键信息：分辨率 / 编码 / 码率 / 帧率 / 声道 / 时长。

        在线播放只换容器、不换视频编码，所以这里显示的一直是源文件的真实编码与
        分辨率（音频不兼容时会转 AAC，面板按源显示，不虚报转码结果）。
        audio_index 是分享页「音轨」下拉选的源全局 stream index：选了第二条
        音轨时，声道/码率也要按那一条显示，否则面板写的是第一条的参数。"""
        src = room.src
        probe = self._probe_for_audio(src, audio_index)
        if probe is None:
            # 源文件不在了（用预缓存开播的常态）：参数只能从缓存目录里拼。
            # 以前这里直接算出一组 0，面板就是空的——看着像「这部片没信息」。
            cd = getattr(room, "cache_dir", None)
            if cd is None:
                _want = str(src)
                for _d, _m in _precache_ready_dirs():
                    if _m.get("src") == _want:
                        cd = _d
                        break
            if cd is not None:
                return self._cache_media_info(cd)
        vcodec = (probe or {}).get("vcodec") or ""
        src_codec = pretty_codec(vcodec)
        w = (probe or {}).get("width") or 0
        h = (probe or {}).get("height") or 0
        dur = room.duration or (probe or {}).get("duration") or 0.0
        fps = (probe or {}).get("fps") or 0.0
        # 源声道：有 channel_layout（如 5.1）优先，否则用声道数；
        # 去掉 "(side)" 之类后缀、stereo/mono 换成 2.0/1.0
        chn = (probe or {}).get("channels") or 0
        lay = (probe or {}).get("channel_layout") or ""
        src_ch = lay.split("(")[0].strip() if lay else ""
        if src_ch == "stereo":
            src_ch = "2.0"
        elif src_ch == "mono":
            src_ch = "1.0"
        if not src_ch:
            src_ch = (str(chn) if chn else "")
        src_br = (probe or {}).get("bit_rate") or 0
        # remux 不改变内容：永远显示源编码/分辨率/码率，不再有「转码后」分支
        codec = src_codec
        ch = src_ch
        br = round(src_br / 1_000_000, 1) if src_br else 0.0
        return {"w": w, "h": h, "codec": codec, "src_codec": src_codec,
                "dur": round(float(dur or 0), 1),
                "fps": round(fps, 3),
                "ch": ch, "src_ch": "" if src_ch == ch else src_ch,
                "br": br, "color": color_label(probe)}

    def _cache_media_info(self, d):
        """从预缓存目录本身拼出「视频信息」——源文件可能已经不在了。

        三样东西够用，都不用碰源文件：
        - meta.json 里新版写下的 info（有就直接用，最准）；
        - init.mp4 的轨道参数：分辨率 / 帧率 / 视频编码 / 声道，ffprobe 一个
          1.4 KB 的小文件就到手；
        - index.m3u8 的 #EXTINF 之和 = 整片时长；码率用 meta 里的总字节数除出来。
        """
        d = Path(d)
        m = _precache_meta(d) or {}
        info = m.get("info")
        if isinstance(info, dict) and info.get("w"):
            return dict(info)
        dur = float(m.get("duration") or 0.0) or _m3u8_duration(d / "index.m3u8")
        p = self._probe(d / "init.mp4") or {}
        codec = pretty_codec(p.get("vcodec") or m.get("vcodec") or "")
        ch = _layout_text(p.get("channel_layout"), p.get("channels"))
        total = float(m.get("bytes") or 0)
        br = round(total * 8 / dur / 1_000_000, 1) if (dur and total) else 0.0
        return {"w": int(p.get("width") or 0), "h": int(p.get("height") or 0),
                "codec": codec, "src_codec": codec,
                "dur": round(float(dur or 0), 1),
                "fps": round(float(p.get("fps") or 0), 3),
                "ch": ch, "src_ch": "",
                "br": br, "color": color_label(p)}

    def _build_ffmpeg_cmd(self, src, workdir, probe, room=False, start=0.0,
                          audio_index=None):
        seg = workdir / "seg%05d.m4s"
        m3u8 = workdir / "index.m3u8"
        seg_time = 2 if room else 4
        try:
            start = max(0.0, float(start or 0.0))
        except (TypeError, ValueError):
            start = 0.0
        acodec = ((probe or {}).get("acodec") or "").lower()
        # 视频一律 copy（H.264/HEVC 都能进 MPEG-TS，画质无损、零 CPU）。
        # 音频只有 AAC/MP3（或没有音轨）浏览器能解；EAC3/AC3/DTS/TrueHD 这些
        # copy 进 TS 后浏览器解不出 → 有画无声，所以转成 AAC。
        # 源 AAC 自己带 PCE（channel_config=0）时也不能 copy：copy 过去还是 PCE，
        # Chromium 照样拒收整段 init，转一遍才干净。
        if acodec in ("aac", "mp3", "") and not (probe or {}).get("aac_pce"):
            a_args = ["-c:a", "copy"]
        else:
            # 只转编码：声道数、采样率都跟着源走。
            # - 声道：源是 5.1 就还是 5.1，单声道/立体声也不硬凑成 5.1
            #   （以前一律 -ac 6，两根声道的片子会被凭空上混）。
            #   必须钉成 AAC 认得的「标准布局」：5.1(side) 这类会被写成
            #   channel_config=0 + PCE，Chromium 的 MSE 直接拒收，整片黑屏
            #   （aac_target_layout 里有完整说明）。超过 6 声道的（7.1、
            #   Atmos 解出来的 8~12 声道）降到 5.1：AAC 的 7.1 是扩展标号 11~14，
            #   Chromium 不认，保 8 声道等于保一个放不出来的文件。
            # - 码率：min(源码率, 该声道档上限)。不做无意义的拉高——
            #   128k 的源抬到 640k 不会让音质变好，只是把体积撑大 5 倍。
            #   上限见 AUDIO_BR_MAX：2.0 = 256k、5.1 = 640k（AAC 在这个档位
            #   已接近透明）；源码率拿不到时用该声道档上限兜底。
            a_args = ["-c:a", "aac", "-b:a", audio_target_bitrate(probe)]
            _lay = aac_target_layout(probe)
            if _lay:
                a_args += ["-channel_layout", _lay]
            try:
                _sr = int((probe or {}).get("sample_rate") or 0)
            except (TypeError, ValueError):
                _sr = 0
            if _sr > 0:
                # 采样率同样是「取小」：AAC 最高 96k，源是 176.4k / 192k 时
                # 落到 96k；在支持档内的（44.1 / 48 / 96k）原样带过去，
                # 不让编码器自己挑（它默认会降到 48k，把 96k 的源白白削掉）
                _sr = min(_sr, AUDIO_SR_MAX)
                if _sr not in AAC_SAMPLE_RATES:
                    _sr = AUDIO_SR_MAX
                a_args += ["-ar", str(_sr)]
        # 视频一律 copy；HEVC 顺手把四字符码标成 hvc1——Safari 只认这个，
        # 源里是 hev1 的话 iPad 上就是黑屏（不重编码，只是改标记）
        v_args = ["-c:v", "copy"]
        if ((probe or {}).get("vcodec") or "").lower() == "hevc":
            v_args += ["-tag:v", "hvc1"]
            # 顺便剥离 Dolby Vision 的 RPU（塞在 HEVC 的 SEI NAL 62 里）。
            # 浏览器本来就不用 DV（Chrome/Edge 不支持），但有的解码器/hls.js
            # 见了 DV 会多一道处理、出现音画错位；剥掉后就是干净的 HDR10
            # 基带，播放器按普通 HDR10 解，画质无损（RPU 只是给 DV 电视的动态
            # 元数据）。对没有 DV 的 HEVC 是无害的空操作（ffmpeg 找不到可剥的）。
            v_args += ["-bsf:v", "dovi_rpu=strip=1"]
        head = [self._ffmpeg, "-nostdin", "-y", "-hide_banner", "-loglevel", "error"]
        if start > 0:
            # -ss 必须放在 -i 之前（输入定位）：比输出定位快得多，也不用先解码
            # 前面的几十分钟。不给 -copyts 时 ffmpeg 会把时间轴重新从 0 起算，
            # 客户端拿 currentTime 加上会话的 start 就是绝对位置。
            # -noaccurate_seek 关掉「关键帧之后解码再丢弃」：E-AC3（Atmos 尤甚）
            # 在输入定位时会因为这个「解码-丢弃」把音频 PTS 打乱，seek 后音画
            # 错位 0~3 秒（错多少随 seek 点漂移）。反正起点已经由 keyframe_before
            # 对齐到关键帧了，直接落在关键帧上就是我们要的，音画就对齐了。
            head += ["-ss", "%.3f" % start, "-noaccurate_seek"]
        # 音轨默认取第一条（0:a:0）。控制台「视频配置」里选了具体某条时传
        # audio_index（源的全局 stream index），精确取它——一部蓝光常有
        # 「日语原音 + 上译国配」两条，不指定就只能听第一条。
        # 注意 -map 用全局 index（0:3），不是类型内序号（0:a:1）：后者在
        # 前面插了字幕轨的文件里容易算错。
        a_map = ("0:%d" % int(audio_index)) if audio_index is not None else "0:a:0?"
        return head + ["-i", str(src),
                       "-map", "0:v:0?", "-map", a_map] + v_args + a_args + [
                "-f", "hls", "-hls_segment_type", "fmp4",
                "-hls_fmp4_init_filename", "init.mp4",
                "-hls_time", str(seg_time),
                "-hls_list_size", "0",
                "-hls_segment_filename", str(seg), str(m3u8)]

    def start_hls(self, src, code, room=False, start=0.0,
                  audio_index=None, sub_index=None, precache_hint=None,
                  client_tag=None):
        """为一次播放创建（或复用）会话；返回 (sid, 错误)。

        同一个文件多人同时看时复用同一个会话：只转一路，大家拉同一份分片，
        不会因为「两个人看同一部片」就吃双倍 CPU/GPU。

        room=True 表示这是一起看房间发起的：分片目标 2 秒（copy 模式实际按源关键帧切），
        并且**不复用**普通播放留下的 4 秒会话——粒度不同。
        反过来，普通播放可以复用房间会话，那样首屏反而更快。

        start>0 表示「从源的第 start 秒开始转」（一起看拖动越界时重建的那一路）。
        它参与复用判定：同一部片、不同的起点是两路**不同**的流，不能互相顶替。

        audio_index / sub_index 是控制台「视频配置」里选的源全局 stream index
        （None = 老行为：第一条音轨 + pick_subtitle 自动挑字幕；sub_index=-1 = 不要字幕）。
        两者都进会话 key：同一部片选了不同音轨/字幕是两条不同的流，必须各转各的；
        也进预转码缓存的 key，否则选中配会命中日配那份缓存。

        precache_hint 给「用缓存开房间」用：直接把这个目录当播放源，**完全不碰源文件**。
        源被改名/移走以后，只有这条路还能播（其余分支都要 stat 源、起 ffmpeg）。"""
        if not self._ffmpeg:
            return None, ("这台机器上没找到 ffmpeg，无法转码播放。"
                          "装好 ffmpeg 或设置 ZEROLFS_FFMPEG 环境变量后重启服务。")
        src = Path(src)
        # start 先归一化：precache 分支、复用判定都要按它来
        try:
            start = max(0.0, float(start or 0.0))
        except (TypeError, ValueError):
            start = 0.0
        start = round(start, 3)
        if precache_hint is not None:
            pd = Path(precache_hint)
            if (pd / "index.m3u8").is_file():
                # 预转码缓存是整片、从 0 秒开始的成品。调用方就算传了 start
                # （比如房间重开时按当前进度算出来的偏移），也只能按 0 播；
                # 记一条日志方便排查「为什么时间轴没跟房间进度走」。
                if start > 0.5:
                    log("用缓存开播：缓存从 0 开始，忽略请求的起点 %.1fs（%s）"
                        % (start, src.name))
                start = 0.0
                with self.hls_lock:
                    sid = secrets.token_urlsafe(12)
                    sess = HlsSession(sid, src, code, pd, start=0.0)
                    sess.key = (str(pd), 0, 0)
                    sess.room_mode = bool(room)
                    sess.persist = True
                    sess.audio_index = audio_index
                    sess.sub_index = sub_index
                    if client_tag:
                        sess.client_tags.add(client_tag)
                    if code:
                        sess.codes.add(code)
                    if self.open_access or not code:
                        sess.public = True
                    self.hls[sid] = sess
                log("用已转好的缓存开播 %s（%s），不起转码进程"
                    % (pd.name[:8], src.name))
                return sid, ""
        try:
            _ai = -1 if audio_index is None else int(audio_index)
        except (TypeError, ValueError):
            _ai = -1
        try:
            _si_sel = 0 if sub_index is None else int(sub_index)   # 0 只占位，真值用 None/-1 区分
        except (TypeError, ValueError):
            _si_sel = 0
        # 下面的探测/扫目录全部在 hls_lock **之前**做完：ffprobe 首次要几秒，
        # 扫 precache 目录也要读一堆 meta.json。这些占着全局锁时，所有在播会话
        # 的分片请求（_serve_hls 也要这把锁）会一起停住——表现就是「别人一开播，
        # 你这边画面就卡一下」。锁内只留 key 比较、名额检查、挂会话、起进程。
        _tracks = None
        try:
            _want_si0 = None if sub_index is None else int(sub_index)
        except (TypeError, ValueError):
            _want_si0 = None
        if (audio_index is not None or start <= 0
                or (sub_index is not None and _want_si0 is not None
                    and _want_si0 >= 0)):
            _tracks = self._probe_tracks(src) or {}
        # 整季连播时，某一集可能没有这条音轨（不同集混了不同版本）。
        # 指定的 index 在这一集不存在就退回默认，否则 `-map 0:3` 直接让 ffmpeg
        # 起不来、观众看到黑屏。用上面已经探好的清单判断。
        if audio_index is not None:
            if not any(int(t.get("index", -1)) == int(audio_index)
                       for t in ((_tracks or {}).get("audio") or [])):
                log("这一集没有音轨 #%s，退回默认音轨：%s" % (audio_index, src.name))
                audio_index = None
                _ai = -1
        # 字幕同理，而且**必须在算 key 之前**定下来：否则 key 记的是 s99、
        # 实际内容却是「自动挑」，同一部片会为两种「选择」各转一路、内容完全
        # 相同；预缓存目录名（a1_s99）也会和里面的东西对不上。
        if sub_index is not None and _want_si0 is not None and _want_si0 >= 0:
            if not any(int(t.get("index", -1)) == _want_si0 and t.get("text")
                       for t in ((_tracks or {}).get("subs") or [])):
                log("这一集没有字幕 #%s，退回自动：%s" % (sub_index, src.name))
                sub_index = None
                _si_sel = 0
        # 选择进 key：不同音轨/字幕 = 不同的流，不能互相复用
        try:
            st = src.stat()
            key = (str(src.resolve()), st.st_mtime_ns, st.st_size, _ai, _si_sel)
        except OSError:
            key = (str(src), 0, 0, _ai, _si_sel)
        probe = self._probe_for_audio(src, audio_index)
        # 预转码缓存命中：整片已经按一起看的参数转好（见 precache_build），
        # 直接把会话目录指过去——不起 ffmpeg、不抽字幕，点开就是全片可拖。
        # 只在 start<=0 时查：拖动重建的起点不同、时间轴要归零，那份缓存对不上。
        # 放在「同时播放人数」判定之前：它不占转码名额（不跑进程、不读源盘）。
        _pd = None
        if start <= 0:
            _pd = _precache_lookup(src, audio_index, sub_index, _tracks or None)
            if _pd is None and audio_index is None and sub_index is None:
                # 用户没指定音轨/字幕（面板里是「自动」），但这部片缓存过
                # 「国配 + 简体」这类特定组合：直接用那份，别再花几分钟重转
                # 一路内容几乎一样的。面板里会写明用的是哪一份。
                _alt = _precache_alt_for(src, None, None)
                if _alt is not None:
                    _pd = Path(_alt["dir"])
        # 新会话的目录名/命令也在锁外算好；HlsSession.start 才真正 mkdir，
        # 名额满直接返回时不会在 mkv_cache 里留下空目录。
        work = self._hls_workdir() / secrets.token_urlsafe(12)
        sid = work.name
        cmd = self._build_ffmpeg_cmd(src, work, probe, room=room, start=start,
                                     audio_index=audio_index)
        with self.hls_lock:
            for _rsid, s in list(self.hls.items()):
                if s.key != key:
                    continue
                if abs(float(getattr(s, "src_start", 0.0)) - start) > 0.5:
                    continue
                if room and not getattr(s, "room_mode", False):
                    continue
                # 进程还活着，或已经正常转完（分片都在目录里），都可以复用；
                # persist 的是预转码缓存——没有进程，但分片是整片齐的，同样复用
                done = s.proc is not None and s.proc.poll() == 0
                if s.alive() or done or s.persist:
                    s.last_access = time.time()
                    if client_tag:
                        s.client_tags.add(client_tag)
                    if code:
                        s.codes.add(code)
                    if self.open_access or not code:
                        s.public = True
                    log("复用转码会话 %s（%s%s）"
                        % (_rsid[:8], src.name,
                           "，从 %.0fs 起" % start if start else ""))
                    return _rsid, ""
            if _pd is not None:
                sess = HlsSession(sid, src, code, _pd, start=0.0)
                sess.key = key
                sess.room_mode = bool(room)
                sess.persist = True
                sess.audio_index = audio_index
                sess.sub_index = sub_index
                if client_tag:
                    sess.client_tags.add(client_tag)
                if code:
                    sess.codes.add(code)
                if self.open_access or not code:
                    sess.public = True
                self.hls[sid] = sess
                log("命中预转码缓存 %s（%s），不起转码进程"
                    % (_pd.name[:8], src.name))
                return sid, ""
            live = [s for s in self.hls.values() if s.alive()]
            if len(live) >= self.hls_max:
                return None, ("同时播放的人数已满（上限 %d），请稍后再试。"
                              "等一路播放结束（或空闲 %d 分钟被回收）后再点。"
                              % (self.hls_max, max(1, HLS_IDLE_SEC // 60)))
            sess = HlsSession(sid, src, code, work, start=start)
            sess.key = key
            sess.room_mode = bool(room)
            sess.audio_index = audio_index
            sess.sub_index = sub_index
            if client_tag:
                sess.client_tags.add(client_tag)
            if code:
                sess.codes.add(code)
            if self.open_access or not code:
                sess.public = True
            self.hls[sid] = sess
            if not sess.start(self._ffmpeg, cmd):
                self.hls.pop(sid, None)
                if code:
                    self.tokens.release(code, self.hls_key(src))
                return None, sess.error
        # 文本字幕先起进程抽成 WebVTT（前端 <track> 挂上，默认显示简体中文）。
        # 抽字幕要扫完整个源文件（subrip 散在 17GB 大文件里，单独扫也要十几秒），
        # 所以放在锁外、主转码起来之后：绝不占着 hls_lock 扫盘。
        # 拖动重建（start>0）时视频时间轴从 start 重新起算，字幕也要跟着
        # 减掉 start，否则 <track> 里的时间戳还是全片绝对时间，观众进度条
        # 已经归零、字幕却要等 start 秒后才冒出来——等于这半段没字幕。
        # 另外 `-c:v copy` 转 fMP4 时 ffmpeg 会把视频时间轴前移 has_b_frames 帧
        # （B 帧重排的 composition delay，约 100~170ms），字幕时间戳没跟着动，
        # 就会「提前」出现、对不上嘴型；用 -output_ts_offset 把字幕整体后移
        # 同样量，跟视频画面重新对齐。
        # 字幕轨：控制台「视频配置」选了就按选的来（-1 = 明确「不要字幕」），
        # 没选（None）还是老行为——pick_subtitle 自动挑一条文本轨。
        # 显式选了也要验一下是不是文本轨：图形字幕（PGS/VobSub）抽不成 VTT，
        # 前端虽然置灰了，接口不能只靠前端把关。
        if sub_index is None:
            _si = (probe or {}).get("sub_index")
            _si_text = bool((probe or {}).get("sub_text"))
        elif int(sub_index) < 0:
            _si, _si_text = None, False
        else:
            _si = int(sub_index)
            _si_text = any(int(t.get("index", -1)) == _si and t.get("text")
                           for t in ((_tracks or {}).get("subs") or []))
            if not _si_text:
                # 这一集没有这条字幕（换集/版本不同）：退回「自动挑」，
                # 总比整集完全没字幕好
                sub_index = None
                _si = (probe or {}).get("sub_index")
                _si_text = bool((probe or {}).get("sub_text"))
        if _si is not None and _si_text:
            _sub_out = self._sub_cache_path(src, start, sub_index)
            # 同一文件、同一起点已经抽好就直接用，不再起进程；
            # 真没有才起，且同一份字幕同时只允许一个进程在抽
            # （频繁拖动时几路各起一个 ffmpeg 扫全片，磁盘会被吃满）
            _sub_ready = False
            try:
                _sub_ready = _sub_out.stat().st_size > 0
            except OSError:
                _sub_ready = False
            if not _sub_ready:
                _sub_cmd = [self._ffmpeg, "-nostdin", "-y", "-loglevel", "error"]
                if start > 0:
                    _sub_cmd += ["-ss", "%.3f" % start]
                _sub_cmd += ["-i", str(src), "-map", "0:%d" % _si,
                             "-c:s", "webvtt"]
                _delay = 0.0
                try:
                    _fps = float((probe or {}).get("fps") or 0.0)
                    _hbf = int((probe or {}).get("has_b_frames") or 0)
                except (TypeError, ValueError):
                    _fps = _hbf = 0
                if _fps > 0 and _hbf > 0:
                    _delay = _hbf / _fps
                    _sub_cmd += ["-output_ts_offset", "%.3f" % _delay]
                _sub_cmd += [str(_sub_out)]
                with self._sub_lock:
                    if _sub_out.name not in self._sub_jobs:
                        try:
                            _sp = subprocess.Popen(
                                _sub_cmd,
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                creationflags=CREATE_NO_WINDOW)
                            self._sub_jobs[_sub_out.name] = True
                            threading.Thread(
                                target=self._sub_watch,
                                args=(_sp, _sub_out), daemon=True).start()
                        except Exception:
                            pass
        log("开始转码播放 %s（会话 %s%s）"
            % (src.name, sid[:8], "，从 %.0fs 起" % start if start else ""))
        return sid, ""

    def get_hls(self, sid):
        with self.hls_lock:
            return self.hls.get(sid)

    def hls_ready(self, sid):
        """取一路会话，只返回「现在还能喂给客户端」的。

        进程活着 = 正在转，能用；进程退出码 0 = 整片转完了，也能用；
        退出码非 0 = 转码中途失败（源文件没了 / 盘满 / 被强杀）。
        这种会话留在表里，页面每次刷新都会捡到同一个死会话，永远恢复不了
        —— 所以调用方拿到 None 时应该把它清掉、重起一路。
        """
        sess = self.get_hls(sid)
        if sess is None:
            return None
        if sess.alive():
            return sess
        if sess.proc is not None and not sess.finished_ok():
            return None                   # 中途死了：哪怕已经写了几个分片也算废
        try:
            if (sess.dir / "index.m3u8").stat().st_size > 0:
                return sess
        except OSError:
            pass
        return None

    def hls_frontier(self, sid):
        """这一路会话已经切到第几秒（绝对媒体时间）。

        分片是按关键帧切的，宽窄不一，所以不能拿「第几个分片 × hls_time」估；
        直接读 index.m3u8 里已写出的 #EXTINF 求和最准（还没写完的那个分片
        ffmpeg 不会记进去，正好只算「真的可以播」的部分）。"""
        sess = self.get_hls(sid)
        if sess is None:
            return 0.0
        try:
            text = (sess.dir / "index.m3u8").read_text(
                encoding="utf-8", errors="replace")
        except OSError:
            return float(getattr(sess, "src_start", 0.0))
        total = 0.0
        for line in text.splitlines():
            if line.startswith("#EXTINF:"):
                try:
                    total += float(line[8:].split(",")[0])
                except ValueError:
                    continue
        return float(getattr(sess, "src_start", 0.0)) + total

    def rebuild_for_seek(self, room, target, code):
        """房主拖到这一路还没转出来的位置：就地换一路「从目标前 2 秒开始」的转码。

        返回 (ok, reason)。ok=True 表示「这一下可以照常写 seek 锚点」，
        reason 只用于日志/排查：
          no_need    不用重建（已覆盖 / 原生播放 / 会话已回收）
          rebuilt    已经换好一路，锚点可以写
        ok=False 表示**不能**写锚点，reason 说明原因：
          throttled    连拖被限速（上一路刚起）
          no_capacity  转码名额满
          fallback     新的一路起不来，已退回原起点重起
          failed       原起点也起不来，房间已没有可用会话（sid 置空）

        以前拖到没转好的地方只能等 / 弹「这段还没转好」，现在改成花 3~5 秒
        重新起一路 ffmpeg——`-ss` 放在 `-i` 前面，只解目标之后的画面，
        所以拖到最后十分钟不会先把前面两小时重走一遍。"""
        sid = room.current_sid()
        if not sid:
            return True, "no_need"       # 原生播放（mp4 / webm）：浏览器自己 seek
        sess = self.get_hls(sid)
        if sess is None:
            return True, "no_need"       # 会话已经被回收：页面刷新时会重起一路
        try:
            target = float(target)
        except (TypeError, ValueError):
            return True, "no_need"
        # 拖出片尾（前端已经夹过一次，这里再兜一层）：别让 ffmpeg 拿着 1e9 去 -ss
        dur = float(getattr(room, "duration", 0) or 0)
        if dur > 0:
            target = min(target, max(0.0, dur - 1.0))
        front = self.hls_frontier(sid)
        begin = float(getattr(sess, "src_start", 0.0))
        # 落在这一路已经覆盖的区间里（含起点往前 1.5 秒的余量）：照常拖
        if (begin - 1.5) <= target <= (front - 0.5):
            return True, "no_need"
        # 整片转完（退出码 0）、目标还在片尾之后：没有可再转的部分了。
        # 只看「进程不在」不够：转码中途死掉的那一路同样不在跑，但它只覆盖到
        # 死掉的那一刻，这时该重建，不该当成「已经转完」。
        if target > front - 0.5 and sess.finished_ok():
            return True, "no_need"
        # 剩下两种都要重建：往回拖到这一路的起点之前（哪怕进程已经转完），
        # 或者往前拖到还没转出来的地方
        now = time.time()
        if now - float(getattr(room, "last_rebuild", 0.0)) < REBUILD_MIN_GAP:
            # 连拖：上一路刚起，别再杀一遍。总比 1.5 秒内起三路 ffmpeg 强；
            # 关键是锚点**不写**，观众还停在原地看，不会黑屏。
            return False, "throttled"
        # 先算容量：重建是「先杀旧会话、再起新会话」，要是新的起不来
        # （转码路数已满 / ffmpeg 起不来），这间房就一路都不剩了 ——
        # 观众一直黑屏，只能刷新页面。宁可这一下不重建。
        with self.hls_lock:
            live = [s for s in self.hls.values() if s.alive()]
        if len(live) > self.hls_max:
            return False, "no_capacity"
        # 往前留 2 秒，观众回头一点点也不会 404；再对齐到关键帧——copy 只能从
        # 关键帧起转，起点要是报错了，客户端整条时间轴都会跟着偏一个 GOP
        src = room.src
        off = self.keyframe_before(src, max(0.0, target - 2.0))
        # keep_lease：这次播放没结束，只是换了一路转码，别把口令的播放凭证清掉。
        # only_code：旧的一路可能还有分享页的普通播放在用，只摘房间自己的口令。
        self.stop_hls(sid, keep_lease=True, only_code=code)
        new_sid, err = self.start_hls(src, code, room=True, start=off)
        if not new_sid:
            log("拖动重建失败（%s）：%s" % (Path(src).name, err))
            # 起不来就尽量退回原来那一路的起点重起一次：黑屏比「拖不动」更难受
            back = float(getattr(sess, "src_start", 0.0))
            again, _err2 = self.start_hls(src, code, room=True, start=back)
            if again:
                room.set_sid(again, back, sess=self.get_hls(again))
                room.last_rebuild = time.time()
                room.bump_gen()
                return False, "fallback"
            # 新的一路和退回原来那一路都起不来：房间已经没有可用会话了。
            # 把 sid 清掉（别让客户端继续拉一个不存在的会话），提示刷新。
            room.set_sid("", 0.0)
            room.bump_gen()
            return False, "failed"
        room.set_sid(new_sid, off, sess=self.get_hls(new_sid))
        room.last_rebuild = time.time()
        room.bump_gen()                  # gen 变了：客户端重新载入 m3u8 并重新对齐
        log("拖动重建：%s 从 %.0fs 起（%s → %s）"
            % (Path(src).name, off, sid[:8], new_sid[:8]))
        return True, "rebuilt"

    def keyframe_before(self, src, t, lookback=20.0):
        """源里 t 之前（含 t）最近的关键帧时间；问不出来就返回 t。

        `-c:v copy` 的 `-ss` **只能落在关键帧上**：想从 398 秒起转，ffmpeg 实际
        会从 375 秒那个关键帧开始，然后把时间轴归零。客户端得知道「本地 0 秒 =
        全片第几秒」，要是拿 398 当起点，实际从 375 播出来的画面就比全屋的
        时间轴慢一个 GOP——拖到 8:20 会看到 8:43。所以这里先把真实起点问出来。

        关键帧间隔通常 1~5 秒，lookback 给 20 秒足够；老片子动辄 10 秒一个
        关键帧也罩得住。只读关键帧、不解全片，一次几十毫秒。"""
        src = Path(src)
        try:
            mtime = src.stat().st_mtime_ns
        except OSError:
            return max(0.0, float(t))
        try:
            t = max(0.0, float(t))
        except (TypeError, ValueError):
            return 0.0
        ck = (str(src), mtime, round(t, 2))
        got = self._kf_cache.get(ck)
        if got is not None:
            return got
        probe = None
        if self._ffmpeg:
            p = Path(self._ffmpeg).with_name("ffprobe.exe")
            if p.is_file():
                probe = p
        best = None
        if probe is not None:
            start = max(0.0, t - lookback)
            cmd = [str(probe), "-v", "error", "-select_streams", "v:0",
                   "-skip_frame", "nokey",
                   "-read_intervals", "%.3f%%+%.3f" % (start, lookback + 1.0),
                   "-show_entries", "frame=pts_time", "-of", "csv=p=0", str(src)]
            try:
                out = subprocess.run(cmd, capture_output=True, text=True,
                                     encoding="utf-8", errors="replace",
                                     timeout=20, creationflags=CREATE_NO_WINDOW).stdout or ""
            except Exception:
                out = ""
            times = []
            for line in out.splitlines():
                try:
                    times.append(float(line.strip().rstrip(",")))
                except ValueError:
                    continue
            before = [x for x in times if x <= t + 0.05]
            if before:
                best = max(before)
            elif times:
                best = min(times)
        if best is None:
            best = t
        if len(self._kf_cache) > 200:
            self._kf_cache.clear()
        self._kf_cache[ck] = best
        return best

    def stop_hls(self, sid, keep_lease=False, only_code=None):
        """结束一路转码会话（或只把某个口令从会话里摘掉）。

        keep_lease=True 用于「这一路只是要换掉，播放没结束」的场景
        （拖动重建、页面刷新重起会话）：租约是这次播放的凭证，顺手清掉的话，
        「下载一次」这种有限次口令的观众在新会话里就再也拿不到分片了
        （表现：拖一下进度就永久黑屏，刷新也一样）。

        only_code 用于房间自己的动作（结束房间 / 换集 / 拖动重建）：
        普通播放可以复用房间的转码会话（`start_hls` 会把新口令加进 `sess.codes`）。
        以前这里把 `sess.codes` 里**所有**口令的租约一起释放、把会话整个杀掉，
        于是正好从分享页看同一部片的人分片 404；他再刷新时 `begin_hls` 发现
        租约没了 → 403「下载次数已经用完」，一次性链接永久锁死。
        现在只摘掉调用方自己的口令；会话里还有别人（或 public 会话）就留给
        janitor 按空闲回收，一个都不剩才真正停掉。"""
        if only_code is None:
            with self.hls_lock:
                sess = self.hls.pop(sid, None)
            if sess is not None:
                sess.stop()
                # 会话结束才把这一条播放的流量落进「最近完成」：
                # 总量按分片累计，耗时按会话时长算，平均速度也就有了。
                sess.finish_traffic(self.activity)
                # 会话结束 = 这次播放用掉了：清掉租约，下次播放要重新扣次数
                if not keep_lease:
                    self._end_hls_leases(sess)
            return
        with self.hls_lock:
            sess = self.hls.get(sid)
            if sess is None:
                return
            sess.codes.discard(only_code)
            # codes 之外还有 public 会话（open_access 下的匿名观众）同样算「有人」。
            # 别把别人正在拉的流停掉。
            if sess.codes or sess.public:
                sess.last_access = time.time()
                log("会话 %s 还有别人在用，只摘掉本次的口令，转码继续"
                    % sid[:8])
                return
            sess = self.hls.pop(sid, None)
        if sess is not None:
            sess.stop()
            sess.finish_traffic(self.activity)
            if not keep_lease:
                self._end_hls_leases(sess, only_code)

    def detach_hls_client(self, sid, tag, keep_lease=True):
        """播放页切换音轨/字幕或关闭页面时，把这一页的随机 tag 从会话里摘掉。

        一个会话可能被多个观众复用（同一文件、同一音轨/字幕），所以不能
        按口令直接停；只摘自己的 tag，一个都不剩才真正停。一起看房间的会话
        不在这里停（房主还没走，停掉会把全屋断流）。
        keep_lease=True 给「切换」用：旧会话停掉但保留播放租约，新页面
        不会因为一次性链接被重复扣次数。
        """
        if not tag:
            return
        with self.hls_lock:
            sess = self.hls.get(sid)
            if sess is None or tag not in sess.client_tags:
                return
            sess.client_tags.discard(tag)
            if getattr(sess, "room_mode", False) or sess.client_tags:
                return
            sess = self.hls.pop(sid, None)
        if sess is not None:
            sess.stop()
            sess.finish_traffic(self.activity)
            if not keep_lease:
                self._end_hls_leases(sess)

    def _hls_janitor(self):
        while True:
            time.sleep(5)
            try:
                self.tokens.prune_leases()
                now = time.time()
                with self.hls_lock:
                    ids = [sid for sid, s in self.hls.items()
                           if now - s.last_access > HLS_IDLE_SEC
                           # 房间有人看的时候不许清：一起看暂停聊天时是没有分片请求的，
                           # 按空闲时长清掉会让「暂停一会」直接变成断流。
                           and not self.rooms.holds_sid(sid)]
                for sid in ids:
                    self.stop_hls(sid)
                    log("HLS 会话 %s 空闲超时，已清理" % sid[:8])
                # 房间空转太久就解散（人走了、页面关了，没人点「结束」）
                room = self.rooms.current()
                if room is not None:
                    if room.prune_members():
                        self.kick_watch_notify()
                    if room.idle_seconds() > WatchRoom.IDLE_CLOSE:
                        self.rooms.close(room.rid)
                        if room.sid:
                            self.stop_hls(room.sid, only_code=room.code)
                        # 口令一并作废（和 room_stop 一致）：否则这条口令会一直留在
                        # tokens.json 里直到有效期过了才清掉，期间还能访问房间文件
                        self.tokens.revoke(room.code)
                        log("一起看房间 %s 空转超过 %d 分钟，已自动解散"
                            % (room.rid[:6], WatchRoom.IDLE_CLOSE // 60))
                        self.kick_watch_notify()
            except Exception:
                pass

    # -- 地址
    def _addr_snapshot(self):
        """在 _addr_lock 内一次读齐地址列表，避免「新 v6 + 旧临时数」的跨字段错乱。"""
        with self._addr_lock:
            return list(self.v6), list(self.v6_other), list(self.lan), self._v6_tmp_n

    def domain_base(self):
        """配了 public_host 就用域名当公网入口。

        端口优先级：public_port > Natter 实际端口 > 本地端口。
        有证书就 https——域名配下来就是为了这一件事，没必要再用 http。"""
        host = str(self.cfg.get("public_host") or "").strip()
        if not host:
            return ""
        try:
            port = int(self.cfg.get("public_port") or 0)
        except (TypeError, ValueError):
            port = 0
        if not port:
            o = self.natter.outer_url()
            if o:
                try:
                    port = urlsplit(o).port or 0
                except ValueError:
                    port = 0
        if not port:
            port = self.port
        scheme = "https" if (TLS_DIR / "cert.pem").is_file() else "http"
        return f"{scheme}://{host}:{port}/"

    def bases(self):
        out = []
        outer = self.natter.outer_url()
        if outer:
            out.append(outer)
        v6, v6_other, lan, _ = self._addr_snapshot()
        out += [f"http://[{ip}]:{self.port}/" for ip in v6]
        out += [f"http://[{ip}]:{self.port}/" for ip in v6_other]
        out += [f"http://{ip}:{self.port}/" for ip in lan]
        return out

    def base_list(self):
        out = []
        outer = self.natter.outer_url()
        if outer:
            out.append({"label": "ZerolSTUN 公网 IPv4", "url": outer})
        v6, v6_other, lan, tmp_n = self._addr_snapshot()
        n_stable = len(v6) - tmp_n
        for i, ip in enumerate(v6):
            lbl = "公网 IPv6" if i < n_stable else "IPv6（自动）"
            out.append({"label": lbl, "url": f"http://[{ip}]:{self.port}/"})
        for ip in v6_other:
            out.append({"label": "IPv6", "url": f"http://[{ip}]:{self.port}/"})
        for ip in lan:
            out.append({"label": "局域网", "url": f"http://{ip}:{self.port}/"})
        return out

    def token_bases(self):
        """给口令用的入口：稳定公网 IPv6 + Natter（如果有）。

        只留对外两条：手机流量用 IPv6，对方没有 IPv6 时用 Natter。
        局域网地址只在控制台「公网入口」里展示，不进口令链接。
        """
        out = []
        dom = self.domain_base()
        if dom:
            out.append({"label": "域名", "short": "域名", "url": dom})
        outer = self.natter.outer_url()
        if outer:
            out.append({"label": "ZerolSTUN 公网 IPv4", "short": "ZerolSTUN", "url": outer})
        v6, v6_other, _, tmp_n = self._addr_snapshot()
        picked = v6 or v6_other
        if picked:
            tmp = bool(v6) and len(v6) - tmp_n <= 0
            out.append({"label": "公网 IPv6", "short": "IPv6",
                        "url": f"http://[{picked[0]}]:{self.port}/"})
        return out

    def make_url(self, code):
        bases = self.bases()
        base = bases[0] if bases else f"http://127.0.0.1:{self.port}/"
        return f"{base}?k={quote(code)}" if code else base

    # ---------- 复制出去的分享文案 ----------
    # 复制按钮不再只给一条裸链接：连带「谁分享的 / 怎么打开 / 里面有什么」一起复制，
    # 粘贴到聊天窗口对方就知道这是什么、要不要打开。
    SHARE_TEXT_FILES = 60          # 文案里最多列多少个文件，再多就只报总数

    def _known_url(self, url):
        """只接受本站已知入口拼出来的链接（用户点的可能是 Natter 或 IPv6 那一行）。"""
        url = str(url or "").strip()
        if not url or "\n" in url or "\r" in url or len(url) > 300:
            return ""
        head = url.split("?", 1)[0]
        known = {b.get("url") for b in self.base_list()}
        known |= {b.get("url") for b in self.token_bases()}
        return url if head in known else ""

    def _share_scopes_in_order(self, scopes):
        """按「分享目录 → 各额外分享」的固定顺序返回 [(标签, 根目录, 是否目录, 是否分享目录)]。

        顺序不跟口令里 scopes 的存储顺序走：发出去的清单 1 号永远是分享文件夹，
        号码才不会今天一个样明天一个样。
        """
        canon = set(self.valid_scopes(scopes or []))
        out = []
        if "share" in canon:
            out.append(("分享文件夹", self.root, True, True))
        for m in self.mounts:
            if f"extra:{m['root']}" not in canon:
                continue
            is_dir = m["kind"] == "dir"
            # 单个文件用真实文件名（带扩展名，对方一眼知道是什么格式），别用别名
            label = (str(m.get("alias") or m["root"].name) if is_dir else m["root"].name)
            out.append((label, m["root"], is_dir, False))
        return out

    def _share_text_groups(self, scopes):
        """按口令真实权限分组列文件，返回 ([[标签, 是否目录, 是否分享目录, 文件…], …], 省略个数)。

        分享目录按 max_list_depth 递归，额外文件夹按 3 层展开（和控制台统计一致），
        额外分享的单个文件本身就是一项、没有再下一层。同一个文件被两个范围命中只列一次。
        """
        try:
            depth = int(self.cfg.get("max_list_depth") or 4)
        except (TypeError, ValueError):
            depth = 4
        cap = self.SHARE_TEXT_FILES
        groups, seen, total = [], set(), 0
        for label, root, is_dir, is_share in self._share_scopes_in_order(scopes):
            if not is_dir:
                try:
                    key = str(root.resolve())
                except OSError:
                    key = str(root)
                if key in seen:
                    continue
                seen.add(key)
                total += 1
                if total <= cap:
                    groups.append([label, False, is_share, []])
                continue
            files = []
            for p, _st in iter_files(root, max(0, depth) if is_share else 3, cap=2001):
                try:
                    key = str(p.resolve())
                except OSError:
                    key = str(p)
                if key in seen:
                    continue
                seen.add(key)
                total += 1
                if total > cap:
                    continue
                try:
                    files.append(p.relative_to(root).as_posix())
                except ValueError:
                    files.append(p.name)
            if files:
                groups.append([label, True, is_share, files])
        return groups, max(0, total - cap)

    @staticmethod
    def _fmt_left(sec):
        """剩余时间的口语化写法，和控制台列表里的口径一致。"""
        try:
            sec = max(0.0, float(sec or 0))
        except (TypeError, ValueError):
            sec = 0.0
        if sec <= 0:
            return "已失效"
        if sec < 60:
            return "不到 1 分钟"
        if sec < 3600:
            return f"{int(sec // 60)} 分钟"
        if sec < 86400:
            h, m = int(sec // 3600), int((sec % 3600) // 60)
            return f"{h} 小时 {m} 分钟" if m else f"{h} 小时"
        d, h = int(sec // 86400), int((sec % 86400) // 3600)
        return f"{d} 天 {h} 小时" if h else f"{d} 天"

    def _share_ttl_line(self, tok):
        """「口令剩余时间:x   有效期至:y」——对方最关心的就是这条链接还能用多久。"""
        try:
            exp = float((tok or {}).get("expires") or 0)
            uses = int((tok or {}).get("uses", -1))
        except (TypeError, ValueError, OverflowError):
            exp, uses = 0.0, -1
        if uses == 0:
            return "口令剩余时间:已失效   有效期至:—"
        left = self._fmt_left(exp - time.time()) if exp else "不限"
        if exp and uses > 0:
            until = (datetime.fromtimestamp(exp).strftime("%Y-%m-%d %H:%M")
                     + f"（或下载 {uses} 次后失效）")
        elif exp:
            until = datetime.fromtimestamp(exp).strftime("%Y-%m-%d %H:%M")
        elif uses > 0:
            left, until = f"{uses} 次下载", "用完为止"
        else:
            until = "长期有效"
        return f"口令剩余时间:{left}   有效期至:{until}"

    def share_text(self, code, url=""):
        """拼一段可以直接发给对方的文案：问候 + 有效期 + 链接 + 文件清单 + 留言。"""
        code = str(code or "")
        tok = None
        if code:
            with self.tokens.lock:
                for t in self.tokens.items:
                    if t.get("code") == code:
                        tok = dict(t)
                        break
        is_session = bool(code) and code == self.session_code
        if tok is not None:
            info = tok
        elif is_session:
            info = {"expires": 0, "uses": -1}          # config 里的常驻口令：长期
        elif code:
            info = {"expires": 0, "uses": 0}           # 口令已经不存在了，如实说失效
        else:
            info = {}
        scopes = (tok or {}).get("scopes") or []
        if tok is None and is_session:
            # 常驻口令不在 tokens.json 里，它的权限是「全部」
            scopes = ["share"] + [f"extra:{m['root']}" for m in self.mounts]
        owner = str(self.cfg.get("owner_name") or "").strip()
        # 链接前后各留一个空行：在聊天窗口里一眼能找到，也方便连链接一起框选复制
        lines = [(f"你好，「{owner}」给你分享了文件，" if owner else "你好，给你分享了文件，")
                 + "请复制以下链接到浏览器打开进行下载。",
                 self._share_ttl_line(info),
                 "",
                 self._known_url(url) or self.make_url(code),
                 ""]
        groups, more = self._share_text_groups(scopes)
        if groups:
            lines.append("以下为链接所含文件列表：")
            for i, (label, is_dir, is_share, files) in enumerate(groups, 1):
                lines.append(f"{i}.{label}:" if (is_share and files) else f"{i}.{label}")
                lines.extend(files)
            if more:
                lines.append(f"…… 另有 {more} 个文件未列出，完整清单请打开链接查看")
        note = str((tok or {}).get("note") or "").strip()
        if note:
            if groups:
                lines.append("")
            lines.append(f"分享者留言：{note}")
        return "\n".join(lines).rstrip("\n")

    def verified_console_path(self, raw):
        """控制台浏览用的路径校验：必须在分享根或任一额外分享根之下。"""
        try:
            p = Path(raw).expanduser().resolve()
        except (OSError, ValueError):
            return None
        for r in [self.root] + [m["root"] for m in self.mounts]:
            try:
                if p == r or p.is_relative_to(r):
                    return p
            except OSError:
                continue
        return None

    def browse_dir(self, raw, limit=300):
        """控制台浏览某个已分享目录的子目录；超过 limit 截断并提示。"""
        p = self.verified_console_path(raw)
        if p is None:
            return None, "路径不在分享范围内"
        if not p.is_dir():
            return None, "不是文件夹"
        root = None
        for r in [self.root] + [m["root"] for m in self.mounts]:
            try:
                if p == r or p.is_relative_to(r):
                    root = r
                    break
            except OSError:
                continue
        if root is None:
            return None, "路径不在分享范围内"
        root_res = root.resolve()
        out = []
        try:
            with os.scandir(p) as scit:
                entries = sorted(scit, key=lambda x: (category_from(x.name, x.is_dir()),
                                                      natural_key(x.name)))
        except OSError as exc:
            return None, str(exc)
        for e in entries:
            if len(out) >= limit:
                out.append({"name": f"…还有更多未显示（已达单次上限 {limit} 项）",
                            "note_only": True})
                break
            if is_hidden_name(e.name):
                continue
            try:
                real = Path(e.path).resolve()
                if real == root_res or not real.is_relative_to(root_res):
                    continue
                if e.is_dir():
                    out.append({"name": e.name, "dir": True, "size": 0, "path": e.path})
                elif e.is_file():
                    out.append({"name": e.name, "dir": False, "size": e.stat().st_size,
                                "path": e.path, "img": os.path.splitext(e.name)[1].lower() in IMAGE_EXT})
            except OSError:
                continue
        return out, ""

    def share_items_cached(self, limit=30):
        """share_items 的短缓存版（state() 用）：2.5 秒一轮的轮询不必每轮都扫盘。"""
        now = time.time()
        cache = self._items_cache
        if cache and now - cache[0] < 4.0 and cache[1] == limit:
            return cache[2]
        items = self.share_items(limit)
        self._items_cache = (now, limit, items)
        return items

    def share_items(self, limit=30):
        """分享目录根层的内容清单（控制台视角）。

        隐藏判定必须和公网页/整包打包用同一个 is_hidden_name：以前只认点开头的，
        结果 `_private.txt`、desktop.ini 在控制台列得出来、点得进去，访客却看不到。
        """
        try:
            with os.scandir(self.root) as scit:
                entries = sorted(scit, key=lambda x: (category_from(x.name, x.is_dir()),
                                                      natural_key(x.name)))
        except OSError:
            return []
        out, shown, total = [], 0, 0
        root_res = self.root.resolve()
        for e in entries:
            if is_hidden_name(e.name):
                continue
            try:
                is_dir = e.is_dir()
                if is_dir:
                    real = Path(e.path).resolve()
                    # 指向根外、或指回根自己的 junction（loop）都不算分享内容
                    if real == root_res or not real.is_relative_to(root_res):
                        continue
                elif not e.is_file():
                    continue
            except OSError:
                continue
            total += 1
            if shown >= limit:
                continue                    # 只计数，不再列内容
            try:
                if is_dir:
                    # 计数上限 1000：控制台每 2.5s 轮询一次，超大目录不能全量遍历
                    import itertools
                    n = sum(1 for _ in itertools.islice(
                        (x for x in Path(e.path).iterdir() if not is_hidden_name(x.name)),
                        1001))
                    capped = n > 1000
                    out.append({"name": e.name, "dir": True, "count": min(n, 1000),
                                "count_capped": capped, "size": 0, "path": e.path})
                else:
                    out.append({"name": e.name, "dir": False, "count": 0,
                                "size": e.stat().st_size, "path": e.path})
                shown += 1
            except OSError:
                continue
        hidden = total - shown
        if hidden > 0:
            out.append({"more": hidden})
        return out

    def _retarget_scopes(self, pairs):
        """挂载改名后，把口令里记的「旧路径权限」换成新路径。

        scope 是 `extra:<绝对路径>`。不换的话，改名那一瞬间所有已经发出去的
        链接就对新路径失去权限——对方点开是「打不开」，而你在控制台看不出
        任何异常，最难查。同理「禁止在线播放」的名单也要一起换。
        """
        if not pairs:
            return
        # 路径的分隔符会混用：手改 config、旧版本写入、不同来源拼接都可能一个 / 一个 \，
        # 直接字符串比会漏掉。统一 normpath + 忽略大小写再比。
        def _norm(x):
            tail = x[6:] if x.startswith("extra:") else x
            return "extra:" + os.path.normcase(os.path.normpath(tail))
        old2new = {_norm("extra:" + o): ("extra:" + n) for o, n in pairs}
        changed = False
        with self.tokens.lock:
            for t in self.tokens.items:
                for field in ("scopes", "noplay"):
                    cur = t.get(field) or []
                    new = [old2new.get(_norm(x), x) for x in cur]
                    if new != cur:
                        t[field] = new
                        changed = True
        if changed:
            self.tokens._save()
            log("口令的权限范围已跟随挂载改名更新（%d 条）" % len(pairs))

    def _start_heal_loop(self):
        """把「挂载跟随资源管理器改动」放后台线程跑。

        它要对每条挂载 stat 一次。本地盘是 0.2ms 无所谓，但如果挂的是网络盘、
        盘又恰好掉线，stat 能卡住好几秒——绝不能让控制台的 state 请求陪着等，
        否则整页会间歇性转圈。
        """
        def loop():
            while True:
                time.sleep(5.0)
                try:
                    self._heal_mounts()
                except Exception as exc:      # 线程里出错不能把服务带崩
                    log("挂载同步出错：%s" % exc)
        threading.Thread(target=loop, name="mount-heal", daemon=True).start()

    def _heal_mounts(self):
        """让「额外分享」跟上资源管理器里的改动：改名跟随、删除同步。

        每条记录都存了文件身份（卷号 + NTFS 序号）。改名或同卷移动后身份不变，
        所以能精确认出「这还是原来那个」，把 config 里的路径改成新名字；
        父目录还在、身份却找不到 → 判定被删除，从 config 里移除这条记录。

        反例也挡住了：盘符整个不可用（父目录都不存在，比如移动硬盘没插）时
        只把记录留着并标失效，不会因为你拔了一次硬盘就把配置删光。
        """
        items = self.cfg.get("extra_paths") or []
        if not items:
            return
        changed = False
        drop_keys = set()     # 要移除的路径
        rename_map = {}       # 旧路径 -> 新条目
        renames = []          # (旧路径, 新路径)：改名后要同步口令里的权限范围
        for item in items:
            raw = item if isinstance(item, str) else item.get("path", "")
            if not raw:
                continue
            alias = "" if isinstance(item, str) else (item.get("alias") or "")
            ident = item.get("ident") if isinstance(item, dict) else None
            p = Path(raw).expanduser()
            if not p.is_absolute():
                p = APP_DIR / p
            try:
                p = p.resolve()
            except OSError:
                continue        # 路径解析不了：原样留着，不动它
            if p.exists():
                # 正常：顺手把身份补录进去（老记录没有这个字段，补了以后才能跟随改名）
                cur = file_ident(p)
                if cur and cur != ident:
                    rename_map[raw] = {"path": str(p), "alias": alias, "ident": cur}
                    changed = True
                continue
            # 路径不存在：先看是不是改了名（同目录里按身份找）
            found = find_by_ident(p.parent, ident) if ident else None
            if found is not None:
                log("额外分享跟随改名：%s → %s" % (p.name, found.name))
                rename_map[raw] = {"path": str(found), "alias": alias,
                                   "ident": file_ident(found)}
                renames.append((str(p), str(found)))
                changed = True
            else:
                # 身份找不到，也没法在父目录里找。判断标准是**盘符本身还在不在**：
                #   E:// 还在 → 盘没问题，是文件真的被删了 → 同步移除记录
                #   Z:// 不在 → 移动硬盘/网络盘没连上 → 保留记录，只标失效
                # 不能用「父目录在不在」判断：用户把挂载点所在的整个文件夹删掉时，
                # 父目录也不在了，那样会误判成「盘没挂」而永远留着这条死记录。
                root_ok = True
                try:
                    anchor = Path(p.anchor or "/")
                    root_ok = anchor.exists()
                except (OSError, ValueError):
                    root_ok = False
                if root_ok:
                    log("额外分享已删除，同步移除：%s" % raw)
                    drop_keys.add(raw)
                    changed = True
        if not changed:
            return
        # 关键：这里必须基于「此刻最新」的 extra_paths 重建，而不是用上面那份快照。
        # 否则 heal 跑的那几毫秒里用户刚好添加了一个挂载，就会被整份覆盖掉。
        with self._cfg_lock:
            cur = self.cfg.get("extra_paths") or []
            rebuilt = []
            for it in cur:
                key = it if isinstance(it, str) else it.get("path")
                if key in drop_keys:
                    continue                    # 真删了
                rebuilt.append(rename_map.get(key, it))   # 改名了就换成新条目
            self.cfg["extra_paths"] = rebuilt
            self.mounts = extra_mounts(self.cfg)
            self._scan_cache = None
            self._items_cache = None
        self.save_config()
        # 权限也得跟着换，否则发了的链接在改名后突然打不开
        self._retarget_scopes(renames)

    def _scan_files(self):
        """全盘统计（分享目录文件 + 各挂载计数），带 5 秒缓存。

        控制台每 2.5 秒轮询一次 state，不缓存的话挂了大目录后会一直扫盘。
        增删额外分享时由调用方把缓存置空。"""
        now = time.time()
        if self._scan_cache and now - self._scan_cache[0] < 5.0:
            return self._scan_cache[1]

        # max_list_depth 是手改字段：写成 "四"/null 时 int() 会炸，
        # 而 state() 的异常会被 /api/state 兜成 500 —— 控制台直接整页「状态读取失败」。
        try:
            depth = int(self.cfg.get("max_list_depth") or 4)
        except (TypeError, ValueError):
            log("config.json 的 max_list_depth 不是整数，回退 4")
            depth = 4
        files = iter_files(self.root, max(0, depth))
        total = sum(st.st_size for _, st in files)
        extra = []
        for m in self.mounts:
            if m["kind"] == "dir":
                # 同一次遍历顺手算「里面有没有 mkv」：控制台的「允许在线播放」
                # 开关只对 mkv 有意义（mp4 走直链，不受它控制），文件夹里没有
                # mkv 就不该出现这个开关。
                sub = iter_files(m["root"], 3, cap=2000)
                extra.append({
                    "path": str(m["root"]), "alias": m["alias"], "kind": "dir",
                    "count": len(sub),
                    "has_mkv": any(p.suffix.lower() == ".mkv" for p, _ in sub),
                    "ftype": "",
                    # 文件夹被删/改名后，列表里要能立刻看出来，而不是继续显示旧名
                    "missing": not m["root"].is_dir(),
                })
            else:
                extra.append({
                    "path": str(m["root"]), "alias": m["alias"], "kind": "file",
                    "count": 1,
                    "has_mkv": m["root"].suffix.lower() == ".mkv",
                    # 单个文件：标成「视频文件 / 音频文件 / …」，别只写「单个文件」
                    "ftype": file_kind_label(m["root"].name),
                    "missing": not m["root"].is_file(),
                })
        self._scan_cache = (now, (len(files), total, extra))
        return self._scan_cache[1]

    def background_for(self, target):
        """该页面的背景图：返回 (地址, 文件路径)；没设置或文件不在返回 ("", None)。"""
        if target not in ("main", "share", "party"):
            return "", None
        name = (self.cfg.get("background") or {}).get(target)
        if not name:
            return "", None
        p = DATA_DIR / "bg" / name
        try:
            st = p.stat()
        except OSError:
            return "", None
        if not p.is_file() or st.st_size <= 0:
            return "", None
        # 用纳秒：同一秒内换两次图，秒级 mtime 不变会让浏览器继续用旧缓存
        return "/bg/%s?v=%d" % (target, int(st.st_mtime_ns)), p

    def watch_duration(self, path):
        """直连视频估算进度用：拿缓存里的时长；没探过就后台探一次（不阻塞请求）。"""
        key = str(path)
        with self._watch_dur_lock:
            if key in self._watch_dur:
                return self._watch_dur[key]
            if key in self._watch_dur_busy:
                return 0.0
            self._watch_dur_busy.add(key)

        def _work():
            dur = 0.0
            try:
                info = self._probe(path) or {}
                dur = float(info.get("duration") or 0.0)
            except Exception:
                dur = 0.0
            with self._watch_dur_lock:
                self._watch_dur[key] = dur
                self._watch_dur_busy.discard(key)

        try:
            threading.Thread(target=_work, daemon=True).start()
        except Exception:
            with self._watch_dur_lock:
                self._watch_dur_busy.discard(key)
        return 0.0

    def watching_snapshot(self):
        """「文件分享 · 谁在看」：按视频分组，带每个人的 IP/归属地/备注/进度。"""
        def _label(code):
            if not code or code == self.session_code:
                return ""
            try:
                item = self.tokens.find(code)
            except Exception:
                return ""
            if not item:
                return ""
            lab = str(item.get("label") or "").strip()
            if lab in ("下载一次", "永久", "自定义"):
                return ""
            return lab[:30]
        def _dur(path):
            with self._watch_dur_lock:
                return self._watch_dur.get(str(path), 0.0)
        try:
            return self.viewers.snapshot(_label, _dur)
        except Exception:
            return {"total": 0, "groups": []}

    def _perf_state(self):
        try:
            d = self.perf.snapshot()
            d.update(self.activity.net_rates())
            return d
        except Exception:
            return {"ok": False, "cpu": 0.0, "gpu": None, "mem_mb": 0.0,
                    "mem_pct": 0.0, "procs": 0, "tx_rate": 0.0, "rx_rate": 0.0}

    def state(self):
        n_files, total, extra = self._scan_files()
        v6, v6_other, lan, _ = self._addr_snapshot()
        bases = self.bases()
        nt = self.natter.state()
        if nt.get("outer") and self.session_code:
            nt["outer"] = nt["outer"] + f"?k={quote(self.session_code)}"
        # 今日上传用量按口令附在列表上（控制台显示「今日上传 x / 上限」）
        quota = self.upload_quota_snapshot()
        tokens = self.tokens.listing()
        # 一起看房间的口令（带 room 字段）是内部鉴权用的，不是给人分享的：
        # 它出现在「分享链接」列表里只会让人困惑——点了又不能加入一起看。
        tokens = [t for t in tokens if not t.get("room")]
        for t in tokens:
            t["today_upload"] = int(quota.get(t["code"], 0))
        return {
            "files": n_files,
            "size": human_size(total),
            "port": self.port,
            "public_host": str(self.cfg.get("public_host") or ""),
            "dual_stack": as_bool(self.cfg.get("dual_stack"), True),
            "share_dir": str(self.root),
            "share_items": self.share_items_cached(),
            "base": bases[0] if bases else "",
            "v6": [f"http://[{ip}]:{self.port}/" for ip in (v6 + v6_other)],
            "lan": [f"http://{ip}:{self.port}/" for ip in lan],
            "base_list": self.base_list(),
            "token_bases": self.token_bases(),
            "activity": self.activity.snapshot(),
            "perf": self._perf_state(),
            "watching": self.watching_snapshot(),
            "session_code": self.session_code,
            "open_access": self.open_access,
            "owner_name": self.cfg.get("owner_name") or "",
            "uploads_log": self.uploads_log(30),
            "tokens": tokens,
            "upload_quota": {"limit": self.upload_daily_limit(),
                             "concurrency": self.upload_concurrency(),
                             "today": sum(quota.values())},
            "extra": extra,
            "natter": nt,
            "notify_watch": {
                "enabled": bool(self.watch_notify.enabled),
                "configured": bool(self.watch_notify.configured),
            },
            "room": self.room_snapshot(),
            "theme": dict(self.theme),
            "theme_share": dict(self.theme_share),
            "theme_party": dict(self.theme_party),
            "background": dict(self.cfg.get("background") or {}),
            "background_url": {t: self.background_for(t)[0]
                               for t in ("main", "share", "party")},
            "theme_presets": [{"name": p["name"], "theme": dict(p["theme"])}
                              for p in (self.cfg.get("theme_presets") or [])],
        }

    # -- 额外分享路径
    def save_config(self):
        # tmp 文件名固定，两个线程同时保存会互相踩（可能把写了一半的
        # 临时文件替换成正式配置）——锁住整个写过程
        with self._cfg_lock:
            try:
                tmp = CONFIG_PATH.with_suffix(".tmp")
                with open(tmp, "w", encoding="utf-8") as f:
                    f.write(json.dumps(self.cfg, ensure_ascii=False, indent=2))
                    f.flush()
                    os.fsync(f.fileno())      # 掉电/断电不丢最近一次配置
                tmp.replace(CONFIG_PATH)
                return True
            except OSError as exc:
                log(f"配置写入失败：{exc}")
                return False

    def _unique_alias(self, p: Path):
        base = clean_alias(p.stem) or f"x{len(self.mounts) + 1}"
        used = {m["alias"] for m in self.mounts}
        alias, i = base, 2
        while alias in used:
            alias = f"{base}{i}"
            i += 1
        return alias

    def set_upnp(self, on):
        """开关 Natter 的 UPnP（config 持久化；Natter 在跑时由 API 层负责重启生效）。"""
        with self._cfg_lock:
            node = self.cfg.get("natter")
            if not isinstance(node, dict):      # 手改成字符串/数字时兜底重建
                node = {}
                self.cfg["natter"] = node
            node["upnp"] = bool(on)
            if not self.save_config():
                return False, "配置保存失败（config.json 可能只读或被占用）"
            if getattr(self.natter, "cfg", None) is not node:
                self.natter.cfg = node          # 让 Natter 立刻看到新的开关
        log(f"ZerolSTUN UPnP 已{'开启' if on else '关闭'}")
        return True, ""

    def set_autostart(self, on):
        """开关「启动时自动拉起 Natter」。存 config.json，下次启动生效。

        跟 UPnP 的区别：UPnP 改的是 Natter 的命令行参数，要立刻重启才生效；
        自启只在程序启动时读一次，所以这里不重启 Natter，避免断网。
        """
        with self._cfg_lock:
            node = self.cfg.get("natter")
            if not isinstance(node, dict):
                node = {}
                self.cfg["natter"] = node
            node["autostart"] = bool(on)
            if not self.save_config():
                return False, "配置保存失败（config.json 可能只读或被占用）"
            if getattr(self.natter, "cfg", None) is not node:
                self.natter.cfg = node
        log(f"ZerolSTUN 开机自启已{'开启' if on else '关闭'}")
        return True, ""

    def valid_scopes(self, scopes):
        """过滤出当前真实存在的权限范围（share / upload / 已挂载的额外路径）。

        额外路径必须按「规范化后的路径」比对，不能拿字符串直等：
        `E:/a/b` 与 `E:\a\b`、盘符大小写不同，在 Windows 上是同一个位置，
        字符串一不等就会被静默丢掉——前端随后收到「权限和留言不能同时空着」，
        用户会以为勾选没生效。命中后统一回写挂载点的规范写法，老口令也能自愈。
        """
        ok = []
        valid = {}
        if not isinstance(scopes, (list, tuple)):
            return []
        for m in self.mounts:
            key = _path_key(m["root"])
            if key:
                valid[key] = str(m["root"])
        for s in (scopes or []):
            s = str(s).strip()
            if s in ("share", "upload") and s not in ok:
                ok.append(s)
            elif s.startswith("extra:"):
                canon = valid.get(_path_key(s[6:]))
                if canon is None:
                    continue
                item = "extra:" + canon
                if item not in ok:
                    ok.append(item)
        return ok

    def pick_file(self):
        """弹出系统选择文件对话框（可多选），返回 (路径列表, 错误)。"""
        try:
            import tkinter as tk
            from tkinter import filedialog
        except Exception as exc:
            return None, f"这台机器的 Python 没有 tkinter：{exc}"
        box = {}

        def work():
            try:
                root = tk.Tk()
                box["root"] = root
                root.withdraw()
                root.attributes("-topmost", True)
                box["paths"] = list(filedialog.askopenfilenames(title="选择要分享的文件（可多选）"))
                root.destroy()
            except Exception as exc:
                box["err"] = str(exc)

        t = threading.Thread(target=work, daemon=True)
        t.start()
        t.join(180)
        if t.is_alive():
            # 超时：对话框还开着。用 after 把 destroy 排进 tk 主循环让它自己关掉——
            # 不能跨线程直接 destroy（会崩），tkinter 线程又没法 terminate，这是唯一安全收口。
            root = box.get("root")
            if root is not None:
                try:
                    root.after(0, root.destroy)
                except Exception:
                    pass
            return None, "对话框没有响应"
        if box.get("err"):
            return None, box["err"]
        return box.get("paths") or None, None

    def add_extra(self, path):
        if not path:
            return False, "没有选择路径"
        p = Path(path).expanduser()
        try:
            p = p.resolve()
        except OSError:
            return False, "路径无效"
        if not p.exists():
            return False, "这个路径不存在了"
        if p == self.root:
            return False, "这就是分享目录本身，不用重复添加"
        # 整段加锁：两个标签页同时点「添加」时，去重检查和 append 之间不能有空档，
        # 否则同一条路径会被写两遍（重启后变成 photos / photos2）。
        with self._cfg_lock:
            for m in self.mounts:
                if m["root"] == p:
                    return False, "这个路径已经加过了"
            # 记下文件身份：以后它在资源管理器里改了名，能精确认出来跟着改
            entry = {"path": str(p), "alias": self._unique_alias(p),
                     "ident": file_ident(p)}
            self.cfg.setdefault("extra_paths", []).append(entry)
            if not self.save_config():
                self.cfg["extra_paths"].pop()
                return False, "配置保存失败（config.json 可能只读或被占用）"
            self.mounts = extra_mounts(self.cfg)
            self._scan_cache = None
            self._items_cache = None
        log(f"新增额外分享：{p}")
        return True, ""

    def remove_extra(self, path):
        try:
            target = Path(path).expanduser().resolve()
        except OSError:
            return False, "路径无效"
        with self._cfg_lock:
            kept = []
            removed = False
            for item in self.cfg.get("extra_paths") or []:
                raw = item if isinstance(item, str) else item.get("path", "")
                try:
                    same = Path(raw).expanduser().resolve() == target
                except OSError:
                    same = False
                if same:
                    removed = True
                    continue
                kept.append(item)
            if not removed:
                return False, "没找到这条记录"
            self.cfg["extra_paths"] = kept
            self.save_config()
            self.mounts = extra_mounts(self.cfg)
            self._scan_cache = None
            self._items_cache = None
        # 当前房间要是从这个挂载开的，挂载没了房间也就失效：主动结束，
        # 别留一个「换集/刷新就黑屏」的房间
        room = self.rooms.current()
        if room is not None:
            scope = room.scope or ""
            if scope.startswith("extra:"):
                try:
                    if Path(scope[6:]).resolve() == target:
                        self.room_stop()
                except OSError:
                    pass
        log(f"移除额外分享：{target}")
        return True, ""

    def open_path(self, p):
        """在资源管理器里打开某个已分享的路径（只允许 extra_paths 里的位置）。"""
        try:
            target = Path(p).expanduser().resolve()
        except OSError:
            return False, "路径无效"
        for m in self.mounts:
            root = m["root"]
            inside = target == root or (root.is_dir() and root in target.parents)
            if not inside:
                continue
            try:
                if os.name == "nt":
                    if target.is_file():
                        # 文件：在资源管理器里选中它，而不是用默认程序打开
                        subprocess.Popen(["explorer", "/select," + str(target)],
                                         creationflags=CREATE_NO_WINDOW)
                    else:
                        os.startfile(str(target))
                else:
                    subprocess.Popen(["xdg-open", str(target)])
                return True, ""
            except Exception as exc:
                return False, f"打开失败：{exc}"
        return False, "只能打开已加入分享的路径"

    def pick_folder(self):
        """弹出系统选择文件夹对话框，返回 (路径, 错误)。"""
        try:
            import tkinter as tk
            from tkinter import filedialog
        except Exception as exc:
            return None, f"这台机器的 Python 没有 tkinter：{exc}"
        box = {}

        def work():
            try:
                root = tk.Tk()
                box["root"] = root
                root.withdraw()
                root.attributes("-topmost", True)
                box["path"] = filedialog.askdirectory(title="选择要分享的文件夹")
                root.destroy()
            except Exception as exc:
                box["err"] = str(exc)

        t = threading.Thread(target=work, daemon=True)
        t.start()
        t.join(180)
        if t.is_alive():
            # 超时：对话框还开着。用 after 把 destroy 排进 tk 主循环让它自己关掉
            root = box.get("root")
            if root is not None:
                try:
                    root.after(0, root.destroy)
                except Exception:
                    pass
            return None, "对话框没有响应"
        if box.get("err"):
            return None, box["err"]
        return box.get("path") or None, None

    # -- 生命周期
    def _pid_alive(self, pid):
        """pid 对应的进程是否活着**且就是这个程序**。

        Windows 会回收进程号：上次实例退出后，它的 PID 可能被系统分配给
        任意新进程——只查存活会把无关进程误当成 zerolfs，导致永远起不来
        （表现是双击毫无反应，只在日志里留一行「检测到已有实例进程」）。

        以前按「镜像名里带 python 就算」判断，在这台机器上踩得到：任何 py 脚本
        抢到那个 PID 都会让 zerolfs 拒绝启动。现在比对**完整镜像路径**：
        绿色版认 ZerolFS.exe 自己那份，开发时认同一个 python.exe。
        """
        try:
            import ctypes
            k = ctypes.windll.kernel32
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            h = k.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not h:
                return False
            try:
                # 32K：路径超过缓冲区时 QueryFullProcessImageNameW 会直接失败，
                # 那就会被当成「这个进程不是自己」，在同一端口上再起一份
                size = 32768
                buf = ctypes.create_unicode_buffer(size)
                if not k.QueryFullProcessImageNameW(h, 0, buf,
                                                    ctypes.byref(ctypes.c_ulong(size))):
                    return False
                full = (buf.value or "").strip()
                if full:
                    return (os.path.normcase(os.path.abspath(full))
                            == os.path.normcase(os.path.abspath(sys.executable)))
                # 拿不到完整路径（罕见）：退回按镜像名判断，宁可当它在跑也别起第二个，
                # 因为 Windows 的 SO_REUSEADDR 允许两个进程绑同一端口
                name = os.path.basename(full).lower()
                base = Path(sys.executable).name.lower()
                return name == base or (not getattr(sys, "frozen", False)
                                        and name.startswith("python"))
            finally:
                k.CloseHandle(h)
        except Exception:
            return False

    def already_running(self):
        """探测本机是否已有实例在跑（用于重复双击时直接开控制台）。

        必须**绕过系统代理**：装了 Clash/公司代理的机器会把 127.0.0.1 的请求
        也交给代理，代理返回它自己的错误页/缓存页，探测就变成随机结果——
        轻则白等 1 秒，重则误判「已有实例在运行」然后直接退出，服务根本没起。
        """
        url = f"http://127.0.0.1:{self.admin_port}/"
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(url, timeout=1.2) as r:
                if r.headers.get("X-Zerolfs") == "1":
                    return True
                head = r.read(400).decode("utf-8", "replace")
            return "zerolfs" in head.lower()
        except Exception:
            return False

    def _startup_fail(self, msg):
        log(msg)
        _show_error(msg)

    def _stop_server(self, srv, name, timeout=5.0):
        """停一个监听：先叫停 serve_forever 循环，再关掉 socket。

        不能直接 `srv.shutdown()` 无上限地等：Windows 上 select() 偶尔会
        宣告「可读」，而连接在 select 与 accept() 之间被对端重置，accept()
        就卡在那里不返回；此时 serve_forever 回不到循环条件，shutdown()
        会一直等下去。表现很难看——控制台页面已经显示「服务已停止」、
        托盘也点了退出，进程却还活着、公网端口照样开着，再双击 exe
        还会被单实例逻辑挡回去。所以这里的等待必须有上限，超时就硬关端口，
        反正最后一定 os._exit。
        """
        if srv is None:
            return
        t = threading.Thread(target=srv.shutdown, daemon=True)
        t.start()
        t.join(timeout)
        if t.is_alive():
            log(f"{name}监听没有在 {timeout:.0f} 秒内停下来，直接关闭端口")
            # 只有卡住时才硬关：正常路径让 socket 随进程一起消失，
            # 免得 serve_forever 在已关闭的 socket 上抛一条吓人的 traceback
            try:
                srv.server_close()
            except Exception:
                pass

    def shutdown(self):
        log("收到停止指令，正在退出")
        # 看门狗：收尾里任何一步卡住（外部钩子拦着删文件、子进程不退出、甚至是
        # 环境里 os._exit 被替换掉），最多 10 秒后强制退出 —— 宁可收尾不完整，
        # 也不能「点了停止却没反应」。ffmpeg 挂在 Job 上、Natter 有下次启动清理兜底，
        # 所以硬退的代价只是「这次没收拾干净」，总好过端口一直占着。
        def _force_exit():
            try:
                time.sleep(10)
            except Exception:
                pass
            os._exit(0)
        threading.Thread(target=_force_exit, daemon=True).start()
        # 整个收尾过程包在 try/except BaseException 里，最后无论如何都 os._exit：
        # 「停止服务」点了没反应是最难受的故障。实测在别的环境下见过收尾里的
        # unlink（删 pid 文件）被外部钩子打断、抛的不是 Exception 而是 SystemExit，
        # 结果线程就这么死了 —— 页面已经显示「已停止」，端口却还开着。
        try:
            # 先把托盘图标摘掉并等 Windows 真正删除，再退出进程——
            # 否则 os._exit 会硬杀掉还没发出 NIM_DELETE 的托盘线程，
            # 通知区留下一个幽灵图标（鼠标划过才消失）。放最前面：这是唯一
            # 不能靠下次启动自动补救的收尾，得赶在看门狗之前做完。
            try:
                if self._tray is not None:
                    self._tray.visible = False
                    self._tray.stop()
                    time.sleep(0.8)
            except Exception:
                pass
            # 退出前尽量给状态通知服务发一次 offline（失败不影响退出）
            try:
                self.watch_notify.shutdown()
            except Exception:
                pass
            try:
                self.natter.stop()
            except Exception:
                pass
            try:
                with self.hls_lock:
                    sessions = list(self.hls.values())
                for s in sessions:
                    s.stop()
            except Exception:
                pass
            self._stop_server(self._adm, "控制台")
            self._stop_server(self._pub, "公网")
            time.sleep(0.3)
            try:
                PID_PATH.unlink()
            except OSError:
                pass
            try:
                (DATA_DIR / "runtime.json").unlink(missing_ok=True)
            except OSError:
                pass
        except BaseException as exc:
            try:
                log("收尾时被中断（%r），仍然退出进程" % (exc,))
            except Exception:
                pass
        finally:
            os._exit(0)

    def _addr_watcher(self, interval=90):
        """定期重探本机地址：网线后插、IPv6 重新拨号、临时地址轮换都会换地址。

        以前只在启动时探一次，网卡晚就绪时整场都是空的。探测结果为空基本是
        PowerShell 那次抽风（或真的断网），直接跳过，免得把能用的地址清掉。
        """
        while True:
            time.sleep(interval)
            try:
                v6, v6_other, lan, tmp_n = local_addresses()
            except Exception:
                continue
            if not (v6 or v6_other or lan):
                continue
            with self._addr_lock:
                if (v6, v6_other, lan) == (self.v6, self.v6_other, self.lan):
                    continue
                self.v6, self.v6_other, self.lan, self._v6_tmp_n = v6, v6_other, lan, tmp_n
                self.local_ips = set(v6 + v6_other + lan + ["127.0.0.1", "::1"])
            log("网络地址有变化，控制台与之后生成的口令已用新地址："
                + "、".join(v6 + lan))

    def serve(self):
        admin_url = f"http://127.0.0.1:{self.admin_port}/"

        log(f"ZerolFS v{APP_VERSION} 启动")

        if self.already_running():
            log("已有实例在运行，直接打开控制台")
            if not os.environ.get("ZEROLFS_NO_BROWSER"):
                open_console(admin_url)
            return
        # 快速连点双击时两个进程都可能还没绑定端口，HTTP 探测互相看不到；
        # Windows 的 SO_REUSEADDR 会允许第二个进程静默绑上同一端口。
        # pid 文件用「排他创建」当门闩：第一个进程先占住，第二个必然撞锁。
        try:
            if PID_PATH.exists():
                old_pid = int(PID_PATH.read_text(encoding="utf-8").strip())
                if old_pid != os.getpid() and self._pid_alive(old_pid):
                    log(f"检测到已有实例进程（PID {old_pid}），直接退出")
                    if not os.environ.get("ZEROLFS_NO_BROWSER"):
                        open_console(admin_url)
                    return
                # 死进程的残留 pid 文件：清掉重新占位
                PID_PATH.unlink(missing_ok=True)
        except (OSError, ValueError):
            PID_PATH.unlink(missing_ok=True)
        try:
            with open(PID_PATH, "x", encoding="utf-8") as f:
                f.write(str(os.getpid()))
        except FileExistsError:
            # 极小窗口内另一进程刚占住位：让它当主，自己退出
            log("pid 文件已被新实例占用，直接退出")
            return

        # 启动清理：到这里才动手是安全的——上面已经确认本机没有别的实例在跑。
        # 清的是「上次没正常退出」留下的垃圾：
        #   · data\mkv_cache 里残留的转码分片（remux 会按整部片大小写盘）
        #   · 下载文件夹里上传到一半的 .fsup-*.part
        # 放在 App.__init__ 里做的话，重复双击一次就会误删正在使用的那一份。
        try:
            shutil.rmtree(self._hls_workdir(), ignore_errors=True)
        except Exception:
            pass
        self._clean_stale_uploads()

        # 「收到的上传」卡片是本次运行期间的视角：确认自己是新实例后才清零。
        # 具体清零动作放到「两个端口都绑上」之后——否则端口被占提前退出时，
        # 上次的上传记录已经被删掉了，等于白丢。
        PublicHandler.app = self
        AdminHandler.app = self
        AdminHandler.token = self.admin_token

        def _make_ssl_ctx():
            """data/tls/cert.pem + key.pem 都在就开 HTTPS；缺一个就继续走明文。

            证书怎么来：自签先用着（桌面点「继续访问」即可），要干净的
            Let's Encrypt 证书走 DNS-01（见 开发/cert/ 里的脚本）。"""
            crt = TLS_DIR / "cert.pem"
            key = TLS_DIR / "key.pem"
            if not (crt.is_file() and key.is_file()):
                return None
            try:
                ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                ctx.minimum_version = ssl.TLSVersion.TLSv1_2
                try:
                    ctx.set_alpn_protocols(["http/1.1"])   # 没有 h2，别让浏览器误协商
                except NotImplementedError:
                    pass
                ctx.load_cert_chain(str(crt), str(key))
            except (ssl.SSLError, OSError) as exc:
                log("TLS 证书加载失败，本次继续用明文：%s" % exc)
                return None
            log("HTTPS 已启用（同一端口同时接受 http 与 https）")
            return ctx

        class _ExclusiveServer(ThreadingHTTPServer):
            """禁止端口复用：Windows 的 SO_REUSEADDR 会允许两个进程绑同一端口，
            导致“看起来启动成功、请求却被别的程序接走”。"""
            allow_reuse_address = False
            daemon_threads = True
            ssl_ctx = None          # 只有公网口会设；控制台口永远走明文

            def get_request(self):
                sock, addr = self.socket.accept()
                ctx = self.ssl_ctx
                if ctx is None:
                    return sock, addr
                # 同一个端口既收 HTTP 也收 HTTPS：先窥一个字节，
                # 0x16 是 TLS 的 ClientHello（记录层握手），其余按明文处理。
                # 这样 Natter 只映射一个端口，老的 http 链接也照样能用。
                try:
                    sock.settimeout(8)
                    head = sock.recv(1, socket.MSG_PEEK)
                except OSError:
                    head = b""
                finally:
                    try:
                        sock.settimeout(None)
                    except OSError:
                        pass
                if head[:1] != b"\x16":
                    return sock, addr
                try:
                    return ctx.wrap_socket(sock, server_side=True), addr
                except (ssl.SSLError, OSError):
                    # 证书/握手谈崩（扫描器、老客户端）：关掉这一条，
                    # 让 accept 循环继续，别把整个监听带崩
                    try:
                        sock.close()
                    except OSError:
                        pass
                    raise OSError("TLS 握手失败")

            def server_bind(self):
                if os.name == "nt":
                    try:
                        self.socket.setsockopt(
                            socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                    except (AttributeError, OSError):
                        pass
                super().server_bind()

        class PublicServer(_ExclusiveServer):
            address_family = socket.AF_INET6

            def server_bind(self):
                try:
                    self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
                except OSError:
                    pass
                super().server_bind()

        class PublicServerV4(_ExclusiveServer):
            pass

        def _bind(factory, addr, handler):
            """绑定端口；给刚退出的旧实例留一点 TIME_WAIT 释放时间。"""
            last = None
            for attempt in range(6):
                try:
                    srv = factory(addr, handler)
                    # 监听 socket 加个超时：accept() 万一卡住也会自己抛回来，
                    # serve_forever 就能接着检查停止标志（Windows 上 select 与
                    # accept 之间连接被重置时见过这种卡死，见 _stop_server）
                    try:
                        srv.socket.settimeout(1.0)
                    except OSError:
                        pass
                    return srv
                except OSError as exc:
                    last = exc
                    if attempt < 5:
                        time.sleep(0.5)
            raise last

        # ---- 双栈：让 IPv6 也在 Natter 那个端口上监听
        # IPv6 没有 NAT，本机想在哪个端口听都行；IPv4 那边 Natter 的映射本来
        # 就落在这个端口。两边一致，域名里的端口才不用二选一。
        self._mirror_srv = None
        self._mirror_port = 0
        self._mirror_lock = threading.Lock()

        def _mirror(port):
            with self._mirror_lock:
                if port == self._mirror_port:
                    return
                if self._mirror_srv is not None:
                    try:
                        self._mirror_srv.shutdown()
                    except Exception:
                        pass
                    try:
                        self._mirror_srv.server_close()
                    except Exception:
                        pass
                    self._mirror_srv = None
                    self._mirror_port = 0
                    log("双栈已关闭镜像端口")
                if not port:
                    return
                try:
                    srv = _bind(PublicServer, ("::", port), PublicHandler)
                    srv.daemon_threads = True
                    srv.ssl_ctx = self._ssl_ctx
                    threading.Thread(target=_serve_quiet, args=(srv,), daemon=True).start()
                except OSError as exc:
                    log(f"双栈端口 {port} 打不开：{exc}")
                    return
                self._mirror_srv = srv
                self._mirror_port = port
                log(f"双栈已同步：IPv6 也在 {port} 端口（与 ZerolSTUN 一致）")

        self._mirror = _mirror

        def _cur_outer_port():
            o = self.natter.outer_url()
            if not o:
                return 0
            try:
                return urlsplit(o).port or 0
            except ValueError:
                return 0

        self._cur_outer_port = _cur_outer_port

        self._ssl_ctx = _make_ssl_ctx()
        self._pub = None
        try:
            self._pub = _bind(PublicServer, ("::", self.port), PublicHandler)
            self._pub.ssl_ctx = self._ssl_ctx
        except OSError as exc:
            # 这台机器可能没有 IPv6 栈：回退纯 IPv4 监听，控制台照常可用
            log(f"IPv6 双栈监听失败（{exc}），尝试仅 IPv4……")
            try:
                self._pub = _bind(PublicServerV4, ("0.0.0.0", self.port), PublicHandler)
                self._pub.ssl_ctx = self._ssl_ctx
                log("已以仅 IPv4 模式监听（分享链接里的 IPv6 地址不可用）")
            except OSError as exc2:
                self._startup_fail(
                    f"公网端口 {self.port} 无法监听：{exc2}\n\n"
                    f"多半是被别的程序占用了。可以在命令行执行：\n"
                    f"  netstat -ano | findstr :{self.port}\n"
                    f"找到占用进程并结束它，或修改 config.json 的 port 后重启。")
                PID_PATH.unlink(missing_ok=True)
                return

        try:
            self._adm = _bind(_ExclusiveServer, ("127.0.0.1", self.admin_port),
                              AdminHandler)
        except OSError as exc:
            self._startup_fail(
                f"控制台端口 {self.admin_port} 无法监听：{exc}\n\n"
                f"多半是被别的程序占用了，或上一次的 ZerolFS 还没退干净。"
                f"可以修改 config.json 的 admin_port 后重启。")
            self._pub.server_close()
            PID_PATH.unlink(missing_ok=True)
            return
        self._adm.daemon_threads = True

        # 上传记录保留历史（最近 200 条），不再每次启动清空

        try:
            PID_PATH.write_text(str(os.getpid()), encoding="utf-8")
        except OSError:
            pass

        # 把实际端口写给 run.bat / stop.bat 用：以前两个 bat 里把 8791 写死，
        # 改了 config.json 的 admin_port 就会「服务明明起来了，bat 却报启动失败」。
        try:
            (DATA_DIR / "runtime.json").write_text(
                json.dumps({"pid": os.getpid(), "port": self.port,
                            "admin_port": self.admin_port}, ensure_ascii=False),
                encoding="utf-8")
        except OSError:
            pass

        def _serve_quiet(srv):
            """serve_forever 的哑版：端口是被 _stop_server 硬关的时候，
            循环里的 accept/select 会抛 OSError；那是我们自己关的，
            不该在日志里留一条「未捕获异常」把人吓一跳。"""
            try:
                srv.serve_forever()
            except Exception:
                pass

        threading.Thread(target=_serve_quiet, args=(self._adm,), daemon=True).start()
        threading.Thread(target=_serve_quiet, args=(self._pub,), daemon=True).start()
        threading.Thread(target=self._addr_watcher, daemon=True).start()

        # 公网映射：受控制台「自启」开关控制（默认开）。
        # 延迟几秒等端口监听就绪；失败只记日志，不影响本地访问。
        if as_bool((self.cfg.get("natter") or {}).get("autostart"), True):
            def _auto_natter():
                time.sleep(4)
                try:
                    ok, msg = self.natter.start()
                    log(f"ZerolSTUN 自动启动：{'成功' if ok else '失败（' + str(msg) + '）'}")
                except Exception as exc:
                    log(f"ZerolSTUN 自动启动出错：{exc}")
            threading.Thread(target=_auto_natter, daemon=True).start()
        # 双栈开关：开着才接管 Natter 的端口变化
        if as_bool(self.cfg.get("dual_stack"), True):
            self.natter.on_outer = _mirror
            p0 = _cur_outer_port()
            if p0:
                threading.Thread(target=lambda: _mirror(p0), daemon=True).start()
        # 动态 IP：把域名 A 记录跟着走（没配 data\dns.json 就静默不启）
        try:
            self.ddns = Ddns(self)
            self.ddns.start()
        except Exception as exc:
            self.ddns = None
            log("DDNS 启动失败：%s" % exc)

        # 在线播放：空闲会话清理线程（残留分片在上面那处启动清理已删过）
        threading.Thread(target=self._hls_janitor, daemon=True).start()

        log("=" * 50)
        log(f"{self.cfg.get('site_title') or '文件站'} 已启动")
        log(f"分享目录 {self.root}")
        for b in self.bases():
            log(f"访问地址 {b}" + (f"?k={quote(self.session_code)}" if self.session_code else ""))
        log(f"控制台 {admin_url}")
        if self.open_access:
            log("注意：open_access 已开启，任何拿到地址的人都能访问")
        log("=" * 50)

        if not os.environ.get("ZEROLFS_NO_BROWSER"):
            open_console(admin_url)

        if not self._run_tray(admin_url):
            # 没有托盘就退化成后台常驻，用 stop.bat 停止
            try:
                while True:
                    time.sleep(3600)
            except KeyboardInterrupt:
                pass
        try:
            self.natter.stop()
        except Exception:
            pass
        try:
            PID_PATH.unlink()
        except OSError:
            pass
        try:
            (DATA_DIR / "runtime.json").unlink(missing_ok=True)
        except OSError:
            pass

    # -- 托盘
    def _run_tray(self, admin_url):
        if os.environ.get("ZEROLFS_NO_TRAY"):
            return False
        try:
            import pystray
            from PIL import Image, ImageDraw
        except Exception as exc:
            log(f"托盘不可用（{exc}），服务继续在后台运行，可在任务管理器结束 ZerolFS-server.exe")
            return False

        img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.rounded_rectangle([3, 3, 61, 61], radius=15, fill=(37, 99, 235, 255))
        d.rounded_rectangle([19, 13, 45, 38], radius=4, outline=(255, 255, 255, 255), width=3)
        d.line([(32, 24), (32, 43)], fill=(255, 255, 255, 255), width=4)
        d.polygon([(24, 37), (40, 37), (32, 49)], fill=(255, 255, 255, 255))

        last_open = {"t": 0.0}

        def open_console_action(icon=None, item=None):
            # pystray 在 Windows 上是「左键单击即激活」，双击会触发两次，这里去重
            now = time.time()
            if now - last_open["t"] < 2.0:
                return
            last_open["t"] = now
            open_console(admin_url)

        def open_folder(icon=None, item=None):
            try:
                if os.name == "nt":
                    os.startfile(str(self.root))
                else:
                    subprocess.Popen(["xdg-open", str(self.root)])
            except Exception:
                pass

        def quit_app(icon=None, item=None):
            try:
                icon.visible = False
                icon.stop()
            except Exception:
                pass
            self.shutdown()

        n_files = len(iter_files(self.root, 2))
        menu = pystray.Menu(
            pystray.MenuItem("打开控制台", open_console_action, default=True),
            pystray.MenuItem("打开分享目录", open_folder),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("退出（停止服务）", quit_app),
        )
        icon = pystray.Icon(
            "ZerolFS", img,
            f"ZerolFS v{APP_VERSION} · 运行中 · {n_files} 个文件",
            menu,
        )
        self._tray = icon        # 供 notify() 发上传通知
        log("托盘图标已就绪（右键可退出）")
        icon.run()
        return True


class StartupError(RuntimeError):
    """启动阶段可预期的失败：由 main() 统一写日志 + 中文提示框。"""


# -- 预转码缓存 -------------------------------------------------------------
# 把整片「提前」按一起看的参数转好，播放时直接命中，不用再等 ffmpeg 从头转。
# 落点：**和 share 同级的 precache\**，按「视频文件名 / 音轨_字幕」两级分开——
# 打开目录就能看出哪些片已经转好，不用记一堆哈希。不放 data\ 里（那是运行数据，
# 混几 GB 视频既不好找也不好清），也不能放 mkv_cache（每次启动整体清空）。


def _precache_root():
    return APP_DIR / "precache"


CODEC_PRETTY = {"h264": "H.264", "hevc": "HEVC", "av1": "AV1", "vp9": "VP9",
                "vp8": "VP8", "mpeg4": "MPEG-4", "mpeg2video": "MPEG-2"}


def pretty_codec(name):
    """ffprobe 的 codec_name → 面板上给人看的写法（未知的原样大写）。"""
    n = (name or "").lower()
    return CODEC_PRETTY.get(n, n.upper())


def _layout_text(layout, channels=0):
    """channel_layout → 面板上的「5.1 / 2.0 / 1.0」；没有布局就按声道数推。"""
    lay = (layout or "").lower()
    ch = lay.split("(")[0].strip() if lay else ""
    if ch == "stereo":
        return "2.0"
    if ch == "mono":
        return "1.0"
    if ch:
        return ch
    try:
        n = int(channels or 0)
    except (TypeError, ValueError):
        n = 0
    return {1: "1.0", 2: "2.0", 6: "5.1", 8: "7.1"}.get(n, str(n) if n else "")


def _m3u8_duration(path):
    """把 m3u8 里所有 #EXTINF 加起来当时长（秒）。

    源文件被搬走以后，「这部片多长」只剩这份播放列表能回答——meta.json 里
    早期版本没存 duration，房间进度条和「视频信息」就都是 0。
    """
    total = 0.0
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if line.startswith("#EXTINF:"):
                    try:
                        total += float(line[8:].split(",", 1)[0])
                    except ValueError:
                        continue
    except OSError:
        return 0.0
    return total


def _safe_tag(tag):
    """目录名里的一段可读标签：去掉 Windows 不允许的字符，限 6 字。"""
    tag = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", str(tag or "")).strip(" .")
    return tag[:6]


def _sub_short(track):
    """一条字幕轨 → 人看得懂的短标签（简体/繁体/中文…）。

    `s3` 这种纯序号，除了数流没人能一眼看出是哪条字幕；带上简繁/语言就直观了。
    优先看标题里的「简/繁」，其次按语言代码映射，都没有就返回 None（不加后缀）。
    """
    if not track:
        return None
    title = str(track.get("title") or "")
    lang = str(track.get("lang") or "").lower()
    t = title.lower()
    if "简" in title or "chs" in t or "sc" in t or "simple" in t:
        return "简体"
    if "繁" in title or "cht" in t or "tc" in t or "trad" in t:
        return "繁体"
    return {"chi": "中文", "zho": "中文", "chs": "简体", "cht": "繁体",
            "eng": "英文", "en": "英文", "jpn": "日文", "ja": "日文",
            "kor": "韩文", "ko": "韩文"}.get(lang)


def _track_ordinal(tracks, kind, index):
    """这条轨在同类列表里排第几（从 1 开始），找不到返回 None。

    目录名用「第几条」而不是 ffmpeg 的全局流号：下拉里「公映国配中字」就是第 1
    条字幕，叫 s1 才和人的直觉对得上；叫 s3 还得数流才知道是什么。
    负数（-1 = 不要字幕）原样传下去。
    """
    if index is None:
        return None
    try:
        want = int(index)
    except (TypeError, ValueError):
        return None
    if want < 0:
        return -1
    for i, t in enumerate((tracks or {}).get(kind) or []):
        if int(t.get("index", -1)) == want:
            return i + 1
    return None


def _precache_sel(a_ord=None, s_ord=None):
    """把「第几条音轨 / 第几条字幕」编码成目录名的一段：a1_s1 / aauto_sauto。

    三态必须分清：None 或 0 = 按默认（第一条音轨 / 自动挑字幕）、-1 = 明确不要字幕、
    正数 = 第几条。混成同一个值会让「没选」和「不要字幕」命中同一份缓存。
    """
    a = "auto" if a_ord in (None, 0) else str(int(a_ord))
    if s_ord is None or int(s_ord) == 0:
        s = "auto"
    elif int(s_ord) < 0:
        s = "none"
    else:
        s = str(int(s_ord))
    return "a%s_s%s" % (a, s)


def _precache_stem(src):
    """一级目录名：视频文件名（去掉扩展名）。

    用文件名而不是哈希，是为了让人打开 precache 目录就能看出是哪部片；
    Windows 不允许的字符换成下划线，长度截到 80（再长 ffmpeg 也写不进去）。
    """
    stem = Path(src).stem or "video"
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", stem).strip(" .")
    return (stem or "video")[:80]


def _precache_sub_tag(tracks, sub_index):
    """从轨道清单里取出「选中的这条字幕」的可读标签（简体/繁体/中文），没有就 None。"""
    if sub_index is None:
        return None
    try:
        want = int(sub_index)
    except (TypeError, ValueError):
        return None
    if want < 0:
        return None
    for t in (tracks or {}).get("subs") or []:
        if int(t.get("index", -1)) == want:
            return _sub_short(t)
    return None


def _precache_dir(src, audio_index=None, sub_index=None, tracks=None):
    """这份配置的落点：precache\\<视频文件名>\\<音轨_字幕>\\

    同名不同片（两个文件夹里都有 movie.mkv）不能互相覆盖：第一个占住纯文件名，
    第二个退到「文件名~路径指纹」。判断依据是 meta.json 里记的完整路径，
    不是「目录存在就算」——转码中断留下的 .part 残留不该占住名字。
    """
    root = _precache_root()
    if tracks:
        a_ord = _track_ordinal(tracks, "audio", audio_index)
        s_ord = _track_ordinal(tracks, "subs", sub_index)
        # 指定的轨不在这部片里（整季里混了不同版本）→ 当「默认」处理，
        # 和播放时的退回逻辑保持一致，否则会算到一个永远不会用到的目录
        if audio_index is not None and a_ord is None:
            a_ord = 0
        if sub_index is not None and s_ord is None:
            s_ord = 0
    else:
        # 拿不到轨道清单：退回按全局流号编号，至少目录名是确定的
        a_ord, s_ord = audio_index, sub_index
    sel = _precache_sel(a_ord, s_ord)
    try:
        want = str(Path(src).resolve())
    except OSError:
        want = str(src)
    stem = _precache_stem(src)
    short = hashlib.sha1(want.encode("utf-8", "replace")).hexdigest()[:6]

    def _taken_by_other(base):
        """这个文件名目录是不是已经被**别的片**占着。

        注意是「别的片」不是「别的路径」：同一份文件被改名、或者用户手动把
        缓存目录改成新文件名，src 会不一样但内容一模一样，这种不算占用
        （否则会另开一个 ~hash 目录，白白多转一份）。
        """
        try:
            st = Path(src).stat()
        except OSError:
            st = None
        try:
            for e in base.iterdir():
                if not e.is_dir() or e.name.endswith(".part"):
                    continue
                m = _precache_meta(e)
                if not m.get("src") or m["src"] == want:
                    continue
                if (st is not None and m.get("size") == st.st_size
                        and m.get("mtime_ns") == st.st_mtime_ns):
                    continue            # 内容一致：同一份文件换了名字
                return True
        except OSError:
            pass
        return False

    for name in (stem, "%s~%s" % (stem, short)):
        base = root / name
        if _precache_meta(base / sel).get("src") == want:
            return base / sel          # 这份就是它
        if not base.exists() or not _taken_by_other(base):
            return base / sel          # 空目录 / 只有自己的残留，可以复用
    return root / ("%s~%s" % (stem, short)) / sel


def _write_meta(d, obj):
    """原子写 meta.json：先写同名 .tmp 再 os.replace。

    这份元数据在「读」路径上也会因为源改名而被回写（说话的是查询请求），
    直接 write_text 一旦并发/断电就会留下半截 JSON；`done` 读不出来，
    整部片会被判成「没转完」而从头重转。
    """
    p = Path(d) / "meta.json"
    tmp = p.with_name("meta.json.tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def _precache_meta(d):
    try:
        return json.loads((Path(d) / "meta.json").read_text(encoding="utf-8"))
    except Exception:
        return {}


def _precache_ready_dirs():
    """扫一遍「已经转完整」的缓存目录：返回 [(目录, meta)]。

    给控制台「一起看」下拉用：源文件改名/移走以后，缓存本身还是完整的，
    应该仍然能选中播放，而不是因为找不到源就整份作废。
    只收 done 且 index.m3u8 还在的；`.part`（半截）和空目录跳过。
    """
    root = _precache_root()
    out = []
    if not root.is_dir():
        return out
    try:
        films = sorted([e for e in os.scandir(root) if e.is_dir()],
                       key=lambda e: e.name)
    except OSError:
        return out
    for film in films:
        if film.name.endswith(".part"):
            continue
        try:
            subs = sorted([e for e in os.scandir(film.path) if e.is_dir()],
                          key=lambda e: e.name)
        except OSError:
            continue
        for e in subs:
            if e.name.endswith(".part"):
                continue
            m = _precache_meta(e.path)
            if not m.get("done"):
                continue
            if not (Path(e.path) / "index.m3u8").is_file():
                continue
            out.append((Path(e.path), m))
    return out


def _precache_adopt(src, audio_index=None, sub_index=None, tracks=None):
    """源文件改名/移动后，把「内容一模一样、但源路径已失效」的那份缓存接管过来。

    NTFS 的 rename 不改 mtime，所以同一份文件换个名字后 size + mtime_ns 必然
    完全一致；再要求「旧路径已经不存在」，就不会把另一个还在用的文件的缓存抢走
    （复制出来的副本 mtime 也会保留，但那时原文件还在，被这条挡住了）。

    接管 = 把缓存目录改到新文件名下 + 把 meta 里的 src 改成新路径。
    返回接管后的目录；没有可接管的返回 None。
    """
    try:
        st = Path(src).stat()
        want = str(Path(src).resolve())
    except OSError:
        return None
    sel = _precache_sel(audio_index, sub_index)
    target = _precache_dir(src, audio_index, sub_index, tracks)
    if target.exists():
        return None
    for d, m in _precache_ready_dirs():
        if d.name != sel or m.get("src") == want:
            continue
        if m.get("size") != st.st_size:
            continue
        if m.get("mtime_ns") != st.st_mtime_ns:
            continue
        old_src = str(m.get("src") or "")
        try:
            if old_src and Path(old_src).is_file():
                continue        # 原文件还在：那是复制出来的另一份，别抢
        except OSError:
            pass
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            d.rename(target)
            # 旧的文件名目录如果空了就删掉，不留空壳
            try:
                d.parent.rmdir()
            except OSError:
                pass
        except OSError:
            return None
        # meta 里的 src 必须跟着改，否则下次校验还是「路径对不上」
        try:
            m2 = dict(m)
            m2["src"] = want
            _write_meta(target, m2)
        except OSError:
            pass
        log("源文件改名后接管缓存：%s → %s" % (d.parent.name, target.parent.name))
        return target
    return None


def _precache_alt_for(src, audio_index=None, sub_index=None):
    """这个文件有没有「别的音轨/字幕配置」的有效缓存。

    场景：用户缓存时选了「国配 + 简体」，之后在面板里没动选择（默认 = 自动），
    按当前配置去查当然找不到 —— 但这部片**确实缓存过**，界面不该说「未缓存」。
    返回那份缓存的配置和目录，没有就 None。

    只认内容指纹对得上的（源没被换过），返回的 ai/si 是缓存当时的取值。
    """
    try:
        st = Path(src).stat()
        want = str(Path(src).resolve())
    except OSError:
        return None
    for d, m in _precache_ready_dirs():
        if m.get("size") != st.st_size or m.get("mtime_ns") != st.st_mtime_ns:
            continue
        if m.get("src") and m["src"] != want:
            # 路径不同但指纹一致 = 同一份内容换了名字，可以用
            pass
        a = m.get("audio_index")
        s = m.get("sub_index")
        a = None if a in (None, -1) else a
        s = None if s in (None, -1) else s
        if a == audio_index and s == sub_index:
            continue        # 就是当前这份，不用当「另一种配置」报
        # 源文件改名/挪位置的话，顺手把 meta 里的路径更新掉，
        # 否则列表和提示会一直说「源不在了」
        try:
            if m.get("src") != want:
                _m2 = dict(m)
                _m2["src"] = want
                _write_meta(d, _m2)
                log("缓存对应的源文件已更新：%s" % Path(want).name)
        except OSError:
            pass
        a_ord, s_ord = _sel_ordinals(d.name)
        return {"hit_audio": a, "hit_sub": s,
                "audio_label": m.get("audio_label") or "",
                "sub_label": m.get("sub_label") or "",
                "a_ord": a_ord, "s_ord": s_ord,
                "dir": str(d)}
    return None


def _sel_ordinals(name):
    """从缓存目录名（a1_s1 / aauto_s2 / a2_snone）里读出「第几条音轨/字幕」。

    控制台提示要用「音轨第一条 + 字幕第一条」这种说法——比「日语 + 第 3 条」
    （那个 3 是 ffmpeg 流号）直观得多。
    """
    m = re.match(r"a(auto|\d+)_s(auto|none|\d+)", str(name or ""))
    if not m:
        return "", ""
    return m.group(1), m.group(2)


def _precache_find_sel(src, audio_index=None, sub_index=None):
    """按 meta 里记的选择找缓存，不管目录叫什么名字。

    目录命名前后改过两次（a1_s3 → a1_s3-简体 → a1_s1），靠名字兼容会越写越乱；
    直接读 meta 里的 audio_index/sub_index 最稳，任何历史命名都能认出来。
    返回 (目录, meta)，没有返回 (None, None)。
    """
    want_ai = -1 if audio_index is None else int(audio_index)
    want_si = -1 if sub_index is None else int(sub_index)
    try:
        st = Path(src).stat()
    except OSError:
        return None, None
    for d, m in _precache_ready_dirs():
        if m.get("size") != st.st_size or m.get("mtime_ns") != st.st_mtime_ns:
            continue
        if int(m.get("audio_index", -1)) != want_ai:
            continue
        if int(m.get("sub_index", -1)) != want_si:
            continue
        return d, m
    return None, None


def _precache_lookup(src, audio_index=None, sub_index=None, tracks=None):
    """已转好且完整的预转码目录，没有就返回 None。

    完整性看 meta.json 的 done：转码中途被杀时 index.m3u8 里已经有内容了，
    按「文件非空」判会把半截片子当成完整缓存 —— 播到断点就永远卡住。

    **还要比对源文件本身**：目录是按文件名定位的，用户把同名文件重新压制
    （同路径、新内容）后，目录名不变。只认路径就会拿旧缓存去播新片，
    画面是上一版的内容，这种错极难察觉。所以 size + mtime 必须一致。
    """
    d = _precache_dir(src, audio_index, sub_index, tracks)
    m = _precache_meta(d)
    if not m.get("done"):
        # 目录命名变过（a1_s3 → a1_s1）：按 meta 里的选择再找一遍，找到就改名升级
        d2, m2 = _precache_find_sel(src, audio_index, sub_index)
        if d2 is not None:
            # 直接用找到的那份，**不改名**：用户会自己整理目录（比如换成中文片名），
            # 程序再改名回去等于把他的整理工作覆盖掉
            d, m = d2, m2
    if not m.get("done"):
        # 可能是刚改了文件名：内容完全一致、旧路径已失效的缓存可以直接接管
        d2 = _precache_adopt(src, audio_index, sub_index, tracks)
        if d2 is None:
            return None
        d = d2
        m = _precache_meta(d)
        if not m.get("done"):
            return None
    try:
        st = Path(src).stat()
    except OSError:
        return None
    # 命中判据是「内容指纹」而不是路径：大小 + 纳秒级 mtime 都对得上，就认它是
    # 同一份内容。这样改名、移动、甚至手动把缓存目录改名去对上新文件名，都算命中；
    # 而源被重新压制（大小或时间变了）则一定失效——这才是真正要防的。
    if m.get("size") not in (None, st.st_size):
        return None
    if m.get("mtime_ns") not in (None, st.st_mtime_ns):
        return None
    if m.get("mtime_ns") is None and m.get("mtime") not in (None, int(st.st_mtime)):
        return None
    if not (d / "index.m3u8").is_file():
        return None
    # 源文件改名/挪位置后，把 meta 里记的路径跟着更新：
    # 否则列表和提示会一直说「源不在了」，每次都要靠指纹兜底
    try:
        want = str(Path(src).resolve())
        if m.get("src") != want:
            _m2 = dict(m)
            _m2["src"] = want
            _write_meta(d, _m2)
            log("缓存对应的源文件已更新：%s" % Path(want).name)
    except OSError:
        pass
    return d


def precache_build(ffmpeg, src, room=True, force=False, say=None,
                   audio_index=None, sub_index=None,
                   handle=None, should_stop=None, on_progress=None):
    """按「一起看」的参数把整片转成 HLS，落到 data\\precache\\<key>\\。

    产物与会话目录同构（init.mp4 + seg*.m4s + index.m3u8），另外多一份
    sub.vtt（源带文本字幕时）和 meta.json，所以 start_hls 命中后可以把
    会话目录直接指过去，不用再起 ffmpeg、也不用重扫一遍抽字幕。

    audio_index / sub_index 与 start_hls 同义（None=默认、-1=不要字幕），
    两者都进 key 和 meta：一份缓存只对应一种音轨/字幕组合。

    handle / should_stop / on_progress 是给控制台「取消」和进度条用的：
    handle 是调用方的 dict，进程启动后塞进 handle["proc"]，外部可以 terminate；
    should_stop 每半秒问一次要不要停；on_progress 每次都收到结构化进度
    （pct / sec / bytes / speed / eta），前端画进度条用。

    先全部写进 <key>.part，成功后原子改名：中途断电或 Ctrl+C 不会留下一个
    「看起来完整」的半截缓存。

    返回 (目录 或 None, 说明文字)。
    """
    say = say or (lambda s="": None)
    src = Path(src).resolve()
    if not src.is_file():
        return None, "找不到文件：%s" % src

    # 先探测、先把选择校验干净，再决定落到哪个目录：目录名要如实反映
    # 「转的是哪条音轨/字幕」。拿原始参数直接命名，会出现 a1_s99 这种
    # 文件里根本不存在的组合——占着磁盘、meta 还写着「第 99 条」。
    shim = object.__new__(App)
    shim._ffmpeg = str(ffmpeg)
    shim._probe_lock = threading.Lock()
    shim._probe_cache = {}
    tracks = App._probe_tracks(shim, src) or {}
    if audio_index is not None:
        if not any(int(t.get("index", -1)) == int(audio_index)
                   for t in (tracks.get("audio") or [])):
            say("指定的音轨 #%s 不存在，改用默认音轨" % audio_index)
            audio_index = None
    if sub_index is not None:
        try:
            _w = int(sub_index)
        except (TypeError, ValueError):
            _w = -1
        if _w >= 0 and not any(int(t.get("index", -1)) == _w and t.get("text")
                               for t in (tracks.get("subs") or [])):
            say("指定的字幕 #%s 不存在或不是文本轨，改用自动" % sub_index)
            sub_index = None

    dst = _precache_dir(src, audio_index, sub_index, tracks)
    if not force and _precache_lookup(src, audio_index, sub_index, tracks) is not None:
        return dst, "已经转好过，直接复用（要重转加 --force）"

    # 用播放时同一套 probe（含「选中音轨覆盖第一条参数」的逻辑），
    # 否则选了国配仍按日语那条算码率，转出来的目标码率是错的
    probe = App._probe_for_audio(shim, src, audio_index)
    if not probe:
        return None, "ffprobe 读不出这个文件，无法确定音轨/字幕参数"
    _audio_sel = None
    for _t in tracks.get("audio") or []:
        if audio_index is not None and int(_t.get("index", -1)) == int(audio_index):
            _audio_sel = _t
            break

    # 先写在同级的 .part 目录，成功后再改名：中途断电/Ctrl+C 不会留下
    # 一个「看起来完整」的半截缓存
    tmp = dst.parent / (dst.name + ".part")
    shutil.rmtree(tmp, ignore_errors=True)
    try:
        tmp.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return None, "建不了缓存目录 %s：%s" % (tmp, exc)

    # 复用播放时的同一条命令构造，参数不会跟线上一旦漂移（分片时长、hvc1 标记、
    # 音频码率策略、声道/采样率取小，全在一处）
    cmd = App._build_ffmpeg_cmd(shim, src, tmp, probe, room=bool(room), start=0.0,
                                audio_index=audio_index)
    # -progress pipe:1：每 0.5 秒往 stdout 吐一行 out_time_us/total_size/speed，
    # 这是唯一能拿到「真实转码进度」的口径（扫分片目录只能算到几 MB 粗粒度，
    # 而且大文件上 os.scandir 本身也不便宜）。
    cmd = [cmd[0], "-progress", "pipe:1", "-nostats"] + cmd[1:]
    _a_label = ("第一条音轨" if _audio_sel is None else
                "%s%s" % (_audio_sel.get("title") or _audio_sel.get("lang") or "音轨",
                          "（%s %d声道）" % ((_audio_sel.get("codec") or "").upper(),
                                             _audio_sel.get("channels") or 0)))
    if sub_index is None:
        _s_label = ("第 %s 条（文本）" % probe.get("sub_index")) if probe.get("sub_text") else "无文本字幕"
    elif int(sub_index) < 0:
        _s_label = "不加载"
    else:
        # 用字幕自己的标题（「公映国配中字」），比「第 3 条」有用得多——
        # 这个标签会出现在控制台的「已缓存（用的是…）」提示里
        _st = None
        for _t in tracks.get("subs") or []:
            if int(_t.get("index", -1)) == int(sub_index):
                _st = _t
                break
        _s_label = ((_st or {}).get("title") or "").strip() \
            or ("第 %s 条" % int(sub_index))
    say("开始转码（分片目标 %d 秒）→ %s" % (2 if room else 4, dst))
    say("  源：%s  %.2f GB" % (src.name, src.stat().st_size / 1024 ** 3))
    say("  音轨：%s → %s" % (_a_label,
                           "直接复制" if (probe.get("acodec") or "").lower() in ("aac", "mp3", "")
                           else "AAC %s" % audio_target_bitrate(probe)))
    say("  字幕：%s" % _s_label)

    t0 = time.time()
    err_tail = collections.deque(maxlen=30)
    dur = 0.0
    try:
        dur = float(probe.get("duration") or 0.0)
    except (TypeError, ValueError):
        dur = 0.0
    # 真实进度：ffmpeg 的 -progress 输出（out_time_us 是微秒）
    prog = {"sec": 0.0, "bytes": 0, "speed": ""}
    try:
        # cwd 必须设成输出目录：`-hls_fmp4_init_filename init.mp4` 是相对名，
        # ffmpeg 按进程当前目录解析（播放路径也是这么做的，见 HlsSession.start），
        # 不设的话 init.mp4 会落到「双击时的目录」里 —— 会话目录缺 init 段，
        # fMP4 分片没有 moov，浏览器一帧都解不出来。
        proc = subprocess.Popen(
            cmd, cwd=str(tmp), stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            encoding="utf-8", errors="replace",
            creationflags=CREATE_NO_WINDOW)
    except OSError as exc:
        return None, "启动 ffmpeg 失败：%s" % exc

    def _drain():
        try:
            for line in proc.stderr:
                line = line.rstrip()
                if line:
                    err_tail.append(line)
        except Exception:
            pass

    threading.Thread(target=_drain, daemon=True).start()

    def _read_progress():
        """解析 -progress 的输出，更新共享的 prog 字典。"""
        try:
            for line in proc.stdout:
                line = (line or "").strip()
                if not line or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                v = v.strip()
                try:
                    if k == "out_time_us":
                        prog["sec"] = max(0.0, int(v) / 1e6)
                    elif k == "total_size":
                        prog["bytes"] = int(v)
                    elif k == "speed":
                        prog["speed"] = v
                except (TypeError, ValueError):
                    pass
        except Exception:
            pass

    threading.Thread(target=_read_progress, daemon=True).start()
    if handle is not None:
        handle["proc"] = proc        # 给控制台的「取消」用

    last_report = 0.0
    last_say = 0.0
    last_scan = 0.0
    cancelled = False
    while proc.poll() is None:
        if should_stop is not None and should_stop():
            cancelled = True
            try:
                proc.terminate()
            except Exception:
                pass
            break
        time.sleep(0.5)
        now = time.time()
        # HLS 模式下 ffmpeg 的 total_size 报不出来（输出是几百个分片，
        # 不是单一文件），自己扫一眼目录更靠谱；1 秒一次，代价很小
        if now - last_scan >= 1.0:
            last_scan = now
            _cnt = _tot = 0
            try:
                for e in os.scandir(tmp):
                    if e.name.endswith(".m4s"):
                        try:
                            _tot += e.stat().st_size
                            _cnt += 1
                        except OSError:
                            pass
            except OSError:
                pass
            prog["bytes"] = _tot
            prog["segs"] = _cnt
        if now - last_report < 0.5:
            continue
        last_report = now
        el = now - t0
        sec = prog["sec"]
        # 百分比优先用 ffmpeg 的 out_time（真实媒体位置），拿不到才退回字节估算
        if dur > 0 and sec > 0:
            pct = min(99.0, sec / dur * 100.0)
        else:
            pct = 0.0
        rate = (prog["bytes"] / 1024 ** 2 / el) if el > 0 else 0.0
        eta = ((dur - sec) / (sec / el)) if (sec > 0 and dur > sec and el > 0) else 0.0
        info = {"pct": pct, "sec": sec, "dur": dur,
                "bytes": prog["bytes"], "segs": prog.get("segs", 0),
                "speed": prog["speed"], "mbps": rate,
                "elapsed": el, "eta": eta}
        if on_progress is not None:
            try:
                on_progress(info)
            except Exception:
                pass
        elif now - last_say >= 10:
            # 命令行模式（没有进度回调）：保留一行文字汇报
            last_say = now
            say("  %5.1f%%  %6.2f GB  %d 片  %.0f 秒  %.1f MB/s%s"
                % (pct, prog["bytes"] / 1024 ** 3, prog.get("segs", 0), el, rate,
                   ("  剩余约 %.0f 秒" % eta) if eta > 0 else ""))
    if cancelled:
        try:
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        shutil.rmtree(tmp, ignore_errors=True)
        # 父目录（以片名命名）如果空了就顺手删掉，取消后不留空文件夹；
        # 里面还有别的音轨/字幕的缓存时 rmdir 会失败，忽略即可
        try:
            dst.parent.rmdir()
        except OSError:
            pass
        return None, "已取消"
    rc = proc.wait()
    if rc != 0:
        tail = "\n".join(list(err_tail)[-6:])
        shutil.rmtree(tmp, ignore_errors=True)
        return None, "ffmpeg 转码失败（退出码 %s）%s" % (rc, ("\n" + tail) if tail else "")

    # 字幕：源有文本轨就抽一份全新的 VTT 放进缓存目录。会话目录就是这里，
    # _serve_hls 找 sub.vtt 会直接命中，不用再回落到 _subs（那份随启动清空）。
    # 时间戳要跟转码一致地后移 has_b_frames/fps：-c:v copy 进 fMP4 时视频
    # 时间轴前移了 B 帧重排的 composition delay，字幕不动就会提前出现、对不上嘴型。
    sub_note = "无文本字幕"
    # 和控制台选的一致：None=自动挑、-1=不要、具体 index=那条（并校验是文本轨）
    if sub_index is None:
        _si = (probe or {}).get("sub_index")
        _si_text = bool((probe or {}).get("sub_text"))
    elif int(sub_index) < 0:
        _si, _si_text = None, False
        sub_note = "不加载（按配置）"
    else:
        _si = int(sub_index)
        _si_text = any(int(t.get("index", -1)) == _si and t.get("text")
                       for t in (tracks.get("subs") or []))
    if _si is not None and _si_text:
        say("抽字幕（要扫完整个源文件，大文件十几秒）…")
        scmd = [str(ffmpeg), "-nostdin", "-y", "-loglevel", "error",
                "-i", str(src), "-map", "0:%d" % _si, "-c:s", "webvtt"]
        try:
            _fps = float(probe.get("fps") or 0.0)
            _hbf = int(probe.get("has_b_frames") or 0)
        except (TypeError, ValueError):
            _fps = _hbf = 0
        if _fps > 0 and _hbf > 0:
            scmd += ["-output_ts_offset", "%.3f" % (_hbf / _fps)]
        scmd += [str(tmp / "sub.vtt")]
        try:
            r = subprocess.run(scmd, capture_output=True, text=True,
                               encoding="utf-8", errors="replace",
                               creationflags=CREATE_NO_WINDOW)
        except OSError:
            r = None
        p = tmp / "sub.vtt"
        if r is not None and r.returncode == 0 and p.is_file() and p.stat().st_size > 0:
            _n = p.stat().st_size
            sub_note = ("sub.vtt %.0f KB" % (_n / 1024.0)) if _n >= 1024 \
                else ("sub.vtt %d 字节" % _n)
        else:
            sub_note = "抽取失败（不影响画面与声音）"

    segs = []
    total = 0
    for e in os.scandir(tmp):
        if e.name.endswith(".m4s"):
            segs.append(e.name)
            try:
                total += e.stat().st_size
            except OSError:
                pass
    meta = {
        "done": True,
        "src": str(src),
        "size": src.stat().st_size,
        "mtime": int(src.stat().st_mtime),
        # 纳秒级 mtime：秒级精度下「同一秒内替换文件」检测不出来
        "mtime_ns": src.stat().st_mtime_ns,
        "room": bool(room),
        "seg_count": len(segs),
        "bytes": total,
        # 时长：源文件没了的时候，房间进度条/对时只能靠这个
        "duration": float(dur or 0.0),
        "vcodec": probe.get("vcodec"),
        "acodec": probe.get("acodec"),
        "acodec_out": "copy" if (probe.get("acodec") or "").lower() in ("aac", "mp3", "")
                      else "aac",
        "abitrate_out": audio_target_bitrate(probe),
        # 这份缓存是按哪条音轨/字幕转的（换个选择就是另一份缓存，见 _precache_dir）
        "audio_index": -1 if audio_index is None else int(audio_index),
        "audio_label": _a_label,
        "sub_index": -1 if sub_index is None else int(sub_index),
        "sub_label": _s_label,
        "subtitle": sub_note,
        # 一份「给面板看的」成品参数：源文件以后被搬走，看片页的「视频信息」
        # 就靠这段（见 _cache_media_info），不用再去 ffprobe 一个不存在的文件
        "info": {
            "w": int(probe.get("width") or 0),
            "h": int(probe.get("height") or 0),
            "codec": pretty_codec(probe.get("vcodec")),
            "src_codec": pretty_codec(probe.get("vcodec")),
            "dur": round(float(dur or 0.0), 1),
            "fps": round(float(probe.get("fps") or 0.0), 3),
            # 面板显示的是观众实际听到的那一版：>6 声道会降到 5.1
            "ch": "5.1" if int(probe.get("channels") or 0) > 6 else
                  _layout_text(probe.get("channel_layout"), probe.get("channels")),
            "src_ch": "",
            "br": round(total * 8 / dur / 1_000_000, 1) if dur else 0.0,
        },
        "created": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    try:
        (tmp / "meta.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError as exc:
        shutil.rmtree(tmp, ignore_errors=True)
        return None, "写 meta.json 失败：%s" % exc

    if dst.exists():
        shutil.rmtree(dst, ignore_errors=True)
    try:
        tmp.rename(dst)
    except OSError as exc:
        shutil.rmtree(tmp, ignore_errors=True)
        return None, "改用缓存目录失败（可能被占用）：%s" % exc

    took = time.time() - t0
    return dst, ("完成：%d 片 / %.2f GB，用时 %.1f 分钟；字幕：%s"
                 % (len(segs), total / 1024 ** 3, took / 60.0, sub_note))


def _precache_cli(args):
    """预转码的命令行入口：

        ZerolFS.exe --precache "D:\\片\\电影.mkv" [--force] [--audio N] [--sub N|-1]
        ZerolFS.exe --precache-list
        ZerolFS.exe --precache-clear
        ZerolFS.exe --tracks "D:\\片\\电影.mkv"     # 列出可选音轨/字幕

    --audio / --sub 是源的全局 stream index（--tracks 里能看到）；
    --sub -1 表示不要字幕。
    """
    def say(s=""):
        try:
            print(s, flush=True)
        except Exception:
            pass

    def _opt_int(name, default=None):
        if name in args:
            i = args.index(name)
            if i + 1 < len(args):
                try:
                    return int(args[i + 1])
                except (TypeError, ValueError):
                    return default
        return default

    cmd = args[0] if args else ""
    if cmd == "--tracks":
        if len(args) < 2:
            say('用法：ZerolFS.exe --tracks "D:\\片\\电影.mkv"')
            return 2
        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            say("没找到 ffmpeg")
            return 1
        tr = probe_tracks(ffmpeg, Path(args[1]).resolve())
        if not tr:
            say("读不出这个文件")
            return 1
        say("音轨：")
        for a in tr.get("audio") or []:
            say("  index=%-3d %-10s %-6s %d声道 %5dk  语=%s  标题=%s%s"
                % (a["index"], (a.get("codec") or "").upper(), a.get("layout") or "-",
                   a.get("channels") or 0, (a.get("bitrate") or 0) // 1000,
                   a.get("lang") or "-", a.get("title") or "-",
                   "  [默认]" if a.get("default") else ""))
        say("字幕：")
        for s in tr.get("subs") or []:
            say("  index=%-3d %-10s %-6s 语=%s  标题=%s%s%s"
                % (s["index"], (s.get("codec") or "").upper(),
                   "文本" if s.get("text") else "图形(不可选)",
                   s.get("lang") or "-", s.get("title") or "-",
                   "  [默认]" if s.get("default") else "",
                   "" if s.get("text") else "  ← 抽不成字幕"))
        if not (tr.get("subs") or []):
            say("  （没有字幕轨）")
        return 0
    if cmd == "--precache":
        if len(args) < 2:
            say('用法：ZerolFS.exe --precache "D:\\片\\电影.mkv" [--force] [--audio N] [--sub N|-1]')
            return 2
        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            say("没找到 ffmpeg（需要 bin\\ffmpeg.exe，或设置 ZEROLFS_FFMPEG）")
            return 1
        d, msg = precache_build(ffmpeg, args[1], room=True,
                                force="--force" in args,
                                say=say,
                                audio_index=_opt_int("--audio"),
                                sub_index=_opt_int("--sub"))
        if d is None:
            say("失败：" + msg)
            return 1
        say(msg)
        say("缓存目录：" + str(d))
        say("以后播放这个文件会直接命中，不再转码。")
        return 0
    if cmd == "--precache-list":
        root = _precache_root()
        rows = []
        total = 0
        if root.is_dir():
            # 两级：precache\<视频文件名>\<音轨_字幕>\
            for film in sorted(os.scandir(root), key=lambda x: x.name):
                if not film.is_dir() or film.name.endswith(".part"):
                    continue
                for e in sorted(os.scandir(film.path), key=lambda x: x.name):
                    if not e.is_dir() or e.name.endswith(".part"):
                        continue
                    meta = _precache_meta(e.path)
                    sz = 0
                    for f in Path(e.path).rglob("*"):
                        try:
                            if f.is_file():
                                sz += f.stat().st_size
                        except OSError:
                            pass
                    total += sz
                    # 源被替换/重新压制过的缓存已经作废（播放时会重转）
                    # 两种「过期」要分开：源被换掉了（真过期）vs 源文件只是改了名/挪走了
                    # （缓存照样能播，别骗人去删）
                    stale = ""
                    try:
                        _st = Path(meta.get("src") or "").stat()
                        if (meta.get("size") not in (None, _st.st_size)
                                or meta.get("mtime_ns") not in (None, _st.st_mtime_ns)):
                            stale = "变"
                    except OSError:
                        stale = "缺"
                    rows.append((sz, meta.get("created") or "?",
                                 meta.get("src") or e.path,
                                 bool(meta.get("done")),
                                 meta.get("audio_label") or "",
                                 meta.get("sub_label") or "",
                                 stale, e.name, film.name))
        if not rows:
            say('还没有预转码缓存。用法：ZerolFS.exe --precache "文件路径"')
            return 0
        # 按「缓存目录名 + 配置目录」排，同一部片的几种音轨/字幕会挨在一起
        for sz, created, src, done, alab, slab, stale, selname, filmname in \
                sorted(rows, key=lambda r: (r[8], r[7])):
            stxt = ("%7.2f GB" % (sz / 1024 ** 3)) if sz >= 1024 ** 3 \
                else ("%7.1f MB" % (sz / 1024 ** 2))
            note = "" if done else "   [未完成，会重转]"
            if done and stale == "变":
                note = "   [源已变，会重转；可以直接删掉]"
            elif done and stale == "缺":
                note = "   [源文件不在了（可能改了名），缓存仍可用]"
            # 带上目录名：想手动删哪一份时，能直接对上 precache 里的文件夹
            # 显示缓存自己的目录名（用户可能改成了中文片名），不是源文件名
            say("  %s  %-38s %s%s"
                % (stxt, filmname[:30] + " [" + selname + "]", created, note))
            if Path(src).stem and Path(src).stem != filmname:
                say("            源：%s" % Path(src).name[:64])
            # 字幕的「第几条」以目录名为准：老缓存的 sub_label 存的是 ffmpeg 流号
            # （「第 3 条」），跟 a1_s1 这种命名摆在一起会自相矛盾
            _sm = re.match(r"a(?:auto|\d+)_s(none|auto|\d+)", selname)
            _s_ord = _sm.group(1) if _sm else ""
            if _s_ord == "none":
                _stxt = "不加载"
            elif _s_ord == "auto":
                _stxt = "自动"
            elif _s_ord.isdigit():
                _stxt = "第 %s 条" % _s_ord
            else:
                _stxt = slab or "-"
            # 有具体标题（「公映国配中字」）就补在后面，比光看序号有用
            if slab and not slab.startswith("第 ") and slab != "不加载":
                _stxt += "（%s）" % slab
            if alab or slab:
                say("            音轨：%s ｜ 字幕：%s" % (alab or "-", _stxt))
        ttxt = ("%.2f GB" % (total / 1024 ** 3)) if total >= 1024 ** 3 \
            else ("%.1f MB" % (total / 1024 ** 2))
        say("合计 %s（目录 %s）" % (ttxt, root))
        say("清理：ZerolFS.exe --precache-clear（或直接删上面这个目录）")
        return 0
    if cmd == "--precache-clear":
        root = _precache_root()
        if not root.is_dir():
            say("没有预转码缓存")
            return 0
        shutil.rmtree(root, ignore_errors=True)
        say("已清空预转码缓存（%s）" % root)
        return 0
    say("未知参数：%s" % cmd)
    say("可用：--precache <文件> [--force] / --precache-list / --precache-clear")
    return 2



def _show_error(msg):
    """打包成无控制台窗口时，给用户一个看得见的中文失败提示。"""
    try:
        if os.name == "nt" and not os.environ.get("ZEROLFS_NO_DIALOG"):
            import ctypes
            ctypes.windll.user32.MessageBoxW(
                None, str(msg)[:3500], "ZerolFS 启动失败", 0x10 | 0x10000)
    except Exception:
        pass


def _excepthook(exc_type, exc, tb):
    text = "".join(traceback.format_exception(exc_type, exc, tb))
    log("未捕获异常：\n" + text)
    _show_error("ZerolFS 发生未捕获异常，详情见 logs\\zerolfs.log：\n\n" + text[-1500:])


def _thread_excepthook(args):
    name = getattr(getattr(args, "thread", None), "name", "?")
    text = "".join(traceback.format_exception(
        args.exc_type, args.exc_value, args.exc_traceback))
    log(f"线程 {name} 未捕获异常：\n{text}")


def main():
    if os.name == "nt":
        try:
            sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
        except Exception:
            pass
    if sys.stdout is None:            # pythonw 下没有控制台
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    # 预转码只在命令行里用（双击启动不会带参数）。放在装 excepthook 之前：
    # 命令行场景出错应该打在控制台，不该弹一个「zerolfs 启动失败」的窗口。
    if len(sys.argv) > 1 and str(sys.argv[1]).startswith("--precache"):
        sys.exit(_precache_cli(sys.argv[1:]))
    sys.excepthook = _excepthook
    try:
        threading.excepthook = _thread_excepthook
    except Exception:
        pass
    try:
        App(load_config()).serve()
    except StartupError as exc:
        log(f"启动失败：{exc}")
        _show_error(str(exc))
    except Exception:
        text = traceback.format_exc()
        log("启动/运行异常：\n" + text)
        _show_error("ZerolFS 启动失败，详情见 logs\\zerolfs.log：\n\n" + text[-1500:])


if __name__ == "__main__":
    main()
