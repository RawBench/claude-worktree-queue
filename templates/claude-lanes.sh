#!/usr/bin/env bash
set -euo pipefail
LANE="${1:?lane name required}"
PROMPT="${2:?prompt required}"
PORT="${3:-8781}"
PORT="$PORT" PULSE_DB_PATH=".lane-state/${LANE}.db" claude -w "$LANE" -p "$PROMPT" --permission-mode acceptEdits
