#!/usr/bin/env python3
"""report.py — envia um evento de agente externo ao painel (POST /api/agents/events).

Stdlib pura (Python 3.9+). Serve para Hermes, OpenCode, Claude Code, Codex e
qualquer script reportar progresso no painel.

Exemplos:
  python3 scripts/report.py --url http://127.0.0.1:8766 --token "$PANEL_TOKEN" \\
      --agent codex --task build/42 --title "Refatora parser" --status running \\
      --progress 40 --note "testes rodando"

  # atalho com env (scripts/report.sh lê PANEL_URL e PANEL_TOKEN)
  PANEL_URL=http://127.0.0.1:8766 PANEL_TOKEN=... scripts/report.sh \\
      --agent claude-code --task issue#7 --title "Corrige bug" --status done --progress 100

Campos (JSON): agent, task_id, title, status, progress?, note?, url?, updated_at?
Status válidos: running | done | blocked | needs_input | waiting
Upsert por (agent, task_id): reenviar o mesmo task_id atualiza o evento.
"""
import argparse
import json
import os
import sys
import urllib.error
import urllib.request

STATUSES = ("running", "done", "blocked", "needs_input", "waiting")
ENDPOINT = "/api/agents/events"


def build_payload(args):
    payload = {
        "agent": args.agent,
        "task_id": args.task,
        "title": args.title or args.task,
        "status": args.status,
    }
    if args.progress is not None:
        payload["progress"] = args.progress
    if args.note:
        payload["note"] = args.note
    if args.url_link:
        payload["url"] = args.url_link
    return payload


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Envia evento de agente externo para o painel (POST /api/agents/events).")
    ap.add_argument("--url", default=os.environ.get("PANEL_URL", "http://127.0.0.1:8766"),
                    help="base do painel (default: env PANEL_URL ou http://127.0.0.1:8766)")
    ap.add_argument("--token", default=os.environ.get("PANEL_TOKEN", ""),
                    help="token do painel (default: env PANEL_TOKEN); vazio em PANEL_AUTH=none")
    ap.add_argument("--agent", required=True, help="nome do agente (ex.: codex, claude-code, opencode, hermes)")
    ap.add_argument("--task", required=True, help="id da tarefa no agente (chave de upsert junto com agent)")
    ap.add_argument("--title", default="", help="título legível da tarefa")
    ap.add_argument("--status", required=True, choices=STATUSES, help="running|done|blocked|needs_input|waiting")
    ap.add_argument("--progress", type=int, default=None, help="progresso 0-100 (opcional)")
    ap.add_argument("--note", default="", help="última nota (opcional, até 500 chars)")
    ap.add_argument("--url-link", dest="url_link", default="", help="link http(s) externo (opcional)")
    ap.add_argument("--timeout", type=float, default=10.0, help="timeout HTTP em segundos (default 10)")
    ap.add_argument("--quiet", action="store_true", help="não imprime a resposta")
    args = ap.parse_args(argv)

    if args.progress is not None and not (0 <= args.progress <= 100):
        ap.error("--progress deve estar entre 0 e 100")

    url = args.url.rstrip("/") + ENDPOINT
    body = json.dumps(build_payload(args), ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json; charset=utf-8")
    req.add_header("User-Agent", "agent-ops-panel-report/1")
    if args.token:
        req.add_header("Authorization", "Bearer " + args.token)
    try:
        with urllib.request.urlopen(req, timeout=args.timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            code = resp.status
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        sys.stderr.write("report: HTTP %d %s\n" % (exc.code, raw.strip()))
        return 1
    except urllib.error.URLError as exc:
        sys.stderr.write("report: falha de rede (%s): %s\n" % (url, exc.reason))
        return 2
    if not args.quiet:
        print("HTTP %d %s" % (code, raw.strip()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
