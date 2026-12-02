/* One CSV or one sheet. Renders the rows the route returns. Does not pick another sheet. */
(function () {
  'use strict';

  function host() {
    var el = document.getElementById('sheetView');
    if (el) return el;
    el = document.createElement('section');
    el.id = 'sheetView';
    el.className = 'sheet-view';
    el.hidden = true;
    (document.getElementById('side') || document.body).appendChild(el);
    return el;
  }

  function render(payload) {
    var root = host();
    root.hidden = false;
    root.innerHTML = '';
    var title = document.createElement('h3');
    title.textContent = payload && payload.sheet ? payload.sheet : 'Sheet';
    root.appendChild(title);
    if (!payload || payload.ok === false) {
      var err = document.createElement('p');
      err.textContent = (payload && payload.error) || 'Sheet not found.';
      root.appendChild(err);
      return;
    }
    var rows = payload.rows || [];
    var cols = payload.columns || [];
    var table = document.createElement('table');
    var thead = document.createElement('thead');
    var hr = document.createElement('tr');
    cols.forEach(function (c) {
      var th = document.createElement('th');
      th.textContent = c;
      hr.appendChild(th);
    });
    thead.appendChild(hr);
    table.appendChild(thead);
    var tb = document.createElement('tbody');
    rows.forEach(function (row) {
      var tr = document.createElement('tr');
      (row || []).forEach(function (cell) {
        var td = document.createElement('td');
        td.textContent = cell == null ? '' : String(cell);
        tr.appendChild(td);
      });
      tb.appendChild(tr);
    });
    table.appendChild(tb);
    root.appendChild(table);
    if (payload.capped) {
      var note = document.createElement('p');
      note.className = 'sheet-view-cap';
      note.textContent = 'Showing the first ' + String(payload.returned) + ' of ' + String(payload.row_count) + ' rows.';
      root.appendChild(note);
    }
  }

  function open(sourceId, sheet) {
    var q = '/api/parking/sheet?source_id=' + encodeURIComponent(sourceId);
    if (sheet) q += '&sheet=' + encodeURIComponent(sheet);
    var req = (typeof api === 'function')
      ? api(q).then(function (r) { return r.json(); })
      : fetch(q).then(function (r) { return r.json(); });
    return req.then(function (payload) {
      render(payload);
      return payload;
    });
  }

  window.SheetView = {open: open, render: render};
  if (window.AirUI && AirUI.addBoot) AirUI.addBoot(function () {});
})();
