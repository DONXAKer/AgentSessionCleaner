@echo off
setlocal
cd /d "%~dp0" || exit /b 1
call Start.cmd install-only || exit /b 1
set "PYTHONUTF8=1"
set "PY=.asc-envs\{{version}}\Scripts\python.exe"
"%PY%" -m pip install pyinstaller || goto failed
"%PY%" -m PyInstaller --clean --noconfirm --onefile --name asc --collect-all agent_session_cleaner --collect-all pystray --collect-all uvicorn --collect-all send2trash launcher.py || goto failed
dist\asc.exe --version || goto failed
dist\asc.exe --help || goto failed
"%PY%" frozen_cli.py dist\asc.exe || goto failed
echo Ready: "%CD%\dist\asc.exe"
exit /b 0
:failed
if not defined CI pause
exit /b 1
