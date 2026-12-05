@echo off
REM Windows: opens the private tunnel to the server, then use http://127.0.0.1:5000 in your browser.
REM Edit the two values below, then double-click. Keep this window open while you use the dashboard.
REM Stop your local copy of the dashboard first (end python.exe), or the port will be busy.
set SERVER_IP=13.200.103.74
set SERVER_USER=ubuntu
REM If you use a key file, add:  -i "C:\path\to\your-key.pem"  before %SERVER_USER%
ssh -i "C:\Users\shakt\.ssh\LightsailDefaultKey-ap-south-1.pem" -N -L 5000:127.0.0.1:5000 %SERVER_USER%@%SERVER_IP%
pause
