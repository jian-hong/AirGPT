/*
 * Edit any question, Regenerate the last reply, the arrows between versions, and the
 * "Stopped" mark.
 *
 * The buttons are written into every question and reply by AirUI.addMsgAction. Edit shows
 * on every question; the others only on the last turn (CSS reads the classes set below).
 * The work is done by editLastUser(), regenerateLast() and showChatVersion() in the page.
 * The server keeps what was there as an earlier version (chat_versions.py).
 */
(function(){
  'use strict';
  if(!window.AirUI)return;

  window.AirUI.addMsgAction(function(m,isAi){
    if(m.kind!=='text')return '';
    var v=m.version,ver='';
    if(v&&v.n>1)ver='<span class="ver" role="group" aria-label="Versions">'
      +'<button type="button" aria-label="Previous version" title="Previous version"'+(v.i<=1?' disabled':'')+' onclick="event.stopPropagation();showChatVersion('+Number(v.anchor)+','+(Number(v.i)-1)+')">‹</button>'
      +'<span>'+Number(v.i)+' / '+Number(v.n)+'</span>'
      +'<button type="button" aria-label="Next version" title="Next version"'+(v.i>=v.n?' disabled':'')+' onclick="event.stopPropagation();showChatVersion('+Number(v.anchor)+','+(Number(v.i)+1)+')">›</button></span>';
    return actions(m,isAi)+ver;
  });
  function actions(m,isAi){
    if(isAi){
      var out=m.ai_status==='stopped'?'<span class="msg-stopped" title="You stopped this reply before it finished">Stopped</span>':'';
      if(window.AirUI.shareAcl()==='view')return out;
      return out+'<button type="button" class="msg-regen" aria-label="Regenerate" title="Ask the same question again. This reply is kept as an earlier version." onclick="event.stopPropagation();regenerateLast()">Regenerate</button>';
    }
    if(m.source!=='ai-chat'||window.AirUI.shareAcl()==='view')return '';
    return '<button type="button" class="msg-edit" aria-label="Edit" title="Change this message. The chat goes on from the new one and keeps the old version." onclick="event.stopPropagation();editLastUser('+Number(m.id)+')">Edit</button>'
      +'<button type="button" class="msg-retry" aria-label="Try again" title="Ask this question again" onclick="event.stopPropagation();regenerateLast()">Try again</button>';
  }

  /* Mark the last turn after every draw of the chat. Nothing is marked while a reply is streaming. */
  var queued=false;
  function mark(){
    queued=false;
    var chat=document.getElementById('chat');if(!chat)return;
    var old=chat.querySelectorAll('.turn-last-user,.turn-last-ai,.turn-no-reply');
    for(var i=0;i<old.length;i++)old[i].classList.remove('turn-last-user','turn-last-ai','turn-no-reply');
    try{if(typeof syncEditChip==='function')syncEditChip()}catch(e){}
    if(chat.querySelector('#ai-stream,#pending-user,#sendFailCard,#gen-note'))return;  // a reply is still coming (maybe from another tab)
    var rows=chat.querySelectorAll('.msg[id^="msg-"]');
    if(!rows.length)return;
    var last=rows[rows.length-1];
    if(last.dataset.ai==='1'){
      last.classList.add('turn-last-ai');
      var prev=rows.length>1?rows[rows.length-2]:null;
      if(prev&&prev.dataset.ai!=='1')prev.classList.add('turn-last-user');
      // The last reply just grew by its "Look on the web" row: keep the end in view.
      try{if(typeof scrollChatIfPinned==='function')scrollChatIfPinned()}catch(e){}
    }else{
      last.classList.add('turn-last-user','turn-no-reply');
    }
  }
  function later(){if(queued)return;queued=true;requestAnimationFrame(mark)}

  function start(){
    var chat=document.getElementById('chat');
    if(!chat){document.addEventListener('DOMContentLoaded',start,{once:true});return}
    new MutationObserver(later).observe(chat,{childList:true});
    later();
  }
  start();
})();
