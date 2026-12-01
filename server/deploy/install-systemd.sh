#!/usr/bin/env bash
# Portable systemd user timer installer for Formann Outer Host on smia (#53).
# Preserves any existing ~/.config/formann/outer-host.env overrides.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
FORMANN_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"

SYSTEMD_USER_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
BIN_DIR="${FORMANN_BIN_DIR:-$HOME/.local/bin}"
ENV_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/formann"
ENV_FILE="$ENV_DIR/outer-host.env"

mkdir -p "$SYSTEMD_USER_DIR" "$BIN_DIR" "$ENV_DIR"

cp "$SCRIPT_DIR/formann-outer-host.service" "$SYSTEMD_USER_DIR/formann-outer-host.service"
cp "$SCRIPT_DIR/formann-outer-host.timer" "$SYSTEMD_USER_DIR/formann-outer-host.timer"
cp "$SCRIPT_DIR/formann-outer-host-tick.sh" "$BIN_DIR/formann-outer-host-tick.sh"
chmod +x "$BIN_DIR/formann-outer-host-tick.sh"

if [ ! -f "$ENV_FILE" ]; then
  cat > "$ENV_FILE" <<EOF
# Host-specific overrides for Formann Outer Host (never overwritten by installer)
FORMANN_DIR=$FORMANN_ROOT
FORMANN_REPO=omumuas/omumu
AUTO_MERGE_TIER1=0
FORMANN_BOARD_PATH=$HOME/.cache/formann/board.html
FORMANN_STATE_PATH=$HOME/.cache/formann/state.json
EOF
  echo "Created default env file: $ENV_FILE"
else
  echo "Preserved existing env file: $ENV_FILE"
fi

if command -v systemctl >/dev/null 2>&1 && [ "${FORMANN_SKIP_SYSTEMCTL:-0}" != "1" ]; then
  systemctl --user daemon-reload
  systemctl --user enable --now formann-outer-host.timer
fi

echo "Installed Formann Outer Host systemd user timer."
