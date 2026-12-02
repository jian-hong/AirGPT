/* Insights sheet and effort matrix. Lane owns this file. */
(function () {
  'use strict';

  /* renderMd in index.html treats $5 and $10 as one maths span. ragSafeMoney
     already turns a currency $ into an entity and leaves $2x+1$ alone. Run that
     before render. If ragSafeMoney is missing, the same guard lives here. */
  function guardMoney(md) {
    if (typeof ragSafeMoney === 'function') return ragSafeMoney(md);
    return String(md || '').split(/(```[\s\S]*?```|`[^`\n]*`)/g).map(function (seg, i) {
      return i % 2 ? seg : seg.replace(/\$(?=\d[\d,]*(?:\.\d+)?(?![\d\w^_{}\\+*\/=$]))/g, '&#36;');
    }).join('');
  }
  if (typeof renderMd === 'function' && !renderMd._airMoney) {
    var prevRender = renderMd;
    var wrapped = function (md) { return prevRender(guardMoney(md)); };
    wrapped._airMoney = true;
    window.renderMd = wrapped;
  }

  /* Same three integers as rag/retrieve.py max_hops. The parking test checks them.
     basic 0, high 1, max 2. No score. */
  var EFFORT_ROWS = [
    {depth: 'basic', bridge_hops: 0},
    {depth: 'high', bridge_hops: 1},
    {depth: 'max', bridge_hops: 2}
  ];

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"]/g, function (c) {
      return {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[c];
    });
  }

  function effortHtml() {
    var body = EFFORT_ROWS.map(function (r) {
      return '<tr><td>' + esc(r.depth) + '</td><td>' + esc(String(r.bridge_hops)) + '</td></tr>';
    }).join('');
    return '<table class="rag-effort"><thead><tr><th>Depth</th><th>Bridge hops</th></tr></thead><tbody>'
      + body + '</tbody></table>';
  }

  function paintInsights(j) {
    var el = document.getElementById('ragInsightsOut');
    if (!el) return;
    j = j || {};
    if (j.ok === false || (j.error && !j.exports)) {
      el.textContent = String(j.error || 'Insights export failed.');
      return;
    }
    var ex = j.exports || {};
    var link = ex.xlsx_latest || ex.xlsx || ex.csv_latest || ex.csv || ex.sql || '';
    if (!link) {
      el.textContent = String(j.error || 'Export finished with no file link.');
      return;
    }
    el.textContent = '';
    el.appendChild(document.createTextNode('Insights sheet: '));
    var http = /^https?:\/\//i.test(link);
    var node = document.createElement(http ? 'a' : 'span');
    node.className = 'rag-insights-link';
    node.textContent = link;
    if (http) {
      node.href = link;
      node.target = '_blank';
      node.rel = 'noopener noreferrer';
    }
    el.appendChild(node);
  }

  function exportInsights() {
    var out = document.getElementById('ragInsightsOut');
    var btn = document.getElementById('ragInsightsBtn');
    var sid = 0;
    try { sid = Number(ragState && ragState.spaceId) || 0; } catch (e) { sid = 0; }
    if (!sid) {
      if (out) out.textContent = 'Open a knowledge space first.';
      return;
    }
    if (btn) btn.disabled = true;
    if (out) out.textContent = 'Exporting the insights sheet...';
    var send = (typeof api === 'function') ? api : function (p, o) { return fetch(p, o); };
    send('/api/rag/insights-export', {
      method: 'POST',
      body: JSON.stringify({
        space_id: sid,
        ask: 'Top 5 selling SKUs by revenue',
        n: 5,
        file_type: 'xlsx',
        graph_type: 'bar'
      })
    }).then(function (r) {
      return r.json().then(function (body) { return body; }, function () {
        return {ok: false, error: 'Insights export failed.'};
      });
    }).then(paintInsights).catch(function () {
      if (out) out.textContent = 'Insights export failed.';
    }).then(function () {
      if (btn) btn.disabled = false;
    });
  }

  function mount(layout) {
    if (!layout || document.getElementById('ragInsightsCard')) return;
    var card = document.createElement('div');
    card.className = 'rag-neon-card';
    card.id = 'ragInsightsCard';
    card.innerHTML = ''
      + '<div class="hint" style="margin:0 0 6px;letter-spacing:.06em;text-transform:uppercase;font-size:10px;opacity:.8">Insights</div>'
      + '<p class="hint" style="margin:0 0 8px;line-height:1.45">Export the insights sheet for this space. The line under the button is the file link the server returns, or the error text.</p>'
      + '<div class="btn-row" style="margin:0 0 8px"><button type="button" class="btn primary" id="ragInsightsBtn">Export insights sheet</button></div>'
      + '<div id="ragInsightsOut" class="hint rag-insights-link" style="line-height:1.45;overflow-wrap:anywhere"></div>'
      + '<p class="hint" style="margin:12px 0 6px;line-height:1.45">Effort by depth. Bridge hops are the extra searches retrieve runs. No score.</p>'
      + effortHtml();
    layout.appendChild(card);
    var btn = card.querySelector('#ragInsightsBtn');
    if (btn) btn.addEventListener('click', exportInsights);
  }

  function boot() {
    var root = document.getElementById('chat') || document.body;
    var pending = false;
    function tick() {
      pending = false;
      var layout = document.querySelector('.rag-build-layout');
      if (layout) mount(layout);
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
