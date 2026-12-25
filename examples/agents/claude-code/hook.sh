#!/usr/bin/env bash
# Claude Code hook -> Agent Ops Panel.
# Reads the hook JSON from stdin and reports the session to the panel.
#
#   hook.sh <running|done|blocked|needs_input|waiting> [progress]
#
# Env: PANEL_URL, PANEL_TOKEN (read by scripts/report.sh), optional PANEL_AGENT.
set -euo pipefail

STATUS="${1:-running}"
PROGRESS="${2:-}"
PAYLOAD="$(cat || true)"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPORT="$HERE/../../../scripts/report.sh"

TASK="$(printf '%s' "$PAYLOAD" | python3 -c '
import json, os, sys
try:
    d = json.load(sys.stdin)
except Exception:
    d = {}
print(d.get("session_id") or os.environ.get("CLAUDE_SESSION_ID") or os.path.basename(d.get("cwd") or os.getcwd()) or "claude-code")
')"
AGENT="${PANEL_AGENT:-claude-code}"
ARGS=(--agent "$AGENT" --task "$TASK" --title "Claude Code session ${TASK:0:8}" --status "$STATUS" --quiet)
[[ -n "$PROGRESS" ]] && ARGS+=(--progress "$PROGRESS")
exec "$REPORT" "${ARGS[@]}"
