/* Archived chats, join approve/deny, hooks note, admin states that stay unreachable. */
(function () {
  'use strict';

  var NOT_APPLIED = 'Your hooks are saved in this browser only and are not applied yet.';
  var hooksRan = false;

  function root() {
    var el = document.getElementById('parkingArchive');
    if (el) return el;
    el = document.createElement('section');
    el.id = 'parkingArchive';
    el.className = 'parking-archive';
    var side = document.getElementById('side');
    var list = document.getElementById('sessList');
    if (list && list.parentNode) list.parentNode.insertBefore(el, list);
    else (side || document.body).appendChild(el);
    return el;
  }

  function get(path) {
    if (typeof api === 'function') return api(path).then(function (r) { return r.json(); });
    return fetch(path).then(function (r) { return r.json(); });
  }

  function post(path, body) {
    var opts = {method: 'POST', body: JSON.stringify(body || {})};
    if (typeof api === 'function') return api(path, opts).then(function (r) { return r.json(); });
    return fetch(path, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: opts.body})
      .then(function (r) { return r.json(); });
  }

  function storedHooks() {
    try { return JSON.parse(localStorage.getItem('airgpt_hooks') || '[]'); }
    catch (e) { return []; }
  }

  function hookRunner() {
    var names = ['AirHooks', 'HookRunner', 'UserHooks'];
    var found = [];
    for (var i = 0; i < names.length; i++) {
      var obj = window[names[i]];
      if (obj && typeof obj.run === 'function') found.push(obj.run);
    }
    return found.length === 1 ? found[0] : null;
  }

  function applyStoredHooks() {
    if (hooksRan) return true;
    var hooks = storedHooks();
    var run = hookRunner();
    if (hooks && hooks.length && run) {
      try { run(hooks); hooksRan = true; return true; }
      catch (e) { return false; }
    }
    return false;
  }

  function addRow(parent, label, onClick, buttonText) {
    var row = document.createElement('div');
    row.className = 'pa-row';
    var name = document.createElement('span');
    name.className = 'pa-name';
    name.textContent = label;
    var btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'btn';
    btn.textContent = buttonText;
    btn.onclick = onClick;
    row.appendChild(name);
    row.appendChild(btn);
    parent.appendChild(row);
  }

  function render(archived, joins, hooks, states) {
    if (window.AirUI && AirUI.shareAcl && AirUI.shareAcl()) return;
    var el = root();
    el.innerHTML = '';

    var h1 = document.createElement('h3');
    h1.textContent = 'Archived';
    el.appendChild(h1);
    var chats = (archived && archived.chats) || [];
    if (!chats.length) {
      var empty = document.createElement('p');
      empty.textContent = 'No archived chats.';
      el.appendChild(empty);
    }
    chats.forEach(function (chat) {
      addRow(el, chat.title || ('Chat ' + chat.id), function () {
        post('/api/parking/archived/' + chat.id + '/restore', {}).then(refresh);
      }, 'Restore');
    });

    var h2 = document.createElement('h3');
    h2.textContent = 'Join requests';
    el.appendChild(h2);
    var pending = (joins && joins.pending) || [];
    if (!pending.length) {
      var none = document.createElement('p');
      none.textContent = 'No one is waiting to join.';
      el.appendChild(none);
    }
    pending.forEach(function (p) {
      var row = document.createElement('div');
      row.className = 'pa-row';
      var name = document.createElement('span');
      name.className = 'pa-name';
      name.textContent = (p.name || p.ip || 'Someone') + (p.ip ? ' (' + p.ip + ')' : '');
      var yes = document.createElement('button');
      yes.type = 'button';
      yes.className = 'btn';
      yes.textContent = 'Approve';
      yes.onclick = function () { post('/api/parking/joins/approve', {ip: p.ip, name: p.name || ''}).then(refresh); };
      var no = document.createElement('button');
      no.type = 'button';
      no.className = 'btn';
      no.textContent = 'Deny';
      no.onclick = function () { post('/api/parking/joins/deny', {ip: p.ip}).then(refresh); };
      row.appendChild(name);
      row.appendChild(yes);
      row.appendChild(no);
      el.appendChild(row);
    });

    var h3 = document.createElement('h3');
    h3.textContent = 'Your hooks';
    el.appendChild(h3);
    var ran = applyStoredHooks();
    var hookP = document.createElement('p');
    if (ran) hookP.textContent = 'Your hooks were applied.';
    else hookP.textContent = (hooks && hooks.notice) || NOT_APPLIED;
    el.appendChild(hookP);

    var h4 = document.createElement('h3');
    h4.textContent = 'Admin states';
    el.appendChild(h4);
    var st = document.createElement('p');
    st.textContent = (states && states.notice) || 'Suspicious and Concern stay unreachable.';
    el.appendChild(st);
  }

  function refresh() {
    if (window.AirUI && AirUI.shareAcl && AirUI.shareAcl()) return Promise.resolve();
    return Promise.all([
      get('/api/parking/archived').catch(function () { return null; }),
      get('/api/parking/joins').catch(function () { return null; }),
      get('/api/parking/hooks').catch(function () { return null; }),
      get('/api/parking/admin-states').catch(function () { return null; })
    ]).then(function (parts) {
      if (!parts[0] || parts[0].ok === false && parts[0].error) {
        var existing = document.getElementById('parkingArchive');
        if (existing && parts[0] && parts[0].error === 'host only') existing.remove();
        return;
      }
      render(parts[0], parts[1], parts[2], parts[3]);
    });
  }

  function boot() { refresh(); }
  window.ParkingArchive = {refresh: refresh, boot: boot};
  if (window.AirUI && AirUI.addBoot) AirUI.addBoot(boot);
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
  else boot();
})();
