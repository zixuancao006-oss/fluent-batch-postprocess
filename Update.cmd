@echo off
setlocal DisableDelayedExpansion
set "TARGET=%~1"
if not defined TARGET set /p "TARGET=Old FluentBatch folder (kept unchanged): "
if not defined TARGET exit /b 1
set "TARGET=%TARGET:"=%"
where py >nul 2>nul
if errorlevel 1 goto system
py -3 -X utf8 "%~dp0update.py" "%TARGET%"
goto done
:system
python -X utf8 "%~dp0update.py" "%TARGET%"
:done
set "code=%errorlevel%"
pause
exit /b %code%
