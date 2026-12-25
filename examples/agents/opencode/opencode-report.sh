#!/usr/bin/env bash
# OpenCode wrapper -> Agent Ops Panel.
# Wraps `opencode run` in a task and reports running/done (or blocked on failure).
#
#   PANEL_URL=http://127.0.0.1:8766 PANEL_TOKEN=... \
#     ./opencode-report.sh my-task "fix the login bug"
#
# Env: PANEL_URL, PANEL_TOKEN (read by scripts/report.sh), PANEL_AGENT (default opencode).
set -euo pipefail

TASK="${1:-opencode-$(date +%s)}"
shift || true
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPORT="$HERE/../../../scripts/report.sh"
AGENT="${PANEL_AGENT:-opencode}"
TITLE="${TASK}"

report() {
  "$REPORT" --agent "$AGENT" --task "$TASK" --title "$TITLE" --status "$1" ${2:+--progress "$2"} --quiet || true
}

report running 5
if opencode run "$@"; then
  report done 100
else
  rc=$?
  report blocked 0
  exit "$rc"
fi
