'use strict';
const assert=require('node:assert/strict');
const fs=require('node:fs');
const test=require('node:test');
const vm=require('node:vm');

const source=fs.readFileSync(require.resolve('../web/features/chat/timeline.js'),'utf8');
const attempt='11111111-1111-4111-8111-111111111111';

function fixture(){
  let now=0,id=0,current=true,authorized=true;
  const frames=new Map(),timers=new Map(),reports=[];
  const window=Object.assign(new EventTarget(),{innerWidth:700,innerHeight:600});
  const document=Object.assign(new EventTarget(),{hidden:false});
  const ctx=vm.createContext({window,document,navigator:{onLine:true},Node:{DOCUMENT_POSITION_FOLLOWING:4},performance:{now:()=>now},
    requestAnimationFrame(fn){frames.set(++id,fn);return id;},cancelAnimationFrame:key=>frames.delete(key),
    setTimeout(fn,delay){timers.set(++id,{fn,time:now+delay});return id;},clearTimeout:key=>timers.delete(key)});
  const ChatSendRender=vm.runInContext(source+'\nChatSendRender',ctx);
  const rect=(top=10)=>({left:10,right:100,top,bottom:top+30,width:90,height:30});
  const node=(top=10)=>({isConnected:true,checkVisibility:()=>true,getBoundingClientRect:()=>rect(top),closest:()=>null});
  const timeline={abort:new AbortController(),active:()=>true,rowVisible:row=>row.kind!=='reasoning',
    syncTarget:{authorized:()=>authorized},rows:new Map(),nodes:new Map(),
    viewport:{contains:child=>!!child.isConnected,getBoundingClientRect:()=>({left:0,top:0,right:600,bottom:480})}};
  const render=new ChatSendRender(timeline);
  return {node,timeline,render,document,reports,current(value){current=value;},authorize(value){authorized=value;},
    begin(action='send'){return render.begin({attempt,action,requestId:'exact-id',startedAt:now,current:()=>current,
      report:payload=>reports.push(JSON.parse(JSON.stringify(payload)))});},
    row(row,element=node()){
      timeline.rows.set(row.key,{row});timeline.nodes.set(row.key,{node:element});render.schedule();
    },
    frame(){now+=16;const pending=[...frames.values()];frames.clear();for(const tick of pending)tick();},
    advance(ms){now+=ms;for(const [key,timer] of timers)if(timer.time<=now){timers.delete(key);timer.fn();}}};
}

const user=(key,turnId,order,requestId)=>({key,turnId,order,requestId,role:'user',kind:'userMessage',originalQuestion:true,text:'identical text'});
const work=(key,turnId,order)=>({key,turnId,order,role:'activity',kind:'commandExecution',text:'private data'});

test('only the exact user row and later same-turn work are recorded on their second visible frame',()=>{
  const f=fixture();
  f.row(user('known','old-turn',0,'exact-id'));
  const trace=f.begin();
  f.row(user('unrelated','elsewhere',2,'another-request'));
  f.row(work('older-response','old-turn',5));
  f.frame();f.frame();assert.deepEqual(f.reports,[]);
  f.row(user('native','right-turn',6,'exact-id'));
  f.row(work('before-input','right-turn',4));
  f.frame();assert.deepEqual(f.reports,[]);
  f.frame();assert.equal(f.reports[0].event,'message');
  trace.response('accepted','right-turn');
  f.row(work('different-turn','old-turn',7));
  f.frame();f.frame();assert.deepEqual(f.reports.map(row=>row.event),['message','response']);
  const tool=f.node(650),summary=f.node();tool.closest=()=>({firstElementChild:summary});
  f.row(work('right-command','right-turn',8),tool);
  f.frame();assert.equal(f.reports.length,2);
  f.frame();
  assert.deepEqual(f.reports.map(row=>row.event),['message','response','activity']);
  for(const row of f.reports){
    assert.deepEqual(Object.keys(row).sort(),['action','attempt','elapsedMs','event',...(row.event==='response'?['result']:[])].sort());
    assert.equal(row.attempt,attempt);
    assert.ok(Number.isInteger(row.elapsedMs));
  }
  assert.equal(f.render.attempts.size,0);
});

test('only a normal accepted send can fall back to the official turn input',()=>{
  for(const action of ['send','queue','steer','queue-send']){
    const f=fixture(),trace=f.begin(action);
    trace.response('accepted','provided-turn');
    f.row(user('another-id','provided-turn',0,'other-id'));
    f.frame();f.frame();assert.deepEqual(f.reports.map(row=>row.event),['response']);
    f.row(user('official','provided-turn',1));
    f.row(work('its-work','provided-turn',2));
    f.frame();f.frame();
    assert.deepEqual(f.reports.map(row=>row.event),action==='send'?['response','message','activity']:['response']);
    f.render.dispose();
  }
});

test('only a visible summary backed by a same-turn process descriptor reports collapsed work',()=>{
  const f=fixture(),trace=f.begin(),input=f.node(),summary=f.node();
  input.compareDocumentPosition=()=>4;
  f.timeline.findNode=key=>key==='turn-completion:new-turn'?summary:null;
  f.timeline.sync={processes:new Map()};
  const pager={...work('pager','new-turn',2),kind:'syncProcessPage',processKey:'process-id'};
  summary.__chatTurn={rows:[{key:pager.key,row:pager}]};
  trace.response('accepted','new-turn');
  f.row(user('source','new-turn',1,'exact-id'),input);
  f.row(pager,f.node());
  f.frame();f.frame();
  assert.deepEqual(f.reports.map(row=>row.event),['response','message']);
  f.timeline.sync.processes.set('process-id',{cursor:'verified-process'});
  f.render.schedule();
  f.frame();f.frame();
  assert.deepEqual(f.reports.map(row=>row.event),['response','message','activity']);
});

test('a queued result is measured only from its rendered queue card and remains eligible after 30 seconds',()=>{
  const f=fixture(),trace=f.begin('queue');
  trace.response('queued');
  f.render.queueRow('unrelated-id',f.node());
  f.render.queueRow('exact-id',f.node(660));
  f.frame();f.frame();
  f.advance(50000);
  assert.deepEqual(f.reports.map(row=>row.event),['response']);
  f.render.queueRow('exact-id',f.node());
  f.frame();f.frame();
  assert.deepEqual(f.reports.map(row=>row.event),['response','queued']);
  assert.equal(f.render.attempts.size,0);
  assert.ok(f.reports[1].elapsedMs>=50000);
});

test('expiration reports a missing frame only while visible and authorized',()=>{
  for(const changed of ['none','hidden','account','authorization','disposed']){
    const f=fixture(),trace=f.begin();
    trace.response('accepted','new-turn');
    f.row(user('outside-pane','new-turn',1,'exact-id'),f.node(550));
    f.frame();f.frame();f.advance(60000);
    assert.deepEqual(f.reports.map(row=>row.event),['response']);
    if(changed==='hidden'){f.document.hidden=true;f.document.dispatchEvent(new Event('visibilitychange'));}
    if(changed==='account')f.current(false);
    if(changed==='authorization')f.authorize(false);
    if(changed==='disposed')f.render.dispose();
    f.advance(60000);
    assert.deepEqual(f.reports.map(row=>row.event),changed==='none'?['response','timeout']:['response']);
    assert.equal(f.render.attempts.size,0);
  }
});
