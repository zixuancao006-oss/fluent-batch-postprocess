@echo off
setlocal DisableDelayedExpansion
set "TARGET=%~1"
if not defined TARGET set /p "TARGET=Idle v3.1-v3.3 folder or backup folder: "
if not defined TARGET exit /b 1
set "TARGET=%TARGET:"=%"
echo Target: "%TARGET%"
choice /C YN /M "All batch jobs finished and batch tool closed? Apply update or restore"
if errorlevel 2 exit /b 1
if errorlevel 1 goto locate
exit /b 1
:locate
set "ROOT=%TARGET%"
for %%D in ("%TARGET%") do set "LEAF=%%~nxD"
if /i "%LEAF:~0,20%"==".backup-before-v3.4-" set "ROOT=%TARGET%\.."
for %%D in ("%ROOT%" "%ROOT%\desktop" "%ROOT%\server") do (
    if exist "%%~fD\.venv\Scripts\python.exe" (
        set "PYTHON_EXE=%%~fD\.venv\Scripts\python.exe"
        goto local
    )
    if exist "%%~fD\runtime\python.exe" (
        set "PYTHON_EXE=%%~fD\runtime\python.exe"
        goto local
    )
)
where py.exe >nul 2>&1
if errorlevel 1 goto system
py -3 -I -B -X utf8 "%~dp0update.py" "%TARGET%"
goto done
:system
python -I -B -X utf8 "%~dp0update.py" "%TARGET%"
goto done
:local
"%PYTHON_EXE%" -I -B -X utf8 "%~dp0update.py" "%TARGET%"
:done
set "RESULT=%ERRORLEVEL%"
if not "%RESULT%"=="0" echo ERROR: Update or restore failed. Check the message above.
pause
exit /b %RESULT%
