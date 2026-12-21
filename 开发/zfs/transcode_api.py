# -*- coding: utf-8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 初柊
"""视频转码工具后端 API（仅控制台 127.0.0.1 + X-Token）。

界面由 Electron 窗口里的 Vue 页面（/transcode）承担；转码逻辑复用
开发\\transcode\\core.py。工作区（文件、每文件设置、标准）与任务进度都放在
本模块，接口完全对齐旧版「视频转码工具」的交互（预设、按源裁选项、逐文件设置、
帮助/信息、暂停/取消/断点续转、完成提示）。
"""
import os
import threading
import time
from pathlib import Path

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

import zerolfs as E

# 冻结后端里程序根由 ZEROLFS_APP_DIR 给出（bin\ffmpeg.exe 在根目录）；开发时也可由外部指定。
if not os.environ.get("FFMPEG_PATH"):
    try:
        if (E.BIN_DIR / "ffmpeg.exe").is_file() or (E.BIN_DIR / "ffmpeg").is_file():
            os.environ["FFMPEG_PATH"] = str(E.BIN_DIR)
    except Exception:
        pass

from transcode import core as TC  # noqa: E402


# ---------------------------------------------------------------- 常量（与旧界面一致）
AUDIO_CODECS = [
    ("copy", "直接复制"), ("aac", "AAC"), ("ac3", "AC-3"), ("eac3", "E-AC-3"),
    ("dts", "DTS"), ("truehd", "TrueHD"), ("flac", "FLAC"), ("alac", "ALAC"),
    ("opus", "Opus"), ("mp3", "MP3"), ("pcm", "PCM"), ("none", "去掉"),
]
AUDIO_LABEL = dict(AUDIO_CODECS)
AUDIO_CODE = {v: k for k, v in AUDIO_CODECS}
AUDIO_BR = {
    "aac":  [96, 128, 160, 192, 224, 256, 320, 384, 448, 512, 576, 640],
    "ac3":  [128, 160, 192, 224, 256, 320, 384, 448, 512, 576, 640],
    "eac3": [128, 192, 256, 320, 384, 448, 512, 640, 768, 1024, 1536],
    "dts":  [384, 512, 640, 768, 960, 1152, 1280, 1536, 1920, 2048, 3072],
    "opus": [64, 96, 128, 160, 192, 256, 320, 448, 512],
    "mp3":  [96, 128, 160, 192, 224, 256, 320],
}
AUDIO_BR_MAX = {k: max(v) for k, v in AUDIO_BR.items()}
AUDIO_LOSSLESS = {"flac", "alac", "pcm", "truehd"}
AUDIO_MAX_CH = {"mp3": 2, "ac3": 6, "dts": 6, "eac3": 8}   # 与旧界面一致，其他编码默认 8
MP4_AUDIO_ENC_OK = {"aac", "ac3", "eac3", "alac", "mp3", "opus"}

CRF_WORDS = [
    (16, "接近原片"), (18, "视觉无损"), (20, "很清晰"), (22, "略有损失"),
    (24, "明显变小"), (26, "画质一般"), (28, "能看就行"),
]
VCODE_LABEL = {"copy": "直接复制", "h264": "H.264", "h265": "HEVC", "av1": "AV1"}
SPEED_LABEL = {"veryfast": "快", "medium": "均衡", "slow": "慢"}
HEIGHT_LABEL = {0: "保持", 1080: "1080p", 720: "720p", 480: "480p"}
COLOR_LABEL = {"auto": "自动", "sdr": "转 SDR", "hdr": "保留 HDR", "dv": "杜比视界"}
CH_LABEL = {"keep": "跟随源", "5.1": "5.1", "stereo": "立体声"}
SUB_LABEL = {"copy": "保留", "zh": "只留中文", "burn": "烧进画面", "none": "不保留"}

# 没有文件时，自定义面板仍沿用旧界面的初始候选
DEFAULT_UI_OPTS = {
    "vcodec": ["直接复制", "H.264", "HEVC", "AV1"],
    "color": ["自动", "转 SDR", "保留 HDR", "杜比视界"],
    "height": ["保持", "1080p", "720p", "480p"],
    "audio": [lbl for _, lbl in AUDIO_CODECS],
    "audio_br": ["原码率", "192k", "256k"],
    "ch": ["跟随源", "5.1", "立体声"],
    "sub": ["保留", "只留中文", "烧进画面", "不保留"],
}
DEFAULT_UI_OPT = {"color": True, "height": True, "audio": True, "ch": True,
                  "br": True, "sub": False, "vcopy_ok": True, "acopy_ok": True}


def crf_word(v):
    best = ""
    for thr, word in CRF_WORDS:
        if v >= thr:
            best = word
    return best


def parse_br(text):
    """「512」「512k」「512 kbps」→ 512；「原码率」→ 0；无效 → None。"""
    t = str(text or "").strip()
    if "原" in t or t.lower() == "copy":
        return 0
    digits = "".join(ch for ch in t if ch.isdigit())
    if not digits:
        return None
    return max(32, min(8192, int(digits)))


def br_text(br):
    return "原码率" if int(br or 0) <= 0 else "%dk" % int(br)


def _hms(sec):
    sec = int(sec)
    return "%02d:%02d:%02d" % (sec // 3600, sec % 3600 // 60, sec % 60)


def _fmt_mb(n):
    try:
        return TC._fmt_mb(n)
    except Exception:
        return str(n)


def info_blocks(path, d):
    """把 probe_full 的原始 JSON 整理成 [(标题, [(项, 值)])]，与旧版「视频信息」窗口一致。"""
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
        rows.append(("时长", _hms(dur) + "（%.1f 秒）" % dur))
    if size is not None:
        rows.append(("体积", _fmt_mb(size)))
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
                dv, dv_prof = True, TC._int(item.get("dv_profile"))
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
            blocks.append(("封面图", [x for x in rows if x[0] in ("编码", "分辨率", "像素格式")]))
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

    if not subs:
        blocks.append(("字幕", [
            ("内嵌字幕", "没有：这个文件里一条字幕轨都没有"),
            ("转码时", "外挂的 .srt / .ass 不会被读进来，只有内嵌轨才算数"),
        ]))
    else:
        text_idx = [i for i, x in enumerate(subs)
                    if (x.get("codec_name") or "").lower() in TC.TEXT_SUBS]
        rows = [("内嵌字幕", "%d 条（文字 %d、图形 %d）" % (
            len(subs), len(text_idx), len(subs) - len(text_idx)))]
        pick = None
        for i in text_idx:
            tags = subs[i].get("tags") or {}
            if TC.is_zh_sub({"lang": tags.get("language") or "",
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
            break
        codec = (t.get("codec_name") or "").lower()
        kind = "文字字幕" if codec in TC.TEXT_SUBS else "图形字幕"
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


def _cfg_to_dict(cfg):
    out = {}
    for k in TC.SETTING_FIELDS:
        out[k] = getattr(cfg, k)
    return out


# ---------------------------------------------------------------- 工作区 + 任务
class TranscodeManager:
    def __init__(self):
        self.lock = threading.RLock()
        self.job_done_seq = 0
        self._init_workspace()

    def _init_workspace(self):
        self.default_cfg = TC.Settings()
        self.cfg = self.default_cfg
        self.file_cfg = {}
        self.selected = None
        self.files = []                 # [{"path","name","info","describe"}]
        self.preset_key = "compat"
        self._opt = dict(DEFAULT_UI_OPT)
        self._ui_opts = {k: list(v) for k, v in DEFAULT_UI_OPTS.items()}
        self._ui_br_disabled = False
        # 任务状态
        self.job_running = False
        self.job_paused = False
        self.job_stop = False
        self.job_progress = 0.0
        self.job_eta = 0
        self.job_speed = 0.0
        self.job_status = ""
        self.job_last_note = ""
        self.job_outputs = []
        self.job_row_states = {}
        self.job_finish = None
        self.job_total = 0
        self.job_current_name = ""
        self.job_current_idx = -1

    # ---------------- 内部工具（全部在 lock 内调用）
    def _paths(self):
        return {f["path"] for f in self.files}

    def _file_cfg_for(self, path):
        return self.file_cfg.get(path, self.default_cfg)

    def _first_info(self):
        if self.selected and self.selected in self._paths():
            for f in self.files:
                if f["path"] == self.selected:
                    return f["info"]
        return self.files[0]["info"] if self.files else None

    def _sources(self):
        return [f["info"] for f in self.files if f["info"]]

    def _plan(self):
        info = self._first_info()
        return TC.build_plan(info, self.cfg) if info else None

    def _apply_selection(self):
        if self.selected:
            self.cfg = (self.file_cfg.get(self.selected)
                        or TC.clone_settings(self.default_cfg))
        else:
            self.cfg = self.default_cfg
        self.preset_key = ("compat" if (self.cfg.vcodec == "auto" and
                                        self.cfg.acodec == "auto") else "custom")

    def _commit_cfg(self):
        if self.selected and self.selected in self._paths():
            if TC.same_settings(self.cfg, self.default_cfg):
                self.file_cfg.pop(self.selected, None)
            else:
                self.file_cfg[self.selected] = self.cfg

    def _reset_progress(self):
        if self.job_running:
            return
        self.job_progress = 0.0
        self.job_eta = 0
        self.job_speed = 0.0
        self.job_status = ""
        self.job_last_note = ""
        self.job_finish = None

    def _display_cfg(self):
        c = self.cfg
        if c.vcodec != "auto" and c.acodec != "auto":
            return c
        d = TC.clone_settings(c)
        info = self._first_info()
        if info:
            plan = TC.build_plan(info, c)
            d.vcodec = "copy" if plan["vcodec_out"] == "copy" else plan["vcodec_out"]
            d.acodec = plan["acodec_out"]
            d.height = plan.get("height", c.height) or 0
        else:
            d.vcodec = "h264" if c.vcodec == "auto" else c.vcodec
            d.acodec = "aac" if c.acodec == "auto" else c.acodec
        return d

    def _adapt_options(self):
        """按当前这批源裁剪选项（与旧界面 _adapt_options 同逻辑）。"""
        changed = False
        if not self.files:
            self._opt = {"color": True, "height": True, "audio": True, "ch": True,
                         "br": True, "sub": False, "vcopy_ok": True, "acopy_ok": True}
            self._ui_opts = {k: list(v) for k, v in DEFAULT_UI_OPTS.items()}
            self._ui_br_disabled = False
            return
        if self.selected and self.selected in self._paths():
            info = None
            for f in self.files:
                if f["path"] == self.selected:
                    info = f["info"]
                    break
            infos = [info] if info else []
        else:
            infos = self._sources()
        if not infos:
            self._opt = {"color": True, "height": True, "audio": True, "ch": True,
                         "br": True, "sub": False, "vcopy_ok": True, "acopy_ok": True}
            self._ui_opts = {k: list(v) for k, v in DEFAULT_UI_OPTS.items()}
            self._ui_br_disabled = False
            return
        c = self.cfg
        disp = self._display_cfg()
        any_hdr = any(i["hdr"] for i in infos)
        any_dv = any(i.get("dv") for i in infos)
        max_h = max([i["height"] or 0 for i in infos] or [0])
        max_ch = max([i["channels"] or 0 for i in infos] or [0])
        has_audio = any(i["acodec"] for i in infos)

        # ---- 视频编码
        vcopy_ok = (c.container != "mp4") or all(
            (not i["vcodec"]) or i["vcodec"] in TC.MP4_VIDEO_OK for i in infos)
        vc_labels = (["直接复制"] if vcopy_ok else []) + ["H.264", "HEVC", "AV1"]
        cur_v = {"copy": "直接复制", "h264": "H.264", "h265": "HEVC",
                 "av1": "AV1"}.get(disp.vcodec, "H.264")
        if cur_v not in vc_labels:
            if c.vcodec != "auto":
                c.vcodec, changed = "h264", True
            cur_v = "H.264"

        # ---- 色彩
        dv_ok = any_dv and disp.vcodec != "av1"
        color_labels = ["自动", "转 SDR", "保留 HDR"] + (["杜比视界"] if dv_ok else [])
        cur = COLOR_LABEL.get(getattr(c, "color", "auto"), "自动")
        if cur not in color_labels:
            c.color, cur = "auto", "自动"
            changed = True

        # ---- 分辨率
        heights = ["保持"] + [lbl for val, lbl in ((1080, "1080p"), (720, "720p"),
                                                  (480, "480p")) if max_h > val]
        if c.vcodec == "copy" and c.height:
            c.height = 0
            changed = True
        if HEIGHT_LABEL.get(c.height, "保持") not in heights:
            c.height = 0
            changed = True

        # ---- 声音
        acopy_ok = (c.container != "mp4") or all(
            (not i["acodec"]) or i["acodec"] in TC.MP4_AUDIO_OK for i in infos)
        allowed = [k for k, _ in AUDIO_CODECS
                   if (k == "none" or (k == "copy" and acopy_ok)
                       or (k != "copy" and (c.container != "mp4" or k in MP4_AUDIO_ENC_OK)))]
        audio_labels = [AUDIO_LABEL[k] for k in allowed]
        ac = disp.acodec if disp.acodec in AUDIO_LABEL else "aac"
        if ac not in allowed:
            if c.acodec != "auto":
                c.acodec, changed = "aac", True
            ac = "aac" if "aac" in allowed else allowed[0]
        brs = AUDIO_BR.get(ac, [])
        br_labels = []
        if brs:
            want = int(getattr(c, "abitrate", 192) or 0)
            if want <= 0:
                br_labels = ["原码率"] + ["%dk" % b for b in sorted(brs)]
            else:
                cur_br = max(32, min(AUDIO_BR_MAX.get(ac, 2048), want))
                if cur_br != want:
                    c.abitrate, changed = cur_br, True
                br_labels = ["原码率"] + ["%dk" % b for b in sorted(set(list(brs) + [cur_br]))]
        br_useless = (ac in ("copy", "none")) or (ac in AUDIO_LOSSLESS)

        # ---- 字幕
        subs_list_t = [t for i in infos for t in (i.get("subs_list") or [])]
        has_zh = any(TC.is_zh_sub(x) for x in subs_list_t)
        has_text = any(x["text"] for x in subs_list_t)
        sub_labels = ["保留"] + (["只留中文"] if has_zh else []) + \
                     (["烧进画面"] if has_text else []) + ["不保留"]
        cur_s = SUB_LABEL.get(getattr(c, "sub", "copy"), "保留")
        if cur_s not in sub_labels:
            c.sub, cur_s = "copy", "保留"
            changed = True

        # ---- 声道
        can51 = max_ch >= 6 and AUDIO_MAX_CH.get(ac, 8) >= 6
        ch_labels = ["跟随源", "5.1", "立体声"] if can51 else ["跟随源", "立体声"]
        cur_ch = CH_LABEL.get(getattr(c, "chmode", "keep"), "跟随源")
        if cur_ch not in ch_labels:
            c.chmode, cur_ch = "keep", "跟随源"
            changed = True
        if changed:
            self._commit_cfg()

        has_subs = any(i["subs"] for i in infos)
        self._opt = {"color": any_hdr or any_dv,
                     "height": len(heights) > 1,
                     "audio": has_audio,
                     "br": has_audio and bool(brs),
                     "ch": has_audio and max_ch > 2 and ac not in ("copy", "none"),
                     "sub": has_subs,
                     "vcopy_ok": vcopy_ok, "acopy_ok": acopy_ok}
        self._ui_opts = {
            "vcodec": vc_labels,
            "color": color_labels,
            "height": heights,
            "audio": audio_labels,
            "audio_br": br_labels if br_labels else ["原码率"],
            "ch": ch_labels,
            "sub": sub_labels,
        }
        self._ui_br_disabled = br_useless

    # ---------------- 对外操作
    def reset_workspace(self):
        with self.lock:
            if self.job_running:
                return {"ok": False, "msg": "正在转码，稍后再试", "state": self._view()}
            self._init_workspace()
            return {"ok": True, "msg": "", "state": self._view()}

    def add_paths(self, paths):
        with self.lock:
            if self.job_running:
                return {"ok": False, "msg": "正在转码，不能修改文件列表", "state": self._view()}
            src = [str(p) for p in (paths or []) if str(p or "").strip()]
            if not src:
                return {"ok": False, "msg": "没有选择文件", "state": self._view()}
            try:
                found = TC.collect_files(src)
            except Exception:
                found = []
            if not found:
                return {"ok": False, "msg": "没找到视频文件（支持 mp4 / mkv / mov / avi / webm 等）",
                        "state": self._view()}
            self._reset_progress()
            first_time = not self.files
            existing = self._paths()
            added = 0
            for f in found:
                key = str(f)
                if key in existing:
                    continue
                try:
                    info = TC.probe(f)
                except Exception:
                    info = None
                self.files.append({
                    "path": key,
                    "name": Path(key).name,
                    "info": info,
                    "describe": TC.describe(info) if info else "读不出这个文件",
                })
                existing.add(key)
                added += 1
            if first_time and self.files:
                self._on_preset("compat")
            return {"ok": True, "msg": "" if added else "", "added": added,
                    "state": self._view()}

    def remove_path(self, path):
        with self.lock:
            if self.job_running:
                return {"ok": False, "msg": "正在转码，不能修改文件列表", "state": self._view()}
            self._reset_progress()
            key = str(path or "")
            self.files = [f for f in self.files if f["path"] != key]
            self.file_cfg.pop(key, None)
            self.job_row_states.pop(key, None)
            if self.selected == key:
                self.selected = None
                self._apply_selection()
            return {"ok": True, "msg": "", "state": self._view()}

    def clear_files(self):
        with self.lock:
            if self.job_running:
                return {"ok": False, "msg": "正在转码，不能修改文件列表", "state": self._view()}
            self._reset_progress()
            self.files = []
            self.file_cfg = {}
            self.selected = None
            self.job_row_states = {}
            self._apply_selection()
            return {"ok": True, "msg": "", "state": self._view()}

    def select_path(self, path):
        with self.lock:
            if self.job_running:
                return {"ok": False, "msg": "", "state": self._view()}
            key = str(path) if path is not None else ""
            if not key:
                self.selected = None
            else:
                self.selected = None if self.selected == key else key
                if self.selected and self.selected not in self._paths():
                    self.selected = None
            self._apply_selection()
            return {"ok": True, "msg": "", "state": self._view()}

    def _on_preset(self, key):
        self.preset_key = key if key in ("compat", "custom") else "compat"
        if not self.selected:
            self.file_cfg.clear()
        c = self.cfg
        if self.preset_key == "compat":
            c.container, c.vcodec, c.tag = "mp4", "auto", "hvc1"
            c.crf, c.speed, c.height, c.color = 18, "medium", 0, "auto"
            c.acodec, c.abitrate, c.chmode = "auto", 192, "keep"
            c.sub = "copy"
        else:
            if c.vcodec == "auto":
                c.vcodec = "h264"
            if c.acodec == "auto":
                c.acodec = "aac"
        self._commit_cfg()

    def preset(self, key):
        with self.lock:
            if self.job_running:
                return {"ok": False, "msg": "", "state": self._view()}
            self._on_preset(str(key or ""))
            return {"ok": True, "msg": "", "state": self._view()}

    def update(self, changes):
        with self.lock:
            if self.job_running:
                return {"ok": False, "msg": "", "state": self._view()}
            if not isinstance(changes, dict) or not changes:
                return {"ok": True, "msg": "", "state": self._view()}
            c = self.cfg
            if set(changes.keys()) == {"crf"}:
                try:
                    c.crf = max(16, min(30, int(changes.get("crf"))))
                except (TypeError, ValueError):
                    pass
                if self.preset_key != "custom":
                    self.preset_key = "custom"
                self._commit_cfg()
                return {"ok": True, "msg": "", "state": self._view()}

            disp = self._display_cfg()
            # 与旧界面一致：动任何一个细节控件，auto 会先落成面板上显示的具体值
            if c.vcodec == "auto":
                c.vcodec = disp.vcodec if disp.vcodec in ("copy", "h264", "h265", "av1") else "h264"
            if c.acodec == "auto":
                c.acodec = disp.acodec if disp.acodec in AUDIO_LABEL else "aac"
            if not TC.nvenc_ok():
                c.hwaccel = False

            if "container" in changes:
                c.container = "mp4" if changes.get("container") == "mp4" else "mkv"
            if "vcodec" in changes:
                v = str(changes.get("vcodec") or "")
                if v in ("copy", "h264", "h265", "av1"):
                    c.vcodec = v
            if "hwaccel" in changes:
                c.hwaccel = bool(changes.get("hwaccel")) and TC.nvenc_ok()
            if "tag" in changes:
                c.tag = "hvc1" if changes.get("tag") == "hvc1" else "hev1"
            if "speed" in changes:
                s = str(changes.get("speed") or "")
                if s in ("veryfast", "medium", "slow"):
                    c.speed = s
            if "height" in changes:
                try:
                    hv = int(changes.get("height"))
                except (TypeError, ValueError):
                    hv = c.height
                if hv in (0, 1080, 720, 480):
                    c.height = hv
            if "color" in changes:
                col = str(changes.get("color") or "")
                if col in ("auto", "sdr", "hdr", "dv"):
                    c.color = col
            if c.vcodec == "copy":
                c.height = 0

            prev_ac = c.acodec
            new_ac = str(changes.get("acodec")) if "acodec" in changes else c.acodec
            if new_ac not in AUDIO_LABEL:
                new_ac = c.acodec
            if new_ac != prev_ac:
                c.acodec = new_ac
                if c.acodec not in AUDIO_LOSSLESS and c.acodec not in ("copy", "none") \
                        and int(getattr(c, "abitrate", 0) or 0) > 0:
                    c.abitrate = {"aac": 192, "ac3": 448, "eac3": 640,
                                  "dts": 1536, "opus": 160, "mp3": 192}.get(
                                      c.acodec, c.abitrate)
            else:
                c.acodec = new_ac
                if "abitrate" in changes:
                    v = parse_br(changes.get("abitrate"))
                    if v is not None:
                        c.abitrate = v
            if "chmode" in changes:
                chm = str(changes.get("chmode") or "")
                if chm in ("keep", "5.1", "stereo"):
                    c.chmode = chm
            if "sub" in changes:
                sb = str(changes.get("sub") or "")
                if sb in ("copy", "zh", "burn", "none"):
                    c.sub = sb
            if "crf" in changes:
                try:
                    c.crf = max(16, min(30, int(changes.get("crf"))))
                except (TypeError, ValueError):
                    pass
            self.preset_key = "custom"
            self._commit_cfg()
            return {"ok": True, "msg": "", "state": self._view()}

    def info(self, path):
        with self.lock:
            key = str(path or "")
            if not any(f["path"] == key for f in self.files):
                return {"ok": False, "msg": "文件不在列表里"}
        try:
            d = TC.probe_full(key)
        except Exception:
            d = None
        if not d:
            return {"ok": False, "msg": "读不出这个文件的信息（可能不是能解析的视频）。"}
        blocks = [{"title": title, "rows": [[k, v] for k, v in rows]}
                  for title, rows in info_blocks(key, d)]
        return {"ok": True, "msg": "", "name": Path(key).name, "blocks": blocks}

    # ---------------- 任务
    def start(self):
        with self.lock:
            if self.job_running:
                return {"ok": False, "msg": "正在转码中", "state": self._view()}
            if not self.files:
                return {"ok": False, "msg": "先添加视频", "state": self._view()}
            view = self._view()
            if view.get("warnings"):
                return {"ok": False, "msg": "有文件还没准备好：" + view["warnings"], "state": view}
            jobs = [(f["path"], f["info"],
                     TC.clone_settings(self._file_cfg_for(f["path"])))
                    for f in self.files]
            if not jobs:
                return {"ok": False, "msg": "先添加视频", "state": view}
            self.job_running = True
            self.job_paused = False
            self.job_stop = False
            self.job_progress = 0.0
            self.job_eta = 0
            self.job_speed = 0.0
            self.job_status = "准备中…"
            self.job_last_note = ""
            self.job_outputs = []
            self.job_finish = None
            self.job_total = len(jobs)
            self.job_current_name = ""
            self.job_current_idx = -1
            self.job_row_states = {p: "" for p, _i, _c in jobs}
            threading.Thread(target=self._worker, args=(jobs,), daemon=True).start()
            return {"ok": True, "msg": "", "state": self._view()}

    def _worker(self, jobs):
        total = len(jobs)
        ok = 0
        for idx, (path, info, cfg) in enumerate(jobs):
            with self.lock:
                if self.job_stop:
                    break
            if info is None:
                try:
                    info = TC.probe(path)
                except Exception:
                    info = None
            with self.lock:
                self.job_current_idx = idx
                self.job_current_name = Path(path).name
                self.job_status = "[%d/%d] %s" % (idx + 1, total, Path(path).name)
                self.job_row_states[path] = "转码中"

            def prog(p, eta, speed, idx=idx, total=total):
                with self.lock:
                    gp = max(0.0, min(1.0, (idx + p) / total))
                    self.job_progress = gp
                    self.job_eta = eta or 0
                    self.job_speed = speed or 0
                    txt = "%.0f%%" % (gp * 100)
                    if eta and eta > 1:
                        txt += " · 剩余 %s" % TC.fmt_eta(eta)
                    if speed and speed > 0:
                        txt += " · %.1f×" % speed
                    self.job_status = txt

            def logmsg(m):
                if m:
                    with self.lock:
                        self.job_last_note = m

            def should_stop():
                return self.job_stop

            def is_paused():
                return self.job_paused

            def on_pause(on):
                with self.lock:
                    if self.job_paused and not on:
                        self.job_status = "这一段转完就停在原地（系统不允许挂起进程）"

            try:
                good, out = TC.transcode(path, info, cfg,
                                         on_progress=prog,
                                         on_log=logmsg,
                                         should_stop=should_stop,
                                         is_paused=is_paused,
                                         on_pause=on_pause)
            except Exception as exc:
                with self.lock:
                    self.job_last_note = "失败：%s ｜ %s" % (Path(path).name, exc)
                good, out = False, None
            with self.lock:
                if good:
                    ok += 1
                    if out:
                        self.job_outputs.append(str(out))
                self.job_row_states[path] = "✓ 完成" if good else "✗ 失败"
        self._finish(ok, total)

    def _finish(self, ok, total):
        with self.lock:
            stopped = bool(self.job_stop)
            self.job_running = False
            self.job_paused = False
            finish = {"ok": ok, "total": total, "stopped": stopped,
                      "offer_open": bool(ok and not stopped)}
            if stopped:
                self.job_status = "已停止（已完成 %d 个）" % ok
                note = self.job_last_note if self.job_last_note.startswith(
                    ("已停止", "已取消")) else ""
                detail = note or "已停止：已转出的部分都留着，再点「开始转码」会接着往下转"
                self.job_progress = 0.0
            else:
                self.job_status = "全部完成：%d/%d 成功" % (ok, total)
                self.job_progress = 1.0 if ok else 0.0
                if ok < total:
                    note = self.job_last_note if self.job_last_note.startswith(
                        ("失败", "找不到", "读不出", "合并")) else ""
                    detail = note or ("有文件没转成功：点文件行上的「信息」看源文件情况，"
                                      "常见原因是磁盘满了或路径没写权限")
                elif ok:
                    detail = "输出在：%s" % Path(self.job_outputs[-1]).parent
                else:
                    detail = ""
            finish["status"] = self.job_status
            finish["detail"] = detail
            finish["outputs"] = list(self.job_outputs)
            finish["folder"] = str(Path(self.job_outputs[-1]).parent) if self.job_outputs else ""
            self.job_finish = finish
            self.job_done_seq += 1

    def toggle_pause(self):
        with self.lock:
            if not self.job_running:
                return {"ok": False, "msg": "", "state": self._view()}
            self.job_paused = not self.job_paused
            if self.job_paused:
                self.job_status = "已暂停 · 点「继续」接着转"
            else:
                self.job_status = "继续转码…"
            return {"ok": True, "msg": "", "state": self._view()}

    def cancel(self):
        with self.lock:
            if self.job_running and not self.job_stop:
                self.job_stop = True
                self.job_paused = False
                self.job_status = "正在停止…"
            return {"ok": True, "msg": "", "state": self._view()}

    def abort(self):
        """窗口关闭时中断：立刻掐掉当前 ffmpeg（已转好的分段保留）。"""
        with self.lock:
            if self.job_running:
                self.job_stop = True
                self.job_paused = False
                self.job_status = "正在停止…"
        try:
            TC.kill_all()
        except Exception:
            pass
        return {"ok": True, "msg": "", "state": self._view()}

    def abort_all(self):
        with self.lock:
            if self.job_running:
                self.job_stop = True
                self.job_paused = False
        try:
            TC.kill_all()
        except Exception:
            pass

    def open_folder(self):
        with self.lock:
            folder = ""
            if self.job_outputs:
                folder = str(Path(self.job_outputs[-1]).parent)
        if not folder or not Path(folder).is_dir():
            return {"ok": False, "msg": "输出文件夹不存在或已被移走"}
        try:
            if os.name == "nt":
                os.startfile(folder)  # noqa: S606
            else:
                import subprocess
                subprocess.Popen(["xdg-open", folder])
            return {"ok": True, "msg": folder}
        except Exception as exc:
            return {"ok": False, "msg": "打开文件夹失败：%s" % exc}

    # ---------------- 视图
    def _view(self):
        n = len(self.files)
        custom = (self.preset_key == "custom") or (self.selected is not None)
        if custom:
            self._adapt_options()
        c = self.cfg
        info = self._first_info()
        plan = self._plan()
        disp = self._display_cfg()

        if custom:
            if self.selected:
                target_label = Path(self.selected).name
            else:
                target_label = "全部 %d 个" % n
        else:
            target_label = "全部 %d 个" % n if n else ""

        reencode = plan["reencode"] if plan else (c.vcodec != "copy")
        if plan:
            out_hevc = (plan["vcodec_out"] == "h265" or
                        (plan["vcodec_out"] == "copy" and info and info["vcodec"] == "hevc"))
        else:
            out_hevc = (c.vcodec == "h265")
        opt = self._opt
        vis = {
            "tag": bool(c.container == "mp4" and out_hevc),
            "crf": bool(reencode),
            "speed": bool(reencode),
            "height": bool(reencode and opt.get("height", True)),
            "color": bool(reencode and opt.get("color", True)),
            "quality_group": bool(reencode),
            "audio": bool(opt.get("audio", True)),
            "br": bool(opt.get("br", True)),
            "ch": bool(opt.get("ch", True)),
            "sub": bool(opt.get("sub", False)),
            "sound_group": bool(opt.get("audio", True)),
        }
        if not custom:
            vis = {k: False for k in vis}
        _vc_show = c.vcodec if c.vcodec in ("copy", "h264", "h265", "av1") else "h264"
        hw_available = bool(TC.nvenc_ok())
        hw_enabled = bool(custom and reencode and _vc_show in ("h264", "h265") and hw_available)

        # 文件行
        files_out = []
        for f in self.files:
            fcfg = self.file_cfg.get(f["path"])
            custom_f = bool(fcfg) and not TC.same_settings(fcfg, self.default_cfg)
            files_out.append({
                "path": f["path"],
                "name": f["name"],
                "describe": f["describe"],
                "selected": f["path"] == self.selected,
                "custom": custom_f,
                "state": self.job_row_states.get(f["path"], ""),
            })

        # 底部流水线
        warnings = []
        if not n:
            summary = "先添加视频，再用上面的标准开始转换。"
            summary_muted = True
            detail = "输出放在原文件旁边，原片不会被改动。"
            can_start = False
        else:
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
                out_hevc_p = plan["vcodec_out"] == "h265" or (
                    plan["vcodec_out"] == "copy" and info and info["vcodec"] == "hevc")
                if out_hevc_p and c.container == "mp4":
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
            if self.selected and self.selected in self._paths():
                head = "%s → " % Path(self.selected).name
            else:
                head = "%d 个视频 → " % n
            summary = head + " · ".join(parts)
            summary_muted = False

            bits = []
            if plan:
                try:
                    size, cost = TC.estimate(info, c, plan)
                except Exception:
                    size, cost = "", ""
                if size:
                    bits.append("预计%s，%s" % (size, cost))
            bits.append("输出到原文件旁边")
            if n > 1 and c.vcodec == "auto":
                bits.append("每个文件各自判断，能直接播的不会重压")
            detail = "　".join(bits)

            for f in self.files:
                if not f["info"]:
                    continue
                try:
                    pl = TC.build_plan(f["info"], self._file_cfg_for(f["path"]))
                except Exception:
                    continue
                for w in pl.get("warn") or []:
                    if w not in warnings:
                        warnings.append(w)
            can_start = not bool(warnings)

        finish = self.job_finish
        job = {
            "running": self.job_running,
            "paused": self.job_paused,
            "stopping": bool(self.job_running and self.job_stop),
            "status": self.job_status,
            "progress": self.job_progress,
            "percent": int(round(self.job_progress * 100)),
            "eta": self.job_eta,
            "speed": self.job_speed,
            "last_note": self.job_last_note,
            "outputs": list(self.job_outputs),
            "finish": finish,
            "done_seq": self.job_done_seq,
            "total": self.job_total,
            "current_name": self.job_current_name,
        }
        caps = {
            "video_ext": sorted(TC.VIDEO_EXT),
            "nvenc": hw_available,
            "ffmpeg": bool(TC.find_tool("ffmpeg")),
        }
        state = {
            "files": files_out,
            "count": n,
            "selected": self.selected,
            "preset_key": self.preset_key,
            "custom_panel": custom,
            "target_label": target_label,
            "display": {
                "container": disp.container,
                "vcodec": VCODE_LABEL.get(disp.vcodec, "H.264"),
                "tag": disp.tag,
                "crf": int(disp.crf),
                "crf_word": crf_word(int(disp.crf)),
                "speed": SPEED_LABEL.get(disp.speed, "均衡"),
                "height": HEIGHT_LABEL.get(disp.height, "保持"),
                "color": COLOR_LABEL.get(getattr(disp, "color", "auto"), "自动"),
                "acodec": AUDIO_LABEL.get(disp.acodec, "AAC"),
                "abitrate": int(getattr(disp, "abitrate", 192) or 0),
                "abitrate_text": br_text(getattr(disp, "abitrate", 192)),
                "chmode": CH_LABEL.get(getattr(disp, "chmode", "keep"), "跟随源"),
                "sub": SUB_LABEL.get(getattr(disp, "sub", "copy"), "保留"),
                "hwaccel": bool(getattr(disp, "hwaccel", False)),
            },
            "options": self._ui_opts,
            "ui": {
                "hw_available": hw_available,
                "hw_enabled": hw_enabled,
                "br_disabled": bool(self._ui_br_disabled),
            },
            "visible": vis,
            "summary": summary,
            "summary_muted": bool(summary_muted),
            "detail": detail,
            "warnings": "；".join(warnings),
            "can_start": bool(can_start and not self.job_running),
            "job": job,
            "caps": caps,
        }
        return state

    def get_state(self):
        with self.lock:
            return {"ok": True, "msg": "", "state": self._view()}


MGR = TranscodeManager()


def abort_all():
    try:
        MGR.abort_all()
    except Exception:
        pass


# ---------------------------------------------------------------- FastAPI 路由
def _json(obj, code=200):
    return JSONResponse(obj, status_code=code, headers={"Cache-Control": "no-store"})


async def _body(request: Request, limit: int = 1024 * 1024):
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
        import json as _jsonlib
        obj = _jsonlib.loads(raw)
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def register(app):
    """把转码接口挂到控制台 FastAPI（仅 127.0.0.1 + X-Token，中间件统一校验）。"""

    @app.get("/api/transcode/state")
    async def tr_state():
        return _json(await run_in_threadpool(MGR.get_state))

    @app.post("/api/transcode/workspace/reset")
    async def tr_reset():
        return _json(await run_in_threadpool(MGR.reset_workspace))

    @app.post("/api/transcode/workspace/add")
    async def tr_add(request: Request):
        d = await _body(request)
        paths = d.get("paths")
        if not isinstance(paths, list):
            paths = [paths] if paths else []
        return _json(await run_in_threadpool(lambda: MGR.add_paths(paths)))

    @app.post("/api/transcode/workspace/remove")
    async def tr_remove(request: Request):
        d = await _body(request)
        return _json(await run_in_threadpool(lambda: MGR.remove_path(d.get("path"))))

    @app.post("/api/transcode/workspace/clear")
    async def tr_clear():
        return _json(await run_in_threadpool(MGR.clear_files))

    @app.post("/api/transcode/workspace/select")
    async def tr_select(request: Request):
        d = await _body(request)
        return _json(await run_in_threadpool(lambda: MGR.select_path(d.get("path"))))

    @app.post("/api/transcode/workspace/preset")
    async def tr_preset(request: Request):
        d = await _body(request)
        return _json(await run_in_threadpool(lambda: MGR.preset(d.get("key"))))

    @app.post("/api/transcode/workspace/update")
    async def tr_update(request: Request):
        d = await _body(request)
        changes = d.get("changes")
        if not isinstance(changes, dict):
            changes = {}
        return _json(await run_in_threadpool(lambda: MGR.update(changes)))

    @app.post("/api/transcode/workspace/info")
    async def tr_info(request: Request):
        d = await _body(request)
        return _json(await run_in_threadpool(lambda: MGR.info(d.get("path"))))

    @app.post("/api/transcode/start")
    async def tr_start():
        return _json(await run_in_threadpool(MGR.start))

    @app.post("/api/transcode/pause")
    async def tr_pause():
        return _json(await run_in_threadpool(MGR.toggle_pause))

    @app.post("/api/transcode/cancel")
    async def tr_cancel():
        return _json(await run_in_threadpool(MGR.cancel))

    @app.post("/api/transcode/abort")
    async def tr_abort():
        return _json(await run_in_threadpool(MGR.abort))

    @app.post("/api/transcode/open_folder")
    async def tr_open_folder():
        return _json(await run_in_threadpool(MGR.open_folder))
