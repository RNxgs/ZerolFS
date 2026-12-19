@echo off
setlocal
rem Stop the background dev service. Tries the graceful API first (also stops Natter),
rem then falls back to killing the recorded PID (only if it is still zerolfs.py).
cd /d "%~dp0.."

set "ADMIN=411"
if exist data\runtime.json (
    for /f "delims=" %%P in ('py -3 -c "import json;print(json.load(open('data/runtime.json',encoding='utf-8'))['admin_port'])" 2^>nul') do set "ADMIN=%%P"
)

if not exist data\admin_token.txt goto bypid
set /p TK=<data\admin_token.txt
curl -s -m 3 -X POST -H "X-Token: %TK%" http://127.0.0.1:%ADMIN%/api/shutdown >nul 2>&1
ping -n 4 127.0.0.1 >nul

:bypid
if not exist data\zerolfs.pid goto done
set /p PID=<data\zerolfs.pid
if not defined PID goto done
rem PID reuse guard: only kill when that PID still runs zerolfs_server.py
set "OURS="
where wmic >nul 2>&1
if not errorlevel 1 (
    for /f "delims=" %%L in ('wmic process where "processid=%PID%" get commandline 2^>nul ^| findstr /I "zerolfs_server.py"') do set "OURS=1"
) else (
    tasklist /FI "PID eq %PID%" /FO CSV /NH 2>nul | findstr /I "python" >nul
    if not errorlevel 1 set "OURS=1"
)
if defined OURS taskkill /PID %PID% /F >nul 2>&1
del /q data\zerolfs.pid >nul 2>&1

:done
netstat -ano | findstr "LISTENING" | findstr /C:":%ADMIN% " >nul
if errorlevel 1 (
    echo   Service stopped.
) else (
    echo   [!] Service may still be running. Close it in Task Manager.
)
ping -n 3 127.0.0.1 >nul
exit /b 0
