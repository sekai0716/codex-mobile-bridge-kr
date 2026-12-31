'use strict';
const chatSyncForeground=()=>!globalThis.document?.hidden&&globalThis.window?.BridgeChatForeground!==false&&
  (globalThis.navigator?.onLine!==false||!!globalThis.window?.OfflineChatReader?.enabled);
function chatSyncScope(provider,host,id,legacyScope){
  return window.BridgeChatSyncCache?.scope(provider,host,id,legacyScope)||'';
}
async function chatSyncWithin(lookup){
  let timer;
  try{return await Promise.race([lookup.catch(()=>null),new Promise(resolve=>{timer=setTimeout(()=>resolve(null),50);})]);}
  finally{clearTimeout(timer);}
}
async function chatSyncSaved(cache,scope,mode,params,source,legacyScope){
  const lookup=(async()=>{
    if(mode==='body'){
      const body=await cache.read(scope,mode,params);
      if(body?.version===params.version&&body.offset===params.offset&&Array.isArray(body.files))return {body};
    }
    return {known:await cache.known(scope,mode,params,source,{legacyScope})};
  })();
  // Bound cache work for a manual read or a process not yet opened in this page.
  return chatSyncWithin(lookup);
}
async function readChatSyncWithDeadline(mode,signal,load){
  if(signal?.aborted)return null;
  const controller=new AbortController();
  let cancel,timer,restartDeadline;
  const stopped=new Promise((resolve,reject)=>{
    cancel=()=>{resolve(null);controller.abort(signal.reason);};
    restartDeadline=()=>{
      clearTimeout(timer);
      timer=setTimeout(()=>{
        reject(Object.assign(Error('Chat sync read timed out'),{code:'sync_read_timeout'}));
        controller.abort();
      },mode==='watch'?15000:30000);
    };
    restartDeadline();
  });
  signal?.addEventListener('abort',cancel,{once:true});
  try{return await Promise.race([stopped,load(controller.signal,restartDeadline)]);}
  finally{clearTimeout(timer);signal?.removeEventListener('abort',cancel);}
}
async function readChatSync(target,mode,params={},source='manual',isActive=chatSyncForeground,signal,canStore,onProgress,verify){
  const cache=window.BridgeChatSyncCache,offline=window.OfflineChatReader?.enabled;
  const history=source!=='prefetch'&&!offline&&cache?.beginHistoryRead?.(target.scope,mode);
  if(history)signal?.addEventListener('abort',history.close,{once:true});
  try{
    const load=(requestSignal,onScanProgress)=>readChatSyncPage(target,mode,params,source,isActive,requestSignal,cache,{history,canStore,verify},()=>{
      onScanProgress?.();onProgress?.();
    });
    // 보관함의 작업·본문 조회도 응답을 기다리다 화면에 남지 않게 취소와 기한을 적용한다.
    if(!offline||mode==='process'||mode==='body')return await readChatSyncWithDeadline(mode,signal,load);
    return await load(signal);
  }
  finally{if(history){signal?.removeEventListener('abort',history.close);history.close();}}
}
async function readChatSyncPage(target,mode,params,source,isActive,signal,cache,storage,onScanProgress){
  const active=()=>!signal?.aborted&&isActive();
  const reader=window.OfflineChatReader;
  if(reader?.enabled){
    if(source!=='manual'||mode==='watch'||signal?.aborted||!active()||target.authorized?.()===false)return null;
    const query=new URLSearchParams({mode,...params});
    return reader.request(target.url+(target.url.includes('?')?'&':'?')+query);
  }
  if(mode==='watch'||mode==='body'&&params.file!==undefined){
    if(signal?.aborted||!active()||target.authorized&&!target.authorized())return null;
    const query=new URLSearchParams({mode,...params});
    const page=await target.request(target.url+(target.url.includes('?')?'&':'?')+query,undefined,signal,target.authorized);
    return active()&&target.authorized?.()!==false?page:null;
  }
  const independent=source!=='prefetch'&&cache?.onlineKnown;
  let known=independent&&target.scope?cache.onlineKnown(target.scope,mode,params,source):undefined;
  const saved=independent&&target.scope&&!window.CodexBridgeNativeOffline&&(source==='manual'||mode==='process'&&known.cold)
    ?await chatSyncSaved(cache,target.scope,mode,params,source,target.legacyScope):null;
  if(saved?.known)known=Object.assign(saved.known,{network:true,revision:known.revision,body:known.body});
  const reusable=body=>body?.version===params.version&&body.offset===params.offset&&Array.isArray(body.files)&&
    storage.canStore?.(body)!==false;
  // 직전 복구 결과가 아직 디스크에 기록되는 중이면 메모리의 유효한 본문을 사용한다.
  const cached=mode==='body'&&target.scope?(independent?[saved?.body,known?.body].find(reusable):
    await cache?.read(target.scope,mode,params)):null;
  if(!active()||target.authorized&&!target.authorized())return null;
  if(mode==='body'&&cached&&(independent||reusable(cached))){
    const page=independent?cache.onlinePage(target.scope,mode,params,cached,known):cached;
    return page?.discarded?null:page;
  }
  const fetchPage=async (known,full=false)=>{
    let scan='',restarted=false;
    const seen=new Set();
    while(active()&&(!target.authorized||target.authorized())){
      const query=new URLSearchParams({mode,...params});
      for(const [key,value] of known||[])query.append(key,value);
      // 접힌 작업 수백 건이 캐시를 채워도 삭제 확인에는 실제 대화 행을 보낸다.
      if(mode==='range'&&storage.verify?.length){
        query.delete('known');
        for(const row of storage.verify.slice(-80)){
          if(!row.version||row.key===params.end)continue;
          // A visible key still matters for deletion checks after its body
          // leaves the cache. Only advertise a reusable version we still hold.
          const version=(!full&&known?.resident?.get(row.key)?.version)||'0'.repeat(24);
          query.append('known',row.key+':'+version);
        }
        // The online cache filters cleared turns on receipt and again before
        // writing. Keep the deletion check when both hint sets cannot fit.
        if(query.toString().length>6500&&independent&&target.scope)query.delete('omitTurn');
        if(query.toString().length>6500)query.delete('known');
      }
      if(scan)query.set('scan',scan);
      const value=await target.request(target.url+(target.url.includes('?')?'&':'?')+query,undefined,signal,target.authorized);
      if(!active())return null;
      if(!value?.pending)return value;
      if(value.scanReset&&!restarted){scan='';seen.clear();restarted=true;continue;}
      if(!value.scan||seen.has(value.scan))throw Error(BridgeI18n.t('读取失败，点击重试'));
      scan=value.scan;
      seen.add(scan);
      // Each continuation advances the server's history scan. Only a stalled
      // read should expire, even if a complete scan takes several requests.
      onScanProgress?.();
    }
    return null;
  };
  if(target.scope){
    if(!independent)known=await cache?.known(target.scope,mode,params,source,{legacyScope:target.legacyScope});
    if(known?.skip)return null;
  }
  if(!active())return null;
  // 미완성 이미지가 디스크에 남아 있어도 같은 버전의 본문을 다시 받을 수 있어야 한다.
  if(mode==='body'&&storage.canStore)known?.delete('ifVersion');
  let wire=await fetchPage(known);
  if(!wire)return null;
  // A body edit resets the server's chunk offset/version. Let the renderer
  // refresh its row, but never persist that reply against the old row preview.
  if(mode==='body'&&(wire.key!==params.key||wire.version!==params.version||wire.offset!==params.offset))return wire;
  if(mode==='body'&&storage.canStore?.(wire)===false)throw Error(BridgeI18n.t('Image preview unavailable'));
  // A network read can finish from the offline archive when its connection drops.
  if(window.OfflineChatReader?.enabled)return source==='manual'?wire:null;
  if(known?.probe){
    if(!active()||target.authorized&&!target.authorized())return null;
    const validation=known;
    known=independent?await chatSyncWithin(cache.afterProbe(known,wire)):await cache.afterProbe(known,wire);
    if(!known&&independent){
      if(validation.generation!==cache.generation||validation.epoch!==cache.epoch)return null;
      known=cache.onlineKnown(target.scope,mode,params,source);
    }
    if(!known||known.skip||!active())return null;
    if(independent)Object.assign(known,{network:true,source:validation.source,nativeBinding:validation.nativeBinding});
    wire=await fetchPage(known);
    if(!wire)return null;
  }
  if(!active()||target.authorized&&!target.authorized())return null;
  if(!target.scope||!cache)return wire;
  if(independent){
    let page=cache.onlinePage(target.scope,mode,params,wire,known,storage);
    if(page?.discarded)return null;
    if(!page&&!window.CodexBridgeNativeOffline){
      const hydrated=await chatSyncWithin(cache.hydrateOnline(target.scope,wire,known));
      if(!active())return null;
      if(hydrated){known=hydrated;page=cache.onlinePage(target.scope,mode,params,wire,known,storage);}
      if(page?.discarded)return null;
    }
    if(!page){
      wire=await fetchPage(undefined,true);
      if(!wire||!active()||target.authorized?.()===false)return null;
      page=cache.onlinePage(target.scope,mode,params,wire,known,storage);
      if(page?.discarded)return null;
      if(!page&&source!=='manual'&&known.bans?.size)return null;
    }
    // Persistence is a separate lane. It cannot delay an authenticated response.
    if(storage.canStore?.(wire)!==false){
      const stored=storage.history?cache.historyCachePage(wire,storage.history):wire;
      if(stored)void cache.write(target.scope,mode,params,stored,{source,title:target.title,validation:known}).catch(()=>{});
    }
    return page||wire;
  }
  const page=await cache.write(target.scope,mode,params,wire,{
    source,title:target.title,legacyScope:target.legacyScope,validation:known
  });
  if(page?.discarded)return null;
  if(page)return {...wire,...page,meta:wire.meta,session:wire.session};
  if(!wire.notModified&&!wire.unchanged?.length)return wire;
  if(source!=='manual'||!active())return null;
  // A cache record may have been evicted between conditional request and commit.
  const full=await fetchPage(undefined,true);
  if(!full)return null;
  if(target.authorized&&!target.authorized())return null;
  const written=await cache.write(target.scope,mode,params,full,{source,title:target.title,legacyScope:target.legacyScope,validation:known});
  return written?.discarded?null:full;
}
function beginSelectedChatSync(target,active){
  const token=target.focusToken=Symbol();
  let removedTurns;
  const controller=new AbortController();
  const cleared=event=>{
    const affected=event.detail?.turnsByScope?.[target.scope];
    if(affected?.length)removedTurns=affected;
  };
  if(target.scope)window.addEventListener('bridge-cache-cleared',cleared);
  const close=()=>{if(target.scope)window.removeEventListener('bridge-cache-cleared',cleared);};
  window.BridgeSyncPrefetch?.focus(target.scope,token);
  const valid=()=>!controller.signal.aborted&&!removedTurns&&(!target.authorized||target.authorized());
  const promise=readChatSync(target,'recent',{},'manual',()=>valid()&&active()&&chatSyncForeground(),controller.signal)
    .then(page=>({page}),error=>({error}));
  const cache=window.BridgeChatSyncCache,epoch=cache?.epoch,generation=cache?.generation;
  // An already authorized tab can read its local preview while loading the renderer.
  const mayPreview=()=>valid()&&cache?.active(target.scope)&&cache.epoch===epoch&&
    cache.generation===generation;
  const preview=target.scope&&active()&&chatSyncForeground()&&mayPreview()
    ?cache.localPreview(target.scope).catch(()=>null):null;
  return {
    promise,preview,mayPreview,close,get removedTurns(){return removedTurns;},
    valid,
    cancel(){controller.abort();close();window.BridgeSyncPrefetch?.settled(target.scope,token);}
  };
}
window.BridgeChatSync={foreground:chatSyncForeground,scope:chatSyncScope,read:readChatSync,begin:beginSelectedChatSync,
  prefetch:target=>readChatSync(target,'recent',{},'prefetch',target.active||chatSyncForeground)
};
