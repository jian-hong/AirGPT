/* Share-guest page adjustments. A share link is not the owner's phone. */
(function () {
  'use strict';
  var PALETTE = {
    'Saved prompts': 1,
    'Fork from latest reply': 1,
    'Share': 1,
    'Rename': 1
  };

  function hidePalette() {
    var labels = document.querySelectorAll('.pal-label');
    for (var i = 0; i < labels.length; i++) {
      var text = (labels[i].textContent || '').replace(/\s+/g, ' ').trim();
      if (!PALETTE[text]) continue;
      var row = labels[i].closest ? labels[i].closest('.pal-item') : null;
      if (row && row.getAttribute('data-guest-hide') !== '1') row.setAttribute('data-guest-hide', '1');
    }
  }

  function arm() {
    var acl = window.AirUI && typeof AirUI.shareAcl === 'function' && AirUI.shareAcl();
    if (!acl) return;
    document.documentElement.classList.add('share-guest');
    if (acl === 'view') document.documentElement.classList.add('share-view');
    if (window.ChatTools) {
      ChatTools.fork = function () { return Promise.resolve(null); };
      ChatTools.forkLatest = function () { return Promise.resolve(null); };
    }
    if (window.Snippets) Snippets.open = function () {};
    hidePalette();
    if (window.MutationObserver && document.body) {
      var pending = false;
      var schedule = window.requestAnimationFrame || function (fn) { return setTimeout(fn, 16); };
      new MutationObserver(function () {
        if (pending) return;
        pending = true;
        schedule(function () { pending = false; hidePalette(); });
      }).observe(document.body, {childList: true, subtree: true});
    }
  }

  if (window.AirUI && AirUI.addBoot) AirUI.addBoot(arm);
})();
