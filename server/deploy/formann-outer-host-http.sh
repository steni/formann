#!/usr/bin/env bash
# Formann Outer Host HTTP server wrapper for smia (#63).
# Host-specific env overrides live in ~/.config/formann/outer-host.env and are never overwritten.
set -euo pipefail

FORMANN_DIR="${FORMANN_DIR:-$HOME/code/formann}"

export PATH="$HOME/.local/bin:$PATH"
export PYTHONPATH="$FORMANN_DIR${PYTHONPATH:+:$PYTHONPATH}"
exec python3 -m server.cli serve "$@"
