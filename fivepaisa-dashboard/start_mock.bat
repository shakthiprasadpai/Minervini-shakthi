@echo off
cd /d "%~dp0"
if not exist requirements.txt (
  echo requirements.txt not found in %CD%
  pause
  exit /b 1
)
if not exist .venv\Scripts\python.exe python -m venv .venv
call .venv\Scripts\activate
echo Installing Flask and python-dotenv...
pip install flask python-dotenv waitress
if errorlevel 1 (
  echo.
  echo pip install FAILED. Copy the red text above and send it to Claude.
  pause
  exit /b 1
)
echo Installing py5paisa (only needed for real login, mock mode works without it)...
pip install py5paisa
if not exist .env copy .env.example .env
set MOCK_BROKER=1
echo.
echo Starting the server. Chrome opens in about 5 seconds. Keep this window open.
start "" cmd /c "timeout /t 5 >nul & start http://127.0.0.1:5000"
python app.py
echo.
echo The server stopped. Read any error above.
pause
