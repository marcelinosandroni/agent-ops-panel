#!/usr/bin/env python3
"""test_painel_server.py — testes do painel v2 sobre CÓPIAS (db, state, prints).

Nunca toca no board real: copia ~/.hermes/kanban.db e painel-state.json para um
tmpdir, injeta um card blocked de TESTE e roda render / approve / approve-reco
(CLI real, com HERMES_KANBAN_DB apontando para a cópia).

Rodar:  cd ~/.hermes/scripts && /usr/bin/python3 -m unittest test_painel_server -v
"""

import http.client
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
import unittest
import urllib.error
import urllib.parse
import urllib.request

import painel_server as ps

REAL_DATA_DIR = os.path.expanduser(
    os.environ.get("PANEL_DATA_DIR") or os.environ.get("PAINEL_HERMES_HOME") or "~/.hermes")
REAL_DB = os.environ.get("PANEL_KANBAN_DB") or os.environ.get("KANBAN_DB") or os.path.join(
    REAL_DATA_DIR, "kanban.db")
REAL_STATE = os.environ.get("PANEL_STATE_FILE") or os.environ.get("PAINEL_STATE") or os.path.join(
    REAL_DATA_DIR, "shared", "painel-state.json")
REAL_HTML = os.environ.get("PAINEL_HTML") or os.path.join(
    REAL_DATA_DIR, "shared", "painel.html")
SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))

# PNG 1x1 mínimo
PNG_1X1 = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000a49444154789c63000100000500010d0a2db40000000049454e44ae426082"
)


class PainelServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="painel-test-")
        cls.db = os.path.join(cls.tmp, "kanban.db")
        shutil.copy2(REAL_DB, cls.db)
        con = sqlite3.connect(cls.db)
        now = int(time.time())
        # o kanban.db real é vivo (cards reais blocked/em dev aparecem e somem):
        # neutraliza qualquer blocked real na CÓPIA para o fixture ser determinístico
        con.execute("UPDATE tasks SET status='ready', block_kind=NULL WHERE status='blocked'")
        # cards idempotentes de aprovações antigas (painel-reco-*) já existem no
        # board real (inclusive done): o create idempotente devolveria o card
        # antigo e a reco viraria 'done' -> remove da CÓPIA para o approve criar
        # um card novo de verdade.
        con.execute("DELETE FROM tasks WHERE idempotency_key LIKE 'painel-reco-%'")
        # cards que uma promoção já arquivou no board real voltam a done na CÓPIA
        # (o teste de includes espera os done derivados do kanban).
        con.execute("UPDATE tasks SET status='done' WHERE status='archived' "
                    "AND id IN ('t_9b4168dc','t_f833fc6a','t_7d4984d7')")
        con.execute(
            "INSERT INTO tasks (id,title,body,assignee,status,priority,created_by,"
            "created_at,workspace_kind,tenant,block_kind) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            ("t_5e5e0001", "TESTE unit — precisa aprovação do usuário", "teste",
             "dev", "blocked", 0, "dev", now, "scratch", "milife", "needs_input"))
        con.execute(
            "INSERT INTO task_comments (task_id,author,body,created_at) VALUES (?,?,?,?)",
            ("t_5e5e0001", "dev",
             "BLOCKED: gasto de R$ 50 no plano pago — aguardando OK do usuário", now))
        con.execute(
            "INSERT INTO tasks (id,title,body,assignee,status,priority,created_by,"
            "created_at,workspace_kind,tenant,block_kind) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            ("t_5e5e0002", "TESTE unit — card que não está blocked", "teste",
             "dev", "todo", 0, "dev", now, "scratch", "milife", None))
        con.commit()
        con.close()

        # prints de teste: um PNG dentro da pasta permitida + um segredo fora
        cls.prints = os.path.join(cls.tmp, "prints")
        os.makedirs(cls.prints, exist_ok=True)
        with open(os.path.join(cls.prints, "ok.png"), "wb") as fh:
            fh.write(PNG_1X1)
        with open(os.path.join(cls.prints, "nao-e-imagem.txt"), "w") as fh:
            fh.write("segredo")
        cls.secret_png = os.path.join(cls.tmp, "secret.png")
        with open(cls.secret_png, "wb") as fh:
            fh.write(PNG_1X1)

        cls.state_src = os.path.join(cls.tmp, "painel-state.src.json")
        shutil.copy2(REAL_STATE, cls.state_src)
        # o painel-state.json real é editorial/vivo (recos podem estar aprovadas):
        # normaliza a cópia de teste para todas as recos pendentes (fixture estável)
        with open(cls.state_src, encoding="utf-8") as fh:
            st = json.load(fh)
        for p in st.get("projects") or []:
            for r in p.get("recos") or []:
                r["status"] = "pendente"
                for k in ("card_id", "card_tenant", "approved_at", "deferred_at",
                          "state", "task_id"):
                    r.pop(k, None)
        # snoozes são estado vivo do usuário: zera na cópia p/ fixture determinístico
        st.pop("snoozed", None)
        with open(cls.state_src, "w", encoding="utf-8") as fh:
            json.dump(st, fh, ensure_ascii=False, indent=2)

        cls._orig = (ps.KANBAN_DB, ps.PAINEL_STATE, ps.PAINEL_HTML,
                     ps.PAINEL_IMG_DIRS, ps.PAINEL_IMG_ROOT, ps.CACHE_DISABLED,
                     ps.webapp_session_ok, ps.fetch_quota, ps.fetch_health, ps.HEALTH_TARGETS,
                     ps.DELEG_LIVE)
        cls._orig_auth = (ps.AUTH_MODE, ps.PANEL_TOKEN)
        # a suíte legada exercita o gate do webapp do Hermes; isola o modo
        ps.AUTH_MODE = "hermes"
        cls._orig_queue = ps.PAINEL_QUEUE
        cls._orig_prod_repos = ps.PROD_REPOS
        # "falta subir prod" depende do git real dos 7 repos (muda com o tempo):
        # zera o mapa por padrão; os testes do badge usam repos temporários.
        ps.PROD_REPOS = {}
        ps.clear_prodgaps()
        ps.KANBAN_DB = cls.db
        ps.PAINEL_HTML = REAL_HTML
        ps.PAINEL_IMG_DIRS = [os.path.realpath(cls.prints)]
        ps.PAINEL_IMG_ROOT = cls.prints
        ps.CACHE_DISABLED = True
        # subagents: diretório isolado e vazio (o real tem delegações vivas -> não determinístico)
        cls.deleg_dir = os.path.join(cls.tmp, "deleg-live")
        os.makedirs(cls.deleg_dir, exist_ok=True)
        ps.DELEG_LIVE = cls.deleg_dir
        ps.webapp_session_ok = lambda cookie: (True, [])
        ps.fetch_quota = lambda: {
            "ok": True, "error": None,
            "monthly": {"status": "ok", "percent": 32, "resetsAt": "2027-01-07T13:10:06.000Z"},
            "weekly": {"status": "ok", "percent": 28, "resetsAt": "2026-12-21T00:00:00.000Z"},
            "rolling": {"status": "ok", "percent": 19, "resetsAt": "2026-12-20T15:18:36.000Z"},
        }
        ps.fetch_health = lambda: [
            {"key": "hermes", "label": "Hermes webapp", "url": "http://127.0.0.1:9120/api/health", "ok": True, "code": 200, "ms": 3, "error": None},
            {"key": "portfolio-dev", "label": "Portfólio dev", "url": "https://dev.marcelinosandroni.com", "ok": True, "code": 307, "ms": 21, "error": None},
            {"key": "portfolio-prod", "label": "Portfólio prod", "url": "https://marcelinosandroni.com", "ok": True, "code": 307, "ms": 38, "error": None},
            {"key": "mimoney-prod", "label": "MiMoney prod", "url": "https://mimoney.marcelinosandroni.com/api/health", "ok": False, "code": 503, "ms": 900, "error": None},
            {"key": "mimoney-dev", "label": "MiMoney dev", "url": "https://mimoney.dev.marcelinosandroni.com/api/health", "ok": True, "code": 200, "ms": 120, "error": None},
            {"key": "milife-dev", "label": "Milife dev", "url": "https://milife.dev.marcelinosandroni.com", "ok": True, "code": 307, "ms": 80, "error": None},
            {"key": "consigport", "label": "ConsigPort", "url": "https://consigport.marcelinosandroni.com", "ok": True, "code": 200, "ms": 30, "error": None},
            {"key": "sddai", "label": "SDD AI site", "url": "https://sddai.marcelinosandroni.com", "ok": True, "code": 200, "ms": 25, "error": None},
        ]

    @classmethod
    def tearDownClass(cls):
        (ps.KANBAN_DB, ps.PAINEL_STATE, ps.PAINEL_HTML, ps.PAINEL_IMG_DIRS,
         ps.PAINEL_IMG_ROOT, ps.CACHE_DISABLED, ps.webapp_session_ok,
         ps.fetch_quota, ps.fetch_health, ps.HEALTH_TARGETS, ps.DELEG_LIVE) = cls._orig
        ps.PAINEL_QUEUE = cls._orig_queue
        ps.PROD_REPOS = cls._orig_prod_repos
        ps.AUTH_MODE, ps.PANEL_TOKEN = cls._orig_auth
        ps.clear_prodgaps()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        # state novo por teste (testes que mutam o JSON não contaminam os outros)
        self.state_path = os.path.join(self.tmp, "painel-state.json")
        shutil.copy2(self.state_src, self.state_path)
        ps.PAINEL_STATE = self.state_path
        # fila de refino isolada por teste (nunca toca a fila real)
        self.queue_path = os.path.join(self.tmp, "painel-queue.jsonl")
        if os.path.exists(self.queue_path):
            os.remove(self.queue_path)
        ps.PAINEL_QUEUE = self.queue_path
        ps.webapp_session_ok = lambda cookie: (True, [])
        ps.CACHE_DISABLED = True
        ps.clear_caches()
        self._reblock()

    def _queue_lines(self):
        if not os.path.exists(self.queue_path):
            return []
        with open(self.queue_path, encoding="utf-8") as fh:
            return [json.loads(l) for l in fh if l.strip()]

    def _load_state(self):
        with open(self.state_path, encoding="utf-8") as fh:
            return json.load(fh)

    def _reblock(self):
        con = sqlite3.connect(self.db)
        con.execute("UPDATE tasks SET status='blocked', block_kind='needs_input' "
                    "WHERE id='t_5e5e0001'")
        con.execute("DELETE FROM task_comments WHERE task_id='t_5e5e0001'")
        con.execute(
            "INSERT INTO task_comments (task_id,author,body,created_at) VALUES (?,?,?,?)",
            ("t_5e5e0001", "dev",
             "BLOCKED: gasto de R$ 50 no plano pago — aguardando OK do usuário", int(time.time())))
        con.commit()
        con.close()

    # ---------- render v2 ----------

    def test_render_v2_tem_7_projetos_e_secoes(self):
        page, ver = ps.render_page()
        self.assertIn('name="painel-version" content="%s"' % ver, page)
        self.assertEqual(page.count('class="pcard"'), 7, "7 cards de projeto")
        for slug in ("portfolio", "mimoney", "milife", "sdd-ai-stack",
                     "consigport", "prato-cheio", "vozes"):
            self.assertIn('data-slug="%s"' % slug, page)
        # blocos v2
        for marker in ('id="attn"', 'id="health"', 'id="quota"', 'id="ec2"', 'id="fila"',
                       ">Saúde<", ">Quota<", ">Recursos EC2<", "Fila kanban"):
            self.assertIn(marker, page)
        # expandir: details + entregue/prints/próximos passos/recomendações
        self.assertIn('<details class="pdetails">', page)
        for h in ("entregue", "prints", "próximos passos", "recomendações"):
            self.assertIn(">%s<" % h, page)
        # tema + fontes + sem libs
        self.assertIn("--bg:#0A0D12", page)
        self.assertIn("#BAF336", page)
        self.assertIn("#45DFA4", page)
        self.assertIn("Manrope", page)
        self.assertIn("JetBrains Mono", page)
        self.assertNotIn("http://", page.replace("http://127.0.0.1:9120", ""))

    def test_atencao_mostra_blocked_e_recos_com_botoes(self):
        page, _ = ps.render_page()
        self.assertIn('class="attn warn"', page)
        self.assertIn("Aprovar e desbloquear", page)
        self.assertIn('action="/painel/approve"', page)
        self.assertIn('name="id" value="t_5e5e0001"', page)
        self.assertIn("gasto de R$ 50 no plano pago", page)
        self.assertIn("Aprovar e criar card", page)
        self.assertIn('action="/painel/approve-reco"', page)
        self.assertIn('data-reco="portfolio-promote-prod"', page)
        self.assertIn("Adiar", page)
        # o card todo NÃO vira aprovação
        self.assertNotIn('value="t_5e5e0002"', page)

    def test_recos_tem_link_validar_abrir_em_nova_aba(self):
        page, _ = ps.render_page()
        self.assertIn('class="btn-validate" href="https://dev.marcelinosandroni.com/pt-br" '
                      'target="_blank" rel="noopener noreferrer"', page)
        self.assertIn('href="https://dev.marcelinosandroni.com/pt-br/projects" '
                      'target="_blank" rel="noopener noreferrer"', page)
        self.assertIn('href="https://mimoney.dev.marcelinosandroni.com" '
                      'target="_blank" rel="noopener noreferrer"', page)
        self.assertIn(">Validar / abrir ↗</a>", page)
        # toda reco com url ou validate_url ganha o link (banner + card)
        data = self._load_state()

        def _has_link(r):
            return any(str(r.get(k) or "").startswith(("http://", "https://"))
                       for k in ("validate_url", "url"))
        n_url = sum(1 for p in data["projects"] for r in p.get("recos") or []
                    if (r.get("status") or "pendente") != "aprovada" and _has_link(r))
        self.assertEqual(page.count(">Validar / abrir ↗</a>"), 2 * n_url)
        # reco sem url (milife após limpar validate_url): não ganha btn-validate na linha
        for p in data["projects"]:
            for r in p.get("recos") or []:
                if r.get("id") == "milife-deploy-preview":
                    r.pop("validate_url", None)
                    r.pop("url", None)
        with open(self.state_path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        page2, _ = ps.render_page()
        row = re.search(r'<div class="att-row" data-reco="milife-deploy-preview"[^>]*>.*?</div>', page2, re.S)
        self.assertIsNotNone(row)
        self.assertNotIn("btn-validate", row.group(0))
        # o botão Aprovar e criar card continua ao lado
        self.assertIn("Aprovar e criar card", row.group(0))

    def test_ids_visiveis_em_cada_item_aguardando(self):
        page, _ = ps.render_page()
        attn = page[page.find('id="attn"'):page.find('<section class="panels"')]
        # card blocked: badge com o task id (clicável = copia o id)
        self.assertIn('<span class="idbadge tid mono copyable" role="button" tabindex="0" '
                      'data-copy="t_5e5e0001" title="task id (kanban) · clique para copiar">'
                      't_5e5e0001</span>', attn)
        # recomendações pendentes: badge com o código curto (short)
        data = self._load_state()
        pend = [r for p in data["projects"] for r in p.get("recos") or []
                if (r.get("status") or "pendente") == "pendente"]
        self.assertTrue(pend)
        for r in pend:
            self.assertTrue(r.get("short"), "reco %s sem short" % r.get("id"))
            self.assertIn('data-reco="%s" data-short="%s"' % (r["id"], r["short"]), attn)
            self.assertIn('data-copy="%s" title="id da recomendação %s · clique para copiar">%s</span>'
                          % (r["id"], r["id"], r["short"]), attn)
        # fallback: sem campo short, o código é R-N estável pela ordem global
        codes = ps._reco_short_codes([{"recos": [{"id": "a"}, {"id": "b", "short": "X-9"}]}])
        self.assertEqual(codes, {"a": "R-1", "b": "X-9"})

    def test_atencao_verde_quando_nada_pendente(self):
        con = sqlite3.connect(self.db)
        con.execute("UPDATE tasks SET status='todo' WHERE id='t_5e5e0001'")
        con.execute("UPDATE tasks SET status='todo' WHERE status='running'")
        con.execute("UPDATE task_runs SET status='done' WHERE status='running'")
        con.commit()
        con.close()
        data = self._load_state()
        for p in data["projects"]:
            for r in p.get("recos") or []:
                r["status"] = "adiada"
        with open(self.state_path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        page, _ = ps.render_page()
        # nada rodando E nada aguardando -> UMA linha slim (sem as duas linhas vazias antigas)
        self.assertIn('class="idle ok"', page)
        self.assertIn("✓ tudo tranquilo · 0 ativos · 0 pendentes", page)
        self.assertNotIn("nada rodando agora", page)
        self.assertNotIn("nada pendente", page)
        self.assertNotIn('class="attn warn"', page)

    def test_quota_mock_renderiza_e_falha_mostra_traco(self):
        page, _ = ps.render_page()
        self.assertIn('class="qnum ok">32<span class="qpct">%</span>', page)
        self.assertIn("reset 07/01 10:10 BRT", page)
        self.assertIn("weekly", page)
        self.assertIn("rolling", page)
        # v4 minimal: mensal com barra + sem/roll miúdos na MESMA linha
        self.assertIn('class="qbar"', page)
        self.assertIn("sem <b>28%</b>", page)
        self.assertIn("roll <b>19%</b>", page)
        self.assertNotIn('class="qsub"', page)
        orig_fetch = ps.fetch_quota
        ps.fetch_quota = lambda: {"ok": False, "error": "sem chave",
                                  "monthly": None, "weekly": None, "rolling": None}
        try:
            page, _ = ps.render_page()
        finally:
            ps.fetch_quota = orig_fetch
        self.assertIn('<span class="qnum dim">—</span>', page)
        self.assertIn("sem chave", page)
        self.assertIn('id="quota"', page)  # não quebrou

    def test_hardware_real_renderiza_barras(self):
        hw = ps.sample_hardware(0.2)
        for k in ("cpu", "mem_pct", "disk_pct", "load_per_core", "uptime", "levels"):
            self.assertIn(k, hw)
        self.assertTrue(0 <= hw["cpu"] <= 100)
        self.assertIn("ok", hw["levels"].values())
        ps.HW["sample"] = hw
        page, _ = ps.render_page()
        self.assertIn(">CPU<", page)
        self.assertIn(">RAM<", page)
        self.assertIn(">disco /<", page)
        # v4: sem legendas/captions (nada de hwmeta nem rec-sub)
        self.assertNotIn("hwmeta", page)
        self.assertNotIn("rec-sub", page)
        self.assertNotIn("load %.2f", page)
        # hardware compacto: chips com mini-barra (sem os tijolos grandes de 24px)
        self.assertIn('class="rec-grid"', page)
        self.assertIn('class="rec-bar"', page)
        self.assertIn(".rec-v{grid-area:v; justify-self:start; font-size:14px;", page)
        self.assertNotIn("font-size:24px; font-weight:700; letter-spacing:-.02em", page)
        self.assertIn('<span class="rec-k">uptime</span>', page)

    def test_health_mock_bolinhas(self):
        page, _ = ps.render_page()
        self.assertIn('data-key="hermes"', page)
        self.assertIn('data-key="mimoney-prod"', page)
        self.assertIn("1 fora", page)
        self.assertIn('class="sdot crit"', page)
        self.assertIn(">503<", page)
        # v4: cards por projeto + donut SVG + micro-barra de latência
        self.assertIn('class="hcards"', page)
        self.assertIn('class="hcard ok"', page)
        self.assertIn('class="hcard crit"', page)
        self.assertIn('<svg class="donut"', page)
        self.assertIn('class="hbar"', page)
        # saúde agrupada por app (nome em destaque) com dev/prod separados
        i = page.find('id="health"')
        sec = page[i:page.find("</section>", i)]
        for app, name in (("portfolio", "Portfólio"), ("mimoney", "MiMoney"),
                          ("milife", "Milife"), ("consigport", "ConsigPort"),
                          ("sddai", "SDD AI"), ("hermes", "Hermes")):
            self.assertIn('class="happ" data-app="%s"' % app, sec)
            self.assertIn('<span class="happ-name">%s</span>' % name, sec)
        # cada ambiente é link clicável para o target (nova aba)
        self.assertIn('href="https://dev.marcelinosandroni.com" target="_blank" '
                      'rel="noopener noreferrer"', sec)
        self.assertIn(">dev.marcelinosandroni.com<", sec)
        self.assertIn('href="https://mimoney.marcelinosandroni.com/api/health" '
                      'target="_blank" rel="noopener noreferrer"', sec)
        self.assertIn(">mimoney.marcelinosandroni.com<", sec)
        # dev antes de prod dentro do mesmo app
        p = sec.find('data-app="portfolio"')
        blk = sec[p:sec.find('data-app="mimoney"', p)]
        self.assertLess(blk.find('data-key="portfolio-dev"'),
                        blk.find('data-key="portfolio-prod"'))
        # app só com dev (milife): prod vira 'não publicado' discreto
        self.assertIn('class="hcard hmiss" data-key="milife-prod" data-missing="1"', sec)
        self.assertIn('<span class="henv-tag">prod</span> <span class="hhost dim">não publicado</span>', sec)
        # sem href para ambiente inexistente
        m = re.search(r'<div class="hcard hmiss" data-key="milife-prod"[^>]*>(.*?)</div>', sec, re.S)
        self.assertIsNotNone(m)
        self.assertNotIn("href=", m.group(0))
        self.assertNotIn("crit", m.group(0))

    def test_kanban_vivo_nos_cards_e_na_fila(self):
        state = ps.read_state()
        self.assertEqual(state["blocked"][0]["id"], "t_5e5e0001")
        page, _ = ps.render_page()
        mil = ps._tenant_counts(state["counts"], "milife")
        self.assertIn("<b>%d</b> done" % mil["done"], page)
        self.assertIn("<b>%d</b> running" % mil["running"], page)
        for r in state["running"]:
            if r["tenant"] == "milife":
                self.assertIn(r["id"], page)
        self.assertIn("t_5e5e0001", page)

    def test_version_muda_quando_state_ou_kanban_muda(self):
        _, v1 = ps.render_page()
        data = self._load_state()
        data["projects"][0]["one_liner"] += " (editado)"
        with open(self.state_path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        _, v2 = ps.render_page()
        self.assertNotEqual(v1, v2)
        con = sqlite3.connect(self.db)
        con.execute("UPDATE tasks SET status='blocked', block_kind='capability' "
                    "WHERE id='t_5e5e0002'")
        con.commit()
        con.close()
        _, v3 = ps.render_page()
        self.assertNotEqual(v2, v3)
        con = sqlite3.connect(self.db)
        con.execute("UPDATE tasks SET status='todo', block_kind=NULL WHERE id='t_5e5e0002'")
        con.commit()
        con.close()

    def test_topo_doing_antes_de_decisoes(self):
        # fixture própria: não depende de haver card running vivo no kanban real
        self._add_running("t_5e5e0e01")
        self.addCleanup(self._drop_running, "t_5e5e0e01")
        page, _ = ps.render_page()
        self.assertIn("Acontecendo agora", page)
        i_doing = page.find('id="doing"')
        i_attn = page.find('id="attn"')
        i_grid = page.find('<section class="grid"')
        self.assertTrue(0 <= i_doing < i_attn < i_grid,
                        "ordem: doing (%s) < attn (%s) < grid (%s)" % (i_doing, i_attn, i_grid))
        st = ps.read_state()
        self.assertTrue(st["running"], "db de teste tem cards running reais")
        r = st["running"][0]
        self.assertIn(r["id"], page)
        self.assertIn("tenant <b>%s</b>" % r["tenant"], page)
        self.assertIn("há ", page)
        if st["runs"]:
            self.assertIn("pid ", page)

    def test_doing_vazio_nao_mostra_linha_vazia(self):
        con = sqlite3.connect(self.db)
        ids = [r[0] for r in con.execute("SELECT id FROM tasks WHERE status='running'")]
        con.execute("UPDATE tasks SET status='todo' WHERE status='running'")
        con.execute("UPDATE task_runs SET status='done' WHERE status='running'")
        con.commit()
        try:
            page, _ = ps.render_page()
            # com algo aguardando, a linha vazia de "doing" não aparece (só a atenção)
            self.assertNotIn("nada rodando agora", page)
            self.assertNotIn('aria-label="Acontecendo agora"', page)
            self.assertIn('id="attn"', page)
        finally:
            con.execute("UPDATE tasks SET status='running' WHERE id IN (%s)"
                        % ",".join("?" * len(ids)), ids)
            con.execute("UPDATE task_runs SET status='running' WHERE ended_at IS NULL")
            con.commit()
            con.close()

    # ---------- progresso dos itens em execução (barra + ETA + nota) ----------

    def _add_running(self, tid, elapsed=1550, maxrt=3600, run_maxrt=None,
                     tenant="milife", title="TESTE unit — card em execução",
                     comment=None, comment_age=60):
        """Insere card running + run running determinísticos na CÓPIA do db."""
        now = int(time.time())
        con = sqlite3.connect(self.db)
        con.execute("DELETE FROM task_runs WHERE task_id=?", (tid,))
        con.execute("DELETE FROM task_comments WHERE task_id=?", (tid,))
        con.execute("DELETE FROM tasks WHERE id=?", (tid,))
        con.execute(
            "INSERT INTO tasks (id,title,body,assignee,status,priority,created_by,created_at,"
            "started_at,workspace_kind,tenant,max_runtime_seconds,last_heartbeat_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (tid, title, "teste", "dev", "running", 0, "dev", now - elapsed, now - elapsed,
             "scratch", tenant, maxrt, now - 10))
        cur = con.execute(
            "INSERT INTO task_runs (task_id,profile,status,worker_pid,max_runtime_seconds,"
            "last_heartbeat_at,started_at) VALUES (?,?,?,?,?,?,?)",
            (tid, "dev", "running", 424242, run_maxrt if run_maxrt is not None else maxrt,
             now - 10, now - elapsed))
        run_id = cur.lastrowid
        con.execute("UPDATE tasks SET current_run_id=? WHERE id=?", (run_id, tid))
        if comment:
            con.execute("INSERT INTO task_comments (task_id,author,body,created_at) "
                        "VALUES (?,?,?,?)", (tid, "dev", comment, now - comment_age))
        con.commit()
        con.close()
        return run_id

    def _drop_running(self, tid):
        con = sqlite3.connect(self.db)
        con.execute("DELETE FROM task_runs WHERE task_id=?", (tid,))
        con.execute("DELETE FROM task_comments WHERE task_id=?", (tid,))
        con.execute("DELETE FROM tasks WHERE id=?", (tid,))
        con.commit()
        con.close()

    @staticmethod
    def _doing(page):
        return page[page.find('id="doing"'):page.find('id="attn"')]

    def _drow(self, page, key):
        doing = self._doing(page)
        i = doing.find(key)
        self.assertGreaterEqual(i, 0, "linha %s não encontrada" % key)
        start = doing.rfind('<div class="doing-row', 0, i)
        nxt = doing.find('<div class="doing-row', i)
        end = nxt if nxt > 0 else doing.find('</div>\n  </div>', i)
        return doing[start:end]

    def test_run_pct_eta_cores(self):
        # pct = elapsed / max_runtime, clamp 0-100
        self.assertEqual(ps._run_pct(0, 5400), 0)
        self.assertEqual(ps._run_pct(2700, 5400), 50)
        self.assertEqual(ps._run_pct(99999, 5400), 100)
        self.assertEqual(ps._run_pct(-5, 5400), 0)
        # sem max_runtime -> None (não inventa progresso)
        self.assertIsNone(ps._run_pct(100, 0))
        self.assertIsNone(ps._run_pct(100, None))
        # cores: <60 verde, 60-85 amarelo, >85 vermelho
        self.assertEqual(ps._run_tone(0), "ok")
        self.assertEqual(ps._run_tone(59), "ok")
        self.assertEqual(ps._run_tone(60), "warn")
        self.assertEqual(ps._run_tone(85), "warn")
        self.assertEqual(ps._run_tone(86), "crit")
        self.assertEqual(ps._run_tone(100), "crit")
        # ETA
        self.assertEqual(ps._run_eta(1800, 3600), ("~30m restante", False))
        self.assertEqual(ps._run_eta(3600, 3600), ("estourou há 0s", True))
        txt, over = ps._run_eta(3900, 3600)
        self.assertTrue(over)
        self.assertIn("estourou há", txt)
        self.assertEqual(ps._run_eta(100, 0), (None, False))

    def test_doing_barra_eta_e_nota_do_comentario(self):
        tid = "t_5e5e0003"
        self._add_running(tid, elapsed=1550, maxrt=3600,
                          comment="e2e 3/5 passando — falta deploy")
        try:
            page, _ = ps.render_page()
            row = self._drow(page, 'data-id="%s"' % tid)
            self.assertIn('data-run-start="', row)
            self.assertIn('data-run-max="3600"', row)
            self.assertIn('role="progressbar"', row)
            self.assertIn('aria-valuenow="43"', row)
            self.assertIn('class="pfill ok" style="width:43%"', row)
            self.assertIn("43%", row)
            self.assertIn("~34m restante", row)
            self.assertIn("nota (dev · há 1m): e2e 3/5 passando", row)
            # barras andam entre os reloads (JS) sem sobrescrever progresso explícito
            self.assertIn("function tickProgress()", page)
            self.assertIn("setInterval(tickProgress, 1000);", page)
        finally:
            self._drop_running(tid)

    def test_doing_progress_do_state_json_tem_prioridade(self):
        tid = "t_5e5e0003"
        self._add_running(tid, elapsed=1550, maxrt=3600)
        data = self._load_state()
        data["progress"] = {tid: {"pct": 70, "note": "gates 4/6 · e2e 2/5"}}
        with open(self.state_path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        try:
            page, _ = ps.render_page()
            row = self._drow(page, 'data-id="%s"' % tid)
            self.assertIn('data-run-pct="70"', row)  # JS não sobrescreve com o tempo
            self.assertIn('aria-valuenow="70"', row)
            self.assertIn('class="pfill warn" style="width:70%"', row)
            self.assertIn("etapas 70%", row)
            self.assertIn("gates 4/6 · e2e 2/5", row)
            self.assertIn("~34m restante", row)  # ETA de tempo continua
        finally:
            self._drop_running(tid)

    def test_doing_progress_critico_acima_de_85(self):
        tid = "t_5e5e0003"
        self._add_running(tid, elapsed=3200, maxrt=3600)  # ~89% -> vermelho
        try:
            page, _ = ps.render_page()
            row = self._drow(page, 'data-id="%s"' % tid)
            self.assertIn('class="pfill crit"', row)
            self.assertIn("ppct crit", row)
            self.assertIn("~6m restante", row)
        finally:
            self._drop_running(tid)

    def test_doing_sem_limite_e_sem_nota_nao_inventa(self):
        tid = "t_5e5e0004"
        self._add_running(tid, elapsed=600, maxrt=0, run_maxrt=0,
                          title="TESTE unit — sem limite")
        try:
            page, _ = ps.render_page()
            row = self._drow(page, 'data-id="%s"' % tid)
            self.assertNotIn('role="progressbar"', row)
            self.assertNotIn("restante", row)
            self.assertNotIn("pnote", row)
            self.assertNotIn("sem limite de tempo", row)
            self.assertNotIn("dprog", row)
            self.assertIn("há 10m", row)  # tempo fica só na linha principal
        finally:
            self._drop_running(tid)

    def test_doing_sem_limite_mantem_nota_sem_linha_de_tempo(self):
        tid = "t_5e5e0007"
        self._add_running(tid, elapsed=600, maxrt=0, run_maxrt=0)
        data = self._load_state()
        data["progress"] = {tid: {"note": "e2e 2/5"}}
        with open(self.state_path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        try:
            page, _ = ps.render_page()
            row = self._drow(page, 'data-id="%s"' % tid)
            self.assertIn("nota: e2e 2/5", row)
            self.assertIn("pnote", row)
            self.assertNotIn("sem limite de tempo", row)
            self.assertNotIn('role="progressbar"', row)
        finally:
            self._drop_running(tid)

    def test_doing_comentario_antigo_nao_vira_nota(self):
        tid = "t_5e5e0005"
        self._add_running(tid, elapsed=1550, maxrt=3600,
                          comment="nota velha de 2h atrás", comment_age=7200)
        try:
            page, _ = ps.render_page()
            row = self._drow(page, 'data-id="%s"' % tid)
            self.assertIn('role="progressbar"', row)
            self.assertNotIn("nota velha", row)
            self.assertNotIn("pnote", row)
        finally:
            self._drop_running(tid)

    def _make_deleg(self, name="deleg_test0001", age=300, log_age=0, status="running",
                    title="Subagent teste — tarefa X"):
        d = os.path.join(ps.DELEG_LIVE, name)
        os.makedirs(d, exist_ok=True)
        started = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - age))
        goal = "BRIEF " + json.dumps({"t": title, "do": "..."}, ensure_ascii=False)
        log = os.path.join(d, "task-0.log")
        with open(log, "w", encoding="utf-8") as fh:
            fh.write("=== Hermes subagent live transcript ===\n")
            fh.write("delegation: %s   task: 0\n" % name)
            fh.write("goal: %s\n" % goal)
            fh.write("started: %s\n" % started)
            fh.write("15:10:00 tool     | -> terminal(ls -la)\n")
        if log_age:
            old = time.time() - log_age
            os.utime(log, (old, old))
        with open(os.path.join(d, "manifest.json"), "w", encoding="utf-8") as fh:
            json.dump({"delegation_id": name, "started": started, "task_count": 1,
                       "model": "deepseek-v4.1-flash", "provider": "opencode-go",
                       "tasks": [{"index": 0, "goal": goal, "log": log, "status": status}]}, fh)
        return d

    def test_doing_subagent_ativo_mostra_so_linha_principal(self):
        d = self._make_deleg("deleg_test0001", age=300, log_age=5)
        try:
            page, _ = ps.render_page()
            doing = self._doing(page)
            self.assertIn("Subagentes", doing)
            self.assertIn("subagent <b>deleg_test0001 #0</b>", doing)
            self.assertIn("Subagent teste — tarefa X", doing)
            self.assertIn("em execução há 5m", doing)
            row = self._drow(page, 'data-id="deleg_test0001#0"')
            self.assertNotIn("pbar indet", row)
            self.assertNotIn("pfill indet", row)
            self.assertNotIn("sem limite fixo", row)
            self.assertNotIn("dprog", row)
            self.assertNotIn("última atividade", row)
            self.assertIn("em execução há 5m", row)
            self.assertIn("ativo há", row)
            self.assertNotIn("aria-valuenow", row)  # sem % inventado
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_doing_subagent_log_parado_ou_done_nao_aparece(self):
        d1 = self._make_deleg("deleg_test0002", age=3600, log_age=3600)
        d2 = self._make_deleg("deleg_test0003", age=60, log_age=5, status="completed")
        try:
            page, _ = ps.render_page()
            doing = self._doing(page)
            self.assertNotIn("deleg_test0002", doing)
            self.assertNotIn("deleg_test0003", doing)
            self.assertNotIn("Subagentes", doing)
        finally:
            shutil.rmtree(d1, ignore_errors=True)
            shutil.rmtree(d2, ignore_errors=True)

    def test_brief_title_tolerante_a_goal_truncado(self):
        self.assertEqual(ps._brief_title('BRIEF {"t":"Painel: barra","do":"..."}'), "Painel: barra")
        self.assertEqual(
            ps._brief_title('BRIEF {"t":"Painel: barra + ETA","do":"x"} …(+1256 chars)'),
            "Painel: barra + ETA")
        self.assertEqual(ps._brief_title("texto solto"), "texto solto")

    # ---------- títulos curtos (execução + subagentes) ----------

    def test_short_title_limpa_prefixo_e_corta_subtitulo(self):
        self.assertEqual(ps._short_title("TASK-12.1 — Tela /ia Assistente IA"),
                         "Tela /ia Assistente IA")
        self.assertEqual(ps._short_title("Refinar: R-3 — ajustar copy do onboarding do app"),
                         "ajustar copy do onboarding do app")
        self.assertEqual(ps._short_title("MiMoney: promover onboarding"),
                         "promover onboarding")
        self.assertEqual(ps._short_title("milife onboarding fluxo de cadastro"),
                         "onboarding fluxo de cadastro")
        # ' — ' corta subtítulo só quando o head já é útil
        self.assertEqual(ps._short_title("Painel: barra de progresso + ETA + nota nos itens em execução"),
                         "Painel: barra de progresso + ETA + nota…")

    def test_short_title_nunca_corta_palavra_no_meio_e_respeita_limite(self):
        longs = [
            "MiMoney: promover onboarding + assistente para produção (dev → prod) e rodar smoke",
            "Painel: barra de progresso + ETA + nota nos itens em execução e subagentes",
            "Refinar: R-7 — um título absurdamente comprido sem separador nenhum aqui dentro",
            "milife onboarding fluxo de cadastro completo com validação de documentos",
        ]
        for full in longs:
            s = ps._short_title(full)
            self.assertLessEqual(len(s), 44, s)
            self.assertTrue(s.endswith("…"), s)
            body = s[:-1]
            self.assertTrue(full.replace("—", "-").find(body.rstrip(" ,;:.-–—·+")) >= 0, body)
            # não cortou palavra: a última palavra visível existe inteira no original
            self.assertIn(body.split()[-1], full.split(), body)
        self.assertEqual(ps._short_title("Curto"), "Curto")
        self.assertEqual(ps._short_title(""), "")

    def test_doing_titulo_longo_vira_curto_com_tooltip_completo(self):
        tid = "t_5e5e0006"
        full = ("MiMoney: promover onboarding + assistente para produção (dev → prod) "
                "e rodar smoke com 2º usuário")
        self._add_running(tid, title=full)
        try:
            page, _ = ps.render_page()
            row = self._drow(page, 'data-id="%s"' % tid)
            short = ps._short_title(full)
            self.assertIn('>%s</span>' % short, row)
            self.assertNotIn('>%s</span>' % full, row)          # visível é curto
            self.assertIn('title="%s"' % ps._esc(full), row)    # tooltip preserva o completo
            self.assertIn('data-full="%s"' % ps._esc(full), row)
            # barras/ETA/nota intactos
            self.assertIn('role="progressbar"', row)
        finally:
            self._drop_running(tid)

    def test_doing_subagent_titulo_longo_vira_curto_com_tooltip_completo(self):
        full = ("Painel: barra de progresso + ETA + nota nos itens em execução "
                "e subagentes (cópia determinística)")
        d = self._make_deleg("deleg_test0004", age=300, log_age=5, title=full)
        try:
            page, _ = ps.render_page()
            row = self._drow(page, 'data-id="deleg_test0004#0"')
            short = ps._short_title(full)
            self.assertIn('>%s</span>' % short, row)
            self.assertNotIn('>%s</span>' % full, row)
            self.assertIn('title="%s"' % ps._esc(full), row)
            self.assertIn('data-full="%s"' % ps._esc(full), row)
            self.assertNotIn("pbar indet", row)
            self.assertNotIn("dprog", row)
            self.assertNotIn("sem limite fixo", row)
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_header_mostra_viewport_vivo(self):
        page, _ = ps.render_page()
        head = page[: page.find("</header>")]
        self.assertIn('id="vp"', head)
        self.assertIn("updateVp", page)
        self.assertIn("window.addEventListener('resize'", page)
        self.assertIn("window.innerWidth", page)
        self.assertIn("window.innerHeight", page)
        self.assertRegex(head, r'id="vp"[^>]*>\d+×\d+<')

    def test_header_micro_meta_versao_hora_checar_agora(self):
        page, ver = ps.render_page()
        head = page[: page.find("</header>")]
        # UMA linha micro no canto direito do header: v<hash> · HH:MM · ↻
        self.assertIn('class="watch micro" id="watch"', head)
        self.assertRegex(head, r'<span class="wver mono">v<span id="ver">%s</span></span>' % re.escape(ver))
        self.assertIn('id="wtime"', head)
        self.assertIn('id="wbtn" type="button" title="checar agora" aria-label="checar agora">↻<', head)
        self.assertEqual(head.count('id="wtime"'), 1)
        # não existe mais a barra watch de largura cheia abaixo do header
        self.assertNotIn('class="watch" id="watch"', page)
        self.assertNotIn("Forçar checagem agora", page)
        # funcionalidade de refresh preservada (handler + auto-refresh 15s)
        self.assertIn("wbtn.addEventListener('click'", page)
        self.assertIn("setTimeout(check, 400);", page)
        self.assertIn("var INTERVAL_MS = 15000;", page)

    def test_auto_refresh_15s_timeout_8s_preservados(self):
        page, _ = ps.render_page()
        self.assertIn("var INTERVAL_MS = 15000;", page)
        self.assertIn("var READ_TIMEOUT_MS = 8000;", page)
        self.assertIn("meta name=\"painel-version\"", page)
        self.assertIn("/login?next=", page)

    def test_fallback_painel_html_quando_state_ausente(self):
        ps.PAINEL_STATE = os.path.join(self.tmp, "nao-existe.json")
        page, _ = ps.render_page()
        self.assertIn("Aprovações pendentes", page)
        self.assertIn("Aprovar e desbloquear", page)
        self.assertIn("var INTERVAL_MS = 15000;", page)

    def test_read_state_readonly_nao_muta_arquivo(self):
        before = os.stat(self.db).st_mtime_ns
        ps.read_state()
        self.assertEqual(before, os.stat(self.db).st_mtime_ns)

    # ---------- approve (preservado) ----------

    def test_approve_rejeita_card_nao_blocked(self):
        ok, msg = ps.approve_task("t_5e5e0002")
        self.assertFalse(ok)
        self.assertIn("não está blocked", msg)

    def test_approve_rejeita_id_invalido(self):
        ok, msg = ps.approve_task("../etc/passwd")
        self.assertFalse(ok)
        self.assertIn("id inválido", msg)

    def test_approve_comenta_e_desbloqueia_via_cli(self):
        if not os.path.exists(ps.HERMES_BIN):
            self.skipTest("hermes CLI ausente")
        ok, msg = ps.approve_task("t_5e5e0001")
        self.assertTrue(ok, msg)
        self.assertIn("desbloqueado", msg)
        con = sqlite3.connect(self.db)
        status, = con.execute("SELECT status FROM tasks WHERE id='t_5e5e0001'").fetchone()
        last = con.execute(
            "SELECT author, body FROM task_comments WHERE task_id='t_5e5e0001' "
            "ORDER BY id DESC LIMIT 1").fetchone()
        con.close()
        self.assertNotEqual(status, "blocked")
        self.assertEqual(last[0], "lead")
        self.assertEqual(last[1], "Aprovado pelo usuário via painel")
        page, _ = ps.render_page()
        self.assertNotIn('value="t_5e5e0001"', page)

    # ---------- recomendações ----------

    def test_approve_reco_cria_card_no_tenant_e_marca_aprovada(self):
        if not os.path.exists(ps.HERMES_BIN):
            self.skipTest("hermes CLI ausente")
        ok, msg = ps.approve_reco("portfolio-promote-prod")
        self.assertTrue(ok, msg)
        self.assertIn("tenant portfolio", msg)
        data = self._load_state()
        reco = [r for p in data["projects"] for r in p.get("recos") or []
                if r.get("id") == "portfolio-promote-prod"][0]
        self.assertEqual(reco["status"], "aprovada")
        self.assertRegex(reco["card_id"], r"^t_[0-9a-f]{8}$")
        con = sqlite3.connect(self.db)
        row = con.execute("SELECT tenant, status, title FROM tasks WHERE id=?",
                          (reco["card_id"],)).fetchone()
        con.close()
        self.assertIsNotNone(row, "card deve existir no kanban.db (cópia)")
        self.assertEqual(row[0], "portfolio")
        self.assertIn("Promover dev v0.53.0", row[2])
        # aprovar de novo é recusado (não duplica)
        ok2, msg2 = ps.approve_reco("portfolio-promote-prod")
        self.assertFalse(ok2)
        self.assertIn("já aprovada", msg2)
        # render mostra aprovada com o card
        page, _ = ps.render_page()
        self.assertIn("aprovada · card", page)
        self.assertIn(reco["card_id"], page)

    def test_approve_reco_id_invalido_e_inexistente(self):
        ok, msg = ps.approve_reco("../etc/passwd")
        self.assertFalse(ok)
        self.assertIn("inválido", msg)
        ok, msg = ps.approve_reco("nao-existe-essa-reco")
        self.assertFalse(ok)
        self.assertIn("não encontrada", msg)

    def test_defer_reco_adia_e_reabre(self):
        ok, msg = ps.defer_reco("mimoney-promote-onboarding", "adiar")
        self.assertTrue(ok, msg)
        data = self._load_state()
        reco = [r for p in data["projects"] for r in p.get("recos") or []
                if r.get("id") == "mimoney-promote-onboarding"][0]
        self.assertEqual(reco["status"], "adiada")
        ok, msg = ps.defer_reco("mimoney-promote-onboarding", "reabrir")
        self.assertTrue(ok, msg)
        data = self._load_state()
        reco = [r for p in data["projects"] for r in p.get("recos") or []
                if r.get("id") == "mimoney-promote-onboarding"][0]
        self.assertEqual(reco["status"], "pendente")

    # ---------- imagens ----------

    def test_resolve_img_bloqueia_traversal_e_extensao(self):
        cand, info = ps.resolve_img("ok.png")
        self.assertTrue(cand.endswith("ok.png"))
        self.assertEqual(info, "image/png")
        for bad in ("../secret.png", "../../etc/passwd", "/etc/passwd",
                    "nao-e-imagem.txt", "", "sub/../../secret.png"):
            cand, _info = ps.resolve_img(bad)
            self.assertIsNone(cand, "deveria bloquear: %r" % bad)
        cand, _info = ps.resolve_img(self.secret_png)
        self.assertIsNone(cand, "absoluto fora das pastas permitidas")

    # ---------- HTTP ----------

    def test_http_get_e_post_approve(self):
        srv = ps.ThreadingHTTPServer(("127.0.0.1", 0), ps.Handler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with urllib.request.urlopen("http://127.0.0.1:%d/painel/" % port, timeout=15) as r:
                body = r.read().decode("utf-8")
                self.assertEqual(r.status, 200)
            self.assertEqual(body.count('class="pcard"'), 7)
            self.assertIn("Aprovar e criar card", body)
            with urllib.request.urlopen("http://127.0.0.1:%d/painel/version" % port, timeout=15) as r:
                self.assertIn("version", r.read().decode())
            # imagem permitida
            with urllib.request.urlopen("http://127.0.0.1:%d/painel/img/ok.png" % port, timeout=10) as r:
                self.assertEqual(r.status, 200)
                self.assertEqual(r.headers.get("Content-Type"), "image/png")
                self.assertTrue(r.read().startswith(b"\x89PNG"))
            # imagem fora das pastas -> 404
            for bad in ("/painel/img/../secret.png", "/painel/img/%2e%2e/secret.png",
                        "/painel/img/nao-e-imagem.txt", "/painel/img/"):
                try:
                    urllib.request.urlopen("http://127.0.0.1:%d%s" % (port, bad), timeout=10)
                    self.fail("esperava 404 em %s" % bad)
                except urllib.error.HTTPError as exc:
                    self.assertEqual(exc.code, 404, bad)

            class _NoRedirect(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, req, fp, code, msg, headers, newurl):
                    return None

            opener = urllib.request.build_opener(_NoRedirect)
            data = urllib.parse.urlencode({"id": "t_00000000"}).encode()
            req = urllib.request.Request("http://127.0.0.1:%d/painel/approve" % port, data=data)
            req.add_header("Origin", "https://hermes.marcelinosandroni.com")
            try:
                opener.open(req, timeout=30)
                self.fail("esperava 302")
            except urllib.error.HTTPError as exc:
                self.assertEqual(exc.code, 302)
                self.assertIn("err=", exc.headers.get("Location", ""))
            # POST approve-reco inexistente -> 302 com err
            data = urllib.parse.urlencode({"id": "nao-existe-essa-reco"}).encode()
            req = urllib.request.Request("http://127.0.0.1:%d/painel/approve-reco" % port, data=data)
            req.add_header("Origin", "https://hermes.marcelinosandroni.com")
            try:
                opener.open(req, timeout=30)
                self.fail("esperava 302")
            except urllib.error.HTTPError as exc:
                self.assertEqual(exc.code, 302)
                self.assertIn("err=", exc.headers.get("Location", ""))
            # origem estranha -> 403
            req = urllib.request.Request("http://127.0.0.1:%d/painel/approve" % port, data=data)
            req.add_header("Origin", "https://evil.example")
            try:
                urllib.request.urlopen(req, timeout=10)
                self.fail("esperava 403")
            except urllib.error.HTTPError as exc:
                self.assertEqual(exc.code, 403)
            # rota desconhecida -> 404
            try:
                urllib.request.urlopen("http://127.0.0.1:%d/nope" % port, timeout=10)
                self.fail("esperava 404")
            except urllib.error.HTTPError as exc:
                self.assertEqual(exc.code, 404)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_http_gate_sem_sessao_302_e_version_401(self):
        ps.webapp_session_ok = lambda cookie: (False, [])
        srv = ps.ThreadingHTTPServer(("127.0.0.1", 0), ps.Handler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            class _NoRedirect(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, req, fp, code, msg, headers, newurl):
                    return None

            opener = urllib.request.build_opener(_NoRedirect)
            try:
                opener.open("http://127.0.0.1:%d/painel/" % port, timeout=10)
                self.fail("esperava 302")
            except urllib.error.HTTPError as exc:
                self.assertEqual(exc.code, 302)
                loc = exc.headers.get("Location", "")
                self.assertTrue(loc.startswith("/login?next="), loc)
            try:
                opener.open("http://127.0.0.1:%d/painel/img/ok.png" % port, timeout=10)
                self.fail("esperava 302 no img sem sessão")
            except urllib.error.HTTPError as exc:
                self.assertEqual(exc.code, 302)
            try:
                opener.open("http://127.0.0.1:%d/painel/report/t_5e5e0001" % port, timeout=10)
                self.fail("esperava 302 no report sem sessão")
            except urllib.error.HTTPError as exc:
                self.assertEqual(exc.code, 302)
            try:
                opener.open("http://127.0.0.1:%d/painel/version" % port, timeout=10)
                self.fail("esperava 401")
            except urllib.error.HTTPError as exc:
                self.assertEqual(exc.code, 401)
        finally:
            srv.shutdown()
            srv.server_close()

    # ---------- badges clicáveis (copiar ID) ----------

    def test_badge_id_copia_ao_clicar(self):
        page, _ = ps.render_page()
        attn = page[page.find('id="attn"'):page.find('<section class="panels"')]
        # cada item aguardando tem badge com data-copy = id (card t_xxx e reco R-x)
        self.assertIn('data-copy="t_5e5e0001"', attn)
        self.assertIn('data-copy="portfolio-promote-prod"', attn)
        self.assertIn('title="id da recomendação portfolio-promote-prod · clique para copiar"', attn)
        self.assertIn('role="button" tabindex="0"', attn)
        # handler de clipboard (moderno + fallback execCommand) + feedback curto
        self.assertIn("navigator.clipboard.writeText", page)
        self.assertIn("execCommand('copy')", page)
        self.assertIn("copiado ✓", page)
        self.assertIn("closest('[data-copy]')", page)
        self.assertIn("}, 1500);", page)

    # ---------- ciclo aprovar -> melhorar (dev) -> volta pra aprovar ----------

    def _reco(self, rid):
        data = self._load_state()
        for p in data["projects"]:
            for r in p.get("recos") or []:
                if r.get("id") == rid:
                    return r
        self.fail("reco %s sumiu" % rid)

    def test_improve_cria_card_dev_e_volta_pra_aprovacao(self):
        rid = "mimoney-dashboard-tdah"
        ok, msg = ps.improve_reco(rid)
        self.assertTrue(ok, msg)
        reco = self._reco(rid)
        self.assertEqual(reco["state"], "in_dev")
        self.assertRegex(reco["task_id"], r"^t_[0-9a-f]{6,16}$")
        tid = reco["task_id"]
        self.assertNotEqual(reco["status"], "aprovada")
        con = sqlite3.connect(self.db)
        row = con.execute("SELECT status, tenant FROM tasks WHERE id=?", (tid,)).fetchone()
        con.close()
        self.assertIsNotNone(row)
        self.assertIn(row[0], ("todo", "ready"))
        self.assertEqual(row[1], "mimoney")

        page, _ = ps.render_page()
        attn = page[page.find('id="attn"'):page.find('<section class="panels"')]
        # saiu de "aguardando você"
        self.assertNotIn('data-reco="%s"' % rid, attn)
        # badge amarelo EM DEV · t_xxx, sem Aprovar, com link Acompanhar
        self.assertIn('data-state="in_dev"', page)
        self.assertIn('EM DEV · %s' % tid, page)
        self.assertIn('data-copy="%s"' % tid, page)
        item = re.search(r'<div class="att-item reco" data-reco="%s"[^>]*>.*?\n        </div>' % rid, page, re.S)
        self.assertIsNotNone(item)
        self.assertNotIn("approve-reco", item.group(0))
        self.assertIn("Acompanhar ↗", item.group(0))
        # aprovar enquanto em dev é recusado
        ok2, msg2 = ps.approve_reco(rid)
        self.assertFalse(ok2)
        self.assertIn("em dev", msg2)
        # melhorar de novo em dev é recusado (não duplica card)
        ok3, msg3 = ps.improve_reco(rid)
        self.assertFalse(ok3)

        # card fica done -> item VOLTA pra "aguardando você" como PRONTO
        con = sqlite3.connect(self.db)
        con.execute("UPDATE tasks SET status='done' WHERE id=?", (tid,))
        con.commit()
        con.close()
        page, _ = ps.render_page()
        attn = page[page.find('id="attn"'):page.find('<section class="panels"')]
        self.assertIn('data-reco="%s" data-short="R-4" data-state="awaiting_reapproval"' % rid, attn)
        self.assertIn("PRONTO — aguardando sua aprovação", attn)
        self.assertIn('data-copy="%s"' % tid, attn)
        row = re.search(r'<div class="att-row" data-reco="%s"[^>]*>.*?</div>' % rid, attn, re.S)
        self.assertIsNotNone(row)
        self.assertIn("Aprovar", row.group(0))
        self.assertIn("Refinar de novo", row.group(0))
        self.assertNotIn("Melhorar", row.group(0))
        self.assertIn("Validar / abrir ↗", row.group(0))
        # "Melhorar de novo" -> novo card dev
        ok4, msg4 = ps.improve_reco(rid)
        self.assertTrue(ok4, msg4)
        reco = self._reco(rid)
        self.assertEqual(reco["state"], "in_dev")
        self.assertNotEqual(reco["task_id"], tid)
        tid2 = reco["task_id"]
        con = sqlite3.connect(self.db)
        con.execute("UPDATE tasks SET status='done' WHERE id=?", (tid2,))
        con.commit()
        con.close()
        # Aprovar a melhoria pronta: aceita o card done, NÃO cria outro
        ok5, msg5 = ps.approve_reco(rid)
        self.assertTrue(ok5, msg5)
        reco = self._reco(rid)
        self.assertEqual(reco["state"], "approved")
        self.assertEqual(reco["status"], "aprovada")
        self.assertEqual(reco["card_id"], tid2)
        page, _ = ps.render_page()
        attn = page[page.find('id="attn"'):page.find('<section class="panels"')]
        self.assertNotIn('data-reco="%s"' % rid, attn)
        self.assertIn("aprovada · card", page)

    def test_reco_com_card_blocked_mostra_blocked(self):
        ok, msg = ps.improve_reco("mimoney-assistant-opencode")
        self.assertTrue(ok, msg)
        tid = self._reco("mimoney-assistant-opencode")["task_id"]
        self.addCleanup(self._delete_card, tid)  # não deixa card blocked poluindo os próximos testes
        con = sqlite3.connect(self.db)
        con.execute("UPDATE tasks SET status='blocked', block_kind='needs_input' WHERE id=?", (tid,))
        con.commit()
        con.close()
        page, _ = ps.render_page()
        item = re.search(r'<div class="att-item reco" data-reco="mimoney-assistant-opencode"[^>]*>.*?\n        </div>', page, re.S)
        self.assertIsNotNone(item)
        self.assertIn('data-state="blocked"', item.group(0))
        self.assertIn("BLOCKED · %s" % tid, item.group(0))
        self.assertNotIn("approve-reco", item.group(0))
        ok2, msg2 = ps.approve_reco("mimoney-assistant-opencode")
        self.assertFalse(ok2)
        self.assertIn("blocked", msg2)

    # ---------- gate resiliente a restart/drain do gateway ----------

    def test_gate_drain_cache_libera_e_sem_cache_pagina_de_espera(self):
        import http.server as _http
        real_ok = self._orig[6]  # webapp_session_ok original
        mode = {"down": False, "unauth": False}

        class _Stub(_http.BaseHTTPRequestHandler):
            def do_GET(self):
                if mode["unauth"]:
                    body = b""
                    self.send_response(401)
                elif mode["down"]:
                    body = json.dumps({"error": "gateway_not_ready", "state": "draining"}).encode()
                    self.send_response(503)
                else:
                    body = b'{"user":{"id":"u1"}}'
                    self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        stub = _http.ThreadingHTTPServer(("127.0.0.1", 0), _Stub)
        stub_port = stub.server_address[1]
        threading.Thread(target=stub.serve_forever, daemon=True).start()
        old_url = ps.WEBAPP_URL
        old_ok = ps.webapp_session_ok
        ps.WEBAPP_URL = "http://127.0.0.1:%d" % stub_port
        ps.webapp_session_ok = real_ok
        ps.auth_cache_clear()
        srv = ps.ThreadingHTTPServer(("127.0.0.1", 0), ps.Handler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            class _NoRedirect(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, req, fp, code, msg, headers, newurl):
                    return None

            opener = urllib.request.build_opener(_NoRedirect)

            def get(path, cookie=None):
                req = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path))
                if cookie:
                    req.add_header("Cookie", cookie)
                try:
                    with opener.open(req, timeout=15) as r:
                        return r.status, r.read().decode("utf-8")
                except urllib.error.HTTPError as exc:
                    return exc.code, exc.read().decode("utf-8")

            # 1) webapp 200 -> libera e guarda no cache
            st, body = get("/painel/", "hermes_session=abc123")
            self.assertEqual(st, 200)
            self.assertEqual(body.count('class="pcard"'), 7)
            self.assertNotIn("gateway reiniciando", body)

            # 2) gateway em drain -> cookie em cache libera com faixa discreta
            mode["down"] = True
            st, body = get("/painel/", "hermes_session=abc123")
            self.assertEqual(st, 200)
            self.assertEqual(body.count('class="pcard"'), 7)
            self.assertIn("gateway reiniciando — usando sua sessão em cache", body)
            self.assertIn('class="flash info"', body)
            st, body = get("/painel/version", "hermes_session=abc123")
            self.assertEqual(st, 200)
            self.assertIn("version", body)

            # 3) cookie fora do cache / sem cookie -> página HTML amigável (503), nunca JSON cru
            st, body = get("/painel/", "hermes_session=outro")
            self.assertEqual(st, 503)
            self.assertIn("O Hermes está reiniciando", body)
            self.assertIn("Tente de novo em alguns segundos", body)
            self.assertIn('http-equiv="refresh" content="5"', body)
            self.assertIn("location.reload()", body)
            self.assertNotIn("gateway_not_ready", body)
            self.assertNotIn('{"error"', body)
            st, body = get("/painel/", None)
            self.assertEqual(st, 503)
            self.assertIn("O Hermes está reiniciando", body)
            st, body = get("/painel/version", "hermes_session=outro")
            self.assertEqual(st, 503)
            self.assertEqual(json.loads(body)["error"], "gateway_restarting")

            # 4) webapp volta respondendo 401 -> cache do cookie é invalidado (fail-closed)
            mode["down"] = False
            mode["unauth"] = True
            st, body = get("/painel/", "hermes_session=abc123")
            self.assertEqual(st, 302)
            # e o cache não libera mais no drain
            mode["unauth"] = False
            mode["down"] = True
            st, body = get("/painel/", "hermes_session=abc123")
            self.assertEqual(st, 503)
            self.assertIn("O Hermes está reiniciando", body)
        finally:
            srv.shutdown()
            srv.server_close()
            stub.shutdown()
            stub.server_close()
            ps.WEBAPP_URL = old_url
            ps.webapp_session_ok = old_ok
            ps.auth_cache_clear()


    # ---------- Refinar (caixa de texto + fila + cron apply) ----------

    def test_refinar_botao_e_caixa_em_cada_item_aguardando(self):
        page, _ = ps.render_page()
        attn = page[page.find('id="attn"'):page.find('<section class="panels"')]
        self.assertIn('data-refine-toggle="portfolio-promote-prod"', attn)
        self.assertIn("✏️ Refinar", attn)
        self.assertIn('data-refine-for="portfolio-promote-prod" hidden', attn)
        self.assertIn('action="/painel/refine"', attn)
        self.assertIn('<textarea name="text"', attn)
        self.assertIn(">Enviar</button>", attn)
        self.assertIn(">Cancelar</button>", attn)
        # um toggle + uma caixa por reco pendente na faixa de atenção E no card do projeto
        data = self._load_state()
        n_pend = sum(1 for p in data["projects"] for r in p.get("recos") or [])
        n_blocked = len(ps.read_state()["blocked"])  # cada blocked também tem ✏️ Refinar + caixa
        self.assertEqual(page.count("✏️ Refinar"), 2 * n_pend + n_blocked)
        self.assertEqual(page.count('class="refine-box"'), 2 * n_pend + n_blocked)
        self.assertEqual(page.count('action="/painel/refine"'), 2 * n_pend)
        # JS abre/fecha a caixa e o CSS esconde quando [hidden]
        self.assertIn("data-refine-cancel", page)
        self.assertIn(".refine-box[hidden]{display:none}", page)
        self.assertIn("refineBox", page)

    def test_refine_grava_pedido_na_fila(self):
        rid = "mimoney-dashboard-tdah"
        ok, msg = ps.refine_reco(rid, "trocar o gráfico de barras por linha\n e usar azul")
        self.assertTrue(ok, msg)
        self.assertIn("Refino enviado ✓", msg)
        lines = self._queue_lines()
        self.assertEqual(len(lines), 1)
        ent = lines[0]
        self.assertEqual(set(ent.keys()), {"ts", "id", "title", "text", "tenant"})
        self.assertEqual(ent["id"], rid)
        self.assertEqual(ent["tenant"], "mimoney")
        self.assertEqual(ent["text"], "trocar o gráfico de barras por linha\ne usar azul")
        self.assertTrue(ent["title"])
        self.assertTrue(ent["ts"])
        # o clique NÃO muda o estado da reco (quem cria o card é o cron do lead)
        reco = self._reco(rid)
        self.assertNotIn("task_id", reco)
        self.assertEqual(reco.get("status"), "pendente")
        # dois pedidos = duas linhas
        ok2, _ = ps.refine_reco(rid, "outro ajuste")
        self.assertTrue(ok2)
        self.assertEqual(len(self._queue_lines()), 2)

    def test_refine_rejeita_vazio_id_invalido_reco_aprovada_e_trunca(self):
        ok, msg = ps.refine_reco("mimoney-dashboard-tdah", "   \n  ")
        self.assertFalse(ok)
        self.assertIn("escreva", msg)
        ok, msg = ps.refine_reco("../etc/passwd", "x")
        self.assertFalse(ok)
        self.assertIn("inválido", msg)
        ok, msg = ps.refine_reco("nao-existe-essa-reco", "x")
        self.assertFalse(ok)
        self.assertIn("não encontrada", msg)
        self.assertEqual(self._queue_lines(), [])
        # reco já aprovada -> recusa
        data = self._load_state()
        for p in data["projects"]:
            for r in p.get("recos") or []:
                if r.get("id") == "mimoney-dashboard-tdah":
                    r["status"] = "aprovada"
                    r["card_id"] = "t_abc123"
        with open(self.state_path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        ok, msg = ps.refine_reco("mimoney-dashboard-tdah", "quero mudar")
        self.assertFalse(ok)
        self.assertIn("aprovada", msg)
        self.assertEqual(self._queue_lines(), [])
        # texto gigante é truncado em REFINE_MAX
        ok, msg = ps.refine_reco("milife-deploy-preview", "a" * 2500)
        self.assertTrue(ok, msg)
        self.assertEqual(len(self._queue_lines()[0]["text"]), ps.REFINE_MAX)

    def test_http_post_refine_grava_fila_e_flash(self):
        srv = ps.ThreadingHTTPServer(("127.0.0.1", 0), ps.Handler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            class _NoRedirect(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, req, fp, code, msg, headers, newurl):
                    return None

            opener = urllib.request.build_opener(_NoRedirect)
            data = urllib.parse.urlencode({"id": "mimoney-assistant-opencode",
                                           "text": "incluir botão de exportar CSV"}).encode()
            req = urllib.request.Request("http://127.0.0.1:%d/painel/refine" % port, data=data)
            req.add_header("Origin", "https://hermes.marcelinosandroni.com")
            try:
                opener.open(req, timeout=15)
                self.fail("esperava 302")
            except urllib.error.HTTPError as exc:
                self.assertEqual(exc.code, 302)
                loc = exc.headers.get("Location", "")
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(loc).query)
                self.assertIn("Refino enviado ✓", (qs.get("flash") or [""])[0])
            lines = self._queue_lines()
            self.assertEqual(len(lines), 1)
            self.assertEqual(lines[0]["id"], "mimoney-assistant-opencode")
            self.assertEqual(lines[0]["text"], "incluir botão de exportar CSV")
            # pedido vazio -> 302 com err, nada na fila
            data = urllib.parse.urlencode({"id": "mimoney-assistant-opencode", "text": ""}).encode()
            req = urllib.request.Request("http://127.0.0.1:%d/painel/refine" % port, data=data)
            req.add_header("Origin", "https://hermes.marcelinosandroni.com")
            try:
                opener.open(req, timeout=15)
                self.fail("esperava 302")
            except urllib.error.HTTPError as exc:
                self.assertEqual(exc.code, 302)
                self.assertIn("err=", exc.headers.get("Location", ""))
            self.assertEqual(len(self._queue_lines()), 1)
            # flash de sucesso aparece na página renderizada
            page, _ = ps.render_page(flash="Refino enviado ✓ (R-3) — o lead vai criar o card do dev em instantes")
            self.assertIn("Refino enviado ✓", page)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_watchdog_mostra_fila_e_apply_drena(self):
        import subprocess

        wd = os.path.join(SCRIPTS_DIR, "painel-queue-watchdog.sh")
        ap = os.path.join(SCRIPTS_DIR, "painel-refine-apply.py")
        env = dict(os.environ, PAINEL_QUEUE=self.queue_path, PAINEL_STATE=self.state_path)

        def run(argv):
            return subprocess.run(argv, env=env, capture_output=True, text=True, timeout=40)

        # fila vazia -> stdout vazio (monitor não dispara)
        r = run(["bash", wd])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout, "")
        # 1 pedido real + 1 entrada TEST-
        self.assertTrue(ps.refine_reco("mimoney-dashboard-tdah", "eixo Y em reais")[0])
        with open(self.queue_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": "2026-12-20T12:00:00-03:00", "id": "TEST-abc",
                                 "title": "teste", "text": "teste", "tenant": "mimoney"},
                                ensure_ascii=False) + "\n")
        r = run(["bash", wd])
        self.assertEqual(r.returncode, 0, r.stderr)
        out = r.stdout.strip().split("\n")
        self.assertRegex(out[0], r"^# painel-refine: 2 pendente\(s\) · hash [0-9a-f]{12}$")
        self.assertEqual(len(out), 3)
        real = [l for l in out[1:] if l.startswith("mimoney-dashboard-tdah|")][0]
        f = real.split("|", 5)
        self.assertEqual(f[1], "mimoney")
        self.assertEqual(f[2], "MiMoney")
        self.assertEqual(f[4], "eixo Y em reais")
        self.assertTrue(f[5], "texto da reco no contexto")
        # determinístico: mesma fila => mesma saída
        r2 = run(["bash", wd])
        self.assertEqual(r2.stdout, r.stdout)
        # apply TEST-: só drena, sem tocar no estado
        rr = run(["python3", ap, "--id", "TEST-abc"])
        self.assertEqual(rr.returncode, 0, rr.stderr)
        j = json.loads(rr.stdout.strip().splitlines()[-1])
        self.assertTrue(j["ok"])
        self.assertEqual(j["dropped"], 1)
        self.assertEqual(j["queue_remaining"], 1)
        self.assertEqual(len(self._queue_lines()), 1)
        # apply do real: grava task_id/state=in_dev e drena
        rr = run(["python3", ap, "--id", "mimoney-dashboard-tdah", "--task-id", "t_abc1234567"])
        self.assertEqual(rr.returncode, 0, rr.stderr)
        j = json.loads(rr.stdout.strip().splitlines()[-1])
        self.assertEqual(j["state"], "in_dev")
        self.assertEqual(j["dropped"], 1)
        self.assertEqual(j["queue_remaining"], 0)
        reco = self._reco("mimoney-dashboard-tdah")
        self.assertEqual(reco["state"], "in_dev")
        self.assertEqual(reco["task_id"], "t_abc1234567")
        self.assertEqual(reco["status"], "pendente")
        self.assertEqual(self._queue_lines(), [])
        # fila drenada -> watchdog volta a sair vazio
        self.assertEqual(run(["bash", wd]).stdout, "")
        # TEST- com task-id é recusado (não cria card real de teste)
        rr = run(["python3", ap, "--id", "TEST-abc", "--task-id", "t_abc1234567"])
        self.assertNotEqual(rr.returncode, 0)
        # a reco agora aparece EM DEV no painel
        page, _ = ps.render_page()
        self.assertIn("EM DEV · t_abc1234567", page)

    # ---------- promoção para prod: includes (done) + arquivamento pós-deploy ----------

    def _proj_reco(self, slug, rid):
        data = self._load_state()
        for p in data["projects"]:
            if p.get("slug") == slug:
                for r in p.get("recos") or []:
                    if r.get("id") == rid:
                        return p, r
        self.fail("projeto/reco %s/%s sumiu" % (slug, rid))

    def test_promo_includes_derivados_do_kanban(self):
        proj, reco = self._proj_reco("portfolio", "portfolio-promote-prod")
        self.assertTrue(ps._is_promo_reco(reco))
        con = sqlite3.connect(self.db)
        esperado_port = {r[0] for r in con.execute(
            "SELECT id FROM tasks WHERE status='done' AND COALESCE(idempotency_key,'') NOT LIKE 'painel-reco-%' "
            "AND (tenant='portfolio' OR ((tenant IS NULL OR tenant='') "
            "AND workspace_path LIKE '%marcelinosandroni.github.io%'))")}
        esperado_money = {r[0] for r in con.execute(
            "SELECT id FROM tasks WHERE status='done' AND tenant='mimoney' "
            "AND COALESCE(idempotency_key,'') NOT LIKE 'painel-reco-%'")}
        con.close()
        self.assertIn("t_9b4168dc", esperado_port)
        self.assertIn("t_f833fc6a", esperado_port)
        self.assertEqual(set(ps.reco_includes(proj, reco)), esperado_port)

        proj_m, reco_m = self._proj_reco("mimoney", "mimoney-promote-onboarding")
        self.assertTrue(ps._is_promo_reco(reco_m))
        inc_m = ps.reco_includes(proj_m, reco_m)
        self.assertEqual(set(inc_m), esperado_money)
        self.assertIn("t_7d4984d7", inc_m)

        # reco que não é promoção não ganha includes
        _pm, reco_a = self._proj_reco("mimoney", "mimoney-assistant-opencode")
        self.assertFalse(ps._is_promo_reco(reco_a))
        self.assertEqual(ps.reco_includes(_pm, reco_a), [])

        page, _ = ps.render_page()
        attn = page[page.find('id="attn"'):page.find('<section class="panels"')]
        self.assertIn("Inclui (%d done):" % len(esperado_port), attn)
        self.assertIn("Inclui (%d done):" % len(esperado_money), attn)
        for tid in ("t_9b4168dc", "t_f833fc6a", "t_7d4984d7"):
            self.assertIn('data-copy="%s"' % tid, attn)
        self.assertIn('class="idbadge incl mono copyable"', attn)
        self.assertIn('title="card done incluído na promoção · clique para copiar"', attn)

    def test_promo_includes_manual_override(self):
        data = self._load_state()
        for p in data["projects"]:
            if p.get("slug") == "portfolio":
                for r in p.get("recos") or []:
                    if r.get("id") == "portfolio-promote-prod":
                        r["includes"] = ["t_f833fc6a"]
        with open(self.state_path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        proj, reco = self._proj_reco("portfolio", "portfolio-promote-prod")
        self.assertEqual(ps.reco_includes(proj, reco), ["t_f833fc6a"])
        page, _ = ps.render_page()
        self.assertIn("Inclui (1 done):", page)

    def test_promo_aprovada_snapshot_e_arquiva_quando_done(self):
        if not os.path.exists(ps.HERMES_BIN):
            self.skipTest("hermes CLI ausente")
        # DB próprio deste teste (isola arquivamento) + workspaces neutralizados
        # (workspace_kind='dir' não é removido pelo cleanup do archive)
        db2 = os.path.join(self.tmp, "kanban-promo.db")
        shutil.copy2(REAL_DB, db2)
        con = sqlite3.connect(db2)
        con.execute("UPDATE tasks SET status='ready', block_kind=NULL WHERE status='blocked'")
        con.execute("UPDATE tasks SET workspace_kind='dir' WHERE status='done'")
        con.commit()
        # remove card idempotente de outro teste, se existir
        con.execute("DELETE FROM tasks WHERE idempotency_key='painel-reco-portfolio-promote-prod'")
        # fixture própria (não depende do kanban real): 2 cards done sintéticos
        ids_fix = ["t_a11ce001", "t_a11ce002"]
        for tid in ids_fix:
            con.execute("DELETE FROM tasks WHERE id=?", (tid,))
            con.execute(
                "INSERT INTO tasks (id, title, status, priority, created_by, created_at, "
                "completed_at, workspace_kind, tenant) VALUES (?,?,?,?,?,?,?,?,?)",
                (tid, "card done de fixture (%s)" % tid, "done", 0, "dev", int(time.time()) - 600,
                 int(time.time()) - 300, "dir", "portfolio"))
        con.commit()
        con.close()
        orig_db = ps.KANBAN_DB
        ps.KANBAN_DB = db2
        try:
            # reco pendente com includes explícitos apontando para a fixture
            data = self._load_state()
            for p in data["projects"]:
                for r in p.get("recos") or []:
                    if r.get("id") == "portfolio-promote-prod":
                        r["status"] = "pendente"
                        r["includes"] = list(ids_fix)
                        for k in ("state", "card_id", "card_tenant", "approved_at",
                                  "deferred_at", "archived_at", "archived_ids"):
                            r.pop(k, None)
            with open(self.state_path, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2)
            proj, reco = self._proj_reco("portfolio", "portfolio-promote-prod")
            esperado = ps.reco_includes(proj, reco)
            self.assertEqual(set(esperado), set(ids_fix))

            ok, msg = ps.approve_reco("portfolio-promote-prod")
            self.assertTrue(ok, msg)
            reco = self._reco("portfolio-promote-prod")
            card_id = reco["card_id"]
            self.assertEqual(reco["includes"], esperado)

            con = sqlite3.connect(db2)
            body = con.execute("SELECT body FROM tasks WHERE id=?", (card_id,)).fetchone()[0]
            self.assertIn("Inclui (2 cards done", body)
            self.assertIn("hermes kanban archive t_", body)
            for tid in esperado:
                self.assertIn(tid, body)
            con.close()

            # card da promoção ainda não done -> nada arquivado
            page, _ = ps.render_page()
            con = sqlite3.connect(db2)
            st = {r[0]: r[1] for r in con.execute(
                "SELECT id, status FROM tasks WHERE id IN (?,?)", tuple(esperado))}
            con.close()
            self.assertEqual(set(st.values()), {"done"})

            # deploy prod ok -> card de promoção done -> render arquiva os includes
            # (simula reco antiga aprovada só por status="aprovada", sem state)
            data = self._load_state()
            for p in data["projects"]:
                for r in p.get("recos") or []:
                    if r.get("id") == "portfolio-promote-prod":
                        r.pop("state", None)
            with open(self.state_path, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2)
            con = sqlite3.connect(db2)
            con.execute("UPDATE tasks SET status='done', completed_at=? WHERE id=?",
                        (int(time.time()), card_id))
            con.commit()
            con.close()
            page, _ = ps.render_page()
            con = sqlite3.connect(db2)
            st = {r[0]: r[1] for r in con.execute(
                "SELECT id, status FROM tasks WHERE id IN (?,?)", tuple(esperado))}
            con.close()
            self.assertEqual(set(st.values()), {"archived"}, st)
            reco = self._reco("portfolio-promote-prod")
            self.assertEqual(reco["state"], "done")
            self.assertEqual(reco["status"], "concluida")
            self.assertEqual(set(reco["archived_ids"]), set(esperado))
            self.assertIn("archived_at", reco)
            self.assertIn("concluída", page)
            self.assertIn("2 arquivados", page)
            # idempotente: segundo render não quebra nem arquiva de novo
            page2, _ = ps.render_page()
            self.assertIn("concluída", page2)
            self.assertEqual(self._reco("portfolio-promote-prod")["state"], "done")
        finally:
            ps.KANBAN_DB = orig_db


    # ---------- Changelog / Abrir em dev / Aprovar (modal) + refino único ----------

    def _attn(self, page):
        return page[page.find('id="attn"'):page.find('<section class="panels"')]

    def _row(self, attn, rid):
        """Slice da linha da reco na faixa (inclui refine-box, changelog e modal)."""
        i = attn.find('data-reco="%s"' % rid)
        self.assertGreaterEqual(i, 0, "reco %s não está na faixa" % rid)
        ends = [x for x in (attn.find('class="att-row"', i + 10),
                            attn.find('class="att-item blocked"', i + 10),
                            attn.find('</section>', i + 10)) if x > 0]
        return attn[i:min(ends)]

    def _modal(self, html, mid):
        m = re.search(r'<div class="modal-backdrop" id="%s"[^>]*>.*?</form></div></div>' % re.escape(mid),
                      html, re.S)
        self.assertIsNotNone(m, "modal %s não encontrado" % mid)
        return m.group(0)

    def test_aguardando_tem_changelog_abrir_em_dev_e_aprovar_modal(self):
        page, _ = ps.render_page()
        attn = self._attn(page)
        # a legenda geral de botões foi removida (botões se explicam; title/aria-label ficam)
        self.assertNotIn('class="att-legend"', page)
        self.assertNotIn("O que cada botão faz", page)
        for txt in ("Aprovar</b> = aprova e segue (promove/cria o card)",
                    "Refinar</b> = volta para o dev com seu texto e depois retorna para sua aprovação",
                    "Changelog</b> = o que mudou neste item",
                    "Abrir em dev</b> = validar no ambiente dev"):
            self.assertNotIn(txt, attn)
        # reco de projeto com url dev (portfolio): 3 botões + modal
        row = self._row(attn, "portfolio-promote-prod")
        self.assertIn("📜 Changelog", row)
        self.assertIn('data-changelog-for="portfolio-promote-prod"', row)
        self.assertIn("↗ Abrir em dev", row)
        self.assertIn('href="https://dev.marcelinosandroni.com"', row)
        self.assertIn('title="Abrir em dev = validar no ambiente dev"', row)
        self.assertIn('data-modal-open="am-b-portfolio-promote-prod"', row)
        self.assertIn("✅ Aprovar e criar card", row)
        # o Aprovar só abre o modal: POST fica no modal, não em form inline na linha
        self.assertNotIn('action="/painel/approve-reco"', row[:row.find('class="modal-backdrop"')])
        modal = self._modal(attn, "am-b-portfolio-promote-prod")
        self.assertIn('role="dialog"', modal)
        self.assertIn('aria-modal="true"', modal)
        self.assertIn('class="modal-cl"', modal)
        self.assertIn('action="/painel/approve-reco"', modal)
        self.assertIn('<input type="hidden" name="id" value="portfolio-promote-prod">', modal)
        self.assertIn("Confirmar aprovação", modal)
        self.assertIn("Cancelar", modal)
        self.assertLess(modal.find('class="modal-cl"'), modal.find("Confirmar aprovação"))
        # reco com url dev no projeto (milife tem link 'dev' nos links do projeto): mostra Abrir em dev
        row_ml = self._row(attn, "milife-deploy-preview")
        self.assertIn("📜 Changelog", row_ml)
        self.assertIn("↗ Abrir em dev", row_ml)
        self.assertIn('href="https://milife.dev.marcelinosandroni.com"', row_ml)
        # consigport tem url de prod (não dev): não mostra Abrir em dev
        row_cp = self._row(attn, "consigport-validar-dev-publicar-prod")
        self.assertIn("📜 Changelog", row_cp)
        self.assertNotIn("Abrir em dev", row_cp)
        self.assertNotIn("btn-dev", row_cp)
        # card do projeto também tem os botões (ctx c -> modal próprio)
        i2 = page.find('data-reco="portfolio-promote-prod"', page.find('<section class="grid"'))
        self.assertGreaterEqual(i2, 0)
        card_item = page[i2:page.find('data-reco="', i2 + 10) if page.find('data-reco="', i2 + 10) > 0 else len(page)]
        self.assertIn('data-modal-open="am-c-portfolio-promote-prod"', card_item)
        self.assertIn("📜 Changelog", card_item)
        self.assertIn("↗ Abrir em dev", card_item)
        self.assertIn('id="am-c-portfolio-promote-prod"', card_item)

    def test_modal_aprovacao_tem_changelog_do_card_done_antes_de_confirmar(self):
        ok, msg = ps.improve_reco("mimoney-dashboard-tdah")
        self.assertTrue(ok, msg)
        rid = "mimoney-dashboard-tdah"
        tid = self._reco(rid)["task_id"]
        con = sqlite3.connect(self.db)
        con.execute("UPDATE tasks SET status='done', result='dashboard com sparklines e donut' WHERE id=?",
                    (tid,))
        con.execute("INSERT INTO task_comments (task_id,author,body,created_at) VALUES (?,?,?,?)",
                    (tid, "dev", "feito: gráficos + foco TDAH", int(time.time())))
        con.commit()
        con.close()
        page, _ = ps.render_page()
        attn = self._attn(page)
        row = self._row(attn, rid)
        self.assertIn('data-state="awaiting_reapproval"', row)
        self.assertIn("✅ Aprovar", row)
        self.assertIn("✏️ Refinar de novo", row)
        modal = self._modal(attn, "am-b-%s" % rid)
        # changelog do card done aparece no modal ANTES do Confirmar
        cl = modal[modal.find('class="modal-cl"'):modal.find("Confirmar aprovação")]
        self.assertIn(tid, cl)
        self.assertIn("done", cl)
        self.assertIn("dashboard com sparklines e donut", cl)
        self.assertIn("feito: gráficos + foco TDAH", cl)
        self.assertIn('action="/painel/approve-reco"', modal)
        self.assertIn('<input type="hidden" name="id" value="%s">' % rid, modal)
        # details '📜 Changelog' da linha traz o mesmo changelog
        det = row[row.find('data-changelog-for="%s"' % rid):]
        self.assertIn(tid, det)
        self.assertIn("feito: gráficos + foco TDAH", det)

    def test_changelog_inclui_cards_done_e_refinos_pedidos(self):
        # includes (cards done da promoção) entram no changelog
        data = self._load_state()
        proj = next(p for p in data["projects"] if p["slug"] == "portfolio")
        reco = next(r for r in proj["recos"] if r["id"] == "portfolio-promote-prod")
        orig = ps.reco_includes
        ps.reco_includes = lambda p, r: ["t_done1", "t_done2"]
        try:
            items = ps._changelog_for(proj, reco)
        finally:
            ps.reco_includes = orig
        self.assertIn(("inclui", "2 card(s) done: t_done1, t_done2"), items)
        # refino pedido na fila aparece no changelog
        ok, msg = ps.refine_reco("mimoney-dashboard-tdah", "usar gráfico de linha")
        self.assertTrue(ok, msg)
        page, _ = ps.render_page()
        attn = self._attn(page)
        row = self._row(attn, "mimoney-dashboard-tdah")
        self.assertIn("refino pedido", row)
        self.assertIn("usar gráfico de linha", row)

    def test_blocked_tem_changelog_dev_e_aprovar_modal(self):
        page, _ = ps.render_page()
        attn = self._attn(page)
        item = re.search(r'<div class="att-item blocked" data-id="t_5e5e0001">.*?</div>\s*(?=<div class="att-item|</div>)',
                         attn, re.S).group(0)
        self.assertIn("📜 Changelog", item)
        self.assertIn("gasto de R$ 50 no plano pago", item)
        self.assertIn('data-modal-open="am-b-t_5e5e0001"', item)
        self.assertIn("✅ Aprovar e desbloquear", item)
        # milife não tem url dev -> botão omitido
        self.assertNotIn("Abrir em dev", item)
        modal = self._modal(attn, "am-b-t_5e5e0001")
        self.assertIn('role="dialog"', modal)
        self.assertIn('action="/painel/approve"', modal)
        self.assertIn('<input type="hidden" name="id" value="t_5e5e0001">', modal)
        cl = modal[modal.find('class="modal-cl"'):modal.find("Confirmar aprovação")]
        self.assertIn("gasto de R$ 50 no plano pago", cl)
        self.assertIn("dev: gasto de R$ 50", cl)  # comentário do card (sem prefixo BLOCKED:)
        # o POST de desbloqueio só existe no modal (não mais inline no item)
        item_wo_modal = item[:item.find('class="modal-backdrop"')] if 'class="modal-backdrop"' in item else item
        self.assertNotIn('action="/painel/approve"', item_wo_modal)

    # ---------- Validar ↗ nos cards blocked (ambiente DEV / asset) ----------

    def _add_blocked(self, tid, tenant, title, comment):
        con = sqlite3.connect(self.db)
        now = int(time.time())
        con.execute(
            "INSERT INTO tasks (id,title,body,assignee,status,priority,created_by,"
            "created_at,workspace_kind,tenant,block_kind) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (tid, title, "teste", "dev", "blocked", 0, "dev", now, "scratch", tenant,
             "needs_input"))
        con.execute(
            "INSERT INTO task_comments (task_id,author,body,created_at) VALUES (?,?,?,?)",
            (tid, "dev", comment, now))
        con.commit()
        con.close()

        def cleanup():
            con2 = sqlite3.connect(self.db)
            con2.execute("DELETE FROM task_comments WHERE task_id=?", (tid,))
            con2.execute("DELETE FROM tasks WHERE id=?", (tid,))
            con2.commit()
            con2.close()

        self.addCleanup(cleanup)

    def _set_validate_urls(self, mapping):
        data = self._load_state()
        data["validate_urls"] = mapping
        with open(self.state_path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)

    def test_blocked_validar_usa_validate_urls_do_state(self):
        self._set_validate_urls({
            "t_5e5e0001": {
                "url": "https://exemplo.dev/projeto",
                "label": "preview exemplo",
                "extra": "https://extra.dev/app",
                "extra_label": "extra dev",
            }
        })
        page, _ = ps.render_page()
        item = self._blocked_item(self._attn(page), "t_5e5e0001")
        self.assertIn('class="btn-validate" href="https://exemplo.dev/projeto" '
                      'target="_blank" rel="noopener noreferrer"', item)
        self.assertIn(">Validar ↗</a>", item)
        self.assertIn('href="https://extra.dev/app" target="_blank" '
                      'rel="noopener noreferrer"', item)
        self.assertIn("extra dev ↗", item)
        # consolidado: o card blocked não repete 'Abrir em dev'
        self.assertNotIn("Abrir em dev", item)
        # Validar fica na MESMA linha de ações, ao lado do Aprovar
        actions = re.search(r'<div class="att-actions">.*?</div>', item, re.S).group(0)
        self.assertIn("Aprovar e desbloquear", actions)
        self.assertIn("Validar ↗", actions)
        self.assertLess(actions.find("Aprovar e desbloquear"), actions.find("Validar ↗"))

    def test_blocked_validar_fallback_por_tenant(self):
        # consigport: dev + extra payrollhub derivados do mapa padrão
        self._add_blocked("t_5e5e0009", "consigport", "Portão go/no-go consigport",
                          "BLOCKED: aguardando decisão do usuário")
        # milife: preview milife-*.vercel.app extraído do comentário do card
        self._add_blocked("t_5e5e0008", "milife", "Deploy preview milife",
                          "BLOCKED: preview em https://milife-abc123-marcelinosandronis-projects.vercel.app pronto")
        self._set_validate_urls({})
        page, _ = ps.render_page()
        attn = self._attn(page)
        cp = self._blocked_item(attn, "t_5e5e0009")
        self.assertIn('href="https://consigport.dev.marcelinosandroni.com" target="_blank" '
                      'rel="noopener noreferrer"', cp)
        self.assertIn('href="https://payrollhub.dev.marcelinosandroni.com" target="_blank" '
                      'rel="noopener noreferrer"', cp)
        self.assertIn(">Validar ↗</a>", cp)
        ml = self._blocked_item(attn, "t_5e5e0008")
        self.assertIn('href="https://milife-abc123-marcelinosandronis-projects.vercel.app" '
                      'target="_blank" rel="noopener noreferrer"', ml)
        # mapa padrão cobre os 7 tenants (milife via preview/dev do projeto)
        b = {"id": "t_x", "tenant": "portfolio", "title": "x", "reason": ""}
        for tenant, exp in (("portfolio", "https://dev.marcelinosandroni.com/pt-br"),
                            ("mimoney", "https://mimoney.dev.marcelinosandroni.com"),
                            ("consigport", "https://consigport.dev.marcelinosandroni.com"),
                            ("sdd-ai-stack", "https://github.com/marcelinosandroni/sdd-ai-stack"),
                            ("prato-cheio", "https://pratocheio.marcelinosandroni.com"),
                            ("vozes", "https://vozes.marcelinosandroni.com")):
            t = ps._resolve_blocked_validate("t_x", dict(b, tenant=tenant), None, {}, "/painel/")
            self.assertEqual(t["url"], exp, tenant)

    def test_blocked_validar_sem_url_omite_botao(self):
        # tenant sem URL dev/preview no mapa e sem validate_urls -> omite Validar e relatório
        self._add_blocked("t_5e5e0007", "semurl-proj", "TESTE unit — sem url dev", "BLOCKED: aguardando OK")
        self._set_validate_urls({})
        page, _ = ps.render_page()
        item = self._blocked_item(self._attn(page), "t_5e5e0007")
        self.assertNotIn("btn-validate", item)
        self.assertNotIn("Validar ↗", item)
        self.assertNotIn("📄 Ver relatório", item)
        # tenant milife sem validate_urls cai no dev do projeto (fallback)
        item_ml = self._blocked_item(self._attn(page), "t_5e5e0001")
        self.assertIn('class="btn-validate" href="https://milife.dev.marcelinosandroni.com"', item_ml)

    def test_blocked_validar_asset_report_e_img(self):
        self._set_validate_urls({})
        ws = tempfile.mkdtemp(dir=self.tmp)
        with open(os.path.join(ws, "REPORT-design.md"), "w", encoding="utf-8") as fh:
            fh.write("# design\n- mockup pronto\n")
        self._set_workspace("t_5e5e0001", ws)
        con = sqlite3.connect(self.db)
        con.execute("UPDATE task_comments SET body=? WHERE task_id='t_5e5e0001'",
                    ("BLOCKED: design final pronto para aprovação",))
        con.commit()
        con.close()
        page, _ = ps.render_page()
        item = self._blocked_item(self._attn(page), "t_5e5e0001")
        self.assertIn('class="btn-validate" href="/painel/report/t_5e5e0001" '
                      'target="_blank" rel="noopener noreferrer"', item)
        # asset imagem em pasta permitida (prints/ok.png) tem prioridade
        con = sqlite3.connect(self.db)
        con.execute("UPDATE task_comments SET body=? WHERE task_id='t_5e5e0001'",
                    ("BLOCKED: design pronto — prints/ok.png",))
        con.commit()
        con.close()
        page, _ = ps.render_page()
        item = self._blocked_item(self._attn(page), "t_5e5e0001")
        self.assertIn('class="btn-validate" href="/painel/img/ok.png" '
                      'target="_blank" rel="noopener noreferrer"', item)

    def test_blocked_sem_url_dev_usa_ver_relatorio(self):
        self._set_validate_urls({})
        # tenant sem fallback de URL: cai no relatório do card dentro de "O QUE TEM"
        self._add_blocked("t_5e5e0006", "semurl-proj", "TESTE unit — só relatório", "BLOCKED: revisar relatório")
        ws = tempfile.mkdtemp(dir=self.tmp)
        with open(os.path.join(ws, "REPORT.md"), "w", encoding="utf-8") as fh:
            fh.write("# relatório\n- feito\n")
        self._set_workspace("t_5e5e0006", ws)
        page, _ = ps.render_page()
        item = self._blocked_item(self._attn(page), "t_5e5e0006")
        self.assertIn('class="what-report" href="/painel/report/t_5e5e0006" '
                      'target="_blank" rel="noopener noreferrer"', item)
        self.assertIn("📄 Ver relatório completo</a>", item)
        self.assertNotIn("btn-validate", item)

    def test_state_real_tem_validate_urls_milife_e_consigport(self):
        with open(REAL_STATE, encoding="utf-8") as fh:
            vu = (json.load(fh).get("validate_urls") or {})
        ml = ps._validate_entry_from(vu.get("t_65d084ac"))
        self.assertTrue(ml["url"].startswith("https://"), ml)
        self.assertIn("marcelinosandroni.com", ml["url"])
        for tid in ("t_ce9b932c", "t_5aec7c90"):
            cp = ps._validate_entry_from(vu.get(tid))
            self.assertEqual(cp["url"], "https://consigport.dev.marcelinosandroni.com", tid)
            self.assertIn("https://payrollhub.dev.marcelinosandroni.com",
                          [u for _l, u in cp["extra"]], tid)

    # ---------- "O QUE TEM" nos cards blocked ----------

    def _set_workspace(self, tid, path):
        con = sqlite3.connect(self.db)
        old = con.execute("SELECT workspace_path FROM tasks WHERE id=?", (tid,)).fetchone()[0]
        con.execute("UPDATE tasks SET workspace_path=? WHERE id=?", (path, tid))
        con.commit()
        con.close()

        def restore():
            con = sqlite3.connect(self.db)
            con.execute("UPDATE tasks SET workspace_path=? WHERE id=?", (old, tid))
            con.commit()
            con.close()

        self.addCleanup(restore)

    def _blocked_item(self, attn, tid):
        m = re.search(r'<div class="att-item blocked" data-id="%s">.*?</div>\s*'
                      r'(?=<div class="att-item|</div>)' % re.escape(tid), attn, re.S)
        self.assertIsNotNone(m, "item blocked %s não encontrado" % tid)
        return m.group(0)

    def test_blocked_o_que_tem_usa_card_changelogs_e_link_do_relatorio(self):
        ws = tempfile.mkdtemp(dir=self.tmp)
        with open(os.path.join(ws, "REPORT-dev.md"), "w", encoding="utf-8") as fh:
            fh.write("# relatório\n- bullet que a entry deve suplantar\n")
        self._set_workspace("t_5e5e0001", ws)
        data = self._load_state()
        data.setdefault("card_changelogs", {})["t_5e5e0001"] = [
            "gasto de R$ 50 no plano pago", "plano anual com desconto"]
        with open(self.state_path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        page, _ = ps.render_page()
        attn = self._attn(page)
        item = self._blocked_item(attn, "t_5e5e0001")
        self.assertIn('class="what-box"', item)
        self.assertIn('<div class="what-title">O QUE TEM</div>', item)
        self.assertIn("<li>gasto de R$ 50 no plano pago</li>", item)
        self.assertIn("<li>plano anual com desconto</li>", item)
        self.assertNotIn("bullet que a entry deve suplantar", item)
        self.assertIn('href="/painel/report/t_5e5e0001"', item)
        self.assertIn("📄 Ver relatório completo", item)
        # o link do relatório só aparece em blocked com relatório; recos não têm what-box
        self.assertNotIn('class="what-box"', attn[:attn.find(item)])

    def test_blocked_o_que_tem_fallback_do_relatorio_e_sem_entry(self):
        ws = tempfile.mkdtemp(dir=self.tmp)
        docs = os.path.join(ws, "docs", "evidence", "deploy")
        os.makedirs(docs)
        with open(os.path.join(docs, "REPORT.md"), "w", encoding="utf-8") as fh:
            fh.write("# Relatório\n\n- **preview** verde em produção\n- gates: 607 testes ok\n")
        self._set_workspace("t_5e5e0001", ws)
        page, _ = ps.render_page()
        item = self._blocked_item(self._attn(page), "t_5e5e0001")
        self.assertIn("<div class=\"what-title\">O QUE TEM</div>", item)
        self.assertIn("<li>preview verde em produção</li>", item)
        self.assertIn("<li>gates: 607 testes ok</li>", item)
        self.assertIn('href="/painel/report/t_5e5e0001"', item)

    def test_blocked_o_que_tem_fallback_do_comentario(self):
        con = sqlite3.connect(self.db)
        con.execute("DELETE FROM task_comments WHERE task_id='t_5e5e0001'")
        con.execute("INSERT INTO task_comments (task_id,author,body,created_at) VALUES (?,?,?,?)",
                    ("t_5e5e0001", "dev",
                     "BLOCKED: aguardando OK\n- opção A: subir agora\n- opção B: esperar\n",
                     int(time.time())))
        con.commit()
        con.close()
        page, _ = ps.render_page()
        item = self._blocked_item(self._attn(page), "t_5e5e0001")
        self.assertIn("<div class=\"what-title\">O QUE TEM</div>", item)
        self.assertIn("<li>opção A: subir agora</li>", item)
        self.assertIn("<li>opção B: esperar</li>", item)
        self.assertNotIn("📄 Ver relatório completo", item)

    def test_blocked_sem_bullets_nem_relatorio_omite_o_que_tem(self):
        page, _ = ps.render_page()
        item = self._blocked_item(self._attn(page), "t_5e5e0001")
        self.assertNotIn('class="what-box"', item)
        self.assertNotIn("O QUE TEM", item)

    def test_card_changelogs_reais_curtos_e_presentes(self):
        with open(REAL_STATE, encoding="utf-8") as fh:
            st = json.load(fh)
        cc = st.get("card_changelogs") or {}
        for tid in ("t_5aec7c90", "t_65d084ac"):
            bullets = cc.get(tid)
            self.assertIsInstance(bullets, list, tid)
            self.assertGreaterEqual(len(bullets), 4, tid)
            self.assertLessEqual(len(bullets), 8, tid)
            for b in bullets:
                self.assertIsInstance(b, str)
                self.assertTrue(0 < len(b) <= 90, "%s: %r (%d chars)" % (tid, b, len(b)))

    def test_http_report_serve_relatorio_autenticado(self):
        ws = tempfile.mkdtemp(dir=self.tmp)
        with open(os.path.join(ws, "REPORT.md"), "w", encoding="utf-8") as fh:
            fh.write("# relatório teste\n- bullet x\n")
        self._set_workspace("t_5e5e0001", ws)
        srv = ps.ThreadingHTTPServer(("127.0.0.1", 0), ps.Handler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with urllib.request.urlopen("http://127.0.0.1:%d/painel/report/t_5e5e0001" % port,
                                        timeout=10) as r:
                self.assertEqual(r.status, 200)
                self.assertIn("text/plain", r.headers.get("Content-Type"))
                self.assertIn("bullet x", r.read().decode("utf-8"))
            for bad in ("/painel/report/..", "/painel/report/t_5e5e0002", "/report/x"):
                try:
                    urllib.request.urlopen("http://127.0.0.1:%d%s" % (port, bad), timeout=10)
                    self.fail("esperava 404 em %s" % bad)
                except urllib.error.HTTPError as exc:
                    self.assertEqual(exc.code, 404, bad)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_refino_unico_sem_melhorar_e_com_tooltip(self):
        page, _ = ps.render_page()
        attn = self._attn(page)
        # nenhum botão 'Melhorar' (pode aparecer em título de card/reco de terceiros)
        self.assertNotIn("Melhorar de novo", page)
        self.assertNotIn("Melhorar</button>", attn)
        self.assertNotIn("Melhorar</a>", attn)
        self.assertNotIn("data-improve", page)
        data = self._load_state()
        n_pend = sum(1 for p in data["projects"] for r in p.get("recos") or [])
        n_blocked = len(ps.read_state()["blocked"])  # blocked também tem botão ✏️ Refinar
        self.assertEqual(page.count('<button class="btn-ghost btn-refine" type="button" data-refine-toggle='),
                         2 * n_pend + n_blocked)
        self.assertEqual(page.count('class="btn-ghost btn-refine"'), 2 * n_pend + n_blocked)
        self.assertEqual(page.count('action="/painel/refine"'), 2 * n_pend)
        self.assertIn('action="/painel/refine-blocked"', page)
        self.assertIn('title="Refinar = volta para o dev com seu texto e depois retorna para sua aprovação"',
                      page)
        # o botão de aprovar tem tooltip e o modal é o único caminho de POST approve-reco
        self.assertIn('title="Aprovar = aprova e segue (cria o card no kanban do projeto)', page)
        self.assertNotIn('<form class="inline" method="post" action="/painel/approve-reco"', page)
        # JS do modal: abre, Esc/backdrop fecham, foco, Tab preso
        for js in ("function openModal", "function closeModal", "ev.key === 'Escape'",
                   "data-modal-open", "data-modal-close", "modal-open"):
            self.assertIn(js, page)
        self.assertIn(".modal-backdrop[hidden]{display:none}", page)
        self.assertIn("html.modal-open", page)
        # o modal fica escondido até clicar
        self.assertIn("data-modal hidden>", page)

    def test_http_aprovar_modal_post_so_confirmando(self):
        srv = ps.ThreadingHTTPServer(("127.0.0.1", 0), ps.Handler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with urllib.request.urlopen("http://127.0.0.1:%d/painel/" % port, timeout=20) as r:
                body = r.read().decode("utf-8")
            # GET renderiza o modal com o changelog e NÃO aprova nada
            self.assertIn('id="am-b-portfolio-promote-prod"', body)
            self.assertEqual(self._reco("portfolio-promote-prod").get("state") or "pending", "pending")
            # POST do confirmar (form do modal) aprova de verdade
            data = urllib.parse.urlencode({"id": "portfolio-promote-prod"}).encode()
            req = urllib.request.Request("http://127.0.0.1:%d/painel/approve-reco" % port, data=data)
            req.add_header("Origin", "https://hermes.marcelinosandroni.com")
            try:
                urllib.request.urlopen(req, timeout=60)
            except urllib.error.HTTPError as exc:
                self.assertEqual(exc.code, 302)
            reco = self._reco("portfolio-promote-prod")
            self.assertEqual(reco.get("state"), "approved")
            self.assertTrue(reco.get("card_id") or reco.get("task_id"))
        finally:
            srv.shutdown()
            srv.server_close()


    def test_bloco_limites_e_metricas_le_do_disco(self):
        page, _ = ps.render_page()
        i = page.find('id="limites"')
        self.assertGreater(i, 0, "bloco Limites & métricas ausente")
        sec = page[i:page.find("</section>", i)]
        self.assertIn("Limites &amp; métricas", sec)
        for label in ("Turnos por agente", "Concorrência",
                      "Tempo máximo por card", "Crons", "Tarefas por estado"):
            self.assertIn(label, sec)
        # rótulos humanos: nenhum nome técnico cru (config/coluna) visível no bloco
        for raw in ("agent.max_turns", "delegation.", "max_concurrent_children",
                    "max_runtime_seconds", "last_status", "cards por estado", "kanban.db"):
            self.assertNotIn(raw, sec)
        # turnos por agente / concorrência: confere com os configs no disco
        cfg = ps._yaml_load(os.path.join(ps.HERMES_HOME, "config.yaml"))
        self.assertIn("default <b>%s</b>" % cfg["agent"]["max_turns"], sec)
        self.assertIn("default <b>%s</b> workers" % cfg["delegation"]["max_concurrent_children"],
                      sec)
        for name in ("dev", "scout", "guard"):
            c = ps._yaml_load(os.path.join(ps.HERMES_HOME, "profiles", name, "config.yaml"))
            self.assertIn("%s <b>%s</b>" % (name, c["agent"]["max_turns"]), sec)
        # tempo máximo por card: n + mín/mediana/máx + contagem por valor (do db de teste)
        rt = ps._limits_runtime()
        self.assertIn("%d cards" % rt["n"], sec)
        self.assertLessEqual(rt["min"], rt["median"])
        self.assertLessEqual(rt["median"], rt["max"])
        self.assertIn("mín <b>%s</b>" % ps._fmt_secs(rt["min"]), sec)
        self.assertIn("máx <b>%s</b>" % ps._fmt_secs(rt["max"]), sec)
        for v, c in rt["counts"].items():
            self.assertIn("%s <b>%d</b>" % (ps._fmt_secs(v), c), sec)
        con = sqlite3.connect(self.db)
        total = con.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
        con.close()
        self.assertEqual(rt["n"] + rt["none"], total)
        self.assertEqual(sum(rt["status"].values()), total)
        for st, c in rt["status"].items():
            self.assertIn("%s <b>%d</b>" % (ps._STATUS_HUMAN.get(st, st), c), sec)
        # cron: ativos + resultado humano da última rodada
        cr = ps._limits_cron()
        self.assertGreater(cr["active"], 0)
        self.assertIn("ativos <b>%d</b>" % cr["active"], sec)
        for st, c in cr["status"].items():
            self.assertIn("%s <b>%d</b>" % (ps._CRON_HUMAN.get(st, st), c), sec)
        # o bloco fica dentro dos painéis, antes dos projetos e do footer
        self.assertGreater(i, page.find('<section class="panels">'))
        self.assertLess(i, page.find('<section class="grid"'))
        self.assertLess(i, page.find("<footer>"))

    def test_flash_auto_dismiss_5s_e_limpa_url(self):
        page, _ = ps.render_page(flash="Card t_5e5e0009 criado no tenant milife")
        self.assertIn('class="flash ok"', page)
        self.assertIn("Card t_5e5e0009 criado no tenant milife", page)
        # JS: timer de 5s + fade (.out) + remove do DOM + URL limpa (history.replaceState)
        self.assertIn("var FLASH_MS = 5000;", page)
        self.assertIn("flashAutoDismiss", page)
        self.assertIn("flashCleanUrl", page)
        self.assertIn("history.replaceState", page)
        self.assertIn("el.classList.add('out')", page)
        self.assertIn("['flash', 'err', 'notice']", page)
        self.assertIn(".flash.out{opacity:0", page)
        # o auto-refresh continua 15s e o flash não bloqueia o watch
        self.assertIn("var INTERVAL_MS = 15000;", page)
        page_err, _ = ps.render_page(err="falha ao criar card")
        self.assertIn('class="flash err"', page_err)
        page_info, _ = ps.render_page(notice="aviso")
        self.assertIn('class="flash info"', page_info)

    def test_flash_legado_tambem_some_sozinho(self):
        ps.PAINEL_STATE = os.path.join(self.tmp, "nao-existe.json")
        page, _ = ps.render_page(flash="Card criado")
        self.assertIn('class="flash ok"', page)
        self.assertIn("el.classList.add(\"out\")", page)
        self.assertIn("history.replaceState", page)
        self.assertIn("},5000);", page)

    def test_responsivo_colapsa_1_coluna_ate_900px(self):
        page, _ = ps.render_page()
        # 1 coluna por padrão, 2 colunas só a partir de 900px, 3 a partir de 1180px
        self.assertIn(".grid{display:grid; grid-template-columns:1fr;", page)
        self.assertIn("@media (min-width:900px){.grid{grid-template-columns:1fr 1fr}}", page)
        self.assertIn("@media (min-width:1180px){.grid{grid-template-columns:1fr 1fr 1fr}}", page)
        self.assertNotIn("min-width:760px){.grid", page)
        # tiles de recursos idem: 4 colunas só a partir de 900px
        self.assertIn("@media (min-width:900px){.rec-grid{grid-template-columns:repeat(4", page)
        # visual minimalista: cards sem caixa/fundo, só filete superior
        self.assertIn(".pcard{background:transparent; border:0; border-top:1px solid var(--line)", page)
        # em telas estreitas as ações do item vão para a própria linha (sem espremer texto)
        self.assertIn("@media (max-width:900px){.att-rowacts{margin-left:0; flex:1 1 100%", page)
        self.assertIn("body{background:var(--bg); color:var(--text)", page)
        self.assertIn("overflow-x:hidden", page)

    def test_ordem_das_secoes_do_painel(self):
        page, _ = ps.render_page()
        marks = ['</header>', 'id="doing"', 'id="attn"', '<section class="panels">',
                 'id="health"', 'id="quota"', 'id="ec2"', 'id="limites"', 'id="fila"',
                 '<section class="grid"', '<footer>']
        pos = [page.find(m) for m in marks]
        self.assertTrue(all(p > 0 for p in pos), dict(zip(marks, pos)))
        self.assertEqual(pos, sorted(pos), dict(zip(marks, pos)))
        # saúde, quota, ec2, limites e fila vêm ANTES dos projetos (grid por último)
        self.assertLess(page.find('id="quota"'), page.find('<section class="grid"'))
        self.assertLess(page.find('id="ec2"'), page.find('<section class="grid"'))
        self.assertLess(page.find('id="limites"'), page.find('<section class="grid"'))
        self.assertLess(page.find('id="health"'), page.find('<section class="grid"'))
        self.assertLess(page.find('id="fila"'), page.find('<section class="grid"'))
        self.assertLess(page.find('id="fila"'),
                        page.rfind('</section>', 0, page.find('<footer>')))
        # seção de projetos rotulada e por último (antes do footer)
        self.assertIn('class="subhead proj-head">Projetos', page)
        self.assertLess(page.find('class="subhead proj-head">Projetos'), page.find("<footer>"))

    def test_limits_yaml_fallback_sem_pyyaml(self):
        path = os.path.join(self.tmp, "cfg.yaml")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("agent:\n  max_turns: 123\n  reasoning_effort: high\n"
                     "delegation:\n  max_iterations: 500\n  max_concurrent_children: 7\n")
        d = ps._yaml_loose(path)
        self.assertEqual(d["agent"]["max_turns"], 123)
        self.assertEqual(d["delegation"]["max_concurrent_children"], 7)
        self.assertEqual(ps._fmt_secs(1800), "30m")
        self.assertEqual(ps._fmt_secs(3600), "1h")
        self.assertEqual(ps._fmt_secs(5400), "90m")
        self.assertEqual(ps._fmt_secs(None), "—")



    # ---------- Adiar (snooze) / Refinar em cards blocked + falta subir prod ----------

    @staticmethod
    def _write_pkg(repo, version):
        with open(os.path.join(repo, "package.json"), "w", encoding="utf-8") as fh:
            json.dump({"name": "x", "version": version}, fh)

    def _git_repo(self, dev_ver="0.47.0", prod_ver="0.46.0", ahead=2):
        """Repo git temporário: main em prod_ver, develop com `ahead` commits à frente."""
        repo = tempfile.mkdtemp(prefix="repo-", dir=self.tmp)
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t.example",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t.example")

        def git(*args):
            subprocess.run(["git", "-C", repo] + list(args), check=True,
                           capture_output=True, text=True, env=env)

        git("init", "-q", "-b", "main")
        self._write_pkg(repo, prod_ver)
        git("add", "package.json")
        git("commit", "-q", "-m", "prod")
        git("checkout", "-q", "-b", "develop")
        for i in range(ahead):
            self._write_pkg(repo, dev_ver)
            with open(os.path.join(repo, "dev%d.txt" % i), "w", encoding="utf-8") as fh:
                fh.write(str(i))
            git("add", ".")
            git("commit", "-q", "-m", "dev %d" % i)
        return repo

    def _delete_card(self, card_id):
        con = sqlite3.connect(self.db)
        con.execute("DELETE FROM task_comments WHERE task_id=?", (card_id,))
        con.execute("DELETE FROM tasks WHERE id=?", (card_id,))
        con.commit()
        con.close()

    def _card_row(self, card_id):
        con = sqlite3.connect(self.db)
        con.row_factory = sqlite3.Row
        row = con.execute("SELECT * FROM tasks WHERE id=?", (card_id,)).fetchone()
        con.close()
        return dict(row) if row else None

    def _wake_script(self, now_iso, state_path=None, extra=()):
        script = os.path.join(os.path.dirname(os.path.abspath(ps.__file__)),
                              "painel-snooze-wake.py")
        cmd = [sys.executable, script, "--state", state_path or self.state_path,
               "--kanban-db", self.db, "--now", now_iso] + list(extra)
        return subprocess.run(cmd, capture_output=True, text=True, timeout=30)

    def test_blocked_tem_botoes_refinar_e_adiar(self):
        page, _ = ps.render_page()
        attn = self._attn(page)
        bid = "t_5e5e0001"
        # ✏️ Refinar abre textbox inline que posta em /painel/refine-blocked
        self.assertIn('data-refine-toggle="%s"' % bid, attn)
        self.assertIn("✏️ Refinar", attn)
        self.assertIn('data-refine-for="%s" hidden' % bid, attn)
        self.assertIn('action="/painel/refine-blocked"', attn)
        # ⏰ Adiar posta em /painel/snooze-blocked (card some da lista, volta 07:00)
        self.assertIn('action="/painel/snooze-blocked"', attn)
        self.assertIn("⏰ Adiar", attn)
        self.assertIn("some da lista e volta amanhã às 07:00 (BRT)", attn)
        self.assertNotIn('class="att-legend"', attn)

    def test_adiar_some_da_lista_e_wake_script_devolve(self):
        from datetime import timedelta
        # validações
        self.assertFalse(ps.snooze_blocked("t_5e5e0002")[0])   # não está blocked
        self.assertFalse(ps.snooze_blocked("t_99999999")[0])   # não existe
        self.assertFalse(ps.snooze_blocked("id inválido")[0])
        ok, msg = ps.snooze_blocked("t_5e5e0001")
        self.assertTrue(ok, msg)
        self.assertIn("adiado", msg)
        self.assertIn("07:00", msg)
        st = self._load_state()
        ent = st["snoozed"]["t_5e5e0001"]
        until = ps._parse_iso(ent["until"])
        set_at = ps._parse_iso(ent["set_at"])
        self.assertEqual(until.utcoffset().total_seconds(), -3 * 3600)  # BRT
        self.assertEqual((until.hour, until.minute, until.second), (7, 0, 0))
        self.assertEqual(until, ps.next_snooze_until(set_at))
        self.assertGreater(until, set_at)
        self.assertLessEqual((until - set_at).total_seconds(), 24 * 3600)
        self.assertIn("TESTE unit", ent["title"])  # guarda o título para o anúncio

        # some da lista "aguardando você" (seção attn) mas aparece em "adiados" COLAPSADO
        page, _ = ps.render_page()
        attn = self._attn(page)
        section = attn[:attn.find("</section>") + len("</section>")]
        self.assertNotIn('class="att-item blocked" data-id="t_5e5e0001"', section)
        self.assertIn("· 0 blocked ·", section)
        self.assertIn('<details class="snoozed" id="snoozed" aria-label="Cards adiados">', attn)
        # fechado por padrão (sem atributo open) e resumido numa linha '🕒 1 adiado · voltam 07:00'
        snz_open = attn[attn.find('<details class="snoozed"'):attn.find("<summary")]
        self.assertNotIn(" open", snz_open)
        self.assertIn("🕒 1 adiado · voltam 07:00", attn)
        self.assertIn('data-id="t_5e5e0001" data-until="%s"' % ent["until"], attn)
        self.assertIn("adiado até %s às 07:00" % until.strftime("%d/%m"), attn)
        self.assertIn("voltar agora", attn)
        # adiados ficam depois de 'aguardando você' e antes de 'Máquina & Quota'
        self.assertTrue(page.find('id="attn"') < page.find('id="snoozed"') < page.find('id="health"'))

        # o card continua blocked no kanban (adiar não mexe no board)
        self.assertEqual(self._card_row("t_5e5e0001")["status"], "blocked")

        # wake script antes da hora: silencioso e mantém o snooze
        early = (until - timedelta(hours=1)).isoformat()
        r0 = self._wake_script(early, extra=["--no-kanban"])
        self.assertEqual(r0.returncode, 0, r0.stderr)
        self.assertEqual(r0.stdout.strip(), "")
        self.assertIn("t_5e5e0001", self._load_state()["snoozed"])

        # no horário (07:00 BRT do dia seguinte): remove o snooze e anuncia
        at = until.isoformat()
        r1 = self._wake_script(at, extra=["--no-kanban"])
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertIn("t_5e5e0001 voltou para aguardando você", r1.stdout)
        self.assertIn("adiado até %s às 07:00" % until.strftime("%d/%m"), r1.stdout)
        self.assertNotIn("snoozed", self._load_state())  # sem snoozes -> chave some

        # de volta na lista "aguardando você"
        page2, _ = ps.render_page()
        attn2 = self._attn(page2)
        section2 = attn2[:attn2.find("</section>") + len("</section>")]
        self.assertIn('class="att-item blocked" data-id="t_5e5e0001"', section2)
        self.assertIn("· 1 blocked ·", section2)
        self.assertNotIn('class="snoozed"', page2)

    def test_snooze_vencido_e_ignorado_no_render_e_no_wake_sem_blocked(self):
        from datetime import timedelta
        # snooze vencido gravado à mão: o render já reexpõe (mesmo sem cron)
        st = self._load_state()
        st["snoozed"] = {"t_5e5e0001": {
            "until": (ps.datetime.now(ps.BRT) - timedelta(minutes=1)).isoformat(timespec="seconds"),
            "set_at": (ps.datetime.now(ps.BRT) - timedelta(days=1)).isoformat(timespec="seconds"),
            "title": "x"}}
        ps.save_painel_state(st)
        page, _ = ps.render_page()
        section = self._attn(page)
        section = section[:section.find("</section>")]
        self.assertIn('class="att-item blocked" data-id="t_5e5e0001"', section)
        # o script também limpa o vencido (e anuncia)
        r = self._wake_script(ps.datetime.now(ps.BRT).isoformat(), extra=["--no-kanban"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("t_5e5e0001 voltou para aguardando você", r.stdout)
        self.assertNotIn("snoozed", self._load_state())

        # snooze de card que deixou de estar blocked no kanban: wake descarta calado
        ok, _ = ps.snooze_blocked("t_5e5e0001")
        self.assertTrue(ok)
        st = self._load_state()
        future = (ps.datetime.now(ps.BRT) + timedelta(hours=2)).isoformat(timespec="seconds")
        st["snoozed"]["t_5e5e0001"]["until"] = future
        ps.save_painel_state(st)
        con = sqlite3.connect(self.db)
        con.execute("UPDATE tasks SET status='ready' WHERE id='t_5e5e0001'")
        con.commit()
        con.close()
        r2 = self._wake_script(future)  # checa o kanban.db → ready ≠ blocked
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(r2.stdout.strip(), "")
        self.assertNotIn("snoozed", self._load_state())

    def test_voltar_agora_remove_snooze(self):
        ok, _ = ps.snooze_blocked("t_5e5e0001")
        self.assertTrue(ok)
        ok, msg = ps.unsnooze_blocked("t_5e5e0001")
        self.assertTrue(ok, msg)
        self.assertIn("voltou", msg)
        self.assertNotIn("snoozed", self._load_state())
        self.assertFalse(ps.unsnooze_blocked("t_5e5e0001")[0])  # já não estava adiado
        self.assertFalse(ps.unsnooze_blocked("id inválido")[0])
        page, _ = ps.render_page()
        attn = self._attn(page)
        section = attn[:attn.find("</section>")]
        self.assertIn('class="att-item blocked" data-id="t_5e5e0001"', section)
        self.assertNotIn('class="snoozed"', page)

    def test_http_snooze_unsnooze_e_refine_blocked(self):
        class _NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **kw):
                return None

        srv = ps.ThreadingHTTPServer(("127.0.0.1", 0), ps.Handler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        opener = urllib.request.build_opener(_NoRedirect)
        base = "http://127.0.0.1:%d" % port
        try:
            def post(path, fields):
                data = urllib.parse.urlencode(fields).encode()
                req = urllib.request.Request(base + path, data=data)
                req.add_header("Origin", "https://hermes.marcelinosandroni.com")
                try:
                    with opener.open(req, timeout=60) as r:
                        return r.status, r.headers.get("Location", "")
                except urllib.error.HTTPError as exc:
                    return exc.code, exc.headers.get("Location", "")

            code, loc = post("/painel/snooze-blocked", {"id": "t_5e5e0001"})
            self.assertEqual(code, 302)
            self.assertIn("flash=", loc)
            self.assertIn("t_5e5e0001", self._load_state()["snoozed"])

            code, loc = post("/painel/unsnooze-blocked", {"id": "t_5e5e0001"})
            self.assertEqual(code, 302)
            self.assertNotIn("snoozed", self._load_state())

            code, loc = post("/painel/refine-blocked",
                             {"id": "t_5e5e0001", "text": "trocar o botão azul por verde"})
            self.assertEqual(code, 302)
            refs = self._load_state().get("blocked_refines") or {}
            self.assertIn("t_5e5e0001", refs)
            self._delete_card(refs["t_5e5e0001"]["task_id"])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_refine_blocked_cria_card_dev_e_mantem_blocked(self):
        self.assertFalse(ps.refine_blocked("t_5e5e0001", "   ")[0])       # texto vazio
        self.assertFalse(ps.refine_blocked("t_5e5e0002", "algo")[0])     # não blocked
        self.assertFalse(ps.refine_blocked("id inválido", "algo")[0])
        self.assertFalse(ps.refine_blocked("t_99999999", "algo")[0])
        ok, msg = ps.refine_blocked("t_5e5e0001", "ajustar o preço para R$ 45\nrodar testes")
        self.assertTrue(ok, msg)
        st = self._load_state()
        card_id = st["blocked_refines"]["t_5e5e0001"]["task_id"]
        self.addCleanup(self._delete_card, card_id)
        self.assertIn(card_id, msg)
        row = self._card_row(card_id)
        self.assertIsNotNone(row)
        self.assertIn(row["status"], ("ready", "todo", "triage"))
        self.assertEqual(row["tenant"], "milife")
        self.assertEqual(row["assignee"], ps.RECO_ASSIGNEE)
        self.assertTrue(row["title"].startswith("Refinar: t_5e5e0001 — ajustar o preço"))
        self.assertIn("gasto de R$ 50 no plano pago", row["body"])   # motivo do blocked
        self.assertIn("rodar testes", row["body"])                    # texto do usuário
        self.assertIn("NÃO desbloquear o card original t_5e5e0001", row["body"])
        # card original continua blocked
        self.assertEqual(self._card_row("t_5e5e0001")["status"], "blocked")
        # não duplica refino em aberto
        ok2, msg2 = ps.refine_blocked("t_5e5e0001", "outro ajuste")
        self.assertFalse(ok2)
        self.assertIn(card_id, msg2)
        # painel: chip "refino em dev → card" e botão Refinar some enquanto aberto
        page, _ = ps.render_page()
        attn = self._attn(page)
        section = attn[:attn.find("</section>") + len("</section>")]
        self.assertIn("✏️ refino em dev", section)
        self.assertIn(">%s</b>" % card_id, section)
        self.assertNotIn('data-refine-toggle="t_5e5e0001"', section)
        # card segue em "aguardando você" (blocked)
        self.assertIn('class="att-item blocked" data-id="t_5e5e0001"', section)

    def test_prodgap_badge_falta_subir_prod_e_ausente_em_dia(self):
        repo_a = self._git_repo(dev_ver="0.55.0", prod_ver="0.46.0", ahead=3)
        repo_b = self._git_repo(dev_ver="0.46.0", prod_ver="0.46.0", ahead=0)
        prev = ps.PROD_REPOS
        try:
            ps.PROD_REPOS = {"portfolio": repo_a, "mimoney": repo_b}
            ps.clear_prodgaps()
            info = ps.prod_gap("portfolio")
            self.assertEqual(info["ahead"], 3)
            self.assertEqual(info["dev"], "v0.55.0")
            self.assertEqual(info["prod"], "v0.46.0")
            self.assertIsNone(ps.prod_gap("milife"))  # fora do mapa -> sem badge
            # em dia (develop == main) -> ahead 0
            self.assertEqual(ps.prod_gap("mimoney")["ahead"], 0)
            page, _ = ps.render_page()
            # badge no card do projeto (linha clara, com versões e commits)
            self.assertIn('class="prodgap" data-slug="portfolio" data-ahead="3" '
                          'data-dev="v0.55.0" data-prod="v0.46.0"', page)
            self.assertIn("⚠️ falta subir prod", page)
            self.assertIn("dev v0.55.0 · prod v0.46.0 · 3 commits à frente", page)
            # o badge fica dentro do card do projeto (antes do one-liner)
            pcard = page[page.find('class="pcard" data-slug="portfolio"'):]
            pcard = pcard[:pcard.find('class="pcard"', 10) if pcard.find('class="pcard"', 10) > 0 else len(pcard)]
            self.assertIn('class="prodgap"', pcard)
            if ps._dev_url(next(p for p in self._load_state()["projects"]
                                if p["slug"] == "portfolio")):
                self.assertIn(">Validar em dev ↗</a>", pcard)
            # projeto em dia não ganha badge
            self.assertNotIn('class="prodgap" data-slug="mimoney"', page)
            self.assertNotIn('class="prodgap" data-slug="milife"', page)

            # cache curto: commit novo em dev não aparece até limpar/expirar
            env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t.example",
                       GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t.example")
            with open(os.path.join(repo_a, "novo.txt"), "w", encoding="utf-8") as fh:
                fh.write("x")
            subprocess.run(["git", "-C", repo_a, "add", "."], check=True, capture_output=True)
            subprocess.run(["git", "-C", repo_a, "commit", "-q", "-m", "novo"], check=True,
                           capture_output=True, env=env)
            self.assertEqual(ps.prod_gap("portfolio")["ahead"], 3)   # cache
            ps.clear_prodgaps()
            self.assertEqual(ps.prod_gap("portfolio")["ahead"], 4)
        finally:
            ps.PROD_REPOS = prev
            ps.clear_prodgaps()


    # ── v3: header sticky com resumo, seções colapsáveis, detalhamento em passos ──
    def test_v3_header_sticky_resumo_chips(self):
        page, _ = ps.render_page()
        self.assertRegex(page, r'<header class="top"[^>]*>')
        self.assertIn(".top{position:sticky; top:0;", page)
        self.assertIn('class="summary" aria-label="Resumo do painel"', page)
        for k in ("gateway", "rodando", "aguardando", "saúde"):
            self.assertRegex(page, r'<span class="sumchip[^"]*" title="[^"]*">'
                                   r'<i class="sdot" aria-hidden="true"></i>'
                                   r'<span class="sumk">%s</span><b class="sumv mono">' % re.escape(k))
        # quota só aparece quando a API de quota responde (testes rodam sem rede)
        if ">quota</span>" in page:
            self.assertRegex(page, r'<span class="sumchip[^"]*" title="[^"]*">'
                                   r'<i class="sdot" aria-hidden="true"></i>'
                                   r'<span class="sumk">quota</span><b class="sumv mono">')
        self.assertIn("@media (prefers-reduced-motion:reduce)", page)
        self.assertIn(":focus-visible", page)

    def test_v3_secoes_colapsaveis_contador_e_localstorage(self):
        page, _ = ps.render_page()
        # a seção 'doing' só existe quando há item em andamento no estado ao vivo
        secs = ("doing", "health", "quota", "ec2", "limites", "fila", "projects")
        if 'data-sec="doing"' not in page:
            secs = tuple(s for s in secs if s != "doing")
        for sec in secs:
            self.assertIn('data-sec="%s"' % sec, page)
            self.assertIn('data-sec-toggle="%s"' % sec, page)
        self.assertIn('class="sec-toggle"', page)
        self.assertIn('aria-expanded="true"', page)
        self.assertIn("painel:sec:v3", page)
        self.assertIn("sec-collapsed", page)
        self.assertIn("localStorage.setItem(SEC_KEY", page)
        self.assertIn('<span class="seccount"', page)  # contador da seção Saúde
        self.assertIn(".sec-toggle[aria-expanded=\"false\"] .sec-chev", page)
        self.assertIn("section.sec-collapsed >", page)

    def test_v3_em_andamento_abre_detalhamento_em_passos(self):
        page, _ = ps.render_page()
        rows = re.findall(r'<div class="doing-row[^"]*"[^>]*\bdata-steps-open\b[^>]*>', page)
        if not rows:
            self.skipTest("estado ao vivo sem item em andamento (pré-requisito de dados)")
        for r in rows:
            self.assertIn('role="button"', r)
            self.assertIn('tabindex="0"', r)
            self.assertIn('aria-haspopup="dialog"', r)
            self.assertIn('data-id="', r)
        self.assertIn('class="steplink"', page)
        self.assertIn('id="steps-layer"', page)
        self.assertIn('id="steps-drawer"', page)
        self.assertRegex(page, r'<div class="steps-layer"[^>]*\bhidden\b')
        self.assertIn('id="steps-data"', page)
        for snip in ("function openSteps", "function closeSteps", "function drawSteps",
                     "function tickSteps", "steps?id=", "painel:steps-open", "data-steps-all",
                     "key === 'Escape'", "key === '?'", "key === 'j' || key === 'k'",
                     "aria-haspopup"):
            self.assertIn(snip, page)
        self.assertIn('[data-steps-open]', page)

    def test_v3_steps_data_embutido_valido_com_passos_e_tempos(self):
        page, _ = ps.render_page()
        m = re.search(r'<script type="application/json" id="steps-data">(.*?)</script>', page, re.S)
        self.assertIsNotNone(m)
        data = json.loads(m.group(1))
        self.assertIsInstance(data, dict)
        oks = [v for v in data.values() if isinstance(v, dict) and v.get("ok")]
        if not oks:
            self.skipTest("estado ao vivo sem item em andamento (pré-requisito de dados)")
        for p in oks:
            for k in ("id", "title", "source", "started_clock", "total_s", "total_txt",
                      "steps", "all", "now", "heartbeat_age_s"):
                self.assertIn(k, p)
            self.assertIsInstance(p["steps"], list)
            for st in p["steps"]:
                self.assertIn("clock", st)
                self.assertIn("dur_txt", st)
                self.assertIn("label", st)
                self.assertIsInstance(st["dur_s"], int)
                self.assertGreaterEqual(st["dur_s"], 0)
            self.assertLessEqual(len(p["steps"]), len(p["all"]) or len(p["steps"]))

    def test_v3_build_steps_fallback_erros_claros(self):
        self.assertEqual(ps.build_steps("")["ok"], False)
        self.assertIn("error", ps.build_steps(""))
        self.assertEqual(ps.build_steps("t_naoexiste")["ok"], False)
        self.assertEqual(ps.build_steps("deleg_xxxx#9")["ok"], False)

    def test_v3_http_steps_json_e_no_store(self):
        srv = ps.ThreadingHTTPServer(("127.0.0.1", 0), ps.Handler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            page, _ = ps.render_page()
            m = re.search(r'<script type="application/json" id="steps-data">(.*?)</script>', page, re.S)
            data = json.loads(m.group(1))
            sid = next((k for k, v in data.items() if v.get("ok")), None)
            if sid is None:
                self.skipTest("estado ao vivo sem item em andamento (pré-requisito de dados)")
            with urllib.request.urlopen("http://127.0.0.1:%d/painel/steps?id=%s"
                                        % (port, urllib.parse.quote(sid)), timeout=20) as r:
                self.assertEqual(r.status, 200)
                self.assertIn("application/json", r.headers.get("Content-Type"))
                self.assertIn("no-store", r.headers.get("Cache-Control", ""))
                body = json.loads(r.read().decode("utf-8"))
            self.assertTrue(body.get("ok"))
            self.assertEqual(body.get("id"), sid)
            self.assertIn("steps", body)
            try:
                urllib.request.urlopen("http://127.0.0.1:%d/painel/steps?id=t_naoexiste" % port, timeout=10)
                self.fail("esperava 404")
            except urllib.error.HTTPError as exc:
                self.assertEqual(exc.code, 404)
        finally:
            srv.shutdown()
            srv.server_close()


    # ---------- botão Promover (gerar release) + POST /painel/promote ----------

    def _purge_promote_cards(self, slug):
        con = sqlite3.connect(self.db)
        ids = [r[0] for r in con.execute(
            "SELECT id FROM tasks WHERE title LIKE ?",
            ("%%Promover %s dev → prod%%" % slug,)).fetchall()]
        for tid in ids:
            con.execute("DELETE FROM task_comments WHERE task_id=?", (tid,))
            con.execute("DELETE FROM tasks WHERE id=?", (tid,))
        con.commit()
        con.close()

    def _with_prodgaps(self, mapping):
        orig = ps.PROD_REPOS
        ps.PROD_REPOS = mapping
        ps.clear_prodgaps()
        return orig

    def test_promote_botao_so_com_gap_e_modal_resumo(self):
        repo_a = self._git_repo(dev_ver="0.55.0", prod_ver="0.46.0", ahead=3)
        repo_b = self._git_repo(dev_ver="0.46.0", prod_ver="0.46.0", ahead=0)
        orig = self._with_prodgaps({"portfolio": repo_a, "mimoney": repo_b})
        try:
            page, _ = ps.render_page()
            # card do projeto com gap: badge + botão Promover + modal com resumo
            start = page.find('<article class="pcard" data-slug="portfolio"')
            end = page.find("</article>", start)
            card = page[start:end]
            self.assertIn("🚀 Promover (gerar release)", card)
            self.assertIn('data-modal-open="am-p-portfolio"', card)
            self.assertIn('data-modal hidden', card)
            self.assertIn('id="am-p-portfolio"', card)
            self.assertIn('action="/painel/promote"', card)
            self.assertIn('name="id" value="portfolio"', card)
            # resumo do gap no modal (commits/versão dev vs prod)
            self.assertIn("Gap dev → prod", card)
            self.assertIn("dev v0.55.0", card)
            self.assertIn("prod v0.46.0", card)
            self.assertIn("3 commits à frente", card)
            self.assertIn("Porta one-way", card)
            # projeto em dia (mimoney) NÃO tem botão nem modal
            s2 = page.find('<article class="pcard" data-slug="mimoney"')
            card_b = page[s2:page.find("</article>", s2)]
            self.assertNotIn("Promover (gerar release)", card_b)
            self.assertNotIn("am-p-mimoney", page)
            # CSS do botão presente
            self.assertIn(".prodgap .btn-promote{", page)
            self.assertIn(".prodgap .pg-actions{", page)
        finally:
            ps.PROD_REPOS = orig
            ps.clear_prodgaps()

    def test_promote_project_cria_card_dedupe_sem_gap_e_estado(self):
        repo_a = self._git_repo(dev_ver="0.55.0", prod_ver="0.46.0", ahead=3)
        repo_b = self._git_repo(dev_ver="0.46.0", prod_ver="0.46.0", ahead=0)
        orig = self._with_prodgaps({"portfolio": repo_a, "mimoney": repo_b})
        created = []
        self._purge_promote_cards("portfolio")
        try:
            ok, msg = ps.promote_project("portfolio")
            self.assertTrue(ok, msg)
            m = re.search(r"\bt_[0-9a-f]{6,16}\b", msg)
            self.assertIsNotNone(m, msg)
            tid = m.group(0)
            created.append(tid)
            self.assertIn("criado no tenant portfolio", msg)
            row = self._card_row(tid)
            self.assertIsNotNone(row)
            self.assertEqual(row["title"], "[P1] Promover portfolio dev → prod (release)")
            self.assertIn(row["status"], ("todo", "ready"))
            self.assertEqual(row["tenant"], "portfolio")
            self.assertEqual(row["assignee"], "dev")
            self.assertEqual(row["priority"], 2)
            self.assertEqual(row["max_runtime_seconds"], 5400)
            body = row["body"] or ""
            self.assertIn("develop → main", body)
            self.assertIn("deploy/release", body)
            self.assertIn("smoke em prod", body)
            self.assertIn("Porta: one-way — autorizado pelo usuário via botão Promover no painel em", body)
            self.assertIn("dev v0.55.0", body)
            self.assertIn("prod v0.46.0", body)
            self.assertIn("3 commits à frente", body)
            # comentário de autorização/estado no card
            con = sqlite3.connect(self.db)
            ncom = con.execute("SELECT COUNT(*) FROM task_comments WHERE task_id=? AND body LIKE ?",
                               (tid, "%Promovido pelo usuário via botão Promover%")).fetchone()[0]
            con.close()
            self.assertGreaterEqual(ncom, 1)
            # estado promotions gravado no painel-state.json
            promo = (self._load_state().get("promotions") or {}).get("portfolio")
            self.assertIsInstance(promo, dict)
            self.assertEqual(promo["card_id"], tid)
            self.assertEqual(promo["tenant"], "portfolio")
            self.assertEqual(promo["ahead"], 3)
            self.assertEqual(promo["dev"], "v0.55.0")
            self.assertEqual(promo["prod"], "v0.46.0")
            # dedupe: 2º clique reaproveita o MESMO card, sem duplicar
            ok2, msg2 = ps.promote_project("portfolio")
            self.assertTrue(ok2, msg2)
            self.assertIn(tid, msg2)
            self.assertIn("reaproveitado", msg2)
            con = sqlite3.connect(self.db)
            n = con.execute("SELECT COUNT(*) FROM tasks WHERE title LIKE ?",
                            ("%Promover portfolio dev → prod%",)).fetchone()[0]
            con.close()
            self.assertEqual(n, 1)
            # sem gap -> recusa e não cria card
            ok3, msg3 = ps.promote_project("mimoney")
            self.assertFalse(ok3)
            self.assertIn("sem gap", msg3)
            # projeto inexistente / slug inválido
            self.assertFalse(ps.promote_project("nao-existe")[0])
            self.assertFalse(ps.promote_project(" x ")[0])
        finally:
            for tid in created:
                self._delete_card(tid)
            self._purge_promote_cards("portfolio")
            ps.PROD_REPOS = orig
            ps.clear_prodgaps()

    def test_http_post_promote_gate_302_cria_e_flash_com_id_copiavel(self):
        repo_a = self._git_repo(dev_ver="0.55.0", prod_ver="0.46.0", ahead=3)
        orig = self._with_prodgaps({"portfolio": repo_a})
        self._purge_promote_cards("portfolio")

        class _NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **kw):
                return None

        srv = ps.ThreadingHTTPServer(("127.0.0.1", 0), ps.Handler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        opener = urllib.request.build_opener(_NoRedirect)
        base = "http://127.0.0.1:%d" % port

        def post(path, fields, origin="https://hermes.marcelinosandroni.com"):
            data = urllib.parse.urlencode(fields).encode()
            req = urllib.request.Request(base + path, data=data)
            if origin:
                req.add_header("Origin", origin)
            try:
                with opener.open(req, timeout=60) as r:
                    return r.status, r.headers.get("Location", "")
            except urllib.error.HTTPError as exc:
                return exc.code, exc.headers.get("Location", "")

        created = []
        try:
            # gate: sem sessão -> 302 /login, nada criado
            ps.webapp_session_ok = lambda cookie: (False, [])
            code, loc = post("/painel/promote", {"id": "portfolio"})
            self.assertEqual(code, 302)
            self.assertTrue(loc.startswith("/login?next="), loc)
            ps.webapp_session_ok = lambda cookie: (True, [])
            con = sqlite3.connect(self.db)
            self.assertEqual(con.execute(
                "SELECT COUNT(*) FROM tasks WHERE title LIKE ?",
                ("%Promover portfolio dev → prod%",)).fetchone()[0], 0)
            con.close()
            # Origin proibida -> 403
            code, _ = post("/painel/promote", {"id": "portfolio"}, origin="https://evil.example")
            self.assertEqual(code, 403)
            # POST normal -> 302 flash com ID do card criado
            code, loc = post("/painel/promote", {"id": "portfolio"})
            self.assertEqual(code, 302)
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(loc).query)
            flash = (qs.get("flash") or [""])[0]
            self.assertIn("Promover portfolio dev → prod (release)", flash)
            m = re.search(r"\bt_[0-9a-f]{6,16}\b", flash)
            self.assertIsNotNone(m, flash)
            tid = m.group(0)
            created.append(tid)
            # flash renderiza badge copiável com data-copy=<id>
            page, _ = ps.render_page(flash=flash)
            self.assertIn('class="flash ok"', page)
            self.assertIn('data-copy="%s"' % tid, page)
            self.assertIn("idbadge", page)
            # 2º POST dedupe -> flash reaproveitado com mesmo ID
            code, loc2 = post("/painel/promote", {"id": "portfolio"})
            self.assertEqual(code, 302)
            flash2 = (urllib.parse.parse_qs(urllib.parse.urlparse(loc2).query).get("flash") or [""])[0]
            self.assertIn(tid, flash2)
            self.assertIn("reaproveitado", flash2)
            # sem gap -> 302 com err
            code, loc3 = post("/painel/promote", {"id": "mimoney"})
            self.assertEqual(code, 302)
            err = (urllib.parse.parse_qs(urllib.parse.urlparse(loc3).query).get("err") or [""])[0]
            self.assertIn("sem gap", err)
        finally:
            srv.shutdown()
            srv.server_close()
            for tid in created:
                self._delete_card(tid)
            self._purge_promote_cards("portfolio")
            ps.PROD_REPOS = orig
            ps.clear_prodgaps()

    def test_flash_copy_badge_nao_quebra_texto(self):
        page, _ = ps.render_page(flash="Card t_5e5e0009 criado no tenant milife")
        self.assertIn("Card t_5e5e0009 criado no tenant milife", page)
        self.assertIn('data-copy="t_5e5e0009"', page)
        self.assertEqual(ps._flash_copy_ids("sem id"), "")

    def test_script_main_render_sem_nameerror(self):
        """Regressão: rodando como script (__main__, igual ao systemd),
        render_page não pode cair em NameError por import circular
        painel_server <-> painel_templates."""
        scripts = os.path.dirname(os.path.abspath(__file__))
        env = dict(os.environ)
        env.update({
            "KANBAN_DB": self.db,
            "PAINEL_STATE": self.state_path,
            "PAINEL_HTML": REAL_HTML,
            "PAINEL_QUEUE": self.queue_path,
            "PAINEL_IMG_DIRS": self.prints,
            "PAINEL_DELEG_LIVE": self.deleg_dir,
            "PAINEL_CACHE": "0",
        })
        cmd = [sys.executable, os.path.join(scripts, "painel_server.py"),
               "--selftest-render"]
        r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr[-800:])
        self.assertNotIn("NameError", r.stderr)
        self.assertIn("selftest-render ok", r.stdout)

    # ─────────── v4: redesign minimalista (tema do portfólio) ───────────

    def test_v4_ordem_secoes_health_quota_ec2_limits_fila(self):
        page, _ = ps.render_page()
        order = ['id="doing"', 'id="attn"', 'id="health"', 'id="quota"', 'id="ec2"',
                 'id="limites"', 'id="fila"', '<section class="grid"']
        pos = [page.find(m) for m in order]
        self.assertTrue(all(p > 0 for p in pos), dict(zip(order, pos)))
        self.assertEqual(pos, sorted(pos), dict(zip(order, pos)))

    def test_v4_quota_minimal_mensal_barra_sem_roll_mesma_linha(self):
        page, _ = ps.render_page()
        i = page.find('id="quota"')
        sec = page[i:page.find("</section>", i)]
        # mensal grande mono + 1 barra só
        self.assertIn('class="qnum ok">32<span class="qpct">%</span>', sec)
        self.assertEqual(sec.count('class="qbar"'), 1)
        self.assertIn('style="width:32.0%"', sec)
        # sem/roll miúdos na MESMA linha do mensal (dentro de .qbig)
        qbig = sec[sec.find('class="qbig"'):sec.find('class="qbar"')]
        self.assertIn("sem <b>28%</b>", qbig)
        self.assertIn("roll <b>19%</b>", qbig)
        self.assertIn('class="qmini', qbig)
        self.assertNotIn("qsub", sec)
        self.assertEqual(sec.count('class="mrow"'), 0)
        self.assertEqual(sec.count('class="fill'), 1)

    def test_v4_ec2_sem_legendas(self):
        ps.HW["sample"] = ps.sample_hardware(0.2)
        page, _ = ps.render_page()
        i = page.find('id="ec2"')
        sec = page[i:page.find("</section>", i)]
        self.assertIn('class="rec-grid"', sec)
        for lab in ("CPU", "RAM", "disco /", "uptime"):
            self.assertIn('class="rec-k">%s<' % lab, sec)
        self.assertNotIn("rec-sub", sec)
        self.assertNotIn("hwmeta", sec)
        self.assertNotIn("load ", sec)
        self.assertNotIn("livre", sec)
        self.assertNotIn("sem reboot", sec)

    def test_v4_saude_cards_por_projeto_com_donut_e_latencia(self):
        page, _ = ps.render_page()
        i = page.find('id="health"')
        sec = page[i:page.find("</section>", i)]
        cards = re.findall(r'<a class="hcard (ok|crit)" data-key="([^"]+)" href="([^"]+)"', sec)
        self.assertGreaterEqual(len(cards), 2)
        self.assertIn(("crit", "mimoney-prod", "https://mimoney.marcelinosandroni.com/api/health"), cards)
        self.assertTrue(any(t == "ok" for t, _, _ in cards))
        # agrupamento por app: cada card fica dentro do bloco do seu app
        for key in ("portfolio-dev", "mimoney-prod", "milife-dev", "hermes"):
            self.assertIn('data-key="%s"' % key, sec)
        self.assertEqual(sec.count('class="happ"'), 6)
        self.assertIn('<svg class="donut"', sec)
        self.assertIn("stroke-dasharray=", sec)
        self.assertEqual(sec.count('<svg class="donut"'), 1)
        self.assertIn('class="hbar"', sec)
        self.assertIn('class="seccount"', sec)

    def test_v4_limites_minimal_micro_barras(self):
        page, _ = ps.render_page()
        i = page.find('id="limites"')
        sec = page[i:page.find("</section>", i)]
        self.assertIn("Turnos por agente", sec)
        self.assertIn('class="limitem"', sec)
        self.assertIn('class="lbar"', sec)
        self.assertIn('class="lim-stack"', sec)
        # sem pill/legenda extra no cabeçalho
        self.assertNotIn("configs + tarefas + cron", sec)
        self.assertIn("ativos <b>", sec)

    def test_v4_projetos_barra_empilhada(self):
        page, _ = ps.render_page()
        i = page.find('<section class="grid"')
        grid = page[i:page.find("<footer>")]
        self.assertIn('class="pdist"', grid)
        self.assertIn('class="d-done"', grid)
        # css novo do tema/visuais presente e sem libs externas
        for tok in (".qbar{", ".hcards{", ".hcard{", ".hbar{", ".pdist{", ".lbar{",
                    ".empty-state{", ".donut-t{", "prefers-reduced-motion"):
            self.assertIn(tok, page)
        self.assertNotIn("<script src=", page)


    # ─────────── auth plugável (PANEL_AUTH) e portabilidade ───────────

    def test_codigo_sem_caminho_fixo_do_host(self):
        with open(ps.__file__, encoding="utf-8") as fh:
            src = fh.read()
        self.assertNotIn("/home/ec2-user", src)
        self.assertNotIn("ec2-user", src)
        self.assertEqual(ps.AUTH_MODES, ("token", "hermes", "none"))
        self.assertEqual(ps.LOGIN_PATH, "/login")

    def test_auth_token_401_sem_credencial_e_login_seta_cookie_httponly(self):
        import http.client as httpclient
        old_mode, old_token = ps.AUTH_MODE, ps.PANEL_TOKEN
        ps.AUTH_MODE = "token"
        ps.PANEL_TOKEN = "tok-teste-123"
        srv = ps.ThreadingHTTPServer(("127.0.0.1", 0), ps.Handler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            def req(method, path, form=None, headers=None):
                c = httpclient.HTTPConnection("127.0.0.1", port, timeout=15)
                h = {"Host": "127.0.0.1:%d" % port}
                h.update(headers or {})
                body = None
                if form is not None:
                    body = urllib.parse.urlencode(form)
                    h["Content-Type"] = "application/x-www-form-urlencoded"
                c.request(method, path, body=body, headers=h)
                r = c.getresponse()
                data = r.read().decode("utf-8", "replace")
                sc = [v for k, v in r.getheaders() if k.lower() == "set-cookie"]
                hd = {k.lower(): v for k, v in r.getheaders()}
                c.close()
                return r.status, data, sc, hd

            # sem credencial: painel -> 302 /login?next=... ; version -> 401 JSON
            st, _b, _sc, hd = req("GET", "/painel/")
            self.assertEqual(st, 302)
            self.assertTrue(hd.get("location", "").startswith("/login?next="), hd)
            st, body, _sc, _hd = req("GET", "/painel/version")
            self.assertEqual(st, 401)
            self.assertEqual(json.loads(body)["error"], "unauthenticated")
            st, _b, _sc, _hd = req("GET", "/painel/img/ok.png")
            self.assertEqual(st, 302)
            # tela de login
            st, body, _sc, _hd = req("GET", "/login?next=%2Fpainel%2F")
            self.assertEqual(st, 200)
            self.assertIn('name="token"', body)
            self.assertIn('type="password"', body)
            # token errado -> 401 e nenhum cookie
            st, body, sc, _hd = req("POST", "/login", {"token": "errado", "next": "/painel/"})
            self.assertEqual(st, 401)
            self.assertEqual(sc, [])
            self.assertIn("Token inválido", body)
            # token certo -> 302 + cookie HttpOnly/SameSite (next externo é saneado)
            st, _b, sc, hd = req("POST", "/painel/login", {"token": "tok-teste-123", "next": "//evil.example"})
            self.assertEqual(st, 302)
            self.assertEqual(hd.get("location"), "/painel/")
            self.assertEqual(len(sc), 1)
            self.assertIn("panel_session=", sc[0])
            self.assertIn("HttpOnly", sc[0])
            self.assertIn("SameSite=Lax", sc[0])
            cookie = sc[0].split(";")[0]
            self.assertNotIn("tok-teste-123", cookie)  # cookie é derivado, não o token cru
            # cookie válido libera
            st, body, _sc, _hd = req("GET", "/painel/", headers={"Cookie": cookie})
            self.assertEqual(st, 200)
            self.assertIn('class="pcard"', body)
            st, body, _sc, _hd = req("GET", "/painel/version", headers={"Cookie": cookie})
            self.assertEqual(st, 200)
            self.assertIn("version", body)
            # Authorization: Bearer libera (acesso de agente/curl)
            st, body, _sc, _hd = req("GET", "/painel/version",
                                     headers={"Authorization": "Bearer tok-teste-123"})
            self.assertEqual(st, 200)
            # Bearer errado / cookie forjado -> continua barrado
            st, _b, _sc, _hd = req("GET", "/painel/version",
                                   headers={"Authorization": "Bearer errado"})
            self.assertEqual(st, 401)
            st, _b, _sc, _hd = req("GET", "/painel/", headers={"Cookie": "panel_session=forjado"})
            self.assertEqual(st, 302)
        finally:
            ps.AUTH_MODE, ps.PANEL_TOKEN = old_mode, old_token
            srv.shutdown()
            srv.server_close()

    def test_auth_token_sem_token_nao_libera_nada(self):
        """Fail-closed: modo token sem PANEL_TOKEN nunca autentica (nem cookie vazio)."""
        old_mode, old_token = ps.AUTH_MODE, ps.PANEL_TOKEN
        ps.AUTH_MODE = "token"
        ps.PANEL_TOKEN = ""
        try:
            self.assertFalse(ps.token_cookie_ok("panel_session="))
            self.assertFalse(ps.token_cookie_ok("panel_session=" + ps.token_cookie_value()))
            self.assertFalse(ps.token_header_ok("Bearer "))
            self.assertFalse(ps.token_header_ok("Bearer anything"))
            self.assertTrue(any("PANEL_TOKEN" in e for e in ps.validate_config()))
        finally:
            ps.AUTH_MODE, ps.PANEL_TOKEN = old_mode, old_token

    def test_auth_none_libera_sem_credencial(self):
        old_mode = ps.AUTH_MODE
        ps.AUTH_MODE = "none"
        srv = ps.ThreadingHTTPServer(("127.0.0.1", 0), ps.Handler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with urllib.request.urlopen("http://127.0.0.1:%d/painel/" % port, timeout=15) as r:
                self.assertEqual(r.status, 200)
                self.assertIn('class="pcard"', r.read().decode("utf-8"))
            with urllib.request.urlopen("http://127.0.0.1:%d/painel/version" % port, timeout=15) as r:
                self.assertEqual(r.status, 200)
                self.assertIn("version", r.read().decode())
        finally:
            ps.AUTH_MODE = old_mode
            srv.shutdown()
            srv.server_close()


class AuthConfigTest(unittest.TestCase):
    """Startup fail-closed: config inválida recusa iniciar com mensagem clara (exit 2)."""

    def _run_server(self, overrides, drop=("PANEL_TOKEN",)):
        env = dict(os.environ)
        for k in ("PANEL_AUTH", "PANEL_TOKEN", "PAINEL_DATA_DIR", "PAINEL_HERMES_HOME",
                  "PANEL_PORT", "KANBAN_DB", "PAINEL_STATE", "PAINEL_STATE_FILE"):
            env.pop(k, None)
        env.update(overrides)
        cmd = [sys.executable, os.path.join(SCRIPTS_DIR, "painel_server.py")]
        return subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=20)

    def test_startup_recusa_token_sem_panel_token(self):
        r = self._run_server({"PANEL_PORT": "8798"})
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("PANEL_TOKEN", r.stderr)
        self.assertIn("NÃO iniciado", r.stderr)
        self.assertNotIn("http://127.0.0.1:8798", r.stderr)

    def test_startup_recusa_panel_auth_invalido(self):
        r = self._run_server({"PANEL_AUTH": "magico", "PANEL_PORT": "8798"})
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("PANEL_AUTH inválido", r.stderr)

    def test_startup_recusa_porta_invalida(self):
        r = self._run_server({"PANEL_AUTH": "none", "PANEL_PORT": "abc"})
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("PANEL_PORT", r.stderr)

    def test_startup_recusa_porta_fora_do_intervalo(self):
        r = self._run_server({"PANEL_AUTH": "none", "PANEL_PORT": "99999"})
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("PANEL_PORT", r.stderr)

    def test_startup_none_sobe_e_responde_version(self):
        """Cobre main() de ponta a ponta: processo real, bind, aviso de modo none, HTTP 200."""
        import socket
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        env = dict(os.environ)
        for k in ("PANEL_AUTH", "PANEL_TOKEN", "PAINEL_DATA_DIR", "PAINEL_HERMES_HOME",
                  "PANEL_PORT", "KANBAN_DB", "PAINEL_STATE", "PAINEL_STATE_FILE"):
            env.pop(k, None)
        env.update({"PANEL_AUTH": "none", "PANEL_PORT": str(port), "PANEL_DATA_DIR": REAL_DATA_DIR})
        proc = subprocess.Popen([sys.executable, os.path.join(SCRIPTS_DIR, "painel_server.py")],
                                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            body = None
            last = None
            for _ in range(40):
                try:
                    with urllib.request.urlopen(
                            "http://127.0.0.1:%d/painel/version" % port, timeout=3) as r:
                        body = (r.status, r.read().decode())
                        break
                except Exception as exc:  # noqa: BLE001
                    last = exc
                    time.sleep(0.25)
            self.assertIsNotNone(body, "servidor não subiu: %r" % (last,))
            self.assertEqual(body[0], 200)
            self.assertIn("version", body[1])
        finally:
            proc.terminate()
            try:
                _out, err = proc.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                _out, err = proc.communicate()
        self.assertIn("PANEL_AUTH=none", err)
        self.assertIn("auth=none", err)

    def test_validate_config_modos(self):
        old_mode, old_token = ps.AUTH_MODE, ps.PANEL_TOKEN
        try:
            ps.AUTH_MODE, ps.PANEL_TOKEN = "token", "x"
            self.assertEqual(ps.validate_config(), [])
            ps.AUTH_MODE, ps.PANEL_TOKEN = "hermes", ""
            self.assertEqual(ps.validate_config(), [])
            ps.AUTH_MODE, ps.PANEL_TOKEN = "none", ""
            self.assertEqual(ps.validate_config(), [])
            ps.AUTH_MODE = "banana"
            self.assertTrue(any("PANEL_AUTH" in e for e in ps.validate_config()))
        finally:
            ps.AUTH_MODE, ps.PANEL_TOKEN = old_mode, old_token


class AgentsIngestTest(unittest.TestCase):
    """Ingest genérico de agentes externos: store, API, auth, validação, prune e render."""

    TOKEN = "tok-agentes-teste"

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="agentes-test-")
        self.old = (ps.AGENTS_FILE, ps.AUTH_MODE, ps.PANEL_TOKEN, ps.AGENTS_TTL)
        ps.AGENTS_FILE = os.path.join(self.tmp, "external_agents.json")
        ps.AUTH_MODE = "token"
        ps.PANEL_TOKEN = self.TOKEN
        self.srv = ps.ThreadingHTTPServer(("127.0.0.1", 0), ps.Handler)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        ps.AGENTS_FILE, ps.AUTH_MODE, ps.PANEL_TOKEN, ps.AGENTS_TTL = self.old
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _req(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        hd = dict(headers or {})
        data = None
        if body is not None:
            data = body if isinstance(body, bytes) else body.encode("utf-8")
            hd.setdefault("Content-Type", "application/json; charset=utf-8")
        conn.request(method, path, body=data, headers=hd)
        r = conn.getresponse()
        raw = r.read().decode("utf-8", "replace")
        st = r.status
        hdr = {k.lower(): v for k, v in r.getheaders()}
        conn.close()
        return st, raw, hdr

    def _auth(self, extra=None):
        h = {"Authorization": "Bearer " + self.TOKEN}
        h.update(extra or {})
        return h

    def _post_event(self, **over):
        payload = {"agent": "codex", "task_id": "task/42", "title": "Refatora parser",
                   "status": "running"}
        payload.update(over)
        return self._req("POST", "/api/agents/events", json.dumps(payload), self._auth())

    def _get_events(self):
        st, raw, _h = self._req("GET", "/api/agents/events", headers=self._auth())
        self.assertEqual(st, 200, raw)
        return json.loads(raw)

    # ── roundtrip ──
    def test_post_get_roundtrip_e_render(self):
        st, raw, hdr = self._post_event(progress=42, note="testes rodando",
                                        url="https://example.com/pr/42")
        self.assertEqual(st, 200, raw)
        self.assertIn("application/json", hdr.get("content-type", ""))
        body = json.loads(raw)
        self.assertTrue(body["ok"])
        self.assertEqual(body["count"], 1)
        ev = body["event"]
        self.assertEqual(ev["agent"], "codex")
        self.assertEqual(ev["task_id"], "task/42")
        self.assertEqual(ev["status"], "running")
        self.assertEqual(ev["progress"], 42)
        self.assertEqual(ev["note"], "testes rodando")
        self.assertEqual(ev["url"], "https://example.com/pr/42")
        self.assertTrue(ev["updated_at"])

        data = self._get_events()
        self.assertTrue(data["ok"])
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["events"][0]["task_id"], "task/42")

        # store persistido em disco (JSON legível)
        with open(ps.AGENTS_FILE, encoding="utf-8") as fh:
            disk = json.load(fh)
        self.assertEqual(disk["version"], 1)
        self.assertEqual(len(disk["events"]), 1)

        # render mostra a seção com agente, título, status, progresso, nota e link
        page, _ver = ps.render_page()
        self.assertIn('id="agentes"', page)
        self.assertIn('data-agent="codex"', page)
        self.assertIn('data-task="task/42"', page)
        self.assertIn("Refatora parser", page)
        self.assertIn('aria-label="progresso 42%"', page)
        self.assertIn("testes rodando", page)
        self.assertIn('href="https://example.com/pr/42"', page)
        self.assertIn('class="pill wip">rodando<', page)

    def test_upsert_por_agent_e_task(self):
        self._post_event(progress=10)
        st, raw, _h = self._post_event(status="done", progress=100, note="feito")
        self.assertEqual(st, 200, raw)
        data = self._get_events()
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["events"][0]["status"], "done")
        self.assertEqual(data["events"][0]["progress"], 100)
        # mesmo task_id, outro agente = outro evento
        st, _raw, _h = self._post_event(agent="claude-code")
        self.assertEqual(st, 200)
        self.assertEqual(self._get_events()["count"], 2)

    # ── auth ──
    def test_auth_bearer_e_cookie(self):
        payload = json.dumps({"agent": "codex", "task_id": "t1", "status": "running"})
        st, _raw, _h = self._req("GET", "/api/agents/events")
        self.assertEqual(st, 401)
        self.assertEqual(json.loads(_raw)["error"], "unauthenticated")
        st, _raw, _h = self._req("POST", "/api/agents/events", payload)
        self.assertEqual(st, 401)
        self.assertFalse(os.path.exists(ps.AGENTS_FILE))
        st, _raw, _h = self._req("GET", "/api/agents/events",
                                 headers={"Authorization": "Bearer errado"})
        self.assertEqual(st, 401)
        st, raw, _h = self._req("POST", "/api/agents/events", payload, self._auth())
        self.assertEqual(st, 200, raw)
        st, raw, _h = self._req("GET", "/api/agents/events", headers=self._auth())
        self.assertEqual(st, 200, raw)
        # cookie derivado do token também libera a API
        cookie = "%s=%s" % (ps.TOKEN_COOKIE, ps.token_cookie_value())
        st, raw, _h = self._req("GET", "/api/agents/events", headers={"Cookie": cookie})
        self.assertEqual(st, 200, raw)
        self.assertEqual(json.loads(raw)["count"], 1)

    # ── validação ──
    def test_validacao_400(self):
        bad_bodies = [
            "",
            "{nao json",
            "[]",
            json.dumps({"agent": "codex", "task_id": "t1", "status": "voando"}),
            json.dumps({"agent": "codex", "task_id": "t1", "title": "x", "status": "running",
                        "progress": 150}),
            json.dumps({"agent": "codex", "task_id": "t1", "title": "x", "status": "running",
                        "progress": "muito"}),
            json.dumps({"agent": "codex", "task_id": "t1", "title": "x", "status": "running",
                        "progress": True}),
            json.dumps({"agent": "codex", "task_id": "t1", "title": "x", "status": "running",
                        "url": "javascript:alert(1)"}),
            json.dumps({"agent": "codex", "task_id": "t1", "title": "x" * 201, "status": "running"}),
            json.dumps({"agent": "codex", "task_id": "t1", "title": "x", "status": "running",
                        "note": "n" * 501}),
            json.dumps({"agent": "", "task_id": "t1", "status": "running"}),
            json.dumps({"agent": "codex", "task_id": "a b c", "status": "running"}),
            json.dumps({"agent": "codex", "task_id": "t1", "status": "running",
                        "updated_at": "amanha"}),
            json.dumps({"agent": "codex", "task_id": "t1", "title": 123, "status": "running"}),
        ]
        for body in bad_bodies:
            st, raw, _h = self._req("POST", "/api/agents/events", body, self._auth())
            self.assertEqual(st, 400, "esperava 400 para %r -> %s %s" % (body[:80], st, raw))
            parsed = json.loads(raw)
            self.assertFalse(parsed["ok"])
            self.assertTrue(parsed["error"])
        self.assertFalse(os.path.exists(ps.AGENTS_FILE))
        # status inválido também via report-style (e all caps vira lower)
        st, raw, _h = self._post_event(status="RUNNING", title="   ")
        self.assertEqual(st, 400, raw)
        st, raw, _h = self._post_event(title=None, status="waiting")
        self.assertEqual(st, 200, raw)
        self.assertEqual(json.loads(raw)["event"]["title"], "task/42")

    def test_corpo_excessivo_413(self):
        payload = json.dumps({"agent": "codex", "task_id": "t1", "title": "x",
                              "status": "running", "note": "n" * 20000})
        self.assertGreater(len(payload), ps.AGENTS_MAX_BYTES)
        st, raw, _h = self._req("POST", "/api/agents/events", payload, self._auth())
        self.assertEqual(st, 413, raw)
        self.assertIn("excede", json.loads(raw)["error"])
        self.assertFalse(os.path.exists(ps.AGENTS_FILE))

    # ── prune / expiração ──
    def test_prune_entradas_antigas(self):
        now = time.time()
        old_iso = ps.datetime.fromtimestamp(now - 25 * 3600, ps.BRT).isoformat(timespec="seconds")
        fresh_iso = ps.datetime.fromtimestamp(now - 60, ps.BRT).isoformat(timespec="seconds")
        with open(ps.AGENTS_FILE, "w", encoding="utf-8") as fh:
            json.dump({"version": 1, "events": [
                {"agent": "velho", "task_id": "a1", "title": "antigo", "status": "running",
                 "updated_at": old_iso},
                {"agent": "novo", "task_id": "b2", "title": "recente", "status": "running",
                 "updated_at": fresh_iso},
            ]}, fh)
        data = self._get_events()
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["events"][0]["agent"], "novo")
        # POST com updated_at expirado não entra
        st, raw, _h = self._post_event(updated_at=old_iso)
        self.assertEqual(st, 400, raw)
        self.assertIn("expirado", json.loads(raw)["error"])

    def test_prune_respeita_ttl_configurado(self):
        now = time.time()
        iso = ps.datetime.fromtimestamp(now - 120, ps.BRT).isoformat(timespec="seconds")
        with open(ps.AGENTS_FILE, "w", encoding="utf-8") as fh:
            json.dump({"events": [{"agent": "x", "task_id": "t1", "title": "x",
                                   "status": "running", "updated_at": iso}]}, fh)
        self.assertEqual(len(ps.read_agents()), 1)
        ps.AGENTS_TTL = 60
        self.assertEqual(len(ps.read_agents()), 0)

    # ── versão (auto-refresh) ──
    def test_version_muda_ao_reportar(self):
        _page0, ver0 = ps.render_page()
        st, _raw, _h = self._post_event()
        self.assertEqual(st, 200)
        _page1, ver1 = ps.render_page()
        self.assertNotEqual(ver0, ver1)

    # ── UI ──
    def test_render_nao_mostra_secao_sem_eventos(self):
        page, _ver = ps.render_page()
        self.assertNotIn('id="agentes"', page)
        self.assertEqual(ps._render_agents([]), "")
        self.assertEqual(ps._render_agents(None), "")

    def test_render_done_colapsado_e_barra_indeterminada(self):
        self._post_event(agent="codex", task_id="a1", title="Ativo sem pct", status="running")
        self._post_event(agent="codex", task_id="a2", title="Primeiro done", status="done")
        self._post_event(agent="claude-code", task_id="a3", title="Segundo done", status="done")
        page, _ver = ps.render_page()
        self.assertIn('class="ag-bar indet"', page)
        self.assertIn('<details class="ag-done">', page)
        # ativos ficam fora do bloco colapsado; done ficam dentro
        i_active = page.find('data-task="a1"')
        i_done_open = page.find('<details class="ag-done">')
        i_done1 = page.find('data-task="a2"')
        i_done2 = page.find('data-task="a3"')
        self.assertTrue(0 < i_active < i_done_open < i_done1 < i_done2, (i_active, i_done_open, i_done1, i_done2))
        self.assertIn('data-agent="claude-code"', page)
        # status blocked/needs_input usam tons próprios
        self._post_event(agent="opencode", task_id="b1", title="Travado", status="blocked",
                         progress=10)
        page, _ver = ps.render_page()
        self.assertIn('class="fill crit" style="width:10%"', page)

    def test_upserts_concorrentes_nao_corrompem_store(self):
        results = []

        def worker(i):
            st, raw, _h = self._req(
                "POST", "/api/agents/events",
                json.dumps({"agent": "codex", "task_id": "par/%d" % i, "title": "T%d" % i,
                            "status": "running"}),
                self._auth())
            results.append(st)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(results, [200] * 8)
        data = self._get_events()
        self.assertEqual(data["count"], 8)
        self.assertEqual(len({e["task_id"] for e in data["events"]}), 8)


class ReportScriptTest(unittest.TestCase):
    """scripts/report.py + scripts/report.sh enviam evento de verdade ao painel."""

    TOKEN = "tok-report-teste"

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="report-test-")
        self.old = (ps.AGENTS_FILE, ps.AUTH_MODE, ps.PANEL_TOKEN)
        ps.AGENTS_FILE = os.path.join(self.tmp, "external_agents.json")
        ps.AUTH_MODE = "token"
        ps.PANEL_TOKEN = self.TOKEN
        self.srv = ps.ThreadingHTTPServer(("127.0.0.1", 0), ps.Handler)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        ps.AGENTS_FILE, ps.AUTH_MODE, ps.PANEL_TOKEN = self.old
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _events(self):
        return ps.read_agents()

    def test_report_py_envia_evento(self):
        cmd = [sys.executable, os.path.join(SCRIPTS_DIR, "scripts", "report.py"),
               "--url", "http://127.0.0.1:%d" % self.port, "--token", self.TOKEN,
               "--agent", "claude-code", "--task", "issue#7", "--title", "Corrige bug de demo",
               "--status", "running", "--progress", "35", "--note", "build verde",
               "--url-link", "https://example.com/issue/7"]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("HTTP 200", r.stdout)
        self.assertNotIn(self.TOKEN, r.stdout + r.stderr)
        evs = self._events()
        self.assertEqual(len(evs), 1)
        ev = evs[0]
        self.assertEqual((ev["agent"], ev["task_id"], ev["status"], ev["progress"]),
                         ("claude-code", "issue#7", "running", 35))
        self.assertEqual(ev["title"], "Corrige bug de demo")
        self.assertEqual(ev["note"], "build verde")
        self.assertEqual(ev["url"], "https://example.com/issue/7")

    def test_report_sh_usa_env(self):
        env = dict(os.environ, PANEL_URL="http://127.0.0.1:%d" % self.port,
                   PANEL_TOKEN=self.TOKEN)
        r = subprocess.run(
            [os.path.join(SCRIPTS_DIR, "scripts", "report.sh"),
             "--agent", "opencode", "--task", "T-9", "--title", "Via wrapper",
             "--status", "needs_input", "--note", "aguardando revisão"],
            capture_output=True, text=True, timeout=20, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        evs = self._events()
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["agent"], "opencode")
        self.assertEqual(evs[0]["status"], "needs_input")

    def test_report_py_token_errado_falha(self):
        cmd = [sys.executable, os.path.join(SCRIPTS_DIR, "scripts", "report.py"),
               "--url", "http://127.0.0.1:%d" % self.port, "--token", "errado",
               "--agent", "codex", "--task", "t1", "--status", "running"]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, 1)
        self.assertIn("HTTP 401", r.stderr)
        self.assertEqual(self._events(), [])


class DemoModeTest(unittest.TestCase):
    """PANEL_DEMO=1: dados sintéticos de examples/demo/ renderizam página completa sem Hermes."""

    def _save(self):
        return (ps.DEMO_MODE, ps.KANBAN_DB, ps.PAINEL_STATE, ps.AGENTS_FILE, ps.PROD_REPOS)

    def _restore(self, saved):
        (ps.DEMO_MODE, ps.KANBAN_DB, ps.PAINEL_STATE, ps.AGENTS_FILE, ps.PROD_REPOS) = saved

    def test_demo_render_completo_sem_skips(self):
        saved = self._save()
        tmp = tempfile.mkdtemp(prefix="demo-test-")
        old_env = os.environ.get("PANEL_DEMO_DIR")
        os.environ["PANEL_DEMO_DIR"] = tmp
        try:
            ps.DEMO_MODE = True
            applied = ps.apply_demo_defaults()
            self.assertEqual(sorted(applied), ["agents", "kanban", "state"])
            page, ver = ps.render_page()
            self.assertTrue(ver)
            # seções principais
            for needle in ('id="health"', 'id="quota"', 'id="ec2"', 'id="limites"',
                           'id="fila"', 'id="agentes"', 'data-slug="aurora-web"',
                           'data-slug="borboleta-api"', 'data-slug="cometa-bot"'):
                self.assertIn(needle, page)
            # nada de projeto real do host
            for leak in ("mimoney", "milife", "consigport", "marcelinosandroni"):
                self.assertNotIn(leak, page.lower())
            # render completa: card em andamento com detalhamento em passos
            self.assertIn('class="doing-row"', page)
            self.assertIn("data-steps-open", page)
            m = re.search(r'id="steps-data">(.*?)</script>', page, re.S)
            self.assertIsNotNone(m)
            steps = json.loads(m.group(1).replace("<\\/", "</"))
            self.assertTrue(steps, "steps-data vazio no demo")
            self.assertIn("t_demo0001", steps)
            self.assertTrue(all(v.get("ok") for v in steps.values()), steps)
            self.assertTrue(any(v.get("steps") for v in steps.values()))
            # build_steps funciona (o teste que pulava sem card em andamento agora roda)
            self.assertTrue(ps.build_steps("t_demo0001", time.time()).get("ok"))
            self.assertFalse(ps.build_steps("t_naoexiste", time.time()).get("ok"))
            # agentes demo renderizados (ativos + recentes colapsados)
            self.assertIn("data-agent=\"claude-code\"", page)
            self.assertIn("aria-label=\"progresso 62%\"", page)
            self.assertIn('<details class="ag-done">', page)
        finally:
            self._restore(saved)
            if old_env is None:
                os.environ.pop("PANEL_DEMO_DIR", None)
            else:
                os.environ["PANEL_DEMO_DIR"] = old_env
            shutil.rmtree(tmp, ignore_errors=True)

    def test_demo_ignora_dados_reais_e_sobe_http(self):
        """Processo real com PANEL_DEMO=1 + PANEL_AUTH=none: 200, seção de agentes e POST."""
        import socket
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        tmp = tempfile.mkdtemp(prefix="demo-http-")
        env = dict(os.environ)
        for k in ("PANEL_AUTH", "PANEL_TOKEN", "PANEL_DEMO", "PAINEL_DEMO_DIR", "PANEL_PORT",
                  "PANEL_DATA_DIR", "PAINEL_HERMES_HOME", "KANBAN_DB", "PAINEL_STATE",
                  "PAINEL_STATE_FILE", "PANEL_AGENTS_FILE"):
            env.pop(k, None)
        env.update({"PANEL_AUTH": "none", "PANEL_DEMO": "1", "PANEL_PORT": str(port),
                    "PANEL_DEMO_DIR": tmp, "PANEL_DATA_DIR": tmp})
        proc = subprocess.Popen([sys.executable, os.path.join(SCRIPTS_DIR, "painel_server.py")],
                                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            page = None
            last = None
            for _ in range(60):
                try:
                    with urllib.request.urlopen("http://127.0.0.1:%d/painel/" % port,
                                                timeout=5) as r:
                        if r.status == 200:
                            page = r.read().decode("utf-8", "replace")
                            break
                except Exception as exc:  # noqa: BLE001
                    last = exc
                    time.sleep(0.25)
            self.assertIsNotNone(page, "servidor demo não subiu: %r" % (last,))
            self.assertIn('id="agentes"', page)
            self.assertIn('data-slug="aurora-web"', page)
            self.assertIn('data-agent="claude-code"', page)
            # POST de evento de teste (auth none) e nova leitura mostra o agente novo
            req = urllib.request.Request(
                "http://127.0.0.1:%d/api/agents/events" % port,
                data=json.dumps({"agent": "test-agent", "task_id": "smoke-1",
                                 "title": "Evento de smoke", "status": "running",
                                 "progress": 15}).encode("utf-8"),
                headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=5) as r:
                self.assertEqual(r.status, 200)
                self.assertTrue(json.loads(r.read().decode())["ok"])
            with urllib.request.urlopen("http://127.0.0.1:%d/api/agents/events" % port,
                                        timeout=5) as r:
                evs = json.loads(r.read().decode())["events"]
            self.assertTrue(any(e["agent"] == "test-agent" for e in evs))
            with urllib.request.urlopen("http://127.0.0.1:%d/painel/" % port, timeout=5) as r:
                page2 = r.read().decode("utf-8", "replace")
            self.assertIn("Evento de smoke", page2)
        finally:
            proc.terminate()
            try:
                _out, err = proc.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                _out, err = proc.communicate()
            shutil.rmtree(tmp, ignore_errors=True)
        self.assertIn("modo demo", err)


if __name__ == "__main__":
    unittest.main(verbosity=2)
