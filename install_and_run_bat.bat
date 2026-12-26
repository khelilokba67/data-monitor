@echo off
title GlassPulse Setup
echo Installing dependencies for GlassPulse...
python -m pip install "PyQt6>=6.6.0" "psutil>=5.9.0"
if errorlevel 1 (
    echo.
    echo [ERROR] Could not install dependencies. Check the error message above.
    pause
    exit /b 1
)
if not exist "%~dp0mobile_data_monitor.py" (
    echo.
    echo [ERROR] mobile_data_monitor.py was not found in "%~dp0".
    echo Put mobile_data_monitor.py in the same folder as this .bat file and run it again.
    pause
    exit /b 1
)
echo.
echo Launching GlassPulse in the background (check your system tray)...
start "" pythonw "%~dp0mobile_data_monitor.py"
exit /b 0

