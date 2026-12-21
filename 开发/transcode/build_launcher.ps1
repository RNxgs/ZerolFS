# Build the tiny 视频转码工具.exe launcher (forwards to ..\ZerolFS.exe --transcode ...).
# Requires w64devkit gcc/windres on PATH, or set W64DEVKIT_BIN to its bin directory.
$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$root = Resolve-Path (Join-Path $here '..\..')
$bin = $env:W64DEVKIT_BIN
if ($bin) {
  $gcc = Join-Path $bin 'gcc.exe'
  $windres = Join-Path $bin 'windres.exe'
} else {
  $gcc = 'gcc.exe'; $windres = 'windres.exe'
}
$obj = Join-Path $here 'launcher.res.o'
Push-Location $here
try {
    & $windres 'transcode_launcher.rc' -O coff -o $obj
    if ($LASTEXITCODE -ne 0) { throw 'windres failed' }
    $out = Join-Path $root ([string][char]0x89C6 + [char]0x9891 + [char]0x8F6C + [char]0x7801 + [char]0x5DE5 + [char]0x5177 + '.exe')
    & $gcc -O2 -s -municode -mwindows -finput-charset=UTF-8 'launcher.c' $obj -o $out -lshell32 -luser32
    if ($LASTEXITCODE -ne 0) { throw 'gcc failed' }
    $h = (Get-FileHash -Algorithm SHA256 -LiteralPath $out).Hash
    $len = (Get-Item -LiteralPath $out).Length
    Write-Output ("built: {0} ({1} bytes) sha256={2}" -f $out, $len, $h)
} finally {
    Remove-Item -LiteralPath $obj -ErrorAction SilentlyContinue
    Pop-Location
}
