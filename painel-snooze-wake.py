#!/usr/bin/env python3
"""painel-snooze-wake.py — libera os cards "adiados" do painel quando vence o prazo.

O botão ⏰ Adiar do painel grava em painel-state.json:
    "snoozed": {"t_xxx": {"until": "2026-12-22T07:00:00-03:00", "set_at": "...", "title": "..."}}

Este script (determinístico, sem LLM) remove os snoozes vencidos (until <= agora)
e anuncia cada card que voltou para "aguardando você". Roda diariamente às 07:00
America/Sao_Paulo via cron `hermes cron create "0 7 * * *" --name painel-snooze-wake
--script painel-snooze-wake.py --no-agent --timezone America/Sao_Paulo --deliver origin`.

- stdout vazio = nada venceu (cron fica silencioso).
- Se o card deixou de estar blocked no kanban (alguém desbloqueou na mão),
  o snooze é descartado sem anúncio.
- O render do painel também ignora snoozes vencidos, então o card reaparece
  mesmo se o cron atrasar/estiver parado.

Uso (teste): python3 painel-snooze-wake.py [--now 2026-12-22T07:00:00-03:00] [--state PATH]
"""
import argparse
import json
import os
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta, timezone

BRT = timezone(timedelta(hours=-3))


def _parse_iso(value):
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


def _state_path(arg):
    if arg:
        return arg
    env = os.environ.get("PAINEL_STATE")
    if env:
        return env
    home = os.path.expanduser(os.environ.get("PANEL_DATA_DIR")
                              or os.environ.get("PAINEL_HERMES_HOME")
                              or os.environ.get("HERMES_HOME") or "~/.hermes")
    return os.path.join(home, "shared", "painel-state.json")


def _kanban_db(arg):
    if arg:
        return arg
    env = os.environ.get("KANBAN_DB") or os.environ.get("HERMES_KANBAN_DB")
    if env:
        return env
    home = os.path.expanduser(os.environ.get("PANEL_DATA_DIR")
                              or os.environ.get("PAINEL_HERMES_HOME")
                              or os.environ.get("HERMES_HOME") or "~/.hermes")
    return os.path.join(home, "kanban.db")


def _card_status(db_path, tid):
    try:
        uri = "file:%s?mode=ro" % os.path.abspath(db_path)
        con = sqlite3.connect(uri, uri=True, timeout=5)
    except sqlite3.Error:
        return None
    try:
        row = con.execute("SELECT status FROM tasks WHERE id = ?", (tid,)).fetchone()
        return row[0] if row else None
    except sqlite3.Error:
        return None
    finally:
        try:
            con.close()
        except sqlite3.Error:
            pass


def _save_atomic(path, data):
    d = os.path.dirname(os.path.abspath(path)) or "."
    fd, tmp = tempfile.mkstemp(prefix=".painel-state.", suffix=".tmp", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def wake(state_path, db_path, now, check_kanban=True):
    """Remove snoozes vencidos; devolve lista de linhas para anunciar."""
    with open(state_path, encoding="utf-8") as fh:
        data = json.load(fh)
    sn = data.get("snoozed")
    if not isinstance(sn, dict) or not sn:
        return []
    keep, woken = {}, []
    for tid, ent in sn.items():
        if not isinstance(ent, dict):
            continue
        until = _parse_iso(ent.get("until"))
        if until is not None and until > now:
            keep[tid] = ent
            continue
        if check_kanban:
            status = _card_status(db_path, tid)
            if status is not None and status != "blocked":
                continue  # card saiu de blocked por fora: snooze perdeu sentido
        until_txt = until.strftime("%d/%m às %H:%M") if until else "prazo"
        title = str(ent.get("title") or "").strip()
        woken.append("⏰ Card %s voltou para aguardando você%s (adiado até %s BRT)" % (
            tid, (" — " + title) if title else "", until_txt))
    if keep:
        data["snoozed"] = keep
    else:
        data.pop("snoozed", None)
    data["updated"] = now.isoformat(timespec="seconds")
    _save_atomic(state_path, data)
    return woken


def main(argv=None):
    ap = argparse.ArgumentParser(description="Libera cards adiados do painel quando vence o prazo.")
    ap.add_argument("--state", default=None, help="caminho do painel-state.json")
    ap.add_argument("--kanban-db", default=None, help="caminho do kanban.db (para checar status)")
    ap.add_argument("--now", default=None, help="ISO 8601 para simular o horário atual")
    ap.add_argument("--no-kanban", action="store_true", help="não checa o status no kanban.db")
    args = ap.parse_args(argv)
    now = _parse_iso(args.now) if args.now else datetime.now(BRT)
    if now is None:
        sys.stderr.write("painel-snooze-wake: --now inválido: %r\n" % args.now)
        return 2
    state_path = _state_path(args.state)
    if not os.path.isfile(state_path):
        return 0  # sem state: nada a fazer (silencioso)
    try:
        lines = wake(state_path, _kanban_db(args.kanban_db), now,
                     check_kanban=not args.no_kanban)
    except (OSError, ValueError) as exc:
        sys.stderr.write("painel-snooze-wake: falhou: %s\n" % exc)
        return 1
    for line in lines:
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
