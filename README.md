# Agent Ops Panel

Painel web de operações para agentes de código (Hermes, OpenCode, Claude Code, Codex):
kanban, cards em andamento com trilha de passos, saúde de serviços, quota, hardware e
fila de refinamento — servido por um único processo Python **stdlib-only**.

> Status: **Fase 2** — ingest genérico de agentes externos (`/api/agents/events` +
> `scripts/report.py`), modo demo com dados sintéticos (`PANEL_DEMO=1`). Docs de deploy
> (systemd/Caddy/Docker) e publicação ficam para a Fase 3.

## Quickstart

```bash
git clone <repo> agent-ops-panel && cd agent-ops-panel
export PANEL_AUTH=token PANEL_TOKEN=$(openssl rand -hex 24) PANEL_PORT=8766
python3 painel_server.py
# abra http://127.0.0.1:8766/painel/ e informe o token em /login
```

Sem `PANEL_TOKEN` o servidor **recusa iniciar** (exit 2, fail-closed).
Acesso programático (agentes/curl): `curl -H "Authorization: Bearer $PANEL_TOKEN" http://127.0.0.1:8766/painel/version`.

Requisitos: Python 3.9+ (stdlib; sem pip install).

## Modo demo (sem Hermes, dados sintéticos)

```bash
PANEL_AUTH=none PANEL_DEMO=1 PANEL_PORT=8766 python3 painel_server.py
# abra http://127.0.0.1:8766/painel/
```

`PANEL_DEMO=1` **ignora** qualquer dado real e usa os exemplos de `examples/demo/`
(`state.json` + `kanban.json` + `events.json`, 3 projetos fictícios, cards em
andamento/bloqueados/done e eventos de agentes). O `kanban.json` é materializado num
`kanban.db` temporário em `$PANEL_DEMO_DIR` (default `<tmp>/agent-ops-panel-demo`) a
cada start — nada é escrito em `~/.hermes`. Serve para ver a página completa
(inclusive "Acontecendo agora" e a seção "Agentes") sem Hermes/Kanban.
`PANEL_AUTH=none` é só para localhost/demo; em produção use `PANEL_AUTH=token`.

## Agentes externos (ingest genérico)

Qualquer agente (Hermes, OpenCode, Claude Code, Codex, script próprio) reporta
progresso no painel por HTTP:

```bash
curl -sS -X POST http://127.0.0.1:8766/api/agents/events \
  -H "Authorization: Bearer $PANEL_TOKEN" -H "Content-Type: application/json" \
  -d '{"agent":"codex","task_id":"build/42","title":"Refatora parser","status":"running",
       "progress":40,"note":"testes rodando","url":"https://example.com/pr/42"}'
```

Campos: `agent` (1-40 chars), `task_id` (1-80 chars), `title` (opcional; default
`task_id`; até 200), `status` ∈ `running|done|blocked|needs_input|waiting`,
`progress` (0-100, opcional), `note` (até 500), `url` (http/https, até 500),
`updated_at` (ISO 8601, opcional; default agora). Upsert por `(agent, task_id)`.
Respostas: `200 {"ok":true,"event":{...},"count":N}`, `400` JSON inválido/campo
inválido, `401` sem credencial, `413` corpo > 16 KB.

- `GET /api/agents/events` lista o estado atual (`{"ok":true,"events":[...],"count":N}`),
  com o mesmo gate de auth do painel (cookie de sessão ou `Authorization: Bearer`).
- Store: `external_agents.json` em `PANEL_DATA_DIR` (ou `PANEL_AGENTS_FILE`), escrita
  atômica + lock; entradas mais velhas que `PANEL_AGENTS_TTL` (default 86400 s) são
  podadas e o total é limitado a 200.
- UI: seção **Agentes** (só aparece quando há eventos) com chip do agente, título,
  status, barra de progresso (ou indeterminada quando `progress` não vem), última nota
  e link; `done` recentes ficam num bloco colapsado. O mtime do store entra no hash de
  versão, então o auto-refresh atualiza sozinho.

### CLI auxiliar

`scripts/report.py` (stdlib, argparse) e o wrapper `scripts/report.sh` (lê
`PANEL_URL`/`PANEL_TOKEN` do ambiente):

```bash
# direto
python3 scripts/report.py --url http://127.0.0.1:8766 --token "$PANEL_TOKEN" \
  --agent claude-code --task issue#7 --title "Corrige bug" --status running \
  --progress 35 --note "build verde" --url-link https://example.com/issue/7

# wrapper via env
PANEL_URL=http://127.0.0.1:8766 PANEL_TOKEN="$PANEL_TOKEN" scripts/report.sh \
  --agent opencode --task T-9 --title "Em revisão" --status needs_input
```

Exit codes: `0` aceito (HTTP 200), `1` erro HTTP do painel (ex.: 401/400), `2` falha
de rede. O token nunca é impresso.

## Arquivos

| arquivo | papel |
|---|---|
| `painel_server.py` | servidor HTTP (ThreadingHTTPServer), auth, leitura de kanban.db/estado, ações |
| `painel_templates.py` | render do HTML (CSS/JS inline + assets) |
| `painel_assets/` | `painel.css`, `painel.js` servidos pelo painel |
| `test_painel_server.py` | suíte unittest (HTTP, render, auth, config) |
| `scripts/report.py`, `scripts/report.sh` | CLI para agentes externos reportarem eventos (`POST /api/agents/events`) |
| `examples/demo/` | dados sintéticos do modo demo (`state.json`, `kanban.json`, `events.json`) |
| `painel-queue-watchdog.sh`, `painel-refine-apply.py`, `painel-snooze-wake.py` | utilitários da fila de refinamento / snooze |

## Configuração (env)

Nada é fixo no home do host: defaults derivam de `PANEL_DATA_DIR` (default `~/.hermes`).

| env | default | uso |
|---|---|---|
| `PANEL_DATA_DIR` | `~/.hermes` | raiz dos dados (alias legado `PAINEL_HERMES_HOME`) |
| `PANEL_KANBAN_DB` | `$PANEL_DATA_DIR/kanban.db` | sqlite do kanban (alias `KANBAN_DB`) |
| `PANEL_STATE_FILE` | `$PANEL_DATA_DIR/shared/painel-state.json` | estado do painel (alias `PAINEL_STATE`) |
| `PAINEL_QUEUE` | `$PANEL_DATA_DIR/shared/painel-queue.jsonl` | fila de refinos |
| `PAINEL_HTML` | `$PANEL_DATA_DIR/shared/painel.html` | fallback estático |
| `PANEL_HOST` | `127.0.0.1` | bind (alias `PAINEL_BIND`) |
| `PANEL_PORT` | `8766` | porta (1-65535) |
| `PANEL_AUTH` | `token` | modo de auth: `token` / `hermes` / `none` |
| `PANEL_TOKEN` | — | segredo do modo `token` (obrigatório; nunca logado) |
| `PANEL_COOKIE_NAME` | `panel_session` | nome do cookie de sessão |
| `PANEL_TOKEN_TTL` | `604800` | validade do cookie (s) |
| `PAINEL_WEBAPP_URL` | `http://127.0.0.1:9120` | webapp do Hermes (modo `hermes`) |
| `PAINEL_WEBAPP_AUTH_PATH` | `/api/auth/me` | endpoint de validação de sessão |
| `PAINEL_PUBLIC_HOST` | `hermes.marcelinosandroni.com` | host público permitido no check de Origin |
| `PAINEL_LOGIN_PATH` | `/login` | rota de login (redirect para o webapp no modo `hermes`) |
| `PAINEL_HEALTH_TARGETS` | embutido | JSON `[[chave, rótulo, url], ...]` dos checks de saúde |
| `HERMES_BIN` | `hermes` no PATH / `~/.local/bin/hermes` | CLI para ações de kanban |
| `PAINEL_CACHE` | `1` | `0` desliga caches (testes) |
| `PANEL_AGENTS_FILE` | `$PANEL_DATA_DIR/external_agents.json` | store de eventos de agentes externos |
| `PANEL_AGENTS_TTL` | `86400` | validade (s) das entradas do store de agentes |
| `PANEL_DEMO` | — | `1` usa os dados sintéticos de `examples/demo/` (ignora dados reais) |
| `PANEL_DEMO_DIR` | `<tmp>/agent-ops-panel-demo` | diretório de runtime do modo demo |

## Auth (fail-closed em todos os modos)

- **`token` (default)**: exige `PANEL_TOKEN`. Rotas protegidas respondem `401` (JSON/API)
  ou `302 → /login?next=...` (páginas). `GET/POST /login` (ou `/painel/login`) é servido
  pelo próprio painel; o POST valida o token em tempo constante e seta cookie
  `HttpOnly; SameSite=Lax` (valor derivado do token, nunca o token cru).
  `Authorization: Bearer <token>` libera acesso programático.
- **`hermes`**: mantém o gate pela sessão do webapp do Hermes (`$PAINEL_WEBAPP_URL` +
  `$PAINEL_WEBAPP_AUTH_PATH`), com cache e fail-closed se o webapp não responder. É o
  modo do deploy ao vivo atrás do Caddy.
- **`none`**: sem autenticação — **somente explícito** (`PANEL_AUTH=none`), com aviso no
  stderr; use só em localhost/rede confiável.

Config inválida (`PANEL_AUTH` desconhecido, `token` sem `PANEL_TOKEN`, porta inválida):
o servidor **não inicia** e imprime a lista de erros (exit 2).

## Testes

```bash
python3 -m unittest test_painel_server -v
```

A suíte usa dados reais por default (`~/.hermes/kanban.db`, `~/.hermes/shared/painel-state.json`)
e podem ser redirecionados por `PANEL_DATA_DIR`/`PANEL_KANBAN_DB`/`PANEL_STATE_FILE`.
Testes que dependem de item "em andamento" no estado ao vivo são pulados quando não há atividade;
o modo demo (`DemoModeTest`, com `examples/demo/`) exercita o render completo sem Hermes.

## Fontes de dados

- `kanban.db` (sqlite): cards/projetos/comentários/eventos.
- `shared/painel-state.json`: snapshot do agente (gateway, quota, saúde, custos, delegations).
- `shared/painel-queue.jsonl`: fila de refinamento.
- `external_agents.json`: eventos de agentes externos (ingest via `POST /api/agents/events`).
- Webapp do Hermes: sessão (auth) e `/api/health`.
- Hardware local: sampler de CPU/RAM/disco.

## Roadmap

- Fase 3: docs de deploy (systemd/Caddy/Docker), adaptações por agente (OpenCode, Claude Code,
  Codex), screenshot do demo e publicação do repositório.
