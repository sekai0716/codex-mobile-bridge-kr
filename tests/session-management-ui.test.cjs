'use strict';
const test=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm'),path=require('node:path');
const source=fs.readFileSync(path.join(__dirname,'../web/shell/app.js'),'utf8');
const code=source.slice(source.indexOf('function knownChatTitle('),source.indexOf('async function loadList('));
function fixture(){
 const nodes=new Map(),timers=new Map(),requests=[],dialogs=[],copies=[];let timer=0;
 const node=(tag='',cls='',textContent='')=>({tag,cls,textContent,dataset:{},classList:{add(){}},children:[],events:{},scrollTop:0,isConnected:true,append(...items){this.children.push(...items);},replaceChildren(...items){this.children=items;},addEventListener(name,run){this.events[name]=run;},setAttribute(){},focus(){this.focused=true;},showModal(){this.open=true;},close(){this.open=false;this.events.close?.();},remove(){this.isConnected=false;}});
 const $=id=>{if(!nodes.has(id))nodes.set(id,node());return nodes.get(id);};$('list-mode').value='recent';
 const context=vm.createContext({CliConnectionsPanel:class{constructor(options){this.options=options;}open(target){requests.push({action:'cli-connections-open',target,currentClient:this.options.currentClient()});}},$,el:node,window:{BridgeSessionLinks:{text:identity=>'codex://threads/'+identity.id}},document:{body:{append:box=>dialogs.push(box)}},SessionMenu:class{constructor(){}bind(button,context){button.menuContext=context;}},
   BridgeClipboard:{copyWithFeedback:async(get,item)=>{if(item.disabled)return;copies.push(get());}},BridgeI18n:{locale:()=> 'en-US'},t:s=>s,localStorage:{getItem(){return null;},setItem(){}},
   workbench:{},threadLookup:null,listIdentity:'gateway',csrf:'token',clientNavigation:{provider:'codex',clients:[]},state:null,listRows:[],currentId:null,currentHost:'local',listHasMore:false,listRenderStamp:'',listComplete:true,listReadFinished:true,availableSources:[],
   renderActivity(){},sessionAccess:v=>({canConfigure:true,canEditMessages:true,...v}),sourceLabel:()=> 'APP',chatListTime:()=>'',toast(){},pinRow:row=>row,sessionPins:{value:(_identity,pinned)=>!!pinned,set(identity,pinned){requests.push({url:`/${identity.host}/${identity.id}/pin`,body:{pinned}});}},desktopSessions:{refresh:async()=>{}},openChat:async()=>{},
   setTimeout:fn=>{timers.set(++timer,fn);return timer;},clearTimeout:id=>timers.delete(id),uuid:()=> 'request-id',
   api:async(url,body)=>{requests.push({url,body});return {status:'confirmed'};},sessionUrl:(id,action,host)=>`/${host}/${id}/${action}`,loadList:async()=>{}});
 context.ClientIdentity=require('../web/features/clients/client-lifecycle.js').ClientIdentity;context.URLSearchParams=URLSearchParams;
 vm.runInContext(fs.readFileSync(path.join(__dirname,'../web/features/clients/desktop-sessions.js'),'utf8'),context);
 vm.runInContext(code,context);
 const row=(id,recency,pinned=false)=>({id,host:'local',title:id,projectKey:'p',projectName:'Project',hostLabel:'Local',recency,bridgePinned:pinned,access:{}});
 return {context,$,node,row,requests,dialogs,copies,fireTimers(){const work=[...timers.values()];timers.clear();work.forEach(fn=>fn());}};
}
test('untitled rows localize only the fallback and leave editable names and stored rows intact',()=>{
 const ui=fixture(),i18n=require('../web/shared/i18n.js');
 const row={...ui.row('untitled',1),title:'未命名聊天'},legacy={...ui.row('legacy',2),title:'이름없는 채팅'};
 const named={...ui.row('named',3),title:'未命名聊天',name:'未命名聊天'};
 const chinese={...ui.row('custom',4),title:'设置'};
 const stored={...ui.row('stored',5),title:'이름없는 채팅',titleIsDefault:false};
 const explicit={...ui.row('stored-cn',6),title:'未命名聊天',titleIsDefault:false};
 ui.context.listRows=[row,legacy,named,chinese,stored,explicit];
 for(const [lang,label] of [['ko','제목 없는 채팅'],['en','Untitled chat'],['zh','未命名聊天']]){
   ui.context.t=key=>i18n.translateTo(key,lang);ui.context.BridgeI18n.locale=()=>lang;
   ui.context.renderList();
   assert.deepEqual(ui.$('sessions').children.map(item=>item.children[0].textContent),['未命名聊天','이름없는 채팅','设置','未命名聊天',label,label]);
   ui.context.renderChatTitle(explicit);assert.equal(ui.$('chat-title').textContent,'未命名聊天');
   ui.context.renderChatTitle(stored);assert.equal(ui.$('chat-title').textContent,'이름없는 채팅');
   assert.equal(ui.context.sessionMenuContext(row).title,'');
   assert.equal(ui.context.sessionMenuContext(named).title,'未命名聊天');
   assert.equal(row.title,'未命名聊天');
 }
});
test('native organization preserves host and expected assignment and rejects stale authentication',async()=>{
 const ui=fixture(),chat={...ui.row('native',1),host:'remote'};
 const context=ui.context.sessionMenuContext(chat);
 await context.organization({kind:'project',targetId:'project-b',expectedId:'project-a'});
 assert.equal(ui.requests.at(-1).url,'/remote/native/organization');
 assert.equal(ui.requests.at(-1).body.expectedId,'project-a');
 ui.context.csrf='replacement';
 await assert.rejects(()=>context.organization(),/연결 또는 계정이 변경되었습니다\. 채팅 메뉴를 다시 엽니다\./);
 assert.equal(ui.requests.length,1);
});
test('recent sections sort pinned and unpinned independently; project grouping ignores pins',()=>{
 const ui=fixture();ui.context.listRows=[ui.row('recent',30),ui.row('old-pin',1,true),ui.row('new-pin',20,true),ui.row('older',2)];
 ui.context.renderList();const rows=ui.$('sessions').children;
 assert.deepEqual(rows.map(n=>n.dataset.id||n.textContent),['고정된 채팅','new-pin','old-pin','최근 채팅','recent','older']);
 ui.$('list-mode').value='project';ui.context.renderList();
 assert.deepEqual(ui.$('sessions').children[0].children.slice(1).map(n=>n.dataset.id),['recent','new-pin','older','old-pin']);
});
test('shared context preserves original host for pin, rename and archive',async()=>{
 const ui=fixture(),chat={...ui.row('a',1),host:'remote'};
 const menu=ui.context.sessionMenuContext(chat);
 await menu.pin(true);await menu.rename('New');await menu.archive();
 assert.equal(ui.requests[0].url,'/remote/a/pin');assert.equal(ui.requests[0].body.pinned,true);
 assert.equal(ui.requests[1].url,'/remote/a/rename');assert.equal(ui.requests[1].body.title,'New');
 assert.equal(ui.requests[2].url,'/remote/a/archive');assert.equal(ui.requests[2].body.disconnect,true);
 assert.equal(menu.nativeOrganization,true);
});
test('project groups put unassigned hosts last and preserve activity order within each group',()=>{
 const ui=fixture();ui.$('list-mode').value='project';
 ui.context.listRows=[
  {...ui.row('unassigned-new',100),projectKey:'local|unassigned',projectName:'분류되지 않음'},
  {...ui.row('assigned-old',5),projectKey:'local|project-a'},
  {...ui.row('remote-unassigned',90),host:'remote',projectKey:'remote|unassigned',projectName:'분류되지 않음'},
  {...ui.row('assigned-new',20),projectKey:'local|project-a'},
  {...ui.row('named-unassigned',30),projectKey:'local|named-project',projectName:'분류되지 않음'},
  {...ui.row('unassigned-old',1),projectKey:'local|unassigned',projectName:'분류되지 않음'}];
 ui.context.renderList();
 assert.deepEqual(ui.$('sessions').children.map(group=>group.children.slice(1).map(row=>row.dataset.id)),
  [['named-unassigned'],['assigned-new','assigned-old'],['unassigned-new','unassigned-old'],['remote-unassigned']]);
});
test('recent chat order continues to use activity when a chat is unassigned',()=>{
 const ui=fixture();ui.context.listRows=[ui.row('assigned',10),{...ui.row('unassigned',20),projectKey:'local|unassigned',projectName:'분류되지 않음'}];
 ui.context.renderList();
 assert.deepEqual(ui.$('sessions').children.map(row=>row.dataset.id),['unassigned','assigned']);
});
test('opaque provider IDs and archive capability stay isolated',async()=>{
 const ui=fixture(),chat={...ui.row('opaque/native-id',1),capabilities:{archive:true}};
 const menu=ui.context.sessionMenuContext(chat,'deepseek');
 assert.equal(typeof menu.rename,'function');assert.equal(menu.renameScope,'bridge');assert.equal(menu.fork,undefined);assert.equal(menu.nativeOrganization,true);assert.equal(menu.organizationScope,'bridge');
 await menu.archive();assert.equal(ui.requests[0].body.sessionId,chat.id);assert.equal(ui.requests[0].url,'/api/desktop-sessions/deepseek/archive');
 assert.equal(ui.context.sessionMenuContext({...chat,capabilities:{}},'claude').archive,undefined);
});
test('restoring an archived session never requests disconnect',async()=>{
 const ui=fixture();await ui.context.sessionMenuContext({...ui.row('a',1),archived:true}).archive();
 assert.equal(ui.requests[0].body.archived,false);assert.equal(ui.requests[0].body.disconnect,undefined);
});
test('account change invalidates a captured menu; read-only sources omit rename and fork',()=>{
 const ui=fixture(),menu=ui.context.sessionMenuContext(ui.row('a',1));assert.equal(menu.isCurrent(),true);
 ui.context.csrf='other';assert.equal(menu.isCurrent(),false);
 ui.context.sessionAccess=()=>({canConfigure:false,canEditMessages:false});
 const restricted=ui.context.sessionMenuContext(ui.row('a',1));assert.equal(restricted.rename,undefined);assert.equal(restricted.fork,undefined);
});
test('CLI network handler preserves local home request fields and never opens SSH account recovery',async()=>{
 for(const host of ['local','codex:'+ 'a'.repeat(32)]){
  const ui=fixture(),chat={...ui.row('cli-native',1),host,access:{source:'cli'}};
  const menu=ui.context.sessionMenuContext(chat),body={action:'force',confirmed:true,generation:'verified',operationId:null,requestId:'new-request'};
  await menu.cliNetwork(body);assert.equal(ui.requests[0].url,`/${host}/cli-native/cli-network`);assert.equal(ui.requests[0].body,body);assert.equal(ui.requests.length,1);
 }
 const ui=fixture();assert.equal(ui.context.sessionMenuContext({...ui.row('remote-cli',1),host:'ssh:fixture',access:{source:'cli'}}).cliNetwork,undefined);
});
test('CLI release settings capture the active Agent and session entry preserves its exact host and identity',()=>{
 const ui=fixture();ui.context.clientNavigation.provider='claude';ui.$('cli-connections-button').onclick();assert.equal(ui.requests[0].currentClient,'claude');assert.equal(ui.requests[0].target,undefined);
 const provider='claude:'+ 'a'.repeat(32),chat={...ui.row('same-session',1),host:'ssh:server',backend:'cli'};ui.context.sessionMenuContext(chat,provider).releaseCli();assert.equal(ui.requests[1].target.provider,provider);assert.equal(ui.requests[1].target.sessionId,'same-session');assert.equal(ui.requests[1].target.host,'ssh:server');
});
test('CLI network handler rejects changed authentication or navigation before and after a pending request',async()=>{
 for(const change of [c=>c.csrf='other',c=>c.listIdentity='other',c=>c.currentId='other',c=>c.currentHost='other',c=>c.clientNavigation.provider='claude']){
  const ui=fixture(),chat={...ui.row('cli-native',1),access:{source:'cli'}},menu=ui.context.sessionMenuContext(chat);let finish;
  ui.context.api=async(url,body,_signal,current)=>{ui.requests.push({url,body});assert.equal(current(),true);return new Promise(resolve=>finish=resolve);};
  const pending=menu.cliNetwork();change(ui.context);finish({canRecover:true,generation:'old'});await assert.rejects(pending,/연결 또는 채팅이 변경되었습니다\. 세션 메뉴를 다시 엽니다\./);await assert.rejects(()=>menu.cliNetwork({confirmed:true,generation:'old'}),/연결 또는 채팅이 변경되었습니다\. 세션 메뉴를 다시 엽니다\./);assert.equal(ui.requests.length,1);
 }
});
test('rename response for another active chat never replaces the current header',async()=>{
 const ui=fixture(),chat=ui.row('a',1);ui.context.currentId='b';ui.context.state={title:'Other'};ui.$('chat-title').textContent='Other';
 await ui.context.sessionMenuContext(chat).rename('New');assert.equal(ui.$('chat-title').textContent,'Other');
});
for(const [provider,runtime] of [['codex','desktop'],['codex','cli'],['claude','desktop'],['claude','code-cli'],['claude','cowork'],['deepseek','official'],['deepseek','manual']]){
 test(`${provider} ${runtime} menu keeps passive opening, notifications and supported capabilities`,async()=>{
  const ui=fixture(),chat={...ui.row('provider-session',1),runtime,capabilities:{fork:true,archive:true,unarchive:true}};
  let notified=0;
  if(provider==='codex'){
   ui.context.currentId=chat.id;ui.context.openChatNotifications=()=>{notified++;};
  }else{
   ui.context.desktopSessions={provider,sid:chat.id,state:null,notifications:()=>{notified++;}};
  }
  const menu=ui.context.sessionMenuContext(chat,provider);
  assert.equal(ui.requests.length,0,'opening the menu does not activate or write');
  assert.equal(menu.nativeOrganization,true);assert.equal(menu.organizationScope,provider==='codex'?'native':'bridge');assert.equal(typeof menu.rename,'function');
  assert.equal(typeof menu.pin,'function');assert.equal(typeof menu.fork,'function');assert.equal(typeof menu.archive,'function');
  await menu.notifications();assert.equal(notified,1);
  await menu.pin(true);assert.equal(ui.requests.at(-1).body.pinned,true);
  assert.equal(menu.link,provider==='codex'?'codex://threads/'+chat.id:null);
 });
}

test('desktop metadata actions retain opaque identity and do not activate chats',async()=>{
 const ui=fixture(),chat={...ui.row('code/native',1),capabilities:{rename:true}};
 const menu=ui.context.sessionMenuContext(chat,'claude');assert.equal(menu.renameScope,'native');
 await menu.organization();assert.equal(ui.requests[0].url,'/api/desktop-sessions/claude/organization?sessionId=code%2Fnative');
 await menu.organization({id:'stable-id',kind:'create-section',title:'Todo'});
 assert.equal(ui.requests[1].body.sessionId,'code/native');
 await menu.rename('Title');await menu.rename('Title');
 assert.equal(ui.requests[2].body.sessionId,'code/native');assert.equal(ui.requests[2].body.id,ui.requests[3].body.id);
 assert.ok(ui.requests.every(row=>!/detail|open|resume|activate/.test(row.url)));
});
