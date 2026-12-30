'use strict';
const {test,expect}=require('@playwright/test');
const {readFileSync}=require('node:fs');
const path=require('node:path');

// 실제 페이지와 전송 콜백을 사용하되 모든 채팅 읽기·쓰기는 메모리에서 끝낸다.
async function prepare(page,initialRows=[],sync=false){
  await page.goto('/?case=session-menu');
  await expect(page.locator('#bootstrap-status')).toBeHidden();
  await page.waitForFunction(()=>typeof openChat==='function');
  await page.evaluate(async ({initialRows,sync})=>{
    await BridgeFeatures.load('chat');
    const id='11111111-1111-4111-8111-111111111111',original=window.fetch;
    const fixture=window.sendControlsFixture={writes:[],quotaReads:[],settingsWrites:[],queueWrites:[],uploadWrites:[],edits:[],managedQueue:[],details:[],renderTimings:[],reply:'accepted'};
    fixture.extraRows=initialRows;
    fixture.meta={id,title:'전송·추론 표시 검증',host:'local',provider:'openai',draftAccountIdentity:'c'.repeat(64),permissionMode:'auto-review',connected:true,loadingHistory:false,historyComplete:true,status:'idle',model:'fixture',effort:'high',serviceTier:'default',requests:[],submissions:[],collaborationMode:'default'};
    fixture.reason={key:'reason',order:1,role:'activity',kind:'reasoning',title:'추론 요약',text:'추론 요약의 앞부분',truncated:true,version:1};
    fixture.page=()=>({sequence:1,epoch:'fixture',hasMore:false,before:null,files:[],meta:fixture.meta,rows:[fixture.reason,{key:'tool',order:2,role:'activity',kind:'commandExecution',title:'명령을 실행하다',text:'명령 출력',truncated:false,version:1},...(fixture.extraRows||[])]});
    const response=data=>new Response(JSON.stringify(data),{status:200,headers:{'Content-Type':'application/json'}});
    window.fetch=async(url,options={})=>{
      const path=new URL(url,location.origin);
      if(path.pathname==='/api/diagnostics/chat-render'){
        fixture.renderTimings.push(JSON.parse(options.body));
        return response({accepted:true});
      }
      if(sync&&path.pathname.endsWith('/sync')){
        const mode=path.searchParams.get('mode');
        if(mode==='watch')return new Promise((_,reject)=>{
          fixture.watching=true;
          fixture.watchWait=path.searchParams.get('waitMs');
          options.signal.addEventListener('abort',()=>{fixture.watching=false;reject(new DOMException('aborted','AbortError'));},{once:true});
        });
        if(mode==='recent'){
          const page=fixture.page();
          return response({...page,index:page.rows,sourceVersion:'v'+(fixture.syncVersion||1)});
        }
      }
      if(path.pathname.endsWith('/timeline'))return response(fixture.page());
      if(path.pathname.endsWith('/changes')&&path.searchParams.get('immediate')==='1'){
        fixture.resumeReads=(fixture.resumeReads||0)+1;
        return response({...fixture.page(),rows:[],next:null});
      }
      if(path.pathname.endsWith('/changes'))return new Promise((resolve,reject)=>{
        const cancel=()=>reject(new DOMException('aborted','AbortError'));
        options.signal.addEventListener('abort',cancel,{once:true});
        fixture.publish=page=>{options.signal.removeEventListener('abort',cancel);fixture.publish=null;resolve(response(page));};
      });
      if(path.pathname.endsWith('/subagents'))return response({agents:[]});
      if(path.pathname.endsWith('/detail')){fixture.details.push(path.search);return response({version:Number(path.searchParams.get('version')),offset:0,text:'추론 요약 전체 내용',next:null,files:[]});}
      if(path.pathname.endsWith('/send')){
        const body=JSON.parse(options.body);fixture.writes.push(body);
        if(fixture.finishBeforeSend&&body.mode==='steer'){
          fixture.meta={...fixture.meta,status:'idle'};
          fixture.syncVersion=2;
          return new Response(JSON.stringify({code:'send_not_submitted',error:'현재 작업이 종료되었습니다. 일반 전송을 이용해주세요'}),
            {status:400,headers:{'Content-Type':'application/json'}});
        }
        if(sync&&fixture.reply==='queued'){
          fixture.sentAt=performance.now();fixture.syncVersion=2;
          fixture.meta={...fixture.meta,submissions:[{id:body.id,text:body.text,status:'queued',version:'queued-version',canSendNow:true}]};
        }
        return response({status:fixture.reply,queueOwner:fixture.queueOwner});
      }
      if(path.pathname.endsWith('/uploads')){
        const file=options.body,row={id:path.searchParams.get('id'),name:path.searchParams.get('name'),size:file.size,image:null};
        fixture.uploadWrites.push(row);return response(row);
      }
      if(path.pathname.endsWith('/message-management')){
        if(options.body){const body=JSON.parse(options.body);fixture.edits.push(body);if(body.action==='edit'){fixture.managedQueue=fixture.managedQueue.map(row=>row.id===body.id?{...row,text:body.text,editId:body.editId}:row);}}
        return response({version:'queue-version',draftAccountIdentity:fixture.meta.draftAccountIdentity,queue:fixture.managedQueue,unknown:[],receipts:[],capabilities:{edit:true,withdraw:true,reorder:true}});
      }
      if(path.pathname.endsWith('/queue-send')){
        const body=JSON.parse(options.body);fixture.queueWrites.push(body);
        const finish=()=>{
          const row=fixture.meta.submissions.find(item=>item.id===body.id);
          fixture.meta={...fixture.meta,submissions:fixture.meta.submissions.filter(item=>item.id!==body.id)};
          if(sync){
            fixture.dispatchedAt=performance.now();fixture.syncVersion=3;
            fixture.extraRows=[...fixture.extraRows,{key:'native-input',text:row.text,role:'user',kind:'userMessage',order:3,version:'1'}];
          }
          return response({status:'accepted',id:body.id});
        };
        return fixture.holdQueue?new Promise(resolve=>fixture.finishQueue=()=>resolve(finish())):finish();
      }
      if(path.pathname.endsWith('/catalog'))return response(path.searchParams.get('kind')==='models'?{models:fixture.models||[{id:'fixture',fastTier:'priority',efforts:['high']}],fastMode:{allowed:true,provider:'openai',defaultServiceTier:'default'}}:{skills:[],selectedSkills:[],total:0});
      if(path.pathname.endsWith('/settings')){
        const body=JSON.parse(options.body);fixture.settingsWrites.push(body);
        const finish=()=>{fixture.meta={...fixture.meta,serviceTier:body.fastMode?'priority':'default'};return response({applied:true,confirmed:true,serviceTier:fixture.meta.serviceTier});};
        return fixture.holdSettings?new Promise(resolve=>fixture.finishSettings=()=>resolve(finish())):finish();
      }
      if(path.pathname==='/api/account'){fixture.quotaReads.push(path.search);return response({visible:true,limits:[{id:'codex',name:'Codex',windows:fixture.quotaWindows||[{windowDurationMins:300,remainingPercent:0,resetsAt:1800000000},{windowDurationMins:10080,remainingPercent:75,resetsAt:1800500000}]}]});}
      if(path.pathname.endsWith('/notifications'))return response({available:false});
      return original(url,options);
    };
    fixture.update=(status,extra={})=>{fixture.meta={...fixture.meta,status,...extra};renderState(fixture.meta);};
    await openChat(id,'local');
    if(sync&&!chatTimeline.syncEnabled){
      // The fixture can use the wire reader even without persistent cache support.
      const host=chatTimeline,target={url:sessionUrl(id,'sync','local'),request:api};
      host.syncTarget=target;host.sync=new ChatTimelineSync({target,host});
      await host.sync.start();host.syncUpdates();
    }
  },{initialRows,sync});
}

test.beforeEach(async({context,request,baseURL})=>{
  await context.route('**/*',route=>new URL(route.request().url()).origin===baseURL?route.continue():route.abort());
  expect(await(await request.get('/__fixture_health')).json()).toEqual({fixture:'cmb-browser-regression'});
});

test('reconnect warnings belong to the selected chat and clear as soon as it recovers',async({page})=>{
  await prepare(page);
  const result=await page.evaluate(async()=>{
    const first=currentId,second='77777777-1111-4111-8111-111111111111',fixture=sendControlsFixture,original=window.fetch;
    const access={source:'desktop',runtime:'desktop',canReconnect:true,canSend:true,readOnly:false};
    const base={...fixture.meta,access};let releaseFailure,releaseHistory;
    const heldFailure=new Promise(resolve=>releaseFailure=resolve),heldHistory=new Promise(resolve=>releaseHistory=resolve);
    const json=(value,status=200)=>new Response(JSON.stringify(value),{status,headers:{'Content-Type':'application/json'}});
    window.fetch=async(url,options={})=>{
      const path=new URL(url,location.href),parts=path.pathname.split('/'),target=parts.at(-2),action=parts.at(-1);
      if(action==='reconnect'&&target===first){await heldFailure;return json({error:'Only the first chat failed'},409);}
      if(action==='timeline'&&target===second){
        await heldHistory;
        return json({...fixture.page(),meta:{...base,id:second,title:'Second chat',connected:true}});
      }
      return original(url,options);
    };
    renderState({...base,connected:false,desktopRestartRecommended:true});
    const hadWarning=!$('notice').hidden&&!$('reconnect-manager').hidden;
    const pending=$('reconnect').onclick();
    listRows.push({id:second,host:'local',access:{...access,canReconnect:false}});
    const next=openChat(second,'local');
    const hiddenDuringSwitch=$('notice').hidden&&$('notice-text').textContent===''&&$('reconnect-manager').hidden;
    releaseFailure();await pending;releaseHistory();await next;
    const secondClean=$('notice').hidden&&!$('notice-text').textContent.includes('Only the first');
    fixture.meta={...base,connected:true};
    if(!listRows.some(row=>row.id===first))listRows.push({id:first,host:'local',access:{...access,canReconnect:false}});
    await openChat(first,'local');
    return {hadWarning,hiddenDuringSwitch,secondClean,returnedClean:$('notice').hidden&&$('reconnect-manager').hidden};
  });
  expect(result).toEqual({hadWarning:true,hiddenDuringSwitch:true,secondClean:true,returnedClean:true});
});

test('one confirmed opening replaces the placeholder and hides only its own unknown card',async({page})=>{
  const opening={key:'pending-input',turnId:'original',kind:'userMessage',role:'user',text:'Repeated text',openingSource:'placeholder',
    originalQuestion:true,order:3,version:'pending'};
  await prepare(page,[opening],true);
  await page.waitForFunction(()=>sendControlsFixture.watching);
  const cards=page.locator('#queued .queue-card:visible');
  await page.evaluate(opening=>{
    const f=sendControlsFixture;
    f.meta={...f.meta,submissions:[
      {id:'matched',status:'unknown',text:'Repeated text'},
      {id:'unrelated',status:'unknown',text:'Other receipt'},
      {id:'queued',status:'queued',text:'Other queued'},
    ]};
    f.confirmed={...opening,key:'confirmed-input',version:'confirmed',requestId:'matched',openingSource:'confirmed',
      turnStartedAt:1700000000000,timestamp:1700000001011};
    f.paint=extra=>{
      const snapshot=f.page(),rows=[...snapshot.rows.slice(0,2),...extra];
      chatTimeline.sync.mergeRecent({...snapshot,rows,index:rows,sourceVersion:'next'});
    };
    f.paint([opening]);
  },opening);
  await expect(cards).toHaveCount(3);
  await page.evaluate(()=>{const f=sendControlsFixture;f.paint([f.confirmed]);});
  await expect(page.locator('#messages [data-key="pending-input"]')).toHaveCount(0);
  await expect(page.locator('#messages [data-key="confirmed-input"]')).toHaveCount(1);
  await expect(cards).toHaveCount(2);
  await expect(cards.nth(0)).toContainText('Other receipt');
  await expect(cards.nth(1)).toContainText('Other queued');
  const counts=await page.evaluate(()=>{
    const f=sendControlsFixture;
    const saved={...f.confirmed,key:'legacy-input',requestId:undefined,version:'saved',
      timestamp:'2023-11-14T22:13:21.007Z',turnStartedAt:'2023-11-14T22:13:20.300Z'};
    return [saved,saved,f.confirmed].map(row=>{
      f.paint([row]);
      return Array.from(document.querySelectorAll('#queued .queue-card')).filter(n=>!n.hidden).length;
    });
  });
  expect(counts).toEqual([2,2,2]);
  await page.evaluate(()=>{
    const f=sendControlsFixture;
    f.paint([f.confirmed,{...f.confirmed,key:'another',turnId:'another',requestId:'distinct',order:4}]);
  });
  await expect(page.locator('#messages [data-key="another"] .message-body')).toHaveText('Repeated text');
  await expect(page.locator('#messages [data-key="confirmed-input"] .message-body')).toHaveText('Repeated text');
  expect(await page.evaluate(()=>[state.submissions.length,sendControlsFixture.writes.length])).toEqual([3,0]);
});

test('editing and resending refreshes the same chat and retires the previous reply',async({page})=>{
  const message=(key,turnId,role,text,order)=>({key,turnId,role,text,order,version:key,turnStatus:'completed',
    kind:role==='user'?'userMessage':'agentMessage',...(role==='user'?{originalQuestion:true}:{phase:'final_answer'})});
  const earlier=message('edit-prefix','earlier','assistant','Earlier reply stays visible',3);
  const oldInput={...message('edit-old-input','old-turn','user','Original input for editing',4),editable:true};
  const oldAnswer=message('edit-old-answer','old-turn','assistant','Reply before the edit',5);
  const newInput=message('edit-new-input','new-turn','user','Revised input from the editor',4);
  const newAnswer=message('edit-new-answer','new-turn','assistant','Reply to the edit',5);
  await prepare(page,[earlier,oldInput,oldAnswer],true);
  await page.waitForFunction(()=>chatTimeline.sync.watch&&sendControlsFixture.watching);
  await page.evaluate(({earlier,oldInput,oldAnswer,newInput,newAnswer})=>{
    const fixture=sendControlsFixture,fetchBefore=window.fetch,originalWatch=chatTimeline.sync.watch;
    const access={source:'desktop',runtime:'desktop',canSend:true,canEditMessages:true,readOnly:false};
    fixture.meta={...fixture.meta,access,latestUserTurnId:'old-turn'};
    renderState(fixture.meta);chatTimeline.meta={...chatTimeline.meta,latestUserTurnId:'old-turn'};chatTimeline.refreshActions();
    fixture.editPosts=[];fixture.editedReads=0;fixture.originalEditWatch=originalWatch;
    const response=value=>new Response(JSON.stringify(value),{headers:{'Content-Type':'application/json'}});
    const page=(rows,version)=>({...fixture.page(),sourceVersion:version,rows,index:rows,meta:{...fixture.meta,
      latestUserTurnId:fixture.editPublished?'new-turn':'old-turn'}});
    window.fetch=(url,options={})=>{
      const path=new URL(url,location.href),query=path.searchParams;
      if(path.pathname.endsWith('/message-action')){
        fixture.editPosts.push(JSON.parse(options.body));
        return Promise.resolve(response({status:'accepted',action:'edit',id:fixture.meta.id,host:'local',
          source:{id:fixture.meta.id,turnId:'old-turn'},replacementTurnId:'new-turn'}));
      }
      if(!path.pathname.endsWith('/sync')||!fixture.editPosts.length)return fetchBefore(url,options);
      if(query.get('mode')==='recent'){
        fixture.editedReads++;
        return Promise.resolve(response(fixture.editPublished?page([earlier,newInput,newAnswer],'v2'):page([earlier,oldInput,oldAnswer],'v1')));
      }
      if(query.get('mode')==='watch'&&query.get('ifVersion')!=='v2'){
        if(fixture.editPublished)return Promise.resolve(response({version:'v2'}));
        return new Promise(resolve=>{fixture.publishEditedTurn=()=>resolve(response({version:'v2'}));});
      }
      if(query.get('mode')==='older')return Promise.resolve(response(page([earlier,oldInput,oldAnswer],'v1')));
      return fetchBefore(url,options);
    };
  },{earlier,oldInput,oldAnswer,newInput,newAnswer});
  await page.locator('#message').fill('Unsent draft in the same chat');
  await page.locator('#messages [data-key="edit-old-input"] .message-edit').click();
  await page.locator('#message-action-text').fill('Revised input from the editor');
  await page.locator('#message-action-submit').click();
  await page.waitForFunction(()=>sendControlsFixture.editedReads>0&&sendControlsFixture.originalEditWatch.signal.aborted);
  await expect(page.getByText('Reply before the edit',{exact:true})).toBeVisible();
  await page.evaluate(()=>{sendControlsFixture.editPublished=true;sendControlsFixture.publishEditedTurn?.();});
  await expect(page.getByText('Reply to the edit',{exact:true})).toBeVisible();
  await page.evaluate(()=>chatTimeline.sync.readOlder('delayed-before-edit',20));
  await expect(page.locator('#messages [data-key^="edit-"] .message-body')).toHaveText([
    'Earlier reply stays visible','Revised input from the editor','Reply to the edit',
  ]);
  await expect(page.locator('#message')).toHaveValue('Unsent draft in the same chat');
  expect(await page.evaluate(()=>({writes:sendControlsFixture.editPosts.length,id:currentId,ordinary:sendControlsFixture.writes.length})))
    .toEqual({writes:1,id:'11111111-1111-4111-8111-111111111111',ordinary:0});
});

test('a new chat waits for history and its native owner before sending',async({page})=>{
  await prepare(page);
  await page.evaluate(()=>{
    const fixture=sendControlsFixture;
    fixture.meta={...fixture.meta,status:'idle',connected:false,activating:true,loadingHistory:true,
      access:{source:'desktop',runtime:'desktop',readOnly:false,canSend:true,canReconnect:true}};
    renderState(fixture.meta);
  });
  await expect(page.locator('#send')).toBeDisabled();
  await page.locator('#message').fill('First message');
  expect(await page.evaluate(()=>sendControlsFixture.writes.length)).toBe(0);
  await page.evaluate(()=>{
    const fixture=sendControlsFixture;
    fixture.meta={...fixture.meta,connected:true,activating:false,loadingHistory:false};
    renderState(fixture.meta);
  });
  await expect(page.locator('#send')).toBeEnabled();
  await page.locator('#send').click();
  await expect.poll(()=>page.evaluate(()=>sendControlsFixture.writes.length)).toBe(1);
  expect(await page.evaluate(()=>sendControlsFixture.writes[0].text)).toBe('First message');
});

test('browser tab uses initial authentication while computer details are still loading',async({page})=>{
  let releaseRefresh, authReads=0;
  const refresh=new Promise(resolve=>{releaseRefresh=resolve;});
  await page.route('**/api/auth',async route=>{
    if(++authReads>1)await refresh;
    const response=await route.fetch();
    await route.fulfill({response,json:{...await response.json(),browserTabs:true}});
  });
  try{
    await prepare(page);
    await page.getByRole('button',{name:'새 탭',exact:true}).click();
    await expect(page.getByRole('dialog').getByRole('button',{name:'브라우저',exact:true})).toBeVisible();
  }finally{releaseRefresh();}
});

// PC 창 선택은 폐지됐다. 같은 주소를 쓰는 두 탭도 원본 탭 ID별로 분리해야 한다.
async function prepareBrowserTabs(page){
  await page.route('**/api/auth',async route=>{
    const response=await route.fetch();
    await route.fulfill({response,json:{...await response.json(),browserTabs:true}});
  });
  await page.route('**/browser?*',route=>route.fulfill({json:{tabs:[]}}));
  await prepare(page);
  await page.evaluate(()=>{
    const wb=BridgeWorkbench, request=wb.request.bind(wb), canvas=document.createElement('canvas');
    const fixture=window.attachedTabs={ops:[],tabs:[{id:'a',title:'Same page'},{id:'b',title:'Same page'}]};
    wb.request=async(url,body,...args)=>{
      if(!url.includes('/browser?'))return request(url,body,...args);
      fixture.ops.push({...body,url});
      if(body.op==='open'){
        if(fixture.captureOnly)return {requiresTurn:true};
        fixture.tabs.push({id:'new',title:'New tab'});
        if(fixture.lost)throw Error('response lost');
        return {opened:'new',tabs:structuredClone(fixture.tabs)};
      }
      const tabs=structuredClone(fixture.tabs);
      const captureOnly=fixture.captureOnly;
      if(captureOnly&&(body.op==='list'||!tabs.find(t=>t.id===body.tabId)?.captureId))return {tabs,captureOnly};
      if(body.op==='list')return {tabs};
      if(body.op!=='frame')throw Error('unexpected operation');
      if(!tabs.some(t=>t.id===body.tabId))throw Error('Browser tab closed');
      canvas.width=body.tabId==='a'?1440:1200;canvas.height=863;
      const data=canvas.toDataURL('image/jpeg').split(',')[1];
      if(fixture.hold)await new Promise(resolve=>{fixture.release=resolve;});
      return {tabs,tabId:body.tabId,mime:'image/jpeg',data,captureOnly};
    };
    window.dispatchEvent(new Event('bridge-channel-changed'));
  });
  await expect(page.getByRole('tab',{name:'Same page',exact:true})).toHaveCount(2);
}

test('attached browser follows captured tabs, avoids duplicate pixels and clears closed tabs',async({page})=>{
  await prepareBrowserTabs(page);
  await page.evaluate(()=>{
    attachedTabs.captureOnly=true;
    attachedTabs.tabs=[{id:'capture:scope:1',number:'1'}];
    BridgeWorkbench.browserTabs.schedule(0);
  });
  const tab=page.getByRole('tab',{name:'브라우저 · 1',exact:true});
  await tab.click();
  const panel=page.locator('.wb-browser-share:visible'),picture=panel.locator('img');
  await expect(panel.getByRole('status')).toContainText('이 탭을 캡처하면');
  await expect(picture).not.toHaveAttribute('src',/.+/);
  await page.evaluate(()=>{
    attachedTabs.ops=[];
    Object.assign(attachedTabs.tabs[0],{captureId:'first',capturedAt:1700000000000});
    BridgeWorkbench.browserTabs.schedule(0);
  });
  await expect(picture).toBeVisible();
  await expect(panel.locator('.wb-browser-capture')).toContainText('마지막 캡처');
  const time=panel.locator('time');
  await expect(time).toHaveText(/2023/);
  await page.evaluate(()=>BridgeWorkbench.browserTabs.schedule(0));
  await page.waitForFunction(()=>attachedTabs.ops.at(-1)?.op==='list');
  expect(await page.evaluate(()=>attachedTabs.ops.filter(op=>op.op==='frame').length)).toBe(1);
  await page.evaluate(()=>{
    Object.assign(attachedTabs.tabs[0],{captureId:'second',capturedAt:1800000000000});
    BridgeWorkbench.browserTabs.schedule(0);
  });
  await expect(time).toHaveText(/2027/);
  expect(await page.evaluate(()=>attachedTabs.ops.filter(op=>op.op==='frame').length)).toBe(2);
  await page.evaluate(()=>{
    attachedTabs.tabs=[];
    BridgeWorkbench.browserTabs.schedule(0);
  });
  await expect(tab).toHaveCount(0);
  await expect(panel).toHaveCount(0);
  await page.getByRole('button',{name:'새 탭',exact:true}).click();
  await page.getByRole('dialog').getByRole('button',{name:'브라우저',exact:true}).click();
  await expect(page.getByText(/진행 중인 작업을 확인할 수 없어 새 탭을/)).toBeVisible();
  await page.waitForFunction(()=>attachedTabs.ops.at(-1)?.op==='list');
  expect(await page.evaluate(()=>attachedTabs.ops.filter(op=>op.op==='open').length)).toBe(1);
});

test('attached browser restores existing tabs and shows only the selected frame at readable scale',async({page})=>{
  await prepareBrowserTabs(page);
  const tabs=page.getByRole('tab',{name:'Same page',exact:true});
  expect(await page.evaluate(()=>attachedTabs.ops.every(op=>op.op==='list'))).toBe(true);
  await tabs.first().click();
  const panel=page.locator('.wb-browser-share:visible'),picture=panel.locator('img');
  await expect(picture).toHaveCSS('width','1440px');
  await expect(panel.getByRole('button',{name:'브라우저 창 공유'})).toHaveCount(0);
  await panel.getByRole('button',{name:'전체 보기'}).click();
  await expect.poll(()=>picture.evaluate(el=>el.clientWidth===el.parentNode.clientWidth)).toBe(true);
  await picture.click();
  await tabs.last().click();
  await expect(picture).toHaveCSS('width','1200px');
  await page.evaluate(()=>{attachedTabs.tabs.pop();window.dispatchEvent(new Event('bridge-channel-changed'));});
  await expect(tabs).toHaveCount(1);
  await expect(panel).toHaveCount(0);
  expect(await page.evaluate(()=>attachedTabs.ops.every(op=>['list','frame'].includes(op.op)))).toBe(true);
});

for(const lost of [false,true])test('attached browser sends one open and reconciles the actual list, lost='+lost,async({page})=>{
  await prepareBrowserTabs(page);
  await page.evaluate(lost=>{attachedTabs.lost=lost;},lost);
  await page.getByRole('button',{name:'새 탭',exact:true}).click();
  await page.getByRole('dialog').getByRole('button',{name:'브라우저',exact:true}).click();
  const created=page.getByRole('tab',{name:'New tab',exact:true});
  await expect(created).toBeVisible();
  if(!lost)await expect(created).toHaveAttribute('aria-selected','true');
  await page.evaluate(()=>window.dispatchEvent(new Event('bridge-channel-changed')));
  expect(await page.evaluate(()=>attachedTabs.ops.filter(op=>op.op==='open').length)).toBe(1);
});

test('attached browser refreshes after hiding and the close button only hides the Bridge view',async({page})=>{
  await prepareBrowserTabs(page);
  const entry=page.locator('[data-tab="browser:a"]'),panel=page.locator('.wb-browser-share:visible');
  await entry.getByRole('tab').click();
  await expect(panel.locator('img')).toBeVisible();
  await page.evaluate(()=>window.dispatchEvent(new Event('pagehide')));
  await expect(panel.locator('img')).not.toHaveAttribute('src',/.+/);
  await page.evaluate(()=>{
    attachedTabs.tabs[0].title='Restored';
    window.dispatchEvent(new Event('pageshow'));
  });
  await expect(entry.getByRole('tab')).toHaveText('Restored');
  await expect(panel.locator('img')).toBeVisible();
  await entry.getByRole('button',{name:'닫기'}).click();
  await expect(entry).toHaveCount(0);
  await page.evaluate(()=>{
    attachedTabs.tabs[1].title='Refreshed';
    window.dispatchEvent(new Event('bridge-channel-changed'));
  });
  await expect(page.getByRole('tab',{name:'Refreshed'})).toBeVisible();
  await expect(entry).toHaveCount(0);
  expect(await page.evaluate(()=>attachedTabs.ops.every(op=>['list','frame'].includes(op.op)))).toBe(true);
});

test('attached browser rejoins the same detached tab after a temporary gap in the list',async({page})=>{
  await prepareBrowserTabs(page);
  const entry=page.locator('[data-tab="browser:a"]'),panel=page.locator('.wb-browser-share:visible');
  await entry.getByRole('tab').click();
  await expect(panel.locator('img')).toHaveCSS('width','1440px');
  await page.evaluate(()=>{
    attachedTabs.tabs.shift();
    attachedTabs.ops=[];
    window.dispatchEvent(new Event('bridge-channel-changed'));
  });
  await page.waitForFunction(()=>attachedTabs.ops.some(op=>op.op==='list'));
  await expect(entry.getByRole('tab')).toHaveAttribute('aria-selected','true',{timeout:1800});
  await expect(panel.locator('img')).not.toHaveAttribute('src',/.+/);
  await page.evaluate(()=>attachedTabs.tabs.push({id:'a',title:'Moved'}));
  await expect(entry.getByRole('tab')).toHaveText('Moved');
  await expect(panel.locator('img')).toHaveCSS('width','1440px');
  await expect(panel.locator('img')).toBeVisible();
  expect(await page.evaluate(()=>attachedTabs.ops.every(op=>op.op==='list'||op.op==='frame'&&op.tabId==='a'))).toBe(true);
});

test('attached browser manual reconnect reads only the selected tab and drops a closed one',async({page})=>{
  await prepareBrowserTabs(page);
  const entry=page.locator('[data-tab="browser:b"]'),panel=page.locator('.wb-browser-share:visible');
  await entry.getByRole('tab').click();
  await expect(panel.locator('img')).toBeVisible();
  await expect(panel.getByText(/마우스 오른쪽|새 창으로 이동/)).toHaveCount(0);
  const reconnect=panel.getByRole('button',{name:'이 탭에 다시 연결'});
  await page.evaluate(()=>{attachedTabs.ops=[];attachedTabs.hold=true;});
  await reconnect.click();
  await page.waitForFunction(()=>attachedTabs.release);
  await expect(panel.locator('img')).not.toHaveAttribute('src',/.+/);
  await page.evaluate(()=>{attachedTabs.hold=false;attachedTabs.release();});
  await expect(panel.locator('img')).toBeVisible();
  await expect(panel.locator('img')).toHaveCSS('width','1200px');
  expect(await page.evaluate(()=>attachedTabs.ops.every(op=>op.op==='frame'&&op.tabId==='b'))).toBe(true);
  await page.evaluate(()=>{attachedTabs.ops=[];attachedTabs.tabs.pop();});
  await reconnect.click();
  await expect(panel.getByRole('status')).toHaveText('기존 Codex 탭에 다시 연결하는 중…');
  await expect(panel.locator('img')).not.toHaveAttribute('src',/.+/);
  await expect(entry).toHaveCount(0);
  await expect(page.locator('[data-tab="browser:a"] [role="tab"]')).toHaveAttribute('aria-selected','false');
  expect(await page.evaluate(()=>attachedTabs.ops.every(op=>op.op==='list'||op.op==='frame'&&op.tabId==='b'))).toBe(true);
});

test('attached browser finds an already open tab from the phone without a PC action or duplicate open',async({page})=>{
  await prepareBrowserTabs(page);
  const existing=page.locator('[data-tab="browser:a"]');
  await existing.getByRole('button',{name:'닫기'}).click();
  await expect(existing).toHaveCount(0);
  await page.evaluate(()=>{attachedTabs.tabs.pop();attachedTabs.ops=[];});
  await page.getByRole('button',{name:'새 탭',exact:true}).click();
  await page.getByRole('dialog').getByRole('button',{name:'열린 브라우저 탭 찾기'}).click();
  await expect(existing.getByRole('tab')).toHaveAttribute('aria-selected','true');
  await expect(page.locator('.wb-browser-share:visible img')).toBeVisible();
  expect(await page.evaluate(()=>attachedTabs.ops.every(op=>op.op==='list'||op.op==='frame'&&op.tabId==='a'))).toBe(true);
});

test('attached browser never opens or picks another tab when discovery finds multiple or zero tabs',async({page})=>{
  await prepareBrowserTabs(page);
  const find=async()=>{
    await page.getByRole('button',{name:'새 탭',exact:true}).click();
    await page.getByRole('dialog').getByRole('button',{name:'열린 브라우저 탭 찾기'}).click();
  };
  await find();
  await expect(page.getByText('위쪽 탭 목록에서 브라우저 탭을 선택하세요.',{exact:true})).toBeVisible();
  await page.evaluate(()=>{attachedTabs.tabs=[];});
  await find();
  await expect(page.getByText('이 채팅에 열린 브라우저 탭이 없습니다.',{exact:true})).toBeVisible();
  expect(await page.evaluate(()=>attachedTabs.ops.every(op=>op.op==='list'))).toBe(true);
});

test('attached browser discards the previous chat frame and does not close Codex tabs',async({page})=>{
  await prepareBrowserTabs(page);
  await page.evaluate(()=>{attachedTabs.hold=true;});
  await page.getByRole('tab',{name:'Same page'}).first().click();
  await page.waitForFunction(()=>attachedTabs.release);
  await page.evaluate(()=>{
    const wb=BridgeWorkbench;
    window.oldImage=wb.activeBrowser.picture;
    attachedTabs.tabs=[{id:'a',title:'Other thread'}];
    wb.open('22222222-1111-4111-8111-111111111111','local');
    attachedTabs.release();
  });
  await expect(page.getByRole('tab',{name:'Other thread'})).toBeVisible();
  await expect(page.getByRole('tab',{name:'Same page'})).toHaveCount(0);
  expect(await page.evaluate(()=>oldImage.getAttribute('src'))).toBeNull();
  expect(await page.evaluate(()=>attachedTabs.ops.at(-1).url)).toContain('22222222-1111-4111-8111-111111111111/browser');
  expect(await page.evaluate(()=>attachedTabs.ops.every(op=>['list','frame'].includes(op.op)))).toBe(true);
});

test('collaboration shows delivery and reported agent state in live updates and reopened history',async({page})=>{
  const id='aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa',target={id,nickname:'Ada'};
  const row={key:'collab-send',order:3,version:'start',role:'activity',kind:'collabAgentToolCall',turnId:'turn',turnStatus:'completed',
    text:'검토해 주세요',status:'inProgress',collab:{tool:'sendInput',targets:[target]}};
  await prepare(page,[row]);
  const summaries=page.locator('[data-key="collab-send"] > summary');
  await expect(summaries).toHaveText('Ada에게 요청 전달 중');
  async function publish(rows,sequence){
    await page.waitForFunction(()=>typeof sendControlsFixture.publish==='function');
    await page.evaluate(({rows,sequence})=>{
      const f=sendControlsFixture;f.extraRows=rows;f.publish({...f.page(),sequence});
    },{rows,sequence});
  }
  const sent={...row,version:'sent',status:'completed',collab:{tool:'sendInput',targets:[{...target,status:'running'}]}};
  await publish([sent],2);
  await expect(summaries).toHaveCount(1);
  await expect(summaries).toHaveText('Ada에게 요청 전달됨 · 마지막 작업 상태(작업 중)');
  await summaries.click();
  await expect(page.locator('[data-key="collab-send"] .activity-body')).toHaveText('검토해 주세요');
  const wait={...row,key:'collab-wait',order:4,version:'wait',status:'completed',text:'',collab:{tool:'wait',targets:[]}};
  const failed={...row,key:'collab-fail',order:5,status:'failed'};
  const multiple={...wait,key:'collab-multi',order:6,collab:{tool:'wait',targets:[{...target,status:'completed'},
    {id:'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb',nickname:'Grace',status:'errored'}]}};
  const saved=[sent,wait,failed,multiple];
  await publish(saved,3);
  await expect(page.locator('[data-key="collab-wait"] > summary')).toHaveText('응답 대기 종료');
  await expect(page.locator('[data-key="collab-fail"] > summary')).toHaveText('Ada에게 요청 전달 실패');
  await expect(page.locator('[data-key="collab-multi"] > summary')).toContainText('Ada · 작업 완료, Grace · 작업 실패');
  await prepare(page,saved);
  await expect(summaries).toHaveText('Ada에게 요청 전달됨 · 마지막 작업 상태(작업 중)');
  await expect(page.locator('[data-key="collab-wait"] > summary')).toHaveText('응답 대기 종료');
  await page.locator('#phone-language').selectOption('en',{force:true});
  await expect(summaries).toHaveText('To Ada · Request delivered · Last reported state (Agent task running)');
  await page.locator('#phone-language').selectOption('zh',{force:true});
  await expect(summaries).toContainText('请求已送达');
});

test('live subagent tabs appear without refresh and address only the selected child',async({page})=>{
  await prepare(page);
  await page.locator('#message').fill('부모 초안');
  await page.waitForFunction(()=>sendControlsFixture.publish&&workbench.current.agentDirectories?.size);
  await page.evaluate(()=>{
    const f=sendControlsFixture,original=window.fetch;
    const ids=['aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa','bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'];
    f.children=ids;f.directory=ids.map(id=>({id,parentId:f.meta.id,nickname:'Ada',title:'fixture',path:''}));
    f.agentWrites=[];f.detailReads=[];f.liveText='진행 기록';
    window.fetch=async(url,options={})=>{
      const path=new URL(url,location.origin),reply=data=>new Response(JSON.stringify(data),{headers:{'Content-Type':'application/json'}});
      if(!path.pathname.includes('/subagents'))return original(url,options);
      const target=path.searchParams.get('id');
      if(path.pathname.endsWith('/send')){
        const body=JSON.parse(options.body);f.agentWrites.push({path:path.pathname,target,body});
        return reply({id:body.id,status:'accepted'});
      }
      if(!target)return reply({agents:f.directory});
      f.detailReads.push(target);
      return reply({id:target,live:true,control:{generation:'owner-1',canSend:true,status:'active',activeTurnId:'current-'+target},
        historyComplete:true,turns:[{id:'turn',messages:[{id:'m',role:'assistant',text:target+' '+f.liveText},
          {id:'nested',role:'activity',kind:'collabAgentToolCall',status:'completed',text:'확인 요청',
            collab:{tool:'sendMessage',targets:[{id:ids[0],nickname:'Grace',status:'running'}]}}]}]});
    };
    f.extraRows=ids.map((id,i)=>({key:'child-'+id,kind:'subAgentCreated',role:'activity',agent:{id,nickname:'',taskName:'task'+i},order:3+i,version:'v1'}));
    f.extraRows.push({key:'wait-by-id',role:'activity',kind:'collabAgentToolCall',status:'inProgress',order:5,version:'v1',text:'',
      collab:{tool:'wait',targets:[{id:ids[0],nickname:''}]}});
    f.meta.status='active';f.publish({...f.page(),sequence:2});
  });
  const buttons=page.getByRole('button',{name:'Ada 에이전트 생성됨',exact:true});
  const tabs=page.getByRole('tab',{name:'Ada',exact:true}),main=page.getByRole('tab',{name:'채팅',exact:true});
  await expect(tabs).toHaveCount(2);await expect(buttons).toHaveCount(2);
  await expect(page.locator('[data-key="wait-by-id"] > summary')).toHaveText('Ada의 응답 대기 중');
  await expect(main).toHaveAttribute('aria-selected','true');await expect(page.locator('#message')).toBeFocused();
  expect(await page.evaluate(()=>sendControlsFixture.detailReads)).toEqual([]);
  for(const n of [0,1]){
    if(n===0)await buttons.first().click();else await tabs.nth(1).click();
    const id=await page.evaluate(n=>sendControlsFixture.children[n],n),view=page.locator('.wb-agent-view');
    await expect(tabs.nth(n)).toHaveAttribute('aria-selected','true');
    await expect(page.locator('.wb-float')).toHaveCount(0);
    await expect(view.locator('.message-body')).toContainText(id);
    await expect(view.locator('.wb-agent-message summary')).toHaveText('Grace에게 메시지 전달됨 · 마지막 작업 상태(작업 중)');
    if(n===0)await view.getByRole('textbox').fill('첫 번째 에이전트 초안');
    if(n===1){
      await view.getByRole('textbox').fill('자식에게만 전송');
      await page.evaluate(()=>sendControlsFixture.liveText='추가된 실시간 응답');
      await expect(view.locator('.message-body')).toContainText('추가된 실시간 응답');
      await expect(view.getByRole('textbox')).toHaveValue('자식에게만 전송');
      await view.getByRole('button',{name:'보내기',exact:true}).click();await expect(view.getByRole('textbox')).toHaveValue('');
      const [sent]=await page.evaluate(()=>sendControlsFixture.agentWrites);
      expect(sent.target).toBe(id);expect(sent.body.expectedTurnId).toBe('current-'+id);
      expect(sent.path).toBe('/api/sessions/11111111-1111-4111-8111-111111111111/subagents/send');
    }
    await main.click();
  }
  await expect(page.locator('#message')).toHaveValue('부모 초안');
  await tabs.first().click();await expect(page.locator('.wb-agent-compose textarea')).toHaveValue('첫 번째 에이전트 초안');
  await page.locator('.wb-tab.selected').getByRole('button',{name:'닫기'}).click();
  await page.evaluate(()=>{
    const f=sendControlsFixture;f.directory.push({id:'cccccccc-cccc-4ccc-8ccc-cccccccccccc',parentId:f.meta.id,nickname:'Grace'});
  });
  await expect(page.getByRole('tab',{name:'Grace'})).toBeVisible({timeout:12000});
  await expect(tabs).toHaveCount(1);await expect(main).toHaveAttribute('aria-selected','true');
  await buttons.first().click();await expect(tabs).toHaveCount(2);
  await expect(page.locator('.wb-agent-compose textarea')).toHaveValue('첫 번째 에이전트 초안');
  await main.click();await expect(page.locator('#message')).toHaveValue('부모 초안');
});

test('side chats use individual tabs and still discover agents from the parent chat',async({page})=>{
  await prepare(page);
  await page.waitForFunction(()=>workbench.current.agentDirectories?.size);
  await page.evaluate(()=>{
    const f=sendControlsFixture,original=window.fetch;
    const parent=f.meta.id,host='local',reply=data=>new Response(JSON.stringify(data),{headers:{'Content-Type':'application/json'}});
    const one={id:'10000000-0000-4000-8000-000000000001',title:'자료 확인',attachedParentId:parent,host};
    const two={id:'10000000-0000-4000-8000-000000000002',title:'일정 확인',attachedParentId:parent,host};
    f.sides=[one];f.rootAgents=[];f.sideWrites=[];
    window.fetch=async(url,options={})=>{
      const path=new URL(url,location.origin),id=path.pathname.split('/')[3];
      if(path.pathname.endsWith('/side-chat')){
        if(options.body){f.sides.push(two);return reply({id:two.id,host,parentId:parent});}
        const listing={parentId:parent,chats:[...f.sides]};
        if(f.holdSideList){
          f.holdSideList=false;
          return new Promise(resolve=>{f.finishSideList=()=>resolve(reply(listing));});
        }
        return reply(listing);
      }
      if(path.pathname.endsWith('/subagents'))return reply({agents:id===parent?f.rootAgents:[]});
      const child=f.sides.find(chat=>chat.id===id);
      if(child&&path.pathname.endsWith('/timeline')){
        const attachedParent={id:parent,host,available:true};
        return reply({...f.page(),rows:[],meta:{...f.meta,...child,attachedParent,access:{canSend:true}}});
      }
      if(child&&path.pathname.endsWith('/send')){
        const body=JSON.parse(options.body);
        f.sideWrites.push({id,text:body.text});
        return reply({status:'accepted',id:body.id});
      }
      return original(url,options);
    };
  });
  const input=page.locator('#message'),main=page.getByRole('tab',{name:'채팅',exact:true});
  await input.fill('부모 초안');
  await page.locator('#chat .wb-add').click();
  await page.locator('.wb-new-tab').getByRole('button',{name:'사이드 채팅',exact:true}).click();
  await expect(page.locator('.wb-side-chat-row')).toHaveCount(1);
  await page.evaluate(()=>sendControlsFixture.rootAgents.push({id:'cccccccc-cccc-4ccc-8ccc-cccccccccccc',parentId:sendControlsFixture.meta.id,nickname:'Eve'}));
  await page.getByRole('button',{name:'자료 확인',exact:true}).click();
  const first=page.getByRole('tab',{name:'자료 확인',exact:true});
  const childInput=page.locator('.wb-child-view textarea');
  await expect(first).toHaveAttribute('aria-selected','true');
  await expect(page.locator('#chat-title')).toHaveText('전송·추론 표시 검증');
  await expect(childInput).toBeEnabled();await childInput.fill('사이드 초안');
  // 대기 중인 부모의 하위 에이전트 목록은 10초 간격으로 갱신한다.
  await expect(page.getByRole('tab',{name:'Eve',exact:true})).toBeVisible({timeout:15000});
  await expect(first).toHaveAttribute('aria-selected','true');
  // 생성 전 목록이 진행 중인 상태에서 ID만 들어 있는 생성 응답을 받는다.
  await page.evaluate(()=>{sendControlsFixture.holdSideList=true;});
  await page.locator('.wb-tab[data-tab=sidechat] [role=tab]').click();
  await page.waitForFunction(()=>typeof sendControlsFixture.finishSideList==='function');
  await page.locator('.wb-side-content .wb-toolbar button').first().click();
  await expect(page.getByRole('tab',{name:'일정 확인',exact:true})).toHaveAttribute('aria-selected','true');
  await expect(page.locator('#chat-title')).toHaveText('전송·추론 표시 검증');
  await expect(childInput).toBeEnabled();
  await expect(childInput).toHaveValue('');
  await page.evaluate(async()=>{
    sendControlsFixture.finishSideList();
    await new Promise(requestAnimationFrame);await new Promise(requestAnimationFrame);
  });
  expect(await page.evaluate(()=>workbench.current.files.find(tab=>tab.sideChat).sideChat.chats.map(chat=>chat.title))).toEqual(['자료 확인','일정 확인']);
  await first.click();await expect(childInput).toHaveValue('사이드 초안');
  await page.locator('.wb-child-view button[type=submit]').click();
  await expect(childInput).toHaveValue('');
  expect(await page.evaluate(()=>sendControlsFixture.sideWrites)).toEqual([{id:'10000000-0000-4000-8000-000000000001',text:'사이드 초안'}]);
  expect(await page.evaluate(()=>sendControlsFixture.writes)).toEqual([]);
  if(await page.locator('#chat.wb-split').count()){
    await expect(page.getByRole('button',{name:'메인 채팅',exact:true})).toBeVisible();
  }else await main.click();
  await expect(input).toBeVisible();
  await expect(input).toHaveValue('부모 초안');
  await expect(page.locator('.wb-float')).toHaveCount(0);
});

test('completed edit card wraps the selected file diff and keeps its original line numbers',async({page})=>{
  await prepare(page);
  const removedLine = '-\tconst url = "https://example.test/' + 'a'.repeat(160) + '";';
  await page.evaluate(removedLine=>{
    const f=sendControlsFixture,original=window.fetch;f.patchReads=[];
    window.fetch=async(url,options)=>{
      const path=new URL(url,location.origin);if(!path.searchParams.has('file'))return original(url,options);
      const file=Number(path.searchParams.get('file')),offset=Number(path.searchParams.get('offset'));
      const first='@@ -3 +8,2 @@\n'+removedLine+'\n+새',data={fileIndex:file,key:'footer',version:'patch',offset,
        text:offset?' 줄\n+<b>literal</b>\n':first,next:offset?null:[...first].length};
      f.patchReads.push({file,offset});return new Response(JSON.stringify(data),{headers:{'Content-Type':'application/json'}});
    };
    const files=['src/one.js','src/two.js','a','b'].map(path=>({path,added:2,removed:1,hasDiff:true}));
    Object.assign(files[0],{created:true,removed:0});
    f.extraRows=[{key:'footer',order:4,turnId:'t',role:'fileChanges',kind:'fileChanges',version:'patch',fileSummary:{count:4,added:8,removed:3,basis:'recorded',files}}];
    chatTimeline.apply(f.page(),true);
  },removedLine);
  const card=page.locator('.edited-files-card');await card.locator(':scope > summary').click();
  expect(await page.evaluate(()=>sendControlsFixture.patchReads.length)).toBe(0);
  await expect(card.locator('.turn-diff-file').first().getByText('생성됨',{exact:true})).toBeVisible();
  await expect(card.getByText('파일 1개 더 보기')).toBeVisible();await card.getByText('파일 1개 더 보기').click();
  const file=card.locator('.turn-diff-file').nth(1);await file.locator('summary').click();
  expect(await file.locator('.removed code').textContent()).toBe(removedLine);
  await expect(file.locator('.removed .wb-diff-number')).toHaveText('3');
  await file.getByRole('button',{name:'변경 내용 더 보기'}).click();
  await expect(file.locator('.added code')).toHaveText(['+새 줄','+<b>literal</b>']);
  await expect(file.locator('.added .wb-diff-number')).toHaveText(['8','9']);
  await expect(file.getByRole('button',{name:'파일 열기'})).toBeVisible();
  expect(await page.evaluate(()=>sendControlsFixture.patchReads.map(x=>x.file))).toEqual([1,1]);
  expect(await card.evaluate(n=>n.scrollWidth<=n.clientWidth+1)).toBe(true);

  const diff = file.locator('.turn-diff-lines');
  const visualLines = [];
  for (const viewport of [{width:320,height:740}, {width:844,height:390}, {width:1280,height:900}]) {
    await page.setViewportSize(viewport);
    const layout = await diff.evaluate(view => {
      const range = document.createRange();
      range.selectNodeContents(view.querySelector('.removed code'));
      const tops = Array.from(range.getClientRects(), rect => rect.top);
      return {fits: view.scrollWidth <= view.clientWidth + 1, lines: new Set(tops).size};
    });
    expect(layout.fits).toBe(true);
    visualLines.push(layout.lines);
  }
  expect(visualLines[0]).toBeGreaterThan(visualLines[2]);
  await expect(file.locator('.removed .wb-diff-number')).toHaveText('3');
});
test.afterEach(async({page})=>{await page.evaluate(()=>chatTimeline?.dispose()).catch(()=>{});});

test('desktop chat width is a saved maximum for the current pane', async ({page}) => {
  await page.setViewportSize({width:3840,height:1000});
  await prepare(page);
  await page.evaluate(()=>{
    const fixture=sendControlsFixture;
    const path='/fixture/width.html', file={id:'a'.repeat(64),name:'width.html',reference:path,references:[path],visualization:true};
    const marker='\ue200visualize\ue202'+JSON.stringify({path,mode:'wide',title:'Width fixture'})+'\ue201';
    fixture.extraRows=[
      {key:'visual',order:3,role:'assistant',kind:'agentMessage',text:marker,version:1},
      {key:'footer',order:4,role:'fileChanges',kind:'fileChanges',version:1,fileSummary:{count:1,added:1,removed:0,basis:'recorded',files:[{path:'file.txt',added:1,removed:0,hasDiff:false}]}}
    ];
    chatTimeline.apply({...fixture.page(),files:[file]},true);
  });
  await expect(page.locator('#messages .visualize-card')).toBeVisible();
  await page.locator('#message').fill('작성 중인 초안');
  const selector=page.locator('#appearance-chat-width');
  async function choose(value) {
    await page.locator('[data-open-appearance]:visible').first().click();
    await selector.selectOption(value);
    await page.locator('#appearance-dialog button[data-close].primary').click();
  }
  async function checkWidth(cap, minInset=0, maxInset=minInset) {
    const sizes=await page.evaluate(()=>{
      const width=selector=>document.querySelector(selector).getBoundingClientRect().width;
      return {pane:document.querySelector('#chat .wb-main-pane').clientWidth,content:[
        width('#messages'),width('#messages .visualize-card'),width('#messages .edited-files-card'),width('#composer')
      ]};
    });
    expect(sizes.pane).toBeGreaterThan(0);
    for (const actual of sizes.content) {
      expect(actual).toBeGreaterThanOrEqual(Math.min(cap,sizes.pane-2*maxInset)-2);
      expect(actual).toBeLessThanOrEqual(Math.min(cap,sizes.pane-2*minInset)+2);
      expect(Math.abs(actual-sizes.content[0])).toBeLessThanOrEqual(2);
    }
  }
  await expect(selector).toHaveValue('normal');
  await checkWidth(1040);
  for (const [value,cap] of [['narrow',760],['wide',1320],['full',Infinity],['normal',1040]]) {
    await choose(value);
    await checkWidth(cap);
  }
  await page.setViewportSize({width:1200,height:900});
  await checkWidth(1040);
  await page.setViewportSize({width:2240,height:900});
  await page.evaluate(()=>{const wb=window.BridgeWorkbench;wb.files();wb.split('files');wb.setRatio(.4);});
  await expect(page.locator('#chat')).toHaveClass(/wb-split/);
  await checkWidth(1040,8,20);
  await page.evaluate(()=>window.BridgeWorkbench.setRatio(.7));
  await checkWidth(1040,20);
  await choose('wide');
  await checkWidth(1320,20);
  await choose('full');
  await checkWidth(Infinity,20);
  await page.evaluate(()=>window.BridgeWorkbench.setRatio(0));
  await checkWidth(Infinity,8);
  await page.locator('#message').focus();
  const fits=await page.locator('#chat .wb-main-pane').evaluate(pane=>{
    const input=pane.querySelector('#message'), style=getComputedStyle(input);
    const ring=parseFloat(style.outlineWidth)+parseFloat(style.outlineOffset);
    const left=pane.getBoundingClientRect().left+pane.clientLeft, right=left+pane.clientWidth;
    const field=input.getBoundingClientRect(), send=pane.querySelector('#send').getBoundingClientRect();
    return ring>0 && field.left-ring>=left && field.right+ring<=right &&
      send.width>0 && send.left>=left && send.right<=right;
  });
  expect(fits).toBe(true);
  await page.evaluate(()=>{const wb=window.BridgeWorkbench;wb.unsplit();wb.select('chat');});
  await checkWidth(Infinity);
  await choose('wide');
  await expect(page.locator('#message')).toHaveValue('작성 중인 초안');
  await page.reload();
  await page.waitForFunction(()=>document.documentElement.dataset.chatWidth==='wide');
  await expect(selector).toHaveValue('wide');
  await page.setViewportSize({width:390,height:844});
  await page.evaluate(()=>document.getElementById('appearance-dialog').showModal());
  await expect(page.locator('#appearance-dialog')).toBeVisible();
  await expect(page.locator('#chat-width-setting')).toBeHidden();
  await page.setViewportSize({width:1800,height:900});
  await expect(page.locator('#chat-width-setting')).toBeVisible();
  await page.evaluate(()=>document.documentElement.classList.add('bridge-mobile'));
  await expect(page.locator('#chat-width-setting')).toBeHidden();
});

for (const theme of ['dark','light']) {
  test('dragged text quote button has readable contrast in '+theme+' mode', async ({page}, testInfo) => {
    await page.emulateMedia({colorScheme:theme});
    await prepare(page);
    await expect(page.locator('html')).toHaveAttribute('data-theme',theme);
    const text = 'Selection for a quote';
    await page.evaluate(text => {
      const fixture = sendControlsFixture;
      fixture.extraRows = [{key:'quote-target',order:3,role:'assistant',kind:'agentMessage',text,version:1}];
      chatTimeline.apply(fixture.page(),true);
    },text);
    const message = page.locator('#messages .message-body').getByText(text,{exact:true});
    await message.scrollIntoViewIfNeeded();
    const box = await message.evaluate(element => {
      const range = document.createRange();
      range.selectNodeContents(element);
      const {left,right,top,height} = range.getBoundingClientRect();
      return {left,right,y:top+height/2};
    });
    await page.mouse.move(box.left+1,box.y);
    await page.mouse.down();
    await page.mouse.move(box.right-1,box.y,{steps:10});
    await page.mouse.up();
    const button = page.locator('#composer .composer-quote-selection');
    await expect(button).toBeVisible();
    const contrast = await button.evaluate(element => {
      const luminance = rgb => {
        const [r,g,b] = rgb.match(/\d+/g).map(Number).map(channel => channel/255)
          .map(value => value<=0.04045 ? value/12.92 : ((value+0.055)/1.055)**2.4);
        return 0.2126*r + 0.7152*g + 0.0722*b;
      };
      const {color,backgroundColor} = getComputedStyle(element);
      const fg = luminance(color), bg = luminance(backgroundColor);
      return (Math.max(fg,bg)+0.05)/(Math.min(fg,bg)+0.05);
    });
    await testInfo.attach('contrast',{body:contrast.toFixed(2),contentType:'text/plain'});
    expect(contrast).toBeGreaterThanOrEqual(4.5);
    await button.click();
    await expect(page.locator('#composer .composer-quote summary')).toHaveText(text);
  });
}

test('reselecting reply text at the bottom keeps the viewport and quotes the last selection once', async ({page}) => {
  const rows = Array.from({length:16}, (_,index) => ({
    key:'quote-drag-'+index, order:index+3, role:'assistant', kind:'agentMessage', version:1,
    text:index===15 ? 'First quote sample\n\nSecond quote sample' : 'Earlier reply '+index,
  }));
  await prepare(page, rows);
  const viewport = page.locator('#timeline');
  const body = page.locator('#messages [data-key="quote-drag-15"] .message-body');
  const button = page.locator('#composer .composer-quote-selection');
  const settle = () => page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  const position = () => viewport.evaluate(node => ({height:node.clientHeight, top:node.scrollTop}));
  const selected = () => page.evaluate(() => getSelection().toString());
  await expect(body).toBeVisible();
  await viewport.evaluate(node => { node.scrollTop=node.scrollHeight; });
  await settle();
  const bottom = await position();
  expect(bottom.top).toBeGreaterThan(0);

  for (const [index, label] of ['First quote sample','Second quote sample'].entries()) {
    const point = await body.getByText(label,{exact:true}).evaluate(node => {
      const range=document.createRange();
      range.selectNodeContents(node);
      const {left,right,top,height}=range.getBoundingClientRect();
      return {left:left+.1, right:right-.1, y:top+height/2};
    });
    await page.mouse.move(point.left,point.y);
    await page.mouse.down();
    await settle();
    await page.mouse.move(point.right,point.y,{steps:10});
    await settle();
    expect(await button.isVisible()).toBe(index===1);
    expect(await position()).toEqual(bottom);
    await page.mouse.up();
    await expect(button).toBeVisible();
    await expect.poll(selected).toBe(label);
    await settle();
    expect(await position()).toEqual(bottom);
    await viewport.evaluate(node => { node.scrollTop=node.scrollHeight; });
    await settle();
  }
  await button.click();
  await expect(page.locator('#composer .composer-quote summary')).toHaveText(['Second quote sample']);
});

test('keyboard selection stays quotable with the upper toolbar hidden or the input collapsed', async ({page}) => {
  await prepare(page,[{key:'keyboard-quote',order:3,role:'assistant',kind:'agentMessage',version:1,text:'Keyboard selection'}]);
  const form=page.locator('#composer');
  const button=form.locator('.composer-quote-selection');
  const paragraph=page.locator('#messages [data-key="keyboard-quote"] .message-body p');
  await page.evaluate(()=>{
    const layout=composerToolbar.layout;
    composerToolbar.preferences.update({layout:{...layout,topLeft:[],topRight:[],
      bottomLeft:[...layout.bottomLeft,...layout.topLeft,...layout.topRight]}});
    composerToolbar.sync();
  });
  await expect(form.locator('.toolbar-top')).toBeHidden();
  await paragraph.click();
  await paragraph.evaluate(node=>getSelection().setBaseAndExtent(node.firstChild,0,node.firstChild,2));
  await expect(form.locator('.toolbar-bottom .composer-quote-selection')).toBeVisible();
  await page.keyboard.press('Shift+ArrowRight');
  await expect.poll(()=>page.evaluate(()=>getSelection().toString())).toBe('Key');
  await page.evaluate(()=>composerToolbar.setCollapsed(true));
  await expect(form.locator('.toolbar-top .composer-quote-selection')).toBeVisible();
  await button.focus();
  await button.press('Enter');
  await page.evaluate(()=>composerToolbar.setCollapsed(false));
  await expect(form.locator('.composer-quote summary')).toHaveText(['Key']);
});

test('desktop composer choices fit above compact controls and keep keyboard selection',async({page},testInfo)=>{
  await page.setViewportSize({width:2350,height:460});await prepare(page);
  await page.locator('[data-open-appearance]:visible').first().click();
  await page.locator('#appearance-chat-width').selectOption('full');
  await page.locator('#appearance-dialog button[data-close].primary').click();
  const work=page.locator('#work-mode'),caret=page.locator('#composer .composer-submit-caret'),menu=page.locator('.composer-submit-menu[open]');
  await page.locator('#composer .toolbar-more').click();
  await page.locator('.toolbar-menu[open]').getByRole('button',{name:'계획 모드',exact:true}).click();
  await expect(work).toHaveValue('plan');
  await page.evaluate(()=>sendControlsFixture.update('active'));
  await page.locator('#message').fill('전송 메뉴 테스트');
  await expect(caret).toBeVisible();
  const box=await caret.boundingBox();expect(box.width).toBeLessThan(180);
  await caret.click();await expect(menu).toBeVisible();
  const popup=await menu.boundingBox();expect(popup.y).toBeGreaterThanOrEqual(0);
  expect(popup.y+popup.height).toBeLessThanOrEqual(box.y);expect(popup.x+popup.width).toBeLessThanOrEqual(2350);
  await expect(menu.getByRole('menuitemradio').last()).toBeInViewport();
  await page.keyboard.press('Escape');await expect(menu).toBeHidden();await expect(caret).toBeFocused();
  await caret.press('Home');await expect(menu.getByRole('menuitemradio').first()).toBeFocused();
  await page.keyboard.press('ArrowDown');await page.keyboard.press('Enter');
  await expect(menu).toBeHidden();
  await expect(page.locator('#send-mode')).toHaveValue('steer');
  await expect(work).toBeDisabled();
  const corners=page.locator('#composer :is(.composer-tools .tool-button,#model-button):visible');
  expect(await corners.count()).toBeGreaterThanOrEqual(5);
  expect(await corners.evaluateAll(nodes=>nodes.every(node=>getComputedStyle(node).borderRadius==='9px'))).toBe(true);
  await expect(page.locator('#composer .context-usage-ring')).toHaveCSS('border-radius','50%');
  await caret.click();await testInfo.attach('desktop-modes',{body:await page.screenshot(),contentType:'image/png'});
  await page.setViewportSize({width:390,height:844});
  await expect(menu.getByRole('menuitemradio').last()).toBeInViewport();
});

test('the primary send button keeps its label and icon on one row', async ({page}) => {
  await prepare(page);
  const send = page.locator('#composer #send');
  await page.locator('#message').fill('发送按钮回归检查');
  await page.evaluate(() => BridgeI18n.setLanguage('zh'));
  for (const [status, label] of [['idle', '发送新消息'], ['active', '完成后发送']]) {
    await page.evaluate(status => sendControlsFixture.update(status), status);
    await expect(send).toHaveAttribute('aria-label', label);
    await expect(send).toHaveCSS('display', 'flex');
    const bounds = await send.evaluate(button => {
      const parent = button.getBoundingClientRect();
      const icon = button.querySelector('svg').getBoundingClientRect();
      const text = button.querySelector('span').getBoundingClientRect();
      return {
        inside: [icon, text].every(part =>
          part.left >= parent.left && part.right <= parent.right
          && part.top >= parent.top && part.bottom <= parent.bottom),
        aligned: Math.abs((icon.top + icon.height / 2) - (text.top + text.height / 2)) < 1,
      };
    });
    expect(bounds).toEqual({inside: true, aligned: true});
  }
});

test('uncategorized labels follow the UI language and project names stay literal', async ({page}) => {
  await prepare(page);
  const labels = await page.evaluate(() => {
    const chat = {
      host: 'local', hostLabel: 'Fixture', recency: Date.now(), title: '테스트 채팅',
      projectName: '未归类',
    };
    listRows = [
      {...chat, id: '91aa1111-2222-4333-8444-555555555555', projectKey: 'local|unassigned'},
      {...chat, id: '92aa1111-2222-4333-8444-555555555555', projectKey: 'local|named-project'},
    ];
    const text = () => [...document.querySelectorAll('#sessions .session small span')]
      .map(span => span.textContent.split(' · ')[0]);
    document.getElementById('list-mode').value = 'project';
    BridgeI18n.setLanguage('ko');
    renderList();
    const korean = text();
    BridgeI18n.setLanguage('zh');
    renderList();
    return {korean, chinese: text()};
  });
  expect(labels).toEqual({
    korean: ['未归类', '분류되지 않음'],
    chinese: ['未归类', '未归类'],
  });
});

test('Codex composer sends idle, queues busy or steers with no repeat after an unknown write',async({page},testInfo)=>{
  await prepare(page);
  const input=page.locator('#message'),send=page.locator('#send'),caret=page.locator('#composer .composer-submit-caret');
  await expect(send).toHaveAttribute('aria-label','메시지 보내기');
  await input.fill('대기 중 일반 전송');await send.click();
  await expect.poll(()=>page.evaluate(()=>sendControlsFixture.writes.length)).toBe(1);
  expect(await page.evaluate(()=>sendControlsFixture.writes[0].mode)).toBe('send');
  await page.evaluate(()=>sendControlsFixture.update('active'));
  await expect(page.locator('#composer .composer-submit-stop')).toBeVisible();
  await input.fill('작업 후 대기열 전송');
  await expect(send).toHaveAttribute('aria-label','완료 후 보내기');await send.click();
  await expect.poll(()=>page.evaluate(()=>sendControlsFixture.writes.length)).toBe(2);
  expect(await page.evaluate(()=>sendControlsFixture.writes[1].mode)).toBe('queue');
  await expect(input).toHaveValue('');
  await input.fill('현재 작업에 추가 지시');
  for(const width of [320,390,1280]){
    await page.setViewportSize({width,height:844});
    await expect(caret).toBeInViewport();
    expect(await page.locator('#composer').evaluate(node=>node.scrollWidth<=node.clientWidth+1)).toBe(true);
    await page.screenshot({path:testInfo.outputPath(`send-menu-${width}.png`)});
  }
  await caret.click();await page.locator('.composer-submit-menu[open]').getByRole('menuitemradio',{name:/현재 작업에 바로 보내기/}).click();
  await expect(send).toHaveAttribute('aria-label','현재 작업에 바로 보내기');
  await expect(page.locator('#work-mode')).toBeDisabled();
  await send.click();
  await expect.poll(()=>page.evaluate(()=>sendControlsFixture.writes.length)).toBe(3);
  expect(await page.evaluate(()=>({mode:sendControlsFixture.writes[2].mode,workMode:sendControlsFixture.writes[2].workMode}))).toEqual({mode:'steer',workMode:null});
  await page.evaluate(()=>sendControlsFixture.update('idle'));
  await expect(send).toHaveAttribute('aria-label','메시지 보내기');
  await input.fill('지원되지 않는 후속 작업');
  await page.evaluate(()=>sendControlsFixture.update('active',{endpointId:'wsl:fixture',access:{source:'cli',runtime:'wsl',canSend:true},capabilities:{queue:false,steer:false}}));
  await expect(send).toBeDisabled();
  await page.evaluate(()=>sendControlsFixture.update('active',{capabilities:{queue:false,steer:true}}));
  await expect(send).toBeEnabled();
  await page.evaluate(()=>sendControlsFixture.update('idle',{endpointId:undefined,access:undefined,capabilities:undefined}));
  await page.evaluate(()=>{sendControlsFixture.update('active');sendControlsFixture.reply='unknown';});
  await input.fill('결과 미확인 전송');await send.click();
  await expect(page.locator('#send-error')).not.toBeEmpty();await expect(input).toHaveValue('결과 미확인 전송');
  await page.evaluate(()=>sendControlsFixture.update('idle'));await send.click();
  expect(await page.evaluate(()=>sendControlsFixture.writes.length)).toBe(4);
  await expect(input).toHaveValue('결과 미확인 전송');
});

for(const sync of [true,false])test(`finished steer refreshes composer and keeps the draft (${sync?'sync':'legacy'})`,async({page})=>{
  await prepare(page,[],sync);
  await page.evaluate(()=>{
    sendControlsFixture.finishBeforeSend=true;
    sendControlsFixture.update('active');
  });
  const input=page.locator('#message'),send=page.locator('#send');
  await input.fill('가이드 초안 유지');
  await page.locator('#composer .composer-submit-caret').click();
  await page.locator('.composer-submit-menu[open]').getByRole('menuitemradio',{name:/현재 작업에 바로 보내기/}).click();
  await send.click();
  await expect(page.locator('#send-error')).toContainText('현재 작업이 종료');
  await expect(send).toHaveAttribute('aria-label','메시지 보내기');
  await expect(input).toHaveValue('가이드 초안 유지');
  expect(await page.evaluate(()=>sendControlsFixture.writes.map(body=>body.mode))).toEqual(['steer']);
  await send.click();
  await expect.poll(()=>page.evaluate(()=>sendControlsFixture.writes.map(body=>body.mode))).toEqual(['steer','send']);
  await expect(input).toHaveValue('');
});

test('chat render diagnostic records only a displayed native message and its first activity',async({page},testInfo)=>{
  await prepare(page,[],true);
  const input=page.locator('#message');
  await input.fill('표시 시각 검증용 전송');
  await page.locator('#send').click();
  await expect.poll(()=>page.evaluate(()=>sendControlsFixture.renderTimings.map(row=>row.event))).toEqual(['response']);
  await expect(page.locator('#messages').getByText('표시 시각 검증용 전송',{exact:true})).toHaveCount(0);
  await page.evaluate(()=>{
    const f=sendControlsFixture,requestId=f.writes[0].id;
    f.syncVersion=2;
    f.meta={...f.meta,status:'active'};
    f.extraRows=[{key:'verified-user',order:3,role:'user',kind:'userMessage',turnId:'verified-turn',turnStatus:'inProgress',
      text:'표시 시각 검증용 전송',requestId,version:1},
    {key:'verified-update',order:4,role:'assistant',kind:'agentMessage',turnId:'verified-turn',turnStatus:'inProgress',
      text:'실제 진행 메시지',phase:'commentary',version:1}];
    chatTimeline.sync.refreshLatest();
  });
  await expect(page.locator('#messages').getByText('표시 시각 검증용 전송',{exact:true})).toBeInViewport();
  await expect(page.locator('#messages').getByText('실제 진행 메시지',{exact:true})).toBeInViewport();
  await expect.poll(()=>page.evaluate(()=>sendControlsFixture.renderTimings.map(row=>row.event))).toEqual(['response','message','activity']);
  const timings=await page.evaluate(()=>sendControlsFixture.renderTimings);
  const attempt=await page.evaluate(()=>sendControlsFixture.writes[0].diagnosticAttempt);
  for(const timing of timings){
    expect(timing.attempt).toBe(attempt);
    expect(timing.action).toBe('send');
    expect(Object.keys(timing).sort()).toEqual(['action','attempt','elapsedMs','event',...(timing.event==='response'?['result']:[])].sort());
  }
  expect(timings[1].elapsedMs).toBeGreaterThanOrEqual(timings[0].elapsedMs);
  await testInfo.attach('chat-render-timings',{body:JSON.stringify(timings),contentType:'application/json'});
});

test('queue receipts refresh the authoritative chat while its watch and draft settlement are pending',async({page},testInfo)=>{
  await prepare(page,[],true);
  await page.waitForFunction(()=>sendControlsFixture.watching&&chatTimeline.syncEnabled,undefined,{timeout:5000});
  await page.evaluate(()=>{
    const fixture=sendControlsFixture,settle=composerDrafts.settleSend.bind(composerDrafts);
    fixture.reply='queued';fixture.update('active');
    composerDrafts.settleSend=async(...args)=>{
      await new Promise(resolve=>fixture.finishDraft=resolve);
      composerDrafts.settleSend=settle;
      return settle(...args);
    };
  });
  const input=page.locator('#message'),text='Use the actual queued message';
  await input.fill(text);await page.locator('#send').click();
  const now=page.locator('#queued').getByRole('button',{name:'지금 보내기',exact:true});
  await expect(now).toBeVisible();
  await expect(input).toHaveValue(text);
  const queuedMs=await page.evaluate(()=>performance.now()-sendControlsFixture.sentAt);
  await page.evaluate(()=>sendControlsFixture.finishDraft());
  await expect(input).toHaveValue('');
  await input.fill('Another draft');
  await now.click();
  await expect(page.locator('#messages [data-key="native-input"]')).toContainText(text);
  await expect(input).toHaveValue('Another draft');
  await expect(now).toHaveCount(0);
  const result=await page.evaluate(()=>({dispatchMs:performance.now()-sendControlsFixture.dispatchedAt,
    writes:sendControlsFixture.writes.map(row=>row.id),queueWrites:sendControlsFixture.queueWrites.map(row=>row.id)}));
  expect(result.writes).toHaveLength(1);
  expect(result.queueWrites).toEqual(result.writes);
  await testInfo.attach('verified-receipt-display', {body:JSON.stringify({queuedMs,dispatchMs:result.dispatchMs}),contentType:'application/json'});
});

test('queued message exposes Send now and repeated clicks keep its ID and the current draft',async({page},testInfo)=>{
  await prepare(page);
  const id='22222222-2222-4222-8222-222222222222',version='a'.repeat(64);
  await page.evaluate(({id,version})=>{
    const f=sendControlsFixture;f.holdQueue=true;
    f.update('active',{submissions:[{id,version,text:'대기열에 이미 넣은 지시',status:'queued',canSendNow:true}]});
  },{id,version});
  await page.locator('#message').fill('보내지 않은 새 초안');
  const now=page.locator('#queued').getByRole('button',{name:'지금 보내기',exact:true});
  await expect(now).toBeVisible();await page.screenshot({path:testInfo.outputPath('queued-send-now.png')});
  await now.click();await expect(now).toBeDisabled();await now.dispatchEvent('click');
  expect(await page.evaluate(()=>sendControlsFixture.queueWrites)).toEqual([{id,version,expectedAccount:'c'.repeat(64),
    diagnosticAttempt:expect.stringMatching(/^[0-9a-f-]{36}$/)}]);
  await page.evaluate(()=>sendControlsFixture.finishQueue());
  await expect(now).toHaveCount(0);await expect(page.locator('#message')).toHaveValue('보내지 않은 새 초안');
  expect(await page.evaluate(()=>sendControlsFixture.writes.length)).toBe(0);
});

test('live steering keeps earlier answers and reconciles history once the turn finishes',async({page})=>{
  await prepare(page,[],true);
  await page.waitForFunction(()=>sendControlsFixture.watching&&chatTimeline.sync.watch);
  await page.evaluate(()=>{
    const f=sendControlsFixture,sync=chatTimeline.sync,prior=window.fetch;
    const earlier={key:'tail-prior',role:'assistant',kind:'agentMessage',phase:'final_answer',turnId:'older',
      version:'old',text:'Previous answer'};
    const question={key:'tail-input',role:'user',kind:'userMessage',originalQuestion:true,turnId:'run',
      version:'input',text:'Original request'};
    const guide={...question,key:'tail-guide',kind:'steeringUserMessage',originalQuestion:false,
      version:'guide',text:'Change direction'};
    const answer={...earlier,key:'tail-answer',turnId:'run',version:'answer',text:'Following the guide'};
    const frame=(version,items)=>{
      const rows=items.map((row,order)=>({...row,order}));
      return {...f.page(),index:rows,rows,before:rows[0].key,hasMore:true,sourceVersion:version,
        range:{start:rows[0].key,end:rows.at(-1).key},meta:{...f.meta,status:version==='done'?'idle':'active'},
        turns:[{id:'run',status:version==='done'?'completed':'inProgress',processes:[]}]};
    };
    const response=value=>Promise.resolve(new Response(JSON.stringify(value),{headers:{'Content-Type':'application/json'}}));
    f.ranges=0;
    f.liveInputs=[];
    window.fetch=(url,options)=>{
      const query=new URL(url,location.href).searchParams,mode=query.get('mode');
      if(mode==='watch'&&query.get('ifVersion')!==f.version)return response({version:f.version});
      if(mode==='recent'){
        f.liveInputs.push(query.get('liveInput'));
        if(f.version==='guided')return response({...frame('guided',[question,guide]),liveInput:question.key,liveTail:true});
        return response(frame('done',[earlier,question,guide,answer]));
      }
      if(mode==='range'){f.ranges++;return response(frame('history',[earlier,question]));}
      return prior(url,options);
    };
    sync.clearWindow();
    sync.mergeRecent({...frame('base',[earlier,question]),liveInput:question.key});
    f.advance=version=>{f.version=version;sync.cancelWatch();sync.wake?.();};
    f.version='guided';
    sync.refreshLatest();
  });
  const messages=page.locator('#messages [data-key^="tail-"] .message-body');
  await expect(messages).toHaveText(['Previous answer','Original request','Change direction']);
  await page.waitForFunction(()=>sendControlsFixture.watching&&chatTimeline.sync.watch);
  expect(await page.evaluate(()=>sendControlsFixture.liveInputs)).toEqual(['tail-input']);
  expect(await page.evaluate(()=>sendControlsFixture.ranges)).toBe(0);
  await page.evaluate(()=>sendControlsFixture.advance('done'));
  await expect(messages).toHaveText(['Previous answer','Original request','Change direction','Following the guide']);
  await expect.poll(()=>page.evaluate(()=>sendControlsFixture.ranges)).toBe(1);
  for(const body of await messages.all())await expect(body).toBeVisible();
});

test('new Codex work appears while the browser still waits for an older process page',async({page})=>{
  await prepare(page,[],true);
  await page.evaluate(()=>{
    const fixture=sendControlsFixture,fetchBefore=window.fetch;
    const input={key:'active-input',turnId:'active-turn',role:'user',kind:'userMessage',order:0,version:'input',
      originalQuestion:true,text:'Current Codex turn'};
    const progress=(key,order,text)=>({key,turnId:input.turnId,role:'assistant',kind:'agentMessage',phase:'commentary',
      order,version:key,text});
    const response=value=>new Response(JSON.stringify(value),{headers:{'Content-Type':'application/json'}});
    fixture.olderReads=0;
    window.fetch=async(url,options={})=>{
      const query=new URL(url,location.href).searchParams;
      if(query.get('mode')!=='process'||query.get('key')!=='active-cursor')return fetchBefore(url,options);
      if(query.get('before')&&++fixture.olderReads===1){
        return new Promise(resolve=>{fixture.releaseOlder=()=>resolve(response({rows:[progress('stale',1,'Superseded history')]}));});
      }
      if(query.get('before'))return response({rows:[progress('older-work',1,'Previous work is still available')]});
      return response({rows:[progress('work-one',2,'Original progress'),
        ...(fixture.progressVersion===2?[progress('work-two',3,'Latest work from Codex')]:[])],previous:'earlier-cursor'});
    };
    fixture.publishProgress=version=>{
      fixture.progressVersion=version;
      const descriptor={key:'active-process',turnId:input.turnId,kind:'processPage',role:'activity',order:1,
        processCursor:'active-cursor',version:'process-'+version};
      const rows=[input,descriptor];
      chatTimeline.sync.mergeRecent({...fixture.page(),meta:{...fixture.meta,status:'active'},rows,index:rows,
        turns:[{id:input.turnId,status:'inProgress',processes:[descriptor]}],sourceVersion:'progress-'+version});
    };
    fixture.publishProgress(1);
  });
  await page.waitForFunction(()=>typeof sendControlsFixture.releaseOlder==='function');
  await page.evaluate(()=>sendControlsFixture.publishProgress(2));
  await expect(page.getByText('Latest work from Codex',{exact:true})).toBeVisible();
  await page.evaluate(()=>sendControlsFixture.releaseOlder());
  await expect(page.getByText('Previous work is still available',{exact:true})).toBeVisible();
  await expect(page.getByText('Superseded history',{exact:true})).toHaveCount(0);
});

for(const manual of [false,true])test('foreground recovery clears a cancelled process spinner without needing a fresh chat page: '+
  (manual?'manual retry after a second stall':'automatic resume'),async({page})=>{
  await prepare(page,[],true);
  await page.evaluate(manual=>{
    const fixture=sendControlsFixture,fetchBefore=window.fetch,turnId='cancelled-process-turn';
    const progress=(key,text)=>({key,text,turnId,role:'assistant',kind:'agentMessage',phase:'commentary',order:2,version:key});
    const input={key:'process-input',turnId,role:'user',kind:'userMessage',order:0,version:'input',text:'Current input'};
    const process={key:'cancelled-process-group',turnId,role:'activity',kind:'processPage',order:1,version:'p1',processCursor:'cancelled-process-cursor'};
    const response=value=>new Response(JSON.stringify(value),{headers:{'Content-Type':'application/json'}});
    fixture.continuations=0;fixture.resumeReads=0;fixture.resumeWatches=0;
    window.fetch=(url,options={})=>{
      const path=new URL(url,location.href),query=path.searchParams;
      if(path.pathname.endsWith('/sync')){
        if(query.get('mode')==='watch'){
          if(fixture.cancelledContinuation)fixture.resumeWatches++;
          return Promise.resolve(response({notModified:true,version:'active-process-v1'}));
        }
        if(query.get('mode')==='recent'&&fixture.cancelledContinuation){
          fixture.resumeReads++;
          return Promise.resolve(response(null));
        }
        if(query.get('mode')==='process'&&query.get('key')===process.processCursor){
          if(!query.get('before'))return Promise.resolve(response({
            rows:[progress('current-work','Visible current work')],previous:'previous-work'
          }));
          if(++fixture.continuations===1||manual&&fixture.continuations===2)return new Promise((_,reject)=>{
            options.signal.addEventListener('abort',()=>{
              fixture.cancelledContinuation=true;
              reject(new DOMException('aborted','AbortError'));
            },{once:true});
          });
          return Promise.resolve(response({rows:[progress('restored-work','Retried previous work')]}));
        }
      }
      return fetchBefore(url,options);
    };
    const rows=[input,process];
    chatTimeline.sync.mergeRecent({...fixture.page(),rows,index:rows,meta:{...fixture.meta,status:'active'},
      turns:[{id:turnId,status:'inProgress',processes:[process]}],sourceVersion:'active-process-v1'});
  },manual);
  const spinner=page.locator('#messages span.chat-process-page[role=status]');
  await expect(spinner).toBeVisible();
  await page.waitForFunction(()=>sendControlsFixture.continuations===1);
  await page.evaluate(()=>{
    window.BridgeChatForeground=false;
    window.dispatchEvent(new Event('bridge-chat-foreground'));
  });
  await page.waitForFunction(()=>sendControlsFixture.cancelledContinuation);
  await page.evaluate(()=>{
    window.BridgeChatForeground=true;
    window.dispatchEvent(new Event('bridge-chat-foreground'));
  });
  await page.waitForFunction(()=>sendControlsFixture.resumeReads>0&&sendControlsFixture.resumeWatches>0);
  const retry=page.locator('#messages button.chat-process-page:visible');
  if(manual){
    await expect(retry).toContainText('다시 시도',{timeout:6500});
    await expect(retry).toBeVisible({timeout:6500});
    await retry.click();
  }
  await expect(spinner).toHaveCount(0);
  await expect(page.locator('#messages .message-body').filter({hasText:/^(Retried previous work|Visible current work)$/}))
    .toHaveText(['Retried previous work','Visible current work']);
  await expect(spinner).toHaveCount(0);
  await expect(retry).toHaveCount(0);
  expect(await page.evaluate(()=>sendControlsFixture.continuations)).toBe(manual?3:2);
  expect(await page.evaluate(()=>sendControlsFixture.writes.length)).toBe(0);
});

test('a late history range preserves a revised message after it leaves the recent window',async({page})=>{
  await prepare(page,[],true);
  await page.evaluate(()=>{
    const fixture=sendControlsFixture,fetchBefore=window.fetch,sync=chatTimeline.sync;
    const message=(key,order,text,version=key)=>({key,order,text,version,turnId:key,turnStatus:'completed',
      role:'assistant',kind:'agentMessage',phase:'final_answer'});
    const first=message('history-anchor',1,'Earlier anchor');
    const discovered=message('new-history-row',2,'Additional earlier content');
    const old=message('revised-message',3,'Earlier answer text','before-edit');
    const revised=message(old.key,3,'Revised answer text','after-edit');
    const next=message('next-message',4,'Next answer');
    const latest=message('latest-message',5,'Latest answer');
    const frame=(sourceVersion,rows)=>({...fixture.page(),rows,index:rows,sourceVersion,
      before:rows[0].key,hasMore:true,range:{start:rows[0].key,end:rows.at(-1).key,complete:false}});
    window.fetch=(url,options)=>{
      const query=new URL(url,location.href).searchParams;
      if(query.get('mode')!=='range'||query.get('start')!==first.key||query.get('end')!==old.key)
        return fetchBefore(url,options);
      return new Promise(resolve=>{fixture.releaseHistoryRange=()=>{
        const held=frame('held-history',[first,discovered,old]);
        resolve(new Response(JSON.stringify({...held,range:{...held.range,complete:true}}),
          {headers:{'Content-Type':'application/json'}}));
      };});
    };
    sync.clearWindow();
    sync.mergeRecent(frame('initial-message',[first,old]));
    sync.mergeRecent(frame('new-message',[old,next]));
    sync.refreshHistory();
    fixture.moveRevisionIntoHistory=()=>{
      sync.mergeRecent(frame('revised-message',[revised,next]));
      sync.mergeRecent(frame('newer-message',[next,latest]));
    };
  });
  await page.waitForFunction(()=>typeof sendControlsFixture.releaseHistoryRange==='function');
  await page.evaluate(()=>sendControlsFixture.moveRevisionIntoHistory());
  await expect(page.getByText('Revised answer text',{exact:true})).toHaveCount(1);
  await page.evaluate(()=>sendControlsFixture.releaseHistoryRange());
  await expect(page.getByText('Additional earlier content',{exact:true})).toHaveCount(1);
  await expect(page.getByText('Revised answer text',{exact:true})).toHaveCount(1);
  await expect(page.getByText('Earlier answer text',{exact:true})).toHaveCount(0);
});

for(const mode of ['range','older'])test('a delayed '+mode+' response keeps the rendered steering order',async({page})=>{
  await prepare(page,[],true);
  await page.waitForFunction(()=>sendControlsFixture.watching&&chatTimeline.sync.watch);
  await page.evaluate(mode=>{
    const fixture=sendControlsFixture,fetchBefore=window.fetch,sync=chatTimeline.sync;
    const turnId='ordering-turn',meta={...fixture.meta,status:'active'};
    const message=(key,text,role,kind,phase)=>({key:'ordering-'+key,text,role,kind,phase,turnId,version:key});
    const question=message('input','Original question','user','userMessage');
    const steering=message('steer','Guide the current task','user','steeringUserMessage');
    const olderProgress=message('progress','Previous progress','assistant','agentMessage','commentary');
    const progress={...olderProgress,text:'Latest progress',version:'progress-new'};
    const answer=message('answer','Final response','assistant','agentMessage','final_answer');
    const earlier=message('earlier','Earlier history','user','userMessage');
    const backfill=message('backfill','Additional history','assistant','agentMessage','commentary');
    const frame=(sourceVersion,input)=>{
      const rows=input.map((row,order)=>({...row,order}));
      return {...fixture.page(),sourceVersion,rows,index:rows,meta,before:'ordering-cursor',hasMore:true,
        turns:[{id:turnId,status:'inProgress',processes:[]}],range:{start:question.key,end:answer.key}};
    };
    const response=value=>new Response(JSON.stringify(value),{headers:{'Content-Type':'application/json'}});
    window.fetch=(url,options)=>{
      const path=new URL(url,location.href),query=path.searchParams;
      if(!path.pathname.endsWith('/sync'))return fetchBefore(url,options);
      if(query.get('mode')===mode){
        return new Promise(resolve=>{fixture.releaseOrderHistory=()=>{
          resolve(response(frame('ordering-history',[earlier,question,backfill,olderProgress,steering,answer])));
        };});
      }
      if(query.get('mode')==='recent'&&fixture.advanceOrder){
        return Promise.resolve(response(frame('ordering-native',[question,steering,progress,answer])));
      }
      if(query.get('mode')==='watch'&&fixture.advanceOrder&&query.get('ifVersion')==='ordering-saved'){
        return Promise.resolve(response({version:'ordering-native'}));
      }
      return fetchBefore(url,options);
    };
    sync.clearWindow();
    sync.mergeRecent(frame('ordering-saved',[question,olderProgress,steering,answer]));
    if(mode==='range'){
      sync.keepRange({start:question.key,end:answer.key});
      sync.refreshHistory();
    }
  },mode);
  if(mode==='older')await page.locator('#older').click();
  const messages=page.locator('#messages [data-key^="ordering-"] .message-body');
  await expect(messages).toHaveText(['Original question','Previous progress','Guide the current task','Final response']);
  await page.waitForFunction(()=>typeof sendControlsFixture.releaseOrderHistory==='function');
  await page.evaluate(()=>{
    sendControlsFixture.advanceOrder=true;
    const sync=chatTimeline.sync;
    sync.cancelWatch();sync.wake?.();
  });
  await expect(messages).toHaveText(['Original question','Guide the current task','Latest progress','Final response']);
  await page.evaluate(()=>sendControlsFixture.releaseOrderHistory());
  await expect(messages).toHaveText(['Earlier history','Original question','Additional history','Guide the current task',
    'Latest progress','Final response']);
  for(const body of await messages.all())await expect(body).toBeVisible();
});

test('late questions stay above answers and a complete chat retires its obsolete paging button',async({page})=>{
  await prepare(page,[],true);
  await page.waitForFunction(()=>sendControlsFixture.watching&&chatTimeline.sync.watch);
  await page.evaluate(()=>{
    const sync=chatTimeline.sync,f=sendControlsFixture;
    const input={key:'piece-input',turnId:'a',role:'user',kind:'userMessage',originalQuestion:true,
      timestamp:1700000000000,text:'First request'};
    const question={key:'piece-question',turnId:'a',role:'assistant',kind:'agentMessage',phase:'final_answer',
      timestamp:1700000010000,text:'Intermediate question'};
    const answer={...question,key:'piece-answer',timestamp:1700000060000,text:'First reply'};
    const next={...input,key:'piece-next',turnId:'b',timestamp:1700000100000,text:'Next request'};
    const frame=(sourceVersion,items,hasMore)=>{
      const rows=items.map((item,order)=>({...item,order,version:item.key,turnStatus:item.turnId==='a'?'completed':'inProgress'}));
      return {...f.page(),sourceVersion,rows,index:rows,hasMore,before:hasMore?'expired':null,
        meta:{...f.meta,historyComplete:true,status:'active'},turns:[
          {id:'a',status:'completed',processes:[]},{id:'b',status:'inProgress',processes:[]}]};
    };
    sync.clearWindow();
    sync.mergeRecent(frame('current',[input,answer,next],true));
    const read=sync.read.bind(sync);
    sync.read=(mode,...args)=>mode==='range'?Promise.resolve({
      ...frame('history',[input,question,next],false),deleted:[answer.key],range:{complete:true}}):read(mode,...args);
    f.releaseRange=()=>{sync.keepRange({start:input.key,end:next.key});sync.refreshHistory();};
    f.completeChat=()=>sync.mergeRecent(frame('complete',[input,question,answer,next],false));
  });
  const bodies=page.locator('#messages [data-key^="piece-"] .message-body');
  await expect(bodies).toHaveText(['First request','First reply','Next request']);
  await expect(page.locator('#older')).toBeVisible();
  await page.evaluate(()=>sendControlsFixture.releaseRange());
  await expect(bodies).toHaveCount(4);
  const expected=['First request','Intermediate question','First reply','Next request'];
  expect.soft(await bodies.allTextContents()).toEqual(expected);
  await page.evaluate(()=>sendControlsFixture.completeChat());
  await expect(page.locator('#older')).toBeHidden();
  await expect(bodies).toHaveText(expected);
  for(const body of await bodies.all())await expect(body).toBeVisible();
});

for(const mode of ['normal','partial','legacy','steering'])test('every chat paint keeps both turns in native order - '+mode,async({page})=>{
  await prepare(page,[],true);
  await page.waitForFunction(()=>sendControlsFixture.watching&&chatTimeline.sync.watch);
  const frames=await page.evaluate(async mode=>{
    const host=chatTimeline,sync=host.sync,fixture=sendControlsFixture,frames=[];
    const first={key:'first',turnId:'a',role:'user',kind:'userMessage',originalQuestion:true,
      openingSource:'confirmed',requestId:'first-request',turnStartedAt:1700000000000,timestamp:1700000001011,text:'확인해 주세요.'};
    const question={key:'ask',turnId:'a',role:'assistant',kind:'agentMessage',phase:'final_answer',
      timestamp:1700000010000,text:'어떤 방식으로 확인할까요?'};
    const answer={...question,key:'answer',timestamp:1700000067000,text:'첫 번째 답변입니다.'};
    const process={key:'work',turnId:'a',role:'activity',kind:'commandExecution',title:'Work',text:'pwd'};
    const next={...first,key:'next',turnId:'b',requestId:'next-request',turnStartedAt:1700000100000,timestamp:1700000101011};
    const final={...answer,key:'final',turnId:'b',timestamp:1700000110000,text:'두 번째 답변입니다.'};
    const saved=row=>({...row,key:row.key+'-saved',requestId:undefined,
      timestamp:new Date(row.timestamp-5).toISOString(),turnStartedAt:new Date(row.turnStartedAt+300).toISOString()});
    const guide={key:'guide',turnId:'a',role:'user',kind:'steeringUserMessage',text:'여기부터 확인해 주세요.',
      timestamp:'2023-11-14T22:13:27.800Z'};
    const steering=mode==='steering'?[guide]:[];
    const native=[first,process,...steering,question,answer,next];
    // 정상 대화와 중간 응답이 생략된 대화에서 똑같은 화면 순서를 요구한다.
    const stages=[[first],[first,process,question],
      mode==='normal'?native:mode==='legacy'?[saved(first),answer,saved(next)]:[first,...steering,answer,next],
      native,[...native,final]];
    sync.clearWindow();
    let stage=0;
    const render=host.renderSync;
    function snapshot(){
      const rows=Array.from(host.container.children).filter(n=>n.getClientRects().length&&getComputedStyle(n).visibility!=='hidden');
      const bodies=rows.filter(n=>n.querySelector('.message-body'));
      const bounds=bodies.map(n=>n.getBoundingClientRect());
      const badges=rows.filter(n=>n.dataset.key==='turn-completion:a');
      frames.push({stage,text:bodies.map(n=>n.querySelector('.message-body').innerText.trim()),
        fits:bounds.every((b,i)=>b.width>0&&b.height>0&&b.left>=-1&&b.right<=innerWidth+1&&(!i||b.top>=bounds[i-1].bottom-1)),
        // 완료 표시는 접힌 작업 묶음 앞에 놓이고, 그 사이에 중간 질문이 있을 수 있다.
        badges:badges.map(n=>({answer:n.__chatAnswer,beforeAnswer:rows.indexOf(n)<rows.findIndex(el=>el.dataset.key==='answer')}))});
    }
    host.renderSync=function(p){
      render.call(this,p);
      snapshot();
      frames.at(-1).order=p.rows.map(row=>row.key.replace(/-saved$/,''));
    };
    try{
      for(const input of stages){
        const turns=[{id:'a',status:stage<2?'inProgress':'completed',startedAt:first.turnStartedAt,processes:[],
          ...(stage>=2?{completedAt:answer.timestamp}:{})}];
        if(stage>=2)turns.push({id:'b',status:stage===4?'completed':'inProgress',startedAt:next.turnStartedAt,processes:[]});
        const rows=input.map((row,order)=>({...row,order,version:row.key+'-'+stage,
          turnStatus:turns.find(t=>t.id===row.turnId).status}));
        await sync.mergeRecent({...fixture.page(),rows,index:rows,turns,sourceVersion:'step-'+stage,
          meta:{...fixture.meta,status:stage===4?'idle':'active',latestUserTurnId:turns.at(-1).id}});
        if(stage===2&&mode!=='normal')sync.accept({rows:[],reset:true,deleted:['ask']},{history:true,range:true});
        await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
        snapshot();
        stage++;
      }
    }finally{host.renderSync=render;}
    return frames;
  },mode);
  const start=['확인해 주세요.','어떤 방식으로 확인할까요?'];
  const conversation=[...start,'첫 번째 답변입니다.','확인해 주세요.'];
  if(mode==='steering')conversation.splice(1,0,'여기부터 확인해 주세요.');
  for(const [stage,expected] of [[start[0]],start,conversation,conversation,[...conversation,'두 번째 답변입니다.']].entries()){
    const paints=frames.filter(frame=>frame.stage===stage);
    expect(paints.length).toBeGreaterThanOrEqual(2);
    for(const paint of paints){
      expect(paint.text,'stage '+stage).toEqual(expected);
      expect(paint.fits).toBe(true);
      if(paint.order){
        const keys=['first','work',...(mode==='steering'&&stage>=2?['guide']:[]),'ask','answer','next','final'];
        expect(paint.order).toEqual(stage===0?['first']:stage===1?['first','work','ask']:stage===4?keys:keys.slice(0,-1));
      }
      if(stage>=2)expect(paint.badges).toEqual([{answer:'answer',beforeAnswer:true}]);
    }
  }
});

test('received Codex activity is shown while a newer process version is still loading',async({page})=>{
  await prepare(page,[],true);
  await page.evaluate(()=>{
    const fixture=sendControlsFixture,fetchBefore=window.fetch,sync=chatTimeline.sync;
    const question={key:'process-question',turnId:'process-turn',role:'user',kind:'userMessage',order:0,
      version:'question',originalQuestion:true,text:'Current Codex work'};
    const activity=(key,order,text)=>({key,turnId:question.turnId,role:'assistant',kind:'agentMessage',
      phase:'commentary',order,text,version:key});
    const first=activity('process-first',2,'First progress has arrived');
    const second=activity('process-second',3,'Latest progress has arrived');
    fixture.pendingProcessPages=[];
    window.fetch=(url,options)=>{
      const query=new URL(url,location.href).searchParams;
      if(query.get('mode')!=='process'||query.get('key')!=='progress-cursor')return fetchBefore(url,options);
      const rows=fixture.pendingProcessPages.length?[first,second]:[first];
      return new Promise(resolve=>fixture.pendingProcessPages.push(()=>resolve(new Response(
        JSON.stringify({rows,index:rows}),{headers:{'Content-Type':'application/json'}}))));
    };
    fixture.publishProcess=version=>{
      const process={key:'process-progress',turnId:question.turnId,kind:'processPage',role:'activity',
        order:1,processCursor:'progress-cursor',version};
      const rows=[question,process];
      sync.mergeRecent({...fixture.page(),meta:{...fixture.meta,status:'active'},rows,index:rows,
        turns:[{id:question.turnId,status:'inProgress',processes:[process]}],sourceVersion:version});
    };
    fixture.publishProcess('progress-one');
  });
  await page.waitForFunction(()=>sendControlsFixture.pendingProcessPages.length===1);
  await page.evaluate(()=>{
    sendControlsFixture.publishProcess('progress-two');
    sendControlsFixture.pendingProcessPages[0]();
  });
  await expect(page.getByText('First progress has arrived',{exact:true})).toBeVisible();
  await page.evaluate(()=>chatTimeline.sync.refreshRunning());
  await page.waitForFunction(()=>sendControlsFixture.pendingProcessPages.length===2);
  await page.evaluate(()=>sendControlsFixture.pendingProcessPages[1]());
  await expect(page.getByText('Latest progress has arrived',{exact:true})).toBeVisible();
});

test('slow process retry restarts only the missing page and ignores the original response',async({page})=>{
  await prepare(page,[],true);
  await page.waitForFunction(()=>sendControlsFixture.watching&&chatTimeline.sync.watch);
  await page.evaluate(()=>{
    const f=sendControlsFixture,prior=window.fetch,turnId='slow-turn';
    const input={turnId,key:'input',role:'user',kind:'userMessage',text:'Review progress',order:0,version:'i'};
    const marker={turnId,key:'group',kind:'processPage',role:'activity',order:1,processCursor:'slow-cursor',version:'p'};
    const progress=(key,order,text)=>({turnId,key,order,text,role:'assistant',kind:'agentMessage',phase:'commentary',version:key});
    const response=data=>new Response(JSON.stringify(data),{headers:{'Content-Type':'application/json'}});
    f.processQueries=[];
    window.fetch=async(url,options={})=>{
      const q=new URL(url,location.href).searchParams;
      if(q.get('mode')!=='process'||q.get('key')!==marker.processCursor)return prior(url,options);
      f.processQueries.push(q.get('before')||q.get('after'));
      if(!q.has('before'))return response({rows:[progress('current',2,'Current work')],previous:'previous'});
      if(f.processQueries.length===2){
        f.slowSignal=options.signal;
        return new Promise(resolve=>{f.releaseStale=()=>resolve(response({rows:[progress('old',1,'Stale work')]}));});
      }
      return new Promise(resolve=>{f.releaseNew=()=>resolve(response({rows:[progress('recovered',1,'Recovered work')]}));});
    };
    chatTimeline.sync.clearWindow();
    const rows=[input,marker];
    chatTimeline.sync.mergeRecent({...f.page(),meta:{...f.meta,status:'active'},rows,index:rows,
      turns:[{id:turnId,status:'inProgress',processes:[marker]}],sourceVersion:'slow'});
  });
  const retry=page.locator('#messages button.chat-process-page:visible');
  await expect(page.getByText('Current work',{exact:true})).toBeVisible();
  await expect(retry).toBeVisible({timeout:10000});
  await retry.click();
  await page.waitForFunction(()=>sendControlsFixture.releaseNew&&sendControlsFixture.slowSignal.aborted);
  await expect(retry).toHaveCount(0,{timeout:2000});
  await page.evaluate(()=>sendControlsFixture.releaseNew());
  await expect(page.getByText('Recovered work',{exact:true})).toBeVisible();
  await page.evaluate(()=>sendControlsFixture.releaseStale());
  await expect(page.locator('#messages .chat-process-page:visible')).toHaveCount(0);
  await expect(page.getByText('Stale work',{exact:true})).toHaveCount(0);
  await expect(page.locator('#messages [data-key]:visible').filter({hasText:/Recovered work|Current work/}))
    .toHaveText([/Recovered work/,/Current work/]);
  expect(await page.evaluate(()=>sendControlsFixture.processQueries)).toEqual(['latest','previous','previous']);
  expect(await page.evaluate(()=>sendControlsFixture.writes.length)).toBe(0);
});

for(const scenario of ['normal','stalled latest','both stalled'])test('process rows stay ordered and visible: '+scenario,async({page})=>{
  await prepare(page,[],true);
  await page.waitForFunction(()=>sendControlsFixture.watching&&chatTimeline.sync.watch);
  await page.evaluate(scenario=>{
    const f=sendControlsFixture,prior=window.fetch,turnId='ordered-progress',sync=chatTimeline.sync;
    const input={key:'question',turnId,role:'user',kind:'userMessage',text:'Check ordering',originalQuestion:true,order:0,version:'q'};
    const step=i=>({key:'k'+i,turnId,role:'assistant',kind:'agentMessage',phase:'commentary',text:'Step '+i,order:i,version:'r'+i});
    const reply=data=>new Response(JSON.stringify(data),{headers:{'Content-Type':'application/json'}});
    f.reads=[];f.late=[];
    window.fetch=(url,options)=>{
      const query=new URL(url,location.href).searchParams;
      if(query.get('mode')!=='process'||query.get('key')!=='ordered')return prior(url,options);
      const older=query.has('before'),both=scenario==='both stalled';
      const rows=older?[step(1)]:Array.from({length:f.version+1},(_,i)=>step(i+1)).slice(both?1:0);
      const value={index:rows,rows,previous:both&&!older?'k2':null,processPrefixes:{k2:'same'}};
      f.reads.push(older?'older':'latest');
      if(f.reads.length===2&&scenario!=='normal'||both&&f.reads.length===3){
        return new Promise(resolve=>f.late.push(()=>resolve(reply({rows:[step(99)]}))));
      }
      return Promise.resolve(reply(value));
    };
    f.change=version=>{
      f.version=version;
      const group={turnId,key:'ordered',processCursor:'ordered',role:'activity',kind:'processPage',order:1,version:'p'+version};
      const rows=[input,group];
      sync.mergeRecent({...f.page(),meta:{...f.meta,status:'active'},index:rows,rows,sourceVersion:'s'+version,
        turns:[{id:turnId,status:'inProgress',processes:[group]}]});
    };
    sync.clearWindow();f.change(1);
  },scenario);
  const messages=page.locator('#messages'),pager=messages.locator('.chat-process-page:visible');
  await expect(messages.getByText('Step 2',{exact:true})).toBeVisible();
  if(scenario==='both stalled')await page.waitForFunction(()=>sendControlsFixture.reads.length===2);
  await page.evaluate(()=>sendControlsFixture.change(2));
  if(scenario==='stalled latest'){
    await page.waitForFunction(()=>sendControlsFixture.late.length===1);
    await page.evaluate(()=>sendControlsFixture.change(3));
  }
  if(scenario==='both stalled'){
    const retry=messages.locator('button.chat-process-page:visible');
    await expect(retry).toBeVisible({timeout:6500});
    await retry.click();
  }
  const count=scenario==='stalled latest'?4:3;
  await expect(messages.getByText('Step '+count,{exact:true})).toBeVisible({timeout:scenario==='both stalled'?2000:6500});
  await expect(pager).toHaveCount(0);
  await page.evaluate(async()=>{
    sendControlsFixture.late.forEach(finish=>finish());
    await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
  });
  expect((await messages.innerText()).match(/Check ordering|Step \d+/g)).toEqual(['Check ordering','Step 1','Step 2','Step 3',
    ...(count===4?['Step 4']:[])]);
  expect(await page.evaluate(()=>sendControlsFixture.writes.length)).toBe(0);
  expect(await page.evaluate(()=>sendControlsFixture.reads)).toEqual(scenario==='normal'?['latest','latest']:
    scenario==='both stalled'?['latest','older','latest','latest','older']:['latest','latest','latest']);
});

test('closing a process or cancelling its reads stops pending image retries',async({page})=>{
  await prepare(page,[],true);
  await page.waitForFunction(()=>sendControlsFixture.watching&&chatTimeline.sync.watch);
  const reads=await page.evaluate(async()=>{
    const f=sendControlsFixture,host=chatTimeline,sync=host.sync,first=f.page().rows[0];
    const rows=[first,...['fold','cancel'].map((key,i)=>({kind:'imageView',key,turnId:first.turnId,role:'activity',
      title:key,order:i+1,status:'completed',version:'v1',text:'',truncated:true}))];
    const counts={fold:0,cancel:0};
    const original=window.BridgeChatSync.read;
    window.BridgeChatSync.read=async(target,mode,params,...rest)=>{
      if(mode!=='body'||!Object.hasOwn(counts,params.key))return original(target,mode,params,...rest);
      counts[params.key]++;
      throw Object.assign(Error('temporary'),{status:503});
    };
    sync.clearWindow();
    sync.mergeRecent({...f.page(),rows,index:rows,sourceVersion:'cancel-images',
      turns:[{id:first.turnId,status:'inProgress',processes:[]}]});
    for(const key of ['fold','cancel']){
      const node=document.querySelector('#messages [data-key="'+key+'"]');
      node.open=true;
      const pending=node.querySelector('.detail-more').onclick();
      await new Promise(resolve=>setTimeout(resolve,0));
      if(key==='fold')node.classList.add('chat-process-collapsed');
      else sync.cancelReads();
      await pending;
    }
    return counts;
  });
  expect(reads).toEqual({fold:1,cancel:1});
});

test('empty image rows recover their own detail once and never auto-retry denied reads',async({page})=>{
  await prepare(page,[],true);
  await page.waitForFunction(()=>sendControlsFixture.watching&&chatTimeline.sync.watch);
  const png=Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a8XcAAAAASUVORK5CYII=','base64');
  await page.route('**/desktop-images/*',route=>route.fulfill({contentType:'image/png',body:png}));
  await page.evaluate(async()=>{
    const sync=chatTimeline.sync,f=sendControlsFixture,cache=window.BridgeChatSyncCache;
    const first=f.page().rows[0];
    const rows=[first,...['imageView','imageGeneration','imageView','imageGeneration','imageGeneration','imageGeneration'].map((kind,i)=>({
      kind,order:i+1,key:'preview-'+i,turnId:first.turnId,role:'activity',version:'v1',
      status:'completed',title:'Image '+i,text:'',truncated:i!==0,
    }))];
    f.detailReads=[0,0,0,0,0,0];
    f.offsets=[];
    f.allowed=false;
    await cache.bind({sessionSync:{version:1,gatewayId:'a'.repeat(32),identity:'b'.repeat(64)},listCacheIdentity:'images'});
    const scope=sync.target.scope=cache.scope('codex','local',f.meta.id);
    if(!scope)throw Error('Missing history cache scope');
    const page={...f.page(),rows,index:rows,sourceVersion:'preview-v1',
      turns:[{id:first.turnId,status:'inProgress',processes:[]}]};
    await cache.write(scope,'recent',{},page);
    const read=sync.target.request;
    sync.target.request=async(url,...args)=>{
      const q=new URL(url,location.href).searchParams,key=q.get('key');
      if(q.get('mode')!=='body'||!key?.startsWith('preview-'))return read(url,...args);
      const i=Number(key.at(-1)),attempt=++f.detailReads[i];
      if(i===1&&attempt===1)throw Object.assign(Error('gateway temporarily unavailable'),{status:503});
      if(i===2&&!f.allowed)throw Object.assign(Error('denied'),{status:403});
      const detail={key,version:q.get('version'),offset:Number(q.get('offset')),next:null,text:'',files:[],attachments:[]};
      if(i===5){
        f.offsets.push(detail.offset);
        if(attempt===1)return {...detail,text:'x'.repeat(16000),next:16000};
        if(attempt===2)return {...detail,text:'the end'};
      }
      if(i===3&&attempt===1)return detail;
      if(i===4&&attempt===1)return {...detail,text:'Image description'};
      return {...detail,attachments:[{type:'localImage',name:'image.png',desktopId:'abcdef'[i].repeat(64)}]};
    };
    sync.clearWindow();sync.mergeRecent(page);
  });
  const row=i=>page.locator('#messages [data-key="preview-'+i+'"]');
  expect(await page.evaluate(()=>sendControlsFixture.detailReads)).toEqual([0,0,0,0,0,0]);
  for(const i of [0,1,2,3,4])await row(i).locator('summary').first().click();
  for(const i of [0,1])await expect.poll(()=>row(i).evaluate(n=>n.querySelector('img')?.naturalWidth||0)).toBe(1);
  for(const i of [2,3,4]){
    await expect(row(i).locator('.detail-more')).toBeVisible();
    await expect(row(i).locator('.detail-more')).toBeEnabled();
  }
  await expect(row(4)).toContainText('Image description');
  expect(await page.evaluate(()=>sendControlsFixture.detailReads)).toEqual([1,2,1,1,1,0]);
  await row(5).locator('summary').first().click();
  const description=row(5).locator('.activity-body'),more=row(5).locator('.detail-more');
  await expect.poll(()=>description.evaluate(n=>n.textContent.length)).toBe(16000);
  await more.click();
  await expect(description).toContainText('the end');
  await more.click();
  await expect.poll(()=>row(5).evaluate(n=>n.querySelector('img')?.naturalWidth||0)).toBe(1);
  expect(await description.textContent()).toBe('x'.repeat(16000)+'the end');
  expect(await page.evaluate(()=>sendControlsFixture.offsets)).toEqual([0,16000,0]);
  await page.evaluate(()=>{sendControlsFixture.allowed=true;});
  for(const i of [2,3,4]){
    await row(i).locator('.detail-more').click();
    await expect.poll(()=>row(i).evaluate(n=>n.querySelector('img')?.naturalWidth||0)).toBe(1);
    await expect(row(i).locator('.detail-more')).toBeHidden();
  }
  await expect(row(4)).toContainText('Image description');
  expect(await page.evaluate(()=>sendControlsFixture.detailReads)).toEqual([1,2,2,2,2,3]);
  expect(await page.evaluate(()=>sendControlsFixture.writes.length)).toBe(0);
});

test('a live chat retries an answer when its first render fails',async({page})=>{
  await prepare(page,[],true);
  await page.waitForFunction(()=>sendControlsFixture.watching);
  await page.evaluate(()=>{
    const fixture=sendControlsFixture,timeline=chatTimeline,renderBefore=timeline.renderSync.bind(timeline);
    const fetchBefore=window.fetch;
    fixture.syncVersion=2;
    fixture.extraRows=[{key:'retry-answer',order:3,role:'assistant',kind:'agentMessage',phase:'final_answer',
      turnId:'recovery-turn',version:'complete',text:'Answer recovered without a reload'}];
    fixture.meta={...fixture.meta,status:'active'};
    timeline.renderSync=frame=>{
      if(!fixture.renderFailed&&frame.rows.some(row=>row.key==='retry-answer')){
        fixture.renderFailed=true;
        throw Error('Temporary fixture render failure');
      }
      return renderBefore(frame);
    };
    window.fetch=(url,options)=>{
      const query=new URL(url,location.href);
      if(!query.pathname.endsWith('/sync')||query.searchParams.get('mode')!=='watch')return fetchBefore(url,options);
      return Promise.resolve(new Response(JSON.stringify({version:'v2',notModified:query.searchParams.get('ifVersion')==='v2'}),
        {headers:{'Content-Type':'application/json'}}));
    };
    timeline.sync.cancelWatch();
  });
  await page.waitForFunction(()=>sendControlsFixture.renderFailed);
  await expect(page.getByText('Answer recovered without a reload',{exact:true})).toBeVisible({timeout:10000});
  expect(await page.evaluate(()=>sendControlsFixture.writes.length)).toBe(0);
});

async function prepareAsyncAnswer(page,status,applyAfterReads=0){
  await prepare(page,[],true);
  await page.waitForFunction(()=>sendControlsFixture.watching&&chatTimeline.sync.watch);
  await page.evaluate(({status,applyAfterReads})=>{
    const fixture=sendControlsFixture,original=window.fetch;
    const answer=fixture.asyncAnswer={writes:[],reads:0,originalWatch:chatTimeline.sync.watch.signal};
    const request={id:'async:question:1',method:'bridge/requestUserInputAsync',supported:true,
      params:{questions:[{id:'choice',question:'Continue?',options:[{label:'Yes'}]}]}};
    fixture.update('active',{requests:[request]});
    const applyReply=()=>{
      fixture.meta={...fixture.meta,requests:[]};
      fixture.extraRows=[{key:'answer-result',order:3,role:'assistant',kind:'agentMessage',phase:'final_answer',
        turnId:'answer-turn',version:'complete',text:'Answer received without reloading'}];
      fixture.syncVersion=2;
    };
    answer.complete=applyReply;
    window.fetch=async(url,options={})=>{
      const path=new URL(url,location.origin);
      if(path.pathname.endsWith('/respond')){
        answer.writes.push(JSON.parse(options.body));
        if(status==='reject-once'){
          status='accepted';
          return new Response(JSON.stringify({error:'本地保存失败',code:'send_not_submitted'}),
            {status:400,headers:{'Content-Type':'application/json'}});
        }
        if(status==='accepted'&&!applyAfterReads)applyReply();
        if(status==='held')return new Promise(resolve=>{
          answer.accept=()=>resolve(new Response(JSON.stringify({status:'accepted'}),{status:200,headers:{'Content-Type':'application/json'}}));
        });
        return new Response(JSON.stringify({status}),{status:200,headers:{'Content-Type':'application/json'}});
      }
      if(path.pathname.endsWith('/sync')&&path.searchParams.get('mode')==='recent'&&++answer.reads===applyAfterReads)applyReply();
      return original(url,options);
    };
  },{status,applyAfterReads});
  const card=page.locator('#approvals [data-request="async:question:1"]');
  await card.locator('select').selectOption('Yes');
  await card.locator('button[type=submit]').click();
  return card;
}

for(const applyAfterReads of [0,2])test(`an accepted question answer refreshes a stalled watch without posting twice (${applyAfterReads?'delayed reply':'immediate reply'})`,async({page})=>{
  const card=await prepareAsyncAnswer(page,'accepted',applyAfterReads);
  await expect(page.getByText('Answer received without reloading',{exact:true})).toBeVisible({timeout:8000});
  await expect(card).toHaveCount(0);
  expect(await page.evaluate(()=>{
    const answer=sendControlsFixture.asyncAnswer;
    return {writes:answer.writes,reads:answer.reads,watchAborted:answer.originalWatch.aborted};
  })).toEqual({writes:[{requestId:'async:question:1',response:{answers:{choice:['Yes']}}}],reads:applyAfterReads||1,watchAborted:true});
});

test('question rejected before dispatch can be retried explicitly after storage recovers',async({page})=>{
  const card=await prepareAsyncAnswer(page,'reject-once');
  await expect(card.locator('form .error')).not.toBeEmpty();
  await expect(card.locator('button[type=submit]')).toBeEnabled();
  expect(await page.evaluate(()=>sendControlsFixture.asyncAnswer.writes.length)).toBe(1);
  await card.locator('button[type=submit]').click();
  await expect(page.getByText('Answer received without reloading',{exact:true})).toBeVisible({timeout:8000});
  await expect(card).toHaveCount(0);
  expect(await page.evaluate(()=>sendControlsFixture.asyncAnswer.writes.length)).toBe(2);
});

test('question receipt during disconnect refreshes even if the card is temporarily missing',async({page})=>{
  await page.clock.install();
  const card=await prepareAsyncAnswer(page,'held',2);
  await page.waitForFunction(()=>sendControlsFixture.asyncAnswer.accept);
  await page.evaluate(()=>{
    const f=sendControlsFixture;
    f.pendingQuestions=f.meta.requests;
    f.update('active',{connected:false,requests:[]});
    f.asyncAnswer.accept();
  });
  await page.waitForFunction(()=>approvalBusy===0);
  await page.evaluate(()=>{
    const f=sendControlsFixture;
    f.update('active',{connected:true,requests:f.pendingQuestions});
  });
  await page.clock.runFor(4200);
  await expect(page.getByText('Answer received without reloading',{exact:true})).toBeVisible();
  await expect(card).toHaveCount(0);
  expect(await page.evaluate(()=>sendControlsFixture.asyncAnswer.writes.length)).toBe(1);
});

test('question receipt refreshes the reopened view of the same chat without posting twice',async({page})=>{
  await page.clock.install();
  await prepareAsyncAnswer(page,'held',2);
  await page.waitForFunction(()=>sendControlsFixture.asyncAnswer.accept);
  await page.evaluate(async()=>{
    const fixture=sendControlsFixture,old=chatTimeline;
    old.dispose();
    await openChat(fixture.meta.id,'local');
    const host=chatTimeline;
    if(host===old)throw Error('Expected a new chat view');
    if(!host.syncEnabled){
      host.syncTarget={url:sessionUrl(fixture.meta.id,'sync','local'),request:api};
      host.sync=new ChatTimelineSync({target:host.syncTarget,host});
      await host.sync.start();host.syncUpdates();
    }
    fixture.asyncAnswer.reads=0;
    fixture.asyncAnswer.accept();
  });
  await page.waitForFunction(()=>approvalBusy===0);
  await page.clock.runFor(4200);
  await expect(page.getByText('Answer received without reloading',{exact:true})).toBeVisible();
  expect(await page.evaluate(()=>sendControlsFixture.asyncAnswer.writes.length)).toBe(1);
});

test('question receipt timeout preserves uncertainty and never repeats the answer',async({page})=>{
  await page.clock.install();
  const card=await prepareAsyncAnswer(page,'held');
  await page.waitForFunction(()=>sendControlsFixture.asyncAnswer.accept);
  await page.clock.fastForward(61000);
  await expect(card).toHaveAttribute('data-answer-status','unknown');
  await expect(card.locator('button[type=submit]')).toBeDisabled();
  await expect(card.locator('[data-action=refresh-answer-status]')).toBeEnabled();
  expect(await page.evaluate(()=>[approvalBusy,sendControlsFixture.asyncAnswer.writes.length])).toEqual([0,1]);
});

test('an unknown question receipt can be checked again without submitting the answer twice',async({page})=>{
  const card=await prepareAsyncAnswer(page,'unknown');
  await expect(card).toHaveAttribute('data-answer-status','unknown');
  await expect(card.getByText('답장이 전달됐는지 확인할 수 없습니다.',{exact:true})).toBeVisible();
  expect(await page.evaluate(()=>{
    const fixture=sendControlsFixture,previous=$('approvals').firstElementChild;
    fixture.update('active',{requests:[{...fixture.meta.requests[0],revision:2}]});
    return previous!==$('approvals').firstElementChild;
  })).toBe(true);
  await expect(card).toHaveAttribute('data-answer-status','unknown');
  await expect(card.locator('button[type=submit]')).toBeDisabled();
  await expect(card.locator('select')).toBeDisabled();
  await expect.poll(()=>page.evaluate(()=>sendControlsFixture.asyncAnswer.reads),{timeout:7000}).toBe(2);
  const check=card.getByRole('button',{name:'상태 새로고침',exact:true});
  await expect(check).toBeEnabled();
  await page.evaluate(()=>sendControlsFixture.asyncAnswer.complete());
  await check.click();
  await expect(page.getByText('Answer received without reloading',{exact:true})).toBeVisible({timeout:8000});
  await expect(card).toHaveCount(0);
  expect(await page.evaluate(()=>{
    const answer=sendControlsFixture.asyncAnswer;
    return {writes:answer.writes.length,reads:answer.reads};
  })).toEqual({writes:1,reads:3});
});

test('a question receipt survives the card disappearing during a disconnect',async({page})=>{
  const card=await prepareAsyncAnswer(page,'held');
  await expect(card).toHaveAttribute('data-answer-status','submitting');
  await page.waitForFunction(()=>sendControlsFixture.asyncAnswer.accept);
  await page.evaluate(()=>{
    const fixture=sendControlsFixture;
    fixture.asyncAnswer.staleRequests=fixture.meta.requests;
    fixture.update('active',{connected:false,requests:[]});
  });
  await expect(card).toHaveCount(0);
  await page.evaluate(()=>sendControlsFixture.asyncAnswer.accept());
  await page.waitForFunction(()=>approvalBusy===0);
  await page.evaluate(()=>{
    const fixture=sendControlsFixture;
    fixture.update('active',{connected:true,requests:fixture.asyncAnswer.staleRequests});
  });
  await expect(card).toHaveAttribute('data-answer-status','accepted');
  await expect(card.locator('button[type=submit]')).toBeDisabled();
  await expect(card.locator('select')).toBeDisabled();
  expect(await page.evaluate(()=>sendControlsFixture.asyncAnswer.writes.length)).toBe(1);
});

async function installNativeOffline(page){
  await page.route('**/__android-offline-fixture.js',route=>route.fulfill({
    contentType:'text/javascript',
    body:readFileSync(path.join(__dirname,'../../mobile/shared/web/mobile-offline.js'),'utf8')
  }));
  await page.addScriptTag({url:'/__android-offline-fixture.js'});
}

// A held reply was already produced for this specific chat, as on a slow
// mobile connection. Releasing it can never read the new chat's fixture data.
async function holdForegroundReply(page,{status,sync=true,transition='resume'}){
  await page.waitForFunction(sync=>sync?sendControlsFixture.watching:!!sendControlsFixture.publish,sync);
  await installNativeOffline(page);
  await page.evaluate(()=>{
    sendControlsFixture.nativeState=(foreground,networkAvailable,networkEpoch='fixture-wifi')=>window.CodexBridgeNativeOffline.receive(
      '__BRIDGE_CLIPBOARD_TOKEN__',{state:{foreground,networkAvailable,networkEpoch}});
  });
  if(transition==='networkSwitch'){
    await page.evaluate(()=>sendControlsFixture.nativeState(true,true));
    await page.waitForFunction(()=>sendControlsFixture.watching&&chatTimeline.sync.watch&&!chatTimeline.sync.watch.signal.aborted);
  }
  await page.evaluate(({status,sync,transition})=>{
    const fixture=sendControlsFixture,originalFetch=window.fetch,first=currentId;
    if(transition!=='networkSwitch')fixture.nativeState(false,true);
    fixture.meta={...fixture.meta,status};
    fixture.syncVersion=2;
    fixture.extraRows=[{key:'foreground-update',role:'assistant',kind:'agentMessage',turnId:'foreground-turn',
      order:3,version:'2',text:'Latest reply after returning to the chat'}];
    fixture.reply=status==='active'?'queued':'accepted';
    let release,released=false;
    const held=new Promise(resolve=>{release=resolve;});
    fixture.heldForegroundReads=0;
    window.fetch=async(url,options)=>{
      const path=new URL(url,location.href);
      // 기본 시험 서버는 실제 게이트웨이가 없어 목록의 5초 주기 요청에도 503을 보낸다.
      // 이 경우는 같은 채팅의 최근 기록만 밀리고 나머지 연결은 정상인 상황이다.
      if(transition==='busyHistory'&&path.pathname==='/api/activity')
        return new Response(JSON.stringify({sessions:[]}),{headers:{'Content-Type':'application/json'}});
      const read=sync?path.pathname.endsWith('/sync')&&path.searchParams.get('mode')==='recent':path.pathname.endsWith('/changes');
      if(!released&&read&&path.pathname.split('/').at(-2)===first){
        const response=sync?await originalFetch(url,options):new Response(JSON.stringify({...fixture.page(),sequence:2}),
          {headers:{'Content-Type':'application/json'}});
        fixture.heldForegroundReads++;
        await held;
        if(transition==='busyHistory')return new Response(JSON.stringify({code:'sync_history_busy',error:'busy'}),
          {status:503,headers:{'Content-Type':'application/json'}});
        return response;
      }
      return originalFetch(url,options);
    };
    fixture.releaseForegroundReply=()=>{released=true;release();};
    if(transition==='networkSwitch')fixture.nativeState(true,true,'fixture-mobile-data');
    else fixture.nativeState(true,transition!=='offlineResume');
  },{status,sync,transition});
  if(transition==='offlineResume'){
    await expect(page.locator('#message')).toBeEditable();
    await page.evaluate(()=>sendControlsFixture.nativeState(true,true));
  }
  await page.waitForFunction(()=>sendControlsFixture.heldForegroundReads>0);
}

for(const [status,sync,transition] of [
  ['active',true,'resume'],['idle',true,'offlineResume'],['active',false,'resume'],['active',true,'networkSwitch'],
  ['active',true,'busyHistory'],['idle',true,'busyHistory']
]){
  test(`mobile foreground waits for current send state (${sync?'sync':'legacy'}, ${status}, ${transition})`,async({page})=>{
    await prepare(page,[],sync);
    const input=page.locator('#message'),send=page.locator('#send');
    const draft='Keep this message while the chat refreshes';
    await input.fill(draft);
    await expect(send).toBeEnabled();
    await holdForegroundReply(page,{status,sync,transition});
    if(transition==='networkSwitch')expect(await page.evaluate(()=>!document.hidden&&navigator.onLine)).toBe(true);
    // The keyboard shortcut submits the form directly, bypassing the DOM
    // button. Both entry points have to honor the same pending read.
    await expect(send).toBeDisabled();
    await send.evaluate(button=>button.click());
    await input.press('Control+Enter');
    await expect(input).toHaveValue(draft);
    expect(await page.evaluate(()=>sendControlsFixture.writes)).toEqual([]);
    if(transition==='busyHistory')await page.evaluate(()=>{
      const fallback=window.BridgeHotOffline?.fallback;
      sendControlsFixture.archiveAttempts=[];
      window.BridgeHotOffline={...window.BridgeHotOffline,fallback:(...args)=>{
        sendControlsFixture.archiveAttempts.push([args[0],args.at(-1)?.status]);
        if(fallback)return fallback(...args);
        throw args.at(-1);
      }};
    });
    await page.evaluate(()=>sendControlsFixture.releaseForegroundReply());
    await expect(page.locator('#messages').getByText('Latest reply after returning to the chat',{exact:true})).toBeVisible();
    if(transition==='busyHistory')expect(await page.evaluate(()=>sendControlsFixture.archiveAttempts)).toEqual([]);
    await expect(send).toBeEnabled();
    await expect(input).toHaveValue(draft);
    expect(await page.evaluate(()=>sendControlsFixture.writes)).toEqual([]);
    await send.click();
    await expect(input).toHaveValue('');
    expect(await page.evaluate(()=>sendControlsFixture.writes.map(({mode,text})=>({mode,text})))).toEqual([
      {mode:status==='active'?'queue':'send',text:draft}
    ]);
  });
}

test('mobile foreground invalidates an idle send staged before the latest snapshot',async({page})=>{
  await prepare(page,[],true);
  const input=page.locator('#message'),send=page.locator('#send'),draft='Keep the staged draft after resume';
  await page.evaluate(()=>{
    const fixture=sendControlsFixture;
    draftGateway='a'.repeat(32);
    renderState(fixture.meta);
    const begin=composerDrafts.beginSend.bind(composerDrafts);
    composerDrafts.beginSend=async(...args)=>{
      const record=await begin(...args);
      // Pause after the real receipt is stored, before the POST can start.
      composerDrafts.beginSend=begin;
      fixture.stagedId=record?.id;
      await new Promise(resolve=>{fixture.releaseStage=resolve;});
      return record;
    };
  });
  await input.fill(draft);
  await send.click();
  await page.waitForFunction(()=>!!sendControlsFixture.stagedId);
  await holdForegroundReply(page,{status:'active'});
  await page.evaluate(()=>sendControlsFixture.releaseForegroundReply());
  await expect(page.locator('#messages').getByText('Latest reply after returning to the chat',{exact:true})).toBeVisible();
  await page.evaluate(()=>sendControlsFixture.releaseStage());
  await expect(send).toBeEnabled();
  await expect(input).toHaveValue(draft);
  expect(await page.evaluate(()=>({
    pending:!!composerDrafts.pendingSend(codexDraftScope),text:composerDrafts.load(codexDraftScope)?.text,
    posts:sendControlsFixture.writes.length
  }))).toEqual({pending:false,text:draft,posts:0});
  await send.click();
  await expect(input).toHaveValue('');
  const writes=await page.evaluate(()=>sendControlsFixture.writes.map(({mode,text,id})=>
    ({mode,text,reused:id===sendControlsFixture.stagedId})));
  expect(writes).toEqual([{mode:'queue',text:draft,reused:false}]);
});

test('a late mobile foreground reply cannot change the next chat or submit its draft',async({page})=>{
  await prepare(page,[],true);
  const input=page.locator('#message'),send=page.locator('#send');
  await input.fill('First chat draft');
  await holdForegroundReply(page,{status:'active'});
  await expect(send).toBeDisabled();
  await page.evaluate(async()=>{
    const id='77777777-1111-4111-8111-111111111111',fixture=sendControlsFixture;
    fixture.meta={...fixture.meta,id,status:'idle',title:'Second foreground chat'};
    fixture.extraRows=[{key:'other-chat',role:'assistant',kind:'agentMessage',turnId:'second-turn',
      order:3,version:'1',text:'Second chat reply'}];
    fixture.reply='accepted';
    listRows.push({id,host:'local',title:fixture.meta.title});
    await openChat(id,'local');
  });
  await expect(page.locator('#messages').getByText('Second chat reply',{exact:true})).toBeVisible();
  await input.fill('Second chat draft');
  await expect(send).toBeEnabled();
  await page.evaluate(()=>sendControlsFixture.releaseForegroundReply());
  await send.click();
  await expect(input).toHaveValue('');
  expect(await page.evaluate(()=>sendControlsFixture.writes.map(({text,mode})=>({text,mode})))).toEqual([
    {text:'Second chat draft',mode:'send'}
  ]);
  await expect(page.locator('#messages').getByText('Latest reply after returning to the chat',{exact:true})).toHaveCount(0);
});

test('an Android network change replaces a stalled live watch while staying online',async({page})=>{
  await prepare(page,[],true);
  await page.waitForFunction(()=>sendControlsFixture.watching);
  await installNativeOffline(page);
  await page.evaluate(()=>{
    const fixture=sendControlsFixture;
    fixture.networkState=epoch=>window.CodexBridgeNativeOffline.receive('__BRIDGE_CLIPBOARD_TOKEN__',
      {state:{foreground:true,networkAvailable:true,networkEpoch:epoch}});
    fixture.networkState('fixture-wifi');
  });
  await page.waitForFunction(()=>sendControlsFixture.watching&&chatTimeline.sync.watch&&!chatTimeline.sync.watch.signal.aborted);
  await page.evaluate(()=>{
    const fixture=sendControlsFixture;
    fixture.previousWatch=chatTimeline.sync.watch.signal;
    fixture.syncVersion=2;
    fixture.extraRows=[{key:'network-answer',order:3,role:'assistant',kind:'agentMessage',phase:'final_answer',
      turnId:'network-turn',version:'complete',text:'Answer after changing Android networks'}];
    fixture.networkState('fixture-mobile-data');
  });
  await expect(page.getByText('Answer after changing Android networks',{exact:true})).toBeVisible({timeout:8000});
  expect(await page.evaluate(()=>sendControlsFixture.previousWatch.aborted)).toBe(true);
  await expect.poll(()=>page.evaluate(()=>sendControlsFixture.watching&&sendControlsFixture.watchWait)).toBe('8000');
  expect(await page.evaluate(()=>sendControlsFixture.writes.length)).toBe(0);
});

test('a chat being opened while offline returns to live updates when the renderer attaches',async({page})=>{
  await prepare(page,[],true);
  await page.evaluate(async()=>{
    const fixture=sendControlsFixture,id='88888888-1111-4111-8111-111111111111';
    await BridgeChatSyncCache.bind({sessionSync:{version:1,gatewayId:'a'.repeat(32),identity:'b'.repeat(64)}});
    fixture.meta={...fixture.meta,id};
    listRows.push({id,host:'local',title:'Opening chat'});
    const reader=window.OfflineChatReader,load=BridgeFeatures.load;
    let release;
    const loading=new Promise(resolve=>release=resolve);
    BridgeFeatures.load=(name,...args)=>name==='chat'?loading:load.call(BridgeFeatures,name,...args);
    const archivePage=fixture.page();
    reader.enableHot(()=>Promise.reject(Error('No archive lookup in this fixture')));
    const request=reader.request;
    reader.request=()=>Promise.resolve({...archivePage,index:archivePage.rows});
    const opening=openChat(id,'local');
    fixture.finishOpening=async()=>{
      reader.disableHot();reader.request=request;BridgeFeatures.load=load;release();
      await opening;
    };
  });
  await page.evaluate(()=>sendControlsFixture.finishOpening());
  await expect.poll(()=>page.evaluate(()=>({
    offline:!!chatTimeline.syncTarget?.offline,watching:!!chatTimeline.sync.watch
  }))).toEqual({offline:false,watching:true});
});

test('a chat opened offline resumes when returning from the list after reconnecting',async({page})=>{
  await prepare(page,[],true);
  await page.evaluate(async()=>{
    const fixture=sendControlsFixture,id='99999999-1111-4111-8111-111111111111';
    await BridgeChatSyncCache.bind({sessionSync:{version:1,gatewayId:'a'.repeat(32),identity:'b'.repeat(64)}});
    fixture.meta={...fixture.meta,id};
    listRows.push({id,host:'local',title:'Offline chat'});
    const reader=window.OfflineChatReader,request=reader.request,archivePage=fixture.page();
    reader.enableHot(()=>Promise.reject(Error('No archive lookup in this fixture')));
    reader.request=path=>Promise.resolve(path.includes('/sessions/')?{...archivePage,index:archivePage.rows}:{sessions:[]});
    await openChat(id,'local');
    if(!chatTimeline.syncTarget?.offline)throw Error('The session did not open from offline history');
    $('back').click();
    reader.disableHot();reader.request=request;
    if(!listRows.some(row=>row.id===id))listRows.push({id,host:'local',title:'Offline chat'});
    await openChat(id,'local');
  });
  await expect.poll(()=>page.evaluate(()=>({
    offline:!!chatTimeline.syncTarget?.offline,watching:!!chatTimeline.sync.watch
  }))).toEqual({offline:false,watching:true});
});

test('a real file over 20 MiB reaches upload and the original attachment ID reaches send',async({page})=>{
  await prepare(page);
  const size=21*1024*1024+3;
  await page.locator('#attachment-input').setInputFiles({name:'large-fixture.bin',mimeType:'application/octet-stream',buffer:Buffer.alloc(size,120)});
  await expect.poll(()=>page.evaluate(()=>sendControlsFixture.uploadWrites.length)).toBe(1);
  const uploaded=await page.evaluate(()=>sendControlsFixture.uploadWrites[0]);
  expect(uploaded.size).toBe(size);expect(uploaded.name).toBe('large-fixture.bin');
  await expect(page.locator('#attachment-list')).toContainText('large-fixture.bin');
  await page.locator('#message').fill('첨부 확인');await expect(page.locator('#send')).toBeEnabled();await page.locator('#send').click();
  await expect.poll(()=>page.evaluate(()=>sendControlsFixture.writes.length)).toBe(1);
  expect(await page.evaluate(()=>sendControlsFixture.writes[0].attachments)).toEqual([uploaded.id]);
});

test('queue card opens its own editor and saving preserves order, attachment and composer draft',async({page})=>{
  await page.setViewportSize({...page.viewportSize(),height:510});
  await prepare(page);const id='33333333-3333-4333-8333-333333333333';
  await page.evaluate(id=>{
    const f=sendControlsFixture;f.managedQueue=[{id,text:'수정 전 대기 메시지',status:'queued',attachments:['original.txt']},{id:'44444444-4444-4444-8444-444444444444',text:'다음 메시지',status:'queued'}];
    f.update('active',{submissions:[{id,text:f.managedQueue[0].text,status:'queued',version:'a'.repeat(64),canSendNow:true}]});
  },id);
  await page.locator('#message').fill('지금 작성 중인 초안');
  const card=page.locator('#queued');await expect(card.getByRole('button',{name:'지금 보내기',exact:true})).toBeVisible();
  await expect(card.getByRole('button',{name:/철회/})).toHaveCount(0);await card.getByRole('button',{name:'다시 편집',exact:true}).click();
  const dialog=page.locator('.message-management');const editor=dialog.getByRole('textbox',{name:'대기 중인 메시지 편집'});
  await expect(editor).toHaveValue('수정 전 대기 메시지');await expect(page.locator('#message')).toHaveValue('지금 작성 중인 초안');
  await expect(editor).toBeInViewport({ratio:.75});
  await editor.fill('수정한 대기 메시지');
  await dialog.getByRole('button',{name:'닫기',exact:true}).click();
  await card.getByRole('button',{name:'다시 편집',exact:true}).click();
  await expect(editor).toHaveValue('수정한 대기 메시지');
  await expect(editor).toBeInViewport({ratio:.75});
  await dialog.getByRole('button',{name:'저장',exact:true}).click();
  await expect(editor).toHaveCount(0);
  expect(await page.evaluate(()=>sendControlsFixture.managedQueue.map(row=>({id:row.id,text:row.text,attachments:row.attachments})))).toEqual([{id,text:'수정한 대기 메시지',attachments:['original.txt']},{id:'44444444-4444-4444-8444-444444444444',text:'다음 메시지',attachments:undefined}]);
  const writes=await page.evaluate(()=>sendControlsFixture.edits);expect(writes).toHaveLength(1);expect(writes[0].id).toBe(id);expect(writes[0].action).toBe('edit');
  expect(await page.evaluate(()=>sendControlsFixture.writes.length+sendControlsFixture.queueWrites.length)).toBe(0);
  await expect(page.locator('#message')).toHaveValue('지금 작성 중인 초안');
});

test('native activity headings and permissions use requested Korean and switch back to English',async({page})=>{
  await prepare(page);await expect(page.locator('#permissions-button')).toHaveText('나 대신 승인');
  await page.evaluate(()=>{
    const label=workbench.node('span','','접는 사람');label.id='localized-folder-fixture';
    const name=workbench.raw(workbench.node('span','','접는 사람'));name.id='raw-filename-fixture';workbench.panel.append(label,name);
  });
  await expect(page.locator('#messages [data-key=tool] summary')).toHaveText('명령을 실행함');
  await page.evaluate(()=>{
    const f=sendControlsFixture;
    f.extraRows=[
      {key:'steer-event',order:3,role:'activity',kind:'steered',title:'steered',text:'unchanged tool output',version:1},
      {key:'approval-event',order:4,role:'activity',kind:'automaticApprovalReview',title:'Automatic approval review',
        reviewActionLabel:'git status',approvalReview:{id:'review-fixture',status:'inProgress'},text:'review rationale',version:1},
      {key:'read-event',order:5,role:'activity',kind:'commandExecution',turnId:'operations',
        commandActions:['read','listFiles'],text:'first command',version:1},
      {key:'search-event',order:6,role:'activity',kind:'commandExecution',turnId:'operations',
        commandActions:['readSkill','search'],text:'second command\nother output',version:1}
    ];
    chatTimeline.apply({...f.page(),sequence:2});f.update('active');
  });
  await expect(page.locator('#working')).toHaveText('Codex 생각 중');
  await expect(page.locator('#messages [data-key=steer-event] summary')).toHaveText('스티어링함');
  const review=page.locator('#messages [data-key=approval-event] summary');
  await expect(review).toHaveText('git statusㆍ자동 검토 중');
  const group=page.locator('#messages .activity-group');
  await expect(group.locator('.activity-group-label')).toHaveText('파일 읽음 · 파일 목록 확인함 · 스킬 읽음 · 파일 검색함');
  await group.locator(':scope > summary').click();
  await expect(group.locator('[data-key=search-event] summary')).toHaveText('second command');
  await page.evaluate(()=>{BridgeI18n.setLanguage('en');BridgeI18n.apply();chatTimeline.relabel();});
  await expect(page.locator('#messages [data-key=tool] summary')).toHaveText('Ran a command');
  await expect(page.locator('#messages [data-key=steer-event] summary')).toHaveText('Steered');
  await expect(review).toHaveText('git statusㆍAuto-review in progress');
  await expect(group.locator('.activity-group-label')).toHaveText('Read files · Listed directory contents · Read skills · Searched workspace files');
  await expect(page.locator('#localized-folder-fixture')).toHaveText('Folder');
  await expect(page.locator('#raw-filename-fixture')).toHaveText('접는 사람');
  await page.evaluate(()=>{BridgeI18n.setLanguage('ko');BridgeI18n.apply();chatTimeline.relabel();});
  await expect(review).toHaveText('git statusㆍ자동 검토 중');
  await expect(page.locator('#localized-folder-fixture')).toHaveText('폴더');
  await expect(page.locator('#raw-filename-fixture')).toHaveText('접는 사람');
});

test('reasoning uses the last nonempty line beside Thinking and never renders timeline items',async({page},testInfo)=>{
  await prepare(page);
  const working=page.locator('#working');
  await expect(page.locator('#appearance-expand-reasoning')).toHaveCount(0);
  await expect(page.locator('#messages [data-key=reason]')).toHaveCount(0);
  await page.evaluate(()=>sendControlsFixture.update('active',{reasoningTurnId:'first',reasoningSummary:'첫 번째 줄\n**마지막 요약 한 줄**\n  '}));
  await expect(working).toHaveText('Codex 생각 중ㆍ마지막 요약 한 줄');
  await page.evaluate(()=>sendControlsFixture.update('active',{reasoningSummary:' \n'}));
  await expect(working).toHaveText('Codex 생각 중ㆍ마지막 요약 한 줄');
  await page.evaluate(()=>sendControlsFixture.update('active',{reasoningSummary:'**\n  '}));
  await expect(working).toHaveText('Codex 생각 중ㆍ마지막 요약 한 줄');
  await page.evaluate(()=>sendControlsFixture.update('active',{reasoningSummary:'한 줄로만 표시해야 하는 긴 요약입니다. '.repeat(40)}));
  for(const width of [320,390,1280]){
    await page.setViewportSize({width,height:844});
    const summary=working.locator('.chat-progress-summary');
    expect(await summary.evaluate(n=>({nowrap:getComputedStyle(n).whiteSpace,overflow:getComputedStyle(n).textOverflow,lines:n.getBoundingClientRect().height/parseFloat(getComputedStyle(n).lineHeight)}))).toMatchObject({nowrap:'nowrap',overflow:'ellipsis'});
    expect(await summary.evaluate(n=>{const range=document.createRange();range.selectNodeContents(n);const tops=[...range.getClientRects()].map(r=>r.top);return Math.max(...tops)-Math.min(...tops);})).toBeLessThan(3);
    expect(await page.locator('#composer').evaluate(n=>n.scrollWidth<=n.clientWidth+1)).toBe(true);
    await page.screenshot({path:testInfo.outputPath(`reasoning-one-line-${width}.png`)});
  }
  await page.evaluate(()=>{const n=document.getElementById('appearance-reasoning');n.checked=false;n.onchange();});
  await expect(working).toHaveText('Codex 생각 중');
  await page.evaluate(()=>{const n=document.getElementById('appearance-reasoning');n.checked=true;n.onchange();sendControlsFixture.update('active',{reasoningTurnId:'second',reasoningSummary:''});});
  await expect(working).toHaveText('Codex 생각 중');
  await page.evaluate(()=>sendControlsFixture.update('idle'));await expect(working).toBeHidden();
  expect(await page.evaluate(()=>sendControlsFixture.details.length)).toBe(0);
});

test('compaction states and locale selections work in Korean, English and Chinese',async({page})=>{
  await prepare(page);
  await page.evaluate(()=>{const f=sendControlsFixture;f.extraRows=[{key:'compact',order:3,role:'activity',kind:'contextCompaction',title:'contextCompaction',status:'completed',text:'',version:1},{key:'autocompact',order:4,role:'activity',kind:'autoContextCompaction',title:'autoContextCompaction',status:'inProgress',text:'',version:1}];chatTimeline.apply({...f.page(),sequence:2});});
  const languages=[['ko','컨텍스트 압축됨','컨텍스트 자동 압축 중','이 채팅 이어가기…'],['en','Context compacted','Automatically compacting context','Continue this chat…'],['zh','上下文已压缩','正在自动压缩上下文','继续这条聊天…']];
  for(const [language,compact,auto,placeholder]of languages){
    await page.evaluate(language=>{BridgeI18n.setLanguage(language);BridgeI18n.apply();chatTimeline.relabel();},language);
    await expect(page.locator('#messages [data-key=compact] summary')).toHaveText(compact);
    await expect(page.locator('#messages [data-key=autocompact] summary')).toHaveText(auto);
    await expect(page.locator('#message')).toHaveAttribute('placeholder',placeholder);
  }
  await page.route('**/api/auth',async route=>{const response=await route.fetch(),data=await response.json();data.uiLanguage=null;await route.fulfill({response,json:data});});
  await prepare(page);expect(await page.evaluate(()=>BridgeI18n.language())).toBe('zh');
  await page.evaluate(()=>{BridgeI18n.setLanguage('zh-CN');BridgeI18n.apply();});
  expect(await page.evaluate(()=>localStorage.getItem('bridge-language'))).toBe('zh');
  await expect(page.locator('#appearance-language')).toHaveValue('zh');
});

test('native compaction source and completed update the same activity before its turn ends',async({page},testInfo)=>{
  await prepare(page);
  await page.evaluate(()=>{
    const f=sendControlsFixture;
    f.extraRows=[{key:'native-compact',order:3,role:'activity',kind:'contextCompaction',title:'contextCompaction',source:'automatic',completed:false,turnStatus:'completed',text:'',version:1}];
    chatTimeline.apply({...f.page(),sequence:2});
    window.nativeCompactionKeys=[...chatTimeline.rows.keys()];
  });
  const heading=page.locator('#messages [data-key=native-compact] summary');
  await expect(heading).toHaveText('컨텍스트 자동 압축 중');
  await testInfo.attach('native-automatic-compaction',{body:await page.screenshot(),contentType:'image/png'});
  await page.evaluate(()=>{
    const f=sendControlsFixture;f.extraRows[0]={...f.extraRows[0],source:'manual',version:2};chatTimeline.apply({...f.page(),sequence:3});
  });
  await expect(heading).toHaveText('컨텍스트 압축 중');
  await page.evaluate(()=>{
    const f=sendControlsFixture;f.extraRows[0]={...f.extraRows[0],source:'automatic',completed:true,turnStatus:'inProgress',version:3};chatTimeline.apply({...f.page(),sequence:4});
  });
  for(const [lang,label]of [['ko','컨텍스트 압축됨'],['en','Context compacted'],['zh','上下文已压缩']]){
    await page.evaluate(lang=>{BridgeI18n.setLanguage(lang);chatTimeline.relabel();},lang);
    await expect(heading).toHaveText(label);
  }
  await page.evaluate(()=>{BridgeI18n.setLanguage('ko');chatTimeline.relabel();});
  await expect(heading).toHaveText('컨텍스트 압축됨');
  await expect(page.locator('#messages [data-key=native-compact]')).toHaveCount(1);
  expect(await page.evaluate(()=>[...chatTimeline.rows.keys()])).toEqual(await page.evaluate(()=>window.nativeCompactionKeys));
  expect(await page.evaluate(()=>sendControlsFixture.details.length)).toBe(0);
  await testInfo.attach('native-completed-compaction',{body:await page.screenshot(),contentType:'image/png'});
});

test('account quota keeps all toolbar buttons on one row and exposes refresh and reset times',async({page},testInfo)=>{
  await prepare(page);const quota=page.locator('#quota-button');
  await expect(quota).toContainText('0%');await expect(quota).toContainText('75%');
  const fast=page.locator('#composer .fast-mode-toggle');
  for(const theme of ['light','dark']){
    await page.evaluate(theme=>{document.documentElement.dataset.theme=theme;},theme);
    await expect(fast).toHaveCSS('border-top-width','0px');
    await expect(quota).toHaveCSS('border-top-width','0px');
  }
  for(const width of [320,390,430,1280]){
    await page.setViewportSize({width,height:844});
    const q=await quota.boundingBox(),c=await page.locator('#composer .context-usage').boundingBox();
    expect(q.x).toBeGreaterThanOrEqual(c.x+c.width);expect(Math.abs(q.y+q.height/2-c.y-c.height/2)).toBeLessThan(4);
    const controls=await page.locator('#composer .composer-tools').evaluate(node=>[...node.querySelectorAll('button')].filter(n=>!n.hidden&&n.getBoundingClientRect().width).map(n=>{const r=n.getBoundingClientRect();return {id:n.id,width:r.width,y:r.top+r.height/2};}));
    expect(Math.max(...controls.map(n=>n.y))-Math.min(...controls.map(n=>n.y))).toBeLessThan(4);
    for(const control of controls)expect(control.width,control.id+' remains usable').toBeGreaterThanOrEqual(24);
    expect(await page.locator('#composer').evaluate(n=>n.scrollWidth<=n.clientWidth+1)).toBe(true);
    await page.screenshot({path:testInfo.outputPath(`quota-${width}.png`)});
  }
  await page.evaluate(async()=>{sendControlsFixture.quotaWindows=[{windowDurationMins:10080,remainingPercent:75,resetsAt:1800500000}];await codexQuota.refresh(true);});
  await expect(quota.locator('.quota-window-percent')).toHaveText('주간 75%');
  await expect(quota.locator('.quota-tool-label')).toBeHidden();
  await page.setViewportSize({width:320,height:844});
  const weekly=await quota.boundingBox(),context=await page.locator('#composer .context-usage').boundingBox();
  expect(Math.abs(weekly.y+weekly.height/2-context.y-context.height/2)).toBeLessThan(4);
  expect(await page.locator('#composer').evaluate(n=>n.scrollWidth<=n.clientWidth+1)).toBe(true);
  await page.screenshot({path:testInfo.outputPath('weekly-only-320.png')});
  for(const windows of [
    [{windowDurationMins:300,remainingPercent:100,resetsAt:1800000000},{windowDurationMins:10080,remainingPercent:100,resetsAt:1800500000}],
    [{windowDurationMins:10080,remainingPercent:100,resetsAt:1800500000}],
  ]){
    await page.evaluate(async windows=>{sendControlsFixture.quotaWindows=windows;await codexQuota.refresh(true);},windows);
    await expect(quota).toContainText('100%');
    const ys=await page.locator('#composer .composer-tools').evaluate(node=>[...node.querySelectorAll('button')].filter(n=>!n.hidden&&n.getBoundingClientRect().width).map(n=>{const r=n.getBoundingClientRect();return r.top+r.height/2;}));
    expect(Math.max(...ys)-Math.min(...ys)).toBeLessThan(4);
    expect(await page.locator('#composer').evaluate(n=>n.scrollWidth<=n.clientWidth+1)).toBe(true);
  }
  const initial=await page.evaluate(()=>sendControlsFixture.quotaReads.length);await quota.click();const dialog=page.locator('.quota-details-dialog');
  await expect(dialog).toContainText('재설정 시간:');await dialog.getByRole('button',{name:'사용 한도 새로고침'}).click();
  await expect.poll(()=>page.evaluate(()=>sendControlsFixture.quotaReads.length)).toBe(initial+1);
  expect(await page.evaluate(()=>sendControlsFixture.quotaReads.at(-1))).toContain('cached=0');
  await dialog.getByRole('button',{name:'닫기',exact:true}).click();
  await page.evaluate(()=>{currentHost='wsl:fixture';workbench.current.host=currentHost;sendControlsFixture.update('active');});await expect(quota).toBeHidden();
});

test.describe('touch composer',()=>{
  test.use({hasTouch:true,isMobile:true});

  test('weekly usage fits before the collapse button at touch viewport widths',async({page})=>{
    await prepare(page);
    await page.evaluate(async()=>{
      document.documentElement.classList.add('bridge-mobile');
      sendControlsFixture.quotaWindows=[{windowDurationMins:10080,remainingPercent:100,resetsAt:1800500000}];
      await codexQuota.refresh(true);
      sendControlsFixture.update('active');
    });
    await page.locator('#message').fill('터치 화면 검증');
    const quota=page.locator('#quota-button');
    await expect(quota.locator('.quota-window-percent')).toHaveText('주간 100%');
    await expect(quota.locator('.quota-tool-label')).toBeHidden();
    for(const [width,spacing] of [[844,0],[390,0],[320,0],[320,1.5]]){
      await page.setViewportSize({width,height:480});
      // Font metrics vary between Android and WebKit builds.
      await quota.evaluate((button,gap)=>{button.style.letterSpacing=gap+'px';},spacing);
      const layout=await quota.evaluate(button=>{
        const group=button.closest('.toolbar-tool');
        const toolbar=group.closest('.toolbar-right');
        const collapse=toolbar.querySelector('[data-composer-tool=collapse]');
        const badge=button.getBoundingClientRect();
        const row=toolbar.getBoundingClientRect();
        return {
          touch:matchMedia('(pointer: coarse)').matches,
          fitsGroup:badge.right<=group.getBoundingClientRect().right+1,
          fitsToolbar:badge.left>=row.left-1&&badge.right<=row.right+1,
          beforeCollapse:badge.right<=collapse.getBoundingClientRect().left+1,
          leftScrolls:toolbar.previousElementSibling.scrollWidth>toolbar.previousElementSibling.clientWidth+1,
          scrolls:toolbar.scrollWidth>toolbar.clientWidth+1
        };
      });
      expect(layout,`weekly limit at ${width}px and spacing ${spacing}px`).toEqual({
        touch:true,fitsGroup:true,fitsToolbar:true,beforeCollapse:true,leftScrolls:false,scrolls:false
      });
      await expect(quota).toHaveCSS('font-size','11px');
    }
    await quota.tap();
    await expect(page.locator('.quota-details-dialog')).toContainText('재설정 시간:');
  });
});

test('settings keep translation keys and edits when returning from Chinese to Korean or English',async({page})=>{
  await prepare(page);await page.locator('#message').fill('언어를 바꿔도 남길 초안');
  await page.evaluate(()=>document.getElementById('appearance-dialog').showModal());
  const title=page.locator('#appearance-heading'),select=page.locator('#appearance-language');
  for(const [language,expected] of [['zh','设置'],['ko','설정'],['en','Settings'],['zh','设置'],['ko','설정']]){
    await select.selectOption(language);await expect(title).toHaveText(expected);await expect(title).toHaveAttribute('data-i18n','설정');
    expect(await page.evaluate(()=>BridgeI18n.language())).toBe(language);
    await expect(page.locator('#appearance-dialog [data-i18n="테마"]')).toHaveText({ko:'테마',en:'Theme',zh:'主题'}[language]);
  }
  await page.locator('#appearance-dialog .picker-head [data-close=appearance-dialog]').click();
  await expect(page.locator('#message')).toHaveValue('언어를 바꿔도 남길 초안');
  await page.evaluate(()=>document.getElementById('appearance-dialog').showModal());await expect(title).toHaveText('설정');
});

test('native connection controls follow all three languages without changing addresses',async({page})=>{
  await prepare(page);
  await page.evaluate(()=>{
    window.prompt=(key)=>key.startsWith('codexbridge-channels:')
      ?JSON.stringify({rows:[{url:'https://saved.example.test',ms:5}],mode:'auto',current:'https://saved.example.test'})
      :null;
  });
  await page.evaluate(readFileSync(path.join(__dirname,'../../mobile/shared/web/mobile-ui.js'),'utf8'));
  await page.evaluate(()=>{
    const dialog=document.createElement('dialog');dialog.id='fixture-channel-picker';
    document.body.append(dialog);dialog.showModal();window.BridgeMobileChannels.mount(dialog);
  });
  const picker=page.locator('#fixture-channel-picker');
  for(const [language,heading,automatic] of [['zh','连接信道','自动切换'],['ko','연결 경로','자동 전환'],['en','Connection channels','Automatic']]){
    await page.evaluate(value=>BridgeI18n.setLanguage(value),language);
    await expect(picker.locator('h3 span')).toHaveText(heading);
    await expect(picker.getByRole('button',{name:automatic,exact:true})).toHaveAttribute('aria-pressed','true');
    await expect(picker.locator('.channel-option')).toContainText('https://saved.example.test');
  }
});

test('Codex persistent effort cannot carry over to unsupported new chats as manual input',async({page})=>{
  await prepare(page);
  const result=await page.evaluate(()=>{
    const picker=new BridgeCreationModelPicker({root:document.createElement('section')});
    picker.show({cache:{identity:'scope'},capabilities:{manualEffort:true,catalogOnlyEfforts:['persistent']},
      currentModel:'unsupported',currentEffort:'persistent',
      models:[{id:'unsupported',efforts:['high']},{id:'supported',efforts:['persistent']},{id:'unlisted',efforts:[]}]});
    const initial=picker.effort.value;
    picker.effort.value='__manual__';picker.manualEffort.value='persistent';
    const manual=picker.valid();
    picker.model.value='unlisted';picker.model.onchange();
    const omitted=picker.valid(),warning=picker.unsupported.hidden?'':picker.unsupported.textContent;
    picker.effort.value='__manual__';picker.manualEffort.value='high';
    picker.changed();
    const explicit=picker.valid()&&picker.unsupported.hidden;
    picker.model.value='supported';picker.model.onchange();picker.effort.value='persistent';
    const selection=picker.selection();picker.dispose();
    return {initial,manual,omitted,warning,explicit,selection};
  });
  expect(result).toEqual({initial:'',manual:false,omitted:false,warning:'이 모델은 선택한 추론 강도를 지원하지 않습니다.',explicit:true,selection:{model:'supported',effort:'persistent',modelCatalogIdentity:'scope'}});
});

test('Codex persistent effort must not leak when switching to a model with no effort list',async({page})=>{
  await prepare(page);
  await page.evaluate(()=>{
    sendControlsFixture.models=[{id:'fixture',efforts:['high','persistent']},{id:'other',efforts:[]}];
    sendControlsFixture.update('idle',{effort:'persistent'});
  });
  await page.locator('#model-button').click();
  await expect(page.locator('#effort-select')).toHaveValue('persistent');
  await page.locator('#model-options label:has(input[value="other"])').click();
  const submit=page.locator('#model-save');
  await expect(submit).toBeDisabled();
  await expect(page.locator('#model-error')).toHaveText('먼저 추론 강도를 선택하세요.');
  await expect(page.locator('#effort-options input[value="persistent"]')).toHaveCount(0);
  await page.locator('#effort-options label:has(input[value="high"])').click();
  await expect(submit).toBeEnabled();await expect(page.locator('#model-error')).toHaveText('');
  await submit.click();await expect(page.locator('#model-dialog')).toBeHidden();
  expect(await page.evaluate(()=>sendControlsFixture.settingsWrites)).toEqual([{model:'other',effort:'high'}]);
});

test('Codex persistent effort follows the selected model and is submitted with Fast',async({page})=>{
  await prepare(page);
  await page.evaluate(()=>{
    sendControlsFixture.models=[
      {id:'fixture',efforts:['high','ultra']},
      {id:'supported',fastTier:'priority',efforts:['low','medium','high','xhigh','max','ultra','persistent']},
      {id:'unspecified',efforts:[]},
    ];
  });
  await page.locator('#model-button').click();
  const persistent=page.locator('#effort-options label:has(input[value="persistent"])');
  const choose=id=>page.locator(`#model-options label:has(input[value="${id}"])`).click();
  await expect(page.locator('#model-options input[value="supported"]')).toHaveCount(1);
  await expect(persistent).toHaveCount(0);
  await choose('supported');
  await expect(persistent).toHaveText('Persistent');
  await persistent.click();
  await expect(page.locator('#effort-select')).toHaveValue('persistent');
  await choose('unspecified');
  await expect(persistent).toHaveCount(0);
  await choose('supported');
  await persistent.click();
  await page.locator('#fast-mode-enabled').check();
  await page.locator('#model-save').click();
  await expect(page.locator('#model-dialog')).toBeHidden();
  expect(await page.evaluate(()=>sendControlsFixture.settingsWrites)).toEqual([{model:'supported',effort:'persistent',fastMode:true}]);
});

test('Fast lightning toggles next to context without changing model, effort or drafts',async({page},testInfo)=>{
  await prepare(page);
  const fast=page.locator('#fast-mode-toggle'),input=page.locator('#message');
  await expect(fast).toBeEnabled();await expect(fast).toHaveAttribute('aria-pressed','false');
  await input.fill('전환 중에도 남겨 둘 초안');
  for(const width of [320,390,1280]){
    await page.setViewportSize({width,height:844});
    const fastBox=await fast.boundingBox(),contextBox=await page.locator('#composer .context-usage').boundingBox();
    expect(fastBox.x+fastBox.width).toBeLessThanOrEqual(contextBox.x+1);
    expect(Math.abs(fastBox.y-contextBox.y)).toBeLessThan(4);
    expect(await page.locator('#composer').evaluate(node=>node.scrollWidth<=node.clientWidth+1)).toBe(true);
    await page.screenshot({path:testInfo.outputPath(`fast-toggle-${width}.png`)});
  }
  await page.evaluate(()=>{BridgeI18n.setLanguage('en');BridgeI18n.apply();});await expect(fast).toHaveAttribute('aria-label','Fast mode off');
  await page.evaluate(()=>{BridgeI18n.setLanguage('ko');BridgeI18n.apply();});
  await page.evaluate(()=>sendControlsFixture.holdSettings=true);await fast.click();
  await expect(fast).toBeDisabled();await fast.dispatchEvent('click');
  expect(await page.evaluate(()=>sendControlsFixture.settingsWrites)).toEqual([{model:'fixture',effort:'high',fastMode:true}]);
  await page.evaluate(()=>{sendControlsFixture.holdSettings=false;sendControlsFixture.finishSettings();});
  await expect(fast).toHaveAttribute('aria-pressed','true');await expect(fast).toBeEnabled();
  await fast.click();await expect(fast).toHaveAttribute('aria-pressed','false');
  expect(await page.evaluate(()=>sendControlsFixture.settingsWrites)).toEqual([{model:'fixture',effort:'high',fastMode:true},{model:'fixture',effort:'high',fastMode:false}]);
  await expect(input).toHaveValue('전환 중에도 남겨 둘 초안');
  expect(await page.evaluate(()=>sendControlsFixture.writes.length)).toBe(0);
  await page.evaluate(()=>sendControlsFixture.update('idle',{model:'unsupported-model'}));await expect(fast).toBeDisabled();
});

test('original chat search paginates and ignores a result after the chat changes', async ({page}) => {
  await prepare(page);
  await page.evaluate(() => {
    window.historyLookups = [];
    threadLookup.request = async (target, action, body) => {
      if (action === 'original-queue') return {available:true,rows:[
        {id:'first',text:'같은 메시지',attachments:[]},{id:'second',text:'같은 메시지',attachments:['doc.md']}]};
      historyLookups.push(body);
      if (body.term === '지연') return new Promise(resolve => window.finishSearch = resolve);
      if (body.target) return {source:'native', data:{role:'assistant',text:'오래된 턴의 원문', next:null}};
      const suffix = body.cursor ? '2' : '1';
      return {source:'native',data:[{itemId:'item'+suffix,turnId:'turn'+suffix,snippet:'검색 '+suffix,cursor:{value:'turn-anchor'}}],
        cursor:body.cursor ? null : {value:'page-anchor'}};
    };
    openCodexSessionMenu(document.querySelector('#chat-title'));
  });
  await page.getByRole('button',{name:'채팅에서 찾기'}).click();
  const dialog = page.locator('dialog:has(#thread-lookup-title)'), field = dialog.getByRole('searchbox');
  await field.fill('한글'); await field.press('Enter');
  await dialog.getByRole('button',{name:'결과 더 보기'}).click();
  await dialog.getByRole('button',{name:'검색 2'}).click();
  await expect(dialog).toContainText('오래된 턴의 원문');
  expect(await page.evaluate(()=>historyLookups.at(-1).target)).toEqual(['turn2','item2']);
  await field.fill('지연'); await field.press('Enter');
  await page.waitForFunction(()=>typeof finishSearch==='function');
  await page.evaluate(()=>{
    const old=threadLookup.scope; threadLookup.scope=()=>({...old(), key:'changed'});
    finishSearch({source:'native',data:[{snippet:'이전 채팅 비공개 내용'}],cursor:null});
  });
  await expect(dialog).not.toContainText('이전 채팅 비공개 내용');
  await expect(dialog).not.toBeVisible({timeout:5000});
  await page.evaluate(()=>threadLookup.open('queue'));
  await expect(dialog.locator('[data-id]')).toHaveCount(2);
  await expect(dialog.locator('[data-id="second"]')).toContainText('doc.md');
});

test('Codex queue count follows the original session across visibility, focus and send acknowledgements', async ({page}) => {
  await page.clock.install();
  await prepare(page);
  await page.evaluate(() => {
    const fixture = window.originalQueueFixture = {rows:[], reads:0, hidden:false, hold:false};
    fixture.setRows = (...texts) => { fixture.rows = texts.map(text => ({id:text, text, attachments:[]})); };
    fixture.setHidden = hidden => {
      fixture.hidden = hidden;
      document.dispatchEvent(new Event('visibilitychange'));
    };
    Object.defineProperty(document, 'hidden', {get:() => fixture.hidden, configurable:true});
    const request = threadLookup.request;
    threadLookup.request = async (target, action, body, signal) => {
      if (action !== 'original-queue') return request(target, action, body, signal);
      fixture.reads++;
      const result = {available:true, rows:fixture.rows};
      if (fixture.hold) {
        fixture.hold = false;
        return new Promise(resolve => {
          fixture.signal = signal;
          fixture.release = () => resolve(result);
        });
      }
      return result;
    };
    fixture.setRows('Codex 앱에서 대기 중인 메시지');
    sendControlsFixture.update('active', {queueRevision:0});
  });
  const badge = page.locator('#queued .native-queue-count');
  await page.clock.runFor(250);
  await expect(badge).toHaveText('Codex 대기열 · 1');
  const reads = await page.evaluate(() => originalQueueFixture.reads);
  await page.evaluate(() => {
    originalQueueFixture.setHidden(true);
    originalQueueFixture.setRows();
  });
  await page.clock.runFor(11000);
  expect(await page.evaluate(() => originalQueueFixture.reads)).toBe(reads);
  await page.evaluate(() => originalQueueFixture.setHidden(false));
  await page.clock.runFor(250);
  await expect(badge).toHaveCount(0);
  await expect.poll(()=>page.evaluate(()=>sendControlsFixture.resumeReads)).toBe(1);

  await page.evaluate(() => {
    originalQueueFixture.setRows('Codex에서 추가한 첫 메시지', 'Codex에서 추가한 두 번째 메시지');
    window.dispatchEvent(new Event('focus'));
  });
  await page.clock.runFor(250);
  await expect(badge).toHaveText('Codex 대기열 · 2');
  await badge.click();
  const dialog = page.locator('dialog:has(#thread-lookup-title)');
  await expect(dialog.locator('[data-id]')).toHaveCount(2);
  await page.evaluate(() => originalQueueFixture.setRows('Codex에서 추가한 두 번째 메시지'));
  await page.clock.runFor(3100);
  await expect(dialog.locator('[data-id]')).toHaveCount(1);
  await expect(badge).toHaveText('Codex 대기열 · 1');
  await dialog.getByRole('button', {name:'닫기', exact:true}).click();

  await page.evaluate(() => {
    originalQueueFixture.setRows('Codex에서 추가한 두 번째 메시지', 'Bridge에서 보낸 대기 메시지');
    sendControlsFixture.reply = 'queued';
    sendControlsFixture.queueOwner = 'native';
  });
  await page.locator('#message').fill('Bridge에서 보낸 대기 메시지');
  await page.locator('#send').click();
  await expect.poll(() => page.evaluate(() => sendControlsFixture.writes.length)).toBe(1);
  await page.clock.runFor(400);
  await expect(badge).toHaveText('Codex 대기열 · 2');

  await page.evaluate(() => {
    originalQueueFixture.hold = true;
    sendControlsFixture.update('active', {queueRevision:1});
  });
  await page.clock.runFor(250);
  await page.waitForFunction(() => typeof originalQueueFixture.release === 'function');
  await page.evaluate(() => {
    originalQueueFixture.setRows('다른 계정의 대기 메시지');
    const scope = threadLookup.scope;
    threadLookup.scope = () => ({...scope(), key:'different-account'});
    renderState(sendControlsFixture.meta);
  });
  await page.clock.runFor(250);
  await expect(badge).toHaveText('Codex 대기열 · 1');
  expect(await page.evaluate(() => originalQueueFixture.signal.aborted)).toBe(true);
  await page.evaluate(() => originalQueueFixture.release());
  await page.clock.runFor(250);
  await expect(badge).toHaveText('Codex 대기열 · 1');
  await badge.click();
  await expect(dialog.locator('[data-id]')).toHaveText('다른 계정의 대기 메시지');
});

test('first open recovers visible failed and completed work without a final answer',async({page})=>{
  await prepare(page,[],true);
  await page.waitForFunction(()=>sendControlsFixture.watching&&chatTimeline.sync.watch);
  await page.evaluate(()=>{
    const f=sendControlsFixture,prior=window.fetch,sync=chatTimeline.sync,rows=[],turns=[];
    f.reads={failed:0,completed:0};
    window.fetch=(url,options)=>{
      const q=new URL(url,location.href).searchParams,key=q.get('key');
      if(q.get('mode')!=='process'||!Object.hasOwn(f.reads,key))return prior(url,options);
      if(++f.reads[key]===1)return new Promise(()=>{});
      const row={turnId:key,key:key+'-step',role:'assistant',kind:'agentMessage',phase:'commentary',
        text:'Recovered '+key,order:1,version:'saved'};
      return Promise.resolve(new Response(JSON.stringify({rows:[row],index:[row]}),{headers:{'Content-Type':'application/json'}}));
    };
    for(const status of ['failed','completed']){
      const group={turnId:status,key:status,processCursor:status,role:'activity',kind:'processPage',order:rows.length+1,version:'v1'};
      rows.push({key:status+'-input',turnId:status,role:'user',kind:'userMessage',text:'Start '+status,
        originalQuestion:true,order:rows.length,version:'q'},group);
      turns.push({id:status,status,processes:[group]});
    }
    sync.clearWindow();
    sync.mergeRecent({...f.page(),index:rows,rows,turns,sourceVersion:'first-open'});
  });
  const messages=page.locator('#messages');
  await expect(messages.locator('button.chat-process-page:visible')).toHaveCount(2,{timeout:6500});
  for(const status of ['failed','completed'])
    await expect(messages.getByText('Recovered '+status,{exact:true})).toBeVisible({timeout:6500});
  await expect(messages.locator('.chat-process-page:visible')).toHaveCount(0);
  expect((await messages.innerText()).match(/(?:Start|Recovered) (?:failed|completed)/g)).toEqual([
    'Start failed','Recovered failed','Start completed','Recovered completed']);
  expect(await page.evaluate(()=>sendControlsFixture.reads)).toEqual({failed:2,completed:2});
  expect(await page.evaluate(()=>sendControlsFixture.writes.length)).toBe(0);
});
