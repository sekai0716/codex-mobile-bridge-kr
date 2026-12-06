'use strict';
const test=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const source=fs.readFileSync('web/shell/app.js','utf8');
const apiSource=source.slice(source.indexOf('async function api('),source.indexOf('const workbench='));
function fixture(){
 const window=new EventTarget(),state={invalidations:0,calls:0,authLost:0};let resolve,reject;
 const timers=new Map();let nextTimer=0;
 window.BridgeChatSyncCache={requireValidation(){state.invalidations++;}};
 const context=vm.createContext({window,AbortController,Error,TypeError,csrf:'fixture',hostUrl:value=>value,t:value=>value,authLost(){state.authLost++;},
  setTimeout(fn,ms){timers.set(++nextTimer,{fn,ms});return nextTimer;},clearTimeout(id){timers.delete(id);},
  fetch:(_url,options)=>{state.calls++;state.signal=options.signal;state.body=options.body;return new Promise((ok,no)=>{resolve=ok;reject=no;});}});
 vm.runInContext(apiSource+'\nwindow.fixtureApi=api;',context);
 return {window,state,timers,api:window.fixtureApi,headers(response){resolve(response);},fail(){reject(new TypeError('navigation cancelled'));}};
}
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

test('a completed read detaches navigation and caller cancellation',async()=>{
 const f=fixture(),upstream=new AbortController(),pending=f.api('/api/sessions/fixture/sync',undefined,upstream.signal);
 f.headers({ok:true,status:200,json:async()=>({rows:[]})});
 assert.deepEqual(await pending,{rows:[]});
 upstream.abort();f.window.dispatchEvent(new Event('pagehide'));
 assert.equal(f.state.signal.aborted,false);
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
