#!/usr/bin/env bash
# report.sh — atalho para scripts/report.py usando PANEL_URL e PANEL_TOKEN do ambiente.
#
# Uso:
#   PANEL_URL=http://127.0.0.1:8766 PANEL_TOKEN=... scripts/report.sh \
#       --agent codex --task build/42 --title "Refatora parser" --status running --progress 40
#
# Qualquer argumento é repassado ao report.py; --url/--token também podem ser passados.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec python3 "$HERE/report.py" "$@"
