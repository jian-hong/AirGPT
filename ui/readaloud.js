/* Read a reply aloud. Uses the browser speechSynthesis API. No library. */
(function () {
  'use strict';
  if (!window.AirUI || !AirUI.addMsgAction) return;

  var current = '';

  function paint() {
    var nodes = document.querySelectorAll('.msg-listen');
    for (var i = 0; i < nodes.length; i++) {
      var on = nodes[i].getAttribute('data-mid') === current;
      nodes[i].setAttribute('aria-pressed', on ? 'true' : 'false');
      nodes[i].textContent = on ? 'Stop' : 'Listen';
    }
  }

  function stop() {
    current = '';
    try { if (window.speechSynthesis) speechSynthesis.cancel(); } catch (e) {}
    paint();
  }

  function plain(m) {
    return String((m && (m.text || m.ai_analysis)) || '').replace(/\s+/g, ' ').trim();
  }

  window.readAloudToggle = function (id) {
    if (!window.speechSynthesis || typeof SpeechSynthesisUtterance !== 'function') return;
    id = String(id);
    if (current === id) { stop(); return; }
    stop();
    var m = (typeof msgById !== 'undefined') ? msgById[id] : null;
    var text = plain(m);
    if (!text) return;
    current = id;
    paint();
    var utter = new SpeechSynthesisUtterance(text.slice(0, 4000));
    utter.onend = utter.onerror = function () { if (current === id) stop(); };
    try { speechSynthesis.speak(utter); } catch (e) { stop(); }
  };

  AirUI.addMsgAction(function (m, isAi) {
    if (!isAi || !m || m.kind !== 'text') return '';
    try { if (AirUI.shareAcl()) return ''; } catch (e) { return ''; }
    if (!window.speechSynthesis || typeof SpeechSynthesisUtterance !== 'function') return '';
    if (!plain(m)) return '';
    var id = Number(m.id);
    if (!id) return '';
    return '<button type="button" class="msg-listen" data-mid="' + id + '" aria-pressed="false" aria-label="Listen" title="Read this reply aloud" onclick="event.stopPropagation();readAloudToggle(' + id + ')">Listen</button>';
  });

  var css = document.createElement('style');
  css.textContent = '.msg-listen{margin-left:0;font-size:11px;padding:3px 8px;border-radius:5px;border:1px solid transparent;background:transparent;color:var(--muted);cursor:pointer;flex-shrink:0;font-family:inherit}.msg-listen:hover,.msg-listen[aria-pressed="true"]{color:var(--text);border-color:var(--line)}';
  document.head.appendChild(css);
})();
