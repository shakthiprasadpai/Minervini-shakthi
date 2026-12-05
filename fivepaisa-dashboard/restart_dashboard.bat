@echo off
rem Closes every process listening on port 5000, then starts the dashboard once.
cd /d "%~dp0"
echo Stopping anything on port 5000...
for /f "tokens=5" %%p in ('netstat -ano ^| findstr /R /C:":5000 .*LISTENING"') do (
  echo Stopping PID %%p
  taskkill /PID %%p /F >nul 2>&1
)
timeout /t 2 >nul
echo Starting the dashboard...
call start_live.bat
