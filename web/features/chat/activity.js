'use strict';
// Native clocks are epoch milliseconds or ISO instants with an explicit zone.
// Missing historical evidence stays missing; never substitute receipt/wall time.
function chatMessageDate(value){
  if(typeof value==='number'&&Number.isFinite(value)&&value>0)return new Date(value);
  if(typeof value==='string'&&/^\d{4}-\d\d-\d\dT.*(?:Z|[+-]\d\d:\d\d)$/.test(value))return new Date(value);
  return null;
}
function chatListTime(value){
  const date=chatMessageDate(value);if(!date||!Number.isFinite(date.getTime()))return '';
  const pad=n=>String(n).padStart(2,'0');
  return pad(date.getHours())+':'+pad(date.getMinutes())+' '+pad(date.getMonth()+1)+'/'+pad(date.getDate());
}
function renderChatMessageTime(container,value,now=new Date()){
  const date=chatMessageDate(value);if(!date||!Number.isFinite(date.getTime()))return;
  const locale=typeof BridgeI18n==='undefined'?'ko-KR':BridgeI18n.locale();
  const clock=[date.getHours(),date.getMinutes()].map(n=>String(n).padStart(2,'0')).join(':');
  const sameYear=date.getFullYear()===now.getFullYear(),sameDay=sameYear&&date.getMonth()===now.getMonth()&&date.getDate()===now.getDate();
  const prefix=sameDay?'':new Intl.DateTimeFormat(locale,{...(sameYear?{}:{year:'numeric'}),month:'numeric',day:'numeric'}).format(date)+' ';
  const time=document.createElement('time');time.className='message-time';time.dateTime=date.toISOString();time.textContent=prefix+clock;
  time.title=new Intl.DateTimeFormat(locale,{year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit',hourCycle:'h23',timeZoneName:'short'}).format(date);
  time.setAttribute('aria-label',time.title);container.append(time);
}
function chatTurnStopped(status){return ['failed','interrupted','cancelled','canceled'].includes(status);}
function dismissibleChatNotice(notice,scope){
  const close=document.createElement('button');close.type='button';close.className='plain chat-notice-close';close.textContent='×';
  let dismissed=null,hidden=notice.hidden;
  const key=()=>JSON.stringify([scope(),[...notice.childNodes].filter(node=>node!==close&&node.nodeName!=='BUTTON')
    .map(node=>node.textContent).join('').trim()]);
  const refresh=()=>{
    if(notice.hidden&&!hidden)dismissed=null;
    hidden=notice.hidden;
    const current=key();
    if(dismissed!==current){dismissed=null;delete notice.dataset.noticeDismissed;}
    const label=typeof BridgeI18n==='undefined'?'关闭提示':BridgeI18n.t('关闭提示');
    if(close.getAttribute('aria-label')!==label)close.setAttribute('aria-label',label);
    if(!notice.hidden&&close.parentElement!==notice)notice.append(close);
  };
  close.onclick=()=>{dismissed=key();notice.dataset.noticeDismissed='true';};
  notice.classList.add('chat-notice-dismissible');
  new MutationObserver(refresh).observe(notice,{childList:true,subtree:true,characterData:true,attributes:true,attributeFilter:['hidden']});
}
function chatTurnCompletionLabel(turn,{live=false,now=Date.now()}={}){
  const t=source=>typeof BridgeI18n==='undefined'?source:BridgeI18n.t(source);
  if(chatTurnStopped(turn.status))return t(turn.status==='failed'?'运行失败':'已停止');
  if(!['completed','inProgress'].includes(turn.status))return '';
  const done=turn.status==='completed';
  const start=chatMessageDate(turn.start),end=chatMessageDate(done?turn.end:live?now:turn.answerAt);
  if(!start||!end||!Number.isFinite(start.getTime())||!Number.isFinite(end.getTime())||end<start)return done?t('已完成'):'';
  const seconds=Math.floor((end-start)/1000),hours=Math.floor(seconds/3600),minutes=Math.floor(seconds/60)%60;
  const doneLabel=hours?'已完成，用时 {hours} 小时 {minutes} 分钟 {seconds} 秒':minutes?'已完成，用时 {minutes} 分钟 {seconds} 秒':'已完成，用时 {seconds} 秒';
  const liveLabel=hours?'用时 {hours} 小时 {minutes} 分钟 {seconds} 秒':minutes?'用时 {minutes} 分钟 {seconds} 秒':'用时 {seconds} 秒';
  return t(done?doneLabel:liveLabel).replace('{hours}',hours).replace('{minutes}',minutes).replace('{seconds}',seconds%60);
}
// One display clock for visible, verified running turns. It never polls the
// gateway, advances a cached/offline turn, or changes the native start instant.
const chatTurnClocks=(()=>{
  const controls=new Map();let timer,installed=false;
  const visible=()=>!globalThis.document?.hidden&&globalThis.window?.BridgeChatForeground!==false&&
    globalThis.navigator?.onLine!==false&&!globalThis.window?.OfflineChatReader?.enabled;
  const tick=()=>{
    clearTimeout(timer);timer=null;
    for(const [node,update] of controls){if(!node.isConnected)controls.delete(node);else if(visible())update();}
    if(controls.size&&visible())timer=setTimeout(tick,1000);
  };
  return (node,update)=>{
    if(update)controls.set(node,update);else controls.delete(node);
    if(!installed&&globalThis.document?.addEventListener){
      installed=true;document.addEventListener('visibilitychange',tick);
      for(const name of ['bridge-chat-foreground','online','offline','pageshow','pagehide'])window.addEventListener(name,tick);
    }
    if(!timer&&controls.size&&visible()&&typeof setTimeout==='function')timer=setTimeout(tick,1000);
  };
})();
function chatMessageHeading(row,agent){
  const t=source=>typeof BridgeI18n==='undefined'?source:BridgeI18n.t(source);
  if(row.role==='user')return t('你');
  if(row.role==='error')return t('执行错误');
  const model=typeof row.model==='string'?row.model.trim():'',effort=typeof row.effort==='string'?row.effort.trim():'';
  const label=model?[model,effort&&!/^(none|off|disabled|false|0|关闭|无)$/i.test(effort)?effort:''].filter(Boolean).join(' '):'';
  return [agent,label].filter(Boolean).join(' · ');
}
function chatProcessPagerLabel(row){
  const t=source=>typeof BridgeI18n==='undefined'?source:BridgeI18n.t(source);
  if(row.pageOffline)return t('本机仅保存了部分内容');
  if(row.pageSlow)return t('正在读取中间过程…')+' · '+t('重试');
  return t(row.pageLoading?'正在读取中间过程…':row.pageError?'读取失败，点击重试':row.pageDirection==='earlier'?'加载更早过程':'加载后续过程');
}
function renderChatPartialOfflineNote(){
  const node=document.createElement('p');node.className='muted';node.textContent=BridgeI18n.t('本机仅保存了部分内容');
  return node;
}
function renderChatProcessPager(row,activate){
  const waiting=row.pageOffline||row.pageLoading&&!row.pageSlow;
  const node=document.createElement(waiting?'span':'button');
  node.textContent=chatProcessPagerLabel(row);
  if(waiting){node.className='muted timeline-row chat-process-page';node.setAttribute('role','status');return node;}
  node.type='button';node.className='plain timeline-row chat-process-page';
  node.onclick=()=>activate(row.processKey,row.pageDirection);
  return node;
}
function chatFinalAnswer(row){
  return row.role==='assistant'&&(row.phase==='final_answer'||row.forkable===true&&row.phase!=='commentary')&&
    (row.text?.trim()||row.attachments?.length);
}
// Use native turn and answer identities. Missing evidence keeps the flat rows visible.
function chatTurnProcessRow(row){
  return !row.fileSummary&&(row.role==='user'&&row.interaction==='response'||row.role==='activity'||row.role==='fileChanges'||chatActivityKind(row)==='reasoning'||
    row.role==='assistant'&&row.phase==='commentary');
}
function chatNodesWithTurnCompletions(container,nodes,rows,{viewport,following=true,onDisclosure,live=false,activityGroupFor}={}){
  const turns=new Map(),nodeByKey=new Map(nodes.map(node=>[node.dataset.key,node])),managed=new Set();
  const nodeForKey=key=>nodeByKey.get(key)||activityGroupFor?.(key);
  for(const [index,row] of rows.entries()){
    const key=String(row.key??row.id??index);
    if(row.turnId===undefined||row.turnId===null||row.turnId==='history'||row.turnCompletionKnown===false&&row.turnStatus!=='inProgress')continue;
    const id=String(row.turnId),turn=turns.get(id)||{id,rows:[]};
    turn.last=key;turn.rows.push({row,key,index});
    if(row.turnStatus)turn.status=row.turnStatus;
    if(row.turnStartedAt!==undefined)turn.start=row.turnStartedAt;
    if(row.turnCompletedAt!==undefined)turn.end=row.turnCompletedAt;
    if(row.turnError||row.role==='error'&&row.text)turn.error=String(row.turnError||row.text).slice(0,500);
    if(chatFinalAnswer(row)){
      turn.answerKey=key;turn.answerIndex=index;turn.answerAt=row.timestamp;
    }
    turns.set(id,turn);
  }
  const existing=new Map([...container.children].map(node=>[node.dataset.key,node]));
  const before=new Map(),after=new Map(),outcomes=new Set();
  for(const turn of turns.values()){
    const process=turn.rows.filter(({row,index})=>chatTurnProcessRow(row)&&
      (turn.answerIndex===undefined||index<turn.answerIndex));
    for(const {row} of process)if(row.kind==='syncProcessPage')(turn.processKeys??=new Set()).add(row.processKey);
    if(turn.status==='completed'&&!process.length)continue;
    const running=turn.status==='inProgress',stopped=chatTurnStopped(turn.status);
    const locate=running&&!!turn.answerKey&&process.length>0;
    const duration=chatTurnCompletionLabel(turn,{live});
    const runningLabel=typeof BridgeI18n==='undefined'?'正在思考与执行…':BridgeI18n.t('正在思考与执行…');
    let label=running&&process.length?((live||locate)&&duration||runningLabel):duration;
    if(!label)continue;
    const key='turn-completion:'+turn.id;
    const foldable=process.length>0&&(turn.status==='completed'&&!!turn.answerKey||stopped&&!turn.answerKey);
    const control=existing.get(key)||document.createElement('button');
    const previous=control.__chatTurn;
    const wasOpen=previous?control.getAttribute('aria-expanded')!=='false':null;
    const finished=previous?.status==='inProgress'&&turn.status==='completed';
    control.type='button';control.className='chat-turn-completion';control.dataset.key=key;control.__chatTurn=turn;
    control.classList.toggle('chat-turn-locator',locate);
    if(control.__chatAnswer!==turn.answerKey||running)control.__chatProcessOpen=undefined;
    control.__chatAnswer=turn.answerKey;
    const processNodes=[...new Set(process.map(({key})=>nodeForKey(key)).filter(Boolean))];
    for(const node of processNodes)managed.add(node);
    let outcome;
    if(stopped&&!turn.answerKey&&process.length){
      const tail=process.findLast(({row,key})=>{
        const node=nodeForKey(key);
        return row.kind!=='syncProcessPage'&&node&&!node.hidden;
      })||process.at(-1);
      const error=turn.rows.findLast(({row})=>row.role==='error'&&row.text?.slice(0,500)===turn.error);
      const native=error&&nodeByKey.get(error.key),key='turn-outcome:'+turn.id;
      outcome=native||existing.get(key)||document.createElement('p');
      if(!native){
        outcome.dataset.key=key;
        const text=turn.error||label;
        if(outcome.textContent!==text)outcome.textContent=text;
      }
      outcome.classList.add('chat-turn-outcome');outcomes.add(outcome);managed.add(outcome);
      after.set(nodeForKey(tail.key)?.dataset.key??tail.key,outcome);
    }
    const selected=document.getSelection?.();
    const selecting=selected&&!selected.isCollapsed&&processNodes.some(node=>(existing.get(node.dataset.key)||node).contains(selected.anchorNode));
    const region=finished&&!following&&viewport?.getBoundingClientRect();
    const reading=region&&processNodes.some(node=>{
      const prior=existing.get(node.dataset.key);
      if(!prior||prior.hidden)return false;
      const rect=prior.getBoundingClientRect();
      return rect.bottom>region.top&&rect.top<region.bottom;
    });
    if(selecting||reading)control.__chatProcessOpen=true;
    if(finished&&(reading||selecting))control.__chatRetained=true;
    const update=()=>{
      const open=!foldable||(control.__chatProcessOpen??stopped);
      for(const node of processNodes)node.classList.toggle('chat-process-collapsed',!open);
      outcome?.classList.toggle('chat-process-collapsed',!open);
      control.disabled=!foldable&&!locate;
      if(foldable)control.setAttribute('aria-expanded',String(open));else control.removeAttribute('aria-expanded');
      const text=label+(foldable?(open?' ▴':' ▾'):locate?' ▾':'');
      if(control.textContent!==text)control.textContent=text;
      if(control.getAttribute('aria-label')!==label)control.setAttribute('aria-label',label);
      return open;
    };
    const toggle=open=>{
      control.__chatProcessOpen=open;control.__chatRetained=false;update();
      if(open)for(const node of processNodes)node.ontoggle?.();
      onDisclosure?.(turn.id,open);
    };
    control.__chatCollapse=()=>toggle(false);
    control.onclick=()=>{
      if(locate){processNodes.find(node=>!node.hidden)?.scrollIntoView({block:'start'});return;}
      toggle(!(control.__chatProcessOpen??stopped));
    };
    const open=update();
    chatTurnClocks(control,running&&live?()=>{label=chatTurnCompletionLabel(turn,{live:true})||runningLabel;update();}:null);
    // 최종 답변이 나중에 오면 상태가 같아도 기록이 접히거나 다시 보일 수 있다.
    // 사용자가 선택한 펼침 상태는 뒤늦게 추가되거나 교체된 묶음에도 적용한다.
    const added=control.__chatProcessOpen!==undefined&&turn.processKeys&&
      [...turn.processKeys].some(key=>!previous?.processKeys?.has(key));
    if(wasOpen!==null&&(wasOpen!==open||added))onDisclosure?.(turn.id,open);
    if(processNodes.length)before.set(processNodes[0].dataset.key,control);
    else after.set(nodeForKey(turn.last)?.dataset.key??turn.last,control);
  }
  for(const node of nodes){
    if(!managed.has(node))node.classList?.remove('chat-process-collapsed');
    if(!outcomes.has(node))node.classList?.remove('chat-turn-outcome');
  }
  const result=[];
  for(const node of nodes){
    if(before.has(node.dataset.key))result.push(before.get(node.dataset.key));
    if(!outcomes.has(node))result.push(node);
    if(after.has(node.dataset.key))result.push(after.get(node.dataset.key));
  }
  return result;
}
function chatFollowsLatest(viewport){
  return viewport.scrollHeight-viewport.scrollTop-viewport.clientHeight<110;
}
function chatShouldSlideHistory(count,following){
  return following&&count>240&&document.getSelection?.()?.isCollapsed!==false;
}
function captureChatScrollAnchor(viewport,container,accept=()=>true){
  const top=viewport.getBoundingClientRect().top;
  let anchor=null,visible=false;
  for(const node of container.children){
    if(node.hidden||node.dataset.key===undefined||node.classList?.contains('chat-turn-completion')||node.classList?.contains('chat-turn-outcome')||node.classList?.contains('chat-process-collapsed')||!accept(node))continue;
    const rect=node.getBoundingClientRect();
    if(visible){
      if(rect.top>=top+viewport.clientHeight)break;
      if(rect.height>0)(anchor.neighbors??=[]).push({key:node.dataset.key,offset:rect.top-top});
      if(anchor.neighbors?.length>=3)break;
      continue;
    }
    anchor={key:node.dataset.key,offset:rect.top-top};
    visible=rect.bottom>top;
    if(visible&&rect.top<top&&node.classList?.contains('message')){
      // 긴 답변 안에서 위쪽 이미지의 높이가 바뀌면 같은 문단을 기준으로 복원한다.
      const blocks=node.querySelectorAll('p,pre,li,tr,h1,h2,h3,h4');
      for(let i=0;i<blocks.length;i++){
        const block=blocks[i].getBoundingClientRect();
        if(block.bottom<=top||!block.height)continue;
        if(block.top<top+viewport.clientHeight)anchor.block={index:i,offset:block.top-top};
        break;
      }
    }
  }
  return anchor;
}
function restoreChatScrollAnchor(viewport,node,anchor){
  if(!node||node.hidden||!anchor)return false;
  if(anchor.block){
    const block=node.querySelectorAll('p,pre,li,tr,h1,h2,h3,h4')[anchor.block.index];
    if(block?.getBoundingClientRect().height)return restoreChatScrollAnchor(viewport,block,anchor.block);
  }
  viewport.scrollTop+=node.getBoundingClientRect().top-viewport.getBoundingClientRect().top-anchor.offset;
  return true;
}
function chatActivityDetails(node){
  return node?.tagName==='DETAILS'&&!node.classList?.contains('computer-use')?node:node?.querySelector('details.activity');
}
function captureChatActivityState(node){
  const details=chatActivityDetails(node);
  if(!details)return null;
  const body=details.querySelector('.activity-body');
  const state={open:details.open,top:body?.scrollTop||0,left:body?.scrollLeft||0};
  if(details!==node&&node.tagName==='DETAILS')state.outerOpen=node.open;
  return state;
}
function restoreChatActivityState(node,state){
  if(!state)return;
  const details=chatActivityDetails(node);
  if(!details)return;
  if(details!==node&&node.tagName==='DETAILS')node.open=state.outerOpen??state.open;
  details.open=state.open;
  if(state.open)details.__loadActivityBody?.();
  const body=details.querySelector('.activity-body');
  if(body){body.scrollTop=state.top;body.scrollLeft=state.left;}
}
// Desktop adapters already delivered bounded native pages. Reuse that text
// only when the reader opens the activity; do not build hidden output bodies.
function deferChatActivityBody(details,body,text){
  details.__loadActivityBody=()=>{if(body.textContent!==text)body.textContent=text;};
  details.addEventListener('toggle',()=>{if(details.open)details.__loadActivityBody();});
}
function renderChatFileSummary(content,row,onFile){
  const translate=source=>typeof BridgeI18n==='undefined'?source:BridgeI18n.t(source),heading=content.children[0];
      content.classList.add('edited-files-card');
      heading.replaceChildren();
      const label=document.createElement('span');label.className='edited-files-label';label.textContent=translate('已编辑 {count} 个文件').replace('{count}',row.fileSummary.count);
      const stats=document.createElement('span');stats.className='edited-files-stats';
      const added=document.createElement('span');added.className='edited-files-added';added.textContent='+'+row.fileSummary.added;
      const removed=document.createElement('span');removed.className='edited-files-removed';removed.textContent='−'+row.fileSummary.removed;
      stats.append(added,removed);heading.append(label);
      if(row.fileSummary.basis==='recorded'){
        const basis=document.createElement('small');basis.className='edited-files-basis';basis.textContent=translate('累计修改');heading.append(basis);
      }
      heading.append(stats);
      const list=document.createElement('ul');list.className='edited-files-list';
      for(const file of row.fileSummary.files){
        const item=document.createElement('li'),path=document.createElement(onFile?'button':'span'),counts=document.createElement('span');
        if(onFile){path.type='button';path.onclick=()=>onFile(file.path);}
        path.textContent=file.path;path.className='edited-files-path';counts.textContent='+'+file.added+' −'+file.removed;counts.className='edited-files-stats';item.append(path,counts);list.append(item);
        if(onFile)path.classList.add('plain');
      }
      content.append(list);
}
// Classification is presentation-only: a user supplement stays a user message.
function chatActivityKind(row){
  if(row.fileSummary||row.role==='fileChanges')return '';
  if(row.role==='user')return row.interaction==='response'?'tool':'';
  if(row.role==='reasoning'||row.kind==='reasoning')return 'reasoning';
  return row.role==='activity'?'tool':'';
}
function chatPlainActivityLabel(row){
  const t=source=>typeof BridgeI18n==='undefined'?source:BridgeI18n.t(source);
  if(row.interaction==='response')return t('已回答问题');
  if(chatActivityKind(row)==='reasoning')return t('思考摘要');
  const text=(row.text||'').split('\n')[0];
  if(row.activityFiles?.length)return t('已编辑')+' '+row.activityFiles.map(file=>file.path).join('、');
  if(row.kind==='commandExecution'&&text)return t('已运行')+' '+text;
  if(['fileChange','FileChange'].includes(row.kind)&&text)return t('已编辑')+' '+text;
  return t(row.title||'执行过程');
}
function renderChatActivityLabel(heading,row){
  heading.replaceChildren();
  const label=document.createElement('span');label.className='chat-activity-text';
  label.textContent=chatActivityLabel(row);label.title=label.textContent;
  if(row.activityFiles?.length){
    label.replaceChildren(typeof BridgeI18n==='undefined'?'已编辑 ':BridgeI18n.t('已编辑')+' ');
    for(const [index,file] of row.activityFiles.entries()){
      if(index)label.append('、');
      const path=document.createElement('span');path.className='chat-activity-file';path.textContent=file.path;label.append(path);
    }
    const stats=document.createElement('span');stats.className='chat-activity-stats';
    stats.textContent='+'+row.activityFiles.reduce((sum,file)=>sum+file.added,0)+' −'+row.activityFiles.reduce((sum,file)=>sum+file.removed,0);
    heading.append(label,stats);
  }else heading.append(label);
}
// One history gesture backfills bounded native rows until ordinary dialogue appears.
// Native pages stay bounded; collect before rendering once, preserving a manual
// continuation after four pages or a transport failure.
async function readChatHistoryBatch(read,before,{known=new Set(),current=()=>true}={}){
  const pages=[],seen=new Set();let cursor=before;
  for(let count=0;count<4;count++){
    let page;
    try{page=await read(cursor);}catch(error){return current()?{pages,error}:{pages:[],cancelled:true};}
    if(!current())return {pages:[],cancelled:true};
    if(page.reset||pages.length&&page.epoch!==pages[0].epoch)return {pages:[],reset:page};
    if(page.hasMore&&(!page.rows.length||page.before===cursor||seen.has(page.before)))return {pages,stalled:true};
    pages.push(page);seen.add(page.before);
    if(!page.hasMore||page.rows.some(row=>!known.has(row.key??row.id)&&!chatActivityKind(row)))break;
    cursor=page.before;
  }
  return {pages};
}
// Stable row keys are local to this conversation container. Do not detach
// unchanged rows: even reattaching the same node resets nested scroll areas.
function syncChatMessageNodes(container,nodes){
  const previous=new Map([...container.children].filter(node=>node.dataset.key!==undefined).map(node=>[node.dataset.key,node]));
  const reading=new Map(),wanted=new Set(nodes);
  for(const node of nodes){
    const old=previous.get(node.dataset.key);
    if(old&&old!==node)reading.set(node,captureChatActivityState(old));
  }
  for(const node of [...container.children])if(!wanted.has(node))node.remove();
  let position=container.firstChild;
  for(const node of nodes){
    if(node===position)position=position.nextSibling;
    else{
      if(!reading.has(node))reading.set(node,captureChatActivityState(node));
      container.insertBefore(node,position);
    }
  }
  // Restore only changed/moved rows, after their new layout exists. Browsers
  // clamp offsets naturally when an updated activity becomes shorter.
  for(const [node,state] of reading)restoreChatActivityState(node,state);
}
// 원본 종류와 turn 경계로만 묶는다. 번역된 제목이나 명령 내용으로
// 종류를 추측하지 않으며, 이미지와 확인이 필요한 항목은 독립 행이다.
function chatActivityGroupKind(row){
  if(row.role==='activity'&&['imageView','ImageView'].includes(row.kind))return 'images';
  if(!['activity','fileChanges'].includes(row.role)||row.attachments?.length||['denied','declined'].includes(row.status)||row.approvalReview?.status==='denied')return null;
  // 컴퓨터 사용은 첨부 유무와 관계없이 호출 제목에서 바로 열 수 있어야 한다.
  if(row.fileSummary||row.computerUse||row.activityCard)return null;
  if(row.role==='fileChanges')return 'files';
  switch(row.kind){
    case 'commandExecution':return 'commands';
    case 'fileChange':case 'FileChange':case 'fileChanges':return 'files';
    case 'webSearch':return 'web';
    case 'mcpToolCall':case 'dynamicToolCall':case 'storedToolEvent':return 'tools';
    default:return null;
  }
}
function groupChatActivityRows(rows,{includeReasoning=false}={}){
  const units=[];let pending=[];
  const flush=()=>{if(pending.length){units.push({kind:pending.length>1?'group':'standalone',rows:pending});pending=[];}};
  for(const row of rows){
    if(row.kind==='reasoning'&&!includeReasoning||row.kind==='automaticApprovalReview'&&(row.reviewLinked||row.approvalReview?.status==='approved'))continue;
    if(!chatActivityGroupKind(row)){flush();units.push({kind:'standalone',rows:[row]});continue;}
    if(pending.length&&(pending[0].turnId!==row.turnId||(chatActivityGroupKind(pending[0])==='images')!==(chatActivityGroupKind(row)==='images')))flush();
    pending.push(row);
  }
  flush();return units;
}
function chatCommandFirstLine(row){
  return row.kind==='commandExecution'&&typeof row.text==='string'?row.text.split(/[\r\n\u2028\u2029]/,1)[0].trim():'';
}
const chatCommandLabels={
  command:'Ran commands',read:'Read files',listFiles:'Listed directory contents',
  readSkill:'Read skills',search:'Searched workspace files'
};
function chatCommandActivityTypes(row){
  const actions=Array.isArray(row.commandActions)?row.commandActions.filter(action=>Object.hasOwn(chatCommandLabels,action)):[];
  return actions.length?actions:['command'];
}
// 묶음은 표시만 담당한다. 각 행의 노드·상세 조회·읽기 상태는 기존
// 타임라인에 남기고, 과거 페이지가 앞에 붙어도 같은 묶음을 재사용한다.
class ChatActivityGroups {
  constructor(onDisclosure=()=>{}){this.onDisclosure=onDisclosure;this.groups=new Map();this.members=new Map();this.previous=new Map();this.serial=0;}
  clear(){this.groups.clear();this.members.clear();this.previous.clear();}
  anchorNode(key){const group=this.groups.get(key);return group&&!group.node.hidden?group.summary:null;}
  rows(key){return this.groups.get(key)?.rows;}
  sync(container,entries,{includeReasoning,arrange}={}){
    const byKey=new Map(entries.map(entry=>[entry.row.key,entry])),reading=new Map();
    for(const {row,node} of entries)reading.set(node,captureChatActivityState(this.previous.get(row.key)||node));
    const groups=new Map(),members=new Map(),nodes=[];
    for(const unit of groupChatActivityRows(entries.map(entry=>entry.row),{includeReasoning})){
      const items=unit.rows.map(row=>byKey.get(row.key));
      if(unit.kind==='standalone'){nodes.push(items[0].node);continue;}
      let group=unit.rows.map(row=>this.members.get(row.key)).find(group=>group&&!groups.has(group.node.dataset.key));
      if(!group){
        const node=document.createElement('details'),summary=document.createElement('summary'),body=document.createElement('div');
        node.className='activity-group timeline-row';node.dataset.activityGroup='true';
        // 나중에 설명이 끼어 묶음이 나뉘어도 기존 묶음과 키가 겹치지 않는다.
        node.dataset.key='activity-group:'+unit.rows[0].key+':'+(++this.serial);
        summary.dataset.key=node.dataset.key;body.className='activity-group-items';
        const label=document.createElement('span'),count=document.createElement('small');label.className='activity-group-label';count.className='activity-group-count';
        summary.append(label,count);node.append(summary,body);
        // 이미 개별 출력을 읽던 중 묶음이 생기면 그 내용을 숨기지 않는다.
        node.open=items.some(({row,node})=>this.members.get(row.key)?.node.open??reading.get(node)?.open);
        summary.addEventListener('click',()=>this.onDisclosure(summary));
        // 접힌 동안 바뀐 출력은 목록을 다시 펼쳐 실제로 드러날 때 읽는다.
        node.ontoggle=()=>{
          if(node.open&&node.isConnected&&!node.hidden&&!node.classList.contains('chat-process-collapsed')){
            for(const child of body.children)child.ontoggle?.();
          }
        };
        group={node,summary,body,label,count};
      }
      group.rows=unit.rows;groups.set(group.node.dataset.key,group);
      for(const {row,node} of items){
        members.set(row.key,group);
        // Native turn visibility now belongs to the whole group.
        node.classList.remove('chat-process-collapsed');
      }
      const visible=items.filter(({node})=>!node.hidden),labels={...chatCommandLabels,files:'Edited files',web:'Searched the web',tools:'Tool activity',images:'Viewed images',review:'Automatic approval review'};
      const types=[...new Set(visible.flatMap(({row})=>{
        const kind=chatActivityGroupKind(row);
        return kind==='commands'?chatCommandActivityTypes(row):[kind];
      }))];
      const active=visible.some(({row})=>row.status==='inProgress');
      const reviewing=visible.some(({row})=>row.approvalReview?.status==='inProgress');
      const text=types.map(kind=>BridgeI18n.t(labels[kind])).join(' · ')+(reviewing?'ㆍ'+BridgeI18n.t('Auto-review in progress'):active?BridgeI18n.t('· 진행중'):'');
      if(group.label.textContent!==text)group.label.textContent=text;
      group.summary.title=text;group.count.textContent=String(visible.length);
      group.count.title=BridgeI18n.t('{count} activities').replace('{count}',visible.length);
      group.summary.setAttribute('aria-label',text+' · '+group.count.title);
      group.node.hidden=!visible.length;
      syncChatMessageNodes(group.body,items.map(({node})=>node));nodes.push(group.node);
    }
    // 묶음 안 명령은 첫 줄만 보여 주고, 전체 명령/출력은 기존 개별
    // details를 펼칠 때 읽는다. 빈 첫 줄을 출력 내용으로 대체하지 않는다.
    for(const {row,node} of entries){
      if(row.kind!=='commandExecution')continue;
      const heading=node.firstElementChild,nested=members.has(row.key),first=chatCommandFirstLine(row);
      node.classList.toggle('grouped-command',nested);
      const command=first&&(nested||row.approvalReview)?first:'';
      const text=command?command+chatActivityStateSuffix(row):chatActivityLabel(row);
      if(heading.textContent!==text)heading.textContent=text;
      decorateChatActivity(node,row,heading,command);
    }
    const ordered=arrange?arrange(nodes,key=>members.get(key)?.node):nodes;
    syncChatMessageNodes(container,ordered);
    // 분할·병합 중 다른 컨테이너로 옮긴 행도 새 레이아웃에서 복원한다.
    for(const [node,state] of reading)restoreChatActivityState(node,state);
    this.groups=groups;this.members=members;this.previous=new Map(entries.map(({row,node})=>[row.key,node]));
  }
}
// All chat surfaces render native task evidence through this shared indicator.
// 일반 텍스트 상태줄에서는 굵게 구분자만 지운 뒤 마지막 유효 줄을 선택한다.
function chatLastNonEmptyLine(value){return typeof value==='string'?value.split(/[\r\n\u2028\u2029]+/).map(line=>line.replaceAll('**','').trim()).filter(Boolean).at(-1)||'':'';}
function chatLatestReasoning(messages=[]){
  for(let index=messages.length-1;index>=0;index--){const message=messages[index];if(message.role==='user')break;if(message.role==='reasoning'||message.kind==='reasoning'){const line=chatLastNonEmptyLine(message.text);if(line)return line;}}
  return '';
}
const chatReviewLabels={inProgress:'Auto-review in progress',denied:'Auto-review denied',aborted:'Auto-review stopped',timedOut:'Auto-review timed out',unknown:'Review status unavailable'};
const chatExecutionLabels={running:'Tool running',succeeded:'Tool succeeded',completed:'Tool completed',failed:'Tool failed',interrupted:'Tool interrupted',declined:'Tool declined'};
const chatToolKinds=new Set(['commandExecution','fileChange','FileChange','mcpToolCall','dynamicToolCall','storedToolEvent']);
// 검토 통과는 실행 성공의 증거가 아니다. 실행 중/실패/중단은 원본
// 도구 상태로 판단하고, 성공 표시는 종료 코드 0 또는 명시적 success만 쓴다.
function chatToolExecutionState(row){
  if(!chatToolKinds.has(row.kind))return '';
  if(['declined','denied'].includes(row.status))return 'declined';
  if(['interrupted','cancelled'].includes(row.status))return 'interrupted';
  if(row.status==='failed'||row.success===false||Number.isInteger(row.exitCode)&&row.exitCode!==0)return 'failed';
  if(row.status==='inProgress')return 'running';
  if(row.exitCode===0||row.success===true)return 'succeeded';
  return row.status==='completed'?'completed':'';
}
function chatActivityStateSuffix(row){
  const review=row.approvalReview?.status,result=chatToolExecutionState(row),labels=[];
  if(review&&review!=='approved')labels.push(BridgeI18n.t(chatReviewLabels[review]||chatReviewLabels.unknown));
  if(!['inProgress','denied'].includes(review)&&['running','failed','interrupted','declined'].includes(result))labels.push(BridgeI18n.t(chatExecutionLabels[result]));
  return labels.length?'ㆍ'+labels.join('ㆍ'):'';
}
function decorateChatActivity(node,row,heading,command=''){
  const result=chatToolExecutionState(row),label=result&&!(row.approvalReview?.status==='inProgress'&&result==='running')?BridgeI18n.t(chatExecutionLabels[result]):'';
  node.dataset.execution=result;node.dataset.review=row.approvalReview?.status||'';
  // 긴 명령은 본문 부분만 줄여서 검토·실패 상태가 말줄임에 가려지지 않게 한다.
  if(chatToolKinds.has(row.kind)||row.kind==='automaticApprovalReview'){
    const caption=command||chatActivityCaption(row),suffix=chatActivityStateSuffix(row),signature=JSON.stringify([caption,suffix]);
    node.classList.add('tool-state');node.classList.toggle('command-caption',!!command);
    if(heading.dataset.caption!==signature||!heading.firstElementChild?.classList.contains('activity-caption')){
      const text=document.createElement('span'),state=document.createElement('span');text.className='activity-caption';state.className='activity-state';
      text.textContent=caption;state.textContent=suffix;state.hidden=!suffix;heading.replaceChildren(text,state);heading.dataset.caption=signature;
    }
  }
  heading.title=[command,label].filter(Boolean).join(' · ');
  heading.setAttribute('aria-label',heading.textContent+(['succeeded','completed'].includes(result)?' · '+label:''));
}
function chatActivityCaption(row){
  if(row.activityCard)return BridgeI18n.t(row.title);
  if(row.kind==='commandExecution'&&row.commandActions?.length)
    return chatCommandActivityTypes(row).map(action=>BridgeI18n.t(chatCommandLabels[action])).join(' · ');
  if(row.kind==='automaticApprovalReview')return typeof row.reviewActionLabel==='string'&&row.reviewActionLabel.trim()?row.reviewActionLabel.split(/[\r\n]/,1)[0]:BridgeI18n.t('Tool request');
  if(['mcpToolCall','dynamicToolCall','storedToolEvent'].includes(row.kind)&&typeof row.title==='string')return row.title;
  return BridgeI18n.t(row.title||row.kind||row.type);
}
// Each tool reports the outcome of its own call. In particular, a finished wait may have no agent update.
const collabActions={
  spawnAgent:['Agent creation','Creating agent','Agent creation call finished'],
  sendInput:['Request delivery','Sending request','Request delivered'],
  sendMessage:['Message delivery','Sending message','Message delivered'],
  followupTask:['Follow-up request','Sending follow-up request','Follow-up request delivered'],
  wait:['Response wait','Waiting for response','Response wait ended'],
  resumeAgent:['Agent resumption','Resuming agent','Agent resumed'],
  closeAgent:['Agent closure','Closing agent','Agent closed'],
  interruptAgent:['Agent interruption','Requesting interruption','Interruption requested'],
  listAgents:['Agent lookup','Listing agents','Agent list retrieved']
};
const collabAgentStates={
  pendingInit:'Agent initializing',running:'Agent task running',interrupted:'Agent task interrupted',
  completed:'Agent task completed',errored:'Agent task failed',shutdown:'Agent shut down',notFound:'Agent not found'
};
function chatCollabLabel(row,agentNames){
  const t=BridgeI18n.t,tool=row.collab?.tool,targets=row.collab?.targets||[];
  if(row.spawnedAgents?.length)return t('Subagent created');
  const [action,progress,done]=Object.hasOwn(collabActions,tool)?collabActions[tool]:['Agent operation','Agent operation in progress','Agent operation finished'];
  let label=t(action);
  switch(row.status){
    case 'inProgress':label=t(progress);break;
    case 'completed':label=t(done);break;
    case 'failed':label=t('{action} failed').replace('{action}',()=>t(action));break;
    case 'interrupted':label=t('{action} interrupted').replace('{action}',()=>t(action));break;
  }
  if(!targets.length)return label;
  const names=targets.map(target=>target.nickname||agentNames?.get(target.id)||t('Agent {id}').replace('{id}',()=>target.id.slice(-8)));
  const template=['sendInput','sendMessage','followupTask'].includes(tool)?'To {targets} · {action}':tool==='wait'?'From {targets} · {action}':'{targets} · {action}';
  const values={targets:names.join(', '),action:label};
  label=t(template).replace(/\{(targets|action)\}/g,(_,field)=>values[field]);
  const states=[];
  for(const [index,target] of targets.entries()){
    if(!Object.hasOwn(collabAgentStates,target.status))continue;
    const state=t(collabAgentStates[target.status]);
    states.push(targets.length===1?state:names[index]+' · '+state);
  }
  return states.length?label+' · '+t('Last reported state ({states})').replace('{states}',()=>states.join(', ')):label;
}
function chatActivityLabel(row,agentNames){
  const t=BridgeI18n.t,kind=row.kind||row.type;
  if(kind==='collabAgentToolCall')return chatCollabLabel(row,agentNames);
  if(row.interaction==='response'||row.activityFiles?.length||!kind)
    return chatPlainActivityLabel(row);
  if(kind!=='contextCompaction'&&kind!=='autoContextCompaction'){
    if(['userInputResponse','permissionRequest','mcpServerElicitation'].includes(kind)&&typeof row.completed==='boolean')
      return chatActivityCaption(row)+' · '+t(row.completed?'Request completed':'Awaiting response');
    if(kind==='error'&&row.title==='Reconnecting to model'){
      const attempt=/^Reconnecting(?:…|\.{3})?\s+(\d+\s*\/\s*\d+)/i.exec(row.text||'');
      return chatActivityCaption(row)+(attempt?' · '+attempt[1]:'');
    }
    if(kind==='automaticApprovalReview')return chatActivityCaption(row)+chatActivityStateSuffix(row);
    return chatActivityCaption(row)+(chatToolKinds.has(kind)?chatActivityStateSuffix(row):row.status==='inProgress'?t('· 진행중'):'');
  }
  // 실제 source와 완료 플래그를 우선한다. 예전 기록에만 종류·status를 사용하며
  // completed:false를 turn의 완료만으로 압축 완료로 표시하지 않는다.
  const auto=row.source==='automatic'||row.source!=='manual'&&kind==='autoContextCompaction';
  let status=row.status||(row.turnStatus==='completed'?'completed':null);
  if(typeof row.completed==='boolean'&&!['failed','interrupted'].includes(row.status))status=row.completed?'completed':'inProgress';
  const key=status==='inProgress'?(auto?'Automatically compacting context':'Compacting context'):status==='completed'?'Context compacted':status==='failed'?'Context compaction failed':status==='interrupted'?'Context compaction interrupted':auto?'Automatic context compaction':'Context compaction';
  return t(key);
}
function renderChatProgress(node,{agentName='',active=false,waiting=false,blocked=false,connected=true,fresh=true,reasoningSummary='',reasoningScope=''}={}){
  const state=!connected||!fresh?'unknown':waiting?'waiting':active?'working':blocked?'blocked':'idle';
  const text={unknown:'실행 상태를 일시적으로 사용할 수 없습니다.',waiting:'귀하의 확인을 기다리고 있습니다',blocked:'작업이 차단되었습니다. 공지를 확인해주세요.',working:'Thinking',idle:''}[state];
  node.hidden=state==='idle';node.dataset.state=state;node.setAttribute('role','status');node.setAttribute('aria-live','polite');
  node.classList.add('chat-progress');
  if(node._reasoningScope!==reasoningScope||!active||!connected||!fresh){node._reasoningLine='';node._reasoningScope=reasoningScope;}
  const incoming=chatLastNonEmptyLine(reasoningSummary);if(incoming&&active&&connected&&fresh)node._reasoningLine=incoming;
  const summary=state==='working'&&document.documentElement?.dataset?.showReasoning!=='false'?node._reasoningLine||'':'';
  const key=JSON.stringify([state,agentName,summary,BridgeI18n.language()]);if(node.dataset.progress===key)return state;node.dataset.progress=key;
  node.replaceChildren();if(state==='working'){const dot=document.createElement('i');dot.setAttribute('aria-hidden','true');node.append(dot);}
  const label=document.createElement('span');label.className='chat-progress-label';label.textContent=[agentName,BridgeI18n.t(text)].filter(Boolean).join(' ');node.append(label);
  if(summary){const line=document.createElement('span');line.className='chat-progress-summary';line.textContent='ㆍ'+summary;line.title=summary;node.append(line);}
  return state;
}
class SessionActivity {
  constructor({storage=localStorage,key='bridge-session-activity'}={}){this.storage=storage;this.key=key;try{this.rows=JSON.parse(storage.getItem(key)||'{}');}catch{this.rows={};}}
  id(row){return row.host+'|'+row.id;}
  save(){try{this.storage.setItem(this.key,JSON.stringify(this.rows));}catch{}}
  update(rows,visible=null){
    for(const row of rows){
      const key=this.id(row),previous=this.rows[key],terminal=['completed','failed','interrupted'].includes(row.turnStatus);
      if(!row.connected){if(previous)previous.offline=true;continue;}
      const token=terminal&&row.turnId?row.turnId+':'+row.turnStatus:previous?.token||null;
      const pending=token&&previous&&(previous.turnKnown||previous.token||previous.status==='active')&&(token!==previous.token||previous.pending)?token:null;
      this.rows[key]={status:row.status,turnId:row.turnId||previous?.turnId,turnStatus:row.turnStatus||previous?.turnStatus,turnKnown:!!row.turnStatus||previous?.turnKnown||false,token,pending:visible===key?null:pending,offline:false};
    }
    this.save();
  }
  read(key){if(this.rows[key]){this.rows[key].pending=null;this.save();}}
  indicator(key){
    const row=this.rows[key];if(!row)return null;
    if(row.offline)return {kind:'unknown',label:'실행 상태를 일시적으로 사용할 수 없습니다.'};
    if(row.status==='active')return {kind:row.offline?'unknown':'running',label:row.offline?'실행 상태를 일시적으로 사용할 수 없습니다.':'실행 중'};
    if(row.pending)return {kind:row.turnStatus==='completed'?'completed':'ended',label:row.turnStatus==='completed'?'완료됨, 읽지 않음':row.turnStatus==='failed'?'실행 실패, 읽지 않음':'중지됨, 읽지 않음'};
    return null;
  }
  clear(){this.rows={};this.storage.removeItem(this.key);}
}
if(typeof module!=='undefined')module.exports={SessionActivity};
