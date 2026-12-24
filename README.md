# Agent Ops Panel

Painel web de operações para agentes de código (Hermes, OpenCode, Claude Code, Codex):
kanban, cards em andamento com trilha de passos, saúde de serviços, quota, hardware e
fila de refinamento — servido por um único processo Python **stdlib-only**.

> Status: **Fase 1** — extração do painel original (Hermes) para código genérico,
> configurável por env e com auth plugável. Ingest genérico de dados, modo demo e
> docs completos vêm na Fase 2.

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

## Arquivos

| arquivo | papel |
|---|---|
| `painel_server.py` | servidor HTTP (ThreadingHTTPServer), auth, leitura de kanban.db/estado, ações |
| `painel_templates.py` | render do HTML (CSS/JS inline + assets) |
| `painel_assets/` | `painel.css`, `painel.js` servidos pelo painel |
| `test_painel_server.py` | suíte unittest (HTTP, render, auth, config) |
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
Testes que dependem de item "em andamento" no estado ao vivo são pulados quando não há atividade.

## Fontes de dados

- `kanban.db` (sqlite): cards/projetos/comentários/eventos.
- `shared/painel-state.json`: snapshot do agente (gateway, quota, saúde, custos, delegations).
- `shared/painel-queue.jsonl`: fila de refinamento.
- Webapp do Hermes: sessão (auth) e `/api/health`.
- Hardware local: sampler de CPU/RAM/disco.

## Roadmap

- Fase 2: ingest genérico (adapters para outros agentes), modo demo com dados sintéticos,
  docs de deploy (systemd/Caddy/Docker), publicação do repo.
