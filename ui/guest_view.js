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
      if (row) row.setAttribute('data-guest-hide', '1');
    }
  }

  function arm() {
    if (!window.AirUI || typeof AirUI.shareAcl !== 'function' || !AirUI.shareAcl()) return;
    document.documentElement.classList.add('share-guest');
    if (window.ChatTools) {
      ChatTools.fork = function () { return Promise.resolve(null); };
      ChatTools.forkLatest = function () { return Promise.resolve(null); };
    }
    if (window.Snippets) Snippets.open = function () {};
    hidePalette();
    if (window.MutationObserver && document.body) {
      new MutationObserver(hidePalette).observe(document.body, {childList: true, subtree: true});
    }
  }

  if (window.AirUI && AirUI.addBoot) AirUI.addBoot(arm);
})();
