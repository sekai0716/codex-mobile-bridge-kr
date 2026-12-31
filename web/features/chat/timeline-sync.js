'use strict';

// 읽기 전용 요청에만 사용한다. 인증 실패, 취소, 변경된 커서는 재전송하지 않는다.
function transientChatRead(error){
  if(!error||error.name==='AbortError'||error.code==='read_cancelled')return false;
  if(error.status)return [408,502,503,504,522,523,524,530].includes(error.status);
  return ['sync_read_timeout','read_timeout','read_interrupted'].includes(error.code)||
    !error.code&&error.name==='TypeError'&&/fetch|network|load failed/i.test(error.message);
}

function resumeDetailOnSync(error,signal,fromArchive,retry){
  // 복귀한 직후 또 연결이 바뀌면 새 연결에서도 같은 조각을 이어 읽는다.
  // HTTP 오류 자체는 새 연결의 근거가 아니며 자동 재시도 횟수를 늘리지 않는다.
  // 보관함에서 복귀할 때 이전 온라인 요청을 먼저 취소한 뒤 offline을 해제한다.
  if(signal?.aborted&&!error.status)return true;
  // 보관함에서 게이트웨이로 돌아올 때 이전 본문 요청을 취소한다.
  // 같은 연결에서 감시만 반복되면 보관함 누락을 계속 재시도하지 않는다.
  if(error.code==='offline_fallback'||fromArchive&&!error.status&&!error.code&&error.name==='Error')
    return !retry||retry.signal?.aborted;
  // 503을 받고 타이머가 끝나기 전에 연결이 끊겨도 첫 요청은 이어 읽는다.
  return !retry&&transientChatRead(error);
}

// 이전 기록이 없다는 표시는 로딩 중인 미리보기나 무효 커서에서도 올 수 있다.
function completeChatWindow(page){
  const meta=page?.meta||page?.session;
  return page?.hasMore===false&&page.before===null&&!page.reset&&page.rows?.length>0&&
    meta?.historyComplete===true&&!meta.loadingHistory&&!meta.savedHistoryMore;
}

// 같은 턴에서 두 창에 각각 빠진 대화만 병합한다. 작업 묶음은 바로 앞의 대화에
// 귀속된다. 두 창의 공통 메시지 직후에 온 작업도 다음 대화 전에 붙인다.
function appendTurnGap(merged,held,added){
  const process=row=>row.kind==='processPage'||row.role==='activity'||row.role==='reasoning';
  let i=0,j=0;
  while(i<held.length&&j<added.length){
    const left=held[i],right=added[j];
    // 시각이 같거나 모호하면 기존 순서를 유지한다. 어느 창의 내부 순서도 바꾸지 않는다.
    if(!left.originalQuestion&&(right.originalQuestion||!process(left)&&
       (process(right)||chatMessageDate(right.timestamp)?.getTime()<chatMessageDate(left.timestamp)?.getTime())))
      merged.push(added[j++]);
    else merged.push(held[i++]);
  }
  merged.push(...held.slice(i),...added.slice(j));
}

// Sync pages have native order within one window. Rejoin windows by stable row
// identity so a changed process length cannot move older rows past a live turn.
function mergeChatSyncRows(loaded,incoming,{older=false,range=false,current,process=false,olderBefore}={}){
  const positions=new Map(loaded.map((row,index)=>[row.key,index]));
  const keys=new Set(incoming.map(row=>row.key));
  const retained=(start,end)=>loaded.slice(start,end).filter(row=>!keys.has(row.key));
  const merged=[];
  let boundary=0,pending=[];
  // 부분 완료 응답은 기존 질문과 작업을 생략할 수 있다. 공통 행 다음의 같은 턴을
  // 먼저 마무리한 뒤 다음 턴으로 넘어간다. 과거 페이지와 작업 내부의 커서는 별개다.
  function appendGap(end){
    const held=retained(boundary,end);
    // 공통 키 두 개 사이에 여러 턴이 잘려 들어올 수 있다. 창 내부의 순서는
    // 유지하고, 양쪽에서 같은 턴을 찾은 구간 안에서만 메시지 시각을 비교한다.
    if(!process&&held.length&&pending.length&&(boundary||end<loaded.length)){
      let left=0,right=0;
      const previousTurn=loaded[boundary-1]?.turnId,nextTurn=loaded[end]?.turnId;
      // 한 창에만 앞 턴의 뒷부분이 있을 수 있다. 공통 키에 닿는 양 끝은
      // 중간의 턴을 배치하기 전에 분리한다.
      if(previousTurn&&previousTurn!=='history'){
        while(held[left]?.turnId===previousTurn)left++;
        while(pending[right]?.turnId===previousTurn)right++;
        appendTurnGap(merged,held.slice(0,left),pending.slice(0,right));
      }
      let leftEnd=held.length,rightEnd=pending.length;
      if(nextTurn&&nextTurn!=='history'){
        while(leftEnd>left&&held[leftEnd-1].turnId===nextTurn)leftEnd--;
        while(rightEnd>right&&pending[rightEnd-1].turnId===nextTurn)rightEnd--;
      }
      const starts=new Map();
      for(let j=right;j<rightEnd;j++){
        const id=pending[j].turnId;
        if(id&&id!=='history'&&!starts.has(id))starts.set(id,j);
      }
      for(let i=left;i<leftEnd;){
        const id=held[i].turnId,match=starts.get(id);
        let stop=i+1;
        while(stop<leftEnd&&held[stop].turnId===id)stop++;
        if(match!==undefined&&match>=right){
          let next=match+1;
          while(next<rightEnd&&pending[next].turnId===id)next++;
          merged.push(...held.slice(left,i),...pending.slice(right,match));
          appendTurnGap(merged,held.slice(i,stop),pending.slice(match,next));
          left=stop;right=next;
        }
        i=stop;
      }
      // 공통 턴이 없는 과거 페이지의 끝은 이미 표시한 최신 턴보다 앞이다.
      if(!left&&!right&&older&&end===loaded.length)merged.push(...pending,...held);
      else merged.push(...held.slice(left,leftEnd),...pending.slice(right,rightEnd));
      appendTurnGap(merged,held.slice(leftEnd),pending.slice(rightEnd));
    }else if(end===loaded.length)merged.push(...pending,...held);
    else merged.push(...held,...pending);
    pending=[];
  }
  for(const row of incoming){
    const position=positions.get(row.key);
    if(position===undefined){pending.push(row);continue;}
    if(position>=boundary){
      appendGap(position);boundary=position+1;
    }else{
      merged.push(...pending);pending=[];
    }
    merged.push(row);
  }
  if(!boundary&&range&&loaded.length)return loaded;
  const limit=positions.get(olderBefore);
  if(!boundary&&!older)merged.push(...loaded,...pending);
  else if(limit!==undefined&&boundary<=limit){
    // older 응답의 끝은 요청한 커서 직전이다. 같은 시각이나 누락된 시각도 이 경계를 넘지 않는다.
    appendGap(limit);merged.push(...retained(limit));
  }else appendGap(loaded.length);
  if(!current?.size)return merged;
  // 늦은 기록은 새 행을 보충하되, 이미 표시한 행을 최신 창의 기준점 너머로 옮기지 않는다.
  let lastLoaded=-1,lastCurrent=-1;
  for(const row of merged){
    const position=positions.get(row.key);
    if(position===undefined)continue;
    if(position<lastCurrent)return insertChatSyncHistory(loaded,incoming,positions);
    if(current.has(row.key)){
      if(position<lastLoaded)return insertChatSyncHistory(loaded,incoming,positions);
      lastCurrent=position;
    }
    lastLoaded=Math.max(lastLoaded,position);
  }
  return merged;
}

// 기존 행을 옮기지 않고 늦게 받은 기록의 새 행을 원본 기준점 사이에 배치한다.
function insertChatSyncHistory(loaded,incoming,positions){
  const rightAnchors=new Map(),updates=new Map();
  let right=loaded.length;
  for(let index=incoming.length-1;index>=0;index--){
    const row=incoming[index],position=positions.get(row.key);
    if(position===undefined)rightAnchors.set(row.key,right);
    else{updates.set(row.key,row);right=Math.min(right,position);}
  }
  const merged=[];
  const appendLoaded=(start,end)=>merged.push(...loaded.slice(start,end).map(row=>updates.get(row.key)||row));
  let previous=0,cursor=0;
  for(const row of incoming){
    const position=positions.get(row.key);
    if(position!==undefined){previous=Math.max(previous,position+1);continue;}
    const right=rightAnchors.get(row.key);
    // 뒤쪽 기준점 중 가장 앞선 행보다 먼저 넣는다. 앞쪽 기준점과 모순되면 그 뒤를 우선한다.
    const index=right===loaded.length?previous:Math.max(previous,right);
    appendLoaded(cursor,index);merged.push(row);cursor=index;
  }
  appendLoaded(cursor,loaded.length);
  return merged;
}

// 전송 ID와 턴의 첫 질문을 따로 색인한다. 각 창에서 유일한 항목만 연결할 수 있다.
function chatSyncUserIndex(rows){
  const requests=new Map(),openings=new Map(),processes=new Map();
  const add=(map,key,row)=>map.set(key,map.has(key)?null:row);
  for(const [index,row] of rows.entries()){
    if(row.role!=='user'||!['userMessage','steeringUserMessage'].includes(row.kind)||
      typeof row.turnId!=='string'||!row.turnId)continue;
    if(typeof row.requestId==='string'&&row.requestId)add(requests,JSON.stringify([row.turnId,row.requestId]),row);
    if(['placeholder','confirmed'].includes(row.openingSource)&&row.originalQuestion===true&&row.kind==='userMessage'&&row.interaction!=='response'&&
      row.turnId!=='history'){
      add(openings,row.turnId,row);
      const next=rows[index+1];
      if(next?.kind==='processPage'&&next.turnId===row.turnId)processes.set(row.key,next);
    }
  }
  return {requests,openings,processes};
}

// 구버전 기록은 ISO 시각과 응답 ID를, 원본 인덱스는 밀리초와 접수 ID를 보낸다.
// 같은 턴의 유일한 첫 입력끼리 두 시각의 초 단위와 전체 본문까지 일치할 때만 연결한다.
function legacyChatOpeningPair(a,b){
  if(a.openingSource!=='confirmed'||b.openingSource!=='confirmed'||!!a.requestId===!!b.requestId)return false;
  const [native,saved]=a.requestId?[a,b]:[b,a];
  const matches=(ms,iso)=>Number.isFinite(ms)&&ms>0&&typeof iso==='string'&&
    Math.floor(ms/1000)===Math.floor(chatMessageDate(iso)?.getTime()/1000);
  return matches(native.turnStartedAt,saved.turnStartedAt)&&matches(native.timestamp,saved.timestamp)&&
    !a.truncated&&!b.truncated&&!a.attachments?.length&&!b.attachments?.length&&
    typeof a.text==='string'&&a.text.length>0&&a.text===b.text;
}

// 저장 입력과 스티어링은 전송 ID로, ID가 없는 임시 입력과 확정 입력은 첫 질문으로 연결한다.
// 같은 창에 공존하는 두 행은 그대로 보존한다.
function chatSyncUserAliases(previous,incoming){
  const next=chatSyncUserIndex(incoming),aliases=new Map();
  if(!previous.length||!next.requests.size&&!next.openings.size)return aliases;
  const prior=chatSyncUserIndex(previous);
  const previousKeys=new Set(previous.map(row=>row.key)),incomingKeys=new Set(incoming.map(row=>row.key));
  const distinct=(a,b)=>a&&b&&!incomingKeys.has(a.key)&&!previousKeys.has(b.key);
  for(const [identity,newRow] of next.requests){
    const oldRow=prior.requests.get(identity);
    if(distinct(oldRow,newRow)&&oldRow.kind!==newRow.kind)aliases.set(oldRow.key,newRow);
  }
  for(const [turn,newRow] of next.openings){
    const oldRow=prior.openings.get(turn);
    if(!distinct(oldRow,newRow)||oldRow.requestId&&newRow.requestId&&oldRow.requestId!==newRow.requestId)continue;
    // 일부 기록에서 같은 턴의 다른 입력도 첫 행으로 표시될 수 있다. 서버가 확인한 한 쌍만 교체한다.
    if(!(oldRow.openingSource==='placeholder'&&newRow.openingSource==='confirmed'||
         oldRow.openingSource==='confirmed'&&newRow.openingSource==='placeholder'||
         legacyChatOpeningPair(oldRow,newRow)))continue;
    // 명시된 전송 ID가 다른 입력에도 연결되면 첫 질문이라는 정보보다 우선한다.
    const request=oldRow.requestId||newRow.requestId;
    if(request){
      const id=JSON.stringify([turn,request]);
      if(prior.requests.has(id)&&prior.requests.get(id)!==oldRow||next.requests.has(id)&&next.requests.get(id)!==newRow)continue;
    }
    aliases.set(oldRow.key,newRow);
    // 첫 질문의 키가 바뀌면 그 질문 직후의 작업 묶음 키도 함께 바뀐다.
    const before=prior.processes.get(oldRow.key),after=next.processes.get(newRow.key);
    if(distinct(before,after))aliases.set(before.key,after);
  }
  return aliases;
}

const chatSyncContextFields=['contextUsage','contextUsageStatus','lastPromptContextUsage'];
const chatSyncHistoryOverlapLimit=400;
const chatProcessDocumentEvents=['visibilitychange','bridge-chat-visible'];
const chatProcessWindowEvents=['pagehide','pageshow','bridge-chat-foreground'];

function chatSyncContextPreview(meta){
  return Object.fromEntries(chatSyncContextFields.filter(key=>Object.hasOwn(meta||{},key)).map(key=>[key,meta[key]]));
}

function carryChatSyncContext(current,previous){
  if(current.contextUsageStatus==='unsupported')return {...current,contextUsage:null};
  if(!previous||current.draftAccountIdentity&&previous.draftAccountIdentity&&current.draftAccountIdentity!==previous.draftAccountIdentity)return current;
  const next={...current};
  for(const key of chatSyncContextFields){
    if(key==='contextUsageStatus'&&current.contextUsage)continue;
    if(!Object.hasOwn(next,key)&&Object.hasOwn(previous,key))next[key]=previous[key];
  }
  if(next.contextUsageStatus==='unsupported')next.contextUsage=null;
  else if(!current.contextUsage&&previous.contextUsage&&(!Object.hasOwn(current,'contextUsage')||next.contextUsageStatus==='unavailable'||current.loadingHistory===true))
    next.contextUsage={...previous.contextUsage,cached:true};
  return next;
}

class ChatTimelineSync {
  constructor({target,initial,host}){
    Object.assign(this,{target,initial,host});
    this.abort=host.abort;this.rows=[];this.turns=new Map();this.processes=new Map();this.files=new Map();this.ranges=new Map();
    this.clearRevision=0;
    this.onClear=event=>{
      const turns=event.detail?.turnsByScope?.[target.scope];
      if(turns?.length)this.invalidate(turns);
    };
    window.addEventListener('bridge-cache-cleared',this.onClear);
    this.onProcessVisibility=event=>{
      if(event.type==='pagehide')this.pageHidden=true;
      if(event.type==='pageshow')this.pageHidden=false;
      if(this.active())this.settleCancelledProcessView();
      else if(event.type!=='bridge-chat-visible'&&(target.offline||window.OfflineChatReader?.enabled))
        this.cancelProcessReads();
    };
    // 오프라인에서는 감시 루프가 없고, 목록으로 나갈 때는 브라우저의 가시성이 바뀌지 않는다.
    for(const event of chatProcessDocumentEvents)globalThis.document?.addEventListener?.(event,this.onProcessVisibility);
    for(const event of chatProcessWindowEvents)window.addEventListener(event,this.onProcessVisibility);
  }
  active(){return !this.abort.signal.aborted&&!this.pageHidden&&this.host.active()&&window.BridgeChatSync.foreground()&&this.target.authorized?.()!==false;}
  dispose(){
    this.cancelReads();this.wake?.();window.removeEventListener('bridge-cache-cleared',this.onClear);
    for(const event of chatProcessDocumentEvents)globalThis.document?.removeEventListener?.(event,this.onProcessVisibility);
    for(const event of chatProcessWindowEvents)window.removeEventListener(event,this.onProcessVisibility);
  }
  unavailable(error){return [404,405,501].includes(error.status);}
  invalidate(turnIds){
    this.clearRevision++;this.cancelReads();
    const removed=new Set(turnIds);
    this.rows=this.rows.filter(row=>!removed.has(row.turnId));
    for(const key of removed)this.turns.delete(key);
    for(const [key,group] of this.processes)if(removed.has(group.turnId))this.processes.delete(key);
    this.ranges.clear();this.deferred=null;this.recent=[];this.recentRange=null;this.version=null;this.liveInput=null;
    this.needsRefill=true;this.hasMore=false;this.before=null;
    this.paint({history:true});this.host.syncNotice?.();this.wake?.();
  }
  async read(mode,params={},source='manual',signal,canStore,onProgress,verify){
    signal??=mode==='body'?(this.bodyReads??=new AbortController()).signal:this.abort?.signal;
    if(mode==='recent'){
      const allowed=canStore;
      canStore=page=>!this.staleRecent(page)&&allowed?.(page)!==false;
    }
    const revision=this.clearRevision;
    const offline=()=>this.target.offline||window.OfflineChatReader?.enabled;
    const startedOnline=(mode==='process'||mode==='body')&&!offline();
    const fellBack=()=>startedOnline&&offline()&&!signal?.aborted&&revision===this.clearRevision&&this.active();
    let page;
    try{page=await window.BridgeChatSync.read(this.target,mode,params,source,()=>this.active()&&!signal?.aborted&&revision===this.clearRevision,signal,canStore,onProgress,verify);}
    catch(error){
      if(mode==='body'&&source==='manual'&&error.code==='sync_cursor_changed'&&!signal?.aborted&&
          revision===this.clearRevision&&this.active())this.refreshBodySource(params);
      // 온라인 조회가 보관함으로 넘어가면 저장본 누락 오류가 원래 통신 오류를 대신한다.
      if(fellBack()&&(transientChatRead(error)||!error.status&&!error.code&&error.name==='Error'))
        throw Object.assign(Error(error.message,{cause:error}),{code:'offline_fallback'});
      throw error;
    }
    // 실시간 조회는 저장본을 폐기하고 수동 조회는 과거 행을 돌려준다.
    // 어느 쪽도 서버에서 요청한 버전이나 페이지 경계를 확인한 것은 아니다.
    if(mode==='process'&&fellBack())
      throw Object.assign(Error(timelineText('读取失败，点击重试')),{code:'offline_fallback',rows:page?.rows});
    if(mode==='body'&&page&&page.version!==params.version&&revision===this.clearRevision&&this.active()){
      // 편집 확인용 본문은 실패한 조회의 버전을 확정하지 않으므로 감시에서 다시 조회한다.
      if(source==='manual'&&!signal?.aborted)this.refreshBodySource(params);
      throw Error(timelineText('消息内容已变化，请重试'));
    }
    return !signal?.aborted&&revision===this.clearRevision?page:null;
  }
  refreshBodySource({key,version}){
    // The latest chat page can retain the same group descriptor even when a
    // saved tool body has changed. Re-read its rows before retrying the body.
    this.resume();
    for(const [processKey,group] of this.processes){
      if(group.rows.some(row=>(row.detailCursor||row.key)===key&&row.version===version)){
        // A reader of older turns may defer the latest page indefinitely.
        // Supersede a read that could mark the obsolete version loaded again.
        this.cancelProcess(group);
        group.loadedVersion=null;
        if(group.open)void this.fillProcess(processKey);
        break;
      }
    }
  }
  readRecent(source){
    if(this.nativeNetworkAvailable===false&&!this.target.offline&&!window.OfflineChatReader?.enabled)return null;
    if(this.recentRead)return this.recentRead.result;
    const read={controller:new AbortController()};
    const {signal}=read.controller;
    // 서버가 제안하고 현재 화면에 실제로 적용한 질문만 다음 실시간 조회에 사용한다.
    const params=source==='live'&&this.liveInput&&!this.deferred&&!this.pendingEdit&&!this.host.cached&&
      this.recent.some(row=>row.key===this.liveInput)?{liveInput:this.liveInput}:{};
    read.result=this.read('recent',params,source,signal).catch(error=>{
      if(!signal.aborted)throw error;
      return null;
    }).finally(()=>{if(this.recentRead===read)this.recentRead=null;});
    this.recentRead=read;
    return read.result;
  }
  async start(source='manual'){
    if(this.starting||this.abort.signal.aborted||this.reconnecting)return this.starting;
    const {scope}=this.target,initial=this.initial,revision=this.clearRevision;
    if(scope&&!this.value&&!this.rows.length){
      const preview=initial?.preview||window.BridgeChatSyncCache?.localPreview(scope);
      preview?.then(page=>{
        if(page&&!this.receivedRecent&&this.active()&&revision===this.clearRevision&&(!initial?.preview||initial.mayPreview())){
          this.accept(page,{cached:true});this.recent=page.index||[];this.recentRange=page.range;
        }
      }).catch(()=>{});
    }
    this.starting=(async()=>{
      if(!this.active())return;
      const receipt=initial?await initial.promise:null,result=initial?.valid()?receipt:null;
      initial?.close();this.initial=null;
      if(this.reconnecting)return;
      if(initial?.removedTurns&&!this.abort.signal.aborted){
        this.invalidate(initial.removedTurns);
        // Opening the chat explicitly requests its first screen. Reconcile the
        // cleanup before reading it again with the current deletion revision.
        this.needsRefill=false;
      }
      if(result?.error)throw result.error;
      const revisionAtRead=!this.target.offline&&!window.OfflineChatReader?.enabled?this.host.submissionRevision:undefined;
      const page=result?.page||await this.readRecent(source);
      if(!page||!this.active()||this.reconnecting)return;
      if(!Array.isArray(page.index))throw Object.assign(Error('Session sync is unavailable'),{status:404});
      this.enabled=true;
      return this.mergeRecent(page,result?.page?undefined:revisionAtRead);
    })().finally(()=>{this.starting=null;window.BridgeSyncPrefetch?.settled(scope,this.target.focusToken);});
    return this.starting;
  }
  mergeRecent(page,submissionRevision,signal){
    if(signal?.aborted)return;
    this.editBodyRead?.abort();this.editBodyRead=null;
    const latestTurn=(page.meta||page.session)?.latestUserTurnId;
    if(this.retiredEditTurns?.has(latestTurn))return;
    const candidate=this.editCandidate(page);
    if(candidate?.body)return this.confirmEditBody(page,submissionRevision,candidate,signal);
    return this.applyRecent(page,submissionRevision,candidate);
  }
  staleRecent(page){
    const accepted=this.deferred?.index||this.recent;
    const last=accepted?.at(-1),index=page.index||[],meta=page.meta||page.session;
    if(this.host.cached||this.target.offline&&!this.reconnecting||this.pendingEdit)return false;
    const account=value=>value?.draftAccountIdentity||(value?.meta||value?.session)?.draftAccountIdentity;
    if(account(page)&&account(this.value)&&account(page)!==account(this.value))return false;
    if(this.retiredTails?.includes(this.tailIdentity(page)))return true;
    if(!last)return false;
    if(!index.length)return !!meta?.loadingHistory||this.removedTail?.key!==last.key;
    if(this.removedTail?.key===last.key&&!index.some(row=>row.key===last.key))return false;
    const end=index.at(-1),sameTurn=last.turnId===end.turnId;
    if(page.deleted?.includes(last.key))return false;
    // 스트리밍 중 같은 키의 본문이 바뀐다. 실제로 수락한 이전 버전의 재전달만 막는다.
    const replayed=this.previousTails?.includes(this.tailIdentity(page));
    if(end.key===last.key){
      const current=this.value?.meta||this.value?.session;
      const oldQuestion=meta?.requests?.some(q=>q.id&&!current?.requests?.some(active=>active.id===q.id));
      return !!replayed&&(end.version!==last.version||last.turnStatus==='completed'&&end.turnStatus==='inProgress'||
        page.sourceVersion!==this.version&&!!oldQuestion);
    }
    const keys=new Set(index.map(row=>row.key));
    if(keys.has(last.key))return false;
    // 같은 턴의 보충 조각에는 앞서 빠졌던 질문, 안내, 재식별된 입력이 들어올 수 있다.
    const earlier=accepted.some(row=>row.key===end.key&&row.version===end.version);
    if(sameTurn&&!page.before&&!replayed&&!earlier)return false;
    const instant=row=>{
      const value=sameTurn?row.timestamp:row.turnStartedAt??row.timestamp;
      return Number.isFinite(value)?value:typeof chatMessageDate==='function'?chatMessageDate(value)?.getTime():undefined;
    };
    const held=instant(last),incoming=instant(end);
    if(incoming>0&&held>0&&incoming!==held)return incoming<held;
    // 시간이 없어도 마지막 행이 직전 페이지의 중간에서 끝나면 순서를 알 수 있다.
    if(replayed||earlier)return true;
    return !!this.reconnecting&&!!page.before&&!(incoming>held)&&!accepted.some(row=>keys.has(row.key));
  }
  tailIdentity(page){
    const tail=page.index?.at(-1);
    return tail&&JSON.stringify([page.draftAccountIdentity||(page.meta||page.session)?.draftAccountIdentity,
      page.sourceVersion||page.version,tail.key,tail.version]);
  }
  supplementHistory(page){
    // 과거 응답에서도 공통 행 뒤의 빠진 작업과 답변은 보충한다. 현재 본문, 요청,
    // 전송 확인, 커서와 최신 버전은 변경하지 않는다.
    if(this.deferred||!page.rows?.length)return;
    const present=new Map(this.rows.map(row=>[row.key,row]));
    const anchored=new Set(),added=new Set();
    const guideId=row=>JSON.stringify([row.turnId,row.requestId]);
    const guides=new Set(this.rows.filter(row=>row.requestId).map(guideId));
    const rows=page.rows.filter(row=>{
      const current=present.get(row.key);
      if(current&&current.turnId===row.turnId){
        anchored.add(row.turnId);
        return true;
      }
      if(!row.turnId||!anchored.has(row.turnId)||current||row.interaction)return false;
      if(row.role==='user'&&row.kind==='steeringUserMessage'&&row.status==='accepted'){
        if(!row.key||added.has(row.key))return false;
        if(row.requestId){
          if(guides.has(guideId(row)))return false;
          guides.add(guideId(row));
        }
      }else if(row.role!=='assistant'&&row.kind!=='processPage')return false;
      added.add(row.key);
      return true;
    });
    if(!added.size)return;
    const turns=page.turns?.map(turn=>({...turn,processes:turn.processes?.filter(row=>added.has(row.key))}));
    this.accept({rows,turns,files:page.files},{history:true,range:true,observed:present});
  }
  applyRecent(page,submissionRevision,edit){
    const latestTurn=(page.meta||page.session)?.latestUserTurnId;
    if(!edit&&this.retiredEditRows?.size&&(page.index||page.rows||[]).some(row=>row.turnId===latestTurn&&row.originalQuestion&&
      this.retiredEditRows.has(JSON.stringify([row.key,row.version]))))return;
    if(edit)this.retireEditedRows(edit,page);
    page=this.filterReplacedEdit(page);
    const index=page.index||[],recent=this.recent||[],keys=new Set(index.map(row=>row.key));
    const aliases=chatSyncUserAliases(this.rows,page.rows||[]);
    const contains=row=>keys.has(row.key)||keys.has(aliases.get(row.key)?.key);
    // 첫 온라인 응답이 기록 준비 중이어도 이후 감시 응답이 같은 미리보기를 막아야 한다.
    if(index.length||!(page.meta||page.session)?.loadingHistory)this.receivedRecent=true;
    const disjoint=!edit&&recent.length&&index.length&&page.before&&!recent.some(contains);
    // 창마다 상대 위치가 달라진다. 최신 턴이 사라진 예전 창은 일부 행이 겹쳐도
    // 감시 버전과 전송 확인을 갱신하지 않는다. 명시적인 삭제와 편집은 허용한다.
    if(!edit&&this.staleRecent(page)){
      if(this.retiredTails?.includes(this.tailIdentity(page)))return false;
      this.liveInput=null;
      this.supplementHistory(page);
      // 다른 클라이언트가 실제로 되돌렸는지는 정확한 범위의 삭제 확인으로 판정한다.
      const last=(this.deferred?.index||recent).at(-1).key;
      const probe=JSON.stringify([last,page.sourceVersion,index.at(-1)?.key]);
      if(!(page.meta||page.session)?.loadingHistory&&!keys.has(last)&&!this.reconnecting&&probe!==this.checkedTail){
        // An ordinary history interval can start at this very key.
        const key='probe:'+last;
        if(this.ranges.get(key)?.probe!==probe)this.ranges.set(key,{start:last,end:last,probe});
      }
      return false;
    }
    if(!edit&&this.removedTail&&!keys.has(this.removedTail.key)){
      // 삭제가 확인된 원본의 재전달만 막는다. 새 버전에서 같은 키를 쓰는 것은 허용한다.
      const retired=this.previousTails?.at(-1);
      if(retired)this.retiredTails=[...(this.retiredTails||[]).slice(-7),retired];
      const deleted=this.removedTail.deleted.filter(key=>!keys.has(key));
      page={...page,deleted:[...(page.deleted||[]),...deleted]};
    }
    if(edit||this.removedTail)this.previousTails=[];
    this.removedTail=null;this.checkedTail=null;
    this.host.checkScrollIntent?.();
    if(disjoint&&!this.host.following&&!this.host.cached){
      // Keep the reading position and its paging cursor; the latest page is
      // available separately, and its control state can be applied right away.
      this.deferred=page;
      this.observeRecent(page);
      this.acceptMetadata(page);
      this.paint();
      this.host.syncNotice?.();
    }else{
      this.deferred=null;
      if(disjoint||this.host.cached&&index.length)this.clearWindow();
      const previous=this.recentRange;
      this.recent=index;this.recentRange=page.range;
      this.accept(page,{aliases,keepEditCursor:!!edit&&!!this.before});
      if(previous&&recent.some(row=>!contains(row))){
        const visible=new Set(this.rows.map(row=>row.key));
        const retained=recent.filter(row=>visible.has(row.key));
        if(retained.some(row=>!contains(row)))this.keepRange(previous,retained);
      }
      this.liveInput=page.liveInput;
    }
    // 화면에 적용하거나 보류한 페이지의 버전만 감시에 넘긴다.
    const tail=this.tailIdentity(page);
    if(tail&&this.previousTails?.at(-1)!==tail)this.previousTails=[...(this.previousTails||[]).slice(-7),tail];
    this.version=page.sourceVersion||this.version;
    this.host.confirmSubmissionSnapshot?.(page.meta||page.session,submissionRevision);
    return true;
  }
  refreshAfterEdit(row,text,replacementTurnId,prior){
    if(this.abort.signal.aborted||!this.host.active()||this.target.authorized?.()===false)return;
    if(row.turnId&&row.key&&row.version){
      this.pendingEdit={row,text,replacementTurnId,prior:prior||this.editHistorySnapshot(row.turnId)};
    }
    this.deferred=null;
    this.cancelReads({refreshProcessView:true});
    this.refreshLatest();
  }
  editHistorySnapshot(turnId){
    return {rows:this.rows.filter(row=>row.turnId===turnId).map(({key,version})=>({key,version})),
      turns:new Set(this.rows.map(row=>row.turnId))};
  }
  editCandidate(page){
    const edit=this.pendingEdit,meta=page.meta||page.session;
    if(!edit||this.target.offline||page.recordPage===1||meta?.connected!==true||meta.loadingHistory)return null;
    const turnId=edit.replacementTurnId||meta.latestUserTurnId;
    if(typeof turnId!=='string'||!turnId)return null;
    if(!edit.replacementTurnId&&turnId!==edit.row.turnId&&edit.prior.turns.has(turnId))return null;
    const questions=(page.rows||[]).filter(row=>row.turnId===turnId&&row.role==='user'&&row.kind==='userMessage'&&
      row.originalQuestion===true&&row.key&&row.version);
    if(questions.length!==1)return null;
    const question=questions[0],previous=edit.row;
    const candidate={edit,sameTurn:turnId===previous.turnId};
    if(edit.replacementTurnId&&!candidate.sameTurn)return candidate;
    if(question.key===previous.key&&question.version===previous.version)return null;
    if(!question.truncated)return question.text===edit.text?candidate:null;
    // 잘린 표시 텍스트는 후보를 거를 때만 쓴다. 일치는 원본 버전의 전체 본문으로 확인한다.
    if(!question.text||!edit.text.startsWith(question.text))return null;
    const rejected=edit.unmatchedBody;
    if(rejected?.key===question.key&&rejected.version===question.version)return null;
    return {...candidate,body:question};
  }
  async confirmEditBody(page,submissionRevision,candidate,handoffSignal){
    const {edit,body}=candidate,key=body.detailCursor||body.key;
    const controller=this.editBodyRead=new AbortController(),{signal}=controller;
    const cancel=()=>controller.abort(handoffSignal.reason);
    // 오프라인 복귀에 포함된 본문 검증도 해당 연결 확인의 전체 기한을 따른다.
    handoffSignal?.addEventListener('abort',cancel,{once:true});
    const current=()=>this.editBodyRead===controller&&!signal.aborted&&this.pendingEdit===edit&&this.active();
    let offset=0,matched=0,verified=false;
    try{
      while(current()){
        const chunk=await this.read('body',{key,version:body.version,offset},'live',signal);
        if(!current())return;
        if(!chunk||chunk.key!==key||chunk.version!==body.version||chunk.offset!==offset||typeof chunk.text!=='string')
          throw Error(timelineText('消息内容已变化，请重试'));
        if(!edit.text.startsWith(chunk.text,matched))break;
        matched+=chunk.text.length;
        if(chunk.next===null){
          verified=matched===edit.text.length;
          break;
        }
        if(!chunk.text||!Number.isSafeInteger(chunk.next)||chunk.next<=offset)
          throw Error(timelineText('消息内容已变化，请重试'));
        if(matched>=edit.text.length)break;
        offset=chunk.next;
      }
      if(!current())return;
    }catch(error){
      // 본문 조회 실패를 최근 기록 API 전체의 미지원으로 처리하지 않는다.
      if(current())throw Object.assign(Error(timelineText('消息内容已变化，请重试'),{cause:error}),{code:error.code});
      return;
    }finally{
      handoffSignal?.removeEventListener('abort',cancel);
      if(this.editBodyRead===controller)this.editBodyRead=null;
    }
    if(!verified)edit.unmatchedBody={key:body.key,version:body.version};
    return this.applyRecent(page,submissionRevision,verified?candidate:null);
  }
  retireEditedRows({edit,sameTurn},page){
    this.pendingEdit=null;
    this.cancelHistory();
    const turnId=edit.row.turnId,current=new Map((page.index||page.rows||[]).map(row=>[row.key,row.version]));
    const replaced=new Set(this.rows.filter(row=>row.turnId===turnId&&!current.has(row.key)).map(row=>row.key));
    for(const row of edit.prior.rows)if(!current.has(row.key))replaced.add(row.key);
    this.retiredEditKeys??=new Set();
    for(const key of replaced)this.retiredEditKeys.add(key);
    if(sameTurn){
      this.retiredEditRows??=new Set();
      // 원래 문구로 다시 편집하면 확인된 최신 행이 예전 버전 값을 재사용할 수 있다.
      for(const row of page.index||page.rows||[])if(row.turnId===turnId)
        this.retiredEditRows.delete(JSON.stringify([row.key,row.version]));
      for(const row of edit.prior.rows)if(current.get(row.key)!==row.version)
        this.retiredEditRows.add(JSON.stringify([row.key,row.version]));
    }else{
      this.retiredEditTurns??=new Set();
      this.retiredEditTurns.add(turnId);
    }
    this.rows=this.rows.filter(row=>row.turnId!==turnId);
    this.turns.delete(turnId);
    for(const [key,group] of this.processes)if(group.turnId===turnId){
      this.cancelProcess(group);this.processes.delete(key);
    }
    this.recent=(this.recent||[]).filter(row=>row.turnId!==turnId);
    if(replaced.has(this.before)){this.before=null;this.hasMore=false;}
    const stale=range=>range&&(replaced.has(range.start)||replaced.has(range.end));
    if(stale(this.recentRange))this.recentRange=null;
    for(const [key,range] of [...this.ranges]){
      if(!stale(range)&&!range.members?.some(row=>replaced.has(row.key)))continue;
      this.ranges.delete(key);
      if(range.members)this.keepRange(range,range.members);
    }
  }
  filterReplacedEdit(page,preserveCursor=false){
    if(!this.retiredEditTurns?.size&&!this.retiredEditRows?.size)return page;
    const keep=row=>!this.retiredEditTurns?.has(row.turnId)&&
      !this.retiredEditRows?.has(JSON.stringify([row.key,row.version]));
    const rows=page.rows?.filter(keep),index=page.index?.filter(keep);
    const invalidCursor=preserveCursor&&this.retiredEditKeys?.has(page.before)&&
      !(index||rows||[]).some(row=>row.key===page.before);
    // 늦은 과거 조회가 편집 전 턴이나 같은 턴의 이전 항목을 다시 추가하지 않게 한다.
    return {...page,rows,index,...(invalidCursor?{before:this.before,hasMore:this.hasMore}:{}),
      turns:page.turns?.filter(turn=>!this.retiredEditTurns?.has(turn.id)).map(turn=>({
        ...turn,processes:turn.processes?.filter(keep),
      }))};
  }
  clearWindow(){
    this.cancelHistory();
    this.cancelProcesses();
    this.rows=[];this.turns.clear();this.processes.clear();this.files.clear();this.ranges.clear();
    this.recent=[];this.recentRange=null;this.before=null;this.hasMore=false;this.liveInput=null;
    this.removedTail=null;this.checkedTail=null;
  }
  keepRange(range,index,completed){
    if(!range?.start||!range.end)return;
    if(!index){this.ranges.set(range.start,range);return;}
    // 이전 창과 공통 행이 있는 구간만 합친다. 본문은 저장하지 않고 삭제 확인용
    // 키와 버전만 남긴다. 서로 떨어진 과거 페이지를 한 구간으로 추측하지 않는다.
    const positions=new Map(this.rows.map((row,i)=>[row.key,i]));
    const members=new Map();
    for(const {key,version} of index)if(positions.has(key))members.set(key,{key,version});
    if(!members.size)return;
    for(const [key,prior] of this.ranges){
      if(!prior.members?.some(row=>members.has(row.key)))continue;
      for(const row of prior.members)if(!members.has(row.key)&&positions.has(row.key))members.set(row.key,row);
      this.ranges.delete(key);
    }
    const ordered=[...members.values()].sort((a,b)=>positions.get(a.key)-positions.get(b.key));
    // Keep the run intact. Split only the wire requests so the common
    // anchor can move after an insertion, edit or deletion at a page edge.
    const interval=this.storeRange(ordered);
    completed?.add(interval);
  }
  storeRange(members){
    const range={start:members[0].key,end:members.at(-1).key,members};
    this.ranges.set(range.start,range);
    return range;
  }
  observeRecent(page){
    // 최신 창을 벗어난 행도 이미 시작한 과거 조회보다 앞선 상태로 유지한다.
    for(const read of [this.olderRead,this.historyRead]){
      if(!read)continue;
      for(const row of page.index||page.rows||[])read.observed.set(row.key,true);
      for(const key of page.deleted||[])read.observed.set(key,false);
      // 여러 화면 분량이 바뀌는 동안 끝나지 않은 조회는 현재 커서로 다시 요청할 수 있다.
      if(read.observed.size>chatSyncHistoryOverlapLimit){
        read.observed.clear();this.cancelHistory();
      }
    }
  }
  async readOlder(before,limit){
    const pending=this.olderRead?.refresh??(this.historyRead||this.rangeRetry?'range':null);
    this.cancelHistory();
    const read=this.olderRead={controller:new AbortController(),observed:new Map(),refresh:pending};
    const {signal}=read.controller;
    const current=()=>!signal.aborted&&this.active()&&this.olderRead===read;
    const older=async cursor=>{
      const request=()=>this.read('older',{before:cursor,limit},'manual',signal);
      try{return await request();}
      catch(error){
        if(!current()||!transientChatRead(error)||this.target.offline||window.OfflineChatReader?.enabled)throw error;
        await new Promise(resolve=>setTimeout(resolve,500));
        if(!current()||window.OfflineChatReader?.enabled)throw error;
        return request();
      }
    };
    try{
      let cursor=before,page=await older(cursor);
      if(!current())return;
      if(page?.reset){
        // 무효 커서는 기록의 끝이 아니다. 최신 응답의 커서만 사용해 읽던 범위를 유지한다.
        const recent=await this.read('recent',{},'manual',signal);
        if(!current())return;
        if(!this.target.offline&&this.before===before&&completeChatWindow(recent)){
          // 복구 조회는 감시 버전이나 본문을 교체하지 않는다. 보지 못한 행이
          // 하나도 없을 때만 현재 창의 이전 기록 조회를 끝낸다.
          const keys=new Set(this.rows.map(row=>row.key));
          if(recent.rows.every(row=>keys.has(row.key))){
            this.before=null;this.hasMore=false;this.paint({history:true});
            return;
          }
        }
        if(recent?.before){
          cursor=recent.before;
          page=await older(cursor);
          // 서로 겹치지 않는 새 창을 과거 기록 앞에 잘못 붙이지 않는다.
          if(recent.before!==this.rows[0]?.key){
            const keys=new Set(this.rows.map(row=>row.key));
            if(!page?.rows?.some(row=>keys.has(row.key)))page=null;
          }
        }
      }
      if(!current())return;
      if(!page||page.reset)throw Error(timelineText('读取失败，点击重试'));
      this.accept(page,{history:true,observed:read.observed,olderBefore:cursor});
      // before is exclusive. Retain its visible row so a later insertion
      // between two manual pages also belongs to a verified interval.
      const boundary=this.rows.find(row=>row.key===cursor);
      const index=page.index||page.rows;
      this.keepRange(page.range,boundary&&index?.length?[...index,boundary]:index);
    }catch(error){if(!signal.aborted)throw error;}
    finally{
      if(this.olderRead===read){
        this.olderRead=null;
        if(read.refresh)this.refreshHistory(0,new Set(),read.refresh==='probe');
      }
    }
  }
  refreshHistory(attempt=0,completed=new Set(),probeOnly=false){
    if(!this.active())return;
    if(this.olderRead){
      // A manual page can outlive several watch revisions. Reconcile their
      // union once the page settles, retaining the stronger request.
      if(!probeOnly||!this.olderRead.refresh)this.olderRead.refresh=probeOnly?'probe':'range';
      return;
    }
    if(!this.ranges.size)return;
    if(this.historyRead){
      this.historyRead.requested=true;
      if(!probeOnly&&(this.historyRead.probeOnly||this.version!==this.historyRead.version))
        this.historyRead.newSource=true;
      return;
    }
    this.cancelRangeRetry();
    const read=this.historyRead={controller:new AbortController(),observed:new Map(),completed,probeOnly,version:this.version};
    void this.reconcile(read).catch(error=>{
      read.failed=true;
      read.retry=error.status===undefined||error.status===408||error.status===429||error.status>=500||
        error.status===409&&error.code==='sync_cursor_changed';
    }).finally(()=>{
      if(this.historyRead!==read)return;
      this.historyRead=null;
      if(!read.failed&&(read.refreshAgain||read.newSource))this.refreshHistory();
      else if(read.retry&&(attempt<2||read.newSource)&&this.active()){
        // 최신 버전이 그대로여도 읽던 범위의 일시적인 실패는 제한적으로 다시 읽는다.
        this.rangeRetry=setTimeout(()=>{
          this.rangeRetry=null;
          if(read.newSource)this.refreshHistory();
          else this.refreshHistory(attempt+1,completed,probeOnly);
        },1000*(attempt+1));
      }
    });
  }
  async reconcile(read){
    const {controller:{signal},observed,completed=new Set()}=read;
    for(const [key,range] of [...this.ranges]){
      if(signal.aborted||!this.active())return;
      if(completed.has(range)||read.probeOnly&&!range.probe||this.ranges.get(key)!==range)continue;
      observed.clear();
      const verify=range.probe?(this.deferred?.index||this.recent):range.members?.slice(0,80);
      const end=range.members?verify.at(-1).key:range.end;
      const page=await this.read('range',{start:range.start,end,limit:100},'live',signal,undefined,undefined,verify);
      if(signal.aborted||!this.active())return;
      if(!page){read.retry=true;return;}
      const current=this.ranges.get(key);
      if(range.probe){
        // 최신 행의 삭제 여부만 확인한다. 정상 응답을 상시 조회 범위로 남기지 않는다.
        if(current!==range){read.refreshAgain||=!!current;continue;}
        if(range.start!==(this.deferred?.index||this.recent)?.at(-1)?.key||observed.has(range.start)){
          this.ranges.delete(key);continue;
        }
        if(page.reset&&!page.deleted?.includes(range.start)){read.retry=true;continue;}
        this.ranges.delete(key);
        if(!page.deleted?.includes(range.start)){this.checkedTail=range.probe;continue;}
      }
      if(current!==range&&page.reset){read.refreshAgain||=!!current;continue;}
      if(range.members&&current===range){
        await this.reconcileInterval(range,page,read,completed);
        continue;
      }
      completed.add(range);
      this.accept(page,{history:true,range:true,observed});
      if(range.members&&current!==range){
        // A newer sliding window may already own the anchors. Carry forward
        // any missing rows that accept() was still able to backfill.
        this.keepRange(range,[...range.members,...(page.index||page.rows||[])]);
        read.refreshAgain||=!!read.requested||page.range?.complete===false;
      }
      if(page.reset&&this.ranges.get(key)===range)this.ranges.delete(key);
    }
  }
  async reconcileInterval(range,page,read,completed){
    const {controller:{signal},observed}=read;
    const seen=new Set(),returned=new Map();
    let start=range.start,anchor,done=false,offset=0;
    let members=range.members.slice(0,80);
    try{
      while(page&&this.active()&&!signal.aborted&&this.ranges.get(range.start)===range){
        if(page.reset&&!page.deleted?.length)break;
        const index=page.index||page.rows||[];
        for(const {key,version} of index)returned.set(key,{key,version});
        // A continuation can consist entirely of newly discovered rows. Keep
        // the confirmed boundary when inserting it into the displayed window.
        const previous=anchor&&this.rows.find(row=>row.key===anchor);
        if(previous&&anchor!==start)page={...page,rows:[previous,...(page.rows||[])]};
        this.accept(page,{history:true,range:true,observed,interval:range});
        const coverage=page.range;
        // A reset can prove a deletion, but not the remaining interval.
        // A moving source can return both endpoints without certifying gaps.
        if(page.reset||coverage?.complete===false&&(!coverage.end||coverage.end===members.at(-1).key))break;
        if(coverage?.complete!==false){
          if(offset+members.length===range.members.length){done=true;break;}
          // One common key covers entries inserted between the two pages.
          offset+=members.length-1;
          members=range.members.slice(offset,offset+80);
          start=members[0].key;
          anchor=null;seen.clear();
        }else{
          seen.add(start);
          anchor=coverage.end;
          start=coverage.next||anchor;
          if(seen.has(start)||seen.size>=chatSyncHistoryOverlapLimit)break;
        }
        const verify=members.filter(row=>!returned.has(row.key));
        const end=members.at(-1).key;
        page=await this.read('range',{start,end,limit:100},'live',signal,undefined,undefined,verify);
      }
    }finally{
      if(this.active()&&!signal.aborted&&this.ranges.get(range.start)===range){
        if(!done)read.retry=true;
        // Retain missing members until an explicit deletion, and include the
        // newly visible keys in the very next authorized deletion check.
        this.ranges.delete(range.start);
        this.keepRange(range,[...range.members,...returned.values()],done?completed:null);
      }else if(this.active()&&!signal.aborted&&returned.size){
        this.keepRange(range,[...range.members,...returned.values()]);
        read.refreshAgain=true;
      }
    }
  }
  acceptMetadata(page){
    const field=page.session?'session':'meta';
    const meta=page[field]||{};
    const previous=this.value?.[field];
    const context=previous?.loadingHistory?carryChatSyncContext(previous,this.previewContext):previous||this.previewContext;
    const account=page.draftAccountIdentity,previousAccount=this.value?.draftAccountIdentity;
    this.value={...page,[field]:carryChatSyncContext(meta,account&&previousAccount&&account!==previousAccount?null:context)};
  }
  accept(page,{cached=false,history=false,range=false,observed,aliases,keepEditCursor=false,olderBefore,interval}={}){
    if(history||cached)page=this.filterReplacedEdit(page,history);
    if(cached&&!history){
      const current=this.value?.session||this.value?.meta;
      if(!current||current.loadingHistory&&!current.contextUsage&&current.contextUsageStatus!=='unsupported'){
        this.previewContext=chatSyncContextPreview(page.session||page.meta);
        if(this.previewContext.contextUsage||this.previewContext.lastPromptContextUsage)
          this.host.renderCachedContext?.(this.previewContext);
      }
    }
    if(!cached&&!history){this.observeRecent(page);this.acceptMetadata(page);}
    const deleted=new Set(page.deleted||[]);
    const tail=(this.deferred?.index||this.recent)?.at(-1)?.key;
    if(history&&range&&tail&&deleted.has(tail)&&!observed?.has(tail)){
      this.removedTail={key:tail,deleted:[...deleted].filter(key=>!observed?.has(key))};
      this.liveInput=null;
      this.needsRefresh=true;
      this.cancelWatch();this.wake?.();
    }
    const latest=new Set(history?this.recent?.map(row=>row.key):[]);
    const keepCurrent=key=>latest.has(key)||observed?.has(key);
    let current=latest.size||observed?.size?new Map(this.rows.filter(row=>keepCurrent(row.key)).map(row=>[row.key,row])):null;
    // 늦은 기록이 최신 창과 겹치면 현재 행의 내용과 삭제 여부를 유지한다.
    for(const key of deleted)if(keepCurrent(key))deleted.delete(key);
    // 범위의 끝점이 사라져 초기화된 응답에는 질문과 최종 답변 사이의 구간이 없다.
    // 같은 턴에 후속 답변이 있으면 기존 질문은 실제 범위에서 삭제가 확인될 때까지 보존한다.
    if(history&&range&&page.reset&&deleted.size){
      const answers=new Map();
      for(const row of this.recent||[])if(row.role==='assistant'&&row.phase==='final_answer'&&row.turnId)
        answers.set(row.turnId,row);
      for(const row of this.rows){
        if(!deleted.has(row.key)||row.role!=='assistant'||row.phase!=='final_answer')continue;
        const answer=answers.get(row.turnId);
        if(answer?.turnStatus==='completed'&&chatMessageDate(row.timestamp)?.getTime()<
           chatMessageDate(answer.timestamp)?.getTime())deleted.delete(row.key);
      }
    }
    // A local archive has its own range cursors. Its rows may still have the
    // same native identities, which are sufficient to preserve on-screen order.
    const keepRow=key=>!deleted.has(key)&&(!observed?.has(key)||current?.has(key)&&observed.get(key));
    let input=(page.rows||[]).filter(row=>keepRow(row.key)).map(row=>current?.get(row.key)||row);
    if(this.target.offline||cached&&page.recordPage===1){
      // The local reader supplies process positions separately from its rows.
      const keys=new Set(input.map(row=>row.key));
      for(const turn of page.turns||[])for(const group of turn.processes||[]){
        if(!keys.has(group.key)&&keepRow(group.key)){
          input.push({...group,role:'activity',kind:'processPage',turnId:turn.id});keys.add(group.key);
        }
      }
      input.sort((a,b)=>a.order-b.order);
    }
    const prior=[],displayReceipts=new Map();
    for(const row of this.rows){
      const original=aliases?.get(row.key)||row;
      if(!deleted.has(original.key))prior.push(original);
      // 구형 창으로 바뀌어도 표시 중인 입력의 확인 카드를 다시 띄우지 않는다.
      // 실제 영수증과 구분해 이후 ID 대조, 편집, 전송 결과 판정에는 쓰지 않는다.
      if(!history&&!cached&&row.openingSource==='confirmed'&&original.openingSource==='confirmed'&&
         !original.requestId&&(row.requestId||row.displayRequestId))
        displayReceipts.set(original.key,row);
    }
    if(displayReceipts.size)input=input.map(row=>{
      const previous=displayReceipts.get(row.key);
      if(!previous||row.requestId||row.turnId!==previous.turnId||row.text!==previous.text||
         row.originalQuestion!==true||row.openingSource!=='confirmed')return row;
      return {...row,displayRequestId:previous.requestId||previous.displayRequestId};
    });
    if(history){
      // 삭제가 확인된 행은 기준점에서 제외하고, 남아 있는 최신 행에만 저장 키를 연결한다.
      const original=chatSyncUserAliases(input,prior);
      if(original.size){
        input=input.map(row=>original.get(row.key)||row);
        current??=new Map();
        for(const row of original.values())current.set(row.key,row);
      }
    }
    const overlap=input.some(row=>prior.some(previous=>previous.key===row.key));
    this.rows=mergeChatSyncRows(prior,input,{older:history,range,current,olderBefore});
    const positions=new Map(),answers=new Map();
    for(const [index,row] of this.rows.entries()){
      positions.set(row.key,index);
      if(row.role==='assistant'&&chatFinalAnswer(row))answers.set(row.turnId,index);
    }
    if(deleted.size||aliases?.size){
      for(const [key,range] of [...this.ranges]){
        if(range===interval)continue; // Rebuilt together with its newly returned members.
        if(!range.members?.some(row=>deleted.has(row.key)||aliases?.has(row.key)))continue;
        this.ranges.delete(key);
        this.keepRange(range,range.members.map(row=>aliases?.get(row.key)||row));
      }
    }
    const openReplacements=new Set(),expandedAliases=new Set();
    for(const [key,group] of this.processes)if(!positions.has(key)){
      const status=this.turns.get(group.turnId)?.status;
      // 입력이 확정되면 직후 작업만 새 커서에서 다시 연다. 다른 묶음은 펼치지 않는다.
      if(group.open&&aliases?.has(key))expandedAliases.add(aliases.get(key).key);
      if(!cached&&(!history||range)&&deleted.has(key)&&group.open&&!group.afterAnswer&&(status==='completed'||chatTurnStopped(status)))
        openReplacements.add(group.turnId);
      this.cancelProcess(group);this.processes.delete(key);
    }
    for(const turn of page.turns||[]){
      const previous=this.turns.get(turn.id);
      if(!history||!previous){
        const unknown=turn.completionKnown===false||input.some(row=>row.turnId===turn.id&&row.turnCompletionKnown===false);
        this.turns.set(turn.id,{...previous,...turn,completionKnown:unknown?false:turn.completionKnown});
      }
      for(const descriptor of turn.processes||[]){
        if(!positions.has(descriptor.key))continue;
        const group=this.processes.get(descriptor.key)||{rows:[],turnId:turn.id,open:expandedAliases.has(descriptor.key)};
        if(!history||!group.cursor||!keepCurrent(descriptor.key)){
          if(group.cursor&&group.cursor!==descriptor.processCursor){
            this.cancelProcess(group);group.previous=null;group.next=null;group.loadedVersion=null;
            group.heldWindow=null;
            group.latestPrefixes=null;group.edgePrefix=null;
            group.recoveredAt=null;group.error=null;group.recovering=false;group.denied=false;
            group.rows=group.rows.filter(row=>!group.provisional?.has(row.key));
            group.provisional=null;group.archiveRead=false;
          }else if(group.archiveRead&&!group.denied&&!cached&&!this.target.offline&&!window.OfflineChatReader?.enabled){
            // 서버가 묶음을 확인한 뒤에만 보관함의 경계를 버린다. 첫 접속이 실패하면
            // 이미 받은 행과 이어 읽기 버튼은 그대로 쓸 수 있어야 한다.
            this.cancelProcess(group);
            group.archiveRead=false;group.error=null;group.loadedVersion=null;group.previous=null;group.next=null;
            group.edgePrefix=null;group.latestPrefixes=null;
          }
          group.cursor=descriptor.processCursor;
          group.version=descriptor.version;
        }
        // A process outside the latest window can only recover from its own range.
        const revision=history?this.version||descriptor.version:page.sourceVersion||descriptor.version;
        if(!cached&&(!history||!keepCurrent(descriptor.key))&&group.recovering&&group.recoveredAt!==revision){
          group.recoveredAt=revision;
          group.recovering=false;group.error=null;
        }
        this.processes.set(descriptor.key,group);
      }
    }
    // 완료 버튼은 최종 답변 앞의 작업만 접는다. 뒤에 붙은 메모리 출처 등은 별도로 읽는다.
    for(const [key,group] of this.processes){
      const answer=answers.get(group.turnId),index=positions.get(key);
      group.beforeAnswer=answer!==undefined&&index<answer;
      if(group.afterAnswer&&group.beforeAnswer&&this.turns.get(group.turnId)?.status==='completed'){
        this.cancelProcess(group);
        group.open=false;
      }
      group.afterAnswer=answer!==undefined&&index>answer;
      if(group.afterAnswer){group.open=true;group.closedByUser=false;}
    }
    if(openReplacements.size){
      // 최근 페이지는 삭제를 확정하지 않는다. 뒤따르는 범위 조회가 이전 그룹을
      // 제거하면 최근 창에서 이미 확인한 같은 턴의 대체 그룹에만 펼침을 이어 준다.
      const replacementKeys=new Set((history?this.recent||[]:page.index||page.rows||[]).map(row=>row.key));
      for(const [key,group] of this.processes)if(replacementKeys.has(key)&&openReplacements.has(group.turnId))group.open=true;
    }
    for(const file of page.files||[])if(!history||!this.files.has(file.id))this.files.set(file.id,file);
    // 첫 행의 키가 확정되면 이전 기록도 교체된 서버 커서에서 이어서 읽는다.
    if(aliases?.has(this.before))this.before=aliases.get(this.before).key;
    const complete=!history&&!cached&&!this.target.offline&&completeChatWindow(page);
    if(!range&&!keepEditCursor&&(history||!this.before||!overlap||complete)){
      if(complete&&this.olderRead){
        this.olderRead.controller.abort();
        this.olderRead=null;
      }
      this.before=page.before;this.hasMore=!!page.hasMore;
    }
    this.paint({cached,history});
    if(!cached){
      this.refreshRunning();
      for(const [key,group] of this.processes)if(group.open)void this.fillProcess(key);
    }
  }
  project(){
    const rows=[];
    const append=row=>{
      const turn=this.turns.get(row.turnId);
      rows.push({...row,id:row.id??row.key,order:rows.length,truncated:row.truncated??row.hasDetail,
        turnStatus:turn?.status??row.turnStatus,turnStartedAt:turn?.startedAt??row.turnStartedAt,
        turnCompletedAt:turn?.completedAt??row.turnCompletedAt,turnError:turn?.error??row.turnError,
        turnCompletionKnown:turn?.completionKnown??row.turnCompletionKnown});
    };
    for(const row of this.rows){
      if(row.kind!=='processPage'){append(row);continue;}
      const group=this.processes.get(row.key);
      if(!group)continue;
      const marker={...row,role:'activity',kind:'syncProcessPage',id:undefined,processKey:row.key};
      const filling=this.processLoading(group),slow=!!(group.backfill?.slow||group.loading?.slow);
      append({...marker,key:'process-earlier:'+row.key,pageDirection:'earlier',pageVisible:!!group.previous&&!filling&&!group.error});
      // 보충 조회가 지연되거나 실패해도 도착한 최신 작업을 숨기지 않는다.
      const held=group.heldWindow;
      const visible=held?mergeChatSyncRows(held.shown||held.rows,group.rows,{process:true,older:!!held.forward}):group.rows;
      for(const step of visible)append(step);
      const pageOffline=!!(group.error&&!group.denied&&(group.archiveRead||group.transientError)&&this.waitingForConnection());
      append({...marker,key:'process-later:'+row.key,pageDirection:'later',pageVisible:!!group.next||!!group.error||!!filling,
        pageOffline,pageError:!!group.error&&!pageOffline,pageLoading:!!filling,pageSlow:!!filling&&slow});
    }
    return rows;
  }
  processLoading(group){return !!(group.open&&!group.error&&(group.loading||group.backfill||group.filling)&&
    (group.previous||group.next||group.loading?.slow||group.backfill?.slow));}
  settleProcessProjection(key,group,wasLoading){
    if(!wasLoading||this.processLoading(group)||this.processes.get(key)!==group)return;
    // 백그라운드나 목록에서 완료되면 다음에 같은 채팅을 표시할 때 로딩 표시를 정리한다.
    this.processProjectionDirty=true;
    if(this.active())this.settleCancelledProcessView();
  }
  paint(options={}){
    this.host.renderSync({rows:this.project(),files:[...this.files.values()],before:this.before,hasMore:this.hasMore,value:this.value,...options});
    this.processProjectionDirty=false;
  }
  refreshRunning(){
    let repaint=false;
    for(const [key,group] of this.processes){
      const turn=this.turns.get(group.turnId),status=turn?.completionKnown===false&&turn.status==='completed'?undefined:turn?.status;
      if(status==='inProgress')group.open=group.wasRunning=true;
      // 권한 거부 등으로 조회를 보류해도 상태 전환은 그 시점에 처리한다.
      // 그래야 다음 감시 응답이 사용자의 새 수동 재시도를 취소하지 않는다.
      const ended=group.wasRunning&&(status==='completed'||chatTurnStopped(status));
      if(ended)group.wasRunning=false;
      if(group.denied||group.recovering||!group.open&&group.closedByUser)continue;
      // 화면은 중단된 작업과 최종 답변이 없는 완료 기록을 처음부터 펼쳐 둔다.
      const folded=status==='completed'&&group.beforeAnswer;
      if(chatTurnStopped(status)||status==='completed'&&!folded)group.open=true;
      const hadError=!!group.error;
      // 내용 버전에는 완료 상태가 포함되지 않는다. 전환 시 한 번만 실패한 실행본을
      // 정리하고, 이미 보이는 행은 완료본의 첫 페이지가 확인될 때까지 유지한다.
      if(ended&&!this.target.offline&&(group.loading||group.backfill||group.error||group.previous||group.next)){
        repaint||=this.processLoading(group)||!!group.previous||!!group.next;
        this.cancelProcess(group);
        group.error=null;group.loadedVersion=null;group.previous=null;group.next=null;
        group.edgePrefix=null;group.latestPrefixes=null;
      }
      if(group.error==='recent'&&group.failedVersion===group.version)continue;
      // 새 버전이 느림 표시 이후에 도착해도 진행 중이던 조회의 만료를 기다리지 않는다.
      if(group.loading?.slow&&group.loading.latest&&group.loading.version!==group.version&&group.loading.restart?.())continue;
      if((status==='inProgress'||chatTurnStopped(status)&&group.runningWindow)&&group.loadedVersion!==group.version){
        this.readProcess(key,'recent',this.target.offline?'manual':'live');
      }else if(status!=='inProgress'&&!group.loadedVersion&&!folded){
        this.readProcess(key,'recent','manual');
      }
      repaint||=hadError&&!group.error;
    }
    if(repaint)this.paint({process:true});
  }
  // 최신 창이 이동해도 앞쪽 기록이 같으면 이미 읽은 범위와 진행 중인 조회를 유지한다.
  joinProcessWindow(group,page){
    const prefixes=page.processPrefixes,prior=group.latestPrefixes;
    group.latestPrefixes=prefixes;
    const first=page.previous;
    const start=first&&prefixes?.[first]&&prior?group.rows.findIndex(row=>row.key===first):-1;
    if(start>=0&&Object.keys(prefixes).some(key=>prefixes[key]===prior[key])){
      // 최신 창 안에서 삭제된 항목은 이전 목록에만 남아 있을 수 있다.
      group.rows=group.rows.slice(0,start);
      return true;
    }
    // 앞부분을 편집했거나 두 창 사이에 빈 구간이 생기면 새 창에서 다시 잇는다.
    if(group.backfill){
      const old=group.backfill;
      group.backfill=null;group.filling=null;old.controller.abort();
    }
    if(prior&&prefixes){
      if(first&&group.rows.length){
        const rows=group.provisional?group.rows.filter(row=>!group.provisional.has(row.key)):group.rows;
        const held=group.heldWindow;
        if(!group.previous&&!group.next)group.heldWindow={rows,prefixes:prior};
        // 보충 중 또 창이 이동하면 확정된 행은 계속 표시하되, 검증된 앞부분과 구분한다.
        else if(held)held.shown=mergeChatSyncRows(held.shown||held.rows,rows,{process:true,older:!!held.forward});
        else group.heldWindow={rows};
      }
      group.rows=[];
    }
    return false;
  }
  async readProcess(key,direction,source='manual',retry=null){
    const group=this.processes.get(key);
    if(!group?.cursor||group.denied||group.recovering&&group.error||this.host.cached&&!this.target.offline||!this.active())return;
    // 이전 경계를 검증할 수 있을 때만 최신 요청과 이전 요청을 하나씩 병행한다.
    const backfill=direction==='earlier'&&!!group.edgePrefix&&!this.target.offline;
    const slot=backfill?'backfill':'loading',previous=group[slot],version=group.version;
    if(group.backfill&&direction!=='recent')return;
    if(previous&&(source!=='live'||direction!=='recent'||previous.direction==='recent'||previous.version===version))return;
    if(group.transientError?.direction===direction)group.transientError=null;
    if(direction==='recent'&&group.error===direction&&group.failedVersion!==version){
      clearTimeout(group.retryTimer);
      group.error=null;
    }
    // 자동으로 교체한 요청도 같은 페이지 순회에 속한다. 수동 재시도는 새로 시작한다.
    const seen=retry?.seen??group.filling?.seen;
    const controller=new AbortController();
    const loading=group[slot]={direction,version,controller};
    const archiveRead=this.target.offline||window.OfflineChatReader?.enabled;
    if(archiveRead)group.archiveRead=true;
    previous?.controller.abort();
    const status=this.turns.get(group.turnId)?.status;
    const query={key:group.cursor,...(direction==='earlier'?{before:group.previous,limit:100}:direction==='later'?{after:group.next,limit:100}:
      status==='inProgress'||chatTurnStopped(status)&&group.runningWindow?{after:'latest'}:
      status==='completed'&&group.open&&!this.target.offline?{limit:100}:{})};
    const current=()=>!controller.signal.aborted&&this.active()&&group[slot]===loading&&
      group.cursor===query.key&&this.processes.get(key)===group;
    const sameEdge=page=>!backfill||group.previous===query.before&&page?.processPrefixes?.[query.before]===group.edgePrefix;
    loading.latest=query.after==='latest';
    // 한 번의 무응답에 한해 교체한다. 연속 갱신마다 취소하면 느린 연결에서 한 페이지도 끝나지 않는다.
    loading.restart=()=>{
      if(retry||!current()||!group.open||group.denied||group.recovering||group.error===direction||
         this.target.offline||window.OfflineChatReader?.enabled||this.nativeNetworkAvailable===false)return false;
      group[slot]=null;group.filling=null;
      controller.abort();
      void this.readProcess(key,direction,source,{seen});
      this.paint({process:true});
      return true;
    };
    let slow;
    const watchProgress=()=>{
      clearTimeout(slow);
      if(!current())return;
      if(loading.slow){loading.slow=false;this.paint({process:true});}
      slow=setTimeout(()=>{
        if(!current())return;
        if(loading.latest&&group.version!==version&&loading.restart())return;
        loading.slow=true;
        if(group.open)this.paint({process:true});
        if(!retry&&!this.target.offline)slow=setTimeout(loading.restart,4000);
      },4000);
    };
    watchProgress();
    try{
      const page=await this.read('process',query,source,controller.signal,
        result=>current()&&group.version===version&&sameEdge(result),watchProgress);
      if(!current())return;
      if(!page){
        // 첫 페이지가 폐기되면 이전·다음 커서도 없다. 빈 묶음 안에 다시 읽을 경로를 남긴다.
        if(direction==='recent'&&group.version===version&&!group.error&&!group.previous&&!group.next){
          group.error=direction;group.failedVersion=version;
          this.paint({process:true});
        }
        return;
      }
      const currentVersion=group.version===version;
      if(!sameEdge(page))
        throw Object.assign(Error('Process history changed'),{code:'sync_cursor_changed'});
      // 교체한 요청은 이전 채우기 루프의 반복 검사 밖에서 끝날 수 있다.
      if(direction==='earlier'&&query.before&&page.previous===query.before||
         direction==='later'&&query.after&&page.next===query.after)throw Error('Process page did not advance');
      // 같은 그룹의 최근 결과는 표시하되, 갱신된 버전의 삭제와 페이지 경계까지 확정하지 않는다.
      if(!currentVersion&&!backfill&&query.after!=='latest')return;
      const joined=currentVersion&&direction==='recent'&&this.joinProcessWindow(group,page);
      // 완료된 첫 페이지와 실행 중이던 마지막 페이지에는 공통 키가 없을 수 있다.
      // 첫 페이지를 확인한 뒤에만 이전 꼬리를 내려놓고 next로 이어간다.
      if(currentVersion&&direction==='recent'&&status==='completed'&&!page.previous&&!this.target.offline){
        if(page.next&&group.runningWindow&&group.rows.length&&!group.previous&&!group.next)
          group.heldWindow={rows:group.rows,forward:true};
        group.rows=[];
        group.runningWindow=false;
      }
      const deleted=new Set(currentVersion&&!archiveRead?page.deleted||[]:[]);
      if(deleted.size&&group.heldWindow){
        group.heldWindow.rows=group.heldWindow.rows.filter(row=>!deleted.has(row.key));
        if(group.heldWindow.shown)group.heldWindow.shown=group.heldWindow.shown.filter(row=>!deleted.has(row.key));
      }
      let incoming=page.rows||[];
      if(!currentVersion&&!backfill||this.target.offline){
        const retained=new Map(group.rows.map(row=>[row.key,row]));
        if(archiveRead){
          group.provisional??=new Set();
          for(const row of incoming)if(!retained.has(row.key))group.provisional.add(row.key);
        }else if(!currentVersion){
          // 확정된 기록은 그대로 두고 임시 기록은 최신 한 페이지 분량만 보관한다.
          const keys=new Set(incoming.map(row=>row.key));
          group.provisional??=new Set();
          for(const key of group.provisional)if(!keys.has(key)){group.provisional.delete(key);deleted.add(key);}
          for(const row of incoming)if(!retained.has(row.key))group.provisional.add(row.key);
        }
        incoming=incoming.map(row=>{
          const previous=retained.get(row.key);
          return previous&&(!currentVersion||previous.version!==row.version)?previous:row;
        });
      }
      if(currentVersion&&!archiveRead&&direction==='recent'&&group.provisional){
        // 확정된 페이지를 기준으로 임시 항목을 교체한다. 이전 페이지의
        // 확정 항목은 기존 페이지 커서로 계속 읽을 수 있다.
        for(const key of group.provisional)deleted.add(key);
        group.provisional=null;
      }
      group.rows=mergeChatSyncRows(group.rows.filter(row=>!deleted.has(row.key)),incoming,{older:direction==='earlier',process:true});
      if(currentVersion||backfill){
        if(direction==='recent'&&!joined||direction==='earlier'){
          group.previous=page.previous;
          group.edgePrefix=page.previous&&page.processPrefixes?.[page.previous];
        }
        if(direction==='recent'||direction==='later')group.next=page.next;
        // 최신 창이 통째로 이동해도 같은 경계 이전의 키와 버전이 일치하면
        // 이미 받은 앞부분을 다시 읽지 않는다. 편집된 경우에는 끝까지 검증한다.
        const held=group.heldWindow;
        if(held?.prefixes&&backfill&&group.previous){
          const boundary=incoming.find(row=>held.prefixes[row.key]&&held.prefixes[row.key]===page.processPrefixes?.[row.key]);
          if(boundary){
            const start=held.rows.findIndex(row=>row.key===boundary.key);
            const end=group.rows.findIndex(row=>row.key===boundary.key);
            if(start>=0&&end>=0){
              group.rows=held.rows.slice(0,start).concat(group.rows.slice(end));
              group.previous=null;group.edgePrefix=null;
            }
          }
        }
        if(!group.previous&&!group.next)group.heldWindow=null;
        for(const file of page.files||[])if(currentVersion||!this.files.has(file.id))this.files.set(file.id,file);
      }
      if(direction==='recent')group.loadedVersion=version;
      group.runningWindow||=query.after==='latest';
      if(!group.denied&&(group.error===direction||currentVersion&&direction==='recent'&&!joined))group.error=null;
      this.paint({process:true});
    }catch(error){
      const denied=error.status===401||error.status===403;
      if(current()&&!group.denied&&(denied||group.version===version||backfill)){
        group.error=direction;
        group.failedVersion=version;
        // 최신 페이지와 이전 페이지가 병행돼도 권한 거부는 다른 요청의 복구로 지우지 않는다.
        if(denied){
          group.heldWindow=null;
          group.denied=true;group.recovering=false;
          this.cancelProcess(group);
        }else if(error.code==='sync_cursor_changed'){
          group.previous=null;group.next=null;group.loadedVersion=null;group.recovering=true;
          group.edgePrefix=null;group.latestPrefixes=null;
          if(group.recoveredAt!==(this.version||group.version)){
            this.liveInput=null;
            this.needsRefresh=true;this.cancelWatch();this.wake?.();
          }
        }else if(group.open&&error.code==='offline_fallback'){
          if(direction==='recent'&&!group.rows.length&&error.rows?.length){
            group.rows=error.rows;
            group.provisional=new Set(group.rows.map(row=>row.key));
          }
          // 같은 페이지가 재연결 직후에도 보관함으로 넘어가면 수동 재시도만 남긴다.
          if(!retry?.afterSync)group.transientError={direction,query,onSync:true};
        }else if(group.open&&!this.target.offline&&!window.OfflineChatReader?.enabled&&transientChatRead(error)){
          group.transientError={direction,query,seen,onSync:!!retry&&!retry.afterSync};
          // 타이머 재시도까지 실패하면 서버 응답이 다시 확인된 뒤에만 한 번 더 읽는다.
          if(retry){
            this.paint({process:true});
            return;
          }
          clearTimeout(group.retryTimer);
          group.retryTimer=setTimeout(()=>{
            group.retryTimer=null;
            if(!group.open||group.denied||!this.active()||this.processes.get(key)!==group||group.cursor!==query.key||
               group.error!==direction||group[slot]||window.OfflineChatReader?.enabled)return;
            if(direction==='earlier'&&group.previous!==query.before||direction==='later'&&group.next!==query.after)return;
            group.error=null;
            void this.readProcess(key,direction,'manual',{seen});
            this.paint({process:true});
          },800);
        }
        this.paint({process:true});
      }
    }finally{
      clearTimeout(slow);
      if(group[slot]===loading){
        const wasLoading=this.processLoading(group);
        group[slot]=null;
        if(group.open&&!group.filling&&!group.error)void this.fillProcess(key,seen);
        this.settleProcessProjection(key,group,wasLoading);
      }
    }
  }
  waitingForConnection(){
    return this.reconnecting||this.target.offline||window.OfflineChatReader?.enabled||this.nativeNetworkAvailable===false;
  }
  retryVisibleReads(){
    if(!this.active()||this.waitingForConnection())return;
    this.host.retryVisibleDetails?.();
    for(const [key,group] of this.processes){
      const retry=group.transientError;
      if(!retry?.onSync||group.loading||group.backfill||group.filling)continue;
      retry.onSync=false;
      const {direction,query,seen}=retry;
      if(!group.open||group.denied||group.recovering||group.error!==direction||group.cursor!==query.key||
         direction==='earlier'&&group.previous!==query.before||direction==='later'&&group.next!==query.after)continue;
      group.error=null;
      void this.readProcess(key,direction,'manual',{seen,afterSync:true});
      this.paint({process:true});
    }
  }
  async fillProcess(key,seen=new Set()){
    const group=this.processes.get(key);
    if(!group||group.filling||group.loading||group.backfill||group.error)return;
    const filling=group.filling={seen};
    try{
      while(group.open&&group.filling===filling&&this.processes.get(key)===group&&this.active()&&(!this.host.cached||this.target.offline)){
        const direction=group.loadedVersion!==group.version?'recent':group.previous?'earlier':group.next?'later':null;
        if(!direction||group.error||group.loading||group.backfill)break;
        const before=JSON.stringify([group.version,group.loadedVersion,group.previous,group.next]);
        if(seen.has(before)){
          group.error=direction;group.failedVersion=group.version;
          this.paint({process:true});break;
        }
        seen.add(before);
        await this.readProcess(key,direction);
        if(before===JSON.stringify([group.version,group.loadedVersion,group.previous,group.next]))break;
      }
    }finally{
      if(group.filling===filling){
        const wasLoading=this.processLoading(group);
        group.filling=null;
        this.settleProcessProjection(key,group,wasLoading);
      }
    }
  }
  processAction(key,direction){
    const group=this.processes.get(key);if(!group)return;
    // 보관함을 다시 읽느라 이미 예약한 서버 조회를 지우지 않는다.
    if(group.transientError&&this.waitingForConnection())return;
    const stalled=['loading','backfill'].filter(slot=>group[slot]?.slow);
    if(!stalled.length&&!group.error&&(group.backfill||group.loading||group.filling))return;
    clearTimeout(group.retryTimer);
    // 한 버튼에 두 방향이 함께 표시된다. 멈춘 요청만 취소하고 최신 창이 확인한 경계에서 과거를 잇는다.
    const requested=group.loading?.slow&&group.loading.direction==='recent'?'recent':
      group.error||group[stalled[0]]?.direction||direction;
    for(const slot of stalled){
      const read=group[slot];
      group[slot]=null;group.filling=null;
      read.controller.abort();
    }
    const lostCursor=requested==='earlier'&&!group.previous||requested==='later'&&!group.next;
    group.open=true;group.recovering=false;group.recoveredAt=null;
    group.error=null;group.denied=false;
    this.readProcess(key,lostCursor?'recent':requested);
    this.paint({process:true});
  }
  disclosure(turnId,open){
    const status=this.turns.get(turnId)?.status;
    let reset=false;
    for(const [key,group] of this.processes){
      if(group.turnId!==turnId||group.afterAnswer)continue;
      if(!open&&this.processLoading(group))reset=true;
      if(open&&!group.open&&(group.loading?.slow||group.backfill?.slow))reset=true;
      // 접을 때 중단한 자동 재시도는 다시 펼쳤을 때만 이어간다.
      if(open&&!group.open&&group.error&&group.transientError?.direction===group.error&&!group.denied&&!group.recovering&&
         !this.target.offline&&!window.OfflineChatReader?.enabled&&this.nativeNetworkAvailable!==false){
        group.error=null;group.transientError=null;
        reset=true;
      }
      group.open=open;
      group.closedByUser=!open&&chatTurnStopped(status);
      if(!open&&status==='completed'&&(group.runningWindow||group.loading||group.backfill)){
        group.rows=[];group.previous=null;group.next=null;group.runningWindow=false;group.loadedVersion=null;
        group.heldWindow=null;
        group.provisional=null;
        group.edgePrefix=null;group.latestPrefixes=null;
        reset=true;
      }
      if(!open)this.cancelProcess(group);
      if(open)void this.fillProcess(key);
    }
    if(reset)queueMicrotask(()=>{if(!this.abort.signal.aborted)this.paint({process:true});});
  }
  latest(){
    if(this.needsRefill){
      this.needsRefill=false;
      this.start('manual').catch(error=>{if(this.active()){this.needsRefill=true;this.host.syncNotice?.();if(error.code!=='read_cancelled')this.host.status(error.message);}});
    }
    if(this.deferred){
      const page=this.deferred;
      try{
        this.clearWindow();this.accept(page);
        this.recent=page.index||[];this.recentRange=page.range;this.deferred=null;
      }catch{
        // 이미 감시에 반영한 페이지를 여는 데 실패하면 최신 기록을 다시 읽는다.
        this.refreshLatest();this.host.status(timelineText('重新连接中'));
      }
    }
  }
  cancelWatch(){this.watch?.abort();}
  cancelRecent(){
    const read=this.recentRead;this.recentRead=null;read?.controller.abort();
    this.editBodyRead?.abort();this.editBodyRead=null;
  }
  cancelRangeRetry(){clearTimeout(this.rangeRetry);this.rangeRetry=null;}
  cancelHistory(){
    this.cancelRangeRetry();
    const history=this.historyRead,older=this.olderRead;
    this.historyRead=null;this.olderRead=null;
    history?.controller.abort();older?.controller.abort();
  }
  cancelProcess(group){
    clearTimeout(group.retryTimer);
    // 오프라인 뷰어가 첫 서버 응답을 직접 받는 동안 일반 감시 루프는 중지된다.
    // 이전 요청은 취소하되 같은 경계에서 실패했던 읽기는 정상 응답 뒤 한 번만 이어간다.
    if(group.transientError){
      group.transientError.onSync=!!this.reconnecting&&group.open&&!group.denied;
      group.transientError.seen=undefined;
    }
    const {loading,backfill}=group;
    group.loading=null;group.backfill=null;group.filling=null;
    loading?.controller.abort();backfill?.controller.abort();
  }
  cancelProcesses(){for(const group of this.processes.values())this.cancelProcess(group);}
  cancelProcessReads(){
    this.processProjectionDirty||=[...this.processes.values()].some(group=>this.processLoading(group));
    this.cancelProcesses();
    this.settleCancelledProcessView();
  }
  cancelReads({refreshProcessView=false}={}){
    this.initial?.cancel();this.cancelWatch();this.cancelRecent();this.cancelHistory();
    this.bodyReads?.abort();this.bodyReads=null;
    if(refreshProcessView)this.cancelProcessReads();else this.cancelProcesses();
  }
  settleCancelledProcessView(){
    // 취소한 조회는 완료 판정을 건너뛰므로 현재 화면의 로딩 표시를 바로 정리한다.
    if(this.processProjectionDirty&&!this.abort.signal.aborted&&this.host.active()&&this.target.authorized?.()!==false){
      this.paint({process:true});
    }
  }
  refreshLatest({preserveRecent=false}={}){
    this.needsRefresh=true;
    this.cancelRangeRetry();
    const history=this.historyRead;this.historyRead=null;
    this.cancelWatch();
    // A confirmation read can queue behind a recent history scan in progress.
    if(!preserveRecent)this.cancelRecent();
    history?.controller.abort();this.wake?.();
  }
  resume(){
    this.liveInput=null;
    for(const group of this.processes.values())if(group.open&&group.error&&!group.denied){
      this.processProjectionDirty=true;
      // 이어 읽기를 실패한 경우 기존 행과 경계를 보존한다. 무효 커서는 실패 처리 시 이미 지운다.
      const resumePage=group.error==='earlier'&&group.previous||group.error==='later'&&group.next;
      const transient=group.transientError?.direction===group.error;
      group.transientError=null;
      if(resumePage&&transient&&!group.recovering){group.error=null;continue;}
      group.error=null;group.loadedVersion=null;group.previous=null;group.next=null;group.recoveredAt=null;
      group.edgePrefix=null;group.latestPrefixes=null;
    }
    this.refreshLatest();
  }
  pause(ms){return new Promise(resolve=>{const timer=setTimeout(()=>this.wake(),ms);this.wake=()=>{clearTimeout(timer);this.wake=null;resolve();};});}
  async updates(){
    if(this.loop||this.abort.signal.aborted)return;
    this.loop=true;
    const nativeState='codexbridge-native-offline-state';
    const onlineTimeline=()=>!this.reconnecting&&!this.target.offline&&!window.OfflineChatReader?.enabled;
    const watchActive=()=>this.active()&&onlineTimeline()&&this.nativeNetworkAvailable!==false;
    let wasActive=this.active(),networkEpoch,recoverRecent=false;
    const lifecycle=event=>{
      if(event.type==='beforeunload'||event.type==='pagehide')this.pageHidden=true;
      if(event.type==='pageshow'||event.type==='bridge-navigation-resumed')this.pageHidden=false;
      let networkChanged=event.type==='bridge-channel-changed';
      if(event.type===nativeState&&window.CodexBridgeNativeOffline){
        const {networkAvailable,networkEpoch:epoch}=event.detail||{};
        if(typeof networkAvailable==='boolean'){
          networkChanged=networkAvailable&&this.nativeNetworkAvailable===false;
          this.nativeNetworkAvailable=networkAvailable;
        }
        if(typeof epoch==='string'&&epoch){
          networkChanged||=epoch!==networkEpoch;
          networkEpoch=epoch;
        }
      }
      const active=this.active();
      if(!active)this.cancelReads({refreshProcessView:true});
      else if(onlineTimeline()){
        if(this.nativeNetworkAvailable===false)this.cancelReads({refreshProcessView:true});
        else if(networkChanged||!wasActive||event.type==='online'||event.type==='pageshow'){
          // 네트워크가 계속 온라인이어도 이전 네트워크의 요청은 취소하고 현재 채팅만 갱신한다.
          if(networkChanged){recoverRecent=true;this.cancelReads({refreshProcessView:true});}
          this.resume();
          // 복귀 직후 최신 대화 조회가 느려도 펼쳐 둔 작업의 중단된 페이지는 바로 잇는다.
          for(const [key,group] of this.processes){
            if(!group.open||group.denied||group.recovering)continue;
            void this.fillProcess(key);
            this.processProjectionDirty||=this.processLoading(group);
          }
        }
      }
      if(active)this.settleCancelledProcessView();
      wasActive=active;
      this.wake?.();
    };
    const events=['bridge-chat-foreground',nativeState,'bridge-channel-changed','offline','online','beforeunload','pagehide','pageshow','bridge-navigation-resumed'];
    for(const event of events)window.addEventListener(event,lifecycle);
    document.addEventListener('visibilitychange',lifecycle);
    try{
      while(!this.abort.signal.aborted){
        if(!watchActive()||this.needsRefill&&!this.host.submissionRefreshPending){await this.pause(350);continue;}
        const meta=this.value?.session||this.value?.meta;
        const live=meta?.status==='active'||meta?.requests?.length;
        let delay=live?500:2400;
        try{
          this.refreshRunning();
          if(!this.enabled||this.needsRefresh||recoverRecent){
            this.needsRefresh=false;
            const refreshed=await this.start(this.enabled?'live':'manual');
            if(refreshed){
              recoverRecent=false;
              this.retryVisibleReads();
            }
            if(!refreshed||!this.value?.liveTail)this.refreshHistory();
          }else{
            const needSubmissionState=this.host.submissionRefreshPending;
            const params=this.version&&!needSubmissionState?{ifVersion:this.version}:{},start=Date.now();
            if(!live&&params.ifVersion&&this.waitSupported!==false)params.waitMs=8000;
            const watch=this.watch=new AbortController();
            let update;
            try{update=await this.read('watch',params,'live',watch.signal);}
            catch(error){
              if(watch.signal.aborted)continue;
              if(params.waitMs&&[400,422].includes(error.status)){this.waitSupported=false;continue;}
              throw error;
            }finally{this.watch=null;}
            if(watch.signal.aborted)continue;
            if(watchActive()&&update&&!update.notModified&&(needSubmissionState||update.version!==this.version)){
              const revisionAtRead=this.host.submissionRevision;
              const page=await this.readRecent('live');
              if(page&&watchActive()){
                const accepted=await this.mergeRecent(page,revisionAtRead);
                // 좁은 실행 화면을 받을 때마다 과거 범위를 다시 읽지 않는다.
                // 재연결과 실행 종료 시에는 보관한 범위를 다시 대조한다.
                if(!page.liveTail)this.refreshHistory(0,new Set(),!accepted);
              }
            }
            if(update&&watchActive())this.retryVisibleReads();
            if(params.waitMs&&update){this.waitSupported=update.waitSupported===true;if(this.waitSupported)delay=Math.max(0,250-(Date.now()-start));}
          }
        }catch(error){
          if(this.abort.signal.aborted)return;
          if(this.unavailable(error)){this.host.syncUnavailable?.();return;}
          if(transientChatRead(error))recoverRecent=true;
          if(this.active()){
            this.host.syncStrictReviewNotice?.(false);
            this.host.status(timelineText('重新连接中'));
          }
          delay=3000;
        }
        if(delay&&!this.needsRefresh)await this.pause(delay);
      }
    }finally{
      this.loop=false;
      for(const event of events)window.removeEventListener(event,lifecycle);
      document.removeEventListener('visibilitychange',lifecycle);
    }
  }
}
