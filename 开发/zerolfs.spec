# -*- mode: python ; coding: utf-8 -*-
#
# 打包：py -3 -m PyInstaller --noconfirm --clean zerolfs.spec
#   （在 开发\ 目录里执行；产物在 开发\dist\ZerolFS-server\）
#
# upx 一律 False：UPX 壳会让 Defender / 火绒 / 360 把程序当可疑文件，
# 代价只是体积大几 MB，换双击不弹拦截。别改回 True。
#
# 3.0.0 起入口是 FastAPI + Uvicorn 的 zerolfs_server.py（业务核心仍是 zerolfs.py），
# 前端是 开发\web 的 Vue 3 + Vite + TS 构建产物（web\dist 打进 zfs\web_dist）。

a = Analysis(
    ['zerolfs_server.py'],
    pathex=['.'],
    binaries=[],
    datas=[('web/dist', 'zfs/web_dist')],
    hiddenimports=[
        'uvicorn.lifespan.on',
        'uvicorn.lifespan.off',
        'uvicorn.protocols.http.h11_impl',
        'uvicorn.protocols.http.httptools_impl',
        'uvicorn.protocols.websockets.auto',
        'uvicorn.loops.auto',
        'uvicorn.loops.asyncio',
        'anyio._backends._asyncio',
        'transcode.core',
        'zfs.watch_notify',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='ZerolFS-server',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=True,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['zerolfs.ico'],
    version='file_version.txt',
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='ZerolFS-server',
)
