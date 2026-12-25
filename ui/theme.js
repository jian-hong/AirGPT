/*
 * Which look the page has. Loaded in the head, so the right ground is there before the first picture of the page.
 * "auto" is how this computer is set, the same as in Netie Crew, and what a new browser starts with.
 *
 * window.AirTheme = { chosen(), shown(name), put(name) }
 */
(function(){
  'use strict';
  var CLASS={dark:'theme-dark',light:'theme-light',classyblack:'theme-classyblack',glass:''};
  var system=window.matchMedia?window.matchMedia('(prefers-color-scheme: light)'):null;
  function known(name){return Object.prototype.hasOwnProperty.call(CLASS,name)}
  function chosen(){try{var t=localStorage.getItem('airgpt_theme');return known(t)?t:'auto'}catch(e){return 'auto'}}
  function shown(name){return known(name)?name:system&&system.matches?'light':'dark'}
  function put(name){
    var now=shown(name),body=document.body,bar=document.getElementById('netieSwitch'),meta=document.querySelector('meta[name="theme-color"]');
    body.classList.remove('theme-dark','theme-classyblack','theme-light');
    if(CLASS[now])body.classList.add(CLASS[now]);
    if(bar)bar.setAttribute('look',now==='light'?'light':'dark');
    if(meta)meta.content=getComputedStyle(body).getPropertyValue('--bg').trim()||meta.content;
    return now;
  }
  if(system&&system.addEventListener)system.addEventListener('change',function(){if(chosen()==='auto')put('auto')});
  window.AirTheme={chosen:chosen,shown:shown,put:put};
})();
