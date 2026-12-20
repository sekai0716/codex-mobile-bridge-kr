'use strict';
const test=require('node:test'),assert=require('node:assert/strict'),vm=require('node:vm'),fs=require('node:fs'),path=require('node:path');
const {SessionActivity}=require('../web/features/chat/activity.js');
const storage=()=>{const values=new Map();return {getItem:k=>values.get(k),setItem:(k,v)=>values.set(k,v),removeItem:k=>values.delete(k)};};
const status=(id,host,state,turn='one',result=state==='active'?'inProgress':'completed')=>({id,host,connected:true,status:state,turnId:turn,turnStatus:result});

test('concurrent host-qualified runs become unread completion badges and persist until viewed',()=>{
 const saved=storage(),a=new SessionActivity({storage:saved});
 a.update([status('a','local','active'),status('a','remote','active')]);
 assert.equal(a.indicator('local|a').kind,'running');
 a.update([status('a','local','idle'),status('a','remote','active')]);
 assert.equal(a.indicator('local|a').kind,'completed');assert.equal(a.indicator('remote|a').kind,'running');
 const restored=new SessionActivity({storage:saved});assert.equal(restored.indicator('local|a').kind,'completed');
 restored.read('local|a');restored.update([status('a','local','idle')]);assert.equal(restored.indicator('local|a'),null);
 restored.update([status('a','local','idle','two')]);assert.equal(restored.indicator('local|a').kind,'completed');
});
test('initial history does not flood unread; offline is unknown and stopped/failed are not successes',()=>{
 const a=new SessionActivity({storage:storage()});
 a.update([status('a','local','idle')]);assert.equal(a.indicator('local|a'),null);
 a.update([status('a','local','active','two')]);a.update([{id:'a',host:'local',connected:false,status:'unknown'}]);assert.equal(a.indicator('local|a').kind,'unknown');
 a.update([status('a','local','idle','two','failed')]);assert.equal(a.indicator('local|a').kind,'ended');
 a.update([status('a','local','idle','three','interrupted')],'local|a');assert.equal(a.indicator('local|a'),null);
});
test('temporarily missing turn history does not resurrect a read completion',()=>{
 const a=new SessionActivity({storage:storage()});a.update([status('a','local','idle')]);
 a.update([{id:'a',host:'local',connected:true,status:'idle',turnId:null,turnStatus:null}]);
 a.update([status('a','local','idle')]);assert.equal(a.indicator('local|a'),null);
});
function fixture(globals={}){
 let count=0,thumbCalls=[],upload=async(key,id,file)=>({id,name:file.name,size:file.size,image:null});
 const calls=[],saved=storage(),events=new Map();
 const node=tag=>({tag,children:[],dataset:{},append(...values){this.children.push(...values);},replaceChildren(){this.children=[];},setAttribute(){},addEventListener(type,handler){(events.get(type)||events.set(type,new Set()).get(type)).add(handler);}});
 const root=node('div'),button=node('button'),input=node('input'),paste=node('textarea'),drop=node('form');
 const ctx=vm.createContext({document:{createElement:node},sessionStorage:saved,root,button,input,paste,drop,uuid:()=>String(++count),BridgeI18n:{t:v=>v},preview:(key,id)=>key+'/preview/'+id,thumbnail:async(key,id,f)=>{thumbCalls.push([key,id,f.name]);return {id,thumb:'image/webp',thumbWidth:6,thumbHeight:6};},upload:(...args)=>{calls.push(args);return upload(...args);},...globals});
 vm.runInContext(fs.readFileSync(path.join(__dirname,'../web/features/chat/attachments.js'),'utf8'),ctx);
 const panel=vm.runInContext('new ChatAttachments({root,button,input,upload,paste,drop,preview,thumbnail})',ctx);panel.open('local|one');
 return {panel,calls,saved,root,button,input,events,thumbCalls,setUpload:f=>upload=f};
}
const tick=()=>new Promise(setImmediate),file=(name,size=12)=>({name,size});
test('uploaded files use their body hyperlink once and keep a text fallback without a link',()=>{
 const make=tag=>({tag,dataset:{},children:[],append(...nodes){this.children.push(...nodes);}});
 const context=vm.createContext({window:{},BridgeI18n:{t:s=>s},document:{createElement:make,createTextNode:text=>({textContent:text})}});
 vm.runInContext(fs.readFileSync(path.join(__dirname,'../web/features/chat/attachments.js'),'utf8'),context);
 const render=vm.runInContext('renderChatAttachments',context);
 const body=make('article');body.querySelectorAll=()=>[{textContent:'notes.txt',dataset:{chatFilePath:'/uploads/notes.txt',chatFileName:'notes.txt'}}];
 render(body,[{type:'file',name:'notes.txt',path:'/uploads/notes.txt'}],{});
 assert.equal(body.children.length,0,'linked file has no duplicate plain caption');
 body.querySelectorAll=()=>[];render(body,[{type:'file',name:'notes.txt'}],{});
 assert.equal(body.children[0].children[0].children.at(-1).textContent,'notes.txt');
});
test('a same-name external link does not hide the uploaded file fallback',()=>{
 const make=tag=>({tag,dataset:{},children:[],append(...nodes){this.children.push(...nodes);}});
 const context=vm.createContext({window:{},BridgeI18n:{t:s=>s},document:{createElement:make,createTextNode:text=>({textContent:text})}});
 vm.runInContext(fs.readFileSync(path.join(__dirname,'../web/features/chat/attachments.js'),'utf8'),context);
 const body=make('article');body.querySelectorAll=()=>[{textContent:'notes.txt',dataset:{},getAttribute:()=> 'https://example.org/notes.txt'}];
 vm.runInContext('renderChatAttachments',context)(body,[{type:'file',name:'notes.txt',path:'/uploads/notes.txt'}],{});
 assert.equal(body.children[0].children[0].children.at(-1).textContent,'notes.txt');
});
test('removal, reset and a changed login cancel delayed retries without sending files in a different session',async t=>{
 const shell=fs.readFileSync(path.join(__dirname,'../web/shell/app.js'),'utf8');
 const source=shell.slice(shell.indexOf('async function uploadAttachment('),shell.indexOf('const attachments=new ChatAttachments'));
 for(const reason of ['reset','removed','login','chat'])await t.test(reason,async()=>{
  const calls=[],timers=[];
  const ctx=vm.createContext({window:{},csrf:'initial',draftGateway:'original',codexAccountRevision:0,codexDraftScope:null,sessionUrl:()=>'/upload',t:key=>key,
   setTimeout:fn=>timers.push(fn),fetch:async(_path,options)=>{
    calls.push([options.body.name,options.headers['X-CSRF-Token']]);
    if(calls.length===1)throw TypeError('network');
    return {ok:true,json:async()=>({})};
   }});
  const upload=vm.runInContext(source+'\nuploadAttachmentWithRetry',ctx);
  const ui=fixture({AbortController});ui.setUpload(upload);
  ui.panel.captureUploadScope=ctx.captureUploadScope;
  ui.panel.add(['reset','login'].includes(reason)?[file('first'),file('second')]:[file('first')]);
  await tick();
  assert.equal(timers.length,1);
  if(reason==='reset')ui.panel.reset();
  if(reason==='removed')ui.panel.clear('local|one',ui.panel.ids());
  if(reason==='login'){ctx.csrf='other';ctx.draftGateway='changed';}
  if(reason==='chat')ui.panel.open('local|another');
  timers.shift()();await tick();
  assert.equal(ui.calls.length,1);
  assert.deepEqual(calls,Array(reason==='chat'?2:1).fill(['first','initial']));
  if(reason==='login')assert.deepEqual([...ui.panel.rows].map(row=>row.status),['failed','failed']);
 });
});

test('adding another file after an identity change never adopts pending rows from an earlier batch',async t=>{
 const shell=fs.readFileSync(path.join(__dirname,'../web/shell/app.js'),'utf8');
 const source=shell.slice(shell.indexOf('async function uploadAttachment('),shell.indexOf('const attachments=new ChatAttachments'));
 for(const reason of ['account','draftAccount','login','rebindThenNavigate','same'])await t.test(reason,async()=>{
  const calls=[],timers=[];
  const ctx=vm.createContext({window:{},csrf:'initial',draftGateway:'original',codexAccountRevision:0,
   codexDraftScope:{account:'original'},chatKey:()=>'local|one',sessionUrl:()=>'/upload',t:key=>key,
   setTimeout:fn=>timers.push(fn),fetch:async(_path,options)=>{
    calls.push(options.body.name);
    if(calls.length===1)throw TypeError('network');
    return {ok:true,json:async()=>({})};
   }});
  const ui=fixture({AbortController});
  ui.setUpload(vm.runInContext(source+'\nuploadAttachmentWithRetry',ctx));
  ui.panel.captureUploadScope=ctx.captureUploadScope;
  const bind=shell.slice(shell.indexOf('function bindCodexDraft(view){'),shell.indexOf('  if(!account&&codexDraftScope)'));
  ctx.attachments=ui.panel;ctx.currentId='one';
  const bindAccount=vm.runInContext(bind+'}\nbindCodexDraft',ctx);
  bindAccount({draftAccountIdentity:'original'});
  ui.panel.add([file('first'),file('second')]);await tick();
  if(reason==='account')ctx.codexAccountRevision++;
  if(reason==='draftAccount')ctx.codexDraftScope={account:'different'};
  if(reason==='rebindThenNavigate'){
   bindAccount({draftAccountIdentity:'different'});
   ctx.codexDraftScope={account:'different'};
   ctx.chatKey=()=>'local|two';ui.panel.open('local|two');
  }
  if(reason==='login'){ctx.csrf='other';ctx.draftGateway='changed';}
  ui.panel.add([file('third')]);await tick();timers.shift()();await tick();
  if(reason==='same')assert.deepEqual([...calls].sort(),['first','first','second','third']);
  else{
   assert.deepEqual(calls,['first','third']);
   assert.ok(ui.panel.drafts.get('local|one').slice(0,2).every(row=>row.needsReselect&&!row.file));
  }
 });
});

test('thumbnail encoding cannot release a removed image or cross into a new login',async t=>{
 const shell=fs.readFileSync(path.join(__dirname,'../web/shell/app.js'),'utf8');
 const source=shell.slice(shell.indexOf('thumbnail:async(key,id,file'),shell.indexOf('},upload:uploadAttachmentWithRetry'))+'}';
 for(const reason of ['reset','login','chat'])await t.test(reason,async()=>{
  const calls=[],ui=fixture({AbortController});let finish;
  const ctx=vm.createContext({csrf:'initial',draftGateway:'original',attachments:ui.panel,sessionUrl:()=>'/upload',
   fetch:async(_,options)=>{calls.push(options.headers['X-CSRF-Token']);return {ok:true,json:async()=>({})};}});
  ui.panel.thumbnail=vm.runInContext('({'+source+'}).thumbnail',ctx);
  ctx.codexAccountRevision=0;ctx.codexDraftScope=null;
  ui.panel.captureUploadScope=vm.runInContext(shell.slice(shell.indexOf('function captureUploadScope'),shell.indexOf('async function uploadAttachmentWithRetry'))+'captureUploadScope',ctx);
  ui.panel.thumbnailBlob=()=>new Promise(resolve=>{finish=resolve;});
  ui.setUpload(async()=>({image:'image/png'}));
  ui.panel.add([file('image.png')]);await tick();
  if(reason==='reset')ui.panel.reset();
  if(reason==='login'){ctx.csrf='other';ctx.draftGateway='changed';}
  if(reason==='chat')ui.panel.open('local|another');
  finish({mime:'image/png',width:1,height:1,data:'PNG'});await tick();
  assert.deepEqual(calls,reason==='chat'?['initial']:[]);
 });
});

test('multi-select uploads independently and switching chats preserves host-scoped drafts',async()=>{
 const ui=fixture();ui.panel.add([file('a.txt'),file('photo.png')]);await tick();
 assert.equal(ui.calls.length,2);assert.equal(ui.panel.ready(),true);assert.equal(ui.panel.ids().length,2);
 ui.panel.open('remote|one');assert.equal(ui.panel.ids().length,0);ui.panel.add([file('remote.txt')]);await tick();
 ui.panel.open('local|one');assert.equal(ui.panel.rows[0].name,'a.txt');assert.equal(ui.panel.rows[1].name,'photo.png');
 assert.equal(ui.calls[2][0],'remote|one');
});
test('a stalled optional thumbnail cannot block message readiness or another attachment',async()=>{
 let finish;
 const ui=fixture({thumbnail:()=>new Promise(resolve=>{finish=resolve;})});
 ui.setUpload(async(_key,id,file)=>({id,name:file.name,size:file.size,image:file.name.endsWith('.png')}));
 ui.panel.add([file('image.png'),file('continued.txt')]);await tick();
 assert.equal(ui.calls.length,2);assert.equal(ui.panel.ready(),true);
 ui.panel.reset();finish({mime:'image/webp',thumbWidth:6});await tick();
 assert.equal(ui.panel.rows.length,0);
});
test('failed uploads block send and retry keeps the same attachment id',async()=>{
 const ui=fixture();ui.setUpload(()=>{throw Error('offline');});ui.panel.add([file('a.txt')]);await tick();
 assert.equal(ui.panel.ready(),false);assert.equal(ui.panel.rows[0].status,'failed');
 ui.setUpload(async(key,id,file)=>({id,name:file.name,size:file.size}));
 const card=ui.root.children[0];card.children.find(n=>n.tag==='button'&&n.textContent==='重试').onclick();await tick();
 assert.equal(ui.calls[0][1],ui.calls[1][1]);assert.equal(ui.panel.ready(),true);
});
test('removing a pending upload or logging out prevents delayed results restoring the draft',async()=>{
 const ui=fixture();let finish;ui.setUpload(()=>new Promise(r=>finish=r));ui.panel.add([file('a.txt')]);
 const id=ui.panel.ids()[0];ui.root.children[0].children.at(-1).onclick();finish({id,name:'a.txt',size:12});await tick();assert.equal(ui.panel.rows.length,0);
 ui.panel.add([file('b.txt')]);ui.panel.reset();finish({id:'2',name:'b.txt',size:12});await tick();assert.equal(ui.panel.rows.length,0);
 assert.equal(ui.saved.getItem('attachments:local|one'),'[]');
});

test('only a failed upload keeps its source for retry and a removed upload never starts a thumbnail',async()=>{
 const {File}=require('node:buffer'),source=new File(['data'],'sample.png');
 const ui=fixture({File,URL});ui.setUpload(async()=>{throw Error('offline');});
 ui.panel.add([source]);await tick();
 const row=ui.panel.rows[0];assert.equal(row.file,source);assert.equal(row.objectUrl,undefined);
 ui.setUpload(async(key,id)=>({id,image:'image/png'}));
 ui.root.children[0].children.find(node=>node.textContent==='重试').onclick();await tick();
 assert.equal(row.file,undefined);assert.equal(row.objectUrl,undefined);assert.equal(row.status,'ready');
 const thumbCount=ui.thumbCalls.length;let resolve;
 ui.setUpload(()=>new Promise(done=>{resolve=done;}));ui.panel.add([source]);
 const pending=ui.panel.rows[1];ui.panel.restoreDraftRows([row]);
 assert.equal(pending.file,undefined);resolve({id:pending.id,image:'image/png'});await tick();
 assert.equal(ui.thumbCalls.length,thumbCount);assert.equal(ui.panel.rows.length,1);
});

test('local-only image previews survive draft switching and release their URL on every removal path',async t=>{
 const {File,resolveObjectURL}=require('node:buffer'),urls=[];
 t.after(()=>urls.forEach(url=>URL.revokeObjectURL(url)));
 const ui=fixture({File,URL});ui.panel.preview=null;
 ui.setUpload(async(key,id)=>({id,image:'image/png'}));
 for(const remove of [
   ()=>ui.root.children[0].children.at(-1).onclick(),
   row=>ui.panel.clear('local|one',[row.id]),
   ()=>ui.panel.restoreDraftRows([]),
   ()=>ui.panel.forget(()=>true),
   ()=>ui.panel.reset(),
 ]){
   ui.panel.open('local|one');ui.panel.add([new File(['data'],'sample.png')]);await tick();
   const row=ui.panel.rows[0],url=row.objectUrl;urls.push(url);
   ui.panel.open('remote|one');assert.equal(resolveObjectURL(url).size,4);ui.panel.open('local|one');
   ui.panel.restoreDraftRows(ui.panel.draftRows());assert.equal(ui.root.children[0].children[0].src,url);
   remove(row);assert.equal(resolveObjectURL(url),undefined);assert.equal(row.file,undefined);
 }
});

test('thumbnail decoding releases the input before encoding and on decode or draw failure',async()=>{
 const {File,resolveObjectURL}=require('node:buffer'),input=new File(['data'],'sample.png');
 let failDecode=false,url,closed=0;
 const canvas={getContext:()=>({drawImage(){}}),convertToBlob:async({type})=>new Blob([],{type})};
 const fallback=fixture({URL,document:{createElement:()=>canvas},Image:class {
   naturalWidth=1280;naturalHeight=640;
   set src(value){url=value;queueMicrotask(()=>failDecode?this.onerror():this.onload());}
 }}).panel;
 const thumb=await fallback.thumbnailBlob(input);
 assert.equal(thumb.width,640);assert.equal(thumb.height,320);assert.equal(resolveObjectURL(url),undefined);
 failDecode=true;await assert.rejects(()=>fallback.thumbnailBlob(input),/디코딩/);assert.equal(resolveObjectURL(url),undefined);
 const bitmap=fixture({document:{createElement:()=>canvas},createImageBitmap:async()=>({width:2,height:2,close(){closed++;}})}).panel;
 canvas.convertToBlob=async()=>{assert.equal(closed,1);throw Error('encode');};
 await assert.rejects(()=>bitmap.thumbnailBlob(input),/encode/);
 canvas.getContext=()=>({drawImage(){throw Error('draw');}});
 await assert.rejects(()=>bitmap.thumbnailBlob(input),/draw/);assert.equal(closed,2);
});
test('invalid files and excess count reject the selection, and send lock prevents changes',async()=>{
 const ui=fixture();ui.panel.add([file('empty',0)]);assert.equal(ui.calls.length,0);
 ui.panel.add(Array.from({length:11},(_,i)=>file(String(i))));assert.equal(ui.calls.length,0);
 ui.panel.add([file('ok')]);await tick();ui.panel.setLocked(true);ui.panel.add([file('other')]);assert.equal(ui.calls.length,1);assert.equal(ui.button.disabled,true);
 ui.panel.clear('local|one',ui.panel.ids());assert.equal(ui.panel.rows.length,0);
});

test('attachments over 20 MiB and total over 100 MiB retain their original files and IDs',async()=>{
 const ui=fixture(),files=[file('large-a.bin',101*1024*1024),file('large-b.bin',102*1024*1024)];
 ui.panel.add(files);await tick();
 assert.equal(ui.calls.length,2);assert.equal(ui.panel.rows.length,2);assert.equal(ui.panel.ready(),true);
 assert.deepEqual(Array.from(ui.panel.rows,row=>row.size),files.map(row=>row.size));
 assert.equal(new Set(ui.panel.ids()).size,2);
});

test('pasted and dropped images upload, preview through authenticated endpoint, and are removable',async()=>{
 const ui=fixture();
 ui.setUpload(async(key,id,f)=>({id,name:f.name,size:f.size,image:'image/png'}));
 const paste={clipboardData:{files:[file('pasted.png')]},preventDefault(){this.prevented=true}};
 ui.events.get('paste').forEach(handler=>handler(paste));
 await tick();
 assert.equal(paste.prevented,true);assert.equal(ui.calls.length,1);assert.equal(ui.thumbCalls.length,1);
 let card=ui.root.children[0];assert.equal(card.children.find(n=>n.tag==='img').src,'local|one/preview/'+ui.panel.ids()[0]);
 const drop={dataTransfer:{files:[file('dropped.png')]},preventDefault(){this.prevented=true}};
 ui.events.get('drop').forEach(handler=>handler(drop));await tick();
 assert.equal(drop.prevented,true);assert.equal(ui.calls.length,2);assert.equal(ui.panel.ids().length,2);
 const remove=ui.root.children[0].children.at(-1);remove.onclick();
 assert.equal(ui.panel.ids().length,1);assert.equal(ui.root.children[0].children.some(n=>n.tag==='img'),true);
});

test('asynchronous historical baseline is not a new completion, observed running still is',()=>{
 const a=new SessionActivity({storage:storage()});
 a.update([{id:'a',host:'claude',connected:true,status:'idle'}]);
 a.update([status('a','claude','idle','old')]);assert.equal(a.indicator('claude|a'),null);
 a.update([status('a','claude','active','old')]);a.update([status('a','claude','idle','new')]);assert.equal(a.indicator('claude|a').kind,'completed');
 a.update([{id:'a',host:'claude',connected:false,status:'idle'}]);assert.equal(a.indicator('claude|a').kind,'unknown');
});

test('host references keep structured identity without uploading, survive reload and stay chat-scoped',()=>{
 const ui=fixture(),info={path:'중국어/file.txt',absolutePath:'D:\\project\\중국어\\file.txt',name:'file.txt',size:900*1024*1024,kind:'file'};
 assert.equal(ui.panel.addReference(info),true);assert.equal(ui.calls.length,0);assert.equal(ui.panel.ids().length,0);
 assert.deepEqual(JSON.parse(JSON.stringify(ui.panel.references())),[{path:info.path,absolutePath:info.absolutePath}]);
 const id=ui.panel.rows[0].id;assert.equal(ui.panel.addReference(info),true);assert.equal(ui.panel.rows.length,1);
 ui.panel.open('other|chat');assert.equal(ui.panel.references().length,0);ui.panel.open('local|one');assert.equal(ui.panel.references().length,1);
 ui.panel.drafts.clear();ui.panel.open('local|one');assert.equal(ui.panel.rows[0].id,id);
 ui.panel.setLocked(true);assert.equal(ui.panel.addReference({...info,path:'elsewhere'}),false);
 ui.panel.clear('local|one',[id]);assert.equal(ui.panel.references().length,0);
});


test('large host references do not consume upload bytes; upload capability does not disable references',async()=>{
 const ui=fixture(),info={path:'data.bin',absolutePath:'/project/data.bin',name:'data.bin',size:900*1024*1024,kind:'file'};
 ui.panel.canUpload=()=>false;assert.equal(ui.panel.addReference(info),true);
 ui.panel.add([file('blocked.png')]);assert.equal(ui.calls.length,0);
 ui.panel.canUpload=()=>true;ui.panel.add([file('photo.png')]);await tick();
 assert.equal(ui.calls.length,1);assert.equal(ui.panel.references().length,1);assert.equal(ui.panel.ids().length,1);
});

test('an add menu without upload capability cannot retry a failed attachment',()=>{
 const ui=fixture();ui.panel.rows.push({id:'failed',name:'old.png',size:5,status:'failed',error:'failed'});
 ui.panel.canUpload=()=>false;ui.panel.render();
 const retry=ui.root.children[0].children.find(n=>n.textContent==='重试');
 assert.equal(retry.disabled,true);retry.onclick();assert.equal(ui.calls.length,0);assert.equal(ui.panel.rows[0].status,'failed');
});
