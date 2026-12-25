/*
 * Helpers: the screen for Netie Crew inside AirGPT (server side: crew_link.py).
 *
 * Crew runs the helpers, asks for approval and keeps the clock. This page shows that and
 * sends what the person presses; it stores nothing. Text from Crew is only ever set as
 * text, or goes through the same cleaner as chat replies.
 *
 * window.AirHelpers = { open(helperId), hand(text), repeats(text), where() }
 */
(function(){
  'use strict';
  var DAYS=[['mon','Mon'],['tue','Tue'],['wed','Wed'],['thu','Thu'],['fri','Fri'],['sat','Sat'],['sun','Sun']];
  var WEEK='mon,tue,wed,thu,fri';
  // The first one needs web search, so it is offered only when Crew has it.
  var IDEAS=['Every weekday at 8:30, tell me the 3 AI news stories that matter','Every weekday at 18:00, turn my notes into a short daily report','Every Friday at 17:00, write my weekly report from my notes','Every Monday at 9:00, list what I promised people last week'];
  var timer=null,current='',shown='',last=null;

  /* ---------- small tools ---------- */
  function el(tag,attrs){
    var n=document.createElement(tag),a=attrs||{};
    Object.keys(a).forEach(function(k){
      if(k==='text')n.textContent=a[k];
      else if(k==='on')Object.keys(a.on).forEach(function(e){n.addEventListener(e,a.on[e])});
      else if(a[k]===true)n.setAttribute(k,'');
      else if(a[k]!==false&&a[k]!=null)n.setAttribute(k,a[k]);
    });
    for(var i=2;i<arguments.length;i++)[].concat(arguments[i]).forEach(function(c){if(c!=null&&c!==false)n.append(c)});
    return n;
  }
  function btn(text,run,kind){return el('button',{type:'button',class:'btn'+(kind?' '+kind:''),text:text,on:{click:function(e){busy(e.currentTarget,run)}}})}
  function busy(b,run){
    if(b.disabled)return;
    b.disabled=true;
    return Promise.resolve().then(run).catch(function(e){if(!e||e.message!=='auth')toast((e&&e.message)||'That did not work.')}).then(function(){b.disabled=false});
  }
  function ask(method,path,body){
    return api('/api/crew'+path,{method:method,body:body===undefined?undefined:JSON.stringify(body)}).then(function(r){
      return r.json().catch(function(){return {}}).then(function(d){
        if(r.ok)return d;
        throw new Error(d.error==='host only'?'Helpers can only be used on the PC that runs AirGPT.':d.error||'That did not work.');
      });
    });
  }
  function rich(text){
    var box=el('div',{class:'hp-text'}),f=window.renderMd;
    if(typeof f==='function'&&window.AirSanitize){try{box.innerHTML=f(String(text||''));return box}catch(e){}}
    box.textContent=text||'';box.classList.add('plain');return box;
  }
  function zone(){try{return Intl.DateTimeFormat().resolvedOptions().timeZone}catch(e){return ''}}
  function daysText(days){
    var d=(days||[]).join(',');
    if(!d||days.length===7)return 'Every day';
    if(d===WEEK)return 'Weekdays';
    return DAYS.filter(function(x){return days.indexOf(x[0])>=0}).map(function(x){return x[1]}).join(', ');
  }
  function at(iso){
    if(!iso)return '';
    var d=new Date(iso),now=new Date();if(isNaN(d))return '';
    var t=d.toLocaleTimeString([],{hour:'2-digit',minute:'2-digit'});
    if(d.toDateString()===now.toDateString())return 'today '+t;
    var near=Math.abs(d-now)<6*864e5;
    return d.toLocaleDateString([],near?{weekday:'short'}:{day:'numeric',month:'short'})+' '+t;
  }
  var ENDED={done:'finished',finished:'finished',completed:'finished',started:'running now',running:'running now',failed:'failed',cancelled:'stopped',missed:'missed, the PC was off',interrupted:'broke off',skipped:'skipped, it was busy',busy:'skipped, it was busy',paused:'waiting for you'};
  function ended(s){return ENDED[s]||String(s||'').replace(/_/g,' ')}
  /* Does this sentence ask for something that repeats? */
  function repeats(t){return /\b(every|each)\s+(other\s+)?(day|morning|evening|night|week|weekday|month|hour|mon|tue|wed|thu|fri|sat|sun)|\b(daily|weekly|every\s+\w+day)\b|每天|每日|每周|每个?星期|每个?工作日|\bsetiap\s+(hari|pagi|petang|malam|isnin|selasa|rabu|khamis|jumaat|sabtu|ahad)/i.test(String(t||''))}

  /* ---------- time and days, used by the new-helper card and the hand-over dialog ---------- */
  function clock(at0,days0){
    var time=el('input',{type:'time',class:'hp-time',value:at0||'09:00','aria-label':'Time',required:true});
    var picks=DAYS.map(function(d){
      var on=!(days0||[]).length||days0.indexOf(d[0])>=0;
      var c=el('input',{type:'checkbox',value:d[0]});c.checked=on;
      return el('label',{class:'hp-day'},c,el('span',{text:d[1]}));
    });
    var box=el('div',{class:'hp-clock'},time,el('div',{class:'hp-days',role:'group','aria-label':'Days'},picks));
    box.read=function(){
      var d=picks.map(function(p){return p.firstChild}).filter(function(c){return c.checked}).map(function(c){return c.value});
      if(!d.length)throw new Error('Pick at least one day.');
      if(!time.value)throw new Error('Pick a time.');
      return {at:time.value,days:d.length===7?[]:d,tz:zone()};
    };
    return box;
  }

  /* ---------- the page ---------- */
  function page(){return document.getElementById('helpersPage')}
  function here(){return typeof sideView!=='undefined'&&sideView==='helpers'&&page()}
  function open(id){
    leaveOverlayWorkspace();setProjectMode(false);
    sideView='helpers';current=id||'';shown='';
    var chat=document.getElementById('chat');
    chat.replaceChildren(el('div',{id:'helpersPage',class:'cortex-page chat-page-enter hp'},el('p',{class:'hint',text:'Asking Netie Crew…'})));
    updateSideNav();closeSide();
    return refresh();
  }
  function later(ms){clearTimeout(timer);timer=setTimeout(function(){if(!here())return;if(document.hidden)return later(5000);refresh()},ms)}
  function refresh(){
    var id=current;
    return ask('GET',id?'/helpers/'+id:'').then(function(d){
      if(!here()||id!==current)return;
      last=d;
      // Redraw only when something changed, so a half-typed answer or an open menu is not lost.
      var s=JSON.stringify(d);
      if(s!==shown&&!answering()){shown=s;id?drawChat(d):drawHome(d)}
      if(!id)badge(d);
      later(id&&d.busy?1500:id?8000:12000);
    }).catch(function(e){
      if(!here()||id!==current||(e&&e.message==='auth'))return;
      var crew=window.AirSuite?AirSuite.crew():'';
      if(!shown)page().replaceChildren(el('h2',{text:'Helpers'}),el('p',{class:'hint',role:'alert',text:e.message}),
        el('div',{class:'hp-acts'},crew?toCrew(crew,'Open Crew','primary'):null,btn('Try again',function(){return open(id)})));
      later(15000);
    });
  }
  /* Someone is writing an answer in a card: draw the news after that. */
  function answering(){var a=document.activeElement;return !!(a&&a.matches&&a.matches('.hp-wait input')&&a.value)}
  function badge(d){
    var n=(d.asks||[]).length+(d.questions||[]).length+(d.jobs?d.jobs.needs_you:0);
    document.querySelectorAll('.hp-badge').forEach(function(b){b.textContent=n||'';b.hidden=!n;b.setAttribute('aria-label',n+' waiting for you')});
  }

  function notReady(d){
    var acts=[];
    if(d.state==='off')acts.push(btn('Start Netie Crew',function(){
      return api('/api/apps/start',{method:'POST',body:JSON.stringify({id:'crew'})}).then(function(r){return r.json()}).then(function(x){
        if(!x.ok)throw new Error('Could not start it: '+(x.error||'unknown reason'));
        shown='';return refresh();
      });
    },'primary'));
    if(d.url&&d.state!=='off')acts.push(toCrew(d.url+'/app','Open Netie Crew'));
    acts.push(btn('Check again',function(){shown='';return refresh()}));
    return el('div',{class:'hp-note',role:'status'},el('p',{text:d.message}),el('div',{class:'hp-acts'},acts));
  }

  function drawHome(d){
    var plan=page().querySelector('#hpPlan'),typed=page().querySelector('#hpNeed'),had=typed?typed.value:'',focused=typed&&document.activeElement===typed;
    var kids=[el('h2',{text:'Helpers'}),el('p',{class:'cortex-tag',text:'Say what should be done. A helper does it now, or on a schedule, and asks you before anything risky.'})];
    var works=d.state==='ready'||d.state==='no_model';
    if(d.state!=='ready')kids.push(notReady(d));
    if(works&&d.schedules_on===false&&d.schedules.length)kids.push(el('div',{class:'hp-note',role:'status'},el('p',{text:'Schedules are switched off in this Crew, so nothing runs by itself. Start it with CREW_ROUTINES=1.'})));
    if(works){
      kids.push(needBox(had,plan));
      if(d.asks.length||d.questions.length)kids.push(el('h3',{text:'Waiting for you'}),el('div',{class:'hp-list'},d.asks.map(askCard),d.questions.map(questionCard)));
      if(d.jobs&&d.jobs.shown.length)kids.push(
        el('div',{class:'hp-head'},el('h3',{text:'Jobs'}),el('a',{href:d.url+'/app#/jobs',target:'_blank',rel:'noopener',text:d.jobs.all>d.jobs.shown.length?'All '+d.jobs.all+' in Crew':'Open in Crew'})),
        el('div',{class:'hp-list'},d.jobs.shown.map(function(j){return jobRow(d,j)})));
      if(d.schedules.length)kids.push(el('h3',{text:'On a schedule'}),el('div',{class:'hp-list'},d.schedules.map(planRow)));
      kids.push(el('h3',{text:'Your helpers'}));
      kids.push(d.helpers.length?el('div',{class:'hp-list'},d.helpers.map(helperRow)):el('p',{class:'hint',text:'None yet. Write a sentence above and one is made for you.'}));
    }
    function old(text,page){return el('button',{type:'button',class:'hp-link',text:text,on:{click:page}})}
    kids.push(el('p',{class:'hint hp-old'},'Made in an older AirGPT: ',old('agents',function(){showCortexPage()}),', ',old('routines',function(){showRoutinesPage()}),'.'));
    page().replaceChildren.apply(page(),kids);
    if(focused){var n=page().querySelector('#hpNeed');n.focus();n.setSelectionRange(had.length,had.length)}
  }

  function needBox(had,kept){
    var input=el('textarea',{id:'hpNeed',rows:'2',maxlength:'2000',placeholder:'For example: '+IDEAS[last&&last.search?0:1],'aria-label':'What should be done for you?'});
    input.value=had||'';
    var plan=kept||el('div',{id:'hpPlan','aria-live':'polite'}); // a plan on screen stays through a refresh
    var go=btn('Next',function(){
      if(!input.value.trim()){input.focus();return}
      return ask('POST','/propose',{need:input.value.trim()}).then(function(p){plan.replaceChildren(planCard(p))});
    },'primary');
    input.addEventListener('keydown',function(e){if(e.key==='Enter'&&!e.shiftKey&&!e.isComposing){e.preventDefault();go.click()}});
    var ideas=el('div',{class:'hp-ideas'},IDEAS.slice(last&&last.search?0:1).map(function(t){return el('button',{type:'button',class:'hp-idea',text:t,on:{click:function(){input.value=t;go.click()}}})}));
    return el('div',{class:'hp-need'},input,el('div',{class:'hp-acts'},go),plan,last&&last.helpers&&last.helpers.length?null:ideas);
  }

  /* What will be made, shown before it is made. */
  function planCard(p){
    function need(){return document.getElementById('hpNeed')}
    var name=el('input',{type:'text',class:'hp-name',maxlength:'60',value:p.name||'My assistant','aria-label':'Name of the helper'});
    var rows=(p.routines||[]).map(function(r){
      var c=clock(r.at,r.days),keep=el('input',{type:'checkbox'});keep.checked=!!r.yours||p.routines.length===1;
      var row=el('div',{class:'hp-plan'},el('label',{class:'hp-keep'},keep,el('span',{text:r.instruction||r.name})),c);
      row.read=function(){return keep.checked?Object.assign({name:r.name,instruction:r.instruction},c.read()):null};
      return row;
    });
    var web=el('input',{type:'checkbox'});web.checked=(p.uses||[]).indexOf('web')>=0;
    var webNote=el('p',{class:'hint',text:'Web search is not set up in Netie Crew yet. The helper can open pages you name, but it cannot search.'});
    function showNote(){webNote.hidden=!web.checked||!!(last&&last.search)}
    web.addEventListener('change',showNote);showNote();
    return el('div',{class:'hp-card'},
      el('label',{class:'hp-field'},el('span',{text:'Name'}),name),
      p.note?el('p',{class:'hp-warn',text:p.note}):null,
      rows.length?el('div',{class:'hp-field'},el('span',{text:'Runs'}),rows):el('p',{class:'hint',text:'It works when you write to it. You can add a schedule later.'}),
      el('label',{class:'hp-keep'},web,el('span',{text:'May read the internet'})),webNote,
      el('div',{class:'hp-acts'},
        btn(rows.length?'Make it and switch it on':'Make it',function(){
          var plans=rows.map(function(r){return r.read()}).filter(Boolean);
          return ask('POST','/helpers',{name:name.value,job:p.job||need().value,kind:p.kind||null,uses:(p.uses||[]).filter(function(u){return u!=='web'}).concat(web.checked?['web']:[]),routines:plans}).then(function(h){
            need().value='';document.getElementById('hpPlan').replaceChildren();toast(plans.length?h.name+' is on. First run '+daysText(plans[0].days).toLowerCase()+' at '+plans[0].at+'.':h.name+' is ready.');
            return plans.length?open():open(h.id);
          });
        },'primary'),
        btn('Cancel',function(){document.getElementById('hpPlan').replaceChildren()})));
  }

  function askCard(a){
    return el('div',{class:'hp-card hp-wait'},
      el('strong',{text:a.title||'A helper asks to go on'}),
      (a.lines||[]).length?el('pre',{class:'hp-shown',text:a.lines.join('\n')}):null,
      el('div',{class:'hp-acts'},
        btn(a.yes||'Allow',function(){return ask('POST','/asks/'+a.id,{approved:true}).then(again)},'primary'),
        btn(a.no||'Do not allow',function(){return ask('POST','/asks/'+a.id,{approved:false}).then(again)})));
  }
  function questionCard(q){
    var card=el('div',{class:'hp-card hp-wait'},el('strong',{text:(q.who||'A helper')+' asks'}),el('p',{text:q.question}));
    // Putting something where other people see it is decided on Crew's own page.
    if(q.kind==='share'||q.sharing){
      var u=last&&last.url;
      card.append(el('div',{class:'hp-acts'},u?el('a',{class:'btn primary',href:u+'/app',target:'_blank',rel:'noopener',text:'Decide in Netie Crew'}):el('span',{class:'hint',text:'Decide in Netie Crew.'})));
      return card;
    }
    var picked=[],other=q.other?el('input',{type:'text',class:'hp-name',maxlength:'1000',placeholder:'Something else','aria-label':'Another answer'}):null;
    function send(body){return ask('POST','/questions/'+q.id,body).then(function(r){if(r.problem)toast(r.problem);return again()})}
    var opts=(q.options||[]).map(function(o){
      var b=el('button',{type:'button',class:'btn hp-opt','aria-pressed':q.many?'false':null},el('span',{text:o.label}),o.hint?el('small',{text:o.hint}):null);
      b.addEventListener('click',function(){
        if(!q.many)return busy(b,function(){return send({picks:[o.id]})});
        var i=picked.indexOf(o.id);if(i<0)picked.push(o.id);else picked.splice(i,1);
        b.setAttribute('aria-pressed',String(i<0));
      });
      return b;
    });
    card.append(el('div',{class:'hp-opts'},opts),el('div',{class:'hp-acts'},other,
      other||q.many?btn('Send',function(){
        var words=other?other.value.trim():'';
        if(!picked.length&&!words)throw new Error('Pick an answer or write one.');
        return send({picks:picked,other:words});
      },'primary'):null,
      btn('Skip',function(){return send({skip:true})})));
    return card;
  }
  function again(){shown='';return refresh()}

  function planRow(p){
    var path='/helpers/'+p.helper_id+'/schedules/'+p.id;
    var sw=el('input',{type:'checkbox',role:'switch','aria-label':p.name+', on or off'});sw.checked=!!p.enabled;
    sw.addEventListener('change',function(){busy(sw,function(){return ask('PATCH',path,{enabled:sw.checked}).then(again,function(e){sw.checked=!sw.checked;throw e})})});
    var facts=[daysText(p.days)+' at '+p.at,p.enabled&&p.next_run?'next '+at(p.next_run):p.enabled?'':'off',p.last_run?'last '+at(p.last_run)+', '+ended(p.last_status):p.last_status?ended(p.last_status):'not run yet'].filter(Boolean);
    return el('div',{class:'hp-row'+(p.enabled?'':' off')},sw,
      el('button',{type:'button',class:'hp-main',on:{click:function(){open(p.helper_id)}}},el('b',{text:p.name}),el('small',{text:facts.join(' · ')})),
      btn('Run now',function(){return ask('POST',path+'/run',{}).then(function(){toast(p.name+' is running.');return open(p.helper_id)})}),
      btn('Delete',function(){if(!confirm('Delete the schedule "'+p.name+'"? The helper and its reports stay.'))return;return ask('DELETE',path).then(again)}));
  }
  /* A job of Crew: what it is and how far it is. Everything else about it is done there. */
  var JOB={planning:'Planning',plan:'Plan ready',waiting:'Waiting',working:'Working',checking:'Checking',needs_you:'Needs you',ready:'Ready',failed:'Not finished'};
  function jobRow(d,j){
    var steps=j.of&&j.state!=='planning'?(j.done?j.done+' of '+j.of+(j.of===1?' step':' steps'):j.of+(j.of===1?' step':' steps')):'';
    return el('a',{class:'hp-row hp-job',href:d.url+'/app#/'+j.open,target:'_blank',rel:'noopener',title:'Open in Crew'},
      el('span',{class:'hp-main'},el('b',{text:j.title}),el('small',{},el('span',{class:'hp-state','data-is':j.state,text:JOB[j.state]||''}),[steps,j.now||j.why].filter(Boolean).map(function(t){return ' \u00b7 '+t}).join(''))),
      el('span',{class:'hp-open','aria-hidden':'true'}));
  }
  function toCrew(url,text,kind){return el('a',{class:'btn'+(kind?' '+kind:''),href:url,target:'_blank',rel:'noopener',text:text})}
  function helperRow(h){
    var line=h.busy?(h.now||'Working')+'…':h.last_message||h.job||'';
    return el('div',{class:'hp-row'},el('span',{class:'hp-dot'+(h.busy?' on':''),'aria-hidden':'true'}),
      el('button',{type:'button',class:'hp-main',on:{click:function(){open(h.id)}}},el('b',{text:h.name}),el('small',{text:line})),
      h.needs_you||h.questions?el('span',{class:'hp-tag',text:'Waiting for you'}):null);
  }

  /* ---------- one helper ---------- */
  function drawChat(d){
    var root=page(),old=root.querySelector('#hpSay'),had=old?old.value:'',focused=old&&document.activeElement===old;
    var say=el('textarea',{id:'hpSay',rows:'2',maxlength:'8000',placeholder:'Write to '+d.name,'aria-label':'Write to '+d.name});say.value=had;
    var send=btn('Send',function(){
      var t=say.value.trim();if(!t){say.focus();return}
      return ask('POST','/helpers/'+d.id+'/say',{text:t}).then(function(){say.value='';return again()});
    },'primary');
    say.addEventListener('keydown',function(e){if(e.key==='Enter'&&!e.shiftKey&&!e.isComposing){e.preventDefault();send.click()}});
    var list=el('div',{class:'hp-talk'},(d.items||[]).map(function(i){return item(d,i)}),(d.asks||[]).map(askCard));
    root.replaceChildren(
      el('div',{class:'hp-top'},el('button',{type:'button',class:'btn',text:'← All helpers',on:{click:function(){open()}}}),el('h2',{text:d.name}),
        d.busy&&d.run_id?btn('Stop',function(){return ask('POST','/runs/'+d.run_id+'/stop',{}).then(again)}):null,
        btn('Schedule something',function(){hand('',d.id,true)}),
        btn('Remove',function(){if(!confirm('Remove '+d.name+'? Its schedules stop. Its chat is kept in Netie Crew.'))return;return ask('DELETE','/helpers/'+d.id).then(function(){return open()})})),
      list,el('div',{class:'hp-need'},say,el('div',{class:'hp-acts'},send)));
    if(focused){say.focus();say.setSelectionRange(had.length,had.length)}
    var end=list.lastElementChild;if(end&&!focused)end.scrollIntoView({block:'nearest'});
  }
  function files(d,i){
    var base=d.url||'';
    return (i.files||[]).map(function(f){
      if(!base||!f.path)return el('span',{class:'hp-file',text:f.name});
      return el('a',{class:'hp-file',href:base+'/crew/bots/'+d.id+'/file?path='+encodeURIComponent(f.path),target:'_blank',rel:'noopener',text:f.name});
    });
  }
  function item(d,i){
    if(i.kind==='you')return el('div',{class:'hp-you'},el('p',{text:i.text}),files(d,i));
    if(i.kind==='question')return i.state==='open'?questionCard(Object.assign({who:d.name},i,{sharing:!!(i.shows||[]).length})):el('p',{class:'hp-small',text:'Asked: '+i.question});
    if(i.kind==='note')return el('p',{class:'hp-small bad',text:i.text});
    if(i.kind==='routine')return el('p',{class:'hp-small',text:'Schedule "'+i.name+'" '+(i.on?'is on.':'is off.')});
    if(i.kind==='handed')return el('div',{class:'hp-said'},(i.parts||[]).map(function(p){return el('div',{},el('strong',{text:p.who&&p.who.name||''}),rich(p.text))}));
    var did=(i.results||[]).map(function(r){return el('li',{class:r.ok?'':'bad',text:r.text+(r.why?': '+r.why:'')})});
    if(i.kind==='live')return el('div',{class:'hp-said live','aria-live':'polite'},el('p',{class:'hp-small',text:(d.now||'Working')+'…'}),did.length?el('ul',{class:'hp-did'},did):null);
    return el('div',{class:'hp-said'},i.text?rich(i.text):null,did.length?el('ul',{class:'hp-did'},did):null,files(d,i));
  }

  /* ---------- from a chat: give this to a helper, now or on a schedule ----------
     Crew on this PC, without a sign-in, takes it from here. Anywhere else the person gives it there, as themselves: Crew's own
     box opens with the words in it and a link back. Nothing is sent before they press. */
  var way=null;
  function box(text){
    var to=window.AirSuite?AirSuite.jobAddress(text):'';
    if(to)return to;
    var crew=window.AirSuite&&AirSuite.crew()||(way&&way.url?way.url+'/app':'');
    return crew?crew+'#/jobs'+(text?'?new='+encodeURIComponent(text)+'&from=airgpt':''):'';
  }
  function where(){
    if(way&&Date.now()-way.at<60000)return Promise.resolve(way);
    var listed=!!(window.AirSuite&&AirSuite.crew()&&!AirSuite.down('crew'));
    return ask('GET','/state').catch(function(){return {}}).then(function(d){
      var works=d.state==='ready'||d.state==='no_model';
      way={at:Date.now(),url:d.url||'',box:!(works&&d.here)&&(listed||(!!d.url&&(works||d.state==='signin')))};
      if(way.box)document.querySelectorAll('.msg-hand.on').forEach(function(b){b.classList.remove('on');b.textContent='Give to a helper';b.setAttribute('aria-label','Give to a helper')});
      return way;
    });
  }
  function hand(text,helperId,timed){
    text=String(text||'').trim();
    if(helperId)return dialog(text,helperId,timed);
    return where().then(function(w){
      if(!w.box)return dialog(text,'',timed);
      if(Array.from(text).length>4000)return toast('That is too long for one job. Shorten it to 4,000 characters.');
      location.assign(box(text));
    });
  }
  function dialog(text,helperId,timed){
    var dlg=el('dialog',{class:'hp-dialog','aria-labelledby':'hpDlgT'});
    var what=el('textarea',{rows:'3',maxlength:'4000','aria-label':'What should be done'});what.value=String(text||'').trim();
    var who=el('select',{'aria-label':'Helper'},el('option',{value:'',text:'My assistant'}));
    var now=el('input',{type:'radio',name:'hpWhen',value:'now'}),plan=el('input',{type:'radio',name:'hpWhen',value:'plan'});
    var time=clock('09:00',[]),msg=el('p',{class:'hint',role:'alert'});
    function show(){time.hidden=!plan.checked}
    now.checked=!(timed||repeats(what.value));plan.checked=!now.checked;show();
    now.addEventListener('change',show);plan.addEventListener('change',show);
    var go=btn('Give it to the helper',function(){
      msg.textContent='';
      return Promise.resolve().then(function(){
        var body={text:what.value,helper_id:who.value};
        if(plan.checked)body.schedule=time.read();
        return ask('POST','/hand',body);
      }).then(function(r){
        dlg.close();
        toast(r.schedule?r.helper.name+' does this '+daysText(r.schedule.days).toLowerCase()+' at '+r.schedule.at+'.':r.helper.name+' is on it.');
        if(here()||!r.schedule)return open(r.schedule?'':r.helper.id);
      }).catch(function(e){msg.textContent=e.message});
    },'primary');
    dlg.append(el('h3',{id:'hpDlgT',text:'Give this to a helper'}),what,
      el('label',{class:'hp-field'},el('span',{text:'Helper'}),who),
      el('div',{class:'hp-when',role:'radiogroup','aria-label':'When'},el('label',{},now,' Now'),el('label',{},plan,' On a schedule')),time,msg,
      el('div',{class:'hp-acts'},go,btn('Cancel',function(){dlg.close()})));
    dlg.addEventListener('close',function(){dlg.remove()});
    document.body.append(dlg);dlg.showModal();
    ask('GET','').then(function(d){
      if(d.state!=='ready')msg.textContent=d.message;
      (d.helpers||[]).forEach(function(h){if(h.name!=='My assistant')who.append(el('option',{value:h.id,text:h.name}));else who.options[0].value=h.id});
      if(helperId)who.value=helperId;
    }).catch(function(e){msg.textContent=e.message});
    // The time written in the sentence fills the clock, unless the person has set it already.
    if(plan.checked&&what.value)ask('POST','/propose',{need:what.value}).then(function(p){
      var r=(p.routines||[]).filter(function(x){return x.yours})[0]||(p.routines||[])[0];
      if(!r||!dlg.isConnected||time.dataset.touched)return;
      if(p.note&&!msg.textContent)msg.textContent=p.note;
      var fresh=clock(r.at,r.days);fresh.hidden=!plan.checked;time.replaceWith(fresh);time=fresh;
    }).catch(function(){});
    time.addEventListener('input',function(){time.dataset.touched='1'});
    return dlg;
  }

  window.AirHelpers={open:open,hand:hand,repeats:repeats,where:where};
  if(window.AirUI)window.AirUI.addMsgAction(function(m,isAi){
    if(isAi||m.kind!=='text'||window.AirUI.shareAcl()||!m.text)return '';
    var r=repeats(m.text)&&!(way&&way.box);
    return '<button type="button" class="msg-fork msg-hand'+(r?' on':'')+'" aria-label="'+(r?'Do this on a schedule':'Give to a helper')+'" title="A helper does this now or on a schedule" onclick="event.stopPropagation();AirHelpers.handMsg('+Number(m.id)+')">'+(r?'Do this on a schedule':'Give to a helper')+'</button>';
  });
  window.AirHelpers.handMsg=function(id){var m=typeof msgById!=='undefined'?msgById[id]:null;return m&&hand(m.text)};
})();
