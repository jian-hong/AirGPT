/* Build tab identify, amend, confirm. Lane owns this file. */
(function () {
  'use strict';

  function pageFn(name, arg) {
    var fn = window['ragOps' + name];
    if (typeof fn !== 'function') return false;
    if (arg === 'true') fn(true);
    else if (arg === 'false') fn(false);
    else fn();
    return true;
  }

  function paint(j) {
    if (typeof ragOpsPaint === 'function') ragOpsPaint(j);
    else {
      var el = document.getElementById('ragOpsOut');
      if (el) el.textContent = String((j && (j.error || j.prompt || j.status)) || '');
    }
  }

  function post(path, body) {
    var send = (typeof api === 'function') ? api : function (p, o) { return fetch(p, o); };
    return send(path, {method: 'POST', body: JSON.stringify(body)}).then(function (r) {
      return r.json();
    }).then(paint).catch(function () { paint({error: 'Ops request failed.'}); });
  }

  /* Used only when the page function is missing. The Build card already defines
     ragOpsIdentify, ragOpsPropose, ragOpsConfirmIdentity, and ragOpsConfirmAmend. */
  function fallback(name, arg) {
    var token = '';
    try { token = (ragState && ragState.opsToken) || ''; } catch (e) { token = ''; }
    var yes = arg !== 'false';
    if (name === 'Identify') {
      var path = (document.getElementById('ragOpsPath') || {}).value || '';
      var ask = (document.getElementById('ragOpsAsk') || {}).value || '';
      return post('/api/rag/ops/identify', {path: path, ask: ask});
    }
    if (name === 'ConfirmIdentity') return post('/api/rag/ops/confirm-identity', {token: token, yes: yes});
    if (name === 'Propose') {
      var pct = Number((document.getElementById('ragOpsPct') || {}).value || 8);
      return post('/api/rag/ops/propose-amend', {token: token, increment_pct: pct});
    }
    if (name === 'ConfirmAmend') return post('/api/rag/ops/confirm-amend', {token: token, yes: yes});
    if (name === 'Continue') {
      var nextAsk = (document.getElementById('ragOpsAsk') || {}).value || '';
      return post('/api/rag/ops/continue', {token: token, next_row: yes, ask: yes ? '' : nextAsk});
    }
    if (name === 'Chain') return post('/api/rag/ops/chain', {token: token});
  }

  function bindOps(card) {
    var buttons = card.querySelectorAll('button');
    for (var i = 0; i < buttons.length; i++) {
      var btn = buttons[i];
      if (btn.dataset.airOps === '1') continue;
      var oc = btn.getAttribute('onclick') || '';
      var m = /ragOps([A-Za-z]+)\(([^)]*)\)/.exec(oc);
      if (!m) continue;
      btn.dataset.airOps = '1';
      btn.removeAttribute('onclick');
      (function (node, name, arg) {
        node.addEventListener('click', function (ev) {
          ev.preventDefault();
          if (!pageFn(name, arg)) fallback(name, arg);
        });
      })(btn, m[1], (m[2] || '').trim());
    }
  }

  function cardTitle(n) {
    var h = n.querySelector('.hint');
    return h ? String(h.textContent || '').replace(/\s+/g, ' ').trim() : '';
  }

  function findDms(layout, excel) {
    var kids = layout.children;
    for (var i = 0; i < kids.length; i++) {
      var n = kids[i];
      if (!n || n === excel || n.id === 'ragInsightsCard') continue;
      var id = (n.id || '') + ' ' + (n.getAttribute('data-build-pack') || '');
      if (/dms/i.test(id)) return n;
      if (/^dms\b/i.test(cardTitle(n))) return n;
    }
    return null;
  }

  /* Excel Copilot, then a DMS block when one is already on the tab, then the rest.
     This does not create either pack. */
  function orderBuild(layout) {
    var excel = document.getElementById('ragXlsxOrchCard');
    if (excel && excel.parentNode !== layout) excel = null;
    var dms = findDms(layout, excel);
    var want = [];
    if (excel) want.push(excel);
    if (dms && dms.parentNode === layout) want.push(dms);
    var spot = layout.firstChild;
    for (var i = 0; i < want.length; i++) {
      var n = want[i];
      if (n === spot) { spot = n.nextSibling; continue; }
      layout.insertBefore(n, spot);
    }
  }

  function scan() {
    var layout = document.querySelector('.rag-build-layout');
    if (!layout) return;
    orderBuild(layout);
    var card = document.getElementById('ragOpsCard');
    if (card) bindOps(card);
  }

  function boot() {
    var root = document.getElementById('chat') || document.body;
    var pending = false;
    function tick() {
      pending = false;
      scan();
    }
    tick();
    if (!window.MutationObserver) return;
    var schedule = window.requestAnimationFrame || function (fn) { return setTimeout(fn, 16); };
    new MutationObserver(function () {
      if (pending) return;
      pending = true;
      schedule(tick);
    }).observe(root, {childList: true, subtree: true});
  }

  if (window.AirUI && AirUI.addBoot) AirUI.addBoot(boot);
})();
