@echo off
setlocal DisableDelayedExpansion
if /i "%~1"=="--menu" goto menu
pushd "%~dp0" || exit /b 1
set "PY=.venv\Scripts\python.exe"
if exist "%PY%" goto run
set "PY=runtime\python.exe"
if exist "%PY%" goto run
where py >nul 2>nul
if errorlevel 1 goto system
py -3 -X utf8 -B run.py %*
goto done
:system
set "PY=python"
:run
"%PY%" -X utf8 -B run.py %*
:done
set "code=%errorlevel%"
if not "%code%"=="0" (
 echo See README.md. For first use, run py -3 setup_env.py
 pause
)
popd
exit /b %code%
:menu
call "%~dp0app\console.cmd" %2
exit /b %errorlevel%
