/* Chart proposal. Shows the bar proposal and sends confirm. Draws nothing before that. */
(function () {
  'use strict';

  function esc(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }

  function panel() {
    var el = document.getElementById('chartIntentPanel');
    if (el) return el;
    el = document.createElement('section');
    el.id = 'chartIntentPanel';
    el.className = 'chart-intent';
    el.hidden = true;
    el.innerHTML = '<h3>Chart</h3><div class="chart-intent-body"></div><div class="chart-intent-acts"></div>';
    (document.getElementById('side') || document.body).appendChild(el);
    return el;
  }

  function post(question, columns, confirm) {
    var body = JSON.stringify({question: question, columns: columns || [], confirm: !!confirm});
    if (typeof api === 'function') {
      return api('/api/parking/chart', {method: 'POST', body: body}).then(function (r) { return r.json(); });
    }
    return fetch('/api/parking/chart', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: body
    }).then(function (r) { return r.json(); });
  }

  function show(data, question, columns) {
    var root = panel();
    var body = root.querySelector('.chart-intent-body');
    var acts = root.querySelector('.chart-intent-acts');
    root.hidden = false;
    if (!data || data.ok === false) {
      body.textContent = (data && data.error) || 'No chart proposal.';
      acts.textContent = '';
      return;
    }
    if (data.draw) {
      body.textContent = 'Bar chart of ' + (data.draw.columns || []).join(', ') + '.';
      acts.textContent = '';
      return;
    }
    if (!data.chart) {
      body.textContent = 'Nothing drawn.';
      acts.textContent = '';
      return;
    }
    var cols = (data.columns || []).join(', ') || '(no column named)';
    body.innerHTML = '<p>' + esc(data.chart) + ' chart. Columns: ' + esc(cols) + '.</p>'
      + (data.reason ? '<p>' + esc(data.reason) + '</p>' : '')
      + '<p>Nothing drawn until you confirm.</p>';
    acts.innerHTML = '';
    var btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'btn';
    btn.textContent = 'Confirm chart';
    btn.onclick = function () {
      post(question, columns, true).then(function (next) { show(next, question, columns); });
    };
    acts.appendChild(btn);
  }

  function propose(question, columns) {
    var q = String(question || '').trim();
    var cols = Array.isArray(columns) ? columns : [];
    return post(q, cols, false).then(function (data) {
      show(data, q, cols);
      return data;
    });
  }

  function boot() {
    var existing = document.getElementById('chartIntentBtn');
    if (window.AirUI && AirUI.shareAcl && AirUI.shareAcl()) {
      if (existing) existing.remove();
      return;
    }
    if (!existing && document.getElementById('input')) {
      var btn = document.createElement('button');
      btn.type = 'button';
      btn.id = 'chartIntentBtn';
      btn.className = 'btn';
      btn.textContent = 'Chart';
      btn.title = 'Propose a chart for this question. Nothing is drawn until you confirm.';
      btn.onclick = function () {
        var input = document.getElementById('input');
        propose(input ? input.value : '', []);
      };
      var side = document.getElementById('side') || document.body;
      side.appendChild(btn);
    }
  }

  window.ChartIntent = {propose: propose, boot: boot};
  if (window.AirUI && AirUI.addBoot) AirUI.addBoot(boot);
})();
