@echo off
setlocal
cd /d "%~dp0" || exit /b 1
set "ENV_DIR=.asc-envs\{{version}}"
if /i "%~1"=="rollback" goto rollback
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
if not exist ".asc-envs\current.txt" if exist ".asc-envs\0.3.0\Scripts\python.exe" >".asc-envs\current.txt" echo 0.3.0
if not exist ".asc-envs\current.txt" if exist ".asc-envs\0.1.3\Scripts\python.exe" >".asc-envs\current.txt" echo 0.1.3
if exist ".asc-envs\current.txt" (
  findstr /x /l "{{version}}" ".asc-envs\current.txt" >nul || copy /y ".asc-envs\current.txt" ".asc-envs\previous.txt" >nul
)
>".asc-envs\current.txt" echo {{version}}
"%PY%" -I launcher.py ui --port 0
if not errorlevel 1 exit /b 0
:failed
echo Could not start Agent Session Cleaner {{version}}. See the error above.
if not defined CI pause
exit /b 1
:rollback
if not exist ".asc-envs\previous.txt" goto failed
findstr /r /x "[0-9][0-9]*\.[0-9][0-9]*\.[0-9][0-9]*" ".asc-envs\previous.txt" >nul || goto failed
for /f "delims=" %%v in ('findstr /r /x "[0-9][0-9]*\.[0-9][0-9]*\.[0-9][0-9]*" ".asc-envs\previous.txt"') do (
  if /i "%~2"=="version" (
    ".asc-envs\%%v\Scripts\python.exe" -I launcher.py --version
  ) else (
    ".asc-envs\%%v\Scripts\python.exe" -I launcher.py ui --port 0
  )
  exit /b
)
goto failed
