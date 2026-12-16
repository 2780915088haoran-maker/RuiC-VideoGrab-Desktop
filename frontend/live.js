/* Live recording is independent of the ordinary download queue. */
(() => {
  const form=$('#liveForm'), input=$('#liveLinks'), mode=$('#liveMode'), list=$('#liveList');
  const qualityLabels={OD:'原画',UHD:'超清',HD:'高清',SD:'标清',LD:'流畅'};
  const labels={paused:'已暂停',scheduled:'等待时段',checking:'正在检查',starting:'正在连接',waiting:'等待开播',
    recording:'录制中',saving:'正在归档',stopping:'正在停止',completed:'已录制',error:'需要检查'};
  const active=r=>['starting','recording','saving','stopping'].includes(r.state);
  let data=[], filter='all', revision=0, timer, author='', notice='', loading=false;
  const nodes=new Map();
  function qualities(select) {
    for (const [key,name] of Object.entries(qualityLabels)) select.add(new Option(name,key));
    return select;
  }
  const page=form.closest('.live-page'), add=$('#liveAddToggle'), quality=$('#liveQuality'), times=$('#liveTimes');
  const [startTime,endTime]=times.querySelectorAll('input');
  const message=$('#liveMessage'), field=form.querySelector('.live-field'), clear=$('#liveClear');
  const search=$('#liveSearch'), results=$('#liveResults'), empty=$('#liveEmpty'), filters=$('.live-filters');
  const submit=$('#liveSubmit'), tabs=$('#liveTabs'), choices=[...tabs.querySelectorAll('button')];
  let adding=false,initialized=false;
  qualities(quality);
  function updateSubmit() {
    submit.disabled=loading || !input.value.trim();
    putText(submit.querySelector('span'),adding?'正在添加…':mode.value==='once'?'立即录制':'开始监控');
    form.setAttribute('aria-busy',String(adding));
    input.readOnly=adding;
    clear.hidden=!input.value;
    for (const element of [mode,quality,startTime,endTime,add,clear]) element.disabled=adding;
  }
  function showForm(show) {
    if (show) $('.live-body').scrollTop=0;
    form.inert=!show;
    form.hidden=!show;
    add.setAttribute('aria-expanded',String(show));
    add.querySelector('use').setAttribute('href',show?'#icon-chevron-up':'#icon-plus');
    putText(add.querySelector('span'),show?'收起':'添加直播间');
  }
  function hint(msg='',warn=false) {
    const links=compositionLinks(input.value);
    const scheduled=mode.value==='schedule';
    if (!warn) for (const node of [input,startTime,endTime]) node.removeAttribute('aria-invalid');
    const text=msg || (scheduled
      ? (startTime.value>endTime.value?'跨天监控，结束时间为次日。':'仅在所选时段检查开播。')+'已开始的录制会持续到下播。'
      : mode.value==='once'?'只录当前直播，尚未开播时不等待。'
      : input.value.trim() ? '开播后自动录制，退出软件后暂停监控。'
      : '支持抖音 · 快手 · B站 · 小红书 · 虎牙 · 斗鱼 · TikTok');
    const copy=links.length && !msg ? links.length+' 个链接 · '+text : text;
    if (message.textContent===copy && message.classList.contains('danger')===warn) return;
    message.classList.toggle('danger',warn);
    if (warn) message.replaceChildren(glyph('circle-alert'),copy);
    else message.textContent=copy;
  }
  function modeChanged() {
    const scheduled=mode.value==='schedule';
    times.inert=times.hidden=!scheduled;
    mode.previousElementSibling.querySelector('use').setAttribute('href',
      scheduled?'#icon-clock':mode.value==='once'?'#icon-play':'#icon-radio-live');
    updateSubmit();hint();
  }
  mode.onchange=modeChanged;
  times.oninput=()=>hint();
  input.oninput=()=>{author='';hint();updateSubmit()};
  function pasteRooms(text,append) {
    if (adding) return false;
    const value=compositionLinks(text).join('\n') || text;
    if (insertLinkText(input,value,append)) return true;
    hint('内容过长，请分批添加直播间。已保留原来的输入。',true);
    return false;
  }
  input.onpaste=e=>{
    const text=e.clipboardData?.getData('text/plain');
    if (!text || adding) return;
    if (compositionLinks(text).length || input.value.length+text.length>input.maxLength) {
      e.preventDefault();pasteRooms(text,false);
    }
  };
  input.onfocus=()=>playSymbol(field.querySelector('.link-symbol'));
  field.onclick=e=>{if (!e.target.closest('button')) input.focus()};
  clear.onclick=()=>{input.value='';input.dispatchEvent(new Event('input',{bubbles:true}));input.focus()};
  input.onkeydown=e=>{
    if (e.isComposing || e.key!=='Enter' || e.shiftKey || e.ctrlKey || e.altKey || e.metaKey) return;
    e.preventDefault();
    if (!e.repeat && !loading) form.requestSubmit();
  };
  form.onkeydown=e=>{
    if(e.key==='Escape' && !e.defaultPrevented && !e.isComposing && !adding && !add.hidden && !form.querySelector('select:open')) {
      e.preventDefault(); showForm(false); add.focus({preventScroll:true});
    }
  };
  field.ondragover=e=>{
    if (adding || e.dataTransfer.types.includes('Files') || !e.dataTransfer.types.some(t=>t==='text/uri-list'||t==='text/plain')) return;
    e.preventDefault();e.dataTransfer.dropEffect='copy';field.classList.add('dragging');
  };
  field.ondragleave=e=>{if(!field.contains(e.relatedTarget))field.classList.remove('dragging')};
  field.ondrop=e=>{
    field.classList.remove('dragging');
    e.preventDefault();
    if (adding || e.dataTransfer.types.includes('Files')) return;
    const value=e.dataTransfer.getData('text/uri-list') || e.dataTransfer.getData('text/plain');
    if(value)window.liveUI.paste(value);
  };
  modeChanged();
  add.onclick=()=>{
    showForm(form.hidden);
    if (!form.hidden) input.focus({preventScroll:true});
  };
  function setView(key) {
    const index=choices.findIndex(button=>button.dataset.liveView===key);
    if (index<0) return;
    filter=key;
    choices.forEach((button,i)=>{
      button.setAttribute('aria-selected',String(i===index));
      button.tabIndex=i===index?0:-1;
    });
    results.setAttribute('aria-labelledby',choices[index].id);
    setSegment(tabs,index);
    results.scrollTop=0;
  }
  function choose(key) {setView(key);render()}
  setSegment(tabs,0);
  tabs.onclick=e=>{const key=e.target.closest('button')?.dataset.liveView;if(key) choose(key)};
  tabs.onkeydown=e=>{
    const i=choices.indexOf(e.target);
    if (i<0 || e.altKey || e.ctrlKey || e.metaKey) return;
    const target={ArrowLeft:(i+choices.length-1)%choices.length,ArrowRight:(i+1)%choices.length,Home:0,End:choices.length-1}[e.key];
    if (!Number.isInteger(target)) return;
    e.preventDefault();
    choices[target].focus({preventScroll:true});
    choose(choices[target].dataset.liveView);
  };
  search.oninput=()=>{results.scrollTop=0;render()};
  empty.querySelector('button').onclick=event=>{
    const jump=event.currentTarget.dataset.view;
    if (jump) {choose(jump);choices.find(b=>b.dataset.liveView===jump).focus();}
    else if (search.value.trim()) {search.value='';search.oninput();search.focus();}
    else if (data.length) {choose('all');choices[0].focus();}
    else {showForm(true);input.focus();}
  };
  function closeRoomMenu() {
    if (taskMenuOwner && list.contains(taskMenuOwner)) closeTaskMenu();
  }
  results.addEventListener('scroll',closeRoomMenu,{passive:true});
  $('.live-body').addEventListener('scroll',closeRoomMenu,{passive:true});
  window.addEventListener('resize',closeRoomMenu);
  function action(caption,run,cls='',icon='',title=caption) {
    const b=el('button','live-action archive-glass-button '+cls);
    if (icon) b.append(glyph(icon));
    if (caption) b.append(document.createTextNode(caption));
    if (title) {b.title=title;b.setAttribute('aria-label',title)}
    b.type='button';b.onclick=run;return b;
  }
  function makeRow() {
    const node=el('article','live-row'), icon=el('span','live-icon');
    const copy=el('div','live-copy'), heading=el('h2'), name=el('span'), platform=el('small');
    const detail=el('p'), state=el('span','live-status'), info=el('span','live-info'), note=el('p','live-note');
    const controls=el('div','live-controls');
    icon.setAttribute('aria-hidden','true');
    detail.append(state,info);heading.append(name,platform);copy.append(heading,detail,note);
    node.append(icon,copy,controls);
    return {node,icon,name,platform,state,info,note,controls};
  }
  function roomControls(ui,r,saved) {
    const controls=ui.controls, buttons=[];
    if (!ui.q) {
      ui.picker=el('label','queue-platform live-picker');
      ui.q=qualities(el('select'));
      ui.picker.append(ui.q,quality.nextElementSibling.cloneNode(true));
      ui.q.onchange=()=>command(r.id,'quality',ui.q.value);
    }
    const label='录制画质，'+r.name+(active(r)?'，下次录制生效':'');
    ui.q.setAttribute('aria-label',label);
    ui.picker.title=label;
    if (ui.q.value!==r.quality && !ui.q.matches(':open')) ui.q.value=r.quality;
    const last=saved.get(r.last);
    const signature=[r.state,r.auto,r.temporary,last?.id,r.name].join(':');
    if (ui.signature===signature) return;
    const focused=controls.contains(document.activeElement);
    if (taskMenuOwner && controls.contains(taskMenuOwner)) closeTaskMenu();
    ui.signature=signature;
    const run=verb=>()=>command(r.id,verb);
    const menuItems=[];
    buttons.push(ui.picker);
    if (r.state==='recording') {
      buttons.push(action('停止并保存',run('stop'),'red','square'));
    } else if (r.state==='saving' && r.auto) {
      buttons.push(action('停止监控',run('stop'),'','pause'));
    } else if (r.state==='checking' || r.state==='starting') {
      buttons.push(action(r.state==='starting'?'停止连接':'停止检查',run('stop'),'','square'));
    } else if (!active(r)) {
      if (r.auto) {
        buttons.push(action('立即检查',run('check'),'primary','refresh-cw'));
        menuItems.push({text:'停止监控',icon:'pause',run:run('stop')});
      } else {
        buttons.push(action('开始监控',run('watch'),'primary','radio-live'));
        menuItems.push({text:'立即录制',icon:'play',run:run('once')});
      }
    }
    if (r.temporary && !active(r)) menuItems.push({text:'打开临时文件夹',icon:'folder-open',run:run('folder')});
    if (last) menuItems.push({text:'播放上次录像',icon:'play',run:()=>openWithPlayer(last)},
      {text:'在资源管理器中显示',icon:'folder-open',run:()=>openTaskFolder(last.id)});
    if (!active(r)) menuItems.push('-',{text:'移除直播间',icon:'trash',danger:true,run:run('remove')});
    if (menuItems.length) {
      const more=action('',()=>openTaskMenu(menuItems,more,null,'直播间操作'),'queue-round','more-horizontal',r.name+' 的更多操作');
      more.setAttribute('aria-haspopup','menu');more.setAttribute('aria-expanded','false');
      buttons.push(more);
      ui.node.oncontextmenu=e=>{e.preventDefault();openTaskMenu(menuItems,more,{x:e.clientX,y:e.clientY},'直播间操作')};
    } else ui.node.oncontextmenu=null;
    syncChildren(controls,buttons);
    if (focused && !controls.contains(document.activeElement)) (controls.querySelector('button') || ui.q).focus({preventScroll:true});
  }
  function roomRow(r,saved) {
    let ui=nodes.get(r.id);
    if (!ui) {ui=makeRow();nodes.set(r.id,ui);ui.node.dataset.room=r.id}
    if (ui.node.dataset.state!==r.state) {
      ui.node.dataset.state=r.state;
      const symbol=({error:'circle-alert',paused:'pause',scheduled:'clock',completed:'circle-check',
        saving:'save',stopping:'square',checking:'refresh-cw'})[r.state] || 'radio-live';
      ui.icon.replaceChildren(glyph(symbol));
    }
    putText(ui.name,r.name);ui.name.title=r.name+' · '+r.url;
    putText(ui.platform,PLATFORMS[r.platform]?.label || r.platform);
    putText(ui.state,labels[r.state] || '正在准备');
    const parts=[];
    if (active(r)) {
      if (r.state==='recording' && r.started>0) {
        const seconds=Math.max(0,Math.floor(Date.now()/1000-r.started));
        parts.push([Math.floor(seconds/3600),Math.floor(seconds/60)%60,seconds%60].map(x=>String(x).padStart(2,'0')).join(':'));
      }
      parts.push((r.size/1048576).toFixed(1)+' MB');
    } else if (r.auto && r.start) {
      parts.push(r.start+' – '+(r.start>r.end?'次日 ':'')+r.end);
    }
    const note=r.state==='completed' && r.note==='录制已保存'?'':r.note;
    if (r.title && !note && r.title!==r.name) parts.push(r.title);
    const line=parts.join(' · ');
    putText(ui.info,line);ui.info.title=line;
    putText(ui.note,note || '');ui.note.title=note || '';ui.note.hidden=!note;
    roomControls(ui,r,saved);
    return ui.node;
  }
  function archiveDetails(task) {
    const info = [];
    if (task.wants_gallery) info.push(task.expected_images ? '图集 ' + task.expected_images + ' 张' : '图集');
    if (task.size != null) info.push(fmtSize(task.size));
    const archived = archiveTime(task);
    const stamp = archived || activityTime(task.created_at);
    if (stamp) {
      const date = new Date(stamp);
      info.push((date.getMonth()+1) + ' 月 ' + date.getDate() + ' 日' + (archived ? '归档' : '添加'));
    }
    return info.join(' · ');
  }
  function savedRow(t) {
    const key='file:'+t.id;
    let ui=nodes.get(key);
    if (!ui) {
      ui=makeRow();nodes.set(key,ui);
      ui.node.dataset.state='saved';ui.icon.append(glyph('play'));
      ui.controls.append(action('播放',()=>openWithPlayer(ui.task),'primary','play'),
        action('',()=>saveAs(ui.task),'queue-round','save','另存为'),
        action('',()=>openTaskFolder(t.id),'queue-round','folder-open','在资源管理器中显示'));
      ui.note.hidden=true;
    }
    if (ui.task!==t) {
      ui.task=t;
      const title=taskTitle(t);
      putText(ui.name,title);ui.name.title=title;
      putText(ui.state,taskAuthor(t));putText(ui.info,archiveDetails(t));
    }
    return ui.node;
  }
  const matchesRoom=(entry,q)=>!q || [entry.name,entry.author,entry.url,entry.title,PLATFORMS[entry.platform]?.label]
    .some(value=>value && value.toLowerCase().includes(q));
  function render() {
    const recording=data.filter(r=>r.state==='recording').length;
    const starting=data.filter(r=>r.state==='starting').length;
    const finishing=data.filter(r=>r.state==='saving'||r.state==='stopping').length;
    const watching=data.filter(r=>r.auto&&!active(r)).length;
    const count=$('#navLiveCount');
    count.hidden=!recording&&!starting&&!finishing&&!watching;
    count.classList.toggle('recording',!!recording);
    rollNumber(count.firstElementChild,recording||starting||finishing||watching);
    putText(count.lastElementChild,recording?'个录制中':starting?'个连接中':finishing?'个保存中':'个监控中');
    if(route!=='live')return;
    const saved=currentTransfers().recordings;
    const welcome=!data.length&&!saved.size;
    if (!initialized || page.classList.contains('live-welcome')!==welcome) {
      initialized=true;
      page.classList.toggle('live-welcome',welcome);
      showForm(welcome || !!input.value || form.contains(document.activeElement));
      if (welcome) {search.value='';setView('all')}
      else if (!data.length) setView('saved');
    }
    add.hidden=welcome;
    filters.hidden=results.hidden=welcome;
    const summary=[data.length+' 个直播间',recording && recording+' 个录制中',starting && starting+' 个连接中',finishing && finishing+' 个保存中',watching && watching+' 个监控中'];
    putText($('#liveSummary'),welcome?'':summary.filter(Boolean).join(' · '));
    const alert=$('#liveNotice');
    putText(alert,notice);alert.hidden=!notice;
    const query=search.value.trim().toLowerCase();
    const rooms=data.filter(r=>matchesRoom(r,query)), files=[...saved.values()].filter(t=>matchesRoom(t,query));
    const counts=[rooms.length,rooms.filter(r=>r.auto&&!active(r)).length,rooms.filter(active).length,files.length];
    choices.forEach((b,i)=>{
      rollNumber(b.firstElementChild,counts[i]);
      b.classList.toggle('zero',!counts[i]);
    });
    const shown=filter==='saved'?files.map(savedRow):rooms.filter(r=>filter==='all' ||
      (filter==='active'?active(r):r.auto&&!active(r))).map(r=>roomRow(r,saved));
    const current=new Set(shown);
    for(const [key,ui] of nodes) if (!current.has(ui.node)) {
      if (taskMenuOwner && ui.node.contains(taskMenuOwner)) closeTaskMenu();
      nodes.delete(key);
    }
    const focused=list.contains(document.activeElement);
    syncChildren(list,shown);
    if (focused && !list.contains(document.activeElement)) {
      (welcome?input:choices.find(b=>b.dataset.liveView===filter)).focus({preventScroll:true});
    }
    empty.hidden=shown.length>0 || welcome;
    if (!empty.hidden) {
      const jump=query && rooms.length?'all':query && files.length?'saved':'';
      const [icon,title,help]=jump?['search','当前分类没有匹配项',
        jump==='saved'?'已录制中有 '+files.length+' 条匹配的录像。':'全部直播间中有 '+rooms.length+' 个匹配结果。']:
        query?['search','没有找到匹配的结果','试试其他主播、平台或录像名称。']:({
        all:['radio-live','还没有直播间','添加直播间后，可以在这里查看开播状态。'],
        active:['radio-live','当前没有正在录制的直播','正在录制和保存的直播会显示在这里。'],
        watch:['clock','还没有监控中的直播间','为直播间开启自动录制，开播时就能开始录制。'],
        saved:['list-video','还没有已保存的录像','录制完成后，录像会按主播归档到这里。']
      })[filter];
      const action=empty.querySelector('button');
      empty.querySelector('use').setAttribute('href','#icon-'+icon);
      putText(empty.querySelector('h2'),title);
      putText(empty.querySelector('p'),help);
      action.dataset.view=jump;
      putText(action,jump==='saved'?'查看录像':jump?'查看直播间':query?'清除搜索':data.length?'查看全部':'添加直播间');
      action.hidden=!query && !data.length && !form.hidden;
    }
  }
  // Briefly use quicker local status checks when a stream starts or stops.
  // Don't keep polling at the burst rate on slow networks or long remuxes.
  const changing=r=>['checking','starting','stopping','saving'].includes(r.state);
  let quickUntil=0, snapshot='';
  function accept(response,fromPoll=false) {
    const next=response.rooms || [], message=response.notice || '';
    const fingerprint=JSON.stringify(next);
    if (fromPoll && fingerprint===snapshot && message===notice && !next.some(r=>r.state==='recording')) return;
    snapshot=fingerprint;
    if (next.some((r,i)=>changing(r) && (data[i]?.id!==r.id || data[i]?.state!==r.state)))
      quickUntil=performance.now()+3000;
    const last=new Set(data.map(r=>r.last).filter(Boolean));
    data=next;notice=message;
    if(data.some(r=>r.last && !last.has(r.last))) void refresh();
    render();
  }
  function schedule(){
    clearTimeout(timer);
    let period=data.length?10000:60000;
    if (route==='live') {
      const quick=!notice && performance.now()<quickUntil && data.some(changing);
      period=quick?180:data.some(r=>active(r)||r.state==='checking')?900:4200;
    }
    timer=setTimeout(poll,document.hidden?Math.max(period,12000):period);
  }
  async function poll() {
    if (loading) return;
    clearTimeout(timer);
    const epoch=++revision;
    try {
      const response=await api('/api/live');
      if (epoch===revision) accept(response,true);
    } catch(e) {
      if (epoch===revision && route==='live') {
        notice='暂时无法读取直播状态，正在重试';render();
      }
    } finally {if (epoch===revision) schedule()}
  }
  const inFlight=new Set();
  let lastCommand=Promise.resolve();
  function command(id,verb,quality) {
    if (adding || inFlight.has(id)) return;
    inFlight.add(id);
    const controls=nodes.get(id)?.controls;
    if (controls) {
      controls.setAttribute('aria-busy','true');
      for (const button of controls.children) button.setAttribute('aria-disabled','true');
      const select=controls.querySelector('select');
      if (select) select.disabled=true;
    }
    lastCommand=lastCommand.then(()=>sendCommand(id,verb,quality)).finally(()=>{
      inFlight.delete(id);
      if (controls) {
        controls.removeAttribute('aria-busy');
        for (const button of controls.children) button.removeAttribute('aria-disabled');
        const select=controls.querySelector('select');
        if (select) select.disabled=false;
      }
    });
    return lastCommand;
  }
  async function sendCommand(id,verb,quality) {
    loading=true;revision++;updateSubmit();
    try {
      accept(await api('/api/live/'+id,{action:verb,quality}));
      if(verb==='remove')toast('已移除直播间，已录制的文件会保留');
      if(verb==='quality')toast('已保存画质设置，下次录制生效');
    } catch(e){render();toast(e.message,true)}
    finally {loading=false;updateSubmit();schedule()}
  }
  function invalid(node,msg) {
    node.setAttribute('aria-invalid','true');hint(msg,true);
    if (route==='live' && !form.hidden) {
      node.focus({preventScroll:true});
      if (node===input) alternateMotion(field,'za','zb');
    }
  }
  form.onsubmit=async e=>{
    e.preventDefault();
    if(loading || inFlight.size){hint('正在更新直播间，请稍后再添加',true);return}
    const text=input.value.trim(), scheduled=mode.value==='schedule';
    if (!text) return invalid(input,'请先粘贴直播间链接');
    const links=compositionLinks(text);
    if (!links.length) return invalid(input,'没有识别到直播间链接，请检查粘贴内容');
    if (links.length>100) return invalid(input,'一次最多添加 100 个直播间，当前有 '+links.length+' 个。');
    if (scheduled && (!startTime.value || !endTime.value || startTime.value===endTime.value))
      return invalid(!startTime.value?startTime:endTime,'请选择不同的开始和结束时间');
    adding=loading=true;revision++;updateSubmit();
    try{
      const response=await api('/api/live',{text:links.join('\n'),quality:quality.value,
          auto:mode.value!=='once',name:author,start:scheduled?startTime.value:'',end:scheduled?endTime.value:''});
      input.value='';author='';search.value='';hint();setView('all');accept(response);showForm(false);
      if(response.skipped)toast('已添加 '+response.added+' 个直播间，跳过 '+response.skipped+' 个重复链接');
    } catch(e){
      if (e.status===400 && /链接|网址|平台|直播间地址/.test(e.message)) invalid(input,e.message);
      else hint(e.message,true);
    } finally{
      adding=loading=false;updateSubmit();schedule();
      if (form.hidden && route==='live' && !add.hidden) add.focus({preventScroll:true});
    }
  };
  function isRoom(url) {
    // Only unambiguous room links leave the ordinary work parser.
    let parsed;
    try { parsed=new URL(url); } catch { return false; }
    if (!['https:','http:'].includes(parsed.protocol) || parsed.username || parsed.password || parsed.port || parsed.searchParams.has('modal_id')) return false;
    const path=parsed.pathname.replace(/\/+$/,'');
    switch (parsed.hostname) {
      case 'live.douyin.com':
      case 'www.huya.com': return /^\/[\w.-]+$/.test(path);
      case 'live.bilibili.com':
      case 'www.douyu.com': return /^\/\d+$/.test(path);
      case 'live.kuaishou.com': return /^\/u\/[\w.-]+$/.test(path);
      case 'www.tiktok.com': return /^\/@[\w.-]+\/live$/.test(path);
      default: return false;
    }
  }
  function creatorLink(g){
    const link=profileForGroup(g) || g.sourceUrl || '';
    if(isRoom(link)||/^https?:\/\/(?:www\.douyin\.com\/user\/|v\.douyin\.com\/|www\.xiaohongshu\.com\/user\/profile\/)/i.test(link))return link;
    if(g.platform==='tiktok' && /^https?:\/\/www\.tiktok\.com\/@[\w.-]+\/?$/.test(link))return link.replace(/\/$/,'')+'/live';
    return g.works.find(t=>t.source_kind==='live' && safeLink(t.url))?.url || '';
  }
  window.liveUI={enter(){render();void poll()},render,isRoom,creatorLink,
    paste(text) {
      if (adding) {toast('正在添加直播间，请稍后再粘贴');return;}
      showForm(true);input.focus();
      pasteRooms(text,true);
    },
    prefill(url,name='') {
      if (!url || adding) return false;
      let accepted=false;
      navigate('live',{onEnter:()=>{
        const draft=input.value.trim(), existing=new Set(compositionLinks(draft));
        const extra=compositionLinks(url).filter(link=>!existing.has(link));
        showForm(true);input.focus();
        if (extra.length && !pasteRooms(extra.join('\n'),true)) return;
        if (!draft) {author=name;mode.value='watch';modeChanged();}
        search.value='';choose('all');accepted=true;
        if (draft && !extra.length) hint('链接已在输入框中，录制设置已保留。');
      }});
      return accepted;
    }};
  document.addEventListener('visibilitychange',()=>{if(!document.hidden) void poll()});
  void poll();
})();
