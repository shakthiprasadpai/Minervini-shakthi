@echo off
REM Builds today's Minervini VCP watchlist from the local bhavcopy files and e-mails it. Double-click to run by hand.
REM The Trade Desk also sends it by itself at 8:30 on weekdays while it is running.
cd /d "%~dp0"
if exist .venv\Scripts\activate call .venv\Scripts\activate
python vcp_watchlist.py %*
pause
