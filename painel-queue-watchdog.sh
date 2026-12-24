#!/usr/bin/env bash
# painel-queue-watchdog.sh — monitor determinístico da fila de refinos do painel.
#
# Lê ~/.hermes/shared/painel-queue.jsonl (fila de pedidos de "✏️ Refinar" do
# painel) e imprime o estado atual. SÓ LEITURA (nada é escrito/removido).
#
# Saída (determinística; muda só quando a fila muda — é isso que acorda o cron):
#
#   # painel-refine: <N> pendente(s) · hash <sha256-12>
#   <reco_id>|<tenant>|<projeto>|<ts>|<pedido do usuário>|<texto da reco>
#
# - linhas em ordem de ts (empate: id) — mesma fila => mesma saída.
# - campos com "|" viram "/" e quebras de linha viram " / " (1 pedido = 1 linha).
# - fila vazia/ausente => stdout VAZIO (exit 0): monitor não dispara nada.
# - <projeto> e <texto da reco> são enriquecidos do painel-state.json
#   (se a reco não existir mais: projeto="-" e texto="").
#
# Overrides p/ testes: PAINEL_QUEUE=/path/fila.jsonl PAINEL_STATE=/path/state.json
set -euo pipefail

QUEUE="${PAINEL_QUEUE:-$HOME/.hermes/shared/painel-queue.jsonl}"
STATE="${PAINEL_STATE:-$HOME/.hermes/shared/painel-state.json}"

if [ ! -f "$QUEUE" ]; then
  exit 0   # sem fila = nada pendente (stdout vazio)
fi

exec python3 - "$QUEUE" "$STATE" <<'PY'
import hashlib, json, os, sys

queue_path, state_path = sys.argv[1], sys.argv[2]

def clean(s, limit=1200):
    s = " ".join(str(s or "").split())
    if len(s) > limit:
        s = s[: limit - 1].rstrip() + "…"
    return s.replace("|", "/")

# contexto das recos (projeto + texto original) — leitura apenas
reco_ctx = {}
try:
    with open(state_path, "r", encoding="utf-8") as fh:
        st = json.load(fh)
    for proj in st.get("projects") or []:
        if not isinstance(proj, dict):
            continue
        pname = proj.get("name") or proj.get("slug") or "-"
        ptenant = proj.get("tenant") or proj.get("slug") or ""
        for r in proj.get("recos") or []:
            if isinstance(r, dict) and r.get("id"):
                reco_ctx[str(r["id"])] = (
                    pname,
                    str(r.get("tenant") or ptenant or ""),
                    clean(r.get("texto") or "", 600),
                )
except Exception:
    pass

rows = []
try:
    with open(queue_path, "r", encoding="utf-8") as fh:
        for raw in fh:
            raw = raw.strip()
            if not raw:
                continue
            try:
                ent = json.loads(raw)
            except Exception:
                continue
            if not isinstance(ent, dict):
                continue
            rid = str(ent.get("id") or "").strip()
            text = clean(ent.get("text"))
            if not rid or not text:
                continue
            pname, ptenant, rtext = reco_ctx.get(rid, ("-", "", ""))
            tenant = clean(ent.get("tenant") or ptenant or "-", 80)
            rows.append((str(ent.get("ts") or ""), rid, tenant, clean(pname, 80), text, rtext))
except FileNotFoundError:
    sys.exit(0)

if not rows:
    sys.exit(0)

rows.sort(key=lambda r: (r[0], r[1]))
lines = ["%s|%s|%s|%s|%s|%s" % (r[1], r[2], r[3], r[0], r[4], r[5]) for r in rows]
digest = hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()[:12]
print("# painel-refine: %d pendente(s) · hash %s" % (len(lines), digest))
for ln in lines:
    print(ln)
PY
