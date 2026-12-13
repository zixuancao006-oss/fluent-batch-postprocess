@echo off
setlocal DisableDelayedExpansion
pushd "%~dp0"
if errorlevel 1 exit /b 1
if exist ".venv\Scripts\python.exe" goto venv
if exist "runtime\python.exe" goto bundled
where py.exe >nul 2>&1
if not errorlevel 1 (
  py -3 -c "import sys,tkinter; sys.exit(sys.version_info < (3,11))" >nul 2>&1
  if not errorlevel 1 goto launcher
)
where python.exe >nul 2>&1
if not errorlevel 1 (
  python -c "import sys,tkinter; sys.exit(sys.version_info < (3,11))" >nul 2>&1
  if not errorlevel 1 goto systempython
)
echo Python 3.11+ with Tkinter is required. Python 3.12 is recommended.
echo Then run: py -3 setup_env.py desktop ^(from the parent project directory^)
pause
popd
exit /b 1

:venv
".venv\Scripts\python.exe" -X utf8 -B fluent_batch.py
goto done
:bundled
"runtime\python.exe" -X utf8 -B fluent_batch.py
goto done
:launcher
py -3 -X utf8 -B fluent_batch.py
goto done
:systempython
python -X utf8 -B fluent_batch.py
:done
set "APP_EXIT=%ERRORLEVEL%"
if not "%APP_EXIT%"=="0" pause
popd
exit /b %APP_EXIT%
