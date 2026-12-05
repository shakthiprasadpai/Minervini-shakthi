# Run the dashboard on a server with a fixed IP

Why: 5paisa only accepts orders from a registered IP. A home Jio connection changes its IP, a server with a reserved IP does not.

## One time
1. Create an Ubuntu server in the Mumbai region at your cloud provider and attach a **reserved / static / elastic IP** to it. Add your SSH key.
2. Register that IP in 5paisa's API settings.
3. Copy the whole dashboard folder to the server (WinSCP, or `scp -r fivepaisa-dashboard ubuntu@SERVER_IP:~/`). Do **not** copy `.env`.
4. On the server: `cd ~/fivepaisa-dashboard && bash deploy/setup_server.sh`
   - First run creates `.env` from the template and stops. Edit it (`nano .env`), then run the script again.
   - Second run installs the service, starts it and prints the server IP. It must equal the IP you registered.
5. Make sure `AUTOTRADE=dry` and `LIVE_TRADING=no` for the first checks.

## Every day
1. On your PC end the local dashboard (`taskkill /IM python.exe /F`).
2. Edit `deploy\tunnel.bat` once (server IP and user), then double-click it and leave it open.
3. Open http://127.0.0.1:5000, Ctrl+F5, "Log in with 5paisa (OTP)".
4. Check http://127.0.0.1:5000/api/myip shows the server's IP, then place a 1-share test order.
5. When it works, set `LIVE_TRADING=yes` (and later `AUTOTRADE=live`) in the server's `.env` and run `sudo systemctl restart fivepaisa-dashboard`.

## Useful commands (on the server)
- Status: `sudo systemctl status fivepaisa-dashboard`
- Logs: `journalctl -u fivepaisa-dashboard -f`
- Restart after changing code or `.env`: `sudo systemctl restart fivepaisa-dashboard`

## Safety
- The dashboard has no password of its own and listens on 127.0.0.1 only. Never open port 5000 in the provider's firewall; use only the SSH tunnel.
- Allow only SSH (port 22) in the firewall, ideally from your own IP, and use key login, not a password.
- `.env` holds your 5paisa keys: keep it `chmod 600`, never put it in a shared folder.
- Run only one copy of the dashboard (server or PC), not both.
