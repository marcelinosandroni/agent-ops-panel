#!/usr/bin/env python3
"""painel_server.py — painel v2 do Hermes (7 projetos + quota + hardware + saúde).

Rotas:
  GET  /painel/ (ou /painel, ou /)  -> renderiza o painel v2 a partir de
        ~/.hermes/shared/painel-state.json (conteúdo editorial) mergeado com
        dados vivos: kanban.db (read-only), quota OpenCode Go, hardware EC2 e
        health checks HTTP. Se painel-state.json faltar, cai no fallback
        painel.html (render antigo, ainda funcional).
  GET  /painel/img/<path>           -> serve imagem de prints, somente dentro
        das pastas permitidas (PAINEL_IMG_DIRS).
  GET  /painel/report/<task_id>     -> serve o REPORT*.md do workspace do card
        (somente leitura, mesma auth), usado no link "Ver relatório completo".
  GET  /painel/version              -> {"version": "<hash>"} (checagem leve)
  POST /painel/approve      (id=t_xxx) -> comment + unblock no kanban (preservado)
  POST /painel/approve-reco (id=<reco>) -> cria card kanban no tenant do projeto
        via `hermes kanban create` e marca a recomendação como aprovada no JSON.
  POST /painel/defer-reco   (id=<reco>) -> adia (ou reabre) a recomendação.
  POST /painel/improve-reco (id=<reco>) -> pedido de MELHORAR: cria card dev no
        tenant, grava task_id na reco e marca state=in_dev (não aprova).
  POST /painel/refine       (id=<reco>, text=<pedido>) -> grava um pedido de
        refinamento na fila local (PAINEL_QUEUE, JSONL). O cron do lead
        (painel-refine-requests) acorda, cria o card do dev com o texto do
        usuário e registra task_id/state=in_dev na reco.

Auth: TODA rota exige sessão válida do webapp do Hermes (GET
$PAINEL_WEBAPP_URL/api/auth/me com o cookie do browser). Sem 200 -> 302
/login?next=%2Fpainel%2F (ou 401 JSON no /painel/version). Fail-closed.
Gate resiliente a restart/drain do gateway: sessão validada fica em cache por
cookie (TTL PAINEL_AUTH_CACHE_TTL, 10 min); se o webapp responder
gateway_not_ready/draining/5xx/665 ou ficar inacessível, cookie em cache
libera com faixa discreta; sem cache -> página HTML "Hermes reiniciando" com
auto-refresh em 5s (503), nunca JSON cru.

Env (portável — nada fixo no home do host):
  PANEL_DATA_DIR     (default ~/.hermes; alias legado PAINEL_HERMES_HOME)
  PANEL_KANBAN_DB    (default $PANEL_DATA_DIR/kanban.db; alias KANBAN_DB)
  PANEL_STATE_FILE   (default $PANEL_DATA_DIR/shared/painel-state.json; alias PAINEL_STATE)
  PAINEL_QUEUE       (default $PANEL_DATA_DIR/shared/painel-queue.jsonl) — fila de refinos
  PAINEL_HTML        (default $PANEL_DATA_DIR/shared/painel.html) — fallback
  PAINEL_IMG_DIRS    (colon-separated; default shared/prints + scratch do perfil dev)
  PANEL_HOST         (default 127.0.0.1; alias PAINEL_BIND) · PANEL_PORT (default 8766)
  HERMES_BIN         (default: `hermes` no PATH ou ~/.local/bin/hermes)
  PANEL_AUTH         (token | hermes | none; DEFAULT token, fail-closed)
  PANEL_TOKEN        (obrigatório no modo token; segredo nunca logado)
  PANEL_COOKIE_NAME  (default panel_session) · PANEL_TOKEN_TTL (default 604800s)
  PAINEL_WEBAPP_URL  (default http://127.0.0.1:9120) — só no modo hermes
  PAINEL_WEBAPP_AUTH_PATH (default /api/auth/me)
  PAINEL_PUBLIC_HOST (default hermes.marcelinosandroni.com)
  PAINEL_LOGIN_PATH (default /login) · PAINEL_AUTH_TIMEOUT (default 5s)
  PAINEL_HEALTH_TARGETS (JSON [[key,label,url],...]) — override dos checks de saúde
  PAINEL_CACHE=0 desliga caches (testes)
  PAINEL_RECO_ASSIGNEE (default dev) — assignee dos cards criados por reco

Somente stdlib (python3.9+). O DB é aberto READ-ONLY (file:...?mode=ro).
Segredos: a OPENCODE_GO_API_KEY é lida do ~/.hermes/.env no servidor e nunca
é logada nem devolvida ao browser.
"""

import hashlib
import hmac
import html as htmllib
import http.client
import fcntl
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# Rodando como script (__main__), `painel_templates` faz
# `from painel_server import (...)`; sem este alias o Python carrega uma 2ª
# cópia de painel_server em sys.modules (import circular) e o star-import do
# fim do arquivo fica incompleto (NameError em helpers reexportados).
if __name__ == "__main__":
    sys.modules.setdefault("painel_server", sys.modules[__name__])

APP_VERSION = "painel-v2"
VP_W, VP_H = 1440, 860  # fallback do chip de viewport (o JS sobrescreve em tempo real)

USER_HOME = os.path.expanduser("~")


def _env(*names, default=None):
    """Primeiro env var não-vazio dentre `names` (aliases), senão `default`."""
    for name in names:
        val = os.environ.get(name)
        if val not in (None, ""):
            return val
    return default


# Raiz dos dados (kanban.db, painel-state.json, ...). Nunca depende do usuário
# do host: default é ~/.hermes; override por PANEL_DATA_DIR (ou o legado
# PAINEL_HERMES_HOME). NÃO herdar o HERMES_HOME do perfil de quem invocou.
PANEL_DATA_DIR = os.path.expanduser(
    _env("PANEL_DATA_DIR", "PAINEL_HERMES_HOME", default=os.path.join(USER_HOME, ".hermes")))
HERMES_HOME = PANEL_DATA_DIR
KANBAN_DB = os.path.expanduser(
    _env("PANEL_KANBAN_DB", "KANBAN_DB", default=os.path.join(HERMES_HOME, "kanban.db")))
PAINEL_HTML = os.path.expanduser(
    _env("PAINEL_HTML", default=os.path.join(HERMES_HOME, "shared", "painel.html")))
PAINEL_STATE = os.path.expanduser(
    _env("PANEL_STATE_FILE", "PAINEL_STATE",
         default=os.path.join(HERMES_HOME, "shared", "painel-state.json")))
PAINEL_QUEUE = os.path.expanduser(
    _env("PAINEL_QUEUE", default=os.path.join(HERMES_HOME, "shared", "painel-queue.jsonl")))
# Store de eventos de agentes externos (Hermes, OpenCode, Claude Code, Codex, ...):
# JSON com escrita atômica + lock, upsert por (agent, task_id), prune > PANEL_AGENTS_TTL.
AGENTS_FILE = os.path.expanduser(
    _env("PANEL_AGENTS_FILE", default=os.path.join(HERMES_HOME, "external_agents.json")))
try:
    AGENTS_TTL = int(str(_env("PANEL_AGENTS_TTL", default="86400")).strip() or "86400")
except ValueError:
    AGENTS_TTL = 24 * 3600
if AGENTS_TTL <= 0:
    AGENTS_TTL = 24 * 3600
AGENTS_MAX_BYTES = 16384      # teto do corpo do POST /api/agents/events
AGENTS_MAX_ENTRIES = 200      # teto de eventos guardados (descarta os mais antigos)
AGENTS_STATUSES = ("running", "done", "blocked", "needs_input", "waiting")
AGENTS_DONE_SHOWN = 5         # done recentes visíveis no bloco colapsado
AGENT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@+\- ]{0,39}$")
AGENT_TASK_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:#@/\-]{0,79}$")
# Modo demo: dados sintéticos de examples/demo/ quando os dados do Hermes não existem.
DEMO_MODE = str(_env("PANEL_DEMO", default="")).strip().lower() not in ("", "0", "false", "no", "off")
DEMO_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "examples", "demo")
ENV_FILE = os.path.expanduser(
    _env("PAINEL_ENV_FILE", default=os.path.join(HERMES_HOME, ".env")))
PANEL_HOST = _env("PANEL_HOST", "PAINEL_BIND", default="127.0.0.1")
PAINEL_BIND = PANEL_HOST  # alias interno legado
HERMES_BIN = os.path.expanduser(_env(
    "HERMES_BIN", default=shutil.which("hermes") or os.path.join(USER_HOME, ".local", "bin", "hermes")))

# Erros de configuração detectados no import: main() recusa iniciar (fail-closed).
CONFIG_ERRORS = []


def _int_env(names, default):
    raw = _env(*names, default=str(default))
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        CONFIG_ERRORS.append("%s inválido: %r (esperado inteiro)" % (names[0], raw))
        return default


def _float_env(names, default):
    raw = _env(*names, default=str(default))
    try:
        return float(str(raw).strip())
    except (TypeError, ValueError):
        CONFIG_ERRORS.append("%s inválido: %r (esperado número)" % (names[0], raw))
        return default


PANEL_PORT = _int_env(("PANEL_PORT",), 8766)
if not (0 < PANEL_PORT <= 65535):
    CONFIG_ERRORS.append("PANEL_PORT fora do intervalo 1-65535: %r" % PANEL_PORT)

# ── auth plugável: PANEL_AUTH em (token | hermes | none); default token, fail-closed ──
#   token  : exige PANEL_TOKEN; cookie HttpOnly via /login (+ Authorization: Bearer)
#   hermes : gate pela sessão do webapp do Hermes (GET $PAINEL_WEBAPP_URL/api/auth/me)
#   none   : somente explícito — sem autenticação
AUTH_MODES = ("token", "hermes", "none")
AUTH_MODE = str(_env("PANEL_AUTH", default="token")).strip().lower()
PANEL_TOKEN = _env("PANEL_TOKEN", default="")
TOKEN_COOKIE = _env("PANEL_COOKIE_NAME", default="panel_session")
TOKEN_COOKIE_TTL = _int_env(("PANEL_TOKEN_TTL",), 7 * 24 * 3600)

# ── gate de sessão do webapp do Hermes (modo hermes) ──
WEBAPP_URL = _env("PAINEL_WEBAPP_URL", default="http://127.0.0.1:9120")
WEBAPP_AUTH_PATH = _env("PAINEL_WEBAPP_AUTH_PATH", default="/api/auth/me")
PAINEL_PUBLIC_HOST = _env("PAINEL_PUBLIC_HOST", default="hermes.marcelinosandroni.com")
LOGIN_PATH = _env("PAINEL_LOGIN_PATH", default="/login")
AUTH_TIMEOUT = _float_env(("PAINEL_AUTH_TIMEOUT",), 5)
AUTH_CACHE_TTL = _int_env(("PAINEL_AUTH_CACHE_TTL",), 600)
AUTH_CACHE_MAX = 200
_AUTH_CACHE = {}  # sha256(cookie) -> (timestamp, set_cookies)
_AUTH_CACHE_LOCK = threading.Lock()


def validate_config():
    """Lista de erros de configuração (vazia = ok). main() recusa iniciar se houver."""
    errors = list(CONFIG_ERRORS)
    if AUTH_MODE not in AUTH_MODES:
        errors.append("PANEL_AUTH inválido: %r (use 'token', 'hermes' ou 'none')" % AUTH_MODE)
    elif AUTH_MODE == "token" and not PANEL_TOKEN:
        errors.append(
            "PANEL_AUTH no modo 'token' exige PANEL_TOKEN definido "
            "(ex.: export PANEL_TOKEN=$(openssl rand -hex 24)). "
            "Use o modo 'hermes' (sessão do webapp do Hermes) ou 'none' (sem auth, só local).")
    return errors

# ── dados vivos ──
USAGE_URL = os.environ.get("PAINEL_USAGE_URL", "https://opencode.ai/zen/go/v1/usage")
QUOTA_TIMEOUT = float(os.environ.get("PAINEL_QUOTA_TIMEOUT", "5"))
QUOTA_TTL = int(os.environ.get("PAINEL_QUOTA_TTL", "60"))
HEALTH_TTL = int(os.environ.get("PAINEL_HEALTH_TTL", "60"))
HEALTH_TIMEOUT = float(os.environ.get("PAINEL_HEALTH_TIMEOUT", "2.5"))
CACHE_DISABLED = os.environ.get("PAINEL_CACHE", "1") == "0"

_DEFAULT_HEALTH_TARGETS = [
    ("hermes", "Hermes webapp", "http://127.0.0.1:9120/api/health"),
    ("portfolio-dev", "Portfólio dev", "https://dev.marcelinosandroni.com"),
    ("portfolio-prod", "Portfólio prod", "https://marcelinosandroni.com"),
    ("mimoney-prod", "MiMoney prod", "https://mimoney.marcelinosandroni.com/api/health"),
    ("mimoney-dev", "MiMoney dev", "https://mimoney.dev.marcelinosandroni.com/api/health"),
    ("milife-dev", "Milife dev", "https://milife.dev.marcelinosandroni.com"),
    ("consigport", "ConsigPort", "https://consigport.marcelinosandroni.com"),
    ("sddai", "SDD AI site", "https://sddai.marcelinosandroni.com"),
]


def _health_targets_from_env():
    """PAINEL_HEALTH_TARGETS='[["key","Label","https://url"], ...]' (JSON) ou default."""
    raw = _env("PAINEL_HEALTH_TARGETS")
    if not raw:
        return list(_DEFAULT_HEALTH_TARGETS)
    try:
        items = json.loads(raw)
        out = [(str(it[0]), str(it[1]), str(it[2])) for it in items
               if isinstance(it, (list, tuple)) and len(it) == 3]
        return out
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write("[painel] PAINEL_HEALTH_TARGETS inválido (ignorado): %s\n" % exc)
        return list(_DEFAULT_HEALTH_TARGETS)


HEALTH_TARGETS = _health_targets_from_env()

# pastas onde /painel/img pode ler (realpath precisa ficar DENTRO de uma delas)
_default_img_dirs = [
    os.path.join(HERMES_HOME, "shared", "prints"),
    os.path.join(HERMES_HOME, "profiles", "dev", "cache", "scratch"),
]
PAINEL_IMG_DIRS = [os.path.realpath(p) for p in
                   (os.environ.get("PAINEL_IMG_DIRS", "").split(":") if os.environ.get("PAINEL_IMG_DIRS")
                    else _default_img_dirs) if p]
PAINEL_IMG_ROOT = PAINEL_IMG_DIRS[0] if PAINEL_IMG_DIRS else os.path.join(HERMES_HOME, "shared", "prints")
IMG_EXT = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
           ".webp": "image/webp", ".gif": "image/gif"}

APPROVE_COMMENT = "Aprovado pelo usuário via painel"
APPROVE_AUTHOR = "lead"
RECO_ASSIGNEE = os.environ.get("PAINEL_RECO_ASSIGNEE", "dev")
RECO_PRIORITY = {"alta": 2, "media": 1, "baixa": 0}
CLI_TIMEOUT = 90
REFINE_MAX = 2000  # tamanho máximo do texto de refinamento (chars)
TASK_ID_RE = re.compile(r"^[A-Za-z0-9_\-]{3,64}$")

# ── Adiar card blocked: volta sozinho às 07:00 BRT do próximo dia ──
SNOOZE_HOUR = int(os.environ.get("PAINEL_SNOOZE_HOUR", "7"))   # hora BRT em que os adiados voltam
SNOOZE_MINUTE = int(os.environ.get("PAINEL_SNOOZE_MINUTE", "0"))

# ── "falta subir prod": compara git dev vs prod por projeto (cache curto) ──
PROD_GAP_TTL = int(os.environ.get("PAINEL_PROD_GAP_TTL", "60"))
PROD_GAP_TIMEOUT = float(os.environ.get("PAINEL_PROD_GAP_TIMEOUT", "2"))
# slug do projeto -> pasta dentro de HOME (default: parent de HERMES_HOME).
# Override por env PAINEL_PROD_REPOS='{"portfolio":"/abs/repo"}' ou proj["repo"] no state.
PROD_REPOS_DEFAULT = {
    "portfolio": "marcelinosandroni.github.io",
    "mimoney": "mimoney",
    "milife": "milife",
    "sdd-ai-stack": "sdd-ai-stack",
    "consigport": "consigport-platform",
    "prato-cheio": "prato-cheio",
    "vozes": "vozes",
}
_PRODGAP_CACHE = {}
_PRODGAP_LOCK = threading.Lock()
PROD_REPOS = dict(PROD_REPOS_DEFAULT)   # testes podem trocar por repos temporários
_DEV_REFS = ("origin/develop", "develop", "origin/dev", "dev")
_PROD_REFS = ("origin/main", "main", "origin/master", "master")

# ── barra de progresso dos itens running (derivada; nunca inventada) ──
RUN_PCT_WARN = 60      # >= 60% e <= 85% -> amarelo
RUN_PCT_CRIT = 85      # > 85% -> vermelho
RUN_NOTE_TTL = int(os.environ.get("PAINEL_RUN_NOTE_TTL", "1800"))   # comentário vira "nota" só se recente (s)
SUBAGENT_TTL = int(os.environ.get("PAINEL_SUBAGENT_TTL", "600"))    # log do subagent precisa ter atividade recente (s)
DELEG_LIVE = os.environ.get("PAINEL_DELEG_LIVE") or os.path.join(
    HERMES_HOME, "cache", "delegation", "live")
RECO_ID_RE = re.compile(r"^[A-Za-z0-9_.\-]{2,80}$")

BRT = timezone(timedelta(hours=-3))


# ───────────────────────── kanban (read-only) ─────────────────────────

def db_connect():
    uri = "file:%s?mode=ro" % urllib.parse.quote(os.path.abspath(KANBAN_DB))
    try:
        return sqlite3.connect(uri, uri=True, timeout=5)
    except sqlite3.OperationalError:
        return sqlite3.connect(KANBAN_DB, timeout=5)


def _clean(text, limit=260):
    s = " ".join(str(text or "").split())
    if len(s) > limit:
        s = s[: limit - 1].rstrip() + "…"
    return s


def read_state():
    """Lê o kanban.db (somente leitura). Nunca levanta exceção."""
    state = {"counts": {}, "running": [], "runs": [], "blocked": [], "todo": [],
             "subagents": [], "error": None}
    try:
        con = db_connect()
    except Exception as exc:  # noqa: BLE001
        state["error"] = str(exc)
        return state
    try:
        for tenant, status, c in con.execute(
            "SELECT COALESCE(tenant, '-'), status, COUNT(*) FROM tasks GROUP BY 1, 2"
        ):
            state["counts"].setdefault(tenant, {})[status] = int(c)

        for tid, tenant, assignee, title, started_at, maxrt, hb, cur_run in con.execute(
            "SELECT id, COALESCE(tenant, '-'), COALESCE(assignee, '-'), title, started_at, "
            "COALESCE(max_runtime_seconds, 0), COALESCE(last_heartbeat_at, 0), current_run_id "
            "FROM tasks WHERE status = 'running' ORDER BY started_at, id"
        ):
            state["running"].append({
                "id": tid, "tenant": tenant, "assignee": assignee,
                "title": title or "", "started_at": started_at,
                "max_runtime": int(maxrt or 0), "heartbeat_at": hb,
                "current_run_id": cur_run,
            })

        try:
            for tid, tenant, profile, pid, started, hb, maxrt, title, run_id, meta in con.execute(
                "SELECT r.task_id, COALESCE(t.tenant, '-'), COALESCE(r.profile, '-'), "
                "COALESCE(r.worker_pid, 0), r.started_at, COALESCE(r.last_heartbeat_at, 0), "
                "COALESCE(r.max_runtime_seconds, 0), COALESCE(t.title, ''), r.id, r.metadata "
                "FROM task_runs r LEFT JOIN tasks t ON t.id = r.task_id "
                "WHERE r.status = 'running' ORDER BY r.started_at"
            ):
                state["runs"].append({
                    "task_id": tid, "tenant": tenant, "profile": profile, "pid": pid,
                    "started_at": started, "heartbeat_at": hb, "max_runtime": maxrt,
                    "title": title, "run_id": run_id, "metadata": meta,
                })
        except sqlite3.Error:
            pass  # task_runs ausente/antiga: segue sem os runs

        # último comentário dos cards running (nota de progresso, se recente)
        for r in state["running"]:
            try:
                row = con.execute(
                    "SELECT author, body, created_at FROM task_comments "
                    "WHERE task_id = ? ORDER BY id DESC LIMIT 1", (r["id"],)
                ).fetchone()
            except sqlite3.Error:
                row = None
            if row:
                r["last_comment"] = {
                    "author": row[0] or "", "body": str(row[1] or ""),
                    "created_at": int(row[2] or 0),
                }

        for tid, tenant, assignee, title, kind, rec in con.execute(
            "SELECT id, COALESCE(tenant, '-'), COALESCE(assignee, '-'), title, "
            "COALESCE(block_kind, '-'), COALESCE(block_recurrences, 0) "
            "FROM tasks WHERE status = 'blocked' ORDER BY id"
        ):
            row = con.execute(
                "SELECT author, body FROM task_comments WHERE task_id = ? "
                "ORDER BY id DESC LIMIT 1",
                (tid,),
            ).fetchone()
            author, body = (row[0], row[1]) if row else ("", "")
            body = re.sub(r"^\s*(BLOCKED|UNBLOCK)\s*:\s*", "", str(body or ""))
            state["blocked"].append({
                "id": tid, "tenant": tenant, "assignee": assignee,
                "title": title or "", "kind": kind, "recurrences": rec,
                "reason": _clean(body), "reason_author": author or "",
            })

        for tid, tenant, title in con.execute(
            "SELECT id, COALESCE(tenant, '-'), title FROM tasks "
            "WHERE status IN ('todo', 'ready', 'triage') ORDER BY tenant, priority DESC, id LIMIT 40"
        ):
            state["todo"].append({"id": tid, "tenant": tenant, "title": title or ""})
    except Exception as exc:  # noqa: BLE001
        state["error"] = str(exc)
    finally:
        try:
            con.close()
        except Exception:  # noqa: BLE001
            pass
    try:
        state["subagents"] = [] if DEMO_MODE else read_subagents()
    except Exception:  # noqa: BLE001
        state["subagents"] = []
    return state


def get_task_status(tid):
    try:
        con = db_connect()
    except Exception:  # noqa: BLE001
        return None
    try:
        row = con.execute("SELECT status FROM tasks WHERE id = ?", (tid,)).fetchone()
        return row[0] if row else None
    except Exception:  # noqa: BLE001
        return None
    finally:
        try:
            con.close()
        except Exception:  # noqa: BLE001
            pass


def _tenant_counts(counts, tenant):
    c = counts.get(tenant, {})
    return {
        "done": c.get("done", 0), "running": c.get("running", 0),
        "todo": c.get("todo", 0), "blocked": c.get("blocked", 0),
        "ready": c.get("ready", 0), "scheduled": c.get("scheduled", 0),
        "review": c.get("review", 0), "triage": c.get("triage", 0),
        "total": sum(c.values()),
    }


# ───────────────────────── agentes externos (ingest genérico) ─────────────────────────
#
# Qualquer agente (Hermes, OpenCode, Claude Code, Codex, script próprio) reporta
# progresso via POST /api/agents/events {agent, task_id, title, status, progress?,
# note?, url?, updated_at?}. O store é um JSON em PANEL_DATA_DIR
# (`external_agents.json`) com escrita atômica e lock; upsert pela chave
# (agent, task_id); entradas com updated_at mais velho que PANEL_AGENTS_TTL
# (default 24h) são podadas. O painel renderiza a seção "Agentes" só quando há
# eventos.

_AGENTS_LOCK = threading.Lock()


def agents_path():
    """Caminho atual do store de agentes (respeita AGENTS_FILE em runtime)."""
    return AGENTS_FILE


def _agents_acquire():
    """Lock thread + flock de processo (o POST pode vir de outro processo)."""
    _AGENTS_LOCK.acquire()
    fh = None
    try:
        lock_path = AGENTS_FILE + ".lock"
        parent = os.path.dirname(lock_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        fh = open(lock_path, "a+")
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
    except OSError:
        if fh is not None:
            try:
                fh.close()
            except OSError:
                pass
        fh = None
    return fh


def _agents_release(fh):
    try:
        if fh is not None:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            finally:
                fh.close()
    finally:
        _AGENTS_LOCK.release()


def _agent_ts(ev):
    dt = _parse_iso((ev or {}).get("updated_at")) if isinstance(ev, dict) else None
    return dt.timestamp() if dt is not None else None


def validate_agent_event(payload, now=None):
    """Valida/normaliza um evento de agente. Devolve (evento, None) ou (None, erro)."""
    if not isinstance(payload, dict):
        return None, "corpo deve ser um objeto JSON"
    agent = payload.get("agent")
    if not isinstance(agent, str) or not AGENT_NAME_RE.match(agent.strip()):
        return None, "agent inválido (1-40 chars: letras, números, . _ - : @ + espaço)"
    task_id = payload.get("task_id")
    if not isinstance(task_id, str) or not AGENT_TASK_RE.match(task_id.strip()):
        return None, "task_id inválido (1-80 chars: letras, números, . _ : # @ / -)"
    status = payload.get("status")
    if not isinstance(status, str) or status.strip().lower() not in AGENTS_STATUSES:
        return None, "status inválido (use %s)" % "|".join(AGENTS_STATUSES)
    title = payload.get("title")
    if title is None:
        title = task_id.strip()
    if not isinstance(title, str):
        return None, "title deve ser texto"
    title = " ".join(title.split())
    if not title:
        return None, "title não pode ser vazio"
    if len(title) > 200:
        return None, "title excede 200 chars"
    note = payload.get("note")
    if note is not None:
        if not isinstance(note, str):
            return None, "note deve ser texto"
        note = " ".join(note.split())
        if len(note) > 500:
            return None, "note excede 500 chars"
    progress = payload.get("progress")
    if progress is not None:
        if isinstance(progress, bool) or not isinstance(progress, (int, float)):
            return None, "progress deve ser número 0-100"
        try:
            pfloat = float(progress)
        except (TypeError, ValueError):
            return None, "progress deve ser número 0-100"
        if pfloat != pfloat or pfloat < 0 or pfloat > 100:  # NaN ou fora da faixa
            return None, "progress fora de 0-100"
        progress = int(round(pfloat))
    url = payload.get("url")
    if url is not None:
        if not isinstance(url, str):
            return None, "url deve ser texto"
        url = url.strip()
        if len(url) > 500:
            return None, "url excede 500 chars"
        if url and not (url.startswith("http://") or url.startswith("https://")):
            return None, "url deve começar com http:// ou https://"
    upd_raw = payload.get("updated_at")
    if upd_raw in (None, ""):
        upd = now or datetime.now(BRT)
    else:
        upd = _parse_iso(upd_raw)
        if upd is None:
            return None, "updated_at inválido (esperado ISO 8601)"
    ev = {"agent": agent.strip(), "task_id": task_id.strip(), "title": title,
          "status": status.strip().lower(),
          "updated_at": upd.isoformat(timespec="seconds")}
    if progress is not None:
        ev["progress"] = progress
    if note:
        ev["note"] = note
    if url:
        ev["url"] = url
    return ev, None


def _prune_agents(events, now_ts=None):
    """Descarta inválidos/expirados (> AGENTS_TTL), ordena por updated_at desc e limita o total."""
    now_ts = time.time() if now_ts is None else float(now_ts)
    keep = []
    for ev in events or []:
        if not isinstance(ev, dict):
            continue
        ts = _agent_ts(ev)
        if ts is None or (now_ts - ts) > AGENTS_TTL:
            continue
        keep.append(ev)
    keep.sort(key=lambda e: (_agent_ts(e) or 0), reverse=True)
    if len(keep) > AGENTS_MAX_ENTRIES:
        keep = keep[:AGENTS_MAX_ENTRIES]
    return keep


def _read_agents_raw():
    try:
        with open(AGENTS_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return []
    if isinstance(data, dict):
        evs = data.get("events")
    elif isinstance(data, list):
        evs = data
    else:
        evs = []
    return [e for e in (evs or []) if isinstance(e, dict)]


def read_agents(now_ts=None):
    """Eventos atuais dos agentes externos (já com prune), mais recentes primeiro."""
    fh = _agents_acquire()
    try:
        return _prune_agents(_read_agents_raw(), now_ts)
    finally:
        _agents_release(fh)


def _write_agents_atomic(events):
    parent = os.path.dirname(AGENTS_FILE)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = "%s.tmp.%d.%d" % (AGENTS_FILE, os.getpid(), threading.get_ident())
    payload = {"version": 1,
               "updated": datetime.now(BRT).isoformat(timespec="seconds"),
               "events": list(events or [])}
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, AGENTS_FILE)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def upsert_agent_event(payload, now=None):
    """Valida + upsert por (agent, task_id). Devolve (evento, None) ou (None, erro)."""
    ev, err = validate_agent_event(payload, now=now)
    if err:
        return None, err
    now_ts = time.time()
    ts = _agent_ts(ev)
    if ts is None or (now_ts - ts) > AGENTS_TTL:
        return None, "updated_at expirado (janela de %d s)" % AGENTS_TTL
    fh = _agents_acquire()
    try:
        events = _prune_agents(_read_agents_raw(), now_ts)
        key = (ev["agent"], ev["task_id"])
        kept = [e for e in events if (e.get("agent"), e.get("task_id")) != key]
        kept.append(ev)
        kept = _prune_agents(kept, now_ts)
        _write_agents_atomic(kept)
    finally:
        _agents_release(fh)
    return ev, None


# ───────────────────────── modo demo (PANEL_DEMO=1) ─────────────────────────

_DEMO_SCHEMA = """
CREATE TABLE tasks (
  id TEXT PRIMARY KEY, title TEXT NOT NULL, body TEXT, assignee TEXT,
  status TEXT NOT NULL, priority INTEGER DEFAULT 0, created_by TEXT,
  created_at INTEGER NOT NULL, started_at INTEGER, completed_at INTEGER,
  workspace_kind TEXT NOT NULL DEFAULT 'scratch', workspace_path TEXT,
  tenant TEXT, result TEXT, idempotency_key TEXT, max_runtime_seconds INTEGER,
  last_heartbeat_at INTEGER, current_run_id INTEGER, block_kind TEXT,
  block_recurrences INTEGER NOT NULL DEFAULT 0);
CREATE TABLE task_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, profile TEXT,
  status TEXT NOT NULL, worker_pid INTEGER, max_runtime_seconds INTEGER,
  last_heartbeat_at INTEGER, started_at INTEGER NOT NULL, ended_at INTEGER,
  outcome TEXT, summary TEXT, metadata TEXT, error TEXT);
CREATE TABLE task_comments (
  id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, author TEXT NOT NULL,
  body TEXT NOT NULL, created_at INTEGER NOT NULL);
CREATE TABLE task_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, run_id INTEGER,
  kind TEXT NOT NULL, payload TEXT, created_at INTEGER NOT NULL);
"""


def _demo_runtime_dir():
    return os.environ.get("PANEL_DEMO_DIR") or os.path.join(
        tempfile.gettempdir(), "agent-ops-panel-demo")


def _demo_row(row, now_ts):
    """Converte sufixos `*_ago_s` (segundos atrás) em timestamps epoch absolutos."""
    out = {}
    for k, v in (row or {}).items():
        if k.endswith("_ago_s"):
            try:
                out[k[: -len("_ago_s")]] = int(now_ts - float(v))
            except (TypeError, ValueError):
                continue
        else:
            out[k] = v
    return out


def demo_events(now_ts=None):
    """Eventos sintéticos de examples/demo/events.json com updated_at relativo a agora."""
    now_ts = time.time() if now_ts is None else float(now_ts)
    path = os.path.join(DEMO_DIR, "events.json")
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return []
    evs = data.get("events") if isinstance(data, dict) else data
    out = []
    for e in evs or []:
        if not isinstance(e, dict):
            continue
        row = dict(e)
        ago = row.pop("updated_ago_s", None)
        if ago is not None:
            try:
                row["updated_at"] = datetime.fromtimestamp(
                    now_ts - float(ago), BRT).isoformat(timespec="seconds")
            except (TypeError, ValueError, OverflowError):
                continue
        out.append(row)
    return out


def materialize_demo_kanban(runtime_dir=None, now_ts=None):
    """Cria um kanban.db sintético (sqlite) a partir de examples/demo/kanban.json."""
    runtime_dir = runtime_dir or _demo_runtime_dir()
    now_ts = time.time() if now_ts is None else float(now_ts)
    src = os.path.join(DEMO_DIR, "kanban.json")
    try:
        with open(src, encoding="utf-8") as fh:
            fixture = json.load(fh)
    except (OSError, ValueError):
        return None
    try:
        os.makedirs(runtime_dir, exist_ok=True)
        db_path = os.path.join(runtime_dir, "kanban.db")
        tmp = "%s.tmp.%d" % (db_path, os.getpid())
        if os.path.exists(tmp):
            os.remove(tmp)
        con = sqlite3.connect(tmp)
        try:
            con.executescript(_DEMO_SCHEMA)
            for table in ("tasks", "task_runs", "task_comments", "task_events"):
                for raw in fixture.get(table) or []:
                    if not isinstance(raw, dict):
                        continue
                    row = _demo_row(raw, now_ts)
                    cols = list(row.keys())
                    con.execute(
                        "INSERT INTO %s (%s) VALUES (%s)" % (
                            table, ", ".join(cols), ", ".join("?" * len(cols))),
                        [row[c] for c in cols])
            con.commit()
        finally:
            con.close()
        os.replace(tmp, db_path)
        return db_path
    except (OSError, sqlite3.Error) as exc:
        sys.stderr.write("[painel] demo: falha ao materializar kanban: %s\n" % exc)
        return None


def apply_demo_defaults():
    """PANEL_DEMO=1: usa SEMPRE os dados sintéticos de examples/demo/.

    Nada real do Hermes/Kanban é lido (os dados vão para um diretório de runtime),
    então o demo funciona em qualquer máquina, inclusive numa que já tem Hermes.
    Devolve a lista de fontes demo aplicadas ("state", "kanban", "agents").
    """
    global KANBAN_DB, PAINEL_STATE, AGENTS_FILE
    if not DEMO_MODE:
        return []
    applied = []
    runtime = _demo_runtime_dir()
    demo_state_src = os.path.join(DEMO_DIR, "state.json")
    demo_events_src = os.path.join(DEMO_DIR, "events.json")
    try:
        os.makedirs(runtime, exist_ok=True)
        if os.path.exists(demo_state_src):
            dst = os.path.join(runtime, "state.json")
            shutil.copyfile(demo_state_src, dst)
            PAINEL_STATE = dst
            applied.append("state")
    except OSError as exc:
        sys.stderr.write("[painel] demo: state não aplicado: %s\n" % exc)
    if os.path.exists(os.path.join(DEMO_DIR, "kanban.json")):
        db_path = materialize_demo_kanban(runtime)
        if db_path:
            KANBAN_DB = db_path
            applied.append("kanban")
    if os.path.exists(demo_events_src):
        try:
            dst = os.path.join(runtime, "external_agents.json")
            evs = [e for e in demo_events() if validate_agent_event(e)[1] is None]
            _write_agents_atomic_to(dst, evs)
            AGENTS_FILE = dst
            applied.append("agents")
        except OSError as exc:
            sys.stderr.write("[painel] demo: events não aplicados: %s\n" % exc)
    return applied


def _write_agents_atomic_to(path, events):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = "%s.tmp.%d" % (path, os.getpid())
    payload = {"version": 1,
               "updated": datetime.now(BRT).isoformat(timespec="seconds"),
               "events": list(events or [])}
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


# ───────────────────────── CLI (comment + unblock + create) ─────────────────────────

def cli_env():
    env = dict(os.environ)
    env["HERMES_HOME"] = HERMES_HOME
    env.pop("HERMES_DELEGATED_CHILD_CONTEXT", None)
    env.pop("HERMES_KANBAN_TASK", None)
    env["HERMES_KANBAN_DB"] = KANBAN_DB
    return env


def run_cli(*args):
    """Roda `hermes kanban ...`. Retorna (rc, saída concatenada)."""
    cwd = os.path.dirname(HERMES_HOME.rstrip("/")) or None
    try:
        proc = subprocess.run(
            [HERMES_BIN] + list(args),
            capture_output=True, text=True, timeout=CLI_TIMEOUT,
            env=cli_env(), cwd=cwd if cwd and os.path.isdir(cwd) else None,
        )
    except subprocess.TimeoutExpired:
        return 124, "timeout após %ss" % CLI_TIMEOUT
    except Exception as exc:  # noqa: BLE001
        return 127, "falha ao executar CLI: %s" % exc
    out = ((proc.stdout or "") + (proc.stderr or "")).strip()
    return proc.returncode, out


def approve_task(tid):
    """Comenta a aprovação (author=lead) e desbloqueia o card via CLI.

    Retorna (ok: bool, mensagem: str).
    """
    tid = (tid or "").strip()
    if not TASK_ID_RE.match(tid):
        return False, "id inválido"
    status = get_task_status(tid)
    if status is None:
        return False, "card %s não encontrado no kanban.db" % tid
    if status != "blocked":
        return False, "card %s não está blocked (status atual: %s)" % (tid, status)

    rc, out = run_cli("kanban", "comment", "--author", APPROVE_AUTHOR, tid, APPROVE_COMMENT)
    if rc != 0:
        return False, "comment falhou (rc=%s): %s" % (rc, _clean(out, 160))

    rc, out = run_cli("kanban", "unblock", tid)
    if rc != 0:
        return False, "unblock falhou (rc=%s): %s" % (rc, _clean(out, 160))

    after = get_task_status(tid)
    if after == "blocked" or after is None:
        return False, "unblock respondeu ok mas o card segue blocked"
    return True, "Card %s desbloqueado (agora: %s)" % (tid, after)


# ───────────────────────── painel-state.json (editorial) ─────────────────────────

_STATE_LOCK = threading.Lock()


def load_painel_state():
    """Devolve (data, raw_bytes). (None, b'') se ausente/inválido."""
    try:
        with open(PAINEL_STATE, "rb") as fh:
            raw = fh.read()
    except FileNotFoundError:
        return None, b""
    except OSError as exc:
        sys.stderr.write("[painel] painel-state.json ilegível: %s\n" % exc)
        return None, b""
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write("[painel] painel-state.json inválido: %s\n" % exc)
        return None, raw
    if not isinstance(data, dict) or not isinstance(data.get("projects"), list):
        return None, raw
    return data, raw


def save_painel_state(data):
    """Escrita atômica do painel-state.json (tmp + os.replace)."""
    data["updated"] = datetime.now(BRT).isoformat(timespec="seconds")
    tmp = "%s.tmp.%d" % (PAINEL_STATE, os.getpid())
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, PAINEL_STATE)


def find_reco(data, rid):
    for proj in data.get("projects") or []:
        if not isinstance(proj, dict):
            continue
        for reco in proj.get("recos") or []:
            if isinstance(reco, dict) and reco.get("id") == rid:
                return proj, reco
    return None


def _parse_card_id(out):
    try:
        i = out.find("{")
        j = out.rfind("}")
        if i >= 0 and j > i:
            payload = json.loads(out[i:j + 1])
            if isinstance(payload, dict) and payload.get("id"):
                return str(payload["id"])
    except Exception:  # noqa: BLE001
        pass
    m = re.search(r"\bt_[0-9a-f]{6,16}\b", out or "")
    return m.group(0) if m else None


def approve_reco(rid):
    """Cria card kanban no tenant do projeto e marca a reco como aprovada."""
    rid = (rid or "").strip()
    if not RECO_ID_RE.match(rid):
        return False, "id de recomendação inválido"
    with _STATE_LOCK:
        data, _raw = load_painel_state()
        if data is None:
            return False, "painel-state.json ausente ou inválido"
        found = find_reco(data, rid)
        if not found:
            return False, "recomendação %s não encontrada" % rid
        proj, reco = found
        state = _reco_state(reco)
        tid = str(reco.get("task_id") or "").strip()
        if state in ("approved", "done"):
            return False, "recomendação já aprovada (card %s)" % (reco.get("card_id") or tid or "?")
        if state == "in_dev":
            return False, "recomendação em dev (card %s) — aguarde concluir para aprovar" % (tid or "?")
        if state == "blocked":
            return False, "card da recomendação está blocked (%s)" % (tid or "?")
        if state == "awaiting_reapproval" and tid:
            # melhoria concluída: aprovar = aceitar o card done (sem criar outro)
            reco["state"] = "approved"
            reco["status"] = "aprovada"
            reco["card_id"] = tid
            reco["card_tenant"] = (reco.get("card_tenant") or reco.get("tenant")
                                   or proj.get("tenant") or proj.get("slug"))
            reco["approved_at"] = datetime.now(BRT).isoformat(timespec="seconds")
            save_painel_state(data)
            return True, "Melhoria aprovada (card %s)" % tid
        tenant = (reco.get("tenant") or proj.get("tenant") or proj.get("slug") or "").strip()
        if not tenant or not RECO_ID_RE.match(tenant):
            return False, "tenant inválido para a recomendação"
        texto = _clean(reco.get("texto") or rid, 400)
        title = _clean(texto, 140)
        body = (
            "Recomendação aprovada pelo usuário via painel.\n\n"
            "Projeto: %s (%s)\n"
            "Prioridade: %s\n"
            "Recomendação (%s): %s\n"
        ) % (proj.get("name") or proj.get("slug"), proj.get("slug"), reco.get("prioridade") or "media", rid, texto)
        if _is_promo_reco(reco):
            inc = reco_includes(proj, reco)
            if inc:
                body += (
                    "\nInclui (%d cards done que entram nesta promoção):\n  %s\n\n"
                    "Após o deploy em produção ser verificado com sucesso (smoke/e2e ok), "
                    "ARQUIVE os cards incluídos:\n  hermes kanban archive %s\n"
                    "Só arquive DEPOIS de confirmar o deploy prod. O painel também "
                    "arquiva automaticamente quando este card de promoção fica done.\n"
                ) % (len(inc), ", ".join(inc), " ".join(inc))
                reco["includes"] = inc
        prio = RECO_PRIORITY.get(str(reco.get("prioridade") or "media").lower(), 1)
        assignee = reco.get("assignee") or RECO_ASSIGNEE
        rc, out = run_cli(
            "kanban", "create", title,
            "--body", body,
            "--tenant", tenant,
            "--assignee", assignee,
            "--created-by", APPROVE_AUTHOR,
            "--priority", str(prio),
            "--idempotency-key", "painel-reco-%s" % rid,
            "--json",
        )
        card_id = _parse_card_id(out) if rc == 0 else None
        if rc != 0 or not card_id:
            return False, "kanban create falhou (rc=%s): %s" % (rc, _clean(out, 180))
        reco["status"] = "aprovada"
        reco["card_id"] = card_id
        reco["card_tenant"] = tenant
        reco["state"] = "approved"
        reco["approved_at"] = datetime.now(BRT).isoformat(timespec="seconds")
        save_painel_state(data)
        return True, "Card %s criado no tenant %s (%s)" % (card_id, tenant, proj.get("name") or proj.get("slug"))


def improve_reco(rid):
    """Pedido de MELHORAR: cria card dev (todo) e grava task_id na reco (state=in_dev).

    NÃO aprova a reco: o item sai de "aguardando você" e mostra EM DEV · t_xxx.
    Quando o card fica done, o item volta como PRONTO — aguardando sua aprovação.
    """
    rid = (rid or "").strip()
    if not RECO_ID_RE.match(rid):
        return False, "id de recomendação inválido"
    with _STATE_LOCK:
        data, _raw = load_painel_state()
        if data is None:
            return False, "painel-state.json ausente ou inválido"
        found = find_reco(data, rid)
        if not found:
            return False, "recomendação %s não encontrada" % rid
        proj, reco = found
        state = _reco_state(reco)
        if state == "in_dev":
            return False, "recomendação já está em dev (card %s)" % (reco.get("task_id") or "?")
        if state in ("approved", "done"):
            return False, "recomendação já aprovada — não dá para melhorar"
        tenant = (reco.get("tenant") or proj.get("tenant") or proj.get("slug") or "").strip()
        if not tenant or not RECO_ID_RE.match(tenant):
            return False, "tenant inválido para a recomendação"
        texto = _clean(reco.get("texto") or rid, 400)
        title = _clean("Melhorar: " + texto, 140)
        body = (
            "Pedido de MELHORIA do usuário via painel (recomendação %s ainda NÃO aprovada).\n\n"
            "Projeto: %s (%s)\n"
            "Prioridade: %s\n"
            "Recomendação (%s): %s\n"
            "URL de validação: %s\n\n"
            "Escopo: implementar a melhoria no ambiente dev, rodar testes e devolver com evidência.\n"
            "NÃO promover para produção sem aprovação explícita do usuário.\n"
            "Quando o card terminar (done), o item volta ao painel como "
            "'PRONTO — aguardando sua aprovação'."
        ) % (rid, proj.get("name") or proj.get("slug"), proj.get("slug"),
             reco.get("prioridade") or "media", rid, texto, reco.get("url") or "-")
        prio = RECO_PRIORITY.get(str(reco.get("prioridade") or "media").lower(), 1)
        assignee = reco.get("assignee") or RECO_ASSIGNEE
        rc, out = run_cli(
            "kanban", "create", title,
            "--body", body,
            "--tenant", tenant,
            "--assignee", assignee,
            "--created-by", APPROVE_AUTHOR,
            "--priority", str(prio),
            "--idempotency-key", "painel-improve-%s-%d" % (rid, int(time.time() * 1000)),
            "--json",
        )
        card_id = _parse_card_id(out) if rc == 0 else None
        if rc != 0 or not card_id:
            return False, "kanban create falhou (rc=%s): %s" % (rc, _clean(out, 180))
        reco["state"] = "in_dev"
        reco["task_id"] = card_id
        reco["status"] = "pendente"
        for k in ("card_id", "card_tenant", "approved_at", "deferred_at"):
            reco.pop(k, None)
        save_painel_state(data)
        return True, "Card de melhoria %s criado no tenant %s — em dev" % (card_id, tenant)


def _find_open_promote_card(slug):
    """Card aberto de promoção do projeto (dedupe): procura 'Promover <slug> dev → prod'."""
    pat = "%%Promover %s dev → prod%%" % slug
    try:
        con = db_connect()
        try:
            row = con.execute(
                "SELECT id, status FROM tasks WHERE status IN "
                "('todo','ready','running','blocked','triage','scheduled','review') "
                "AND title LIKE ? ORDER BY CASE status WHEN 'running' THEN 0 ELSE 1 END, "
                "created_at ASC LIMIT 1",
                (pat,),
            ).fetchone()
        finally:
            con.close()
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write("[painel] dedupe promo falhou: %s\n" % exc)
        return None
    if row and row[0]:
        return {"id": str(row[0]), "status": str(row[1] or "")}
    return None


def promote_project(slug):
    """Botão 'Promover (gerar release)': cria 1 card de release dev → prod no tenant do projeto.

    Só é chamado pelo POST /painel/promote (clique explícito do usuário; auth gate + Origin).
    Dedupe: se já existe card aberto 'Promover <slug> dev → prod', reaproveita e mostra o ID.
    """
    slug = (slug or "").strip()
    if not slug or not RECO_ID_RE.match(slug):
        return False, "projeto inválido"
    with _STATE_LOCK:
        data, _raw = load_painel_state()
        if data is None:
            return False, "painel-state.json ausente ou inválido"
        proj = None
        for p in data.get("projects") or []:
            if isinstance(p, dict) and str(p.get("slug") or "") == slug:
                proj = p
                break
        if proj is None:
            return False, "projeto %s não encontrado no painel" % slug
        existing = _find_open_promote_card(slug)
        if existing:
            return True, ("Card %s já está aberto para promover %s (status: %s) — reaproveitado"
                          % (existing["id"], slug, existing["status"] or "?"))
        info = prod_gap(slug, proj)
        if not info or int(info.get("ahead") or 0) <= 0:
            return False, "sem gap dev → prod para %s (nada a promover)" % slug
        tenant = (proj.get("tenant") or slug or "").strip()
        if not tenant or not RECO_ID_RE.match(tenant):
            return False, "tenant inválido para o projeto %s" % slug
        ahead = int(info.get("ahead") or 0)
        dev_v = info.get("dev") or "?"
        prod_v = info.get("prod") or "?"
        commits = "%d %s" % (ahead, "commit" if ahead == 1 else "commits")
        now = datetime.now(BRT)
        ts = now.isoformat(timespec="seconds")
        name = proj.get("name") or slug
        title = "[P1] Promover %s dev → prod (release)" % slug
        body = (
            "Release/promoção dev → prod AUTORIZADO pelo usuário via botão 'Promover (gerar release)' do painel.\n\n"
            "Projeto: %s (%s)\n"
            "Tenant: %s\n"
            "Gap dev → prod: %s à frente — dev %s (%s) · prod %s (%s)\n\n"
            "Porta: one-way — autorizado pelo usuário via botão Promover no painel em %s.\n\n"
            "Escopo (1 entrega: release):\n"
            "1) Abrir PR develop → main (nunca commitar direto em main) e mergear só com checks verdes.\n"
            "2) deploy/release em produção pelo pipeline do projeto e confirmar a versão em prod.\n"
            "3) smoke em prod (URL de produção + fluxo principal) e anexar evidência (comando/HTTP + saída real).\n"
            "4) Registrar no card/evidência: PR/SHA, versão em prod, URL testada e resultado do smoke.\n"
            "5) Guard obrigatório de produção: só reportar concluído com laudo/evidência do deploy+smoke.\n"
        ) % (name, slug, tenant, commits, dev_v, info.get("dev_ref") or "?", prod_v,
             info.get("prod_ref") or "?", ts)
        rc, out = run_cli(
            "kanban", "create", title,
            "--body", body,
            "--tenant", tenant,
            "--assignee", RECO_ASSIGNEE,
            "--created-by", APPROVE_AUTHOR,
            "--priority", str(RECO_PRIORITY["alta"]),
            "--max-runtime", "5400",
            "--idempotency-key", "painel-promote-%s-%d" % (slug, int(time.time() * 1000)),
            "--json",
        )
        card_id = _parse_card_id(out) if rc == 0 else None
        if rc != 0 or not card_id:
            return False, "kanban create falhou (rc=%s): %s" % (rc, _clean(out, 180))
        run_cli("kanban", "comment", "--author", APPROVE_AUTHOR, card_id,
                "🚀 Promovido pelo usuário via botão Promover (gerar release) no painel em %s "
                "(dev %s → prod %s, %s à frente). Porta one-way autorizada." % (ts, dev_v, prod_v, commits))
        promos = data.get("promotions")
        if not isinstance(promos, dict):
            promos = {}
        promos[slug] = {
            "card_id": card_id, "tenant": tenant, "ts": ts,
            "ahead": ahead, "dev": dev_v, "prod": prod_v,
            "dev_ref": info.get("dev_ref") or "", "prod_ref": info.get("prod_ref") or "",
        }
        data["promotions"] = promos
        save_painel_state(data)
        return True, "Card %s criado no tenant %s — Promover %s dev → prod (release)" % (
            card_id, tenant, slug)


def _clean_refine_text(text):
    """Normaliza o texto do pedido de refinamento (preserva quebras de linha)."""
    s = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    s = "".join(ch for ch in s if ch == "\n" or ch == "\t" or ord(ch) >= 32)
    lines = [" ".join(ln.split()) for ln in s.split("\n")]
    while lines and not lines[0]:
        lines.pop(0)
    while lines and not lines[-1]:
        lines.pop()
    s = "\n".join(ln for ln in lines if ln)
    if len(s) > REFINE_MAX:
        s = s[: REFINE_MAX - 1].rstrip() + "…"
    return s


def append_queue(entry):
    """Appenda uma linha JSON na fila de refinos (lock exclusivo, fsync)."""
    d = os.path.dirname(PAINEL_QUEUE)
    if d:
        try:
            os.makedirs(d, exist_ok=True)
        except OSError:
            pass
    line = json.dumps(entry, ensure_ascii=False) + "\n"
    with open(PAINEL_QUEUE, "a", encoding="utf-8") as fh:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        except OSError:
            pass
        try:
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())
        finally:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass


def refine_reco(rid, text):
    """Pedido de REFINAR: grava {ts,id,title,text,tenant} na fila local.

    Quem cria o card é o cron do lead (painel-refine-requests): ele lê a fila,
    cria o card do dev com o texto do usuário, grava task_id/state=in_dev na
    reco e drena a linha.
    """
    rid = (rid or "").strip()
    if not RECO_ID_RE.match(rid):
        return False, "id de recomendação inválido"
    texto = _clean_refine_text(text)
    if not texto:
        return False, "escreva o refinamento antes de enviar"
    with _STATE_LOCK:
        data, _raw = load_painel_state()
        if data is None:
            return False, "painel-state.json ausente ou inválido"
        found = find_reco(data, rid)
        if not found:
            return False, "recomendação %s não encontrada" % rid
        proj, reco = found
        state = _reco_state(reco)
        if state in ("approved", "done"):
            return False, "recomendação já aprovada — não dá para refinar"
        if state in ("in_dev", "blocked"):
            return False, "recomendação em dev (card %s) — aguarde concluir para refinar" % (
                reco.get("task_id") or "?")
        tenant = (reco.get("tenant") or proj.get("tenant") or proj.get("slug") or "").strip()
        title = _clean(reco.get("texto") or rid, 140)
        short = str(reco.get("short") or "").strip() or rid
        entry = {
            "ts": datetime.now(BRT).isoformat(timespec="seconds"),
            "id": rid,
            "title": title,
            "text": texto,
            "tenant": tenant,
        }
        try:
            append_queue(entry)
        except OSError as exc:
            return False, "falha ao gravar a fila de refino: %s" % _clean(exc, 120)
        return True, "Refino enviado ✓ (%s) — o lead vai criar o card do dev em instantes" % short


def defer_reco(rid, action="adiar"):
    """Adia (status=adiada) ou reabre (status=pendente) uma recomendação."""
    rid = (rid or "").strip()
    if not RECO_ID_RE.match(rid):
        return False, "id de recomendação inválido"
    with _STATE_LOCK:
        data, _raw = load_painel_state()
        if data is None:
            return False, "painel-state.json ausente ou inválido"
        found = find_reco(data, rid)
        if not found:
            return False, "recomendação %s não encontrada" % rid
        _proj, reco = found
        state = _reco_state(reco)
        if state in ("approved", "done"):
            return False, "recomendação já aprovada — não dá para adiar"
        if state == "in_dev":
            return False, "recomendação em dev (card %s) — não dá para adiar" % (reco.get("task_id") or "?")
        if action == "reabrir":
            reco["status"] = "pendente"
            reco.pop("deferred_at", None)
            save_painel_state(data)
            return True, "Recomendação %s reaberta" % rid
        reco["status"] = "adiada"
        reco["deferred_at"] = datetime.now(BRT).isoformat(timespec="seconds")
        save_painel_state(data)
        return True, "Recomendação %s adiada" % rid


# ───────────────────────── Adiar (snooze) cards blocked ─────────────────────────
#
# "Adiar" tira o card blocked da lista "aguardando você" sem mexer no kanban
# (o card continua blocked). O estado fica em painel-state.json:
#   "snoozed": {"t_xxx": {"until": "2026-12-22T07:00:00-03:00", "set_at": "...", "title": "..."}}
# e some da lista enquanto until > agora. O cron `painel-snooze-wake` (diário
# 07:00 America/Sao_Paulo, --no-agent) roda painel-snooze-wake.py para limpar
# os vencidos e anunciar "voltou". O render também ignora vencidos (até sem cron).
# "voltar agora" (POST /painel/unsnooze-blocked) remove o snooze na hora.

def _parse_iso(value):
    """ISO 8601 -> datetime aware (BRT se naive); None se inválido/ausente."""
    s = str(value or "").strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=BRT)
    return dt.astimezone(BRT)


def next_snooze_until(now=None):
    """Próximo HH:MM BRT (07:00 por padrão) estritamente depois de agora."""
    now = now or datetime.now(BRT)
    target = now.replace(hour=SNOOZE_HOUR, minute=SNOOZE_MINUTE, second=0, microsecond=0)
    if target <= now:
        target = target + timedelta(days=1)
    return target


def active_snoozes(data, now=None):
    """{tid: {"until": datetime, "until_iso": str, "title": str}} dos adiados ainda válidos."""
    now = now or datetime.now(BRT)
    out = {}
    sn = (data or {}).get("snoozed") if isinstance(data, dict) else None
    if not isinstance(sn, dict):
        return out
    for tid, ent in sn.items():
        if not isinstance(ent, dict):
            continue
        until = _parse_iso(ent.get("until"))
        if until is not None and until > now:
            out[str(tid)] = {
                "until": until,
                "until_iso": str(ent.get("until") or ""),
                "title": str(ent.get("title") or ""),
            }
    return out


def snooze_blocked(tid):
    """Adia o card blocked até o próximo HH:MM BRT (07:00). Não toca no kanban."""
    tid = (tid or "").strip()
    if not TASK_ID_RE.match(tid):
        return False, "id inválido"
    info = _blocked_card_info(tid)
    if not info:
        return False, "card %s não encontrado no kanban.db" % tid
    if info.get("status") != "blocked":
        return False, "card %s não está blocked (status atual: %s)" % (tid, info.get("status"))
    with _STATE_LOCK:
        data, _raw = load_painel_state()
        if data is None:
            return False, "painel-state.json ausente ou inválido"
        now = datetime.now(BRT)
        until = next_snooze_until(now)
        sn = data.get("snoozed")
        if not isinstance(sn, dict):
            sn = {}
        # poda vencidos antes de gravar (não acumula lixo)
        sn = {k: v for k, v in sn.items()
              if isinstance(v, dict) and (_parse_iso(v.get("until")) or now) > now}
        sn[tid] = {
            "until": until.isoformat(timespec="seconds"),
            "set_at": now.isoformat(timespec="seconds"),
            "title": info.get("title") or "",
            "tenant": info.get("tenant") or "",
        }
        data["snoozed"] = sn
        save_painel_state(data)
    return True, "Card %s adiado — some da lista e volta %s às %02d:%02d (BRT)" % (
        tid, until.strftime("%d/%m"), SNOOZE_HOUR, SNOOZE_MINUTE)


def unsnooze_blocked(tid):
    """Voltar agora: remove o snooze e o card volta para 'aguardando você'."""
    tid = (tid or "").strip()
    if not TASK_ID_RE.match(tid):
        return False, "id inválido"
    with _STATE_LOCK:
        data, _raw = load_painel_state()
        if data is None:
            return False, "painel-state.json ausente ou inválido"
        sn = data.get("snoozed")
        if not isinstance(sn, dict) or tid not in sn:
            return False, "card %s não está adiado" % tid
        sn.pop(tid, None)
        if sn:
            data["snoozed"] = sn
        else:
            data.pop("snoozed", None)
        save_painel_state(data)
    return True, "Card %s voltou para aguardando você" % tid


# ───────────────────────── Refinar card blocked ─────────────────────────
#
# "Refinar" num card blocked (ex. deploy prod) cria um card dev no tenant do
# card com o pedido do usuário (mesmo padrão do improve_reco: `hermes kanban
# create` síncrono + idempotency-key) e registra o vínculo em painel-state.json:
#   "blocked_refines": {"t_xxx": {"task_id": "t_yyy", "tenant": ..., "ts": ..., "text": ...}}
# O card blocked original permanece blocked (não sobe prod sem aprovação); o
# painel mostra "✏️ refino em dev → t_yyy" enquanto o card dev estiver aberto.

def _blocked_card_info(tid):
    """Lê o card no kanban.db (somente leitura): id, tenant, title, status, assignee, reason."""
    tid = (tid or "").strip()
    if not tid:
        return None
    try:
        con = db_connect()
    except Exception:  # noqa: BLE001
        return None
    try:
        row = con.execute(
            "SELECT id, COALESCE(tenant, '-'), COALESCE(assignee, '-'), title, status, "
            "COALESCE(block_kind, '-') FROM tasks WHERE id = ?", (tid,)
        ).fetchone()
        if not row:
            return None
        crow = con.execute(
            "SELECT author, body FROM task_comments WHERE task_id = ? ORDER BY id DESC LIMIT 1",
            (tid,),
        ).fetchone()
        author, body = (crow[0], crow[1]) if crow else ("", "")
        body = re.sub(r"^\s*(BLOCKED|UNBLOCK)\s*:\s*", "", str(body or ""))
        return {
            "id": row[0], "tenant": row[1], "assignee": row[2], "title": row[3] or "",
            "status": row[4], "kind": row[5],
            "reason": _clean(body), "reason_author": author or "",
        }
    except Exception:  # noqa: BLE001
        return None
    finally:
        try:
            con.close()
        except Exception:  # noqa: BLE001
            pass


_REFINE_OPEN_STATUSES = ("todo", "ready", "triage", "running", "scheduled", "review")
_REFINE_CLOSED_STATUSES = ("done", "archived", "cancelled", "canceled", "failed")


def open_blocked_refines(data):
    """{tid: task_id} dos refinos com card dev ainda aberto (não done/archived)."""
    out = {}
    refs = (data or {}).get("blocked_refines") if isinstance(data, dict) else None
    if not isinstance(refs, dict):
        return out
    for tid, ent in refs.items():
        if not isinstance(ent, dict):
            continue
        card_id = str(ent.get("task_id") or "").strip()
        if not card_id:
            continue
        status = get_task_status(card_id)
        if status in _REFINE_OPEN_STATUSES:
            out[str(tid)] = card_id
    return out


def refine_blocked(tid, text):
    """Pedido de REFINAR num card blocked (deploy prod etc.).

    Cria síncrono um card dev (`Refinar: t_xxx — <1ª linha>`) no tenant do card
    blocked com o pedido do usuário, e grava o vínculo em blocked_refines.
    O card blocked original continua blocked até a correção e aprovação.
    """
    tid = (tid or "").strip()
    if not TASK_ID_RE.match(tid):
        return False, "id inválido"
    texto = _clean_refine_text(text)
    if not texto:
        return False, "escreva o refinamento antes de enviar"
    info = _blocked_card_info(tid)
    if not info:
        return False, "card %s não encontrado no kanban.db" % tid
    if info.get("status") != "blocked":
        return False, "card %s não está blocked (status atual: %s)" % (tid, info.get("status"))
    tenant = str(info.get("tenant") or "").strip()
    if not tenant or tenant == "-" or not RECO_ID_RE.match(tenant):
        return False, "tenant inválido para o card %s" % tid
    first = texto.splitlines()[0]
    title = _clean("Refinar: %s — %s" % (tid, first), 140)
    body = (
        "Pedido de REFINO do usuário via painel sobre um card BLOCKED.\n\n"
        "Card blocked: %s — %s\n"
        "Tenant: %s · assignee: %s · motivo: %s\n\n"
        "Pedido do usuário:\n%s\n\n"
        "Escopo: implementar a correção/ajuste no ambiente dev, rodar testes e devolver com evidência.\n"
        "NÃO desbloquear o card original %s e NÃO promover/subir para produção sem aprovação explícita do usuário.\n"
        "Quando este card terminar (done), o card blocked %s fica pronto para reavaliação no painel."
    ) % (tid, _clean(info.get("title") or "", 200), tenant, info.get("assignee") or "-",
         _clean(info.get("reason") or "(sem motivo)", 240), texto, tid, tid)
    with _STATE_LOCK:
        data, _raw = load_painel_state()
        if data is None:
            return False, "painel-state.json ausente ou inválido"
        refs = data.get("blocked_refines")
        if not isinstance(refs, dict):
            refs = {}
        prev = refs.get(tid)
        if isinstance(prev, dict) and prev.get("task_id"):
            pstatus = get_task_status(str(prev["task_id"]))
            if pstatus in _REFINE_OPEN_STATUSES:
                return False, "já existe card de refino em aberto (%s) para %s — aguarde concluir" % (
                    prev["task_id"], tid)
        rc, out = run_cli(
            "kanban", "create", title,
            "--body", body,
            "--tenant", tenant,
            "--assignee", RECO_ASSIGNEE,
            "--created-by", APPROVE_AUTHOR,
            "--priority", "2",
            "--idempotency-key", "painel-refine-blocked-%s-%d" % (tid, int(time.time() * 1000)),
            "--json",
        )
        card_id = _parse_card_id(out) if rc == 0 else None
        if rc != 0 or not card_id:
            return False, "kanban create falhou (rc=%s): %s" % (rc, _clean(out, 180))
        refs[tid] = {
            "task_id": card_id,
            "tenant": tenant,
            "ts": datetime.now(BRT).isoformat(timespec="seconds"),
            "text": texto,
            "title": title,
        }
        data["blocked_refines"] = refs
        save_painel_state(data)
    return True, "Refino do card %s criado em dev: %s (tenant %s) — o card blocked segue blocked" % (
        tid, card_id, tenant)


# ───────────────────────── cache TTL (stale-while-revalidate) ─────────────────────────

_CACHE = {}
_CACHE_LOCK = threading.Lock()
_CACHE_INFLIGHT = set()


def cached(key, ttl, fn):
    if CACHE_DISABLED:
        return fn()
    now = time.time()
    with _CACHE_LOCK:
        ent = _CACHE.get(key)
    if ent and now - ent[0] < ttl:
        return ent[1]
    if ent:
        _refresh_async(key, fn)
        return ent[1]
    val = fn()
    with _CACHE_LOCK:
        _CACHE[key] = (time.time(), val)
    return val


def _refresh_async(key, fn):
    with _CACHE_LOCK:
        if key in _CACHE_INFLIGHT:
            return
        _CACHE_INFLIGHT.add(key)

    def run():
        try:
            val = fn()
            with _CACHE_LOCK:
                _CACHE[key] = (time.time(), val)
        except Exception:  # noqa: BLE001
            pass
        finally:
            with _CACHE_LOCK:
                _CACHE_INFLIGHT.discard(key)

    threading.Thread(target=run, daemon=True, name="cache-%s" % key).start()


def clear_caches():
    with _CACHE_LOCK:
        _CACHE.clear()


# ───────────────────────── quota OpenCode Go ─────────────────────────

def _read_env_value(name):
    """Lê uma chave do ~/.hermes/.env (sem logar o valor)."""
    try:
        with open(ENV_FILE, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                if k.strip() == name:
                    return v.strip().strip('"').strip("'") or None
    except OSError:
        pass
    return os.environ.get(name) or None


def fetch_quota():
    """GET https://opencode.ai/zen/go/v1/usage com Bearer da chave do .env."""
    out = {"ok": False, "error": None, "rolling": None, "weekly": None, "monthly": None}
    key = _read_env_value("OPENCODE_GO_API_KEY")
    if not key:
        out["error"] = "sem chave"
        return out
    parsed = urllib.parse.urlparse(USAGE_URL)
    conn = None
    try:
        if parsed.scheme == "https":
            conn = http.client.HTTPSConnection(parsed.hostname, parsed.port or 443, timeout=QUOTA_TIMEOUT)
        else:
            conn = http.client.HTTPConnection(parsed.hostname, parsed.port or 80, timeout=QUOTA_TIMEOUT)
        conn.request("GET", parsed.path or "/", headers={
            "Authorization": "Bearer " + key,
            "Accept": "application/json",
            "User-Agent": "painel/2.0",
        })
        resp = conn.getresponse()
        body = resp.read(65536)
        if resp.status != 200:
            out["error"] = "HTTP %s" % resp.status
            return out
        data = json.loads(body.decode("utf-8", "replace"))
        usage = data.get("usage") or {}
        for k in ("rolling", "weekly", "monthly"):
            u = usage.get(k) or {}
            out[k] = {
                "status": u.get("status"),
                "percent": u.get("percent"),
                "resetsAt": u.get("resetsAt"),
            }
        out["ok"] = True
    except Exception as exc:  # noqa: BLE001
        out["error"] = _clean(str(exc), 80) or "erro"
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
    return out


# ───────────────────────── hardware EC2 ─────────────────────────

HW = {"sample": None, "ts": 0.0, "lock": threading.Lock()}
HW_WARN = {"cpu": 90, "mem": 90, "mem_avail_mb": 200, "swap": 50, "swap_free_mb": 512,
           "disk": 90, "disk_free_gb": 1.0, "load": 2.0}


def _proc_stat():
    with open("/proc/stat", "r") as fh:
        parts = fh.readline().split()
    vals = [int(x) for x in parts[1:]]
    total = sum(vals[:8])
    idle = vals[3]
    return total, idle


def _meminfo():
    info = {}
    try:
        with open("/proc/meminfo", "r") as fh:
            for line in fh:
                k, _, rest = line.partition(":")
                parts = rest.split()
                if parts:
                    info[k] = int(parts[0])
    except OSError:
        pass
    return info


def _fmt_uptime(seconds):
    try:
        s = int(seconds)
    except Exception:  # noqa: BLE001
        return "—"
    d, rem = divmod(s, 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    if d:
        return "%dd %dh %dm" % (d, h, m)
    if h:
        return "%dh %dm" % (h, m)
    return "%dm" % m


def _hw_levels(cpu, mem_pct, mem_avail_mb, swap_pct, swap_free_mb, disk_pct, disk_free_gb, load_per_core):
    lv = {}
    lv["cpu"] = "crit" if cpu >= 95 else ("warn" if cpu >= HW_WARN["cpu"] else "ok")
    lv["mem"] = ("crit" if (mem_pct >= 95 or mem_avail_mb < HW_WARN["mem_avail_mb"])
                 else ("warn" if mem_pct >= HW_WARN["mem"] else "ok"))
    lv["swap"] = ("crit" if swap_free_mb < HW_WARN["swap_free_mb"]
                  else ("warn" if swap_pct >= HW_WARN["swap"] else "ok"))
    lv["disk"] = ("crit" if disk_free_gb < HW_WARN["disk_free_gb"]
                  else ("warn" if disk_pct >= HW_WARN["disk"] else "ok"))
    lv["load"] = "warn" if load_per_core >= HW_WARN["load"] else "ok"
    return lv


def sample_hardware(interval=5.0):
    """Métricas no mesmo espírito do hardware_status.sh (CPU média de N s)."""
    t1, i1 = _proc_stat()
    time.sleep(interval)
    t2, i2 = _proc_stat()
    dt, di = t2 - t1, i2 - i1
    cpu = int(round((dt - di) * 100.0 / dt)) if dt > 0 else 0

    mem = _meminfo()
    mem_total_kb = mem.get("MemTotal", 0) or 0
    mem_avail_kb = mem.get("MemAvailable", 0) or 0
    mem_total_mb = mem_total_kb // 1024
    mem_avail_mb = mem_avail_kb // 1024
    mem_used_mb = max(mem_total_mb - mem_avail_mb, 0)
    mem_pct = int(round((mem_total_kb - mem_avail_kb) * 100.0 / mem_total_kb)) if mem_total_kb else 0

    swap_total_kb = mem.get("SwapTotal", 0) or 0
    swap_free_kb = mem.get("SwapFree", 0) or 0
    swap_total_mb = swap_total_kb // 1024
    swap_free_mb = swap_free_kb // 1024
    swap_pct = int(round((swap_total_kb - swap_free_kb) * 100.0 / swap_total_kb)) if swap_total_kb else 0

    try:
        du = shutil.disk_usage("/")
        disk_pct = int(round(du.used * 100.0 / du.total)) if du.total else 0
        disk_free_gb = du.free / (1024.0 ** 3)
        disk_total_gb = du.total / (1024.0 ** 3)
    except OSError:
        disk_pct, disk_free_gb, disk_total_gb = 0, 0.0, 0.0

    try:
        with open("/proc/loadavg", "r") as fh:
            la = fh.read().split()
        load1, load5, load15 = float(la[0]), float(la[1]), float(la[2])
    except Exception:  # noqa: BLE001
        load1 = load5 = load15 = 0.0
    ncpu = os.cpu_count() or 1
    load_per_core = round(load1 / ncpu, 2)

    uptime_s = 0
    try:
        with open("/proc/uptime", "r") as fh:
            uptime_s = float(fh.read().split()[0])
    except Exception:  # noqa: BLE001
        pass

    return {
        "cpu": cpu, "cpu_cores": ncpu,
        "load1": load1, "load5": load5, "load15": load15, "load_per_core": load_per_core,
        "mem_total_mb": mem_total_mb, "mem_used_mb": mem_used_mb, "mem_avail_mb": mem_avail_mb,
        "mem_pct": mem_pct,
        "swap_total_mb": swap_total_mb, "swap_free_mb": swap_free_mb, "swap_pct": swap_pct,
        "disk_pct": disk_pct, "disk_free_gb": round(disk_free_gb, 1), "disk_total_gb": round(disk_total_gb, 1),
        "uptime_s": uptime_s, "uptime": _fmt_uptime(uptime_s),
        "levels": _hw_levels(cpu, mem_pct, mem_avail_mb, swap_pct, swap_free_mb,
                             disk_pct, disk_free_gb, load_per_core),
        "ts": time.time(),
    }


def start_hw_sampler():
    """Thread: primeira amostra rápida (0.5s), depois ciclo de 5s."""
    def loop():
        first = True
        while True:
            try:
                s = sample_hardware(0.5 if first else 5.0)
                with HW["lock"]:
                    HW["sample"] = s
                    HW["ts"] = time.time()
                first = False
            except Exception as exc:  # noqa: BLE001
                sys.stderr.write("[painel] hw sample falhou: %s\n" % exc)
                time.sleep(2)

    threading.Thread(target=loop, daemon=True, name="hw-sampler").start()


def read_hardware():
    """Última amostra; se o sampler ainda não rodou, mede 0.2s na hora."""
    with HW["lock"]:
        s = HW["sample"]
    if s is not None:
        return s
    try:
        return sample_hardware(0.2)
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write("[painel] hw fallback falhou: %s\n" % exc)
        return None


# ───────────────────────── saúde (HTTP checks) ─────────────────────────

def check_one(url, timeout=None):
    timeout = HEALTH_TIMEOUT if timeout is None else timeout
    parsed = urllib.parse.urlparse(url)
    t0 = time.time()
    conn = None
    res = {"ok": False, "code": 0, "ms": 0, "error": None}
    try:
        if parsed.scheme == "https":
            conn = http.client.HTTPSConnection(parsed.hostname, parsed.port or 443, timeout=timeout)
        else:
            conn = http.client.HTTPConnection(parsed.hostname, parsed.port or 80, timeout=timeout)
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        conn.request("GET", path, headers={"User-Agent": "painel-health/2.0", "Accept": "*/*"})
        resp = conn.getresponse()
        resp.read(2048)
        res["code"] = resp.status
        res["ok"] = 200 <= resp.status < 400
    except Exception as exc:  # noqa: BLE001
        res["error"] = _clean(exc, 80) or "erro"
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
    res["ms"] = int((time.time() - t0) * 1000)
    return res


def fetch_health():
    targets = list(HEALTH_TARGETS)
    results = [None] * len(targets)
    if not targets:
        return []
    with ThreadPoolExecutor(max_workers=min(len(targets), 8)) as ex:
        futs = [ex.submit(check_one, t[2]) for t in targets]
        for i, fut in enumerate(futs):
            try:
                r = fut.result(timeout=HEALTH_TIMEOUT + 2)
            except Exception as exc:  # noqa: BLE001
                r = {"ok": False, "code": 0, "ms": 0, "error": _clean(exc, 80) or "timeout"}
            key, label, url = targets[i]
            results[i] = {"key": key, "label": label, "url": url,
                          "ok": r["ok"], "code": r["code"], "ms": r["ms"], "error": r.get("error")}
    return results


# ───────────────────────── helpers de render ─────────────────────────

def reco_includes(proj, reco):
    """Cards done que entram na promoção: `reco['includes']` (manual/snapshot)
    se existir; senão derivado do kanban.db para o projeto."""
    if not _is_promo_reco(reco):
        return []
    manual = reco.get("includes")
    if isinstance(manual, list):
        out = []
        for x in manual:
            tid = str(x or "").strip()
            if TASK_ID_RE.match(tid) and tid not in out:
                out.append(tid)
        return out
    exclude = [reco.get("card_id"), reco.get("task_id")]
    return project_done_ids(proj, exclude=exclude)
def sync_done_promotions():
    """Quando o card de uma promoção aprovada fica done (deploy prod ok),
    arquiva os cards incluídos e marca a reco como concluída no JSON.

    Retorna (data, changed). Nunca levanta exceção.
    """
    try:
        with _STATE_LOCK:
            data, _raw = load_painel_state()
            if data is None:
                return None, False
            changed = False
            for proj in data.get("projects") or []:
                if not isinstance(proj, dict):
                    continue
                for reco in proj.get("recos") or []:
                    if not isinstance(reco, dict) or not _is_promo_reco(reco):
                        continue
                    rstate = _reco_state(reco)
                    if rstate == "done" or rstate != "approved":
                        continue
                    card_id = str(reco.get("card_id") or "").strip()
                    if not card_id or get_task_status(card_id) != "done":
                        continue
                    includes = reco_includes(proj, reco)
                    todo = [i for i in includes if i != card_id and get_task_status(i) == "done"]
                    if todo:
                        ok, msg = archive_cards(todo)
                        if not ok:
                            if reco.get("archive_error") != msg:
                                reco["archive_error"] = msg
                                changed = True
                            continue
                    reco["state"] = "done"
                    reco["status"] = "concluida"
                    reco["archived_at"] = datetime.now(BRT).isoformat(timespec="seconds")
                    reco["archived_ids"] = todo
                    reco.pop("archive_error", None)
                    changed = True
            if changed:
                save_painel_state(data)
            return data, changed
    except Exception:  # noqa: BLE001
        return None, False
def _reco_refines(rid):
    """Pedidos de refino já enviados para esta reco (fila local PAINEL_QUEUE)."""
    out = []
    rid = str(rid or "")
    if not rid:
        return out
    try:
        with open(PAINEL_QUEUE, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    ent = json.loads(line)
                except Exception:  # noqa: BLE001
                    continue
                if isinstance(ent, dict) and str(ent.get("id") or "") == rid:
                    txt = _clean(ent.get("text") or "", 220)
                    if txt:
                        out.append((str(ent.get("ts") or ""), txt))
    except OSError:
        pass
    return out[-3:]
def _changelog_for(proj, reco, state=None):
    """O que mudou neste item: lista de (tipo, texto).

    Fontes: changelog/entregue explícitos da reco, cards done incluídos na
    promoção (reco_includes), card do kanban (status/título/result/comentários),
    refinos pedidos na fila local e entregue do projeto relacionado.
    """
    items = []
    for key, label in (("changelog", "changelog"), ("entregue", "entregue")):
        for it in reco.get(key) or []:
            if isinstance(it, dict):
                txt = it.get("text") or it.get("texto") or it.get("label") or ""
            else:
                txt = it
            txt = _clean(txt, 240)
            if txt:
                items.append((label, txt))
    inc = reco_includes(proj, reco)
    if inc:
        shown = ", ".join(inc[:12]) + (" …" if len(inc) > 12 else "")
        items.append(("inclui", "%d card(s) done: %s" % (len(inc), shown)))
    tid = str(reco.get("task_id") or reco.get("card_id") or "").strip()
    card = _card_changelog(tid) if tid else None
    if card:
        items.append(("card", "%s · %s — %s" % (card["id"], card["status"] or "?",
                                                _clean(card["title"], 140))))
        if card["result"]:
            items.append(("resultado", card["result"]))
        for author, body in card["comments"]:
            items.append(("comentário", "%s: %s" % (author, body)))
    for _ts, txt in _reco_refines(str(reco.get("id") or "")):
        items.append(("refino pedido", txt))
    for it in _related_entregue(proj, reco):
        items.append(("entregue", it))
    return items
def _includes_html(proj, reco, cls="att-includes"):
    """Lista 'Inclui (N done): t_xxx · t_yyy' com badges copiáveis (promoção)."""
    if not _is_promo_reco(reco):
        return ""
    inc = reco_includes(proj, reco)
    if not inc:
        return ""
    badges = []
    for tid in inc:
        badges.append(
            '<span class="idbadge incl mono copyable" role="button" tabindex="0" '
            'data-copy="%s" title="card done incluído na promoção · clique para copiar">%s</span>'
            % (_esc(tid), _esc(tid)))
    body = ' <span class="sep-dot">·</span> '.join(badges)
    label = '<span class="incl-label">Inclui (%d done):</span>' % len(inc)
    if len(inc) > 3:
        return ('<details class="incl-box"><summary>%s <span class="dim">%d cards</span></summary>'
                '<span class="%s">%s</span></details>' % (label, len(inc), _esc(cls), body))
    return '<span class="%s">%s %s</span>' % (_esc(cls), label, body)
def read_subagents(now_ts=None):
    """Subagents de delegate_task vivos (fora do kanban): manifest + transcript fresco.

    Só entram os que têm status 'running' e log com atividade recente (SUBAGENT_TTL).
    Sem % inventado: elapsed + 'ativo há' do transcript (sem barra/linha extra).
    """
    out = []
    now_ts = time.time() if now_ts is None else now_ts
    try:
        names = sorted(os.listdir(DELEG_LIVE))
    except OSError:
        return out
    for name in names:
        d = os.path.join(DELEG_LIVE, name)
        try:
            with open(os.path.join(d, "manifest.json"), encoding="utf-8") as fh:
                man = json.load(fh)
        except (OSError, ValueError):
            continue
        started = None
        try:
            started = time.mktime(time.strptime(str(man.get("started") or ""), "%Y-%m-%d %H:%M:%S"))
        except (ValueError, OverflowError):
            started = None
        for t in man.get("tasks") or []:
            if not isinstance(t, dict) or t.get("status") != "running":
                continue
            log = t.get("log") or os.path.join(d, "task-%s.log" % t.get("index", 0))
            try:
                mtime = os.path.getmtime(log)
            except OSError:
                continue
            if now_ts - mtime > SUBAGENT_TTL:
                continue  # log parado: delegação antiga/órfã, não é "acontecendo agora"
            started_t, last, tool = _parse_deleg_log(log, started)
            goal = str(t.get("goal") or "")
            title = _brief_title(goal)
            out.append({
                "id": "%s#%s" % (name, t.get("index", 0)),
                "delegation": name, "index": t.get("index", 0),
                "title": title or "subagent", "started_at": started_t,
                "last_activity_at": mtime, "last": last, "tool": tool,
                "profile": man.get("model") or "",
            })
    return out
def _steps_from_kanban(tid, now_ts):
    now_ts = float(now_ts)
    con = _ro_connect(KANBAN_DB)
    if con is None:
        return {"ok": False, "id": tid, "error": "kanban.db ilegível"}
    try:
        row = con.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
        if row is None:
            return {"ok": False, "id": tid, "error": "card não encontrado"}
        task = dict(row)
        events = [dict(r) for r in con.execute(
            "SELECT kind, payload, created_at FROM task_events WHERE task_id=? ORDER BY id", (tid,))]
        comments = [dict(r) for r in con.execute(
            "SELECT author, body, created_at FROM task_comments WHERE task_id=? ORDER BY id", (tid,))]
        rid = task.get("current_run_id")
        if rid:
            rrow = con.execute("SELECT * FROM task_runs WHERE id=?", (rid,)).fetchone()
            if rrow is None:
                rrow = con.execute("SELECT * FROM task_runs WHERE task_id=? ORDER BY id DESC LIMIT 1", (tid,)).fetchone()
        else:
            rrow = con.execute("SELECT * FROM task_runs WHERE task_id=? ORDER BY id DESC LIMIT 1", (tid,)).fetchone()
        run = dict(rrow) if rrow else None
    except sqlite3.Error as exc:
        return {"ok": False, "id": tid, "error": str(exc)}
    finally:
        con.close()

    status = str(task.get("status") or "")
    running = status in ("running", "in_progress") and not task.get("completed_at")
    started = (_num(run.get("started_at")) if run else None) or _num(task.get("started_at")) \
        or _num(task.get("created_at")) or now_ts
    created = _num(task.get("created_at"))
    finished = _num(task.get("completed_at")) or (_num(run.get("ended_at")) if run else None)
    end_t = now_ts if (running or not finished) else float(finished)
    if end_t < started:
        end_t = started

    atoms = []
    if created and created < started - 30:
        atoms.append({"t": created, "kind": "created", "label": "card criado", "sub": ""})
    start_label = "início do run"
    if run and run.get("worker_pid"):
        start_label += " · pid %s" % run["worker_pid"]
    atoms.append({"t": started, "kind": "start", "label": start_label,
                  "sub": str(run.get("profile") or "") if run else ""})
    session_id, session_db = None, None
    for e in events:
        kind = str(e.get("kind") or "")
        t = _num(e.get("created_at"))
        if kind == "owner_admitted" and e.get("payload"):
            try:
                p = json.loads(e["payload"])
            except (ValueError, TypeError):
                p = {}
            if isinstance(p, dict) and p.get("session_id"):
                session_id = str(p["session_id"])
                session_db = str(p.get("db") or "") or None
        elif kind == "heartbeat" and e.get("payload") and t:
            try:
                p = json.loads(e["payload"])
            except (ValueError, TypeError):
                p = {}
            note = str((p or {}).get("note") or "").strip() if isinstance(p, dict) else ""
            if note:
                atoms.append({"t": t, "kind": "note", "label": _short_txt(note, 150), "sub": "nota do worker"})
        elif kind in ("blocked", "unblocked", "timed_out", "crashed") and t:
            atoms.append({"t": t, "kind": kind, "label": {"blocked": "bloqueou", "unblocked": "desbloqueou",
                                                           "timed_out": "estourou o tempo", "crashed": "crashou"}[kind],
                          "sub": ""})
    for c in comments:
        t = _num(c.get("created_at"))
        if not t:
            continue
        body = _short_txt(c.get("body"), 150)
        if body:
            atoms.append({"t": t, "kind": "comment",
                          "label": "comentário · %s: %s" % (c.get("author") or "?", body), "sub": "comment"})
    satoms = _session_atoms(session_id, session_db, now_ts)
    atoms.extend(satoms)

    hb = _num(run.get("last_heartbeat_at")) if run else None
    if hb is None:
        hb = _num(task.get("last_heartbeat_at"))
    for e in events:
        if e.get("kind") == "heartbeat":
            et = _num(e.get("created_at"))
            if et and (hb is None or et > hb):
                hb = et

    payload = {
        "ok": True, "id": tid, "kind": "card", "title": str(task.get("title") or tid),
        "status": status, "tenant": str(task.get("tenant") or ""),
        "profile": str((run or {}).get("profile") or task.get("assignee") or ""),
        "started_at": int(started), "started_clock": _clock(started),
        "now": int(now_ts), "total_s": int(round(max(0.0, end_t - started))),
        "total_txt": _dur_txt(end_t - started), "source": "kanban+session" if satoms else "kanban",
        "heartbeat_age_s": int(round(max(0.0, now_ts - hb))) if hb else None,
        "last_comment": None,
    }
    if comments:
        lc = comments[-1]
        lt = _num(lc.get("created_at")) or now_ts
        payload["last_comment"] = {"author": str(lc.get("author") or "?"), "t": int(lt),
                                   "clock": _clock(lt), "age_s": int(round(max(0.0, now_ts - lt))),
                                   "body": _short_txt(lc.get("body"), 240)}
    return _steps_finish(payload, atoms, end_t, now_ts, running)
def _steps_from_subagent(deleg, idx, now_ts):
    now_ts = float(now_ts)
    d = os.path.join(DELEG_LIVE, deleg)
    try:
        with open(os.path.join(d, "manifest.json"), encoding="utf-8") as fh:
            man = json.load(fh)
    except (OSError, ValueError):
        return {"ok": False, "id": "%s#%s" % (deleg, idx), "error": "manifest não encontrado"}
    started = None
    try:
        started = time.mktime(time.strptime(str(man.get("started") or ""), "%Y-%m-%d %H:%M:%S"))
    except (ValueError, OverflowError):
        started = None
    tinfo = None
    for t in man.get("tasks") or []:
        if isinstance(t, dict) and int(t.get("index", 0)) == idx:
            tinfo = t
            break
    if tinfo is None:
        return {"ok": False, "id": "%s#%s" % (deleg, idx), "error": "task do subagent não encontrada"}
    logp = tinfo.get("log") or os.path.join(d, "task-%s.log" % idx)
    status = str(tinfo.get("status") or "running")
    running = status == "running"
    if started is None:
        try:
            started = os.path.getmtime(logp)
        except OSError:
            started = now_ts
    date0 = time.strftime("%Y-%m-%d", time.localtime(started))
    atoms = [{"t": started, "kind": "start", "label": "subagent iniciado",
              "sub": str(man.get("model") or "")}]
    stamps = {}
    parsed_lines = 0
    last_t = started
    try:
        size = os.path.getsize(logp)
        with open(logp, "rb") as fh:
            if size > 1024 * 1024:
                fh.seek(size - 1024 * 1024)
            raw = fh.read().decode("utf-8", "replace")
        for line in raw.splitlines():
            mm = re.match(r"^(\d{2}):(\d{2}):(\d{2})\s+(\w+)\s+\|\s*(.*)$", line)
            if not mm:
                continue
            clock, kind, text = mm.group(1) + ":" + mm.group(2) + ":" + mm.group(3), mm.group(4), mm.group(5).strip()
            ts = stamps.get(clock)
            if ts is None:
                try:
                    ts = time.mktime(time.strptime(date0 + " " + clock, "%Y-%m-%d %H:%M:%S"))
                except (ValueError, OverflowError):
                    continue
                if ts < started - 43200:
                    ts += 86400
                stamps[clock] = ts
            parsed_lines += 1
            last_t = max(last_t, ts)
            if kind == "tool":
                m2 = _STEPS_TOOL_ARG_RE.match(text)
                if m2:
                    label = _subagent_tool_label(m2.group(1), m2.group(2))
                    atoms.append({"t": ts, "kind": "tool", "label": label, "sub": m2.group(1)})
                else:
                    atoms.append({"t": ts, "kind": "tool", "label": _short_txt(text, 90), "sub": "tool"})
            elif kind in ("think", "assistant") and text:
                txt = text.strip()
                if txt.startswith("{"):
                    continue
                nxt_prev = atoms[-1] if atoms else None
                if kind == "assistant" and nxt_prev and nxt_prev["kind"] == "think" \
                        and abs(nxt_prev["t"] - ts) <= 3 and nxt_prev["label"][:40] in _short_txt(txt, 110):
                    continue
                atoms.append({"t": ts, "kind": "think", "label": _short_txt(txt, 110), "sub": ""})
            elif kind == "user" and not text.startswith("kickoff:"):
                atoms.append({"t": ts, "kind": "user", "label": "usuário · " + _short_txt(text, 90), "sub": ""})
            elif kind == "final" and text.startswith("end "):
                atoms.append({"t": ts, "kind": "final", "label": "fim · " + _short_txt(text, 80), "sub": ""})
    except OSError:
        pass
    end_t = now_ts if running else max(last_t, started)
    payload = {
        "ok": True, "id": "%s#%s" % (deleg, idx), "kind": "agent",
        "title": _brief_title(tinfo.get("goal")) or deleg, "status": status, "tenant": "",
        "profile": str(man.get("model") or ""), "started_at": int(started),
        "started_clock": _clock(started), "now": int(now_ts),
        "total_s": int(round(max(0.0, end_t - started))), "total_txt": _dur_txt(end_t - started),
        "source": "transcript", "heartbeat_age_s": int(round(max(0.0, now_ts - last_t))) if parsed_lines else None,
        "last_comment": None,
    }
    return _steps_finish(payload, atoms, end_t, now_ts, running)
def _prod_repo_path(slug, proj=None):
    """Caminho local do repo do projeto (env PAINEL_PROD_REPOS > proj.repo > PROD_REPOS)."""
    env = os.environ.get("PAINEL_PROD_REPOS")
    if env:
        try:
            m = json.loads(env)
            if isinstance(m, dict) and m.get(slug):
                return os.path.abspath(os.path.expanduser(str(m[slug])))
        except Exception:  # noqa: BLE001
            pass
    if isinstance(proj, dict) and proj.get("repo"):
        return os.path.abspath(os.path.expanduser(str(proj["repo"])))
    name = (PROD_REPOS or {}).get(slug)
    if not name:
        return ""
    home = os.path.dirname(HERMES_HOME.rstrip("/")) or os.path.expanduser("~")
    return os.path.join(home, str(name))





def render_page(base="/painel/", flash=None, err=None, notice=None):
    """Renderiza o painel v2 (state JSON) ou cai no fallback painel.html.

    Retorna (html, version).
    """
    data, raw = load_painel_state()
    if data is not None:
        data2, changed = sync_done_promotions()
        if changed and data2 is not None:
            data, raw = load_painel_state()
            if data is None:
                data, raw = data2, raw
        state = read_state()
        ver = _version_for(raw, state)
        quota = None if DEMO_MODE else cached("quota", QUOTA_TTL, fetch_quota)
        health = [] if DEMO_MODE else cached("health", HEALTH_TTL, fetch_health)
        hw = read_hardware()
        try:
            agents = read_agents()
        except Exception:  # noqa: BLE001 — store de agentes nunca derruba a página
            agents = []
        now = datetime.now(BRT)
        return build_page(data, state, quota, hw, health, ver, base, flash, err, now,
                          notice=notice, agents=agents), ver
    return _render_legacy(base, flash, err, notice=notice)


def current_version():
    data, raw = load_painel_state()
    state = read_state()
    if data is None:
        try:
            with open(PAINEL_HTML, "rb") as fh:
                raw = fh.read()
        except OSError:
            raw = b""
    return _version_for(raw, state)


# ───────────────────────── fallback legado (painel.html) ─────────────────────────

APPROVALS_CSS = """
  .approvals{margin-bottom:14px}
  .apv{background:var(--surface-2); border:1px solid var(--border); border-left:3px solid #F5B84C;
    border-radius:10px; padding:10px 12px; margin-top:9px}
  .apv-top{display:flex; flex-wrap:wrap; align-items:center; gap:6px; margin-bottom:5px}
  .apv-id{font-size:12px; color:var(--lime)}
  .apv-title{font-weight:700; font-size:13.5px; margin-bottom:3px}
  .apv-reason{color:var(--muted); font-size:12.5px; margin-bottom:9px; word-break:break-word}
  .apv-actions{display:flex; flex-wrap:wrap; align-items:center; gap:8px}
  .btn-approve{appearance:none; cursor:pointer; font:inherit; font-size:12.5px; font-weight:700;
    color:#0A0D12; background:var(--lime); border:1px solid var(--lime); border-radius:9px; padding:6px 12px}
  .btn-approve:hover{background:var(--mint); border-color:var(--mint)}
  .flash{border-radius:11px; padding:9px 12px; margin-bottom:14px; font-size:13px; border:1px solid var(--border)}
  .flash.ok{background:rgba(69,223,164,.09); border-color:rgba(69,223,164,.4); color:var(--mint)}
  .flash.err{background:rgba(229,163,76,.1); border-color:rgba(229,163,76,.45); color:#E5A34C}
  .flash.out{opacity:0; transform:translateY(-4px); transition:opacity .4s ease, transform .4s ease}
  .apv-empty{color:var(--muted); font-size:12.5px}
"""

LEGACY_FLASH_JS = (
    '<script>(function(){'
    'var f=document.querySelectorAll(".flash");'
    'for(var i=0;i<f.length;i++){(function(el){setTimeout(function(){'
    'el.classList.add("out");'
    'setTimeout(function(){if(el.parentNode)el.parentNode.removeChild(el);},450);'
    '},5000);})(f[i]);}'
    'try{if(window.history&&history.replaceState){var u=new URL(location.href);'
    'var d=false;["flash","err","notice"].forEach(function(k){if(u.searchParams.has(k)){u.searchParams.delete(k);d=true;}});'
    'if(d){var q=u.searchParams.toString();'
    'history.replaceState(null,"",u.pathname+(q?"?"+q:"")+u.hash);}}}catch(e){}'
    '})();</script>'
)


def _render_approvals(state, base):
    blocked = state["blocked"]
    out = []
    pill = "warn" if blocked else "ok"
    out.append('<section class="card wide approvals" aria-label="Aprovações pendentes">')
    out.append('  <div class="card-head"><h2>Aprovações pendentes</h2>'
               '<span class="pill %s">%d blocked</span></div>' % (pill, len(blocked)))
    if state.get("error"):
        out.append('  <div class="apv-empty">kanban.db ilegível: %s</div>' % _esc(state["error"]))
    elif not blocked:
        out.append('  <div class="apv-empty">nenhuma aprovação pendente — 0 cards blocked.</div>')
    else:
        for b in blocked:
            out.append('  <div class="apv" data-id="%s">' % _esc(b["id"]))
            out.append('    <div class="apv-top"><span class="mono apv-id">%s</span>'
                       '<span class="pill">%s</span><span class="chip">tenant <b>%s</b></span></div>'
                       % (_esc(b["id"]), _esc(b["kind"]), _esc(b["tenant"])))
            out.append('    <div class="apv-title">%s</div>' % _esc(b["title"]))
            out.append('    <div class="apv-reason">%s</div>' % _esc(b["reason"]))
            out.append('    <div class="apv-actions"><form method="post" action="%sapprove">'
                       '<input type="hidden" name="id" value="%s">'
                       '<button class="btn-approve" type="submit">✅ Aprovar e desbloquear</button></form></div>'
                       % (_esc(base), _esc(b["id"])))
            out.append('  </div>')
    out.append('</section>')
    return "\n".join(out)


def _sub1(pattern, repl, text, flags=0):
    new, n = re.subn(pattern, repl, text, count=1, flags=flags)
    return new if n else text


def _render_empty(base="/painel/", notice=None):
    """Página mínima quando não há painel-state.json nem painel.html (instalação nova)."""
    state = read_state()
    ver = _version_for(b"", state)
    extra = ""
    if notice:
        extra = '<div class="note">%s</div>' % _esc(notice)
    return """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="painel-version" content="%s">
<title>Agent Ops Panel</title>
<style>
  :root{color-scheme:dark}
  body{margin:0; background:#0A0D12; color:#E7ECF3;
    font:14px/1.55 ui-sans-serif,system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
  main{max-width:760px; margin:8vh auto; padding:0 24px}
  h1{font-size:22px; margin:0 0 6px}
  .sub{color:#93A1B5; margin:0 0 22px}
  .card{background:#121821; border:1px solid #222C3A; border-radius:12px; padding:16px 18px; margin:14px 0}
  code{background:#1B2430; border-radius:6px; padding:1px 6px; font-size:12.5px}
  pre{background:#1B2430; border-radius:8px; padding:10px 12px; overflow:auto; font-size:12.5px}
  a{color:#B7F56A}
  .note{background:rgba(229,163,76,.1); border:1px solid rgba(229,163,76,.45);
    color:#E5A34C; border-radius:10px; padding:9px 12px; margin-bottom:16px}
</style>
</head>
<body>
<main>
  <h1>Agent Ops Panel</h1>
  <p class="sub">No data yet — the panel is running, waiting for a data source.</p>
  %s
  <div class="card">
    <b>1. Try the demo</b> (synthetic data, no Hermes):
    <pre>PANEL_AUTH=none PANEL_DEMO=1 python3 painel_server.py</pre>
  </div>
  <div class="card">
    <b>2. Feed it from any agent</b>:
    <pre>scripts/report.sh --agent codex --task my-task --status running --progress 10</pre>
    or POST to <code>/api/agents/events</code> (see the README).
  </div>
  <div class="card">
    <b>3. Or point it at existing data</b>: set <code>PANEL_DATA_DIR</code> to a
    directory containing <code>kanban.db</code> and
    <code>shared/painel-state.json</code>.
  </div>
</main>
<script>
setInterval(function(){
  fetch('%sversion',{cache:'no-store'}).then(function(r){return r.ok?r.json():null}).then(function(d){
    var m=document.querySelector('meta[name="painel-version"]');
    if(d&&m&&d.version&&d.version!==m.content){location.reload();}
  }).catch(function(){});
}, 15000);
</script>
</body>
</html>""" % (_esc(ver), extra, _esc(base))


def _render_legacy(base="/painel/", flash=None, err=None, notice=None):
    """Fallback: render antigo sobre painel.html (usado só se o JSON faltar)."""
    try:
        with open(PAINEL_HTML, "rb") as fh:
            raw = fh.read()
    except OSError:
        return _render_empty(base, notice=notice), _version_for(b"", read_state())
    state = read_state()
    ver = _version_for(raw, state)
    html_text = raw.decode("utf-8", "replace")
    html_text = _sub1(r'(<meta\s+name="painel-version"\s+content=")[^"]*(")',
                      lambda m: m.group(1) + ver + m.group(2), html_text)
    html_text = _sub1(r"</style>", APPROVALS_CSS + "\n</style>", html_text)
    chunk = []
    if flash:
        chunk.append('<div class="flash ok" role="status">✅ %s</div>' % _esc(flash))
    if err:
        chunk.append('<div class="flash err" role="alert">⚠️ %s</div>' % _esc(err))
    if notice:
        chunk.append('<div class="flash info" role="status">%s</div>' % _esc(notice))
    if flash or err or notice:
        chunk.append(LEGACY_FLASH_JS)
    chunk.append(_render_approvals(state, base))
    html_text = _sub1(r'(<section class="grid")', lambda m: "\n".join(chunk) + "\n  " + m.group(1), html_text)
    html_text = _sub1(r"var INTERVAL_MS = \d+;", "var INTERVAL_MS = 15000;", html_text)
    html_text = _sub1(r"var READ_TIMEOUT_MS = \d+;", "var READ_TIMEOUT_MS = 8000;", html_text)
    return html_text, ver


# ───────────────────────── imagens (/painel/img) ─────────────────────────

def resolve_img(rel):
    """Resolve <path> com segurança. Devolve (abs_path, content_type) ou (None, reason)."""
    try:
        rel = urllib.parse.unquote(rel or "")
    except Exception:  # noqa: BLE001
        return None, "path inválido"
    if not rel or "\x00" in rel:
        return None, "path inválido"
    if os.path.isabs(rel):
        cand = os.path.realpath(rel)
    else:
        cand = os.path.realpath(os.path.join(PAINEL_IMG_ROOT, rel))
    allowed = False
    for root in PAINEL_IMG_DIRS:
        try:
            if os.path.commonpath([cand, root]) == root:
                allowed = True
                break
        except ValueError:
            continue
    if not allowed:
        return None, "fora das pastas permitidas"
    ext = os.path.splitext(cand)[1].lower()
    if ext not in IMG_EXT:
        return None, "extensão não permitida"
    if not os.path.isfile(cand):
        return None, "não encontrado"
    return cand, IMG_EXT[ext]


# ───────────────────────── gate de sessão ─────────────────────────

class AuthUnavailable(Exception):
    """Webapp/gateway indisponível (restart, drain, 5xx) — NÃO é 'sem sessão'."""


def _auth_cache_key(cookie_header):
    return hashlib.sha256((cookie_header or "").encode("utf-8", "replace")).hexdigest()


def auth_cache_get(cookie_header):
    """Devolve set_cookies se o cookie foi validado há menos de AUTH_CACHE_TTL."""
    if not cookie_header:
        return None
    key = _auth_cache_key(cookie_header)
    now = time.time()
    with _AUTH_CACHE_LOCK:
        ent = _AUTH_CACHE.get(key)
        if not ent:
            return None
        if now - ent[0] > AUTH_CACHE_TTL:
            _AUTH_CACHE.pop(key, None)
            return None
        return ent[1]


def auth_cache_put(cookie_header, set_cookies):
    if not cookie_header:
        return
    key = _auth_cache_key(cookie_header)
    now = time.time()
    with _AUTH_CACHE_LOCK:
        _AUTH_CACHE[key] = (now, list(set_cookies or []))
        if len(_AUTH_CACHE) > AUTH_CACHE_MAX:
            old = sorted(_AUTH_CACHE, key=lambda k: _AUTH_CACHE[k][0])
            for k in old[: len(_AUTH_CACHE) - AUTH_CACHE_MAX]:
                _AUTH_CACHE.pop(k, None)


def auth_cache_drop(cookie_header):
    if not cookie_header:
        return
    with _AUTH_CACHE_LOCK:
        _AUTH_CACHE.pop(_auth_cache_key(cookie_header), None)


def auth_cache_clear():
    with _AUTH_CACHE_LOCK:
        _AUTH_CACHE.clear()


# ───────────────────────── auth plugável (modo token) ─────────────────────────

def _cookie_dict(cookie_header):
    out = {}
    for part in (cookie_header or "").split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def token_cookie_value():
    """Valor do cookie de sessão derivado do PANEL_TOKEN (nunca o token cru)."""
    return hmac.new((PANEL_TOKEN or "").encode("utf-8"),
                    b"agent-ops-panel:session:v1", hashlib.sha256).hexdigest()


def token_cookie_ok(cookie_header):
    if not PANEL_TOKEN:
        return False
    val = _cookie_dict(cookie_header).get(TOKEN_COOKIE) or ""
    return bool(val) and hmac.compare_digest(val, token_cookie_value())


def token_header_ok(auth_header):
    """Authorization: Bearer <token> — acesso programático (agentes, curl)."""
    if not PANEL_TOKEN or not auth_header:
        return False
    parts = str(auth_header).strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return False
    return hmac.compare_digest(parts[1].strip(), PANEL_TOKEN)


def _safe_next(raw, base="/painel/"):
    s = str(raw or "").strip()
    if not s.startswith("/") or s.startswith("//") or "\\" in s or "\r" in s or "\n" in s:
        return base
    return s


LOGIN_CSS = """
  :root{--bg:#0A0D12; --surface:#11151C; --border:#1E2633; --lime:#BAF336;
    --text:#F4F1EA; --muted:#94A3B8; --err:#F87171;
    --sans:'Manrope', ui-sans-serif, system-ui, -apple-system, 'Segoe UI', Roboto, Arial, sans-serif;
    --mono:'JetBrains Mono', ui-monospace, SFMono-Regular, Menlo, monospace}
  *{box-sizing:border-box}
  html,body{margin:0;padding:0;min-height:100%}
  body{background:var(--bg); color:var(--text); font-family:var(--sans); font-size:14px;
    display:flex; align-items:center; justify-content:center; min-height:100vh; padding:18px}
  .box{background:var(--surface); border:1px solid var(--border); border-radius:16px;
    padding:22px 20px; max-width:400px; width:100%}
  h1{margin:0 0 6px; font-size:17px; font-weight:800; letter-spacing:-.01em}
  p{margin:0 0 14px; color:var(--muted); font-size:13px; line-height:1.5}
  label{display:block; font-size:10px; letter-spacing:.08em; text-transform:uppercase;
    color:var(--muted); margin:0 0 6px}
  input[type=password]{width:100%; padding:10px 12px; border-radius:10px; font-family:var(--mono);
    font-size:13px; background:#0A0D12; color:var(--text); border:1px solid var(--border); outline:none}
  input[type=password]:focus{border-color:var(--lime)}
  button{margin-top:12px; width:100%; padding:10px 12px; border-radius:10px; border:0; cursor:pointer;
    background:var(--lime); color:#0A0D12; font-weight:800; font-size:13px; font-family:var(--sans)}
  .err{margin:0 0 12px; color:var(--err); font-size:13px}
"""


def render_login_page(next_path="/painel/", base="/painel/", error=None):
    action = "/painel/login" if base == "/painel/" else "/login"
    err = ('<p class="err">%s</p>' % htmllib.escape(str(error))) if error else ""
    return (
        '<!doctype html>\n<html lang="pt-BR">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        '<meta name="color-scheme" content="dark">\n'
        '<title>Agent Ops Panel · acesso</title>\n<style>%s</style>\n</head>\n<body>\n'
        '<main class="box">\n'
        '  <h1>Agent Ops Panel</h1>\n'
        '  <p>Informe o token de acesso (PANEL_TOKEN) para abrir o painel.</p>\n'
        '  %s\n'
        '  <form method="post" action="%s">\n'
        '    <input type="hidden" name="next" value="%s">\n'
        '    <label for="token">Token de acesso</label>\n'
        '    <input id="token" name="token" type="password" autocomplete="current-password" autofocus required>\n'
        '    <button type="submit">Entrar</button>\n'
        '  </form>\n'
        '</main>\n</body>\n</html>\n'
        % (LOGIN_CSS, err, action, htmllib.escape(_safe_next(next_path, base), quote=True))
    )


def webapp_session_ok(cookie_header):
    """Confere a sessão no webapp do Hermes: GET /api/auth/me com o Cookie do browser.

    Retorna (ok, set_cookies). 401/403 = sem sessão (definitivo). Levanta
    AuthUnavailable quando o gateway está fora/drenando/reiniciando (5xx, 665,
    body com gateway_not_ready|draining, timeout, conexão recusada).
    """
    parsed = urllib.parse.urlparse(WEBAPP_URL)
    conn = None
    try:
        if parsed.scheme == "https":
            conn = http.client.HTTPSConnection(parsed.hostname, parsed.port or 443, timeout=AUTH_TIMEOUT)
        else:
            conn = http.client.HTTPConnection(parsed.hostname, parsed.port or 80, timeout=AUTH_TIMEOUT)
        headers = {
            "Accept": "application/json",
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": PAINEL_PUBLIC_HOST,
            "User-Agent": "painel-auth-gate/1.0",
        }
        if cookie_header:
            headers["Cookie"] = cookie_header
        conn.request("GET", WEBAPP_AUTH_PATH, headers=headers)
        resp = conn.getresponse()
        raw = resp.read(4096)
        set_cookies = [v for k, v in resp.getheaders() if k.lower() == "set-cookie"]
        body = raw.decode("utf-8", "replace").lower()
        if resp.status in (502, 503, 504) or resp.status == 665 \
                or "gateway_not_ready" in body or "draining" in body:
            raise AuthUnavailable("gateway reiniciando (HTTP %s)" % resp.status)
        if resp.status >= 500:
            raise AuthUnavailable("webapp erro HTTP %s" % resp.status)
        return resp.status == 200, set_cookies
    except AuthUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write("[painel] auth check indisponível: %s\n" % exc)
        raise AuthUnavailable(str(exc) or exc.__class__.__name__)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass


WAITING_CSS = """
  :root{--bg:#0A0D12; --surface:#11151C; --border:#1E2633; --lime:#BAF336; --mint:#45DFA4;
    --text:#F4F1EA; --muted:#94A3B8; --warn:#F5B84C;
    --sans:'Manrope', ui-sans-serif, system-ui, -apple-system, 'Segoe UI', Roboto, Arial, sans-serif}
  *{box-sizing:border-box}
  html,body{margin:0;padding:0;min-height:100%}
  body{background:var(--bg); color:var(--text); font-family:var(--sans); font-size:14px;
    display:flex; align-items:center; justify-content:center; min-height:100vh; padding:18px}
  .box{background:var(--surface); border:1px solid var(--border); border-radius:16px;
    padding:22px 20px; max-width:440px; width:100%}
  .dot{display:inline-block; width:10px; height:10px; border-radius:50%; background:var(--warn);
    margin-right:8px; animation:blink 1.2s ease-in-out infinite}
  @keyframes blink{50%{opacity:.25}}
  h1{margin:0 0 8px; font-size:18px; font-weight:800; letter-spacing:-.01em; display:flex; align-items:center}
  p{margin:0 0 8px; color:var(--muted); font-size:13px; line-height:1.5}
  .retry{color:var(--lime); font-weight:700}
"""


def render_waiting_page():
    """Página amigável (503) quando o gateway está reiniciando e não há sessão em cache."""
    return (
        '<!doctype html>\n<html lang="pt-BR">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        '<meta http-equiv="refresh" content="5">\n'
        '<meta name="color-scheme" content="dark">\n'
        '<title>Hermes reiniciando…</title>\n<style>%s</style>\n</head>\n<body>\n'
        '<main class="box">\n'
        '  <h1><span class="dot" aria-hidden="true"></span>O Hermes está reiniciando</h1>\n'
        '  <p>Tente de novo em alguns segundos — a página recarrega sozinha.</p>\n'
        '  <p class="retry">nova tentativa em 5s…</p>\n'
        '</main>\n'
        '<script>setTimeout(function(){location.reload();},5000);</script>\n'
        '</body>\n</html>\n' % WAITING_CSS
    )


# ───────────────────────── HTTP ─────────────────────────

class Handler(BaseHTTPRequestHandler):
    server_version = "painel/2.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # journal enxuto
        sys.stderr.write("[painel] %s %s\n" % (self.address_string(), fmt % args))

    def _send(self, code, body, ctype="text/html; charset=utf-8", extra=None, cookies=None, cache="no-store"):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        for c in (cookies or []):
            self.send_header("Set-Cookie", c)
        self.end_headers()
        try:
            self.wfile.write(data)
        except BrokenPipeError:
            pass

    def _redirect(self, location, cookies=None):
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        for c in (cookies or []):
            self.send_header("Set-Cookie", c)
        self.end_headers()

    def _send_json(self, code, payload):
        self._send(code, json.dumps(payload, ensure_ascii=False),
                   "application/json; charset=utf-8", cookies=getattr(self, "_auth_cookies", []),
                   cache="private, no-store")

    def _drain_body(self, length):
        """Consome o corpo declarado (connection keep-alive segue sã)."""
        remaining = length
        while remaining > 0:
            try:
                chunk = self.rfile.read(min(remaining, 65536))
            except OSError:
                break
            if not chunk:
                break
            remaining -= len(chunk)

    def _handle_agents_event(self, body):
        """POST /api/agents/events: valida JSON + upsert e devolve o evento gravado."""
        raw = (body or "").strip()
        if not raw:
            self._send_json(400, {"ok": False, "error": "corpo JSON obrigatório"})
            return
        try:
            payload = json.loads(raw)
        except ValueError as exc:
            self._send_json(400, {"ok": False, "error": "JSON inválido: %s" % exc})
            return
        try:
            ev, err = upsert_agent_event(payload)
        except Exception as exc:  # noqa: BLE001
            self._send_json(500, {"ok": False, "error": "falha ao gravar evento: %s" % exc})
            return
        if err:
            self._send_json(400, {"ok": False, "error": err})
            return
        try:
            count = len(read_agents())
        except Exception:  # noqa: BLE001
            count = 1
        self._send_json(200, {"ok": True, "event": ev, "count": count})

    def _login_location(self):
        return "%s?next=%s" % (LOGIN_PATH, urllib.parse.quote("/painel/", safe=""))

    def _gate(self, kind):
        """Gate de auth plugável (fail-closed em todos os modos)."""
        self._auth_degraded = False
        self._auth_cookies = []
        if AUTH_MODE == "none":
            return True
        if AUTH_MODE == "token":
            return self._gate_token(kind)
        if AUTH_MODE == "hermes":
            return self._gate_hermes(kind)
        # modo desconhecido (config inválida): nega tudo
        self._send(503, "auth mal configurada — veja PANEL_AUTH no stderr do servidor\n",
                   "text/plain; charset=utf-8")
        return False

    def _gate_token(self, kind):
        """Modo token: cookie de sessão (via /login) ou Authorization: Bearer."""
        if token_header_ok(self.headers.get("Authorization")):
            return True
        if token_cookie_ok(self.headers.get("Cookie")):
            return True
        if kind in ("version", "steps", "agents"):
            self._send(401, json.dumps({"error": "unauthenticated", "login_url": self._login_location()}),
                       "application/json; charset=utf-8")
        else:
            self._redirect(self._login_location())
        return False

    def _gate_hermes(self, kind):
        """Gate de sessão do webapp do Hermes, resiliente.

        - webapp 200 -> libera e guarda o cookie no cache (TTL 10 min)
        - webapp 401/403 -> sem sessão: 302 /login (ou 401 JSON no /version)
        - webapp fora/drenando (AuthUnavailable) -> cache válido libera com faixa
          discreta; sem cache -> página HTML "Hermes reiniciando" (503, auto-refresh 5s)
        """
        cookie = self.headers.get("Cookie") or ""
        unavailable = None
        try:
            ok, set_cookies = webapp_session_ok(cookie)
        except AuthUnavailable as exc:
            ok, set_cookies = False, []
            unavailable = str(exc) or "gateway indisponível"
        except Exception as exc:  # noqa: BLE001
            ok, set_cookies = False, []
            unavailable = str(exc) or "gateway indisponível"
        if ok:
            auth_cache_put(cookie, set_cookies)
            self._auth_cookies = set_cookies
            return True
        if unavailable:
            cached = auth_cache_get(cookie)
            if cached is not None:
                sys.stderr.write("[painel] gateway indisponível (%s) — sessão em cache\n" % unavailable)
                self._auth_cookies = cached
                self._auth_degraded = True
                return True
            if kind in ("version", "steps", "agents"):
                self._send(503, json.dumps({"error": "gateway_restarting", "retry_after": 5}),
                           "application/json; charset=utf-8", extra={"Retry-After": "5"})
            else:
                self._send(503, render_waiting_page(), extra={"Retry-After": "5"})
            return False
        # sessão inválida (definitivo): tira esse cookie do cache
        auth_cache_drop(cookie)
        if kind in ("version", "steps", "agents"):
            self._send(401, json.dumps({"error": "unauthenticated", "login_url": self._login_location()}),
                       "application/json; charset=utf-8", cookies=set_cookies)
        else:
            self._redirect(self._login_location(), cookies=set_cookies)
        return False

    def _route(self, path):
        """Devolve (base, kind, extra). Aceita /painel/* e também /* (handle_path)."""
        if path in ("/login", "/painel/login") or (LOGIN_PATH and path == LOGIN_PATH):
            base = "/painel/" if path.startswith("/painel") else "/"
            return base, "login", None
        if path in ("/painel", "/painel/", "/"):
            base = "/painel/" if path.startswith("/painel") else "/"
            return base, "page", None
        if path in ("/painel/version", "/version"):
            return "/painel/", "version", None
        if path in ("/painel/steps", "/steps"):
            return "/painel/", "steps", None
        if path in ("/painel/approve", "/approve"):
            base = "/painel/" if path.startswith("/painel") else "/"
            return base, "approve", None
        if path in ("/painel/approve-reco", "/approve-reco"):
            base = "/painel/" if path.startswith("/painel") else "/"
            return base, "approve-reco", None
        if path in ("/painel/defer-reco", "/defer-reco"):
            base = "/painel/" if path.startswith("/painel") else "/"
            return base, "defer-reco", None
        if path in ("/painel/improve-reco", "/improve-reco"):
            base = "/painel/" if path.startswith("/painel") else "/"
            return base, "improve-reco", None
        if path in ("/painel/promote", "/promote"):
            base = "/painel/" if path.startswith("/painel") else "/"
            return base, "promote", None
        if path in ("/painel/refine", "/refine"):
            base = "/painel/" if path.startswith("/painel") else "/"
            return base, "refine", None
        if path in ("/painel/refine-blocked", "/refine-blocked"):
            base = "/painel/" if path.startswith("/painel") else "/"
            return base, "refine-blocked", None
        if path in ("/api/agents/events", "/painel/api/agents/events"):
            base = "/painel/" if path.startswith("/painel") else "/"
            return base, "agents", None
        if path in ("/painel/snooze-blocked", "/snooze-blocked"):
            base = "/painel/" if path.startswith("/painel") else "/"
            return base, "snooze-blocked", None
        if path in ("/painel/unsnooze-blocked", "/unsnooze-blocked"):
            base = "/painel/" if path.startswith("/painel") else "/"
            return base, "unsnooze-blocked", None
        if path.startswith("/painel/img/"):
            return "/painel/", "img", path[len("/painel/img/"):]
        if path.startswith("/img/"):
            return "/", "img", path[len("/img/"):]
        if path.startswith("/painel/report/"):
            return "/painel/", "report", path[len("/painel/report/"):]
        if path.startswith("/report/"):
            return "/", "report", path[len("/report/"):]
        return None, None, None

    def _handle_login_page(self, parsed, base):
        if AUTH_MODE == "none":
            self._redirect(base)
            return
        if AUTH_MODE != "token":
            self._send(404, "not found\n", "text/plain; charset=utf-8")
            return
        qs = urllib.parse.parse_qs(parsed.query)
        nxt = _safe_next((qs.get("next") or [""])[0], base)
        self._send(200, render_login_page(nxt, base=base))

    def _handle_login_submit(self, parsed, base, body):
        if AUTH_MODE == "none":
            self._redirect(base)
            return
        if AUTH_MODE != "token":
            self._send(404, "not found\n", "text/plain; charset=utf-8")
            return
        if not self._origin_ok():
            self._send(403, "origem não permitida\n", "text/plain; charset=utf-8")
            return
        form = urllib.parse.parse_qs(body)
        supplied = (form.get("token") or [""])[0].strip()
        nxt = _safe_next((form.get("next") or [""])[0], base)
        if not PANEL_TOKEN or not supplied or not hmac.compare_digest(supplied, PANEL_TOKEN):
            sys.stderr.write("[painel] login falhou (%s)\n" % self.address_string())
            self._send(401, render_login_page(nxt, base=base, error="Token inválido."))
            return
        secure = "; Secure" if (self.headers.get("X-Forwarded-Proto") or "").lower() == "https" else ""
        cookie = "%s=%s; Path=/; HttpOnly; SameSite=Lax; Max-Age=%d%s" % (
            TOKEN_COOKIE, token_cookie_value(), TOKEN_COOKIE_TTL, secure)
        self._redirect(nxt, cookies=[cookie])

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        base, kind, extra = self._route(parsed.path)
        if kind is None:
            self._send(404, "not found\n", "text/plain; charset=utf-8")
            return
        if kind == "login":
            self._handle_login_page(parsed, base)
            return
        if not self._gate(kind):
            return
        if kind == "steps":
            qs_steps = urllib.parse.parse_qs(parsed.query)
            sid_arg = (qs_steps.get("id") or [""])[0].strip()
            try:
                payload = build_steps(sid_arg)
            except Exception as exc:  # noqa: BLE001
                payload = {"ok": False, "error": str(exc)}
            code = 200 if payload.get("ok") else (404 if payload.get("error") in ("card não encontrado", "id desconhecido") else 400)
            self._send(code, json.dumps(payload, ensure_ascii=False),
                       "application/json; charset=utf-8", cookies=self._auth_cookies,
                       cache="private, no-store")
            return
        if kind == "version":
            try:
                self._send(200, json.dumps({"version": current_version()}),
                           "application/json; charset=utf-8", cookies=self._auth_cookies)
            except Exception as exc:  # noqa: BLE001
                self._send(500, json.dumps({"error": str(exc)}), "application/json; charset=utf-8",
                           cookies=self._auth_cookies)
            return
        if kind == "agents":
            try:
                events = read_agents()
            except Exception as exc:  # noqa: BLE001
                self._send_json(500, {"ok": False, "error": str(exc)})
                return
            self._send_json(200, {"ok": True, "events": events, "count": len(events)})
            return
        if kind == "img":
            cand, info = resolve_img(extra)
            if not cand:
                self._send(404, "not found: %s\n" % info, "text/plain; charset=utf-8")
                return
            try:
                with open(cand, "rb") as fh:
                    blob = fh.read()
            except OSError:
                self._send(404, "not found\n", "text/plain; charset=utf-8")
                return
            self._send(200, blob, info, cookies=self._auth_cookies, cache="private, max-age=60")
            return
        if kind == "report":
            tid = urllib.parse.unquote(extra or "").strip()
            if not TASK_ID_RE.match(tid):
                self._send(404, "not found\n", "text/plain; charset=utf-8")
                return
            cand = _card_report_path(tid)
            if not cand:
                self._send(404, "relatório não encontrado\n", "text/plain; charset=utf-8")
                return
            try:
                with open(cand, "rb") as fh:
                    blob = fh.read(2 * 1024 * 1024)
            except OSError:
                self._send(404, "relatório não encontrado\n", "text/plain; charset=utf-8")
                return
            self._send(200, blob, "text/plain; charset=utf-8",
                       cookies=self._auth_cookies, cache="private, max-age=60")
            return
        qs = urllib.parse.parse_qs(parsed.query)
        flash = (qs.get("flash") or [None])[0]
        err = (qs.get("err") or [None])[0]
        notice = None
        if getattr(self, "_auth_degraded", False):
            notice = "gateway reiniciando — usando sua sessão em cache"
        try:
            page, _ver = render_page(base=base, flash=flash, err=err, notice=notice)
        except Exception as exc:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            sys.stderr.flush()
            self._send(500, "painel: %s\n" % _esc(exc), "text/plain; charset=utf-8")
            return
        self._send(200, page, cookies=self._auth_cookies)

    def _origin_ok(self):
        origin = self.headers.get("Origin")
        if not origin or origin == "null":
            return True  # curl / file:// / sem Origin
        host = urllib.parse.urlparse(origin).netloc
        allowed = {"127.0.0.1:%d" % PANEL_PORT, "localhost:%d" % PANEL_PORT}
        if PAINEL_PUBLIC_HOST:
            allowed.add(PAINEL_PUBLIC_HOST)
        hdr_host = (self.headers.get("Host") or "").strip()
        if hdr_host:
            allowed.add(hdr_host)
        return host in allowed

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        base, kind, _extra = self._route(parsed.path)
        if kind not in ("login", "approve", "approve-reco", "defer-reco", "improve-reco", "promote", "refine",
                        "refine-blocked", "snooze-blocked", "unsnooze-blocked", "agents"):
            self._send(404, "not found\n", "text/plain; charset=utf-8")
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if kind == "agents":
            # API JSON: corpo limitado (413 se exceder) e resposta JSON em erro.
            too_big = length > AGENTS_MAX_BYTES
            body = ""
            if too_big:
                self._drain_body(length)
            elif length > 0:
                body = self.rfile.read(length).decode("utf-8", "replace")
            if not self._gate(kind):
                return
            if not self._origin_ok():
                self._send_json(403, {"ok": False, "error": "origem não permitida"})
                return
            if too_big:
                self._send_json(413, {"ok": False,
                                      "error": "corpo excede %d bytes" % AGENTS_MAX_BYTES})
                return
            self._handle_agents_event(body)
            return
        body = ""
        if 0 < length <= 32768:
            body = self.rfile.read(length).decode("utf-8", "replace")
        elif length > 32768:
            self._drain_body(length)
        if kind == "login":
            self._handle_login_submit(parsed, base, body)
            return
        if not self._gate(kind):
            return  # corpo já drenado: a conexão keep-alive segue sã
        if not self._origin_ok():
            self._send(403, "origem não permitida\n", "text/plain; charset=utf-8")
            return
        form = urllib.parse.parse_qs(body)
        qs = urllib.parse.parse_qs(parsed.query)
        rid = (form.get("id") or qs.get("id") or [""])[0]
        if kind == "approve":
            if not body:
                self._send(400, "corpo inválido\n", "text/plain; charset=utf-8")
                return
            ok, msg = approve_task(rid)
        elif kind == "approve-reco":
            ok, msg = approve_reco(rid)
        elif kind == "improve-reco":
            ok, msg = improve_reco(rid)
        elif kind == "promote":
            ok, msg = promote_project(rid)
        elif kind == "refine":
            text = (form.get("text") or qs.get("text") or [""])[0]
            ok, msg = refine_reco(rid, text)
        elif kind == "refine-blocked":
            text = (form.get("text") or qs.get("text") or [""])[0]
            ok, msg = refine_blocked(rid, text)
        elif kind == "snooze-blocked":
            ok, msg = snooze_blocked(rid)
        elif kind == "unsnooze-blocked":
            ok, msg = unsnooze_blocked(rid)
        else:
            action = (form.get("action") or qs.get("action") or ["adiar"])[0]
            ok, msg = defer_reco(rid, action=action)
        q = urllib.parse.urlencode({"flash": msg} if ok else {"err": msg})
        self._redirect("%s?%s" % (base, q), cookies=self._auth_cookies)


def _selftest_render():
    """Smoke do render em modo script (__main__) — pega ciclo de import."""
    global fetch_quota, fetch_health, PROD_REPOS
    fetch_quota = lambda: {
        "ok": True, "error": None,
        "monthly": {"status": "ok", "percent": 32, "resetsAt": "2027-01-07T13:10:06.000Z"},
        "weekly": {"status": "ok", "percent": 28, "resetsAt": "2026-12-21T00:00:00.000Z"},
        "rolling": {"status": "ok", "percent": 19, "resetsAt": "2026-12-20T15:18:36.000Z"},
    }
    fetch_health = lambda: []
    PROD_REPOS = {}
    clear_prodgaps()
    page, ver = render_page()
    if not page or "painel-version" not in page:
        raise SystemExit("selftest-render: página vazia")
    sys.stdout.write("selftest-render ok ver=%s len=%d\n" % (ver, len(page)))


def main():
    if "--selftest-render" in sys.argv:
        _selftest_render()
        return
    errors = validate_config()
    if errors:
        sys.stderr.write("[painel] configuração inválida — servidor NÃO iniciado:\n")
        for e in errors:
            sys.stderr.write("[painel]   - %s\n" % e)
        sys.stderr.flush()
        sys.exit(2)
    if AUTH_MODE == "none":
        sys.stderr.write("[painel] AVISO: PANEL_AUTH=none — painel SEM autenticação; "
                         "use só em localhost/rede confiável\n")
    applied = apply_demo_defaults()
    if DEMO_MODE:
        sys.stderr.write("[painel] modo demo=%s (state=%s, db=%s, agents=%s)\n"
                         % (",".join(applied) or "nenhum (dados reais presentes)",
                            PAINEL_STATE, KANBAN_DB, AGENTS_FILE))
    try:
        start_hw_sampler()
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write("[painel] hw sampler não iniciou: %s\n" % exc)
    srv = ThreadingHTTPServer((PAINEL_BIND, PANEL_PORT), Handler)
    sys.stderr.write("[painel] http://%s:%d/painel/ auth=%s (db=%s, state=%s, html=%s)\n"
                     % (PAINEL_BIND, PANEL_PORT, AUTH_MODE, KANBAN_DB, PAINEL_STATE, PAINEL_HTML))
    sys.stderr.flush()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()



# ───────────────────────── templates extraídos (compat) ─────────────────────────
# O HTML/render mora em painel_templates.py (CSS/JS em painel_assets/). A
# reexportação mantém `from painel_server import render_page` e afins.
import painel_templates as _painel_templates  # noqa: E402
from painel_templates import *  # noqa: E402,F401,F403
del _painel_templates


if __name__ == "__main__":
    main()
