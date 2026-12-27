@echo off
setlocal
cd /d "%~dp0" || exit /b 1
set "ENV_DIR=.asc-envs\{{version}}"
set "PY=%ENV_DIR%\Scripts\python.exe"
if exist "%PY%" goto install
where py >nul 2>&1
if errorlevel 1 goto python
py -3 -m venv "%ENV_DIR%" || goto failed
goto install
:python
python -m venv "%ENV_DIR%" || goto failed
:install
"%PY%" -I ensure_install.py || goto failed
"%PY%" -I launcher.py --version || goto failed
if /i "%~1"=="install-only" exit /b 0
"%PY%" -I launcher.py ui --port 0
if not errorlevel 1 exit /b 0
:failed
echo Could not start Agent Session Cleaner {{version}}. See the error above.
if not defined CI pause
exit /b 1
