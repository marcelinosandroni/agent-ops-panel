
(function () {
  'use strict';
  /* flash: some sozinho após 5s (fade suave) e sai da URL para não voltar no refresh */
  var FLASH_MS = 5000;
  (function flashAutoDismiss() {
    var list = document.querySelectorAll('.flash');
    for (var i = 0; i < list.length; i++) {
      (function (el) {
        setTimeout(function () {
          el.classList.add('out');
          setTimeout(function () { if (el.parentNode) el.parentNode.removeChild(el); }, 450);
        }, FLASH_MS);
      })(list[i]);
    }
  })();
  (function flashCleanUrl() {
    try {
      if (!window.history || !history.replaceState) return;
      var u = new URL(location.href);
      var dirty = false;
      ['flash', 'err', 'notice'].forEach(function (k) {
        if (u.searchParams.has(k)) { u.searchParams.delete(k); dirty = true; }
      });
      if (!dirty) return;
      var qs = u.searchParams.toString();
      history.replaceState(null, '', u.pathname + (qs ? '?' + qs : '') + u.hash);
    } catch (e) { /* URL opaca: ignora */ }
  })();
  var INTERVAL_MS = 15000;
  var RELOAD_FLAG = 'painel:last-reload';
  var watchEl = document.getElementById('watch');
  var wtext = document.getElementById('wtext');
  var wtime = document.getElementById('wtime');
  var wbtn = document.getElementById('wbtn');
  var verEl = document.getElementById('ver');
  var fver = document.getElementById('fver');
  function currentVersion() {
    var m = document.querySelector('meta[name="painel-version"]');
    return m ? (m.getAttribute('content') || '').trim() : '';
  }
  var VERSION = currentVersion();
  if (verEl) verEl.textContent = VERSION || '—';
  var vpEl = document.getElementById('vp');
  var lastVp = '';
  function updateVp() {
    var s = window.innerWidth + '\u00d7' + window.innerHeight;
    if (vpEl && s !== lastVp) { lastVp = s; vpEl.textContent = s; }
  }
  updateVp();
  window.addEventListener('resize', updateVp);
  if (typeof ResizeObserver !== 'undefined') {
    try { new ResizeObserver(updateVp).observe(document.documentElement); } catch (e) {}
  }
  setInterval(updateVp, 400);  // fallback p/ split-screen/zoom sem evento resize
  function fmtTime(d) {
    try { return d.toLocaleTimeString('pt-BR', { hour: '2-digit', minute: '2-digit' }); }
    catch (e) { return d.toTimeString().slice(0, 5); }
  }
  function fmtTimeFull(d) {
    try { return d.toLocaleTimeString('pt-BR', { hour: '2-digit', minute: '2-digit', second: '2-digit' }); }
    catch (e) { return d.toTimeString().slice(0, 8); }
  }
  function setState(state, text) {
    if (watchEl) watchEl.setAttribute('data-state', state);
    if (wtext) {
      wtext.textContent = text;
      wtext.hidden = !(state === 'fail' || state === 'reload');
    }
  }
  function extractVersion(html) {
    try {
      var doc = new DOMParser().parseFromString(html, 'text/html');
      var m = doc.querySelector('meta[name="painel-version"]');
      if (m && m.getAttribute('content')) return m.getAttribute('content').trim();
    } catch (e) { /* fallthrough */ }
    var re = /<meta\s+name=["']painel-version["']\s+content=["']([^"']+)["']/i;
    var r = re.exec(html);
    return r ? r[1].trim() : null;
  }
  var READ_TIMEOUT_MS = 8000;
  function loginRequired() {
    var next = encodeURIComponent(location.pathname + location.search);
    location.href = '/login?next=' + next;
  }
  function authError(msg) { var e = new Error(msg); e.auth = true; return e; }
  function readSelf() {
    var ctrl = (typeof AbortController !== 'undefined') ? new AbortController() : null;
    var timer = ctrl ? setTimeout(function () { try { ctrl.abort(); } catch (e) {} }, READ_TIMEOUT_MS) : null;
    var opts = { cache: 'no-store', headers: { 'Cache-Control': 'no-cache' } };
    if (ctrl) opts.signal = ctrl.signal;
    return fetch(location.href, opts)
      .then(function (res) {
        if (timer) clearTimeout(timer);
        if (res.status === 401) throw authError('sessão expirada');
        if (res.redirected && /\/login(\/|\?|$)/.test(res.url)) throw authError('login necessário');
        if (!res.ok) throw new Error('HTTP ' + res.status);
        return res.text();
      })
      .catch(function (err) {
        if (timer) clearTimeout(timer);
        if (err && err.auth) throw err;
        return new Promise(function (resolve, reject) {
          try {
            var xhr = new XMLHttpRequest();
            xhr.open('GET', location.href, true);
            xhr.timeout = READ_TIMEOUT_MS;
            xhr.onload = function () {
              if (xhr.status === 401) { reject(authError('sessão expirada')); return; }
              if (xhr.status === 0 || (xhr.status >= 200 && xhr.status < 300)) {
                if (/\/login(\/|\?|$)/.test(xhr.responseURL || '')) { reject(authError('login necessário')); return; }
                resolve(xhr.responseText);
              } else reject(new Error('HTTP ' + xhr.status));
            };
            xhr.onerror = function () { reject(err || new Error('falha ao ler o arquivo')); };
            xhr.ontimeout = function () { reject(new Error('timeout')); };
            xhr.send();
          } catch (e) { reject(err || e); }
        });
      });
  }
  var busy = false;
  function check() {
    if (busy) return;
    busy = true;
    setState('checking', 'verificando atualização…');
    var done = function (state, text) {
      busy = false;
      setState(state, text);
      var nowD = new Date();
      if (wtime) {
        wtime.textContent = (state === 'ok' ? '' : 'tentativa ') + fmtTime(nowD);
        wtime.title = (state === 'ok' ? 'última checagem · ' : 'tentativa · ') + fmtTimeFull(nowD);
      }
      if (wbtn) {
        wbtn.title = state === 'fail' ? 'recarregar' : 'checar agora';
        wbtn.setAttribute('aria-label', state === 'fail' ? 'recarregar' : 'checar agora');
      }
    };
    readSelf()
      .then(function (html) {
        var next = extractVersion(html);
        if (!next) throw new Error('meta painel-version ausente');
        if (VERSION && next !== VERSION) {
          if (watchEl) watchEl.setAttribute('data-state', 'reload');
          if (wtext) {
            wtext.textContent = 'nova versão ' + next + ' — recarregando…';
            wtext.hidden = false;
          }
          if (wtime) {
            wtime.textContent = fmtTime(new Date());
            wtime.title = 'última checagem · ' + fmtTimeFull(new Date());
          }
          try { localStorage.setItem(RELOAD_FLAG, new Date().toISOString()); } catch (e) {}
          busy = false;
          location.reload();
          return;
        }
        done('ok', 'atualizado · v' + (VERSION || next));
      })
      .catch(function (err) {
        if (err && err.auth) {
          busy = false;
          setState('fail', 'sessão expirada — indo para o login…');
          loginRequired();
          return;
        }
        done('fail', 'sem verificação automática (' + (err && err.message ? err.message : 'erro') + ')');
      });
  }
  if (wbtn) {
    wbtn.addEventListener('click', function () {
      if (watchEl && watchEl.getAttribute('data-state') === 'fail') { location.reload(); }
      else { check(); }
    });
  }
  document.addEventListener('visibilitychange', function () { if (!document.hidden) check(); });
  setTimeout(check, 400);
  /* copiar ID (badge R-x / t_xxx) ao clicar: clipboard + fallback execCommand */
  function fallbackCopy(text) {
    var ta = document.createElement('textarea');
    ta.value = text;
    ta.setAttribute('readonly', '');
    ta.style.position = 'fixed';
    ta.style.top = '-1000px';
    ta.style.opacity = '0';
    document.body.appendChild(ta);
    var sel = document.getSelection();
    var prev = sel && sel.rangeCount > 0 ? sel.getRangeAt(0) : null;
    ta.select();
    ta.setSelectionRange(0, text.length);
    var ok = false;
    try { ok = document.execCommand('copy'); } catch (e) { ok = false; }
    document.body.removeChild(ta);
    if (prev && sel) { try { sel.removeAllRanges(); sel.addRange(prev); } catch (e) {} }
    return ok;
  }
  function copyFeedback(el, text) {
    if (!el || el.getAttribute('data-copying') === '1') return;
    el.setAttribute('data-copying', '1');
    var old = el.textContent;
    el.textContent = 'copiado ✓';
    el.classList.add('copied');
    setTimeout(function () {
      el.textContent = old;
      el.classList.remove('copied');
      el.removeAttribute('data-copying');
    }, 1500);
  }
  function copyId(el) {
    var text = el.getAttribute('data-copy') || '';
    if (!text) return;
    var done = function (ok) { if (ok !== false) copyFeedback(el, text); };
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text)
        .then(function () { done(true); })
        .catch(function () { done(fallbackCopy(text)); });
    } else {
      done(fallbackCopy(text));
    }
  }
  document.addEventListener('click', function (ev) {
    var el = ev.target && ev.target.closest ? ev.target.closest('[data-copy]') : null;
    if (!el) return;
    ev.preventDefault();
    copyId(el);
  });
  document.addEventListener('keydown', function (ev) {
    if (ev.key !== 'Enter' && ev.key !== ' ') return;
    var el = ev.target && ev.target.closest ? ev.target.closest('[data-copy]') : null;
    if (!el) return;
    ev.preventDefault();
    copyId(el);
  });

  /* Refinar: abre/fecha a caixa de texto inline de cada item aguardando */
  function refineBox(rid) {
    var boxes = document.querySelectorAll('.refine-box');
    for (var i = 0; i < boxes.length; i++) {
      if (boxes[i].getAttribute('data-refine-for') === rid) return boxes[i];
    }
    return null;
  }
  document.addEventListener('click', function (ev) {
    var t = ev.target && ev.target.closest ? ev.target.closest('[data-refine-toggle]') : null;
    if (t) {
      ev.preventDefault();
      var rid = t.getAttribute('data-refine-toggle') || '';
      var box = refineBox(rid);
      if (!box) return;
      if (box.hasAttribute('hidden')) {
        box.removeAttribute('hidden');
        t.setAttribute('aria-expanded', 'true');
        var ta = box.querySelector('textarea');
        if (ta) ta.focus();
      } else {
        box.setAttribute('hidden', '');
        t.setAttribute('aria-expanded', 'false');
      }
      return;
    }
    var c = ev.target && ev.target.closest ? ev.target.closest('[data-refine-cancel]') : null;
    if (c) {
      ev.preventDefault();
      var rid2 = c.getAttribute('data-refine-cancel') || '';
      var box2 = refineBox(rid2);
      if (box2) {
        box2.setAttribute('hidden', '');
        var ta2 = box2.querySelector('textarea');
        if (ta2) ta2.value = '';
      }
      var tog = document.querySelector('[data-refine-toggle="' + rid2 + '"]');
      if (tog) tog.setAttribute('aria-expanded', 'false');
    }
  });

  /* Modal de aprovação: abre com o changelog, Esc/backdrop fecham, foco vai pro modal */
  var lastFocus = null;
  function openModals() {
    return document.querySelectorAll('[data-modal]:not([hidden])');
  }
  function openModal(id) {
    var m = document.getElementById(id);
    if (!m) return;
    lastFocus = document.activeElement;
    m.removeAttribute('hidden');
    document.documentElement.classList.add('modal-open');
    var f = m.querySelector('.modal') || m;
    try { f.focus(); } catch (e) {}
  }
  function closeModal(m) {
    if (!m) return;
    m.setAttribute('hidden', '');
    if (!openModals().length) document.documentElement.classList.remove('modal-open');
    if (lastFocus && lastFocus.focus) { try { lastFocus.focus(); } catch (e) {} }
    lastFocus = null;
  }
  document.addEventListener('click', function (ev) {
    var t = ev.target && ev.target.closest ? ev.target.closest('[data-modal-open]') : null;
    if (t) {
      ev.preventDefault();
      openModal(t.getAttribute('data-modal-open') || '');
      return;
    }
    var c = ev.target && ev.target.closest ? ev.target.closest('[data-modal-close]') : null;
    if (c) {
      ev.preventDefault();
      closeModal(c.closest('[data-modal]'));
      return;
    }
    if (ev.target && ev.target.hasAttribute && ev.target.hasAttribute('data-modal')) {
      closeModal(ev.target);
    }
  });
  document.addEventListener('keydown', function (ev) {
    var open = openModals();
    if (!open.length) return;
    var m = open[open.length - 1];
    if (ev.key === 'Escape' || ev.key === 'Esc') {
      ev.preventDefault();
      closeModal(m);
      return;
    }
    if (ev.key === 'Tab') {
      var nodes = m.querySelectorAll('button, [href], input, select, textarea, [tabindex]:not([tabindex="-1"])');
      var list = [];
      for (var i = 0; i < nodes.length; i++) { if (!nodes[i].disabled) list.push(nodes[i]); }
      if (!list.length) return;
      var first = list[0], last = list[list.length - 1];
      if (ev.shiftKey && (document.activeElement === first || document.activeElement === m)) {
        ev.preventDefault(); last.focus();
      } else if (!ev.shiftKey && document.activeElement === last) {
        ev.preventDefault(); first.focus();
      }
    }
  });

  /* barras de progresso: andam sozinhas entre os reloads (tempo real da run; sem inventar %) */
  function fmtDur(s) {
    s = Math.max(0, Math.round(s));
    if (s < 60) return s + 's';
    var m = Math.floor(s / 60);
    if (m < 60) return m + 'm';
    var h = Math.floor(m / 60); m = m % 60;
    if (h < 24) return h + 'h ' + (m < 10 ? '0' : '') + m + 'm';
    var d = Math.floor(h / 24); h = h % 24;
    return d + 'd ' + h + 'h';
  }
  function tickProgress() {
    var nowS = Date.now() / 1000;
    var rows = document.querySelectorAll('.doing-row[data-run-start]');
    for (var i = 0; i < rows.length; i++) {
      var el = rows[i];
      var start = parseFloat(el.getAttribute('data-run-start') || '0');
      if (!start) continue;
      var ages = el.querySelectorAll('.dage[data-age-start]');
      for (var k = 0; k < ages.length; k++) {
        var a = ages[k];
        var as0 = parseFloat(a.getAttribute('data-age-start') || '0');
        if (!as0) continue;
        a.textContent = (a.getAttribute('data-age-prefix') || '') + 'há ' + fmtDur(nowS - as0);
      }
      var max = parseFloat(el.getAttribute('data-run-max') || '0');
      if (!max || el.getAttribute('data-run-pct')) continue;
      var elS = Math.max(0, nowS - start);
      var pct = Math.max(0, Math.min(100, Math.round(100 * elS / max)));
      var tone = pct > 85 ? 'crit' : (pct >= 60 ? 'warn' : 'ok');
      var fill = el.querySelector('.pfill');
      if (fill) { fill.style.width = pct + '%'; fill.className = 'pfill ' + tone; }
      var pv = el.querySelector('.ppct');
      if (pv) { pv.textContent = pct + '%'; pv.className = 'ppct ' + tone + ' mono'; }
      var bar = el.querySelector('.pbar');
      if (bar) bar.setAttribute('aria-valuenow', pct);
      var eta = el.querySelector('.peta');
      if (eta) {
        var rem = Math.round(max - elS);
        eta.textContent = rem > 0 ? ('~' + fmtDur(rem) + ' restante') : ('estourou há ' + fmtDur(-rem));
        eta.className = 'peta mono' + (rem > 0 ? '' : ' over');
      }
    }
  }
  setInterval(tickProgress, 1000);

  setInterval(check, INTERVAL_MS);

  /* ─────────── seções colapsáveis (estado lembrado em localStorage) ─────────── */
  var SEC_KEY = 'painel:sec:v3';
  function secGet() { try { return JSON.parse(localStorage.getItem(SEC_KEY) || '{}') || {}; } catch (e) { return {}; } }
  function secPut(o) { try { localStorage.setItem(SEC_KEY, JSON.stringify(o)); } catch (e) {} }
  function applySection(sec, collapsed) {
    var el = document.querySelector('[data-sec="' + sec + '"]');
    if (!el) return;
    if (collapsed) el.classList.add('sec-collapsed'); else el.classList.remove('sec-collapsed');
    var b = el.querySelector('[data-sec-toggle="' + sec + '"]');
    if (b) b.setAttribute('aria-expanded', collapsed ? 'false' : 'true');
  }
  (function initSections() {
    var st = secGet();
    for (var k in st) {
      if (Object.prototype.hasOwnProperty.call(st, k)) applySection(k, !!st[k]);
    }
  })();
  document.addEventListener('click', function (ev) {
    var b = ev.target && ev.target.closest ? ev.target.closest('[data-sec-toggle]') : null;
    if (!b) return;
    ev.preventDefault();
    var sec = b.getAttribute('data-sec-toggle') || '';
    var el = document.querySelector('[data-sec="' + sec + '"]');
    if (!el) return;
    var col = !el.classList.contains('sec-collapsed');
    applySection(sec, col);
    var st = secGet();
    if (col) st[sec] = 1; else delete st[sec];
    secPut(st);
  });

  /* ─────────── detalhamento em passos (clique em item em andamento) ─────────── */
  var STEPS = {};
  try {
    var sdEl = document.getElementById('steps-data');
    if (sdEl) STEPS = JSON.parse(sdEl.textContent || '{}') || {};
  } catch (e) { STEPS = {}; }
  var stepsLayer = document.getElementById('steps-layer');
  var stepsDrawer = document.getElementById('steps-drawer');
  var stepsTitle = document.getElementById('steps-title');
  var stepsMeta = document.getElementById('steps-meta');
  var stepsBody = document.getElementById('steps-body');
  var stepsFoot = document.getElementById('steps-foot');
  var stepsOpenId = null, stepsShowAll = false, stepsFocusPrev = null;
  var STEP_ICONS = {start: '◦', created: '·', tool: '▶', think: '✎', comment: '💬',
    note: '📝', user: '👤', final: '▪', gap: '⋯', blocked: '⛔',
    unblocked: '↺', timed_out: '⏱', crashed: '✕'};
  function escHtml(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c];
    });
  }
  function stepIcon(k) { return STEP_ICONS[k] || '·'; }
  function fmtDurFine(s) {
    s = Math.max(0, Math.round(s));
    if (s < 60) return s + 's';
    var m = Math.floor(s / 60), r = s % 60;
    if (m < 60) return m + 'm' + (r < 10 ? '0' : '') + r + 's';
    var h = Math.floor(m / 60); m = m % 60;
    return h + 'h' + (m < 10 ? '0' : '') + m + 'm';
  }
  function clockOf(epoch) {
    try { return new Date((epoch || 0) * 1000).toLocaleTimeString('pt-BR', {hour: '2-digit', minute: '2-digit'}); }
    catch (e) { return '—'; }
  }
  function drawSteps(p) {
    if (!stepsBody) return;
    p = p || {};
    if (!p.ok) {
      if (stepsTitle) stepsTitle.textContent = p.id || 'detalhamento';
      if (stepsMeta) stepsMeta.innerHTML = '';
      if (stepsFoot) stepsFoot.textContent = '';
      stepsBody.innerHTML = '<p class="steps-empty">' + escHtml(p.error || 'sem dados deste item ainda') + '</p>';
      return;
    }
    var totalTxt = p.total_txt || fmtDurFine(p.total_s || 0);
    if (stepsTitle) stepsTitle.textContent = p.title || p.id || '—';
    var meta = ['<span>id <b>' + escHtml(p.id || '') + '</b></span>'];
    if (p.status) meta.push('<span>status <b>' + escHtml(p.status) + '</b></span>');
    if (p.profile) meta.push('<span>perfil <b>' + escHtml(p.profile) + '</b></span>');
    meta.push('<span>início <b>' + escHtml(p.started_clock || '—') + '</b></span>');
    meta.push('<span>total <b>' + escHtml(totalTxt) + '</b></span>');
    if (p.source) meta.push('<span>fonte <b>' + escHtml(p.source) + '</b></span>');
    if (stepsMeta) stepsMeta.innerHTML = meta.join('');
    var steps = p.steps || [];
    var curEpoch = p.current ? Math.round((p.now || 0) - (p.current.dur_s || 0)) : 0;
    var h = '';
    h += '<div class="step-total"><span>total</span><b>' + escHtml(totalTxt) + '</b>' +
         '<span>desde ' + escHtml(p.started_clock || '—') + '</span>' +
         (steps.length ? '<span>· ' + steps.length + ' passos' + (p.more ? ' (+' + p.more + ' ocultos)' : '') + '</span>' : '') + '</div>';
    if (p.current) {
      h += '<div class="step-now"><span class="now-lab">⏳ agora</span>' +
           '<span class="now-label">' + escHtml(p.current.label || '') + '</span>' +
           '<b data-step-cur-at="' + curEpoch + '">' + escHtml(fmtDurFine(p.current.dur_s || 0)) + '</b></div>';
    }
    if (!steps.length) {
      h += '<p class="steps-empty">Sem trilha de passos registrada ainda — mostrando os marcos disponíveis.</p>';
      h += '<div class="steps-fallback">' +
           '<span>início <b>' + escHtml(p.started_clock || '—') + '</b></span>' +
           '<span>último heartbeat <b>' + (p.heartbeat_age_s != null ? 'há ' + fmtDurFine(p.heartbeat_age_s) : '—') + '</b></span>' +
           '<span>agora <b>' + escHtml(clockOf(p.now)) + '</b></span>';
      if (p.last_comment) {
        h += '<span>último comentário <b>' + escHtml(p.last_comment.clock || '') + '</b> · há ' +
             fmtDurFine(p.last_comment.age_s || 0) + ' — ' + escHtml(p.last_comment.author || '') + ': ' + escHtml(p.last_comment.body || '') + '</span>';
      }
      h += '</div>';
    } else {
      h += '<div class="steps-sub">passos</div><ol class="steps-list">';
      for (var i = 0; i < steps.length; i++) {
        var st = steps[i];
        var cls = 'step kind-' + (st.kind || 'x') + (st.current ? ' current' : '');
        h += '<li class="' + cls + '">' +
             '<span class="step-clock mono">' + escHtml(st.clock || '—') + '</span>' +
             '<span class="step-ic" aria-hidden="true">' + stepIcon(st.kind) + '</span>' +
             '<span class="step-main"><span class="step-label">' + escHtml(st.label || '') + '</span>' +
             (st.sub ? '<span class="step-sub mono">' + escHtml(st.sub) + '</span>' : '') + '</span>' +
             '<span class="step-dur mono"' + (st.current ? ' data-step-cur-at="' + curEpoch + '"' : '') + '>' +
             escHtml(st.dur_txt || '') + '</span></li>';
      }
      h += '</ol>';
      if (p.fallback) {
        h += '<p class="steps-empty">Sem mensagens da sessão do worker — linha do tempo montada a partir dos eventos e comentários do card.</p>';
      }
      var all = p.all || [];
      if (all.length > steps.length || p.more) {
        h += '<button type="button" class="steps-allbtn" data-steps-all>' +
             (stepsShowAll ? 'ocultar ações' : 'ver tudo (' + all.length + ' ações)') + '</button>';
      }
      if (stepsShowAll && all.length) {
        h += '<ol class="steps-all" aria-label="todas as ações">';
        for (var j = 0; j < all.length; j++) {
          var a = all[j];
          h += '<li><span class="mono">' + escHtml(a.clock || '—') + '</span>' +
               '<span aria-hidden="true">' + stepIcon(a.kind) + '</span>' +
               '<span class="sal-l">' + escHtml(a.label || '') +
               (a.sub && a.kind !== 'tool' ? ' <span class="mono">· ' + escHtml(a.sub) + '</span>' : '') + '</span>' +
               '<span class="mono">' + escHtml(a.dur_txt || '') + '</span></li>';
        }
        h += '</ol>';
      }
    }
    stepsBody.innerHTML = h;
    if (stepsFoot) {
      var f = [];
      if (p.heartbeat_age_s != null) f.push('<span>último heartbeat há ' + fmtDurFine(p.heartbeat_age_s) + '</span>');
      if (p.last_comment) {
        f.push('<span>último comentário ' + escHtml(p.last_comment.clock || '') + ' · há ' +
               fmtDurFine(p.last_comment.age_s || 0) + ' — ' + escHtml(p.last_comment.author || '') + ': ' +
               escHtml(p.last_comment.body || '') + '</span>');
      }
      f.push('<span>atualiza a cada refresh (15s)</span>');
      stepsFoot.innerHTML = f.join('');
    }
  }
  function openSteps(id) {
    if (!id || !stepsLayer) return;
    stepsOpenId = id;
    stepsShowAll = false;
    stepsFocusPrev = document.activeElement;
    try { sessionStorage.setItem('painel:steps-open', id); } catch (e) {}
    stepsLayer.removeAttribute('hidden');
    document.documentElement.classList.add('modal-open');
    drawSteps(STEPS[id] || {ok: false, id: id, error: 'sem dados deste item ainda'});
    if (stepsDrawer) { try { stepsDrawer.focus(); } catch (e) {} }
    try {
      var sp = location.pathname;
      var sb = sp.charAt(sp.length - 1) === '/' ? sp : sp + '/';
      fetch(sb + 'steps?id=' + encodeURIComponent(id), {cache: 'no-store', headers: {'Accept': 'application/json'}})
        .then(function (r) { if (!r.ok) throw new Error('HTTP ' + r.status); return r.json(); })
        .then(function (p) { if (p && p.ok && stepsOpenId === id) { STEPS[id] = p; drawSteps(p); } })
        .catch(function () { /* mantem o embutido */ });
    } catch (e) { /* offline: mantem o embutido */ }
  }
  function closeSteps() {
    if (!stepsLayer) return;
    stepsLayer.setAttribute('hidden', '');
    stepsOpenId = null;
    try { sessionStorage.removeItem('painel:steps-open'); } catch (e) {}
    if (!document.querySelector('[data-modal]:not([hidden])')) document.documentElement.classList.remove('modal-open');
    if (stepsFocusPrev && stepsFocusPrev.focus) { try { stepsFocusPrev.focus(); } catch (e) {} }
    stepsFocusPrev = null;
  }
  document.addEventListener('click', function (ev) {
    var t = ev.target && ev.target.closest ? ev.target.closest('[data-steps-open]') : null;
    if (t) {
      if (ev.target.closest('a, button, input, textarea, select')) return;
      var id = t.getAttribute('data-id') || '';
      if (id) { ev.preventDefault(); openSteps(id); }
      return;
    }
    var c = ev.target && ev.target.closest ? ev.target.closest('[data-steps-close]') : null;
    if (c) { ev.preventDefault(); closeSteps(); return; }
    var all = ev.target && ev.target.closest ? ev.target.closest('[data-steps-all]') : null;
    if (all) {
      ev.preventDefault();
      stepsShowAll = !stepsShowAll;
      if (stepsOpenId && STEPS[stepsOpenId]) drawSteps(STEPS[stepsOpenId]);
    }
  });
  function tickSteps() {
    if (!stepsOpenId) return;
    var els = document.querySelectorAll('#steps-body [data-step-cur-at]');
    var nowS = Date.now() / 1000;
    for (var i = 0; i < els.length; i++) {
      var at = parseFloat(els[i].getAttribute('data-step-cur-at') || '0');
      if (!at) continue;
      els[i].textContent = fmtDurFine(Math.max(0, nowS - at));
    }
  }
  setInterval(tickSteps, 1000);

  /* ─────────── teclado: j/k navegam, Enter abre, Esc fecha, ? atalhos ─────────── */
  function anyOverlayOpen() {
    return !!(document.querySelector('[data-modal]:not([hidden])') || (stepsLayer && !stepsLayer.hasAttribute('hidden')));
  }
  function focusNavItem(el) {
    if (!el) return;
    if (!el.hasAttribute('tabindex')) el.setAttribute('tabindex', '-1');
    try { el.focus(); } catch (e) {}
    if (el.scrollIntoView) { try { el.scrollIntoView({block: 'nearest'}); } catch (e) {} }
  }
  function navItems() {
    return document.querySelectorAll('.doing-row[data-id], .att-item[data-id]');
  }
  document.addEventListener('keydown', function (ev) {
    var key = ev.key;
    if (stepsOpenId) {
      if (key === 'Escape' || key === 'Esc') { ev.preventDefault(); closeSteps(); return; }
      if (key === 'Tab' && stepsDrawer) {
        var nodes = stepsDrawer.querySelectorAll('button, [href], input, textarea, [tabindex]:not([tabindex="-1"])');
        var list = [];
        for (var i = 0; i < nodes.length; i++) {
          if (!nodes[i].disabled && nodes[i].offsetParent !== null) list.push(nodes[i]);
        }
        if (!list.length) { ev.preventDefault(); return; }
        var first = list[0], last = list[list.length - 1];
        if (ev.shiftKey && (document.activeElement === first || document.activeElement === stepsDrawer || !stepsDrawer.contains(document.activeElement))) {
          ev.preventDefault(); try { last.focus(); } catch (e) {}
        } else if (!ev.shiftKey && (document.activeElement === last || document.activeElement === stepsDrawer || !stepsDrawer.contains(document.activeElement))) {
          ev.preventDefault(); try { first.focus(); } catch (e) {}
        }
        return;
      }
    }
    var tg = ev.target || {};
    var tag = (tg.tagName || '').toLowerCase();
    if (tag === 'input' || tag === 'textarea' || tag === 'select' || tg.isContentEditable) return;
    if (ev.ctrlKey || ev.metaKey || ev.altKey) return;
    if (anyOverlayOpen()) return;
    if (key === '?') {
      ev.preventDefault();
      openModal('keys-modal');
      return;
    }
    if (key === 'j' || key === 'k') {
      var items = navItems();
      if (!items.length) return;
      ev.preventDefault();
      var idx = -1;
      for (var n = 0; n < items.length; n++) { if (items[n] === document.activeElement) { idx = n; break; } }
      var nxt = (idx === -1) ? (key === 'j' ? 0 : items.length - 1) : (idx + (key === 'j' ? 1 : -1));
      if (nxt < 0) nxt = items.length - 1;
      if (nxt >= items.length) nxt = 0;
      focusNavItem(items[nxt]);
      return;
    }
    if (key === 'Enter' || key === ' ') {
      if (!tg.closest) return;
      if (tg.closest('button, a, input, textarea, select')) return;
      var act = tg.closest('[data-steps-open]');
      if (act) {
        ev.preventDefault();
        var sid = act.getAttribute('data-id') || '';
        if (sid) openSteps(sid);
        return;
      }
      if (key === 'Enter') {
        var item = tg.closest('.att-item');
        if (item) {
          var btn = item.querySelector('[data-modal-open], [data-refine-toggle], button, a');
          if (btn) { ev.preventDefault(); btn.click(); }
        }
      }
    }
  });
  /* reabre o detalhamento após reload automático (mesmo item, dados novos) */
  (function reopenSteps() {
    try {
      var sid = sessionStorage.getItem('painel:steps-open');
      if (sid && STEPS[sid]) setTimeout(function () { if (!stepsOpenId) openSteps(sid); }, 350);
    } catch (e) {}
  })();
})();
