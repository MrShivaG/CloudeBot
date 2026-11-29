#!/usr/bin/env bash
# setup.sh — one-shot install for Oracle Linux (VM.Standard.E2.1.Micro)
# Run as the default user (opc):  bash setup.sh
set -euo pipefail

APP_DIR="$(cd "$(dirname "$0")" && pwd)"
VENV="$APP_DIR/.venv"
SERVICE_NAME="reelbot"

echo "======================================================"
echo " Reel Builder — Oracle Linux setup"
echo " App dir : $APP_DIR"
echo "======================================================"

# ── 1. System packages ────────────────────────────────────────────────────────
echo ""
echo "[1/6] Installing system packages…"
sudo dnf install -y epel-release
# Enable CodeReady Builder (CRB) — needed by some EPEL deps on OL9
sudo dnf config-manager --set-enabled ol9_codeready_builder 2>/dev/null \
  || sudo dnf config-manager --set-enabled ol8_codeready_builder 2>/dev/null \
  || true
sudo dnf install -y \
  python3 python3-pip python3-venv \
  ffmpeg \
  liberation-fonts-common liberation-sans-fonts \
  git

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

# ── 4. Directory structure ────────────────────────────────────────────────────
echo ""
echo "[4/6] Creating runtime directories…"
mkdir -p "$APP_DIR/downloads" \
         "$APP_DIR/clips_out" \
         "$APP_DIR/reels_out" \
         "$APP_DIR/credentials" \
         "$APP_DIR/fonts" \
         "$APP_DIR/logs"

# ── 5. Environment file ───────────────────────────────────────────────────────
echo ""
echo "[5/6] Checking .env file…"
if [ ! -f "$APP_DIR/.env" ]; then
  cp "$APP_DIR/.env.example" "$APP_DIR/.env"
  echo "    Created .env from .env.example — EDIT IT before starting the bot:"
  echo "    nano $APP_DIR/.env"
else
  echo "    .env already exists, skipping."
fi

# ── 6. Systemd service ────────────────────────────────────────────────────────
echo ""
echo "[6/6] Installing systemd service…"
sudo cp "$APP_DIR/reelbot.service" "/etc/systemd/system/${SERVICE_NAME}.service"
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
echo "   4. Watch logs:          journalctl -u $SERVICE_NAME -f"
echo "======================================================"
