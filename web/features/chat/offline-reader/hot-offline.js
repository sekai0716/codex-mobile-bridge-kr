'use strict';
(() => {
  const reader=window.OfflineChatReader;
  if(!reader||reader.cold)return;
  let visit,opening,proof,retry,networkAvailable,health;

  function route(){return typeof browserNavigation==='undefined'?null:browserNavigation.read();}
  function timeline(selected){
    if(!selected)return null;
    return selected.provider==='codex'?chatTimeline:desktopSessions.syncTimeline;
  }
  function sessionPath(selected){
    if(selected.provider==='codex')return sessionUrl(selected.id,'sync',selected.host);
    return desktopSessions.path('sync',selected.id,selected.provider);
  }
  const query=(path,params)=>path+(path.includes('?')?'&':'?')+new URLSearchParams(params);
  const stillHere=v=>visit===v&&window.BridgeChatSyncCache?.owner===v.owner;
  function keepReadingLayout(selected){
    if(!selected)return;
    const codex=selected.provider==='codex';
    const form=codex?document.getElementById('composer'):desktopSessions.form;
    const notice=codex?document.getElementById('notice'):desktopSessions.notice;
    if(!form||!notice)return;
    const hidden=notice.hidden;
    notice.classList.add('offline-readonly-notice');
    const reconnect=codex?document.getElementById('reconnect'):null;
    const reconnectHidden=reconnect?.hidden;
    if(reconnect)reconnect.hidden=false;
    return (restoreNotice=true)=>{
      notice.classList.remove('offline-readonly-notice');
      if(restoreNotice){
        notice.hidden=hidden;
        if(reconnect)reconnect.hidden=reconnectHidden;
      }
    };
  }
  async function transport(v,action,fields){
    if(!stillHere(v))throw Error('Offline identity changed');
    if(action==='reconnect')return reconnect();
    if(action==='close'){window.BridgeNavigation?.back();return Promise.resolve({});}
    if(!v.native)throw Error('Offline history unavailable');
    const type={attachment:'transferAttachment',attachmentOpen:'transferAttachmentOpen',list:'list',session:'session'}[action];
    if(!type)throw Error('Offline history is read only');
    const value=await window.CodexBridgeNativeOffline.request({type,...fields,gatewayId:v.owner.gatewayId,identity:v.owner.identity});
    if(!stillHere(v))throw Error('Offline identity changed');
    return value;
  }
  function finished(){
    clearTimeout(retry);retry=null;
    visit?.release?.();
    visit=null;reader.disableHot();
    document.dispatchEvent(new CustomEvent('bridge-hot-offline',{detail:{active:false}}));
  }
  function leaveLayout(){
    if(!visit?.release)return;
    visit.release(false);visit.release=null;
  }
  function schedule(){
    clearTimeout(retry);
    if(visit&&!document.hidden&&networkAvailable!==false&&navigator.onLine!==false)
      retry=setTimeout(()=>{void reconnect().catch(()=>{});},8000);
  }
  async function enterOffline(){
    if(opening)return opening;
    if(visit)return true;
    const owner=window.BridgeChatSyncCache?.owner;
    if(!owner||document.getElementById('app')?.hidden!==false)return false;
    const v=visit={owner,native:!!window.CodexBridgeNativeOffline};
    const selected=route(),view=timeline(selected);
    v.route=selected;v.release=keepReadingLayout(selected);
    window.BridgeChatSyncCache.requireValidation();
    reader.enableHot((action,fields)=>transport(v,action,fields));
    view?.cancelWatch();
    document.dispatchEvent(new CustomEvent('bridge-hot-offline',{detail:{active:true}}));
    if(selected)reader.showStatus?.();
    if(!v.native){schedule();return true;}
    const start=async()=>{
      try{
        const list=await reader.refreshList();
        if(!stillHere(v))return false;
        let syncedAt;
        if(selected&&view?.syncTarget&&view===timeline(route())){
          const target=view.syncTarget;
          target.offline=true;
          // Prime offline pagination without replacing the messages already on screen.
          const page=await reader.request(query(sessionPath(selected),{mode:'recent'})).catch(()=>null);
          if(stillHere(v)&&view===timeline(route())&&page){
            v.original={view,before:view.before,hasMore:view.hasMore,offlineBefore:page.before};
            const anchor=view.capture(),following=view.following&&view.atBottom();
            view.before=page.before;view.hasMore=page.hasMore;view.historyStatus();
            view.following=following;view.restore(anchor,following);
            syncedAt=page.meta?.offlineSync;
          }
        }
        if(!stillHere(v))return false;
        syncedAt??=(list.sessions||[]).reduce((latest,s)=>Math.max(latest,Number(s.syncedAt)||0),0);
        reader.showStatus?.(syncedAt);
        document.dispatchEvent(new CustomEvent('bridge-hot-offline',{detail:{active:true,syncedAt}}));
        schedule();return true;
      }catch{
        if(stillHere(v)){schedule();return true;}
        return false;
      }
    };
    opening=start().finally(()=>{opening=null;});
    return opening;
  }
  function gatewayResponds(owner){
    if(health?.owner===owner)return health.task;
    const controller=new AbortController(),deadline=setTimeout(()=>controller.abort(),3000);
    const check={owner};
    check.task=api('/api/auth',undefined,controller.signal,()=>window.BridgeChatSyncCache?.owner===owner,true)
      .then(auth=>typeof auth.authenticated==='boolean'&&auth.online!==false)
      .catch(error=>error.status===401||error.status===403)
      .finally(()=>{clearTimeout(deadline);if(health===check)health=null;});
    health=check;
    return check.task;
  }
  async function fallback(path,body,signal,error){
    if(signal?.aborted)throw error;
    const owner=window.BridgeChatSyncCache?.owner;
    const gatewayError=[502,503,504,522,523,524,530].includes(error.status);
    if(!visit && owner && networkAvailable!==false && navigator.onLine!==false && gatewayError && path!=='/api/auth'){
      const reachable=await gatewayResponds(owner);
      if(signal?.aborted||window.BridgeChatSyncCache?.owner!==owner||reachable&&!visit)throw error;
    }
    if(gatewayError)window.BridgeMobileHandoff?.unreachable();
    if(!await enterOffline()||signal?.aborted||body!==undefined)throw error;
    return reader.request(path);
  }
  async function resumeTimeline(v,selected,view,online,signal){
    const target=view.syncTarget,sync=view.sync;
    const sameView=()=>view===timeline(selected)&&view.syncTarget===target&&
      !view.abort.signal.aborted&&target.authorized?.()!==false;
    const retained=()=>online()&&sameView();
    const selectedRoute=JSON.stringify(selected);
    const stillSelected=current=>JSON.stringify(current)===selectedRoute;
    const wasOffline=target.offline,original=v.original;
    const stayed=()=>original?.view===view&&view.before===original.offlineBefore;
    const hold={};
    const ownsView=()=>sync.reconnecting===hold&&retained()&&stillSelected(route());
    let merged=false,restoredBoundary=false;
    try{
      if(sameView()){
        // The handoff owns the first gateway page until its cursor is ready.
        // Stop the existing loop before finished() disables the archive reader.
        sync.reconnecting=hold;sync.cancelReads({refreshProcessView:true});
      }
      finished();
      if(!ownsView())return false;
      const submissionRevision=view.submissionRevision;
      const fresh=await view.syncRead('recent',{},'manual',signal);
      if(!ownsView()||!sync.active()||signal.aborted||!Array.isArray(fresh?.index))return false;
      target.offline=false;
      // The archive and gateway issue different history cursors. Preserve the
      // original gateway boundary if the reader stayed in the same window.
      const keep=stayed();
      restoredBoundary=keep;
      if(wasOffline){
        view.before=keep?original.before:fresh.before;
        view.hasMore=keep?original.hasMore:fresh.hasMore;
      }
      const applied=await view.mergeSyncRecent(fresh,submissionRevision,signal);
      if(!ownsView()||signal.aborted||applied!==true)return false;
      merged=true;
      return true;
    }finally{
      const held=sync.reconnecting===hold,current=route();
      if(held)sync.reconnecting=null;
      // Codex's list can retain the same timeline for reopening. Let it
      // leave archive mode without applying a background snapshot.
      if(held&&retained()&&(!current||stillSelected(current))){
        target.offline=false;
        if(merged){
          sync.retryVisibleReads();
        }else{
          if(wasOffline){
            const keep=stayed()||restoredBoundary&&view.before===original.before;
            sync.before=view.before=keep?original.before:null;
            sync.hasMore=view.hasMore=keep?original.hasMore:false;
          }
          // Proof already ended the offline visit. The live loop now owns
          // retries, including when the initial gateway read failed or paused.
          sync.refreshLatest();
        }
        if(!view.syncLoop)void view.syncUpdates();
        view.wakeSync?.();
      }
    }
  }
  async function reconnect(){
    if(proof)return proof;
    const v=visit;
    if(!v||document.hidden)return false;
    const attempt=async()=>{
      const selected=route(),routeKey=JSON.stringify(selected);
      const sameRoute=()=>JSON.stringify(route())===routeKey;
      const current=()=>stillHere(v)&&!document.hidden&&sameRoute();
      const online=()=>!visit&&window.BridgeChatSyncCache?.owner===v.owner;
      const abort=new AbortController(),deadline=setTimeout(()=>abort.abort(),7000);
      try{
        const auth=await api('/api/auth',undefined,abort.signal,current,true);
        if(!current())return false;
        if(!auth.authenticated){finished();authLost(auth.authStatus);return false;}
        if(auth.online===false)return false;
        if(auth.sessionSync?.version!==1||auth.sessionSync.gatewayId!==v.owner.gatewayId||auth.sessionSync.identity!==v.owner.identity){
          finished();showLogin();await enter(auth);return false;
        }
        if(selected){
          const page=await api(query(sessionPath(selected),{mode:'recent',indexOnly:1,limit:1}),undefined,abort.signal,current,true);
          if(!current()||!Array.isArray(page.index))return false;
        }
        const view=timeline(selected);
        if(view?.syncTarget){
          if(!await resumeTimeline(v,selected,view,online,abort.signal))return false;
        }else{
          finished();
          if(!online()||!sameRoute())return false;
          if(!selected){
            if(isCodexClient(clientNavigation.provider))await loadList(true);else await desktopSessions.refresh();
          }
        }
        if(!online()||!sameRoute()||document.hidden||abort.signal.aborted)return false;
        void window.BridgeOfflineComposer?.flush();
        return true;
      }catch{return false;}finally{clearTimeout(deadline);}
    };
    proof=attempt().finally(()=>{proof=null;if(visit)schedule();});
    return proof;
  }
  function change(available){
    networkAvailable=available;
    if(document.hidden)return;
    if(!available){clearTimeout(retry);void enterOffline();}
    else if(visit)void reconnect();
  }
  window.addEventListener('offline',()=>change(false));
  window.addEventListener('online',()=>change(true));
  window.addEventListener('codexbridge-native-offline-state',event=>{
    const available=event.detail?.networkAvailable;
    if(typeof available==='boolean'&&available!==networkAvailable)change(available);
  });
  document.addEventListener('visibilitychange',()=>{
    if(document.hidden){clearTimeout(retry);return;}
    if(networkAvailable===false||navigator.onLine===false)void enterOffline();
    else if(visit)void reconnect();
  });
  document.addEventListener('bridge-auth-lost',()=>{if(visit)finished();});
  document.addEventListener('bridge-offline-leave',leaveLayout);
  document.addEventListener('bridge-chat-visible',()=>{
    if(visit?.release&&JSON.stringify(route())!==JSON.stringify(visit.route))leaveLayout();
  });
  window.BridgeHotOffline={fallback,reconnect};
})();
