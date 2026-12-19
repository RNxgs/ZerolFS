# -*- coding: utf-8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
"""内核自测。

用法：py -3 test_core.py            # 造临时测试片 → 跑全部组合 → 清理
      py -3 test_core.py --keep     # 跑完保留测试目录

只测 core（不看界面），验证输出流的编码、标签、色彩、字幕是否真的符合预期。
"""
import json
import os
import threading
import time
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent                     # zerolfs 根目录（含 bin\ffmpeg.exe）
os.environ.setdefault("FFMPEG_PATH", str(ROOT / "bin"))
sys.path.insert(0, str(HERE))

import core            # noqa: E402

FFMPEG = core.find_tool("ffmpeg")
FFPROBE = core.find_tool("ffprobe")


def run(cmd):
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise RuntimeError("%s 失败：%s" % (cmd[0], (r.stderr or "")[-400:]))
    return r


def make_fixtures(d):
    """造几种典型源：普通 h264、hev1 标签的 HEVC、HDR 的 MKV、带字幕和 PCM 的 MKV。"""
    d = Path(d)
    run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=25:duration=3",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
         "-c:v", "libx264", "-crf", "20", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-shortest", str(d / "h264.mp4")])
    run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=25:duration=3",
         "-f", "lavfi", "-i", "sine=frequency=660:duration=3",
         "-c:v", "libx265", "-tag:v", "hev1", "-pix_fmt", "yuv420p",
         "-x265-params", "log-level=error", "-c:a", "ac3", "-shortest",
         str(d / "hev1.mp4")])
    run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25:duration=3",
         "-f", "lavfi", "-i", "sine=frequency=880:duration=3",
         "-c:v", "libx265", "-pix_fmt", "yuv420p10le",
         "-x265-params", "log-level=error:colorprim=bt2020:transfer=smpte2084:"
                         "colormatrix=bt2020nc:hdr10=1",
         "-c:a", "aac", "-shortest", str(d / "hdr.mkv")])
    srt = d / "sub.srt"
    srt.write_text("1\n00:00:01,000 --> 00:00:02,000\n测试字幕\n", encoding="utf-8")
    run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25:duration=3",
         "-f", "lavfi", "-i", "sine=frequency=300:duration=3", "-i", str(srt),
         "-map", "0:v", "-map", "1:a", "-map", "2:s",
         "-c:v", "libx264", "-crf", "22", "-pix_fmt", "yuv420p",
         "-c:a", "pcm_s16le", "-c:s", "srt",
         "-metadata:s:s:0", "language=chi", "-shortest", str(d / "subs.mkv")])
    # 5.1 音轨的片子：验证「声道 → 5.1」真的写进 -ac 6
    run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25:duration=3",
         "-f", "lavfi", "-i", "aevalsrc=0.1*sin(440*t)|0.1*sin(450*t)|0.1*sin(460*t)|"
                             "0.1*sin(470*t)|0.1*sin(480*t)|0.1*sin(490*t):s=48000:d=3",
         "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-crf", "24",
         "-pix_fmt", "yuv420p", "-c:a", "ac3", "-ac", "6", "-shortest",
         str(d / "multi.mkv")])
    # 片名带英文撇号：烧字幕时路径要进滤镜，转义错一个字符就直接 Filter not found
    shutil.copy(str(d / "subs.mkv"), str(d / "it's a test.mkv"))
    # 长一点、带关键帧和字幕的片子：分段转码 / 断点续转 / 暂停 用
    run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:duration=75",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=75",
         "-c:v", "libx264", "-crf", "30", "-preset", "veryfast", "-g", "50",
         "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "64k", str(d / "long.mp4")])
    run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
         "-i", str(d / "long.mp4"), "-c", "copy", str(d / "long.mkv")])
    av_in = ["-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:duration=3"]
    av_out = ["-c:v", "libx264", "-crf", "32", "-preset", "veryfast",
              "-pix_fmt", "yuv420p"]

    def ademo(name, aargs, extra_out):
        run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y"] + av_in
            + ["-f", "lavfi", "-i"] + aargs + av_out + extra_out
            + ["-shortest", str(d / name)])

    six = "aevalsrc=0.1*sin(400*t)|0.1*sin(410*t)|0.1*sin(420*t)|0.1*sin(430*t)|" \
          "0.1*sin(440*t)|0.1*sin(450*t):s=48000:d=3:c=5.1"
    eight = "aevalsrc=" + "|".join("0.1*sin(%d*t)" % (400 + 10 * i) for i in range(8)) \
            + ":s=48000:d=3:c=7.1"
    seven = "aevalsrc=" + "|".join("0.1*sin(%d*t)" % (400 + 10 * i) for i in range(7)) \
            + ":s=48000:d=3:c=6.1"
    two_44 = "sine=frequency=440:sample_rate=44100:duration=3"
    two_32 = "sine=frequency=440:sample_rate=32000:duration=3"

    ademo("ac3_51side.mkv", [six], ["-c:a", "ac3", "-ac", "6",
                                     "-channel_layout", "5.1(side)"])
    ademo("flac_71.mkv", [eight], ["-c:a", "flac", "-ac", "8"])
    ademo("truehd_51.mkv", [six], ["-c:a", "truehd", "-strict", "-2", "-ac", "6"])
    ademo("alac.mp4", ["sine=frequency=440:duration=3"], ["-c:a", "alac"])
    ademo("mp3.mp4", ["sine=frequency=440:duration=3"],
          ["-c:a", "libmp3lame", "-b:a", "192k"])
    ademo("aac44.mp4", [two_44], ["-c:a", "aac"])
    ademo("ac3_32k.mkv", [two_32], ["-c:a", "ac3", "-ac", "2"])
    ademo("aac61.mp4", [seven], ["-c:a", "aac", "-channel_layout", "6.1"])
    # 10-bit 片源：谁都能播要压成 8-bit
    run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
         "testsrc2=size=320x180:rate=25:duration=3", "-c:v", "libx264", "-crf",
         "30", "-preset", "veryfast", "-pix_fmt", "yuv420p10le", "-an",
         str(d / "hi10p.mkv")])
    run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
         "testsrc2=size=320x180:rate=25:duration=3", "-c:v", "libx265", "-crf",
         "32", "-preset", "ultrafast", "-pix_fmt", "yuv420p10le",
         "-x265-params", "log-level=error", "-an", str(d / "hevc10.mkv")])
    # 多音轨：5.1(side) 主音轨 + 2.0 评论轨（别拿主音轨的布局去改评论轨）
    run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y"] + av_in
        + ["-f", "lavfi", "-i", six,
           "-f", "lavfi", "-i", "sine=frequency=300:sample_rate=48000:duration=3",
           "-map", "0:v", "-map", "1:a", "-map", "2:a"] + av_out
        + ["-c:a", "ac3", "-ac:a:0", "6", "-channel_layout:a:0", "5.1(side)",
           "-ac:a:1", "2", "-shortest", str(d / "multi_mixed.mkv")])

    srt2 = d / "long.srt"
    srt2.write_text("1\n00:00:40,000 --> 00:00:44,000\n分段字幕\n", encoding="utf-8")
    run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-i", str(d / "long.mkv"),
         "-i", str(srt2), "-map", "0", "-map", "1:s", "-c", "copy", "-c:s", "srt",
         str(d / "longsub.mkv")])
    return d


def inspect(p):
    data = json.loads(run([FFPROBE, "-v", "error", "-print_format", "json",
                           "-show_format", "-show_streams", str(p)]).stdout)
    v = next((s for s in data["streams"] if s["codec_type"] == "video"), {})
    a = next((s for s in data["streams"] if s["codec_type"] == "audio"), {})
    subs = [s for s in data["streams"] if s["codec_type"] == "subtitle"]
    return {
        "ext": Path(p).suffix, "vcodec": v.get("codec_name"),
        "tag": v.get("codec_tag_string"), "pix": v.get("pix_fmt"),
        "trc": v.get("color_transfer"), "h": v.get("height"),
        "acodec": a.get("codec_name"), "ch": a.get("channels"), "subs": len(subs),
        "dur": round(float(data["format"].get("duration", 0) or 0), 1),
    }


def case(folder, title, src, expect, expect_plan=None, **kw):
    cfg = core.Settings()
    for k, v in kw.items():
        setattr(cfg, k, v)
    path = Path(folder) / src
    info = core.probe(path)
    plan = core.build_plan(info, cfg)
    print("\n=== %s ===" % title)
    print("  源  :", core.describe(info))
    print("  参数:", " ".join(plan["args"]))
    if plan["warn"]:
        print("  警告:", " | ".join(plan["warn"]))
    for k, v in (expect_plan or {}).items():
        if plan.get(k) != v:
            print("  ✗ 方案不符：%s 期望 %s 实得 %s" % (k, v, plan.get(k)))
            return False
    ok, out = core.transcode(path, info, cfg)
    if not ok:
        print("  ✗ 转码失败")
        return False
    got = inspect(out)
    print("  结果:", got)
    bad = ["%s 期望 %s 实得 %s" % (k, v, got.get(k))
           for k, v in expect.items() if got.get(k) != v]
    if bad:
        print("  ✗", "; ".join(bad))
        return False
    print("  ✓ 通过")
    return True


def chunk_tests(folder):
    """分段转码 / 暂停继续 / 取消保留断点 的自测。返回 [(说明, 是否通过)]。"""
    folder = Path(folder)
    checks = []
    old = core.CHUNK_SEC
    core.CHUNK_SEC = 20.0            # 测试片只有 75 秒，段切小点
    try:
        src = folder / "long.mp4"
        info = core.probe(src)
        dur = info["duration"]
        cfg = core.Settings()
        cfg.container, cfg.vcodec, cfg.acodec = "mp4", "h264", "aac"
        cfg.crf, cfg.speed = 30, "veryfast"
        jd = core.job_dir(info, cfg)

        # ---- 1. 要重压的片子：分几段转完，拼起来必须和源一样长
        core.drop_job(jd)
        logs = []
        good, out = core.transcode(src, info, cfg, on_log=logs.append)
        got = inspect(out) if good else {}
        checks.append(("分段重压：%.1f 秒 → %s 秒（%d 段）"
                       % (dur, got.get("dur"), len(core.chunk_bounds(dur, 20.0))),
                       good and abs((got.get("dur") or 0) - dur) < 0.6
                       and got.get("vcodec") == "h264"))
        checks.append(("分段重压：转完把断点目录清掉", not jd.exists()))

        # ---- 2. 中途取消：已转好的段要留着
        # 这段故意用慢一档的编码，否则几十毫秒就转完了，根本来不及取消
        slow = core.clone_settings(cfg)
        slow.crf, slow.speed = 20, "slow"
        jd2 = core.job_dir(info, slow)
        core.drop_job(jd2)
        flag = {"stop": False}

        def cutoff(p, eta, speed):
            if p > 0.45:
                flag["stop"] = True

        good1, _ = core.transcode(src, info, slow, on_progress=cutoff,
                                  on_log=lambda m: None,
                                  should_stop=lambda: flag["stop"])
        kept = core.chunk_count(jd2, ".mp4") if jd2.exists() else 0
        checks.append(("取消后已转出的段留在硬盘上（%d 段）" % kept, (not good1) and kept >= 1))

        # ---- 3. 再转同一个文件：接着上次的段继续，成品照样完整
        logs2 = []
        good2, out2 = core.transcode(src, info, slow, on_log=logs2.append)
        resumed = any("接着上次" in m for m in logs2)
        d2 = (inspect(out2)["dur"] if good2 else 0) or 0
        checks.append(("再转同一个文件接着转（%s，%s 秒）"
                       % ("识别到断点" if resumed else "没识别到断点", d2),
                       good2 and resumed and abs(d2 - dur) < 0.6))

        # ---- 4. 暂停 / 继续：挂起期间进度不能往前走，放开后能转完
        core.drop_job(jd)
        samples = []
        ctrl = {"pause": False}
        marks = {"t_pause": [0.0], "t_resume": [0.0]}

        def prog(p, eta, speed):
            samples.append((time.time(), p))

        def controller():
            time.sleep(1.2)
            ctrl["pause"] = True
            marks["t_pause"][0] = time.time()
            time.sleep(2.0)
            marks["t_resume"][0] = time.time()
            ctrl["pause"] = False

        t = threading.Thread(target=controller, daemon=True)
        t.start()
        logs3 = []
        good3, out3 = core.transcode(src, info, cfg, on_progress=prog,
                                     on_log=logs3.append,
                                     is_paused=lambda: ctrl["pause"])
        t.join(5)

        def at(when):
            ps = [p for (ts, p) in samples if ts <= when]
            return ps[-1] if ps else 0.0

        p_at = at(marks["t_pause"][0] + 0.4)     # 挂起生效后的进度
        p_res = at(marks["t_resume"][0] - 0.15)  # 放开前的进度
        d3 = (inspect(out3)["dur"] if good3 else 0) or 0
        checks.append(("暂停 2 秒期间进度不动（%.0f%% → %.0f%%）"
                       % (p_at * 100, p_res * 100),
                       good3 and abs(d3 - dur) < 0.6 and abs(p_res - p_at) < 0.15))

        # ---- 5. 另一个窗口正占着这个文件的断点：不能两个一起转
        core.drop_job(jd2)
        hold = core.lock_job(jd2)
        try:
            logs4 = []
            good4, out4 = core.transcode(src, info, slow, on_log=logs4.append)
            busy = any("另一个窗口" in m for m in logs4)
        finally:
            if hold:
                hold.close()
        checks.append(("同一个文件已经在转时不再并排转", (not good4) and busy))

        # ---- 6. 分段进 MP4：hvc1 标签和 faststart 不能丢
        hevc_cfg = core.clone_settings(cfg)
        hevc_cfg.vcodec, hevc_cfg.container, hevc_cfg.tag = "h265", "mp4", "hvc1"
        hevc_cfg.crf = 30
        core.drop_job(core.job_dir(info, hevc_cfg))
        good5, out5 = core.transcode(src, info, hevc_cfg, on_log=lambda m: None)
        got5 = inspect(out5) if good5 else {}
        with open(str(out5), "rb") as f5:
            front = b"moov" in f5.read(400000)
        checks.append(("分段进 MP4：标签 %s + faststart %s"
                       % (got5.get("tag"), "在" if front else "丢了"),
                       good5 and got5.get("tag") == "hvc1" and front))
    finally:
        core.CHUNK_SEC = old

    # ---- 5. 只换封装（复制）：一次跑完，时长和字幕不能变
    src2 = folder / "longsub.mkv"
    info2 = core.probe(src2)
    cfg2 = core.Settings()
    cfg2.container, cfg2.vcodec, cfg2.acodec, cfg2.sub = "mkv", "copy", "copy", "copy"
    core.drop_job(core.job_dir(info2, cfg2))
    good4, out4 = core.transcode(src2, info2, cfg2, on_log=lambda m: None)
    got4 = inspect(out4) if good4 else {}
    checks.append(("只换封装（MKV 源）：%.1f 秒 → %s 秒"
                   % (info2["duration"], got4.get("dur")),
                   good4 and abs((got4.get("dur") or 0) - info2["duration"]) < 0.5))
    checks.append(("只换封装：字幕轨还在", got4.get("subs") == 1))

    cfg3 = core.clone_settings(cfg2)
    cfg3.container = "mp4"
    core.drop_job(core.job_dir(info2, cfg3))
    good5, out5 = core.transcode(src2, info2, cfg3, on_log=lambda m: None)
    got5 = inspect(out5) if good5 else {}
    checks.append(("只换封装（MKV→MP4）：%.1f 秒 → %s 秒"
                   % (info2["duration"], got5.get("dur")),
                   good5 and abs((got5.get("dur") or 0) - info2["duration"]) < 0.5))
    return checks


def bitdepth_auto_tests(folder):
    """「谁都能播」的 10-bit → 8-bit：高色深源一律压成 8-bit。"""
    folder = Path(folder)
    checks = []
    for name in ("hi10p.mkv", "hevc10.mkv"):
        info = core.probe(folder / name)
        cfg = core.Settings()
        plan = core.build_plan(info, cfg)
        out = folder / ("bd_" + name)
        if out.exists():
            out.unlink()
        run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-i",
             str(folder / name)] + plan["args"] + [str(out)])
        got = inspect(out)
        ok = (plan["vcodec_out"] == "h264" and got.get("pix") == "yuv420p")
        checks.append(("%-12s %s → %s（copy=%s）" % (
            name, info["pix_fmt"], got.get("pix"), plan["vcodec_out"] == "copy"), ok))
    info = core.probe(folder / "h264.mp4")
    cfg = core.Settings()
    plan = core.build_plan(info, cfg)
    checks.append(("8-bit H.264 仍直接复制", plan["vcodec_out"] == "copy"))
    return checks


def audio_auto_tests(folder):
    """「谁都能播」的音频判定：AAC / MP3 原样复制，其余转 AAC；≤6 声道、采样率不动。"""
    folder = Path(folder)
    checks = []
    # 文件, 期望输出模式, 期望 -ac, 期望 -channel_layout
    cases = [
        ("ac3_51side.mkv", "aac", None, "5.1"),     # 6 声道 5.1(side)：只改标签
        ("flac_71.mkv", "aac", "6", None),          # 8 声道：降到 5.1
        ("truehd_51.mkv", "aac", None, "5.1"),
        ("alac.mp4", "aac", None, None),            # 立体声本来就是标准布局
        ("ac3_32k.mkv", "aac", None, None),         # 32 kHz 原样带过去
        ("aac61.mp4", "aac", "6", None),            # 带 PCE 的 AAC：转一遍，降到 5.1
        ("mp3.mp4", "copy", None, None),            # MP3 原样复制
        ("aac44.mp4", "copy", None, None),
    ]
    for name, want_mode, want_ac, want_lay in cases:
        info = core.probe(folder / name)
        cfg = core.Settings()
        plan = core.build_plan(info, cfg)
        args = plan["args"]
        ac = args[args.index("-ac") + 1] if "-ac" in args else None
        lay = (args[args.index("-channel_layout") + 1]
               if "-channel_layout" in args else None)
        got_mode = plan["acodec_out"]
        ok = got_mode == want_mode and ac == want_ac and lay == want_lay
        checks.append(("%-16s %-5s → %-4s%s%s" % (
            name, info["acodec"], got_mode,
            (" -ac %s" % ac) if ac else "", (" 布局 %s" % lay) if lay else ""), ok))
        if not ok:
            print("     期望 %s ac=%s lay=%s，实得 %s ac=%s lay=%s"
                  % (want_mode, want_ac, want_lay, got_mode, ac, lay))

    # 多音轨：5.1(side) 主轨 + 2.0 评论轨，各自按自己的声道处理
    info = core.probe(folder / "multi_mixed.mkv")
    cfg = core.Settings()
    plan = core.build_plan(info, cfg)
    args = plan["args"]
    ok = ("-channel_layout:a:0" in args
          and args[args.index("-channel_layout:a:0") + 1] == "5.1"
          and not any(a.startswith("-channel_layout:a:1") or a == "-ac:a:1"
                      for a in args))
    out = folder / "audio_multi.mp4"
    if out.exists():
        out.unlink()
    run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
         "-i", str(folder / "multi_mixed.mkv")] + args + [str(out)])
    data = json.loads(run([FFPROBE, "-v", "error", "-print_format", "json",
                           "-show_streams", str(out)]).stdout)
    tracks = [(x.get("channels"), x.get("channel_layout"))
              for x in data["streams"] if x["codec_type"] == "audio"]
    checks.append(("多音轨各自处理：%s" % (tracks,),
                   ok and tracks == [(6, "5.1"), (2, "stereo")]))

    # 真转两个：5.1(side) 要落成标准 5.1，8 声道要落成 6 声道
    for name, want_ch, want_layout, want_sr in (("ac3_51side.mkv", 6, "5.1", "48000"),
                                                ("flac_71.mkv", 6, "5.1", "48000"),
                                                ("ac3_32k.mkv", 2, "stereo", "32000")):
        info = core.probe(folder / name)
        cfg = core.Settings()
        plan = core.build_plan(info, cfg)
        out = folder / ("audio_" + name.rsplit(".", 1)[0] + ".mp4")
        if out.exists():
            out.unlink()
        run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-i", str(folder / name)]
            + plan["args"] + [str(out)])
        got = inspect(out)
        data = json.loads(run([FFPROBE, "-v", "error", "-print_format", "json",
                               "-show_streams", str(out)]).stdout)
        a = next((x for x in data["streams"] if x["codec_type"] == "audio"), {})
        ok = (got["acodec"] == "aac" and a.get("channels") == want_ch
              and a.get("channel_layout") == want_layout
              and a.get("sample_rate") == want_sr)
        checks.append(("%-16s 实转后 %s %s 声道 %s %s Hz" % (
            name, a.get("codec_name"), a.get("channels"), a.get("channel_layout"),
            a.get("sample_rate")), ok))
    return checks


def main():
    keep = "--keep" in sys.argv
    folder = tempfile.mkdtemp(prefix="transcode_test_")
    print("测试目录:", folder)
    try:
        make_fixtures(folder)
        results = [
            case(folder, "谁都能播：h264 源直接换封装（不重压）", "h264.mp4",
                 {"vcodec": "h264", "acodec": "aac"},
                 expect_plan={"reencode": False},
                 container="mp4", vcodec="auto", acodec="auto"),
            case(folder, "谁都能播：hev1 源重压 H.264 + AAC", "hev1.mp4",
                 {"ext": ".mp4", "vcodec": "h264", "acodec": "aac"},
                 expect_plan={"reencode": True},
                 container="mp4", vcodec="auto", acodec="auto", crf=18),
            case(folder, "hev1 → 苹果能播：复制 + hvc1 + AAC", "hev1.mp4",
                 {"ext": ".mp4", "vcodec": "hevc", "tag": "hvc1", "acodec": "aac"},
                 container="mp4", vcodec="copy", tag="hvc1", acodec="aac", abitrate=192),
            case(folder, "h264 → 谁都能播：H.264 + AAC 1080p 上限", "h264.mp4",
                 {"ext": ".mp4", "vcodec": "h264", "pix": "yuv420p", "acodec": "aac"},
                 container="mp4", vcodec="h264", crf=20, height=1080, acodec="aac"),
            case(folder, "HDR → 压小：H.265 且 HDR 转 SDR", "hdr.mkv",
                 {"ext": ".mp4", "vcodec": "hevc", "tag": "hvc1",
                  "pix": "yuv420p", "trc": "bt709", "acodec": "aac"},
                 container="mp4", vcodec="h265", crf=26, color="sdr", acodec="aac"),
            case(folder, "HDR → 保留 HDR：10bit + smpte2084", "hdr.mkv",
                 {"ext": ".mkv", "vcodec": "hevc", "pix": "yuv420p10le",
                  "trc": "smpte2084"},
                 container="mkv", vcodec="h265", crf=22, color="hdr", acodec="aac"),
            case(folder, "只换容器：mp4 → mkv 全程复制", "h264.mp4",
                 {"ext": ".mkv", "vcodec": "h264", "acodec": "aac"},
                 container="mkv", vcodec="copy", acodec="copy"),
            case(folder, "缩分辨率：720p → 480p", "h264.mp4",
                 {"h": 480, "vcodec": "h264"},
                 container="mp4", vcodec="h264", height=480, acodec="copy"),
            case(folder, "去掉声音", "h264.mp4", {"acodec": None},
                 container="mp4", vcodec="copy", acodec="none"),
            case(folder, "AV1：libsvtav1 编码 + av01", "h264.mp4",
                 {"ext": ".mp4", "vcodec": "av1", "tag": "av01", "acodec": "aac"},
                 container="mp4", vcodec="av1", crf=20, acodec="aac"),
            case(folder, "AC-3 5.1（450k）", "multi.mkv",
                 {"acodec": "ac3", "ch": 6},
                 container="mkv", vcodec="copy", acodec="ac3", abitrate=448, chmode="keep"),
            case(folder, "E-AC-3 立体声", "multi.mkv",
                 {"acodec": "eac3", "ch": 2},
                 container="mkv", vcodec="copy", acodec="eac3", abitrate=640,
                 chmode="stereo"),
            case(folder, "DTS 5.1（experimental 编码器）", "multi.mkv",
                 {"acodec": "dts", "ch": 6},
                 container="mkv", vcodec="copy", acodec="dts", abitrate=1536, chmode="keep"),
            case(folder, "FLAC 无损", "multi.mkv",
                 {"acodec": "flac", "ch": 6},
                 container="mkv", vcodec="copy", acodec="flac", abitrate=192),
            case(folder, "Opus 立体声", "multi.mkv",
                 {"acodec": "opus", "ch": 2},
                 container="mkv", vcodec="copy", acodec="opus", abitrate=160, chmode="stereo"),
            case(folder, "MP3 立体声", "multi.mkv",
                 {"acodec": "mp3", "ch": 2},
                 container="mkv", vcodec="copy", acodec="mp3", abitrate=192, chmode="keep"),
            case(folder, "PCM 24bit", "multi.mkv",
                 {"acodec": "pcm_s24le", "ch": 6},
                 container="mkv", vcodec="copy", acodec="pcm"),
            case(folder, "ALAC 无损", "multi.mkv",
                 {"acodec": "alac", "ch": 6},
                 container="mp4", vcodec="copy", acodec="alac", chmode="keep"),
            case(folder, "声音转 AAC 5.1（-ac 6）", "multi.mkv",
                 {"acodec": "aac", "ch": 6},
                 container="mp4", vcodec="copy", acodec="aac",
                 abitrate=256, chmode="5.1"),
            case(folder, "声音转 AAC 立体声（-ac 2）", "multi.mkv",
                 {"acodec": "aac", "ch": 2},
                 container="mp4", vcodec="copy", acodec="aac",
                 abitrate=192, chmode="stereo"),
            case(folder, "声音跟随源（5.1 保持 5.1）", "multi.mkv",
                 {"acodec": "aac", "ch": 6},
                 container="mp4", vcodec="copy", acodec="aac",
                 abitrate=256, chmode="keep"),
            case(folder, "字幕保留到 MP4（转 mov_text）", "subs.mkv",
                 {"ext": ".mp4", "subs": 1},
                 container="mp4", vcodec="copy", acodec="aac", sub="copy"),
            case(folder, "只留中文字幕", "subs.mkv",
                 {"ext": ".mkv", "subs": 1},
                 container="mkv", vcodec="copy", acodec="aac", sub="zh"),
            case(folder, "不保留字幕", "subs.mkv",
                 {"ext": ".mkv", "subs": 0},
                 container="mkv", vcodec="copy", acodec="aac", sub="none"),
            case(folder, "字幕烧进画面（强制重编码）", "subs.mkv",
                 {"ext": ".mp4", "subs": 0, "vcodec": "h264"},
                 container="mp4", vcodec="copy", acodec="aac", sub="burn", crf=28),
            case(folder, "片名带撇号也要能烧字幕", "it's a test.mkv",
                 {"ext": ".mp4", "subs": 0, "vcodec": "h264"},
                 container="mp4", vcodec="copy", acodec="aac", sub="burn", crf=30),
            case(folder, "MKV 字幕轨道原样保留", "subs.mkv",
                 {"ext": ".mkv", "subs": 1, "acodec": "aac"},
                 container="mkv", vcodec="copy", acodec="aac"),
        ]

        # 提醒类：PCM 塞不进 MP4，必须给出明确警告
        info = core.probe(Path(folder) / "subs.mkv")
        cfg = core.Settings()
        cfg.acodec = "copy"                      # 明确要求复制声音，才会撞上 MP4 装不下 PCM
        plan = core.build_plan(info, cfg)
        warned = any("MP4 装不下" in w for w in plan["warn"])
        print("\n=== MP4 装不下 PCM 时给出警告 ===")
        print("  警告:", plan["warn"])
        print("  ✓ 通过" if warned else "  ✗ 没有给出警告")
        results.append(warned)

        # ---- 色彩与杜比视界：只验参数，不落盘
        base = core.probe(Path(folder) / "hdr.mkv")
        dv_info = dict(base, dv=True, dv_profile=8, dv_tag="dvhe")
        checks = []

        cfg = core.Settings()
        cfg.color = "dv"
        plan = core.build_plan(dv_info, cfg)
        checks.append(("杜比视界保留走复制",
                       plan["vcodec_out"] == "copy" and "-tag:v" in plan["args"]))

        cfg = core.Settings()
        cfg.vcodec = "h265"
        cfg.color = "sdr"
        plan = core.build_plan(dv_info, cfg)
        vf = plan["args"][plan["args"].index("-vf") + 1] if "-vf" in plan["args"] else ""
        checks.append(("杜比视界转 SDR 用 libplacebo" if core.libplacebo_ok() else "缺 Vulkan 时退回 zscale",
                       ("libplacebo" in vf) if core.libplacebo_ok() else ("tonemap" in vf)))

        cfg = core.Settings()
        cfg.vcodec = "h264"
        cfg.color = "hdr"
        plan = core.build_plan(base, cfg)
        checks.append(("HDR 选 H.264 时自动改 HEVC",
                       plan["vcodec_out"] == "h265" and "pix_fmt" not in " ".join(plan["warn"])))

        cfg = core.Settings()
        cfg.color = "hdr"
        plan = core.build_plan(base, cfg)
        checks.append(("保留 HDR 写出 10bit + smpte2084",
                       "yuv420p10le" in plan["args"] and "smpte2084" in plan["args"]))

        cfg = core.Settings()
        cfg.color = "dv"
        src_plain = core.probe(Path(folder) / "h264.mp4")
        plan = core.build_plan(src_plain, cfg)
        checks.append(("非 DV 源选杜比视界会提示", any("不是杜比视界" in w for w in plan["warn"])))

        print("\n=== 色彩 / 杜比视界 ===")
        for name, good in checks:
            print("  %s %s" % ("✓" if good else "✗", name))
        results.extend(g for _, g in checks)

        # 产物不会被自己当成输入
        again = [f.name for f in core.collect_files([folder])]
        dup = [n for n in again if any(t in n for t in (".复制", ".H264", ".H265", ".AV1"))]
        print("\n=== 产物不被当成新输入 ===")
        print("  扫到的文件:", again)
        print("  ✓ 通过" if not dup else "  ✗ 混进了产物：%s" % dup)
        results.append(not dup)

        # ---- 本次修 bug 的回归
        checks = []
        src8 = dict(base, channels=8, acodec="eac3")
        cfg = core.Settings()
        cfg.container, cfg.vcodec, cfg.acodec, cfg.chmode = "mkv", "h264", "ac3", "keep"
        plan = core.build_plan(src8, cfg)
        ac_i = plan["args"].index("-ac") if "-ac" in plan["args"] else -1
        checks.append(("7.1 源转 AC-3 自动降到 5.1（编码器上限）",
                       ac_i >= 0 and plan["args"][ac_i + 1] == "6"))

        dvi = dict(base, hdr=True, dv=True, dv_tag="dvhe", transfer="smpte2084")
        cfg = core.Settings()
        cfg.container, cfg.vcodec, cfg.acodec = "mp4", "copy", "aac"
        cfg.color, cfg.sub, cfg.crf = "dv", "burn", 20
        dvi["subs_list"] = [{"ord": 0, "codec": "subrip", "lang": "chi", "title": "", "text": True}]
        plan = core.build_plan(dvi, cfg)
        ci = plan["args"].index("-c:v")
        checks.append(("DV + 烧字幕不会输出 10bit 到 H.264",
                       plan["args"][ci + 1] == "libx264" and plan["tonemap"]
                       and "yuv420p10le" not in plan["args"]))
        checks.append(("DV + 烧字幕不再谎称保留元数据",
                       not any("原样保留" in n for n in plan["notes"])))

        # AV1 产物不被二次收集
        av1_file = Path(folder) / "film.AV1.mp4"
        av1_file.write_bytes(b"x")
        av1_found = [f.name for f in core.collect_files([av1_file])]
        checks.append(("AV1 产物不被当成新输入", not av1_found))
        av1_file.unlink()

        # 5.1(side)（DDP / TrueHD 常见）转 AAC 必须钉成标准布局，否则 ffmpeg
        # 写成 channel_config=0 + PCE，Chrome/Edge 的 MSE 直接拒收 → 网页黑屏
        cfg = core.Settings()
        cfg.container, cfg.vcodec, cfg.acodec, cfg.chmode = "mp4", "copy", "aac", "keep"
        plan = core.build_plan(dict(base, channels=6, layout="5.1(side)",
                                    acodec="eac3"), cfg)
        checks.append(("5.1(side) 转 AAC 钉成标准 5.1（不写 PCE）",
                       "-channel_layout" in plan["args"]
                       and plan["args"][plan["args"].index("-channel_layout") + 1] == "5.1"))
        plan = core.build_plan(dict(base, channels=2, layout="stereo",
                                    acodec="eac3"), cfg)
        checks.append(("立体声转 AAC 不瞎钉布局（不重采样）",
                       "-channel_layout" not in plan["args"]))

        # 源没有音轨、但界面里明确选了音频编码（自定义面板就是这样）：
        # 以前 track_args 里 tr[0] 直接 IndexError，界面一刷新就崩
        no_audio = dict(base, acodec="", channels=0, layout="")
        try:
            plan = core.build_plan(no_audio, cfg)
            checks.append(("没音轨的源 + 指定 AAC 不崩、文案写「无音轨」",
                           plan["audio_tail"] == "无音轨"))
        except Exception as exc:
            print("      异常：%r" % (exc,))
            checks.append(("没音轨的源 + 指定 AAC 不崩、文案写「无音轨」", False))

        print("\n=== bug 回归 ===")
        for name, good in checks:
            print("  %s %s" % ("✓" if good else "✗", name))
        results.extend(g for _, g in checks)

        print("\n=== 谁都能播：10-bit 转 8-bit ===")
        extra1 = bitdepth_auto_tests(folder)
        for name, good in extra1:
            print("  %s %s" % ("✓" if good else "✗", name))
        results.extend(g for _, g in extra1)

        print("\n=== 谁都能播：音频判定 ===")
        extra0 = audio_auto_tests(folder)
        for name, good in extra0:
            print("  %s %s" % ("✓" if good else "✗", name))
        results.extend(g for _, g in extra0)

        print("\n=== 分段 / 暂停 / 断点续转 ===")
        extra = chunk_tests(folder)
        for name, good in extra:
            print("  %s %s" % ("✓" if good else "✗", name))
        results.extend(g for _, g in extra)

        ok = sum(1 for x in results if x)
        print("\n---- 通过 %d/%d ----" % (ok, len(results)))
        return 0 if ok == len(results) else 1
    finally:
        if keep:
            print("（已保留测试目录）")
        else:
            shutil.rmtree(folder, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
