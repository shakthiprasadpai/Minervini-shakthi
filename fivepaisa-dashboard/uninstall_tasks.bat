@echo off
REM Removes the two scheduled tasks made by install_tasks.bat. Your files are not touched.
schtasks /Delete /TN "TradeDesk weekdays 0830" /F
schtasks /Delete /TN "TradeDesk at logon" /F
pause
