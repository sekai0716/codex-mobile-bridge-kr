const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(require.resolve('../shared/web/channel-link.js'), 'utf8');

const lan='http://192.168.1.10:8788',pub='https://test.example',other='https://temporary.example';
function fixture(menu={current:pub,rows:[{url:pub}],mode:'auto',localNetwork:false}, fetcher=async()=>new Response('{}')) {
  let now = 0;
  const calls = [], timers = new Map();
  const window = new EventTarget();
  const document = new EventTarget();
  document.documentElement = {classList:{toggle(){}}};
  window.fetch = fetcher;
  window.prompt = (_, action) => {
    if(action==='read')return JSON.stringify(menu);
    calls.push(action);
    if(action.startsWith('verify:'))return 'started';
    return action.startsWith('ready:')?'accepted':'ok';
  };
  let serial = 0;
  vm.runInNewContext(source, {window, document, location:new URL(menu.current),
    performance:{now:()=>now}, setTimeout:(fn,ms)=>{timers.set(++serial,{fn,at:now+ms});return serial;},
    clearTimeout:id=>timers.delete(id), URL, Request, Response, Headers, Event, DOMException, AbortController, ReadableStream, Uint8Array, csrf:'fixture'});
  function advance(ms) {
    now += ms;
    for (const [id, t] of timers) if (now>=t.at) {timers.delete(id);t.fn();}
  }
  return {link:window.BridgeChannelLink, window, calls, advance};
}

test('network changes verify only the current route and debounce an unconfirmed failure', () => {
  const {link,calls,advance} = fixture();
  link.check();link.check();link.result(1,true);
  link.check();link.result(2,false);link.check();
  assert.deepEqual(calls,['verify:1','verify:2']);
  advance(1200);link.result(3,true);
  assert.equal(link.down,false);
  assert.deepEqual(calls,['verify:1','verify:2','verify:3']);
});

test('confirmed outage opens one incident, backs off, and ignores late probe completions', () => {
  const {link,calls,advance} = fixture();
  link.check();link.result(1,false);advance(1200);link.result(2,false);
  assert.equal(link.down,true);
  link.result(1,true);assert.equal(link.down,true);
  advance(6000);link.result(3,false);
  assert.deepEqual(calls.filter(v=>!v.startsWith('verify:')),['unreachable']);
  advance(12000);link.result(4,true);
  assert.equal(link.down,false);
  advance(60000);
  assert.equal(calls.at(-1),'verify:4');
});

test('on a healthy public route only an enabled LAN is considered on Wi-Fi; manual mode stays put',()=>{
  const menu={current:pub,rows:[{url:other},{url:lan},{url:pub}],mode:'auto',localNetwork:false};
  const {link,calls}=fixture(menu);
  link.check();link.result(1,true);
  menu.localNetwork=true;link.check('network');link.result(2,true);
  link.check('tick');link.result(3,true);
  menu.mode='manual';link.check('network');link.result(4,true);
  menu.mode='auto';menu.rows=menu.rows.filter(x=>x.url!==lan);
  link.check('network');link.result(5,true);
  assert.deepEqual(calls.filter(v=>!v.startsWith('verify:')),['prefer:'+JSON.stringify([lan])]);
});

test('on confirmed loss only a LAN can fail over to another public address',()=>{
  for(const [current,localNetwork,expected] of [[lan,false,[other,pub]],[pub,false,[]],[pub,true,[lan]]]){
    const {link,calls,advance}=fixture({current,localNetwork,mode:'auto',rows:[other,lan,pub].map(url=>({url}))});
    link.check();link.result(1,false);advance(1200);link.result(2,false);
    assert.equal(calls.at(-1),expected.length?'outage:'+JSON.stringify(expected):'unreachable');
  }
});

test('successful foreground traffic suppresses a redundant timer proof but never a network-change check',async()=>{
  const {link,window,calls,advance}=fixture();link.start();link.check();link.result(1,true);
  advance(29000);await window.fetch(pub+'/api/sessions');link.check('tick');
  assert.deepEqual(calls.filter(v=>v.startsWith('verify:')),['verify:1']);link.check('network');
  assert.equal(calls.at(-1),'verify:2');link.result(2,true);
  advance(90000);await window.fetch(pub+'/api/sessions');link.check('tick');
  assert.equal(calls.at(-1),'verify:3');
});


test('successful protected GET or POST heals a false outage and enables LAN preference without reload', async()=>{
  for(const method of ['GET','POST']) {
    const menu={current:pub,rows:[{url:pub},{url:lan}],mode:'auto',localNetwork:false};
    const {link,window,calls,advance}=fixture(menu);link.start();
    link.check();link.result(1,false);advance(1200);link.result(2,false);
    assert.equal(link.down,true);menu.localNetwork=true;
    await window.fetch(pub+'/api/sessions', {method});
    assert.equal(link.down,false);
    assert.ok(calls.some(v=>v.startsWith('traffic:')));
    assert.ok(calls.includes('prefer:'+JSON.stringify([lan])));
  }
});
test('traffic invalidates older proof failure and public or rejected responses never heal an outage',async()=>{
  const f=fixture();f.link.start();f.link.check();await f.window.fetch(pub+'/api/sessions');
  f.link.result(1,false);f.advance(1200);assert.equal(f.calls.filter(v=>v.startsWith('verify:')).length,1);
  for(const [path,status] of [['auth',200],['connection/prove',200],['login',200],['pair',200],['sessions',401],['sessions',503]]){
    const {link,window,advance}=fixture(undefined,async()=>new Response('{}',{status}));link.start();
    link.check();link.result(1,false);advance(1200);link.result(2,false);
    await window.fetch(pub+'/api/'+path);assert.equal(link.down,true,path+' '+status);
  }
});

const settled=()=>new Promise(resolve=>setImmediate(resolve));
function openPeer(f,next,nonce){
  const messages=[],popup={closed:false,close(){this.closed=true;}};
  const port={postMessage:m=>messages.push(m),close(){}};
  f.window.open=()=>popup;
  f.link.prepare(next,nonce,'device');
  f.window.dispatchEvent(Object.assign(new Event('message'),{origin:next,source:popup,
    data:{kind:'bridge-route-ready',nonce,csrf:'fixture'},ports:[port]}));
  return {messages,popup,reply(data){port.onmessage({target:port,data});}};
}

test('changing route expires an unanswered write without posting its payload a second time',async()=>{
  const f=fixture();f.link.start();
  const prior=openPeer(f,lan,'initial');
  const read=f.window.fetch(pub+'/api/sessions');
  const write=f.window.fetch(pub+'/api/sessions/send',{method:'POST',headers:{'Content-Type':'application/json'},body:'{"id":"original"}'});
  const cancelled=assert.rejects(read,{name:'AbortError'});
  const unconfirmed=assert.rejects(write,{code:'bridge_route_write_unconfirmed'});
  await settled();
  const next=openPeer(f,other,'replacement');
  await cancelled;
  assert.equal(prior.popup.closed,false,'await an existing response briefly');
  f.advance(2000);await unconfirmed;
  assert.deepEqual(prior.messages.filter(m=>m.type==='fetch').map(m=>m.method),['GET','POST']);
  assert.equal(next.messages.length,0,'a write is never replayed on the replacement route');
  assert.equal(prior.popup.closed,true,'a retired peer with no live requests is closed');
});

test('a peer that stops streaming a response releases the caller after its read deadline',async()=>{
  const f=fixture();f.link.start();const peer=openPeer(f,lan,'initial');
  const fetching=f.window.fetch(pub+'/api/sessions');
  const [{id}]=peer.messages;
  peer.reply({id,type:'head',status:200,headers:[],body:true});
  const body=(await fetching).json();
  const timeout=assert.rejects(body,/Gateway response timed out/);
  await settled();
  assert.ok(peer.messages.some(m=>m.id===id&&m.type==='pull'));
  f.advance(30000);await timeout;
  assert.ok(peer.messages.some(m=>m.id===id&&m.type==='abort'));
  peer.reply({id,type:'end'});
});

test('an unanswered JSON write expires even if the route remains selected',async()=>{
  const f=fixture();f.link.start();const peer=openPeer(f,lan,'initial');
  const write=f.window.fetch(pub+'/api/sessions/send',{method:'POST',headers:{'Content-Type':'application/json'},body:'{"id":"original"}'});
  const failed=assert.rejects(write,{code:'bridge_route_write_unconfirmed'});
  await settled();
  const [{id}]=peer.messages;
  f.advance(45000);await failed;
  assert.deepEqual(peer.messages.map(m=>[m.id,m.type]),[[id,'fetch'],[id,'abort']]);
  const upload=f.window.fetch(pub+'/api/sessions/uploads',{method:'POST',headers:{'Content-Type':'application/octet-stream'},body:'fixture bytes'});
  await settled();
  const binary=peer.messages.at(-1);
  f.advance(45000);
  assert.equal(peer.messages.at(-1),binary,'allow a slower file transfer on the current route');
  peer.reply({id:binary.id,type:'head',status:204,headers:[],body:false});
  assert.equal((await upload).status,204);
});

test('an acknowledged old-route write is still accepted during the transition',async()=>{
  const f=fixture();f.link.start();const prior=openPeer(f,lan,'initial');
  const write=f.window.fetch(pub+'/api/sessions/send',{method:'POST',body:'{}'});
  await settled();
  const [{id}]=prior.messages;
  const next=openPeer(f,other,'replacement');
  prior.reply({id,type:'head',status:204,headers:[],body:false});
  assert.equal((await write).status,204);
  f.advance(2000);
  assert.equal(next.messages.length,0);assert.equal(prior.popup.closed,true);
});
