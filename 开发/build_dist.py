# -*- coding: utf-8 -*-
"""打一个「可以直接发出去」的分发包。

它会：
  1. 把程序文件复制到 开发\\dist\\ZerolFS-v<版本>-win64\\
     —— 只放该发的东西：不带 config.json、不带 data\\、不带 share\\ 里的私人文件；
  2. 生成一个空的 share\\ 和说明；
  3. 算出 exe 的 SHA256 写进包里的 SHA256SUMS.txt；
  4. 用 7z 打成 zip，并把 zip 的哈希写成 zip 旁边的 .sha256。

用法（在 开发\\ 里执行）：
    py -3 build_dist.py            # 打包
    py -3 build_dist.py --keep     # 保留解包目录，方便先试跑再压

原始目录不会被改动；要重新打包直接再跑一次即可（会先清掉上一次的 dist 产物）。
"""
import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

DEV = Path(__file__).resolve().parent          # 开发\
BASE = DEV.parent                              # 程序根目录
DIST = DEV / "dist"
SEVENZIP = os.environ.get("SEVENZIP") or shutil.which("7z") or shutil.which("7z.exe") or ""


def read_version():
    m = re.search(r'^APP_VERSION\s*=\s*"([^"]+)"', (DEV / "zerolfs.py").read_text(encoding="utf-8"), re.M)
    if not m:
        raise SystemExit("zerolfs.py 里找不到 APP_VERSION")
    return m.group(1)


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def copy_file(src, dst):
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)


def copy_tree(src, dst, skip=()):
    for p in src.rglob("*"):
        rel = p.relative_to(src)
        if any(part in skip for part in rel.parts):
            continue
        if p.is_dir():
            (dst / rel).mkdir(parents=True, exist_ok=True)
        else:
            copy_file(p, dst / rel)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", action="store_true", help="打完保留解包目录")
    a = ap.parse_args()

    ver = read_version()
    name = f"ZerolFS-v{ver}-win64"
    stage = DIST / name
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True)

    # 1) 程序本体：Electron 壳运行时平铺在根 + resources（app.asar 与 Python 后端）
    runtime_files = (
        "ZerolFS.exe", "chrome_100_percent.pak", "chrome_200_percent.pak",
        "d3dcompiler_47.dll", "dxcompiler.dll", "electron_wer.dll",
        "ffmpeg.dll", "icudtl.dat", "LICENSE", "LICENSES.chromium.html",
        "resources.pak", "snapshot_blob.bin", "v8_context_snapshot.bin",
        "version", "vk_swiftshader_icd.json", "vk_swiftshader.dll",
        "vulkan-1.dll",
    )
    for f in runtime_files:
        if not (BASE / f).is_file():
            raise SystemExit(f"缺少壳运行时文件：{f}")
        copy_file(BASE / f, stage / f)
    copy_tree(BASE / "locales", stage / "locales")
    copy_tree(BASE / "resources", stage / "resources", skip={"__pycache__"})
    copy_tree(BASE / "bin", stage / "bin", skip={"__pycache__"})
    copy_tree(BASE / "licenses", stage / "licenses")
    if (BASE / "docs").is_dir():
        copy_tree(BASE / "docs", stage / "docs")

    # 2) 文档与附件
    for f in ("README.md", "使用说明.md", "视频转码工具.exe"):
        if (BASE / f).exists():
            copy_file(BASE / f, stage / f)
    for p in BASE.glob("HEVC*.Appx"):
        copy_file(p, stage / p.name)

    # 3) 源码（GPL 要求：随二进制提供对应源码；不含私人开发日志/内部说明）
    dev_out = stage / "开发"
    for f in ("README.md", "zerolfs.py", "zerolfs_server.py", "zerolfs.spec", "file_version.txt",
              "zerolfs.ico", "run.bat", "stop.bat", "build_dist.py"):
        if (DEV / f).exists():
            copy_file(DEV / f, dev_out / f)
    if (DEV / "zfs").is_dir():
        copy_tree(DEV / "zfs", dev_out / "zfs", skip={"__pycache__", "web_dist"})
    if (DEV / "web").is_dir():
        copy_tree(DEV / "web", dev_out / "web", skip={"node_modules", "__pycache__", "dist"})
    if (DEV / "desktop").is_dir():
        copy_tree(DEV / "desktop", dev_out / "desktop", skip={"node_modules", "bin"})
    if (DEV / "installer").is_dir():
        copy_tree(DEV / "installer", dev_out / "installer")
    if (DEV / "icon").is_dir():
        copy_tree(DEV / "icon", dev_out / "icon")
    if (DEV / "transcode").is_dir():
        copy_tree(DEV / "transcode", dev_out / "transcode", skip={"__pycache__", "build", "dist"})
    if (DEV / "config.example.json").is_file():
        copy_file(DEV / "config.example.json", dev_out / "config.example.json")

    # 4) 空的分享目录（不留原始文件）
    (stage / "share").mkdir()
    (stage / "share" / "把要分享的文件放进这个文件夹.txt").write_text(
        "把要分享的文件放进 share\\ 文件夹（支持子文件夹，两层以内），\n"
        "然后在控制台「分享链接」里生成口令发给对方。\n", encoding="utf-8")

    # 5) 校验值
    lines = []
    for f in ("ZerolFS.exe", "resources/app.asar",
              "resources/server/ZerolFS-server.exe", "视频转码工具.exe"):
        p = stage / f
        if p.exists():
            lines.append(f"{sha256(p)}  {f}")
    (stage / "SHA256SUMS.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")

    # 6) 打包
    zip_path = DIST / f"{name}.zip"
    if zip_path.exists():
        zip_path.unlink()
    if not SEVENZIP or not os.path.isfile(SEVENZIP):
        raise SystemExit("找不到 7z：请把 7z 加入 PATH，或用环境变量 SEVENZIP 指定路径")
    subprocess.check_call([SEVENZIP, "a", "-tzip", "-mx=5", str(zip_path), str(stage)],
                          stdout=subprocess.DEVNULL)
    (DIST / f"{name}.zip.sha256").write_text(sha256(zip_path) + f"  {name}.zip\n", encoding="utf-8")

    size = zip_path.stat().st_size / 1024 / 1024
    print(f"版本      {ver}")
    print(f"目录      {stage}")
    print(f"压缩包    {zip_path}  ({size:.1f} MB)")
    print(f"校验值    {DIST / (name + '.zip.sha256')}")
    for line in lines:
        print("          " + line)
    if not a.keep:
        shutil.rmtree(stage)
        print("（解包目录已清理，加 --keep 可保留）")


if __name__ == "__main__":
    main()
