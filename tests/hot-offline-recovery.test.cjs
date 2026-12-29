'use strict';
const test=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');

const archive={before:'archive-cursor',hasMore:true};
const row=text=>({key:'reply',role:'assistant',turnId:'turn',text});
const recent=(text,before='gateway-cursor')=>{
  const rows=[row(text)];
  return {index:rows,rows,before,hasMore:true,sourceVersion:text,meta:{status:'active'}};
};
const settled=()=>new Promise(setImmediate);
const pending=()=>new Promise(()=>{});
function fixture({native=true,transport=false}={}){
  const window=new EventTarget(),document=new EventTarget(),timers=new Map();
  document.getElementById=id=>id==='app'?{hidden:false}:null;
  document.hidden=false;
  window.top=window;window.prompt=()=>'';
  const owner={gatewayId:'test-gateway',identity:'original-owner'};
  window.BridgeChatSyncCache={owner,requireValidation(){}};
  window.OfflineChatReader={
    enabled:false,enableHot(){this.enabled=true;},disableHot(){this.enabled=false;},
    async refreshList(){return {sessions:[]};},async request(){return archive;},showStatus(){},
  };
  let flushes=0,selected=null,proofs=0;
  window.BridgeOfflineComposer={flush(){flushes++;}};
  window.BridgeChatSync={
    foreground:()=>!document.hidden&&window.BridgeChatForeground!==false,
    read:(target,...args)=>target.read(...args),
  };
  const desktopSessions={syncTimeline:null,path:()=>'/fixture/desktop/sync'};
  const context=vm.createContext({
    window,document,navigator:{onLine:true,userAgent:'BridgeMobile/2.2.2-Android'},
    CustomEvent,Event,AbortController,URLSearchParams,
    setTimeout:(fn,ms)=>{const id=Symbol();timers.set(id,{fn,ms});return id;},
    clearTimeout:id=>timers.delete(id),timelineText:text=>text,
    chatTurnStopped:status=>['interrupted','failed'].includes(status),chatFinalAnswer:row=>row.phase==='final_answer',
    browserNavigation:{read:()=>selected},chatTimeline:null,desktopSessions,sessionUrl:()=>'/fixture/codex/sync',
    api:async(path,body,_signal,_current,onlineOnly)=>{
      assert.equal(body,undefined);assert.equal(onlineOnly,true);
      if(path==='/api/auth'){
        proofs++;
        return {authenticated:true,online:true,sessionSync:{version:1,...owner}};
      }
      assert.match(path,/[?&]indexOnly=1(?:&|$)/);
      return {index:[]};
    },
  });
  if(native)vm.runInContext(fs.readFileSync('mobile/shared/web/mobile-offline.js','utf8'),context);
  if(transport)vm.runInContext(fs.readFileSync('web/features/chat/sync-transport.js','utf8'),context);
  for(const path of ['web/features/chat/timeline-sync.js','web/features/chat/offline-reader/hot-offline.js'])
    vm.runInContext(fs.readFileSync(path,'utf8'),context);
  const Timeline=vm.runInContext('ChatTimelineSync',context);
  const connectivity=(networkAvailable,networkEpoch,foreground=true)=>native?
    window.CodexBridgeNativeOffline.receive('__BRIDGE_CLIPBOARD_TOKEN__',{state:{foreground,networkAvailable,networkEpoch}}):
    window.dispatchEvent(new Event(networkAvailable?'online':'offline'));
  const reconnect=()=>window.BridgeHotOffline.reconnect();
  function openChat(provider,id,read,initial){
    selected={provider,id,host:'local'};
    const route=selected,frames=[],processFrames=[],calls=[];
    const target={offline:window.OfflineChatReader.enabled,authorized:()=>provider==='codex'?
      window.BridgeChatSyncCache.owner===owner:selected===route,read:(mode,...args)=>{
      calls.push(mode);
      return read(mode,...args);
    }};
    if(transport){
      target.url='/fixture/codex/sync';
      target.request=(url,body,signal)=>{
        assert.equal(body,undefined);
        const {mode,...params}=Object.fromEntries(new URL(url,'https://fixture.invalid').searchParams);
        return target.read(mode,params,signal);
      };
    }
    let starts=0;
    const view={
      abort:new AbortController(),active:()=>selected===route,syncTarget:target,following:false,
      capture:()=>({key:'reply'}),atBottom:()=>false,restore(){},historyStatus(){},
      status(){},renderSync(page){
        this.before=page.before;this.hasMore=page.hasMore;
        frames.push(Array.from(page.rows,value=>value.text));
        const footer=page.rows.find(row=>row.kind==='syncProcessPage'&&row.pageDirection==='later');
        if(footer)processFrames.push({loading:footer.pageLoading,visible:footer.pageVisible});
      },
      syncRead:(...args)=>sync.read(...args),
      mergeSyncRecent(...args){sync.before=this.before;sync.hasMore=this.hasMore;return sync.mergeRecent(...args);},
      get syncLoop(){return !!sync.loop;},
      syncUpdates(){starts++;return sync.updates();},
      wakeSync:()=>sync.wake?.(),cancelWatch:()=>sync.cancelWatch(),
      get starts(){return starts;},
    };
    const sync=view.sync=new Timeline({target,host:view});
    if(initial){sync.enabled=true;sync.mergeRecent(initial);}
    if(provider==='codex')context.chatTimeline=view;
    else desktopSessions.syncTimeline=view;
    return {view,frames,processFrames,calls};
  }
  function tick(ms){
    for(const [id,timer] of timers)if(timer.ms===ms){timers.delete(id);timer.fn();return true;}
    return false;
  }
  return {window,document,connectivity,reconnect,openChat,tick,
    leaveChat(){const route=selected;selected=null;return ()=>{selected=route;};},
    get flushes(){return flushes;},get proofs(){return proofs;},
  };
}

for(const provider of ['codex','claude'])test(`a rejected recent read starts live recovery for an offline-opened ${provider} chat`,async()=>{
  const f=fixture();
  f.connectivity(false,'disconnected');
  await settled();
  let recentReads=0;
  const {view,calls,frames}=f.openChat(provider,'offline',async mode=>{
    if(mode==='watch')return {notModified:true};
    if(++recentReads===1)throw Object.assign(Error('Transient recent failure'),{status:500});
    return recent('Received without refreshing');
  },recent('Offline history','archive-cursor'));
  f.connectivity(true,'connected');
  assert.equal(await f.reconnect(),false);
  await settled();
  assert.equal(f.tick(500),true);
  await settled();
  assert.deepEqual(calls,['recent','recent','watch']);
  assert.deepEqual(frames.at(-1),['Received without refreshing']);
  assert.equal(view.before,'gateway-cursor');
  assert.equal(view.starts,1);
  assert.equal(view.syncTarget.offline,false);
  assert.equal(f.flushes,0);
});

test('reconnect at the bottom never paints an older disjoint snapshot over the last confirmed page',async t=>{
 for(const native of [true,false]){
  const f=fixture({native,transport:true});
  const snapshot=n=>{
   const rows=Array.from({length:20},(_,i)=>({key:'r'+(n+i),turnId:'turn'+(n+i),
    role:'assistant',text:'answer'+(n+i),version:'v',turnStartedAt:1700000000000+n+i}));
   return {rows,index:rows,before:rows[0].key,hasMore:true,sourceVersion:'s'+n,meta:{status:'active'}};
  };
  let online=60;
  const {view,frames}=f.openChat('codex','same',async mode=>mode==='watch'?pending():snapshot(online),snapshot(100));
  t.after(()=>view.sync.dispose());
  view.following=true;view.atBottom=()=>true;
  f.connectivity(false,'disconnected');await settled();
  f.connectivity(true,'connected');await f.reconnect();await settled();
  assert.ok(frames.every(rows=>rows.at(-1)==='answer119'),frames.map(r=>r.at(-1)).join(','));
  assert.equal(view.before,'r100');
  online=140;await view.mergeSyncRecent(snapshot(online));
  assert.equal(frames.at(-1).at(-1),'answer159');
  // 한쪽 경계가 겹치는 과거 응답도 감시 버전을 되돌리지 않는다.
  await view.mergeSyncRecent(snapshot(130));
  assert.equal(view.sync.version,'s140');
  assert.equal(view.sync.recent.at(-1).key,'r159');
  const sync=view.sync,original=sync.read;
  let checks=0;
  sync.read=async(mode,params)=>{
   assert.equal(mode,'range');assert.equal(params.start,'r159');checks++;
   const row=snapshot(140).rows.at(-1);
   return {rows:[row],index:[row]};
  };
  for(let i=0;i<3;i++){
   await view.mergeSyncRecent(snapshot(130));
   await sync.reconcile({controller:new AbortController(),observed:new Map()});
  }
  sync.read=original;
  assert.equal(checks,1,'a verified tail must not become a permanent history range');
  assert.equal(sync.ranges.size,0);
  await view.mergeSyncRecent({index:[],rows:[],meta:{loadingHistory:true}});
  await view.mergeSyncRecent(snapshot(60));
  assert.equal(view.sync.version,'s140');
  assert.equal(frames.at(-1).at(-1),'answer159');
  view.following=false;
  await view.mergeSyncRecent(snapshot(200));await view.mergeSyncRecent(snapshot(180));
  assert.equal(view.sync.deferred.sourceVersion,'s200');
  view.sync.latest();
  assert.equal(frames.at(-1).at(-1),'answer219');
  view.following=true;
  await view.mergeSyncRecent(snapshot(60));
  view.sync.accept({index:[],rows:[],reset:true,deleted:['r219']},{history:true,range:true});
  await view.mergeSyncRecent(snapshot(60));
  assert.equal(view.sync.version,'s60','an authoritative range removal can replace the last turn');
 }
});

test('a failed recent read preserves the original gateway history boundary and visible rows',async()=>{
  const f=fixture();
  let recentReads=0;
  const {view,frames}=f.openChat('codex','existing',async mode=>{
    if(mode==='watch')return {notModified:true};
    if(++recentReads===1)throw Error('Transient recent failure');
    return recent('Fresh reply');
  },recent('Existing reply','original-gateway-cursor'));
  f.connectivity(false,'disconnected');
  await settled();
  assert.equal(view.before,archive.before);
  f.connectivity(true,'connected');
  assert.equal(await f.reconnect(),false);
  await settled();
  assert.equal(view.before,'original-gateway-cursor');
  assert.deepEqual(frames,[['Existing reply'],['Fresh reply']]);
  assert.equal(view.following,false);
  assert.equal(f.flushes,0);
});

test('a failed offline handoff replaces a canceled process spinner with its continuation button',async()=>{
  const f=fixture(),requests=[];
  f.connectivity(false,'disconnected');
  await settled();
  const rows=[{key:'process',turnId:'turn',kind:'processPage'},{...row('Saved answer'),phase:'final_answer'}];
  const initial={...recent('Offline history','archive-cursor'),rows,index:rows,turns:[{id:'turn',status:'completed',
    processes:[{key:'process',processCursor:'group-cursor',version:'v1'}]}]};
  let canceled=false;
  const step=(key,text)=>({key,text,turnId:'turn',role:'activity'});
  const {view,frames,processFrames}=f.openChat('codex','offline',(mode,params,_source,_active,signal)=>{
    if(mode==='watch')return {notModified:true};
    if(mode==='recent')return null;
    assert.equal(mode,'process');
    requests.push([params.key,params.after]);
    if(!params.after)return {rows:[step('first','Saved activity')],next:'continuation'};
    if(!canceled)return new Promise(resolve=>signal.addEventListener('abort',()=>{
      canceled=true;resolve(null);
    },{once:true}));
    return {rows:[step('second','More activity')]};
  },initial);

  view.sync.disclosure('turn',true);
  await settled();
  assert.deepEqual(processFrames.at(-1),{loading:true,visible:true});
  assert.deepEqual(requests,[['group-cursor',undefined],['group-cursor','continuation']]);

  f.connectivity(true,'connected');
  assert.equal(await f.reconnect(),false);
  await settled();
  assert.equal(canceled,true);
  assert.deepEqual(processFrames.at(-1),{loading:false,visible:true});
  assert.deepEqual(frames.at(-1).filter(Boolean),['Saved activity','Saved answer']);
  assert.equal(view.sync.processes.get('process').next,'continuation');
  assert.equal(requests.length,2);
  assert.equal(f.proofs,1);
  assert.equal(f.flushes,0);

  view.sync.processAction('process','later');
  await settled();
  assert.deepEqual(requests.at(-1),['group-cursor','continuation']);
  assert.deepEqual(frames.at(-1).filter(Boolean),['Saved activity','More activity','Saved answer']);
  assert.deepEqual(processFrames.at(-1),{loading:false,visible:false});
  view.abort.abort();
});

for(const native of [true,false])test(`${native?'Android':'browser'} restores failed open processes after the offline reader releases the chat`,async t=>{
  for(const scenario of ['same version','interrupted retry','recent failed','later','denied','closed','archive miss','archive denied'])await t.test(scenario,async()=>{
    const f=fixture({native}),keys=[];
    f.connectivity(true,'start');
    const duringRead=scenario.startsWith('archive ');
    if(duringRead)f.window.OfflineChatReader.request=async path=>{
      if(!path.includes('mode=process'))return archive;
      if(scenario==='archive denied')throw Object.assign(Error('permission'),{status:403});
      throw Error('Offline history unavailable');
    };
    const rows=[{key:'process',turnId:'turn',kind:'processPage'},{...row('Answer'),phase:'final_answer'}];
    const page={...recent('unchanged'),index:rows,rows,turns:[{id:'turn',status:'completed',
      processes:[{key:'process',processCursor:'cursor',version:'v1'}]}]};
    let online=false,recentReads=0,watches=0;
    const {view,frames,processFrames}=f.openChat('codex','same',(mode,params,_source,_active,signal)=>{
      if(mode==='watch'){
        if(!online)return new Promise(resolve=>signal.addEventListener('abort',()=>resolve(null),{once:true}));
        watches++;return {notModified:true,version:'unchanged'};
      }
      if(mode==='recent'){
        if(++recentReads===1&&scenario==='recent failed')throw Object.assign(Error('temporary'),{status:503});
        return page;
      }
      assert.equal(mode,'process');
      keys.push(params.after||'start');
      if(!online&&duringRead)return f.window.BridgeHotOffline.fallback(
        '/api/sessions/same/sync?mode=process',undefined,signal,new TypeError('Failed to fetch'));
      if(scenario==='later'&&!params.after)return {rows:[{key:'p1',role:'activity',turnId:'turn',text:'First'}],next:'next'};
      if(!online)throw Object.assign(Error('failure'),{status:scenario==='denied'?403:503});
      return {rows:[{key:'p2',role:'activity',turnId:'turn',text:'Recovered'}]};
    },page);
    try{
      void view.syncUpdates();await settled();
      view.sync.disclosure('turn',true);await settled();
      if(scenario!=='interrupted retry'){f.tick(800);await settled();}
      assert.ok(view.sync.processes.get('process').error);
      if(scenario==='closed')view.sync.disclosure('turn',false);
      const count=keys.length;
      if(duringRead){
        assert.equal(f.window.OfflineChatReader.enabled,true);
        assert.equal(count,1);
      }else{f.connectivity(false,'lost');await settled();}
      online=true;f.connectivity(true,'back');
      assert.equal(await f.reconnect(),scenario!=='recent failed');
      await settled();
      for(let i=0;i<6;i++){f.tick(500);await settled();}
      assert.ok(watches>=2);
      if(scenario==='denied'||scenario==='closed'||scenario==='archive denied'){assert.equal(keys.length,count);return;}
      assert.equal(keys.length,count+1);
      if(scenario==='later')assert.deepEqual(keys,['start','next','next','next']);
      assert.deepEqual(frames.at(-1).filter(Boolean),[...(scenario==='later'?['First']:[]),'Recovered','Answer']);
      assert.deepEqual(processFrames.at(-1),{loading:false,visible:false});
    }finally{view.abort.abort();view.sync.dispose();}
  });
});

for(const native of [true,false])test(`${native?'Android':'browser'} rechecks archived process results once without a reconnect loop`,async t=>{
  for(const scenario of ['live','manual','persistent miss','retry saved','retry missing'])await t.test(scenario,async()=>{
    const f=fixture({native,transport:true});
    f.connectivity(true,'start');
    const activity=text=>({rows:[{key:'step',role:'activity',turnId:'turn',text}]});
    f.window.OfflineChatReader.request=async path=>{
      if(!path.includes('mode=process'))return archive;
      if(scenario==='persistent miss'||scenario==='retry missing')throw Error('Offline history unavailable');
      return activity('Old');
    };
    const live=scenario==='live';
    const rows=[{key:'process',turnId:'turn',kind:'processPage'}, {...row('Answer'),phase:live?'commentary':'final_answer'}];
    const page={...recent('stable'),index:rows,rows,turns:[{id:'turn',status:live?'inProgress':'completed',
      processes:[{key:'process',processCursor:'cursor',version:'v1'}]}]};
    let reads=0,watches=0;
    const {view,frames}=f.openChat('codex','same',(mode,params,signal)=>{
      if(mode==='watch'){watches++;return {notModified:true,version:'stable'};}
      if(mode==='recent')return page;
      assert.equal(mode,'process');
      if(++reads===1||scenario==='persistent miss')return f.window.BridgeHotOffline.fallback(
        '/fixture/codex/sync?mode=process',undefined,signal,new TypeError('Failed to fetch'));
      return activity('Latest');
    });
    try{
      view.sync.enabled=true;
      view.sync.mergeRecent(page);
      if(!live)view.sync.disclosure('turn',true);
      await settled();
      assert.equal(f.window.OfflineChatReader.enabled,true);
      assert.equal(reads,1);
      if(scenario==='manual'||scenario==='retry saved')assert.deepEqual(frames.at(-1).filter(Boolean),['Old','Answer']);
      if(scenario.startsWith('retry ')){
        view.sync.processAction('process','later');await settled();
      }
      for(let i=0;i<6;i++){f.tick(8000);await settled();f.tick(500);await settled();}
      assert.equal(reads,2);
      assert.equal(f.window.OfflineChatReader.enabled,false);
      assert.ok(watches>0);
      if(scenario==='persistent miss')assert.equal(view.sync.processes.get('process').error,'recent');
      else assert.deepEqual(frames.at(-1).filter(Boolean),['Latest','Answer']);
    }finally{view.abort.abort();view.sync.dispose();}
  });
});

for(const native of [true,false])test(`${native?'Android':'browser'} opens a partial archive with three live groups and reconciles each once`,async t=>{
  for(const entry of ['empty','partial','denied','first gateway read fails'])await t.test(entry,async()=>{
    const f=fixture({native,transport:true});
    f.connectivity(false,'offline');await settled();
    const keys=['a','b','c'],visits=[],requests=[];
    const processes=keys.map((key,i)=>({key,order:i*2+1,kind:'processPage',turnId:'turn',processCursor:key,version:'v1'}));
    const rows=processes.flatMap((group,i)=>[{key:'msg'+i,turnId:'turn',role:'user',text:'Question '+i,order:2*i},group]);
    const page={...recent('stable'),rows,index:rows,turns:[{id:'turn',status:'inProgress',processes}]};
    const activity=(key,text)=>({rows:[{key:'step'+key,role:'activity',turnId:'turn',text,version:text}]});
    f.window.OfflineChatReader.request=async path=>{
      const key=new URL(path,'https://fixture.invalid').searchParams.get('key');
      if(!key)return page;
      visits.push(key);
      if(entry==='partial'&&key==='b')return activity(key,'Saved b');
      if(entry==='denied'&&key==='c')throw Object.assign(Error('permission'),{status:403});
      throw Error('Offline history unavailable');
    };
    let recentReads=0;
    const {view,frames}=f.openChat('codex','same',(mode,params)=>{
      if(mode==='watch')return {notModified:true,version:'stable'};
      if(mode==='recent'){
        if(++recentReads===1&&entry==='first gateway read fails')throw Object.assign(Error('Busy'),{status:503});
        return page;
      }
      assert.equal(mode,'process');requests.push(params.key);
      return activity(params.key,'Latest '+params.key);
    });
    try{
      view.sync.enabled=true;
      await view.sync.mergeRecent(page);await settled();
      assert.deepEqual(visits,keys);
      if(entry==='partial')assert.deepEqual(frames.at(-1).filter(Boolean),['Question 0','Question 1','Saved b','Question 2']);
      const missing=view.sync.project().filter(row=>row.kind==='syncProcessPage'&&row.pageVisible&&row.pageError);
      f.connectivity(true,'back');await f.reconnect();await settled();
      for(let i=0;i<6;i++){f.tick(2400);f.tick(500);await settled();}
      const allowed=entry==='denied'?['a','b']:keys;
      assert.deepEqual(requests.sort(),allowed);
      assert.deepEqual(frames.at(-1).filter(Boolean),keys.flatMap((key,i)=>['Question '+i,...allowed.includes(key)?['Latest '+key]:[]]));
      assert.equal(missing.length,entry==='denied'?1:0,'no retry links for rows waiting for a connection');
      assert.ok(frames.every(frame=>frame.filter(x=>x?.startsWith('Question')).join('|')==='Question 0|Question 1|Question 2'));
    }finally{view.abort.abort();view.sync.dispose();}
  });
});

test('a stalled first recent read honors the reconnect deadline and hands off to live recovery',async()=>{
  const f=fixture();
  f.connectivity(false,'disconnected');
  await settled();
  let recentReads=0,firstSignal;
  const {calls,frames}=f.openChat('codex','offline',async(mode,_params,_source,_isActive,signal)=>{
    if(mode==='watch')return {notModified:true};
    if(++recentReads===1){
      firstSignal=signal;
      return new Promise((_resolve,reject)=>signal?.addEventListener('abort',()=>reject(signal.reason),{once:true}));
    }
    return recent('Received after deadline');
  });
  f.connectivity(true,'connected');
  const connecting=f.reconnect();
  await settled();
  assert.ok(firstSignal);
  assert.equal(f.tick(7000),true);
  assert.equal(await connecting,false);
  await settled();
  assert.equal(f.tick(2400),true);
  await settled();
  assert.deepEqual(calls,['recent','recent','watch']);
  assert.deepEqual(frames,[['Received after deadline']]);
});

for(const transition of ['chat','owner','visibility','disposal'])test(`an in-flight recent read checks ${transition} before applying its result`,async()=>{
  const f=fixture(),fetch=Promise.withResolvers();
  f.connectivity(false,'disconnected');
  await settled();
  let recentReads=0;
  const {view,calls,frames}=f.openChat('codex','old',mode=>mode==='watch'?pending():
    ++recentReads===1?fetch.promise:Promise.resolve(recent('Received after foreground')));
  f.connectivity(true,'connected');
  const connecting=f.reconnect();
  await settled();
  assert.deepEqual(calls,['recent']);
  if(transition==='chat')f.openChat('codex','new',pending);
  else if(transition==='owner')f.window.BridgeChatSyncCache.owner={gatewayId:'other',identity:'other'};
  else if(transition==='disposal')view.abort.abort();
  else{
    f.document.hidden=true;
    f.document.dispatchEvent(new Event('visibilitychange'));
  }
  fetch.resolve(recent('Old or hidden reply'));
  assert.equal(await connecting,false);
  assert.deepEqual(frames,[]);
  assert.deepEqual(calls,['recent']);
  assert.equal(view.starts,transition==='visibility'?1:0);
  assert.equal(f.flushes,0);
  if(transition==='visibility'){
    f.document.hidden=false;
    f.document.dispatchEvent(new Event('visibilitychange'));
    await settled();
    assert.deepEqual(frames,[['Received after foreground']]);
    assert.equal(view.starts,1);
  }
});

test('another offline visit is retried after the earlier reconnect settles',async()=>{
  const f=fixture(),first=Promise.withResolvers();
  f.connectivity(false,'disconnected');
  await settled();
  let recentReads=0;
  const {view,frames}=f.openChat('codex','same',async mode=>{
    if(mode==='watch')return {notModified:true};
    if(++recentReads===1)return first.promise;
    return recent('Second connection');
  });
  f.connectivity(true,'connected');
  const connecting=f.reconnect();
  await settled();
  f.connectivity(false,'disconnected-again');
  await settled();
  f.connectivity(true,'connected-again');
  first.resolve(recent('Outdated first connection'));
  assert.equal(await connecting,false);
  assert.deepEqual(frames,[]);
  assert.equal(view.starts,0);
  assert.equal(f.tick(8000),true);
  assert.equal(await f.reconnect(),true);
  await settled();
  assert.equal(f.proofs,2);
  assert.equal(view.starts,1);
  assert.equal(f.flushes,1);
  assert.deepEqual(frames.at(-1),['Second connection']);
});

test('returning from the list resumes the retained Codex timeline and its original history boundary',async()=>{
  const f=fixture(),slow=Promise.withResolvers();
  let reads=0;
  const {view,calls,frames}=f.openChat('codex','retained',async mode=>{
    if(mode==='watch')return {notModified:true};
    return ++reads===1?slow.promise:recent('Reply after returning');
  },recent('Existing reply','original-gateway-cursor'));
  f.connectivity(false,'disconnected');
  await settled();
  assert.equal(view.before,archive.before);
  f.connectivity(true,'connected');
  const connecting=f.reconnect();
  await settled();
  assert.deepEqual(calls,['recent']);
  const reopen=f.leaveChat();
  slow.resolve(recent('Stale while in list'));
  assert.equal(await connecting,false);
  await settled();
  assert.deepEqual(frames,[['Existing reply']]);
  assert.equal(view.syncTarget.offline,false);
  assert.equal(view.before,'original-gateway-cursor');
  assert.equal(view.syncLoop,true);
  assert.equal(f.flushes,0);
  reopen();
  assert.equal(f.tick(350),true);
  await settled();
  assert.deepEqual(frames,[['Existing reply'],['Reply after returning']]);
  assert.equal(view.before,'original-gateway-cursor');
  assert.equal(view.starts,1);
  assert.equal(f.flushes,0);
});

for(const native of [true,false])test(`${native?'Android':'browser'} reconnect applies its first gateway page before the live watcher resumes`,async()=>{
  const f=fixture({native}),slow=Promise.withResolvers();
  let recentReads=0,version='Before reconnect';
  f.connectivity(true,'first');
  const {view,calls,frames}=f.openChat('codex','existing',(mode,params,_source,_active,signal)=>{
    if(mode==='watch'){
      if(version==='Latest online reply'&&params.ifVersion!==version)return Promise.resolve({version});
      return new Promise(resolve=>signal.addEventListener('abort',()=>resolve(null),{once:true}));
    }
    return ++recentReads===1?slow.promise:Promise.resolve(recent(version));
  },recent(version));
  void view.syncUpdates();
  await settled();
  f.connectivity(false,'disconnected');
  await settled();
  f.connectivity(true,'reconnected');
  const connecting=f.reconnect();
  await settled();
  assert.deepEqual(calls,['watch','recent']);
  version='Latest online reply';
  assert.equal(f.tick(350),true);
  await view.sync.start();
  await settled();
  assert.deepEqual(calls,['watch','recent']);
  assert.deepEqual(frames,[['Before reconnect']]);
  slow.resolve(recent('First gateway page'));
  assert.equal(await connecting,true);
  await settled();
  assert.deepEqual(frames,[['Before reconnect'],['First gateway page'],['Latest online reply']]);
  assert.equal(view.sync.version,'Latest online reply');
  assert.equal(view.starts,1);
  assert.equal(f.flushes,1);
});

test('an offline reconnect timeout cancels long edit verification and resumes live reads',async()=>{
  const f=fixture(),started=Promise.withResolvers();
  const original={key:'question',role:'user',kind:'userMessage',originalQuestion:true,turnId:'turn',text:'Original',version:'old'};
  const edited='수정한 전체 본문 '.repeat(800);
  const replacement={...original,text:edited,version:'new'};
  const page=item=>({index:[item],rows:[item],sourceVersion:item.version,
    meta:{connected:true,latestUserTurnId:'turn',status:'active'}});
  let recentReads=0,bodySignal;
  const {view,calls,frames}=f.openChat('codex','long-edit',(mode,_params,_source,_active,signal)=>{
    if(mode==='watch')return {notModified:true};
    if(mode==='body'){
      bodySignal=signal;
      started.resolve();
      return new Promise(resolve=>signal.addEventListener('abort',()=>resolve(null),{once:true}));
    }
    return ++recentReads===1?page({...replacement,text:edited.slice(0,120),truncated:true}):page(replacement);
  },page(original));
  f.connectivity(false,'disconnected');
  await settled();
  view.sync.refreshAfterEdit(original,edited,null);
  f.connectivity(true,'reconnected');
  let reconnectResult;
  void f.reconnect().then(result=>{reconnectResult=result;});
  await started.promise;
  assert.equal(bodySignal.aborted,false);
  assert.deepEqual(frames,[[original.text]]);
  assert.equal(f.tick(7000),true);
  await settled();
  assert.equal(bodySignal.aborted,true);
  assert.equal(reconnectResult,false);
  assert.equal(view.sync.reconnecting,null);
  assert.deepEqual(calls,['recent','body','recent']);
  assert.deepEqual(frames,[[original.text],[edited]]);
  assert.equal(f.tick(500),true);
  await settled();
  assert.equal(calls.at(-1),'watch');
  assert.equal(f.flushes,0);
  view.abort.abort();
});
