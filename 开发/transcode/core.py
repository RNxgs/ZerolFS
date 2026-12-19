# -*- coding: utf-8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 初柊
# 本程序是自由软件，按 GNU 通用公共许可证第 3 版或更高版本分发；不提供任何担保。
"""转码内核：读源信息 → 按界面上的选择拼 ffmpeg 命令 → 执行并回报进度。

这里不碰界面，所有函数都可以单独调用/单独测试。
"""
import os
import sys
import json
import time
import atexit
import hashlib
import shutil
import threading
import subprocess
from pathlib import Path

VIDEO_EXT = {".mp4", ".mkv", ".mov", ".avi", ".webm", ".flv", ".wmv", ".m4v",
             ".ts", ".m2ts", ".mpg", ".mpeg", ".3gp", ".rmvb", ".ogv"}
HDR_TRANSFER = ("smpte2084", "arib-std-b67")          # PQ / HLG

# 文字字幕（能转 mov_text）/ 图形字幕（只能整条复制，进不了 MP4）
TEXT_SUBS = {"subrip", "srt", "ass", "ssa", "mov_text", "webvtt", "text",
             "microdvd", "subviewer", "subviewer1", "sami", "realtext",
             "jacosub", "mpl2", "pjs", "vplayer", "stl"}
ZH_LANGS = {"chi", "zho", "zh", "cmn", "chs", "cht", "zh-cn", "zh-tw", "zh-hk"}
ZH_WORDS = ("中", "简", "繁", "chs", "cht", "chinese", "mandarin", "中文")

# ffmpeg 认的编码名 → 界面上显示的名字
VCODEC_CN = {
    "h264": "H.264", "hevc": "HEVC", "av1": "AV1", "vp9": "VP9", "vp8": "VP8",
    "mpeg4": "MPEG-4", "mpeg2video": "MPEG-2", "vc1": "VC-1", "wmv3": "WMV3",
    "theora": "Theora", "prores": "ProRes", "dnxhd": "DNxHD", "msmpeg4v3": "MS-MPEG4",
}
ACODEC_CN = {
    "aac": "AAC", "ac3": "AC3", "eac3": "EAC3", "dts": "DTS", "truehd": "TrueHD",
    "mp3": "MP3", "flac": "FLAC", "opus": "Opus", "vorbis": "Vorbis", "pcm_s16le": "PCM",
    "pcm_s24le": "PCM", "alac": "ALAC", "wmav2": "WMA",
}
# 能塞进 MP4 且各大播放器都认的组合；不在表里的就提示换成 MKV 或重编码
MP4_VIDEO_OK = {"h264", "hevc", "av1", "mpeg4", "vp9"}
MP4_AUDIO_OK = {"aac", "mp3", "ac3", "eac3", "alac"}
# 「谁都能播」只认这两种声音原样带走；AC-3 / E-AC-3 / DTS / TrueHD / ALAC / 带 PCE 的 AAC
# 一律转 AAC（前几种浏览器要么解不了、要么解不稳）
AUTO_KEEP_AUDIO = {"aac", "mp3"}

# 能编码的音频格式（影视实际会用到的那些）
AUDIO_ENCODERS = {
    "aac": ["-c:a", "aac"],
    "ac3": ["-c:a", "ac3"],
    "eac3": ["-c:a", "eac3"],
    "dts": ["-c:a", "dca", "-strict", "-2"],       # ffmpeg 里 DTS 编码器标着 experimental
    "truehd": ["-c:a", "truehd", "-strict", "-2"],
    "flac": ["-c:a", "flac"],
    "alac": ["-c:a", "alac"],
    "opus": ["-c:a", "libopus"],
    "mp3": ["-c:a", "libmp3lame"],
    "pcm": ["-c:a", "pcm_s24le"],
}
AUDIO_LOSSLESS = {"flac", "alac", "pcm", "truehd"}   # 不用给码率
AUDIO_MAX_CH = {"mp3": 2, "ac3": 6, "dts": 6, "eac3": 8, "aac": 6}
AUDIO_CN = {"aac": "AAC", "ac3": "AC-3", "eac3": "E-AC-3", "dts": "DTS",
            "truehd": "TrueHD", "flac": "FLAC", "alac": "ALAC", "opus": "Opus",
            "mp3": "MP3", "pcm": "PCM"}
# 各编码实测能接受的码率上限（与界面候选表一致）。选「原码率」时如果源码率
# 超过它，只能按上限输出——硬给一个编码器吃不下的值，它自己也会压回去。
AUDIO_BR_MAX = {"aac": 640, "ac3": 640, "eac3": 1024, "dts": 3072,
                "opus": 512, "mp3": 320}


def audio_target_br(enc, want, info, notes):
    """目标音频码率（kbps）。want <= 0 表示「原码率」，即跟源一样。

    「原码率」也要按目标编码的上限收口：源是 DTS 1536k、目标选 AAC（最高
    640k）时，写 1536k 没有意义，按 640k 输出并在提示里讲清楚。
    读不到源码率时退回这种编码的常用档位，不硬凑一个数字。
    """
    want = _int(want)
    if want > 0:
        return want
    # info 里的 abitrate 是 ffprobe 的原值（bps），上限表按 kbps 记，先换算
    src = _int((info or {}).get("abitrate")) // 1000
    cap = AUDIO_BR_MAX.get(enc, 8192)
    if src <= 0:
        notes.append("读不到源音频码率，「原码率」按 %s 的常用档位输出"
                     % AUDIO_CN.get(enc, enc))
        return {"aac": 192, "ac3": 448, "eac3": 640, "dts": 1536,
                "opus": 160, "mp3": 192}.get(enc, 192)
    if src > cap:
        notes.append("源音频 %d kbps 超过 %s 上限 %d kbps，按上限输出"
                     % (src, AUDIO_CN.get(enc, enc), cap))
        return cap
    return src
# MP4 放不下的音频（编码后）
MP4_AUDIO_ENC_OK = set(AUDIO_ENCODERS) - {"dts", "truehd", "flac", "pcm"}
# 本工具自己的产物名里必带的尾巴，用来避免二次转码 / 递归收集
OUT_TAGS = (".复制", ".H264", ".H265", ".AV1")


def _int(x, default=0):
    """ffprobe 给的数字常是字符串甚至 None，统一转 int。"""
    try:
        return int(x)
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------- 路径与工具
def app_dir():
    """exe/脚本所在目录（--onefile 打包后 __file__ 指向临时解压目录，得用 executable）。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def find_tool(name):
    exe = name + ".exe" if os.name == "nt" else name
    forced = os.environ.get("FFMPEG_PATH")          # 想指定别的 ffmpeg 目录时用
    candidates = []
    if forced:
        candidates += [Path(forced) / exe, Path(forced) / "bin" / exe]
    candidates += [app_dir() / exe, app_dir() / "bin" / exe]
    for p in os.environ.get("PATH", "").split(os.pathsep):
        if p:
            candidates.append(Path(p) / exe)
    for d in (r"D:\.tools\ffmpeg\bin", r"C:\ffmpeg\bin", r"C:\Program Files\ffmpeg\bin"):
        candidates.append(Path(d) / exe)
    for c in candidates:
        if c.is_file():
            return str(c)
    return None


def _run_hidden(cmd, timeout=60, **kw):
    return subprocess.run(cmd, capture_output=True, timeout=timeout,
                          creationflags=0x08000000 if os.name == "nt" else 0, **kw)


# 正在跑的 ffmpeg。界面被直接关掉时，进程会立刻结束、daemon 线程来不及 kill，
# ffmpeg 就成了孤儿继续写文件；所以登记起来，退出前统一掐掉。
_LIVE_PROCS = set()


def kill_all():
    """掐掉所有还在跑的 ffmpeg（关窗口时调用）。"""
    for proc in list(_LIVE_PROCS):
        try:
            proc.kill()
        except Exception:
            pass
        _LIVE_PROCS.discard(proc)


atexit.register(kill_all)


def suspend_process(pid, on=True):
    """把进程挂起 / 放开（Windows 用 NtSuspendProcess，等同任务管理器里的「挂起」）。

    用挂起实现「暂停」：视频不用从头再转一遍，内存里的进度也都在，点继续就从原地接着跑。
    失败返回 False，调用方自己退回「转完这一段再停」。
    """
    if os.name != "nt" or not pid:
        return False
    try:
        import ctypes
        from ctypes import wintypes
        ntdll = ctypes.WinDLL("ntdll")
        fn = getattr(ntdll, "NtSuspendProcess" if on else "NtResumeProcess", None)
        if fn is None:
            return False
        fn.argtypes = [wintypes.HANDLE]
        fn.restype = ctypes.c_long
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = k32.OpenProcess(0x0800, False, int(pid))      # PROCESS_SUSPEND_RESUME
        if not handle:
            return False
        try:
            return fn(handle) == 0
        finally:
            k32.CloseHandle(handle)
    except Exception:
        return False


class _Watcher(threading.Thread):
    """盯着当前这个 ffmpeg：要取消就结束它，要暂停就挂起它，要继续就放开它。"""

    def __init__(self, proc, should_stop=None, is_paused=None, on_pause=None,
                 paused_acc=None):
        threading.Thread.__init__(self)
        self.daemon = True
        self.proc = proc
        self.should_stop = should_stop
        self.is_paused = is_paused
        self.on_pause = on_pause
        self.paused_acc = paused_acc if paused_acc is not None else [0.0]
        self.suspended = False
        self._no_suspend = False

    def run(self):
        since = 0.0
        while self.proc.poll() is None:
            if self.should_stop and self.should_stop():
                if self.suspended:
                    suspend_process(self.proc.pid, False)   # 挂着的进程也能直接杀，但先放开更保险
                try:
                    self.proc.kill()
                except Exception:
                    pass
                return
            want = bool(self.is_paused and self.is_paused())
            if want != self.suspended and not self._no_suspend:
                if self.proc.poll() is not None:     # 刚好转完了：别去开一个已经没了的进程
                    break
                if suspend_process(self.proc.pid, want):
                    self.suspended = want
                    if want:
                        since = time.time()
                    elif since:
                        self.paused_acc[0] += time.time() - since
                        since = 0.0
                    if self.on_pause:
                        try:
                            self.on_pause(want)
                        except Exception:
                            pass
                elif want:
                    # 挂不起来就别晃点用户：告诉他实际没暂停，接着跑
                    self._no_suspend = True
                    self.suspended = False
                    if self.on_pause:
                        try:
                            self.on_pause(False)
                        except Exception:
                            pass
            time.sleep(0.12)
        if self.suspended and since:
            self.paused_acc[0] += time.time() - since


# ---------------------------------------------------------------- 读源信息
def probe(src):
    """返回归一化后的源信息 dict；读不了就是 None。"""
    ffprobe = find_tool("ffprobe")
    if not ffprobe:
        return None
    try:
        r = _run_hidden([ffprobe, "-v", "error", "-print_format", "json",
                         "-show_format", "-show_streams", str(src)], timeout=40)
        if r.returncode != 0:
            return None
        data = json.loads(r.stdout.decode("utf-8", "replace"))
    except Exception:
        return None

    fmt = data.get("format") or {}
    streams = data.get("streams") or []
    v = next((s for s in streams if s.get("codec_type") == "video"
              and not (s.get("disposition") or {}).get("attached_pic")), None)
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    subs = [s for s in streams if s.get("codec_type") == "subtitle"]

    info = {
        "path": str(src),
        "name": Path(src).name,
        "suffix": Path(src).suffix.lower(),
        "duration": float(fmt.get("duration") or 0),
        "size": _int(fmt.get("size")),
        "vcodec": "", "vtag": "", "dv_tag": "", "profile": "", "width": 0, "height": 0,
        "pix_fmt": "", "hdr": False, "transfer": "",
        "acodec": "", "channels": 0, "layout": "", "subs": len(subs),
        "subs_list": [],
    }
    if v:
        pix = (v.get("pix_fmt") or "").lower()
        transfer = (v.get("color_transfer") or "").lower()
        primaries = (v.get("color_primaries") or "").lower()
        space = (v.get("color_space") or "").lower()
        tag = (v.get("codec_tag_string") or "").lower()
        info.update({
            "vcodec": (v.get("codec_name") or "").lower(),
            # mkv 里的 tag 是 [0][0][0][0] 这种占位符，只有 hvc1/hev1 才有意义
            "vtag": tag if tag in ("hvc1", "hev1") else "",
            "dv_tag": tag if tag in ("dvh1", "dvhe") else "",
            "profile": v.get("profile") or "",
            "width": _int(v.get("width")),
            "height": _int(v.get("height")),
            "pix_fmt": pix,
            "transfer": transfer,
            "primaries": primaries,
            "space": space,
            "hdr": ("10" in pix or "12" in pix) and
                   (transfer in HDR_TRANSFER or primaries == "bt2020" or space == "bt2020nc"),
            "dv": False, "dv_profile": 0,
            "fps": v.get("r_frame_rate") or "",
        })
        # 杜比视界：看 side_data 里的 DOVI 记录，或者 dvh1 / dvhe 的 codec tag
        for item in (v.get("side_data_list") or []):
            name = (item.get("side_data_type") or "")
            if "DOVI" in name.upper() or "Dolby Vision" in name:
                info["dv"] = True
                info["dv_profile"] = _int(item.get("dv_profile"))
        if tag in ("dvh1", "dvhe"):
            info["dv"] = True
    for n, st in enumerate(subs):
        codec = (st.get("codec_name") or "").lower()
        tags = st.get("tags") or {}
        info["subs_list"].append({
            "ord": n,                       # 在字幕流里的序号（-map 0:s:N / subtitles:si=N）
            "index": _int(st.get("index"), -1),
            "codec": codec,
            "lang": (tags.get("language") or "").lower(),
            "title": tags.get("title") or "",
            "text": codec in TEXT_SUBS,
        })

    if a:
        info.update({
            "acodec": (a.get("codec_name") or "").lower(),
            "channels": _int(a.get("channels")),
            "layout": a.get("channel_layout") or "",
            "abitrate": _int(a.get("bit_rate")),
            "asr": _int(a.get("sample_rate")),
        })
    # 每条音轨各记一份：多音轨片子常有「主音轨 7.1 + 评论 2.0」，
    # 拿主音轨的布局去改所有轨，会把评论轨硬撑成 5.1。
    info["audio_streams"] = [
        {"index": _int(x.get("index"), -1),
         "codec": (x.get("codec_name") or "").lower(),
         "channels": _int(x.get("channels")),
         "layout": x.get("channel_layout") or "",
         "sr": _int(x.get("sample_rate"))}
        for x in streams if x.get("codec_type") == "audio"
    ]
    return info


def probe_full(path):
    """把一个文件里能读到的信息全拿回来（容器 / 每条流 / 章节 / 附件），详情窗口用。"""
    ffprobe = find_tool("ffprobe")
    if not ffprobe:
        return None
    try:
        r = _run_hidden([ffprobe, "-v", "error", "-print_format", "json",
                         "-show_format", "-show_streams", "-show_chapters",
                         str(path)], timeout=90)
        if r.returncode != 0:
            return None
        return json.loads(r.stdout.decode("utf-8", "replace"))
    except Exception:
        return None


def _res_label(h):
    if not h:
        return ""
    if h >= 2000:
        return "2160p 4K"
    if h >= 1400:
        return "1440p"
    if h >= 1000:
        return "1080p"
    if h >= 700:
        return "720p"
    if h >= 400:
        return "480p"
    return "%dp" % h


def _ch_label(ch):
    return {1: "单声道", 2: "立体声", 6: "5.1", 8: "7.1"}.get(ch, "%d 声道" % ch if ch else "")


def describe(info):
    """给界面用的一句话摘要，例如 MKV · HEVC hev1 · 2160p · 10bit HDR · DTS 5.1。"""
    if not info:
        return "无法识别"
    bits = []
    ext = info["suffix"].lstrip(".").upper()
    if ext:
        bits.append(ext)
    vc = info["vcodec"]
    if vc:
        s = VCODEC_CN.get(vc, vc.upper())
        if vc == "hevc" and info["vtag"] in ("hvc1", "hev1"):
            s += " " + info["vtag"]
        bits.append(s)
    r = _res_label(info["height"])
    if r:
        bits.append(r)
    depth = ""
    for token in ("12", "10", "9"):
        if token + "bit" in info["pix_fmt"] or token + "le" in info["pix_fmt"] or info["pix_fmt"].startswith("yuv420p" + token):
            depth = token + "bit"
            break
    if depth:
        bits.append(depth)
    if info.get("dv"):
        bits.append("杜比视界" if not info.get("dv_profile") else "杜比视界 P%s" % info["dv_profile"])
    elif info["hdr"]:
        bits.append("HDR")
    ac = info["acodec"]
    if ac:
        s = ACODEC_CN.get(ac, ac.upper())
        ch = _ch_label(info["channels"])
        if ch and ch not in ("单声道",):
            s += " " + ch
        bits.append(s)
    elif info["vcodec"]:
        bits.append("无音轨")
    if info["subs"]:
        bits.append("字幕×%d" % info["subs"])
    return " · ".join(bits)


# ---------------------------------------------------------------- 生成方案
class Settings(object):
    """界面上的所有选择。改这里就够了，命令由 build_plan 拼。"""

    def __init__(self):
        # 默认值 = 界面上的「谁都能播」：MP4 + H.264 + AAC，分辨率不动
        self.container = "mp4"      # mp4 / mkv
        self.vcodec = "auto"        # auto / copy / h264 / h265
        self.tag = "hvc1"           # hvc1 / hev1（只在 mp4 + HEVC 时有意义）
        self.crf = 18               # 画质（越小越清楚、越大越小）
        self.speed = "medium"       # veryfast / medium / slow
        self.height = 0             # 0=保持原分辨率
        self.color = "auto"         # 色彩：auto / sdr / hdr / dv
        self.acodec = "auto"        # auto / copy / aac / none
        self.abitrate = 192
        self.chmode = "keep"        # 音轨声道：keep / stereo / 5.1
        self.sub = "copy"           # 字幕：copy / zh / burn / none
        # 视频编码走显卡（NVENC）。只对 h264 / h265 有意义：
        # 速度快一个数量级，但压缩效率低一档（同画质体积大 20~40%）。
        # AV1 在 30 系显卡上没有编码器，勾了也自动回 CPU。
        self.hwaccel = False


_LIBPLACEBO_OK = []


def libplacebo_ok():
    """libplacebo 要 Vulkan；没有就退回 zscale（杜比视界 P5 会偏色）。"""
    if _LIBPLACEBO_OK:
        return _LIBPLACEBO_OK[0]
    ffmpeg = find_tool("ffmpeg")
    ok = False
    if ffmpeg:
        try:
            r = _run_hidden([ffmpeg, "-hide_banner", "-loglevel", "error",
                             "-f", "lavfi", "-i", "color=c=black:s=64x64:d=0.1",
                             "-vf", "libplacebo=tonemapping=bt.2390:format=yuv420p",
                             "-frames:v", "1", "-f", "null", "-"], timeout=25)
            ok = r.returncode == 0
        except Exception:
            ok = False
    _LIBPLACEBO_OK.append(ok)
    return ok


SETTING_FIELDS = ("container", "vcodec", "tag", "crf", "speed", "height",
                  "color", "acodec", "abitrate", "chmode", "sub", "hwaccel")


_NVENC_OK = []


def nvenc_ok():
    """这台机器能不能用显卡编码（NVENC）。

    只查一次（结果缓存）：每加一个文件都跑一次 ffmpeg 会让界面明显变卡。
    注意「有 h264_nvenc 这个编码器」不等于「能用」——驱动太旧、显卡被占满
    时会失败，所以真正编码失败时 build_plan 之外还要有兜底（见 app 的报错）。
    """
    if _NVENC_OK:
        return _NVENC_OK[0]
    ffmpeg = find_tool("ffmpeg")
    ok = False
    if ffmpeg:
        try:
            r = _run_hidden([ffmpeg, "-hide_banner", "-loglevel", "error",
                             "-encoders"], timeout=15)
            out = (r.stdout or b"")
            if isinstance(out, bytes):
                out = out.decode("utf-8", "replace")
            ok = ("h264_nvenc" in out) and ("hevc_nvenc" in out)
        except Exception:
            ok = False
    _NVENC_OK.append(ok)
    return ok


def nvenc_name(v_mode):
    """v_mode → NVENC 编码器名；不支持返回空串。"""
    return {"h264": "h264_nvenc", "h265": "hevc_nvenc"}.get(v_mode, "")


def clone_settings(src):
    """复制一份设置：每个文件可以有自己的那一份。"""
    out = Settings()
    for k in SETTING_FIELDS:
        setattr(out, k, getattr(src, k))
    return out


def same_settings(a, b):
    return all(getattr(a, k) == getattr(b, k) for k in SETTING_FIELDS)


def is_zh_sub(st):
    lang = (st.get("lang") or "").lower()
    if lang in ZH_LANGS:
        return True
    t = (st.get("title") or "").lower()
    return any(w in t for w in ZH_WORDS)


def _filter_path(path):
    """把 Windows 路径塞进 subtitles=filename= 时要过两层转义。

    ffmpeg 先按「滤镜图」拆（\\ ' [ ] , ;），再按「选项值」拆（\\ ' :），
    所以要先给选项值层转义，再把结果整体给滤镜图层转义一遍。
    不能靠单引号包起来：单引号里没法转义单引号，片名带 it's 就直接坏。
    """
    p = str(path).replace("\\", "/")
    p = p.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")   # 选项值层
    p = (p.replace("\\", "\\\\").replace("'", "\\'")                      # 滤镜图层
          .replace("[", "\\[").replace("]", "\\]")
          .replace(",", "\\,").replace(";", "\\;"))
    return p


def _fmt_mb(n):
    """体积：<1 MB 的走 KB。

    原来一律按 MB 保留一位小数，几 MB 以下的文件全都显示成「0.0 MB」——
    信息窗口里 40 KB 的片子写「0.0 MB」，预估体积也写「约 0.0 MB」，等于没给。
    """
    n = max(0.0, float(n or 0))
    if n >= 1024 ** 3:
        return "%.2f GB" % (n / 1024 ** 3)
    if n >= 1048576 * 0.9995:
        return "%.1f MB" % (n / 1048576.0)
    kb = int(round(n / 1024.0))
    if kb >= 1:
        return "%d KB" % kb
    return "%d 字节" % int(round(n))


# AAC 的 AudioSpecificConfig 只给几个标准布局留了编号（mono / stereo / 3.0 /
# 4.0 / 5.0 / 5.1 / 7.1），其余布局（5.1(side)、7.1(wide)、5.1.2…）ffmpeg 只能
# 写成 channel_config=0 + PCE。Chrome / Edge 的 MSE 见到这种 init 段直接
# APPEND_FAILED，转出来的 mp4 在网页里就是黑屏 + 没声音。
AAC_NATIVE_LAYOUTS = {"mono", "stereo", "3.0", "4.0", "5.0", "5.1", "7.1"}


def aac_target_layout(info):
    """转 AAC 时该钉成哪个声道布局；None = 源布局本来就能直接编号。

    不改声道数（side→back 一对一映射，实测各声道电平差 < 0.05 dB），
    只是别让 ffmpeg 落到 PCE 那条路上。"""
    info = info or {}
    lay = (info.get("layout") or "").strip().lower()
    if lay in AAC_NATIVE_LAYOUTS:
        return None
    try:
        ch = int(info.get("channels") or 0)
    except (TypeError, ValueError):
        ch = 0
    if ch <= 0:
        return None
    if lay.startswith("2.1"):
        # AAC 没有 2.1 的编号；LFE 折进立体声，比塞进中置干净
        return "stereo"
    if ch > 6:
        return None          # 更多声道靠 -ac 6 降混，光改标签没用
    std = {1: "mono", 2: "stereo", 3: "3.0", 4: "4.0", 5: "5.0", 6: "5.1"}.get(ch)
    return std               # 认不出来的声道数就别乱钉


def _bit_depth(pix_fmt):
    """从像素格式抠位深（8/10/12…）；认不出来按 8 算。"""
    p = (pix_fmt or "").lower()
    for d in ("12", "10", "9"):
        if d in p:
            return int(d)
    return 8


def aac_pce_risk(info):
    """源 AAC 的声道布局不是 AAC 的标准编号（如 5.1(side)）→ 码流里靠 PCE 描述，
    原样复制出去 Chrome / Edge 的 MSE 会拒收，得转一遍钉成标准布局。"""
    lay = ((info or {}).get("layout") or "").strip().lower()
    return bool(lay) and lay not in AAC_NATIVE_LAYOUTS


def build_plan(info, cfg, ts_offset=0.0):
    """把设置翻成 ffmpeg 参数。

    cfg.vcodec / cfg.acodec 除了 copy / h264 / h265 / av1 和 copy / aac / none，
    还支持 "auto"：「谁都能播」用 auto —— 源本身就能直接播就原样复制（零损失），
    不能播才重编码。同一套标准对不同片子自动选损失最小的做法。

    ts_offset：这段在源里的起始秒数。分段转码时用 -ss 跳过去，滤镜拿到的时间戳会从 0 重新算，
    烧进画面的字幕就会对不上（字幕是按源里的时间找的），所以先把时间戳加回去、烧完再减掉。

    返回 dict：args（编码参数）、ext、suffix（输出名尾巴）、notes（说明）、
    warn（必须提醒的问题，空表示没问题）。
    """
    vcodec_src = info["vcodec"]
    acodec_src = info["acodec"]
    ch = int(info["channels"] or 0)
    container = cfg.container
    ext = "." + container
    notes, warn = [], []
    auto_note = ""

    height = int(cfg.height or 0)
    crf = int(cfg.crf)
    color = getattr(cfg, "color", "auto")     # auto / sdr / hdr / dv
    src_hdr = bool(info["hdr"])
    src_dv = bool(info.get("dv"))

    # ---- 先定「这个文件实际怎么处理」
    src_bits = _bit_depth(info.get("pix_fmt"))
    if cfg.vcodec == "auto":
        # H.264 + 非 HDR + 8-bit 才值得直接复制；其余重压 H.264，保持原分辨率。
        # 10/12-bit（Hi10P / 高色深）也压成 8-bit：老设备和浏览器对高色深支持参差。
        if vcodec_src == "h264" and not src_hdr and src_bits <= 8:
            v_mode = "copy"
            auto_note = "源是 H.264，直接换封装，不重压"
        elif vcodec_src == "h264" and not src_hdr:
            v_mode = "h264"
            auto_note = "源是 %d-bit H.264，压成 8-bit H.264（CRF %d）" % (src_bits, crf)
        else:
            v_mode = "h264"
            auto_note = "源是 %s，重压成 H.264（CRF %d）" % (
                VCODEC_CN.get(vcodec_src, vcodec_src.upper() or "未知"), crf)
        if v_mode == "copy" and container == "mp4" and vcodec_src not in MP4_VIDEO_OK:
            # MP4 装不下这个编码，复制会直接失败
            v_mode = "h264"
            auto_note = "源是 %s，MP4 装不下，重压成 H.264（CRF %d）" % (
                VCODEC_CN.get(vcodec_src, vcodec_src.upper() or "未知"), crf)
    else:
        v_mode = cfg.vcodec
    # 音轨清单：第一条用摘要字段（有一致性保证），其余取 probe 里记的。
    # 这样外部改过 info（合成数据、老缓存）也不会拿错声道数。
    tr = ([{"codec": acodec_src, "channels": ch, "layout": info.get("layout") or ""}]
          if acodec_src else []) + [dict(x) for x in
                                    (info.get("audio_streams") or [])[1:]]
    auto_audio = (cfg.acodec == "auto")
    if auto_audio:
        # 只有 AAC / MP3 原样带走；AC-3 / E-AC-3 / DTS / TrueHD / ALAC / PCE-AAC 转 AAC。
        # 多音轨要每条都合格才复制（有一条不合格就整片重编音轨）。
        # 声道跟着源走（最多 5.1，见 AUDIO_MAX_CH），采样率不动。
        a_copy_ok = (container != "mp4"
                     or all(x["codec"] in MP4_AUDIO_OK for x in tr))
        audio_keep = all(x["codec"] in AUTO_KEEP_AUDIO and not aac_pce_risk(x)
                         for x in tr)
        a_mode = "copy" if (audio_keep and a_copy_ok) else "aac"
    else:
        a_mode = cfg.acodec

    v_copy = v_mode == "copy"
    a_copy = a_mode == "copy"
    reencode = not v_copy

    # ---- 杜比视界只能靠「不重压」保住：动态元数据在码流里，重压就没了
    if color == "dv" and v_mode == "av1":
        warn.append("杜比视界只有 HEVC 才有，AV1 装不了；换回 HEVC 或改色彩选项。")
        color = "auto"
    if color == "dv":
        if not src_dv:
            warn.append("源不是杜比视界，没法「保留杜比视界」。")
        else:
            if v_mode != "copy":
                notes.append("保留杜比视界必须不重压，已按「直接复制」处理")
            v_mode = "copy"
            v_copy = True
            reencode = False
            height = 0
            if container == "mkv":
                notes.append("杜比视界建议输出 MP4（MKV 里很多播放器不认）")

    # ---- 字幕策略（烧录要改视频参数，所以先定）
    sub_mode = getattr(cfg, "sub", "copy")
    subs_list = info.get("subs_list") or []
    burn_sub = None
    sub_chosen = []
    if sub_mode == "burn":
        cands = [x for x in subs_list if x["text"]]
        zh = [x for x in cands if is_zh_sub(x)]
        burn_sub = (zh or cands or [None])[0]
        if burn_sub is None:
            notes.append("没有可烧录的文字字幕")
            sub_mode = "none"
        elif v_copy:
            if color == "dv":
                notes.append("烧录字幕要重编码，杜比视界动态元数据保不住，按 SDR 处理")
                color = "auto"
            if height == 0 and int(cfg.height or 0):
                height = int(cfg.height)     # 复制时清掉的缩放，在重编码里还给用户
            v_mode, v_copy, reencode = "h264", False, True
            notes.append("烧录字幕要重编码，已改为 H.264")
    elif sub_mode == "zh":
        sub_chosen = [x for x in subs_list if is_zh_sub(x)]
        if subs_list and not sub_chosen:
            notes.append("没有中文字幕")
    elif sub_mode == "copy":
        sub_chosen = list(subs_list)

    # ---- 色彩：转 SDR / 保留 HDR（放在字幕之后：烧录会强制重编码，得按最终 v_mode 判断）
    tonemap = False
    if not v_copy:
        if color == "hdr":
            if not src_hdr:
                notes.append("源不是 HDR，色彩选项不起作用")
            elif v_mode != "h265":
                notes.append("HDR 只有 HEVC 装得下，已自动改成 HEVC")
                v_mode = "h265"
        elif src_hdr:
            # auto 和 sdr 都转 SDR：三端对 HDR 的支持参差，SDR 最稳
            tonemap = True

    # ---- 复制流不能改分辨率，界面上已经禁掉，这里再兜一层
    if v_copy and height:
        warn.append("选「直接复制」时不能改分辨率，会按原尺寸输出。")
        height = 0

    # ---- 容器兼容性
    if v_copy:
        allowed = MP4_VIDEO_OK if container == "mp4" else None
        if allowed is not None and vcodec_src and vcodec_src not in allowed:
            warn.append("源视频是 %s，MP4 装不下它；换个 MKV，或者把视频选成 H.264。"
                        % VCODEC_CN.get(vcodec_src, vcodec_src.upper()))
    if a_copy and acodec_src:
        allowed = MP4_AUDIO_OK if container == "mp4" else None
        if allowed is not None and acodec_src not in allowed:
            warn.append("源音频是 %s，MP4 装不下它；把声音选成 AAC（或换 MKV）。"
                        % ACODEC_CN.get(acodec_src, acodec_src.upper()))

    # ---- 视频
    args = ["-map", "0:v:0"]
    vf = []
    if reencode:
        if height:
            vf.append("scale=-2:'min(%d,ih)':flags=lanczos" % height)
        if tonemap and src_dv and libplacebo_ok():
            # 杜比视界（尤其 P5 的 IPT 色彩）只有 libplacebo 能转对
            vf.append("libplacebo=tonemapping=bt.2390:colorspace=bt709:"
                      "color_primaries=bt709:color_trc=bt709:format=yuv420p")
        elif tonemap:
            # 10bit HDR → 8bit SDR：先到线性光，再 tonemap，再回 BT.709
            vf.append("format=yuv420p10le")
            vf.append("zscale=t=linear:npl=100")
            vf.append("format=gbrpf32le")
            vf.append("zscale=p=bt709")
            vf.append("tonemap=tonemap=hable:desat=0")
            vf.append("zscale=t=bt709:m=bt709:r=tv")
            vf.append("format=yuv420p")
        elif src_hdr:
            vf.append("format=yuv420p10le")
        else:
            vf.append("format=yuv420p")
        if burn_sub is not None:
            if ts_offset > 0.001:
                vf.append("setpts=PTS+%.3f/TB" % ts_offset)
            vf.append("subtitles=filename=%s:si=%d" % (
                _filter_path(info["path"]), burn_sub["ord"]))
            if ts_offset > 0.001:
                vf.append("setpts=PTS-STARTPTS")
        if vf:
            args += ["-vf", ",".join(vf)]

        keep_hdr = src_hdr and not tonemap
        # 同一个「质量档」在三种编码里的 CRF 刻度不同：AV1 要高 10 左右才等画质
        enc_crf = crf + {"h264": 0, "h265": 4, "av1": 10}.get(v_mode, 0)
        enc_crf = max(0, min(63, enc_crf))
        # 显卡编码：只对 h264 / h265 有意义（30 系显卡没有 AV1 编码器）
        use_gpu = bool(getattr(cfg, "hwaccel", False)) and v_mode in ("h264", "h265")
        if use_gpu and not nvenc_ok():
            use_gpu = False
            warn.append("这台机器用不了显卡编码（不是 N 卡或驱动太旧），已改用 CPU 编码。")
        if use_gpu:
            # 三档速度 = 三套 GPU 参数，不是只改 preset。实测依据（1080p/噪声素材，
            # 以 CPU libx265 crf20 = 74 秒 / 176MB / SSIM 0.883 为靶子）：
            #   快   p1+hq+单遍     qp+8 → ~1 秒 / ~40MB  / ~0.66（最省，画质明显降）
            #   均衡 p5+hq+qres     qp+1 →  2 秒 / 77MB   / 0.704（日常够用）
            #   慢   p7+uhq+fullres qp-5 →  7 秒 / 194MB  / 0.888（画质追平甚至略超 CPU）
            # 注意两点：① p1 的压缩效率低，同 QP 下反而更吃码率（qp26 时出 157MB），
            # 所以要更大偏移才真正变小；② p7+uhq 会改变 QP 语义（同 qp25 体积只有
            # p5 的一半），必须同时压低 QP 才补得回来——这是「慢」档的关键。
            # 码控用 constqp 不用 VBR+cq：本机这版 ffmpeg 上 `-rc vbr -cq N -b:v 0`
            # 四档输出字节级相同（参数根本没吃住），constqp 才真正生效。
            if cfg.speed == "slow":
                _p, _tune, _mp, _off = "p7", "uhq", "fullres", -5
            elif cfg.speed == "veryfast":
                _p, _tune, _mp, _off = "p1", "hq", "disabled", 8
            else:
                _p, _tune, _mp, _off = "p5", "hq", "qres", 1
            _qp = max(1, min(51, int(enc_crf) + _off))
            # 10bit 只在「保留 HDR」时用：此时 vf 输出 yuv420p10le，profile 必须 main10，
            # 否则 NVENC 直接拒收；其余情况 vf 输出 8bit，用 main 更兼容
            _prof = "main10" if keep_hdr else "main"
            # 空间 AQ 打开、时间 AQ 不开：两者同时开会互相抢比特分配
            args += ["-c:v", nvenc_name(v_mode), "-rc", "constqp",
                     "-qp", str(_qp), "-preset", _p, "-tune", _tune,
                     "-multipass", _mp, "-spatial-aq", "1"]
            if v_mode == "h264":
                args += ["-profile:v", "high"]
                codec_tail = "H264-GPU"
            else:
                args += ["-profile:v", _prof]
                codec_tail = "H265-GPU"
        elif v_mode == "h264":
            args += ["-c:v", "libx264", "-crf", str(enc_crf),
                     "-preset", cfg.speed, "-profile:v", "high"]
            codec_tail = "H264"
        elif v_mode == "av1":
            args += ["-c:v", "libsvtav1", "-crf", str(enc_crf),
                     "-preset", {"veryfast": "10", "medium": "8",
                                 "slow": "6"}.get(cfg.speed, "8")]
            codec_tail = "AV1"
        else:
            params = ["log-level=error"]
            if keep_hdr:
                # 色彩标记必须走 x265 自己的参数，否则 VUI 里是空的，播放器当成 SDR 显示成灰片
                if (info.get("transfer") or "") == "arib-std-b67":
                    params += ["colorprim=bt2020", "transfer=arib-std-b67",
                               "colormatrix=bt2020nc", "hdr-opt=1"]
                else:
                    params += ["colorprim=bt2020", "transfer=smpte2084",
                               "colormatrix=bt2020nc", "hdr10=1"]
            args += ["-c:v", "libx265", "-crf", str(enc_crf),
                     "-preset", cfg.speed, "-x265-params", ":".join(params)]
            codec_tail = "H265"
        if keep_hdr:
            # 容器层也写一遍，ffprobe / 播放器先看这里
            args += ["-color_primaries", "bt2020",
                     "-color_trc", info.get("transfer") or "smpte2084",
                     "-colorspace", "bt2020nc", "-pix_fmt", "yuv420p10le"]
            codec_tail += "-HDR"
    else:
        args += ["-c:v", "copy"]
        codec_tail = "复制"

    # HEVC 塞进 MP4 时一定要写明标签：iOS/Safari 只认 hvc1，hev1 会黑屏
    out_is_hevc = (v_mode == "h265") or (v_copy and vcodec_src == "hevc")
    if container == "mp4" and out_is_hevc:
        if color == "dv" and src_dv:
            # 杜比视界的 mp4 要标成 dvh1（源本来就是 dvh1/dvhe 就跟着源）
            tag = info.get("dv_tag") or "dvh1"
            args += ["-tag:v", tag]
            codec_tail += "-" + tag
        else:
            args += ["-tag:v", cfg.tag]
            codec_tail += "-" + cfg.tag

    # ---- 音频
    if a_mode == "none":
        args += ["-an"]
        audio_tail = "无音轨"
    elif a_copy:
        args += ["-map", "0:a?", "-c:a", "copy"]
        audio_tail = "复制"
    else:
        enc = a_mode if a_mode in AUDIO_ENCODERS else "aac"
        args += ["-map", "0:a?"] + AUDIO_ENCODERS[enc]
        br_used = None
        if enc not in AUDIO_LOSSLESS:
            # cfg.abitrate <= 0 表示「原码率」：跟源一样（超上限才收口）
            br_used = audio_target_br(enc, cfg.abitrate, info, notes)
            args += ["-b:a", "%dk" % br_used]
        chmode = getattr(cfg, "chmode", "keep")
        want = {"stereo": 2, "5.1": 6}.get(chmode)
        limit = AUDIO_MAX_CH.get(enc)
        asr = int(info.get("asr") or 0)
        if enc == "aac" and asr > 96000:
            notes.append("源采样率 %d Hz，AAC 编码器最高 96 kHz，会降到 96 kHz" % asr)
        if auto_audio and acodec_src and not all(
                x["codec"] in AUTO_KEEP_AUDIO for x in tr):
            bad = [ACODEC_CN.get(x["codec"], (x["codec"] or "?").upper())
                   for x in tr if x["codec"] not in AUTO_KEEP_AUDIO]
            notes.append("声音是 %s，转成 AAC（浏览器不一定认这种音轨）"
                         % "/".join(dict.fromkeys(bad)))

        def track_args(j, st, tag):
            """这一条音轨自己的声道处理：超上限就 -ac，布局不标准就 -channel_layout。"""
            sch = _int(st.get("channels"))
            if limit and sch > limit:
                notes.append("有一条 %d 声道音轨，%s 最多 %d 声道，已按上限输出" %
                             (sch, AUDIO_CN[enc], limit))
                return ["-ac%s" % tag, str(limit)]
            if enc == "aac":
                # 别让 ffmpeg 把 5.1(side) 写成 PCE：Chromium 系浏览器的 MSE
                # 会拒收整段 init，转出来的 mp4 在网页里黑屏（见上）
                lay = aac_target_layout(st)
                if lay:
                    return ["-channel_layout%s" % tag, lay]
            return []

        if want:
            if limit and want > limit:
                want = limit          # AC-3/DTS 最多 5.1，MP3 只能立体声
                notes.append("%s 最多 %d 声道，已按上限输出" % (AUDIO_CN[enc], limit))
            args += ["-ac", str(want)]
        elif len(tr) > 1:
            for j, st in enumerate(tr):       # 多音轨：逐条处理，别互相带累
                args += track_args(j, st, ":a:%d" % j)
        elif tr:
            args += track_args(0, tr[0], "")
        # tr 为空 = 源根本没有音轨。这时选了「AAC」之类的编码也会走进来
        # （自定义面板里声音是明确值，不是 auto），原来直接 tr[0] 就 IndexError，
        # 界面一刷新就炸。没音轨自然没有声道可处理，什么都不加就行。
        if enc in AUDIO_LOSSLESS:
            audio_tail = AUDIO_CN[enc]
        else:
            audio_tail = "%s %dk" % (AUDIO_CN[enc], br_used or 0)
        audio_tail += {2: " 立体声", 6: " 5.1"}.get(want, "")
        if want is None and ch > 2:
            audio_tail += " %d 声道" % ch     # 跟着源走多少声道，界面上写清楚
        if not tr:
            audio_tail = "无音轨"             # 源连音轨都没有，别说「转成 AAC 192k」

    if container == "mp4" and a_mode != "copy" and a_mode not in ("none", "auto") \
            and a_mode not in MP4_AUDIO_ENC_OK:
        warn.append("MP4 装不下 %s 音轨；换成 MKV，或把声音换成 AAC / AC-3 / E-AC-3。"
                    % AUDIO_CN.get(a_mode, a_mode))

    # ---- 字幕封装
    keep = []
    if burn_sub is None:
        keep = sub_chosen
        if container == "mp4":
            text = [x for x in keep if x["text"]]
            if len(text) != len(keep):
                notes.append("MP4 装不下图形字幕，丢了 %d 条" % (len(keep) - len(text)))
            keep = text
        for x in keep:
            args += ["-map", "0:s:%d" % x["ord"]]
        if keep:
            args += ["-c:s", "copy" if container == "mkv" else "mov_text"]
    if burn_sub is not None:
        sub_tail = "字幕烧进画面"
    elif not subs_list:
        sub_tail = ""
    elif sub_mode == "none":
        sub_tail = "不保留字幕"
    elif keep:
        sub_tail = "字幕 %d 条%s" % (len(keep), "（中文）" if sub_mode == "zh" else "")
    else:
        sub_tail = "无字幕可留"

    # ---- 小提示（不拦人，只是说明代价）
    if not reencode:
        notes.append("视频不重新编码，画面零损失")
    if reencode and src_hdr and tonemap:
        notes.append("HDR 转成 SDR，普通屏幕不发灰")
    if src_dv and tonemap and not libplacebo_ok():
        notes.append("这台机器缺 Vulkan，杜比视界转 SDR 的色彩可能偏")
    if color == "dv" and src_dv:
        notes.append("杜比视界动态元数据原样保留")
    if reencode and src_bits > 8:
        notes.append("源是 %d-bit，转成 8-bit（老设备 / 浏览器更稳）" % src_bits)
    if reencode and v_mode == "h264" and vcodec_src == "hevc":
        notes.append("HEVC 重压成 H.264，体积会变大")
    if reencode and v_mode == "h265":
        notes.append("HEVC 省体积，但 Win10 需装 HEVC 扩展")
    if container == "mkv":
        notes.append("MKV 在 iOS / Safari 上不能播")
    if container == "mp4" and not reencode:
        notes.append("已加 faststart，边下边播不用等整段下完")

    return {"args": args, "ext": ext, "suffix": "." + codec_tail,
            "notes": notes, "warn": warn, "reencode": reencode,
            "height": height, "tonemap": tonemap, "auto_note": auto_note,
            "color": color, "src_dv": src_dv, "src_hdr": src_hdr,
            "vcodec_out": v_mode, "acodec_out": a_mode, "crf": crf,
            "audio_tail": audio_tail, "sub_tail": sub_tail}


def estimate(info, cfg, plan):
    """粗略预估输出大小与耗时（只用于给用户一个心理准备）。"""
    dur = info["duration"] or 0
    if not dur:
        return "", ""
    if not plan["reencode"]:
        size = info["size"] * 0.999
        secs = max(3, dur * 0.02)
    else:
        # crf 到码率没有什么准公式，按「1080p H.264 CRF20≈4Mbps、HEVC≈2Mbps」外推
        px = (info["width"] * info["height"]) or 1920 * 1080
        cap = plan.get("height") or info["height"] or 1080
        scale = min(1.0, (cap / float(info["height"] or cap)) ** 2) if plan.get("height") else 1.0
        v_out = plan.get("vcodec_out") or "h264"
        base = {"h265": 2.2, "av1": 1.8}.get(v_out, 4.4) * (px / float(1920 * 1080)) * scale
        crf = plan.get("crf")
        crf = 20 if crf is None else int(crf)   # CRF 0 是合法无损值，别被 or 吞掉
        base *= 2 ** ((20 - crf) / 6.0)
        size = base * 1e6 / 8 * dur
        speed_k = {"veryfast": 2.4, "medium": 1.0, "slow": 0.5}.get(cfg.speed, 1.0)
        secs = dur * {"h265": 0.55, "av1": 1.1}.get(v_out, 0.35) / speed_k
        secs *= max(0.5, (px / float(1920 * 1080)))
    return "约 %s" % _fmt_mb(size), fmt_eta(secs)


def fmt_eta(sec):
    sec = int(max(0, sec))
    if sec >= 3600:
        return "%d 小时 %02d 分" % (sec // 3600, sec % 3600 // 60)
    if sec >= 60:
        return "%d 分 %02d 秒" % (sec // 60, sec % 60)
    return "%d 秒" % sec


# ---------------------------------------------------------------- 输出路径
def output_path(info, plan):
    src = Path(info["path"])
    stem = src.stem
    # 别把自己上次的产物再当输入（列表里已经过滤，这里再兜一层）
    changed = True
    while changed:                 # 反复剥，兼容 xxx.H264.H264(2) 这种多层后缀
        changed = False
        for tag in OUT_TAGS:
            if stem.endswith(tag):
                stem = stem[: -len(tag)]
                changed = True
    target = src.with_name(stem + plan["suffix"] + plan["ext"])
    if target.resolve() == src.resolve():
        target = src.with_name(stem + ".out" + plan["ext"])
    n = 2
    while target.exists():
        target = src.with_name("%s%s(%d)%s" % (stem, plan["suffix"], n, plan["ext"]))
        n += 1
    return target


def collect_files(targets):
    """把「文件或文件夹」列表摊平成视频文件列表，跳过本工具自己的产物。"""
    own = OUT_TAGS                        # 产物形如 xxx.复制-hvc1.mp4 / xxx.H264(2).mp4
    files = []
    for t in targets:
        p = Path(t)
        if p.is_dir():
            for f in sorted(p.rglob("*")):
                if f.suffix.lower() in VIDEO_EXT and not any(o in f.name for o in own):
                    if f not in files:
                        files.append(f)
        elif p.is_file() and p.suffix.lower() in VIDEO_EXT \
                and not any(o in p.name for o in own):
            if p not in files:
                files.append(p)
    return files


# ---------------------------------------------------------------- 断点续转
# 一次转完有个硬伤：中途取消/关窗口，已经转出来的几小时就白扔了（mp4 没法往后追加）。
# 所以要重压的活儿拆成一段一段转，每段单独成文件，转完一段记一笔；取消时已经转好的段
# 留在硬盘上，下次转同一个文件、同一套设置，就从没转完的那一段接着来。
# 只换封装（直接复制）的活儿本来就几秒到几十秒，一次跑完，不留断点。
CHUNK_SEC = 30.0          # 一段多长：断了最多白转这 30 秒
PARTIAL_KEEP_DAYS = 7     # 没人理会的断点最多留这么久，之后自动清掉


def partial_root():
    """断点数据放在 %LOCALAPPDATA%，不往用户的片库目录里塞临时文件。"""
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") \
        or str(Path.home() / ".cache")
    return Path(base) / "VideoTranscode" / "partial"


def _sig(cfg):
    """设置指纹：设置一变，之前的段就不能用了（画质/编码不同，拼起来是花的）。"""
    payload = json.dumps({k: getattr(cfg, k) for k in SETTING_FIELDS}, sort_keys=True)
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:12]


def job_dir(info, cfg):
    """同一个源文件 + 同一套设置 → 同一个断点目录。"""
    try:
        mtime = int(Path(info["path"]).stat().st_mtime)
    except OSError:
        mtime = 0
    key = "%s|%s|%s|%s" % (os.path.abspath(info["path"]).lower(),
                           info.get("size") or 0, mtime, _sig(cfg))
    return partial_root() / hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]


def _read_job(d):
    try:
        return json.loads((d / "job.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write_job(d, state):
    try:
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / "job.json.tmp"
        tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        os.replace(str(tmp), str(d / "job.json"))
    except OSError:
        pass


def chunk_count(d, ext):
    """已经转好的段数（从 0 连续数，中间缺一段就不算）。"""
    n = 0
    while (d / ("%05d%s" % (n, ext))).is_file():
        n += 1
    return n


def drop_job(d):
    shutil.rmtree(str(d), ignore_errors=True)


def drop_other_jobs(src):
    """清掉同一个源文件、别的设置留下的旧断点：成品都出来了，那些段用不上了。"""
    root = partial_root()
    if not root.is_dir():
        return
    target = os.path.abspath(str(src)).lower()
    for d in root.iterdir():
        if not d.is_dir():
            continue
        st = _read_job(d)
        if st and os.path.abspath(str(st.get("src") or "")).lower() == target:
            drop_job(d)


def lock_job(jd):
    """一个断点目录只让一个进程动：两个窗口同时转同一个文件会把段写花。

    返回文件对象（拿着锁，close 即释放）或 False（别人占着）。进程一死，系统的文件锁
    自动释放，不会留下卡死的「僵尸锁」。
    """
    try:
        jd.mkdir(parents=True, exist_ok=True)
        f = open(str(jd.parent / (jd.name + ".lock")), "a+b")
    except OSError:
        return None
    try:
        f.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return f
    except OSError as exc:
        try:
            f.close()
        except OSError:
            pass
        # 只管「被占用」这一种；其它意外情况放行，别把正常转码挡住
        if getattr(exc, "errno", None) in (13, 36, 11) or getattr(exc, "winerror", 0) in (33, 36):
            return False
        return None


def prune_partial(days=PARTIAL_KEEP_DAYS):
    """清掉放太久没人续的断点，免得白占硬盘。"""
    root = partial_root()
    if not root.is_dir():
        return
    deadline = time.time() - days * 86400
    for d in root.iterdir():
        try:
            if d.is_dir() and d.stat().st_mtime < deadline:
                drop_job(d)
            elif d.is_file() and d.suffix == ".lock" and d.stat().st_mtime < deadline:
                d.unlink()                  # 对应目录早清掉了，锁文件也留不久
        except OSError:
            pass


def chunk_bounds(dur, chunk=None):
    """重压时按固定时长切段：解码是逐帧的，切在哪就是哪，不用管关键帧。"""
    chunk = CHUNK_SEC if chunk is None else chunk
    if dur <= 0:
        return [(0.0, 0.0)]
    out, t = [], 0.0
    while t < dur - 0.05 and len(out) < 5000:
        nxt = min(dur, round(t + chunk, 3))
        out.append((round(t, 3), round(nxt - t, 3)))
        t = nxt
    return out or [(0.0, 0.0)]


# ---------------------------------------------------------------- 执行
def _run_ffmpeg(cmd, on_line=None, should_stop=None, is_paused=None, on_pause=None,
                paused_acc=None):
    """跑一条 ffmpeg：边跑边把 -progress 的输出喂出去，顺手响应取消/暂停。

    返回 (退出码, stderr)。
    """
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, encoding="utf-8", errors="replace",
                                creationflags=0x08000000 if os.name == "nt" else 0)
    except OSError as exc:
        return -1, str(exc)
    _LIVE_PROCS.add(proc)

    # stderr 必须边跑边读：攒多了管道写满，ffmpeg 会卡死（进度条停住不动就是这个）
    err_buf = []

    def _drain():
        try:
            err_buf.append(proc.stderr.read() or "")
        except Exception:
            pass

    t_err = threading.Thread(target=_drain, daemon=True)
    t_err.start()
    watch = _Watcher(proc, should_stop, is_paused, on_pause, paused_acc)
    watch.start()

    try:
        for line in proc.stdout:
            if on_line:
                on_line(line.strip())
    except Exception:
        pass
    proc.wait()
    t_err.join(2.0)
    watch.join(2.0)
    _LIVE_PROCS.discard(proc)
    return proc.returncode, (err_buf[0] if err_buf else "")


def _fail_log(log, stderr, src, rc):
    """把 ffmpeg 的原话留最后三行给人看；最后一句把原因并进去，界面上才看得到。"""
    lines = [x for x in (stderr or "").strip().splitlines() if x.strip()]
    for x in lines[-3:]:
        log("  " + x)
    why = lines[-1] if lines else "ffmpeg 没给出原因"
    if len(why) > 120:
        why = why[:117] + "…"
    log("失败（退出码 %d）：%s ｜ %s" % (rc, Path(src).name, why))


def _transcode_single(src, plan, out, dur, log, on_progress, should_stop, is_paused,
                      on_pause, paused_acc):
    """一次跑完：只换封装（直接复制）走的这条路，或者时长读不出来的文件。

    这种活儿几秒到几十秒就完了，不留断点；暂停照样能把进程挂起来。
    """
    ffmpeg = find_tool("ffmpeg")
    ext = plan["ext"]
    cmd = [ffmpeg, "-nostdin", "-y", "-hide_banner", "-loglevel", "error",
           "-i", str(src)] + plan["args"]
    if ext == ".mp4":
        cmd += ["-movflags", "+faststart"]
    cmd += ["-progress", "pipe:1", "-nostats", str(out)]

    t0 = time.time()
    speed_box = [0.0]

    def on_line(line):
        if line.startswith("speed="):
            try:
                speed_box[0] = float(line.split("=", 1)[1].strip().rstrip("x"))
            except ValueError:
                pass
            return
        if not line.startswith("out_time_us="):
            return
        try:
            us = int(line.split("=", 1)[1])
        except ValueError:
            return
        if dur <= 0 or us <= 0:
            return
        prog = min(0.999, us / (dur * 1e6))
        active = time.time() - t0 - paused_acc[0]
        eta = (active / prog - active) if prog > 0.01 else 0
        if on_progress:
            on_progress(prog, eta, speed_box[0])

    rc, stderr = _run_ffmpeg(cmd, on_line, should_stop, is_paused, on_pause, paused_acc)
    if should_stop and should_stop():
        if on_pause:
            on_pause(False)
        try:
            if out.exists():
                out.unlink()
        except OSError:
            pass
        log("已取消：这一段没转完的部分已丢掉（只换封装的活儿重跑一遍很快）")
        return False, None
    if rc == 0 and out.exists() and out.stat().st_size > 1024:
        if on_progress:
            on_progress(1.0, 0, speed_box[0])
        log("完成：%s（%s）" % (out.name, _fmt_mb(out.stat().st_size)))
        return True, out
    _fail_log(log, stderr, src, rc)
    try:
        if out.exists():
            out.unlink()
    except OSError:
        pass
    return False, None


def _transcode_chunked(src, info, cfg, plan, out, dur, jd, log, on_progress,
                        should_stop, is_paused, on_pause, paused_acc):
    """要重压的活儿：切段 → 逐段编码 → 合并。调用前必须已经拿到 jd 的锁。"""
    ffmpeg = find_tool("ffmpeg")
    ext = plan["ext"]

    def stop_now():
        return bool(should_stop and should_stop())

    state = _read_job(jd)
    if state is not None and (state.get("ext") != ext or state.get("sig") != _sig(cfg)
                              or not state.get("bounds")):
        drop_job(jd)                     # 设置改过 / 文件换过：旧段作废
        state = None
    if state is None:
        state = {"src": str(src), "ext": ext, "sig": _sig(cfg), "duration": dur,
                 "bounds": chunk_bounds(dur), "done": 0}
        _write_job(jd, state)
    bounds = [(float(a), float(b)) for a, b in state["bounds"]]
    total_chunks = len(bounds)
    done = min(chunk_count(jd, ext), total_chunks)

    log("输出：%s" % out.name)
    if total_chunks > 1:
        log("分 %d 段转（可以暂停；中途取消的话已转好的段会留着，下次接着转）" % total_chunks)
    if done:
        have = bounds[done][0] if done < total_chunks else dur
        log("接着上次的进度继续：已有 %d/%d 段（约 %s）"
            % (done, total_chunks, fmt_eta(have)))

    t0 = time.time()
    speed = 0.0
    for i in range(done, total_chunks):
        if stop_now():
            break
        # 段与段之间：停在这里等「继续」，不再白转
        announced = False
        while (is_paused and is_paused()) and not stop_now():
            if not announced and on_pause:
                on_pause(True)
                announced = True
            time.sleep(0.15)
        if announced and on_pause:
            on_pause(False)
        if stop_now():
            break

        start, length = bounds[i]
        part = jd / ("%05d%s" % (i, ext))
        tmp = jd / ("%05d.part%s" % (i, ext))
        cmd = [ffmpeg, "-nostdin", "-y", "-hide_banner", "-loglevel", "error"]
        if start > 0.001:
            cmd += ["-ss", "%.3f" % start]
        # 这一段从 start 开始，烧字幕要按源里的时间找字幕，所以把时间戳临时加回去
        cmd += ["-i", str(src)] + build_plan(info, cfg, start)["args"]
        if length > 0.001:
            cmd += ["-t", "%.3f" % length]
        cmd += ["-progress", "pipe:1", "-nostats", str(tmp)]

        speed_box = [speed]

        def on_line(line, start=start):
            if line.startswith("speed="):
                try:
                    speed_box[0] = float(line.split("=", 1)[1].strip().rstrip("x"))
                except ValueError:
                    pass
                return
            if not line.startswith("out_time_us="):
                return
            try:
                us = int(line.split("=", 1)[1])
            except ValueError:
                return
            if dur <= 0 or us <= 0:
                return
            prog = min(0.999, (start + us / 1e6) / dur)
            active = time.time() - t0 - paused_acc[0]
            eta = (active / prog - active) if prog > 0.01 else 0
            if on_progress:
                on_progress(prog, eta, speed_box[0])

        rc, stderr = _run_ffmpeg(cmd, on_line, should_stop, is_paused, on_pause,
                                 paused_acc)
        speed = speed_box[0]

        if stop_now():
            try:
                tmp.unlink()             # 半截的段不完整，留着也没用
            except OSError:
                pass
            break
        if rc == 0 and tmp.is_file() and tmp.stat().st_size > 512:
            try:
                os.replace(str(tmp), str(part))
            except OSError:
                pass
            state["done"] = i + 1
            _write_job(jd, state)
            continue
        _fail_log(log, stderr, src, rc)
        try:
            tmp.unlink()
        except OSError:
            pass
        return False, None

    if stop_now():
        if on_pause:
            on_pause(False)
        have = min(chunk_count(jd, ext), total_chunks)
        if have:
            log("已停止：%d/%d 段已保留，重新转这个文件会接着往下转" % (have, total_chunks))
        else:
            log("已停止：这一段还没转完，没有留下完整的段（下次从头开始）")
        return False, None

    # ---- 合并：只做复制（不重压），几秒到几十秒的事
    if total_chunks > 1:
        log("正在合并 %d 段…" % total_chunks)
    listfile = jd / "list.txt"
    try:
        lines = []
        for i in range(total_chunks):
            path = str(jd / ("%05d%s" % (i, ext))).replace("\\", "/")
            lines.append("file '%s'" % path.replace("'", "'\\''"))
        listfile.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except OSError as exc:
        log("合并清单写不出来：%s" % exc)
        return False, None

    cmd = [ffmpeg, "-nostdin", "-y", "-hide_banner", "-loglevel", "error",
           "-f", "concat", "-safe", "0", "-i", str(listfile),
           "-map", "0", "-c", "copy"]     # -map 0：字幕轨也要带上（默认映射会漏）
    if ext == ".mp4":
        cmd += ["-movflags", "+faststart"]
    cmd += [str(out)]
    rc, stderr = _run_ffmpeg(cmd, None, should_stop, is_paused, on_pause, paused_acc)
    if stop_now():
        if on_pause:
            on_pause(False)
        try:
            if out.exists():
                out.unlink()
        except OSError:
            pass
        log("已停止：%d 段都转好了，重新开始只差合并这一步" % total_chunks)
        return False, None
    if rc != 0 or not out.is_file() or out.stat().st_size < 1024:
        _fail_log(log, stderr, src, rc)
        try:
            if out.exists():
                out.unlink()
        except OSError:
            pass
        return False, None

    drop_job(jd)                       # 成了就把断点清掉，别占地方
    drop_other_jobs(src)               # 同一个片子别的设置留下的旧段也一起清
    if on_progress:
        on_progress(1.0, 0, speed)
    log("完成：%s（%s）" % (out.name, _fmt_mb(out.stat().st_size)))
    return True, out


def transcode(src, info, cfg, on_progress=None, on_log=None, should_stop=None,
              is_paused=None, on_pause=None):
    """转一个文件：切段 → 逐段编码 → 合并。支持暂停/继续，取消后已转好的段留着。

    on_progress(0-1, 剩余秒, 速度×)；
    should_stop() 为真就停（已转好的段留在硬盘上，下次接着转）；
    is_paused() 为真就把 ffmpeg 挂起（不重跑、不丢进度）；
    on_pause(True/False) 在真正挂起/放开时通知界面。
    返回 (是否成功, 输出路径或None)。
    """
    ffmpeg = find_tool("ffmpeg")

    def log(msg):
        if on_log:
            on_log(msg)

    def stop_now():
        return bool(should_stop and should_stop())

    if not ffmpeg:
        log("找不到 ffmpeg.exe，请放到程序同目录或 bin\\ 目录。")
        return False, None
    if info is None:
        log("读不出这个文件的信息：%s" % Path(src).name)
        return False, None

    plan = build_plan(info, cfg)
    dur = float(info["duration"] or 0)
    out = output_path(info, plan)
    paused_acc = [0.0]

    # ---- 只换封装 / 时长读不出来：一次跑完，不留断点
    if not plan["reencode"] or dur <= 0:
        log("输出：%s" % out.name)
        if not plan["reencode"]:
            log("只换封装不重压，一次跑完（这种活儿不重跑，几秒到几十秒）")
        return _transcode_single(src, plan, out, dur, log, on_progress, should_stop,
                                 is_paused, on_pause, paused_acc)

    # ---- 要重压：分段，能暂停、能断点续转
    jd = job_dir(info, cfg)
    hold = lock_job(jd)          # 同一个文件不许两个窗口同时转（会把段写花）
    if hold is False:
        log("这个文件正在另一个窗口里转，等那边跑完再来（或者先把那个窗口关掉）")
        return False, None
    try:
        return _transcode_chunked(src, info, cfg, plan, out, dur, jd, log,
                                  on_progress, should_stop, is_paused, on_pause,
                                  paused_acc)
    finally:
        if hold:
            try:
                hold.close()
            except OSError:
                pass


# ---------------------------------------------------------------- 命令行
def main(argv):
    if not argv:
        print("用法：core.py 视频或文件夹 [...]")
        return 1
    files = collect_files(argv)
    if not files:
        print("没有找到视频。")
        return 1
    cfg = Settings()
    ok = 0
    for i, f in enumerate(files):
        print("\n[%d/%d] %s" % (i + 1, len(files), f.name))
        info = probe(f)
        if info:
            print("  源：" + describe(info))
        good, _ = transcode(f, info, cfg, on_log=lambda m: print("  " + m))
        ok += 1 if good else 0
    print("\n完成 %d/%d" % (ok, len(files)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
