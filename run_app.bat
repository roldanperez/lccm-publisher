@echo off
cd /d "%~dp0"
where python >nul 2>nul
if errorlevel 1 (
  echo Python was not found on PATH. Install Python 3.11+ from python.org and tick "Add to PATH".
  echo Or simply run dist\LCCMPublisher.exe - no Python needed.
  pause
  exit /b 1
)
python -c "import yt_dlp" >nul 2>nul
if errorlevel 1 (
  echo Installing yt-dlp...
  python -m pip install -r requirements.txt
)
echo Starting LCCM Publisher - your browser will open at http://127.0.0.1:8766/
where pythonw >nul 2>nul
if not errorlevel 1 (
  start "" pythonw main.py
  echo Running in background ^(no terminal^). Close it via Task Manager ^(pythonw^) or restart your PC session.
  exit /b 0
)
python main.py
if errorlevel 1 pause
