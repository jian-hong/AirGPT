/*
 * The switcher at the top left: the other Netie apps, and work that goes to Netie Crew from here.
 * The list comes from suite_bar.py, the drawing is ui/netie-bar/netie-bar.js (a copy from Netie Crew, never edited here).
 *
 * An owner of a Crew on another computer sends the list over by address: <this AirGPT>/#apps=<list>. The part after # reaches
 * no server log. The list is shown, and kept only when the person presses.
 *
 * window.AirSuite = { start(), crew(), down(id), jobAddress(text) }
 */
(function(){
  'use strict';
  var bar=document.getElementById('netieSwitch'),on=false,waiting=null;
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
    if(waiting)offer();
    // With a Crew in the list a press on "Give to a helper" should not have to wait for the question where it is.
    return bar.refresh().then(function(){if(crew()&&window.AirHelpers)AirHelpers.where()});
  }
  function app(id){return (bar&&bar.apps||[]).filter(function(x){return x.id===id})[0]}
  function crew(){return (app('crew')||{url:''}).url}
  function down(id){return !!(app(id)||{}).down}
  /* The chat that is open comes back by itself, so the front page is the way back. */
  function jobAddress(text){return bar&&bar.jobAddress?bar.jobAddress(text,'/'):''}
  function make(tag,cls,text){var n=document.createElement(tag);if(cls)n.className=cls;if(text)n.textContent=text;return n}
  function send(apps,keep){
    return api('/api/suite',{method:'POST',body:JSON.stringify({apps:apps,keep:keep})}).then(function(r){return r.json()}).then(function(d){
      if(d.ok)return d;
      throw new Error(d.error==='host only'?'Only the PC that runs AirGPT can take this list.':d.error||'That did not work.');
    });
  }
  function offer(){
    var apps=waiting;waiting=null;
    return send(apps,false).then(function(d){
      if(d.same)return toast('AirGPT has this list already.');
      var dlg=make('dialog','hp-dialog'),head=make('h3','','Use these Netie apps?'),rows=make('div','hp-list'),acts=make('div','hp-acts'),yes=make('button','btn primary','Use them'),no=make('button','btn','Cancel');
      head.id='swOffer';dlg.setAttribute('aria-labelledby','swOffer');yes.type=no.type='button';
      dlg.tabIndex=-1;dlg.autofocus=true;dlg.style.outline='none'; // a list may come from anywhere: Enter alone does not take it
      d.apps.forEach(function(a){
        var row=make('div','hp-row'),main=make('div','hp-main');
        main.append(make('b','',a.name),make('small','',a.url.replace(/^https?:\/\//,'').replace(/\/$/,'')));row.append(main);rows.append(row);
      });
      no.addEventListener('click',function(){dlg.close()});
      yes.addEventListener('click',function(){
        yes.disabled=true;
        send(apps,true).then(function(){dlg.close();toast('Your Netie apps are behind the green tile.');return bar.refresh()}).catch(function(e){yes.disabled=false;toast(e.message)});
      });
      acts.append(yes,no);dlg.append(head,rows,acts);dlg.addEventListener('close',function(){dlg.remove()});
      document.body.append(dlg);dlg.showModal();
    }).catch(function(e){if(!e||e.message!=='auth')toast((e&&e.message)||'That did not work.')});
  }
  function take(){
    var m=/^#apps=([\s\S]*)$/.exec(location.hash);if(!m)return;
    history.replaceState(null,'',location.pathname+location.search);
    try{waiting=JSON.parse(decodeURIComponent(m[1])).apps||[]}catch(e){waiting=[]}
    if(on)offer();
  }
  window.addEventListener('hashchange',take);
  take();
  window.AirSuite={start:start,crew:crew,down:down,jobAddress:jobAddress};
  if(typeof appReady!=='undefined'&&appReady)start();
})();
