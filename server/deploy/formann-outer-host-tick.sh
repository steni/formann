#!/usr/bin/env bash
# Formann Outer Host tick wrapper for smia (#53).
# Safely fast-forward pulls Formann before executing the Outer Host tick.
# Host-specific env overrides live in ~/.config/formann/outer-host.env and are never overwritten.
set -euo pipefail

FORMANN_DIR="${FORMANN_DIR:-$HOME/code/formann}"

if [ -d "$FORMANN_DIR/.git" ]; then
  git -C "$FORMANN_DIR" pull --ff-only --quiet || true
fi

export PATH="$HOME/.local/bin:$PATH"
export PYTHONPATH="$FORMANN_DIR${PYTHONPATH:+:$PYTHONPATH}"
exec python3 -m server.cli tick "$@"
