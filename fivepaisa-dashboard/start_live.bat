@echo off
cd /d "%~dp0"
if not exist requirements.txt (
  echo requirements.txt not found in %CD%
  pause
  exit /b 1
)
if not exist .venv\Scripts\python.exe python -m venv .venv
call .venv\Scripts\activate
pip install flask python-dotenv py5paisa waitress
if errorlevel 1 (
  echo pip install FAILED. Send the red text above to Claude.
  pause
  exit /b 1
)
if not exist .env (
  copy .env.example .env
  echo Created .env. Fill in the 5paisa keys in it, then run this again.
  notepad .env
  pause
  exit /b 1
)
set MOCK_BROKER=
echo.
echo REAL BROKER mode. Orders are only sent if LIVE_TRADING=yes in .env (now: see the banner in the app).
echo Starting the server. Chrome opens in about 5 seconds. Keep this window open.
start "" cmd /c "timeout /t 5 >nul & start http://127.0.0.1:5000"
python app.py
echo.
echo The server stopped. Read any error above.
pause
