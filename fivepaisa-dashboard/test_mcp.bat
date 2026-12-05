@echo off
cd /d "%~dp0"
pip install -q -r requirements-mcp.txt flask python-dotenv
python test_mcp.py
pause
