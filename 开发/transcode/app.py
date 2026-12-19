# -*- coding: utf-8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 初柊
# 本程序是自由软件，按 GNU 通用公共许可证第 3 版或更高版本分发；不提供任何担保。
"""视频转码工具（图形界面）。

左边丢文件，右边挑「想要什么效果」，底部实时显示这条流水线会做什么。
不需要记 ffmpeg 命令。
"""
import os
import sys
import queue
import time
import threading
import tkinter as tk
from pathlib import Path

import customtkinter as ctk
from tkinter import filedialog, messagebox
from tkinterdnd2 import TkinterDnD, DND_FILES

import core

# ---------------------------------------------------------------- 配色
# 配色：整体是浅色，但层次要分得开。原来 BG(#f2f4f8) / SURFACE(#fff) / LINE(#e6eaf1)
# 三者差值只有几个色阶，卡片、边框、内部分区糊成一片白，用户原话「一眼望过去
# 一整片都是白色的」。这里把背景压深、边框加深，让「卡片浮在底色上」这层关系显出来。
BG = "#e9eef6"          # 窗口底色：比白色明显深一档，白卡片才立得住
SURFACE = "#ffffff"     # 卡片
LINE = "#b9c6d9"        # 卡片/控件边框：可见的边界，但不到刺眼
# 大卡片（左栏 / 右栏 / 底部）的轮廓线：比控件边框深一档、用 2px 宽。
# 1px 的 #b9c6d9 在 233,238,246 的底色上只有 48 个色阶差，屏幕上就是「一条淡线」；
# 而且 customtkinter 的圆角描边是一条粗多边形折线（joinstyle=round），在四个
# 「虚拟拐点」（角半径处）会被内侧填充吃掉几个像素，表现为线条中间断一截。
# 加宽到 2px 后那条 4px 的凹陷也还能留下 1px 实线，线条才是通的。
CARD_LINE = "#93a7c2"
SOFT = "#f0f4fa"        # 卡片内部的次级底色（细节面板等）
TEXT = "#16202e"
MUTED = "#6f7a90"
ACCENT = "#2f6ce5"
ACCENT_D = "#2358c0"
ACCENT_L = "#eef3ff"
ACCENT_BORDER = "#b9cdfb"
WARN = "#a8500a"
WARN_BG = "#fff6ed"
WARN_LINE = "#f5d8bb"
GREEN = "#128a54"
RED = "#c0392b"

FONT = "Microsoft YaHei UI"


def F(size, bold=False):
    return ctk.CTkFont(family=FONT, size=size, weight="bold" if bold else "normal")


# 画质滑杆每一档的大白话
CRF_WORDS = [
    (16, "接近原片"), (18, "视觉无损"), (20, "很清晰"), (22, "略有损失"),
    (24, "明显变小"), (26, "画质一般"), (28, "能看就行"),
]

PRESETS = [
    {"key": "compat", "title": "谁都能播",
     "desc": "MP4 + H.264 + AAC，分辨率不动。\nH.264 源不重压。\n"
             "有 N 卡可开显卡加速，快 10 倍+"},
    {"key": "custom", "title": "自定义",
     "desc": "自己定容器、编码、显卡加速、hvc1/hev1 标签、\n画质、分辨率、HDR 与音轨"},
]


HELP_SECTIONS = [
    ("转换标准", [
        ("谁都能播", "MP4 + H.264 + AAC，分辨率不动。源已是 H.264 且 8-bit 就只换封装、"
                     "不重压；否则按原分辨率重压，HDR 转成 SDR，高色深（10/12-bit）压成 8-bit。\n"
                     "声音：AAC / MP3 原样带走；AC-3、E-AC-3、DTS、TrueHD、ALAC 和带 PCE 的 AAC "
                     "一律转 AAC。声道跟着源走，最多 5.1（7.1 会降到 5.1）；5.1(side) 只把标签"
                     "改成标准 5.1、不动声道。采样率原样不变。"),
        ("自定义", "所有参数自己定。"),
        ("单个文件", "点一下文件行选中它，之后改的设置只作用于这个文件，行上会标「单独」；"
                     "再点一次取消选中，改的就是全部。"),
    ]),
    ("显卡加速（N 卡）", [
        ("是什么", "把编码交给显卡做（NVENC），不占 CPU。同一部片比 CPU 快 10 倍以上"
                   "（1080p 实测快 22 倍）。"),
        ("怎么开", "「视频编码」右边有个「显卡加速」开关，拨开就是。只对 H.264 / HEVC 有效；"
                   "AV1 在 30 系及更早的显卡上没有编码器，会自动走 CPU。"),
        ("画质会不会变差", "看「速度」这一档：\n"
                           "· 快 —— 体积最小（约 CPU 的 1/4），画质明显降\n"
                           "· 均衡 —— 日常够用，体积约 CPU 的一半\n"
                           "· 慢 —— 画质追平甚至略超 CPU，体积大 10% 左右\n"
                           "所以「既要快又要好」就选：显卡加速 + 速度「慢」。"),
        ("文件怎么区分", "输出文件名会带 .H265-GPU / .H264-GPU，和 CPU 转的一眼能分开。"),
        ("为什么一起看不用显卡", "一起看和在线播放是「只换容器、不重编码」，视频根本没有编码这一步，"
                                 "开显卡只会让画质变差、速度变慢。"),
        ("没有 N 卡怎么办", "开关会置灰，自动走 CPU。AMD / Intel 的硬件编码暂不支持。"),
    ]),
    ("每一项是什么意思", [
        ("容器", "MP4 哪儿都能放；MKV 功能多，但苹果设备不认。"),
        ("视频编码", "直接复制＝不重压、零损失；H.264 最通用；HEVC 省一半体积；"
                     "AV1 再省两三成，但老设备放不了。\n"
                     "右边那个「显卡加速」开关是另一回事：它不是编码格式，而是「用 CPU 还是用显卡编」。"),
        ("标签", "只在输出 HEVC 时出现。hvc1 是 iOS / Safari 唯一认的，hev1 其余平台多数能放，"
                 "画面完全一样，只决定能不能播。"),
        ("画质", "质量档，不是分辨率也不是码率。数字越小越清晰、文件越大，18 约等于视觉无损。"
                 "三种编码的刻度不同，内部会换算，观感接近。"),
        ("速度", "编码花多少时间。CPU 模式下：慢＝同画质体积更小、更耗时；快＝更快、体积略大。\n"
                 "开了显卡加速后，这三档实际调的是「体积 ↔ 画质」：慢＝画质最好（能追平 CPU），"
                 "快＝最省体积。"),
        ("分辨率", "只会往下缩，不会放大。"),
        ("色彩", "自动＝HDR / 杜比视界转 SDR（三端最稳）；保留 HDR 需要 HEVC，"
                 "杜比视界的动态层会丢；杜比视界只能直接复制，输出 MP4。"),
        ("声音", "「谁都能播」里只保留 AAC / MP3（原样复制），其它音轨一律转 AAC，"
                 "声道跟源走、最多 5.1，采样率不变；多音轨各按自己的声道处理"
                 "（评论轨不会被撑成 5.1）。\n"
                 "自定义时可选：直接复制 / AAC / AC-3 / E-AC-3 / DTS / TrueHD / FLAC / ALAC / "
                 "Opus / MP3 / PCM / 去掉。码率按格式给候选，也可以直接在框里输入（例如 512k），"
                 "超出这种格式上限会自动压回上限；无损格式不需要码率。"
                 "MP4 只能装 AAC、AC-3、E-AC-3、ALAC、Opus、MP3；"
                 "DTS、TrueHD、FLAC、PCM 要用 MKV。"),
        ("声道", "跟随源 / 5.1 / 立体声；只有重编码音频时才能改。"),
        ("字幕", "保留 / 只留中文 / 烧进画面 / 不保留。MKV 原样封装；MP4 会转成 mov_text，"
                 "图形字幕（PGS、DVD）装不下会被丢掉；烧进画面必须重编码，且字幕不再单独保留。"),
    ]),
    ("选项为什么会不见", [
        ("", "不重编码（直接复制）时，画质、速度、分辨率、色彩都没有意义。"),
        ("", "源不是 HDR / 杜比视界，就没有「色彩」这一行。"),
        ("", "源最高 720p，就没有 1080p 档；更小的源连分辨率这一行都没有。"),
        ("", "源最多 2 声道，就没有 5.1；源没有音轨，声音和声道都不显示。"),
        ("", "输出不是 HEVC，就没有「标签」这一行。"),
    ]),
    ("其它", [
        ("输出", "放在源文件旁边，原片不动；重名自动加 (2)(3)。"),
        ("暂停 / 继续", "转到一半可以点「暂停」，编码会原地挂起，点「继续」接着跑，不从头再来。"),
        ("取消 / 断点", "「取消」只是停手：已经转好的部分留着（最多丢掉正在转的那 30 秒）。"
                       "下次把同一个文件拖进来、设置没改，就从断的地方接着转；"
                       "改过设置会从头转（画质不同，段拼不到一起）。"),
        ("断点放哪", "转码中的分段暂存在 %LOCALAPPDATA%\\VideoTranscode，"
                     "转完自动删掉；7 天没续的也会自动清理；同一个片子换设置重转，"
                     "旧设置留下的段会在新的一次转完后一起清掉。"),
        ("字幕", "MKV 原样保留；MP4 不带字幕轨道。"),
        ("批量", "整批共用一套设置；「谁都能播」会按每个文件各自判断。"),
        ("隐私", "全程本地处理，不上传。"),
    ]),
]


def icon_path():
    """开发时在同一目录，打包后 onefile 会解压到 _MEIPASS。"""
    for base in (core.app_dir(), Path(getattr(sys, "_MEIPASS", core.app_dir()))):
        p = base / "transcode.ico"
        if p.is_file():
            return p
    return None


# 音频：编码 -> 界面文字 / 码率候选
AUDIO_CODECS = [
    ("copy", "直接复制"), ("aac", "AAC"), ("ac3", "AC-3"), ("eac3", "E-AC-3"),
    ("dts", "DTS"), ("truehd", "TrueHD"), ("flac", "FLAC"), ("alac", "ALAC"),
    ("opus", "Opus"), ("mp3", "MP3"), ("pcm", "PCM"), ("none", "去掉"),
]
AUDIO_LABEL = dict(AUDIO_CODECS)
AUDIO_CODE = {v: k for k, v in AUDIO_CODECS}
# 每个编码实测能接受的码率（都用 1 秒正弦跑过一遍，选了不会报错）
AUDIO_BR = {
    "aac":  [96, 128, 160, 192, 224, 256, 320, 384, 448, 512, 576, 640],
    "ac3":  [128, 160, 192, 224, 256, 320, 384, 448, 512, 576, 640],
    "eac3": [128, 192, 256, 320, 384, 448, 512, 640, 768, 1024, 1536],
    "dts":  [384, 512, 640, 768, 960, 1152, 1280, 1536, 1920, 2048, 3072],
    "opus": [64, 96, 128, 160, 192, 256, 320, 448, 512],
    "mp3":  [96, 128, 160, 192, 224, 256, 320],
}
AUDIO_BR_MAX = {k: max(v) for k, v in AUDIO_BR.items()}   # 自定义输入的上限
AUDIO_LOSSLESS = {"flac", "alac", "pcm", "truehd"}
AUDIO_MAX_CH = {"mp3": 2, "ac3": 6, "dts": 6, "eac3": 8}
MP4_AUDIO_ENC_OK = {"aac", "ac3", "eac3", "alac", "mp3", "opus"}


# 各平台播放要求：这张表就是「谁都能播」这个标准的依据
PLATFORM_ROWS = [
    ("Windows 10",
     "Edge：HEVC 走显卡硬解（无硬解才要装「HEVC 视频扩展」软解）；HDR 渲染会忽明忽暗",
     "Chrome：HEVC 走显卡硬解（无硬解才要装扩展）；HDR 正常；AV1 能软解，硬解要新显卡"),
    ("Android",
     "Chrome：HEVC、HDR 都正常",
     "Edge：HEVC 能播，但 HDR 画面暗部几乎看不清；AV1 能软解"),
    ("iOS / iPadOS",
     "只认 MP4 + hvc1 的 HEVC；标成 hev1 会一帧不出",
     "音轨必须 AAC；MKV 不能播；AV1 要 iOS 17 起（A17 Pro 才硬解）"),
]


HOW_TO_PICK = [
    "三端都不装任何东西就能播 → MP4 + H.264 + AAC（谁都能播）",
    "想省一半体积 → MP4 + HEVC + hvc1；Win10 那边要装 HEVC 扩展，或直接用 Chrome",
    "HDR 片源 → 转成 SDR 的 H.264 最稳；三端都支持 HDR 时才考虑保留",
]


def crf_word(v):
    best = ""
    for thr, word in CRF_WORDS:
        if v >= thr:
            best = word
    return best


class Row(object):
    """文件列表里的一行。点它表示「接下来改的设置只作用于这个文件」。"""

    def __init__(self, parent, path, info, on_remove, on_select, on_info):
        self.path = path
        self.info = info
        self.state = ""
        self.selected = False
        self.custom = False
        self.frame = ctk.CTkFrame(parent, fg_color=SURFACE, corner_radius=10,
                                  border_width=1, border_color=LINE)
        self.frame.grid(sticky="ew", pady=(0, 6), padx=1)
        self.frame.columnconfigure(0, weight=1)

        self.name = ctk.CTkLabel(self.frame, text=path.name, anchor="w", font=F(13),
                                 text_color=TEXT)
        self.name.grid(row=0, column=0, sticky="ew", padx=(12, 8), pady=(9, 0))
        self._full_name = path.name
        self._name_px = -1
        # 不再逐行绑 <Configure>：拖拽缩放时每个文件都会跑一次 font.measure
        # （截断循环最坏几十次测量），文件一多窗口就跟不上鼠标。
        # 改成由主窗口在缩放停下后统一调度（见 App._apply_resize）。
        self.frame.after_idle(self._fit_name)
        self.frame.after(80, self._fit_name)

        self.chip = ctk.CTkLabel(self.frame, text="单独", font=F(10), text_color=ACCENT_D,
                                 fg_color=ACCENT_L, corner_radius=6, width=34, height=18)
        self.chip.grid(row=0, column=1, sticky="e", padx=(0, 6), pady=(9, 0))
        self.chip.grid_remove()

        self.state_lbl = ctk.CTkLabel(self.frame, text="", anchor="e", font=F(12),
                                      text_color=MUTED, width=66)
        self.state_lbl.grid(row=0, column=2, sticky="e", pady=(9, 0))

        self.info_btn = ctk.CTkButton(
            self.frame, text="信息", width=42, height=24, corner_radius=6,
            fg_color="transparent", border_width=1, border_color="#b9c6d9",
            hover_color="#eef1f7", text_color="#4a5468", font=F(11),
            command=lambda: on_info(self.path))
        self.del_btn = ctk.CTkButton(
            self.frame, text="移出", width=42, height=24, corner_radius=6,
            fg_color="transparent", border_width=1, border_color="#b9c6d9",
            hover_color="#fdeeee", text_color="#79839a", font=F(11),
            command=lambda: on_remove(self.path))
        self.info_btn.grid(row=0, column=3, sticky="e", padx=(0, 6), pady=(8, 0))
        self.del_btn.grid(row=0, column=4, sticky="e", padx=(0, 10), pady=(8, 0))

        self.badge = ctk.CTkLabel(self.frame, text=core.describe(info), anchor="w",
                                  font=F(11), text_color=MUTED)
        self.badge.grid(row=1, column=0, columnspan=5, sticky="ew",
                        padx=(12, 10), pady=(0, 9))

        for w in (self.frame, self.name, self.badge, self.chip):
            w.bind("<Button-1>", lambda e: on_select(self.path))
            try:
                w.configure(cursor="hand2")
            except Exception:
                pass

    def set_state(self, text, color=MUTED):
        self.state_lbl.configure(text=text, text_color=color)
        # 空着的时候别占着 66px，把地方让给文件名
        if text:
            self.state_lbl.grid()
        else:
            self.state_lbl.grid_remove()

    def _fit_name(self):
        """名字太长就截断加省略号：直接切一半会让人以为文件名就长这样。"""
        width = self.name.winfo_width()
        if width < 40 or abs(width - self._name_px) < 2:
            return
        self._name_px = width
        text = self._full_name
        try:
            font = self.name.cget("font")      # 用它自己的字体量：CTkFont 是像素，不是磅
            avail = width - 4
            if font.measure(text) > avail:
                while text and font.measure(text + "…") > avail:
                    text = text[:-1]
                text = text.rstrip(" ._-") + "…"
        except Exception:
            pass
        if text != self.name.cget("text"):
            self.name.configure(text=text)

    def fit_name(self):
        """公开入口：主窗口缩放结束后统一调用（逻辑同 _fit_name，带宽度缓存）。"""
        self._fit_name()

    def paint(self, selected, custom):
        if selected != self.selected:
            self.selected = selected
            bg = ACCENT_L if selected else SURFACE
            self.frame.configure(border_color=ACCENT if selected else LINE,
                                 border_width=2 if selected else 1,
                                 fg_color=bg)
            edge = "#c6d7f5" if selected else "#b9c6d9"
            self.info_btn.configure(border_color=edge)
            self.del_btn.configure(border_color=edge)
        if custom != self.custom:
            self.custom = custom
            if custom:
                self.chip.grid()
            else:
                self.chip.grid_remove()


class App(ctk.CTk, TkinterDnD.DnDWrapper):
    def __init__(self, initial_files=None):
        super().__init__()
        self.TkdndVersion = TkinterDnD._require(self)

        self.default_cfg = core.Settings()   # 没选中文件时改的就是这份（全体默认）
        self.cfg = self.default_cfg          # 当前正在编辑的那一份
        self.file_cfg = {}                   # 路径 -> 单独设置
        self.selected = None                 # 当前选中的文件
        self.files = []            # [(Path, info)]
        self.rows = {}             # path -> Row
        self.preset_key = "compat"
        # 缩放相关：需要同步宽度的控件登记表 + 防抖任务句柄。
        # 拖拽缩放时不能每来一次 <Configure> 就重排一遍，攒到最后统一做。
        self._fit_inputs = []
        self._rz_job = None
        self.q = queue.Queue()
        self.worker = None
        self.stop_flag = False
        self.paused = False
        self.running = False
        self.outputs = []
        self.last_note = ""       # 内核最后一句提示（停止/取消时显示给人看）

        self.title("视频转码工具")
        w, h = 1120, 910
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        x = max(0, (sw - w) // 2)
        y = max(0, (sh - h) // 3)             # 略偏上，视觉上更稳
        self.geometry("%dx%d+%d+%d" % (w, h, x, y))
        self.minsize(1020, 700)
        self.configure(fg_color=BG)
        icon = icon_path()
        if icon:
            try:
                self.iconbitmap(str(icon))
            except Exception:
                pass

        self.grid_rowconfigure(1, weight=1)
        self.grid_columnconfigure(0, weight=0, minsize=468)
        self.grid_columnconfigure(1, weight=1)

        self._build_header()
        self._build_left()
        self._build_right()
        self._build_footer()

        self.drop_target_register(DND_FILES)
        self.dnd_bind("<<Drop>>", self._on_drop)
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        # 缩放：一个窗口级回调 + 防抖。子控件冒泡上来的 <Configure> 要过滤掉，
        # 否则每动一个控件都会当成一次窗口缩放。
        self.bind("<Configure>", self._on_resize, add="+")

        self.after(120, self._poll)      # 常驻轮询：探测结果、转码进度都走这里
        self.after(400, self._sync_scrollbars)   # 首帧之后把多余的滚动条收掉
        # 顺手清掉放太久没人续的断点（后台做，不挡界面）
        threading.Thread(target=core.prune_partial, daemon=True).start()
        # 先给界面一个默认选择（同时把控件状态同步成 cfg 的值）
        self._on_preset("compat")
        if initial_files:
            self._add_paths(initial_files)


    # ------------------------------------------------------------ 头部
    def _build_header(self):
        head = ctk.CTkFrame(self, fg_color="transparent")
        head.grid(row=0, column=0, columnspan=2, sticky="ew", padx=22, pady=(14, 8))
        head.grid_columnconfigure(0, weight=1)

        # 这里原来又放了一遍「⇄ 图标 + 视频转码工具」，和窗口标题栏完全重复——
        # 同一屏出现两次同一个图标和名称，很浪费空间也很怪。窗口标题栏已经有了，
        # 正文只留一句定位语，右侧放两个按钮。
        ctk.CTkLabel(head, text="把视频转成指定平台都能播放的格式",
                     font=F(12), text_color=MUTED, anchor="w").grid(
            row=0, column=0, sticky="w")

        right = ctk.CTkFrame(head, fg_color="transparent")
        right.grid(row=0, column=1, sticky="e")
        ctk.CTkButton(right, text="各平台播放要求", width=116, height=30, corner_radius=9,
                      fg_color=SURFACE, hover_color="#eef2f9", text_color="#4a5468",
                      border_width=1, border_color="#b9c6d9", font=F(11),
                      command=self._show_standards).pack(side="left")
        ctk.CTkButton(right, text="说明", width=62, height=30, corner_radius=9,
                      fg_color=SURFACE, hover_color="#eef2f9", text_color="#4a5468",
                      border_width=1, border_color="#b9c6d9", font=F(11),
                      command=self._show_help).pack(side="left", padx=(8, 0))

    # ------------------------------------------------------------ 左：文件
    def _build_left(self):
        # 这里原来是整块 CTkScrollableFrame。滚动区的内框只按内容高度撑开、
        # 不会拉满可视区，于是 grid 的 weight 全失效：底下的「mp4 / mkv…」
        # 脚注永远紧跟着上半截内容，看着就是「悬在左栏中间」，下面留一大片白。
        # 改成固定卡片 + 只有文件列表滚动：脚注钉在卡片底部，文件再多也只
        # 滚列表这一块，标题、拖拽区、按钮都不会跑。
        card = ctk.CTkFrame(self, fg_color=SURFACE, corner_radius=16,
                            border_width=2, border_color=CARD_LINE)
        card.grid(row=1, column=0, sticky="nsew", padx=(22, 8), pady=(0, 12))
        card.grid_columnconfigure(0, weight=1)
        card.grid_rowconfigure(3, weight=1)
        self.left = card

        top = ctk.CTkFrame(card, fg_color="transparent")
        top.grid(row=0, column=0, sticky="ew", padx=16, pady=(14, 8))
        top.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(top, text="① 选择视频", font=F(14, True), text_color=TEXT,
                     anchor="w").grid(row=0, column=0, sticky="w")
        self.count_lbl = ctk.CTkLabel(top, text="0 个文件", font=F(11),
                                      text_color=MUTED, anchor="e")
        self.count_lbl.grid(row=0, column=1, sticky="e")

        # 拖拽区
        self.drop = ctk.CTkFrame(card, fg_color="#f8faff", corner_radius=12,
                                 border_width=1, border_color=ACCENT_BORDER, height=108)
        self.drop.grid(row=1, column=0, sticky="ew", padx=16, pady=(0, 10))
        self.drop.grid_columnconfigure(0, weight=1)
        self.drop.grid_propagate(False)
        self.drop_icon = ctk.CTkLabel(self.drop, text="＋", font=F(26), text_color=ACCENT,
                                      height=30)
        self.drop_icon.grid(row=0, column=0, pady=(16, 0))
        self.drop_txt = ctk.CTkLabel(self.drop, text="把视频或文件夹拖到这里",
                                     font=F(13), text_color=TEXT)
        self.drop_txt.grid(row=1, column=0, pady=(2, 0))
        self.drop_sub = ctk.CTkLabel(self.drop, text="也可以点下面的按钮挑文件",
                                     font=F(11), text_color=MUTED)
        self.drop_sub.grid(row=2, column=0, pady=(0, 14))
        for w in (self.drop, self.drop_icon, self.drop_txt, self.drop_sub):
            w.bind("<Button-1>", lambda e: self._pick_files())
            w.configure(cursor="hand2")

        btns = ctk.CTkFrame(card, fg_color="transparent")
        btns.grid(row=2, column=0, sticky="ew", padx=16, pady=(0, 10))
        self._soft_btn(btns, "添加文件", self._pick_files, width=96).grid(row=0, column=0, padx=(0, 8))
        self._soft_btn(btns, "添加文件夹", self._pick_folder, width=104).grid(row=0, column=1, padx=(0, 8))
        self._soft_btn(btns, "清空", self._clear, width=60).grid(row=0, column=2)
        btns.grid_columnconfigure(3, weight=1)

        # 只有这一块滚动。全窗口仍然只有一根竖条（外面不再是滚动区了）。
        self.listbox = ctk.CTkScrollableFrame(card, fg_color=SURFACE,
                                              scrollbar_button_color="#c8d3e3",
                                              scrollbar_button_hover_color="#c8d1de")
        self.listbox.grid(row=3, column=0, sticky="nsew", padx=(9, 6), pady=(0, 4))
        self.listbox.grid_columnconfigure(0, weight=1)

        # 空列表提示浮在卡片中下部（也就是文件列表那块区域的正中）。
        # 滚动区的内框只按内容高度撑开，用 grid 排的话提示永远紧贴着顶部按钮，
        # 下面留一大片白——「悬着」的观感就是这么来的。place 是相对卡片定位的，
        # 不参与 grid 计算，所以不会影响上面的标题/拖拽区/按钮。
        self.empty_lbl = ctk.CTkLabel(card,
                                      text="还没有文件。\n把片子拖进这个窗口就行，\n文件夹也可以整个拖进来。",
                                      font=F(12), text_color="#a4adbe", justify="center")
        self._place_empty(True)

        ctk.CTkLabel(card, text="mp4 / mkv / mov / avi / webm / ts 等",
                     font=F(10), text_color="#a4adbe", anchor="w").grid(
            row=4, column=0, sticky="ew", padx=18, pady=(2, 10))

    def _place_empty(self, show=True):
        """显示 / 收起「还没有文件」提示。"""
        if show:
            # relx/rely 是相对整张卡片的：卡片上半截是固定高度的标题区，
            # 0.62 差不多正好落在文件列表那块的正中，窗口拉高也还是偏列表中间。
            self.empty_lbl.place(relx=0.5, rely=0.62, anchor="center")
        else:
            self.empty_lbl.place_forget()

    def _soft_btn(self, parent, text, cmd, width=90):
        return ctk.CTkButton(parent, text=text, command=cmd, width=width, height=30,
                             corner_radius=8, fg_color=SOFT, hover_color="#eef2f9",
                             text_color="#4a5468", border_width=1, border_color=LINE,
                             font=F(12))

    # ------------------------------------------------------------ 右：效果
    def _build_right(self):
        # 这张卡必须能滚：窗口最小高度 700 时，「自定义」把 9 行细节全展开
        # 会超出卡片下沿，而普通 CTkFrame 是直接裁掉的——最后那行「字幕」
        # 只露出半截、根本点不到。改成滚动区后滚一下就能到底，
        # 内容放得下时 `_sync_scrollbars()` 会把滚动条收起来。
        card = ctk.CTkScrollableFrame(self, fg_color=SURFACE, corner_radius=16,
                                      border_width=2, border_color=CARD_LINE,
                                      scrollbar_button_color="#c8d3e3",
                                      scrollbar_button_hover_color="#c8d1de")
        card.grid(row=1, column=1, sticky="nsew", padx=(8, 22), pady=(0, 12))
        card.grid_columnconfigure(0, weight=1)
        self.right = card

        head = ctk.CTkFrame(card, fg_color="transparent")
        head.grid(row=0, column=0, sticky="ew", padx=16, pady=(14, 2))
        head.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(head, text="② 转换标准", font=F(14, True), text_color=TEXT,
                     anchor="w").grid(row=0, column=0, sticky="w")


        grid = ctk.CTkFrame(card, fg_color="transparent")
        grid.grid(row=1, column=0, sticky="ew", padx=12, pady=(8, 4))
        grid.grid_columnconfigure(0, weight=1, uniform="p")
        grid.grid_columnconfigure(1, weight=1, uniform="p")

        self.preset_frames = {}
        for i, p in enumerate(PRESETS):
            f = ctk.CTkFrame(grid, fg_color=SOFT, corner_radius=12, border_width=1,
                             border_color=LINE, height=96)
            f.grid(row=i // 2, column=i % 2, sticky="nsew", padx=4, pady=4)
            f.grid_propagate(False)
            f.grid_columnconfigure(0, weight=1)
            t = ctk.CTkLabel(f, text=p["title"], font=F(12, True), text_color=TEXT,
                             anchor="w", justify="left")
            t.grid(row=0, column=0, sticky="ew", padx=12, pady=(12, 2))
            d = ctk.CTkLabel(f, text=p["desc"], font=F(10), text_color=MUTED,
                             anchor="nw", justify="left", wraplength=245)
            d.grid(row=1, column=0, sticky="new", padx=12, pady=(0, 10))
            for w in (f, t, d):
                w.bind("<Button-1>", lambda e, k=p["key"]: self._on_preset(k))
                w.configure(cursor="hand2")
                w.bind("<Enter>", lambda e, k=p["key"]: self._hover_preset(k, True))
                w.bind("<Leave>", lambda e, k=p["key"]: self._hover_preset(k, False))
            self.preset_frames[p["key"]] = {"frame": f, "title": t, "desc": d}

        # ---- 细节
        detail_head = ctk.CTkFrame(card, fg_color="transparent")
        detail_head.grid(row=2, column=0, sticky="ew", padx=16, pady=(14, 0))
        self.detail_head = detail_head
        detail_head.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(detail_head, text="③ 细节", font=F(14, True), text_color=TEXT,
                     anchor="w").grid(row=0, column=0, sticky="w")
        self.target_lbl = ctk.CTkLabel(detail_head, text="", font=F(11),
                                       text_color=ACCENT_D, anchor="e")
        self.target_lbl.grid(row=0, column=1, sticky="e")


        panel = ctk.CTkFrame(card, fg_color=SOFT, corner_radius=12)
        panel.grid(row=3, column=0, sticky="ew", padx=12, pady=(8, 6))
        panel.grid_columnconfigure(0, weight=1)
        self.panel = panel
        def seg(values, **kw):
            """生成一个「拿行当父级」的分段按钮。"""
            def make(p):
                return ctk.CTkSegmentedButton(
                    p, values=values, command=self._ui_changed, font=F(12),
                    height=28, corner_radius=8, selected_color=ACCENT,
                    selected_hover_color=ACCENT_D, unselected_color="#ffffff",
                    unselected_hover_color="#eaeff8", text_color=TEXT, **kw)
            return make

        # ---- 布局：单列 + 三个分组（输出 / 画质 / 声音）
        # 原来是 12 行同款满宽按钮一路排下来，看不出主次、一屏塞满。
        # 试过两列，但 4 项分段按钮在半宽里会被压成「直/2/EV/V」，只能单列；
        # 改成「分组标题 + 合并声音三行」来减负：高度没涨，但分区一眼看得清。
        self.g_output = self._group(panel, "输出")
        self.r_container, self.seg_container = self._row(
            panel, "容器", seg(["MP4", "MKV"]))
        # 显卡开关挂在「视频编码」行尾：它不是一个编码选项，而是「用哪块芯片编」
        self.r_vcodec, self.seg_vcodec = self._row(
            panel, "视频编码", seg(["直接复制", "H.264", "HEVC", "AV1"]),
            extra=self._hw_switch)
        self.r_tag, self.seg_tag = self._row(panel, "标签", seg(["hvc1", "hev1"]))

        self.g_quality = self._group(panel, "画质")

        def quality(p):
            qf = ctk.CTkFrame(p, fg_color="transparent")
            qf.grid_columnconfigure(0, weight=1)
            self.slider = ctk.CTkSlider(qf, from_=16, to=30, number_of_steps=14,
                                        command=self._on_crf, height=18,
                                        button_color=ACCENT, button_hover_color=ACCENT_D,
                                        progress_color=ACCENT, fg_color="#b9c6d9")
            self.slider.grid(row=0, column=0, sticky="ew", padx=(0, 10))
            self.slider.bind("<ButtonRelease-1>",
                             lambda e: self._flush_refresh())
            self.crf_lbl = ctk.CTkLabel(qf, text="20 · 肉眼无损", font=F(11),
                                        text_color=MUTED, width=96, anchor="e")
            self.crf_lbl.grid(row=0, column=1, sticky="e")
            return qf

        self.r_crf, _ = self._row(panel, "画质", quality)
        self.r_speed, self.seg_speed = self._row(panel, "速度", seg(["快", "均衡", "慢"]))
        self.r_height, self.seg_height = self._row(
            panel, "分辨率", seg(["保持", "1080p", "720p", "480p"]))
        self.r_hdr, self.seg_color = self._row(
            panel, "色彩", seg(["自动", "转 SDR", "保留 HDR", "杜比视界"]))

        def dropdown(values, width=120):
            def make(p):
                return ctk.CTkOptionMenu(
                    p, values=values, command=self._ui_changed, width=width, height=28,
                    corner_radius=8, font=F(12), dropdown_font=F(12),
                    fg_color="#ffffff", text_color=TEXT,
                    button_color=ACCENT_L, button_hover_color="#dfe8fb",
                    dropdown_fg_color=SURFACE, dropdown_text_color=TEXT,
                    dropdown_hover_color=ACCENT_L)
            return make

        def combo(values, width=120):
            # 可输入的下拉：常见档位点一下就好，特殊码率（比如 512k）直接打进去
            def make(p):
                return ctk.CTkComboBox(
                    p, values=values, command=self._ui_changed, width=width,
                    height=28, corner_radius=8, font=F(12), dropdown_font=F(12),
                    fg_color="#ffffff", border_width=1, border_color="#b9c6d9",
                    button_color=ACCENT_L, button_hover_color="#dfe8fb",
                    text_color=TEXT, dropdown_fg_color=SURFACE,
                    dropdown_text_color=TEXT, dropdown_hover_color=ACCENT_L,
                    justify="left")
            return make

        self.g_sound = self._group(panel, "声音")

        def sound_row(p):
            """声音三件套合成一行：编码、码率、声道。
            原来各占一行、三个同款下拉/按钮，视觉上比实际需要重得多。"""
            f = ctk.CTkFrame(p, fg_color="transparent")
            f.grid_columnconfigure(2, weight=1)
            self.seg_audio = dropdown([lbl for _, lbl in AUDIO_CODECS], 132)(f)
            self.seg_audio.grid(row=0, column=0, padx=(0, 8))
            self.seg_br = combo(["原码率", "192k", "256k"], 108)(f)
            self.seg_br.grid(row=0, column=1, padx=(0, 8))
            self.seg_ch = seg(["跟随源", "5.1", "立体声"])(f)
            self.seg_ch.grid(row=0, column=2, sticky="ew")
            return f

        # 整行要留个引用：源没有音轨时，只把三个控件收起来会剩一个孤零零的
        # 「声音」标签挂在面板里（看着像东西丢了），得连整行一起收。
        self.r_sound, _ = self._row(panel, "声音", sound_row)
        # 合并后显隐仍各自独立：_show 直接作用在控件上，
        # grid_remove 之后再 grid() 会回到原来的位置
        self.r_audio = self.seg_audio
        self.r_br = self.seg_br
        self.r_ch = self.seg_ch
        # 手打码率后回车/移开焦点就生效。CTkComboBox.bind 绑不到输入框上，
        # 得直接拿它的 entry，否则打完字按回车没反应。
        _br_entry = getattr(self.seg_br, "_entry", None) or self.seg_br
        for _seq in ("<Return>", "<KP_Enter>", "<FocusOut>"):
            _br_entry.bind(_seq, lambda e: self._ui_changed())
        self.r_sub, self.seg_sub = self._row(
            panel, "字幕", seg(["保留", "只留中文", "烧进画面", "不保留"]))

        _end = getattr(panel, "_row_i", -1) + 1
        ctk.CTkLabel(panel, text="", height=1).grid(row=_end, column=0, pady=(0, 4))

    def _hw_switch(self, parent):
        """「视频编码」行尾的显卡开关（返回未布局的控件，由 _row 挂到右侧）。

        做成开关而不是编码里的一项：它不是「H.264 还是 HEVC」那种并列选择，
        而是「用 CPU 还是用显卡」，两者是正交的——混在一排里会让人以为要二选一。

        外面套一层浅色底：白色卡片上直接放一个开关，轨道和文字都太淡，
        和背景糊成一片（用户原话「完全和背景融为一体，看不见」）。
        """
        box = ctk.CTkFrame(parent, fg_color="#e6eefc", corner_radius=9,
                           border_width=1, border_color="#c2d2ea")
        self.hw_box = box
        self.sw_hw = ctk.CTkSwitch(
            box, text="显卡加速", command=self._ui_changed,
            font=F(12, True), text_color="#2e3849",
            progress_color=ACCENT,
            fg_color="#a6b4cb",              # 关闭时的轨道：再深一档，白底上才清楚
            button_color="#ffffff",
            button_hover_color="#ffffff",
            switch_width=40, switch_height=22,
            width=124, height=28)
        self.sw_hw.pack(padx=10, pady=4)
        return box

    def _on_resize(self, e=None):
        """窗口尺寸变了：只重置防抖计时器，拖拽过程中什么都不做。

        Tk 在拖拽时每秒能抛几十次 <Configure>；如果每次都去改控件宽度、
        跑字体测量，主线程就一直被占着，窗口自然跟不上鼠标。
        """
        if e is not None and e.widget is not self:
            return                      # 子控件的 Configure 冒泡上来，不算窗口缩放
        if self._rz_job:
            try:
                self.after_cancel(self._rz_job)
            except Exception:
                pass
        self._rz_job = self.after(140, self._apply_resize)

    def _apply_resize(self):
        """缩放停下后统一调一次：同步下拉/滑条宽度、重算文件名截断。"""
        self._rz_job = None
        # 1) 下拉 / 滑条：CTk 不会跟着格子拉伸，按所在行的当前宽度同步
        for w, rf in list(getattr(self, "_fit_inputs", [])):
            try:
                want = max(140, rf.winfo_width() - 86)
                if abs(int(w.cget("width")) - want) > 8:   # 阈值放大，减少重排
                    w.configure(width=want)
            except Exception:
                pass
        # 2) 文件名截断（每条只在自己宽度变了才真的测量）
        for row in list(getattr(self, "rows", {}).values()):
            try:
                row.fit_name()
            except Exception:
                pass
        self._sync_scrollbars()

    def _sync_scrollbars(self):
        """内容没超出可视区时把滚动条收起来。

        CTkScrollableFrame 的滚动条是常显的：列表空着、内容明明放得下，
        右边也挂着一根空竖条，看着像有东西没显示出来。这里按内容高度决定收放。
        """
        for sf in (getattr(self, "listbox", None), getattr(self, "right", None)):
            if sf is None:
                continue
            try:
                cv = sf._parent_canvas
                box = cv.bbox("all")
                need = bool(box) and (box[3] - box[1]) > cv.winfo_height() + 4
                bar = sf._scrollbar
                if need != bool(bar.winfo_manager()):
                    if need:
                        bar.grid()
                    else:
                        bar.grid_remove()
            except Exception:
                pass

    def _group(self, parent, text):
        """分组小标题（输出 / 画质 / 声音）。弱化成小字，只用来分块，不抢视觉。"""
        i = getattr(parent, "_row_i", -1) + 1
        parent._row_i = i
        lb = ctk.CTkLabel(parent, text=text, font=F(11, True),
                          text_color="#8a93a6", anchor="w")
        lb.grid(row=i, column=0, columnspan=3, sticky="w", padx=14, pady=(10, 0))
        return lb

    def _row(self, parent, label, factory, extra=None, hint=None):
        """在某个容器里加一行：左边标签，右边控件（控件由 factory 现场创建）。

        行号按父容器各自计数——两列布局里左右两列要各自从 0 往上排，
        共用一个计数器会让右边那列的行号跳到空格子里去。
        extra：右侧再挂一个附属控件（比如「视频编码」行尾的显卡开关）。
        """
        r = ctk.CTkFrame(parent, fg_color="transparent")
        i = getattr(parent, "_row_i", -1) + 1
        parent._row_i = i
        r.grid(row=i, column=0, sticky="ew", padx=14, pady=(6, 0))
        r.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(r, text=label, width=58, anchor="w", font=F(12),
                     text_color="#5a6478").grid(row=0, column=0, sticky="nw", pady=(4, 0))
        widget = factory(r)
        widget.grid(row=0, column=1, sticky="ew")
        if extra is not None:
            # 附属控件靠右、不拉伸：它在语义上是这一行的「开关」，不是并列选项
            r.grid_columnconfigure(2, weight=0)
            ex = extra(r)
            if ex is not None:
                ex.grid(row=0, column=2, padx=(10, 0), pady=(2, 0))
        # CTk 的滑杆 / 下拉不会跟着格子拉伸，需要在缩放后同步宽度。
        # 但不能在这里逐行绑 <Configure>：configure(width=) 会再触发布局、
        # 又冒一次 Configure，缩放时形成正反馈，窗口就「跟不上光标」。
        # 这里只登记，真正调整由 App._apply_resize 在缩放停下后统一做一次。
        if type(widget).__name__ in ("CTkSlider", "CTkOptionMenu", "CTkComboBox"):
            self._fit_inputs.append((widget, r))
        return r, widget

    # ------------------------------------------------------------ 底部
    def _build_footer(self):
        bar = ctk.CTkFrame(self, fg_color=SURFACE, corner_radius=16,
                           border_width=2, border_color=CARD_LINE)
        bar.grid(row=2, column=0, columnspan=2, sticky="ew", padx=22, pady=(0, 16))
        bar.grid_columnconfigure(0, weight=1)

        left = ctk.CTkFrame(bar, fg_color="transparent")
        # 下面留 14：这张卡是 sticky="ew"（高度跟着内容走），进度条没显示时
        # 这一块就是这个卡片的最后一行。不留底部空隙的话它会紧贴卡片下沿，
        # 而 CTkFrame 的「透明」其实是把父容器底色刷在自己的 canvas 上——
        # 于是白底把卡片那 2px 的下边框整条盖掉（用户看到的就是「下面这条没连」）。
        left.grid(row=0, column=0, sticky="ew", padx=16, pady=(14, 14))
        left.grid_columnconfigure(0, weight=1)

        self.summary = ctk.CTkLabel(left, text="", font=F(13), text_color=TEXT,
                                    anchor="w", justify="left", wraplength=620)
        self.summary.grid(row=0, column=0, sticky="w")

        self.detail_line = ctk.CTkLabel(left, text="", font=F(11), text_color=MUTED,
                                        anchor="w", justify="left", wraplength=620)
        self.detail_line.grid(row=1, column=0, sticky="w", pady=(2, 0))

        self.start_btn = ctk.CTkButton(bar, text="开始转码", command=self._start,
                                       width=132, height=42, corner_radius=11,
                                       font=F(14, True), fg_color=ACCENT,
                                       hover_color=ACCENT_D, text_color="#ffffff",
                                       # 禁用态：CTk 默认的 gray74 落在 #c3cddd 底上几乎看不见，
                                       # 远看就是一块没有字的灰条。换成比底色重一档的蓝灰。
                                       text_color_disabled="#78849a")
        self.start_btn.grid(row=0, column=1, rowspan=2, sticky="e",
                            padx=(10, 16), pady=(12, 0))
        self.cancel_btn = ctk.CTkButton(bar, text="取消", command=self._cancel,
                                        width=80, height=42, corner_radius=11,
                                        font=F(13), fg_color=SOFT, hover_color="#eef2f9",
                                        text_color="#4a5468", border_width=1,
                                        border_color=LINE)
        self.pause_btn = ctk.CTkButton(bar, text="暂停", command=self._toggle_pause,
                                       width=80, height=42, corner_radius=11,
                                       font=F(13), fg_color=SOFT, hover_color="#eef2f9",
                                       text_color="#4a5468", border_width=1,
                                       border_color=LINE)

        self.warn_lbl = ctk.CTkLabel(bar, text="", font=F(12), text_color=WARN,
                                     fg_color=WARN_BG, corner_radius=8, anchor="w",
                                     justify="left", wraplength=880)
        self.warn_lbl.grid(row=2, column=0, columnspan=3, sticky="ew", padx=16, pady=(8, 0))
        self.warn_lbl.grid_remove()

        self.prog_wrap = ctk.CTkFrame(bar, fg_color="transparent")
        self.prog_wrap.grid(row=3, column=0, columnspan=3, sticky="ew", padx=16, pady=(10, 14))
        self.prog_wrap.grid_columnconfigure(0, weight=1)
        self.bar = ctk.CTkProgressBar(self.prog_wrap, height=8, corner_radius=4,
                                      progress_color=ACCENT, fg_color="#e4e9f2")
        self.bar.grid(row=0, column=0, sticky="ew")
        self.bar.set(0)
        self.status = ctk.CTkLabel(self.prog_wrap, text="", font=F(11), text_color=MUTED,
                                   anchor="w")
        self.status.grid(row=1, column=0, sticky="w", pady=(4, 0))
        self.prog_wrap.grid_remove()

    # ------------------------------------------------------------ 文件操作
    def _on_drop(self, event):
        if self.running:
            return
        paths = self.tk.splitlist(event.data)
        self._add_paths(paths)

    def _pick_files(self):
        if self.running:
            return
        paths = filedialog.askopenfilenames(
            title="选择视频",
            filetypes=[("视频文件", " ".join("*" + e for e in sorted(core.VIDEO_EXT))),
                       ("所有文件", "*.*")])
        if paths:
            self._add_paths(paths)

    def _pick_folder(self):
        if self.running:
            return
        p = filedialog.askdirectory(title="选择文件夹")
        if p:
            self._add_paths([p])

    def _clear(self):
        if self.running:
            return
        self._reset_progress()
        for r in self.rows.values():
            r.frame.destroy()
        self.files.clear()
        self.rows.clear()
        self.file_cfg.clear()
        self.selected = None
        self._apply_selection()          # 回到「全体默认」，别继续改一个已删掉的文件
        self._refresh()

    def _reset_progress(self):
        """收掉上一次（已经跑完的）进度条和结果文字。

        进度区只在开始转码时 `grid()`，跑完没人收：清空列表后再加新文件，
        底下还挂着「全部完成 3/3 成功」和一条满格的进度条，跟当前这批文件
        完全没关系。文件列表一变就把它归零。
        """
        if self.running:
            return
        self.prog_wrap.grid_remove()
        self.bar.set(0)
        self.status.configure(text="")

    def _add_paths(self, paths):
        found = core.collect_files(paths)
        if not found:
            self._toast("没找到视频文件（支持 mp4 / mkv / mov / avi / webm 等）")
            return
        self._reset_progress()
        first_time = not self.files
        pending = []
        for f in found:
            if any(str(f) == str(x[0]) for x in self.files):
                continue
            self.files.append((f, None))
            row = Row(self.listbox, f, None, self._remove, self._select, self._show_info)
            row.badge.configure(text="读取中…")
            self.rows[str(f)] = row
            pending.append(f)
        self._refresh()
        if first_time and self.files:
            self._auto_preset()
        if pending:
            # ffprobe 每个文件要几十毫秒，几十个文件同步跑就会把界面冻住
            threading.Thread(target=self._probe_worker, args=(pending,),
                             daemon=True).start()

    def _probe_worker(self, paths):
        for f in paths:
            try:
                info = core.probe(f)
            except Exception:
                info = None
            self.q.put(("probe", str(f), info))

    def _select(self, path):
        if self.running:
            return
        key = str(path)
        self.selected = None if self.selected == key else key
        self._apply_selection()
        self._refresh()

    def _apply_selection(self):
        """把 self.cfg 指向当前目标：选中的文件，或者全体默认。

        只是「点开看看」不该产生单独设置 —— 所以没改过的文件先给它一份临时副本，
        真动了控件（_commit_cfg）才落进 file_cfg，行上的「单独」也就这时才出现。
        """
        if self.selected:
            self.cfg = (self.file_cfg.get(self.selected)
                        or core.clone_settings(self.default_cfg))
        else:
            self.cfg = self.default_cfg
        # 目标切换后，标准卡片和控件都要跟着变
        self.preset_key = ("compat" if (self.cfg.vcodec == "auto" and
                                       self.cfg.acodec == "auto") else "custom")
        self._sync_widgets()

    def _commit_cfg(self):
        """把当前编辑的东西落进选中的文件（没选中就是改全体默认，无需提交）。"""
        if self.selected and self.selected in self.rows:
            if core.same_settings(self.cfg, self.default_cfg):
                self.file_cfg.pop(self.selected, None)   # 改回和默认一样就不必留着了
            else:
                self.file_cfg[self.selected] = self.cfg

    def _cfg_for(self, path):
        return self.file_cfg.get(str(path), self.default_cfg)

    def _remove(self, path):
        if self.running:
            return
        self._reset_progress()
        key = str(path)
        row = self.rows.pop(key, None)
        if row:
            row.frame.destroy()
        self.files = [(p, i) for (p, i) in self.files if str(p) != key]
        self.file_cfg.pop(key, None)
        if self.selected == key:
            self.selected = None
            self._apply_selection()
        self._refresh()

    def _auto_preset(self):
        """加第一批文件时默认选「谁都能播」——它本身会按每个源决定要不要重压。"""
        self._on_preset("compat")

    # ------------------------------------------------------------ 转换标准
    def _on_preset(self, key, silent=False):
        if self.running:
            return
        self.preset_key = key
        if not self.selected:
            self.file_cfg.clear()      # 改全体时，大家的单独设置一并归零
        c = self.cfg
        if key == "compat":
            c.container, c.vcodec, c.tag = "mp4", "auto", "hvc1"
            c.crf, c.speed, c.height, c.color = 18, "medium", 0, "auto"
            c.acodec, c.abitrate, c.chmode = "auto", 192, "keep"
            c.sub = "copy"          # 预设是全体的，"谁都能播"要连字幕一起归位
        elif key == "custom":
            # 从「谁都能播」切过来时把 auto 落成具体值，面板才有确定的值可显示
            if c.vcodec == "auto":
                c.vcodec = "h264"
            if c.acodec == "auto":
                c.acodec = "aac"
        self._commit_cfg()          # 选中单个文件时，预设改动也要落进它的单独设置
        self._sync_widgets()
        self._refresh()

    def _hover_preset(self, key, on):
        if self.running or key == self.preset_key:
            return
        f = self.preset_frames[key]["frame"]
        f.configure(border_color=ACCENT_BORDER if on else LINE,
                    fg_color="#fbfdff" if on else SOFT)

    def _paint_presets(self):
        if getattr(self, "_painted", "?") == self.preset_key:
            return
        self._painted = self.preset_key
        for k, w in self.preset_frames.items():
            sel = (k == self.preset_key)
            w["frame"].configure(fg_color=ACCENT_L if sel else SOFT,
                                 border_color=ACCENT if sel else LINE,
                                 border_width=2 if sel else 1)
            w["title"].configure(text_color=ACCENT_D if sel else TEXT)

    # ------------------------------------------------------------ 控件同步
    def _display_cfg(self):
        """auto 是「按源自己判断」，面板上没法显示。选中单个文件时换成它会实际采用的值，
        这样控件不会空着、也不会假装是某个固定编码。改动任何一个控件即变成明确的单独设置。"""
        c = self.cfg
        if c.vcodec != "auto" and c.acodec != "auto":
            return c
        d = core.clone_settings(c)
        info = self._first_info()
        if info:
            plan = core.build_plan(info, c)
            d.vcodec = "copy" if plan["vcodec_out"] == "copy" else plan["vcodec_out"]
            d.acodec = plan["acodec_out"]
            d.height = plan.get("height", c.height) or 0
        else:
            d.vcodec = "h264" if c.vcodec == "auto" else c.vcodec
            d.acodec = "aac" if c.acodec == "auto" else c.acodec
        return d

    def _sync_widgets(self):
        c = self._display_cfg()
        # auto 只在「谁都能播」里出现，此时细节面板是隐藏的，这里只做兜底映射
        vc = c.vcodec if c.vcodec in ("copy", "h264", "h265", "av1") else "h264"
        ac = c.acodec if c.acodec in AUDIO_LABEL else "aac"
        self.seg_container.set("MP4" if c.container == "mp4" else "MKV")
        self.seg_vcodec.set({"copy": "直接复制", "h264": "H.264", "h265": "HEVC",
                             "av1": "AV1"}[vc])
        # 显卡不可用（不是 N 卡 / 驱动太旧）时界面一律显示关闭：
        # 否则开关亮着、实际跑的是 libx264，用户没法从界面看出真相
        if getattr(c, "hwaccel", False) and not core.nvenc_ok():
            c.hwaccel = False
        if getattr(c, "hwaccel", False):
            self.sw_hw.select()
        else:
            self.sw_hw.deselect()
        self.seg_tag.set(c.tag)
        self.slider.set(c.crf)
        self.crf_lbl.configure(text="%d · %s" % (c.crf, crf_word(c.crf)))
        self.seg_speed.set({"veryfast": "快", "medium": "均衡", "slow": "慢"}[c.speed])
        self.seg_height.set({0: "保持", 1080: "1080p", 720: "720p", 480: "480p"}.get(c.height, "保持"))
        self.seg_color.set({"auto": "自动", "sdr": "转 SDR", "hdr": "保留 HDR",
                            "dv": "杜比视界"}.get(getattr(c, "color", "auto"), "自动"))
        self.seg_audio.set(AUDIO_LABEL[ac])
        self.seg_br.set(self._br_text(getattr(c, "abitrate", 192)))
        self.seg_ch.set({"keep": "跟随源", "5.1": "5.1",
                         "stereo": "立体声"}.get(getattr(c, "chmode", "keep"), "跟随源"))
        self.seg_sub.set({"copy": "保留", "zh": "只留中文", "burn": "烧进画面",
                          "none": "不保留"}.get(getattr(c, "sub", "copy"), "保留"))
        self._paint_presets()

    def _ui_changed(self, _=None):
        """用户手动动了细节：把界面上的值读回 cfg，标准切到「自定义」。"""
        if self.running:
            return
        self.preset_key = "custom"
        c = self.cfg
        c.container = "mp4" if self.seg_container.get() == "MP4" else "mkv"
        c.vcodec = {"直接复制": "copy", "H.264": "h264", "HEVC": "h265",
                    "AV1": "av1"}[self.seg_vcodec.get()]
        # 显卡编码：只有 h264 / h265 有，AV1 在 30 系显卡上没有编码器
        _hw = bool(self.sw_hw.get())
        if _hw and not core.nvenc_ok():
            _hw = False
            self.sw_hw.deselect()        # 用不了就弹回去，别让界面骗人
        c.hwaccel = _hw
        c.tag = self.seg_tag.get()
        c.speed = {"快": "veryfast", "均衡": "medium", "慢": "slow"}[self.seg_speed.get()]
        c.height = {"保持": 0, "1080p": 1080, "720p": 720,
                    "480p": 480}.get(self.seg_height.get(), 0)
        if c.vcodec == "copy":
            # 直接复制不能缩放：这时候分辨率那一行是收起的，留着就等于把设置锁死了
            c.height = 0
        c.color = {"自动": "auto", "转 SDR": "sdr", "保留 HDR": "hdr",
                   "杜比视界": "dv"}[self.seg_color.get()]
        prev_ac = c.acodec
        new_ac = AUDIO_CODE.get(self.seg_audio.get(), "aac")
        if prev_ac == "auto":
            # auto 只是「按源判断」，面板上显示的就是它解析出来的编码：
            # 不折算的话，第一次动任何控件都会被当成「换了编码」，手输的码率会被吞掉
            prev_ac = self._display_cfg().acodec
        c.acodec = new_ac
        if c.acodec != prev_ac:
            # 换编码：用这个格式的常用码率；此时码率控件还是上一个编码的值，不能读它。
            # 但如果用户显式选了「原码率」（0），换编码不该把手动选择吞掉。
            if c.acodec not in AUDIO_LOSSLESS and c.acodec not in ("copy", "none") \
                    and int(getattr(c, "abitrate", 0) or 0) > 0:
                c.abitrate = {"aac": 192, "ac3": 448, "eac3": 640,
                              "dts": 1536, "opus": 160, "mp3": 192}.get(
                                  c.acodec, c.abitrate)
        else:
            v = self._parse_br(self.seg_br.get())
            if v is None:
                # 输入不是数字，退回原值（「原码率」也走这里显示回去）
                self.seg_br.set(self._br_text(c.abitrate))
            else:
                c.abitrate = v
                if str(self.seg_br.get()) != self._br_text(v):
                    self.seg_br.set(self._br_text(v))       # 输入 512 也规范成 512k

        c.chmode = {"跟随源": "keep", "5.1": "5.1", "立体声": "stereo"}[self.seg_ch.get()]
        c.sub = {"保留": "copy", "只留中文": "zh", "烧进画面": "burn",
                 "不保留": "none"}[self.seg_sub.get()]
        self._commit_cfg()
        self._paint_presets()
        self._refresh()

    def _on_crf(self, v):
        if self.running:
            return
        self.cfg.crf = int(round(v))
        self.crf_lbl.configure(text="%d · %s" % (self.cfg.crf, crf_word(self.cfg.crf)))
        if self.preset_key != "custom":
            self.preset_key = "custom"
            self._paint_presets()
        self._commit_cfg()
        self._schedule_refresh()      # 拖的时候别每次都全量刷新

    def _schedule_refresh(self, delay=90):
        if getattr(self, "_refresh_job", None) is not None:
            self.after_cancel(self._refresh_job)
        self._refresh_job = self.after(delay, self._flush_refresh)

    def _flush_refresh(self):
        self._refresh_job = None
        self._refresh()

    # ------------------------------------------------------------ 刷新文案与可见性
    def _first_info(self):
        """当前目标的信息：选中了就看那个文件，否则看第一个（代表整批）。"""
        if self.selected and self.selected in self.rows:
            return self.rows[self.selected].info
        return self.files[0][1] if self.files else None

    def _plan(self):
        info = self._first_info()
        return core.build_plan(info, self.cfg) if info else None

    def _refresh(self):
        c = self.cfg
        n = len(self.files)
        self._set_text(self.count_lbl, ("%d 个文件" % n) if n else "0 个文件")
        if n:
            self._place_empty(False)
        else:
            self._place_empty(True)

        # 选中某个文件就展开细节面板：不然选了「谁都能播」的文件，面板整块消失，看着像坏了
        custom = (self.preset_key == "custom") or (self.selected is not None)
        if custom:
            self._adapt_options()
        info = self._first_info()
        plan = self._plan()

        if custom:
            if self.selected:
                self._set_text(self.target_lbl, Path(self.selected).name)
            else:
                self._set_text(self.target_lbl, "全部 %d 个" % n)
        # ③ 细节：只有「自定义」才展开
        self._show(self.detail_head, custom)
        self._show(self.panel, custom)
        if custom:
            reencode = plan["reencode"] if plan else (c.vcodec != "copy")
            if plan:
                out_hevc = (plan["vcodec_out"] == "h265" or
                            (plan["vcodec_out"] == "copy" and info and info["vcodec"] == "hevc"))
            else:
                # 还没加文件时也要让 HEVC 标签露出来，不然用户以为没有这个细分
                out_hevc = (c.vcodec == "h265")
            opt = getattr(self, "_opt", {})
            self._show(self.r_tag, c.container == "mp4" and out_hevc)
            self._show(self.r_crf, reencode)
            self._show(self.r_speed, reencode)
            # 整组都没内容时连小标题一起收掉：「直接复制」不重编码，画质组
            # 四行全隐藏，只剩「画质」两个字挂在那儿，看着像丢了东西
            self._show(self.g_quality, reencode)
            # 显卡开关不隐藏、只置灰：让用户知道有这个能力，只是当前档位用不上
            # （「直接复制」没有编码、AV1 没有显卡编码器）。连外框一起变淡，
            # 否则开关灰了、框还是亮的，看着像还能点。
            # 判据要用「界面上显示的那个编码」：还没选文件时 cfg 里是 auto，
            # 界面已经映射成 H.264 了，直接看 cfg.vcodec 会把开关误置灰。
            _vc_show = c.vcodec if c.vcodec in ("copy", "h264", "h265", "av1") else "h264"
            _hw_on = bool(reencode and _vc_show in ("h264", "h265"))
            try:
                self.sw_hw.configure(state="normal" if _hw_on else "disabled")
                self.hw_box.configure(
                    fg_color="#e6eefc" if _hw_on else "#f4f7fc",
                    border_color="#c2d2ea" if _hw_on else "#e6ebf3")
            except Exception:
                pass
            # 没意义的行直接收起，不留灰块
            self._show(self.r_height, reencode and opt.get("height", True))
            self._show(self.r_hdr, reencode and opt.get("color", True))
            self._show(self.r_audio, opt.get("audio", True))
            self._show(self.r_br, opt.get("br", True))
            self._show(self.r_ch, opt.get("ch", True))
            self._show(self.r_sub, opt.get("sub", False))
            # 声道 / 码率 / 字幕都跟着声音走：没有音轨时整组（含行标签）一起收
            self._show(self.r_sound, opt.get("audio", True))
            self._show(self.g_sound, opt.get("audio", True))

        self._mark_rows()
        self.after(40, self._sync_scrollbars)      # 等布局落定再决定滚动条收放
        if self.running:
            return                 # 转码中底部归进度条和内核提示管，别用方案摘要盖掉

        # ---- 底部流水线
        if not n:
            self._set_text(self.summary, "先添加视频，再用上面的标准开始转换。", MUTED)
            self._set_text(self.detail_line, "输出放在原文件旁边，原片不会被改动。")
            self.warn_lbl.grid_remove()      # 列表清空了，上一个文件的警告不能留着
            self.start_btn.configure(state="disabled", fg_color="#c3cddd")
            return

        parts = [("MP4" if c.container == "mp4" else "MKV") + " 容器"]
        if plan:
            if c.vcodec == "auto":
                parts.append(plan["auto_note"] or "按源自动判断")
            elif plan["vcodec_out"] == "copy":
                parts.append("画面原样保留")
            elif plan["vcodec_out"] == "h265":
                parts.append("重压成 HEVC")
            elif plan["vcodec_out"] == "av1":
                parts.append("重压成 AV1")
            else:
                parts.append("重压成 H.264")
            out_hevc = plan["vcodec_out"] == "h265" or (
                plan["vcodec_out"] == "copy" and info and info["vcodec"] == "hevc")
            if out_hevc and c.container == "mp4":
                parts.append("%s 标签" % c.tag)
            if plan["reencode"] and plan["height"]:
                parts.append("最高 %dp" % plan["height"])
            if plan.get("src_dv") and plan["reencode"]:
                parts.append("杜比视界转 SDR" if plan["tonemap"] else "去杜比视界·留 HDR10")
            elif plan["reencode"] and plan.get("src_hdr"):
                parts.append("HDR 转 SDR" if plan["tonemap"] else "保留 HDR")
            elif plan.get("src_dv") and not plan["reencode"]:
                parts.append("杜比视界原样保留")
            if not any(i["acodec"] for i in self._sources()):
                parts.append("源无音轨")
            elif plan["acodec_out"] == "none":
                parts.append("去掉声音")
            elif plan["acodec_out"] == "copy":
                parts.append("声音原样保留")
            else:
                parts.append("声音转 %s" % plan.get("audio_tail", "AAC"))
            if plan.get("sub_tail"):
                parts.append(plan["sub_tail"])

        if self.selected and self.selected in self.rows:
            head = "%s → " % Path(self.selected).name
        else:
            head = "%d 个视频 → " % n
        self._set_text(self.summary, head + " · ".join(parts), TEXT)

        bits = []
        if plan:
            size, cost = core.estimate(info, c, plan)
            if size:
                bits.append("预计%s，%s" % (size, cost))
        bits.append("输出到原文件旁边")
        if n > 1 and c.vcodec == "auto":
            bits.append("每个文件各自判断，能直接播的不会重压")
        self._set_text(self.detail_line, "　".join(bits))

        # ---- 警告
        warns = []
        for _p, i in self.files:
            if not i:            # 还在后台探测
                continue
            pl = core.build_plan(i, self._cfg_for(_p))
            for w in pl["warn"]:
                if w not in warns:
                    warns.append(w)
        if warns:
            self._set_text(self.warn_lbl, "⚠  " + "；".join(warns))
            self.warn_lbl.grid()
            self.start_btn.configure(state="disabled", fg_color="#c3cddd")
        else:
            self.warn_lbl.grid_remove()
            self.start_btn.configure(state="normal", fg_color=ACCENT)

    def _mark_rows(self):
        for key, row in self.rows.items():
            cfg = self.file_cfg.get(key)
            custom = bool(cfg) and not core.same_settings(cfg, self.default_cfg)
            row.paint(key == self.selected, custom)

    def _show(self, widget, on):
        # 状态没变就别调 grid()：Tk 每次都会重算一遍几何，白白掉帧
        if bool(widget.winfo_manager()) == bool(on):
            return
        if on:
            widget.grid()
        else:
            widget.grid_remove()

    def _set_text(self, widget, text, color=None):
        if widget.cget("text") != text:
            widget.configure(text=text)
        if color is not None and widget.cget("text_color") != color:
            widget.configure(text_color=color)

    def _toast(self, msg):
        self.detail_line.configure(text=msg)

    # ------------------------------------------------------------ 按源裁选项
    def _sources(self):
        return [i for _, i in self.files if i]

    @staticmethod
    def _parse_br(text):
        """把「512」「512k」「512 kbps」都读成整数；「原码率」读成 0。

        0 是「跟源一样」的哨兵值，真正的码率由 core.audio_target_br 算：
        源码率低于目标编码上限就照源，超了才按上限收口。
        这里只做「不离谱」的粗夹（32 ~ 8192）：真正的上限按当前音频编码算，
        由 _adapt_options 用 AUDIO_BR_MAX 收口。以前这里写死 2048，
        而 DTS 的候选档位排到 3072——手点 3072k 会被静默改成 2048k，
        下拉框跟着跳回去，看着像设置没生效。"""
        t = str(text or "").strip()
        if "原" in t or t.lower() == "copy":
            return 0
        digits = "".join(ch for ch in t if ch.isdigit())
        if not digits:
            return None
        return max(32, min(8192, int(digits)))

    @staticmethod
    def _br_text(br):
        """码率的显示文字：0 或负数显示「原码率」，其余显示 192k 这种。"""
        return "原码率" if int(br or 0) <= 0 else "%dk" % int(br)

    def _apply_values(self, seg, values):
        """改选项后要顺手清掉旧列的权重，否则按钮不会撑满整行（CTk 的坑）。"""
        if list(seg.cget("values")) == list(values):
            return
        seg.configure(values=values)
        for i in range(len(values), len(values) + 8):
            try:
                seg.grid_columnconfigure(i, weight=0, minsize=0)
            except Exception:
                break
        try:
            seg._create_button_grid()
        except Exception:
            pass

    def _adapt_options(self):
        """按当前这批源裁剪选项：没有意义的档位直接去掉，整行没用的直接收起。

        注意：不能用「路径 + 编码」当缓存键——文件刚加进来时后台还没探测完，
        那时按空值裁一遍，探测完成后缓存键没变就不会重算，选项会一直卡在最小值。
        """
        changed = False             # 有没有因为选项不可用而回退了用户设置
        if not self.files:
            self._opt = {"color": True, "height": True, "audio": True, "ch": True}
            return
        if any(i is None for _, i in self.files):
            return                      # 还有文件在读，先别裁，等读完再说
        if self.selected and self.selected in self.rows:
            info = self.rows[self.selected].info
            infos = [info] if info else []
        else:
            infos = self._sources()
        c = self.cfg
        # 面板要显示「这个源实际会怎么做」：auto 得先落成具体值，
        # 否则「谁都能播」明明在直接复制声音，面板却写着 AAC
        disp = self._display_cfg()
        any_hdr = any(i["hdr"] for i in infos)
        any_dv = any(i.get("dv") for i in infos)
        max_h = max([i["height"] or 0 for i in infos] or [0])
        max_ch = max([i["channels"] or 0 for i in infos] or [0])
        has_audio = any(i["acodec"] for i in infos)

        # ---- 视频编码：容器装不下源编码时，「直接复制」不出现
        vcopy_ok = (c.container != "mp4") or all(
            (not i["vcodec"]) or i["vcodec"] in core.MP4_VIDEO_OK for i in infos)
        vc_labels = (["直接复制"] if vcopy_ok else []) + ["H.264", "HEVC", "AV1"]
        self._apply_values(self.seg_vcodec, vc_labels)
        cur_v = {"copy": "直接复制", "h264": "H.264", "h265": "HEVC",
                 "av1": "AV1"}.get(disp.vcodec, "H.264")
        if cur_v not in vc_labels:
            if c.vcodec != "auto":      # auto 由 build_plan 按源判断，别改用户设置
                c.vcodec, changed = "h264", True
            cur_v = "H.264"
        if self.seg_vcodec.get() != cur_v:
            self.seg_vcodec.set(cur_v)

        # ---- 色彩
        dv_ok = any_dv and disp.vcodec != "av1"
        labels = ["自动", "转 SDR", "保留 HDR"] + (["杜比视界"] if dv_ok else [])
        self._apply_values(self.seg_color, labels)
        cur = {"auto": "自动", "sdr": "转 SDR", "hdr": "保留 HDR",
               "dv": "杜比视界"}.get(getattr(c, "color", "auto"), "自动")
        if cur not in labels:
            c.color, cur = "auto", "自动"; changed = True
        if self.seg_color.get() != cur:
            self.seg_color.set(cur)

        # ---- 分辨率：只留比源更小的档（放大没有意义）
        heights = ["保持"] + [lbl for val, lbl in ((1080, "1080p"), (720, "720p"),
                                                  (480, "480p")) if max_h > val]
        self._apply_values(self.seg_height, heights)
        if c.vcodec == "copy" and c.height:
            c.height = 0; changed = True      # 复制流不能缩放
        if c.height == 0 and self.seg_height.get() != "保持":
            self.seg_height.set("保持")
        if self.seg_height.get() not in heights:
            c.height = 0; changed = True
            self.seg_height.set("保持")

        # ---- 声音：源音轨装不进容器时，「直接复制」不出现；编码按容器筛
        acopy_ok = (c.container != "mp4") or all(
            (not i["acodec"]) or i["acodec"] in core.MP4_AUDIO_OK for i in infos)
        allowed = [k for k, _ in AUDIO_CODECS
                   if (k == "none" or (k == "copy" and acopy_ok)
                       or (k != "copy" and (c.container != "mp4" or k in MP4_AUDIO_ENC_OK)))]
        self._apply_values(self.seg_audio, [AUDIO_LABEL[k] for k in allowed])
        ac = disp.acodec if disp.acodec in AUDIO_LABEL else "aac"
        if ac not in allowed:          # 换容器后原来的编码装不下，退回 AAC
            if c.acodec != "auto":
                c.acodec, changed = "aac", True
            ac = "aac" if "aac" in allowed else allowed[0]
        if self.seg_audio.get() != AUDIO_LABEL[ac]:
            self.seg_audio.set(AUDIO_LABEL[ac])

        brs = AUDIO_BR.get(ac, [])
        if brs:
            want = int(getattr(c, "abitrate", 192) or 0)
            if want <= 0:
                # 「原码率」：不夹取。实际码率到 core.audio_target_br 里按源码率算，
                # 只有超过这种编码的上限才收口（那里会在提示里说明）
                vals = ["原码率"] + ["%dk" % b for b in sorted(brs)]
                self._apply_values(self.seg_br, vals)
                if self.seg_br.get() != "原码率":
                    self.seg_br.set("原码率")
            else:
                cur = max(32, min(AUDIO_BR_MAX.get(ac, 2048), want))
                if cur != want:
                    c.abitrate, changed = cur, True     # 超了这种编码的上限就夹回来
                vals = ["原码率"] + ["%dk" % b for b in sorted(set(list(brs) + [cur]))]
                self._apply_values(self.seg_br, vals)
                if self.seg_br.get() != "%dk" % cur:
                    self.seg_br.set("%dk" % cur)
        # 「直接复制」「去掉」和无损格式根本不用码率：置灰，别让人以为这个数字在起作用
        br_useless = (ac in ("copy", "none")) or (ac in AUDIO_LOSSLESS)
        try:
            self.seg_br.configure(state="disabled" if br_useless else "normal")
        except Exception:
            pass

        # ---- 字幕：没有中文字幕就没有「只留中文」，没有文字字幕就不能「烧进画面」
        subs_list_t = [t for i in infos for t in (i.get("subs_list") or [])]
        has_zh = any(core.is_zh_sub(x) for x in subs_list_t)
        has_text = any(x["text"] for x in subs_list_t)
        sub_labels = ["保留"] + (["只留中文"] if has_zh else []) + \
                     (["烧进画面"] if has_text else []) + ["不保留"]
        self._apply_values(self.seg_sub, sub_labels)
        cur_s = {"copy": "保留", "zh": "只留中文", "burn": "烧进画面",
                 "none": "不保留"}.get(getattr(c, "sub", "copy"), "保留")
        if cur_s not in sub_labels:
            c.sub, cur_s = "copy", "保留"; changed = True
        if self.seg_sub.get() != cur_s:
            self.seg_sub.set(cur_s)

        # ---- 声道：源是多声道、且编码支持，才给 5.1
        can51 = max_ch >= 6 and AUDIO_MAX_CH.get(ac, 8) >= 6
        chs = ["跟随源", "5.1", "立体声"] if can51 else ["跟随源", "立体声"]
        self._apply_values(self.seg_ch, chs)
        cur_ch = {"keep": "跟随源", "5.1": "5.1", "stereo": "立体声"}.get(
            getattr(c, "chmode", "keep"), "跟随源")
        if cur_ch not in chs:
            c.chmode, cur_ch = "keep", "跟随源"; changed = True
        if self.seg_ch.get() != cur_ch:
            self.seg_ch.set(cur_ch)

        if changed:
            self._commit_cfg()      # 回退后的值要落在真实设置上，否则界面和转码会各说各话

        # 给 _refresh 用：哪些行还有意义
        has_subs = any(i["subs"] for i in infos)
        self._opt = {"color": any_hdr or any_dv,
                     "height": len(heights) > 1,
                     "audio": has_audio,
                     "br": has_audio and bool(brs),
                     "ch": has_audio and max_ch > 2 and ac not in ("copy", "none"),
                     "sub": has_subs,
                     "vcopy_ok": vcopy_ok, "acopy_ok": acopy_ok}

    # ------------------------------------------------------------ 全量信息
    @staticmethod
    def _hms(sec):
        sec = int(sec)
        return "%02d:%02d:%02d" % (sec // 3600, sec % 3600 // 60, sec % 60)

    def _info_blocks(self, path, d):
        """把 probe_full 的原始 JSON 整理成 (标题, [(项, 值)]) 的样子。"""
        fmt = d.get("format") or {}
        streams = d.get("streams") or []
        chapters = d.get("chapters") or []
        blocks = []

        p = Path(path)
        if p.exists():
            try:
                size = p.stat().st_size
                mtime = time.strftime("%Y-%m-%d %H:%M", time.localtime(p.stat().st_mtime))
            except OSError:
                size, mtime = None, None
        else:
            size, mtime = None, None

        dur = float(fmt.get("duration") or 0)
        rows = [("格式", fmt.get("format_long_name") or fmt.get("format_name") or "未知")]
        if dur:
            rows.append(("时长", self._hms(dur) + "（%.1f 秒）" % dur))
        if size is not None:
            rows.append(("体积", core._fmt_mb(size)))
            rows.append(("修改时间", mtime))
        br = int(fmt.get("bit_rate") or 0)
        if br:
            rows.append(("总码率", "%d kbps" % (br // 1000)))
        kinds = {}
        for st in streams:
            kinds[st.get("codec_type", "?")] = kinds.get(st.get("codec_type", "?"), 0) + 1
        if kinds:
            rows.append(("流", "、".join("%s×%d" % (k, v) for k, v in kinds.items())))
        tags = fmt.get("tags") or {}
        for k in ("title", "encoder", "major_brand", "compatible_brands", "comment"):
            if k in tags:
                rows.append((k, tags[k]))
        if chapters:
            rows.append(("章节", "%d 个（%s）" % (len(chapters), chapters[0].get("title") or "无标题")))
        blocks.append(("容器", rows))

        videos = [x for x in streams if x.get("codec_type") == "video"]
        audios = [x for x in streams if x.get("codec_type") == "audio"]
        subs = [x for x in streams if x.get("codec_type") == "subtitle"]
        atts = [x for x in streams if x.get("codec_type") == "attachment"]
        datas = [x for x in streams if x.get("codec_type") not in
                 ("video", "audio", "subtitle", "attachment")]

        def disp(st):
            d_ = st.get("disposition") or {}
            flags = []
            for k in ("default", "forced", "attached_pic", "comment", "hearing_impaired",
                      "visual_impaired", "captions", "descriptions"):
                if d_.get(k) == 1:
                    flags.append({"default": "默认", "forced": "强制", "attached_pic": "封面图",
                                  "comment": "评论", "hearing_impaired": "听障版",
                                  "visual_impaired": "视障版", "captions": "CC",
                                  "descriptions": "描述"}.get(k, k))
            return "、".join(flags)

        for i, v in enumerate(videos):
            pix = (v.get("pix_fmt") or "")
            depth = ("10" if "10" in pix or "p010" in pix else
                     "12" if "12" in pix else "8") + "bit"
            fr = v.get("r_frame_rate") or ""
            rows = [("编码", "%s（%s）" % (v.get("codec_long_name") or v.get("codec_name"),
                                          v.get("codec_name")))]
            if v.get("profile"):
                rows.append(("Profile", v["profile"] + (" Level %s" % v["level"] if v.get("level") else "")))
            if v.get("codec_tag_string") and v["codec_tag_string"] not in ("[0][0][0][0]", "avc1", "hvc1"):
                rows.append(("编码标签", v["codec_tag_string"]))
            rows.append(("分辨率", "%s×%s" % (v.get("width"), v.get("height"))))
            if v.get("sample_aspect_ratio"):
                rows.append(("像素比", "%s / 显示比 %s" % (v.get("sample_aspect_ratio"),
                                                          v.get("display_aspect_ratio"))))
            rows.append(("像素格式", "%s（%s）" % (pix, depth)))
            if v.get("r_frame_rate"):
                try:
                    num, den = fr.split("/")
                    fps = float(num) / float(den) if float(den) else 0
                    rows.append(("帧率", "%s ＝ %.2f fps" % (fr, fps)))
                except Exception:
                    rows.append(("帧率", fr))
            if v.get("bit_rate"):
                rows.append(("码率", "%d kbps" % (int(v["bit_rate"]) // 1000)))
            if v.get("nb_frames"):
                rows.append(("总帧数", v["nb_frames"]))
            colors = []
            for k, cn in (("color_space", "空间"), ("color_transfer", "传输"),
                          ("color_primaries", "原色"), ("color_range", "范围")):
                if v.get(k):
                    colors.append("%s=%s" % (cn, v[k]))
            if colors:
                rows.append(("色彩", "，".join(colors)))
            dv, dv_prof = False, 0
            for item in (v.get("side_data_list") or []):
                if "DOVI" in (item.get("side_data_type") or "").upper():
                    dv, dv_prof = True, core._int(item.get("dv_profile"))
            hdr = ""
            trc = (v.get("color_transfer") or "").lower()
            if trc == "smpte2084":
                hdr = "HDR10（PQ）"
            elif trc == "arib-std-b67":
                hdr = "HLG"
            if hdr:
                rows.append(("HDR", hdr))
            if dv:
                rows.append(("杜比视界", "Profile %d" % dv_prof if dv_prof else "是（profile 未知）"))
            fl = disp(v)
            if fl:
                rows.append(("标记", fl))
            if (v.get("disposition") or {}).get("attached_pic") == 1:
                # 封面图也是一条 video 流，但帧率/码率那些对它没意义
                blocks.append(("封面图", [x for x in rows
                                          if x[0] in ("编码", "分辨率", "像素格式")]))
            else:
                blocks.append(("视频流 #%d" % i, rows))

        for i, a in enumerate(audios):
            rows = [("编码", "%s（%s）" % (a.get("codec_long_name") or a.get("codec_name"),
                                          a.get("codec_name")))]
            if a.get("profile"):
                rows.append(("Profile", a["profile"]))
            if a.get("sample_rate"):
                rows.append(("采样率", "%s Hz" % a["sample_rate"]))
            rows.append(("声道", "%s 声道%s" % (a.get("channels", "?"),
                                               "（%s）" % a["channel_layout"] if a.get("channel_layout") else "")))
            if a.get("bit_rate"):
                rows.append(("码率", "%d kbps" % (int(a["bit_rate"]) // 1000)))
            tags = a.get("tags") or {}
            if tags.get("language"):
                rows.append(("语言", tags["language"]))
            if tags.get("title"):
                rows.append(("标题", tags["title"]))
            fl = disp(a)
            if fl:
                rows.append(("标记", fl))
            blocks.append(("音频流 #%d" % i, rows))

        # ---- 字幕：有没有、能不能烧，必须一眼能看到
        if not subs:
            blocks.append(("字幕", [
                ("内嵌字幕", "没有：这个文件里一条字幕轨都没有"),
                ("转码时", "外挂的 .srt / .ass 不会被读进来，只有内嵌轨才算数"),
            ]))
        else:
            text_idx = [i for i, x in enumerate(subs)
                        if (x.get("codec_name") or "").lower() in core.TEXT_SUBS]
            rows = [("内嵌字幕", "%d 条（文字 %d、图形 %d）" % (
                len(subs), len(text_idx), len(subs) - len(text_idx)))]
            pick = None
            for i in text_idx:
                tags = subs[i].get("tags") or {}
                if core.is_zh_sub({"lang": tags.get("language") or "",
                                   "title": tags.get("title") or ""}):
                    pick = i
                    break
            if pick is None and text_idx:
                pick = text_idx[0]
            if pick is None:
                rows.append(("能烧进画面", "不能：只有图形字幕（PGS / VobSub），只能整条保留"))
            else:
                tags = subs[pick].get("tags") or {}
                extra = " · ".join(x for x in (tags.get("language"), tags.get("title")) if x)
                rows.append(("能烧进画面", "第 %d 条（%s）" % (pick + 1, extra or "无语言标记")))
            rows.append(("原轨保留", "MKV 原样保留；MP4 里文字转 mov_text，图形字幕会丢"))
            if len(subs) > 8:
                # 一条一张卡会刷出几十张，这里直接列全
                brief = []
                for i, t in enumerate(subs):
                    tags = t.get("tags") or {}
                    brief.append("%d:%s%s" % (
                        i, tags.get("language") or "?",
                        ("·" + tags["title"]) if tags.get("title") else ""))
                rows.append(("全部 %d 条" % len(subs), "　".join(brief)))
            blocks.append(("字幕", rows))

        for i, t in enumerate(subs):
            if len(subs) > 8:
                break               # 上面那段已经列全了，不再一条一张卡
            codec = (t.get("codec_name") or "").lower()
            kind = "文字字幕" if codec in core.TEXT_SUBS else "图形字幕"
            tags = t.get("tags") or {}
            rows = [("编码", "%s（%s）" % (codec, kind))]
            if tags.get("language"):
                rows.append(("语言", tags["language"]))
            if tags.get("title"):
                rows.append(("标题", tags["title"]))
            fl = disp(t)
            if fl:
                rows.append(("标记", fl))
            blocks.append(("字幕流 #%d" % i, rows))

        for i, a in enumerate(atts):
            tags = a.get("tags") or {}
            rows = [("文件名", tags.get("filename") or "未知")]
            if tags.get("mimetype"):
                rows.append(("MIME", tags["mimetype"]))
            if a.get("codec_long_name"):
                rows.append(("类型", a["codec_long_name"]))
            blocks.append(("附件 #%d" % i, rows))

        for i, x in enumerate(datas):
            blocks.append(("其它流 #%d" % i,
                           [("类型", x.get("codec_long_name") or x.get("codec_name") or "未知")]))
        return blocks

    def _show_info(self, path):
        old = getattr(self, "info_win", None)
        if old is not None and old.winfo_exists():
            old.destroy()
        d = core.probe_full(path)
        if not d:
            messagebox.showinfo("视频信息", "读不出这个文件的信息（可能不是能解析的视频）。")
            return
        blocks = self._info_blocks(path, d)

        win = ctk.CTkToplevel(self)
        self.info_win = win
        win.withdraw()          # 先藏起来，等内容搭完再显示，避免闪一下白窗
        win.title("视频信息 - %s" % Path(path).name)
        win.configure(fg_color=BG)
        w, h = 800, 740
        x = self.winfo_rootx() + (self.winfo_width() - w) // 2
        y = self.winfo_rooty() + max(0, (self.winfo_height() - h) // 3)
        win.geometry("%dx%d+%d+%d" % (w, h, x, y))
        win.minsize(680, 480)
        win.transient(self)
        icon = icon_path()
        if icon:
            try:
                win.iconbitmap(str(icon))
            except Exception:
                pass

        # 一整块只读文本：字号只有一种（15 像素），滚动交给 Text 自己，
        # 选中/复制也最省事。之前一值一个控件，字大小对不上、滚快了还拖影。
        f_val = ctk.CTkFont(family=FONT, size=15)
        f_bold = ctk.CTkFont(family=FONT, size=15, weight="bold")
        box = ctk.CTkTextbox(win, fg_color=SURFACE, corner_radius=12,
                             border_width=1, border_color=LINE,
                             scrollbar_button_color="#d5dce8",
                             scrollbar_button_hover_color="#c1cad9",
                             font=f_val, text_color="#39455a")
        box.pack(fill="both", expand=True, padx=14, pady=(12, 10))
        tb = box._textbox                 # 底层 Text：要设制表位、缩进和标签

        # 左列宽度按最长的项目名算，换行后仍对齐在值那一栏
        terms = [t for _, items in blocks for t, _ in items]
        tabw = max([f_val.measure(t) for t in terms] or [80]) + 24

        tb.configure(padx=20, pady=14, wrap="word", relief="flat", bd=0,
                     highlightthickness=0, cursor="xterm",
                     selectbackground="#cfe0ff", selectforeground=TEXT,
                     spacing1=0, spacing2=2, spacing3=0)
        tb.tag_configure("h", font=f_bold, foreground=TEXT, spacing1=14, spacing3=6)
        tb.tag_configure("row", tabs=(tabw,), lmargin2=tabw, spacing3=7)
        tb.tag_configure("term", foreground="#5a6478")
        tb.tag_configure("val", foreground="#39455a")

        for title, items in blocks:
            tb.insert("end", title + "\n", ("h",))
            for term, val in items:
                s0 = tb.index("end-1c")
                tb.insert("end", term + "\t" + val + "\n", ("row",))
                tb.tag_add("term", s0, "%s + %dc" % (s0, len(term)))
                tb.tag_add("val", "%s + %dc" % (s0, len(term)), "end-1c")
        tb.configure(state="disabled")
        tb.bind("<Button-3>", self._text_menu)

        foot = ctk.CTkFrame(win, fg_color="transparent")
        foot.pack(fill="x", padx=14, pady=(0, 12))
        ctk.CTkLabel(foot, text="整块文字都能拖选，Ctrl+A 全选 / Ctrl+C 复制，右键也有菜单",
                     font=F(11), text_color="#9aa3b5").pack(side="left")
        ctk.CTkButton(foot, text="关闭", width=76, height=30, corner_radius=8,
                      fg_color=ACCENT, hover_color=ACCENT_D, text_color="#ffffff",
                      font=F(12), command=win.destroy).pack(side="right")
        win.deiconify()

    def _text_menu(self, event):
        w = event.widget
        menu = tk.Menu(w, tearoff=0, font=(FONT, 11))
        menu.add_command(label="复制", command=lambda: w.event_generate("<<Copy>>"))
        menu.add_command(label="全选", command=lambda: w.tag_add("sel", "1.0", "end-1c"))
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    # ------------------------------------------------------------ 说明
    def _show_help(self):
        old = getattr(self, "help_win", None)
        if old is not None and old.winfo_exists():
            old.deiconify()
            old.lift()
            old.focus_force()
            return

        win = ctk.CTkToplevel(self)
        self.help_win = win
        win.title("说明")
        win.configure(fg_color=BG)
        w, h = 700, 660
        x = self.winfo_rootx() + (self.winfo_width() - w) // 2
        y = self.winfo_rooty() + max(0, (self.winfo_height() - h) // 3)
        win.geometry("%dx%d+%d+%d" % (w, h, x, y))
        win.minsize(600, 420)
        win.transient(self)
        icon = icon_path()
        if icon:
            try:
                win.iconbitmap(str(icon))
            except Exception:
                pass

        body = ctk.CTkScrollableFrame(win, fg_color=BG,
                                      scrollbar_button_color="#d5dce8",
                                      scrollbar_button_hover_color="#c1cad9")
        body.pack(fill="both", expand=True, padx=14, pady=(12, 0))
        body.grid_columnconfigure(0, weight=1)

        row = 0
        for title, items in HELP_SECTIONS:
            card = ctk.CTkFrame(body, fg_color=SURFACE, corner_radius=12,
                                border_width=1, border_color=LINE)
            card.grid(row=row, column=0, sticky="ew", pady=(0, 10))
            card.grid_columnconfigure(1, weight=1)
            row += 1
            ctk.CTkLabel(card, text=title, font=F(13, True), text_color=TEXT,
                         anchor="w").grid(row=0, column=0, columnspan=2, sticky="w",
                                          padx=16, pady=(13, 7))
            for i, (term, text) in enumerate(items, start=1):
                if term:
                    ctk.CTkLabel(card, text=term, font=F(11), text_color="#5a6478",
                                 width=88, anchor="nw").grid(
                        row=i, column=0, sticky="nw", padx=(16, 6), pady=(0, 7))
                    ctk.CTkLabel(card, text=text, font=F(12), text_color=MUTED,
                                 anchor="w", justify="left", wraplength=480).grid(
                        row=i, column=1, sticky="w", padx=(0, 16), pady=(0, 7))
                else:
                    ctk.CTkLabel(card, text="· " + text, font=F(12), text_color=MUTED,
                                 anchor="w", justify="left", wraplength=580).grid(
                        row=i, column=0, columnspan=2, sticky="w",
                        padx=(16, 16), pady=(0, 7))
            ctk.CTkLabel(card, text="", height=4).grid(
                row=len(items) + 1, column=0, columnspan=2)

        foot = ctk.CTkFrame(win, fg_color="transparent")
        foot.pack(fill="x", padx=14, pady=(6, 12))
        ctk.CTkLabel(foot, text="", font=F(10)).pack(side="left")
        ctk.CTkButton(foot, text="关闭", width=76, height=30, corner_radius=8,
                      fg_color=ACCENT, hover_color=ACCENT_D, text_color="#ffffff",
                      font=F(12), command=win.destroy).pack(side="right")

    # ------------------------------------------------------------ 播放要求
    def _show_standards(self):
        old = getattr(self, "std_win", None)
        if old is not None and old.winfo_exists():
            old.deiconify()
            old.lift()
            old.focus_force()
            return

        win = ctk.CTkToplevel(self)
        self.std_win = win
        win.title("各平台播放要求")
        win.configure(fg_color=BG)
        w, h = 640, 480
        x = self.winfo_rootx() + (self.winfo_width() - w) // 2
        y = self.winfo_rooty() + max(0, (self.winfo_height() - h) // 3)
        win.geometry("%dx%d+%d+%d" % (w, h, x, y))
        win.minsize(560, 420)
        win.transient(self)
        icon = icon_path()
        if icon:
            try:
                win.iconbitmap(str(icon))
            except Exception:
                pass

        body = ctk.CTkScrollableFrame(win, fg_color=BG,
                                      scrollbar_button_color="#d5dce8",
                                      scrollbar_button_hover_color="#c1cad9")
        body.pack(fill="both", expand=True, padx=14, pady=(12, 0))
        body.grid_columnconfigure(0, weight=1)

        box = ctk.CTkFrame(body, fg_color=SURFACE, corner_radius=12,
                           border_width=1, border_color=LINE)
        box.grid(row=0, column=0, sticky="ew")
        box.grid_columnconfigure(1, weight=1)
        for i, (name, line1, line2) in enumerate(PLATFORM_ROWS):
            top = 14 if i == 0 else 10
            ctk.CTkLabel(box, text=name, font=F(12, True), text_color=TEXT,
                         width=104, anchor="nw").grid(row=i, column=0, sticky="nw",
                                                      padx=(16, 8), pady=(top, 0))
            ctk.CTkLabel(box, text=line1 + "\n" + line2, font=F(12), text_color=MUTED,
                         anchor="nw", justify="left", wraplength=430).grid(
                row=i, column=1, sticky="w", padx=(0, 16), pady=(top, 0))
        ctk.CTkLabel(box, text="", height=8).grid(row=len(PLATFORM_ROWS), column=0)

        tip = ctk.CTkFrame(body, fg_color=ACCENT_L, corner_radius=12,
                           border_width=1, border_color=ACCENT_BORDER)
        tip.grid(row=1, column=0, sticky="ew", pady=(10, 0))
        tip.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(tip, text="怎么选", font=F(12, True), text_color=ACCENT_D,
                     anchor="w").grid(row=0, column=0, sticky="w", padx=14, pady=(12, 4))
        for i, t in enumerate(HOW_TO_PICK, start=1):
            ctk.CTkLabel(tip, text="·  " + t, font=F(12), text_color="#3d4a63",
                         anchor="w", justify="left", wraplength=540).grid(
                row=i, column=0, sticky="w", padx=14, pady=(2, 0))
        ctk.CTkLabel(tip, text="", height=6).grid(row=len(HOW_TO_PICK) + 1, column=0)

        foot = ctk.CTkFrame(win, fg_color="transparent")
        foot.pack(fill="x", padx=14, pady=(8, 12))
        ctk.CTkLabel(foot, text="依据：Apple 支持文档、Chromium 硬解限制，以及本机实测",
                     font=F(10), text_color="#9aa3b5").pack(side="left")
        ctk.CTkButton(foot, text="关闭", width=76, height=30, corner_radius=8,
                      fg_color=ACCENT, hover_color=ACCENT_D, text_color="#ffffff",
                      font=F(12), command=win.destroy).pack(side="right")

    # ------------------------------------------------------------ 执行
    def _pull_bitrate(self):
        """把输入框里还没按回车/还没失焦的码率读进设置里。"""
        if not self.r_br.winfo_manager():
            return
        try:
            if str(self.seg_br.cget("state")) == "disabled":
                return          # 当前是「直接复制」/无损，码率无效，别把旧值读进去
        except Exception:
            pass
        v = self._parse_br(self.seg_br.get())
        if v is None:
            return
        if v != int(getattr(self.cfg, "abitrate", 0) or 0):
            self.cfg.abitrate = v
            self._commit_cfg()
        if str(self.seg_br.get()) != self._br_text(v):
            self.seg_br.set(self._br_text(v))

    def _start(self):
        if self.running or not self.files:
            return
        self._pull_bitrate()   # 输入框里还没提交的码率，开始前先读进来
        self.running = True
        self.stop_flag = False
        self.paused = False
        self.outputs = []
        self.last_note = ""
        for r in self.rows.values():
            r.set_state("")
        self.start_btn.grid_remove()
        self.pause_btn.configure(text="暂停")
        self.pause_btn.grid(row=0, column=1, rowspan=2, sticky="e",
                            padx=(10, 0), pady=(12, 0))
        self.cancel_btn.grid(row=0, column=2, rowspan=2, sticky="e",
                             padx=(8, 16), pady=(12, 0))
        self.prog_wrap.grid()
        self.bar.set(0)
        self.status.configure(text="准备中…")
        self.warn_lbl.grid_remove()
        self.worker = threading.Thread(target=self._worker, daemon=True)
        self.worker.start()

    def _toggle_pause(self):
        """暂停/继续：暂停是把 ffmpeg 挂起来（不重跑、进度不丢），继续就从原地接着跑。"""
        if not self.running:
            return
        self.paused = not self.paused
        if self.paused:
            self.pause_btn.configure(text="继续")
            self.status.configure(text="已暂停 · 点「继续」接着转")
        else:
            self.pause_btn.configure(text="暂停")
            self.status.configure(text="继续转码…")

    def _cancel(self):
        self.stop_flag = True
        self.paused = False        # 挂着的时候也得能停：先放开，监视线程才杀得掉
        self.status.configure(text="正在停止…")

    def _worker(self):
        # 开始时把每个文件的设置拍个快照：跑的途中界面再改也不影响这一趟
        jobs = [(p, i, core.clone_settings(self._cfg_for(p))) for p, i in self.files]
        total = len(jobs)
        ok = 0
        for idx, (path, info, cfg) in enumerate(jobs):
            if self.stop_flag:
                break
            if info is None:
                # 文件刚拖进来、后台还在探测就点了开始：现场读一次，别直接判失败
                info = core.probe(path)
            self.q.put(("current", idx, total, path))

            def prog(p, eta, speed, idx=idx):
                self.q.put(("prog", (idx + p) / total, eta, speed))

            try:
                good, out = core.transcode(path, info, cfg,
                                           on_progress=prog,
                                           on_log=lambda m, i=idx: self.q.put(("log", i, m)),
                                           should_stop=lambda: self.stop_flag,
                                           is_paused=lambda: self.paused,
                                           on_pause=lambda p: self.q.put(("pause", p)))
            except Exception as exc:      # 内核真出岔子也别让界面卡在「转码中」
                self.q.put(("log", idx, "失败：%s ｜ %s" % (Path(path).name, exc)))
                good, out = False, None
            if good:
                ok += 1
                self.outputs.append(out)
            self.q.put(("row", idx, good))
        self.q.put(("done", ok, total, self.stop_flag))

    def _poll(self):
        if not self.winfo_exists():
            return
        dirty = False
        try:
            while True:
                msg = self.q.get_nowait()
                kind = msg[0]
                if kind == "current":
                    _, idx, total, path = msg
                    row = self.rows.get(str(path))
                    if row:
                        row.set_state("转码中", ACCENT)
                    self.status.configure(
                        text="[%d/%d] %s" % (idx + 1, total, Path(path).name))
                elif kind == "prog":
                    _, p, eta, speed = msg
                    self.bar.set(max(0.0, min(1.0, p)))
                    txt = "%.0f%%" % (p * 100)
                    if eta and eta > 1:
                        txt += " · 剩余 %s" % core.fmt_eta(eta)
                    if speed and speed > 0:
                        txt += " · %.1f×" % speed
                    self.status.configure(text=txt)
                elif kind == "log":
                    _, _idx, m = msg
                    # 内核说的话（接着上次转、保留了几段、失败原因）就显示在进度条下面
                    if m:
                        self.last_note = m
                        self.detail_line.configure(text=m)
                elif kind == "pause":
                    _, on = msg
                    if self.paused and not on:
                        self.status.configure(text="这一段转完就停在原地（系统不允许挂起进程）")
                elif kind == "row":
                    _, idx, good = msg
                    path = self.files[idx][0]
                    row = self.rows.get(str(path))
                    if row:
                        row.set_state("✓ 完成" if good else "✗ 失败",
                                      GREEN if good else RED)
                elif kind == "probe":
                    _, key, info = msg
                    row = self.rows.get(key)
                    self.files = [(p, info if str(p) == key else i)
                                  for p, i in self.files]
                    if row is not None:
                        row.info = info
                        row.badge.configure(text=core.describe(info) if info
                                            else "读不出这个文件")
                    dirty = True
                elif kind == "done":
                    self._finish(msg)
        except queue.Empty:
            pass
        if dirty:
            self._refresh()
        self.after(120, self._poll)

    def _finish(self, msg):
        _, ok, total, stopped = msg
        self.running = False
        self.paused = False
        self.pause_btn.configure(text="暂停")
        self.pause_btn.grid_remove()
        self.cancel_btn.grid_remove()
        self.start_btn.grid(row=0, column=1, rowspan=2, sticky="e",
                            padx=(10, 16), pady=(12, 0))
        self.start_btn.configure(state="normal", fg_color=ACCENT)
        self._refresh()                    # 先把下面的方案摘要刷回来，再写结果，别被它盖掉
        if stopped:
            self.status.configure(text="已停止（已完成 %d 个）" % ok)
            note = self.last_note if self.last_note.startswith(
                ("已停止", "已取消")) else ""
            self.detail_line.configure(
                text=note or "已停止：已转出的部分都留着，再点「开始转码」会接着往下转")
            self.bar.set(0)
        else:
            self.status.configure(text="全部完成：%d/%d 成功" % (ok, total))
            self.bar.set(1 if ok else 0)
            if ok < total:
                note = self.last_note if self.last_note.startswith(
                    ("失败", "找不到", "读不出", "合并")) else ""
                self.detail_line.configure(
                    text=note or "有文件没转成功：点文件行上的「信息」看源文件情况，"
                                 "常见原因是磁盘满了或路径没写权限")
        if ok and not stopped:
            self.detail_line.configure(
                text="输出在：%s" % self.outputs[-1].parent)
            self.after(300, self._offer_open)

    def _offer_open(self):
        if messagebox.askyesno("完成", "转好了 %d 个。要打开输出文件夹看看吗？" % len(self.outputs)):
            self._open_folder()

    def _open_folder(self):
        if not self.outputs:
            return
        folder = str(self.outputs[-1].parent)
        try:
            os.startfile(folder)
        except Exception:
            pass

    def _on_close(self):
        if self.running:
            if not messagebox.askyesno("还在转码", "正在转码，确定要中断并退出吗？\n"
                                                    "已转好的部分会留着，下次接着转。"):
                return
            self.stop_flag = True
            self.paused = False
            core.kill_all()          # 立刻掐掉 ffmpeg：窗口一关进程就没了，daemon 线程来不及收尾
        self.destroy()


def main():
    argv = [a for a in sys.argv[1:] if a.strip()]
    files = [a for a in argv if not a.startswith("--")]
    if "--cli" in argv:
        return core.main(files)
    app = App(files)
    app.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
