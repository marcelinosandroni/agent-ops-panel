"""painel_templates.py — templates HTML/JS e helpers de render do painel.

Extraído de painel_server.py só para organização (comportamento idêntico).
CSS/JS grandes vivem em painel_assets/ (editáveis sem abrir o servidor).
painel_server.py importa este módulo no final e reexporta os nomes
(from painel_templates import *): `from painel_server import render_page` segue valendo.
"""
import hashlib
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
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from pathlib import Path as _Path

_ASSETS_DIR = _Path(__file__).resolve().parent / "painel_assets"
V2_CSS = (_ASSETS_DIR / "painel.css").read_text(encoding="utf-8")
V2_JS = (_ASSETS_DIR / "painel.js").read_text(encoding="utf-8")

# helpers/constantes que continuam em painel_server.py (import tardio: o server
# importa este módulo no fim do arquivo, quando todos os nomes já existem).
from painel_server import (  # noqa: E402
    APP_VERSION,
    BRT,
    HERMES_HOME,
    PROD_GAP_TIMEOUT,
    PROD_GAP_TTL,
    RUN_NOTE_TTL,
    RUN_PCT_CRIT,
    RUN_PCT_WARN,
    SNOOZE_HOUR,
    SNOOZE_MINUTE,
    TASK_ID_RE,
    VP_H,
    VP_W,
    _DEV_REFS,
    _PRODGAP_CACHE,
    _PRODGAP_LOCK,
    _PROD_REFS,
    _changelog_for,
    _clean,
    _includes_html,
    _prod_repo_path,
    _steps_from_kanban,
    _steps_from_subagent,
    _tenant_counts,
    active_snoozes,
    agents_path,
    cached,
    db_connect,
    get_task_status,
    open_blocked_refines,
    resolve_img,
    run_cli,
)


def _esc(s):
    return htmllib.escape(str(s if s is not None else ""), quote=True)


def _flash_copy_ids(text):
    """Badges copiáveis dos IDs de card (t_xxx) presentes no flash (sem alterar o texto)."""
    seen = []
    for m in re.finditer(r"\bt_[0-9a-f]{6,16}\b", str(text or "")):
        if m.group(0) not in seen:
            seen.append(m.group(0))
    out = []
    for tid in seen:
        out.append(' <span class="idbadge mono copyable" role="button" tabindex="0" '
                   'data-copy="%s" title="copiar id do card %s">%s ⧉</span>'
                   % (_esc(tid), _esc(tid), _esc(tid)))
    return "".join(out)


def _hhmm(ts):
    try:
        return datetime.fromtimestamp(int(ts), BRT).strftime("%H:%M")
    except Exception:  # noqa: BLE001
        return "--:--"


def _fmt_brt(iso):
    try:
        s = str(iso or "").replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(BRT).strftime("%d/%m %H:%M") + " BRT"
    except Exception:  # noqa: BLE001
        return "—"


def _tone_quota(pct):
    try:
        p = float(pct)
    except Exception:  # noqa: BLE001
        return "ok"
    if p >= 90:
        return "crit"
    if p >= 75:
        return "warn"
    return "ok"


def _bar(label, pct, tone, value_text):
    try:
        w = max(0.0, min(100.0, float(pct)))
    except Exception:  # noqa: BLE001
        w = 0.0
    return (
        '<div class="mrow">'
        '<span class="mk">%s</span>'
        '<div class="bar" role="img" aria-label="%s %s"><i class="fill %s" style="width:%.1f%%"></i></div>'
        '<span class="mv">%s</span>'
        '</div>' % (_esc(label), _esc(label), _esc(value_text), tone, w, _esc(value_text))
    )


# ───────────────────────── promoção para prod (includes + arquivamento) ─────────────────────────

_PROMO_RE = re.compile(r"promov", re.I)
_PROD_RE = re.compile(r"\bprod", re.I)


def _is_promo_reco(reco):
    """True quando a reco é uma promoção para produção (dev → prod)."""
    if not isinstance(reco, dict):
        return False
    if reco.get("promo") is True:
        return True
    if str(reco.get("tipo") or "").strip().lower() in ("promo", "promocao", "promoção", "promover-prod"):
        return True
    txt = "%s %s" % (reco.get("texto") or "", reco.get("id") or "")
    return bool(_PROMO_RE.search(txt) and _PROD_RE.search(txt))


def project_done_ids(proj, exclude=()):
    """Ids de cards done (não arquivados) do projeto, derivados do kanban.db.

    Projeto com tenant: tasks.tenant == tenant.
    Projeto sem tenant (ex.: portfólio): tenant == slug e/ou workspace_path
    contendo proj['kanban_workspace'] (ex.: marcelinosandroni.github.io).
    Cards de recomendação do painel (idempotency_key 'painel-reco-*') e os ids
    em `exclude` ficam de fora.
    """
    slug = str(proj.get("slug") or "").strip()
    tenant = str(proj.get("tenant") or "").strip()
    ws_match = str(proj.get("kanban_workspace") or "").strip()
    ex = {str(x).strip() for x in (exclude or ()) if str(x).strip()}
    rows = []
    try:
        con = db_connect()
    except Exception:  # noqa: BLE001
        return []
    try:
        base = ("SELECT id, COALESCE(completed_at, created_at) AS ts FROM tasks "
                "WHERE status = 'done' AND COALESCE(idempotency_key, '') NOT LIKE 'painel-reco-%' ")
        if tenant:
            rows = list(con.execute(base + "AND tenant = ? ORDER BY ts DESC, id", (tenant,)))
        else:
            if slug:
                rows += list(con.execute(base + "AND tenant = ? ORDER BY ts DESC, id", (slug,)))
            if ws_match:
                rows += list(con.execute(
                    base + "AND (tenant IS NULL OR tenant = '') AND workspace_path LIKE ? "
                    "ORDER BY ts DESC, id", ("%" + ws_match + "%",)))
    except Exception:  # noqa: BLE001
        rows = []
    finally:
        try:
            con.close()
        except Exception:  # noqa: BLE001
            pass
    seen = set()
    out = []
    for tid, _ts in rows:
        tid = str(tid or "").strip()
        if not tid or tid in seen or tid in ex or not TASK_ID_RE.match(tid):
            continue
        seen.add(tid)
        out.append(tid)
    return out




def archive_cards(ids):
    """Arquiva cards via `hermes kanban archive <ids...>` e confere no DB."""
    ids = [str(i or "").strip() for i in (ids or [])]
    ids = [i for i in dict.fromkeys(ids) if TASK_ID_RE.match(i)]
    if not ids:
        return True, ""
    rc, out = run_cli("kanban", "archive", *ids)
    if rc != 0:
        return False, "kanban archive falhou (rc=%s): %s" % (rc, _clean(out, 180))
    try:
        con = db_connect()
        rows = {r[0]: r[1] for r in con.execute(
            "SELECT id, status FROM tasks WHERE id IN (%s)" % ",".join("?" * len(ids)), ids)}
        con.close()
    except Exception as exc:  # noqa: BLE001
        return False, "falha ao conferir arquivamento: %s" % _clean(exc, 120)
    pending = [i for i in ids if rows.get(i) != "archived"]
    if pending:
        return False, "não arquivados: %s" % ", ".join(pending[:6])
    return True, ""




def _reco_state(reco):
    """Estado vivo da reco: pending|deferred|in_dev|blocked|awaiting_reapproval|approved|done.

    Deriva do kanban.db quando há task_id (card de melhoria): todo/ready/triage/
    running/review -> in_dev; blocked -> blocked; done -> awaiting_reapproval
    (o item volta pra aprovação do usuário). state approved/done é terminal.
    """
    st = str(reco.get("state") or "").strip().lower()
    if st in ("approved", "done"):
        return st
    tid = str(reco.get("task_id") or "").strip()
    if tid:
        tstatus = get_task_status(tid)
        if tstatus == "done":
            return "awaiting_reapproval"
        if tstatus == "blocked":
            return "blocked"
        if tstatus in ("todo", "ready", "triage", "running", "review"):
            return "in_dev"
    if st in ("in_dev", "awaiting_reapproval"):
        return st
    if reco.get("status") == "aprovada":
        return "approved"
    if reco.get("status") == "adiada":
        return "deferred"
    return "pending"


def _modal_id(ctx, key):
    """Id único e seguro de um modal de aprovação (ctx: b=faixa, c=card do projeto)."""
    k = re.sub(r"[^A-Za-z0-9_.-]", "-", str(key or ""))
    return "am-%s-%s" % (ctx, k)


def _card_changelog(tid):
    """Lê o card no kanban (ro): status, título, result e últimos comentários."""
    tid = str(tid or "").strip()
    if not tid:
        return None
    try:
        con = db_connect()
    except Exception:  # noqa: BLE001
        return None
    try:
        row = con.execute("SELECT status, COALESCE(title, ''), COALESCE(result, '') "
                          "FROM tasks WHERE id = ?", (tid,)).fetchone()
        if not row:
            return None
        comments = []
        try:
            for author, body in con.execute(
                "SELECT COALESCE(author, ''), body FROM task_comments WHERE task_id = ? "
                "ORDER BY id DESC LIMIT 3", (tid,)
            ):
                txt = _clean(re.sub(r"^\s*(BLOCKED|UNBLOCK)\s*:\s*", "", str(body or "")), 220)
                if txt:
                    comments.append((str(author or "-"), txt))
        except sqlite3.Error:
            pass
        return {"id": tid, "status": str(row[0] or ""), "title": str(row[1] or ""),
                "result": _clean(row[2] or "", 220), "comments": list(reversed(comments))}
    except Exception:  # noqa: BLE001
        return None
    finally:
        try:
            con.close()
        except Exception:  # noqa: BLE001
            pass




_CL_STOP = {
    "para", "com", "uma", "como", "mais", "pelo", "pela", "pelos", "pelas", "entre",
    "sobre", "depois", "antes", "quando", "onde", "tudo", "isso", "este", "esta",
    "esse", "essa", "aprovado", "aprovada", "usuário", "usuario", "painel", "rodar",
    "contra", "promover", "promoção", "promocao", "melhorar", "refinar", "incluir",
    "também", "tambem", "novo", "nova", "todos", "todas", "usando", "dentro",
}


def _cl_tokens(text):
    return {w for w in re.findall(r"[0-9A-Za-zÀ-ÿ_.-]{5,}", str(text or "").lower())
            if w not in _CL_STOP}


def _related_entregue(proj, reco):
    """Itens de 'entregue' do projeto que compartilham termo com o texto da reco."""
    mine = _cl_tokens(reco.get("texto") or "")
    if not mine:
        return []
    out = []
    for it in (proj or {}).get("entregue") or []:
        if isinstance(it, str) and (mine & _cl_tokens(it)):
            out.append(_clean(it, 220))
        if len(out) >= 3:
            break
    return out




def _blocked_changelog(b):
    """Changelog de um card blocked: motivo do bloqueio + comentários do card."""
    tid = str((b or {}).get("id") or "")
    items = [("card", "%s · blocked — %s" % (tid, _clean((b or {}).get("title") or "", 140)))]
    reason = _clean((b or {}).get("reason") or "", 220)
    if reason:
        who = str((b or {}).get("reason_author") or "")
        items.append(("motivo", reason + ((" · " + who) if who else "")))
    card = _card_changelog(tid)
    for author, body in (card or {}).get("comments", []):
        items.append(("comentário", "%s: %s" % (author, body)))
    return items


def _changelog_ul(items):
    if not items:
        return '<ul class="cl-list"><li class="cl-empty">sem mudanças registradas ainda</li></ul>'
    out = ['<ul class="cl-list">']
    for kind, text in items:
        out.append('<li class="cl-item"><span class="cl-kind">%s</span>'
                   '<span class="cl-text">%s</span></li>' % (_esc(kind), _esc(text)))
    out.append('</ul>')
    return "".join(out)


def _changelog_box(proj, reco, state=None):
    """<details> '📜 Changelog' com o que mudou neste item (sem libs, sem JS)."""
    rid = str(reco.get("id") or "")
    return (
        '<details class="cl-box" data-changelog-for="%s">'
        '<summary class="btn-ghost btn-changelog" title="Changelog = o que mudou neste item '
        '(entregue, includes, card do kanban e refinos pedidos)">📜 Changelog</summary>'
        '%s</details>' % (_esc(rid), _changelog_ul(_changelog_for(proj, reco, state)))
    )


def _blocked_changelog_box(b):
    tid = str((b or {}).get("id") or "")
    return (
        '<details class="cl-box" data-changelog-for="%s">'
        '<summary class="btn-ghost btn-changelog" title="Changelog = o que mudou neste item '
        '(motivo do bloqueio e últimos comentários do card)">📜 Changelog</summary>'
        '%s</details>' % (_esc(tid), _changelog_ul(_blocked_changelog(b)))
    )


# ─────────────── "O QUE TEM" nos cards blocked (changelog editorial) ───────────────
# painel-state.json: "card_changelogs": {"t_xxx": ["bullet curto", ...]}
# Se o card não tiver entry, faz fallback: bullets do último comentário do card
# ou do REPORT*.md no workspace do card. Sem nada -> a seção é omitida.

_MD_BULLET_RE = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+(.+?)\s*$")
_REPORT_NAME_RE = re.compile(r"(?i)^report.*\.md$")
_REPORT_SKIP_DIRS = {".git", "node_modules", ".next", "dist", "build", ".venv",
                     "venv", "__pycache__", ".turbo", "coverage", ".cache"}
WHAT_MAX_ITEMS = 8


def _clean_md_inline(s):
    """Tira marcação markdown inline (links, negrito, code) e normaliza o texto."""
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", str(s or ""))
    s = s.replace("**", "").replace("__", "").replace("`", "")
    return _clean(s, 150)


def _bullets_from_text(text, limit=6):
    """Extrai linhas de bullet markdown (`- `, `* `, `• `, `1. `) de um texto."""
    out = []
    for line in str(text or "").splitlines():
        m = _MD_BULLET_RE.match(line)
        if not m:
            continue
        txt = _clean_md_inline(m.group(1))
        if len(txt) < 3 or txt in out:
            continue
        out.append(txt)
        if len(out) >= limit:
            break
    return out


def _normalize_what_entry(entry):
    """Normaliza a entry de card_changelogs -> (lista de bullets, report explícito)."""
    items, report = [], ""
    if isinstance(entry, dict):
        report = str(entry.get("report") or entry.get("relatorio") or "").strip()
        entry = (entry.get("items") or entry.get("bullets")
                 or entry.get("changelog") or entry.get("o_que_tem") or [])
    if isinstance(entry, str):
        entry = [entry]
    if isinstance(entry, list):
        for x in entry:
            if isinstance(x, dict):
                x = x.get("text") or x.get("texto") or x.get("label") or ""
            txt = _clean_md_inline(x)
            if txt and txt not in items:
                items.append(txt)
            if len(items) >= WHAT_MAX_ITEMS:
                break
    return items, report


def _find_report_in(workspace):
    """Acha REPORT*.md dentro do workspace (raso primeiro; ignora dirs pesados)."""
    if not workspace:
        return None
    ws = os.path.realpath(os.path.expanduser(str(workspace)))
    if not os.path.isdir(ws):
        return None
    base_depth = ws.rstrip("/").count("/")
    best = None
    for root, dirs, files in os.walk(ws):
        depth = root.rstrip("/").count("/") - base_depth
        if depth >= 3:
            dirs[:] = []
        else:
            dirs[:] = sorted(d for d in dirs
                             if d not in _REPORT_SKIP_DIRS
                             and not os.path.islink(os.path.join(root, d)))
        for name in sorted(files):
            if not _REPORT_NAME_RE.match(name):
                continue
            try:
                rp = os.path.realpath(os.path.join(root, name))
                if os.path.commonpath([rp, ws]) != ws or not os.path.getsize(rp) < 5 * 1024 * 1024:
                    continue
            except (OSError, ValueError):
                continue
            cand = (depth, rp)
            if best is None or cand < best:
                best = cand
    return best[1] if best else None


def _card_report_path(tid):
    """REPORT*.md do card (workspace_path no kanban.db), cacheado por 60 s."""
    tid = str(tid or "").strip()
    if not tid:
        return None

    def find():
        ws = ""
        try:
            con = db_connect()
            row = con.execute("SELECT workspace_path FROM tasks WHERE id = ?", (tid,)).fetchone()
            con.close()
            ws = str((row[0] if row else "") or "")
        except Exception:  # noqa: BLE001
            return None
        return _find_report_in(ws)

    try:
        return cached("report:%s" % tid, 60, find)
    except Exception:  # noqa: BLE001
        return None


def _card_last_comment(tid):
    """Último comentário cru do card (mantém quebras de linha p/ achar bullets)."""
    tid = str(tid or "").strip()
    if not tid:
        return ""
    try:
        con = db_connect()
        row = con.execute(
            "SELECT body FROM task_comments WHERE task_id = ? ORDER BY id DESC LIMIT 1",
            (tid,)).fetchone()
        con.close()
        return str(row[0] or "") if row else ""
    except Exception:  # noqa: BLE001
        return ""


def _card_what(b, card_changelogs=None, base="/painel/"):
    """Devolve (bullets, href_do_relatorio) para a seção 'O QUE TEM' de um blocked."""
    tid = str((b or {}).get("id") or "").strip()
    entry = None
    if isinstance(card_changelogs, dict):
        entry = card_changelogs.get(tid)
    items, explicit_report = _normalize_what_entry(entry)
    if not items:
        # fallback 1: bullets do último comentário do card (texto cru do banco)
        items = _bullets_from_text(_card_last_comment(tid), limit=6)
        if not items:
            items = _bullets_from_text((b or {}).get("reason") or "", limit=6)
    report_path = None
    if explicit_report and explicit_report.startswith(("http://", "https://")):
        href = explicit_report
    else:
        report_path = _card_report_path(tid)
        href = ("%sreport/%s" % (base, urllib.parse.quote(tid, safe=""))) if report_path else ""
    if not items and report_path:
        # fallback 2: bullets do REPORT*.md do workspace
        try:
            with open(report_path, "r", encoding="utf-8", errors="replace") as fh:
                items = _bullets_from_text(fh.read(200000), limit=6)
        except OSError:
            items = []
    if not items:
        return [], ""
    return items[:WHAT_MAX_ITEMS], href


def _what_html(b, card_changelogs, base):
    """Seção 'O QUE TEM' com bullets (e link do relatório se houver); '' se nada."""
    try:
        items, href = _card_what(b, card_changelogs, base)
    except Exception:  # noqa: BLE001
        return ""
    if not items:
        return ""
    lis = "".join('<li>%s</li>' % _esc(x) for x in items)
    link = ""
    if href:
        link = ('<a class="what-report" href="%s" target="_blank" rel="noopener noreferrer" '
                'title="Abrir o relatório completo em nova aba">📄 Ver relatório completo</a>'
                % _esc(href))
    return ('<div class="what-box" aria-label="O que tem neste card">'
            '<div class="what-title">O QUE TEM</div>'
            '<ul class="what-list">%s</ul>%s</div>' % (lis, link))


def _project_dev_url(proj):
    """URL dev do projeto (link com label 'dev'); '' se não houver."""
    for lk in (proj or {}).get("links") or []:
        if isinstance(lk, dict) and "dev" in str(lk.get("label") or "").lower():
            url = str(lk.get("url") or "").strip()
            if url.startswith(("http://", "https://")):
                return url
    return ""


def _looks_dev(url, label=""):
    if not str(url or "").startswith(("http://", "https://")):
        return False
    host = (urllib.parse.urlparse(str(url)).hostname or "").lower()
    return host.startswith("dev.") or ".dev." in host or "dev" in str(label or "").lower()


def _dev_url(proj, reco=None):
    """URL do ambiente dev: link 'dev' do projeto; senão a url da reco (se for dev)."""
    url = _project_dev_url(proj)
    if url:
        return url
    if isinstance(reco, dict):
        u = str(reco.get("url") or "").strip()
        if _looks_dev(u, reco.get("label")):
            return u
        for lk in reco.get("links") or []:
            if isinstance(lk, dict) and _looks_dev(lk.get("url"), lk.get("label")):
                return str(lk.get("url")).strip()
    return ""


def _dev_link(proj, reco=None):
    """Botão '↗ Abrir em dev' (nova aba); omitido quando não há url dev."""
    url = _dev_url(proj, reco)
    if not url:
        return ""
    return ('<a class="btn-ghost btn-dev" href="%s" target="_blank" rel="noopener noreferrer" '
            'title="Abrir em dev = validar no ambiente dev">↗ Abrir em dev</a>' % _esc(url))


# ─────────────── Validar ↗ nos cards blocked (ambiente DEV / asset) ───────────────
# painel-state.json: "validate_urls": {"t_xxx": "https://…" | {"url": "…",
#   "label": "…", "extra": "…"|["…"], "extra_label": "…"}}
# Fallback quando o card não tem validate_urls: asset/design servido pelo painel
# (/painel/img/<path> em pasta permitida > /painel/report/<tid>), senão por tenant
# (milife: preview milife-*.vercel.app do card > dev do projeto > mapa padrão).

VALIDATE_TENANT_URLS = {
    "portfolio": "https://dev.marcelinosandroni.com/pt-br",
    "mimoney": "https://mimoney.dev.marcelinosandroni.com",
    "consigport": "https://consigport.dev.marcelinosandroni.com",
    "sdd-ai-stack": "https://github.com/marcelinosandroni/sdd-ai-stack",
    "prato-cheio": "https://pratocheio.marcelinosandroni.com",
    "vozes": "https://vozes.marcelinosandroni.com",
}
VALIDATE_TENANT_EXTRA = {
    "consigport": [("payrollhub dev", "https://payrollhub.dev.marcelinosandroni.com")],
}
MILIFE_PREVIEW_RE = re.compile(
    r"https://milife-[a-z0-9][a-z0-9.-]*\.vercel\.app(?:/[^\s`'\"<>)\]]*)?", re.I)
_ASSET_MENTION_RE = re.compile(
    r"(?i)(?:\.(?:png|jpe?g|webp|gif|pdf|svg|zip|fig)\b"
    r"|\bdesign\b|\basset(?:s)?\b|\bimagem(?:ns)?\b|\bscreenshot(?:s)?\b|\bmockup\b)")
_IMG_MENTION_RE = re.compile(r"(?i)((?:[\w.-]+/)*[\w.-]+\.(?:png|jpe?g|webp|gif))")
_MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")


def _valid_http(url):
    u = str(url or "").strip()
    return u if u.startswith(("http://", "https://")) else ""


def _validate_entry_from(obj):
    """Normaliza string/dict -> {"url", "label", "extra": [(label, url)]} ou None."""
    if isinstance(obj, str):
        u = _valid_http(obj)
        return {"url": u, "label": "", "extra": []} if u else None
    if not isinstance(obj, dict):
        return None
    u = _valid_http(obj.get("url") or obj.get("validate_url"))
    if not u:
        return None
    extra = []
    raw_extra = obj.get("extra", obj.get("validate_extra"))
    if isinstance(raw_extra, str):
        raw_extra = [raw_extra]
    if isinstance(raw_extra, list):
        for x in raw_extra:
            if isinstance(x, dict):
                eu = _valid_http(x.get("url"))
                if eu:
                    extra.append((str(x.get("label") or eu), eu))
            else:
                eu = _valid_http(x)
                if eu:
                    extra.append((str(obj.get("extra_label") or eu), eu))
    return {"url": u, "label": str(obj.get("label") or ""), "extra": extra}


def _card_validate_text(b):
    """Texto do card para detectar preview/asset: título + motivo (último comentário)."""
    b = b or {}
    return "%s\n%s" % (b.get("title") or "", b.get("reason") or "")


def _card_preview_url(tid, b):
    """URL milife-*.vercel.app válida achada no card (título, motivo, comentários, REPORT)."""
    texts = [_card_validate_text(b)]
    tid = str(tid or "").strip()
    if tid:
        texts.append(_card_last_comment(tid))
        rp = _card_report_path(tid)
        if rp:
            try:
                with open(rp, "r", encoding="utf-8", errors="replace") as fh:
                    texts.append(fh.read(20000))
            except OSError:
                pass
    for txt in texts:
        m = MILIFE_PREVIEW_RE.search(txt or "")
        if m:
            return m.group(0).rstrip(".,;:")
    return ""


def _card_is_asset(b):
    return bool(_ASSET_MENTION_RE.search(_card_validate_text(b)))


def _card_asset_url(tid, b, base):
    """URL de asset servido pelo painel: img em pasta permitida > report do card."""
    txt = _card_validate_text(b)
    cands = [m.group(1) for m in _IMG_MENTION_RE.finditer(txt)]
    for m in _MD_LINK_RE.finditer(txt):
        t = m.group(1).strip()
        if t.lower().split("?")[0].endswith((".png", ".jpg", ".jpeg", ".webp", ".gif")):
            cands.append(t)
    for rel in cands:
        variants = [rel, rel[len("prints/"):] if rel.lower().startswith("prints/") else ""]
        for v in variants:
            if v and resolve_img(v)[0]:
                return "%simg/%s" % (base, urllib.parse.quote(v, safe="/"))
    if tid and _card_report_path(tid):
        return "%sreport/%s" % (base, urllib.parse.quote(str(tid), safe=""))
    return ""


def _resolve_blocked_validate(tid, b, proj, validate_urls, base):
    """Alvo do Validar ↗ de um card blocked.

    Prioridade: (1) validate_urls[tid] no painel-state.json; (2) asset/design
    (imagem em pasta permitida > report do card); (3) tenant: preview milife
    achado no card > dev do projeto > mapa padrão por tenant; (4) só report
    do card (vira '📄 Ver relatório'). Sem nada -> None (botão omitido).
    """
    tid = str(tid or "").strip()
    if isinstance(validate_urls, dict) and tid in validate_urls:
        ent = _validate_entry_from(validate_urls.get(tid))
        if ent:
            return dict(ent, report_only=False)
    tenant = str((b or {}).get("tenant") or "").strip()
    if _card_is_asset(b):
        aurl = _card_asset_url(tid, b, base)
        if aurl:
            return {"url": aurl, "label": "asset do card", "extra": [], "report_only": False}
    if tenant == "milife":
        url = _card_preview_url(tid, b) or _project_dev_url(proj) or ""
    else:
        url = VALIDATE_TENANT_URLS.get(tenant) or _project_dev_url(proj) or ""
    if url:
        return {"url": url,
                "label": "preview milife" if tenant == "milife" else "ambiente dev",
                "extra": list(VALIDATE_TENANT_EXTRA.get(tenant) or []),
                "report_only": False}
    if tid and _card_report_path(tid):
        return {"url": "%sreport/%s" % (base, urllib.parse.quote(tid, safe="")),
                "label": "relatório do card", "extra": [], "report_only": True}
    return None


def _validate_html(target, tid=""):
    """Botão Validar ↗ (+ extras) ou '📄 Ver relatório' (fallback sem url dev)."""
    if not target:
        return ""
    url = target["url"]
    if target.get("report_only"):
        return ('<a class="btn-ghost btn-report" href="%s" target="_blank" rel="noopener noreferrer" '
                'title="%s">📄 Ver relatório</a>'
                % (_esc(url), _esc("Ver o relatório do card %s em nova aba" % tid)))
    label = target.get("label") or ""
    out = ['<a class="btn-validate" href="%s" target="_blank" rel="noopener noreferrer" '
           'data-validate-for="%s" title="%s">Validar ↗</a>'
           % (_esc(url), _esc(tid), _esc("Validar = abre %s em nova aba" % (label or url)))]
    for elabel, eurl in target.get("extra") or []:
        out.append('<a class="btn-ghost btn-validate-extra" href="%s" target="_blank" '
                   'rel="noopener noreferrer" title="%s">%s ↗</a>'
                   % (_esc(eurl), _esc(eurl), _esc(elabel)))
    return "".join(out)


def _refine_toggle(rid, awaiting=False):
    """ÚNICO botão de refino: '✏️ Refinar' (abre a caixa de texto inline via JS)."""
    label = "✏️ Refinar de novo" if awaiting else "✏️ Refinar"
    return (
        '<button class="btn-ghost btn-refine" type="button" data-refine-toggle="%s" '
        'aria-expanded="false" title="Refinar = volta para o dev com seu texto e depois '
        'retorna para sua aprovação">%s</button>' % (_esc(rid), label)
    )


def _refine_box(base, rid, action="refine", placeholder=None):
    """Caixa de texto inline (escondida até clicar em Refinar)."""
    if placeholder is None:
        placeholder = ("O que você quer refinar neste item? (volta para o dev com seu texto "
                       "e retorna para sua aprovação)")
    return (
        '<div class="refine-box" data-refine-for="%s" hidden>'
        '<form method="post" action="%s%s" class="refine-form" '
        'onsubmit="var b=this.querySelector(\'button[type=submit]\');if(b){b.disabled=true;b.textContent=\'enviando…\';}">'
        '<input type="hidden" name="id" value="%s">'
        '<textarea name="text" rows="2" maxlength="2000" required '
        'placeholder="%s"></textarea>'
        '<div class="refine-actions">'
        '<button class="btn-approve" type="submit">Enviar</button>'
        '<button class="btn-ghost" type="button" data-refine-cancel="%s">Cancelar</button>'
        '</div></form></div>'
        % (_esc(rid), _esc(base), _esc(action), _esc(rid), _esc(placeholder), _esc(rid))
    )


def _reco_forms(base, rid, mode="pendente"):
    """Botões de uma reco (o Aprovar abre o modal e fica em _reco_actions).

    mode: pending|pendente | adiada|deferred | awaiting_reapproval.
    """
    out = []
    if mode in ("pendente", "pending", "awaiting_reapproval"):
        awaiting = mode == "awaiting_reapproval"
        out.append(_refine_toggle(rid, awaiting=awaiting))
        if not awaiting:
            out.append(
                '<form class="inline" method="post" action="%sdefer-reco">'
                '<input type="hidden" name="id" value="%s"><input type="hidden" name="action" value="adiar">'
                '<button class="btn-ghost" type="submit" title="Adiar = tira de aguardando você e deixa para depois">Adiar</button></form>'
                % (_esc(base), _esc(rid))
            )
    elif mode in ("adiada", "deferred"):
        out.append(
            '<form class="inline" method="post" action="%sdefer-reco">'
            '<input type="hidden" name="id" value="%s"><input type="hidden" name="action" value="reabrir">'
            '<button class="btn-ghost" type="submit">Reabrir</button></form>'
            % (_esc(base), _esc(rid))
        )
    return "".join(out)


def _approve_button(base, rid, awaiting, ctx="c"):
    """Botão Aprovar: só abre o modal (com o changelog); o POST é o Confirmar."""
    label = "✅ Aprovar" if awaiting else "✅ Aprovar e criar card"
    title = ("Aprovar = aceita o card concluído e segue (não cria outro card) — abre o "
             "changelog antes de confirmar") if awaiting else (
             "Aprovar = aprova e segue (cria o card no kanban do projeto) — abre o "
             "changelog antes de confirmar")
    return ('<button class="btn-approve" type="button" data-modal-open="%s" aria-haspopup="dialog" '
            'title="%s">%s</button>' % (_esc(_modal_id(ctx, rid)), _esc(title), label))


def _approve_modal(proj, reco, base, ctx="c"):
    """Modal de aprovação: changelog do item visível ANTES de confirmar."""
    rid = str(reco.get("id") or "")
    short = str(reco.get("short") or rid)
    state = _reco_state(reco)
    mid = _modal_id(ctx, rid)
    awaiting = state == "awaiting_reapproval"
    head = "✅ Aprovar" if awaiting else "✅ Aprovar e criar card"
    hint = ("Aprovar = aceita o card concluído e segue (não cria outro card)."
            if awaiting else
            "Aprovar = aprova e segue: cria o card no kanban do projeto.")
    return (
        '<div class="modal-backdrop" id="%s" data-modal hidden>'
        '<div class="modal" role="dialog" aria-modal="true" aria-labelledby="%s-t" tabindex="-1">'
        '<div class="modal-head"><h2 id="%s-t">%s · %s · %s</h2>'
        '<button type="button" class="btn-ghost modal-x" data-modal-close aria-label="fechar modal">✕</button></div>'
        '<p class="modal-text">%s</p><p class="modal-hint">%s</p>'
        '<div class="modal-sub">📜 changelog — o que mudou neste item</div>'
        '<div class="modal-cl">%s</div>'
        '<form class="modal-actions" method="post" action="%sapprove-reco" '
        'onsubmit="var b=this.querySelector(\'button[type=submit]\');if(b){b.disabled=true;b.textContent=\'aprovando…\';}">'
        '<input type="hidden" name="id" value="%s">'
        '<button class="btn-approve" type="submit">Confirmar aprovação</button>'
        '<button class="btn-ghost" type="button" data-modal-close>Cancelar</button></form>'
        '</div></div>'
        % (_esc(mid), _esc(mid), _esc(mid), _esc(head), _esc(short),
           _esc(proj.get("name") or proj.get("slug") or ""),
           _esc(reco.get("texto") or ""), _esc(hint),
           _changelog_ul(_changelog_for(proj, reco, state)), _esc(base), _esc(rid))
    )


def _blocked_modal(b, base):
    """Modal de aprovação de um card blocked: motivo + changelog antes de confirmar."""
    tid = str((b or {}).get("id") or "")
    mid = _modal_id("b", tid)
    return (
        '<div class="modal-backdrop" id="%s" data-modal hidden>'
        '<div class="modal" role="dialog" aria-modal="true" aria-labelledby="%s-t" tabindex="-1">'
        '<div class="modal-head"><h2 id="%s-t">✅ Aprovar e desbloquear · %s</h2>'
        '<button type="button" class="btn-ghost modal-x" data-modal-close aria-label="fechar modal">✕</button></div>'
        '<p class="modal-text">%s</p>'
        '<p class="modal-hint">Aprovar = desbloqueia o card e o dev segue.</p>'
        '<div class="modal-sub">📜 changelog — o que mudou neste item</div>'
        '<div class="modal-cl">%s</div>'
        '<form class="modal-actions" method="post" action="%sapprove" '
        'onsubmit="var b=this.querySelector(\'button[type=submit]\');if(b){b.disabled=true;b.textContent=\'desbloqueando…\';}">'
        '<input type="hidden" name="id" value="%s">'
        '<button class="btn-approve" type="submit">Confirmar aprovação</button>'
        '<button class="btn-ghost" type="button" data-modal-close>Cancelar</button></form>'
        '</div></div>'
        % (_esc(mid), _esc(mid), _esc(mid), _esc(tid), _esc((b or {}).get("title") or ""),
           _changelog_ul(_blocked_changelog(b)), _esc(base), _esc(tid))
    )


def _reco_actions(base, reco, state, proj=None, ctx="c"):
    """Ações por estado. Aprovar abre o modal (changelog antes de confirmar);
    em dev/blocked não há Aprovar — só acompanhar (se url)."""
    rid = reco.get("id") or ""
    if state in ("pending", "awaiting_reapproval"):
        awaiting = state == "awaiting_reapproval"
        return (_approve_button(base, rid, awaiting, ctx=ctx)
                + _validate_links(reco)
                + _dev_link(proj, reco)
                + _reco_forms(base, rid, state))
    if state == "deferred":
        return _reco_forms(base, rid, "adiada")
    if state in ("in_dev", "blocked"):
        url = str(reco.get("url") or "").strip()
        if url.startswith(("http://", "https://")):
            return ('<a class="btn-ghost" href="%s" target="_blank" rel="noopener noreferrer" '
                    'title="acompanhar no ambiente dev">Acompanhar ↗</a>' % _esc(url))
    return ""


def _validate_links(reco):
    """Botão 'Validar / abrir' (nova aba) quando a reco tem url/label; links extras opcionais."""
    out = []
    url = str(reco.get("validate_url") or reco.get("url") or "").strip()
    if url.startswith(("http://", "https://")):
        out.append('<a class="btn-validate" href="%s" target="_blank" rel="noopener noreferrer" '
                   'title="%s">Validar / abrir ↗</a>'
                   % (_esc(url), _esc(reco.get("label") or url)))
    _vextra = reco.get("validate_extra")
    if isinstance(_vextra, str):
        _vextra = [_vextra]
    for _eu in (_vextra or []):
        _eu = str(_eu or "").strip()
        if _eu.startswith(("http://", "https://")):
            out.append('<a class="btn-ghost" href="%s" target="_blank" rel="noopener noreferrer" '
                       'title="%s">↗</a>' % (_esc(_eu), _esc(_eu)))
    for lk in reco.get("links") or []:
        if not isinstance(lk, dict):
            continue
        lurl = str(lk.get("url") or "").strip()
        if lurl.startswith(("http://", "https://")):
            out.append('<a class="btn-ghost" href="%s" target="_blank" rel="noopener noreferrer" '
                       'title="%s">%s ↗</a>'
                       % (_esc(lurl), _esc(lurl), _esc(lk.get("label") or lurl)))
    return "".join(out)


def _reco_short_codes(projects):
    """Map rid -> código curto estável (badge). Usa reco['short']; senão R-N global."""
    codes = {}
    n = 0
    for p in projects or []:
        if not isinstance(p, dict):
            continue
        for r in p.get("recos") or []:
            if not isinstance(r, dict):
                continue
            n += 1
            rid = str(r.get("id") or "")
            short = str(r.get("short") or "").strip()
            codes[rid] = short or ("R-%d" % n)
    return codes




def _render_reco_item(proj, reco, base, in_banner=False, short=None):
    rid = reco.get("id") or ""
    short = short or reco.get("short") or rid
    state = _reco_state(reco)
    prio = str(reco.get("prioridade") or "media")
    tid = str(reco.get("task_id") or "").strip()
    out = []
    out.append('<div class="att-item reco" data-reco="%s" data-short="%s" data-state="%s">'
               % (_esc(rid), _esc(short), _esc(state)))
    out.append('  <div class="att-top">')
    out.append('    <span class="idbadge mono copyable" role="button" tabindex="0" data-copy="%s" '
               'title="id da recomendação %s · clique para copiar">%s</span>'
               % (_esc(rid), _esc(rid), _esc(short)))
    out.append('    <span class="chip">%s</span>' % _esc(proj.get("name") or proj.get("slug")))
    out.append('    <span class="pill prio-%s">%s</span>' % (_esc(prio), _esc(prio)))
    if state == "in_dev":
        out.append('    <span class="idbadge dev mono copyable" role="button" tabindex="0" '
                   'data-copy="%s" title="card em dev no kanban · clique para copiar">EM DEV · %s</span>'
                   % (_esc(tid), _esc(tid or "?")))
    elif state == "awaiting_reapproval":
        out.append('    <span class="pill ok">PRONTO — aguardando sua aprovação</span>')
        if tid:
            out.append('    <span class="idbadge tid mono copyable" role="button" tabindex="0" '
                       'data-copy="%s" title="task id (kanban) · clique para copiar">%s</span>'
                       % (_esc(tid), _esc(tid)))
    elif state == "blocked":
        out.append('    <span class="idbadge tid mono copyable" role="button" tabindex="0" '
                   'data-copy="%s" title="card blocked no kanban · clique para copiar">BLOCKED · %s</span>'
                   % (_esc(tid or "?"), _esc(tid or "?")))
    elif state == "approved":
        out.append('    <span class="pill ok">aprovada · card <span class="mono">%s</span></span>'
                   % _esc(reco.get("card_id") or tid or "?"))
    elif state == "done":
        out.append('    <span class="pill ok">concluída</span>')
        if reco.get("archived_ids"):
            out.append('    <span class="chip">%d arquivados</span>' % len(reco["archived_ids"]))
    elif state == "deferred":
        out.append('    <span class="pill wait">adiada</span>')
    out.append('  </div>')
    out.append('  <div class="att-text">%s</div>' % _esc(reco.get("texto") or ""))
    incl_html = _includes_html(proj, reco)
    if incl_html:
        out.append('  <div class="att-incl-wrap">%s</div>' % incl_html)
    actions = _reco_actions(base, reco, state, proj=proj, ctx="c")
    if actions:
        out.append('  <div class="att-actions">%s</div>' % actions)
    if state in ("pending", "awaiting_reapproval"):
        out.append('  ' + _refine_box(base, rid))
    if state in ("pending", "awaiting_reapproval", "in_dev", "blocked"):
        out.append('  ' + _changelog_box(proj, reco, state))
    if state in ("pending", "awaiting_reapproval"):
        out.append('  ' + _approve_modal(proj, reco, base, ctx="c"))
    out.append('</div>')
    return "\n".join(out)


def _render_reco_row(proj, reco, base, short=None):
    """Linha compacta de reco na faixa de atenção (texto + ações na mesma linha)."""
    rid = reco.get("id") or ""
    short = short or reco.get("short") or rid
    prio = str(reco.get("prioridade") or "media")
    state = _reco_state(reco)
    tid = str(reco.get("task_id") or "").strip()
    extra = ""
    if state == "awaiting_reapproval":
        extra = '<span class="pill ok">PRONTO — aguardando sua aprovação</span>'
        if tid:
            extra += ('<span class="idbadge tid mono copyable" role="button" tabindex="0" '
                      'data-copy="%s" title="task id (kanban) · clique para copiar">%s</span>'
                      % (_esc(tid), _esc(tid)))
    actions = _reco_actions(base, reco, state, proj=proj, ctx="b")
    refine = _refine_box(base, rid) if state in ("pending", "awaiting_reapproval") else ""
    changelog = (_changelog_box(proj, reco, state)
                 if state in ("pending", "awaiting_reapproval", "in_dev", "blocked") else "")
    modal = (_approve_modal(proj, reco, base, ctx="b")
             if state in ("pending", "awaiting_reapproval") else "")
    incl_html = _includes_html(proj, reco, cls="att-includes row-includes")
    return (
        '<div class="att-row" data-reco="%s" data-short="%s" data-state="%s">'
        '<span class="idbadge mono copyable" role="button" tabindex="0" data-copy="%s" '
        'title="id da recomendação %s · clique para copiar">%s</span>'
        '<span class="chip">%s</span>'
        '<span class="pill prio-%s">%s</span>%s'
        '<span class="att-rowtext">%s</span>%s'
        '<span class="att-rowacts">%s</span>%s%s%s'
        '</div>' % (_esc(rid), _esc(short), _esc(state),
                    _esc(rid), _esc(rid), _esc(short),
                    _esc(proj.get("name") or proj.get("slug")),
                    _esc(prio), _esc(prio), extra,
                    _esc(reco.get("texto") or ""), incl_html, actions, refine,
                    changelog, modal)
    )


def _fmt_dur(seconds):
    """Duração curta: 45s · 12m · 1h 05m · 2d 3h."""
    try:
        s = max(0, int(seconds))
    except Exception:  # noqa: BLE001
        return "—"
    if s < 60:
        return "%ds" % s
    m = s // 60
    if m < 60:
        return "%dm" % m
    h, m = divmod(m, 60)
    if h < 24:
        return "%dh %02dm" % (h, m)
    d, h = divmod(h, 24)
    return "%dd %dh" % (d, h)


def _elapsed_since(ts, now_ts=None):
    try:
        s = max(0, int((now_ts if now_ts is not None else time.time()) - float(ts)))
    except Exception:  # noqa: BLE001
        return "—"
    return _fmt_dur(s)


# ── progresso dos itens em execução (tempo da run / etapas explícitas) ──

def _run_pct(elapsed, max_runtime):
    """% do tempo da run atual (0-100). None se não há limite (não inventa)."""
    try:
        m = float(max_runtime or 0)
        e = float(elapsed or 0)
    except (TypeError, ValueError):
        return None
    if m <= 0:
        return None
    return max(0, min(100, int(round(100.0 * max(0.0, e) / m))))


def _run_tone(pct):
    """<60 verde (ok) · 60-85 amarelo (warn) · >85 vermelho (crit)."""
    if pct is None:
        return "ok"
    if pct > RUN_PCT_CRIT:
        return "crit"
    if pct >= RUN_PCT_WARN:
        return "warn"
    return "ok"


def _run_eta(elapsed, max_runtime):
    """('~Xm restante', False) ou ('estourou há Xm', True); (None, False) sem limite."""
    try:
        m = int(max_runtime or 0)
        e = int(elapsed or 0)
    except (TypeError, ValueError):
        return None, False
    if m <= 0:
        return None, False
    rem = m - e
    if rem <= 0:
        return "estourou há %s" % _fmt_dur(-rem), True
    return "~%s restante" % _fmt_dur(rem), False


def _clean_note(text, limit=150):
    s = str(text or "")
    s = re.sub(r"[*`#>]+", "", s)  # markdown (mantém _ de identificadores)
    s = " ".join(s.split())
    s = re.sub(r"^(BLOCKED|UNBLOCK)\s*:\s*", "", s, flags=re.I)
    if len(s) > limit:
        s = s[: limit - 1].rstrip() + "…"
    return s


def _norm_progress(val):
    """Normaliza progresso explícito: dict {pct, note} | número | string -> (pct, note)."""
    pct, note = None, None
    if isinstance(val, dict):
        try:
            if val.get("pct") is not None:
                pct = max(0, min(100, int(round(float(val["pct"])))))
        except (TypeError, ValueError):
            pct = None
        note = _clean_note(val.get("note")) or None
    elif isinstance(val, bool):
        pct, note = None, None
    elif isinstance(val, (int, float)):
        pct = max(0, min(100, int(round(float(val)))))
    elif isinstance(val, str):
        note = _clean_note(val) or None
    return pct, note


def _state_progress(data, task_id):
    """Campo opcional `progress` em painel-state.json: {task_id: {pct, note}}."""
    prog = (data or {}).get("progress") if isinstance(data, dict) else None
    if isinstance(prog, dict) and task_id:
        return _norm_progress(prog.get(task_id))
    return None, None


def _run_meta_progress(run):
    """Campo `progress` no metadata JSON da run (se existir)."""
    raw = (run or {}).get("metadata")
    if not raw:
        return None, None
    try:
        meta = json.loads(raw)
    except (TypeError, ValueError):
        return None, None
    if isinstance(meta, dict) and meta.get("progress") is not None:
        return _norm_progress(meta.get("progress"))
    return None, None


def _run_progress(r, run, data, now_ts):
    """Deriva pct/tom/ETA/nota de um item running. Só usa dados reais."""
    run = run or {}
    started = run.get("started_at") or r.get("started_at")
    try:
        maxrt = int(run.get("max_runtime") or r.get("max_runtime") or 0)
    except (TypeError, ValueError):
        maxrt = 0
    try:
        elapsed = max(0, int(float(now_ts) - float(started))) if started else 0
    except (TypeError, ValueError):
        elapsed = 0
    spct, snote = _state_progress(data, r.get("id"))
    mpct, mnote = _run_meta_progress(run)
    epct = spct if spct is not None else mpct
    note = snote or mnote
    note_author = ""
    if not note:
        c = r.get("last_comment") or {}
        try:
            age = int(float(now_ts) - float(c.get("created_at") or 0))
        except (TypeError, ValueError):
            age = -1
        body = _clean_note(c.get("body"))
        if body and 0 <= age <= RUN_NOTE_TTL:
            note = body
            note_author = " (%s · há %s)" % (c.get("author") or "?", _fmt_dur(age))
    pct_time = _run_pct(elapsed, maxrt)
    explicit = epct is not None
    pct = epct if explicit else pct_time
    eta_text, overdue = _run_eta(elapsed, maxrt)
    return {
        "pct": pct, "tone": _run_tone(pct), "explicit": explicit,
        "eta": eta_text, "overdue": overdue, "note": note or "",
        "note_author": note_author, "elapsed": elapsed, "max_runtime": maxrt,
        "started_at": started,
    }


def _parse_deleg_log(path, started_fallback=None):
    """Lê início/fim do transcript do subagent: (started_ts, última atividade, última tool)."""
    started_ts = started_fallback
    last = None
    last_tool = None
    try:
        with open(path, "rb") as fh:
            head = fh.read(1500).decode("utf-8", "replace")
            try:
                fh.seek(max(0, os.path.getsize(path) - 8192))
            except OSError:
                pass
            tail = fh.read().decode("utf-8", "replace")
    except OSError:
        return started_ts, None, None
    m = re.search(r"(?m)^started:\s*(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s*$", head)
    if m:
        try:
            started_ts = time.mktime(time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S"))
        except (ValueError, OverflowError):
            pass
    for line in tail.splitlines():
        mm = re.match(r"^(\d{2}:\d{2}:\d{2})\s+(\w+)\s+\|\s*(.*)$", line)
        if not mm:
            continue
        item = {"clock": mm.group(1), "kind": mm.group(2), "text": _clean(mm.group(3), 90)}
        last = item
        if mm.group(2) in ("tool", "assistant"):
            last_tool = item
    return started_ts, last, last_tool or last


def _brief_title(goal):
    """Título curto de um goal de delegate_task: campo 't' do BRIEF (mesmo truncado)."""
    goal = str(goal or "").strip()
    if goal.startswith("BRIEF "):
        body = goal[6:].strip()
        try:
            b = json.loads(body)
            if isinstance(b, dict) and b.get("t"):
                return str(b["t"])
        except ValueError:
            pass
        m = re.search(r'"t"\s*:\s*"((?:[^"\\]|\\.)*)"', body)
        if m:
            try:
                return str(json.loads('"%s"' % m.group(1)))
            except ValueError:
                return m.group(1)
    return goal or "subagent"


_RE_TITLE_TASK = re.compile(r"^TASK[-\s]?\d+(?:\.\d+)*\s*[—–-]\s*", re.I)
_RE_TITLE_REFINAR = re.compile(r"^Refinar:\s*R-\d+\s*[—–-]\s*", re.I)
_RE_TITLE_TENANT = re.compile(r"^(?:MiMoney|milife)(?:\s*[:—–-]\s*|\s+)", re.I)
_SHORT_TITLE_LIMIT = 44


def _short_title(text, limit=_SHORT_TITLE_LIMIT):
    """Título curto e legível (≤ limit chars): tira prefixo repetitivo, corta
    subtítulo depois de ' — '/' · ' e trunca em fronteira de palavra com '…'."""
    s = " ".join(str(text or "").split())
    if not s:
        return ""
    for rx in (_RE_TITLE_TASK, _RE_TITLE_REFINAR, _RE_TITLE_TENANT):
        s = rx.sub("", s, count=1).strip()
    if len(s) <= limit:
        return s
    for sep in (" — ", " – ", " · ", " - "):
        if sep in s:
            head = s.split(sep, 1)[0].strip()
            if len(head) >= 14:
                s = head
                break
    if len(s) > limit and ":" in s:
        head = s.split(":", 1)[0].strip()
        if len(head) >= 16:
            s = head
    if len(s) <= limit:
        return s
    cut = s[: limit - 1]
    if " " in cut:
        cut = cut[: cut.rfind(" ")]
    cut = cut.rstrip(" ,;:.-–—·+")
    return (cut or s[: limit - 1]) + "…"


def _dtitle_html(full):
    """<span class="dtitle"> com o título curto; completo em title (tooltip) + data-full."""
    full = _clean(full, 140)
    return ('<span class="dtitle" title="%s" data-full="%s">%s</span>'
            % (_esc(full), _esc(full), _esc(_short_title(full))))




# ──────────────── detalhamento por passos (timeline do item em andamento) ────────────────
# Fontes: kanban.db (events/runs/comments) + sessão do worker no state.db
# (~/.hermes/profiles/dev/state.db, linkada pelo evento owner_admitted) e, para
# subagentes, os transcripts live em DELEG_LIVE/<deleg>/task-N.log.
STEPS_GROUP_GAP = 60      # s: tool calls consecutivos até este intervalo viram 1 passo
STEPS_MAX = 16            # passos exibidos no resumo (resto em "ver tudo")
STEPS_ALL_CAP = 400       # teto de átomos no "ver tudo" (memória do JSON)
STATE_DB = os.environ.get("PAINEL_STATE_DB") or os.path.join(HERMES_HOME, "profiles", "dev", "state.db")
_DELEG_ID_RE = re.compile(r"^(deleg_[A-Za-z0-9_-]+)(?:#(\d+))?$")
_STEPS_ID_RE = re.compile(r"^[A-Za-z0-9_#.-]{1,80}$")
_STEPS_TOOL_ARG_RE = re.compile(r"^->\s*([A-Za-z_][\w]*)\s*\((.*)\)\s*$", re.S)


def _dur_txt(sec):
    """Duração compacta: 42s · 3m20s · 8m · 1h05m."""
    sec = max(0, int(round(float(sec or 0))))
    if sec < 60:
        return "%ds" % sec
    m, s = divmod(sec, 60)
    if m < 60:
        return ("%dm%ds" % (m, s)) if s else ("%dm" % m)
    h, m = divmod(m, 60)
    return ("%dh%02dm" % (h, m)) if m else ("%dh" % h)


def _clock(ts):
    try:
        return time.strftime("%H:%M", time.localtime(float(ts)))
    except (TypeError, ValueError, OverflowError):
        return "—"


def _num(v):
    try:
        f = float(v)
        return f if f > 0 else None
    except (TypeError, ValueError):
        return None


def _short_txt(s, n=68):
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[: n - 1].rstrip(" ,;:.-") + "…"


def _ro_connect(path):
    try:
        con = sqlite3.connect("file:%s?mode=ro" % path, uri=True, timeout=1.0)
        con.row_factory = sqlite3.Row
        return con
    except sqlite3.Error:
        return None


def _allowed_state_db(db_path):
    """Só aceita state.db de profile Hermes (ou o STATE_DB configurado)."""
    p = str(db_path or "")
    if not p or os.path.basename(p) != "state.db":
        return False
    rp = os.path.realpath(p)
    if rp == os.path.realpath(STATE_DB):
        return True
    root = os.path.realpath(os.path.join(HERMES_HOME, "profiles"))
    return rp.startswith(root + os.sep)


def _tool_summary(name, raw_args, fallback_text=""):
    """(label, sub) legível de uma tool call: comando/código/arquivo em ~60 chars."""
    args = {}
    if isinstance(raw_args, dict):
        args = raw_args
    elif raw_args:
        try:
            parsed = json.loads(raw_args)
            if isinstance(parsed, dict):
                args = parsed
        except (ValueError, TypeError):
            args = {}
    name = str(name or "tool")
    if name == "terminal":
        cmd = str(args.get("command") or "")
        if not cmd and fallback_text:
            m = re.search(r"\[terminal\] ran `([^`]*)`", str(fallback_text))
            if m:
                cmd = m.group(1)
        return (("terminal · " + _short_txt(cmd, 60)) if cmd else "terminal", "terminal")
    if name == "execute_code":
        code = str(args.get("code") or "")
        head = ""
        for ln in code.splitlines():
            t = ln.strip()
            if t.startswith("#") and t.lstrip("#").strip():
                head = t.lstrip("#").strip()
                break
            if t and not t.startswith("#"):
                break
        return (("código · " + _short_txt(head, 58)) if head else "código Python", "execute_code")
    if name in ("read_file", "write_file", "patch", "search_files"):
        verb = {"read_file": "ler", "write_file": "escrever", "patch": "editar",
                "search_files": "buscar"}[name]
        p = str(args.get("path") or args.get("pattern") or "?")
        base = os.path.basename(p.rstrip("/")) or p
        return ("%s %s" % (verb, _short_txt(base, 40)), name)
    if name.startswith("kanban_"):
        return (name.replace("_", " "), name)
    if name == "skill_view":
        return ("skill %s" % _short_txt(args.get("name") or "?", 40), name)
    if name == "delegate_task":
        return ("delegar: " + _short_txt(args.get("goal") or "subagent", 54), name)
    if name == "update_goal":
        return ("atualizar goal", name)
    if args:
        k, v = next(iter(args.items()))
        return ("%s(%s)" % (name, _short_txt(v, 46)), name)
    return (name, "")


def _session_atoms(session_id, db_path, now_ts):
    """Mensagens (dedupe) do worker no state.db → átomos {t, kind, label, sub}."""
    atoms = []
    path = db_path if _allowed_state_db(db_path) else STATE_DB
    if not session_id or not os.path.isfile(path):
        return atoms
    con = _ro_connect(path)
    if con is None:
        return atoms
    try:
        rows = con.execute(
            "SELECT id, role, tool_name, tool_call_id, content, tool_calls, timestamp "
            "FROM messages WHERE session_id=? ORDER BY timestamp, id", (session_id,)).fetchall()
    except sqlite3.Error:
        rows = []
    finally:
        con.close()
    calls = {}
    responded = set()
    seen = set()
    for r in rows:
        role = str(r["role"] or "")
        ts = _num(r["timestamp"])
        if ts is None:
            continue
        content = str(r["content"] or "")
        tc_raw = str(r["tool_calls"] or "")
        cids = []
        if role == "assistant" and tc_raw:
            try:
                tcs = json.loads(tc_raw)
            except ValueError:
                tcs = []
            if isinstance(tcs, list):
                for c in tcs:
                    if not isinstance(c, dict):
                        continue
                    cid = c.get("call_id") or c.get("id")
                    fn = c.get("function") if isinstance(c.get("function"), dict) else {}
                    if cid:
                        calls[cid] = (fn.get("name") or c.get("name"), fn.get("arguments") or c.get("arguments"), ts)
                        cids.append(cid)
        key = (role, round(ts, 2), str(r["tool_call_id"] or ""), tuple(cids), content[:80])
        if key in seen:
            continue
        seen.add(key)
        if role == "tool":
            cid = r["tool_call_id"]
            if cid:
                responded.add(cid)
            name, raw_args, call_ts = calls.get(cid, (None, None, None))
            nm = name or r["tool_name"] or "tool"
            label, sub = _tool_summary(nm, raw_args, content)
            # timestamp = quando a chamada foi FEITA (início do passo), não quando voltou
            atoms.append({"t": call_ts or ts, "kind": "tool", "label": label, "sub": sub or str(nm)})
        elif role == "assistant" and content.strip():
            txt = content.strip()
            if txt.startswith("[CONTEXT COMPACTION"):
                continue
            if "[OUT-OF-BAND USER MESSAGE" in txt:
                part = txt.split("[OUT-OF-BAND USER MESSAGE", 1)[1].split("]", 1)[-1].strip()
                atoms.append({"t": ts, "kind": "user", "label": "usuário · " + _short_txt(part, 90), "sub": ""})
            else:
                atoms.append({"t": ts, "kind": "think", "label": _short_txt(txt, 110), "sub": ""})
        elif role == "user":
            txt = content.strip()
            if not txt or txt.startswith("# Kanban task"):
                continue
            if txt.startswith("[OUT-OF-BAND USER MESSAGE"):
                part = txt.split("]", 1)[-1].strip()
                first = part.splitlines()[0] if part else ""
                atoms.append({"t": ts, "kind": "user", "label": "usuário (nota) · " + _short_txt(first, 84), "sub": ""})
            else:
                atoms.append({"t": ts, "kind": "user", "label": "usuário · " + _short_txt(txt, 90), "sub": ""})
    # tool calls ainda sem resposta (em curso agora): viram o passo atual com tempo decorrido
    for cid, (name, raw_args, call_ts) in calls.items():
        if cid in responded or not call_ts or (now_ts - call_ts) > 900:
            continue
        label, sub = _tool_summary(name, raw_args, "")
        atoms.append({"t": call_ts, "kind": "tool", "label": label, "sub": sub or str(name or "tool")})
    return atoms


def _group_atoms(atoms, end_t):
    """Agrupa tool calls consecutivas (gap <= STEPS_GROUP_GAP) em passos; cada
    item ganha dur_s/dur_txt até o próximo passo (o último até end_t)."""
    atoms = sorted(atoms, key=lambda a: (a["t"], 0 if a["kind"] == "tool" else 1))
    groups = []
    cur = None
    for a in atoms:
        if a["kind"] == "tool":
            if cur and cur["kind"] == "tool" and (a["t"] - cur["last_t"]) <= STEPS_GROUP_GAP and len(cur["items"]) < 24:
                cur["items"].append(a)
                cur["last_t"] = a["t"]
                continue
            cur = {"kind": "tool", "t": a["t"], "last_t": a["t"], "items": [a]}
            groups.append(cur)
            continue
        cur = None
        groups.append({"kind": a["kind"], "t": a["t"], "last_t": a["t"], "items": [a]})
    out = []
    for i, g in enumerate(groups):
        nxt = groups[i + 1]["t"] if i + 1 < len(groups) else end_t
        d = max(0.0, float(nxt) - float(g["t"]))
        first = g["items"][0]
        n = len(g["items"])
        sub = first.get("sub") or ""
        label = first["label"]
        if g["kind"] == "tool" and n > 1:
            names = {}
            for it in g["items"]:
                nm = it.get("sub") or "tool"
                names[nm] = names.get(nm, 0) + 1
            label = "%s + %d" % (label, n - 1)
            sub = " · ".join("%s ×%d" % (k, v) for k, v in sorted(names.items(), key=lambda kv: (-kv[1], kv[0])))
        out.append({"t": g["t"], "clock": _clock(g["t"]), "dur_s": int(round(d)),
                    "dur_txt": _dur_txt(d), "kind": g["kind"], "label": label,
                    "sub": sub, "n": n})
    return out


def _atoms_flat(atoms, end_t):
    atoms = sorted(atoms, key=lambda a: a["t"])
    out = []
    for i, a in enumerate(atoms):
        nxt = atoms[i + 1]["t"] if i + 1 < len(atoms) else end_t
        d = max(0.0, float(nxt) - float(a["t"]))
        out.append({"t": a["t"], "clock": _clock(a["t"]), "dur_s": int(round(d)),
                    "dur_txt": _dur_txt(d), "kind": a["kind"], "label": a["label"],
                    "sub": a.get("sub") or ""})
    if len(out) > STEPS_ALL_CAP:
        out = out[-STEPS_ALL_CAP:]
    return out


def _steps_finish(payload, atoms, end_t, now_ts, running):
    """Monta steps/all/current a partir dos átomos e completa o payload."""
    atoms = sorted(atoms, key=lambda a: (a["t"], 0 if a["kind"] == "tool" else 1))
    # dedupe: mesmo kind+label em < 3s (evento + comentário) e notas repetidas seguidas
    dedup = []
    for a in atoms:
        if dedup and a["kind"] == dedup[-1]["kind"] and a["label"] == dedup[-1]["label"] \
                and abs(a["t"] - dedup[-1]["t"]) <= 3:
            continue
        if a["kind"] == "note" and dedup and dedup[-1]["kind"] == "note" \
                and dedup[-1]["label"][:60] == a["label"][:60]:
            continue
        dedup.append(a)
    atoms = dedup
    groups = _group_atoms(atoms, end_t)
    if running and groups:
        groups[-1]["current"] = True
    more = 0
    shown = groups
    if len(groups) > STEPS_MAX:
        tail = groups[-(STEPS_MAX - 4):]
        head = groups[:4]
        more = len(groups) - (len(head) + len(tail))
        gap = {"t": tail[0]["t"], "clock": "", "dur_s": 0, "dur_txt": "", "kind": "gap",
               "label": "%d passos omitidos" % more, "sub": "", "n": 0}
        shown = head + [gap] + tail
    payload["steps"] = shown
    payload["more"] = more
    payload["all"] = _atoms_flat(atoms, end_t)
    payload["fallback"] = not any(a["kind"] == "tool" for a in atoms)
    if running and groups:
        cur = groups[-1]
        cd = max(0.0, float(now_ts) - float(cur["t"]))
        payload["current"] = {"label": cur["label"], "dur_s": int(round(cd)),
                              "dur_txt": _dur_txt(cd)}
    else:
        payload["current"] = None
    return payload




def _subagent_tool_label(name, argtxt):
    name = str(name or "tool")
    first = ""
    for ln in str(argtxt or "").splitlines():
        if ln.strip():
            first = ln.strip()
            break
    if name == "execute_code":
        head = ""
        for ln in str(argtxt or "").splitlines():
            t = ln.strip()
            if t.startswith("#") and t.lstrip("#").strip():
                head = t.lstrip("#").strip()
                break
        return ("código · " + _short_txt(head, 58)) if head else "código Python"
    if name == "terminal":
        return "terminal · " + _short_txt(first, 60)
    return "%s · %s" % (name, _short_txt(first, 58)) if first else name




def build_steps(item_id, now_ts=None):
    """Timeline de passos de um card (t_xxx) ou subagente (deleg_x#N)."""
    now_ts = time.time() if now_ts is None else float(now_ts)
    item_id = str(item_id or "").strip()
    if not _STEPS_ID_RE.match(item_id):
        return {"ok": False, "error": "id inválido"}
    m = _DELEG_ID_RE.match(item_id)
    if m:
        return _steps_from_subagent(m.group(1), int(m.group(2) or 0), now_ts)
    if item_id.startswith("t_"):
        return _steps_from_kanban(item_id, now_ts)
    return {"ok": False, "id": item_id, "error": "id desconhecido"}


def build_all_steps(state, now_ts=None):
    """{item_id: payload} dos itens em andamento (running + subagentes) p/ embutir no HTML."""
    now_ts = time.time() if now_ts is None else float(now_ts)
    out = {}
    for r in (state.get("running") or []):
        tid = str(r.get("id") or "")
        if not tid:
            continue
        try:
            payload = build_steps(tid, now_ts)
        except Exception as exc:  # noqa: BLE001
            payload = {"ok": False, "id": tid, "error": str(exc)}
        if payload.get("ok"):
            out[tid] = payload
    for s in (state.get("subagents") or []):
        sid = str(s.get("id") or "")
        if not sid:
            continue
        try:
            payload = build_steps(sid, now_ts)
        except Exception as exc:  # noqa: BLE001
            payload = {"ok": False, "id": sid, "error": str(exc)}
        if payload.get("ok"):
            out[sid] = payload
    return out


def _sec_toggle(sec, label):
    """Botão de colapsar/expandir seção (estado lembrado em localStorage)."""
    return ('<button type="button" class="sec-toggle" data-sec-toggle="%s" aria-expanded="true" '
            'aria-controls="%s" aria-label="colapsar ou expandir %s" '
            'title="colapsar/expandir %s (lembrado)"><span class="sec-chev" aria-hidden="true">▾</span></button>'
            % (_esc(sec), _esc(sec), _esc(label), _esc(label)))


def _render_doing(state, now_ts, data=None):
    """Topo: o que os agentes estão fazendo AGORA (cards running + runs/delegates ativos)."""
    running = state.get("running") or []
    runs = state.get("runs") or []
    subs = state.get("subagents") or []
    run_by_task = {}
    for r in runs:
        run_by_task.setdefault(r.get("task_id"), r)
    orphan_runs = [r for r in runs if r.get("task_id") not in {x["id"] for x in running}]
    total = len(running) + len(orphan_runs) + len(subs)
    if total == 0:
        # linha única de "tudo tranquilo" é montada no build_page (só quando nada
        # rodando E nada aguardando); aqui não ocupa espaço.
        return ""
    out = ['<section class="card block wide doing" id="doing" aria-label="Acontecendo agora" data-sec="doing">']
    out.append('  <div class="card-head"><h2>Acontecendo agora</h2>'
               '<span class="seccount" title="agentes em execução agora">%d</span>'
               '<span class="pill wip">%d rodando</span>%s</div>'
               % (total, total, _sec_toggle("doing", "Acontecendo agora")))
    out.append('  <div class="doing-list">')
    for r in running:
        run = run_by_task.get(r["id"]) or {}
        p = _run_progress(r, run, data, now_ts)
        meta = [r.get("assignee") or "-"]
        if run:
            meta.append("pid %s" % (run.get("pid") or "?"))
            if run.get("heartbeat_at"):
                meta.append("hb %s" % _elapsed_since(run["heartbeat_at"], now_ts))
        attrs = (' data-id="%s" role="button" tabindex="0" aria-haspopup="dialog" '
                 'data-steps-open title="clique ou Enter: detalhamento em passos (tempo por passo)"'
                 % _esc(r["id"]))
        if p["started_at"]:
            attrs += ' data-run-start="%s"' % _esc(int(float(p["started_at"])))
        if p["max_runtime"] > 0:
            attrs += ' data-run-max="%d"' % p["max_runtime"]
        if p["explicit"]:
            attrs += ' data-run-pct="%d"' % p["pct"]
        out.append('    <div class="doing-row"%s>' % attrs)
        out.append('      <span class="sdot wip live" aria-hidden="true"></span>'
                   '<span class="chip">tenant <b>%s</b></span>'
                   '%s'
                   '<span class="dmeta mono">%s · <span class="dage" data-age-start="%s">há %s</span>'
                   '<span class="steplink" aria-hidden="true">⏱ passos</span></span>'
                   % (_esc(r.get("tenant") or "-"), _dtitle_html(r.get("title")),
                      _esc(" · ".join(meta)),
                      _esc(int(float(r.get("started_at") or 0))),
                      _esc(_elapsed_since(r.get("started_at"), now_ts))))
        prog = _render_run_progress(p)
        if prog:
            out.append('      ' + prog)
        out.append('    </div>')
    for r in orphan_runs:
        p = _run_progress({"id": r.get("task_id"), "started_at": r.get("started_at"),
                           "max_runtime": r.get("max_runtime")}, r, data, now_ts)
        attrs = (' data-id="%s" role="button" tabindex="0" aria-haspopup="dialog" '
                 'data-steps-open title="clique ou Enter: detalhamento em passos"'
                 % _esc(r.get("task_id")))
        if p["started_at"]:
            attrs += ' data-run-start="%s"' % _esc(int(float(p["started_at"])))
        if p["max_runtime"] > 0:
            attrs += ' data-run-max="%d"' % p["max_runtime"]
        if p["explicit"]:
            attrs += ' data-run-pct="%d"' % p["pct"]
        out.append('    <div class="doing-row"%s>' % attrs)
        out.append('      <span class="sdot wip live" aria-hidden="true"></span>'
                   '<span class="chip">tenant <b>%s</b></span>'
                   '%s'
                   '<span class="dmeta mono">%s</span>'
                   % (_esc(r.get("tenant") or "-"),
                      _dtitle_html(r.get("title") or "(run sem card)"),
                      _esc("%s · pid %s · há %s" % (r.get("profile") or "-", r.get("pid") or "?",
                                                   _elapsed_since(r.get("started_at"), now_ts)))))
        prog = _render_run_progress(p)
        if prog:
            out.append('      ' + prog)
        out.append('    </div>')
    if subs:
        out.append('    <div class="dsub-head">Subagentes <span class="dim">· delegate_task (fora do kanban)</span></div>')
    for s in subs:
        started = s.get("started_at")
        ago = _elapsed_since(started, now_ts) if started else "?"
        act = s.get("last_activity_at")
        act_txt = ""
        if act:
            try:
                act_txt = "ativo há %s" % _fmt_dur(max(0, int(now_ts - float(act))))
            except (TypeError, ValueError):
                act_txt = ""
        meta = "em execução há %s" % ago
        attrs = (' data-id="%s" data-subagent="1" role="button" tabindex="0" aria-haspopup="dialog" '
                 'data-steps-open title="clique ou Enter: detalhamento em passos"'
                 % _esc(s.get("id") or ""))
        if started:
            attrs += ' data-run-start="%s"' % _esc(int(float(started)))
        out.append('    <div class="doing-row sub"%s>' % attrs)
        out.append('      <span class="sdot wip live" aria-hidden="true"></span>'
                   '<span class="chip">subagent <b>%s #%s</b></span>'
                   '%s'
                   '<span class="dmeta mono"><span class="dage" data-age-start="%s" '
                   'data-age-prefix="em execução ">%s</span>%s'
                   '<span class="steplink" aria-hidden="true">⏱ passos</span></span>'
                   % (_esc(s.get("delegation") or "-"), _esc(s.get("index", 0)),
                      _dtitle_html(s.get("title")),
                      _esc(int(float(started)) if started else 0), _esc(meta),
                      _esc((" · " + act_txt) if act_txt else "")))
        out.append('    </div>')
    out.append('  </div>')
    out.append('</section>')
    return "\n".join(out)


def _render_run_progress(p):
    """Barra + % + ETA + nota (linha extra do item). Sem dados = só texto honesto."""
    if p.get("pct") is None:
        # sem max_runtime/limite: sem 2ª linha (elapsed já está no cabeçalho do item);
        # só preserva a nota se houver.
        if not p.get("note"):
            return ""
        return "\n".join([
            '<div class="dprog">',
            '<span class="pnote">nota%s: %s</span>'
            % (_esc(p.get("note_author") or ""), _esc(p.get("note"))),
            '</div>'])
    pct = int(p["pct"])
    tone = p.get("tone") or "ok"
    label = ("etapas %d%%" % pct) if p.get("explicit") else ("%d%%" % pct)
    bits = ['<div class="pbar" role="progressbar" aria-valuemin="0" aria-valuemax="100" '
            'aria-valuenow="%d" aria-label="progresso: %s">'
            '<span class="pfill %s" style="width:%d%%"></span></div>'
            % (pct, _esc(label), _esc(tone), pct),
            '<span class="ppct %s mono">%s</span>' % (_esc(tone), _esc(label))]
    if p.get("eta"):
        bits.append('<span class="peta mono%s">%s</span>'
                    % (" over" if p.get("overdue") else "", _esc(p["eta"])))
    html = ['<div class="dprog">'] + bits + ['</div>']
    if p.get("note"):
        html.insert(-1, '<span class="pnote">nota%s: %s</span>'
                    % (_esc(p.get("note_author") or ""), _esc(p.get("note"))))
    return "\n".join(html)


def _render_snoozed_box(hidden, snoozed, base):
    """Linha compacta '🕒 N adiados' (colapsada; expande no clique) fora de 'aguardando você'."""
    if not hidden:
        return ""
    n = len(hidden)
    out = ['<details class="snoozed" id="snoozed" aria-label="Cards adiados">',
           '  <summary class="snz-head"><span class="snz-sum">🕒 %d adiado%s · voltam %02d:%02d</span>'
           '<span class="dim snz-more">ver lista</span></summary>'
           % (n, "" if n == 1 else "s", SNOOZE_HOUR, SNOOZE_MINUTE)]
    for b in hidden:
        tid = b["id"]
        ent = (snoozed or {}).get(tid) or {}
        until = ent.get("until")
        until_txt = until.strftime("%d/%m às %H:%M") if until else "em breve"
        out.append('  <div class="snz-item" data-id="%s" data-until="%s">'
                   '<span class="idbadge tid mono copyable" role="button" tabindex="0" '
                   'data-copy="%s" title="task id (kanban) · clique para copiar">%s</span>'
                   '<span class="snz-title">%s</span>'
                   '<span class="snz-until mono">adiado até %s</span>'
                   '<form class="inline" method="post" action="%sunsnooze-blocked">'
                   '<input type="hidden" name="id" value="%s">'
                   '<button class="btn-ghost" type="submit" '
                   'title="Voltar agora = tira do adiado e o card volta para aguardando você">'
                   'voltar agora</button></form></div>'
                   % (_esc(tid), _esc(ent.get("until_iso") or ""), _esc(tid), _esc(tid),
                      _esc(b.get("title") or ""), _esc(until_txt), _esc(base), _esc(tid)))
    out.append('</details>')
    return "\n".join(out)


def _render_attention(state, projects, base, codes=None, snoozed=None, refines=None,
                      card_changelogs=None, validate_urls=None):
    if codes is None:
        codes = _reco_short_codes(projects)
    blocked_all = state.get("blocked") or []
    snoozed = snoozed or {}
    refines = refines or {}
    blocked = [b for b in blocked_all if str(b.get("id") or "") not in snoozed]
    hidden = [b for b in blocked_all if str(b.get("id") or "") in snoozed]
    pending = []
    ready_n = 0
    for p in projects:
        for r in p.get("recos") or []:
            if isinstance(r, dict) and _reco_state(r) in ("pending", "awaiting_reapproval"):
                pending.append((p, r))
                if _reco_state(r) == "awaiting_reapproval":
                    ready_n += 1
    total = len(blocked) + len(pending)
    snoozed_html = _render_snoozed_box(hidden, snoozed, base)
    if total == 0:
        # sem linha vazia própria: quando tudo é 0 o build_page junta numa linha só;
        # se só a atenção está vazia, ela simplesmente some (mantém adiados).
        return snoozed_html
    out = []
    out.append('<section class="attn warn" id="attn" data-sec="attn" aria-label="Atenção">')
    extra = (" · %d prontos p/ aprovar" % ready_n) if ready_n else ""
    out.append('  <div class="attn-head"><span class="att-dot"></span>'
               '<b>%d</b> aguardando você '
               '<span class="dim">· %d blocked · %d recomendações%s</span>%s</div>'
               % (total, len(blocked), len(pending), extra, _sec_toggle("attn", "Aguardando você")))
    proj_by_tenant = {}
    for p in projects:
        for key in (p.get("tenant"), p.get("slug")):
            if key:
                proj_by_tenant.setdefault(str(key), p)
    if blocked:
        out.append('  <div class="att-list">')
        for b in blocked:
            out.append('    <div class="att-item blocked" data-id="%s">' % _esc(b["id"]))
            out.append('      <div class="att-top">')
            out.append('        <span class="idbadge tid mono copyable" role="button" tabindex="0" '
                       'data-copy="%s" title="task id (kanban) · clique para copiar">%s</span>'
                       % (_esc(b["id"]), _esc(b["id"])))
            out.append('        <span class="pill %s">%s</span>'
                       % ("warn" if b.get("kind") in ("needs_input", "capability") else "wait", _esc(b.get("kind") or "-")))
            out.append('        <span class="chip">tenant <b>%s</b></span>' % _esc(b.get("tenant") or "-"))
            out.append('        <span class="chip">assignee <b>%s</b></span>' % _esc(b.get("assignee") or "-"))
            if b.get("recurrences"):
                out.append('        <span class="chip">re-bloqueios <b>%s</b></span>' % _esc(b["recurrences"]))
            out.append('      </div>')
            out.append('      <div class="att-title">%s</div>' % _esc(b.get("title") or ""))
            reason = b.get("reason") or "(sem comentário de motivo)"
            who = (" · " + _esc(b["reason_author"])) if b.get("reason_author") else ""
            out.append('      <div class="att-reason">%s<span class="mono">%s</span></div>' % (_esc(reason), who))
            what_html = _what_html(b, card_changelogs, base)
            if what_html:
                out.append('      ' + what_html)
            bproj = proj_by_tenant.get(str(b.get("tenant") or ""))
            bid = str(b.get("id") or "")
            val_html = _validate_html(
                _resolve_blocked_validate(bid, b, bproj, validate_urls, base), bid)
            ref_card = str(refines.get(bid) or "")
            refine_btn = ""
            if not ref_card:
                refine_btn = (
                    '<button class="btn-ghost btn-refine" type="button" data-refine-toggle="%s" '
                    'aria-expanded="false" title="Refinar = cria um card dev com seu ajuste/correção; '
                    'o card blocked segue blocked até a correção">✏️ Refinar</button>' % _esc(bid))
            ref_chip = ("<span class=\"chip\" title=\"card dev do refino em aberto\">✏️ refino em dev "
                        "<b class=\"mono\">%s</b></span>" % _esc(ref_card)) if ref_card else ""
            snooze_form = (
                '<form class="inline" method="post" action="%ssnooze-blocked">'
                '<input type="hidden" name="id" value="%s">'
                '<button class="btn-ghost" type="submit" '
                'title="Adiar = some da lista e volta amanhã às %02d:%02d (BRT)">⏰ Adiar</button></form>'
                % (_esc(base), _esc(bid), SNOOZE_HOUR, SNOOZE_MINUTE))
            out.append('      <div class="att-actions">'
                       '<button class="btn-approve" type="button" data-modal-open="%s" '
                       'aria-haspopup="dialog" title="Aprovar = desbloqueia o card e o dev segue — '
                       'abre o changelog antes de confirmar">✅ Aprovar e desbloquear</button>%s%s%s%s</div>'
                       % (_esc(_modal_id("b", b["id"])), val_html, refine_btn,
                          snooze_form, ref_chip))
            if refine_btn:
                out.append('      ' + _refine_box(
                    base, bid, action="refine-blocked",
                    placeholder="O que você quer refinar neste card blocked? (ex. o que corrigir/ajustar "
                                "em dev antes de subir prod)"))
            out.append('      ' + _blocked_changelog_box(b))
            out.append('      ' + _blocked_modal(b, base))
            out.append('    </div>')
        out.append('  </div>')
    if pending:
        out.append('  <div class="att-rows">')
        for p, r in pending:
            rid = r.get("id") or ""
            out.append('    ' + _render_reco_row(p, r, base, short=codes.get(rid)))
        out.append('  </div>')
    out.append('</section>')
    if snoozed_html:
        out.append(snoozed_html)
    return "\n".join(out)


def _img_url(base, path):
    return "%simg/%s" % (base, urllib.parse.quote(str(path or ""), safe="/"))


# ──────────────── "falta subir prod": dev ≠ prod derivado do git ────────────────



def _git(repo, *args):
    try:
        proc = subprocess.run(["git", "-C", repo] + list(args), capture_output=True,
                              text=True, timeout=PROD_GAP_TIMEOUT)
    except Exception:  # noqa: BLE001
        return 1, ""
    return proc.returncode, (proc.stdout or "").strip()


def _resolve_ref(repo, candidates):
    for name in candidates:
        rc, out = _git(repo, "rev-parse", "--verify", "--quiet", name + "^{commit}")
        if rc == 0 and out:
            return name
    return ""


def _ref_version(repo, ref):
    """Versão no ref: package.json (root) > tag mais próxima (vX.Y.Z) > short sha."""
    rc, out = _git(repo, "show", "%s:package.json" % ref)
    if rc == 0 and out:
        try:
            ver = str(json.loads(out).get("version") or "").strip()
        except Exception:  # noqa: BLE001
            ver = ""
        if ver:
            return ver if ver.startswith("v") else "v" + ver
    rc, out = _git(repo, "describe", "--tags", "--abbrev=0", ref)
    if rc == 0 and re.match(r"^v?\d", out or ""):
        return out if out.startswith("v") else "v" + out
    rc, out = _git(repo, "rev-parse", "--short", ref)
    return out or ref


def prod_gap(slug, proj=None):
    """Compara dev vs prod no repo local do projeto (cache TTL PROD_GAP_TTL).

    Retorna None (sem repo/dev) ou {"ahead": N, "behind": M, "dev": "vX",
    "prod": "vY", "dev_ref": ..., "prod_ref": ..., "repo": path}.
    ahead = commits em dev que ainda não estão em prod (git rev-list prod..dev).
    """
    slug = str(slug or "")
    repo = _prod_repo_path(slug, proj)
    if not repo or not os.path.exists(os.path.join(repo, ".git")):
        return None
    now_ts = time.time()

    def compute():
        dev = _resolve_ref(repo, _DEV_REFS)
        prod = _resolve_ref(repo, _PROD_REFS)
        if not dev or not prod:
            return None
        rc, out = _git(repo, "rev-list", "--count", "%s..%s" % (prod, dev))
        if rc != 0:
            return None
        try:
            ahead = int(out or "0")
        except ValueError:
            return None
        rc, out = _git(repo, "rev-list", "--count", "%s..%s" % (dev, prod))
        try:
            behind = int(out or "0") if rc == 0 else 0
        except ValueError:
            behind = 0
        return {
            "ahead": ahead, "behind": behind,
            "dev": _ref_version(repo, dev), "prod": _ref_version(repo, prod),
            "dev_ref": dev, "prod_ref": prod, "repo": repo,
        }

    if PROD_GAP_TTL > 0:
        with _PRODGAP_LOCK:
            ent = _PRODGAP_CACHE.get(repo)
            if ent and (now_ts - ent[0]) < PROD_GAP_TTL:
                return ent[1]
        info = compute()
        with _PRODGAP_LOCK:
            _PRODGAP_CACHE[repo] = (now_ts, info)
        return info
    return compute()


def clear_prodgaps():
    with _PRODGAP_LOCK:
        _PRODGAP_CACHE.clear()


def _promote_modal(proj, info, base, slug):
    """Modal do botão Promover: resumo do gap dev → prod antes de confirmar (porta one-way)."""
    mid = _modal_id("p", slug)
    ahead = int(info.get("ahead") or 0)
    dev_v = info.get("dev") or "?"
    prod_v = info.get("prod") or "?"
    commits = "%d %s" % (ahead, "commit" if ahead == 1 else "commits")
    tenant = (proj.get("tenant") or slug or "").strip()
    items = [
        ("dev", "%s (%s)" % (dev_v, info.get("dev_ref") or "?")),
        ("prod", "%s (%s)" % (prod_v, info.get("prod_ref") or "?")),
        ("gap", "%s à frente em dev (ainda não estão em prod)" % commits),
        ("ação", "card [P1] Promover %s dev → prod (release) no tenant %s, assignee dev, runtime 5400s"
         % (slug, tenant)),
        ("porta", "one-way — só o clique em Confirmar autoriza a promoção (PR develop→main + deploy/release + smoke em prod)"),
    ]
    return (
        '<div class="modal-backdrop" id="%s" data-modal hidden>'
        '<div class="modal" role="dialog" aria-modal="true" aria-labelledby="%s-t" tabindex="-1">'
        '<div class="modal-head"><h2 id="%s-t">🚀 Promover (gerar release) · %s · %s</h2>'
        '<button type="button" class="btn-ghost modal-x" data-modal-close aria-label="fechar modal">✕</button></div>'
        '<p class="modal-text">Gap dev → prod: <b>dev %s</b> vs <b>prod %s</b> — <b>%s</b> à frente.</p>'
        '<p class="modal-hint">Confirmar cria 1 card no kanban do projeto (tenant <b>%s</b>, assignee dev) '
        'com PR develop→main, deploy/release e smoke em prod. Porta one-way — só este clique autoriza.</p>'
        '<div class="modal-sub">📦 resumo do gap dev → prod</div>'
        '<div class="modal-cl">%s</div>'
        '<form class="modal-actions" method="post" action="%spromote" '
        'onsubmit="var b=this.querySelector(\'button[type=submit]\');if(b){b.disabled=true;b.textContent=\'promovendo…\';}">'
        '<input type="hidden" name="id" value="%s">'
        '<button class="btn-approve" type="submit">Confirmar e gerar release</button>'
        '<button class="btn-ghost" type="button" data-modal-close>Cancelar</button></form>'
        '</div></div>'
        % (_esc(mid), _esc(mid), _esc(mid), _esc(proj.get("name") or slug), _esc(slug),
           _esc(dev_v), _esc(prod_v), _esc(commits), _esc(tenant),
           _changelog_ul(items), _esc(base), _esc(slug))
    )


def _prodgap_html(proj, base="/painel/"):
    """Badge '⚠ falta subir prod' + botão 'Promover (gerar release)' quando dev tem commits à frente."""
    slug = str((proj or {}).get("slug") or "")
    if not slug:
        return ""
    info = prod_gap(slug, proj)
    if not info or int(info.get("ahead") or 0) <= 0:
        return ""
    ahead = int(info["ahead"])
    dev_v = info.get("dev") or "?"
    prod_v = info.get("prod") or "?"
    commits = "%d %s" % (ahead, "commit" if ahead == 1 else "commits")
    meta = "dev %s · prod %s · %s à frente" % (dev_v, prod_v, commits)
    title = "git: %s em %s ainda não estão em %s (%s)" % (
        commits, info.get("dev_ref"), info.get("prod_ref"), slug)
    url = _dev_url(proj)
    link = ("<a class=\"btn-validate\" href=\"%s\" target=\"_blank\" rel=\"noopener noreferrer\" "
            "title=\"Validar em dev = abrir o ambiente dev\">Validar em dev ↗</a>" % _esc(url)) if url else ""
    mid = _modal_id("p", slug)
    btn = ('<button class="btn-approve btn-promote" type="button" data-modal-open="%s" '
           'aria-haspopup="dialog" title="Promover dev → prod (gerar release): abre o resumo do gap '
           'e cria o card de promoção após confirmar">🚀 Promover (gerar release)</button>' % _esc(mid))
    return ('  <div class="prodgap" data-slug="%s" data-ahead="%d" data-dev="%s" data-prod="%s" title="%s">'
            '<span class="pg-badge">⚠️ falta subir prod</span>'
            '<span class="pg-meta mono">%s</span>'
            '<span class="pg-actions">%s%s</span></div>\n%s'
            % (_esc(slug), ahead, _esc(dev_v), _esc(prod_v), _esc(title),
               _esc(meta), link, btn, _promote_modal(proj, info, base, slug)))


def _render_project(p, counts, base, codes=None):
    slug = p.get("slug") or ""
    name = p.get("name") or slug
    tenant = p.get("tenant")
    status = p.get("status") or {}
    tone = status.get("tone") if status.get("tone") in ("ok", "wip", "wait", "warn") else "wait"
    out = []
    out.append('<article class="pcard" data-slug="%s">' % _esc(slug))
    out.append('  <div class="pcard-head">')
    out.append('    <span class="sdot %s" aria-hidden="true"></span>' % _esc(tone))
    out.append('    <h3>%s</h3>' % _esc(name))
    if status.get("label"):
        out.append('    <span class="pill %s">%s</span>' % (_esc(tone), _esc(status["label"])))
    out.append('  </div>')
    gap = _prodgap_html(p, base)
    if gap:
        out.append(gap)
    if p.get("one_liner"):
        out.append('  <p class="one">%s</p>' % _esc(p["one_liner"]))
    # mini números
    if tenant:
        c = _tenant_counts(counts, tenant)
        out.append('  <div class="mini">'
                   '<span><b>%d</b> done</span>'
                   '<span><b>%d</b> running</span>'
                   '<span><b>%d</b> todo</span>'
                   '<span class="%s"><b>%d</b> blocked</span>'
                   '<span class="dim mono">tenant %s</span></div>'
                   % (c["done"], c["running"], c["todo"], "hot" if c["blocked"] else "dim",
                      c["blocked"], _esc(tenant)))
        _tot = (c["done"] + c["running"] + c["todo"] + c["blocked"]) or 0
        if _tot:
            _segs = []
            for _k, _cls in (("done", "d-done"), ("running", "d-run"),
                             ("todo", "d-todo"), ("blocked", "d-block")):
                if c[_k]:
                    _segs.append('<i class="%s" style="width:%.1f%%"></i>'
                                 % (_cls, 100.0 * c[_k] / _tot))
            out.append('  <div class="pdist" aria-hidden="true">%s</div>' % "".join(_segs))
    else:
        out.append('  <div class="mini"><span class="dim">sem fila no kanban</span></div>')
    links = p.get("links") or []
    if links:
        out.append('  <div class="plinks">')
        for lk in links:
            out.append('    <a href="%s" target="_blank" rel="noopener noreferrer">%s</a>'
                       % (_esc(lk.get("url")), _esc(lk.get("label") or lk.get("url"))))
        out.append('  </div>')

    out.append('  <details class="pdetails">')
    out.append('    <summary><span class="sum-open">detalhes</span><span class="chev">⌄</span></summary>')
    out.append('    <div class="dbody">')

    entregue = p.get("entregue") or []
    out.append('      <div class="subhead">entregue</div>')
    if entregue:
        out.append('      <ul class="list">')
        for it in entregue:
            out.append('        <li class="done">%s</li>' % _esc(it))
        out.append('      </ul>')
    else:
        out.append('      <div class="empty">sem dados</div>')

    prints = p.get("prints") or []
    out.append('      <div class="subhead">prints</div>')
    if prints:
        out.append('      <div class="prints">')
        for pr in prints:
            path = pr.get("path") if isinstance(pr, dict) else pr
            cap = pr.get("caption") if isinstance(pr, dict) else ""
            if not path:
                continue
            out.append('        <a class="print" href="%s" target="_blank" rel="noopener noreferrer">'
                       '<img loading="lazy" src="%s" alt="%s"><span>%s</span></a>'
                       % (_esc(_img_url(base, path)), _esc(_img_url(base, path)),
                          _esc(cap or path), _esc(cap or path)))
        out.append('      </div>')
    else:
        out.append('      <div class="empty">sem prints</div>')

    nxt = p.get("next") or []
    out.append('      <div class="subhead">próximos passos</div>')
    if nxt:
        out.append('      <ul class="list next">')
        for it in nxt:
            out.append('        <li>%s</li>' % _esc(it))
        out.append('      </ul>')
    else:
        out.append('      <div class="empty">sem dados</div>')

    recos = p.get("recos") or []
    out.append('      <div class="subhead">recomendações</div>')
    if recos:
        out.append('      <div class="recos">')
        for r in recos:
            if isinstance(r, dict):
                rid = r.get("id") or ""
                out.append("        " + _render_reco_item(p, r, base, short=(codes or {}).get(rid)).replace("\n", "\n        "))
        out.append('      </div>')
    else:
        out.append('      <div class="empty">sem dados</div>')

    if p.get("fato"):
        out.append('      <div class="fato"><span class="k">último fato</span> %s</div>' % _esc(p["fato"]))
    out.append('    </div>')
    out.append('  </details>')
    out.append('</article>')
    return "\n".join(out)


def _tile(label, big, tone, pct=None):
    """Chip compacto de recurso: rótulo + número mono + mini-barra fina (sem legenda)."""
    bar = ""
    if pct is not None:
        try:
            w = max(0.0, min(100.0, float(pct)))
        except (TypeError, ValueError):
            w = 0.0
        bar = ('<span class="rec-bar" aria-hidden="true">'
               '<i class="%s" style="width:%.1f%%"></i></span>' % (_esc(tone), w))
    cls = "rec-tile" if pct is not None else "rec-tile rec-wide"
    return ('<div class="%s" data-tone="%s"><span class="rec-k">%s</span>'
            '<span class="rec-v mono %s">%s</span>%s</div>'
            % (cls, _esc(tone), _esc(label), _esc(tone), _esc(big), bar))


def _svg_donut(ok_n, total, size=34):
    """Donut SVG inline puro (ok/total) com o percentual no centro."""
    total = max(0, int(total or 0))
    ok_n = max(0, min(total, int(ok_n or 0)))
    pct = (100.0 * ok_n / total) if total else 0.0
    r = 14.0
    c = 2 * 3.141592653589793 * r
    dash = c * pct / 100.0
    if total and ok_n == total:
        tone = "var(--mint)"
    elif ok_n:
        tone = "var(--warn)"
    else:
        tone = "var(--crit)"
    txt = "%d%%" % int(round(pct))
    arc = ""
    if ok_n > 0:
        arc = ('<circle cx="18" cy="18" r="%.1f" fill="none" stroke="%s" stroke-width="3.2" '
               'stroke-linecap="round" stroke-dasharray="%.2f %.2f" transform="rotate(-90 18 18)"/>'
               % (r, tone, dash, max(0.0, c - dash)))
    return ('<svg class="donut" viewBox="0 0 36 36" width="%d" height="%d" role="img" '
            'aria-label="%d de %d no ar · %s">'
            '<circle cx="18" cy="18" r="%.1f" fill="none" stroke="var(--line)" stroke-width="3.2"/>'
            '%s<text x="18" y="21" text-anchor="middle" class="donut-t">%s</text></svg>'
            % (size, size, ok_n, total, txt, r, arc, txt))


def _render_quota(quota):
    """Quota minimal: só o mensal com barra; weekly/rolling só como % miúdo."""
    out = ['<section class="card block quota" id="quota" data-sec="quota" aria-label="Quota">']
    out.append('  <div class="card-head"><h2>Quota</h2>')
    ok = bool(quota and quota.get("ok"))
    m = (quota or {}).get("monthly") or {}
    w = (quota or {}).get("weekly") or {}
    r = (quota or {}).get("rolling") or {}
    mpct = m.get("percent") if ok else None
    if ok:
        tone = _tone_quota(mpct)
        out.append('    <span class="pill %s">%s</span>'
                   % (tone, {"ok": "ok", "warn": "atenção", "crit": "crítico"}.get(tone, "ok")))
    out.append('    ' + _sec_toggle("quota", "Quota"))
    out.append('  </div>')
    out.append('  <div class="qwrap">')
    if ok:
        try:
            mpct_txt = "%d" % int(round(float(mpct)))
        except (TypeError, ValueError):
            mpct_txt = "—"
        try:
            mbar = max(0.0, min(100.0, float(mpct or 0)))
        except (TypeError, ValueError):
            mbar = 0.0
        def _pct_txt(v):
            try:
                return "%d%%" % int(round(float(v)))
            except (TypeError, ValueError):
                return "—"

        w_txt = _pct_txt(w.get("percent"))
        r_txt = _pct_txt(r.get("percent"))
        # linha única: mensal grande + sem/roll miúdos ao lado + label/reset à direita
        out.append('    <div class="qbig">'
                   '<span class="qnum %s">%s<span class="qpct">%%</span></span>'
                   '<span class="qmini mono" title="weekly %s · rolling %s">'
                   '· sem <b>%s</b> · roll <b>%s</b></span>'
                   '<span class="qlab">mensal <span class="dim mono">reset %s</span></span>'
                   '</div>'
                   % (_tone_quota(mpct), _esc(mpct_txt), _esc(w_txt), _esc(r_txt),
                      _esc(w_txt), _esc(r_txt), _esc(_fmt_brt(m.get("resetsAt")))))
        out.append('    <div class="qbar" role="img" aria-label="mensal %s%% · sem %s · roll %s">'
                   '<i class="fill %s" style="width:%.1f%%"></i></div>'
                   % (_esc(mpct_txt), _esc(w_txt), _esc(r_txt), _esc(_tone_quota(mpct)), mbar))
    else:
        err = (quota or {}).get("error") or "indisponível"
        out.append('    <div class="qbig"><span class="qnum dim">—</span>'
                   '<span class="qlab">mensal<br><span class="dim">%s</span></span></div>'
                   % _esc(err))
    out.append('  </div>')
    out.append('</section>')
    return "\n".join(out)


def _render_ec2(hw):
    """Recursos EC2: chips + mini-barras, sem legendas/captions."""
    out = ['<section class="card block" id="ec2" data-sec="ec2" aria-label="Recursos EC2">']
    out.append('  <div class="card-head"><h2>Recursos EC2</h2>')
    if hw:
        lv = hw.get("levels") or {}
        worst = "ok"
        for k in ("cpu", "mem", "swap", "disk", "load"):
            if lv.get(k) == "crit":
                worst = "crit"
                break
            if lv.get(k) == "warn":
                worst = "warn"
        out.append('    <span class="pill %s">%s</span>'
                   % (worst, {"ok": "ok", "warn": "atenção", "crit": "crítico"}[worst]))
    out.append('    ' + _sec_toggle("ec2", "Recursos EC2"))
    out.append('  </div>')
    if hw:
        lv = hw.get("levels") or {}
        out.append('  <div class="rec-grid">')
        out.append(_tile("CPU", "%s%%" % hw.get("cpu", 0), lv.get("cpu", "ok"), hw.get("cpu")))
        out.append(_tile("RAM", "%s%%" % hw.get("mem_pct", 0), lv.get("mem", "ok"), hw.get("mem_pct")))
        out.append(_tile("disco /", "%s%%" % hw.get("disk_pct", 0), lv.get("disk", "ok"), hw.get("disk_pct")))
        if hw.get("swap_total_mb"):
            out.append(_tile("swap", "%s%%" % hw.get("swap_pct", 0), lv.get("swap", "ok"), hw.get("swap_pct")))
        out.append(_tile("uptime", hw.get("uptime", "—"), "ok"))
        out.append('  </div>')
    else:
        out.append('  <div class="empty-state"><span class="es-ic" aria-hidden="true">⚡</span>métricas indisponíveis</div>')
    out.append('</section>')
    return "\n".join(out)


_HEALTH_APPS = (
    ("portfolio", "Portfólio"),
    ("mimoney", "MiMoney"),
    ("milife", "Milife"),
    ("consigport", "ConsigPort"),
    ("sddai", "SDD AI"),
    ("hermes", "Hermes"),
)
_HEALTH_APP_NAMES = dict(_HEALTH_APPS)
_HEALTH_APP_ORDER = {slug: i for i, (slug, _name) in enumerate(_HEALTH_APPS)}
_HEALTH_SINGLE_ENV = {"hermes": "local"}


def _health_group_fields(h):
    """Deriva (app, ambiente, ambiente explícito) da key do target (ex.: mimoney-dev)."""
    key = str(h.get("key") or "").strip().lower()
    for slug in _HEALTH_APP_NAMES:
        if key == slug:
            return slug, _HEALTH_SINGLE_ENV.get(slug, "prod"), False
        if key.startswith(slug + "-"):
            env = key[len(slug) + 1:]
            if env in ("dev", "prod"):
                return slug, env, True
    m = re.match(r"^(.+?)-(dev|prod)$", key)
    if m:
        return m.group(1), m.group(2), True
    return (key or "app"), _HEALTH_SINGLE_ENV.get(key, "prod"), False


def _health_app_name(slug, sample):
    if slug in _HEALTH_APP_NAMES:
        return _HEALTH_APP_NAMES[slug]
    label = str((sample or {}).get("label") or slug)
    label = re.sub(r"\s+(?:dev|prod|site|webapp)$", "", label, flags=re.I).strip()
    return label or slug


def _health_host(url):
    try:
        return urllib.parse.urlparse(str(url)).netloc or str(url)
    except Exception:  # noqa: BLE001
        return str(url)


def _render_health(health):
    health = [h for h in (health or []) if isinstance(h, dict)]
    out = ['<section class="card block wide" id="health" data-sec="health" aria-label="Saúde dos serviços">']
    out.append('  <div class="card-head"><h2>Saúde</h2>')
    if health:
        bad = [h for h in health if not h.get("ok")]
        ok_n = len(health) - len(bad)
        out.append('    ' + _svg_donut(ok_n, len(health)))
        out.append('    <span class="seccount" title="%d ok de %d serviços">%d/%d</span>'
                   % (ok_n, len(health), ok_n, len(health)))
        out.append('    <span class="pill %s">%s</span>'
                   % ("ok" if not bad else "crit",
                      "todos no ar" if not bad else "%d fora" % len(bad)))
    out.append('    ' + _sec_toggle("health", "Saúde"))
    out.append('  </div>')
    if not health:
        out.append('  <div class="empty-state"><span class="es-ic" aria-hidden="true">◎</span>sem dados de saúde</div>')
    else:
        try:
            ms_max = max([float(h.get("ms") or 0) for h in health] + [1.0]) or 1.0
        except (TypeError, ValueError):
            ms_max = 1.0
        groups = {}
        for h in health:
            app, env, explicit = _health_group_fields(h)
            g = groups.setdefault(app, {
                "name": _health_app_name(app, h),
                "order": _HEALTH_APP_ORDER.get(app, 99),
                "envs": {}, "explicit": set(),
            })
            if env not in g["envs"]:
                g["envs"][env] = h
            if explicit:
                g["explicit"].add(env)
        # app monitorado só em dev (ex.: milife) -> prod aparece como "não publicado"
        for g in groups.values():
            if "dev" in g["explicit"] and "prod" not in g["envs"]:
                g["envs"]["prod"] = None
            elif "prod" in g["explicit"] and "dev" not in g["envs"]:
                g["envs"]["dev"] = None
        apps = sorted(groups.items(), key=lambda kv: (kv[1]["order"], kv[1]["name"].lower()))
        env_order = {"dev": 0, "prod": 1, "local": 2}
        out.append('  <div class="hcards">')
        for app, g in apps:
            envs = sorted(g["envs"], key=lambda e: (env_order.get(e, 9), e))
            out.append('    <div class="happ" data-app="%s">' % _esc(app))
            out.append('      <div class="happ-head"><span class="happ-name">%s</span></div>'
                       % _esc(g["name"]))
            out.append('      <div class="henvs">')
            for env in envs:
                h = g["envs"][env]
                if h is None:
                    key = "%s-%s" % (app, env)
                    out.append('        <div class="hcard hmiss" data-key="%s" data-missing="1" '
                               'title="%s — não publicado">'
                               '<span class="sdot wait" aria-hidden="true"></span>'
                               '<span class="hlabel"><span class="henv-tag">%s</span> '
                               '<span class="hhost dim">não publicado</span></span></div>'
                               % (_esc(key), _esc(g["name"] + " " + env), _esc(env)))
                    continue
                key = str(h.get("key") or "%s-%s" % (app, env))
                tone = "ok" if h.get("ok") else "crit"
                code = h.get("code") or 0
                ms = h.get("ms", 0)
                try:
                    w = max(3.0, min(100.0, 100.0 * float(ms or 0) / ms_max))
                except (TypeError, ValueError):
                    w = 3.0
                url = str(h.get("url") or "")
                host = _health_host(url) or str(h.get("label") or key)
                title = "%s %s — %s%s" % (
                    g["name"], env, url or host,
                    " · " + str(h.get("error")) if h.get("error") else "")
                inner = (
                    '<span class="sdot %s" aria-hidden="true"></span>'
                    '<span class="hlabel"><span class="henv-tag">%s</span> '
                    '<span class="hhost">%s</span></span>'
                    '<span class="hcode mono %s">%s</span>'
                    '<span class="hms mono">%sms</span>'
                    '<span class="hbar" aria-hidden="true"><i class="%s" style="width:%.1f%%"></i></span>'
                    % (tone, _esc(env), _esc(host), tone,
                       _esc(code if code else "erro"), _esc(ms), tone, w)
                )
                if url:
                    out.append('        <a class="hcard %s" data-key="%s" href="%s" '
                               'target="_blank" rel="noopener noreferrer" title="%s">%s</a>'
                               % (tone, _esc(key), _esc(url), _esc(title), inner))
                else:
                    out.append('        <div class="hcard %s" data-key="%s" title="%s">%s</div>'
                               % (tone, _esc(key), _esc(title), inner))
            out.append('      </div>')
            out.append('    </div>')
        out.append('  </div>')
    out.append('</section>')
    return "\n".join(out)


def _render_fila(state):
    counts = state.get("counts") or {}
    running = state.get("running") or []
    blocked = state.get("blocked") or []
    out = ['<section class="card block wide" id="fila" data-sec="fila" aria-label="Fila kanban">']
    out.append('  <div class="card-head"><h2>Fila kanban</h2>')
    out.append('    <span class="pill %s">%d running · %d blocked</span>'
               % ("ok" if not blocked else "warn", len(running), len(blocked)))
    out.append('    ' + _sec_toggle("fila", "Fila kanban"))
    out.append('  </div>')
    if state.get("error"):
        out.append('  <div class="empty">kanban.db ilegível: %s</div>' % _esc(state["error"]))
    tenants = sorted(k for k in counts if k != "-")
    if tenants:
        out.append('  <div class="ftable">')
        out.append('    <div class="frow fhead"><span>tenant</span><span>done</span><span>running</span>'
                   '<span>todo</span><span>blocked</span></div>')
        for t in tenants:
            c = _tenant_counts(counts, t)
            out.append('    <div class="frow"><span class="mono">%s</span><span>%d</span><span>%d</span>'
                       '<span>%d</span><span class="%s">%d</span></div>'
                       % (_esc(t), c["done"], c["running"], c["todo"],
                          "hot" if c["blocked"] else "dim", c["blocked"]))
        out.append('  </div>')
    if running:
        out.append('  <div class="subhead">em execução</div>')
        out.append('  <ul class="list runlist">')
        for r in running:
            out.append('    <li><span class="mono lime">%s</span> — %s '
                       '<span class="note">· %s · %s · %s</span></li>'
                       % (_esc(r["id"]), _esc(_clean(r["title"], 120)), _esc(r["tenant"]),
                          _esc(r["assignee"]), _hhmm(r.get("started_at"))))
        out.append('  </ul>')
    else:
        out.append('  <div class="empty">nenhum card em execução</div>')
    out.append('</section>')
    return "\n".join(out)
def _agents_sig():
    """Assinatura do store de agentes (mtime + tamanho): entra no hash de versão
    para o auto-refresh perceber POSTs novos em /api/agents/events."""
    try:
        st = os.stat(agents_path())
    except OSError:
        return b"agents:-"
    return ("agents:%d:%d" % (getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9)), st.st_size)).encode()


def _version_for(raw, state):
    src = (raw + json.dumps(state, sort_keys=True, ensure_ascii=False, default=str).encode()
           + APP_VERSION.encode() + _agents_sig())
    return hashlib.sha256(src).hexdigest()[:12]


LIMITS_TTL = int(os.environ.get("PAINEL_LIMITS_TTL", "60"))
LIMIT_PROFILES = ("dev", "scout", "guard")


def _yaml_loose(path):
    """Fallback sem pyyaml: extrai agent.max_turns e delegation.max_concurrent_children."""
    out = {}
    try:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        return out
    for sec, key in (("agent", "max_turns"), ("delegation", "max_concurrent_children")):
        m = re.search(r"(?m)^%s:\s*$((?:\n[ \t]+.*)*)" % sec, text)
        if not m:
            continue
        mm = re.search(r"(?m)^[ \t]+%s:\s*([0-9]+)" % key, m.group(1))
        if mm:
            out.setdefault(sec, {})[key] = int(mm.group(1))
    return out


def _yaml_load(path):
    try:
        import yaml  # noqa: PLC0415
    except Exception:  # noqa: BLE001
        yaml = None
    if yaml is not None:
        try:
            with open(path, encoding="utf-8") as fh:
                doc = yaml.safe_load(fh)
            if isinstance(doc, dict):
                return doc
        except Exception:  # noqa: BLE001
            pass
    return _yaml_loose(path)


def _limits_profiles():
    """agent.max_turns e delegation.max_concurrent_children lidos dos config.yaml."""
    rows = []
    cands = [("default", os.path.join(HERMES_HOME, "config.yaml"))]
    for name in LIMIT_PROFILES:
        cands.append((name, os.path.join(HERMES_HOME, "profiles", name, "config.yaml")))
    for name, path in cands:
        if not os.path.isfile(path):
            continue
        cfg = _yaml_load(path)
        if not isinstance(cfg, dict):
            cfg = {}
        agent = cfg.get("agent") if isinstance(cfg.get("agent"), dict) else {}
        deleg = cfg.get("delegation") if isinstance(cfg.get("delegation"), dict) else {}
        rows.append({"profile": name,
                     "max_turns": agent.get("max_turns"),
                     "max_children": deleg.get("max_concurrent_children")})
    return rows


def _limits_runtime():
    """max_runtime_seconds dos cards (min/mediana/máx + contagem por valor) e cards por estado."""
    out = {"n": 0, "min": None, "median": None, "max": None, "counts": {},
           "none": 0, "status": {}, "error": None}
    try:
        con = db_connect()
    except Exception as exc:  # noqa: BLE001
        out["error"] = str(exc)
        return out
    vals = []
    try:
        for (v,) in con.execute("SELECT max_runtime_seconds FROM tasks"):
            if v is None:
                out["none"] += 1
                continue
            try:
                vals.append(int(v))
            except (TypeError, ValueError):
                out["none"] += 1
        try:
            for st, c in con.execute("SELECT COALESCE(status, '?'), COUNT(*) FROM tasks GROUP BY 1"):
                out["status"][str(st)] = int(c)
        except sqlite3.Error:
            pass
    except sqlite3.Error as exc:
        out["error"] = str(exc)
        vals = []
    finally:
        try:
            con.close()
        except Exception:  # noqa: BLE001
            pass
    vals.sort()
    out["n"] = len(vals)
    if vals:
        out["min"] = vals[0]
        out["max"] = vals[-1]
        mid = len(vals) // 2
        out["median"] = vals[mid] if len(vals) % 2 else (vals[mid - 1] + vals[mid]) / 2.0
        for v in vals:
            out["counts"][v] = out["counts"].get(v, 0) + 1
    return out


def _limits_cron():
    """Jobs cron ativos (enabled e não pausados) + last_status, de cron/jobs.json."""
    out = {"active": 0, "paused": 0, "status": {}, "total": 0, "files": 0, "error": None}
    paths = [os.path.join(HERMES_HOME, "cron", "jobs.json")]
    for name in LIMIT_PROFILES:
        p = os.path.join(HERMES_HOME, "profiles", name, "cron", "jobs.json")
        if os.path.isfile(p):
            paths.append(p)
    for path in paths:
        try:
            with open(path, encoding="utf-8") as fh:
                doc = json.load(fh)
        except Exception:  # noqa: BLE001
            continue
        jobs = doc.get("jobs") if isinstance(doc, dict) else doc
        if not isinstance(jobs, list):
            continue
        out["files"] += 1
        for j in jobs:
            if not isinstance(j, dict):
                continue
            out["total"] += 1
            active = bool(j.get("enabled")) and str(j.get("state") or "") != "paused"
            if active:
                out["active"] += 1
                st = str(j.get("last_status") or "nunca")
                out["status"][st] = out["status"].get(st, 0) + 1
            else:
                out["paused"] += 1
    if not out["files"]:
        out["error"] = "jobs.json não encontrado"
    return out


def _limits_data():
    return {"profiles": _limits_profiles(), "runtime": _limits_runtime(), "cron": _limits_cron()}


def _fmt_secs(v):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return "—"
    if v <= 0:
        return "—"
    if v % 3600 == 0:
        return "%dh" % int(v // 3600)
    if v >= 60:
        return "%dm" % int(round(v / 60.0))
    return "%ds" % int(v)


_STATUS_HUMAN = {
    "done": "feitas", "archived": "arquivadas", "running": "rodando", "todo": "a fazer",
    "ready": "prontas", "blocked": "travadas", "queued": "na fila", "canceled": "canceladas",
}
_CRON_HUMAN = {"ok": "ok", "error": "erro", "failed": "falhou", "timeout": "timeout",
               "nunca": "nunca rodou"}


def _lim_item(txt, w=None, tone="ok"):
    """Valor de limite com micro-barra fina (opcional) — sem texto extra."""
    bar = ""
    if w is not None:
        try:
            bw = max(6.0, min(100.0, float(w)))
        except (TypeError, ValueError):
            bw = 6.0
        bar = ('<i class="lbar" aria-hidden="true"><b class="%s" style="width:%.0f%%"></b></i>'
               % (_esc(tone), bw))
    return '<span class="limitem"><span class="chip mono">%s</span>%s</span>' % (txt, bar)


def _lim_w(vals):
    """max normalizado (0-100) para dar proporção às micro-barras."""
    nums = []
    for v in vals:
        try:
            nums.append(float(v))
        except (TypeError, ValueError):
            pass
    top = max(nums) if nums else 0.0
    if top <= 0:
        return lambda v: 6.0
    return lambda v: 100.0 * (float(v or 0) / top)


def _render_limits():
    """Limites & métricas minimal: só números + micro-barras, tudo inline."""
    d = cached("limits", LIMITS_TTL, _limits_data)
    prof = d.get("profiles") or []
    rt = d.get("runtime") or {}
    cr = d.get("cron") or {}
    out = ['<section class="card limits" id="limites" data-sec="limites" aria-label="Limites e métricas">']
    out.append('  <div class="card-head"><h2>Limites &amp; métricas</h2>'
               + _sec_toggle("limites", "Limites & métricas") + '</div>')
    out.append('  <div class="lim-grid">')

    # turnos por agente
    w = _lim_w([r.get("max_turns") for r in prof])
    items = [_lim_item("%s <b>%s</b>" % (_esc(r["profile"]),
                   _esc("—" if r.get("max_turns") is None else r.get("max_turns"))),
                   w(r.get("max_turns")) if r.get("max_turns") is not None else None)
             for r in prof]
    out.append('    <div class="lim-row" title="turnos por resposta">'
               '<span class="lim-k">Turnos por agente</span>%s</div>'
               % ("".join(items) or '<span class="dim">sem configs</span>'))

    # concorrência (workers)
    w = _lim_w([r.get("max_children") for r in prof])
    items = [_lim_item("%s <b>%s</b> workers" % (_esc(r["profile"]),
                   _esc("—" if r.get("max_children") is None else r.get("max_children"))),
                   (w(r.get("max_children")) if r.get("max_children") else None),
                   "ok" if r.get("max_children") else "dim")
             for r in prof]
    out.append('    <div class="lim-row" title="workers simultâneos por agente">'
               '<span class="lim-k">Concorrência</span>%s</div>'
               % ("".join(items) or '<span class="dim">sem configs</span>'))

    # tempo máximo por card
    if rt.get("error"):
        out.append('    <div class="lim-row"><span class="lim-k">Tempo máximo por card</span>'
                   '<span class="chip hot">tarefas ilegíveis: %s</span></div>' % _esc(rt["error"]))
    elif rt.get("n"):
        cnts = rt.get("counts") or {}
        w = _lim_w(list(cnts.values()))
        items = [_lim_item("%d cards" % rt["n"]),
                 _lim_item("mín <b>%s</b>" % _esc(_fmt_secs(rt.get("min"))), 0),
                 _lim_item("mediana <b>%s</b>" % _esc(_fmt_secs(rt.get("median"))), 50),
                 _lim_item("máx <b>%s</b>" % _esc(_fmt_secs(rt.get("max"))), 100)]
        for v in sorted(cnts):
            items.append(_lim_item("%s <b>%d</b>" % (_esc(_fmt_secs(v)), cnts[v]), w(cnts[v]), "wip"))
        if rt.get("none"):
            items.append(_lim_item("sem limite <b>%d</b>" % rt["none"], 6, "dim"))
        out.append('    <div class="lim-row" title="tempo máximo dos cards">'
                   '<span class="lim-k">Tempo máximo por card</span>%s</div>' % "".join(items))
    else:
        out.append('    <div class="lim-row"><span class="lim-k">Tempo máximo por card</span>'
                   '<span class="dim">nenhum card com limite de tempo</span></div>')

    # crons
    if cr.get("error"):
        items = ['<span class="chip hot">%s</span>' % _esc(cr["error"])]
    else:
        tot = (cr.get("active", 0) or 0) + (cr.get("paused", 0) or 0) or 1
        w = lambda v: 100.0 * (float(v or 0) / tot)
        items = [_lim_item("ativos <b>%d</b>" % cr.get("active", 0), w(cr.get("active", 0)), "ok"),
                 _lim_item("pausados <b>%d</b>" % cr.get("paused", 0), w(cr.get("paused", 0)), "dim")]
        stc = cr.get("status") or {}
        wst = _lim_w(list(stc.values()))
        for st in sorted(stc):
            lab = _CRON_HUMAN.get(st, st)
            tone = "ok" if st in ("ok", "nunca") else "warn"
            items.append(_lim_item("%s <b>%d</b>" % (_esc(lab), stc[st]), wst(stc[st]), tone))
    out.append('    <div class="lim-row" title="crons ativos e última rodada">'
               '<span class="lim-k">Crons</span>%s</div>' % "".join(items))

    # tarefas por estado (+ micro-barra empilhada)
    st = rt.get("status") or {}
    tot = sum(st.values()) or 1
    items = []
    for k in sorted(st, key=lambda k: (-st[k], k)):
        tone = "ok" if k in ("done", "completed") else (
            "wip" if k in ("running", "in_progress", "ready") else (
                "crit" if k in ("blocked", "failed") else "dim"))
        items.append(_lim_item("%s <b>%d</b>" % (_esc(_STATUS_HUMAN.get(k, k)), st[k]),
                               100.0 * st[k] / tot, tone))
    out.append('    <div class="lim-row" title="tarefas por estado">'
               '<span class="lim-k">Tarefas por estado</span>%s</div>'
               % ("".join(items) or '<span class="dim">—</span>'))
    if st:
        segs = []
        for k in sorted(st, key=lambda k: (-st[k], k)):
            if not st[k]:
                continue
            segs.append('<i class="ls-%s" style="width:%.1f%%"></i>'
                        % (_esc(k), 100.0 * st[k] / tot))
        out.append('    <div class="lim-stack" aria-hidden="true">%s</div>' % "".join(segs))

    out.append('  </div>')
    out.append('</section>')
    return "\n".join(out)


def _top_counts(state, projects, data, now):
    """(agentes ativos agora, itens aguardando você) para decidir estado vazio único."""
    running = state.get("running") or []
    run_ids = {x.get("id") for x in running if isinstance(x, dict)}
    orphan_runs = [r for r in (state.get("runs") or [])
                   if isinstance(r, dict) and r.get("task_id") not in run_ids]
    doing_n = len(running) + len(orphan_runs) + len(state.get("subagents") or [])
    snoozed = active_snoozes(data, now)
    blocked = [b for b in (state.get("blocked") or []) if str(b.get("id") or "") not in snoozed]
    pending_n = 0
    for p in projects:
        for r in p.get("recos") or []:
            if isinstance(r, dict) and _reco_state(r) in ("pending", "awaiting_reapproval"):
                pending_n += 1
    return doing_n, len(blocked) + pending_n


def _summary_chips(state, projects, quota, health, data, now):
    """Resumo do topo (sticky): gateway · rodando · aguardando · quota · saúde."""
    chips = []
    sched = [h for h in (health or []) if isinstance(h, dict)]
    if sched:
        # O chip "gateway" fala SÓ do Hermes webapp (target key "hermes"); falha
        # em site externo (mimoney/consigport/...) aparece no chip "saúde" e não
        # pode virar "gateway fora". Fallback p/ listas antigas sem key.
        gw = [h for h in sched if h.get("key") == "hermes"]
        if not gw:
            gw = sched
        bad = [h for h in gw if not h.get("ok")]
        if bad:
            det = ", ".join("%s (HTTP %s%s)" % (
                h.get("key"), h.get("code") or 0,
                " · " + str(h.get("error")) if h.get("error") else "") for h in bad)
            chips.append(("crit", "gateway", "fora", "Hermes webapp sem resposta: %s" % det))
        else:
            chips.append(("ok", "gateway", "ok", "Hermes webapp respondendo (200)"))
    running_n = len(state.get("running") or []) + len(state.get("subagents") or [])
    chips.append(("wip" if running_n else "", "rodando", str(running_n),
                  "agentes ativos agora (%d)" % running_n))
    snoozed = active_snoozes(data, now)
    blocked = [b for b in (state.get("blocked") or []) if str(b.get("id") or "") not in snoozed]
    pending_n = 0
    for p in projects:
        for r in p.get("recos") or []:
            if isinstance(r, dict) and _reco_state(r) in ("pending", "awaiting_reapproval"):
                pending_n += 1
    wait_n = len(blocked) + pending_n
    chips.append(("warn" if wait_n else "ok", "aguardando", str(wait_n),
                  "%d blocked · %d recomendações" % (len(blocked), pending_n)))
    m = (quota or {}).get("monthly") if isinstance(quota, dict) else None
    if isinstance(m, dict) and m.get("percent") is not None:
        try:
            pct = int(m["percent"])
            tone = "crit" if pct >= 85 else ("warn" if pct >= 60 else "ok")
            wk = ((quota.get("weekly") or {}).get("percent") or 0)
            ro = ((quota.get("rolling") or {}).get("percent") or 0)
            chips.append((tone, "quota", "%d%%" % pct,
                          "mensal %d%% · semanal %d%% · 5h %d%% (OpenCode Go)" % (pct, int(wk), int(ro))))
        except (TypeError, ValueError):
            pass
    if sched:
        ok_n = sum(1 for h in sched if h.get("ok"))
        bad_n = len(sched) - ok_n
        chips.append(("crit" if bad_n else "ok", "saúde", "%d/%d" % (ok_n, len(sched)),
                      "%d ok · %d fora" % (ok_n, bad_n)))
    html = ['<div class="summary" aria-label="Resumo do painel">']
    for tone, key, val, title in chips:
        html.append('  <span class="sumchip%s" title="%s"><i class="sdot" aria-hidden="true"></i>'
                    '<span class="sumk">%s</span><b class="sumv mono">%s</b></span>'
                    % ((" " + tone) if tone else "", _esc(title), _esc(key), _esc(val)))
    html.append('</div>')
    return "\n".join(html)


_AGENT_STATUS_UI = {
    "running": ("wip", "rodando"),
    "done": ("ok", "concluído"),
    "blocked": ("crit", "bloqueado"),
    "needs_input": ("warn", "aguardando você"),
    "waiting": ("wait", "na fila"),
}
_AGENTS_DONE_SHOWN = 5  # done recentes visíveis; o resto fica no próprio arquivo (TTL 24h)


def _agent_iso_ts(iso):
    try:
        dt = datetime.fromisoformat(str(iso or "").replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:  # noqa: BLE001
        return None


def _agent_row_html(ev):
    """Linha de um agente externo: chip, título, status, barra, nota, link."""
    agent = str(ev.get("agent") or "")
    status = str(ev.get("status") or "")
    tone, label = _AGENT_STATUS_UI.get(status, ("wait", status or "?"))
    title = _clean(ev.get("title") or ev.get("task_id") or "", 140)
    progress = ev.get("progress")
    pct = None
    if isinstance(progress, (int, float)) and not isinstance(progress, bool):
        try:
            pct = max(0, min(100, int(round(float(progress)))))
        except (TypeError, ValueError):
            pct = None
    ts = _agent_iso_ts(ev.get("updated_at"))
    meta = ("%d%% · " % pct if pct is not None else "") + (_hhmm(ts) if ts else "—")
    top = ['<span class="ag-chip mono" title="agente">%s</span>' % _esc(agent),
           '<span class="ag-title">%s</span>' % _esc(title),
           '<span class="pill %s">%s</span>' % (_esc(tone), _esc(label)),
           '<span class="ag-meta mono" title="updated_at %s">%s</span>'
           % (_esc(ev.get("updated_at") or ""), _esc(meta))]
    if ev.get("url"):
        top.append('<a class="ag-link" href="%s" target="_blank" rel="noopener noreferrer">'
                   'abrir ↗</a>' % _esc(ev.get("url")))
    out = ['<li class="ag-row" data-agent="%s" data-task="%s" data-status="%s">'
           % (_esc(agent), _esc(ev.get("task_id") or ""), _esc(status)),
           '  <span class="ag-top">%s</span>' % "".join(top)]
    fill_tone = {"blocked": " crit", "needs_input": " warn", "running": "", "waiting": "",
                 "done": ""}.get(status, "")
    if pct is not None:
        out.append('  <div class="ag-bar" role="img" aria-label="progresso %d%%">'
                   '<i class="fill%s" style="width:%d%%"></i></div>' % (pct, fill_tone, pct))
    elif status != "done":
        out.append('  <div class="ag-bar indet" role="img" aria-label="progresso indeterminado">'
                   '<i class="fill"></i></div>')
    if ev.get("note"):
        out.append('  <span class="ag-note">%s</span>' % _esc(_clean(ev.get("note"), 500)))
    out.append('</li>')
    return "\n".join(out)


def _render_agents(events, now_ts=None):
    """Seção 'Agentes' (ingest genérico). Não renderiza nada sem eventos."""
    evs = [e for e in (events or []) if isinstance(e, dict) and e.get("agent") and e.get("status")]
    if not evs:
        return ""
    evs.sort(key=lambda e: _agent_iso_ts(e.get("updated_at")) or 0, reverse=True)
    active = [e for e in evs if e.get("status") != "done"]
    done = [e for e in evs if e.get("status") == "done"]
    agents_n = len({e.get("agent") for e in active})
    out = ['<section class="card block wide agents-sec" id="agentes" data-sec="agentes" aria-label="Agentes">']
    head = ['<h2>Agentes</h2>']
    if active:
        head.append('<span class="seccount" title="%d evento(s) ativo(s) · %d agente(s)">%d</span>'
                    % (len(active), agents_n, len(active)))
        head.append('<span class="pill wip">%d rodando</span>'
                    % len([e for e in active if e.get("status") == "running"]))
    if done:
        head.append('<span class="pill wait">%d concluído%s</span>'
                    % (len(done), "" if len(done) == 1 else "s"))
    head.append(_sec_toggle("agentes", "Agentes"))
    out.append('  <div class="card-head">%s</div>' % "".join(head))
    if active:
        out.append('  <ul class="agents">')
        for ev in active:
            out.append(_agent_row_html(ev))
        out.append('  </ul>')
    if done:
        out.append('  <details class="ag-done">')
        out.append('    <summary>%d concluído%s · recentes (24h)</summary>'
                   % (len(done), "" if len(done) == 1 else "s"))
        out.append('    <ul class="agents">')
        for ev in done[:_AGENTS_DONE_SHOWN]:
            out.append(_agent_row_html(ev))
        out.append('    </ul>')
        out.append('  </details>')
    out.append('</section>')
    return "\n".join(out)


def build_page(data, state, quota, hw, health, ver, base, flash, err, now, notice=None, agents=None):
    projects = [p for p in (data.get("projects") or []) if isinstance(p, dict)]
    counts = state.get("counts") or {}
    now_txt = now.strftime("%Y-%m-%d · %H:%M") + " BRT"
    parts = []
    parts.append('<!doctype html>\n<html lang="pt-BR">\n<head>\n<meta charset="utf-8">')
    parts.append('<meta name="viewport" content="width=device-width, initial-scale=1">')
    parts.append('<meta name="painel-version" content="%s">' % _esc(ver))
    parts.append('<meta name="color-scheme" content="dark">')
    parts.append('<title>painel · %d projetos</title>' % len(projects))
    parts.append('<style>%s</style>\n</head>\n<body>\n<main class="wrap">' % V2_CSS)
    parts.append('<header class="top" id="top">')
    parts.append('  <div class="topbar"><div class="brand"><span class="pulse" aria-hidden="true"></span>'
                 '<h1><span class="proj-a">painel</span> <span class="sep">·</span> '
                 '<span class="proj-b">%d projetos</span></h1></div>' % len(projects))
    parts.append('  <div class="meta"><span class="chip">snapshot <b>%s</b></span>'
                 '<span class="chip mono" id="vp" title="viewport (largura × altura)">%d×%d</span>'
                 '<span class="watch micro" id="watch" data-state="checking" role="status" aria-live="polite">'
                 '<span class="wdot" aria-hidden="true"></span>'
                 '<span class="wver mono">v<span id="ver">%s</span></span>'
                 '<span class="wsep" aria-hidden="true">·</span>'
                 '<span class="wtime mono" id="wtime" title="última checagem">—</span>'
                 '<span class="wsep" aria-hidden="true">·</span>'
                 '<button id="wbtn" type="button" title="checar agora" aria-label="checar agora">↻</button>'
                 '<span class="wstate" id="wtext" hidden>verificando atualização…</span>'
                 '</span></div></div>'
                 % (_esc(now_txt), VP_W, VP_H, _esc(ver)))
    parts.append(_summary_chips(state, projects, quota, health, data, now))
    parts.append('</header>')
    if flash:
        parts.append('<div class="flash ok" role="status">✅ %s%s</div>' % (_esc(flash), _flash_copy_ids(flash)))
    if err:
        parts.append('<div class="flash err" role="alert">⚠️ %s</div>' % _esc(err))
    if notice:
        parts.append('<div class="flash info" role="status">%s</div>' % _esc(notice))
    codes = _reco_short_codes(projects)
    doing_n, attn_n = _top_counts(state, projects, data, now)
    doing_html = _render_doing(state, now.timestamp(), data)
    attn_html = _render_attention(state, projects, base, codes=codes,
                                  snoozed=active_snoozes(data, now),
                                  refines=open_blocked_refines(data),
                                  card_changelogs=data.get("card_changelogs"),
                                  validate_urls=data.get("validate_urls"))
    if doing_n == 0 and attn_n == 0:
        # tudo tranquilo: UMA linha slim no topo do conteúdo (não duas vazias)
        parts.append('<div class="idle ok" id="doing" role="status">'
                     '<span class="att-dot"></span><span id="attn"></span>'
                     '✓ tudo tranquilo · 0 ativos · 0 pendentes</div>')
        if attn_html:
            parts.append(attn_html)
    else:
        if doing_html:
            parts.append(doing_html)
        else:
            parts.append('<span id="doing" hidden></span>')
        if attn_n == 0:
            parts.append('<span id="attn" hidden></span>')
            if attn_html:
                parts.append(attn_html)
        else:
            parts.append(attn_html)
    parts.append('<section class="panels">')
    parts.append(_render_health(health))
    parts.append(_render_quota(quota))
    parts.append(_render_ec2(hw))
    parts.append(_render_limits())
    parts.append(_render_fila(state))
    parts.append('</section>')
    agents_html = _render_agents(agents, now.timestamp())
    if agents_html:
        parts.append(agents_html)
    parts.append('<section class="grid" data-sec="projects" aria-label="Projetos">')
    parts.append('<div class="subhead proj-head">Projetos <span class="dim">· %d</span>%s</div>'
                 % (len(projects), _sec_toggle("projects", "Projetos")))
    for p in projects:
        parts.append(_render_project(p, counts, base, codes=codes))
    parts.append('</section>')
    parts.append('<footer>'
                 '<span>auto-refresh 15s · fonte: <code>painel-state.json</code> + kanban.db + quota + hardware + health</span>'
                 '</footer>')
    parts.append('</main>')
    try:
        steps_map = build_all_steps(state, now.timestamp())
    except Exception:  # noqa: BLE001 — detalhamento nunca derruba a página
        steps_map = {}
    parts.append(_render_steps_layer())
    raw_steps = json.dumps(steps_map, ensure_ascii=False, default=str).replace("</", "<\\/")
    raw_steps = raw_steps.encode("utf-8", "replace").decode("utf-8")  # surrogates de logs/DB
    parts.append('<script type="application/json" id="steps-data">%s</script>' % raw_steps)
    parts.append('<script>%s</script>\n</body>\n</html>' % V2_JS)
    return "\n".join(parts).encode("utf-8", "replace").decode("utf-8")  # idem p/ HTML inteiro


def _render_steps_layer():
    """Drawer de detalhamento por passos (abre ao clicar em item em andamento)
    + modal de atalhos (tecla ?). Conteúdo preenchido pelo JS a partir do
    JSON embutido (#steps-data) e atualizado por /painel/steps?id=…"""
    return (
        '<div class="steps-layer" id="steps-layer" hidden>'
        '<div class="steps-backdrop" data-steps-close></div>'
        '<aside class="steps-panel" id="steps-drawer" role="dialog" aria-modal="true" '
        'aria-labelledby="steps-title" tabindex="-1">'
        '<header class="steps-head">'
        '<div class="steps-headtop"><span class="steps-kicker">⏱ detalhamento · passos</span>'
        '<button type="button" class="btn-x" data-steps-close aria-label="Fechar detalhamento (Esc)" title="Fechar (Esc)">✕</button></div>'
        '<h3 id="steps-title">carregando…</h3>'
        '<div class="steps-meta mono" id="steps-meta"></div>'
        '</header>'
        '<div class="steps-body" id="steps-body" aria-live="polite"></div>'
        '<footer class="steps-foot mono" id="steps-foot"></footer>'
        '</aside></div>\n'
        '<div class="modal-backdrop" id="keys-modal" data-modal hidden>'
        '<div class="modal" role="dialog" aria-modal="true" aria-labelledby="keys-title" tabindex="-1">'
        '<div class="modal-head"><h2 id="keys-title">⌨ atalhos</h2>'
        '<button type="button" class="btn-ghost modal-x" data-modal-close aria-label="fechar atalhos">✕</button></div>'
        '<p class="modal-text"><b>j</b> / <b>k</b> percorrem itens aguardando e em andamento · '
        '<b>Enter</b> abre o detalhamento (ou o primeiro botão do item) · '
        '<b>Esc</b> fecha · <b>?</b> mostra esta ajuda</p>'
        '<p class="modal-hint">Enter num card em andamento abre o <b>detalhamento em passos</b> '
        '(o que já rodou, tempo de cada passo, passo atual e total).</p>'
        '</div></div>'
    )

__all__ = [
    "LIMITS_TTL",
    "LIMIT_PROFILES",
    "MILIFE_PREVIEW_RE",
    "STATE_DB",
    "STEPS_ALL_CAP",
    "STEPS_GROUP_GAP",
    "STEPS_MAX",
    "V2_CSS",
    "V2_JS",
    "VALIDATE_TENANT_EXTRA",
    "VALIDATE_TENANT_URLS",
    "WHAT_MAX_ITEMS",
    "_ASSET_MENTION_RE",
    "_CL_STOP",
    "_CRON_HUMAN",
    "_DELEG_ID_RE",
    "_IMG_MENTION_RE",
    "_MD_BULLET_RE",
    "_MD_LINK_RE",
    "_PROD_RE",
    "_PROMO_RE",
    "_REPORT_NAME_RE",
    "_REPORT_SKIP_DIRS",
    "_RE_TITLE_REFINAR",
    "_RE_TITLE_TASK",
    "_RE_TITLE_TENANT",
    "_SHORT_TITLE_LIMIT",
    "_STATUS_HUMAN",
    "_STEPS_ID_RE",
    "_STEPS_TOOL_ARG_RE",
    "_allowed_state_db",
    "_approve_button",
    "_approve_modal",
    "_atoms_flat",
    "_bar",
    "_blocked_changelog",
    "_blocked_changelog_box",
    "_blocked_modal",
    "_brief_title",
    "_bullets_from_text",
    "_card_asset_url",
    "_card_changelog",
    "_card_is_asset",
    "_card_last_comment",
    "_card_preview_url",
    "_card_report_path",
    "_card_validate_text",
    "_card_what",
    "_changelog_box",
    "_changelog_ul",
    "_cl_tokens",
    "_clean_md_inline",
    "_clean_note",
    "_clock",
    "_dev_link",
    "_dev_url",
    "_dtitle_html",
    "_dur_txt",
    "_elapsed_since",
    "_esc",
    "_find_report_in",
    "_flash_copy_ids",
    "_fmt_brt",
    "_fmt_dur",
    "_fmt_secs",
    "_git",
    "_group_atoms",
    "_hhmm",
    "_img_url",
    "_is_promo_reco",
    "_limits_cron",
    "_limits_data",
    "_limits_profiles",
    "_limits_runtime",
    "_looks_dev",
    "_modal_id",
    "_norm_progress",
    "_normalize_what_entry",
    "_num",
    "_parse_deleg_log",
    "_prodgap_html",
    "_promote_modal",
    "_project_dev_url",
    "_reco_actions",
    "_reco_forms",
    "_reco_short_codes",
    "_reco_state",
    "_ref_version",
    "_refine_box",
    "_refine_toggle",
    "_related_entregue",
    "_render_attention",
    "_render_doing",
    "_render_agents",
    "_render_fila",
    "_render_health",
    "_render_limits",
    "_render_quota",
    "_render_ec2",
    "_render_project",
    "_render_reco_item",
    "_render_reco_row",
    "_render_run_progress",
    "_render_snoozed_box",
    "_render_steps_layer",
    "_agents_sig",
    "_resolve_blocked_validate",
    "_resolve_ref",
    "_ro_connect",
    "_run_eta",
    "_run_meta_progress",
    "_run_pct",
    "_run_progress",
    "_run_tone",
    "_sec_toggle",
    "_session_atoms",
    "_short_title",
    "_short_txt",
    "_state_progress",
    "_steps_finish",
    "_subagent_tool_label",
    "_summary_chips",
    "_tile",
    "_tone_quota",
    "_tool_summary",
    "_valid_http",
    "_validate_entry_from",
    "_validate_html",
    "_validate_links",
    "_version_for",
    "_what_html",
    "_yaml_load",
    "_yaml_loose",
    "archive_cards",
    "build_all_steps",
    "build_page",
    "build_steps",
    "clear_prodgaps",
    "prod_gap",
    "project_done_ids",
]
