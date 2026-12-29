'use strict';
const test=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const source=fs.readFileSync('web/shell/app.js','utf8');
const apiSource=source.slice(source.indexOf('async function api('),source.indexOf('const workbench='));
function fixture(){
 const window=new EventTarget(),state={invalidations:0,calls:0,authLost:0};let resolve,reject;
 const timers=new Map();let nextTimer=0;
 window.BridgeChatSyncCache={requireValidation(){state.invalidations++;}};
 const context=vm.createContext({window,AbortController,Error,TypeError,Event,csrf:'fixture',hostUrl:value=>value,t:value=>value,authLost(){state.authLost++;},
  setTimeout(fn,ms){timers.set(++nextTimer,{fn,ms});return nextTimer;},clearTimeout(id){timers.delete(id);},
  fetch:(_url,options)=>{state.calls++;state.signal=options.signal;state.body=options.body;return new Promise((ok,no)=>{resolve=ok;reject=no;});}});
 vm.runInContext(apiSource+'\nwindow.fixtureApi=api;',context);
 return {window,state,timers,api:window.fixtureApi,headers(response){resolve(response);},fail(error=new TypeError('navigation cancelled')){reject(error);}};
}
for(const event of ['beforeunload','pagehide','bridge-channel-changed'])test(event+' marks only cancelled reads as silent',async()=>{
 const f=fixture(),pending=f.api('/api/sessions?scope=host');
 f.window.dispatchEvent(new Event(event));
 f.fail(new DOMException('signal is aborted without reason','AbortError'));
 await assert.rejects(pending,{name:'AbortError',code:'read_cancelled'});
 assert.equal(f.state.invalidations,0);assert.equal(f.state.calls,1);
});
test('an unexpected read abort and a gateway timeout remain visible and distinct',async()=>{
 for(const [error,code] of [[new DOMException('signal is aborted without reason','AbortError'),'read_interrupted'],
                            [new DOMException('deadline','TimeoutError'),'read_timeout'],
                            [new TypeError('Gateway response timed out'),'read_timeout']]){
  const f=fixture(),pending=f.api('/api/sessions?scope=host');
  f.fail(error);
  await assert.rejects(pending,{code});
  assert.equal(f.state.calls,1);
 }
});
test('a cancelled response body after a send is unconfirmed, never silently dismissed or retried',async()=>{
 for(const code of ['send_unconfirmed','bridge_route_write_unconfirmed']){
  const f=fixture(),pending=f.api('/api/sessions/fixture/send',{id:'original'},undefined,undefined,false,{confirmSend:true});
  f.window.dispatchEvent(new Event('bridge-channel-changed'));
  assert.equal(f.state.signal.aborted,false);
  const error=code==='send_unconfirmed'?new DOMException('signal is aborted without reason','AbortError'):
   Object.assign(Error('Gateway did not confirm the request'),{code,name:'AbortError'});
  f.headers({ok:true,status:200,json:async()=>{throw error;}});
  await assert.rejects(pending,{code,message:'消息可能已送达，请检查聊天记录。再次点击不会重复提交。'});
  assert.equal(f.state.calls,1);assert.equal(f.timers.size,0);
 }
});
test('a network cut before send headers preserves uncertainty instead of offering a fresh send',async()=>{
 const f=fixture(),pending=f.api('/api/sessions/fixture/send',{id:'original'},undefined,undefined,false,{confirmSend:true});
 f.fail(new TypeError('Failed to fetch'));
 await assert.rejects(pending,{code:'send_unconfirmed',message:'消息可能已送达，请检查聊天记录。再次点击不会重复提交。'});
 assert.equal(f.state.calls,1);assert.equal(f.timers.size,0);
});
for(const [path,body] of [['/api/sessions?scope=host'],['/api/account'],['/api/activity',{hosts:{local:['fixture']}}],
  ['/api/sessions/fixture/browser',{op:'frame'}],['/api/sessions/fixture/changes']])test(path+' has a finite read deadline',async()=>{
 const f=fixture(),pending=f.api(path,body);
 const [deadline]=f.timers.values();assert.equal(deadline.ms,30000);deadline.fn();
 await assert.rejects(pending,{code:'read_timeout'});
 assert.equal(f.state.signal.aborted,true);assert.equal(f.timers.size,0);
 f.headers({ok:false,status:401,json:async()=>({authStatus:'revoked'})});
 await new Promise(setImmediate);assert.equal(f.state.authLost,0);
 assert.equal(f.state.calls,1);
});
test('the composer bounds a lost acknowledgement without replay or navigation cancellation',async()=>{
 const f=fixture(),pending=f.api('/api/sessions/fixture/send',{id:'original',text:'fixture'},undefined,()=>true,false,{confirmSend:true});
 f.window.dispatchEvent(new Event('pagehide'));assert.equal(f.state.signal.aborted,false);
 const [deadline]=f.timers.values();assert.equal(deadline.ms,60000);deadline.fn();
 await assert.rejects(pending,{code:'send_unconfirmed'});
 assert.equal(f.state.signal.aborted,true);assert.equal(f.state.calls,1);
 assert.equal(JSON.parse(f.state.body).id,'original');
});
for(const event of ['beforeunload','pagehide'])test(event+' cancels an owned read without invalidating saved preview',async()=>{
 const f=fixture(),pending=f.api('/api/sessions/fixture/sync');
 f.window.dispatchEvent(new Event(event));f.fail();await assert.rejects(pending);
 assert.equal(f.state.signal?.aborted,true);assert.equal(f.state.invalidations,0);assert.equal(f.state.calls,1);
});
test('a genuine read network failure still invalidates saved preview',async()=>{
 const f=fixture(),pending=f.api('/api/sessions/fixture/sync');f.fail();await assert.rejects(pending);
 assert.equal(f.state.invalidations,1);
});
test('navigation never cancels or replays a write',async()=>{
 const f=fixture(),pending=f.api('/api/sessions/fixture/send',{text:'fixture'});
 f.window.dispatchEvent(new Event('pagehide'));assert.equal(f.state.signal,undefined);
 assert.equal(f.timers.size,0);
 f.fail();await assert.rejects(pending);assert.equal(f.state.calls,1);assert.equal(f.state.invalidations,1);
});

test('navigation also cancels a read with a caller signal without aborting that caller',async()=>{
 const f=fixture(),upstream=new AbortController(),pending=f.api('/api/sessions/fixture/sync',undefined,upstream.signal);
 f.window.dispatchEvent(new Event('pagehide'));f.fail();await assert.rejects(pending);
 assert.equal(f.state.signal.aborted,true);assert.equal(upstream.signal.aborted,false);assert.equal(f.state.invalidations,0);
});
test('caller cancellation is forwarded into the read controller',async()=>{
 const f=fixture(),upstream=new AbortController(),pending=f.api('/api/sessions/fixture/sync',undefined,upstream.signal);
 upstream.abort();f.fail();await assert.rejects(pending);
 assert.equal(f.state.signal.aborted,true);assert.equal(f.state.invalidations,0);
});

for(const cancel of ['caller','pagehide'])test(cancel+' stops a read while its response body is still in flight',async()=>{
 const f=fixture(),upstream=new AbortController(),pending=f.api('/api/sessions/fixture/sync',undefined,upstream.signal);
 let startReading,finishReading;
 const reading=new Promise(resolve=>{startReading=resolve;});
 f.headers({ok:true,status:200,json:()=>new Promise((resolve,reject)=>{
  finishReading=()=>resolve({rows:[]});
  f.state.signal.addEventListener('abort',()=>reject(f.state.signal.reason),{once:true});
  startReading();
 })});
 await reading;
 if(cancel==='caller')upstream.abort();else f.window.dispatchEvent(new Event('pagehide'));
 finishReading();
 await assert.rejects(pending,{name:'AbortError'});
 assert.equal(f.state.signal.aborted,true);assert.equal(f.state.invalidations,0);assert.equal(f.state.calls,1);
});

test('mobile route replacement discards a late archive response even if it ignores cancellation',async()=>{
 const f=fixture();let finish,started;
 const waiting=new Promise(resolve=>started=resolve);
 f.window.BridgeHotOffline={fallback:()=>new Promise(resolve=>{finish=resolve;started();})};
 const pending=f.api('/api/sessions?scope=host');f.headers({status:502});
 await waiting;f.window.dispatchEvent(new Event('bridge-channel-changed'));
 await assert.rejects(pending,{name:'AbortError',code:'read_cancelled',channelChanged:true});
 assert.equal(f.timers.size,0);finish({sessions:['old']});await new Promise(setImmediate);
 assert.equal(f.state.calls,1);
});
test('caller deadline is not treated as navigation and an already aborted read never starts',async()=>{
 const f=fixture(),controller=new AbortController();controller.abort(new DOMException('deadline','TimeoutError'));
 await assert.rejects(f.api('/api/sessions',undefined,controller.signal),{code:'read_timeout'});
 assert.equal(f.state.calls,0);assert.equal(f.timers.size,0);
});
test('broken response streams are separated from JSON errors and keep write outcomes uncertain',async()=>{
 for(const [body,code] of [[undefined,'read_interrupted'],[{text:'fixture'},'send_unconfirmed']]){
  const f=fixture(),pending=f.api('/api/sessions/fixture/send',body,undefined,undefined,false,{confirmSend:!!body});
  f.headers({status:200,ok:true,json:async()=>{throw new TypeError('terminated');}});
  await assert.rejects(pending,{code});assert.equal(f.state.calls,1);
 }
 const f=fixture(),pending=f.api('/api/sessions');
 f.headers({status:200,ok:true,json:async()=>{throw new SyntaxError('invalid json');}});
 await assert.rejects(pending,{name:'SyntaxError',status:200});
});
test('a completed read detaches navigation and caller cancellation',async()=>{
 const f=fixture(),upstream=new AbortController(),pending=f.api('/api/sessions/fixture/sync',undefined,upstream.signal);
 f.headers({ok:true,status:200,json:async()=>({rows:[]})});
 assert.deepEqual(await pending,{rows:[]});
 upstream.abort();f.window.dispatchEvent(new Event('pagehide'));
 assert.equal(f.state.signal.aborted,false);
});

for(const mode of ['recent','process','body','range'])test('busy '+mode+' history does not take the composer offline',async()=>{
 const f=fixture();
 let fallbacks=0;
 f.window.BridgeHotOffline={fallback:async()=>{fallbacks++;return {rows:[]};}};
 const pending=f.api('/api/sessions/fixture/sync?mode='+mode);
 f.headers({status:503,ok:false,headers:{get:()=> 'application/json; charset=utf-8'},
   json:async()=>({code:'sync_history_busy',error:'busy'})});
 await assert.rejects(pending,{status:503,code:'sync_history_busy'});
 assert.equal(fallbacks,0);assert.equal(f.state.calls,1);assert.equal(f.state.invalidations,0);
});

for(const kind of ['gateway','invalid-json','html'])test('a real 503 still opens offline history for '+kind,async()=>{
 const f=fixture();
 let fallbacks=0,reads=0;
 f.window.BridgeHotOffline={fallback:async()=>{fallbacks++;return {rows:['saved']};}};
 const pending=f.api('/api/sessions/fixture/sync?mode=recent');
 f.headers({status:503,ok:false,headers:{get:()=>kind==='html'?'text/html':'application/json'},
   json:async()=>{reads++;if(kind==='invalid-json')throw new SyntaxError('truncated');return {code:'gateway_unavailable'};}});
 assert.deepEqual(await pending,{rows:['saved']});
 assert.equal(fallbacks,1);assert.equal(f.state.calls,1);assert.equal(reads,kind==='html'?0:1);
});

for(const failure of ['gateway','transport'])test(failure+' keeps a pending offline fallback cancellable',async()=>{
 const f=fixture(),upstream=new AbortController();
 let started,finish;
 const startedFallback=new Promise(resolve=>{started=resolve;});
 f.window.BridgeHotOffline={fallback:async(_path,_body,signal)=>{
  await new Promise(resolve=>{finish=resolve;started();});
  if(signal.aborted)throw signal.reason;
  return {rows:[]};
 }};
 const pending=f.api('/api/sessions/fixture/sync',undefined,upstream.signal);
 if(failure==='gateway')f.headers({status:503});else f.fail();
 await startedFallback;
 upstream.abort();finish();
 await assert.rejects(pending,{name:'AbortError'});
 assert.equal(f.state.signal.aborted,true);assert.equal(f.state.calls,1);
});

test('the read-only activity POST is cancelled during navigation without revoking preview',async()=>{
 const f=fixture(),pending=f.api('/api/activity',{hosts:{local:['fixture']}});
 f.window.dispatchEvent(new Event('pagehide'));f.fail();await assert.rejects(pending);
 assert.equal(f.state.signal.aborted,true);assert.equal(f.state.invalidations,0);assert.equal(f.state.calls,1);
});

for(const event of ['beforeunload','pagehide'])test('a timer read after '+event+' cannot revoke the next page preview',async()=>{
 const f=fixture();
 f.window.dispatchEvent(new Event(event));
 for(const [path,body] of [['/api/clients'],['/api/activity',{hosts:{local:['fixture']}}]]){
   const stale=f.api(path,body);
   if(f.state.calls)f.fail(new TypeError('Load failed'));
   await assert.rejects(stale,{code:'read_cancelled'});
   assert.equal(f.state.invalidations,0);
   assert.equal(f.state.calls,0);
 }
 f.window.dispatchEvent(new Event('pageshow'));
 const resumed=f.api('/api/clients');
 assert.equal(f.state.calls,1);
 f.fail(new TypeError('Load failed'));
 await assert.rejects(resumed);
 assert.equal(f.state.invalidations,1);
});

test('only the current unfinished navigation can restore reads without pageshow',async()=>{
 const f=fixture();let resumed=0;
 f.window.addEventListener('bridge-navigation-resumed',()=>resumed++);
 const start=()=>{
   f.window.dispatchEvent(new Event('beforeunload'));
   return [...f.timers.values()].at(-1);
 };
 const first=start(),second=start();
 first.fn();
 await assert.rejects(f.api('/api/clients'),{code:'read_cancelled'});
 assert.equal(resumed,0);
 second.fn();
 assert.equal(resumed,1);
 const read=f.api('/api/clients');
 f.headers({status:200,ok:true,json:async()=>({live:true})});
 assert.deepEqual(await read,{live:true});
 const last=start();
 f.window.dispatchEvent(new Event('pagehide'));
 last.fn();
 await assert.rejects(f.api('/api/clients'),{code:'read_cancelled'});
 assert.equal(resumed,1);
 assert.equal(f.state.calls,1);
 assert.equal(f.state.invalidations,0);
});

for(const event of ['beforeunload','pagehide'])test('activity tick after '+event+' does not invalidate the next page preview',async()=>{
 const f=fixture(),document=new EventTarget();
 let tick;
 const context=vm.createContext({window:f.window,document,activityBusy:false,listRows:[{id:'fixture',host:'local'}],
  $:()=>({hidden:false}),api:f.api,setInterval:fn=>{tick=fn;}});
 vm.runInContext(source.slice(source.indexOf('function renderActivity()'),source.indexOf('let loginStatus=')),context);
 f.window.dispatchEvent(new Event(event));
 const stale=tick();
 if(f.state.calls)f.fail(new TypeError('Load failed'));
 await stale;
 assert.equal(f.state.invalidations,0);
 assert.equal(f.state.calls,0);
 f.window.dispatchEvent(new Event('pageshow'));
 const resumed=tick();
 assert.equal(f.state.calls,1);
 f.fail(new TypeError('Load failed'));
 await resumed;
 assert.equal(f.state.invalidations,1);
});
