'use strict';
const timelineText=source=>typeof BridgeI18n==='undefined'?source:BridgeI18n.t(source);
const timelineActivityHeading=(row,agentNames)=>typeof chatActivityLabel==='function'?chatActivityLabel(row,agentNames):timelineText(row.title||row.kind)+(row.status==='inProgress'?timelineText('· 진행중'):'');
const computerActionLabels={
  screenshot:'Capture screen',get_app_state:'Inspect screen',click:'Check screen after click',
  press_key:'Check screen after keypress',type_text:'Check screen after typing',set_value:'Check screen after input',
  scroll:'Check screen after scrolling',drag:'Check screen after dragging',activate_window:'Check active window',
  move_window:'Check window position',resize_window:'Check window size',multiple:'Check screen after actions'
};
const computerTextActionLabels={
  screenshot:'Capture screen',get_app_state:'Inspect screen',click:'Click',press_key:'Press key',type_text:'Type text',
  set_value:'Set value',scroll:'Scroll',drag:'Drag',activate_window:'Activate window',move_window:'Move window',
  resize_window:'Resize window',list_windows:'List windows',focused_window:'Check active window',list_apps:'List apps',
  get_tree_page:'Inspect accessibility tree',perform_action:'Perform action',doctor:'Check computer access',
  setup_accessibility:'Set up accessibility',setup_window_targeting:'Set up window targeting',multiple:'Computer actions'
};
function hasToolImageContent(row,attachments=row.attachments){
  return row.computerUse?.imageUnavailable||attachments?.some(item=>item.type==='toolImage');
}
function timelineActivity(row){
  return row.kind==='reasoning'||row.role==='activity'||row.role==='fileChanges';
}
function labelComputerUse(node,row){
  const {title,action}=row.computerUse;
  const imageCall=node.classList.contains('tool-images');
  const labels=imageCall?computerActionLabels:computerTextActionLabels;
  const source=Object.hasOwn(labels,action)?labels[action]:imageCall?'Inspect screen':'';
  const subtitle=title||(source&&timelineText(source));
  const caption=[timelineText('Computer use'),subtitle].filter(Boolean).join(' · ');
  const summary=node.firstElementChild;
  decorateChatActivity(node,{...row,title:caption},summary);
  summary.title=caption+chatActivityStateSuffix(row);
}
const fileChangeLabel=row=>row.fileSummary?.files.length===1
  ?timelineText(row.fileSummary.files[0].created?'Created {filename}':'Edited {filename}').replace('{filename}',()=>row.fileSummary.files[0].path.split(/[\\/]/).pop())
  :timelineText('{count} 파일을 편집했습니다.').replace('{count}',row.fileSummary?.count||0);
const recentTimelinePages=new Map();
function timelineFilePath(path,cwd){
  if(typeof path!=='string'||!path||typeof cwd!=='string'||!cwd||/[\0\r\n]/.test(path))throw Error(timelineText('이 파일 경로를 찾을 수 없습니다.'));
  const windows=/^(?:[A-Za-z]:[\\/]|\\\\|\/\/)/.test(cwd);
  const normalize=value=>windows?value.replace(/\\/g,'/'):value;
  path=normalize(path);cwd=normalize(cwd).replace(/\/+$/,'');
  const absolute=/^(?:\/|[A-Za-z]:\/)/.test(path);
  if(absolute){
    const prefix=cwd+'/',match=windows?path.toLowerCase().startsWith(prefix.toLowerCase()):path.startsWith(prefix);
    if(!match)throw Error(timelineText('이 파일은 작업 공간 채팅 외부에 있으며 이 파일 탭에서 찾을 수 없습니다.'));
    path=path.slice(prefix.length);
  }
  const parts=[];
  for(const part of path.split('/')){
    if(!part||part==='.')continue;
    if(part==='..'){if(!parts.length)throw Error(timelineText('이 파일 경로를 찾을 수 없습니다.'));parts.pop();}
    else parts.push(part);
  }
  if(!parts.length||parts.some(part=>part.includes('\\')||part.includes(':')))throw Error(timelineText('이 파일 경로를 찾을 수 없습니다.'));
  return parts.join('/');
}

// A verified native row can arrive before or after the write response. Observe
// its local frame independently and report only the elapsed time and outcome.
class ChatSendRender {
  constructor(timeline){
    this.timeline=timeline;
    this.attempts=new Map();
    this.visibility=()=>{if(!this.foreground())this.clear();};
    this.pagehide=()=>this.clear();
    document.addEventListener('visibilitychange',this.visibility);
    for(const event of ['bridge-chat-foreground','offline'])window.addEventListener(event,this.visibility);
    window.addEventListener('pagehide',this.pagehide);
  }
  foreground(){
    return !document.hidden&&window.BridgeChatForeground!==false&&navigator.onLine!==false&&!window.OfflineChatReader?.enabled;
  }
  current(entry){
    return this.attempts.get(entry.attempt)===entry&&this.foreground()&&!this.timeline.abort.signal.aborted&&
      this.timeline.active()&&this.timeline.syncTarget?.authorized?.()!==false&&entry.current();
  }
  begin({attempt,action,requestId,startedAt,current,report}){
    if(!requestId||!Number.isFinite(startedAt)||!this.foreground()||!current()||!this.timeline.active()||
        this.timeline.abort.signal.aborted||this.attempts.has(attempt))return null;
    // Bound retained callbacks even when a user queues many messages at once.
    if(this.attempts.size>=32)this.finish(this.attempts.values().next().value);
    const existing=new Set();
    for(const {row} of this.timeline.rows.values())if(row.role==='user'&&(row.requestId===requestId||row.originalQuestion))existing.add(row.key);
    const entry={attempt,action,requestId,startedAt,current,report,existing,frames:new Map(),observed:new Set()};
    this.attempts.set(attempt,entry);
    entry.expiration=setTimeout(()=>{
      if(this.current(entry))this.emit(entry,'timeout');
      this.finish(entry);
    },Math.max(0,120000-(performance.now()-startedAt)));
    return {response:(result,turnId)=>this.response(entry,result,turnId),cancel:()=>this.finish(entry)};
  }
  emit(entry,event,result){
    if(!this.current(entry)||entry.observed.has(event))return;
    entry.observed.add(event);
    entry.frames.delete(event);
    const elapsedMs=Math.max(0,Math.min(300000,Math.round(performance.now()-entry.startedAt)));
    // Diagnostic transport cannot delay or affect a write, a draft, or rendering.
    try{Promise.resolve(entry.report({attempt:entry.attempt,action:entry.action,event,elapsedMs,...(result?{result}:{})})).catch(()=>{});}catch{}
  }
  response(entry,result,turnId){
    if(!this.current(entry)){this.finish(entry);return;}
    if(!['accepted','queued','rejected','unknown'].includes(result)||entry.observed.has('response'))return;
    if(entry.action==='send'&&result==='accepted'&&typeof turnId==='string'&&turnId)entry.turnId=turnId;
    this.emit(entry,'response',result);
    if(result==='rejected'||result==='queued'&&entry.observed.has('queued')||this.rendered(entry))this.finish(entry);
    else{entry.result=result;this.schedule();}
  }
  queueRow(requestId,node){
    for(const entry of this.attempts.values()){
      if(entry.action==='queue'&&entry.requestId===requestId&&!entry.observed.has('queued'))entry.queueNode=node;
    }
    this.schedule();
  }
  rendered(entry){return entry.observed.has('message')&&entry.observed.has('activity');}
  visible(node,viewport){
    if(!node?.isConnected||viewport&&!viewport.contains(node)||node.hidden)return false;
    // Some WebViews still return nonempty rectangles inside closed details.
    for(let child=node,parent=child.parentElement;parent;child=parent,parent=parent.parentElement){
      if(parent.tagName==='DETAILS'&&!parent.open&&child!==parent.firstElementChild)return false;
    }
    if(node.checkVisibility){
      if(!node.checkVisibility({checkOpacity:true,checkVisibilityCSS:true}))return false;
    }else if(window.getComputedStyle){
      if(window.getComputedStyle(node).visibility!=='visible')return false;
      for(let parent=node;parent;parent=parent.parentElement)if(window.getComputedStyle(parent).opacity==='0')return false;
    }
    const rect=node.getBoundingClientRect(),screen=window.visualViewport;
    if(!(rect.width>0&&rect.height>0))return false;
    const x=screen?.offsetLeft??0,y=screen?.offsetTop??0;
    const pane=viewport?.getBoundingClientRect();
    const right=Math.min(x+(screen?.width??window.innerWidth),pane?.right??Infinity);
    const bottom=Math.min(y+(screen?.height??window.innerHeight),pane?.bottom??Infinity);
    return rect.left<right&&rect.right>Math.max(x,pane?.left??x)&&rect.top<bottom&&rect.bottom>Math.max(y,pane?.top??y);
  }
  visibleWork(row,messageNode){
    const {nodes,viewport,sync}=this.timeline;
    if(row.kind==='processPage'||row.kind==='reasoning'||!['activity','fileChanges','assistant','error'].includes(row.role))return false;
    const pager=row.kind==='syncProcessPage';
    if(pager){
      // The paging button itself only loads data. A native process descriptor
      // can instead prove the visible summary represents real work.
      if(this.timeline.showProcess===false||!sync?.processes.get(row.processKey)?.cursor)return false;
    }else{
      if(!this.timeline.rowVisible(row)||row.role==='assistant'&&!row.text?.trim()&&!row.attachments?.length)return false;
      const node=nodes.get(row.key)?.node;
      const group=node?.closest('details[data-activity-group]');
      if(this.visible(node,viewport)||this.visible(group?.firstElementChild,viewport))return true;
    }
    const summary=this.timeline.findNode?.('turn-completion:'+row.turnId);
    if(!summary?.__chatTurn?.rows.some(item=>item.key===row.key)||!pager&&summary.getAttribute('aria-expanded')!=='false'||
        !(messageNode?.compareDocumentPosition(summary)&Node.DOCUMENT_POSITION_FOLLOWING))return false;
    return this.visible(summary,viewport);
  }
  observe(){
    this.frame=null;
    const {viewport,nodes,cached}=this.timeline;
    const rows=cached?[]:[...this.timeline.rows.values()].map(item=>item.row).sort((a,b)=>a.order-b.order);
    const native=rows.filter(row=>row.role==='user'&&['userMessage','steeringUserMessage'].includes(row.kind));
    let again=false;
    for(const entry of this.attempts.values()){
      if(!this.current(entry)){this.finish(entry);continue;}
      const message=native.find(row=>row.requestId===entry.requestId&&!entry.existing.has(row.key))||
        (entry.turnId&&native.find(row=>row.turnId===entry.turnId&&row.originalQuestion===true&&!row.requestId&&!entry.existing.has(row.key)));
      const messageNode=message&&nodes.get(message.key)?.node;
      const activity=message?.turnId&&!entry.observed.has('activity')&&rows.find(row=>
        row.turnId===message.turnId&&row.order>message.order&&this.visibleWork(row,messageNode));
      const candidates={queued:this.visible(entry.queueNode)?entry.requestId:null,
        message:this.visible(messageNode,viewport)?message.key:null,activity:activity?.key};
      for(const [event,key] of Object.entries(candidates)){
        if(entry.observed.has(event))continue;
        if(!key){entry.frames.delete(event);continue;}
        if(entry.frames.get(event)===key)this.emit(entry,event);
        else{entry.frames.set(event,key);again=true;}
      }
      if(entry.observed.has('response')&&(this.rendered(entry)||entry.result==='queued'&&entry.observed.has('queued')))this.finish(entry);
    }
    if(again)this.schedule();
  }
  schedule(){
    if(this.attempts.size&&this.frame==null)this.frame=requestAnimationFrame(()=>this.observe());
  }
  finish(entry){
    if(this.attempts.get(entry.attempt)!==entry)return;
    clearTimeout(entry.expiration);
    this.attempts.delete(entry.attempt);
    if(!this.attempts.size&&this.frame!=null){cancelAnimationFrame(this.frame);this.frame=null;}
  }
  clear(){for(const entry of this.attempts.values())this.finish(entry);}
  dispose(){
    this.clear();
    document.removeEventListener('visibilitychange',this.visibility);
    for(const event of ['bridge-chat-foreground','offline'])window.removeEventListener(event,this.visibility);
    window.removeEventListener('pagehide',this.pagehide);
  }
}

// History and live changes share stable keys, but never share a request queue.
class ChatTimeline {
  static clearCache(key){if(key)recentTimelinePages.delete(key);else recentTimelinePages.clear();window.BridgeChatHistoryCache?.forget(key);}
  constructor({url, request, renderMeta, renderCachedContext, renderText, status, onAction, onFile, onReady, onSubmissionAvailability, canEdit = () => true, elements = {}, active = () => true, cacheKey = '', syncTarget, initialSync}) {
    Object.assign(this,{url,request,renderMeta,renderCachedContext,renderText,status,onAction,onFile,onReady,active,cacheKey,syncTarget,onSubmissionAvailability});
    this.canEdit=()=>!this.cached&&canEdit();
    this.viewport=elements.viewport||document.getElementById('timeline');
    this.container=elements.container||document.getElementById('messages');
    this.older=elements.older||document.getElementById('older');
    this.newer=elements.newer||document.getElementById('newer');
    this.abort=new AbortController();this.rows=new Map();this.nodes=new Map();this.details=new Map();
    this.agentNames=new Map();
    this.activityGroups=new ChatActivityGroups(summary=>this.holdDisclosure(summary,summary.parentElement.open));
    this.mermaidScope=window.BridgeMermaidCards?.createScope();
    this.files=new Map();this.sequence=-1;this.epoch='';this.before=null;this.hasMore=false;
    this.busy=false;this.generation=0;this.windowRevision=0;this.following=true;this.lastTop=0;this.retryCount=0;
    if(syncTarget)this.sync=new ChatTimelineSync({target:syncTarget,initial:initialSync,host:this});
    if(onSubmissionAvailability)this.observeSubmissionForeground();
    this.showReasoning=document.documentElement.dataset.showReasoning!=='false';
    this.showProcess=document.documentElement.dataset.showProcess!=='false';
    this.showToolImages=document.documentElement.dataset.showToolImages!=='false';
    this.lastViewportHeight=this.viewport.clientHeight;
    this.disclosureHeight=null;
    this.onScroll=()=>{
      this.sendRender?.schedule();
      if(this.suppress||!this.viewport.clientHeight)return;
      // 활동 기록을 닫아 내용이 짧아지면 브라우저가 하단의 scrollTop을 줄일 수 있다.
      const clamped=this.following&&this.disclosureHeight!==null&&this.viewport.scrollHeight<this.disclosureHeight&&this.atPhysicalBottom();
      this.disclosureHeight=null;
      const upward=!clamped&&this.viewport.scrollTop<this.lastTop;
      // A viewport resize can clamp scrollTop upward while it remains at bottom.
      const resized=this.viewport.clientHeight!==this.lastViewportHeight;this.lastViewportHeight=this.viewport.clientHeight;
      this.lastTop=this.viewport.scrollTop;this.following=resized&&this.following&&this.atBottom()||!upward&&this.atBottom();
      if(this.following&&this.turnRetained()){this.collapseRetained();this.jumpBottom();}
      this.anchor=this.capture();
      if(!this.sync?.deferred&&!this.sync?.needsRefill&&(this.following||this.showingLatest()))this.newer.hidden=true;
      else if(this.sync&&upward&&!this.turnRetained())this.syncNotice();
      if(upward&&this.nearTop()&&!this.retryCount)this.loadOlder(100);
    };
    this.viewport.addEventListener('scroll',this.onScroll,{passive:true});
    this.onActivityClick=event=>{
      const control=event.target?.closest?.('.chat-turn-completion:not(:disabled)');
      const summary=event.target?.closest?.('summary');
      const activity=summary?.closest('.activity');
      const row=control||activity?.closest?.('[data-key]');
      if(!row||this.findNode(row.dataset.key)!==row)return;
      const closing=control?control.getAttribute('aria-expanded')==='true':summary.parentElement?.open===true;
      this.holdDisclosure(row,closing);
      if(control&&!this.following)this.syncNotice();
    };
    this.viewport.addEventListener('click',this.onActivityClick,true);
    // At the scroll boundary wheel/touch intent produces no scroll event.
    this.atHistoryEdge=()=>!this.suppress&&this.viewport.clientHeight&&this.viewport.scrollTop<=1&&!this.retryCount;
    this.onWheel=event=>{if(event.deltaY<0&&!event.target?.closest?.('.activity-body')&&this.atHistoryEdge())this.loadOlder(100);};
    this.onTouchStart=event=>{this.touchY=event.touches.length===1&&!event.target?.closest?.('.activity-body')?event.touches[0].clientY:null;};
    this.onTouchMove=event=>{if(this.touchY===null||event.touches.length!==1||event.target?.closest?.('.activity-body'))return;const y=event.touches[0].clientY;if(y-this.touchY>12&&this.atHistoryEdge()){this.touchY=y;this.loadOlder(100);}};
    this.viewport.addEventListener('wheel',this.onWheel,{passive:true});
    this.viewport.addEventListener('touchstart',this.onTouchStart,{passive:true});
    this.viewport.addEventListener('touchmove',this.onTouchMove,{passive:true});
    this.older.onclick=()=>this.sequence<0||this.cached?this.start():this.loadOlder(this.retryCount||100);
    this.newer.onclick=()=>{
      const kept=this.turnRetained(),answer=kept?.__chatTurn.answerKey;
      this.following=true;this.sync?.latest();this.collapseRetained();this.jumpBottom();
      if(answer)this.findNode(answer)?.scrollIntoView({block:'start'});
      this.anchor=this.capture();
    };
    this.resize=new ResizeObserver(()=>{this.checkScrollIntent();this.restore(this.anchor,this.following);});
    this.resize.observe(this.container);
    // The keyboard and composer can resize the viewport without changing message content.
    this.resize.observe(this.viewport);
  }
  dispose(){this.abort.abort();this.legacyWatch?.abort();this.sync?.dispose();this.sendRender?.dispose();window.BridgeMermaidCards?.clearScope(this.mermaidScope);clearTimeout(this.startRetry);clearTimeout(this.agentTimer);this.strictReviewNotice?.remove();this.resize.disconnect();this.viewport.removeEventListener('scroll',this.onScroll);this.viewport.removeEventListener('click',this.onActivityClick,true);this.viewport.removeEventListener('wheel',this.onWheel);this.viewport.removeEventListener('touchstart',this.onTouchStart);this.viewport.removeEventListener('touchmove',this.onTouchMove);this.newer.hidden=true;}
  static submissionLifecycle(){
    if(this.submissionPage)return this.submissionPage;
    // 전송 준비 중 다른 채팅을 열어 이전 타임라인이 정리되어도 이 페이지의 복귀 시점은 계속 추적한다.
    let pageHidden,networkAvailable,networkEpoch;
    const page=this.submissionPage={revision:0,changes:new EventTarget(),
      foreground:()=>!pageHidden&&networkAvailable!==false&&window.BridgeChatSync.foreground()&&!window.OfflineChatReader?.enabled};
    // Android의 네이티브 이벤트와 visibilitychange가 같은 복귀를 알린다. 양쪽 모두 활성화된 후 재조회한다.
    let foreground=page.foreground();
    const changed=event=>{
      if(event.type==='pagehide')pageHidden=true;
      if(event.type==='pageshow')pageHidden=false;
      let routeChanged=event.type==='bridge-channel-changed';
      if(event.type==='codexbridge-native-offline-state'){
        const {networkAvailable:available,networkEpoch:epoch}=event.detail||{};
        if(typeof available==='boolean')networkAvailable=available;
        if(epoch){routeChanged||=!!networkEpoch&&networkEpoch!==epoch;networkEpoch=epoch;}
      }
      const next=page.foreground();
      if(next===foreground&&!routeChanged)return;
      foreground=next;
      page.revision++;
      page.changes.dispatchEvent(new Event('change'));
    };
    for(const event of ['bridge-chat-foreground','codexbridge-native-offline-state','bridge-channel-changed','pagehide','pageshow','online','offline'])
      window.addEventListener(event,changed);
    document.addEventListener('visibilitychange',changed);
    document.addEventListener('bridge-hot-offline',changed);
    return page;
  }
  observeSubmissionForeground(){
    const page=this.submissionPage=ChatTimeline.submissionLifecycle();
    page.changes.addEventListener('change',()=>{
      this.submissionRefreshPending=true;
      this.legacyWatch?.abort();
      if(page.foreground())this.sync?.refreshLatest();
      this.onSubmissionAvailability();
    },{signal:this.abort.signal});
  }
  get submissionRevision(){return this.submissionPage?.revision;}
  submissionForeground(){return this.submissionPage?.foreground()===true;}
  confirmSubmissionSnapshot(meta,revision){
    // 조회를 시작한 뒤 한 번 더 화면을 벗어났다면 해당 응답으로 전송을 허용할 수 없다.
    if(!this.submissionRefreshPending||revision!==this.submissionRevision||!this.active()||!this.submissionForeground()||
      this.syncTarget?.offline||this.syncTarget?.authorized?.()===false||meta?.loadingHistory||typeof meta?.status!=='string')return;
    this.submissionRefreshPending=false;
    this.onSubmissionAvailability();
  }
  beginSendRender(options){this.sendRender??=new ChatSendRender(this);return this.sendRender.begin(options);}
  confirmQueueRow(requestId,node){this.sendRender?.queueRow(requestId,node);}
  atBottom(){return chatFollowsLatest(this.viewport);}
  checkScrollIntent(){
    // 브라우저가 scroll 이벤트를 보내기 전에 실시간 응답이 먼저 도착할 수 있다.
    if(this.viewport?.clientHeight&&this.viewport.scrollTop<this.lastTop-1&&!this.atPhysicalBottom()){
      this.following=false;
      this.anchor=this.capture();
    }
  }
  atPhysicalBottom(){const {clientHeight,scrollTop,scrollHeight}=this.viewport;return clientHeight>0&&scrollHeight-scrollTop-clientHeight<=1;}
  nearTop(){return this.viewport.scrollTop<=160;}
  capture(accept){return this.viewport.clientHeight?captureChatScrollAnchor(this.viewport,this.container,accept):this.anchor;}
  findNode(key){return this.nodes.get(key)?.node||this.activityGroups?.anchorNode(key)||[...this.container.children].find(node=>node.dataset.key===key);}
  holdDisclosure(row,closing){
    this.disclosureHeight=null;
    if(closing&&this.atPhysicalBottom()){
      this.following=true;
      this.disclosureHeight=this.viewport.scrollHeight;
      // 이미 받은 최신 페이지는 닫기 동작이 끝난 뒤에도 하단일 때만 표시한다.
      if(this.sync?.deferred)requestAnimationFrame(()=>{
        if(this.abort.signal.aborted||!this.following||!this.atPhysicalBottom()||!this.sync?.deferred)return;
        this.sync.latest();this.jumpBottom();
      });
      return;
    }
    this.following=false;
    this.anchor={key:row.dataset.key,offset:row.getBoundingClientRect().top-this.viewport.getBoundingClientRect().top};
  }
  turnRetained(){return [...this.container.children].findLast(node=>node.__chatRetained);}
  rowVisible(row){
    if(row.kind==='syncProcessPage')return row.pageVisible&&this.showProcess;
    if(row.role==='user')return row.interaction!=='response'||this.showProcess;
    if(row.role==='error')return true;
    if(row.kind==='automaticApprovalReview'&&(row.reviewLinked||row.approvalReview?.status==='approved'))return false;
    if(row.kind==='reasoning')return !!this.syncTarget?.offline&&this.showReasoning;
    if(row.role==='activity'||row.phase==='commentary')return this.showProcess;
    return true;
  }
  setVisibility({showReasoning=this.showReasoning,showProcess=this.showProcess,showToolImages=this.showToolImages}){
    if(this.showReasoning===showReasoning&&this.showProcess===showProcess&&this.showToolImages===showToolImages)return;
    const imagesChanged=this.showToolImages!==showToolImages;
    this.showToolImages=showToolImages;
    this.showReasoning=showReasoning;this.showProcess=showProcess;
    const anchor=this.capture(node=>{
      const row=this.rows.get(node.dataset.key)?.row;
      return row?this.rowVisible(row):this.activityGroups.rows(node.dataset.key)?.some(row=>this.rowVisible(row));
    }),bottom=this.following;
    for(const [key,entry] of this.nodes){
      const row=this.rows.get(key).row;
      if(imagesChanged&&hasToolImageContent(row,this.details.get(key)?.attachments)){
        const reading=captureChatActivityState(entry.node);
        const node=this.renderRow(row,reading?.open);node.dataset.key=key;
        entry.node.replaceWith(node);entry.node=node;restoreChatActivityState(node,reading);
      }
      entry.node.hidden=!this.rowVisible(row);
      if(entry.node.hidden)entry.node.__cancelProcessReads?.();
    }
    const ordered=[...this.rows.values()].map(value=>value.row).sort((a,b)=>a.order-b.order);
    this.syncRows(ordered);
    this.refreshActions();
    this.restore(anchor,bottom);
  }
  foldOptions(following=this.following){return {viewport:this.viewport,following,live:!this.cached&&this.active()&&!globalThis.window?.OfflineChatReader?.enabled,onDisclosure:(id,open)=>this.sync?.disclosure(id,open)};}
  collapseRetained(){
    for(const control of this.container.children)if(control.__chatRetained)control.__chatCollapse();
  }
  jumpBottom(){
    this.viewport.scrollTop=this.viewport.scrollHeight;this.following=true;
    this.newer.hidden=!this.sync?.deferred&&!this.sync?.needsRefill;
  }
  showingLatest(){return !this.sync?.deferred&&!this.sync?.needsRefill&&this.atPhysicalBottom()&&!this.turnRetained();}
  syncNotice(){this.newer.textContent=timelineText(this.turnRetained()?'查看最终答复':'回到最新');this.newer.hidden=this.showingLatest();}
  get syncEnabled(){return !!this.sync?.enabled;}
  get syncLoop(){return !!this.sync?.loop;}
  wakeSync(){this.sync?.wake?.();}
  cancelWatch(){this.sync?.cancelWatch();}
  syncRead(...args){return this.sync?.read(...args);}
  mergeSyncRecent(...args){
    if(!this.sync)return;
    this.sync.before=this.before;this.sync.hasMore=this.hasMore;
    return this.sync.mergeRecent(...args);
  }
  syncUpdates(){return this.sync?.updates();}
  editHistorySnapshot(turnId){
    return this.sync?.editHistorySnapshot(turnId);
  }
  refreshAfterEdit(row,text,replacementTurnId,prior){
    if(this.abort.signal.aborted||!this.active())return;
    if(this.sync){this.sync.refreshAfterEdit(row,text,replacementTurnId,prior);return;}
    // 기존 변경 조회의 응답은 무시하고, 원본의 기록 재설정 여부를 바로 확인한다.
    const revision=++this.windowRevision;
    void this.read('changes',{after:-1,epoch:this.epoch,start:this.before||'',paged:1}).then(page=>{
      if(!this.abort.signal.aborted&&this.active()&&this.windowRevision===revision&&page.sequence>=this.sequence)
        this.apply(page,!!page.reset);
    }).catch(()=>{});
  }
  syncUnavailable(){
    this.sync?.dispose();this.sync=null;this.syncTarget=null;this.sequence=-1;
    return this.start();
  }
  renderSync({rows,files,before,hasMore,value,cached,history,process}){
    const retained=new Set(rows.map(row=>row.key));
    for(const key of this.rows.keys())if(!retained.has(key)){
      this.rows.delete(key);this.nodes.delete(key);this.details.delete(key);this.bodyRetries?.delete(key);
    }
    const meta=value?.meta||{requests:[]};
    if(process){before=this.before;hasMore=this.hasMore;}
    this.apply({rows,files,before,hasMore,epoch:'sync',sequence:this.sequence+1,meta},this.epoch!=='sync',history||process,cached??this.cached??!value);
    if(this.turnRetained())this.syncNotice();
  }
  restore(anchor,bottom=false){
    if(this.abort.signal.aborted||!this.viewport.clientHeight)return;
    const reading=window.BridgeMobileHandoff?.readingAnchor?.(this);
    if(reading && (this.nodes.has(reading.key)||this.activityGroups?.anchorNode(reading.key))){anchor=reading;bottom=false;this.following=false;}
    this.suppress=true;
    if(bottom)this.jumpBottom();
    else{
      if(anchor&&!restoreChatScrollAnchor(this.viewport,this.findNode(anchor.key),anchor)){
        for(const next of anchor.neighbors||[]){
          if(restoreChatScrollAnchor(this.viewport,this.findNode(next.key),next))break;
        }
      }
      // 키보드가 닫히거나 내용이 줄어들면 scroll 이벤트 없이도 끝에 도착한다.
      if(this.showingLatest())this.newer.hidden=true;
    }
    this.lastTop=this.viewport.scrollTop;this.lastViewportHeight=this.viewport.clientHeight;
    this.anchor=this.capture();
    this.sendRender?.schedule();
    requestAnimationFrame(()=>this.suppress=false);
  }
  read(action,params={},signal=this.abort.signal){return this.request(this.url(action)+'&'+new URLSearchParams(params),undefined,signal);}
  async start(){
    if(this.sync){
      const sync=this.sync;this.historyStatus();
      try{await sync.start();}catch(error){if(sync.unavailable(error))return this.syncUnavailable();if(error.code!=='read_cancelled')this.status(error.message);}
      if(!this.abort.signal.aborted&&this.sync===sync&&!this.syncTarget.offline)this.syncUpdates();
      return;
    }
    if(this.starting||this.abort.signal.aborted)return;
    clearTimeout(this.startRetry);this.starting=true;
    if(this.sequence<0&&this.cacheKey&&recentTimelinePages.has(this.cacheKey)){
      this.apply(recentTimelinePages.get(this.cacheKey),true,false,true);
    }
    if(this.sequence<0&&this.cacheKey)window.BridgeChatHistoryCache?.read(this.cacheKey,'timeline-recent-v1').then(page=>{
      if(page&&!this.receivedFreshPage&&this.sequence<0&&!this.abort.signal.aborted&&this.active())this.apply(page,true,false,true);
    });
    this.older.hidden=false;this.older.disabled=true;this.older.textContent=timelineText('正在读取最近内容…');
    try{
      const revision=this.submissionRevision;
      const page=await this.read('timeline',{limit:20});
      if(this.abort.signal.aborted)return;
      this.apply(page,true);this.confirmSubmissionSnapshot(page.meta,revision);this.updates();
      if(this.hasMore&&page.rows.length&&page.rows.every(row=>chatActivityKind(row)))this.loadOlder(100);
    }catch(e){if(this.abort.signal.aborted)return;this.older.disabled=false;this.older.textContent=timelineText('读取失败，点击重试');if(e.code!=='read_cancelled')this.status(e.message);this.startRetry=setTimeout(()=>this.start(),3000);}
    finally{this.starting=false;}
  }
  historyStatus(){this.older.hidden=!this.hasMore&&!(this.sync&&this.sequence<0);this.older.disabled=this.busy;this.older.textContent=this.sync&&this.sequence<0?timelineText('正在读取最近内容…'):this.busy?timelineText('正在读取更早内容…'):this.retryCount?timelineText('历史加载失败，点击重试'):timelineText('查看更早内容');}
  async loadOlder(count){
    if(this.cached||this.busy||!this.hasMore||this.abort.signal.aborted)return;
    this.busy=true;this.retryCount=0;this.historyStatus();
    try{
      if(this.sync){await this.sync.readOlder(this.before,count);return;}
      // Keep the user's history intent across a concurrent live reset. A page
      // of hidden tool activity may otherwise leave scrollTop stuck at zero.
      for(let attempt=0;attempt<3;attempt++){
        const generation=this.generation,before=this.before;
        const result=await readChatHistoryBatch(cursor=>this.read('timeline',{before:cursor,limit:count}),before,{
          known:new Set(this.rows.keys()),current:()=>!this.abort.signal.aborted&&generation===this.generation});
        if(this.abort.signal.aborted)return;
        if(result.cancelled)continue;
        const reset=result.reset||result.pages.find(page=>page.epoch!==this.epoch);
        if(reset){this.apply(reset,true);if(!this.hasMore)return;continue;}
        if(result.pages.length){
          const pages=result.pages,last=pages.at(-1),rows=new Map(),files=new Map();
          for(const page of [...pages].reverse()){
            for(const row of page.rows)rows.set(row.key,row);
            for(const file of page.files||[])files.set(file.id,file);
          }
          // Commit one visual change for one history intent, even when several
          // native pages contained only intermediate activity records.
          this.apply({...last,sequence:Math.min(...pages.map(page=>page.sequence)),rows:[...rows.values()],files:[...files.values()]},false,true);
        }
        if(result.error||result.stalled)this.retryCount=count;
        return;
      }
    }catch(e){if(this.abort.signal.aborted)return;this.retryCount=count;}
    finally{this.busy=false;if(!this.abort.signal.aborted)this.historyStatus();}
  }
  apply(page,reset=false,history=false,cached=false){
    if(!history&&!this.sync){
      if(cached)this.renderCachedContext?.(chatSyncContextPreview(page.meta));
      else page={...page,meta:carryChatSyncContext(page.meta,this.meta)};
    }
    if(!cached&&!history&&!page.meta.loadingHistory)this.receivedFreshPage=true;
    if(!this.sync&&this.cached&&!cached){
      // An empty owner-discovery response is not an empty conversation.
      if(!page.rows.length&&page.meta.loadingHistory){
        this.sequence=page.sequence;this.epoch=page.epoch;this.meta=page.meta;
        this.renderMeta({...page.meta,files:page.files||[]});return;
      }
      reset=true;
    }
    this.cached=cached;
    this.checkScrollIntent();
    const anchor=this.capture(),bottom=this.following;
    if(reset){this.generation++;this.activityGroups?.clear();window.BridgeMermaidCards?.clearScope(this.mermaidScope);this.mermaidScope=window.BridgeMermaidCards?.createScope();this.rows.clear();this.nodes.clear();this.details.clear();this.files.clear();this.container.replaceChildren();this.epoch=page.epoch;this.retryCount=0;}
    let filesChanged=false;
    for(const file of page.files||[]){
      filesChanged||=JSON.stringify(this.files.get(file.id))!==JSON.stringify(file);
      this.files.set(file.id,file);
    }
    if((!history&&page.sequence>=this.sequence)||reset){
      this.sequence=page.sequence;this.meta=page.meta;
      this.syncStrictReviewNotice(!cached&&page.meta.strictReviewActive);
      if(!cached)this.renderMeta({...page.meta,files:[...this.files.values()]});
    }
    if(!history)this.pendingRequests=!cached&&!!page.meta.requests?.length;
    let changed=false;
    for(const row of page.rows){
      const previous=this.rows.get(row.key);
      if(previous&&previous.sequence>page.sequence)continue;
      this.rows.set(row.key,{row,sequence:page.sequence});
      const {order,turnStatus,turnError,turnStartedAt,turnCompletedAt,turnCompletionKnown,...presentation}=row;
      const stamp=JSON.stringify([presentation,!!cached&&!!row.attachments?.length]),old=this.nodes.get(row.key);
      if(old?.stamp===stamp){old.node.__chatMessage=row;if(filesChanged)old.node.__refreshFileLinks?.();continue;}
      if(old&&previous&&previous.row.timestamp!==row.timestamp){
        const {timestamp:priorTime,...before}=previous.row,{timestamp,...after}=row;
        const actions=old.node.querySelector('.message-actions');
        if(actions&&JSON.stringify(before)===JSON.stringify(after)){
          // Late native clocks must not replace text selection or a player.
          actions.querySelector('.message-time')?.remove();renderChatMessageTime(actions,timestamp);
          old.node.__chatMessage=row;old.stamp=stamp;continue;
        }
      }
      const node=this.renderRow(row);node.dataset.key=row.key;
      if(old&&row.fileSummary)restoreTurnDiffFiles(old.node,node,row);
      node.hidden=!this.rowVisible(row);changed=changed||!node.hidden;
      this.nodes.set(row.key,{node,stamp});
    }
    let ordered=[...this.rows.values()].map(x=>x.row).sort((a,b)=>a.order-b.order);
    if(!this.sync&&!reset&&!history&&!this.busy&&chatShouldSlideHistory(ordered.length,bottom)){
      // The original epoch/cursor can still fetch omitted rows on demand.
      // Do not move a reader's history window or an in-flight backfill.
      for(const row of ordered.slice(0,-160)){this.rows.delete(row.key);this.nodes.delete(row.key);this.details.delete(row.key);}
      ordered=ordered.slice(-160);this.before=this.epoch+'.'+ordered[0].key;this.hasMore=true;this.windowRevision++;
    }
    this.syncRows(ordered);
    this.onSubmissionRows?.(ordered);
    if(!cached)this.resolveAgentNames(page.rows,false,history);
    if(reset||history||this.sync){this.before=page.before;this.hasMore=page.hasMore;this.windowRevision++;}
    this.refreshActions();this.historyStatus();this.restore(anchor,bottom);
    if(!history&&!bottom&&(changed||page.meta.requests?.length)){this.newer.textContent=page.meta.requests?.length?timelineText('有待确认请求 ↓'):timelineText('有新内容 ↓');this.newer.hidden=!page.meta.requests?.length&&this.showingLatest();}
    if(!this.sync&&!cached&&!history&&this.cacheKey){
      const rows=ordered.slice(-20);
      // Bounded and gateway/auth/host/thread scoped by the caller.
      // Cached approvals and access permissions never become actionable state.
      recentTimelinePages.delete(this.cacheKey);
      if(rows.length)recentTimelinePages.set(this.cacheKey,JSON.parse(JSON.stringify({rows,sequence:this.sequence,epoch:this.epoch,
        before:this.epoch+'.'+rows[0].key,hasMore:this.hasMore||ordered.length>20,meta:{...chatSyncContextPreview(page.meta),requests:[]},files:page.files||[]})));
      if(!page.meta.temporary&&!page.meta.loadingHistory)window.BridgeChatHistoryCache?.write(this.cacheKey,'timeline-recent-v1',recentTimelinePages.get(this.cacheKey)||{rows:[],sequence:this.sequence,epoch:this.epoch,before:null,hasMore:false,meta:{requests:[]},files:[]});
      while(recentTimelinePages.size>8)recentTimelinePages.delete(recentTimelinePages.keys().next().value);
    }
    if(!cached&&!history&&!this.abort.signal.aborted&&!page.meta.loadingHistory)this.onReady?.();
  }
  syncStrictReviewNotice(active){
    if(!active){
      this.strictReviewNotice?.remove();
      this.strictReviewNotice=null;
      return;
    }
    if(!this.strictReviewNotice){
      this.strictReviewNotice=document.createElement('p');
      this.strictReviewNotice.className='muted';
      this.strictReviewNotice.setAttribute('role','status');
      this.strictReviewNotice.setAttribute('aria-live','polite');
      this.container.after(this.strictReviewNotice);
    }
    const text=timelineText('This request requires additional safety checks, which can take extra time.');
    if(this.strictReviewNotice.textContent!==text)this.strictReviewNotice.textContent=text;
  }
  syncRows(ordered=[...this.rows.values()].map(entry=>entry.row).sort((a,b)=>a.order-b.order)){
    const rows=ordered.filter(row=>(row.kind!=='reasoning'||this.syncTarget?.offline)&&
      !(row.kind==='automaticApprovalReview'&&(row.reviewLinked||row.approvalReview?.status==='approved')));
    const entries=rows.map(row=>({row,node:this.nodes.get(row.key).node}));
    const foldTurns=this.sync||rows.some(row=>row.turnId&&row.turnId!=='history'&&row.turnStatus&&row.turnCompletionKnown!==false);
    this.activityGroups.sync(this.container,entries,{
      includeReasoning:this.syncTarget?.offline&&this.showReasoning,
      arrange:(nodes,activityGroupFor)=>{
        if(foldTurns)return chatNodesWithTurnCompletions(this.container,nodes,rows,{...this.foldOptions(),activityGroupFor});
        for(const node of nodes)node.classList.remove('chat-process-collapsed');
        return nodes;
      },
    });
    this.sendRender?.schedule();
  }
  agentName(agent){return agent.nickname||this.agentNames.get(agent.id)||agent.taskName||'';}
  agentLabel(agent){
    const name=this.agentName(agent);
    if(agent.activity)return [name,timelineText(agent.activity)].filter(Boolean).join(' · ');
    return name?timelineText('{name} agent created').replace('{name}',()=>name):timelineText('Subagent created');
  }
  async resolveAgentNames(rows,refresh=false,history=false){
    const local=!this.meta?.temporary&&this.meta?.access?.canUseSideChat!==false;
    // 최초 목록 조회가 지연되거나 실패하면 그사이 새로 생성된 에이전트만
    // 기억한다. 과거 기록과 처음부터 열려 있던 대화는 자동으로 열지 않는다.
    if(local&&this.onAgentTabs&&!this.agentDirectoryReady&&!this.meta?.loadingHistory){
      const initial=!this.seenAgentRows;
      this.seenAgentRows??=new Set();
      this.newAgentRows??=new Set();
      for(const row of rows){
        const id=row.kind==='subAgentCreated'&&row.agent?.id;
        if(!id||this.seenAgentRows.has(id))continue;
        this.seenAgentRows.add(id);
        if(!initial&&!history)this.newAgentRows.add(id);
      }
    }
    if(!this.onAgent||this.loadingAgentNames||(!local&&!this.readWorkspaceAgents))return;
    const missing=local?rows.flatMap(row=>row.agent?[row.agent]:row.collab?.targets||[]).filter(agent=>!agent.nickname&&!this.agentNames.has(agent.id)):[];
    if(!missing.length&&!(this.onAgentTabs&&(refresh||!this.agentTimer)))return;
    clearTimeout(this.agentTimer);
    const schedule=()=>{if(this.onAgentTabs&&!this.abort.signal.aborted)this.agentTimer=setTimeout(()=>{
      this.resolveAgentNames([...this.rows.values()].map(entry=>entry.row),true);
    },this.meta?.status==='active'?2500:10000);};
    if(document.hidden||this.agentTabsVisible&&!this.agentTabsVisible()){schedule();return;}
    for(const agent of missing)this.agentNames.set(agent.id,'');
    this.loadingAgentNames=true;
    try{
      const [current]=await Promise.allSettled([local?this.read('subagents'):null,this.readWorkspaceAgents?.()]);
      if(this.abort.signal.aborted)return;
      const result=current.value;
      if(Array.isArray(result?.agents)){
        this.onAgentTabs?.(result.agents,{...result,createdSinceOpen:this.newAgentRows});
        this.agentDirectoryReady=true;
        this.seenAgentRows=null;this.newAgentRows=null;
        for(const agent of result.agents)this.agentNames.set(agent.id,agent.nickname||agent.path?.split('/').pop()||'');
      }
      for(const [key,{row}] of this.rows)if(row.agent){
        const node=this.nodes.get(key).node,label=this.agentLabel(row.agent);
        if(node.textContent!==label)node.textContent=label;
      }else if(row.collab?.targets?.length){
        const node=this.nodes.get(key).node,heading=node.firstElementChild,label=timelineActivityHeading(row,this.agentNames);
        if(heading.textContent!==label){
          heading.textContent=label;
          decorateChatActivity(node,row,heading);
        }
      }
    }catch{/* 목록이 아직 저장되지 않았어도 ID로 해당 기록을 직접 열 수 있다. */}
    finally{
      this.loadingAgentNames=false;
      schedule();
      if(!this.abort.signal.aborted)this.resolveAgentNames([...this.rows.values()].map(entry=>entry.row));
    }
  }
  retryDetailAfterSync(key,file,resume){
    this.bodyRetries??=new Map();
    if(!this.bodyRetries.has(key))this.bodyRetries.set(key,new Map());
    this.bodyRetries.get(key).set(file,resume);
  }
  retryVisibleDetails(){
    if(this.cached||!this.bodyRetries?.size)return;
    const pending=this.bodyRetries;
    this.bodyRetries=null;
    for(const files of pending.values())for(const resume of files.values())resume();
  }
  readDetails(row,offset,file,canStore){
    const options={offset,version:row.version,...(file===undefined?{}:{file})};
    if(this.sync)return this.sync.read('body',{...options,key:row.detailCursor||row.key},'manual',undefined,canStore);
    return this.read('detail',{...options,key:this.epoch+'.'+row.key});
  }
  renderRow(row,open){
    if(row.kind==='syncProcessPage')return renderChatProcessPager(row,(...args)=>this.sync.processAction(...args));
    if(['subAgentCreated','subAgentActivity'].includes(row.kind)&&row.agent){
      const enabled=this.onAgent&&!this.meta?.temporary;
      const node=document.createElement(enabled?'button':'div');node.className='subagent-created timeline-row';
      node.textContent=this.agentLabel(row.agent);
      if(enabled){node.type='button';node.onclick=()=>this.onAgent({...row.agent,nickname:this.agentName(row.agent)});}
      return node;
    }
    const activity=timelineActivity(row),toolImages=activity&&(hasToolImageContent(row)||row.kind==='imageGeneration'&&row.attachments?.length>0);
    // 이미지가 있는 호출은 실행 기록과 미리보기를 담을 바깥 제목을 둔다.
    const computerUse=toolImages&&row.computerUse;
    const node=document.createElement(activity&&(!toolImages||computerUse)?'details':'div');
    node.__chatMessage=row;
    node.className=toolImages?'tool-images timeline-row':activity?'activity timeline-row':'message timeline-row '+row.role;
    if(computerUse){
      node.classList.add('activity','computer-use');
      const summary=document.createElement('summary');node.append(summary);
      labelComputerUse(node,row);
    }
    const content=toolImages?document.createElement('details'):node;
    if(toolImages){content.className='activity';node.append(content);}
    const heading=document.createElement(activity?'summary':'span');heading.className=activity?'':'who';
    heading.textContent=activity?timelineActivityHeading(row,this.agentNames):chatMessageHeading(row,'CODEX');content.append(heading);
    if(computerUse)heading.textContent=row.title;
    else if(row.computerUse)labelComputerUse(node,row);
    else if(activity&&!row.fileSummary)decorateChatActivity(content,row,heading);
    if(row.fileSummary){
      node.classList.add('edited-files-card');
      heading.replaceChildren();
      const label=document.createElement('span');label.className='edited-files-label';label.textContent=fileChangeLabel(row);
      const stats=document.createElement('span');stats.className='edited-files-stats';
      const added=document.createElement('span');added.className='edited-files-added';added.textContent='+'+row.fileSummary.added;
      const removed=document.createElement('span');removed.className='edited-files-removed';removed.textContent='−'+row.fileSummary.removed;
      stats.append(added,removed);heading.append(label);
      if(row.fileSummary.basis==='recorded'){
        const basis=document.createElement('small');basis.className='edited-files-basis';basis.textContent=timelineText('기록된 편집 내용');heading.append(basis);
      }
      heading.append(stats);
      const list=document.createElement('ul');list.className='edited-files-list';
      for(const [index,file] of row.fileSummary.files.entries()){
        if(typeof file.hasDiff==='boolean'){
          list.append(renderTurnDiffFile(this,row,file,index,content));
          continue;
        }
        const item=document.createElement('li'),path=document.createElement(this.onFile?'button':'span'),counts=document.createElement('span');
        if(this.onFile){path.type='button';path.onclick=()=>this.onFile(file.path);}
        path.textContent=file.path;path.className='edited-files-path';counts.textContent='+'+file.added+' −'+file.removed;counts.className='edited-files-stats';item.append(path,counts);list.append(item);
        if(this.onFile)path.classList.add('plain');
      }
      content.append(list);
      if(row.fileSummary.files.length>1)content.addEventListener('toggle',()=>{
        if(content.open)for(const item of list.children)item.__showTurnDiff?.();
      });
      if(row.fileSummary.files.length>3&&row.fileSummary.files.some(file=>typeof file.hasDiff==='boolean')){
        const toggle=document.createElement('button');toggle.type='button';toggle.className='plain turn-diff-action turn-diff-files-toggle';
        const show=expanded=>{
          [...list.children].forEach((item,index)=>{
            const wasHidden=item.hidden;
            item.hidden=!expanded&&index>=3;
            if(wasHidden&&!item.hidden)item.__showTurnDiff?.();
          });
          toggle.setAttribute('aria-expanded',String(expanded));
          toggle.textContent=expanded?timelineText('Collapse files'):timelineText('Show {count} more files').replace('{count}',row.fileSummary.files.length-3);
        };
        show(false);toggle.onclick=()=>show(toggle.getAttribute('aria-expanded')!=='true');content.append(toggle);
      }
      // 구버전 요약에는 파일별 본문 주소가 없다. 일반 메시지 상세로 대체하지 않는다.
      content.open=!!open;
      return node;
    }
    const body=document.createElement(activity?'pre':'div');body.className=activity?'activity-body':'message-body';
    body.__mermaidScope=this.mermaidScope;body.__mermaidIdentity=row.key;
    body.__visualizeAssistant=row.role==='assistant';
    body.__visualizeContext={key:JSON.stringify([this.cacheKey,this.url('visualizations'),row.key]),url:id=>this.url('visualizations/'+id),signal:this.abort.signal,canCompose:()=>!this.cached&&!this.abort.signal.aborted&&this.active()};
    const more=document.createElement('button');more.className='plain detail-more';more.type='button';
    const cached=this.details.get(row.key);
    if(cached&&cached.version!==row.version)this.details.delete(row.key);
    const imageRow=!row.appView&&(['imageView','ImageView'].includes(row.kind)||
      row.kind==='imageGeneration'&&row.status==='completed');
    const visibleDetail=()=>this.rowVisible(row)&&!node.closest('.chat-process-collapsed')&&
      (!activity||content.open&&(!computerUse||node.open)&&!node.closest('.activity-group:not([open])'));
    const needsPreview=imageRow&&!row.attachments?.length;
    const missingPreview=detail=>needsPreview&&detail?.next===null&&!detail.attachments?.length;
    const previewNote=imageRow?document.createElement('p'):null;
    if(previewNote){
      previewNote.dataset.i18n='Image preview unavailable';
      previewNote.textContent=timelineText(previewNote.dataset.i18n);
    }
    const paintAttachments=()=>{
      if(computerUse&&!node.open)return;
      // 펼친 도구 기록에서는 상세 응답에 처음 나타나는 첨부도 표시한다.
      const items=this.details.get(row.key)?.attachments??row.attachments;
      if(previewNote)previewNote.hidden=!!items?.length;
      node.querySelector('.timeline-attachments')?.remove();
      if(computerUse&&this.showToolImages&&row.computerUse.imageUnavailable&&!items?.length){
        const note=document.createElement('small');note.className='timeline-attachments muted';
        note.dataset.i18n='Image preview unavailable';note.textContent=timelineText(note.dataset.i18n);node.append(note);
        return;
      }
      renderChatAttachments(node,items,{offlineTurnId:row.turnId,showToolImages:this.showToolImages,loading:computerUse?'eager':'lazy',deferOriginals:!!this.cached&&!!this.syncTarget&&!this.syncTarget.offline,fileUrl:item=>{
        const file=[...this.files.values()].find(file=>file.reference===item.path||file.references?.includes(item.path));
        return file?this.fileUrl(file):null;
      },url:item=>{
        if(this.syncTarget?.offline)return item.offlineImage?{preview:item.offlineImage,original:item.offlineImage}:null;
        if(!item.uploadId&&!item.desktopId)return null;
        const source=item.uploadId?this.url('uploads/'+encodeURIComponent(item.uploadId)+'/preview'):this.url('desktop-images/'+encodeURIComponent(item.desktopId));
        return {preview:source,original:item.uploadId?source+'&variant=original':source};
      }});
    };
    const paint=()=>{
      const reading=captureChatActivityState(node);
      const detail=this.details.get(row.key),text=detail?.text??row.text;
      body.replaceChildren();
      if(activity&&row.kind==='webSearch'){
        // Only user-activated web links leave the authenticated chat. Tool app resource URIs never load here.
        for(const [index,line] of (text||'').split('\n').entries()){
          if(index)body.append('\n');
          let url;
          try{if(/^https?:\/\/[^\s\\]+$/i.test(line))url=new URL(line);}catch{}
          if(url&&!url.username&&!url.password){
            const link=document.createElement('a');link.href=url.href;link.textContent=line;link.target='_blank';link.rel='noopener noreferrer';body.append(link);
          }else body.append(line);
        }
      }else if(row.kind==='commandExecution'&&Array.isArray(row.commandLabelLines)){
        const labels=new Set(row.commandLabelLines);
        body.textContent=(text||'').split('\n').map((line,index)=>labels.has(index)?timelineText(line):line).join('\n');
      }else if(activity)body.textContent=text;
      else this.renderText(body,text,[...this.files.values()],()=>this.fullText(row));
      if(activity)body.hidden=!text;
      // 생성 결과의 설명이 먼저 도착해도 이미지를 다시 받을 수 있게 한다.
      const retryImage=missingPreview(detail)&&!this.syncTarget?.offline&&!this.cached;
      more.hidden=detail?detail.next===null&&!retryImage:!row.truncated||this.syncTarget?.offline&&row.offlinePartial===true;
      more.dataset.i18n=retryImage?'重试':detail?'继续加载正文':'展开完整内容';
      more.textContent=timelineText(more.dataset.i18n);
      restoreChatActivityState(node,reading);paintAttachments();
    };
    if(!activity)node.__refreshFileLinks=paint;
    const load=async(retry=null)=>{
      if(more.disabled||this.abort.signal.aborted)return;
      if(this.bodyRetries?.has(row.key)&&this.sync?.waitingForConnection())return;
      this.bodyRetries?.delete(row.key);
      const prior=this.details.get(row.key);
      const retryImage=missingPreview(prior);
      if(prior?.next===null&&!retryImage)return;
      const offset=prior?.next||0;
      const sync=this.sync,target=this.syncTarget;
      const current=()=>!this.abort.signal.aborted&&sync===this.sync&&target===this.syncTarget&&this.rows.get(row.key)?.row.version===row.version;
      // 설명을 모두 읽은 뒤에는 이미지가 없는 첫 조각으로 되돌아가지 않는다.
      const usablePreview=detail=>retryImage?!!detail.attachments?.length:!missingPreview(detail)||!!detail.text;
      const request=()=>this.readDetails(row,offset,undefined,needsPreview&&!offset?usablePreview:undefined);
      more.disabled=true;more.textContent=timelineText('로드 중…');
      const fromArchive=!!(target?.offline||window.OfflineChatReader?.enabled);
      let signal;
      try{
        const initial=request();
        signal=sync?.bodyReads?.signal;
        let detail;
        try{detail=await initial;}
        catch(error){
          // 본문 읽기만 한 번 더 요청한다. 그 사이 닫힌 도구나 교체된 대화는 건드리지 않는다.
          if(retry||fromArchive||!transientChatRead(error)||this.syncTarget?.offline||window.OfflineChatReader?.enabled)throw error;
          await new Promise(resolve=>setTimeout(resolve,500));
          if(!current()||signal?.aborted||!node.isConnected||!this.active()||target?.authorized?.()===false||target?.offline||
             this.cached||window.OfflineChatReader?.enabled||!visibleDetail())throw error;
          detail=await request();
        }
        if(!current())return;
        // 폐기된 응답도 로딩을 끝내고, 마지막으로 표시한 본문에서 다시 시도한다.
        if(!node.isConnected||!detail||detail.key!==row.key||detail.version!==row.version||detail.offset!==offset||typeof detail.text!=='string'||
          detail.next!==null&&(!Number.isInteger(detail.next)||detail.next<=offset))throw Error(timelineText('读取失败，点击重试'));
        if(needsPreview&&!offset&&!usablePreview(detail))
          throw Error(timelineText('Image preview unavailable'));
        for(const file of detail.files||[])this.files.set(file.id,file);
        this.details.set(row.key,retryImage?{...prior,attachments:detail.attachments}:
          {version:detail.version,text:(offset?prior?.text||'':'')+detail.text,
            next:detail.next,attachments:detail.attachments??prior?.attachments});
        paint();
      }catch(error){if(current()){
        more.hidden=false;more.dataset.i18n='读取失败，点击重试';more.textContent=timelineText(more.dataset.i18n);
        // 일시 오류나 화면 전환으로 중단된 본문만 다음 정상 응답 때 한 번 이어 읽는다.
        if(sync&&node.isConnected&&resumeDetailOnSync(error,signal,fromArchive,retry)){
          this.retryDetailAfterSync(row.key,undefined,()=>{
            if(current()&&node.isConnected&&!more.hidden&&this.details.get(row.key)===prior&&visibleDetail())void load({signal});
          });
        }
      }}
      finally{more.disabled=false;}
    };
    if(row.commandLabelLines)body.relabelCommand=paint;
    more.onclick=()=>load();content.append(body,more);paint();
    if(previewNote)content.append(previewNote);
    if(row.offlinePartial)content.append(renderChatPartialOfflineNote());
    if(!activity&&(row.role==='user'||row.role==='assistant')){
      const actions=document.createElement('div');actions.className='message-actions';
      const copy=document.createElement('button');copy.type='button';copy.className='plain message-copy';copy.textContent=timelineText('복사');copy.onclick=()=>window.BridgeClipboard?.copy(()=>this.fullText(row),copy);actions.append(copy);node.append(actions);
      const quote=document.createElement('button');quote.type='button';quote.className='plain message-quote';quote.textContent=timelineText('인용');quote.onclick=()=>node.dispatchEvent(new CustomEvent('bridge-compose-quote',{bubbles:true,detail:{getText:()=>this.fullText(row),source:row.key}}));actions.append(quote);
      renderChatMessageTime(actions,row.timestamp);
    }
    if(row.appView){
      const note=document.createElement('p');
      note.dataset.i18n='Open this chat in the desktop app to use the app view.';
      note.textContent=timelineText(note.dataset.i18n);content.append(note);
    }
    if(computerUse){
      node.ontoggle=()=>{
        if(!node.open||!node.isConnected)return;
        if(!node.querySelector('.timeline-attachments'))paintAttachments();
        content.ontoggle?.();
      };
    }
    if(activity){
      content.open=open??false;
      // 기본값을 바꿔도 이 대화에서 직접 펼치거나 접은 선택은 유지한다.
      // 숨겨진 항목과 이미 온전한 요약은 기본 펼침 때문에 다시 조회하지 않는다.
      content.ontoggle=()=>{
        if(visibleDetail()&&!this.details.has(row.key)&&
          (row.truncated||!this.sync&&!row.computerUse||
           needsPreview&&!this.cached&&!this.syncTarget?.offline))load();
      };
    }
    return node;
  }
  fileUrl(file){
    return file.scope==='host'?this.url('workspace/download')+'&scope=host&path='+encodeURIComponent(file.path):this.url('files/'+file.id);
  }
  fullText(row){
    const valid=()=>!this.abort.signal.aborted&&this.rows.get(row.key)?.row.version===row.version;
    if(!valid())return Promise.reject(Error(timelineText('메시지가 변경되었습니다. 다시 열어보세요.')));
    if(!row.truncated)return row.text;
    return (async()=>{
      let text='',offset=0;
      do{
        const detail=await this.readDetails(row,offset);
        if(!detail||!valid()||detail.version!==row.version||detail.offset!==offset||detail.key!==row.key)throw Error(timelineText('메시지가 변경되었습니다. 다시 열어보세요.'));
        text+=detail.text;
        if(detail.next===null)return text;
        if(detail.next<=offset)throw Error(timelineText('전체 텍스트를 로드할 수 없습니다. 다시 시도해 보세요.'));
        offset=detail.next;
      }while(true);
    })();
  }
  refreshActions(){
    for(const [key,{node}] of this.nodes){
      const row=this.rows.get(key)?.row,bar=node.querySelector('.message-actions');if(!bar||!row)continue;
      if(!this.onAction)continue;
      const add=(action,label,disabled)=>{const cls=action==='fork'?'message-fork':'message-edit';let b=bar.querySelector('.'+cls);if(!b){b=document.createElement('button');b.type='button';b.className='plain '+cls;bar.insertBefore(b,bar.querySelector('.message-time'));}b.textContent=timelineText(label);b.disabled=disabled;b.onclick=()=>this.onAction(action,row,this);};
      for(const action of bar.querySelectorAll('.message-edit,.message-fork'))
        action.hidden=!this.canEdit()||!(action.classList.contains('message-edit')?row.editable:row.forkable);
      if(row.editable&&this.canEdit()){const latest=this.meta?.latestUserTurnId===row.turnId;add(latest?'edit':'edit-fork',latest?'수정하고 다시 보내기':'새 지점에서 편집',row.turnStatus==='inProgress'||latest&&this.meta?.status==='active');}
      if(row.forkable&&this.canEdit())add('fork','여기에서 분기',false);
    }
  }
  relabel(){
    this.syncStrictReviewNotice(this.strictReviewNotice?.isConnected);
    this.refreshActions();
    this.container.querySelectorAll('.message-copy').forEach(n=>n.textContent=timelineText('복사'));
    this.container.querySelectorAll('.message-quote').forEach(n=>n.textContent=timelineText('인용'));
    this.container.querySelectorAll('.code-copy').forEach(n=>n.textContent=timelineText('코드 복사'));
    this.historyStatus();
    for(const [key,entry] of this.nodes){
      const row=this.rows.get(key)?.row;if(!row)continue;
      if(row.kind==='syncProcessPage'){entry.node.textContent=chatProcessPagerLabel(row);continue;}
      if(row.commandLabelLines)entry.node.querySelector('.activity-body')?.relabelCommand?.();
      if(row.appView||row.kind==='imageGeneration')for(const label of entry.node.querySelectorAll('[data-i18n]'))label.textContent=timelineText(label.dataset.i18n);
      if(['subAgentCreated','subAgentActivity'].includes(row.kind)&&row.agent){entry.node.textContent=this.agentLabel(row.agent);continue;}
      const node=entry.node,activity=timelineActivity(row),heading=activity?(node.tagName==='DETAILS'?node.firstElementChild:node.querySelector('details.activity > summary')):node.firstElementChild;
      if(row.fileSummary){
        const label=node.querySelector('.edited-files-label');if(label)label.textContent=fileChangeLabel(row);
        const basis=node.querySelector('.edited-files-basis');if(basis)basis.textContent=timelineText('기록된 편집 내용');
        const toggle=node.querySelector('.turn-diff-files-toggle');
        if(toggle)toggle.textContent=toggle.getAttribute('aria-expanded')==='true'?timelineText('Collapse files'):timelineText('Show {count} more files').replace('{count}',row.fileSummary.files.length-3);
        for(const element of node.querySelectorAll('[data-i18n]'))element.textContent=timelineText(element.dataset.i18n);
      }
      else if(row.computerUse){
        labelComputerUse(node,row);
        const note=node.querySelector('.timeline-attachments[data-i18n]');if(note)note.textContent=timelineText(note.dataset.i18n);
      }
      else if(heading){
        heading.textContent=activity?timelineActivityHeading(row,this.agentNames):chatMessageHeading(row,'CODEX');
        if(activity)decorateChatActivity(heading.parentElement,row,heading);
      }
      const more=node.querySelector('.detail-more');
      if(more&&!more.disabled)more.textContent=timelineText(more.dataset.i18n||(this.details.has(key)?'继续加载正文':'展开完整内容'));
      const attachment=node.querySelector('.attachment-caption-prefix');
      if(attachment)attachment.textContent=timelineText('附件：');
    }
    this.newer.textContent=timelineText(this.pendingRequests?'有待确认请求 ↓':'有新内容 ↓');
    this.syncRows();
  }
  async updates(){
    let after=this.sequence,through='',snapshot=null,revision=this.submissionRevision;
    while(!this.abort.signal.aborted){
      if(!this.active()||this.submissionRefreshPending&&!this.submissionForeground()){
        await this.pause(1000);continue;
      }
      // 복귀 전 진행하던 페이지 순회는 마지막으로 완료한 변경 번호부터 다시 읽는다.
      if(revision!==this.submissionRevision){revision=this.submissionRevision;through='';snapshot=null;}
      const watch=this.legacyWatch=new AbortController();
      try{
        const generation=this.generation,windowRevision=this.windowRevision;
        // 복귀 시 변경분과 현재 상태만 즉시 읽는다. 전송을 허용한 뒤에는 다시 일반 감시로 전환한다.
        const page=await this.read('changes',{after,epoch:this.epoch,start:this.before||'',paged:1,through,
          ...(this.submissionRefreshPending?{immediate:1}:{})},watch.signal);
        if(this.abort.signal.aborted)return;
        if(watch.signal.aborted)continue;
        if(generation!==this.generation||windowRevision!==this.windowRevision){after=-1;through='';snapshot=null;continue;}
        // History may have expanded the window while this poll was in flight.
        // Polls never replace the oldest loaded cursor.
        const fresh=page.reset||page.sequence>=this.sequence;
        this.apply(page,!!page.reset);
        if(fresh&&!page.next)this.confirmSubmissionSnapshot(page.meta,revision);
        if(page.reset){after=this.sequence;through='';snapshot=null;}
        else{
          snapshot=snapshot===null?page.sequence:Math.min(snapshot,page.sequence);
          through=page.next||'';
          // Revisit edits made during a multi-page resync on the next poll.
          if(!through){after=snapshot;snapshot=null;}
        }
        await this.pause(through?0:200);
      }catch(e){if(this.abort.signal.aborted)return;if(!watch.signal.aborted){
        this.syncStrictReviewNotice(false);
        this.status(timelineText('重新连接中'));await this.pause(3000);
      }}
      finally{this.legacyWatch=null;}
    }
  }
  pause(ms){return new Promise(resolve=>{const done=()=>{clearTimeout(timer);this.abort.signal.removeEventListener('abort',done);resolve();};const timer=setTimeout(done,ms);this.abort.signal.addEventListener('abort',done,{once:true});});}
}
