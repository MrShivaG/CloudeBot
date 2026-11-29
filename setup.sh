#!/usr/bin/env bash
# setup.sh — one-shot install for Ubuntu (22.04 LTS or 24.04 LTS)
# Tested on: ubuntu-22.04, ubuntu-24.04
# Run as the default user (ubuntu):  bash setup.sh
set -euo pipefail

APP_DIR="$(cd "$(dirname "$0")" && pwd)"
VENV="$APP_DIR/.venv"
SERVICE_NAME="reelbot"
CURRENT_USER="$(whoami)"

echo "======================================================"
echo " Reel Builder — Ubuntu setup"
echo " App dir : $APP_DIR"
echo " User    : $CURRENT_USER"
echo "======================================================"

# ── 1. System packages ────────────────────────────────────────────────────────
echo ""
echo "[1/6] Installing system packages…"
sudo apt-get update -qq

# Node.js 22 LTS — required by yt-dlp JS runtime and bgutil POT provider
# (Ubuntu's default nodejs package is too old; use NodeSource)
if ! node --version 2>/dev/null | grep -qE "^v2[2-9]|^v[3-9][0-9]"; then
  echo "    Installing Node.js 22 LTS from NodeSource…"
  curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash -
fi

sudo apt-get install -y \
  python3 python3-pip python3-venv python3-full \
  ffmpeg \
  nodejs \
  fonts-liberation fonts-dejavu-core fonts-noto-core \
  git curl

# ── 2. Swap (critical on 1 GB RAM) ───────────────────────────────────────────
echo ""
echo "[2/6] Setting up 2 GB swap file (skipped if already exists)…"
if ! swapon --show | grep -q /swapfile; then
  sudo fallocate -l 2G /swapfile
  sudo chmod 600 /swapfile
  sudo mkswap /swapfile
  sudo swapon /swapfile
  echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
  echo "    Swap enabled."
else
  echo "    Swap already active, skipping."
fi

# ── 3. Python virtual environment ─────────────────────────────────────────────
echo ""
echo "[3/6] Creating Python venv and installing dependencies…"
python3 -m venv "$VENV"
"$VENV/bin/pip" install --upgrade pip
"$VENV/bin/pip" install -r "$APP_DIR/requirements.txt"

# ── 4. bgutil POT provider server (script mode) ───────────────────────────────
echo ""
echo "[4/7] Setting up bgutil PO Token provider…"
BGUTIL_DIR="$HOME/bgutil-ytdlp-pot-provider"
BGUTIL_VERSION="2.0.2"

if [ ! -d "$BGUTIL_DIR" ]; then
  git clone --single-branch --branch "$BGUTIL_VERSION" \
    https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git \
    "$BGUTIL_DIR"
fi

cd "$BGUTIL_DIR/server"
if [ ! -d node_modules ]; then
  npm ci
fi
if [ ! -f build/main.js ]; then
  npx tsc
fi
cd "$APP_DIR"
echo "    bgutil provider ready at $BGUTIL_DIR"

# ── 5. Directory structure ────────────────────────────────────────────────────
echo ""
echo "[5/7] Creating runtime directories…"
mkdir -p "$APP_DIR/downloads" \
         "$APP_DIR/uploads" \
         "$APP_DIR/clips_out" \
         "$APP_DIR/reels_out" \
         "$APP_DIR/credentials" \
         "$APP_DIR/cookies" \
         "$APP_DIR/fonts" \
         "$APP_DIR/logs"

# ── 6. Environment file ───────────────────────────────────────────────────────
echo ""
echo "[6/7] Checking .env file…"
if [ ! -f "$APP_DIR/.env" ]; then
  cp "$APP_DIR/.env.example" "$APP_DIR/.env"
  echo "    Created .env from .env.example — EDIT IT before starting the bot:"
  echo "    nano $APP_DIR/.env"
else
  echo "    .env already exists, skipping."
fi

# ── 7. Systemd service ────────────────────────────────────────────────────────
echo ""
echo "[7/7] Installing systemd service…"

# Stop any looping failed instance first
sudo systemctl stop "$SERVICE_NAME" 2>/dev/null || true

# Substitute real paths and user into the service template
sed \
  -e "s|__USER__|${CURRENT_USER}|g" \
  -e "s|__APP_DIR__|${APP_DIR}|g" \
  "$APP_DIR/reelbot.service" \
  | sudo tee "/etc/systemd/system/${SERVICE_NAME}.service" > /dev/null

sudo systemctl daemon-reload
sudo systemctl enable "$SERVICE_NAME"

echo ""
echo "======================================================"
echo " Setup complete!"
echo ""
echo " Next steps:"
echo "   1. Edit your secrets:   nano $APP_DIR/.env"
echo "   2. Place OAuth token:   $APP_DIR/credentials/account1.json"
echo "   3. Start the bot:       sudo systemctl start $SERVICE_NAME"
echo "   4. Watch logs:          sudo journalctl -u $SERVICE_NAME -f"
echo ""
echo " Useful commands:"
echo "   Stop bot:               sudo systemctl stop $SERVICE_NAME"
echo "   Restart bot:            sudo systemctl restart $SERVICE_NAME"
echo "   Service status:         sudo systemctl status $SERVICE_NAME"
echo "======================================================"
