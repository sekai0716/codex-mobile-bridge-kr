const test=require('node:test'),assert=require('node:assert/strict');
const fs=require('node:fs'),vm=require('node:vm');

async function fixture(){
 const stored=new Map(),context=vm.createContext({window:{addEventListener(){},removeEventListener(){},dispatchEvent(){}},document:{addEventListener(){}},
   sessionStorage:{getItem:key=>stored.get(key)||null,setItem:(key,value)=>stored.set(key,value),removeItem:key=>stored.delete(key)},
   setTimeout,clearTimeout,AbortController,CustomEvent:class{constructor(type,options){this.type=type;this.detail=options?.detail;}},URLSearchParams,TextEncoder,crypto:require('node:crypto').webcrypto,BridgeI18n:{t:value=>value}});
 for(const file of ['sync-cache.js','sync-transport.js'])vm.runInContext(fs.readFileSync('web/features/chat/'+file,'utf8'),context);
 const cache=context.window.BridgeChatSyncCache;
 await cache.bind({sessionSync:{version:1,gatewayId:'a'.repeat(32),identity:'b'.repeat(64)},listCacheIdentity:'fixture'});
 const scope=cache.scope('claude','local','chat');
 const row={key:'answer',version:'content',turnId:'turn',role:'assistant',text:'Open [report](/audit/report.md)',order:0};
 const files=[{id:'file',reference:'/audit/report.md',references:[],scope:'host',path:'/audit/report.md'}];
 const page={version:'page',rows:[row],index:[row],files,meta:{},turns:[]};
 await cache.write(scope,'recent',{},page);
 return {context,window:context.window,cache,scope,row,files,page,read:context.window.BridgeChatSync.read};
}

for(const scenario of ['long','short','same turn','overlap','handoff','replayed'])test('rejected reconnect snapshots stay out of durable and memory previews: '+scenario,async t=>{
 const short=scenario==='short';
 const f=await fixture(),scope=f.cache.scope('codex','local','chat1');
 const Timeline=vm.runInContext(fs.readFileSync('web/features/chat/timeline-sync.js','utf8')+'\nChatTimelineSync',f.context);
 f.context.chatTurnStopped=()=>false;f.context.chatFinalAnswer=()=>false;
 const snapshot=n=>{
  const overlap=scenario==='overlap'||scenario==='same turn';
  const start=short?115:overlap&&n===60?99:n;
  const rows=Array.from({length:short?(n===100?5:4):20},(_,i)=>({...f.row,key:'r'+(start+i),
    ...(scenario==='overlap'?{turnId:'single'}:scenario==='same turn'?{turnId:'single',turnStartedAt:1700000000000,timestamp:1700000000000+start+i}:
       {turnId:'turn'+(start+i),turnStartedAt:scenario==='replayed'?undefined:1700000000000+start+i})}));
  return {rows,index:rows,before:short?null:rows[0].key,hasMore:!short,version:'v'+n,sourceVersion:'s'+n,meta:{status:'active'}};
 };
 let latest=snapshot(100);
 const sync=new Timeline({host:{abort:new AbortController(),active:()=>true,following:true,renderSync(){}},
  target:{scope,url:'/fixture',request:async()=>latest}});
 t.after(()=>sync.dispose());
 const update=async()=>{await sync.mergeRecent(await sync.read('recent',{},'live'));await new Promise(setImmediate);};
 if(scenario==='replayed'){latest=snapshot(60);await update();latest=snapshot(100);}
 await update();latest=snapshot(60);
 if(scenario==='handoff'||scenario==='replayed'){
  sync.reconnecting={};sync.target.offline=true;
  const first=await sync.read('recent',{},'manual');
  sync.target.offline=false;await sync.mergeRecent(first);sync.reconnecting=null;
 }
 if(scenario!=='handoff')await update();
 assert.equal(sync.recent.at(-1).key,'r119');
 assert.equal((await f.cache.localPreview(scope)).rows.at(-1).key,'r119');
 assert.equal([...f.cache.memory(scope).pages.values()][0].index.at(-1).key,'r119');
 latest=snapshot(101);await update();
 assert.equal(sync.recent.at(-1).key,short?'r119':'r120');
});

test('same-key stream replay cannot replace a finished answer, while a new edit remains valid',async t=>{
 const f=await fixture(),scope=f.cache.scope('codex','local','stream');
 const Timeline=vm.runInContext(fs.readFileSync('web/features/chat/timeline-sync.js','utf8')+'\nChatTimelineSync',f.context);
 f.context.chatTurnStopped=()=>false;f.context.chatFinalAnswer=()=>false;
 let latest;
 const sync=new Timeline({host:{abort:new AbortController(),active:()=>true,following:true,renderSync(){}},
  target:{scope,url:'/fixture',request:async()=>latest}});
 t.after(()=>sync.dispose());
 const update=async(sourceVersion,version,text,status,requests=[])=>{
  const row={...f.row,version,text,turnStatus:status==='active'?'inProgress':'completed'};
  latest={version,sourceVersion,index:[row],rows:[row],meta:{status,requests}};
  const applied=await sync.mergeRecent(await sync.read('recent',{},'live'));
  await new Promise(setImmediate);
  return applied;
 };
 await update('s1','v1','answer','active');
 await update('s2','v2','answer complete','idle');
 sync.reconnecting={};
 assert.equal(await update('s1','v1','answer','active'),false);
 sync.reconnecting=null;
 assert.equal(sync.version,'s2');assert.equal(sync.value.meta.status,'idle');
 assert.equal(sync.rows.at(-1).text,'answer complete');
 assert.equal((await f.cache.localPreview(scope)).rows.at(-1).text,'answer complete');
 assert.equal([...f.cache.memory(scope).pages.values()][0].index.at(-1).version,'v2');
 assert.equal(await update('s3','v1','answer','idle'),true);
 assert.equal(sync.rows.at(-1).text,'answer');
 assert.equal(await update('s1','v1','answer','active'),false);
 assert.equal(sync.value.meta.status,'idle');
 assert.equal((await f.cache.localPreview(scope)).rows.at(-1).turnStatus,'completed');
 assert.equal(await update('s4','v1','answer','active'),true);
 assert.equal(sync.value.meta.status,'active');
 const question=[{id:'q'}];
 assert.equal(await update('s5','v1','answer','active',question),true);
 assert.equal(await update('s6','v1','answer','active'),true);
 assert.equal(await update('s5','v1','answer','active',question),false);
 assert.equal(sync.value.meta.requests.length,0);
 assert.equal(await update('s7','v1','answer','active',[{id:'another'}]),true);
 assert.equal(sync.value.meta.requests.length,1);
});

for(const busy of [false,true])for(const remain of [0,12])
test('a confirmed external rollback retires all missing tail rows, busy='+busy+' remaining='+remain,async t=>{
 const f=await fixture(),scope=f.cache.scope('codex','local','rollback');
 const Timeline=vm.runInContext(fs.readFileSync('web/features/chat/timeline-sync.js','utf8')+'\nChatTimelineSync',f.context);
 f.context.chatTurnStopped=()=>false;f.context.chatFinalAnswer=()=>false;
 const rows=Array.from({length:20},(_,i)=>({...f.row,key:'r'+i,turnId:'t'+i,turnStartedAt:1000+i,order:i}));
 let count=20,checked=[],generation='';
 const request=async url=>{
  const q=new URL(url,'http://fixture').searchParams;
  if(q.get('mode')==='range'){
   checked=q.getAll('known').map(pair=>pair.split(':')[0]);
   return {rows:[],index:[],deleted:rows.slice(count).filter(r=>checked.includes(r.key)||r.key===q.get('end')).map(r=>r.key),reset:true};
  }
  const recent=rows.slice(0,count);
  return {rows:recent,index:recent,before:null,hasMore:false,sourceVersion:'s'+count+generation,meta:{status:'idle'}};
 };
 const sync=new Timeline({host:{abort:new AbortController(),active:()=>true,following:true,renderSync(){}},
  target:{scope,url:'/fixture',request}});
 t.after(()=>sync.dispose());
 const update=async()=>sync.mergeRecent(await sync.read('recent',{},'live'));
 await update();
 if(busy)for(let i=0;i<100;i++)f.cache.memory(scope).rows.set('p'+i,{key:'p'+i,version:'v'});
 count=remain;
 assert.equal(await update(),false);
 assert.equal(sync.rows.length,20);
 await sync.reconcile({controller:new AbortController(),observed:new Map()});
 assert.equal(await update(),true);
 assert.deepEqual(Array.from(sync.rows,r=>r.key),rows.slice(0,count).map(r=>r.key));
 assert.equal(new Set(checked).size,checked.length);
 assert.ok(checked.length<=100);
 count=20;
 assert.equal(await update(),false);
 assert.equal(sync.rows.length,remain);
 generation='-new';
 assert.equal(await update(),true);
 assert.equal(sync.rows.length,20);
});

test('Codex history cache preserves saved titles that match the unnamed-chat translation key',async()=>{
 const f=await fixture(),scope=f.cache.scope('codex','local','history');
 for(const [title,titleIsDefault] of [['未命名聊天',true],['未命名聊天',false],['이름없는 채팅',false]]){
   await f.cache.write(scope,'recent',{}, {...f.page,meta:{title,titleIsDefault}});
   const page=await f.cache.read(scope,'recent',{});
   assert.equal(page.meta.title,title);assert.equal(page.meta.titleIsDefault,titleIsDefault);
 }
});

test('range validation never uses another page as evidence for deletions',async()=>{
 const f=await fixture(),scope=f.cache.scope('codex','local','range-hints');
 const page=key=>({...f.page,rows:[{...f.row,key}],index:[{...f.row,key}]});
 const params={start:'first',end:'first',limit:100};
 f.cache.onlinePage(scope,'recent',{},page('other'),f.cache.onlineKnown(scope,'recent'));
 const known=()=>f.cache.onlineKnown(scope,'range',params,'live');
 assert.deepEqual(known().getAll('known'),[]);
 f.cache.onlinePage(scope,'range',params,page('first'),known());
 assert.deepEqual(known().getAll('known'),['first:'+f.row.version]);
});

test('history validation after mobile eviction requests uncached bodies in the first response',async()=>{
 const f=await fixture(),scope=f.cache.scope('codex','local','evicted');
 f.window.CodexBridgeNativeOffline={};
 const first={...f.row,version:'e'.repeat(24)},end={...first,key:'other'};
 const calls=[];
 const request=async url=>{
  const hints=new URL(url,'http://localhost').searchParams.getAll('known');
  calls.push(hints);
  const same=hints.includes(first.key+':'+first.version);
  return {...f.page,index:[first,end],rows:same?[end]:[first,end],unchanged:same?[first.key]:[]};
 };
 const result=await f.read({scope,url:'/sync',request},'range',{start:first.key,end:end.key},'live',
  ()=>true,undefined,undefined,undefined,[first,end]);
 assert.deepEqual(Array.from(result.rows,r=>r.key),[first.key,end.key]);
 assert.equal(calls.length,1);
 assert.ok(calls[0].some(hint=>hint.startsWith(first.key+':')));
});

test('range deletion hints survive a full mobile reload without resurrecting removed turns',async()=>{
 const f=await fixture(),scope=f.cache.scope('codex','local','many-omissions');
 f.window.CodexBridgeNativeOffline={};
 const memory=f.cache.memory(scope);
 for(let i=0;i<60;i++)memory.bans.add(('banned-turn-'+i).padEnd(36,'_'));
 const verify=Array.from({length:80},(_,i)=>({key:'process-'+i.toString(16).padStart(24,'0'),version:'a'.repeat(24)}));
 const last=verify.at(-1).key;
 const calls=[];
 const request=async url=>{
  const query=new URL(url,'http://localhost').searchParams;
  assert.ok(query.toString().length<=6500);
  const hints=query.getAll('known');
  calls.push(hints.length);
  const banned={...f.row,turnId:[...memory.bans][0],key:'hidden'};
  const present={...f.row,key:last};
  return {...f.page,index:[present,banned],rows:calls.length>1?[present,banned]:[banned],
   unchanged:calls.length>1?[]:[last],deleted:hints.map(h=>h.split(':')[0])};
 };
 const result=await f.read({scope,url:'/sync',request},'range',{start:verify[0].key,end:last},'live',
  ()=>true,undefined,undefined,undefined,verify);
 assert.deepEqual(Array.from(result.rows,r=>r.key),[last]);
 assert.deepEqual(calls,[79,79]);
 assert.deepEqual(Array.from(result.deleted),verify.slice(0,-1).map(r=>r.key));
});

test('live recent hints retain the current question after a long process page',async()=>{
 const f=await fixture(),scope=f.cache.scope('codex','local','active');
 const input={...f.row,key:'input',role:'user',originalQuestion:true};
 const page={...f.page,rows:[input],index:[input],liveInput:input.key};
 f.cache.onlinePage(scope,'recent',{},page,f.cache.onlineKnown(scope,'recent'));
 const rows=Array.from({length:100},(_,i)=>({...f.row,key:'cmd'+i,role:'activity',order:i+1}));
 const params={key:'group',before:'last'};
 f.cache.onlinePage(scope,'process',params,{...f.page,rows,index:rows},f.cache.onlineKnown(scope,'process',params));
 assert.equal(f.cache.onlineKnown(scope,'process',params).getAll('known').length,100);
 for(let i=1;i<=5;i++){
   const older={key:'group',before:'older-'+i};
   const batch=rows.map(row=>({...row,key:i+'-'+row.key,order:row.order-i*100}));
   f.cache.onlinePage(scope,'process',older,{...f.page,rows:batch,index:batch},f.cache.onlineKnown(scope,'process',older));
 }
 assert.equal(f.cache.memory(scope).rows.size,400);
 assert.equal(f.cache.memory(scope).rows.get(input.key).text,input.text);
 const hints=f.cache.onlineKnown(scope,'recent',{liveInput:input.key},'live').getAll('known');
 assert.ok(hints.includes('input:content'));
 assert.equal(new Set(hints).size,hints.length);
 assert.ok(hints.length<=80);
 assert.equal(f.cache.onlineKnown(scope,'process',{key:'group',before:'older-5'}).getAll('known').length,100);
});

test('live process and edit detail use valid query fields after clearing an unrelated turn',async()=>{
 const f=await fixture();
 f.cache.memory(f.scope).bans.add('removed');
 const hints=(mode)=>f.cache.onlineKnown(f.scope,mode,{key:'kept'},'live');
 for(const mode of ['process','body'])assert.equal(hints(mode).has('omitTurn'),false,mode);
 for(const mode of ['recent','older','range'])assert.deepEqual(hints(mode).getAll('omitTurn'),['removed']);
 const filtered=f.cache.onlinePage(f.scope,'process',{key:'kept'},{
   index:[{...f.row,turnId:'removed'}],rows:[{...f.row,turnId:'removed'}],
 },hints('process'));
 assert.equal(filtered.rows.length,0);
 for(let i=0;i<100;i++)f.cache.memory(f.scope).bans.add('removed-'+i);
 assert.equal(hints('recent').has('omitTurn'),false);
 assert.equal(f.cache.onlinePage(f.scope,'recent',{},{
   index:[{...f.row,turnId:'removed'}],rows:[{...f.row,turnId:'removed'}],
 },hints('recent')).rows.length,0);
});

test('a pending cache persistence job does not block the next online validation',async()=>{
 const f=await fixture();let release;
 f.cache.pending.set(f.scope,new Promise(resolve=>{release=resolve;}));
 try{
  const result=await Promise.race([f.cache.known(f.scope,'recent',{}),new Promise(resolve=>setTimeout(()=>resolve(null),80))]);
  assert.ok(result,'online read must use committed cache state without waiting for persistence');
 }finally{release();}
});

test('opening 104 steps preserves cached replies across a growing recent page and a shifted older cursor',async()=>{
 const {cache,scope,row}=await fixture();
 const items=(start,length,prefix='msg-')=>Array.from({length},(_,i)=>({...row,key:prefix+(start+i),order:start+i}));
 const save=(mode,params,rows)=>cache.write(scope,mode,params,{version:'v',rows,index:rows});
 const seen=async(mode,params)=>{
   const known=await cache.known(scope,mode,params);
   assert.ok(known.getAll('known').length<=100);
   return new Set(known.getAll('known').map(item=>item.split(':')[0]));
 };
 const group={...row,key:'process-last',role:'activity',order:180};
 await save('recent',{},[...items(176,4),group]);
 await save('older',{before:'msg-176'},items(76,100));
 await save('process',{key:group.key},items(0,100,'step-'));
 await save('process',{key:group.key,after:'step-99'},items(100,4,'step-'));
 const recent=[...items(160,20),group],hints=await seen('recent',{});
 assert.deepEqual(recent.filter(item=>!hints.has(item.key)).map(item=>item.key),[]);
 await save('recent',{},recent);
 const older=await seen('older',{before:'msg-160'});
 assert.deepEqual(items(60,100).filter(item=>!older.has(item.key)),items(60,16));
 assert.equal((await seen('process',{key:group.key})).size,100);
});

for(const grouped of [false,true]) test('older hints follow a shifted cursor across two pages with groups='+grouped,async()=>{
 const {cache,scope,row}=await fixture();
 const items=(first,end)=>Array.from({length:end-first},(_,i)=>({...row,key:'m'+(first+i),order:first+i}));
 const save=(mode,params,rows)=>{
   const index=grouped?rows.flatMap(item=>item.order%2?[{...item,key:'process-'+item.key,role:'activity'},item]:[item]):rows;
   return cache.write(scope,mode,params,{version:'v',before:index[0].key,rows:index,index});
 };
 const check=async(mode,params,rows)=>{
   const query=await cache.known(scope,mode,params);
   const seen=new Set(query.getAll('known').map(s=>s.split(':')[0]));
   assert.ok(seen.size<=100);
   assert.deepEqual(rows.filter(item=>!seen.has(item.key)).map(item=>item.key),[]);
 };
 await save('recent',{},items(176,180));
 await save('older',{before:'m176'},items(76,176));
 await save('older',{before:'m76'},items(0,76));
 await check('recent',{},items(160,180));
 await save('recent',{},items(160,180));
 await check('older',{before:'m160'},items(60,160));
});

test('phone paints verified fresh rows before a slow native cache write completes',async()=>{
 const f=await fixture();
 f.window.CodexBridgeNativeOffline={request:async()=>({turns:[]})};
 f.cache.state=async()=>({clearRevision:0,allowPrefetch:true});
 const known=await f.cache.known(f.scope,'recent',{});
 const change=f.cache.disk.change.bind(f.cache.disk);let release;
 const gate=new Promise(resolve=>{release=resolve;});
 f.cache.disk.change=async(...args)=>{await gate;return change(...args);};
 const pending=f.cache.write(f.scope,'recent',{},f.page,{source:'live',validation:known});
 try{
  const result=await Promise.race([pending,new Promise(resolve=>setTimeout(()=>resolve(null),80))]);
  assert.equal(result?.rows?.[0]?.text,f.row.text);
 }finally{release();await pending;await f.cache.pending.get(f.scope);}
});

test('authorized metadata refresh restores file actions without downloading the cached message again',async()=>{
 const f=await fixture(),known=await f.cache.known(f.scope,'recent',{});
 assert.equal((await f.cache.read(f.scope,'recent',{})).files.length,0);
 const result=await f.cache.write(f.scope,'recent',{}, {...f.page,rows:[],notModified:true},{validation:known});
 assert.equal(result.rows[0].text,f.row.text);
 assert.equal(result.files[0].path,'/audit/report.md');
});

test('body reuse retains file metadata and upgrades older cached chunks once',async()=>{
 const f=await fixture(),body={key:f.row.key,version:f.row.version,offset:0,text:f.row.text,next:null};
 await f.cache.write(f.scope,'body',{key:body.key,offset:0},body);
 let requests=0,authorized=true;
 const target={scope:f.scope,url:'/fixture/sync',authorized:()=>authorized,request:async()=>{requests++;return {...body,files:f.files};}};
 const params={key:body.key,version:body.version,offset:0};
 const first=await f.read(target,'body',params,'manual',()=>true);
 const next=await f.read(target,'body',params,'manual',()=>true);
 assert.equal(requests,1);
 assert.equal(first.files[0].path,next.files[0].path);
 authorized=false;
 assert.equal(await f.read(target,'body',params,'manual',()=>true),null);
 assert.equal(requests,1);
});

test('retry of an empty image detail bypasses incomplete resident and saved bodies without a conditional header',async()=>{
 for(const seeded of [false,true]){
  const f=await fixture(),queries=[];
  const params={key:f.row.key,version:f.row.version,offset:0};
  const empty={...params,files:[],text:'',next:null,attachments:[]};
  const image={...empty,attachments:[{type:'localImage',desktopId:'a'.repeat(64)}]};
  const target={scope:f.scope,url:'/sync',authorized:()=>true,request:async url=>{
   queries.push(new URL(url,'http://fixture').searchParams);
   return queries.length===1?empty:image;
  }};
  if(seeded){
   await f.cache.write(f.scope,'body',params,empty);
   await f.read(target,'body',params,'manual',()=>true);
  }
  const read=()=>f.read(target,'body',params,'manual',()=>true,undefined,body=>!!body.attachments?.length);
  await assert.rejects(read());
  assert.equal((await read()).attachments.length,1);
  assert.equal((await read()).attachments.length,1);
  assert.equal(queries.length,2);
  assert.ok(queries.every(query=>!query.has('ifVersion')));
 }
});

test('a changed body version cannot persist new chunks with the old cached row preview',async()=>{
 const f=await fixture();let writes=0;
 f.cache.write=async()=>{writes++;};
 const target={scope:f.scope,url:'/fixture/sync',authorized:()=>true,request:async()=>({key:f.row.key,version:'edited',offset:0,text:'Edited full text',next:null,files:[]})};
 const result=await f.read(target,'body',{key:f.row.key,version:f.row.version,offset:100},'manual',()=>true);
 assert.equal(result.version,'edited');assert.equal(writes,0);
 assert.equal(f.cache.resident.get(f.scope)?.pages.size||0,0);
});

test('a fresh online page can paint while an earlier cache commit is still pending',async()=>{
 const f=await fixture(),known=await f.cache.known(f.scope,'recent',{});let release;
 const gate=new Promise(resolve=>{release=resolve;});f.cache.pending.set(f.scope,gate);
 const pending=f.cache.write(f.scope,'recent',{},f.page,{source:'live',validation:known});
 try{
  const result=await Promise.race([pending,new Promise(resolve=>setTimeout(()=>resolve(null),80))]);
  assert.equal(result?.rows?.[0]?.text,f.row.text);
 }finally{release();await pending;await f.cache.pending.get(f.scope);}
});


test('native imports, state queries and writes cannot hold an authenticated online response',async()=>{
 const f=await fixture(),calls=[];
 f.window.CodexBridgeNativeOffline={request:command=>{calls.push(command.type);return new Promise(()=>{});}};
 f.cache.known=()=>{throw Error('foreground must not import the archive');};
 const target={scope:f.scope,url:'/fixture/sync',request:async()=>f.page,authorized:()=>true};
 const page=await Promise.race([f.read(target,'recent',{},'manual',()=>true),new Promise(resolve=>setTimeout(()=>resolve(null),100))]);
 assert.equal(page?.rows?.[0]?.text,f.row.text);
 assert(calls.every(type=>type==='state'));
});

test('native foreground keeps resident versions for incremental refresh while persistence is pending',async()=>{
 const f=await fixture();f.window.CodexBridgeNativeOffline={request:()=>new Promise(()=>{})};
 let requests=0;
 const target={scope:f.scope,url:'/fixture/sync',authorized:()=>true,request:async url=>{
  if(requests++===0)return f.page;
  assert(new URL(url,'https://fixture').searchParams.getAll('known').includes('answer:content'));
  return {...f.page,rows:[],notModified:true};
 }};
 await f.read(target,'recent',{},'manual',()=>true);
 const page=await f.read(target,'recent',{},'live',()=>true);
 assert.equal(page.rows[0].text,f.row.text);assert.equal(page.files[0].path,'/audit/report.md');
});

test('clearing cached turns invalidates an in-flight native foreground response',async()=>{
 const f=await fixture();f.window.CodexBridgeNativeOffline={request:async()=>({})};
 let reply;const pending=new Promise(resolve=>{reply=resolve;});
 const target={scope:f.scope,url:'/fixture/sync',authorized:()=>true,request:()=>pending};
 const read=f.read(target,'recent',{},'live',()=>true);
 f.cache.cleared({[f.scope]:['turn']},false);reply(f.page);
 assert.equal(await read,null);
});


test('a prior native deletion revision does not invalidate a newly authorized manual first screen',async()=>{
 const f=await fixture(),events=[];
 f.window.dispatchEvent=event=>events.push(event.type);
 f.window.CodexBridgeNativeOffline={request:async()=>({clearRevision:'2',tombstones:{[f.cache.scopes.get(f.scope).sessionId]:['turn']}})};
 f.cache.nativeState={clearRevision:'2'};
 await f.cache.state(f.scope);
 assert(!events.includes('bridge-cache-cleared'));
 f.window.CodexBridgeNativeOffline.request=async()=>({clearRevision:'3',tombstones:{[f.cache.scopes.get(f.scope).sessionId]:['new-clear']}});
 await f.cache.state(f.scope);
 assert(events.includes('bridge-cache-cleared'));
});


test('a late native binding cannot persist a response after the account generation changes',async()=>{
 const f=await fixture();f.window.CodexBridgeNativeOffline={request:async()=>({})};
 let release;f.cache.nativeReady=new Promise(resolve=>{release=resolve;});
 const validation=f.cache.onlineKnown(f.scope,'recent');
 const writing=f.cache.commit(f.scope,'recent',{},f.page,{validation,source:'manual'});
 f.cache.generation++;release({clearRevision:'0'});
 assert.equal((await writing).discarded,true);
});

for(const blocked of ['known','write'])test('browser foreground displays a fresh page while cache '+blocked+' is stalled',async t=>{
 t.mock.timers.enable({apis:['setTimeout']});
 const f=await fixture();
 f.cache[blocked]=()=>new Promise(()=>{});
 let requests=0;
 const target={scope:f.scope,url:'/fixture/sync',authorized:()=>true,request:async()=>{requests++;return f.page;}};
 const pending=f.read(target,'recent',{},'manual',()=>true);
 // 조회가 멈춘 경우에만 대기 예산을 소진해, 저장이 멈춘 경우의 정상 조회 경로도 확인한다.
 if(blocked==='known')t.mock.timers.tick(50);
 const page=await Promise.race([pending,new Promise(resolve=>setImmediate(()=>resolve(null)))]);
 assert.equal(page?.rows?.[0]?.text,f.row.text);
 assert.equal(requests,1);
});

test('browser body reads bypass stalled disk and reuse the authorized resident chunk',async t=>{
 t.mock.timers.enable({apis:['setTimeout']});
 const f=await fixture();f.cache.disk.get=()=>new Promise(()=>{});
 const body={key:f.row.key,version:f.row.version,offset:0,text:f.row.text,next:null,files:f.files};let requests=0;
 const target={scope:f.scope,url:'/fixture/sync',authorized:()=>true,request:async()=>{requests++;return body;}};
 const params={key:body.key,version:body.version,offset:0};
 for(let i=0;i<2;i++){
  let settled=false;
  const pending=f.read(target,'body',params,'manual',()=>true).then(page=>{settled=true;return page;});
  t.mock.timers.tick(49);
  await new Promise(setImmediate);
  assert.equal(settled,false);
  assert.equal(requests,i);
  t.mock.timers.tick(1);
  const page=await Promise.race([pending,new Promise(resolve=>setImmediate(()=>resolve(null)))]);
  assert.equal(page?.text,body.text);assert.equal(page.files[0].path,f.files[0].path);
 }
 assert.equal(requests,1);
});

test('browser live refresh reuses resident versions and drops responses invalidated by clearing',async()=>{
 const f=await fixture();f.cache.write=()=>new Promise(()=>{});let requests=0;
 const target={scope:f.scope,url:'/fixture/sync',authorized:()=>true,request:async url=>{
  if(requests++===0)return f.page;
  assert(new URL(url,'https://fixture').searchParams.getAll('known').includes('answer:content'));
  return {...f.page,rows:[],notModified:true};
 }};
 await f.read(target,'recent',{},'manual',()=>true);
 assert.equal((await f.read(target,'recent',{},'live',()=>true)).rows[0].text,f.row.text);
 let reply;target.request=()=>new Promise(resolve=>{reply=resolve;});
 const pending=f.read(target,'recent',{},'live',()=>true);
 f.cache.cleared({[f.scope]:['turn']},false);reply(f.page);
 assert.equal(await pending,null);
});

test('browser falls back to a full authenticated page when a cache index probe stalls',async()=>{
 const f=await fixture();
 f.cache.known=async()=>Object.assign(new URLSearchParams('indexOnly=1'),{probe:true,generation:f.cache.generation,epoch:f.cache.epoch});
 f.cache.afterProbe=()=>new Promise(()=>{});let requests=0;
 const target={scope:f.scope,url:'/fixture/sync',authorized:()=>true,request:async()=>requests++===0?{...f.page,rows:[],indexOnly:true}:f.page};
 const page=await Promise.race([f.read(target,'recent',{},'manual',()=>true),new Promise(resolve=>setTimeout(()=>resolve(null),150))]);
 assert.equal(page?.rows[0]?.text,f.row.text);assert.equal(requests,2);
});

test('a resident browser body cannot return after a clear during the bounded disk lookup',async()=>{
 const f=await fixture(),body={key:f.row.key,version:f.row.version,offset:0,text:f.row.text,next:null,files:f.files};let requests=0;
 const target={scope:f.scope,url:'/fixture/sync',authorized:()=>true,request:async()=>{requests++;return body;}};
 const params={key:body.key,version:body.version,offset:0};
 await f.read(target,'body',params,'manual',()=>true);
 f.cache.read=()=>new Promise(()=>{});
 const pending=f.read(target,'body',params,'manual',()=>true);
 f.cache.cleared({[f.scope]:['turn']},false);
 assert.equal(await pending,null);assert.equal(requests,1);
});

for(const stalled of [false,true])test('browser conditional page '+(stalled?'falls back when indexed rows stall':'rehydrates expanded indexed rows without retransmission'),async()=>{
 const f=await fixture();
 f.cache.known=async()=>Object.assign(new URLSearchParams('known=answer:content'),{generation:f.cache.generation,epoch:f.cache.epoch,revision:0,resident:new Map(),bans:new Set()});
 if(stalled)f.cache.disk.get=()=>new Promise(()=>{});
 let requests=0;
 const target={scope:f.scope,url:'/fixture/sync',authorized:()=>true,request:async()=>requests++===0?{...f.page,rows:[],notModified:true}:f.page};
 const page=await Promise.race([f.read(target,'recent',{},'manual',()=>true),new Promise(resolve=>setTimeout(()=>resolve(null),150))]);
 assert.equal(page?.rows[0]?.text,f.row.text);assert.equal(requests,stalled?2:1);
});

test('resident process hints exclude messages and other process groups',async()=>{
 const f=await fixture();
 f.cache.onlinePage(f.scope,'recent',{},f.page,f.cache.onlineKnown(f.scope,'recent'));
 for(const group of ['one','two']){
  const params={key:group,after:'latest'},row={key:'step-'+group,version:'v',turnId:'turn',order:0,text:group};
  f.cache.onlinePage(f.scope,'process',params,{version:group,index:[row],rows:[row]},f.cache.onlineKnown(f.scope,'process',params));
 }
 const known=f.cache.onlineKnown(f.scope,'process',{key:'one',after:'latest'},'live');
 assert.deepEqual(Array.from(known.getAll('known')),['step-one:v']);
});

test('a browser index probe reuses displayed versions before their disk commit finishes',async()=>{
 const f=await fixture(),row={...f.row,version:'fresh',text:'fresh'};
 const page={...f.page,version:'fresh-page',rows:[row],index:[row]};
 f.cache.onlinePage(f.scope,'recent',{},page,f.cache.onlineKnown(f.scope,'recent'));
 const known=Object.assign(new URLSearchParams('indexOnly=1'),f.cache.onlineKnown(f.scope,'recent'),{lookup:f.scope,probe:true});
 const result=await f.cache.afterProbe(known,{...page,rows:[],indexOnly:true});
 assert.equal(result.get('ifVersion'),'fresh-page');
 assert.equal(result.resident.get(row.key).text,'fresh');
});

test('process lookup includes page manifests whose persistence is still pending',async()=>{
 const f=await fixture(),params={key:'group',after:'latest'};
 const rows=Array.from({length:100},(_,i)=>({key:'saved-'+i,version:'v',turnId:'turn',order:i,text:String(i)}));
 await f.cache.write(f.scope,'process',params,{version:'saved',rows,index:rows});
 const fresh=Array.from({length:20},(_,i)=>({key:'new-'+i,version:'v',turnId:'turn',order:100+i,text:String(i)}));
 f.cache.onlinePage(f.scope,'process',params,{version:'fresh',rows:fresh,index:fresh},f.cache.onlineKnown(f.scope,'process',params));
 const known=await f.cache.known(f.scope,'process',{key:'group',before:'new-0'},'manual');
 assert.equal(known.probe,true);assert.equal(known.get('indexOnly'),'1');
});

for(const native of [false,true])test('a late range preserves the rows and deletions of recent pages in '+(native?'the native archive':'browser storage'),async()=>{
 const f=await fixture(),rows=key=>({...f.row,key,version:key,text:key});
 const merges=[];
 if(native){
  f.cache.nativeState={clearRevision:0};
  f.window.CodexBridgeNativeOffline={request:async command=>{
   if(command.type==='merge')merges.push(command);
   return {clearRevision:0};
  }};
 }
 const base=[rows('edited'),rows('kept'),rows('removed')],current={...base[0],version:'current',text:'current'};
 const frame=(index,deleted=[])=>({rows:index,index,deleted,version:'payload',turns:[]});
 const readRecent=(index,deleted=[])=>f.read({scope:f.scope,url:'/sync',request:async()=>frame(index,deleted)},'recent',{},'live');
 await readRecent(base);
 let release,markStarted;
 const started=new Promise(resolve=>{markStarted=resolve;});
 const target={scope:f.scope,url:'/sync',request:async()=>new Promise(resolve=>{release=resolve;markStarted();})};
 const params={start:'edited',end:'removed'};
 const range=f.read(target,'range',params,'live');
 await started;
 await readRecent([current,base[1]],['removed']);
 await readRecent([rows('later')]);
 release(frame([base[0],base[2],rows('older-details')],['kept']));
 assert.deepEqual(Array.from((await range).index,row=>row.key),['edited','removed','older-details']);
 await f.cache.pending.get(f.scope);
 const memory=f.cache.memory(f.scope).rows;
 assert.equal(memory.get('edited').version,'current');
 assert.ok(memory.has('kept'));assert.ok(!memory.has('removed'));
 const saved=await f.cache.disk.get(f.scope,'row',['edited','kept','removed','older-details']);
 assert.deepEqual(Array.from(saved,row=>row?.version),['current','kept',undefined,'older-details']);
 const stored=await f.cache.read(f.scope,'range',params);
 assert.equal(stored.version,null);
 assert.deepEqual(Array.from(stored.index,row=>row.key),['older-details']);
 if(native){
  assert.deepEqual(Array.from(merges.at(-1).turns[0].messages,row=>row.key),['older-details']);
  assert.equal(merges.at(-1).deletedKeys.length,0);
 }
 assert.equal(f.cache.historyReads.size,0);
 await f.read({scope:f.scope,url:'/sync',request:async()=>frame([{...current,version:'confirmed'}],['kept'])},'range',params,'live');
 await f.cache.pending.get(f.scope);
 const refreshed=await f.cache.disk.get(f.scope,'row',['edited','kept']);
 assert.deepEqual(Array.from(refreshed,row=>row?.version),['confirmed',undefined]);
});

test('a detached history request cannot retain or store observations past the resident bound',async()=>{
 const f=await fixture(),target={scope:f.scope,url:'/sync'};
 const frame=rows=>({rows,index:rows,version:'payload'});
 let release,markStarted;
 const started=new Promise(resolve=>{markStarted=resolve;});
 const params={start:'older',end:'newer'};
 const range=f.read({...target,request:async()=>new Promise(resolve=>{release=resolve;markStarted();})},'range',params,'live');
 await started;
 const rows=Array.from({length:401},(_,index)=>({...f.row,key:'row-'+index}));
 await f.read({...target,request:async()=>frame(rows)},'recent',{},'live');
 const [history]=f.cache.historyReads.get(f.scope);
 assert.equal(history.overflow,true);assert.equal(history.keys.size,0);
 release(frame([{...f.row,key:'late'}]));
 await range;await f.cache.pending.get(f.scope);
 assert.equal(f.cache.historyReads.size,0);
 assert.equal(f.cache.memory(f.scope).rows.has('late'),false);
 assert.equal(await f.cache.read(f.scope,'range',params),null);
});

test('obsolete process data can paint without reverting the resident or saved process',async()=>{
 const f=await fixture(),params={key:'process',after:'latest'};
 const command={...f.row,key:'command',kind:'commandExecution',role:'activity',version:'latest'};
 const page=row=>({rows:[row],index:[row],version:row.version,previous:null,next:null});
 const target={scope:f.scope,url:'/sync',request:async()=>page(command)};
 await f.read(target,'process',params,'live');
 target.request=async()=>page({...command,version:'obsolete'});
 const preview=await f.read(target,'process',params,'live',()=>true,undefined,()=>false);
 assert.equal(preview.rows[0].version,'obsolete');
 assert.equal(f.cache.memory(f.scope).rows.get(command.key).version,'latest');
 await f.cache.pending.get(f.scope);
 assert.equal((await f.cache.read(f.scope,'process',params)).rows[0].version,'latest');
});

test('initial selected-chat cancellation aborts the actual request signal',async()=>{
 const f=await fixture();
 let signal,finish,markStarted;
 const started=new Promise(resolve=>{markStarted=resolve;});
 const target={scope:f.scope,url:'/sync',request:async(_url,_body,current)=>new Promise(resolve=>{
  signal=current;finish=resolve;markStarted();
 })};
 const initial=f.window.BridgeChatSync.begin(target,()=>true);
 await started;
 initial.cancel();
 assert.equal(signal.aborted,true);
 finish(f.page);
 assert.equal((await initial.promise).page,null);
 assert.equal(initial.valid(),false);
});

for(const mode of ['watch','recent','older','range','process','body','fileDiff']){
 const deadline=mode==='watch'?15000:30000;
 const action=mode==='fileDiff'?'body':mode;
 const params=mode==='watch'?{waitMs:8000}:mode==='fileDiff'?{key:'answer',file:0,offset:0,version:'content'}:mode==='body'?{key:'answer',offset:0,version:'content'}:{};
 test(`a stalled ${mode} read times out and a late reply cannot update the cache`,async t=>{
  t.mock.timers.enable({apis:['setTimeout']});
  const f=await fixture();
  const lateRow={...f.row,key:'late'};
  const latePage={...f.page,rows:[lateRow],index:[lateRow]};
  let signal,finish,writes=0;
  f.cache.write=async()=>{writes++;};
  const target={scope:f.scope,url:'/sync',request:(_url,_body,requestSignal)=>new Promise(resolve=>{
   signal=requestSignal;finish=resolve;
  })};
  const pending=f.read(target,action,params,'live',()=>true);
  const rejected=assert.rejects(pending,{code:'sync_read_timeout'});
  await new Promise(setImmediate);

  t.mock.timers.tick(deadline-1);
  assert.equal(signal.aborted,false);
  t.mock.timers.tick(1);
  await rejected;
  assert.equal(signal.aborted,true);

  finish(latePage);
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(writes,0);
  assert.equal(f.cache.memory(f.scope).rows.has(lateRow.key),false);
 });

 test(`a successful ${mode} read clears its deadline`,async t=>{
  t.mock.timers.enable({apis:['setTimeout']});
  const f=await fixture();
  const result=mode==='watch'?{version:'page',notModified:true,waitSupported:true}:action==='body'?{...params,text:'Full body',next:null,files:[]}:f.page;
  let signal,finish;
  const target={scope:f.scope,url:'/sync',request:(_url,_body,requestSignal)=>new Promise(resolve=>{
   signal=requestSignal;finish=resolve;
  })};
  const pending=f.read(target,action,params,'live',()=>true);
  await new Promise(setImmediate);
  t.mock.timers.tick(deadline-1);
  finish(result);
  assert.equal((await pending).version,result.version);
  t.mock.timers.tick(1);
  assert.equal(signal.aborted,false);
 });
}

test('process scans stop on a repeated continuation even when the last two differ',async()=>{
 const f=await fixture(),sequence=['alpha','beta','alpha'];
 let calls=0;
 const target={url:'/sync',request:async()=>++calls<=3?{pending:true,scan:sequence.shift()}:f.page};
 await assert.rejects(f.read(target,'process',{key:'p'},'manual',()=>true));
 assert.equal(calls,3);
});

test('an advancing process scan keeps its deadline until its last page',async t=>{
 t.mock.timers.enable({apis:['setTimeout']});
 const f=await fixture(),scans=[];
 const target={url:'/sync',request:(url,_body,signal)=>{
  scans.push(new URL(url,'http://fixture').searchParams.get('scan'));
  return new Promise(resolve=>setTimeout(()=>{
   assert.equal(signal.aborted,false);
   resolve(scans.length===3?f.page:{pending:true,scan:'scan-'+scans.length});
  },12000));
 }};
 const pending=f.read(target,'process',{key:'process'},'manual',()=>true);
 for(let step=0;step<3;step++){
  t.mock.timers.tick(12000);
  await new Promise(resolve=>setImmediate(resolve));
 }
 assert.equal(await pending,f.page);
 assert.deepEqual(scans,[null,'scan-1','scan-2']);
});

test('a stalled mobile prefetch lets the next queued chat run without blocking foreground reads',async t=>{
 t.mock.timers.enable({apis:['setTimeout']});
 const f=await fixture(),calls=[];
 f.window.CodexBridgeNativeOffline={};
 f.cache.known=async()=>undefined;f.cache.write=async()=>{};
 vm.runInContext(fs.readFileSync('web/features/chat/session-transfer.js','utf8'),f.context);
 const prefetch=f.window.BridgeSyncPrefetch;
 await prefetch.network({allowPrefetch:true});
 let stalled;
 const targets=['slow','next'].map(id=>({scope:f.cache.scope('claude','local',id),url:'/sync',request:(_url,_body,signal)=>{
  calls.push(id);
  if(id==='slow'&&!stalled){stalled=signal;return new Promise(()=>{});}
  return Promise.resolve(f.page);
 }}));
 prefetch.list('claude',targets,target=>target);
 await new Promise(setImmediate);
 assert.deepEqual(calls,['slow']);
 assert.equal(stalled.aborted,false);
 const foreground=await f.read({url:'/sync',request:async()=>f.page},'recent',{},'manual',()=>true);
 assert.equal(foreground,f.page);
 t.mock.timers.tick(30000);await new Promise(setImmediate);
 assert.equal(stalled.aborted,true);
 assert.deepEqual(calls,['slow','next','slow']);
});

test('canceling a live read releases it before a stalled target settles',async t=>{
 t.mock.timers.enable({apis:['setTimeout']});
 const f=await fixture(),controller=new AbortController();
 let signal,attempts=0;
 const target={scope:f.scope,url:'/sync',request:(_url,_body,requestSignal)=>{
  signal=requestSignal;attempts++;
  return new Promise(()=>{});
 }};
 const read=()=>f.read(target,'recent',{},'live',()=>true,controller.signal);
 const pending=read();
 controller.abort();
 assert.equal(await pending,null);
 assert.equal(signal.aborted,true);
 assert.equal(await read(),null);
 assert.equal(attempts,1);
 t.mock.timers.tick(30000);
});

test('a recent history scan that keeps advancing can finish after thirty seconds',async t=>{
 t.mock.timers.enable({apis:['setTimeout']});
 const f=await fixture(),scans=[];
 const target={url:'/sync',request:(url,_body,signal)=>{
  const scan=new URL(url,'http://fixture').searchParams.get('scan');
  scans.push(scan);
  return new Promise(resolve=>setTimeout(()=>{
   assert.equal(signal.aborted,false);
   resolve(scans.length===4?f.page:{pending:true,scan:'scan-'+scans.length});
  },11000));
 }};
 const pending=f.read(target,'recent',{},'live',()=>true);
 for(let step=0;step<4;step++){
  t.mock.timers.tick(11000);
  await new Promise(resolve=>setImmediate(resolve));
 }
 assert.equal(await pending,f.page);
 assert.deepEqual(scans,[null,'scan-1','scan-2','scan-3']);
});

test('a native offline reader retains its own timing',async t=>{
 t.mock.timers.enable({apis:['setTimeout']});
 const f=await fixture();
 let finish;
 f.window.OfflineChatReader={enabled:true,request:()=>new Promise(resolve=>{finish=resolve;})};
 const target={scope:f.scope,url:'/sync',request:()=>assert.fail('network read in offline mode')};
 const pending=f.read(target,'recent',{},'manual',()=>true);
 t.mock.timers.tick(30000);
 finish(f.page);
 assert.equal(await pending,f.page);
});
