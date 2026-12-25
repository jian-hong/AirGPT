/*
 * The menu profile: "business" shows chat, files, projects, apps and settings; "full"
 * shows everything. The server decides (menu_profile.py) and says so in /api/info; the
 * last answer is kept so the page does not jump on load. Hiding is done in menu.css by
 * the class on <body>; nothing is removed, so the switch works at once.
 *
 * window.AirMenu = { apply, business, set, tiles, questions, areas }
 */
(function(){
  'use strict';
  var KEY='airgpt_menu',now='';
  try{now=localStorage.getItem(KEY)||''}catch(e){}
  if(now!=='full')now='business';

  function paint(){
    if(document.body)document.body.classList.toggle('menu-business',now==='business');
    var c=document.getElementById('setFullMenu');if(c)c.checked=now==='full';
  }
  function apply(m){
    if(m!=='business'&&m!=='full')return;
    var changed=m!==now;now=m;
    try{localStorage.setItem(KEY,m)}catch(e){}
    paint();
    // The home screen is drawn from the profile, so draw it again if it is showing.
    if(changed&&document.getElementById('airgptWelcome')&&typeof showCenterProjects==='function')showCenterProjects({keepSession:true});
  }
  async function set(full){
    var want=full?'full':'business';
    try{
      var r=await window.api('/api/settings',{method:'POST',body:JSON.stringify({menu:want})});
      if(!r.ok)throw 0;
      apply(want);
      if(typeof toast==='function')toast(full?'All tools are in the menu.':'The menu shows the everyday tools.');
    }catch(e){paint();if(typeof toast==='function')toast('Only the PC that runs AirGPT can change this.')}
  }

  var TILES=[
    {id:'attach',kicker:'Files',title:'Ask about a file',body:'Drop in a price list, contract or sales sheet. Totals cover every row.',ico:'i-file-text'},
    {id:'rag',kicker:'Knowledge',title:'Ask all my files',body:'Keep your documents in one place and get answers with sources.',ico:'i-book'},
    {id:'projects',kicker:'Projects',title:'Open projects',body:'Keep the chats for one customer or job together.',ico:'i-folder'},
    {id:'helpers',kicker:'Helpers',title:'Give work to a helper',body:'Say it once. It is done now, or every day at the time you pick.',ico:'i-group'}
  ];
  var QUESTIONS=[
    'Which products sold best last month?',
    'What does this contract say about late payment?',
    'Write a polite reminder for an unpaid invoice.',
    'Turn these notes into a list of who does what.',
    'Compare these two supplier quotes.',
    'Translate this message into Malay and Chinese.',
    'What should I check before I sign this?'
  ];
  window.AirMenu={
    apply:apply,set:set,tiles:TILES,questions:QUESTIONS,
    business:function(){return now==='business'},
    /* Work areas offered in the project list. The two written for engineers stay in the full menu. */
    areas:function(all){return now==='business'?all.filter(function(k){return k==='general'||k==='finance'}):all}
  };
  if(document.body)paint();else document.addEventListener('DOMContentLoaded',paint);
})();
