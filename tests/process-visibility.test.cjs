'use strict';
const test=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');

const process={key:'group',turnId:'turn',role:'activity',kind:'processPage'};
const answer={key:'answer',turnId:'turn',role:'assistant',phase:'final_answer',text:'Saved answer'};
const step={key:'first',turnId:'turn',role:'activity',text:'First step'};
const initial={index:[process,answer],rows:[process,answer],turns:[{id:'turn',status:'completed',
  processes:[{key:'group',processCursor:'group',version:'group-version'}]}],meta:{status:'idle'},sourceVersion:'first'};
const settled=()=>new Promise(setImmediate);

function fixture(offline,request,{controls=false}={}){
  const window=new EventTarget(),document=new EventTarget(),timers=new Map(),calls=[],frames=[];
  document.hidden=false;
  const requestPage=(url,_body,signal)=>{
    const params=new URL(url).searchParams;
    calls.push([params.get('mode'),params.get('after')]);
    return request(params,signal);
  };
  if(offline)window.OfflineChatReader={enabled:true,request:requestPage};
  const context=vm.createContext({window,document,navigator:{onLine:!offline},AbortController,URLSearchParams,queueMicrotask,
    setTimeout:(fn,delay)=>{const id=Symbol();timers.set(id,{fn,delay});return id;},
    clearTimeout:id=>timers.delete(id),timelineText:key=>key});
  for(const file of ['activity.js','sync-transport.js','timeline-sync.js'])
    vm.runInContext(fs.readFileSync('web/features/chat/'+file,'utf8'),context);
  const Sync=vm.runInContext('ChatTimelineSync',context),abort=new AbortController();
  let selected=true;
  const target={url:'https://fixture.invalid/sync',offline,request:offline?()=>assert.fail('online request'):requestPage};
  const sync=new Sync({target,host:{abort,active:()=>selected,following:true,status(){},renderSync:page=>frames.push(page.rows)}});
  const container={children:[]};
  if(controls){
    const arrange=vm.runInContext('chatNodesWithTurnCompletions',context);
    document.createElement=()=>({dataset:{},classList:{toggle(){},remove(){},add(){}},
      getAttribute(k){return this[k]??null;},setAttribute(k,v){this[k]=v;},removeAttribute(k){delete this[k];}});
    sync.host.renderSync=({rows})=>{
      frames.push(rows);
      const nodes=rows.map(({key})=>Object.assign(document.createElement(),{dataset:{key}}));
      container.children=arrange(container,nodes,rows,{onDisclosure:(id,open)=>sync.disclosure(id,open)});
    };
  }
  return {window,document,target,sync,timers,calls,
    control:()=>container.children.find(node=>node.dataset.key==='turn-completion:turn'),
    setSelected:value=>{selected=value;},
    pager:()=>frames.at(-1)?.find(row=>row.pageDirection==='later'),
    stop(){abort.abort();sync.dispose();},
  };
}

function publish(f,version,status='inProgress',final=false){
  const marker={...process,version,processCursor:'group'};
  const rows=final?[marker,answer]:[marker];
  f.sync.mergeRecent({index:rows,rows,turns:[{id:'turn',status,processes:[marker]}],
    meta:{status:status==='inProgress'?'active':'idle'},sourceVersion:version});
}
async function fire(f,delay){
  for(const [id,entry] of [...f.timers])if(entry.delay===delay&&f.timers.delete(id))entry.fn();
  await settled();
}

test('a newer live revision interrupts a stalled read, on either side of the slow threshold',async t=>{
  for(const early of [true,false])await t.test(early?'before':'after',async()=>{
    const stalled=Promise.withResolvers(),signals=[];
    const f=fixture(false,(query,signal)=>{
      signals.push(signal);
      if(signals.length===1)return {rows:[step]};
      if(signals.length===2)return stalled.promise;
      return {rows:[step,{...step,key:'newest'}]};
    });
    try{
      publish(f,'v1');await settled();
      publish(f,'v2');await settled();
      if(early)publish(f,'v3');
      assert.equal(signals.length,2);
      await fire(f,4000);
      if(!early){assert.equal(f.pager().pageSlow,true);publish(f,'v3');await settled();}
      assert.equal(signals.length,3);
      assert.ok(signals[1].aborted);
      stalled.resolve({rows:[{...step,key:'stale'}]});await settled();
      assert.deepEqual(Array.from(f.sync.processes.get('group').rows,row=>row.key),['first','newest']);
      assert.equal(f.pager().pageVisible,false);
      assert.equal(f.timers.size,0);
    }finally{f.stop();}
  });
});

test('a failed read does not suppress recovery of a newer stalled revision',async()=>{
  const signals=[];
  const f=fixture(false,(_,signal)=>{
    signals.push(signal);
    if(signals.length===1)throw Object.assign(Error('temporary'),{status:503});
    if(signals.length===2)return new Promise(()=>{});
    return {rows:[step]};
  });
  try{
    publish(f,'v1');await settled();
    assert.equal(f.pager().pageError,true);
    publish(f,'v2');await settled();
    await fire(f,800);
    assert.equal(signals.length,2);
    publish(f,'v3');await fire(f,4000);
    assert.equal(signals.length,3);
    assert.ok(signals[1].aborted);
    assert.equal(f.sync.processes.get('group').loadedVersion,'v3');
    assert.equal(f.pager().pageVisible,false);
  }finally{f.stop();}
});

test('a stalled live read gets only one automatic replacement until it makes progress',async()=>{
  const signals=[];
  const f=fixture(false,(_,signal)=>{signals.push(signal);return new Promise(()=>{});});
  try{
    publish(f,'start');
    for(let i=0;i<25;i++){
      publish(f,'v'+i);
      await fire(f,4000);
    }
    assert.equal(signals.length,2);
    assert.ok(signals[0].aborted&&!signals[1].aborted);
    assert.ok(f.pager().pageSlow);
    f.sync.disclosure('turn',false);await settled();
    assert.ok(signals[1].aborted);
    assert.equal(f.timers.size,0);
  }finally{f.stop();}
});

test('a silent read recovers once but an advancing scan keeps its own continuation',async()=>{
  const requests=[],scans=[];
  const f=fixture(false,(q,signal)=>{
    const result=Promise.withResolvers();
    requests.push({...result,signal});scans.push(q.get('scan'));return result.promise;
  });
  try{
    publish(f,'live');await settled();
    await fire(f,4000);
    requests[0].resolve({pending:true,scan:'scan-a'});await settled();
    assert.equal(f.pager().pageSlow,false);
    await fire(f,4000);
    requests[1].resolve({pending:true,scan:'scan-b'});await settled();
    assert.deepEqual(scans,[null,'scan-a','scan-b']);
    assert.equal(requests[0].signal.aborted,false);
    await fire(f,4000);await fire(f,4000);
    assert.ok(requests[2].signal.aborted);
    assert.deepEqual(scans,[null,'scan-a','scan-b',null]);
    await fire(f,4000);await fire(f,4000);
    assert.equal(requests.length,4);
    requests[3].resolve({rows:[step]});await settled();
    assert.equal(f.pager().pageVisible,false);
    assert.equal(f.timers.size,0);
  }finally{f.stop();}
});

test('completion can keep its version while switching from a failed live read to the saved first page',async t=>{
  for(const status of [503,403])await t.test(String(status),async()=>{
    const f=fixture(false,q=>{
      if(q.get('after')==='latest')throw Object.assign(Error('failed'),{status});
      return {rows:[step]};
    });
    try{
      publish(f,'same');await settled();await fire(f,800);
      assert.equal(f.pager().pageError,true);
      publish(f,'same','completed');await settled();
      for(let i=0;i<10;i++)f.sync.refreshRunning();
      await settled();
      const group=f.sync.processes.get('group');
      if(status===403){
        assert.equal(f.calls.length,1);
        assert.equal(group.denied,true);
      }else{
        assert.deepEqual(f.calls.map(c=>c[1]),['latest','latest',null]);
        assert.equal(group.rows[0].key,'first');
        assert.equal(f.pager().pageVisible,false);
      }
    }finally{f.stop();}
  });
});

test('an interrupted or failed turn refreshes failed live work once even if its version is unchanged',async t=>{
  for(const status of ['interrupted','failed','cancelled','canceled'])await t.test(status,async()=>{
    const f=fixture(false,q=>{
      if(q.get('after')==='latest')throw Object.assign(Error('temporary'),{status:503});
      return {rows:[step]};
    });
    try{
      publish(f,'v1');await settled();await fire(f,800);
      assert.equal(f.pager().pageError,true);
      publish(f,'v1',status);await settled();
      for(let i=0;i<10;i++)f.sync.refreshRunning();
      await settled();
      assert.deepEqual(f.calls.map(c=>c[1]),['latest','latest',null]);
      assert.equal(f.sync.processes.get('group').rows[0].key,'first');
      assert.equal(f.pager().pageVisible,false);
    }finally{f.stop();}
  });
});

test('visible work without a final answer recovers on first open and respects a later explicit close',async t=>{
  for(const status of ['completed','interrupted','failed'])await t.test(status,async()=>{
    const f=fixture(false,()=>new Promise(()=>{}));
    try{
      publish(f,'first',status);await settled();await fire(f,4000);
      assert.equal(f.pager().pageSlow,true);
      await fire(f,4000);
      assert.equal(f.calls.length,2);
      if(status!=='completed'){
        f.sync.disclosure('turn',false);await settled();
        publish(f,'first',status);await settled();await fire(f,4000);await fire(f,4000);
        assert.equal(f.calls.length,2);
        assert.equal(f.sync.processes.get('group').open,false);
      }
    }finally{f.stop();}
  });
});

test('a delayed final answer folds visible work and cancels hidden requests until manually reopened',async t=>{
  for(const status of ['completed','interrupted'])await t.test(status,async()=>{
    const f=fixture(false,()=>f.calls.length===1?new Promise(()=>{}):{rows:[step]},{controls:true});
    try{
      publish(f,'v1',status);await settled();
      assert.equal(f.calls.length,1);
      publish(f,'v1','completed',true);await settled();
      assert.equal(f.control().getAttribute('aria-expanded'),'false');
      await fire(f,4000);await fire(f,4000);
      assert.equal(f.calls.length,1);
      assert.equal(f.timers.size,0);
      f.control().onclick();await settled();
      assert.equal(f.control().getAttribute('aria-expanded'),'true');
      assert.equal(f.calls.length,2);
      assert.equal(f.sync.processes.get('group').rows[0].key,'first');
    }finally{f.stop();}
  });
});

test('replacing the answer of an expanded turn stops its now hidden page read',async()=>{
  const f=fixture(false,()=>new Promise(()=>{}),{controls:true});
  try{
    publish(f,'v1','completed',true);await settled();
    assert.equal(f.calls.length,0);
    f.control().onclick();await settled();
    assert.equal(f.calls.length,1);
    const marker={...process,version:'v1',processCursor:'group'};
    const rows=[marker,{...answer,key:'new-answer'}];
    f.sync.mergeRecent({index:rows,rows,deleted:[answer.key],turns:[{id:'turn',status:'completed',processes:[marker]}],
      meta:{status:'idle'},sourceVersion:'answer-updated'});
    await settled();await fire(f,4000);await fire(f,4000);
    assert.equal(f.control().getAttribute('aria-expanded'),'false');
    assert.equal(f.calls.length,1);
    assert.equal(f.timers.size,0);
  }finally{f.stop();}
});

test('a denied live read never cancels a later explicit retry after the turn ends',async t=>{
  for(const status of ['completed','interrupted'])await t.test(status,async()=>{
    const retry=Promise.withResolvers();
    const f=fixture(false,()=>{
      if(f.calls.length===1)throw Object.assign(Error('denied'),{status:403});
      return retry.promise;
    },{controls:true});
    try{
      publish(f,'v1');await settled();
      publish(f,'v1',status,status==='completed');await settled();
      if(status==='completed')f.control().onclick();
      assert.equal(f.pager().pageError,true);
      assert.equal(f.calls.length,1);
      f.sync.processAction('group','later');await settled();
      f.sync.refreshRunning();await settled();
      retry.resolve({rows:[step]});await settled();
      assert.equal(f.calls.length,2);
      assert.equal(f.control().getAttribute('aria-expanded'),'true');
      assert.deepEqual(Array.from(f.sync.processes.get('group').rows,r=>r.key),['first']);
      assert.equal(f.pager().pageVisible,false);
    }finally{f.stop();}
  });
});

test('when a stopped turn loses its disclosure control it resumes visibly even after a manual close',async()=>{
  const f=fixture(false,()=>f.calls.length===1?new Promise(()=>{}):{rows:[step]},{controls:true});
  try{
    publish(f,'v1','interrupted');await settled();
    f.control().onclick();await settled();
    assert.equal(f.control().getAttribute('aria-expanded'),'false');
    publish(f,'v1','interrupted',true);await settled();
    assert.equal(f.control().getAttribute('aria-expanded'),null);
    assert.equal(f.calls.length,2);
    assert.equal(f.sync.processes.get('group').rows[0].key,'first');
  }finally{f.stop();}
});

test('a second process arriving late follows the current turn disclosure',async t=>{
  for(const open of [true,false])await t.test(open?'expanded completion':'collapsed interruption',async()=>{
    const f=fixture(false,q=>({rows:[{...step,key:q.get('key')+'-row'}]}),{controls:true});
    try{
      const status=open?'completed':'interrupted';
      publish(f,'v1',status,open);await settled();
      f.control().onclick();await settled();
      const first={...process,version:'v1',processCursor:'group'};
      const second={...first,key:'extra',processCursor:'extra'};
      const rows=[first,{key:'steer',turnId:'turn',role:'user',text:'Follow-up'},second,...open?[answer]:[]];
      f.sync.mergeRecent({index:rows,rows,turns:[{id:'turn',status,processes:[first,second]}],
        meta:{status:'idle'},sourceVersion:'v2'});
      await settled();
      assert.equal(f.control().getAttribute('aria-expanded'),String(open));
      assert.equal(f.sync.processes.get('extra').open,open);
      assert.equal(f.sync.processes.get('extra').rows.length,open?1:0);
      assert.equal(f.calls.length,open?2:1);
    }finally{f.stop();}
  });
});

test('activities after the final answer are independent of the preceding work disclosure',async t=>{
  for(const earlier of [false,true])await t.test(earlier?'with prior work':'only a citation',async()=>{
    const reads=[];
    const f=fixture(false,q=>{
      reads.push(q.get('key'));
      return {rows:q.get('key')==='post'?[{...step,kind:'memoryCitation',key:'source',text:'memory.md'}]:[step]};
    },{controls:true});
    try{
      const first={...process,processCursor:'group',version:'v1'};
      const post={...first,key:'post',processCursor:'post'};
      const before=earlier?[first]:[],rows=[...before,answer,post];
      f.sync.mergeRecent({index:rows,rows,turns:[{id:'turn',status:'completed',processes:[...before,post]}],
        meta:{status:'idle'},sourceVersion:'v1'});
      await settled();
      assert.deepEqual(reads,['post']);
      if(earlier){
        f.control().onclick();await settled();
        f.control().onclick();await settled();
        assert.equal(f.control().getAttribute('aria-expanded'),'false');
        assert.deepEqual(reads,['post','group']);
      }else assert.equal(f.control(),undefined);
      assert.equal(f.sync.processes.get('post').open,true);
      assert.deepEqual(Array.from(f.sync.project().filter(row=>row.kind!=='syncProcessPage'),row=>row.key),
        [...(earlier?['first']:[]),'answer','source']);
    }finally{f.stop();}
  });
});

test('a new final answer can move a trailing citation into collapsed work',async()=>{
  const f=fixture(false,()=>new Promise(()=>{}),{controls:true});
  const post={...process,processCursor:'group',version:'v1'};
  const display=rows=>f.sync.mergeRecent({index:rows,rows,turns:[{id:'turn',status:'completed',processes:[post]}],
    meta:{status:'idle'},sourceVersion:'v'+rows.length});
  try{
    display([answer,post]);await settled();
    assert.equal(f.calls.length,1);
    display([answer,post,{...answer,key:'new-final'}]);await settled();
    assert.equal(f.control().getAttribute('aria-expanded'),'false');
    await fire(f,4000);await fire(f,4000);
    assert.equal(f.calls.length,1);
    assert.equal(f.timers.size,0);
  }finally{f.stop();}
});

test('foreground resumes only the visible page while the latest chat is delayed',async t=>{
  for(const state of ['closed','first','next'])await t.test(state,async()=>{
    let processReads=0,initialRead=true;
    const f=fixture(false,q=>{
      if(q.get('mode')==='recent'&&initialRead){initialRead=false;return initial;}
      if(q.get('mode')==='process'){
        processReads++;
        if(state==='next'&&!q.has('after'))return {rows:[step],next:step.key};
      }
      return new Promise(()=>{});
    },{controls:true});
    try{
      await f.sync.start();void f.sync.updates();
      if(state!=='closed')f.control().onclick();
      await settled();
      assert.equal(processReads,state==='closed'?0:state==='next'?2:1);
      f.window.dispatchEvent(new Event('pagehide'));await settled();
      f.window.dispatchEvent(new Event('pageshow'));await settled();
      assert.equal(processReads,state==='closed'?0:state==='next'?3:2);
      if(state==='next')assert.equal(f.pager().pageLoading,true,'the old action is replaced as soon as paging resumes');
      await fire(f,4000);
      assert.equal(f.pager().pageSlow,state!=='closed');
    }finally{f.stop();}
  });
});

test('a healthy unchanged watch recovers an exhausted page once without duplicating work',async t=>{
  for(const scenario of ['earlier','later','recent','still down','denied','closed'])await t.test(scenario,async()=>{
    let reads=0,watches=0;
    const f=fixture(false,q=>{
      if(q.get('mode')==='watch'){
        watches++;
        return {notModified:true,version:'live'};
      }
      if(q.get('after')==='latest'&&scenario!=='recent'){
        return {rows:[step],...(scenario==='earlier'?{previous:step.key}:{next:step.key})};
      }
      reads++;
      if(reads<=2||scenario==='still down')throw Object.assign(Error('temporary'),{status:scenario==='denied'?403:503});
      return {rows:[{...step,key:'recovered'}]};
    });
    try{
      publish(f,'live');await settled();await fire(f,800);
      assert.equal(f.pager().pageError,true);
      if(scenario==='closed')f.sync.disclosure('turn',false);
      f.sync.enabled=true;
      void f.sync.updates();await settled();
      for(let i=0;i<4;i++)await fire(f,500);
      assert.ok(watches>=2);
      assert.equal(reads,scenario==='denied'?1:scenario==='closed'?2:3);
      if(['still down','denied','closed'].includes(scenario))return;
      assert.equal(f.pager().pageVisible,false);
      const keys=Array.from(f.sync.processes.get('group').rows,row=>row.key);
      assert.deepEqual(keys,scenario==='recent'?['recovered']:
        scenario==='earlier'?['recovered','first']:['first','recovered']);
    }finally{f.stop();}
  });
});

test('reopening a completed turn recovers only transient errors without reading while folded',async t=>{
  for(const failure of ['early close','exhausted','denied'])await t.test(failure,async()=>{
    let healthy=false,reads=0;
    const f=fixture(false,()=>{
      reads++;
      if(!healthy)throw Object.assign(Error('failure'),{status:failure==='denied'?403:503});
      return {rows:[step]};
    });
    try{
      f.sync.mergeRecent(initial);f.sync.disclosure('turn',true);await settled();
      if(failure!=='early close')await fire(f,800);
      assert.equal(f.pager().pageError,true);
      f.sync.disclosure('turn',false);
      healthy=true;
      await fire(f,800);f.sync.retryVisibleReads();await settled();
      const before=failure==='exhausted'?2:1;
      assert.equal(reads,before);
      f.sync.disclosure('turn',true);await settled();
      if(failure==='denied'){
        assert.equal(reads,before);
        assert.equal(f.pager().pageError,true);
        f.sync.processAction('group','later');await settled();
      }
      assert.equal(reads,before+1);
      assert.equal(f.pager().pageVisible,false);
      assert.deepEqual(Array.from(f.sync.processes.get('group').rows,r=>r.key),['first']);
    }finally{f.stop();}
  });
});

test('reconnect resumes a failed next page without replacing the visible first page',async()=>{
  const queries=[];
  const f=fixture(false,q=>{
    queries.push(q.get('after'));
    if(!q.has('after'))return {rows:[step],next:step.key};
    if(queries.length<4)throw Object.assign(Error('network'),{code:'read_interrupted'});
    return {rows:[{...step,key:'second'}]};
  });
  try{
    f.sync.mergeRecent(initial);f.sync.disclosure('turn',true);
    await settled();await fire(f,800);
    assert.equal(f.pager().pageError,true);
    f.sync.resume();await f.sync.fillProcess('group');
    assert.deepEqual(queries,[null,'first','first','first']);
    assert.deepEqual(Array.from(f.sync.processes.get('group').rows,r=>r.key),['first','second']);
    assert.equal(f.pager().pageVisible,false);
  }finally{f.stop();}
});

test('resume removes the dead retry button before a delayed foreground read',async()=>{
  const f=fixture(false,()=>{
    if(f.calls.length<=2)throw Object.assign(Error('temporary'),{status:503});
    return new Promise(()=>{});
  });
  try{
    publish(f,'live');await settled();await fire(f,800);
    assert.equal(f.pager().pageError,true);
    f.sync.resume();f.sync.settleCancelledProcessView();f.sync.refreshRunning();await settled();
    assert.equal(f.calls.length,3);
    assert.equal(f.pager().pageError,false);
    await fire(f,4000);
    assert.equal(f.pager().pageSlow,true);
  }finally{f.stop();}
});

test('starting recovery immediately clears a stale retry control in the displayed frame',async()=>{
  const f=fixture(false,q=>{
    if(q.get('after')==='latest')throw Object.assign(Error('temporary'),{status:503});
    return new Promise(()=>{});
  });
  try{
    publish(f,'unchanged');await settled();
    assert.equal(f.pager().pageError,true);
    publish(f,'unchanged','completed');await settled();
    assert.equal(f.calls.length,2);
    assert.equal(f.pager().pageError,false);
    await fire(f,4000);
    assert.equal(f.pager().pageSlow,true);
  }finally{f.stop();}
});

test('a repeated cursor after a silent page replacement stops without losing loaded work',async()=>{
  let count=0;
  const f=fixture(false,q=>{
    if(q.get('mode')==='recent')return initial;
    if(++count%2===0)return new Promise(()=>{});
    return {rows:[step],next:step.key};
  });
  try{
    await f.sync.start();
    f.sync.disclosure('turn',true);await settled();
    for(let i=0;i<6;i++)await fire(f,4000);
    assert.equal(count,3);
    assert.equal(f.pager().pageError,true);
    assert.equal(f.timers.size,0);
    assert.deepEqual(Array.from(f.sync.processes.get('group').rows,r=>r.key),['first']);
  }finally{f.stop();}
});

test('replacing each delayed page still detects an alternating cursor cycle',async()=>{
  const second={...step,key:'second'};
  const f=fixture(false,q=>{
    if(q.get('mode')==='recent')return initial;
    if(q.get('after')&&f.calls.length%2===1)return new Promise(()=>{});
    const row=q.get('after')===step.key?second:step;
    return {rows:[row],next:row.key};
  });
  try{
    await f.sync.start();
    f.sync.disclosure('turn',true);await settled();
    for(let i=0;i<10;i++)await fire(f,4000);
    assert.deepEqual(f.calls.map(([,after])=>after),[null,null,'first','first','second','second']);
    assert.equal(f.pager().pageError,true);
    assert.equal(f.timers.size,0);
    assert.deepEqual(Array.from(f.sync.processes.get('group').rows,r=>r.key),['first','second']);
  }finally{f.stop();}
});

test('completion with no final answer supersedes a stalled live tail immediately',async()=>{
  let first;
  const f=fixture(false,(q,signal)=>{
    if(q.get('after')==='latest'){first=signal;return new Promise(()=>{});}
    assert.equal(q.get('limit'),'100');
    return {rows:[step]};
  });
  try{
    publish(f,'live');await settled();
    publish(f,'done','completed');await settled();
    assert.equal(first.aborted,true);
    assert.equal(f.sync.processes.get('group').rows[0].key,'first');
    assert.equal(f.pager().pageVisible,false);
  }finally{f.stop();}
});

test('a finished process read while the chat is off screen clears its spinner on return',async t=>{
  for(const {name,offline,background} of [
    {name:'return from the chat list',offline:false,background:false},
    {name:'return to the offline app',offline:true,background:true},
  ])await t.test(name,async()=>{
    const requested=Promise.withResolvers(),finish=Promise.withResolvers();
    let paging=0;
    const f=fixture(offline,params=>{
      if(params.get('mode')==='recent')return initial;
      assert.equal(params.get('mode'),'process');
      if(!params.get('after'))return {rows:[step],next:step.key};
      if(++paging===1){requested.resolve();return finish.promise;}
      return {rows:[{...step,key:'second'}],next:null};
    });
    await f.sync.start();
    f.sync.disclosure('turn',true);
    await requested.promise;
    assert.equal(f.pager().pageLoading,true);
    if(background){
      f.document.hidden=true;
      f.document.dispatchEvent(new Event('visibilitychange'));
    }else f.setSelected(false);
    finish.resolve({rows:[{...step,key:'late'}],next:null});
    await settled();
    assert.equal(f.sync.processLoading(f.sync.processes.get('group')),false);
    if(background){
      f.document.hidden=false;
      f.document.dispatchEvent(new Event('visibilitychange'));
    }else{
      f.setSelected(true);
      f.document.dispatchEvent(new Event('bridge-chat-visible'));
    }
    assert.equal(f.pager().pageLoading,false);
    assert.equal(f.pager().pageVisible,true);
    assert.equal(paging,1,'returning to the view does not issue a second read');
    f.sync.processAction('group','later');
    await settled();
    assert.equal(f.pager().pageVisible,false);
    assert.deepEqual(Array.from(f.sync.processes.get('group').rows,row=>row.key),['first','second']);
    f.stop();
  });
});

test('a stalled archive process and body read honor the timeout and can be retried',async t=>{
  for(const mode of ['process','body'])await t.test(mode,async()=>{
    const late=Promise.withResolvers();
    let calls=0;
    const f=fixture(true,()=>{if(++calls===1)return late.promise;return {version:'version',rows:[],next:null};});
    const query=mode==='body'?{key:'body',version:'version',offset:0}:{key:'group'};
    const waiting=f.sync.read(mode,query);
    const expired=assert.rejects(waiting,error=>error.code==='sync_read_timeout');
    const [deadline]=f.timers.values();
    assert.equal(deadline.delay,30000);
    deadline.fn();
    await expired;
    late.resolve({version:'version',rows:[step],next:null});
    assert.deepEqual(await f.sync.read(mode,query),{version:'version',rows:[],next:null});
    assert.equal(f.timers.size,0);
    assert.equal(calls,2);
    f.stop();
  });
});
