// Phone share sheet -> message box. An iOS Shortcut (or anything that can open a link)
// opens <this AirGPT address>/#send=<url-encoded text>. Browsers never send the part
// after # to a server, so the shared text stays out of request logs. The text is only
// typed into the box: nothing is sent until the person presses Send.
(function () {
  var LIMIT = 6000; // the message box limit
  var waiting = '';
  var timer = null;
  function place() {
    var box = document.getElementById('input');
    var list = document.getElementById('historyDays');
    // Wait until start-up has opened the current chat, or its saved draft would replace this.
    if (!box || typeof appReady === 'undefined' || !appReady || !list || list.textContent.indexOf('Loading') === 0) return;
    clearInterval(timer);
    timer = null;
    box.value = ((box.value ? box.value + '\n' : '') + waiting).slice(0, LIMIT);
    waiting = '';
    box.dispatchEvent(new Event('input', { bubbles: true })); // grows the box, saves the draft
    box.focus();
  }
  function take() {
    var m = /^#send=([\s\S]*)$/.exec(location.hash);
    if (!m) return;
    var text;
    try { text = decodeURIComponent(m[1]); } catch (e) { text = m[1]; }
    history.replaceState(null, '', location.pathname + location.search);
    if (!text.trim()) return;
    waiting = text;
    if (!timer) timer = setInterval(place, 250);
  }
  window.addEventListener('hashchange', take);
  take();
})();
