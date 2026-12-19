'use strict';
// 把开发\desktop 打成 Electron 壳（输出 开发\bin\ZerolFS-win32-x64\ZerolFS.exe + 运行时 + resources\app.asar）。
// 用法（在 开发\desktop 下）：node pack.js
const path = require('node:path');
const fs = require('node:fs');

(async () => {
  const { packager } = await import('@electron/packager');
  const pkg = require('./package.json');
  const out = path.resolve(__dirname, '..', 'bin');
  const icon = path.join(__dirname, 'assets', 'zerolfs.ico');
  if (!fs.existsSync(icon)) throw new Error('missing icon: ' + icon);
  const appPaths = await packager({
    dir: __dirname,
    name: 'ZerolFS',
    executableName: 'ZerolFS',
    platform: 'win32',
    arch: 'x64',
    electronVersion: String(pkg.devDependencies.electron).replace(/^[^\d]*/, ''),
    // 离线打包：设置 ELECTRON_ZIP_DIR 指向已下载的 electron-v*-win32-x64.zip 所在目录
    ...(process.env.ELECTRON_ZIP_DIR ? { electronZipDir: process.env.ELECTRON_ZIP_DIR } : {}),
    out: out,
    overwrite: true,
    asar: true,
    prune: true,
    icon: icon,
    appVersion: pkg.version,
    win32metadata: {
      CompanyName: '初柊',
      FileDescription: 'ZerolFS',
      OriginalFilename: 'ZerolFS.exe',
      ProductName: 'ZerolFS',
      InternalName: 'ZerolFS',
      'requested-execution-level': 'asInvoker',
    },
    ignore: [/^\/node_modules(\/|$)/, /^\/pack\.js$/, /\.md$/],
  });
  console.log('packaged:', appPaths.join(', '));
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
