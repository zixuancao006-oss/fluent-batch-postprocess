@echo off
setlocal DisableDelayedExpansion
pushd "%~dp0"
if errorlevel 1 (
    echo ERROR: Could not open the server package directory.
    exit /b 1
)
if /I "%~1"=="--check" goto check_once
if /I "%~1"=="check" goto check_once
if not "%~1"=="" goto usage

:menu
echo.
echo Fluent Batch - Windows Server
echo.
echo   1. Edit config.toml
echo   2. Check configuration and environment
echo   3. Run the Fluent batch
echo   0. Exit
echo.
choice /C 1230 /N /M "Select 1, 2, 3, or 0: "
if errorlevel 255 goto menu_error
if errorlevel 4 goto done
if errorlevel 3 goto run_batch
if errorlevel 2 goto check
if errorlevel 1 goto edit
goto done

:edit
call :prepare_config
if errorlevel 1 goto menu_failure
start "" /wait notepad.exe "%~dp0config.toml"
if errorlevel 1 echo ERROR: Could not open Notepad. Edit config.toml with a text editor.
goto menu

:check
call :run_python --check
set "SERVER_BATCH_RESULT=%ERRORLEVEL%"
goto report_result

:check_once
call :run_python --check
set "SERVER_BATCH_RESULT=%ERRORLEVEL%"
popd
exit /b %SERVER_BATCH_RESULT%

:run_batch
call :run_python
set "SERVER_BATCH_RESULT=%ERRORLEVEL%"
goto report_result

:report_result
if "%SERVER_BATCH_RESULT%"=="0" echo Completed successfully.
if not "%SERVER_BATCH_RESULT%"=="0" echo Operation ended with exit code %SERVER_BATCH_RESULT%. See details above.
pause
goto menu

:menu_failure
pause
goto menu

:menu_error
echo ERROR: The Windows CHOICE command is unavailable.
echo Use Start_Server.cmd --check to check from a terminal.
pause
popd
exit /b 1

:usage
echo Usage: Start_Server.cmd [--check]
popd
exit /b 2

:done
popd
exit /b 0

:prepare_config
if exist "config.toml" exit /b 0
if not exist "config.example.toml" (
    echo ERROR: config.example.toml was not found. Copy or extract the entire server package.
    exit /b 2
)
copy /-Y "config.example.toml" "config.toml" >nul
if errorlevel 1 (
    echo ERROR: Could not create config.toml in the package folder.
    exit /b 2
)
echo Created config.toml from the template. Replace sample paths before running.
exit /b 0

:run_python
if not exist "server_batch.py" (
    echo ERROR: server_batch.py was not found. Copy or extract the entire server package.
    exit /b 2
)
call :prepare_config
if errorlevel 1 exit /b 2
if exist "%~dp0.venv\Scripts\python.exe" goto venv_python
if exist "%~dp0runtime\python.exe" goto bundled_python
where py.exe >nul 2>&1
if errorlevel 1 goto system_python
py -3 -c "import sys,tomllib; sys.exit(sys.version_info < (3,11))" >nul 2>&1
if errorlevel 1 goto system_python
py -3 -X utf8 -B -u "server_batch.py" "config.toml" %1
exit /b %ERRORLEVEL%

:bundled_python
"%~dp0runtime\python.exe" -X utf8 -B -u "server_batch.py" "config.toml" %1
exit /b %ERRORLEVEL%

:venv_python
"%~dp0.venv\Scripts\python.exe" -X utf8 -B -u "server_batch.py" "config.toml" %1
exit /b %ERRORLEVEL%

:system_python
where python.exe >nul 2>&1
if errorlevel 1 goto python_missing
python -c "import sys,tomllib; sys.exit(sys.version_info < (3,11))" >nul 2>&1
if errorlevel 1 goto python_missing
python -X utf8 -B -u "server_batch.py" "config.toml" %1
exit /b %ERRORLEVEL%

:python_missing
echo ERROR: Python 3.11+ was not found. Python 3.12 is recommended.
echo Use the Windows server package with a bundled runtime, or prepare a local .venv via setup_env.py server.
exit /b 2
