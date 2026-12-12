```bat
@echo off
title YouTube Chat TTS

cd /d "%~dp0"

echo ==========================================
echo          YouTube Chat TTS for OBS
echo ==========================================
echo.

where python >nul 2>&1

if errorlevel 1 (
    echo ERROR: Python was not found.
    echo Please run install.bat first.
    pause
    exit /b 1
)

if not exist "yt-tts-v2.py" (
    echo ERROR: yt-tts-v2.py was not found.
    echo Make sure this BAT file is in the same folder.
    pause
    exit /b 1
)

echo Starting YouTube Chat TTS...
echo.

python yt-tts-v2.py

if errorlevel 1 (
    echo.
    echo The application exited with an error.
    pause
)
```