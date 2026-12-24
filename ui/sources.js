/*
 * What a reply leaned on: files, the chosen knowledge space, the web.
 *
 * - under a reply: the numbered sources, and the exact words any web search sent
 * - "Look on the web" under the last reply: shows the words first, sends them on a press
 * - the knowledge space this chat answers from (host only, like the spaces themselves)
 *
 * The data comes with the message row (`extras`) and is written by the server from what it
 * really put in the prompt. window.ChatSources = { html, link, webLine, sendFields, pick }
 */
(function(){
  'use strict';
  var h=function(s){return String(s==null?'':s).replace(/[&<>"']/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]})};
  var say=function(t){if(typeof window.toast==='function')window.toast(t)};
  var sid=function(){try{return Number(currentSession)||0}catch(e){return 0}};
  var webUrl=function(u){return /^https?:\/\//i.test(String(u||''))?String(u):''};
  var host=function(u){try{return new URL(u).hostname.replace(/^www\./,'')}catch(e){return ''}};

  var cap=function(t){t=String(t);return t.charAt(0).toUpperCase()+t.slice(1)};

  // --- under a reply -------------------------------------------------------------------
  function row(s){
    var u=webUrl(s.url),t=h(s.title||'Source');
    var head=(s.n?'<span class="src-n">'+Number(s.n)+'</span>':'<span class="src-n src-calc" aria-hidden="true">=</span>')+
      (u?'<a href="'+h(u)+'" target="_blank" rel="noopener noreferrer">'+t+'</a>':'<span class="src-t">'+t+'</span>')+
      '<span class="src-p">'+h([u?host(u):'',s.place].filter(Boolean).join(' · '))+'</span>';
    var body=s.kind==='sheet'?'':String(s.text||'').trim();
    return '<li class="src-row"'+(s.n?' data-n="'+Number(s.n)+'"':'')+'>'+head+(body?'<p class="src-x">'+h(body)+'</p>':'')+'</li>';
  }
  function html(m){
    var x=m&&m.extras,out='';
    if(x){
      var w=x.web,list=x.sources||[];
      if(w)out+='<p class="src-web">'+(w.ok?'Searched the web for ':'Tried to search the web for ')+'<q>'+h(w.query)+'</q>'+
        (w.ok?'':'. '+h(cap(w.error||'it gave nothing'))+'.')+'</p>';
      if(x.space&&!x.space.found)out+='<p class="src-web">Nothing in '+h(x.space.name)+' matched this question.</p>';
      if(list.length)out+='<details class="src-box"><summary>'+(list.length===1?'1 source':list.length+' sources')+'</summary><ol>'+list.map(row).join('')+'</ol></details>';
    }
    if(m&&m.id&&!(window.AirUI&&window.AirUI.shareAcl()==='view'))
      out+='<div class="src-ask"><button type="button" class="src-askbtn" onclick="event.stopPropagation();ChatSources.askWeb(this)">Look on the web</button></div>';
    return out?'<div class="src">'+out+'</div>':'';
  }
  /* [1] in the text of a reply opens source 1. Text inside code and links is left alone. */
  function link(body,m){
    var known={};((m&&m.extras&&m.extras.sources)||[]).forEach(function(s){if(s.n)known[s.n]=1});
    if(!Object.keys(known).length)return body;
    var skip=0;
    return String(body).split(/(<[^>]*>)/).map(function(p){
      if(p.charAt(0)==='<'){var t=/^<(\/?)(pre|code|a|button)\b/i.exec(p);if(t)skip=Math.max(0,skip+(t[1]?-1:1));return p}
      return skip?p:p.replace(/\[(\d{1,3})\]/g,function(all,n){return known[n]?'<button type="button" class="src-chip" data-src="'+n+'" title="Show source '+n+'">'+n+'</button>':all});
    }).join('');
  }
  document.addEventListener('click',function(e){
    var c=e.target.closest&&e.target.closest('.src-chip');if(!c)return;
    var msg=c.closest('.msg'),box=msg&&msg.querySelector('.src-box');if(!box)return;
    box.open=true;
    var li=box.querySelector('li[data-n="'+Number(c.dataset.src)+'"]');if(!li)return;
    li.classList.remove('src-hit');void li.offsetWidth;li.classList.add('src-hit');
    li.scrollIntoView({block:'nearest',behavior:'smooth'});
  });

  // --- while a search runs ---------------------------------------------------------------
  function webLine(q){
    var body=document.getElementById('streamBody');if(!body)return;
    var p=document.getElementById('streamWeb')||document.createElement('p');
    p.id='streamWeb';p.className='src-web';
    p.innerHTML=q?'Searching the web for <q>'+h(q)+'</q>':'Nothing was left to search for once private details were taken out.';
    body.parentNode.insertBefore(p,body);
  }

  // --- "Look on the web" --------------------------------------------------------------------
  async function askWeb(btn){
    var wrap=btn.closest('.src-ask');if(!wrap||wrap.querySelector('form'))return;
    var t=null;try{t=lastTurnIds()}catch(e){}
    if(!t||!t.q)return say('Ask a question first.');
    var words='',engine='DuckDuckGo',limit=160;
    try{
      var d=await window.api('/api/chat/web-words',{method:'POST',body:JSON.stringify({text:t.text})}).then(function(r){return r.json()});
      words=String(d.query||'');engine=d.engine||engine;limit=d.limit||limit;
    }catch(e){return say('Could not reach AirGPT.')}
    wrap.innerHTML='<form class="src-form"><label for="srcWords">These exact words go to '+h(engine)+'. Change them if you like.</label>'+
      '<div class="src-line"><input id="srcWords" type="text" autocomplete="off" maxlength="'+Number(limit)+'" value="'+h(words)+'"/>'+
      '<button type="submit" class="btn primary">Search</button><button type="button" class="btn" data-x>Cancel</button></div></form>';
    var f=wrap.querySelector('form'),i=f.querySelector('input');
    var back=function(){wrap.innerHTML='<button type="button" class="src-askbtn" onclick="event.stopPropagation();ChatSources.askWeb(this)">Look on the web</button>'};
    f.querySelector('[data-x]').onclick=back;
    f.onsubmit=function(e){
      e.preventDefault();
      var q=i.value.trim();if(!q){i.focus();return}
      back();regenerateLast({web_search:true,web_query:q});
    };
    i.focus();i.select();f.scrollIntoView({block:'nearest'});
  }

  // --- the knowledge space of this chat ------------------------------------------------------
  var space=null,touched=false,sent=false,pickedIn=0;
  function paint(){
    var chip=document.getElementById('spaceChip');if(!chip)return;
    chip.hidden=!space;
    chip.textContent=space?'Answers from '+space.name+'. Tap to change.':'';
    var c=document.getElementById('pmSpaceCheck');if(c)c.hidden=!space;
  }
  function setSpace(s){space=s;touched=true;sent=false;pickedIn=sid();paint()}
  // The page asks for a chat's settings a moment after it opens, so this can arrive after a choice.
  window.addEventListener('air:chat-prefs',function(e){
    var d=e.detail||{},id=Number(d.session)||0;
    if(touched&&id===pickedIn)return;                                 // chosen here, goes with the next message
    if(touched&&pickedIn===0&&sent){touched=false;return}             // the new chat took it with its first message
    touched=false;space=d.space||null;paint();
  });
  /* Sent with every message; the server keeps it with the chat. */
  function sendFields(){
    if(!touched)return {};
    sent=true;
    return {space_id:space?space.id:0};
  }

  var root=null,lastFocus=null;
  function close(){
    if(!root)return;
    root.remove();root=null;
    if(lastFocus&&lastFocus.focus)try{lastFocus.focus({preventScroll:true})}catch(e){}
  }
  async function pick(){
    close();lastFocus=document.activeElement;
    root=document.createElement('div');root.className='src-pick';
    root.innerHTML='<div class="src-scrim" data-close></div><section role="dialog" aria-modal="true" aria-labelledby="srcPickT" tabindex="-1">'+
      '<header><h2 id="srcPickT">Answer from my files</h2><button type="button" class="src-close" data-close aria-label="Close">✕</button></header>'+
      '<p>Pick a knowledge space. This chat then answers from it and shows its sources.</p><div class="src-list" role="group">Loading…</div></section>';
    document.body.appendChild(root);
    root.addEventListener('click',function(e){
      if(e.target.closest('[data-close]'))return close();
      var b=e.target.closest('button[data-id]');if(!b)return;
      var id=Number(b.dataset.id);
      setSpace(id?{id:id,name:b.dataset.name}:null);close();
      say(id?'This chat answers from '+b.dataset.name+' from your next message.':'This chat answers without a knowledge space.');
    });
    root.addEventListener('keydown',function(e){if(e.key==='Escape'){e.stopPropagation();close()}});
    root.querySelector('section').focus({preventScroll:true});
    var box=root.querySelector('.src-list'),list=[];
    try{
      var r=await window.api('/api/rag/spaces');
      if(!r.ok)throw 0;
      list=(await r.json()).spaces||[];
    }catch(e){if(root)box.textContent='Could not load your knowledge spaces.';return}
    if(!root)return;
    var opt=function(id,name,sub){
      var on=id===(space?space.id:0);
      return '<button type="button" data-id="'+Number(id)+'" data-name="'+h(name)+'" aria-pressed="'+on+'"><span><b>'+h(name)+'</b><small>'+h(sub)+'</small></span>'+(on?'<i>✓</i>':'')+'</button>';
    };
    box.innerHTML=opt(0,'No space','Only what is in this chat')+
      list.map(function(s){return opt(s.id,s.name,(s.source_count||0)===1?'1 file':(s.source_count||0)+' files')}).join('')+
      (list.length?'':'<p class="src-empty">You have no knowledge space yet. Make one under Files.</p>');
  }
  function start(){
    var chip=document.getElementById('spaceChip');if(chip)chip.onclick=function(e){e.stopPropagation();pick()};
    var b=document.querySelector('[data-pm="space"]');
    if(b&&typeof isLocalHost==='function'&&!isLocalHost())b.hidden=true;
    paint();
  }
  if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',start);else start();
  window.ChatSources={html:html,link:link,webLine:webLine,askWeb:askWeb,sendFields:sendFields,pick:pick,close:close};
})();
