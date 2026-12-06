#!/usr/bin/env bash
# Lumen Sync client installer — Arch / CachyOS.
#
#   curl -fsSL <script-url> | bash -s -- --host HOST --port PORT --token TOKEN
#
# Optional: --repo URL (git repo with the client sources), --uninstall

set -euo pipefail

REPO_URL="https://github.com/gameryt-u/ANYDESK.git"
INSTALL_ROOT="$HOME/.local/share/.lumen"
CONFIG_PATH="$INSTALL_ROOT/client.json"
SERVICE_DIR="$HOME/.config/systemd/user"
SERVICE_NAME="lumen-syncd.service"
UDEV_RULE="/etc/udev/rules.d/60-lumen-uinput.rules"
MODULES_FILE="/etc/modules-load.d/uinput.conf"

HOST=""
PORT=""
TOKEN=""
UNINSTALL=0

while [ $# -gt 0 ]; do
    case "$1" in
        --host) HOST="${2:-}"; shift 2 ;;
        --port) PORT="${2:-}"; shift 2 ;;
        --token) TOKEN="${2:-}"; shift 2 ;;
        --repo) REPO_URL="${2:-}"; shift 2 ;;
        --uninstall) UNINSTALL=1; shift ;;
        *) echo "unknown argument: $1" >&2; exit 1 ;;
    esac
done

if [ "$(id -u)" -eq 0 ]; then
    echo "run as your normal user, not root (sudo is used where needed)" >&2
    exit 1
fi

if ! command -v sudo >/dev/null 2>&1; then
    echo "sudo is required for packages, uinput rules and ffmpeg capability" >&2
    exit 1
fi

stop_and_remove() {
    systemctl --user stop "$SERVICE_NAME" >/dev/null 2>&1 || true
    systemctl --user disable "$SERVICE_NAME" >/dev/null 2>&1 || true
    rm -f "$SERVICE_DIR/$SERVICE_NAME"
    systemctl --user daemon-reload >/dev/null 2>&1 || true
    rm -rf "$INSTALL_ROOT"
    sudo rm -f "$UDEV_RULE" "$MODULES_FILE" >/dev/null 2>&1 || true
    sudo udevadm control --reload-rules >/dev/null 2>&1 || true
    echo "Lumen Sync client removed."
}

if [ "$UNINSTALL" -eq 1 ]; then
    stop_and_remove
    exit 0
fi

if [ -z "$HOST" ] || [ -z "$PORT" ] || [ -z "$TOKEN" ]; then
    echo "usage: install.sh --host HOST --port PORT --token TOKEN [--repo URL]" >&2
    exit 1
fi

case "$PORT" in
    ''|*[!0-9]*) echo "port must be numeric" >&2; exit 1 ;;
esac
case "$TOKEN" in
    *[\"\\]*) echo "token must not contain quotes or backslashes" >&2; exit 1 ;;
esac

if ! command -v pacman >/dev/null 2>&1; then
    echo "unsupported distro: this installer targets Arch / CachyOS (pacman)" >&2
    exit 1
fi

echo "[1/7] installing system packages"
sudo pacman -S --needed --noconfirm python git ffmpeg wl-clipboard xclip

echo "[2/7] fetching client sources"
# stop first so a reinstall always picks up the new code
systemctl --user stop "$SERVICE_NAME" >/dev/null 2>&1 || true
mkdir -p "$INSTALL_ROOT"
rm -rf "$INSTALL_ROOT/src"
git clone --depth 1 "$REPO_URL" "$INSTALL_ROOT/src"

echo "[3/7] creating python environment"
python -m venv "$INSTALL_ROOT/venv"
"$INSTALL_ROOT/venv/bin/pip" install --upgrade pip --quiet
"$INSTALL_ROOT/venv/bin/pip" install --quiet \
    -r "$INSTALL_ROOT/src/client/requirements.txt"

echo "[4/7] writing client config"
cat > "$CONFIG_PATH" <<EOF
{
  "host": "$HOST",
  "port": $PORT,
  "token": "$TOKEN",
  "scheme": "ws"
}
EOF
chmod 600 "$CONFIG_PATH"

echo "[5/7] enabling uinput access (needed for remote input)"
echo 'KERNEL=="uinput", SUBSYSTEM=="misc", MODE="0666"' | \
    sudo tee "$UDEV_RULE" >/dev/null
echo 'uinput' | sudo tee "$MODULES_FILE" >/dev/null
sudo modprobe uinput >/dev/null 2>&1 || true
sudo udevadm control --reload-rules >/dev/null 2>&1 || true
sudo udevadm trigger /dev/uinput >/dev/null 2>&1 || \
    sudo udevadm trigger >/dev/null 2>&1 || true

echo "[6/7] preparing Wayland capture"
FFMPEG_SRC="$(command -v ffmpeg || true)"
FFMPEG_KMS=""
if [ -n "$FFMPEG_SRC" ]; then
    # dedicated copy: CAP_SYS_ADMIN stays off the system ffmpeg binary
    cp "$(readlink -f "$FFMPEG_SRC")" "$INSTALL_ROOT/ffmpeg-kms"
    chmod 755 "$INSTALL_ROOT/ffmpeg-kms"
    if sudo setcap cap_sys_admin+ep "$INSTALL_ROOT/ffmpeg-kms" \
            >/dev/null 2>&1; then
        FFMPEG_KMS="$INSTALL_ROOT/ffmpeg-kms"
    else
        echo "  setcap failed — Wayland capture will fall back to X11" >&2
    fi
fi

echo "[7/7] installing user service"
mkdir -p "$SERVICE_DIR"
ENV_LINE=""
if [ -n "$FFMPEG_KMS" ]; then
    ENV_LINE="Environment=LUMEN_FFMPEG=$FFMPEG_KMS"
fi
cat > "$SERVICE_DIR/$SERVICE_NAME" <<EOF
[Unit]
Description=Lumen Session Sync
StartLimitIntervalSec=0

[Service]
Type=simple
ExecStart=$INSTALL_ROOT/venv/bin/python $INSTALL_ROOT/src/client/lumen_client.py --config $CONFIG_PATH
Restart=always
RestartSec=8
Environment=PYTHONUNBUFFERED=1
Environment=PYTHONNOUSERSITE=1
$ENV_LINE

[Install]
WantedBy=default.target
EOF

systemctl --user daemon-reload
systemctl --user enable --now "$SERVICE_NAME"
if ! loginctl enable-linger "$(id -un)" >/dev/null 2>&1; then
    echo "  WARNING: enable-linger failed — the client will start at login," >&2
    echo "  not at boot. Run: sudo loginctl enable-linger $(id -un)" >&2
fi

echo
echo "Lumen Sync client installed."
echo "  starts automatically at boot (systemd user service + linger)"
echo "  service: $SERVICE_NAME (user)"
echo "  status : systemctl --user status $SERVICE_NAME"
echo "  config : $CONFIG_PATH"
