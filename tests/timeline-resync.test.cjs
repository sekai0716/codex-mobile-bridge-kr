'use strict';
const test=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const source=fs.readFileSync('web/features/chat/timeline.js','utf8');
function fixture(pages){
 const ctx=vm.createContext({window:{},AbortController,BridgeI18n:{t:s=>s}});vm.runInContext(source,ctx);const Type=vm.runInContext('ChatTimeline',ctx),abort=new AbortController(),calls=[],received=[];
 const ui=Object.assign(Object.create(Type.prototype),{sequence:1,epoch:'same',before:'same.old',generation:0,windowRevision:0,abort,active:()=>true,
  read:async(action,params)=>{calls.push({...params});return pages.shift();},
  apply(page,reset){assert.equal(reset,false);received.push(...page.rows);this.sequence=page.sequence;if(!pages.length)abort.abort();},pause:async()=>{}});
 return {ui,calls,received};
}
test('bounded resync retains the loaded cursor and revisits edits made during catch-up',async()=>{
 const f=fixture([{sequence:30,rows:['a'],next:'same.a'}, {sequence:32,rows:['b'],next:null}, {sequence:34,rows:['a-edited'],next:null}]);
 await f.ui.updates();assert.deepEqual(f.received,['a','b','a-edited']);assert.deepEqual(f.calls.map(c=>c.after),[1,1,30]);
 assert.deepEqual(f.calls.map(c=>c.through),['','same.a','']);assert.ok(f.calls.every(c=>c.start==='same.old'&&c.paged===1));
});
test('history expansion during catch-up restarts bounded resync without clearing rows',async()=>{
 const f=fixture([{sequence:20,rows:['discard'],next:'same.x'},{sequence:21,rows:['fresh'],next:null}]);
 const read=f.ui.read;let first=true;f.ui.read=async(...args)=>{const page=await read(...args);if(first){first=false;f.ui.windowRevision++;f.ui.before='same.older';}return page;};
 await f.ui.updates();assert.deepEqual(f.received,['fresh']);assert.equal(f.calls[1].after,-1);assert.equal(f.calls[1].through,'');assert.equal(f.calls[1].start,'same.older');
});

test('legacy changes retry the same cursor after a stalled web request',async()=>{
 const app=fs.readFileSync('web/shell/app.js','utf8'),window=new EventTarget(),calls=[],timers=new Map(),frames=[],statuses=[];
 const abort=new AbortController();
 let serial=0;
 const context=vm.createContext({window,AbortController,URLSearchParams,BridgeI18n:{t:key=>key},hostUrl:value=>value,t:key=>key,
  setTimeout(fn,ms){timers.set(++serial,{fn,ms});return serial;},clearTimeout:id=>timers.delete(id),
  fetch:(url,{signal})=>{
   calls.push({query:new URLSearchParams(url.split('?')[1]),signal});
   if(calls.length===1)return new Promise(()=>{});
   return Promise.resolve({ok:true,status:200,json:async()=>({rows:['Recovered'],sequence:2})});
  }});
 vm.runInContext(app.slice(app.indexOf('async function api('),app.indexOf('const workbench='))+source,context);
 const {ChatTimeline,api}=vm.runInContext('({ChatTimeline,api})',context);
 const ui=Object.assign(Object.create(ChatTimeline.prototype),{sequence:1,epoch:'host',before:'host.old',generation:0,windowRevision:0,
  active:()=>true,abort,request:api,url:action=>'/api/sessions/fixture/'+action+'?host=local',
  status:value=>statuses.push(value),pause:async()=>{},apply:page=>{frames.push(...page.rows);abort.abort();}});
 const updating=ui.updates();
 assert.equal(calls.length,1);
 const [deadline]=timers.values();assert.equal(deadline.ms,30000);deadline.fn();
 await updating;
 assert.equal(calls.length,2);assert.equal(calls[0].signal.aborted,true);
 assert.deepEqual(calls.map(({query})=>[query.get('after'),query.get('start')]),[['1','host.old'],['1','host.old']]);
 assert.deepEqual(frames,['Recovered']);assert.deepEqual(statuses,['重新连接中']);assert.equal(timers.size,0);
});

function syncProjection({preview,native=false}={}){
 const window=new EventTarget(),document=new EventTarget();
 window.BridgeChatSync={foreground:()=>window.BridgeChatForeground!==false};
 if(preview)window.BridgeChatSyncCache={localPreview:()=>preview};
 const context=vm.createContext({queueMicrotask,AbortController,CustomEvent,setTimeout,clearTimeout,document,window,
  navigator:{userAgent:'BridgeMobile/2.2.2-Android'},timelineText:key=>key,
  chatTurnStopped:status=>['interrupted','failed'].includes(status),chatFinalAnswer:row=>row.phase==='final_answer'});
 if(native){
  window.top=window;window.prompt=()=>'';
  vm.runInContext(fs.readFileSync('mobile/shared/web/mobile-offline.js','utf8'),context);
 }
 context.chatMessageDate=vm.runInNewContext(fs.readFileSync('web/features/chat/activity.js','utf8')+'\nchatMessageDate');
 vm.runInContext(fs.readFileSync('web/features/chat/timeline-sync.js','utf8'),context);
 return vm.runInContext('({window,mergeChatSyncRows,carryChatSyncContext,ChatTimelineSync})',context);
}

const liveRow=text=>({key:'reply',role:'assistant',turnId:'turn',text});
const liveRecent=(version,rows,loadingHistory=false)=>({sourceVersion:version,index:rows,rows,meta:{status:'active',loadingHistory}});

test('a late local preview cannot rewind a recent answer accepted by the watch loop',async()=>{
 let release;
 const preview=new Promise(resolve=>release=resolve);
 const {ChatTimelineSync}=syncProjection({preview}),abort=new AbortController(),frames=[];
 const sync=new ChatTimelineSync({target:{scope:'test'},host:{abort,active:()=>true,following:true,
  renderSync:page=>frames.push({cached:page.cached,text:Array.from(page.rows,row=>row.text)})}});
 let watches=0,observedVersion;
 sync.pause=async()=>{};
 sync.read=async(mode,params)=>{
  if(mode==='recent')return watches?liveRecent('current',[liveRow('Full response')]):liveRecent('loading',[],true);
  if(++watches===1)return {version:'current'};
  observedVersion=params.ifVersion;
  release(liveRecent('saved',[liveRow('Older response fragment')]));
  await new Promise(setImmediate);
  abort.abort();
  return {notModified:true,version:'current'};
 };
 await sync.updates();
 assert.equal(observedVersion,'current');
 assert.deepEqual(frames,[{cached:false,text:[]},{cached:false,text:['Full response']}]);
});

test('a transient render failure keeps the last applied watch version and retries the latest page',async()=>{
 const {ChatTimelineSync}=syncProjection(),abort=new AbortController(),frames=[],versions=[];
 let attempts=0;
 const sync=new ChatTimelineSync({target:{},host:{abort,active:()=>true,following:true,status(){},
  renderSync:page=>{
   if(page.value?.sourceVersion==='current'&&++attempts===1)throw Error('Transient render failure');
   frames.push(Array.from(page.rows,row=>row.text));
  }}});
 sync.mergeRecent(liveRecent('base',[liveRow('Earlier response')]));
 sync.enabled=true;sync.pause=async()=>{};
 sync.read=async(mode,params)=>{
  if(mode==='recent')return liveRecent('current',[liveRow('Full response')]);
  versions.push(params.ifVersion);
  if(versions.length===3)abort.abort();
  return {version:'current',notModified:params.ifVersion==='current'};
 };
 await sync.updates();
 assert.deepEqual(versions,['base','base','current']);
 assert.deepEqual(frames,[['Earlier response'],['Full response']]);
});

test('a recent page only acknowledges its own version when watch is ahead',async()=>{
 const {ChatTimelineSync}=syncProjection(),abort=new AbortController(),versions=[];
 const sync=new ChatTimelineSync({target:{},host:{abort,active:()=>true,following:true,renderSync(){}}});
 const recentVersions=['middle',undefined,'latest'];
 sync.mergeRecent(liveRecent('base',[liveRow('Earlier response')]));
 sync.enabled=true;sync.pause=async()=>{};
 sync.read=async(mode,params)=>{
  if(mode==='recent')return liveRecent(recentVersions.shift(),[liveRow('Updated response')]);
  versions.push(params.ifVersion);
  if(versions.length===4)abort.abort();
  return {version:'latest',notModified:params.ifVersion==='latest'};
 };
 await sync.updates();
 assert.deepEqual(versions,['base','middle','middle','latest']);
 assert.equal(recentVersions.length,0);
});

test('a 503 watch failure restores the live status even with an unchanged version',async()=>{
 const {ChatTimelineSync}=syncProjection(),abort=new AbortController(),calls=[],frames=[];
 const page=liveRecent('same',[liveRow('Existing response')]);
 page.meta={...page.meta,strictReviewActive:true};
 const sync=new ChatTimelineSync({target:{},host:{abort,active:()=>true,following:true,status(){},
  syncStrictReviewNotice:active=>frames.push(active),renderSync:()=>frames.push(true)}});
 sync.mergeRecent(page);sync.enabled=true;sync.pause=async()=>{};
 sync.read=async(mode,params)=>{
  calls.push(mode);
  if(calls.length===1)throw Object.assign(Error('temporarily unavailable'),{status:503});
  if(mode==='recent'&&calls.length===2)return page;
  abort.abort();return {version:params.ifVersion,notModified:true};
 };
 await sync.updates();
 assert.deepEqual(calls,['watch','recent','watch']);
 assert.deepEqual(frames,[true,false,true]);
});

test('a timed-out watch refreshes recent history before trusting another change notice',async()=>{
 const {ChatTimelineSync}=syncProjection(),abort=new AbortController(),calls=[],frames=[];
 let recentReads=0;
 const sync=new ChatTimelineSync({target:{},host:{abort,active:()=>true,following:true,status(){},
  renderSync:page=>frames.push(Array.from(page.rows,row=>row.text))}});
 sync.mergeRecent(liveRecent('base',[liveRow('Earlier response')]));
 sync.enabled=true;sync.pause=async()=>{};
 sync.read=async(mode,params)=>{
  calls.push([mode,params.ifVersion]);
  if(mode==='recent')return ++recentReads===1?null:liveRecent('current',[liveRow('Full response')]);
  if(calls.length===1)throw Object.assign(Error('Watch timed out'),{code:'sync_read_timeout'});
  abort.abort();
  return {version:params.ifVersion,notModified:true};
 };
 await sync.updates();
 assert.deepEqual(calls,[['watch','base'],['recent',undefined],['recent',undefined],['watch','current']]);
 assert.deepEqual(frames,[['Earlier response'],['Full response']]);
});

test('a native network epoch change refreshes the same visible chat and ignores repeat state', {timeout:2000}, async()=>{
 const {window,ChatTimelineSync}=syncProjection({native:true}),abort=new AbortController(),frames=[],calls=[],watches=[];
 const publish=(epoch,networkAvailable=true)=>window.CodexBridgeNativeOffline.receive('__BRIDGE_CLIPBOARD_TOKEN__',
  {state:{foreground:true,networkAvailable,networkEpoch:epoch}});
 let route='wifi',authorized=true;
 publish(route);
 const sync=new ChatTimelineSync({target:{authorized:()=>authorized},host:{abort,active:()=>true,following:true,status(){},
  renderSync:page=>frames.push(Array.from(page.rows,row=>row.text))}});
 const pause=sync.pause.bind(sync);
 sync.pause=ms=>ms===500?Promise.resolve():pause(ms);
 sync.read=(mode,_params,_source,signal)=>{
  calls.push([mode,route]);
  if(mode==='recent')return Promise.resolve(liveRecent(route,[liveRow(route)]));
  return new Promise((resolve,reject)=>{
   watches.push(signal);
   signal.addEventListener('abort',()=>reject(Error('Watch cancelled')),{once:true});
  });
 };
 await sync.start();
 const polling=sync.updates();
 try{
  assert.equal(watches.length,1);
  route='cellular';publish(route);
  await new Promise(setImmediate);
  assert.equal(watches[0].aborted,true);
  assert.deepEqual(calls,[['recent','wifi'],['watch','wifi'],['recent','cellular'],['watch','cellular']]);
  assert.deepEqual(frames,[['wifi'],['cellular']]);
  publish(route);
  await new Promise(setImmediate);
  assert.equal(watches[1].aborted,false);
  assert.equal(calls.length,4);
  publish(route,false);
  await new Promise(setImmediate);
  assert.equal(watches[1].aborted,true);
  authorized=false;publish('new-owner');
  await new Promise(setImmediate);
  assert.equal(calls.length,4);
  authorized=true;sync.target.offline=true;window.OfflineChatReader={enabled:true};
  publish('while-reading-archive');
  await new Promise(setImmediate);
  assert.equal(calls.length,4);
 }finally{abort.abort();sync.dispose();await polling;}
});

test('switching the mobile channel cancels old reads and refreshes the same visible timeline',async()=>{
 const {window,ChatTimelineSync}=syncProjection(),abort=new AbortController(),calls=[],frames=[];
 let route='lan';
 window.BridgeChatSync.read=async(_target,mode,_params,_source,_active,signal)=>{
  calls.push({mode,route,signal});
  if(mode==='recent')return {...liveRecent(route,[liveRow(route)]),before:route+'-cursor',hasMore:true};
  if(route==='relay'&&mode==='range')return {rows:[]};
  return new Promise(resolve=>signal.addEventListener('abort',()=>resolve(null),{once:true}));
 };
 const sync=new ChatTimelineSync({target:{},host:{abort,active:()=>true,following:false,status(){},
  renderSync:page=>frames.push(Array.from(page.rows,row=>row.text))}});
 sync.pause=async()=>{};
 await sync.start();
 sync.keepRange({start:'older',end:'older'});
 const polling=sync.updates(),body=sync.read('body',{key:'reply',version:'v1',offset:0},'manual');
 sync.refreshHistory();
 try{
  route='relay';window.dispatchEvent(new Event('bridge-channel-changed'));
  assert.equal(await body,null);await new Promise(setImmediate);
  assert.deepEqual(calls.filter(read=>read.route==='lan').slice(1).map(({mode,signal})=>[mode,signal.aborted]),
    [['watch',true],['body',true],['range',true]]);
  assert.ok(calls.some(read=>read.mode==='watch'&&read.route==='relay'));
  assert.deepEqual(frames.at(-1),['relay']);
  assert.equal(sync.before,'lan-cursor');assert.equal(sync.host.following,false);
 }finally{abort.abort();sync.dispose();await polling;}
});

test('opening process disclosure drains every page and closing cancels further reads',async()=>{
 const {ChatTimelineSync}=syncProjection(),calls=[];
 const group={cursor:'process',version:'v1',rows:[],turnId:'turn'};
 const sync=Object.assign(Object.create(ChatTimelineSync.prototype),{abort:new AbortController(),target:{},host:{},files:new Map(),turns:new Map([['turn',{status:'completed'}]]),processes:new Map([['process',group]]),active:()=>true,paint(){},
  read:async(_mode,query)=>{calls.push(query);return {rows:[{key:String(calls.length),order:calls.length}],next:calls.length<3?String(calls.length):null};}});
 sync.disclosure('turn',true);
 await new Promise(setImmediate);
 assert.equal(calls.length,3);
 assert.equal(group.rows.length,3);
 assert.equal(group.next,null);
 group.loadedVersion=null;group.rows=[];calls.length=0;
 sync.read=async()=>{calls.push({});sync.disclosure('turn',false);return {rows:[],next:'next'};};
 sync.disclosure('turn',true);await new Promise(setImmediate);
 assert.equal(calls.length,1);
});

test('a held history range cannot block the next watch or overwrite the active row',async()=>{
 const {ChatTimelineSync}=syncProjection(),abort=new AbortController(),renders=[];
 const sync=new ChatTimelineSync({target:{},host:{abort,active:()=>true,following:true,
  renderSync:page=>renders.push({status:page.value?.meta.status,rows:Array.from(page.rows,row=>row.text)})}});
 const row=(key,text)=>({key,text,role:'user'});
 const recent=(version,rows)=>({sourceVersion:version,index:rows,rows,meta:{status:'active'}});
 const versions=[recent('one',[row('anchor','Anchor'),row('active','Running')]),
  recent('two',[row('anchor','Anchor'),row('active','Finished')])];
 sync.mergeRecent(recent('base',[row('anchor','Anchor')]));
 sync.keepRange({start:'older',end:'anchor'});
 sync.enabled=true;
 let release,watched=0,ranges=0,beforeRelease;
 const range=new Promise(resolve=>release=resolve);
 sync.pause=async()=>{};
 sync.read=async mode=>{
  if(mode==='watch'){
   watched++;
   if(watched===3){
    beforeRelease={ranges,text:renders.at(-1).rows.at(-1)};
    release({rows:[row('older','Old row'),row('anchor','Anchor'),row('active','Stale')]});
    await new Promise(setImmediate);
    abort.abort();return null;
   }
   return {version:versions[0].sourceVersion};
  }
  if(mode==='range'){ranges++;return range;}
  assert.equal(mode,'recent');return versions.shift();
 };
 await sync.updates();
 assert.equal(watched,3);
 assert.deepEqual(beforeRelease,{ranges:1,text:'Finished'});
 assert.deepEqual(renders.at(-1).rows,['Old row','Anchor','Finished']);
});

test('transient range failure retries with a stable watch version and stops after a bounded number',async t=>{
 t.mock.timers.enable({apis:['setTimeout']});
 const {ChatTimelineSync}=syncProjection(),abort=new AbortController(),frames=[];
 const sync=new ChatTimelineSync({target:{},host:{abort,active:()=>true,following:false,
  renderSync:page=>frames.push(Array.from(page.rows,row=>row.text))}});
 const row=(key,text)=>({key,text,role:'assistant',turnId:key});
 sync.mergeRecent(liveRecent('latest',[row('latest','Latest reply')]));
 sync.accept({rows:[row('older','Old preview')]},{history:true});
 sync.keepRange({start:'older',end:'older'});
 let reads=0,recover=true;
 sync.read=async mode=>{
  assert.equal(mode,'range');reads++;
  if(reads===1)throw Object.assign(Error('Saved history changed'),{status:409,code:'sync_cursor_changed'});
  if(!recover)throw Error('Disconnected range');
  return {rows:[row('older','Updated history')]};
 };
 sync.refreshHistory();await new Promise(setImmediate);
 assert.equal(reads,1);
 t.mock.timers.tick(1000);await new Promise(setImmediate);
 assert.equal(reads,2);assert.equal(sync.version,'latest');
 assert.deepEqual(frames.at(-1),['Updated history','Latest reply']);
 recover=false;
 sync.refreshHistory();await new Promise(setImmediate);
 for(const ms of [1000,2000,3000]){t.mock.timers.tick(ms);await new Promise(setImmediate);}
 assert.equal(reads,5);assert.equal(sync.historyRead,null);
 sync.refreshHistory();await new Promise(setImmediate);
 sync.cancelHistory();t.mock.timers.tick(5000);await new Promise(setImmediate);
 assert.equal(reads,6);
 for(const status of [403,409]){
  const before=reads;
  sync.read=async()=>{reads++;throw Object.assign(Error('Blocked range'),{status,code:'unrelated_error'});};
  sync.refreshHistory();await new Promise(setImmediate);
  t.mock.timers.tick(5000);await new Promise(setImmediate);
  assert.equal(reads,before+1,'unrelated client errors do not schedule history retries');
 }
 sync.dispose();
});

test('older history retries the same read once and stops on cancellation or denial',async t=>{
 t.mock.timers.enable({apis:['setTimeout']});
 for(const [status,cancel,expected] of [[503,false,2],[403,false,1],[503,true,1]]){
  const {ChatTimelineSync}=syncProjection(),calls=[];
  const sync=new ChatTimelineSync({target:{},host:{abort:new AbortController(),active:()=>true,renderSync(){}}});
  sync.read=async(mode,query)=>{
   calls.push([mode,query.before,query.limit]);
   if(calls.length===1)throw Object.assign(Error('read'),{status});
   return {rows:[{key:'older',turnId:'turn',role:'assistant'}],before:'older'};
  };
  const outcome=sync.readOlder('anchor',30).then(()=>true,()=>false);
  await new Promise(setImmediate);
  if(cancel)sync.cancelHistory();
  t.mock.timers.tick(1000);await new Promise(setImmediate);
  assert.equal(await outcome,status!==403);
  assert.deepEqual(calls,Array(expected).fill(['older','anchor',30]));
  assert.equal(sync.rows.length,expected-1);
  sync.dispose();
 }
});

test('a confirmed full recent window retires a vanished older cursor, including in-flight paging',async t=>{
 for(const mode of ['watch','pending','reset'])await t.test(mode,async t=>{
  const {ChatTimelineSync}=syncProjection(),frames=[];
  const sync=new ChatTimelineSync({target:{},host:{abort:new AbortController(),active:()=>true,following:false,
   renderSync:page=>frames.push([page.hasMore,page.before])}});
  t.after(()=>sync.dispose());
  const rows=Array.from({length:20},(_,i)=>({key:'m'+i,turnId:'t'+Math.floor(i/2),role:i%2?'assistant':'user'}));
  const removed={key:'middle',turnId:'t0',role:'assistant'};
  sync.mergeRecent({...liveRecent('old',[rows[0],removed,...rows.slice(1)]),before:removed.key,hasMore:true});
  const complete={...liveRecent('new',rows),before:null,hasMore:false,meta:{historyComplete:true}};
  let release;
  sync.read=async mode=>{
   if(mode==='recent')return complete;
   if(mode==='older'&&release===undefined)return new Promise(resolve=>{release=resolve;});
   throw Error('unexpected retry');
  };
  const pending=mode==='watch'?null:sync.readOlder(removed.key,20);
  if(mode!=='reset'){
   sync.mergeRecent(complete);
   sync.accept({rows:[],deleted:[removed.key]},{history:true,range:true});
  }
  release?.(mode==='reset'?{reset:true}:{rows:[removed],before:'stale-again',hasMore:true});
  await pending;
  assert.deepEqual(frames.at(-1),[false,null]);
  assert.equal(sync.version,mode==='reset'?'old':'new');
  assert.equal(sync.host.following,false);
  assert.deepEqual(Array.from(sync.rows,r=>r.key),(mode==='reset'?[rows[0],removed,...rows.slice(1)]:rows).map(r=>r.key));
 });
});

test('a cursor reset cannot consume unrelated, unseen or incomplete history',async t=>{
 const {ChatTimelineSync}=syncProjection();
 const sync=new ChatTimelineSync({target:{},host:{abort:new AbortController(),active:()=>true,following:true,renderSync(){}}});
 t.after(()=>sync.dispose());
 const row=liveRow('current'),extra={...row,key:'unseen'};
 sync.mergeRecent({...liveRecent('old',[row]),before:'stale',hasMore:true});
 for(const patch of [{rows:[]},{rows:[extra]},{rows:[extra,row]},{reset:true},{meta:{}},{meta:{historyComplete:false}},
  {meta:{historyComplete:true,loadingHistory:true}},{meta:{historyComplete:true,savedHistoryMore:true}}]){
  sync.read=async mode=>mode==='older'?{reset:true}:{rows:[row],before:null,hasMore:false,meta:{historyComplete:true},...patch};
  await assert.rejects(sync.readOlder('stale',20));
  assert.equal(sync.before,'stale');assert.equal(sync.hasMore,true);
  assert.deepEqual(Array.from(sync.rows,r=>r.key),['reply']);
 }
});

test('a stale older cursor is rebased without replacing loaded rows or acknowledging a new recent revision',async()=>{
 const {ChatTimelineSync}=syncProjection(),abort=new AbortController(),calls=[];
 const sync=new ChatTimelineSync({target:{},host:{abort,active:()=>true,following:false,renderSync(){}}});
 const row=(key,text=key)=>({key,text,role:'assistant',turnId:key});
 const reset={rows:[],index:[],reset:true,before:null,hasMore:false};
 sync.mergeRecent({...liveRecent('displayed',[row('latest')]),before:'stale',hasMore:true});
 sync.accept({rows:[row('retained','Keep existing history')],before:'stale',hasMore:true},{history:true});
 let outcome='reset';
 sync.read=async(mode,params)=>{
  calls.push([mode,params.before]);
  if(mode==='recent')return {...liveRecent('replacement',[row('different')]),before:'current',hasMore:true};
  if(params.before==='stale'||outcome==='reset')return reset;
  if(outcome==='disjoint')return {rows:[row('unplaced')],before:'unknown',hasMore:true};
  return {rows:[row('older'),row('retained','Keep existing history')],before:'earliest',hasMore:true};
 };
 await assert.rejects(sync.readOlder('stale',20));
 assert.equal(sync.before,'stale');assert.equal(sync.hasMore,true);
 assert.deepEqual(Array.from(sync.rows,row=>row.key),['retained','latest']);
 outcome='disjoint';await assert.rejects(sync.readOlder('stale',20));
 assert.deepEqual(Array.from(sync.rows,row=>row.key),['retained','latest']);
 outcome='overlap';await sync.readOlder('stale',20);
 assert.equal(sync.before,'earliest');assert.equal(sync.version,'displayed');assert.equal(sync.host.following,false);
 assert.deepEqual(Array.from(sync.rows,row=>row.key),['older','retained','latest']);
 assert.deepEqual(calls,Array.from({length:3},()=>[['older','stale'],['recent',undefined],['older','current']]).flat());
 sync.dispose();
});

test('discarding the first process page leaves a visible retry instead of an empty disclosure',async()=>{
 const {ChatTimelineSync}=syncProjection(),frames=[];
 const sync=new ChatTimelineSync({target:{},host:{abort:new AbortController(),active:()=>true,renderSync:f=>frames.push(f)}});
 const marker={key:'p',turnId:'a',kind:'processPage',role:'activity',processCursor:'p',version:'p1'};
 const answer={key:'answer',turnId:'a',role:'assistant',phase:'final_answer',text:'Final answer'};
 let calls=0;
 sync.read=async()=>++calls===1?null:{rows:[{key:'work',turnId:'a',role:'activity'}]};
 sync.mergeRecent({sourceVersion:'one',index:[marker,answer],rows:[marker,answer],turns:[{id:'a',status:'completed',processes:[marker]}]});
 sync.disclosure('a',true);await new Promise(setImmediate);
 assert.ok(frames.at(-1).rows.some(row=>row.pageVisible&&row.pageError&&!row.pageLoading));
 assert.equal(calls,1);
 sync.processAction('p','later');await new Promise(setImmediate);
 assert.equal(calls,2);
 assert.ok(frames.at(-1).rows.some(row=>row.key==='work'));
 assert.ok(!frames.at(-1).rows.some(row=>row.pageVisible));
 sync.dispose();
});

test('a discarded process page ends the spinner and leaves its cursor available for retry',async()=>{
 const {ChatTimelineSync}=syncProjection(),abort=new AbortController(),frames=[];
 const sync=new ChatTimelineSync({target:{},host:{abort,active:()=>true,following:true,renderSync:page=>frames.push(page.rows)}});
 const marker={key:'process',turnId:'turn',role:'activity',kind:'processPage'};
 const answer={key:'answer',turnId:'turn',role:'assistant',phase:'final_answer',text:'Final answer'};
 let next,attempt=0;
 sync.read=async()=>{
  if(++attempt===1)return {rows:[{key:'first',turnId:'turn'}],next:'first'};
  if(attempt===2)return new Promise(resolve=>next=resolve);
  return {rows:[{key:'second',turnId:'turn'}],next:null};
 };
 sync.mergeRecent({sourceVersion:'one',index:[marker,answer],rows:[marker,answer],turns:[{id:'turn',status:'completed',processes:[{key:'process',processCursor:'process',version:'v1'}]}]});
 sync.disclosure('turn',true);await new Promise(setImmediate);
 const pager=()=>frames.at(-1).find(row=>row.pageDirection==='later');
 assert.equal(pager().pageLoading,true);
 next(null);await new Promise(setImmediate);
 assert.equal(pager().pageLoading,false);assert.equal(pager().pageVisible,true);
 assert.ok(frames.at(-1).some(row=>row.key==='first'));
 sync.processAction('process','later');await new Promise(setImmediate);
 assert.ok(frames.at(-1).some(row=>row.key==='second'));
 assert.equal(pager().pageVisible,false);
 sync.dispose();
});

test('resuming a history reader checks the old range even when the new window is deferred',async()=>{
 const {ChatTimelineSync}=syncProjection(),abort=new AbortController(),calls=[];
 const sync=new ChatTimelineSync({target:{},host:{abort,active:()=>true,following:false,renderSync(){},status(){}}});
 const page=key=>({...liveRecent(key,[{...liveRow(key),key}]),before:key,hasMore:true,range:{start:key,end:key}});
 sync.enabled=true;
 sync.mergeRecent({...page('visible'),liveTail:true,liveInput:'visible'});
 sync.keepRange({start:'visible',end:'visible'});
 sync.read=async(mode,params)=>{
  calls.push([mode,params.liveInput]);
  if(mode==='recent')return page('elsewhere');
  if(mode==='range')return page('visible');
  abort.abort();
  return {notModified:true};
 };
 sync.pause=async()=>{};
 sync.resume();
 await sync.updates();
 assert.deepEqual(calls,[['recent',undefined],['range',undefined],['watch',undefined]]);
 assert.equal(sync.deferred.sourceVersion,'elsewhere');
 assert.equal(sync.rows[0].key,'visible');
});

test('a disjoint recent page paints immediately at the bottom and preserves a history reader cursor',()=>{
 const {ChatTimelineSync}=syncProjection(),abort=new AbortController(),renders=[];
 const sync=new ChatTimelineSync({target:{},host:{abort,active:()=>true,following:false,
  renderSync:page=>renders.push({status:page.value?.meta.status,before:page.before,rows:Array.from(page.rows,row=>row.key)})}});
 const recent=(key,before,status)=>({sourceVersion:key,index:[{key}],rows:[{key}],before,hasMore:true,meta:{status}});
 sync.mergeRecent(recent('old','old-cursor','idle'));
 sync.mergeRecent(recent('new','new-cursor','active'));
 assert.deepEqual(renders.at(-1),{status:'active',before:'old-cursor',rows:['old']});
 assert.equal(sync.deferred.sourceVersion,'new');
 sync.host.following=true;sync.latest();
 assert.deepEqual(renders.at(-1),{status:'active',before:'new-cursor',rows:['new']});
 sync.mergeRecent(recent('next','next-cursor','active'));
 assert.deepEqual(renders.at(-1),{status:'active',before:'next-cursor',rows:['next']});
});

test('opening a deferred page keeps it recoverable if its first render fails',async()=>{
 const {ChatTimelineSync}=syncProjection(),abort=new AbortController(),frames=[];
 let failNext=false;
 const sync=new ChatTimelineSync({target:{},host:{abort,active:()=>true,following:false,status(){},
  renderSync:page=>{
   if(failNext){failNext=false;throw Error('Transient render failure');}
   frames.push(Array.from(page.rows,row=>row.key));
  }}});
 const recent=(key,before)=>({sourceVersion:key,index:[{key}],rows:[{key}],before,hasMore:true,meta:{status:'active'}});
 sync.mergeRecent(recent('old','old-cursor'));
 const latest=recent('new','new-cursor');
 sync.mergeRecent(latest);
 assert.deepEqual(frames,[['old'],['old']]);
 assert.equal(sync.version,'new','a retained page can be acknowledged while reading earlier messages');
 sync.enabled=true;sync.host.following=true;failNext=true;
 sync.latest();
 assert.equal(sync.deferred,latest);
 assert.equal(sync.needsRefresh,true);
 sync.pause=async()=>{};
 sync.read=async(mode,params)=>{
  if(mode==='recent')return latest;
  assert.equal(params.ifVersion,'new');
  abort.abort();return null;
 };
 await sync.updates();
 assert.equal(sync.deferred,null);
 assert.deepEqual(frames.at(-1),['new']);
});

test('a late manual history reply cannot repopulate a replaced recent window',async()=>{
 const {ChatTimelineSync}=syncProjection(),abort=new AbortController();
 const sync=new ChatTimelineSync({target:{},host:{abort,active:()=>true,following:true,renderSync(){}}});
 const recent=(key,before)=>({sourceVersion:key,index:[{key}],rows:[{key}],before,hasMore:true,meta:{status:'active'}});
 let resolve,signal;
 sync.read=(_mode,_params,_source,current)=>{signal=current;return new Promise(done=>resolve=done);};
 sync.mergeRecent(recent('old','old-cursor'));
 const older=sync.readOlder('old-cursor',20);
 sync.mergeRecent(recent('new','new-cursor'));
 assert.equal(signal.aborted,true);
 resolve({rows:[{key:'stale'}],before:'stale-cursor',hasMore:true});
 await older;
 assert.equal(sync.before,'new-cursor');
 assert.deepEqual(Array.from(sync.rows,row=>row.key),['new']);
});

test('a held range cannot rewind, remove, or resurrect rows as the recent window moves',async()=>{
 const {ChatTimelineSync}=syncProjection(),abort=new AbortController();
 const sync=new ChatTimelineSync({target:{},host:{abort,active:()=>true,following:true,renderSync(){}}});
 const row=(key,text=key)=>({key,text,role:'assistant',turnId:key});
 const [start,edited,kept,removed,b,c]=['start','edited','kept','removed','b','c'].map(key=>row(key));
 const recent=(index,deleted=[])=>({index,rows:index,deleted,before:'history',hasMore:true,
  range:{start:index[0].key,end:index.at(-1).key},meta:{status:'active'}});
 let finish;
 sync.read=async(mode,params)=>{
  assert.equal(mode,'range');assert.equal(params.start,'start');
  return new Promise(resolve=>{finish=resolve;});
 };
 sync.mergeRecent(recent([start,edited,kept,removed]));
 sync.mergeRecent(recent([edited,kept,removed,b]));
 sync.refreshHistory();
 sync.mergeRecent(recent([row('edited','current'),kept,b],['removed']));
 sync.mergeRecent(recent([b,c]));
 finish({...recent([start,row('backfilled'),edited,removed],['kept']),range:null});
 await new Promise(setImmediate);
 assert.deepEqual(Array.from(sync.rows,item=>item.key),['start','backfilled','edited','kept','b','c']);
 assert.equal(sync.rows.find(item=>item.key==='edited').text,'current');
 sync.read=async(_mode,params)=>params.start==='start'
  ?recent([start,row('backfilled'),row('edited','confirmed')],['kept']) : null;
 sync.refreshHistory();await new Promise(setImmediate);
 assert.equal(sync.rows.find(item=>item.key==='edited').text,'confirmed');
 assert.equal(sync.rows.some(item=>item.key==='kept'),false);
});

test('late history restores missing rows without undoing the latest steering position',async t=>{
 for(const mode of ['range','older'])await t.test(mode,async()=>{
  const {ChatTimelineSync}=syncProjection(),abort=new AbortController(),frames=[];
  const sync=new ChatTimelineSync({target:{},host:{abort,active:()=>true,following:true,
   renderSync:page=>frames.push(Array.from(page.rows,row=>[row.key,row.text]))}});
  const row=(key,text=key)=>({key,text,role:['input','steer'].includes(key)?'user':'assistant',turnId:'turn'});
  const page=(version,rows)=>({...liveRecent(version,rows),before:'older-window',hasMore:true,
   range:{start:'input',end:'answer'}});
  const [input,steer,commentary,answer]=['input','steer','commentary','answer'].map(key=>row(key));
  const current=row('commentary','Current progress');
  sync.mergeRecent(page('saved',[input,commentary,steer,answer]));
  let finish;
  sync.read=async action=>{
   assert.equal(action,mode);
   return new Promise(resolve=>{finish=resolve;});
  };
  let pending;
  if(mode==='range'){
   sync.keepRange({start:'input',end:'answer'});
   sync.refreshHistory();
  }else pending=sync.readOlder('older-window',20);
  sync.mergeRecent(page('native',[input,steer,current,answer]));
  assert.deepEqual(frames.at(-1),[['input','input'],['steer','steer'],['commentary','Current progress'],['answer','answer']]);
  finish(page('old-history',[row('earlier'),input,row('before-both'),commentary,row('between-crossed-anchors'),
   steer,row('backfilled'),answer]));
  await (pending||new Promise(setImmediate));
  assert.deepEqual(frames.at(-1),[['earlier','earlier'],['input','input'],['before-both','before-both'],['steer','steer'],
   ['commentary','Current progress'],['between-crossed-anchors','between-crossed-anchors'],
   ['backfilled','backfilled'],['answer','answer']]);
  assert.equal(sync.version,'native');

  sync.accept({rows:[row('unanchored')],before:'other-window'},{history:true,range:true});
  assert.deepEqual(frames.at(-1),frames.at(-2),'a disjoint range has no insertion anchor');
  sync.dispose();
 });
});

test('a partial completion never pushes earlier questions or activity past the next turn',()=>{
 const {ChatTimelineSync}=syncProjection(),frames=[];
 const sync=new ChatTimelineSync({target:{},host:{abort:new AbortController(),active:()=>true,following:true,
  renderSync:page=>frames.push(Array.from(page.rows,row=>row.key))}});
 const first={turnId:'a',key:'first',role:'user',kind:'userMessage',originalQuestion:true};
 const activity={turnId:'a',key:'activity',role:'activity',kind:'commandExecution'};
 const question={turnId:'a',key:'question',role:'assistant',kind:'agentMessage',phase:'final_answer',timestamp:1000,text:'Which?'};
 const answer={...question,key:'answer',timestamp:2000,text:'Done',turnStatus:'completed'};
 const next={...first,turnId:'b',key:'next'};
 sync.mergeRecent(liveRecent('ask',[first,activity,question]));
 sync.mergeRecent(liveRecent('partial',[first,answer,next]));
 sync.accept({rows:[],reset:true,deleted:['question']},{history:true,range:true});
 sync.mergeRecent(liveRecent('full',[first,activity,question,answer,next]));
 const correct=['first','activity','question','answer','next'];
 assert.deepEqual(frames,[correct.slice(0,3),correct,correct,correct]);
 // 실제 범위에서 삭제가 확인된 메시지는 이후에도 계속 살려 두지 않는다.
 sync.mergeRecent(liveRecent('replaced',[first,answer,next]));
 sync.accept({rows:[first,answer],range:{complete:true},deleted:['question']},{history:true,range:true});
 assert.deepEqual(frames.at(-1),['first','activity','answer','next']);
 sync.dispose();
});

test('a late accepted guide fills its turn once without reactivating old requests',()=>{
 const {ChatTimelineSync}=syncProjection();
 const sync=new ChatTimelineSync({target:{},host:{abort:new AbortController(),active:()=>true,following:true,renderSync(){}}});
 const input={turnId:'a',key:'input',role:'user',turnStartedAt:500};
 const next={...input,turnId:'b',key:'next',turnStartedAt:3000};
 const question={...input,key:'ask',role:'assistant',kind:'agentMessage',timestamp:1000};
 const answer={...question,key:'final',timestamp:2000,turnStatus:'completed'};
 const guide={...input,key:'guide',kind:'steeringUserMessage',requestId:'g1',status:'accepted',timestamp:800};
 const native={...guide,key:'native',requestId:undefined,timestamp:900};
 sync.mergeRecent(liveRecent('complete',[input,answer,next]));
 for(const key of ['guide','rekeyed']){
  const late=liveRecent('partial',[input,{...guide,key},{...guide,key:'dup'},
   {...guide,key:'pending',requestId:'g2',status:'pending'},native,{...native,key:'reply',interaction:'response'},question]);
  sync.mergeRecent({...late,meta:{requests:[{id:'closed'}]}});
  assert.equal(sync.version,'complete');
  assert.equal(sync.value.meta.requests?.length||0,0);
  assert.deepEqual(Array.from(sync.rows,row=>row.key),['input','guide','native','ask','final','next']);
 }
 sync.dispose();
});

test('a late partial question stays before the final even across a cursor reset',()=>{
 for(const [early,late,clock] of [[1000,2000],['1970-01-01T00:00:01Z',2000],[1000,'1970-01-01T01:00:02+01:00'],[1000,2000,true]]){
  const {ChatTimelineSync}=syncProjection();
  const sync=new ChatTimelineSync({target:{},host:{abort:new AbortController(),active:()=>true,following:true,renderSync(){}}});
  const input={turnId:'a',key:'input',role:'user'},next={turnId:'b',key:'next',role:'user'};
  const question={turnId:'a',key:'ask',role:'assistant',kind:'agentMessage',phase:'final_answer',timestamp:early};
  const answer={...question,key:'final',timestamp:late,turnStatus:'completed'};
  const work={turnId:'a',key:'activity',role:'activity',kind:'processPage'};
  const complete=[input,answer,next],partial=[input,work,question];
  if(clock){
   for(const row of [input,answer,work,question])row.turnStartedAt=500;
   next.turnStartedAt=next.timestamp=3000;
  }
  sync.mergeRecent(liveRecent('complete',complete));
  sync.mergeRecent(liveRecent('partial',partial));
  if(clock)assert.equal(sync.version,'complete');
  assert.deepEqual(Array.from(sync.rows,r=>r.key),['input','activity','ask','final','next']);
  sync.mergeRecent(liveRecent('complete-again',complete));
  sync.accept({rows:[],reset:true,deleted:['ask']},{history:true,range:true});
  assert.deepEqual(Array.from(sync.rows,r=>r.key),['input','activity','ask','final','next']);
  sync.dispose();
 }
});

test('partial windows interleave messages without detaching untimed process rows',()=>{
 const {ChatTimelineSync}=syncProjection();
 const input={turnId:'a',key:'input',role:'user'},next={turnId:'b',key:'next',role:'user'};
 const ask={turnId:'a',key:'ask',role:'assistant',kind:'agentMessage',phase:'final_answer',timestamp:10000};
 const final={...ask,key:'final',timestamp:67000,turnStatus:'completed'};
 const guide={turnId:'a',key:'guide',role:'user',kind:'steeringUserMessage',timestamp:'1970-01-01T00:00:07.800Z'};
 const p1={turnId:'a',key:'p1',role:'activity',kind:'processPage'},p2={...p1,key:'p2'};
 for(const [left,right,expected] of [
  [[input,guide,ask,final,next],[input,guide,p1],[input,guide,p1,ask,final,next]],
  [[input,guide,ask],[input,guide,p1,final],[input,guide,p1,ask,final]],
  [[input,p1,ask],[input,guide,final,next],[input,p1,guide,ask,final,next]],
  [[input,final,next],[input,p1,ask,p2],[input,p1,ask,p2,final,next]],
  [[input,ask],[input,guide,final,next],[input,guide,ask,final,next]],
  [[input,guide,p1,final,next],[input,ask,p2],[input,guide,p1,ask,p2,final,next]],
 ]){
  for(const [a,b] of [[left,right],[right,left]]){
   const frames=[];
   const sync=new ChatTimelineSync({target:{},host:{abort:new AbortController(),active:()=>true,following:true,
    renderSync:page=>frames.push(Array.from(page.rows,r=>r.key))}});
   for(const [i,rows] of [a,b,a,b,expected].entries()){
    const processes=rows.filter(row=>row.kind==='processPage').map(row=>({...row,processCursor:'c-'+row.key}));
    sync.mergeRecent({...liveRecent('step-'+i,rows),turns:[{id:'a',status:'completed',processes}]});
    assert.deepEqual(Array.from(sync.rows,row=>row.key),(i?expected:a).map(row=>row.key));
   }
   const rendered=rows=>rows.flatMap(row=>row.kind==='processPage'?
    ['process-earlier:'+row.key,'process-later:'+row.key]:[row.key]);
   assert.deepEqual(frames,[a,expected,expected,expected,expected].map(rendered));
   for(const [key,group] of sync.processes)group.rows=[{turnId:'a',key:'step-'+key,role:'activity'}];
   assert.deepEqual(Array.from(sync.project(),r=>r.key).filter(key=>!key.startsWith('process-')),
    expected.map(row=>row.kind==='processPage'?'step-'+row.key:row.key));
   sync.dispose();
  }
 }
});

test('a delayed partial turn stays in order through every range, older and trimmed-head paint',async t=>{
 for(const source of ['range','older','trimmed'])await t.test(source,async t=>{
  const {ChatTimelineSync}=syncProjection(),frames=[];
  const sync=new ChatTimelineSync({target:{},host:{abort:new AbortController(),active:()=>true,following:true,
   renderSync:page=>frames.push(Array.from(page.rows,row=>row.key))}});
  t.after(()=>sync.dispose());
  const first={turnId:'a',key:'first',role:'user',originalQuestion:true,timestamp:1700000000000};
  const question={turnId:'a',key:'question',role:'assistant',phase:'final_answer',timestamp:'2023-11-14T22:13:30Z'};
  const answer={...question,key:'answer',timestamp:1700000060000},next={...first,turnId:'b',key:'next'};
  const current=[first,answer,next];
  sync.mergeRecent({...liveRecent('live',current),before:'older',hasMore:true});
  sync.read=async mode=>{
   assert.equal(mode,source);
   return {rows:[first,question,next],deleted:[answer.key],range:{complete:true},before:null,hasMore:false};
  };
  if(source==='range'){
   sync.keepRange({start:first.key,end:next.key});sync.refreshHistory();
   await new Promise(setImmediate);
  }else if(source==='older')await sync.readOlder('older',20);
  else sync.mergeRecent({...liveRecent('trimmed',[question,next]),before:question.key,hasMore:true});
  sync.mergeRecent(liveRecent('live-again',current));
  const expected=['first','question','answer','next'];
  assert.deepEqual(frames,[['first','answer','next'],expected,expected]);
 });
});

test('a real older cursor is an exclusive boundary even if message dates tie or are absent',async()=>{
 for(const timestamp of [undefined, 1000]){
  const {ChatTimelineSync}=syncProjection();
  const sync=new ChatTimelineSync({target:{},host:{abort:new AbortController(),active:()=>true,following:true,renderSync(){}}});
  const q={key:'q',turnId:'a',role:'user',originalQuestion:true,timestamp};
  const a={key:'a',turnId:'a',role:'assistant',timestamp},middle={...a,key:'middle'};
  sync.mergeRecent({...liveRecent('live',[q,a]),before:'a',hasMore:true});
  sync.read=async(mode,args)=>{
   assert.equal(args.before,'a');return {rows:[q,middle],before:null,hasMore:false};
  };
  await sync.readOlder('a',20);
  assert.deepEqual(Array.from(sync.rows,r=>r.key),['q','middle','a']);
  sync.dispose();
 }
});

test('one-sided turn continuations stay next to their anchor in either arrival order',()=>{
 const {ChatTimelineSync}=syncProjection();
 const first={key:'u1',turnId:'a',role:'user',originalQuestion:true};
 const answer={key:'a1',turnId:'a',role:'assistant'};
 const second={...first,key:'u2',turnId:'b'},secondAnswer={...answer,key:'a2',turnId:'b'};
 const third={...first,key:'u3',turnId:'c'};
 for(const [a,b,expected] of [
  [[first,second],[first,answer],['u1','a1','u2']],
  [[first,second,third],[first,answer,third],['u1','a1','u2','u3']],
  [[first,second,secondAnswer],[first,answer,secondAnswer],['u1','a1','u2','a2']],
  [[second,secondAnswer],[answer,secondAnswer],['a1','u2','a2']]
 ]){
  for(const [left,right] of [[a,b],[b,a]]){
   const frames=[];
   const sync=new ChatTimelineSync({target:{},host:{abort:new AbortController(),active:()=>true,following:true,
    renderSync:page=>frames.push(Array.from(page.rows,r=>r.key))}});
   for(const [i,rows] of [left,right,left].entries())sync.mergeRecent(liveRecent('v'+i,rows));
   assert.deepEqual(frames.slice(1),[expected,expected]);
   sync.dispose();
  }
 }
});

test('a late range fills every overlapping turn before its own answer on every paint',()=>{
 const {ChatTimelineSync}=syncProjection(),frames=[];
 const sync=new ChatTimelineSync({target:{},host:{abort:new AbortController(),active:()=>true,following:true,
  renderSync:page=>frames.push(Array.from(page.rows,row=>row.key))}});
 const user=n=>({key:'u'+n,role:'user',originalQuestion:true,turnId:String(n)});
 const reply=(n,type,timestamp)=>({key:type+n,role:'assistant',turnId:String(n),phase:'final_answer',timestamp});
 const live=[user(1),reply(1,'a',2000),user(2),reply(2,'a',5000),user(3)];
 sync.mergeRecent(liveRecent('first',live));
 sync.accept({rows:[user(1),reply(1,'q',1000),reply(2,'q',4000),user(3)]},{history:true,range:true});
 sync.mergeRecent(liveRecent('again',live));
 const expected=['u1','q1','a1','u2','q2','a2','u3'];
 assert.deepEqual(frames,[live.map(row=>row.key),expected,expected]);
 sync.dispose();
});

test('a partial completion fills its own turn without crossing a loaded newer turn',()=>{
 const {mergeChatSyncRows:merge}=syncProjection();
 const row=(key,turnId)=>({key,turnId});
 const input=row('input','a'),ask=row('ask','a'),answer=row('answer','a'),next=row('next','b');
 for(const [before,after] of [[[input,ask],[input,answer,next]],[[input,ask,next],[input,answer]],
                             [[input,ask],[input,next]],[[input,ask,next],[input,answer,next]]]){
  assert.deepEqual(Array.from(merge(before,after),r=>r.key),['input','ask',...(after.includes(answer)?['answer']:[]),'next']);
 }
});

test('native and legacy rollout openings share a slot only with matching source evidence',()=>{
 const {ChatTimelineSync}=syncProjection();
 const native={turnId:'a',key:'native',role:'user',kind:'userMessage',originalQuestion:true,openingSource:'confirmed',
  requestId:'request',text:'same',timestamp:1700000001011,turnStartedAt:1700000000000};
 const saved={...native,key:'saved',requestId:undefined,timestamp:'2023-11-14T22:13:21.007Z',turnStartedAt:'2023-11-14T22:13:20.200Z'};
 const process=key=>({key,role:'activity',turnId:'a',kind:'processPage'});
 for(const [first,second] of [[native,saved],[saved,native]]){
  const sync=new ChatTimelineSync({target:{},host:{abort:new AbortController(),active:()=>true,following:true,renderSync(){}}});
  const a=[first,process('one')],b=[second,process('two')];
  sync.mergeRecent(liveRecent('first',a));
  sync.mergeRecent(liveRecent('second',b));
  sync.accept({rows:a},{history:true,range:true});
  assert.deepEqual(Array.from(sync.rows,r=>r.key),[second.key,'two']);
  sync.dispose();
 }
 for(const patch of [{text:'edited'},{timestamp:'2023-11-14T22:13:30Z'},{turnStartedAt:null},
                     {requestId:'different'},{originalQuestion:false},{truncated:true},{turnId:'b'},
                     {timestamp:native.timestamp,turnStartedAt:native.turnStartedAt}]){
  const sync=new ChatTimelineSync({target:{},host:{abort:new AbortController(),active:()=>true,following:true,renderSync(){}}});
  sync.mergeRecent(liveRecent('first',[native]));
  sync.mergeRecent(liveRecent('second',[{...saved,...patch}]));
  assert.deepEqual(Array.from(sync.rows,r=>r.key),['native','saved']);
  sync.dispose();
 }
});

test('rekeying an opening reloads exactly its expanded process and respects explicit close',async()=>{
 for(const open of [false,true]){
  const {ChatTimelineSync}=syncProjection(),calls=[];
  const sync=new ChatTimelineSync({target:{},host:{abort:new AbortController(),active:()=>true,following:true,renderSync(){}}});
  const page=(key,openingSource)=>{
   const user={turnId:'a',key,openingSource,originalQuestion:true,role:'user',kind:'userMessage'};
   const process={turnId:'a',key:'p-'+key,kind:'processPage',processCursor:'c-'+key,version:key};
   const answer={key:'answer',turnId:'a',role:'assistant',phase:'final_answer',text:'Done'};
   return {...liveRecent(key,[user,process,answer]),turns:[{id:'a',status:'completed',processes:[process]}]};
  };
  sync.read=async(_mode,params)=>{calls.push(params.key);return {rows:[{key:'step',turnId:'a',role:'activity'}]};};
  sync.mergeRecent(page('old','placeholder'));
  sync.disclosure('a',true);
  await new Promise(setImmediate);
  if(!open)sync.disclosure('a',false);
  sync.mergeRecent(page('new','confirmed'));
  await new Promise(setImmediate);
  assert.equal(sync.processes.get('p-new').open,open);
  assert.deepEqual(calls,open?['c-old','c-new']:['c-old']);
  sync.dispose();
 }
});

test('a single recent anchor keeps delayed history on its original side',()=>{
 const {ChatTimelineSync}=syncProjection(),abort=new AbortController(),frames=[];
 const sync=new ChatTimelineSync({target:{},host:{abort,active:()=>true,following:true,
  renderSync:page=>frames.push(Array.from(page.rows,row=>row.key))}});
 const row=key=>({key,role:'assistant',turnId:key});
 sync.mergeRecent(liveRecent('opening',[row('first'),row('second'),row('current')]));
 sync.mergeRecent(liveRecent('current',[row('current')]));
 sync.accept({rows:[row('current'),row('second'),row('first'),row('new')]},{history:true,range:true});
 assert.deepEqual(frames.at(-1),['first','second','current','new']);
 sync.dispose();
});

test('the original question keeps one slot through confirmation, delayed history and paging',async()=>{
 const {ChatTimelineSync}=syncProjection(),frames=[];
 const sync=new ChatTimelineSync({target:{},host:{abort:new AbortController(),active:()=>true,following:false,
  renderSync:page=>frames.push(Array.from(page.rows,row=>row.key))}});
 const opening={key:'temporary',role:'user',kind:'userMessage',turnId:'turn',originalQuestion:true,openingSource:'placeholder',text:'same'};
 const confirmed={...opening,key:'confirmed',requestId:'request',openingSource:'confirmed'};
 const another={...confirmed,key:'other',turnId:'another-turn',requestId:'second'};
 const followup={...confirmed,key:'followup',originalQuestion:false,requestId:'third'};
 const page=row=>({...liveRecent(row.key,[row]),before:row.key,hasMore:true});
 sync.mergeRecent(page(opening));
 let finish;
 sync.read=()=>new Promise(resolve=>{finish=resolve;});
 const pending=sync.readOlder(opening.key,20);
 sync.mergeRecent(page(confirmed));
 assert.equal(sync.deferred,null);
 assert.equal(sync.before,confirmed.key);
 sync.mergeRecent(liveRecent('more',[confirmed,followup,another]));
 finish({rows:[{key:'earlier',role:'assistant'},opening],before:'earlier',hasMore:false});
 await pending;
 assert.deepEqual(frames,[['temporary'],['confirmed'],['confirmed','followup','other'],['earlier','confirmed','followup','other']]);
 sync.dispose();
});

test('an unverified partial question does not mask a confirmed opening when history catches up',()=>{
 const {ChatTimelineSync}=syncProjection();
 const sync=new ChatTimelineSync({target:{},host:{abort:new AbortController(),active:()=>true,following:true,renderSync(){}}});
 const row={key:'temporary',role:'user',kind:'userMessage',turnId:'turn',originalQuestion:true,text:'same',openingSource:'placeholder'};
 const partial={...row,key:'later',openingSource:undefined};
 const confirmed={...row,key:'confirmed',openingSource:'confirmed'};
 sync.mergeRecent(liveRecent('first',[row]));
 sync.mergeRecent(liveRecent('partial',[partial]));
 sync.mergeRecent(liveRecent('full',[confirmed,{...partial,originalQuestion:false}]));
 assert.deepEqual(Array.from(sync.rows,item=>item.key),['confirmed','later']);
 sync.dispose();
});

test('opening aliases do not join ambiguous, conflicting, historical or non-original messages',()=>{
 const {ChatTimelineSync}=syncProjection();
 const row={key:'a',role:'user',kind:'userMessage',turnId:'turn',originalQuestion:true,text:'same',openingSource:'placeholder'};
 const real={...row,key:'real',openingSource:'confirmed',requestId:'original-request'};
 for(const [before,after] of [
  [[real],[{...row,key:'another',openingSource:undefined}]],
  [[row],[{...row,key:'partial',openingSource:undefined}]],
  [[real],[{...real,key:'second-real',requestId:undefined}]],
  [[row,{...row,key:'second'}],[real]],
  [[row],[real,{...real,key:'second'}]],
  [[row],[{...row,key:'b',originalQuestion:false}]],
  [[row],[{...row,key:'b',turnId:'other'}]],
  [[row],[{...row,key:'b',kind:'steeringUserMessage'}]],
  [[row],[{...row,key:'b',role:'assistant'}]],
  [[{...row,requestId:'one'}],[{...row,key:'b',requestId:'two'}]],
  [[{...row,turnId:'history'}],[{...row,key:'b',turnId:'history'}]],
  [[{...row,turnId:'0'}],[{...row,key:'b',turnId:'0'}]],
  [[row,{...row,key:'b'}],[{...row,key:'c'}]],
  [[row],[{...row,key:'b'},{...row,key:'c'}]],
 ]){
  const sync=new ChatTimelineSync({target:{},host:{abort:new AbortController(),active:()=>true,following:true,renderSync(){}}});
  sync.mergeRecent(liveRecent('before',before));
  sync.mergeRecent(liveRecent('after',after));
  assert.deepEqual(Array.from(sync.rows,item=>item.key),[...before,...after].map(item=>item.key));
  sync.dispose();
 }
});

test('a canonical steering key replaces its saved input and anchors a delayed range',async()=>{
 const {ChatTimelineSync}=syncProjection(),abort=new AbortController(),frames=[];
 const sync=new ChatTimelineSync({target:{},host:{abort,active:()=>true,following:false,
  renderSync:page=>frames.push(Array.from(page.rows,row=>[row.key,row.text]))}});
 const saved={key:'saved-input',turnId:'turn',requestId:'request',role:'user',kind:'userMessage',text:'Saved'},
  steering={...saved,key:'native-steering',kind:'steeringUserMessage',text:'Native'};
 const recent=(version,row)=>({...liveRecent(version,[row]),hasMore:true,before:row.key,
  range:{start:row.key,end:row.key}});
 sync.mergeRecent(recent('saved',saved));
 sync.keepRange({start:saved.key,end:saved.key});
 let finish;
 sync.read=async (mode,params)=>{
  assert.equal(mode,'range');
  assert.equal(params.start,saved.key,'the pending request keeps the original cursor');
  return new Promise(resolve=>{finish=resolve;});
 };
 sync.refreshHistory();
 sync.mergeRecent(recent('native',steering));
 assert.equal(sync.deferred,null,'a new key for the same explicit submission overlaps the current window');
 assert.deepEqual(frames.at(-1),[['native-steering','Native']]);
 assert.equal(sync.recentRange.start,steering.key,'the current window keeps the native cursor');
 sync.mergeRecent(liveRecent('next',[{key:'latest',role:'assistant',turnId:'next',text:'Latest'}]));
 finish({rows:[{key:'older',role:'assistant',turnId:'other',text:'Earlier'},saved],deleted:[steering.key]});
 await new Promise(setImmediate);
 assert.deepEqual(frames.at(-1),[['older','Earlier'],['native-steering','Native'],['latest','Latest']]);
 assert.equal(sync.version,'next');
 sync.dispose();
});

test('history keeps an unobserved deletion even when a related user row is present',()=>{
 const {ChatTimelineSync}=syncProjection(),abort=new AbortController();
 const sync=new ChatTimelineSync({target:{},host:{abort,active:()=>true,following:true,renderSync(){}}});
 const native={key:'native-steering',turnId:'turn',requestId:'request',role:'user',kind:'steeringUserMessage'},
  retained={key:'retained',role:'assistant',turnId:'earlier'},
  replacement={...native,key:'replaced-input',kind:'userMessage'};
 sync.mergeRecent(liveRecent('native',[retained,native]));
 sync.mergeRecent(liveRecent('later',[{key:'latest',role:'assistant',turnId:'next'}]));
 sync.accept({rows:[retained,replacement],deleted:[native.key]},{history:true,range:true});
 assert.deepEqual(Array.from(sync.rows,row=>row.key),['retained','replaced-input','latest']);
 sync.dispose();
});

test('steering aliases require unique user matches with the same request and turn',()=>{
 const {ChatTimelineSync}=syncProjection();
 const user={key:'user',kind:'userMessage',role:'user',turnId:'turn',requestId:'req'};
 const steering={...user,key:'steer',kind:'steeringUserMessage'};
 for(const [previous,incoming] of [
  [[user],[{...user,key:'same-kind'}]],
  [[user],[{...steering,requestId:undefined}]],
  [[user],[{...steering,requestId:'other'}]],
  [[user],[{...steering,turnId:'other'}]],
  [[user],[{...steering,role:'assistant'}]],
  [[user,{...user,key:'second-user'}],[steering]],
  [[user],[steering,{...steering,key:'second-steering'}]],
 ]){
  const sync=new ChatTimelineSync({target:{},host:{abort:new AbortController(),active:()=>true,following:true,renderSync(){}}});
  sync.mergeRecent(liveRecent('previous',previous));
  sync.mergeRecent(liveRecent('current',incoming));
  assert.deepEqual(Array.from(sync.rows,row=>row.key),[...previous,...incoming].map(row=>row.key));
  sync.dispose();
 }
});

test('confirmed edit wakes refresh and replaces only the original turn after the exact new turn arrives',async()=>{
 const {ChatTimelineSync}=syncProjection(),abort=new AbortController(),frames=[];
 const sync=new ChatTimelineSync({target:{},host:{abort,active:()=>true,following:false,
  renderSync:page=>frames.push(Array.from(page.rows,row=>row.key))}});
 const row=(key,turnId,role)=>({key,turnId,role,version:key,text:key,
  kind:role==='user'?'userMessage':'agentMessage',originalQuestion:role==='user',phase:role==='assistant'?'final_answer':undefined});
 const before=row('earlier','earlier-turn','assistant'),input=row('old-question','old','user'),
  oldAnswer=row('old-reply','old','assistant'),edited={...row('edited-question','new','user'),text:'Changed'},
  newAnswer=row('new-reply','new','assistant');
 const recent=(version,rows,latestUserTurnId,cursor='earlier')=>({...liveRecent(version,rows),before:cursor,hasMore:true,
  meta:{connected:true,latestUserTurnId}});
 sync.mergeRecent(recent('original',[before,input,oldAnswer],'old'));
 const watch=sync.watch=new AbortController(),running=sync.historyRead={controller:new AbortController(),observed:new Map()};
 let woke=0;sync.wake=()=>woke++;
 sync.refreshAfterEdit(input,'Changed','new');
 assert.equal(watch.signal.aborted,true);assert.equal(running.controller.signal.aborted,true);
 assert.equal(sync.needsRefresh,true);assert.equal(woke,1);
 sync.mergeRecent(recent('stale',[before,input,oldAnswer],'old'));
 assert.deepEqual(frames.at(-1),['earlier','old-question','old-reply']);
 assert.equal(sync.editCandidate({...recent('archive',[edited],'new'),recordPage:1}),null);
 assert.equal(sync.editCandidate(recent('mismatch',[{...edited,turnId:'other'}],'other')),null);
 sync.mergeRecent(recent('owner',[edited,newAnswer],'new','edited-question'));
 assert.deepEqual(frames.at(-1),['earlier','edited-question','new-reply']);
 assert.equal(sync.before,'earlier');assert.equal(sync.deferred,null);
 sync.accept({rows:[before,input,oldAnswer],turns:[{id:'old'}],before:input.key,hasMore:false},{history:true});
 assert.deepEqual(frames.at(-1),['earlier','edited-question','new-reply']);
 assert.equal(sync.before,'earlier');assert.equal(sync.hasMore,true);
 assert.equal(sync.turns.has('old'),false);assert.equal(sync.version,'owner');
 const count=frames.length;
 sync.mergeRecent(recent('rolled-back-source',[before,input,oldAnswer],'old'));
 assert.equal(frames.length,count);assert.equal(sync.version,'owner');
 sync.dispose();
});

test('same-turn edit without a receipt ID requires a changed matching original and discards old process rows',()=>{
 const {ChatTimelineSync}=syncProjection(),abort=new AbortController(),frames=[];
 const sync=new ChatTimelineSync({target:{},host:{abort,active:()=>true,following:true,
  renderSync:page=>frames.push(Array.from(page.rows,row=>row.key))}});
 const turnId='original',input={key:'input',version:'before',turnId,kind:'userMessage',role:'user',originalQuestion:true,text:'Before'},
  oldReply={key:'old-reply',version:'reply',turnId,role:'assistant',phase:'final_answer',text:'Reply'},
  marker={key:'process',version:'process-before',processCursor:'process',turnId,kind:'processPage',role:'activity'},
  newMarker={...marker,version:'process-after'},
  edited={...input,version:'after',text:'Changed'},
  earlier={...edited,key:'earlier-input',turnId:'earlier',version:'earlier'},
  answer={...oldReply,key:'new-reply'};
 const page=(version,rows,descriptor,meta={})=>({...liveRecent(version,rows),
  meta:{connected:true,latestUserTurnId:turnId,...meta},turns:[{id:turnId,status:'completed',processes:[descriptor]}]});
 sync.mergeRecent(page('original',[earlier,input,marker,oldReply],marker));
 const oldGroup=sync.processes.get(marker.key);
 oldGroup.rows=[{key:'old-tool-result',turnId,role:'activity'}];
 sync.refreshAfterEdit(input,'Changed');
 for(const unverified of [
  page('same-version',[{...edited,version:input.version}],marker),
  page('wrong-content',[{...edited,text:'Different'}],marker),
  page('no-identity',[{...edited,turnId:undefined}],marker,{latestUserTurnId:undefined}),
  page('rewound-to-earlier',[earlier],marker,{latestUserTurnId:'earlier'}),
  page('ambiguous',[edited,{...edited,key:'duplicate'}],marker),
  page('offline',[edited],marker,{connected:false}),
 ])assert.equal(sync.editCandidate(unverified),null);
 sync.mergeRecent(page('owner',[edited,newMarker,answer],newMarker));
 assert.deepEqual(frames.at(-1),['earlier-input','input','process-earlier:process','process-later:process','new-reply']);
 assert.notEqual(sync.processes.get(marker.key),oldGroup);
 sync.accept(page('late',[input,marker,oldReply],marker),{history:true,range:true});
 assert.deepEqual(frames.at(-1),['earlier-input','input','process-earlier:process','process-later:process','new-reply']);
 sync.mergeRecent(page('old-source',[input,marker,oldReply],marker));
 assert.equal(sync.version,'owner');assert.equal(sync.processes.get(marker.key).version,newMarker.version);
 assert.equal(sync.rows.find(row=>row.key===input.key).version,edited.version);

 sync.refreshAfterEdit(edited,input.text);
 sync.mergeRecent(page('restored',[input,marker,oldReply],marker));
 assert.equal(sync.version,'restored');
 assert.equal(sync.rows.find(row=>row.key===input.key).text,'Before');
 assert.equal(sync.processes.get(marker.key).version,marker.version);
 sync.accept(page('late-edit',[edited,newMarker,answer],newMarker),{history:true,range:true});
 assert.deepEqual(frames.at(-1),['earlier-input','input','process-earlier:process','process-later:process','old-reply']);
 sync.dispose();
});

test('a truncated edit uses the whole versioned body before retiring older answers',async t=>{
 for(const outcome of ['match','different tail','invalid offset','superseded']){
  await t.test(outcome,async()=>{
   const {ChatTimelineSync}=syncProjection(),abort=new AbortController(),frames=[],reads=[];
   const sync=new ChatTimelineSync({target:{},host:{abort,active:()=>true,following:true,renderSync(page){
    frames.push(Array.from(page.rows,row=>row.key+':'+row.version));
   }}});
   const opening={key:'question',version:'original',turnId:'turn',originalQuestion:true,role:'user',kind:'userMessage',text:'Original'};
   const reply={key:'old-reply',version:'original-reply',turnId:'turn',role:'assistant',kind:'agentMessage',phase:'final_answer'};
   const firstChunk='한'.repeat(2000)+'🚀'.repeat(14000),tail='마지막 부분',newText=firstChunk+tail;
   const revised={...opening,version:'replacement',text:'한'.repeat(2000),truncated:true,detailCursor:'question'};
   const page=(version,rows)=>({...liveRecent(version,rows),meta:{connected:true,latestUserTurnId:'turn'}});
   const original=page('original-source',[opening,reply]);
   const replacement=page('new-source',[revised,{...reply,key:'new-reply',version:'replacement-reply'}]);
   let finish;
   sync.mergeRecent(original);
   sync.refreshAfterEdit(opening,newText);
   sync.read=async(mode,params,_source,signal)=>{
    assert.equal(mode,'body');
    reads.push({...params,signal});
    assert.deepEqual({key:params.key,version:params.version},{key:'question',version:'replacement'});
    return params.offset===0?{...params,text:firstChunk,next:16000}:new Promise(resolve=>finish=resolve);
   };
   const observing=sync.mergeRecent(replacement);
   await new Promise(setImmediate);
   assert.deepEqual(reads.map(read=>read.offset),[0,16000],'offsets come from the server, including across emoji');
   assert.deepEqual(frames.at(-1),['question:original','old-reply:original-reply']);
   assert.equal(sync.version,'original-source');
   if(outcome==='superseded'){
    const newer={...opening,text:'Another edit',version:'newer'};
    sync.refreshAfterEdit(opening,newer.text);
    sync.mergeRecent(page('newer-source',[newer]));
    assert.equal(reads[1].signal.aborted,true);
   }
   finish({key:'question',version:'replacement',offset:outcome==='invalid offset'?0:16000,
    text:outcome==='different tail'?'다른 끝':tail,next:null});
   if(outcome==='invalid offset'){
    await assert.rejects(observing);
    assert.equal(sync.version,'original-source');
    assert.ok(sync.pendingEdit);
   }else{
    await observing;
    if(outcome==='match'){
     assert.equal(sync.pendingEdit,null);
     assert.deepEqual(frames.at(-1),['question:replacement','new-reply:replacement-reply']);
     assert.equal(sync.version,'new-source');
    }else if(outcome==='different tail'){
     assert.ok(sync.pendingEdit);
     assert.ok(frames.at(-1).includes('old-reply:original-reply'));
     await sync.mergeRecent(replacement);
     assert.equal(reads.length,2,'the same non-matching version is not read again');
    }else{
     assert.equal(sync.version,'newer-source');
     assert.deepEqual(frames.at(-1),['question:newer']);
    }
   }
   sync.dispose();
  });
 }
});

test('a temporary edit body failure leaves the recent version unconfirmed and retries the same chat',async()=>{
 const {window,ChatTimelineSync}=syncProjection(),abort=new AbortController(),calls=[],frames=[];
 const opening={key:'user',version:'old',turnId:'turn',originalQuestion:true,kind:'userMessage',role:'user',text:'Original'};
 const edited={...opening,version:'new',text:'가'.repeat(2000),truncated:true};
 const page={...liveRecent('new-page',[edited]),meta:{connected:true,latestUserTurnId:'turn'}};
 const complete=edited.text+'끝';
 let bodies=0;
 window.BridgeChatSync.read=async(_target,mode,params)=>{
  calls.push([mode,params.ifVersion]);
  if(mode==='recent')return page;
  if(mode==='body'){
   if(++bodies===1)throw Object.assign(Error('Body temporarily missing'),{status:404});
   return {key:edited.key,version:edited.version,offset:0,text:complete,next:null};
  }
  if(params.ifVersion==='new-page')abort.abort();
  return {version:'new-page',notModified:params.ifVersion==='new-page'};
 };
 const sync=new ChatTimelineSync({target:{},host:{abort,active:()=>true,following:true,status(){},
  syncUnavailable(){assert.fail('body failure must not switch the entire timeline protocol');},
  renderSync:page=>frames.push(Array.from(page.rows,row=>row.version))}});
 sync.mergeRecent(liveRecent('old-page',[opening]));
 sync.enabled=true;sync.pause=async()=>{};
 sync.refreshAfterEdit(opening,complete);
 await sync.updates();
 assert.deepEqual(calls,[['recent',undefined],['body',undefined],['watch','old-page'],
  ['recent',undefined],['body',undefined],['watch','new-page']]);
 assert.deepEqual(frames,[['old'],['new']]);
 sync.dispose();
});

test('sliding a live window checks overlapping history once and keeps every message in order',async()=>{
 const {ChatTimelineSync}=syncProjection(),requests=[];
 const sync=new ChatTimelineSync({target:{},host:{abort:new AbortController(),active:()=>true,following:true,renderSync(){}}});
 const all=Array.from({length:40},(_,i)=>({key:'r'+i,turnId:'t'+i,version:'v'+i,text:'reply '+i,role:'assistant'}));
 const page=rows=>({...liveRecent(rows.at(-1).version,rows),before:rows[0].key,hasMore:true,
  range:{start:rows[0].key,end:rows.at(-1).key}});
 sync.read=async(mode,{start,end})=>{
  assert.equal(mode,'range');requests.push([start,end]);
  const rows=all.slice(+start.slice(1),+end.slice(1)+1);
  return page(rows);
 };
 for(let i=0;i<=20;i++){
  sync.mergeRecent(page(all.slice(i,i+20)));
  sync.refreshHistory();await new Promise(setImmediate);
  assert.deepEqual(Array.from(sync.rows,row=>row.key),all.slice(0,i+20).map(row=>row.key));
 }
 assert.equal(requests.length,20);
 assert.equal(requests.at(-1)[0],'r0');
 all[3]={...all[3],version:'updated',text:'updated while reading'};
 sync.refreshHistory();await new Promise(setImmediate);
 assert.equal(sync.rows[3].text,'updated while reading');
 assert.equal(sync.rows.at(-1).text,'reply 39');
 sync.dispose();
});

for(const cap of [100,2,1])test('history learns inserted rows and later proves their deletion, cap '+cap,async()=>{
 const {ChatTimelineSync,window}=syncProjection(),requests=[];
 const sync=new ChatTimelineSync({target:{},host:{abort:new AbortController(),active:()=>true,following:true,renderSync(){}}});
 const page=keys=>({...liveRecent(keys,Array.from(keys,key=>({key,version:'v'+key,turnId:key,text:key,role:'assistant'}))),
  range:{start:keys[0],end:keys.at(-1),complete:true}});
 sync.mergeRecent(page('abc'));
 sync.mergeRecent(page('cde'));
 let source='abxyc';
 window.BridgeChatSync.read=async(_target,mode,{start,end},...args)=>{
  assert.equal(mode,'range');
  const known=Array.from(args.at(-1)||[],row=>row.key);
  requests.push({start,end,known});
  if(requests.length>18)throw Error('stalled at '+start);
  const deleted=known.filter(key=>!source.includes(key));
  if(!source.includes(start)||!source.includes(end))return {reset:true,deleted,rows:[],index:[]};
  const matching=source.slice(source.indexOf(start),source.indexOf(end)+1);
  const result=page(matching.slice(0,cap));
  if(matching.length>cap){
   result.range.complete=false;
   if(cap===1)result.range.next=matching[1];
  }else result.deleted=deleted;
  return result;
 };
 const check=async expected=>{
  await sync.reconcile({controller:new AbortController(),observed:new Map()});
  assert.equal(Array.from(sync.rows,r=>r.key).join(''),expected);
 };
 await check('abxycde');
 source='abc';
 await check('abcde');
 assert.ok(requests.some(({known})=>known.includes('x')));
 assert.ok(requests.some(({known})=>known.includes('y')));
 sync.dispose();
});

test('replacing a range member also tracks the replacement on the next refresh',async()=>{
 const {ChatTimelineSync,window}=syncProjection();
 const sync=new ChatTimelineSync({target:{},host:{abort:new AbortController(),active:()=>true,following:true,renderSync(){}}});
 const page=keys=>({...liveRecent(keys,Array.from(keys,key=>({key,version:key,turnId:key,text:key,role:'assistant'}))),
  range:{start:keys[0],end:keys.at(-1),complete:true}});
 sync.mergeRecent(page('abc'));
 sync.mergeRecent(page('cde'));
 let source='axc';
 window.BridgeChatSync.read=async(_target,_mode,_params,...args)=>({...page(source),
  deleted:Array.from(args.at(-1)||[],item=>item.key).filter(key=>!source.includes(key))});
 for(const expected of ['axcde','acde']){
  await sync.reconcile({controller:new AbortController(),observed:new Map()});
  assert.deepEqual(Array.from(sync.rows,r=>r.key),[...expected]);
  source='ac';
 }
 sync.dispose();
});

test('a tail probe still checks consecutive rollbacks at the retained range boundary',async()=>{
 const {ChatTimelineSync}=syncProjection(),requests=[];
 const sync=new ChatTimelineSync({target:{},host:{abort:new AbortController(),active:()=>true,following:true,renderSync(){}}});
 const all=Array.from({length:82},(_,i)=>({key:'r'+i,turnId:'t'+i,version:'v'+i,text:'reply '+i,role:'assistant'}));
 const page=rows=>({...liveRecent(rows.at(-1).version,rows),before:rows[0].key,hasMore:true,
  range:{start:rows[0].key,end:rows.at(-1).key}});
 for(let i=0;i<=62;i++)sync.mergeRecent(page(all.slice(i,i+20)));
 sync.read=async(_mode,{start})=>{
  requests.push(start);
  return {rows:[],index:[],reset:true,deleted:[start]};
 };
 for(const end of [81,80]){
  const changed=page(all.slice(end-20,end));
  assert.equal(sync.mergeRecent(changed),false);
  sync.refreshHistory(0,new Set(),true);await new Promise(setImmediate);
  assert.equal(requests.at(-1),'r'+end);
  assert.equal(sync.mergeRecent(changed),true);
  assert.equal(sync.rows.at(-1).key,'r'+(end-1));
 }
 sync.dispose();
});

test('a byte-limited history reply also reconciles the later rows on the same refresh',async()=>{
 const {ChatTimelineSync}=syncProjection(),requests=[];
 const sync=new ChatTimelineSync({target:{},host:{abort:new AbortController(),active:()=>true,following:true,renderSync(){}}});
 const all=Array.from({length:50},(_,i)=>({key:'r'+i,turnId:'t'+i,version:'v'+i,text:'reply '+i,role:'assistant'}));
 const page=rows=>({...liveRecent(rows.at(-1).version,rows),before:rows[0].key,hasMore:true,
  range:{start:rows[0].key,end:rows.at(-1).key}});
 for(let i=0;i<=30;i++)sync.mergeRecent(page(all.slice(i,i+20)));
 all[27]={...all[27],version:'corrected',text:'corrected answer'};
 sync.read=async(_mode,{start,end})=>{
  requests.push([start,end]);
  const left=+start.slice(1),right=+end.slice(1)+1;
  const result=page(all.slice(left,Math.min(left+9,right)));
  result.range.complete=result.range.end===end;
  return result;
 };
 await sync.reconcile({controller:new AbortController(),observed:new Map()});
 assert.equal(sync.rows[27].text,'corrected answer');
 assert.deepEqual(Array.from(sync.rows,r=>r.key),all.map(r=>r.key));
 assert.ok(requests.length<=12);
 sync.dispose();
});

test('the only repeated keys in large history requests are the common page boundaries',async()=>{
 const {ChatTimelineSync}=syncProjection(),seen=new Set(),boundaries=[];
 let last;
 const sync=new ChatTimelineSync({target:{},host:{abort:new AbortController(),active:()=>true,following:true,renderSync(){}}});
 const all=Array.from({length:200},(_,i)=>({key:'r'+i,turnId:'t'+i,version:'v'+i,text:'reply '+i,role:'assistant'}));
 const page=rows=>({...liveRecent(rows.at(-1).version,rows),before:rows[0].key,hasMore:true,
  range:{start:rows[0].key,end:rows.at(-1).key}});
 for(let i=0;i<=180;i++)sync.mergeRecent(page(all.slice(i,i+20)));
 sync.read=async(_mode,{start,end})=>{
  const rows=all.slice(+start.slice(1),+end.slice(1)+1);
  assert.ok(rows.length<=80);
  if(last)assert.equal(start,last);
  for(const row of rows){
   assert.equal(seen.has(row.key),row.key===last,row.key);
   if(row.key===last)boundaries.push(row.key);
   seen.add(row.key);
  }
  last=end;
  return page(rows);
 };
 await sync.reconcile({controller:new AbortController(),observed:new Map()});
 assert.deepEqual([...seen],all.slice(0,199).map(r=>r.key));
 assert.deepEqual(boundaries,['r79','r158']);
 sync.dispose();
});

test('one refresh finds new rows between large pages and the next can remove them',async()=>{
 const {ChatTimelineSync}=syncProjection();
 const sync=new ChatTimelineSync({target:{},host:{abort:new AbortController(),active:()=>true,following:true,renderSync(){}}});
 const row=key=>({key,turnId:key,version:'v'+key,text:key,role:'assistant'});
 const all=Array.from({length:202},(_,i)=>row('r'+i));
 const page=rows=>({...liveRecent(rows.at(-1).version,rows),before:rows[0].key,hasMore:true,
  range:{start:rows[0].key,end:rows.at(-1).key,complete:true}});
 for(let i=0;i<=182;i++)sync.mergeRecent(page(all.slice(i,i+20)));
 let source=all.flatMap((r,i)=>i===80||i===159||i===160?[row('insert'+i),r]:[r]);
 sync.read=async(_mode,{start,end},_source,_signal,_store,_progress,verify)=>{
  const left=source.findIndex(r=>r.key===start),right=source.findIndex(r=>r.key===end);
  const deleted=Array.from(verify||[],r=>r.key).filter(key=>!source.some(r=>r.key===key));
  if(left<0||right<0)return {reset:true,deleted,rows:[],index:[]};
  return {...page(source.slice(left,right+1)),deleted};
 };
 const refresh=()=>sync.reconcile({controller:new AbortController(),observed:new Map()});
 await refresh();
 assert.deepEqual(Array.from(sync.rows,r=>r.key),source.map(r=>r.key));
 source=all;
 await refresh();
 assert.deepEqual(Array.from(sync.rows,r=>r.key),source.map(r=>r.key));
 sync.dispose();
});

for(const delayAt of [1,2])test('a moving interval retains and rechecks in-flight backfill, page '+delayAt,async()=>{
 const {ChatTimelineSync}=syncProjection();
 const sync=new ChatTimelineSync({target:{},host:{abort:new AbortController(),active:()=>true,following:true,renderSync(){}}});
 const page=keys=>({...liveRecent(keys,Array.from(keys,key=>({key,version:key,turnId:key,text:key,role:'assistant'}))),
  range:{start:keys[0],end:keys.at(-1),complete:true}});
 sync.mergeRecent(page('abc'));
 sync.mergeRecent(page('cde'));
 let source='abxcdefg',finish;
 const calls=[];
 sync.read=async(_mode,{start,end},_source,_signal,_store,_progress,verify)=>{
  const keys=source.slice(source.indexOf(start),source.indexOf(end)+1);
  const known=Array.from(verify,r=>r.key);
  calls.push({start,end,known});
  assert.ok(calls.length<15);
  const result=page(keys.slice(0,2));
  if(keys.length>2)result.range.complete=false;
  else result.deleted=known.filter(key=>!source.includes(key));
  if(calls.length===delayAt)await new Promise(resolve=>{finish=resolve;});
  return result;
 };
 sync.refreshHistory();await new Promise(setImmediate);
 sync.mergeRecent(page('efg'));
 sync.refreshHistory();
 finish();await new Promise(setImmediate);
 assert.deepEqual(Array.from(sync.rows,r=>r.key),[...source]);
 assert.equal(sync.historyRead,null);
 source='abcdefg';
 sync.refreshHistory();await new Promise(setImmediate);
 assert.ok(calls.some(c=>c.known.includes('x')));
 assert.deepEqual(Array.from(sync.rows,r=>r.key),[...source]);
 sync.dispose();
});

test('consecutive older reads include the boundary with the next page when checking insertions',async t=>{
 const {ChatTimelineSync}=syncProjection();
 const sync=new ChatTimelineSync({target:{},host:{abort:new AbortController(),active:()=>true,following:true,renderSync(){}}});
 t.after(()=>sync.dispose());
 const page=keys=>({...liveRecent(keys,Array.from(keys,key=>({key,version:key,turnId:key,text:key,role:'assistant'}))),
  hasMore:keys[0]!=='a',before:keys[0],range:{start:keys[0],end:keys.at(-1),complete:true}});
 sync.mergeRecent(page('ghi'));
 const source='abcxdefyghi';
 sync.read=async(mode,{start,end,before})=>{
  if(mode==='older')return page(before==='g'?'def':'abc');
  assert.equal(mode,'range');
  return page(source.slice(source.indexOf(start),source.indexOf(end)+1));
 };
 await sync.readOlder('g',3);
 await sync.readOlder('d',3);
 assert.deepEqual(Array.from(sync.rows,r=>r.key),[...'abcdefghi']);
 await sync.reconcile({controller:new AbortController(),observed:new Map()});
 assert.deepEqual(Array.from(sync.rows,r=>r.key),[...source]);
});

for(const succeeds of [true,false])test('a changed source is reconciled after a pending older page '+succeeds,async t=>{
 const {ChatTimelineSync}=syncProjection(),calls=[];
 const sync=new ChatTimelineSync({target:{},host:{abort:new AbortController(),active:()=>true,following:true,renderSync(){}}});
 t.after(()=>sync.dispose());
 const page=(keys,version=keys)=>({...liveRecent(version,Array.from(keys,key=>({key,version:key,turnId:key,text:key,role:'assistant'}))),
  range:{start:keys[0],end:keys.at(-1),complete:true}});
 const source='abcdexfgh';
 let finish;
 sync.read=async(mode,{start,end})=>{
  if(mode==='older')return new Promise((resolve,reject)=>{finish=()=>succeeds?resolve(page('abc')):reject(Object.assign(Error('gone'),{status:404}));});
  calls.push([start,end]);
  return page(source.slice(source.indexOf(start),source.indexOf(end)+1));
 };
 sync.mergeRecent(page('def'));
 sync.mergeRecent(page('fgh'));
 const older=sync.readOlder('d',3);
 sync.mergeRecent(page('fgh','updated'));
 for(let i=0;i<5;i++)sync.refreshHistory();
 assert.equal(calls.length,0);
 finish();
 if(succeeds)await older;
 else await assert.rejects(older,/gone/);
 await new Promise(setImmediate);
 assert.deepEqual(Array.from(sync.rows,r=>r.key),[...(succeeds?source:source.slice(3))]);
 assert.deepEqual(calls,[[succeeds?'a':'d','f']]);
 assert.equal(sync.historyRead,null);
});

for(const versionChanged of [true,false])test('a refresh in flight rechecks the same window only after a source change '+versionChanged,async t=>{
 const {ChatTimelineSync}=syncProjection();
 const sync=new ChatTimelineSync({target:{},host:{abort:new AbortController(),active:()=>true,following:true,renderSync(){}}});
 t.after(()=>sync.dispose());
 const page=(keys,version=keys)=>({...liveRecent(version,Array.from(keys,key=>({key,version:key,turnId:key,text:key,role:'assistant'}))),
  range:{start:keys[0],end:keys.at(-1),complete:true}});
 sync.mergeRecent(page('abc'));
 sync.mergeRecent(page('cde'));
 let calls=0,finish;
 sync.read=async()=>{
  if(++calls===1)return new Promise(resolve=>{finish=()=>resolve(page('abc'));});
  return page('abxc');
 };
 sync.refreshHistory();await new Promise(setImmediate);
 sync.mergeRecent(page('cde',versionChanged?'source2':'cde'));
 for(let i=0;i<6;i++)sync.refreshHistory();
 finish();await new Promise(setImmediate);
 assert.deepEqual(Array.from(sync.rows,r=>r.key),[...(versionChanged?'abxcde':'abcde')]);
 assert.equal(calls,versionChanged?2:1);
 assert.equal(sync.historyRead,null);
});

for(const reset of [true,false])test('a range rechecks surviving rows after an inconclusive end, reset '+reset,async t=>{
 t.mock.timers.enable({apis:['setTimeout']});
 const {ChatTimelineSync}=syncProjection(),calls=[];
 const sync=new ChatTimelineSync({target:{},host:{abort:new AbortController(),active:()=>true,following:true,renderSync(){}}});
 t.after(()=>sync.dispose());
 const page=keys=>({...liveRecent(keys,Array.from(keys,key=>({key,turnId:key,text:key,version:key,role:'assistant'}))),
  range:{start:keys[0],end:keys.at(-1),complete:true}});
 sync.mergeRecent(page('abc'));
 sync.mergeRecent(page('cde'));
 sync.read=async(_mode,{start,end})=>{
  calls.push([start,end]);
  if(calls.length===1)return reset?{reset:true,deleted:['a'],rows:[],index:[]}:
   {...page('ac'),range:{start:'a',end:'c',complete:false}};
  return reset?page('bxc'):{...page('ac'),deleted:['b']};
 };
 sync.refreshHistory();await new Promise(setImmediate);
 t.mock.timers.tick(1000);await new Promise(setImmediate);
 assert.deepEqual(calls,[['a','c'],[reset?'b':'a','c']]);
 assert.deepEqual(Array.from(sync.rows,r=>r.key),[...(reset?'bxcde':'acde')]);
 assert.equal(sync.rangeRetry,null);
});

test('a repeated rollback cannot discard the pending tail check',async()=>{
 const {ChatTimelineSync}=syncProjection();
 const sync=new ChatTimelineSync({target:{},host:{abort:new AbortController(),active:()=>true,following:true,renderSync(){}}});
 const page=keys=>({...liveRecent(keys,Array.from(keys,key=>({key,version:key,turnId:key,text:key,role:'assistant'}))),
  range:{start:keys[0],end:keys.at(-1),complete:true}});
 sync.mergeRecent(page('abc'));
 let finish,calls=0;
 sync.read=async()=>{calls++;await new Promise(resolve=>{finish=resolve;});return {index:[],rows:[],reset:true,deleted:['c']};};
 assert.equal(sync.mergeRecent(page('ab')),false);
 sync.refreshHistory(0,new Set(),true);
 assert.equal(sync.mergeRecent(page('ab')),false);
 sync.refreshHistory(0,new Set(),true);
 finish();await new Promise(setImmediate);
 assert.equal(calls,1);
 // A deletion proof wakes the watch. It applies the next recent snapshot
 // rather than removing the visible tail before its replacement is ready.
 assert.equal(sync.removedTail?.key,'c');
 assert.equal(sync.needsRefresh,true);
 assert.equal(sync.mergeRecent(page('ab')),true);
 assert.deepEqual(Array.from(sync.rows,r=>r.key),['a','b']);
 sync.dispose();
});

test('replacing a temporary process does not query its retired cursor or lose earlier messages',async()=>{
 const {ChatTimelineSync,window}=syncProjection(),requests=[];
 const sync=new ChatTimelineSync({target:{},host:{abort:new AbortController(),active:()=>true,following:true,renderSync(){}}});
 const row=key=>({key,version:'v'+key,role:'assistant',turnId:'t',text:key});
 const process=key=>({...row(key),kind:'processPage',role:'activity',processCursor:key});
 const page=(rows,deleted=[])=>({...liveRecent(rows.at(-1).version,rows),deleted,
  range:{start:rows[0].key,end:rows.at(-1).key}});
 window.BridgeChatSync.read=async(_target,mode,{start,end},...args)=>{
  assert.equal(mode,'range');
  requests.push({start,end,known:Array.from(args.at(-1)||[],item=>item.key)});
  return page([row('old'),row('common')]);
 };
 sync.mergeRecent(page([row('old'),row('common'),process('retired')]));
 sync.mergeRecent(page([row('common'),process('current')],['retired']));
 sync.refreshHistory();await new Promise(setImmediate);
 assert.deepEqual(requests,[{start:'old',end:'common',known:['old','common']}]);
 assert.deepEqual(Array.from(sync.rows,r=>r.key),['old','common','current']);
 sync.mergeRecent(page([row('common'),process('final')],['current']));
 sync.refreshHistory();await new Promise(setImmediate);
 assert.equal(requests.length,2);
 assert.deepEqual(requests[1],requests[0]);
 sync.dispose();
});

test('a later deletion removes the end of a retained interval before the next history read',async()=>{
 const {ChatTimelineSync}=syncProjection(),requests=[];
 const sync=new ChatTimelineSync({target:{},host:{abort:new AbortController(),active:()=>true,following:true,renderSync(){}}});
 const recent=(keys,deleted=[])=>({...liveRecent(keys,Array.from(keys,key=>({key,turnId:key,role:'assistant',text:key}))),
  range:{start:keys[0],end:keys.at(-1)},deleted});
 sync.mergeRecent(recent('abc'));
 sync.mergeRecent(recent('bcd'));
 sync.mergeRecent(recent('bde',['c']));
 sync.read=async(mode,{start,end})=>{requests.push([start,end]);return {rows:[]};};
 sync.refreshHistory();await new Promise(setImmediate);
 assert.deepEqual(requests,[['a','b']]);
 assert.deepEqual(Array.from(sync.rows,row=>row.key),[...'abde']);
 sync.dispose();
});

test('editing the end of a merged interval keeps unrelated earlier answers refreshable',async()=>{
 const {ChatTimelineSync}=syncProjection(),requests=[];
 const sync=new ChatTimelineSync({target:{},host:{abort:new AbortController(),active:()=>true,following:true,renderSync(){}}});
 const row=(key,turnId=key,role='assistant')=>({key,turnId,role,version:key,text:key,
  kind:role==='user'?'userMessage':'agentMessage',originalQuestion:role==='user',phase:role==='assistant'?'final_answer':undefined});
 const base=Array.from('abcdefghijklmnopqrst',key=>row(key)),question=row('u','old','user'),answer=row('v','old');
 const page=(rows,latestUserTurnId)=>({...liveRecent(rows.at(-1).key,rows),before:rows[0].key,hasMore:true,
  range:{start:rows[0].key,end:rows.at(-1).key},meta:{connected:true,latestUserTurnId}});
 sync.mergeRecent(page(base));
 sync.mergeRecent(page([...base.slice(1),question],'old'));
 sync.mergeRecent(page([...base.slice(2),question,answer],'old'));
 sync.refreshAfterEdit(question,'w','new');
 sync.mergeRecent(page([...base.slice(1),row('w','new','user')],'new'));
 sync.read=async(_mode,{start,end})=>{
  requests.push([start,end]);return page([{...base[0],text:'corrected'},...base.slice(1)]);
 };
 await sync.reconcile({controller:new AbortController(),observed:new Map()});
 assert.deepEqual(requests,[['a','t']]);
 assert.equal(sync.rows[0].text,'corrected');
 assert.deepEqual(Array.from(sync.rows,row=>row.key),[...'abcdefghijklmnopqrstw']);
 sync.dispose();
});

test('an incomplete range reset retains its members and recovers when the source returns',async()=>{
 const {ChatTimelineSync}=syncProjection();
 const sync=new ChatTimelineSync({target:{},host:{abort:new AbortController(),active:()=>true,following:true,renderSync(){}}});
 const page=keys=>({...liveRecent(keys,Array.from(keys,key=>({key,version:key,turnId:key,text:key,role:'assistant'}))),
  range:{start:keys[0],end:keys.at(-1)}});
 sync.mergeRecent(page('abc'));
 sync.mergeRecent(page('cde'));
 sync.read=async()=>({reset:true,deleted:[],rows:[],index:[],meta:{historyComplete:false}});
 await sync.reconcile({controller:new AbortController(),observed:new Map()});
 assert.deepEqual(Array.from(sync.rows,row=>row.key),[...'abcde']);
 sync.read=async()=>page('axbc');
 await sync.reconcile({controller:new AbortController(),observed:new Map()});
 assert.deepEqual(Array.from(sync.rows,row=>row.key),[...'axbcde']);
 sync.dispose();
});

test('an inconclusive tail probe retries separately from ordinary ranges',async t=>{
 t.mock.timers.enable({apis:['setTimeout']});
 const {ChatTimelineSync}=syncProjection(),requests=[];
 const sync=new ChatTimelineSync({target:{},host:{abort:new AbortController(),active:()=>true,following:true,renderSync(){}}});
 const rows=['a','b','c'].map(key=>({key,role:'assistant',turnId:key,text:key}));
 sync.mergeRecent(liveRecent('original',rows));
 sync.keepRange({start:'a',end:'b'});
 const page=liveRecent('moved',rows.slice(0,2));
 assert.equal(sync.mergeRecent(page),false);
 sync.read=async(_mode,{start})=>{
  requests.push(start);return {rows:[],index:[],reset:true,deleted:requests.length===1?[]:['c']};
 };
 sync.refreshHistory(0,new Set(),true);await new Promise(setImmediate);
 assert.deepEqual(requests,['c']);
 assert.equal(sync.rows.at(-1).key,'c');
 t.mock.timers.tick(1000);await new Promise(setImmediate);
 assert.deepEqual(requests,['c','c']);
 assert.equal(sync.mergeRecent(page),true);
 assert.deepEqual(Array.from(sync.rows,row=>row.key),['a','b']);
 sync.dispose();
});

test('opening an older page preserves a scheduled range retry through a new boundary',async t=>{
 t.mock.timers.enable({apis:['setTimeout']});
 const {ChatTimelineSync}=syncProjection(),calls=[];
 const sync=new ChatTimelineSync({target:{},host:{abort:new AbortController(),active:()=>true,following:true,renderSync(){}}});
 t.after(()=>sync.dispose());
 const page=keys=>({...liveRecent(keys,Array.from(keys,key=>({key,version:key,turnId:key,text:key,role:'assistant'}))),
  range:{start:keys[0],end:keys.at(-1),complete:true}});
 sync.mergeRecent(page('def'));
 sync.mergeRecent(page('fgh'));
 sync.read=async(mode,{start,end})=>{
  calls.push(mode);
  if(calls.length===1)throw Object.assign(Error('Busy'),{status:503});
  if(mode==='older')return page('abc');
  const source='abcdexfgh';
  return page(source.slice(source.indexOf(start),source.indexOf(end)+1));
 };
 sync.refreshHistory();await new Promise(setImmediate);
 await sync.readOlder('d',3);
 t.mock.timers.tick(1100);await new Promise(setImmediate);
 assert.deepEqual(calls,['range','older','range']);
 assert.deepEqual(Array.from(sync.rows,r=>r.key),[...'abcdexfgh']);
});

for(const status of [409,403])test('a queued new version survives the previous retry limit only on transient errors '+status,async t=>{
 t.mock.timers.enable({apis:['setTimeout']});
 const {ChatTimelineSync}=syncProjection();
 const sync=new ChatTimelineSync({target:{},host:{abort:new AbortController(),active:()=>true,following:true,renderSync(){}}});
 t.after(()=>sync.dispose());
 const page=(keys,version=keys)=>({...liveRecent(version,Array.from(keys,key=>({key,version:key,turnId:key,text:key,role:'assistant'}))),
  range:{start:keys[0],end:keys.at(-1),complete:true}});
 sync.mergeRecent(page('abc'));
 sync.mergeRecent(page('cde'));
 let calls=0;
 sync.read=async()=>{
  if(++calls<3)throw Object.assign(Error('Busy'),{status:503});
  if(calls===3){
   sync.mergeRecent(page('cde','new'));sync.refreshHistory();
   throw Object.assign(Error('changed'),{status,code:'sync_cursor_changed'});
  }
  return page('axbc');
 };
 sync.refreshHistory();await new Promise(setImmediate);
 for(const time of [1000,2000,3000]){t.mock.timers.tick(time);await new Promise(setImmediate);}
 assert.equal(calls,status===409?4:3);
 assert.deepEqual(Array.from(sync.rows,r=>r.key),[...(status===409?'axbcde':'abcde')]);
});

test('a source change invalidates the completed prefix when a later request fails',async t=>{
 t.mock.timers.enable({apis:['setTimeout']});
 const {ChatTimelineSync}=syncProjection(),requests=[];
 const sync=new ChatTimelineSync({target:{},host:{abort:new AbortController(),active:()=>true,following:true,renderSync(){}}});
 t.after(()=>sync.dispose());
 const page=(keys,version=keys)=>({...liveRecent(version,Array.from(keys,key=>({key,version:key,turnId:key,text:key,role:'assistant'}))),
  range:{start:keys[0],end:keys.at(-1),complete:true}});
 sync.mergeRecent(page('abc'));
 sync.mergeRecent(page('cde'));
 sync.mergeRecent({...page('defg'),deleted:['c']});
 sync.mergeRecent(page('ghi'));
 sync.read=async(_mode,{start,end})=>{
  requests.push(start);
  if(requests.length===2){
   sync.mergeRecent(page('ghi','new'));
   sync.refreshHistory();
   throw Object.assign(Error('Busy'),{status:503});
  }
  const source=requests.length===1?'abdefghi':'axbdefghi';
  return page(source.slice(source.indexOf(start),source.indexOf(end)+1));
 };
 sync.refreshHistory();await new Promise(setImmediate);
 t.mock.timers.tick(1000);await new Promise(setImmediate);
 assert.deepEqual(requests.slice(0,2),['a','d']);
 assert.deepEqual(requests.slice(2).sort(),['a','d']);
 assert.deepEqual(Array.from(sync.rows,r=>r.key),[...'axbdefghi']);
 assert.equal(sync.historyRead,null);
});

test('an interrupted reconciliation retries the unfinished interval without re-reading its successful prefix',async t=>{
 t.mock.timers.enable({apis:['setTimeout']});
 const {ChatTimelineSync}=syncProjection(),requests=[];
 const sync=new ChatTimelineSync({target:{},host:{abort:new AbortController(),active:()=>true,following:true,renderSync(){}}});
 sync.mergeRecent(liveRecent('current',[liveRow('latest')]));
 for(const key of ['first','failed','next'])sync.keepRange({start:key,end:key});
 sync.read=async(_mode,{start})=>{
  requests.push(start);
  if(start==='failed'&&requests.length===2)throw Object.assign(Error('Busy'),{status:503});
  return {rows:[]};
 };
 sync.refreshHistory();await new Promise(setImmediate);
 t.mock.timers.tick(1000);await new Promise(setImmediate);
 assert.deepEqual(requests,['first','failed','failed','next']);
 sync.refreshHistory();await new Promise(setImmediate);
 assert.deepEqual(requests.slice(-3),['first','failed','next']);
 sync.dispose();
});

test('a range reset cannot remove the newer interval registered with the same anchor',async()=>{
 const {ChatTimelineSync}=syncProjection(),abort=new AbortController(),requests=[];
 const sync=new ChatTimelineSync({target:{},host:{abort,active:()=>true,following:true,renderSync(){}}});
 const recent=keys=>{
  const rows=Array.from(keys,key=>({key,text:key,role:'assistant',turnId:key}));
  return {rows,index:rows,before:'old',hasMore:true,range:{start:keys[0],end:keys.at(-1)},meta:{status:'active'}};
 };
 let finish;
 sync.read=async(_mode,params)=>{
  requests.push([params.start,params.end]);
  return params.end==='c'?new Promise(resolve=>{finish=resolve;}):{rows:[]};
 };
 sync.mergeRecent(recent('abc'));
 sync.mergeRecent(recent('bcd'));
 sync.refreshHistory();
 sync.mergeRecent(recent('abd'));
 sync.mergeRecent(recent('def'));
 assert.equal(sync.ranges.get('a').end,'d');
 finish({reset:true,deleted:['c'],rows:[]});
 await new Promise(setImmediate);
 assert.equal(sync.ranges.get('a')?.end,'d');
 assert.deepEqual(requests.filter(([start])=>start==='a'),[['a','c'],['a','d']]);
});

test('a history request cannot hold an unbounded set of later observations',async()=>{
 const {ChatTimelineSync}=syncProjection(),abort=new AbortController();
 const sync=new ChatTimelineSync({target:{},host:{abort,active:()=>true,following:true,renderSync(){}}});
 let signal,finish;
 sync.read=async(_mode,_params,_source,current)=>new Promise(resolve=>{signal=current;finish=resolve;});
 sync.keepRange({start:'older',end:'newer'});
 sync.refreshHistory();
 const rows=Array.from({length:401},(_,i)=>({key:'row-'+i}));
 sync.mergeRecent({index:rows,rows});
 assert.equal(signal.aborted,true);
 assert.equal(sync.historyRead,null);
 finish({rows:[{key:'stale'}]});
 await new Promise(setImmediate);
 assert.equal(sync.rows.some(item=>item.key==='stale'),false);
});
test('a denied process waits for explicit retry across watch ticks and foreground recovery',async()=>{
 for(const status of ['completed','interrupted','failed','inProgress']){
  const {ChatTimelineSync}=syncProjection(),group={turnId:'a',rows:[],open:true,version:'v',cursor:'process'};
  const sync=new ChatTimelineSync({target:{},host:{abort:new AbortController(),active:()=>true,renderSync(){}}});
  sync.processes.set('p',group);sync.turns.set('a',{status});
  let calls=0;
  sync.read=async()=>{
   if(++calls===1)throw Object.assign(Error('denied'),{status:403});
   return {rows:[{key:'visible'}]};
  };
  for(let i=0;i<4;i++){
   if(i===2)sync.resume();
   sync.refreshRunning();await new Promise(setImmediate);
  }
  assert.equal(calls,1,status);
  sync.processAction('p','later');await new Promise(setImmediate);
  assert.equal(calls,2);assert.equal(group.rows[0].key,'visible');
  sync.dispose();
 }
});

test('a denied current cursor survives a newer version arriving during its first read',async t=>{
 for(const status of [401,403]){
  const f=scrollingProcess();t.after(()=>f.sync.dispose());
  let deny,calls=0;
  f.sync.read=async()=>{
   if(++calls===1)return new Promise((_,reject)=>{deny=reject;});
   return {rows:[{key:'retried'}]};
  };
  await f.publish();await f.publish(1);
  deny(Object.assign(Error('denied'),{status}));await new Promise(setImmediate);
  assert.equal(calls,1);
  assert.equal(f.pager().pageError,true);
  f.sync.processAction('group','later');await new Promise(setImmediate);
  assert.equal(calls,2);assert.equal(f.group().rows[0].key,'retried');
 }
});

test('a simultaneous cursor reset never hides an access denial for the same process',async t=>{
 for(const denied of ['recent','earlier']){
  const f=scrollingProcess();t.after(()=>f.sync.dispose());
  await f.publish();
  let rejectLatest;
  f.sync.read=()=>new Promise((_,reject)=>{rejectLatest=reject;});
  await f.publish(1);
  for(const direction of [denied==='earlier'?'recent':'earlier',denied]){
   const reject=direction==='earlier'?f.pending[0].reject:rejectLatest;
   reject(Object.assign(Error('error'),direction===denied?{status:403}:{code:'sync_cursor_changed'}));
   await new Promise(setImmediate);
  }
  await f.publish(1);
  assert.equal(f.pager().pageError,true);
  assert.equal(f.pager().pageVisible,true);
  const retained=Array.from(f.group().rows,row=>row.key);
  f.sync.read=async()=>({rows:[{key:'retried',order:241}]});
  f.sync.processAction('group','later');await new Promise(setImmediate);
  assert.deepEqual(Array.from(f.group().rows,row=>row.key),[...retained,'retried']);
  assert.equal(f.pager().pageError,false);
 }
});

test('a cyclic process cursor stops automatic filling without losing visible work',async()=>{
 const {ChatTimelineSync}=syncProjection();
 const sync=new ChatTimelineSync({target:{},host:{abort:new AbortController(),active:()=>true,renderSync(){}}});
 const group={turnId:'a',rows:[],open:true,version:'v',cursor:'process'};
 sync.processes.set('p',group);
 sync.turns.set('a',{status:'completed'});
 let calls=0;
 sync.read=async()=>({rows:[{key:'visible'}],next:['a','b','a',null][calls++]});
 await sync.fillProcess('p');
 assert.equal(calls,3);
 assert.equal(group.error,'later');
 assert.equal(group.rows.length,1);
 sync.dispose();
});

test('opening a process after its first slow read still offers a retry',async t=>{
 t.mock.timers.enable({apis:['setTimeout']});
 const {ChatTimelineSync}=syncProjection(),frames=[];
 const sync=new ChatTimelineSync({target:{},host:{abort:new AbortController(),active:()=>true,renderSync:f=>frames.push(f)}});
 const group={turnId:'a',rows:[],open:false,version:'v',cursor:'process'};
 sync.rows=[{key:'p',turnId:'a',kind:'processPage'}];
 sync.processes.set('p',group);
 sync.turns.set('a',{status:'interrupted'});
 let finish;
 sync.read=()=>new Promise(resolve=>{finish=resolve;});
 sync.refreshRunning();t.mock.timers.tick(4100);
 sync.disclosure('a',true);
 await new Promise(setImmediate);
 assert.ok(frames.at(-1)?.rows.some(row=>row.pageSlow&&row.pageVisible));
 finish({rows:[]});await new Promise(setImmediate);
 assert.ok(!frames.at(-1).rows.some(row=>row.pageVisible));
 sync.dispose();
});

test('a completed process uses the full first page without a second round trip',async()=>{
 const {ChatTimelineSync}=syncProjection(),calls=[];
 const sync=new ChatTimelineSync({target:{},host:{abort:new AbortController(),active:()=>true,renderSync(){}}});
 const group={turnId:'a',rows:[],open:true,version:'v',cursor:'process'};
 sync.processes.set('p',group);
 sync.turns.set('a',{status:'completed'});
 sync.read=async(_mode,query)=>{
  calls.push(query);
  const offset=Number(query.after||0),end=Math.min(offset+(query.limit||20),83);
  return {rows:Array.from({length:end-offset},(_,i)=>({key:String(i+offset+1)})),next:end<83?String(end):null};
 };
 await sync.fillProcess('p');
 assert.equal(group.rows.length,83);
 assert.equal(calls.length,1);
 sync.dispose();
});

test('a visible running process drains its older pages without waiting for a disclosure click',async()=>{
 const {ChatTimelineSync}=syncProjection(),calls=[];
 const group={cursor:'process',version:'v1',rows:[],turnId:'turn'};
 const sync=Object.assign(Object.create(ChatTimelineSync.prototype),{abort:new AbortController(),target:{},host:{},files:new Map(),turns:new Map([['turn',{status:'inProgress'}]]),processes:new Map([['process',group]]),active:()=>true,paint(){},
  read:async(_mode,query)=>{calls.push(query);return query.after==='latest'?{rows:[{key:'recent',order:2}],previous:'recent',next:null}:{rows:[{key:'earlier',order:1}],previous:null,next:'recent'};}});
 sync.refreshRunning();await new Promise(setImmediate);
 assert.equal(group.open,true);assert.equal(calls.length,2);assert.deepEqual(Array.from(group.rows,row=>row.key),['earlier','recent']);assert.equal(group.previous,null);
});

test('the newest running process paints before an obsolete older page finishes',async()=>{
 const {ChatTimelineSync}=syncProjection(),calls=[];
 const group={cursor:'process',version:'v1',rows:[],turnId:'turn'};
 let earlierSignal,finishEarlier;
 const earlier=new Promise(resolve=>finishEarlier=resolve);
 const sync=Object.assign(Object.create(ChatTimelineSync.prototype),{target:{},host:{},files:new Map(),
  turns:new Map([['turn',{status:'inProgress'}]]),processes:new Map([['process',group]]),active:()=>true,paint(){},
  read:async(_mode,query,_source,signal)=>{
   calls.push(query);
   if(query.before==='older-v1'){earlierSignal=signal;return earlier;}
   if(query.before==='older-v2')return {rows:[{key:'earlier',order:0}],previous:null,next:'first'};
   if(group.version==='v1')return {rows:[{key:'first',order:1}],previous:'older-v1',next:null};
   return {rows:[{key:'first',order:1},{key:'latest',order:2}],previous:'older-v2',next:null};
  }});
 sync.refreshRunning();await new Promise(setImmediate);
 assert.equal(calls[1].before,'older-v1');
 group.version='v2';sync.refreshRunning();await new Promise(setImmediate);
 assert.deepEqual(Array.from(group.rows,row=>row.key),['first','latest']);
 assert.equal(earlierSignal.aborted,true);
 finishEarlier({rows:[{key:'obsolete',order:0}],previous:null,next:'first'});
 await new Promise(setImmediate);
 assert.equal(calls[3].before,'older-v2');
 assert.deepEqual(Array.from(group.rows,row=>row.key),['earlier','first','latest']);
});

// 20개씩 이동하는 최신 창과 지연된 이전 페이지를 서로 다른 순서로 완료한다.
function scrollingProcess(){
 const {ChatTimelineSync}=syncProjection(),reads=[],frames=[];
 const sync=new ChatTimelineSync({target:{},host:{abort:new AbortController(),active:()=>true,following:true,
  renderSync:page=>frames.push(page.rows)}});
 const row=i=>({key:'k'+i,turnId:'run',order:i,role:'activity',version:'r'+i});
 const pending=[];
 let count=240,revision=0,edit='';
 function page(start,stop){
  const rows=Array.from({length:stop-start},(_,i)=>row(start+i));
  const processPrefixes=Object.fromEntries([...rows,row(stop)].map(r=>[r.key,edit+r.key]));
  return {rows,processPrefixes,previous:start?'k'+start:null,next:stop<count?'k'+(stop-1):null};
 }
 sync.read=async(mode,query,source,signal,canStore)=>{
  assert.equal(mode,'process');reads.push(query);
  if(query.after==='latest')return page(count-20,count);
  const stop=Number(query.before.slice(1));
  const value=page(Math.max(0,stop-100),stop);
  return new Promise((resolve,reject)=>pending.push({signal,canStore,resolve:()=>resolve(value),reject}));
 };
 async function publish(delta=0,change=''){
  count+=delta;edit=change;
  const marker={key:'group',turnId:'run',role:'activity',kind:'processPage',processCursor:'group',version:'v'+(++revision)};
  sync.mergeRecent({sourceVersion:marker.version,index:[marker],rows:[marker],
   turns:[{id:'run',status:'inProgress',processes:[marker]}]});
  await new Promise(setImmediate);
 }
 return {sync,publish,reads,pending,group:()=>sync.processes.get('group'),
  pager:()=>frames.at(-1).find(row=>row.pageDirection==='later')};
}

test('completion switches a live process tail to forward pages without rotating the visible work',async t=>{
 for(const state of ['finished','failed','retry'])await t.test(state,async t=>{
  const f=scrollingProcess();t.after(()=>f.sync.dispose());
  await f.publish();
  const frames=[],render=f.sync.host.renderSync;
  f.sync.host.renderSync=page=>{
   render(page);
   frames.push(Array.from(page.rows,r=>r.key).filter(key=>/^k\d+$/.test(key)).map(key=>Number(key.slice(1))));
  };
  let failed=false;
  f.sync.read=async(mode,query)=>{
   assert.equal(mode,'process');
   const start=query.after?Number(query.after.slice(1))+1:0,stop=Math.min(241,start+query.limit);
   if(state==='retry'&&start===100&&!failed){failed=true;throw Error('offline');}
   const rows=Array.from({length:stop-start},(_,i)=>({key:'k'+(start+i),turnId:'run',role:'activity',order:start+i}));
   return {rows,previous:null,next:stop<241?rows.at(-1).key:null};
  };
  const marker={key:'group',turnId:'run',role:'activity',kind:'processPage',processCursor:'group',version:'v2'};
  f.sync.mergeRecent({...liveRecent('done',[marker]),turns:[{id:'run',status:'completed',processes:[marker]}]});
  if(state==='failed')f.pending[0].reject(Error('old backfill interrupted'));
  else f.pending[0].resolve();
  await new Promise(setImmediate);
  if(state==='retry'){
   assert.equal(f.group().error,'later');
   f.sync.processAction('group','later');
   await new Promise(setImmediate);
  }
  assert.equal(f.group().error,null);
  assert.equal(f.group().loadedVersion,'v2');
  assert.deepEqual(Array.from(f.group().rows,r=>r.key),Array.from({length:241},(_,i)=>'k'+i));
  assert.ok(frames.length>1&&frames.every(rows=>rows.length&&rows.every((n,i)=>!i||n>rows[i-1])));
  assert.equal(f.pager().pageLoading,false);
 });
});

test('a changed process prefix never collapses the displayed work while replacement pages recover',async t=>{
 t.mock.timers.enable({apis:['setTimeout']});
 for(const [delta,edit] of [[1,'edit'],[30,'']]){
  const f=scrollingProcess();t.after(()=>f.sync.dispose());
  const step=async()=>{f.pending.shift().resolve();await new Promise(setImmediate);};
  await f.publish();
  while(f.pending.length)await step();
  const loaded=f.reads.length;
  const frames=[],render=f.sync.host.renderSync;
  f.sync.host.renderSync=page=>{
   render(page);
   frames.push(Array.from(page.rows,r=>r.key).filter(k=>/^k\d+$/.test(k)));
  };
  await f.publish(delta,edit);
  assert.equal(f.pending.length,1);
  f.pending.shift().reject(Object.assign(Error('timeout'),{code:'sync_read_timeout'}));
  await new Promise(setImmediate);
  t.mock.timers.tick(801);await new Promise(setImmediate);
  while(f.pending.length)await step();
  assert.ok(frames.length>1);
  assert.ok(frames.every(rows=>rows.length>=240&&new Set(rows).size===rows.length),frames.map(r=>r.length).join(','));
  assert.deepEqual(frames.at(-1),Array.from({length:240+delta},(_,i)=>'k'+i));
  const requests=f.reads.length;
  assert.equal(requests-loaded,edit?5:3,'an unchanged prefix only needs the missing gap, including one timeout retry');
  for(let i=0;i<5;i++)f.sync.refreshRunning();
  assert.equal(f.reads.length,requests);
  assert.equal(f.pager().pageVisible,false);
 }
});

test('successive disjoint windows preserve every confirmed command until the missing pages arrive',async t=>{
 const f=scrollingProcess();t.after(()=>f.sync.dispose());
 await f.publish();
 const flush=async()=>{while(f.pending.length){f.pending.shift().resolve();await new Promise(setImmediate);}};
 await flush();
 const keys=()=>Array.from(f.sync.project(),r=>r.key).filter(k=>/^k\d+$/.test(k));
 await f.publish(30);
 const kept=keys();assert.ok(kept.includes('k259'));
 await f.publish(30);
 assert.deepEqual(keys().slice(0,kept.length),kept);
 assert.equal(keys().at(-1),'k299');
 await flush();
 assert.deepEqual(keys(),Array.from({length:300},(_,i)=>'k'+i));
});

test('a failed gap read cannot hide a later live command or paint one twice',async t=>{
 const f=scrollingProcess();t.after(()=>f.sync.dispose());
 await f.publish();
 while(f.pending.length){f.pending.shift().resolve();await new Promise(setImmediate);}
 await f.publish(30);
 f.pending.shift().reject(Object.assign(Error('failed'),{status:500}));await new Promise(setImmediate);
 await f.publish(1);await f.publish(1);
 const keys=Array.from(f.sync.project(),r=>r.key).filter(k=>/^k\d+$/.test(k));
 assert.equal(keys[0],'k0');
 assert.equal(keys.at(-1),'k271');
 assert.equal(new Set(keys).size,keys.length);
});

test('a provisional latest response never collapses the previous window on a second update',async t=>{
 const f=scrollingProcess();t.after(()=>f.sync.dispose());
 await f.publish();
 while(f.pending.length){f.pending.shift().resolve();await new Promise(setImmediate);}
 let resolve;
 const original=f.sync.read,frames=[],render=f.sync.host.renderSync;
 f.sync.host.renderSync=page=>{render(page);frames.push(Array.from(page.rows,r=>r.key).filter(k=>/^k\d+$/.test(k)));};
 f.sync.read=async(...args)=>{
  f.sync.read=original;
  const page=await original(...args);
  await new Promise(done=>{resolve=done;});return page;
 };
 await f.publish(1);await f.publish(30);resolve();await new Promise(setImmediate);
 while(f.pending.length){f.pending.shift().resolve();await new Promise(setImmediate);}
 assert.ok(frames.every(keys=>keys.length>=240&&keys.length===new Set(keys).size),frames.map(keys=>keys.length).join(','));
 assert.equal(frames.at(-1).length,271);
});

test('slow backfill advances during repeated live updates, including a sliding latest window',async t=>{
 const f=scrollingProcess();t.after(()=>f.sync.dispose());
 await f.publish();
 for(let i=0;i<3;i++){
  for(let j=0;j<12;j++)await f.publish(j%2);
  assert.equal(f.pending.length,i+1);
  assert.equal(f.pending[i].signal.aborted,false);
  assert.equal(f.pending[i].canStore(),false);
  assert.equal(f.group().rows.at(-1).key,'k'+(245+6*i));
  f.pending[i].resolve();await new Promise(setImmediate);
 }
 await f.publish(1);
 assert.deepEqual(Array.from(f.group().rows,r=>r.key),Array.from({length:259},(_,i)=>'k'+i));
 assert.equal(f.pending.length,3);
 assert.equal(f.pager().pageLoading,false);
 assert.equal(f.pager().pageVisible,false);
});

test('editing the prefix invalidates the pending page even when the first visible key is unchanged',async t=>{
 const f=scrollingProcess();t.after(()=>f.sync.dispose());
 await f.publish();await f.publish(0,'edited');
 assert.equal(f.pending[0].signal.aborted,true);
 assert.equal(f.pending.length,2);
 f.pending[0].resolve();await new Promise(setImmediate);
 assert.equal(f.group().rows.length,20);
 f.sync.dispose();
 assert.equal(f.pending[1].signal.aborted,true);
});

test('a shorter verified latest window removes stale tail rows while an earlier read continues',async t=>{
 const f=scrollingProcess();t.after(()=>f.sync.dispose());
 await f.publish();
 f.pending[0].resolve();await new Promise(setImmediate);
 await f.publish(-1);
 assert.equal(f.pending[1].signal.aborted,false);
 assert.deepEqual(Array.from(f.group().rows,r=>r.key),Array.from({length:119},(_,i)=>'k'+(120+i)));
 f.pending[1].resolve();await new Promise(setImmediate);
 assert.equal(f.group().rows[0].key,'k20');
 assert.equal(f.group().rows.at(-1).key,'k238');
});

test('a mismatched earlier page is rejected before writing to the process cache',async t=>{
 const f=scrollingProcess();t.after(()=>f.sync.dispose());
 await f.publish();
 const read=f.pending[0];
 assert.equal(read.canStore({processPrefixes:{k220:'k220'}}),true);
 assert.equal(read.canStore({processPrefixes:{k220:'changed'}}),false);
 f.sync.cancelProcessReads();
 assert.equal(read.signal.aborted,true);
 read.resolve();await new Promise(setImmediate);
 assert.equal(f.pager().pageLoading,false);
 assert.equal(f.group().rows.length,20);
});

test('slow backfill keeps the current page and can be restarted without a late overwrite',async t=>{
 t.mock.timers.enable({apis:['setTimeout']});
 const f=scrollingProcess();t.after(()=>f.sync.dispose());
 await f.publish();
 assert.equal(f.pager().pageLoading,true);
 t.mock.timers.tick(4000);await new Promise(setImmediate);
 assert.equal(f.pager().pageSlow,true);
 assert.equal(f.group().rows.length,20);
 assert.equal(f.pending[0].signal.aborted,false);
 f.sync.processAction('group','later');
 assert.equal(f.pending[0].signal.aborted,true);
 assert.equal(f.pending.length,2);
 assert.equal(f.pager().pageSlow,false);
 assert.equal(f.pager().pageLoading,true);
 f.sync.processAction('group','later');
 assert.equal(f.reads.length,3);
 f.pending[0].resolve();await new Promise(setImmediate);
 assert.equal(f.group().rows.length,20);
 f.pending[1].resolve();await new Promise(setImmediate);
 assert.equal(f.group().rows[0].key,'k120');
 assert.ok(!f.pager().pageSlow);
});

test('an exhausted older retry cannot block recovery of the latest window',async t=>{
 t.mock.timers.enable({apis:['setTimeout']});
 const f=scrollingProcess();t.after(()=>f.sync.dispose());
 await f.publish();
 const read=f.sync.read;
 let slow;
 f.sync.read=(mode,query,source,signal,canStore)=>{
  if(!slow){slow=signal;return new Promise(()=>{});}
  return read(mode,query,source,signal,canStore);
 };
 await f.publish(1);
 for(let i=0;i<2;i++){
  f.pending[i].reject(Object.assign(Error('unavailable'),{status:503}));
  await new Promise(setImmediate);t.mock.timers.tick(800);await new Promise(setImmediate);
 }
 await f.publish(1);
 t.mock.timers.tick(4000);await new Promise(setImmediate);
 assert.equal(slow.aborted,true);
 assert.equal(f.group().rows.at(-1).key,'k241');
 assert.equal(f.pager().pageError,true);
 assert.equal(f.pending.length,2);
 f.sync.processAction('group','later');await new Promise(setImmediate);
 assert.equal(f.reads.at(-1).before,'k220');
 for(let i=2;i<=4;i++){f.pending[i].resolve();await new Promise(setImmediate);}
 assert.equal(f.pager().pageVisible,false);
 assert.deepEqual(Array.from(f.group().rows,r=>r.key),Array.from({length:242},(_,i)=>'k'+i));
});

test('one click recovers simultaneous stalled reads, including a failed older page',async t=>{
 t.mock.timers.enable({apis:['setTimeout']});
 for(const failed of [false,true]){
  const f=scrollingProcess();t.after(()=>f.sync.dispose());
  await f.publish();
  const read=f.sync.read,stalled=Promise.withResolvers();
  let slow;
  f.sync.read=(mode,query,source,signal,canStore)=>{
   if(!slow){slow=signal;return stalled.promise;}
   return read(mode,query,source,signal,canStore);
  };
  await f.publish(1);
  if(failed){f.pending[0].reject(Error('offline'));await new Promise(setImmediate);}
  t.mock.timers.tick(4000);await new Promise(setImmediate);
  assert.ok(f.pager().pageError||f.pager().pageSlow);
  f.sync.processAction('group','later');await new Promise(setImmediate);
  assert.ok(slow.aborted);
  if(!failed)assert.ok(f.pending[0].signal.aborted);
  assert.equal(f.group().rows.at(-1).key,'k240');
  assert.equal(f.pager().pageSlow,false);
  for(let i=1;i<=3;i++){f.pending[i].resolve();await new Promise(setImmediate);}
  stalled.resolve({rows:[{key:'obsolete'}]});f.pending[0].resolve();await new Promise(setImmediate);
  assert.deepEqual(Array.from(f.group().rows,r=>r.key),Array.from({length:241},(_,i)=>'k'+i));
  assert.equal(f.pager().pageVisible,false);
 }
});

test('concurrent process failures retain a denial even if the other read is transient',async t=>{
 t.mock.timers.enable({apis:['setTimeout']});
 for(const denied of ['recent','earlier']){
  const f=scrollingProcess();t.after(()=>f.sync.dispose());
  await f.publish();
  const read=f.sync.read;
  let rejectLatest;
  f.sync.read=(mode,query,...args)=>{
   if(rejectLatest)return read(mode,query,...args);
   return new Promise((_,reject)=>{rejectLatest=reject;});
  };
  await f.publish(1);
  for(const direction of [denied,denied==='earlier'?'recent':'earlier']){
   const reject=direction==='earlier'?f.pending[0].reject:rejectLatest;
   reject(Object.assign(Error('error'),{status:direction===denied?403:503}));
   await new Promise(setImmediate);
  }
  t.mock.timers.tick(1200);await new Promise(setImmediate);
  assert.equal(f.group().error,denied);
  assert.equal(f.reads.length,2);
  assert.equal(f.pager().pageError,true);
 }
});

test('one retry recovers a transient backfill and never repeats a denial or a cancelled read',async t=>{
 t.mock.timers.enable({apis:['setTimeout']});
 for(const [error,retry,close] of [[{status:503},true],[{code:'sync_read_timeout'},true],
  [{status:401},false],[{status:403},false],[{code:'read_cancelled'},false],[{status:502},false,true]]){
  const f=scrollingProcess();
  try{
   await f.publish();
   f.pending[0].reject(Object.assign(Error('failed'),error));await new Promise(setImmediate);
   if(close)f.sync.disclosure('run',false);
   t.mock.timers.tick(1200);await new Promise(setImmediate);
   assert.equal(f.pending.length,retry?2:1,JSON.stringify(error));
   if(!retry)continue;
   assert.equal(f.reads.at(-1).before,'k220');
   if(error.status===503){
    f.pending[1].resolve();await new Promise(setImmediate);
    assert.equal(f.group().rows[0].key,'k120');
    assert.equal(f.pager().pageError,false);
   }else{
    f.pending[1].reject(Object.assign(Error('failed again'),error));await new Promise(setImmediate);
    t.mock.timers.tick(60000);await new Promise(setImmediate);
    assert.equal(f.pending.length,2);
    assert.equal(f.pager().pageError,true);
   }
  }finally{f.sync.dispose();}
 }
});

test('a failed earlier page stays retryable across live updates',async t=>{
 const f=scrollingProcess();t.after(()=>f.sync.dispose());
 await f.publish();await f.publish(1);
 f.pending[0].reject(Object.assign(Error('timeout'),{code:'sync_read_timeout'}));
 await new Promise(setImmediate);await f.publish(1);
 assert.equal(f.pager().pageLoading,false);assert.equal(f.pager().pageError,true);
 assert.equal(f.pending.length,1);
 f.sync.processAction('group','later');await new Promise(setImmediate);
 assert.equal(f.pending.length,2);
 f.pending[1].resolve();await new Promise(setImmediate);
 assert.equal(f.group().rows[0].key,'k120');
 assert.equal(f.pager().pageError,false);
});

test('successive process versions paint progress before the descriptor stops changing',async()=>{
 const {ChatTimelineSync}=syncProjection(),abort=new AbortController(),reads=[];
 const sync=new ChatTimelineSync({target:{},host:{abort,active:()=>true,following:true,renderSync(){}}});
 const marker={key:'process',role:'activity',kind:'processPage',turnId:'run'};
 const recent=version=>({index:[marker],rows:[marker],turns:[{id:'run',status:'inProgress',
  processes:[{key:'process',processCursor:'process',version}]}]});
 sync.read=async(mode,params,_source,_signal,canStore)=>{
  assert.equal(mode,'process');assert.equal(params.after,'latest');
  return new Promise(resolve=>reads.push({resolve,canStore}));
 };
 sync.mergeRecent(recent('v1'));
 const group=sync.processes.get('process');
 group.rows=[{key:'first',text:'last shown',turnId:'run'}];
 for(let revision=0;revision<5;revision++){
  sync.mergeRecent(recent('v'+(revision+2)));
  assert.equal(reads.length,revision+1);
  assert.equal(reads[revision].canStore(),false);
  const rows=[{key:'first',text:'stale',turnId:'run'},...Array.from({length:revision+1},(_,i)=>({key:'step-'+i,turnId:'run'}))];
  reads[revision].resolve({rows,
   deleted:['first'],previous:'obsolete',next:'obsolete'});
  await new Promise(setImmediate);
  assert.deepEqual(Array.from(group.rows,row=>row.key),['first',...Array.from({length:revision+1},(_,i)=>'step-'+i)]);
  assert.equal(group.rows[0].text,'last shown');
  assert.notEqual(group.loadedVersion,group.version);
  assert.equal(group.previous,undefined);assert.equal(group.next,undefined);
 }
 assert.equal(reads[5].canStore(),true);
 reads[5].resolve({rows:[{key:'finished',turnId:'run'}],deleted:['first'],previous:null,next:null});
 await new Promise(setImmediate);
 assert.equal(group.loadedVersion,group.version);
 assert.deepEqual(Array.from(group.rows,row=>row.key),['finished']);
 sync.dispose();
});

test('a continuously revised process retains one interim page and publishes only confirmed files',async()=>{
 const {ChatTimelineSync}=syncProjection(),abort=new AbortController(),renders=[];
 const sync=new ChatTimelineSync({target:{},host:{abort,active:()=>true,following:true,renderSync:page=>renders.push(page)}});
 const group={cursor:'process',version:'v0',turnId:'run',rows:[{key:'confirmed',turnId:'run'}]};
 sync.processes.set('process',group);
 sync.turns.set('run',{status:'inProgress'});
 sync.rows=[{key:'process',role:'activity',kind:'processPage',turnId:'run'}];
 sync.files.set('original',{id:'original'});
 for(let revision=1;revision<=64;revision++){
  sync.read=async()=>{
   group.version='v'+revision;
   return {rows:[{key:'progress-'+revision,turnId:'run'}],files:[{id:'attachment-'+revision}]};
  };
  await sync.readProcess('process','recent','live');
 }
 assert.deepEqual(Array.from(group.rows,row=>row.key),['confirmed','progress-64']);
 assert.deepEqual(Array.from(renders.at(-1).files,file=>file.id),['original']);
 assert.deepEqual(Array.from(sync.files.keys()),['original']);
 sync.read=async()=>({rows:[{key:'final',turnId:'run'}],files:[{id:'confirmed-file'}]});
 await sync.readProcess('process','recent','live');
 assert.deepEqual(Array.from(group.rows,row=>row.key),['confirmed','final']);
 assert.deepEqual(Array.from(renders.at(-1).files,file=>file.id),['original','confirmed-file']);
});

test('closing or disposing a process aborts the request without clearing a new load',async()=>{
 const {ChatTimelineSync}=syncProjection(),abort=new AbortController(),reads=[];
 const sync=new ChatTimelineSync({target:{},host:{abort,active:()=>true,following:true,renderSync(){}}});
 const marker={key:'process',role:'activity',kind:'processPage',turnId:'run'};
 const answer={key:'answer',role:'assistant',phase:'final_answer',turnId:'run'};
 sync.mergeRecent({index:[marker,answer],rows:[marker,answer],turns:[{id:'run',status:'completed',
  processes:[{key:'process',processCursor:'process',version:'v1'}]}]});
 sync.read=async(_mode,_params,_source,signal)=>new Promise(resolve=>reads.push({resolve,signal}));
 const group=sync.processes.get('process');
 sync.disclosure('run',true);
 sync.disclosure('run',false);
 assert.equal(reads[0].signal.aborted,true);
 sync.disclosure('run',true);
 const reopened=group.loading;
 reads[0].resolve({rows:[{key:'obsolete'}]});
 await new Promise(setImmediate);
 assert.equal(group.loading,reopened);assert.equal(group.rows.length,0);
 sync.dispose();
 assert.equal(reads[1].signal.aborted,true);
 reads[1].resolve({rows:[{key:'obsolete'}]});
 await new Promise(setImmediate);
 assert.equal(group.loading,null);assert.equal(group.rows.length,0);
});

test('only a recent process replacement preserves expansion on a finished turn',async t=>{
 for(const [name,open,history] of [
  ['expanded replacement',true,false],['closed replacement',false,false],['historical deletion',true,true],
 ])await t.test(name,async()=>{
  const {ChatTimelineSync}=syncProjection(),abort=new AbortController(),frames=[],reads=[];
  const sync=new ChatTimelineSync({target:{},host:{abort,active:()=>true,following:true,
   renderSync:page=>frames.push(Array.from(page.rows,row=>row.key))}});
  const turnId='completed',oldKey='bounded-process',newKey='full-process';
  const answer={key:'answer',turnId,role:'assistant',phase:'final_answer'};
  const page=(version,key)=>{
   const marker={key,turnId,role:'activity',kind:'processPage',processCursor:key,version};
   return {...liveRecent(version,[marker,answer]),turns:[{id:turnId,status:'completed',processes:[marker]}]};
  };
  sync.mergeRecent(page('bounded',oldKey));
  const old=sync.processes.get(oldKey);
  old.loadedVersion=old.version;
  if(open)sync.disclosure(turnId,true);
  sync.read=async (mode,params)=>{
   assert.equal(mode,'process');reads.push(params.key);
   return {rows:[{key:'recovered-step',turnId,role:'activity'}]};
  };
  const replacement={...page('full',newKey),deleted:[oldKey]};
  if(history){
   sync.mergeRecent(liveRecent('next',[{key:'next',turnId:'next',role:'user'}]));
   sync.accept(replacement,{history:true});
  }else sync.mergeRecent(replacement);
  await new Promise(setImmediate);
  assert.equal(sync.processes.has(oldKey),false);
  const remainsOpen=open&&!history;
  assert.equal(!!sync.processes.get(newKey).open,remainsOpen);
  assert.deepEqual(reads,remainsOpen?[newKey]:[]);
  assert.equal(frames.at(-1).includes('recovered-step'),remainsOpen);
  sync.dispose();
 });
});

test('a range deletion preserves the expansion of an already observed replacement process',async t=>{
 for(const stayOpen of [true,false])await t.test(stayOpen?'keep open':'respect explicit close',async()=>{
  const {ChatTimelineSync}=syncProjection(),abort=new AbortController(),calls=[];
  const sync=new ChatTimelineSync({target:{},host:{abort,active:()=>true,following:true,renderSync(){}}});
  const turnId='turn';
  const input={key:'original',turnId,role:'user'},answer={key:'answer',turnId,role:'assistant',phase:'final_answer'};
  const steering={key:'steering',turnId,role:'user',kind:'steeringUserMessage'};
  const process=key=>({key,turnId,role:'activity',kind:'processPage',processCursor:key,version:key});
  const before=process('before-steering'),after=process('after-steering');
  const page=(version,rows,descriptor)=>({...liveRecent(version,rows),
   range:{start:input.key,end:answer.key},turns:[{id:turnId,status:'completed',processes:[descriptor]}]});
  const original=page('old',[input,before,answer],before);
  const current=page('new',[input,steering,after,answer],after);
  sync.read=async(mode,params)=>{
   calls.push([mode,params.key]);
   if(mode==='range')return {...current,deleted:[before.key]};
   return {rows:[{key:'command',turnId,role:'activity'}],previous:null,next:null};
  };
  sync.mergeRecent(original);
  sync.disclosure(turnId,true);
  await new Promise(setImmediate);
  sync.mergeRecent(current);
  assert.equal(sync.processes.get(after.key).open,false,'the latest snapshot has no deletion evidence');
  if(!stayOpen)sync.disclosure(turnId,false);
  sync.refreshHistory();
  await new Promise(setImmediate);
  assert.equal(sync.processes.has(before.key),false);
  assert.equal(sync.processes.get(after.key).open,stayOpen);
  assert.deepEqual(calls,[['process',before.key],['range',undefined],...(stayOpen?[['process',after.key]]:[])]);
  sync.dispose();
 });
});

test('native range order updates older rows without crossing the current turn',()=>{
 const {mergeChatSyncRows:merge}=syncProjection();
 const row=(key,order)=>({key,order,role:'user'});
 let rows=merge([],[row('old-start',10),row('old-tail',20)]);
 rows=merge(rows,[row('old-tail',20),row('running-input',22),row('running-answer',23)]);
 rows=merge(rows,[row('old-start',4),row('old-backfill',19),row('old-tail',22)],{older:true,range:true});
 assert.deepEqual(Array.from(rows,row=>row.key),['old-start','old-backfill','old-tail','running-input','running-answer']);
 rows=merge(rows,[row('earlier-unseen',0)],{older:true});
 assert.deepEqual(Array.from(rows,row=>row.key),['earlier-unseen','old-start','old-backfill','old-tail','running-input','running-answer']);
});

test('a recent projection missing usage keeps only verified context and honors unsupported',()=>{
 const {carryChatSyncContext:carry}=syncProjection();
 const first={contextUsage:{usedTokens:500,contextWindow:2000},contextUsageStatus:'available',lastPromptContextUsage:{usedTokens:320}};
 const missing=carry({status:'active'},first);
 assert.equal(missing.contextUsage.cached,true);
 assert.equal(missing.contextUsage.usedTokens,500);
 assert.equal(missing.lastPromptContextUsage.usedTokens,320);
 assert.equal(carry({contextUsage:{usedTokens:0,contextWindow:2000}},missing).contextUsage.usedTokens,0);
 const unsupported=carry({contextUsageStatus:'unsupported'},missing);
 assert.equal(unsupported.contextUsage,null);
 assert.equal(carry({contextUsage:{usedTokens:25,contextWindow:2000}},unsupported).contextUsage.usedTokens,25);
});


test('an authorized first-screen preview only exposes readings and yields to live context',()=>{
 const {ChatTimelineSync}=syncProjection(),previews=[];
 const sync=Object.assign(Object.create(ChatTimelineSync.prototype),{target:{},rows:[],turns:new Map(),
  files:new Map(),processes:new Map(),host:{renderCachedContext:meta=>previews.push(meta),renderSync(){}},refreshRunning(){}});
 sync.accept({rows:[],meta:{loadingHistory:true,contextUsage:null}});
 const contextUsage={usedTokens:20,contextWindow:100};
 sync.accept({rows:[],meta:{connected:true,contextUsage,capabilities:{compact:true},requests:[{id:'saved'}]}},{cached:true});
 assert.deepEqual(Object.keys(previews[0]),['contextUsage']);
 assert.equal(previews[0].contextUsage,contextUsage);
 assert.equal(sync.value.meta.contextUsage,null);
 sync.accept({rows:[],meta:{connected:true,contextUsageStatus:'unavailable'}});
 assert.equal(sync.value.meta.contextUsage.usedTokens,20);
 assert.equal(sync.value.meta.contextUsage.cached,true);
 assert.equal(sync.value.meta.capabilities,undefined);
 sync.accept({rows:[],meta:{connected:true,contextUsage:{usedTokens:35,contextWindow:100}}});
 assert.equal(sync.value.meta.contextUsage.usedTokens,35);
 assert.equal(sync.value.meta.contextUsage.cached,undefined);
 sync.accept({rows:[],meta:{contextUsageStatus:'unsupported'}});
 sync.accept({rows:[],meta:{contextUsage}},{cached:true});
 assert.equal(previews.length,1);
 assert.equal(sync.value.meta.contextUsage,null);
});

test('offline archive process descriptors keep their source position in the flat timeline',()=>{
 const {ChatTimelineSync}=syncProjection();
 const sync=Object.assign(Object.create(ChatTimelineSync.prototype),{target:{offline:true},rows:[],turns:new Map(),
  files:new Map(),processes:new Map(),host:{renderSync(){}},refreshRunning(){}});
 const turnId='saved';
 sync.accept({rows:[{key:'question',role:'user',order:0,turnId},{key:'answer',role:'assistant',order:2,turnId}],
  turns:[{id:turnId,status:'completed',processes:[{key:'group',processCursor:'offline-group',order:1}]}]});
 assert.deepEqual(Array.from(sync.project(),row=>row.key),['question','process-earlier:group','process-later:group','answer']);
 assert.equal(sync.processes.get('group').cursor,'offline-group');
});

test('offline process can expand from a cached screen without replacing newer live rows',async()=>{
 const {ChatTimelineSync}=syncProjection(),calls=[],group={cursor:'online.process',version:'live',rows:[{key:'current',version:'newer',text:'Live update',order:2}],turnId:'turn'};
 const sync=Object.assign(Object.create(ChatTimelineSync.prototype),{target:{offline:true},host:{cached:true},files:new Map(),turns:new Map([['turn',{status:'completed'}]]),processes:new Map([['process',group]]),active:()=>true,paint(){},
  read:async()=>{calls.push('archive');return {rows:[{key:'earlier',version:'saved',text:'Earlier saved process',order:1},{key:'current',version:'older',text:'Old snapshot',order:2}]};}});
 group.open=true;await sync.fillProcess('process');
 assert.equal(calls.length,1);
 assert.deepEqual(Array.from(group.rows,row=>row.text),['Earlier saved process','Live update']);
});


test('a connecting empty response does not suppress a later local first screen',async()=>{
 const {ChatTimelineSync}=syncProjection();let release;
 const preview=new Promise(resolve=>{release=resolve;});
 const sync=Object.assign(Object.create(ChatTimelineSync.prototype),{abort:new AbortController(),target:{scope:'s'},rows:[],clearRevision:0,
  initial:{preview,promise:Promise.resolve({page:{index:[],rows:[],meta:{loadingHistory:true},turns:[]}}),valid:()=>true,mayPreview:()=>true,close(){}},
  active:()=>true,accept(page,options){this.rows=page.rows;this.host.cached=!!options?.cached;},host:{},
  mergeRecent:async()=>{},});
 await sync.start();release({index:[{key:'saved'}],rows:[{key:'saved',text:'Saved first screen'}]});
 await new Promise(setImmediate);assert.equal(sync.rows[0]?.text,'Saved first screen');
});

test('a changed process cursor requests a fresh screen instead of leaving a permanent retry button',async()=>{
 const {ChatTimelineSync}=syncProjection(),group={cursor:'process',version:'v1',loadedVersion:'v1',rows:[{key:'old'}],turnId:'turn',next:'removed',open:true};
 const sync=Object.assign(Object.create(ChatTimelineSync.prototype),{target:{},host:{},files:new Map(),turns:new Map([['turn',{status:'completed'}]]),processes:new Map([['process',group]]),active:()=>true,paint(){},
  read:async()=>{throw Object.assign(Error('Process changed'),{status:409,code:'sync_cursor_changed'});}});
 await sync.readProcess('process','later');
 assert.equal(sync.needsRefresh,true);assert.equal(group.next,null);assert.equal(group.loadedVersion,null);
 assert.deepEqual(group.rows,[{key:'old'}],'keep previously visible content during refresh');
});

test('an older process accepts its refreshed range after losing the continuation, once per revision',async()=>{
 const {ChatTimelineSync}=syncProjection(),frames=[],calls=[];
 const sync=new ChatTimelineSync({target:{},host:{abort:new AbortController(),active:()=>true,following:true,
  renderSync:page=>frames.push(page.rows)}});
 const marker={key:'process',version:'v1',processCursor:'old',role:'activity',kind:'processPage',turnId:'old'};
 const page=cursor=>({rows:[marker,{key:'done',turnId:'old',phase:'final_answer',role:'assistant'}],
  turns:[{id:'old',status:'completed',processes:[{...marker,processCursor:cursor}]}]});
 sync.mergeRecent(liveRecent('current',[{key:'now',turnId:'now',role:'user'}]));
 sync.accept(page('old'),{history:true});
 sync.read=async(mode,query)=>{
  calls.push([mode,query.key,query.after]);
  if(calls.length===1)return {rows:[{key:'first',turnId:'old'}],next:'missing'};
  if(query.key==='old')throw Object.assign(Error('changed'),{status:409,code:'sync_cursor_changed'});
  return {rows:[{key:'first',turnId:'old'},{key:'recovered',turnId:'old'}],next:null};
 };
 sync.disclosure('old',true);await new Promise(setImmediate);
 assert.equal(frames.at(-1).some(row=>row.pageError),true);
 sync.needsRefresh=false;
 sync.accept(page('old'),{history:true,range:true});await new Promise(setImmediate);
 assert.equal(sync.needsRefresh,false);
 sync.accept(page('old'),{history:true,range:true});await new Promise(setImmediate);
 assert.equal(calls.length,3,'no loop on the same failed descriptor');
 sync.accept(page('new'),{history:true,range:true});await new Promise(setImmediate);
 assert.deepEqual(calls.at(-1),['process','new',undefined]);
 assert.ok(frames.at(-1).some(row=>row.key==='recovered'));
 assert.ok(!frames.at(-1).some(row=>row.pageLoading||row.pageError));
 sync.dispose();
});

test('an obsolete process body refreshes its own group even while the latest page is deferred',async()=>{
 const {ChatTimelineSync,window}=syncProjection(),calls=[];
 const sync=new ChatTimelineSync({target:{},host:{abort:new AbortController(),active:()=>true,following:false,renderSync(){}}});
 const marker={key:'process',version:'v1',processCursor:'group',role:'activity',kind:'processPage',turnId:'turn'};
 const page={...liveRecent('current',[marker,{key:'answer',role:'assistant',phase:'final_answer',turnId:'turn'}]),
  turns:[{id:'turn',status:'completed',processes:[marker]}]};
 let finish;
 window.BridgeChatSync.read=async(_target,mode)=>{
  calls.push(mode);
  if(mode==='body')return {key:'step',version:'changed',text:'new body',offset:0,next:null};
  if(calls.length===1)return {rows:[{key:'step',turnId:'turn',version:'old'}]};
  return new Promise(resolve=>finish=resolve);
 };
 sync.mergeRecent(page);sync.disclosure('turn',true);
 await new Promise(setImmediate);
 await assert.rejects(sync.read('body',{key:'step',offset:0,version:'old'}));
 assert.equal(sync.processes.get('process').rows[0].version,'old');
 const latest={...liveRecent('new',[{key:'another-turn',role:'user',turnId:'later'}]),before:'another-turn'};
 sync.mergeRecent(latest);await new Promise(setImmediate);
 assert.equal(sync.deferred,latest);
 assert.deepEqual(calls,['process','body','process']);
 finish({rows:[{key:'step',turnId:'turn',version:'changed'}]});
 await new Promise(setImmediate);
 assert.equal(sync.processes.get('process').rows[0].version,'changed');
 sync.dispose();
});

test('returning to a visible chat retries open failed processes without deleting its displayed rows',()=>{
 const {ChatTimelineSync}=syncProjection(),group={cursor:'process',version:'v1',loadedVersion:'v1',rows:[{key:'saved'}],turnId:'turn',error:'later',open:true};
 let cancelled=0,woken=0;
 const sync=Object.assign(Object.create(ChatTimelineSync.prototype),{target:{},host:{},processes:new Map([['process',group]]),turns:new Map(),cancelWatch(){cancelled++;},wake(){woken++;}});
 sync.resume();
 assert.equal(sync.needsRefresh,true);assert.equal(group.error,null);assert.equal(group.loadedVersion,null);
 assert.equal(group.rows[0].key,'saved');assert.equal(cancelled,1);assert.equal(woken,1);
});
