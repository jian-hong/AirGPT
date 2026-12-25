/*
 * The switcher at the top left: the other Netie apps, and work that goes to Netie Crew from here.
 * The list comes from suite_bar.py, the drawing is ui/netie-bar/netie-bar.js (a copy from Netie Crew, never edited here).
 *
 * window.AirSuite = { start(), crew(), down(id), jobAddress(text) }
 */
(function(){
  'use strict';
  var bar=document.getElementById('netieSwitch'),on=false;
  /* Asked with the session of this page, and only once there is one: a call without it counts as a wrong passcode. */
  function read(){
    return fetch(API()+'/suite.json',{headers:handshakeHeaders(),cache:'no-store'}).then(function(r){
      if(!r.ok)throw new Error('no list ('+r.status+')');
      return r.json();
    });
  }
  function start(){
    if(on||!bar||!bar.refresh||(window.AirUI&&window.AirUI.shareAcl()))return Promise.resolve();
    on=true;bar.read=read;
    // With a Crew in the list a press on "Give to a helper" should not have to wait for the question where it is.
    return bar.refresh().then(function(){if(crew()&&window.AirHelpers)AirHelpers.where()});
  }
  function app(id){return (bar&&bar.apps||[]).filter(function(x){return x.id===id})[0]}
  function crew(){return (app('crew')||{url:''}).url}
  function down(id){return !!(app(id)||{}).down}
  /* The chat that is open comes back by itself, so the front page is the way back. */
  function jobAddress(text){return bar&&bar.jobAddress?bar.jobAddress(text,'/'):''}
  window.AirSuite={start:start,crew:crew,down:down,jobAddress:jobAddress};
  if(typeof appReady!=='undefined'&&appReady)start();
})();
