'use strict';
const test=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');

const process={key:'group',turnId:'turn',role:'activity',kind:'processPage'};
const answer={key:'answer',turnId:'turn',role:'assistant',phase:'final_answer',text:'Saved answer'};
const step={key:'first',turnId:'turn',role:'activity',text:'First step'};
const initial={index:[process,answer],rows:[process,answer],turns:[{id:'turn',status:'completed',
  processes:[{key:'group',processCursor:'group',version:'group-version'}]}],meta:{status:'idle'},sourceVersion:'first'};
const settled=()=>new Promise(setImmediate);

function fixture(offline,request){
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
    clearTimeout:id=>timers.delete(id),timelineText:key=>key,
    chatTurnStopped:()=>false,chatFinalAnswer:row=>row.phase==='final_answer'});
  for(const file of ['sync-transport.js','timeline-sync.js'])
    vm.runInContext(fs.readFileSync('web/features/chat/'+file,'utf8'),context);
  const Sync=vm.runInContext('ChatTimelineSync',context),abort=new AbortController();
  let selected=true;
  const target={url:'https://fixture.invalid/sync',offline,request:offline?()=>assert.fail('online request'):requestPage};
  const sync=new Sync({target,host:{abort,active:()=>selected,following:true,status(){},renderSync:page=>frames.push(page.rows)}});
  return {window,document,target,sync,timers,calls,
    setSelected:value=>{selected=value;},
    pager:()=>frames.at(-1)?.find(row=>row.pageDirection==='later'),
    stop(){abort.abort();sync.dispose();},
  };
}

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
