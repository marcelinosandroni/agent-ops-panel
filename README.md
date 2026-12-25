# Agent Ops Panel

A single-page **ops dashboard for AI coding agents** — Hermes, OpenCode,
Claude Code, Codex, or your own. One Python process, zero dependencies, no
build step.

![Agent Ops Panel dashboard (demo mode)](docs/screenshot.png)

Track what your agents are doing right now, approve or unblock what waits on
a human, watch service health, quota and machine resources, and let any agent
report progress through one tiny HTTP API.

> **Português:** resumo em [PT-BR](#pt-br-resumo) no fim do documento.

## Features

- **Live task rail** — tasks in progress with step trail, progress bar and
  last note, fed from a kanban SQLite DB and/or external agent events.
- **Kanban** — projects, cards, comments and events from a local `kanban.db`
  (read-only, opened with `mode=ro`).
- **Human-in-the-loop queue** — blocked tasks (`NEEDS_INPUT`) and
  recommendations with actions: approve & unblock, refine (queued request),
  defer/snooze, improve.
- **Subagents / delegations** — snapshot of delegated work and running
  subagents.
- **Machine & quota** — CPU, RAM, disk, swap, uptime and provider quota from
  the state snapshot (degrades cleanly when unavailable).
- **Health checks** — configurable HTTP checks shown in the header
  (`PAINEL_HEALTH_TARGETS`), fail-open per target.
- **External agents** — generic ingest API `POST/GET /api/agents/events` with
  progress, status and notes; entries expire (`PANEL_AGENTS_TTL`).
- **Demo mode** — `PANEL_DEMO=1` renders the full page from synthetic data in
  `examples/demo/`, no Hermes or kanban required.
- **Auth modes** — `token` (default, fail-closed), `hermes` (webapp session)
  or `none` (explicit local-only).
- **Auto-refresh** — version hash polling; the page updates when data changes.

Requires **Python 3.9+** (stdlib only — no `pip install`, no `npm`).

## Quickstart

### Demo (one line, no dependencies)

```bash
git clone https://github.com/marcelinosandroni/agent-ops-panel.git
cd agent-ops-panel
PANEL_AUTH=none PANEL_DEMO=1 PANEL_PORT=8766 python3 painel_server.py
# open http://127.0.0.1:8766/painel/
```

`PANEL_AUTH=none` drops authentication: localhost/demo only. `PANEL_DEMO=1`
ignores any real data and materializes `examples/demo/kanban.json` into a
temporary `kanban.db` under `$PANEL_DEMO_DIR` (default
`<tmp>/agent-ops-panel-demo`); nothing is written to your home directory.

### Production (token auth, fail-closed)

```bash
export PANEL_HOST=127.0.0.1 PANEL_PORT=8766
export PANEL_AUTH=token
export PANEL_TOKEN="$(openssl rand -hex 24)"
export PANEL_DATA_DIR="$HOME/.local/share/agent-ops-panel"   # kanban.db / state / events
python3 painel_server.py
# open http://127.0.0.1:8766/painel/ and enter the token at /login
```

Without `PANEL_TOKEN` the server **refuses to start** (exit 2, fail-closed).
Programmatic access:

```bash
curl -H "Authorization: Bearer $PANEL_TOKEN" http://127.0.0.1:8766/api/agents/events
```

The panel is useful even with an empty `PANEL_DATA_DIR`: it renders an empty
dashboard, and `POST /api/agents/events` starts filling the **Agents** section
immediately.

## Configuration (env)

Nothing is hardcoded to a host path: all defaults derive from
`PANEL_DATA_DIR` (default `~/.hermes`). A copy-paste template is in
[`.env.example`](.env.example).

| env | default | purpose |
|---|---|---|
| `PANEL_HOST` | `127.0.0.1` | bind address (alias `PAINEL_BIND`) |
| `PANEL_PORT` | `8766` | listen port (1-65535) |
| `PANEL_DATA_DIR` | `~/.hermes` | data root (alias `PAINEL_HERMES_HOME`) |
| `PANEL_KANBAN_DB` | `$PANEL_DATA_DIR/kanban.db` | kanban SQLite (alias `KANBAN_DB`) |
| `PANEL_STATE_FILE` | `$PANEL_DATA_DIR/shared/painel-state.json` | state snapshot (alias `PAINEL_STATE`) |
| `PAINEL_QUEUE` | `$PANEL_DATA_DIR/shared/painel-queue.jsonl` | refinement queue |
| `PAINEL_HTML` | `$PANEL_DATA_DIR/shared/painel.html` | static fallback |
| `PANEL_AUTH` | `token` | auth mode: `token` / `hermes` / `none` |
| `PANEL_TOKEN` | — | secret for `token` mode (required; never logged) |
| `PANEL_COOKIE_NAME` | `panel_session` | session cookie name |
| `PANEL_TOKEN_TTL` | `604800` | session cookie lifetime (s) |
| `PANEL_DEMO` | — | `1` renders synthetic data from `examples/demo/` |
| `PANEL_DEMO_DIR` | `<tmp>/agent-ops-panel-demo` | demo runtime directory |
| `PANEL_AGENTS_FILE` | `$PANEL_DATA_DIR/external_agents.json` | external agents store |
| `PANEL_AGENTS_TTL` | `86400` | expiry (s) of external agent entries |
| `PAINEL_HEALTH_TARGETS` | built-in | JSON `[[key, label, url], ...]` health checks |
| `PAINEL_WEBAPP_URL` | `http://127.0.0.1:9120` | Hermes webapp base (`hermes` mode) |
| `PAINEL_WEBAPP_AUTH_PATH` | `/api/auth/me` | session validation endpoint (`hermes` mode) |
| `PAINEL_PUBLIC_HOST` | `hermes.marcelinosandroni.com` | allowed Origin host (`hermes` mode) |
| `PAINEL_LOGIN_PATH` | `/login` | login route (`hermes` mode redirect) |
| `HERMES_BIN` | `hermes` on PATH / `~/.local/bin/hermes` | CLI for kanban actions |
| `PAINEL_CACHE` | `1` | `0` disables caches (tests) |
| `PANEL_URL` | `http://127.0.0.1:8766` | base URL used by `scripts/report.sh` |
| `PANEL_TOKEN` | — | token used by `scripts/report.sh` |

Note: `PANEL_TOKEN` is shared by the server and the report CLI on purpose.
The token is never logged and never rendered into the page.

## Security

- **Fail-closed by default.** `PANEL_AUTH` defaults to `token`. Missing
  `PANEL_TOKEN`, an unknown `PANEL_AUTH` or an invalid port makes the server
  exit 2 with the list of errors — it never starts half-open.
- **`token` mode**: protected routes answer `401` (JSON/API) or `302 → /login`
  (pages). `POST /login` compares the token in constant time and sets an
  `HttpOnly; SameSite=Lax` cookie whose value is derived from the token, not
  the raw token. `Authorization: Bearer <token>` enables programmatic access.
- **`hermes` mode**: delegates auth to the Hermes webapp session; fails closed
  if the webapp cannot validate the session (with a short cookie cache to
  survive gateway restarts).
- **`none` mode**: no auth, only when explicitly requested (`PANEL_AUTH=none`)
  — it prints a warning on stderr. Use on localhost only.
- **Origin check** on state-changing POSTs, CSRF-resistant same-site cookie.
- **External agent ingest** limits body size to 16 KB, validates and caps all
  fields, writes atomically under a lock, and prunes entries by TTL (max 200).
- **HTTPS**: put the panel behind a reverse proxy (Caddy example in
  [`examples/Caddyfile.snippet`](examples/Caddyfile.snippet)) and keep the
  bind on `127.0.0.1`. Do not expose `PANEL_AUTH=none` publicly.
- **Report CLI** never prints the token and exits 2 on network failure.

## Agent ingest API

Any agent or script can report progress over HTTP.

```bash
curl -sS -X POST http://127.0.0.1:8766/api/agents/events \
  -H "Authorization: Bearer $PANEL_TOKEN" -H "Content-Type: application/json" \
  -d '{"agent":"codex","task_id":"build/42","title":"Refactor parser","status":"running",
       "progress":40,"note":"tests running","url":"https://example.com/pr/42"}'
```

| field | rule |
|---|---|
| `agent` | required, 1-40 chars |
| `task_id` | required, 1-80 chars (upsert key with `agent`) |
| `title` | optional, default `task_id`, max 200 |
| `status` | required: `running \| done \| blocked \| needs_input \| waiting` |
| `progress` | optional, 0-100 |
| `note` | optional, max 500 |
| `url` | optional, http/https, max 500 |
| `updated_at` | optional ISO 8601 (default: now) |

Responses: `200 {"ok":true,"event":{...},"count":N}`, `400` invalid
JSON/field, `401` missing credential, `413` body > 16 KB.
`GET /api/agents/events` returns `{"ok":true,"events":[...],"count":N}` under
the same auth gate.

Events are stored in `PANEL_AGENTS_FILE` (default
`$PANEL_DATA_DIR/external_agents.json`), pruned after `PANEL_AGENTS_TTL`
seconds, capped at 200 entries.

### CLI: `scripts/report.py` / `scripts/report.sh`

`scripts/report.py` is stdlib-only (argparse); `scripts/report.sh` is a thin
wrapper that reads `PANEL_URL` and `PANEL_TOKEN` from the environment.

```bash
# direct
python3 scripts/report.py --url http://127.0.0.1:8766 --token "$PANEL_TOKEN" \
  --agent claude-code --task issue#7 --title "Fix bug" --status running \
  --progress 35 --note "build green" --url-link https://example.com/issue/7

# via env (wrapper)
export PANEL_URL=http://127.0.0.1:8766 PANEL_TOKEN="<token>"
scripts/report.sh --agent opencode --task T-9 --title "In review" --status needs_input
```

Exit codes: `0` accepted (HTTP 200), `1` panel HTTP error (401/400/...), `2`
network failure. `--quiet` suppresses the response body.

## Integrate your agent

### Hermes (native)

Hermes is the native source: the panel reads its `kanban.db`,
`shared/painel-state.json`, `shared/painel-queue.jsonl` and uses the webapp
session in `PANEL_AUTH=hermes` mode. Point `PANEL_DATA_DIR` at the Hermes home
(default `~/.hermes`) and start the server; nothing else is needed. For a
remote Hermes, expose the panel under the same Caddy domain as the webapp
(see [`examples/Caddyfile.snippet`](examples/Caddyfile.snippet)).

### Claude Code

Hooks in `.claude/settings.json` call `examples/agents/claude-code/hook.sh` on
`PreToolUse` (→ `running`) and `Stop` (→ `done`). See
[`examples/agents/claude-code/`](examples/agents/claude-code/):

```json
{
  "hooks": {
    "PreToolUse": [{"matcher": "*", "hooks": [{"type": "command",
      "command": "/ABS/PATH/examples/agents/claude-code/hook.sh running 25"}]}],
    "Stop": [{"hooks": [{"type": "command",
      "command": "/ABS/PATH/examples/agents/claude-code/hook.sh done 100"}]}]
  }
}
```

The script reads the hook JSON on stdin and uses `session_id` as the task id.

### OpenCode

No lifecycle shell hooks, so use the wrapper
[`examples/agents/opencode/opencode-report.sh`](examples/agents/opencode/)
(plus a JS plugin sketch in its README):

```bash
export PANEL_URL=http://127.0.0.1:8766 PANEL_TOKEN="<token>"
examples/agents/opencode/opencode-report.sh login-fix "fix the login bug"
```

### Codex

`examples/agents/codex/AGENTS.md` tells Codex to report milestones itself, and
`codex-report.sh` wraps `codex exec` for automatic `running`/`done`/`blocked`
updates. See [`examples/agents/codex/`](examples/agents/codex/):

```bash
export PANEL_URL=http://127.0.0.1:8766 PANEL_TOKEN="<token>"
examples/agents/codex/codex-report.sh parser-fix "refactor the parser"
```

### Any other agent

Call `POST /api/agents/events` (or `scripts/report.sh`) on start, milestones
and finish. That's the whole contract.

## Deploy

### Docker

```bash
docker build -t agent-ops-panel .
docker run --rm -p 127.0.0.1:8766:8766 \
  -e PANEL_AUTH=token -e PANEL_TOKEN="$(openssl rand -hex 24)" \
  -v agent-ops-data:/data agent-ops-panel
```

### Docker Compose

```bash
export PANEL_TOKEN="$(openssl rand -hex 24)"
docker compose up -d
# demo instead: PANEL_AUTH=none PANEL_DEMO=1 docker compose up -d
```

The container runs as a non-root user (`panel`, uid 10001) and persists data
in the `panel-data` volume (`/data`). See [`docker-compose.yml`](docker-compose.yml).

### systemd (user unit)

Copy [`examples/agent-ops-panel.service`](examples/agent-ops-panel.service)
to `~/.config/systemd/user/`, create `~/.config/agent-ops-panel.env` with
`PANEL_TOKEN` (mode `600`), then:

```bash
systemctl --user daemon-reload
systemctl --user enable --now agent-ops-panel.service
loginctl enable-linger "$USER"   # keep running without an active session
```

### Caddy (HTTPS reverse proxy)

Run the panel on `127.0.0.1:8766` with `token` (or `hermes`) auth and proxy a
site to it — snippet in
[`examples/Caddyfile.snippet`](examples/Caddyfile.snippet):

```caddyfile
ops.example.com {
	encode zstd gzip
	reverse_proxy 127.0.0.1:8766
}
```

## Files

| path | role |
|---|---|
| `painel_server.py` | HTTP server (ThreadingHTTPServer), auth, kanban/state reads, actions, ingest API |
| `painel_templates.py` | HTML rendering (inline CSS/JS + assets) |
| `painel_assets/` | `painel.css`, `painel.js` served by the panel |
| `test_painel_server.py` | unittest suite (HTTP, render, auth, config, demo, ingest) |
| `scripts/report.py`, `scripts/report.sh` | CLI for agents to report events |
| `examples/demo/` | synthetic data for demo mode (`state.json`, `kanban.json`, `events.json`) |
| `examples/agents/` | ready-to-use integrations for Claude Code, OpenCode, Codex |
| `examples/agent-ops-panel.service`, `examples/Caddyfile.snippet` | deploy templates |
| `Dockerfile`, `docker-compose.yml`, `.dockerignore` | container build/run |
| `painel-queue-watchdog.sh`, `painel-refine-apply.py`, `painel-snooze-wake.py` | refinement queue / snooze helpers |
| `docs/screenshot.png` | dashboard screenshot (demo mode) |

## Data sources

- `kanban.db` (SQLite, read-only): cards, projects, comments, events.
- `shared/painel-state.json`: agent snapshot (gateway, quota, health, costs, delegations).
- `shared/painel-queue.jsonl`: refinement queue.
- `external_agents.json`: external agent events (ingest API).
- Hermes webapp: session (auth) and `/api/health`.
- Local hardware: CPU/RAM/disk sampler.

## Tests

```bash
python3 -m unittest test_painel_server -v
```

The suite is stdlib-only `unittest`. Tests that depend on live Hermes data are
skipped when absent; `DemoModeTest` exercises the full render from
`examples/demo/` without Hermes. To point the suite at a scratch directory:

```bash
PANEL_DATA_DIR=/tmp/agent-ops-panel-test python3 -m unittest test_painel_server
```

## License

[MIT](LICENSE) © 2026 Marcelino Sandroni

---

## PT-BR: resumo

**Agent Ops Panel** é um dashboard de ops em página única para agentes de
código (Hermes, OpenCode, Claude Code, Codex e outros): trilha de tarefas em
andamento com progresso e passos, kanban, fila de aprovações humanas
(bloqueios e recomendações), subagentes, saúde de serviços, quota, hardware e
um ingest genérico de agentes externos. É **um único processo Python, só
stdlib** — sem `pip install`, sem build, sem banco externo.

### Começar em 1 comando (modo demo)

```bash
git clone https://github.com/marcelinosandroni/agent-ops-panel.git
cd agent-ops-panel
PANEL_AUTH=none PANEL_DEMO=1 PANEL_PORT=8766 python3 painel_server.py
# abra http://127.0.0.1:8766/painel/
```

### Produção (auth por token, fail-closed)

```bash
export PANEL_AUTH=token PANEL_TOKEN="$(openssl rand -hex 24)"
export PANEL_HOST=127.0.0.1 PANEL_PORT=8766
export PANEL_DATA_DIR="$HOME/.local/share/agent-ops-panel"
python3 painel_server.py
```

Sem `PANEL_TOKEN` o servidor **não inicia** (exit 2). Não use
`PANEL_AUTH=none` exposto na internet: coloque atrás de Caddy/HTTPS
([`examples/Caddyfile.snippet`](examples/Caddyfile.snippet)) com bind em
`127.0.0.1`.

### Agentes externos

`POST /api/agents/events` (ou `scripts/report.sh`) com `agent`, `task_id`,
`status` (`running|done|blocked|needs_input|waiting`), `progress`, `note` e
`url`. Exemplos prontos em [`examples/agents/`](examples/agents/):
`claude-code/` (hooks `PreToolUse`/`Stop`), `opencode/` (wrapper shell) e
`codex/` (`AGENTS.md` + wrapper).

### Deploy e testes

Docker (`Dockerfile`), compose (`docker-compose.yml`), unit systemd de usuário
(`examples/agent-ops-panel.service`) e Caddy
(`examples/Caddyfile.snippet`). Testes:
`python3 -m unittest test_painel_server -v`. Licença: MIT.
