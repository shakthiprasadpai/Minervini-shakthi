#!/usr/bin/env bash
# Run on the Ubuntu server, inside the copied dashboard folder:   bash deploy/setup_server.sh
# Installs Python packages, then installs and starts the systemd service so the dashboard survives reboots.
set -euo pipefail
cd "$(dirname "$0")/.."
DIR="$(pwd)"
USER_NAME="$(id -un)"

sudo apt-get update -y
sudo apt-get install -y python3-venv python3-pip
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install flask python-dotenv py5paisa waitress requests httpx

if [ ! -f .env ]; then
  cp deploy/env.server.example .env
  chmod 600 .env
  echo
  echo "Created .env from the template. Fill in your 5paisa keys now:  nano $DIR/.env"
  echo "Then run this script again."
  exit 0
fi
chmod 600 .env

sed -e "s#__DIR__#$DIR#g" -e "s#__USER__#$USER_NAME#g" deploy/fivepaisa-dashboard.service | sudo tee /etc/systemd/system/fivepaisa-dashboard.service >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable --now fivepaisa-dashboard
sleep 3
sudo systemctl --no-pager status fivepaisa-dashboard | head -n 12
echo
echo "Server IP that 5paisa will see (register exactly this):"
curl -4 -s https://api.ipify.org; echo
echo "Logs:  journalctl -u fivepaisa-dashboard -f"
