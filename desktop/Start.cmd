@echo off
py -3.12 -c "import tkinter" >nul 2>&1
if errorlevel 1 (
    echo Python 3.12 with Tkinter is required.
    pause
    exit /b 1
)
start "Fluent Batch" /min py -3.12 -X utf8 -B "%~dp0fluent_batch.py"
