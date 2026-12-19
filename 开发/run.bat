@echo off
setlocal
rem Dev launcher: runs 开发\zerolfs_server.py (FastAPI + Uvicorn) against the packaged layout one level up.
rem ZEROLFS_APP_DIR makes the script read ..\config.json, ..\share and ..\data
rem (same layout the packaged exe uses), so dev runs do not need their own config.
set "ROOT=%~dp0.."
set "ZEROLFS_APP_DIR=%ROOT%"
cd /d "%ROOT%"

set "PYW="
for /f "delims=" %%P in ('where pyw 2^>nul') do if not defined PYW set "PYW=%%P"
if not defined PYW goto trypythonw

start "" "%PYW%" -3 "%~dp0zerolfs_server.py"
goto check

:trypythonw
set "PYW2="
for /f "delims=" %%P in ('where pythonw 2^>nul') do if not defined PYW2 set "PYW2=%%P"
if not defined PYW2 goto trypython
start "" "%PYW2%" "%~dp0zerolfs_server.py"
goto check

:trypython
set "PY="
for /f "delims=" %%P in ('where python 2^>nul') do if not defined PY set "PY=%%P"
if not defined PY goto nopython
start "" /min "%PY%" "%~dp0zerolfs_server.py"
goto check

:check
rem The service writes data\runtime.json with its real ports; fall back to 411.
set "ADMIN=411"
if exist data\runtime.json (
    for /f "delims=" %%P in ('py -3 -c "import json;print(json.load(open('data/runtime.json',encoding='utf-8'))['admin_port'])" 2^>nul') do set "ADMIN=%%P"
)
set /a N=0
:wait
netstat -ano | findstr "LISTENING" | findstr /C:":%ADMIN% " >nul
if not errorlevel 1 goto ok
set /a N+=1
if %N% geq 15 goto failed
ping -n 2 127.0.0.1 >nul
goto wait

:ok
exit /b 0

:failed
echo.
echo   [X] Start failed. Run "py -3 开发\zerolfs_server.py" from the app folder to see the error.
pause
exit /b 1

:nopython
echo.
echo   [X] Python not found. Install Python 3 and try again.
pause
exit /b 1
