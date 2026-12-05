@echo off
REM Unattended start for the Trade Desk (used by Task Scheduler, see install_tasks.bat).
REM Starts the server, keeps it running (restarts 20 s after a crash) and logs to automation_server.log.
cd /d "%~dp0"
netstat -ano | findstr /R /C:":5000 .*LISTENING" >nul
if not errorlevel 1 (
  echo Trade Desk is already running on port 5000.
  exit /b 0
)
if not exist requirements.txt (
  echo requirements.txt not found in %CD% >> automation_server.log
  exit /b 1
)
if not exist .venv\Scripts\python.exe python -m venv .venv
call .venv\Scripts\activate
pip install -q -r requirements.txt >> automation_server.log 2>&1
if not exist .env (
  echo .env is missing. Copy .env.example to .env and fill it in. >> automation_server.log
  exit /b 1
)
set MOCK_BROKER=
:run
echo %date% %time% starting >> automation_server.log
python app.py >> automation_server.log 2>&1
echo %date% %time% server stopped, restarting in 20 s >> automation_server.log
timeout /t 20 /nobreak >nul
goto run
