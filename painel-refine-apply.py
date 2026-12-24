#!/usr/bin/env python3
"""painel-refine-apply.py — registra o card do refinamento e drena a fila.

Usado pelo cron do lead (painel-refine-requests) depois que ele cria o card
do dev para um pedido de "✏️ Refinar" do painel:

  # pedido real: grava task_id + state=in_dev na reco e remove a linha da fila
  python3 ~/.hermes/scripts/painel-refine-apply.py --id <reco_id> --task-id t_xxx

  # entrada de teste (id TEST-...): NÃO mexe no painel-state, só drena a linha
  python3 ~/.hermes/scripts/painel-refine-apply.py --id TEST-abc

  # só drena (sem card)
  python3 ~/.hermes/scripts/painel-refine-apply.py --id <reco_id> --drop-only

Saída: um JSON numa linha
  {"ok": true, "id": "...", "task_id": "t_xxx", "state": "in_dev",
   "dropped": 1, "queue_remaining": 0}
exit 0 = ok · exit 1 = erro (nada é drenado se o estado não pôde ser gravado).

Overrides p/ testes: PAINEL_QUEUE, PAINEL_STATE.
"""
import argparse
import fcntl
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone

HERMES_HOME = os.path.expanduser(
    os.environ.get("PANEL_DATA_DIR") or os.environ.get("PAINEL_HERMES_HOME")
    or "~/.hermes")
PAINEL_STATE = os.environ.get("PAINEL_STATE") or os.path.join(HERMES_HOME, "shared", "painel-state.json")
PAINEL_QUEUE = os.environ.get("PAINEL_QUEUE") or os.path.join(HERMES_HOME, "shared", "painel-queue.jsonl")
RECO_ID_RE = re.compile(r"^[A-Za-z0-9_.\-]{2,80}$")
TASK_ID_RE = re.compile(r"^t_[0-9a-f]{6,16}$")
BRT = timezone(timedelta(hours=-3))


def fail(msg, **extra):
    out = {"ok": False, "error": msg}
    out.update(extra)
    print(json.dumps(out, ensure_ascii=False))
    sys.exit(1)


def find_reco(data, rid):
    for proj in data.get("projects") or []:
        if not isinstance(proj, dict):
            continue
        for reco in proj.get("recos") or []:
            if isinstance(reco, dict) and reco.get("id") == rid:
                return proj, reco
    return None


def mark_in_dev(rid, task_id):
    """Grava task_id + state=in_dev na reco (preserva o resto do JSON)."""
    try:
        with open(PAINEL_STATE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        fail("painel-state.json ausente: %s" % PAINEL_STATE)
    except Exception as exc:  # noqa: BLE001
        fail("painel-state.json inválido: %s" % exc)
    found = find_reco(data, rid)
    if not found:
        fail("recomendação %s não encontrada no painel-state.json" % rid)
    _proj, reco = found
    st = str(reco.get("state") or "").strip().lower()
    if st in ("approved", "done"):
        fail("recomendação %s já está %s — não dá para mandar pra dev" % (rid, st))
    reco["state"] = "in_dev"
    reco["task_id"] = task_id
    reco["status"] = "pendente"
    for k in ("card_id", "card_tenant", "approved_at", "deferred_at"):
        reco.pop(k, None)
    data["updated"] = datetime.now(BRT).isoformat(timespec="seconds")
    tmp = "%s.tmp.%d" % (PAINEL_STATE, os.getpid())
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, PAINEL_STATE)
    return True


def drain(rid):
    """Remove da fila todas as linhas com o id dado (lock exclusivo). Retorna (removidas, restantes)."""
    if not os.path.exists(PAINEL_QUEUE):
        return 0, 0
    removed = 0
    with open(PAINEL_QUEUE, "r+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            keep = []
            for raw in fh:
                s = raw.strip()
                if not s:
                    continue
                try:
                    ent = json.loads(s)
                except Exception:
                    keep.append(raw if raw.endswith("\n") else raw + "\n")
                    continue
                if isinstance(ent, dict) and str(ent.get("id") or "").strip() == rid:
                    removed += 1
                    continue
                keep.append(raw if raw.endswith("\n") else raw + "\n")
            fh.seek(0)
            fh.truncate()
            fh.writelines(keep)
            fh.flush()
            os.fsync(fh.fileno())
            remaining = len(keep)
        finally:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
    return removed, remaining


def main():
    ap = argparse.ArgumentParser(description="Registra card do refinamento e drena a fila do painel.")
    ap.add_argument("--id", required=True, help="id da recomendação (ou TEST-... para entrada de teste)")
    ap.add_argument("--task-id", default="", help="card criado no kanban (t_xxx)")
    ap.add_argument("--drop-only", action="store_true", help="só remove a linha da fila (sem tocar no estado)")
    args = ap.parse_args()

    rid = (args.id or "").strip()
    tid = (args.task_id or "").strip()
    if not RECO_ID_RE.match(rid):
        fail("id inválido: %r" % rid)
    is_test = rid.startswith("TEST-")
    if tid and not TASK_ID_RE.match(tid):
        fail("task-id inválido: %r" % tid)
    if is_test and tid:
        fail("id TEST- não pode receber task_id (não criar card real de teste)")

    if args.drop_only or is_test or not tid:
        removed, remaining = drain(rid)
        print(json.dumps({"ok": True, "id": rid, "task_id": None,
                          "state": None, "dropped": removed,
                          "queue_remaining": remaining, "test": is_test}, ensure_ascii=False))
        return

    mark_in_dev(rid, tid)
    removed, remaining = drain(rid)
    print(json.dumps({"ok": True, "id": rid, "task_id": tid, "state": "in_dev",
                      "dropped": removed, "queue_remaining": remaining}, ensure_ascii=False))


if __name__ == "__main__":
    main()
