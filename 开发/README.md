# ZerolFS 开发与构建说明

本目录是 ZerolFS 3.1.0 的源码。公开仓库只包含源码、许可证与截图，不包含运行时和第三方大文件；可执行文件请从 Releases 下载，或按下面步骤自行准备依赖后构建。

## 目录

| 路径 | 内容 |
|---|---|
| `zerolfs.py` | 业务核心（配置、分享口令、上传/文字回复、HLS 转码、一起看、ZerolSTUN 内核封装等），单文件 |
| `zerolfs_server.py`、`zfs/` | FastAPI + Uvicorn 入口与 HTTP 层（公网/控制台双监听、原生流式下载/Range/SSE/上传、页面注入） |
| `web/` | Vue 3 + Vite + TypeScript 前端（`admin` / `share` / `play` / `watch` / `transcode` 多页入口） |
| `desktop/` | Electron 45 桌面壳：`main.js`、`preload.js`、`pack.js`、`package.json`（含视频转码窗口） |
| `installer/` | NSIS 安装包脚本 `installer.nsi` 与构建脚本 `build-installer.ps1` |
| `transcode/` | 视频转码：内核 `core.py`（被 `zfs/transcode_api.py` 调用）、轻量启动器 `launcher.c` / `transcode_launcher.rc` / `build_launcher.ps1`、自测 `test_core.py` |
| `icon/` | 应用图标源文件与多尺寸 PNG/ICO |
| `config.example.json` | 配置示例（含内置「初始」「少女粉」两套配色预设） |
| `zerolfs.spec`、`file_version.txt` | PyInstaller 后端打包配置与 Windows 版本资源 |

运行数据（`config.json`、`data/`、`share/`、`precache/`、`bin/`、`resources/`、Electron 运行时等）不提交到仓库；构建产物也不进仓库。

## 依赖准备

- **Python 3.14**（PyInstaller 6.x、`fastapi`、`uvicorn`、`psutil`、`pillow` 等，见构建环境实际安装的包）；
- **Node.js 24**（前端依赖见 `web/package.json`；桌面壳依赖见 `desktop/package.json`）；
- **Electron 45 运行时**（`desktop/pack.js` 使用 `@electron/packager`，可把离线 zip 目录通过 `ELECTRON_ZIP_DIR` 传给它）；
- **C 编译器**（可选，构建 `视频转码工具.exe` 轻量启动器用）：w64devkit 的 `gcc` / `windres`（把其 `bin` 加入 PATH，或用环境变量 `W64DEVKIT_BIN` 指定）；不重编启动器不影响其他步骤；
- **NSIS**（可选，构建安装包用）：`makensis`（加入 PATH，或用环境变量 `MAKENSIS` 指定）；
- **运行目录 `bin/` 需要准备**（从 Releases 的便携包/安装包解出即可）：
  - `ffmpeg.exe`、`ffprobe.exe`：FFmpeg 9.x full build（gyan.dev，GPL）；
  - `hls.min.js`：hls.js；
  - `ip2region_v4.xdb` 与 `ip2region/` Python 包；
  - `zerolstun/zerolstun.exe`：ZerolSTUN 内核（https://github.com/RNxgs/ZerolSTUN ）。

较大的第三方组件及其许可证见 `../licenses/`。

## 构建步骤（在 `开发/` 下执行）

```powershell
# 1. 前端（产物自动放进后端 web_dist；构建前先 npm install）
cd web
npm install
npm run build
cd ..

# 2. 后端（产物在 dist\ZerolFS-server\，复制到 ..\resources\server\）
$env:PYTHONUTF8 = '1'
py -3 -m PyInstaller --noconfirm --clean zerolfs.spec

# 3. 桌面壳（Electron 45；产物在 bin\ZerolFS-win32-x64\）
cd desktop
npm install
node pack.js
cd ..

# 3.5 视频转码工具轻量启动器（输出到 ..\视频转码工具.exe，约 40 KB）
powershell -NoProfile -ExecutionPolicy Bypass -File transcode\build_launcher.ps1

# 4. 便携分发包（加 --keep 保留解包目录；生成 dist\ZerolFS-v3.1.0-win64.zip；7z 需在 PATH 或用 SEVENZIP 环境变量指定）
py -3 build_dist.py --keep

# 5. Windows 安装包（NSIS；需要 makensis，生成 dist\ZerolFS-Setup-v3.1.0-win64.exe）
powershell -NoProfile -ExecutionPolicy Bypass -File installer\build-installer.ps1
```

安装包默认按用户安装到 `%LOCALAPPDATA%\Programs\ZerolFS`，不要求管理员权限；卸载会保留 `config.json`、`data\`、`share\`、`precache\` 中的用户数据。`installer\build-installer.ps1` 会用本机的代码签名证书（`CN=初柊, O=ZerolOwO`）给安装包签名；没有该证书时会报错，可按需修改脚本中的证书查找条件或去掉签名段。

## 许可

ZerolFS 采用 **GPL-3.0-or-later**（见仓库根目录 `LICENSE` 与 `../licenses/zerolfs.LICENSE`）。第三方组件许可见 `../licenses/`。
