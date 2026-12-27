@echo off
setlocal
cd /d "%~dp0" || exit /b 1
if exist ".venv\Scripts\python.exe" goto install
where py >nul 2>&1
if errorlevel 1 goto python
py -3 -m venv .venv || goto failed
goto install
:python
python -m venv .venv || goto failed
:install
".venv\Scripts\python.exe" -I ensure_install.py || goto failed
".venv\Scripts\asc.exe" --version || goto failed
if /i "%~1"=="install-only" exit /b 0
".venv\Scripts\asc.exe" ui --port 0
if not errorlevel 1 exit /b 0
:failed
echo Close previous copies of Agent Session Cleaner before updating.
echo Please check Python 3.11+ and your internet connection. See README-Windows.txt.
pause
exit /b 1
