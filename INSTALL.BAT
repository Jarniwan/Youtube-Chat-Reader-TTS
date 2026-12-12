```bat
@echo off
title YouTube Chat TTS - Installer

echo ==========================================
echo       YouTube Chat TTS - Installer
echo ==========================================
echo.

where python >nul 2>&1

if errorlevel 1 (
    echo ERROR: Python was not found.
    echo Install Python 3.11 or newer from:
    echo https://www.python.org/downloads/
    echo.
    echo Make sure to enable "Add Python to PATH".
    pause
    exit /b 1
)

echo Checking Python installation...
python --version

echo.
echo Upgrading pip...
python -m pip install --upgrade pip

if errorlevel 1 (
    echo ERROR: Could not upgrade pip.
    pause
    exit /b 1
)

echo.
echo Installing required packages...
python -m pip install pytchat

if errorlevel 1 (
    echo ERROR: Package installation failed.
    pause
    exit /b 1
)

echo.
echo ==========================================
echo Installation completed successfully!
echo ==========================================
echo.
echo You can now run the application using run.bat.
echo.
pause
```