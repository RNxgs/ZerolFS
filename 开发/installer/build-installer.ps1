# 打包 ZerolFS NSIS 安装包（在 开发\installer 目录下执行）
# 前置：开发\dist\ZerolFS-v<版本>-win64\ 已由 开发\build_dist.py --keep 生成
# 输出：开发\dist\ZerolFS-Setup-v<版本>-win64.exe + .sha256
# 安装包使用本机代码签名证书 CN=初柊, O=ZerolOwO 签名
$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$devDir = Split-Path -Parent $here
$root = Split-Path -Parent $devDir
$ver = '3.1.0'
try {
  $m = Select-String -Path (Join-Path $devDir 'zerolfs.py') -Pattern '^APP_VERSION\s*=\s*"([^"]+)"' -Encoding UTF8 | Select-Object -First 1
  if ($m -and $m.Matches.Count) { $ver = $m.Matches[0].Groups[1].Value }
} catch {}
$stage = Join-Path $devDir "dist\ZerolFS-v$ver-win64"
if (-not (Test-Path (Join-Path $stage 'ZerolFS.exe'))) {
  Write-Host '未找到便携包目录，先调用 build_dist.py --keep 构建...'
  Push-Location $devDir
  try { & py -3 build_dist.py --keep } finally { Pop-Location }
}
if (-not (Test-Path (Join-Path $stage 'ZerolFS.exe'))) { throw "缺少便携包目录：$stage" }
$makensis = $env:MAKENSIS
if (-not $makensis -or -not (Test-Path -LiteralPath $makensis)) {
  $cmd = Get-Command makensis -ErrorAction SilentlyContinue
  if ($cmd) { $makensis = $cmd.Source } else { throw '未找到 makensis.exe（NSIS）：请加入 PATH 或用 MAKENSIS 环境变量指定' }
}
$outName = "ZerolFS-Setup-v$ver-win64.exe"
$outFile = Join-Path $devDir "dist\$outName"
if (Test-Path $outFile) { Remove-Item -LiteralPath $outFile -Force }
Push-Location $here
try {
  & $makensis "/DSTAGE=$stage" "/DOUTFILE=$outFile" "/DVERSION=$ver" "/DICON=$(Join-Path $devDir 'zerolfs.ico')" 'installer.nsi'
  if ($LASTEXITCODE -ne 0) { throw "makensis 失败（退出码 $LASTEXITCODE）" }
} finally { Pop-Location }

# 安装包代码签名（自签名证书；在 CurrentUser\My 查找 Subject=CN=初柊, O=ZerolOwO）
$signCert = Get-ChildItem Cert:\CurrentUser\My -CodeSigningCert -ErrorAction SilentlyContinue |
  Where-Object { $_.HasPrivateKey -and $_.Subject -eq 'CN=初柊, O=ZerolOwO' } |
  Sort-Object NotAfter -Descending | Select-Object -First 1
if (-not $signCert) { throw '未找到代码签名证书（CN=初柊, O=ZerolOwO）' }
$signed = $false
for ($try = 0; $try -lt 20; $try++) {
  try {
    $res = Set-AuthenticodeSignature -FilePath $outFile -Certificate $signCert -HashAlgorithm SHA256
    $signed = $true
    break
  } catch {
    Start-Sleep -Milliseconds 500
  }
}
if (-not $signed) { throw '安装包签名失败（文件被占用？请关闭终端里占用该文件的进程后重试）' }
$sig = Get-AuthenticodeSignature -FilePath $outFile
Write-Host "signer: $($sig.SignerCertificate.Subject)"
Write-Host "thumbprint: $($sig.SignerCertificate.Thumbprint)"
Write-Host "signature status: $($sig.Status) - $($sig.StatusMessage)"
if ($sig.Status -ne 'Valid') { Write-Warning "安装包代码签名状态：$($sig.Status) - $($sig.StatusMessage)" } else { Write-Host "signed: $outFile" }
$hash = (Get-FileHash -LiteralPath $outFile -Algorithm SHA256).Hash
Set-Content -Path "$outFile.sha256" -Value ("$hash  $outName") -Encoding ascii
$size = (Get-Item -LiteralPath $outFile).Length
Write-Host "installer: $outFile ($size bytes)"
Write-Host "sha256: $hash"
