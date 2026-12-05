@echo off
REM Creates two Windows scheduled tasks that start the Trade Desk by itself:
REM   - Monday to Friday at 08:30
REM   - at every logon (so a PC switched on later still gets going)
REM Run this once by double-clicking it. It needs no administrator rights. Remove them with uninstall_tasks.bat.
cd /d "%~dp0"
schtasks /Create /TN "TradeDesk weekdays 0830" /TR "\"%~dp0start_auto.bat\"" /SC WEEKLY /D MON,TUE,WED,THU,FRI /ST 08:30 /F
schtasks /Create /TN "TradeDesk at logon" /TR "\"%~dp0start_auto.bat\"" /SC ONLOGON /F
echo.
echo Done. The PC must be on (and you logged in) for the tasks to run. Log file: %~dp0automation_server.log
echo To test now, run start_auto.bat once.
pause
