'use strict';
const {test, expect} = require('@playwright/test');
const {readFileSync} = require('node:fs');
const path = require('node:path');

test.beforeEach(async ({context, request, baseURL}) => {
  await context.addInitScript(()=>{if(!localStorage.getItem('bridge-language'))localStorage.setItem('bridge-language','ko');});
  // Even a test failure must never fall through to a real client or upstream API.
  await context.route('**/*', route => new URL(route.request().url()).origin === baseURL
    ? route.continue() : route.abort());
  expect(await (await request.get('/__fixture_health')).json()).toEqual({fixture: 'cmb-browser-regression'});
});

test('a live chat preserves its transcript and clears the failed process pager on a healthy watch',async({page})=>{
  await ready(page);
  await page.evaluate(async()=>{
    await BridgeFeatures.load('chat');
    const viewport=document.createElement('section'),container=document.createElement('div');
    viewport.style.cssText='position:fixed;inset:0;z-index:100;overflow:auto;background:var(--bg)';
    viewport.id='process-recovery';viewport.append(container);document.body.append(viewport);
    const base={turnId:'t',turnStatus:'inProgress',version:'1'};
    const marker={...base,key:'g',processCursor:'g',kind:'processPage',role:'activity'};
    const rows=[{...base,key:'q',role:'user',text:'Original question'},marker,
      {...base,key:'a',role:'assistant',phase:'commentary',text:'Current progress'}];
    const step=key=>({...base,key,kind:'commandExecution',role:'activity',text:'echo '+key});
    let recover;
    const ready=new Promise(resolve=>{recover=resolve;});
    const state=window.__processRecovery={recover,attempts:0};
    const url=action=>'/synthetic/'+action;
    const request=async(raw,body)=>{
      const query=new URL(raw,location.href).searchParams,mode=query.get('mode');
      if(body!==undefined)throw Error('unexpected write');
      if(mode==='recent')return {rows,index:rows,turns:[{id:'t',status:'inProgress',processes:[marker]}],
        meta:{status:'active',requests:[]},sourceVersion:'same'};
      if(mode==='watch'){await ready;return {notModified:true,version:'same'};}
      if(mode!=='process'||query.get('key')!=='g')throw Error('unexpected request');
      if(query.get('after')==='latest')return {rows:[step('second')],previous:'second'};
      if(query.get('before')!=='second')throw Error('lost boundary');
      if(++state.attempts<=2)throw Object.assign(Error('temporary'),{status:503});
      return {rows:[step('first')],previous:null};
    };
    state.timeline=new ChatTimeline({url,request,syncTarget:{url:url('sync'),request},
      elements:{viewport,container,older:document.createElement('button'),newer:document.createElement('button')},
      renderMeta(){},renderText:(node,text)=>{node.textContent=text;},status(){}});
    await state.timeline.start();
  });
  const panel=page.locator('#process-recovery');
  await page.waitForFunction(()=>window.__processRecovery.attempts===2);
  await expect(panel.locator('button.chat-process-page:visible')).toHaveCount(1);
  await expect(panel.locator('[data-key="process-later:g"]')).toBeVisible();
  await expect(panel.locator('[data-key="process-earlier:g"]')).toBeHidden();
  await expect(panel.getByText('Current progress',{exact:true})).toBeVisible();
  await page.evaluate(()=>window.__processRecovery.recover());
  await page.waitForFunction(()=>window.__processRecovery.attempts===3);
  await expect(panel.locator('.chat-process-page:visible')).toHaveCount(0);
  await expect(panel.getByText('Original question',{exact:true})).toBeVisible();
  await expect(panel.getByText('Current progress',{exact:true})).toBeVisible();
  const transcript=panel.locator('[data-key="q"],[data-key="first"],[data-key="second"],[data-key="a"]');
  await expect(transcript).toHaveCount(4);
  expect(await transcript.evaluateAll(nodes=>nodes.map(node=>node.dataset.key))).toEqual(['q','first','second','a']);
  expect(await page.evaluate(()=>{
    const {timeline}=window.__processRecovery;
    const rows=timeline.sync.project().filter(row=>row.kind!=='syncProcessPage').map(row=>row.key);
    timeline.dispose();
    return rows;
  })).toEqual(['q','first','second','a']);
});

test('a moving recent window preserves ordered messages across partial history, removal and repeated refresh',async({page})=>{
  await ready(page);
  await page.evaluate(async()=>{
    await BridgeFeatures.load('chat');
    const viewport=document.createElement('section'),container=document.createElement('div');
    viewport.style.cssText='position:fixed;inset:0;z-index:100;overflow:auto;background:var(--bg)';
    viewport.id='range-order';viewport.append(container);document.body.append(viewport);
    const messages={q1:'첫 번째 질문',p1:'이전 진행 상황',a1:'첫 번째 답변',
      q2:'두 번째 질문',a2:'두 번째 답변',q3:'세 번째 질문',a3:'세 번째 답변'};
    const snapshot=keys=>{
      const rows=keys.map(key=>({turnId:key[1],turnStatus:'completed',key,version:'a'.repeat(24),
        role:key.startsWith('q')?'user':'assistant',phase:key.startsWith('a')?'final_answer':'commentary',
        text:messages[key],kind:key.startsWith('q')?'userMessage':'agentMessage'}));
      return {rows,index:rows,turns:[...new Set(rows.map(r=>r.turnId))].map(id=>({id,status:'completed'})),
        hasMore:true,before:keys[0],range:{start:keys[0],end:keys.at(-1),complete:true},
        sourceVersion:keys.join('-'),meta:{status:'idle',requests:[]}};
    };
    const state=window.__rangeOrder={calls:[],source:['q1','p1','a1','q2','a2']};
    const url=action=>'/synthetic/'+action;
    const request=async(raw,body)=>{
      if(body!==undefined)throw Error('unexpected write');
      const query=new URL(raw,location.href).searchParams,mode=query.get('mode');
      if(mode==='recent')return snapshot(['q1','a1','q2','a2']);
      if(mode==='watch')return new Promise(()=>{});
      if(mode!=='range')throw Error('unexpected request '+mode);
      const keys=state.source.slice(state.source.indexOf(query.get('start')),state.source.indexOf(query.get('end'))+1);
      const result=snapshot(keys.slice(0,2));
      state.calls.push(keys[0]);
      if(keys.length>2)result.range={...result.range,next:keys[2],complete:false};
      else result.deleted=query.getAll('known').map(v=>v.split(':')[0]).filter(key=>!state.source.includes(key));
      return result;
    };
    const timeline=new ChatTimeline({url,request,syncTarget:{url:url('sync'),request},
      elements:{viewport,container,older:document.createElement('button'),newer:document.createElement('button')},
      renderMeta(){},renderText:(node,text)=>{node.textContent=text;},status(){}});
    await timeline.start();
    state.timeline=timeline;
    state.move=()=>timeline.sync.mergeRecent(snapshot(['q2','a2','q3','a3']));
    state.refresh=()=>timeline.sync.reconcile({controller:new AbortController(),observed:new Map()});
  });
  const panel=page.locator('#range-order');
  const check=async keys=>{
    const messages=panel.locator('[data-key]').filter({hasText:/질문|답변|진행 상황/});
    await expect.poll(()=>messages.evaluateAll(nodes=>nodes.map(node=>node.dataset.key))).toEqual(keys);
    await expect(panel.locator('.chat-process-page:visible')).toHaveCount(0);
    await expect(panel.getByText(/로드할 수 없습니다|중간 작업 기록 불러오는 중/)).toHaveCount(0);
    await expect(panel.locator('[data-key="'+keys.at(-1)+'"]')).toBeVisible();
  };
  await check(['q1','a1','q2','a2']);
  await page.evaluate(async()=>{const state=window.__rangeOrder;state.move();await state.refresh();});
  await check(['q1','p1','a1','q2','a2','q3','a3']);
  await page.evaluate(async()=>{
    const state=window.__rangeOrder;
    state.source.splice(1,1);
    await state.refresh();
    await state.refresh();
  });
  await check(['q1','a1','q2','a2','q3','a3']);
  expect(await page.evaluate(()=>{const state=window.__rangeOrder;state.timeline.dispose();return state.calls;}))
    .toEqual(['q1','a1','a2','q1','q2','q1','q2']);
});

test('expanded recorded diff retries an interrupted chunk once without duplicate lines',async({page})=>{
  await ready(page);
  await page.evaluate(async()=>{
    await BridgeFeatures.load('chat');
    const card=document.createElement('details');card.id='recorded-edit';document.body.append(card);
    const file={path:'before.py',hasDiff:true,added:1,removed:1};
    const row={key:'footer',turnId:'turn',version:'v1',fileSummary:{files:[file]}};
    const reads=window.__diffReads=[];
    const timeline={abort:new AbortController(),rows:new Map([[row.key,{row}]]),active:()=>true,
      readDetails:async(_,offset,index)=>{
        reads.push([offset,index]);
        if(reads.length===1)throw Object.assign(Error('delay'),{code:'sync_read_timeout'});
        return {key:row.key,version:row.version,fileIndex:index,text:'@@ -1 +1 @@\n-old\n+new\n',offset,next:null};
      }};
    card.append(renderTurnDiffFile(timeline,row,file,0,card));card.open=true;
  });
  await expect(page.locator('#recorded-edit .wb-diff-line.added')).toHaveCount(1,{timeout:3000});
  expect(await page.evaluate(()=>window.__diffReads)).toEqual([[0,0],[0,0]]);
});

test('a denied diff cancels its earlier transient retry even when a healthy watch resumes',async({page})=>{
  await ready(page);
  await page.evaluate(async()=>{
    await BridgeFeatures.load('chat');
    const card=document.createElement('details');card.id='denied-diff';document.body.append(card);
    const file={path:'before.py',hasDiff:true,added:1,removed:1};
    const row={key:'footer',turnId:'turn',version:'v1',fileSummary:{files:[file]}};
    window.__reads=0;
    const timeline=window.__deniedTimeline=Object.assign(Object.create(ChatTimeline.prototype),{
      abort:new AbortController(),rows:new Map([[row.key,{row}]]),active:()=>true,sync:{},
      readDetails:async()=>{throw Object.assign(Error('failed'),{status:++window.__reads<=2?503:403});}
    });
    card.append(renderTurnDiffFile(timeline,row,file,0,card));card.open=true;
  });
  const retry=page.locator('#denied-diff .turn-diff-action');
  await expect(retry).toBeVisible({timeout:3000});
  expect(await page.evaluate(()=>window.__reads)).toBe(2);
  await retry.evaluate(button=>button.click());
  await expect(retry).toBeEnabled();
  expect(await page.evaluate(()=>{window.__deniedTimeline.retryVisibleDetails();return window.__reads;})).toBe(3);
});

test('a healthy watch resumes an interrupted detail at its last offset without retrying denied reads',async({page})=>{
  await ready(page);
  await page.evaluate(async()=>{
    await BridgeFeatures.load('chat');
    const viewport=document.createElement('section'),container=document.createElement('div');
    viewport.id='body-recovery';viewport.append(container);document.body.append(viewport);
    const rows=['reply','denied','unavailable','folded','archive','missing'].map(key=>({key,turnId:key,kind:'agentMessage',role:'assistant',
      ...(key==='folded'?{phase:'commentary'}:{}),
      text:'preview',version:'v1',truncated:true,detailCursor:key}));
    let recover;
    const waiting=new Promise(resolve=>{recover=resolve;});
    const state=window.__bodyRecovery={recover,watches:0,offsets:{reply:[],denied:[],unavailable:[],folded:[],archive:[],missing:[]}};
    const url=action=>'/synthetic/'+action;
    const request=async(raw,body)=>{
      const query=new URL(raw,location.href).searchParams,mode=query.get('mode');
      if(body!==undefined)throw Error('unexpected write');
      if(mode==='recent')return {index:rows,rows,meta:{status:'idle',requests:[]},sourceVersion:'same'};
      if(mode==='watch'){await waiting;state.watches++;return {notModified:true,version:'same'};}
      if(mode!=='body')throw Error('unexpected request');
      const key=query.get('key'),offset=Number(query.get('offset'));
      state.offsets[key].push(offset);
      if(key==='archive'&&!state.watches||key==='missing'){
        state.timeline.syncTarget.offline=true;
        throw Error('Offline history unavailable');
      }
      if(key==='denied')throw Object.assign(Error('permission'),{status:403});
      if(key==='unavailable'||key==='folded'||offset&&!state.watches)throw Object.assign(Error('network'),{status:503});
      return {key,version:'v1',text:offset?'second':'first ',offset,next:offset?null:6};
    };
    const timeline=state.timeline=new ChatTimeline({url,request,syncTarget:{url:url('sync'),request},
      elements:{viewport,container,older:document.createElement('button'),newer:document.createElement('button')},
      renderMeta(){},renderText:(node,text)=>{node.textContent=text;},status(){}});
    await timeline.start();
    const buttons=[...container.querySelectorAll('.detail-more')];
    await buttons[0].onclick();
    const [archive,missing]=buttons.splice(-2);
    const reading=Promise.all(buttons.map(button=>button.onclick()));
    container.querySelector('[data-key="folded"]').classList.add('chat-process-collapsed');
    await reading;
    await archive.onclick();
    await archive.onclick(); // 오프라인에서 다시 눌러도 서버 복구 예약을 취소하지 않는다.
    timeline.syncTarget.offline=false;
    await missing.onclick();
    timeline.syncTarget.offline=false;
  });
  const panel=page.locator('#body-recovery');
  await expect(panel.locator('[data-key="reply"] .message-body')).toHaveText('first');
  await page.evaluate(()=>window.__bodyRecovery.recover());
  await page.waitForFunction(()=>window.__bodyRecovery.offsets.missing.length===2);
  await page.evaluate(()=>{window.__bodyRecovery.timeline.syncTarget.offline=false;});
  await page.waitForFunction(()=>window.__bodyRecovery.watches>=2);
  await expect(panel.locator('[data-key="reply"] .message-body')).toHaveText('first second');
  await expect(panel.locator('[data-key="reply"] .detail-more')).toBeHidden();
  await expect(panel.locator('[data-key="archive"] .message-body')).toHaveText('first');
  expect(await page.evaluate(async()=>{
    const {timeline,offsets}=window.__bodyRecovery;
    timeline.syncTarget.offline=false;
    timeline.sync.retryVisibleReads();
    await new Promise(resolve=>setTimeout(resolve,0));
    timeline.dispose();
    return offsets;
  })).toEqual({reply:[0,6,6,6],denied:[0],unavailable:[0,0,0],folded:[0],archive:[0,0],missing:[0,0]});
});

test('native approval choices and multi-select responses are bound to the reviewed request',async({page})=>{
  await ready(page);
  const result=await page.evaluate(async()=>{
    await BridgeFeatures.load('chat');
    const original=window.fetch,writes=[],group=document.createElement('section');document.body.append(group);
    window.fetch=async(url,options)=>{
      if(new URL(url,location.href).pathname.endsWith('/respond')){
        writes.push(JSON.parse(options.body));return new Response('{"status":"submitted"}',{headers:{'Content-Type':'application/json'}});
      }
      return original(url,options);
    };
    const mount=(method,params,snapshot)=>{const card=renderNativeRequest({id:'synthetic-'+snapshot,method,params,snapshot,supported:true});group.replaceChildren(card);return card;};
    try{
      const rule={acceptWithExecpolicyAmendment:{execpolicy_amendment:['git','status']}};
      let card=mount('item/commandExecution/requestApproval',{command:'git status',availableDecisions:[rule,'decline'],additionalPermissions:{network:true}},'policy');
      if(card.querySelectorAll('button').length!==2||!card.textContent.includes('network'))throw Error('unavailable decision or missing permissions');
      card.querySelector('button').click();card.querySelector('button').click();
      await new Promise(requestAnimationFrame);
      card=mount('item/tool/requestOptionPicker',{question:'Pick',options:[{label:'a'},{label:'b'}],allowMultiple:true},'picker');
      for(const box of card.querySelectorAll('input'))box.click();card.querySelector('textarea').value='note';
      card.querySelector('form').requestSubmit();await new Promise(requestAnimationFrame);
      card=mount('mcpServer/elicitation/request',{requestedSchema:{type:'object',properties:{items:{type:'array',items:{enum:['v1','v2'],enumNames:['First','Second']}}},required:['items']}},'mcp');
      for(const row of card.querySelector('select').options)row.selected=true;
      card.querySelector('form').requestSubmit();await new Promise(requestAnimationFrame);
      return writes.map(row=>row.response);
    }finally{window.fetch=original;group.remove();}
  });
  expect(result).toEqual([{decision:{acceptWithExecpolicyAmendment:{execpolicy_amendment:['git','status']}},reviewedRequest:'policy'},
    {action:'submit',selectedOptions:['a','b'],freeformAnswer:'note',reviewedRequest:'picker'},{action:'accept',content:{items:['v1','v2']},reviewedRequest:'mcp'}]);
});

async function ready(page, scenario = 'success') {
  await page.goto('/?case=' + scenario);
  await page.waitForFunction(() => {
    const status = document.getElementById('bootstrap-status');
    return status && (status.hidden || status.dataset.state === 'failed');
  });
}

test('interrupted session list distinguishes navigation, mobile handoff, lost reads and timeouts',async({page})=>{
  await ready(page,'session-menu');
  await page.waitForFunction(()=>!listLoading&&listReadFinished);
  await page.evaluate(()=>{
    BridgeI18n.setLanguage('ko');
    const original=window.fetch;
    const probe=window.listProbe={next:'',reads:0};
    window.fetch=async(input,options)=>{
      const url=new URL(input,location.href);
      if(url.pathname!=='/api/sessions'||url.searchParams.get('scope')!=='host')return original(input,options);
      const mode=probe.next;probe.next='';probe.reads++;
      if(mode==='wait')return new Promise((resolve,reject)=>{
        options.signal.addEventListener('abort',()=>reject(options.signal.reason),{once:true});
      });
      if(mode==='lost'){
        const controller=new AbortController();controller.abort();
        return original(input,{...options,signal:controller.signal});
      }
      if(mode==='timeout')throw new TypeError('Gateway response timed out');
      return original(input,options);
    };
  });
  const errors=page.locator('#host-errors');
  const cancelled=await page.evaluate(async()=>{
    listProbe.next='wait';const pending=loadList(true);
    window.dispatchEvent(new PageTransitionEvent('pagehide',{persisted:true}));
    // Capture before the regular list timer can refresh the page independently.
    const result=await pending,complete=listComplete,loading=listLoading,hidden=document.querySelector('#host-errors').hidden;
    const before=listProbe.reads;
    window.dispatchEvent(new PageTransitionEvent('pageshow',{persisted:true}));
    return {result,complete,loading,hidden,resumed:listProbe.reads>before};
  });
  expect(cancelled).toEqual({result:false,complete:false,loading:0,hidden:true,resumed:true});
  await page.waitForFunction(()=>listComplete&&!listLoading);
  const handoff=await page.evaluate(async()=>{
    listProbe.next='wait';const pending=loadList(true),before=listProbe.reads;
    window.dispatchEvent(new Event('bridge-channel-changed'));
    const resumed=listProbe.reads>before;
    return {result:await pending,resumed};
  });
  expect(handoff).toEqual({result:false,resumed:true});
  await page.waitForFunction(()=>listComplete&&!listLoading);
  await expect(errors).toBeHidden();
  for(const [mode,message] of [['lost','요청이 중단되었습니다. 다시 시도해 주세요.'],['timeout','연결 시간이 초과되었습니다.']]){
    await page.evaluate(async mode=>{listProbe.next=mode;await loadList(true);},mode);
    await expect(errors).toContainText(message);
    await expect(errors).not.toContainText('signal is aborted');
    await errors.getByRole('button',{name:'다시 시도'}).click();
    await expect(errors).toBeHidden();
  }
});

test('expanded Codex image details render their previews without replacing newer images',async({page})=>{
  await ready(page,'session-menu');
  const png=Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a8XcAAAAASUVORK5CYII=','base64');
  const imageIds={view:'a'.repeat(64),generated:'b'.repeat(64),tool:'c'.repeat(64),revised:'d'.repeat(64),old:'e'.repeat(64)};
  const requested=new Set();
  await page.route('**/api/sessions/*/desktop-images/*',route=>{
    requested.add(new URL(route.request().url()).pathname.split('/').pop());
    return route.fulfill({status:200,contentType:'image/png',body:png});
  });
  await page.route('**/__deferred-tool-image-fixture.js',route=>route.fulfill({
    contentType:'text/javascript',body:readFileSync(path.join(__dirname,'tool-images.browser.js')),
  }));
  await page.addScriptTag({url:'/__deferred-tool-image-fixture.js'});
  const checks=await page.evaluate(ids=>runDeferredToolImageTests(ids),imageIds);
  expect(checks).toHaveLength(15);
  expect([...requested].sort()).toEqual([imageIds.view,imageIds.generated,imageIds.tool,imageIds.revised]);
  await test.step('Computer use screenshots expand, zoom and follow visibility preferences',async()=>{
    const controls=await page.evaluate(id=>runToolImageTests(id),'f'.repeat(64));
    expect(controls).toHaveLength(56);
  });
});

test('failed chat previews keep their original link and retry only the chosen image',async({page})=>{
  await ready(page,'session-menu');
  const png=Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a8XcAAAAASUVORK5CYII=','base64');
  const session='/api/sessions/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee/';
  const sources=[session+'desktop-images/'+'a'.repeat(64),session+'desktop-images/'+'b'.repeat(64),
    session+'uploads/cccccccc-1111-2222-3333-dddddddddddd/preview'].map(path=>path+'?host=local');
  const calls=[0,0,0];
  let originals=0;
  await page.route('**'+session+'**',route=>{
    const url=new URL(route.request().url()),path=url.pathname+url.search;
    if(path===sources[2]+'&variant=original')originals++;
    else{
      const index=sources.indexOf(path);
      if(index===-1)return route.abort();
      calls[index]++;
      if(index===1&&calls[index]===1)return route.fulfill({status:503});
      if(index===2)return route.fulfill({status:403});
    }
    return route.fulfill({status:200,contentType:'image/png',body:png});
  });
  await page.evaluate(async sources=>{
    await BridgeFeatures.load('chat');
    const host=document.createElement('div');host.id='preview-recovery';host.className='timeline';
    host.style.cssText='position:fixed;inset:0;z-index:20;overflow:auto;background:var(--bg)';document.body.append(host);
    const items=['localImage','toolImage','image'].map((type,index)=>({type,name:index+'.png',index}));
    renderChatAttachments(host,items,{loading:'eager',url:({index})=>({
      preview:sources[index],original:sources[index]+(index===2?'&variant=original':''),
    })});
  },sources);
  const gallery=page.locator('#preview-recovery .timeline-attachments');
  const retries=gallery.locator('.attachment-retry'),links=gallery.locator('a[data-image-preview]');
  await expect(retries).toHaveCount(2);
  await expect(retries.first()).toBeVisible();
  await expect(links).toHaveCount(3);
  await expect(links.nth(1)).toHaveAttribute('href',sources[1]);
  await expect(links.nth(2)).toHaveAttribute('href',sources[2]+'&variant=original');
  await expect(links.nth(2)).toBeVisible();
  expect(calls).toEqual([1,1,1]);expect(originals).toBe(0);
  await retries.first().click();
  await expect(retries).toHaveCount(1);
  await expect.poll(()=>gallery.locator('img').evaluateAll(nodes=>nodes.filter(img=>img.naturalWidth).length)).toBe(2);
  await expect(links.nth(1).locator('img')).toHaveAttribute('src',sources[1]);
  await links.nth(2).click();
  const viewer=page.locator('#image-preview-dialog[open] img');
  await expect(viewer).toHaveAttribute('src',new URL(sources[2]+'&variant=original',page.url()).href);
  await expect.poll(()=>viewer.evaluate(img=>img.naturalWidth)).toBeGreaterThan(0);
  await expect.poll(()=>originals).toBe(1);
  expect(calls).toEqual([1,2,1]);
});

test('Git diff reading controls change rendered text and persist in historical diffs',async({page})=>{
  await ready(page);await page.evaluate(async()=>{BridgeI18n.setLanguage('zh');await BridgeFeatures.load('chat');});
  await page.evaluate(()=>{
    const node=(tag,cls='',text)=>{const element=document.createElement(tag);element.className=cls;if(text!==undefined)element.textContent=text;return element;};
    const body=node('div');body.id='diff-reading-fixture';body.style.cssText='position:fixed;inset:0;background:white;z-index:99999;overflow:auto';document.body.append(body);
    const workbench={node,raw:node=>node,button(text,action,label){const element=node('button','',text);element.onclick=action;if(label)element.setAttribute('aria-label',BridgeI18n.t(label));return element;},
      url:()=>'/fixture?diff=1',request:async()=>window.__readingDiff};
    window.__readingDiff={kind:'text',text:'@@ -1,40 +1,40 @@\n'+Array.from({length:40},(_,i)=>'+'+'changed '+i+' '+('long_content_'.repeat(50))).join('\n')};
    window.__readingPanel=new GitPanel(workbench,{}, {body});
    const header=node('div','wb-git-diff-head'),content=node('div','wb-git-diff');content.style.height='240px';content.style.flex='none';body.append(header,content);
    window.__readingPanel.renderDiff(window.__readingDiff,content,header);
  });
  const fixture=page.locator('#diff-reading-fixture'),diff=fixture.locator('.wb-git-diff'),code=diff.locator('code').nth(1);
  const original=await diff.textContent();
  expect(await diff.evaluate(el=>el.scrollWidth>el.clientWidth)).toBe(true);
  await fixture.locator('summary').click();
  const before=await code.evaluate(el=>parseFloat(getComputedStyle(el).fontSize));
  await fixture.getByRole('button',{name:'增大所有文件字号',exact:true}).click();
  expect(await code.evaluate(el=>parseFloat(getComputedStyle(el).fontSize))).toBe(before+1);
  await diff.evaluate(el=>el.scrollTop=90);
  await fixture.getByRole('button',{name:'自动换行',exact:true}).click();
  expect(await diff.evaluate(el=>el.scrollWidth<=el.clientWidth+1)).toBe(true);
  expect(await diff.evaluate(el=>el.scrollTop)).toBe(90);
  expect(await diff.textContent()).toBe(original);
  await expect(diff.locator('.added .wb-diff-number').nth(1)).toHaveText('1');
  await page.evaluate(async()=>{const area=document.createElement('div');document.getElementById('diff-reading-fixture').replaceChildren(area);await window.__readingPanel.showHistoricalDiff('fixture','file.txt',area);});
  await expect(diff).toHaveAttribute('data-wrap','true');
  expect(await code.evaluate(el=>parseFloat(getComputedStyle(el).fontSize))).toBe(before+1);
  expect(await diff.textContent()).toBe(original);
  await page.evaluate(()=>{window.__readingPanel.dispose();document.getElementById('diff-reading-fixture').remove();});
});

test('Codex initialization is available remotely and shares one confirmed native transaction',async({page})=>{
  await ready(page,'session-menu');
  await page.evaluate(()=>BridgeI18n.setLanguage('zh'));
  await page.waitForFunction(()=>typeof clientNavigation!=='undefined'&&clientNavigation.clients.length>0);
  await page.evaluate(readFileSync(path.join(__dirname,'codex-initialization.browser.js'),'utf8'));
  const result=await page.evaluate(()=>runCodexInitializationChecks());
  expect(result.passed).toBe(8);
  await page.evaluate(readFileSync(path.join(__dirname,'../../desktop/features/clients/desktop-sessions.js'),'utf8')+'\nwindow.DesktopConnectionsPanel=DesktopConnectionsPanel;void 0;');
  const desktop=await page.evaluate(()=>runCodexGatewayInitializationChecks());
  expect(desktop.passed).toBe(4);
});

test('Git history remains available after an oversized changes list and loads older commits by page', async ({page}) => {
  await ready(page);
  await page.evaluate(readFileSync(path.join(__dirname,'../../web/features/workspace/git-panel.js'),'utf8'));
  const result = await page.evaluate(async () => {
    BridgeI18n.setLanguage('ko');
    const body = document.createElement('div'); document.body.append(body);
    let statusRequests = 0; const historyRequests = [];
    const workbench = {
      node(tag, cls = '', text) {
        const node = document.createElement(tag); node.className = cls;
        if (text !== undefined) node.textContent = BridgeI18n.t(text);
        return node;
      },
      button(text, action) { const node = this.node('button', '', text); node.onclick = action; return node; },
      raw(node) { return node; },
      url: (_session, operation) => '/fixture/' + operation + '?',
      async request(url) {
        if (url.includes('git-repositories')) return {repositories:[{path:'',root:'/fixture'}],project:'/fixture'};
        if (url.includes('git-status')) { statusRequests++; throw Error('Git 变更列表过大或不可读取'); }
        historyRequests.push(url);
        return {commits:[{id:'a'.repeat(40),parents:[],author:'Fixture',date:'2026-11-20T00:00:00Z',subject:'Latest commit',refs:'HEAD -> main'}],hasMore:true};
      }
    };
    const panel = new GitPanel(workbench, {host:'remote:fixture'}, {body});
    const wait = async predicate => { for (let i = 0; i < 100; i++) { if (predicate()) return; await new Promise(resolve => setTimeout(resolve, 5)); } throw Error('Git history fixture did not settle'); };
    await panel.load();
    await wait(() => !!body.querySelector('.wb-history-row'));
    const latestVisibleByDefault = body.querySelector('.wb-history-row')?.textContent.includes('Latest commit') || false;
    const historyTitle = body.querySelector('.wb-git-heading span').textContent;
    const firstLimit = new URL(historyRequests[0], location.href).searchParams.get('limit');
    body.querySelector('.wb-history-list button:last-child').click(); await wait(() => historyRequests.length === 2);
    await wait(() => body.querySelector('.wb-history-list')?.textContent.includes(BridgeI18n.t('이전 커밋 로드')));
    const nextLimit = new URL(historyRequests[1], location.href).searchParams.get('limit');
    body.querySelector('.wb-git-modes button:first-child').click(); await wait(() => statusRequests === 1);
    const navigationVisible = !!body.querySelector('.wb-git-modes') && body.querySelectorAll('.wb-git-modes button').length === 3;
    const changeErrorVisible = !!body.querySelector('.wb-status.error');
    body.querySelector('.wb-git-modes button:nth-child(2)').click(); await wait(() => historyRequests.length === 3);
    panel.dispose(); body.remove();
    return {statusRequests, historyRequests:historyRequests.length, navigationVisible, changeErrorVisible, latestVisibleByDefault, historyTitle, firstLimit, nextLimit};
  });
  expect(result).toEqual({statusRequests:1,historyRequests:3,navigationVisible:true,changeErrorVisible:true,latestVisibleByDefault:true,historyTitle:'커밋 기록',firstLimit:'40',nextLimit:'80'});
});

async function historyCacheFixture(browser,viewport){
  const context=await browser.newContext({viewport});
  await context.route('**/*',route=>new URL(route.request().url()).origin==='https://history-cache.fixture.invalid'
    ?route.fulfill({contentType:'text/html',body:'<!doctype html><title>Synthetic history cache</title><body></body>'}):route.abort());
  const page=async()=>{const result=await context.newPage();await result.goto('https://history-cache.fixture.invalid/');
    await result.addScriptTag({content:readFileSync(path.join(__dirname,'../../web/features/chat/history-cache.js'),'utf8')});return result;};
  return {context,page};
}

test('persistent history cache isolates scopes retains valid pages and survives unavailable IndexedDB',async({browser},info)=>{
  const fixture=await historyCacheFixture(browser,info.project.use.viewport);
  try{
    const page=await fixture.page();await page.addScriptTag({content:readFileSync(path.join(__dirname,'history-cache.browser.js'),'utf8')});
    const result=await page.evaluate(()=>runHistoryCacheBrowserChecks());
    expect(result.failures).toEqual([]);expect(result.passed).toBe(13);
  }finally{await fixture.context.close();}
});

test('history cache logout session and namespace forget defeat stale writes from another real page',async({browser},info)=>{
  const fixture=await historyCacheFixture(browser,info.project.use.viewport);
  try{
    const writer=await fixture.page(),cleaner=await fixture.page();
    for(const page of [writer,cleaner])await page.evaluate(()=>{window.__historyClock=1000000;window.__historyCache=new ChatHistoryCache(indexedDB,()=>window.__historyClock);});
    for(const mode of ['session','namespace','logout']){
      const scope=JSON.stringify(['auth-a','host-a','claude',mode+'-race']),namespace=JSON.stringify(['auth-a','host-a','claude']),other=JSON.stringify(['auth-a','host-a','codex','keep']);
      await cleaner.evaluate(async other=>{await __historyCache.forget();window.__historyClock+=10;await __historyCache.write(other,'recent',{text:'keep'});},other);
      const now=await cleaner.evaluate(()=>window.__historyClock);
      await writer.evaluate(async({scope,now})=>{
        window.__historyClock=now;const db=await __historyCache.open();let release;const gate=new Promise(resolve=>release=resolve);
        window.__restoreOpen=__historyCache.open.bind(__historyCache);__historyCache.open=async()=>{await gate;return db;};window.__releaseWrite=release;
        window.__staleWrite=__historyCache.write(scope,'recent',{text:'old cached history'});
      },{scope,now});
      await cleaner.evaluate(async({scope,mode,namespace})=>{window.__historyClock++;if(mode==='namespace')await __historyCache.forgetNamespace(namespace);else await __historyCache.forget(mode==='logout'?undefined:scope);},{scope,mode,namespace});
      expect(await writer.evaluate(async now=>{window.__historyClock=now;window.__releaseWrite();const written=await window.__staleWrite;__historyCache.open=window.__restoreOpen;return written;},now+1)).toBe(false);
      expect(await cleaner.evaluate(scope=>__historyCache.read(scope),scope)).toBeNull();
      expect(await cleaner.evaluate(other=>__historyCache.read(other),other)).toEqual(mode==='logout'?null:{text:'keep'});
      expect(await writer.evaluate(async({scope,now})=>{window.__historyClock=now+2;return __historyCache.write(scope,'recent',{text:'new history'});},{scope,now})).toBe(true);
      expect(await cleaner.evaluate(async({scope,now})=>{window.__historyClock=now+2;return __historyCache.read(scope);},{scope,now})).toEqual({text:'new history'});
    }
  }finally{await fixture.context.close();}
});

test('quota account switch stays below native connection and syncs across gateway pages', async ({page, context}, info) => {
  let enabled=false;
  await context.route('**/api/accounts',route=>route.fulfill({json:{accounts:[],current:{kind:'signedOut',status:'ready'},switch:{phase:'complete'},desktopRuntime:{supported:true,configured:true},canManageDesktop:true}}));
  await context.route('**/api/quota-continuation',async route=>{
    if(route.request().method()==='POST')enabled=route.request().postDataJSON().enabled;
    await route.fulfill({contentType:'application/json',body:JSON.stringify({enabled,error:''})});
  });
  await ready(page,'session-menu');
  await expect(page.locator('#sidebar #quota-continue-enabled')).toHaveCount(0);
  await expect(page.locator('#quota-continue-enabled')).toBeHidden();
  await page.locator('#accounts-button').click();
  expect(await page.locator('#quota-continue-setting').evaluate(node=>node.previousElementSibling.classList.contains('accounts-native-runtime'))).toBe(true);
  const toggle=page.locator('#quota-continue-enabled');
  await expect(toggle).toBeVisible();await expect(toggle).toBeEnabled();
  await expect(toggle).not.toBeChecked();await toggle.check();
  await expect(toggle).toBeChecked();
  const other=await context.newPage();
  await ready(other,'session-menu');
  await other.locator('#accounts-button').click();
  await expect(other.locator('#quota-continue-enabled')).toBeChecked();
  await other.locator('#quota-continue-enabled').uncheck();
  await page.bringToFront();
  await expect(toggle).not.toBeChecked({timeout:15000});
  await expect(page.locator('#quota-continue-error')).toBeEmpty();
  await info.attach('quota-account-switch',{body:await page.screenshot({path:path.resolve(__dirname,'../../.tmp/quota-account-'+info.project.name+'.png')}),contentType:'image/png'});
  await other.close();
});

test('login status follows language changes without resetting attempts or credentials', async ({page}) => {
  await page.route('**/api/auth', route => route.fulfill({json: {
    authenticated: false, passwordless: false,
    loginStatus: {attemptsRemaining: 3, attemptLimit: 5, blocked: false},
  }}));
  await ready(page);
  await page.locator('#password').fill('synthetic-unsent-password');
  await page.locator('#phone-language').selectOption('en');
  await expect(page.locator('#login-attempts')).toHaveText('Attempts remaining: 3/5; 5 consecutive failures will block this IP.');
  await page.locator('#phone-language').selectOption('ko');
  await expect(page.locator('#login-attempts')).toHaveText('남은 시도 횟수:3/5; 5회 연속 실패하면 이 IP가 차단됩니다.');
  // Native/shared language changes also use the public language event.
  await page.evaluate(() => BridgeI18n.setLanguage('en'));
  await expect(page.locator('#login-attempts')).toHaveText('Attempts remaining: 3/5; 5 consecutive failures will block this IP.');
  await expect(page.locator('#password')).toHaveValue('synthetic-unsent-password');
  await expect(page.locator('#login-button')).toBeEnabled();
  await page.evaluate(() => renderLoginStatus({attemptsRemaining: 0, attemptLimit: 5, blocked: true}));
  await expect(page.locator('#login-attempts')).toHaveText( 'This IP is blocked. Unblock it under Login devices in the desktop gateway app.');
  await page.locator('#phone-language').selectOption('ko');
  await expect(page.locator('#login-attempts')).toHaveText('이 IP는 차단되었습니다. 데스크톱 게이트웨이 앱의 로그인 장치에서 차단을 해제하세요.');
  await expect(page.locator('#login-button')).toBeDisabled();
});

test('Codex recovery reasons and transfer controls follow the selected language', async ({page}) => {
  const source='网关程序已变化，请重新初始化 Codex 原生连接';
  await page.route(url=>url.pathname==='/api/accounts',route=>route.fulfill({json:{
    accounts:[], switch:{phase:'idle'}, current:{status:'checking'},
    desktopRuntime:{supported:true,configured:true,preparation:{state:'failed',reason:source}},
  }}));
  await ready(page,'session-menu');
  await expect(page.locator('#bootstrap-status')).toBeHidden();
  expect(await page.evaluate(()=>openCurrentAccounts())).toBe(true);
  const runtime=page.locator('#accounts-content .accounts-native-runtime .account-muted');
  const desktopMarkup=readFileSync(path.join(__dirname,'../../desktop/index.html'),'utf8');
  for(const [language,reason,desktop,close,guide,notification] of [
    ['ko','게이트웨이 실행 파일이 변경됐습니다. Codex 데스크톱 연결을 다시 초기화하세요.','데스크톱 앱','닫기','온라인 가이드','알림 닫기'],
    ['en','The gateway executable has changed. Initialize the native Codex connection again.','Desktop app','Close','Online guide','Dismiss notification'],
    ['zh',source,'桌面客户端','关闭','在线指引','关闭通知'],
  ]){
    await page.evaluate(language=>{
      const selector=document.getElementById('phone-language');
      selector.value=language;
      selector.dispatchEvent(new Event('change'));
    },language);
    await expect(runtime).toContainText(reason);
    await expect(page.locator('#desktop-backend')).toHaveAttribute('aria-label',desktop);
    for(const id of ['transfer-usage-dialog','transfer-clear-dialog']){
      await expect(page.locator('button[data-close="'+id+'"]')).toHaveAttribute('aria-label',close);
    }
    const native=await page.evaluate(markup=>{
      const root=new DOMParser().parseFromString(markup,'text/html');
      BridgeI18n.apply(root);
      return {
        guides:[...root.querySelectorAll('a')].filter(node=>node.getAttribute('href')?.startsWith('https://'))
          .map(node=>node.textContent.trim()).filter(text=>['在线指引','온라인 가이드','Online guide'].includes(text)),
        toast:root.querySelector('#toast-close').getAttribute('aria-label'),
      };
    },desktopMarkup);
    expect(native).toEqual({guides:[guide,guide,guide],toast:notification});
  }
});

test('shared composer preserves complete loading and unsupported slots', async ({page}, testInfo) => {
  await ready(page);await page.evaluate(()=>BridgeFeatures.load('chat'));
  await page.evaluate(readFileSync(path.join(__dirname,'shared-composer-loading.browser.js'),'utf8'));
  for(const width of [320,350,390,1280]){
    await page.setViewportSize({width,height:844});
    for(const language of ['ko','en']){
      await page.evaluate(language=>BridgeI18n.setLanguage(language),language);
      const result=await page.evaluate(()=>runSharedComposerLoadingChecks());
      expect(result.requests).toBe(0);expect(result.checks).toBeGreaterThan(80);
      await testInfo.attach(`composer-${width}-${language}`,{body:JSON.stringify(result),contentType:'application/json'});
    }
  }
});

test('Codex main composer columns and mixed capability states remain distinct', async ({page}, testInfo) => {
  await ready(page);await page.evaluate(()=>BridgeFeatures.load('chat'));
  await page.evaluate(readFileSync(path.join(__dirname,'shared-composer-loading.browser.js'),'utf8'));
  for(const width of [320,390]){
    await page.setViewportSize({width,height:844});
    for(const language of ['ko','en']){
      await page.evaluate(language=>BridgeI18n.setLanguage(language),language);
      const result=await page.evaluate(()=>runComposerReviewRegressionChecks());
      expect(result.requests).toBe(0);expect(result.checks).toBe(18);
      await testInfo.attach(`composer-review-${width}-${language}`,{body:JSON.stringify(result),contentType:'application/json'});
    }
  }
});

test('CLI network panel keeps waiting, explicit force and saved-state recovery visible', async ({page}, testInfo) => {
  await ready(page);await page.evaluate(()=>BridgeFeatures.load('chat'));
  await page.evaluate(readFileSync(path.join(__dirname,'cli-network.browser.js'),'utf8'));
  for(const width of [390,1280]){
    await page.setViewportSize({width,height:844});
    for(const language of ['ko','en']){
      await page.evaluate(language=>BridgeI18n.setLanguage(language),language);
      const result=await page.evaluate(()=>runCliNetworkPanelChecks());
      expect(result.forceRequests).toBe(1);expect(result.modelRequests).toBe(0);expect(result.checks).toBeGreaterThan(30);
      await testInfo.attach(`cli-network-${width}-${language}`,{body:JSON.stringify(result),contentType:'application/json'});
    }
  }
});

test('CLI release panel separates Agent host and home while retaining operation history', async ({page}, testInfo) => {
  await ready(page);await page.evaluate(()=>BridgeFeatures.load('chat'));
  await page.evaluate(readFileSync(path.join(__dirname,'cli-release.browser.js'),'utf8'));
  for(const width of [320,390,1280]){
    await page.setViewportSize({width,height:844});
    for(const language of ['ko','en']){
      await page.evaluate(language=>BridgeI18n.setLanguage(language),language);
      const result=await page.evaluate(()=>runCliReleaseChecks());
      expect(result.modelRequests).toBe(0);expect(result.passed).toBeGreaterThan(35);
      await testInfo.attach(`cli-release-${width}-${language}`,{body:JSON.stringify(result),contentType:'application/json'});
    }
  }
});

test('image preview has one header row and a bottom save icon', async ({page}, testInfo) => {
  for (const width of [320,390,844,1280]) {
    await page.setViewportSize({width,height:844});
    await ready(page);
    await page.evaluate(()=>BridgeFeatures.load('chat'));
    await page.evaluate(readFileSync(path.join(__dirname,'image-save.browser.js'),'utf8'));
    for (const language of ['ko','en']) {
      await page.evaluate(language=>BridgeI18n.setLanguage(language),language);
      expect((await page.evaluate(()=>runImageSaveChecks())).passed).toBe(47);
    }
  }
  await page.setViewportSize({width:390,height:844});
  await page.evaluate(()=>{
    BridgeI18n.setLanguage('ko');
    BridgeImageViewer.configureComposer({scope:()=> 'fixture',canReuse:()=>true,add:()=>true});
    const button=document.createElement('button');document.body.append(button);
    button.dataset.imagePreview='/api/sessions/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee/uploads/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee/preview';
    button.dataset.imageName='Screenshot_2026-11-01_매우 긴 원본 이미지 파일 이름.png';button.click();
  });
  await testInfo.attach('image-toolbar',{body:await page.screenshot(),contentType:'image/png'});
});

test('shared chat media preserves file actions and waits for playback', async ({page}, testInfo) => {
  await ready(page);await page.evaluate(()=>BridgeFeatures.load('chat'));
  await page.evaluate(readFileSync(path.join(__dirname,'chat-media.browser.js'),'utf8'));
  const result=await page.evaluate(()=>runChatMediaChecks());
  expect(result.passed).toBe(12);
  await testInfo.attach('chat-media',{body:JSON.stringify(result),contentType:'application/json'});
});

test('Markdown, literal code and math rendering', async ({page}, testInfo) => {
  await ready(page);
  await expect(page.locator('#bootstrap-status')).toBeHidden();
  await page.evaluate(async () => {
    await BridgeFeatures.load('chat');
    await BridgeFeatures.load('math');
    await document.fonts.ready;
  });
  for (const [file, count] of [['markdown', 15], ['math', 13]]) {
    const result = await page.evaluate(readFileSync(path.join(__dirname, file + '.browser.js'), 'utf8'));
    expect(result.passed).toBe(count);
    await testInfo.attach(file + '-checks', {body: JSON.stringify(result), contentType: 'application/json'});
  }
});

test('code syntax labels, safe highlighting, exact copy and shared lazy loading', async ({page}, testInfo) => {
  await ready(page);
  const requests=[];page.on('request',request=>{if(request.url().includes('/vendor/prism/'))requests.push(request.url());});
  const before=await page.evaluate(async()=>{
    await BridgeFeatures.load('chat');
    const host=document.createElement('div');host.id='syntax-test';host.style.width='300px';document.body.append(host);
    const plain=document.createElement('div');host.append(plain);renderMarkdown(plain,'```\nabc\n```\n\n```unknown\n<script>literal</script>\n```');
    return [...plain.querySelectorAll('.code-language')].map(node=>node.textContent);
  });
  expect(before).toEqual(['일반 텍스트','일반 텍스트']);expect(requests).toHaveLength(0);
  const result=await page.evaluate(async()=>{
    const host=document.getElementById('syntax-test'),node=document.createElement('div');host.append(node);
    const source='from copy import deepcopy\na = "abc"\nprint(deepcopy(a))\n';
    const start=performance.now();renderMarkdown(node,'```py title=test.py\n'+source+'```\n\n```html\n<img src=x onerror=alert(1)>\n```');
    await BridgeFeatures.load('syntax');await Promise.resolve();
    const firstMs=performance.now()-start,code=node.querySelector('pre code'),header=node.querySelector('.code-header');
    const clipboard=window.BridgeClipboard,copied=[];
    try {window.BridgeClipboard={copy:getSource=>copied.push(getSource())};node.querySelector('.code-copy').click();}
    finally {window.BridgeClipboard=clipboard;}
    const light=getComputedStyle(code.querySelector('.token.keyword')).color;
    document.documentElement.dataset.theme='dark';
    const dark=getComputedStyle(code.querySelector('.token.keyword')).color;
    document.documentElement.dataset.theme='light';
    await BridgeFeatures.load('files');
    const preview=BridgeSourceView.create({name:'same.py',text:source});host.append(preview);
    return {firstMs,source,text:code.textContent,copied,labels:[...node.querySelectorAll('.code-language')].map(n=>n.textContent),
      tokens:code.querySelectorAll('.token').length,hostileElements:node.querySelectorAll('img,script').length,
      ordered:header.firstElementChild.className==='code-language' && header.lastElementChild.classList.contains('code-copy'),
      fits:host.scrollWidth<=301,light,dark,previewText:preview.querySelector('code').textContent,previewTokens:preview.querySelectorAll('.token').length};
  });
  expect(result.labels).toEqual(['Python','HTML']);expect(result.tokens).toBeGreaterThan(0);
  expect(result.text).toBe(result.source);expect(result.copied).toEqual([result.source]);expect(result.hostileElements).toBe(0);
  expect(result.ordered).toBe(true);expect(result.fits).toBe(true);expect(result.light).not.toBe(result.dark);
  expect(result.previewText).toBe(result.source);expect(result.previewTokens).toBeGreaterThan(0);expect(requests).toHaveLength(1);
  await testInfo.attach('syntax-result',{body:JSON.stringify(result),contentType:'application/json'});
  await testInfo.attach('syntax-preview',{body:await page.locator('#syntax-test').screenshot(),contentType:'image/png'});
});

test('code syntax leaves large, incomplete and unavailable code readable without replaying loads',async({page})=>{
  await ready(page);await page.evaluate(()=>BridgeFeatures.load('chat'));
  const requests=[];page.on('request',request=>{if(request.url().includes('/vendor/prism/'))requests.push(request.url());});
  const large=await page.evaluate(()=>{
    const node=document.createElement('div');document.body.append(node);
    const text='print("x")\n'.repeat(6500);renderMarkdown(node,'```python\n'+text+'```');
    return {same:node.querySelector('code').textContent===text,tokens:node.querySelectorAll('.token').length,label:node.querySelector('.code-language').textContent};
  });
  expect(large).toEqual({same:true,tokens:0,label:'Python'});expect(requests).toHaveLength(0);
  await page.route('**/vendor/prism/**',route=>route.abort());
  const failed=await page.evaluate(async()=>{
    const node=document.createElement('div');document.body.append(node);
    renderMarkdown(node,'```js\nconst first = 1;');
    node.replaceChildren();
    renderMarkdown(node,'```js\nconst current = 2;');
    try {await BridgeFeatures.load('syntax');}catch(_){}
    return {text:node.querySelector('code').textContent,label:node.querySelector('.code-language').textContent};
  });
  expect(failed).toEqual({text:'const current = 2;',label:'JavaScript'});expect(requests).toHaveLength(1);
});

test('answering one pending card leaves the other independently answerable', async ({page}) => {
  await ready(page,'session-menu');
  const result = await page.evaluate(async () => {
    await BridgeFeatures.load('chat');
    const originalApi = api, originalId = currentId, originalHost = currentHost;
    const sent = [], cards = ['first', 'second'].map(id => ({id: 'async:questions:' + id,
      method: 'bridge/requestUserInputAsync', supported: true,
      params: {questions: [{id, question: id, options: []}]}}));
    try {
      currentId = 'synthetic-cards';currentHost = 'local';
      api = async (url, body) => {sent.push(body);return {status: 'accepted'};};
      renderApprovals(cards);
      const answer = async (card, value) => {
        card.querySelector('textarea').value = value;
        card.querySelector('form').dispatchEvent(new Event('submit', {cancelable: true}));
        await Promise.resolve();
      };
      await answer($('approvals').children[0], 'Yes');
      const beforeSnapshot = {count: $('approvals').children.length,
        secondEnabled: !$('approvals').children[1].querySelector('button').disabled};
      // The normalized live snapshot retains only the unanswered request.
      renderApprovals([cards[1]]);
      const remaining = $('approvals').firstElementChild;
      const afterSnapshot = {count: $('approvals').children.length,
        id: remaining.dataset.request, enabled: !remaining.querySelector('button').disabled};
      await answer(remaining, 'No');
      return {beforeSnapshot, afterSnapshot, sent};
    } finally {
      api = originalApi;currentId = originalId;currentHost = originalHost;
      cards.forEach(card => submittedRequestIds.delete(card.id));renderApprovals([]);
    }
  });
  expect(result.beforeSnapshot).toEqual({count: 2, secondEnabled: true});
  expect(result.afterSnapshot).toEqual({count: 1, id: 'async:questions:second', enabled: true});
  expect(result.sent).toEqual([
    {requestId: 'async:questions:first', response: {answers: {first: ['Yes']}}},
    {requestId: 'async:questions:second', response: {answers: {second: ['No']}}},
  ]);
});

test('skipping one async question preserves other drafts and never submits them', async ({page}) => {
  await ready(page,'session-menu');
  const result = await page.evaluate(async () => {
    await BridgeFeatures.load('chat');
    const originalApi=api,originalId=currentId,originalHost=currentHost,sent=[];
    const cards=['first','other'].map(id=>({id:'async:skip:'+id,method:'bridge/requestUserInputAsync',supported:true,
      params:{questions:(id==='first'?['one','two']:['three']).map(id=>({id,question:id,options:[]}))}}));
    try{
      currentId='synthetic-skip';currentHost='local';renderApprovals(cards);
      const before=[...$('approvals').querySelectorAll('textarea')];
      ['discard','retain same card','retain other card'].forEach((value,index)=>before[index].value=value);
      api=async(url,body)=>{
        sent.push(body);
        if(body.response.action==='skip')return {status:'skipped',requests:[
          {...cards[0],params:{questions:[cards[0].params.questions[1]]}},cards[1]]};
        return {status:'accepted'};
      };
      $('approvals').querySelector('[data-action="skip-question"]').click();
      await Promise.resolve();await Promise.resolve();
      const remaining=[...$('approvals').querySelectorAll('textarea')];
      const afterSkip={drafts:remaining.map(node=>node.value),sameNodes:remaining[0]===before[1]&&remaining[1]===before[2],count:sent.length};
      $('approvals').firstElementChild.querySelector('form').dispatchEvent(new Event('submit',{cancelable:true}));
      await Promise.resolve();await Promise.resolve();
      return {afterSkip,sent};
    }finally{
      api=originalApi;currentId=originalId;currentHost=originalHost;
      cards.forEach(card=>submittedRequestIds.delete(card.id));renderApprovals([]);
    }
  });
  expect(result.afterSkip).toEqual({drafts:['retain same card','retain other card'],sameNodes:true,count:1});
  expect(result.sent).toEqual([
    {requestId:'async:skip:first',response:{action:'skip',questionId:'one'}},
    {requestId:'async:skip:first',response:{answers:{two:['retain same card']}}},
  ]);
});

test('late skip receipts cannot restore cards removed by newer snapshots', async ({page}) => {
  await ready(page,'session-menu');
  const result = await page.evaluate(async () => {
    await BridgeFeatures.load('chat');
    const originalApi=api,originalId=currentId,originalHost=currentHost,resolve=[];
    const cards=['one','two'].map(id=>({id:'async:race:'+id,method:'bridge/requestUserInputAsync',supported:true,
      params:{questions:[{id,question:id,options:[]}]}}));
    try{
      currentId='synthetic-race';currentHost='local';api=()=>new Promise(done=>resolve.push(done));
      renderApprovals(cards);
      for(const button of $('approvals').querySelectorAll('[data-action="skip-question"]'))button.click();
      // Newer live state has already removed both questions.
      renderApprovals([]);
      resolve[1]({status:'skipped',questionId:'two',requests:[]});
      await Promise.resolve();await Promise.resolve();
      resolve[0]({status:'skipped',questionId:'one',requests:[cards[1]]});
      await Promise.resolve();await Promise.resolve();
      return {count:$('approvals').children.length,calls:resolve.length};
    }finally{api=originalApi;currentId=originalId;currentHost=originalHost;renderApprovals([]);}
  });
  expect(result).toEqual({count:0,calls:2});
});

for (const scenario of ['success', 'css-once', 'js-twice', 'js-fatal', 'runtime',
  'opaque-error', 'external-runtime', 'external-rejection', 'app-cached-failure']) {
  test('startup and login: ' + scenario, async ({page}, testInfo) => {
    await ready(page, scenario);
    const evidence = await page.evaluate(async () => ({
      state: await (await fetch('/__state')).json(), probe: window.__startupTest,
      status: document.getElementById('bootstrap-status').dataset.state,
      diagnostic: document.getElementById('bootstrap-details').textContent,
    }));
    await testInfo.attach('startup-evidence', {body: JSON.stringify(evidence), contentType: 'application/json'});
    expect(evidence.state.writes).toEqual([]);
    await page.addScriptTag({url: '/__checks.js'});
    const result = await page.evaluate(() => runBootstrapBrowserChecks());
    expect(result.passed).toBe(true);
    expect(result.writes).toEqual([]);
    if (scenario === 'success') await expect(page.locator('#login')).toBeVisible();
  });
}

for(const [name,file,invoke] of [
  ['Codex continuous live display stays bounded without losing history', 'timeline', 'runTimelineSlidingWindowChecks'],
  ['shared desktop continuous live display stays bounded without losing history', 'desktop-history', 'runDesktopSlidingWindowChecks'],
]){
  test(name,async({page},testInfo)=>{
    await ready(page);await page.addScriptTag({url:'/timeline.js'});
    await page.route('**/__sliding-checks.js',route=>route.fulfill({contentType:'text/javascript',body:readFileSync(path.join(__dirname,file+'.browser.js'),'utf8')}));
    await page.addScriptTag({url:'/__sliding-checks.js'});
    const result=await page.evaluate(name=>globalThis[name](),invoke);
    expect(result.passed).toBeGreaterThan(0);
    await testInfo.attach('sliding-window-checks',{body:JSON.stringify(result),contentType:'application/json'});
  });
}

for (const [name, file, invoke] of [
  ['shared native rows retain commentary, supplements and chronological order', 'activity-groups', 'runActivityGroupBrowserChecks'],
  ['shared history batches preserve reading and native row order', 'history-batches', 'runHistoryBatchBrowserChecks'],
  ['paperclip host reference and native attachment actions', 'host-file-reference', 'runHostFileReferenceChecks'],
  ['agent manual model and reasoning settings', 'agent-model-settings', 'runAgentModelSettingsChecks'],
  ['chat history, list entry and scroll position', 'desktop-history', 'runDesktopHistoryBrowserChecks'],
  ['shared chat reading state across refreshes', 'chat-reading-state', 'runChatReadingStateChecks'],
  ['tool review status clears on disconnect and returns on a live update', 'chat-reading-state', 'runToolReviewStatusChecks'],
  ['activity groups preserve command previews, detail loading and reading state', 'chat-reading-state', 'runChatActivityGroupChecks'],
  ['closing activity preserves latest chat updates at the bottom', 'chat-reading-state', 'runActivityLiveFollowChecks'],
  ['live refresh keeps the visible message during scrolling, replacement and image growth', 'chat-reading-state', 'runRefreshPositionChecks'],
  ['two process groups and an open command recover across scroll, refresh and reconnect', 'chat-reading-state', 'runProcessDetailReturnChecks'],
  ['three offline activity groups return in place without replacing questions', 'chat-reading-state', 'runArchiveGroupDisplayChecks'],
  ['first offline render preserves selected files when recorded edits come online', 'chat-reading-state', 'runOfflineFileReturnChecks'],
  ['folded file groups wait for reopening and respect refused reads', 'chat-reading-state', 'runFoldedFileReturnChecks'],
  ['a replaced file card requires explicit retry after access refusal', 'chat-reading-state', 'runRefusedFileReturnChecks'],
  ['discarded chat body keeps the last chunk and retries the same offset', 'chat-reading-state', 'runChatBodyRecoveryChecks'],
  ['native turn process folding preserves messages and reading state', 'turn-fold', 'runTurnFoldBrowserChecks'],
  ['account-scoped drafts and late send acknowledgement', 'persistent-drafts', 'runPersistentDraftTests'],
  ['API form labels, layout and upstream model selection', 'api-form', 'runApiFormBrowserChecks'],
  ['shared session menu on desktop and mobile', 'session-menu', 'runSessionMenuBrowserChecks'],
  ['composer quotes retain draft and layout', 'composer-quotes', 'runComposerQuoteLayoutChecks'],
]) {
  test(name, async ({page}, testInfo) => {
    await ready(page, ['agent-model-settings','persistent-drafts'].includes(file)?'session-menu':'success');
    await expect(page.locator('#bootstrap-status')).toBeHidden();
    if(file==='history-batches')await page.route('**/__browser/history-batches.browser.js',route=>route.fulfill({contentType:'text/javascript',body:readFileSync(path.join(__dirname,'history-batches.browser.js'),'utf8')}));
    if(file==='activity-groups'){
      await page.route('**/__browser/activity-groups.browser.js',route=>route.fulfill({contentType:'text/javascript',body:readFileSync(path.join(__dirname,'activity-groups.browser.js'),'utf8')}));
      await page.exposeBinding('__captureActivityGroup',async(source,value)=>{
        const screenshot=await source.page.screenshot({path:testInfo.outputPath('activity-groups-'+value.width+'-'+value.theme+'-'+value.size+'.png')});
        await testInfo.attach('activity-group-rendering',{body:screenshot,contentType:'image/png'});
      });
    }
    await page.addScriptTag({url: `/__browser/${file}.browser.js`});
    const result = await page.evaluate(name => globalThis[name](), invoke);
    expect(Array.isArray(result) ? result.length : result.passed).toBeGreaterThan(0);
    if(invoke==='runChatActivityGroupChecks')await testInfo.attach('activity-groups',{body:await page.screenshot(),contentType:'image/png'});
    if(invoke==='runToolReviewStatusChecks'||invoke==='runGitRepositorySelectionChecks')await testInfo.attach(invoke,{body:await page.screenshot(),contentType:'image/png'});
    await testInfo.attach('checks', {body: JSON.stringify(result), contentType: 'application/json'});
  });
}

for (const provider of ['claude', 'deepseek']) {
  test(provider + ' project dialog and directory isolation', async ({page}) => {
    await ready(page);
    await page.addScriptTag({url: '/__browser/project-creation.browser.js'});
    const result = await page.evaluate(provider => runProjectCreationBrowserChecks({provider, language: 'ko'}), provider);
    expect(result.passed).toBeGreaterThan(0);
  });
}

test('Android app theme synchronizes list and chat without replacing drafts or other appearance settings',async({page})=>{
 await ready(page);
 const result=await page.evaluate(()=>{
  const input=document.getElementById('message'),root=document.documentElement,theme=document.getElementById('appearance-theme');
  input.value='keep this draft';const original=input,changes=[];
  document.addEventListener('bridge-theme-change',event=>changes.push(event.detail.theme));
  const accent=document.getElementById('appearance-accent');accent.value='#6655cc';accent.oninput();
  const native=(choice,dark)=>{window.BridgeNativeTheme={theme:choice,dark};document.dispatchEvent(new Event('bridge-native-theme'));return root.dataset.theme;};
  const states=[native('system',true),native('system',false),native('dark',false),native('light',true)];
  theme.value='dark';theme.onchange();states.push(root.dataset.theme);
  const saved=JSON.parse(localStorage.getItem('bridge-appearance'));
  return {states,changes,draft:input.value,sameInput:original===document.getElementById('message'),accent:saved.accent,choice:saved.theme};
 });
 expect(result).toEqual({states:['dark','light','dark','light','dark'],changes:['dark'],draft:'keep this draft',sameInput:true,accent:'#6655cc',choice:'dark'});
});

for(const provider of ['Codex','Claude','DSH']){
 test(provider+' list menu entry, themes and equal archive confirmation',async({page},testInfo)=>{
  await ready(page,'session-menu');
  await expect(page.locator('#login')).toBeHidden();
  await page.locator('#client-switch').getByRole('button',{name:provider,exact:true}).click();
  const row=page.locator('.session:visible').filter({hasText:provider+' · 페이지 대화형 검증'}).first();
  await expect(row).toBeVisible();
  const listIdentity=await row.getAttribute('data-id');
  const openMenu=async()=>{
   if(page.viewportSize().width<=640){
    await row.dispatchEvent('pointerdown',{pointerType:'touch',button:0,clientX:80,clientY:150});
    await expect(page.locator('dialog.session-menu')).toBeVisible();
    await row.dispatchEvent('pointerup',{pointerType:'touch',button:0});
    await row.dispatchEvent('click');
   }else await row.click({button:'right'});
  };
  for(const theme of ['light','dark']){
   await page.evaluate(theme=>{document.documentElement.dataset.theme=theme;},theme);
   await openMenu();
   const box=page.locator('dialog.session-menu');
   await expect(box).toBeVisible();
   await expect(page.locator('#app')).not.toHaveClass(/chat-open/);
   await expect(row).toHaveAttribute('data-id',listIdentity);
   await expect(box.locator('.sm-name strong')).toHaveText(provider+' · 페이지 대화형 검증');
   await expect(box.getByRole('button',{name:'채팅 알림 설정',exact:true})).toBeVisible();
   await expect(box.getByRole('button',{name:'프로젝트 목록',exact:true})).toHaveCount(1);
   await expect(box.getByRole('button',{name:'섹션',exact:true})).toHaveCount(1);
   await box.evaluate(node=>Promise.all(node.getAnimations().map(a=>a.finished)));
   await page.screenshot({path:testInfo.outputPath(provider+'-'+theme+'-list.png')});
   await box.getByRole('button',{name:'채팅 세부정보',exact:true}).click();
   await page.keyboard.press('Escape');
   await expect(box.locator('.sm-name strong')).toHaveText(provider+' · 페이지 대화형 검증');
   await expect(page.locator('#app')).not.toHaveClass(/chat-open/);
   await page.keyboard.press('Escape');await expect(box).toHaveCount(0);
   await openMenu();
   await box.getByRole('button',{name:'채팅 이름 바꾸기',exact:true}).click();
   await expect(box.getByRole('textbox',{name:'채팅 이름',exact:true})).toHaveValue(provider+' · 페이지 대화형 검증');
   await box.getByRole('textbox',{name:'채팅 이름',exact:true}).fill('이 이름을 저장하지 않고 돌아가기');
   await box.dispatchEvent('cancel',{cancelable:true});
   await expect(box.locator('.sm-name strong')).toHaveText(provider+' · 페이지 대화형 검증');
   for(const [label,remove,input] of [['프로젝트 목록','프로젝트에서 제거','새 프로젝트 이름'],['섹션','섹션에서 삭제','새 섹션 이름']]){
    await box.getByRole('button',{name:label,exact:true}).click();
    const selected=box.getByRole('button',{name:remove+' ✓',exact:true});
    await expect(selected).toBeVisible();
    await expect(selected).toHaveAttribute('aria-pressed','true');
    const local=provider==='Claude'||provider==='DSH'&&label==='섹션';
    await expect(box.getByText('Bridge에만 적용됩니다.',{exact:true})).toHaveCount(local?1:0);
    await expect(box.getByRole('textbox',{name:input,exact:true})).toHaveCount(local?1:0);
    await box.getByRole('button',{name:'채팅 메뉴로 돌아가기',exact:true}).click();
    await expect(box.locator('.sm-name strong')).toHaveText(provider+' · 페이지 대화형 검증');
   }
   await box.getByRole('button',{name:'중지하고 보관처리하세요…',exact:true}).click();
   const confirm=box.getByRole('button',{name:'보관 확인',exact:true}),cancel=box.getByRole('button',{name:'취소',exact:true});
   await expect(cancel).toBeFocused();
   const left=await confirm.boundingBox(),right=await cancel.boundingBox();
   expect(left.x).toBeLessThan(right.x);expect(Math.abs(left.width-right.width)).toBeLessThan(1);expect(left.height).toBe(right.height);
   const styles=await box.locator('.sm-confirm-actions button').evaluateAll(buttons=>buttons.map(b=>{const s=getComputedStyle(b);return [s.backgroundColor,s.color,s.borderRadius,s.fontSize];}));
   expect(styles[0]).toEqual(styles[1]);
   await page.screenshot({path:testInfo.outputPath(provider+'-'+theme+'-list-confirm.png')});
   await cancel.click();
   await expect(box.locator('.sm-name strong')).toHaveText(provider+' · 페이지 대화형 검증');
   await box.getByRole('button',{name:'중지하고 보관처리하세요…',exact:true}).click();
   await box.dispatchEvent('cancel',{cancelable:true});
   await expect(box.locator('.sm-name strong')).toHaveText(provider+' · 페이지 대화형 검증');
   if(page.viewportSize().width<=640){
    const handle=box.locator('.sm-handle');
    await handle.dispatchEvent('pointerdown',{pointerType:'touch',pointerId:8,button:0,clientX:100,clientY:100});
    await handle.dispatchEvent('pointermove',{pointerType:'touch',pointerId:8,clientX:100,clientY:125});
    await handle.dispatchEvent('pointerup',{pointerType:'touch',pointerId:8,clientX:100,clientY:125});
    await expect(box).not.toHaveClass(/sm-returning/);
    await expect(box).toBeVisible();
    await handle.dispatchEvent('pointerdown',{pointerType:'touch',pointerId:8,button:0,clientX:100,clientY:100});
    await handle.dispatchEvent('pointermove',{pointerType:'touch',pointerId:8,clientX:100,clientY:260});
    await handle.dispatchEvent('pointerup',{pointerType:'touch',pointerId:8,clientX:100,clientY:260});
   }else await page.keyboard.press('Escape');
   await expect(box).toHaveCount(0);
  }
  const evidence=await page.evaluate(async()=>await(await fetch('/__state')).json());
  expect(evidence.writes.filter(path=>!path.endsWith('/activity'))).toEqual([]);
  expect(Object.keys(evidence.requests).filter(path=>/\/(detail|activate|resume)$/.test(path))).toEqual([]);
  expect(await page.evaluate(()=>window.__startupTest.errors)).toEqual([]);
 });
}

test('SSH retry lives in accounts and preserves other controls',async({page},testInfo)=>{
  await ready(page);
  await page.evaluate(()=>{
    const value={accounts:[],reminders:{},current:{status:'ready',name:'Local account'},switch:{phase:'idle'},
      sshHosts:[{host:'remote:fixture',label:'Offline SSH',state:'offline',nextRetryAt:Date.now()/1000+60}]};
    window.__sshRetryCalls=[];
    accountsPanel.read=async()=>value;
    accountsPanel.request=async request=>{
      window.__sshRetryCalls.push(request);
      value.sshHosts[0].state='checking';return value;
    };
    accountsPanel.accept(value);document.getElementById('accounts-dialog').showModal();
  });
  const dialog=page.locator('#accounts-dialog');
  const retry=dialog.getByRole('button',{name:'SSH 연결 재시도',exact:true});
  await expect(retry).toBeEnabled();
  await expect(dialog.getByText('Offline SSH',{exact:true})).toBeVisible();
  await expect(dialog.getByText(/다음 자동 재시도:/)).toBeVisible();
  await retry.scrollIntoViewIfNeeded();
  await page.screenshot({path:testInfo.outputPath('ssh-accounts-retry.png')});
  await retry.click();await expect(retry).toBeDisabled();
  expect(await page.evaluate(()=>window.__sshRetryCalls)).toEqual([{action:'retrySsh',host:'remote:fixture'}]);
  await expect(dialog.getByRole('button',{name:'새로고침',exact:true})).toBeEnabled();
});

test('reset outlook is opt-in and fits both themes',async({page},testInfo)=>{
  await ready(page);
  await page.evaluate(()=>{
    const now=Date.now()/1000;
    const value={accounts:[],resetDynamicEnabled:true,reminders:{},globalReset:{state:'ready',updatedAt:now,checkedAt:now,lastResetAt:now-172800,probabilities:{h24:24,h48:48},confidence:'low'}};
    accountsPanel.read=async()=>value;
    accountsPanel.request=async request=>{if(request.action==='reminders')value.reminders={...value.reminders,...request.preferences};return value;};
    accountsPanel.accept(value);
    document.getElementById('accounts-dialog').showModal();
  });
  await expect(page.locator('label:has(#appearance-reset-dynamic)')).toHaveText('Codex 한도 초기화 소식 표시');
  const card=page.locator('.accounts-global-reset');
  for(const theme of ['light','dark']){
    await page.evaluate(theme=>document.documentElement.dataset.theme=theme,theme);
    await expect(card).toBeVisible();
    await expect(card).toContainText('제3자 통계 및 예측');
    await expect(card).toContainText('24%');
    await expect(card).toContainText('48%');
    await expect(card.getByRole('button',{name:'한도 초기화 소식 알림 켜기'})).toHaveAttribute('aria-pressed','false');
    await expect(card.locator('.accounts-global-reminder')).toHaveText('알림 꺼짐');
    await card.getByRole('button',{name:'한도 초기화 소식 알림 켜기'}).click();
    await expect(card.locator('.accounts-global-reminder')).toHaveText('알림 켜짐');
    await expect(card.getByRole('button',{name:'한도 초기화 소식 알림 끄기'})).toHaveAttribute('aria-pressed','true');
    await card.getByRole('button',{name:'한도 초기화 소식 알림 끄기'}).click();
    await expect(card.locator('.accounts-global-reminder')).toHaveText('알림 꺼짐');
    const bounds=await card.boundingBox();
    expect(bounds.x).toBeGreaterThanOrEqual(0);
    expect(bounds.x+bounds.width).toBeLessThanOrEqual(page.viewportSize().width);
    await page.screenshot({path:testInfo.outputPath('reset-outlook-'+theme+'.png')});
  }
  const alignment=await page.evaluate(()=>{
    accountsPanel.tools.open=true;
    return [...accountsPanel.reminders.querySelectorAll('.account-reminder')].map(row=>{
      const measure=()=>{const a=row.querySelector('input').getBoundingClientRect(),b=row.querySelector('span').getBoundingClientRect();return Math.abs(a.y+a.height/2-b.y-b.height/2);};
      const normal=measure();row.style.width='160px';const wrapped=measure();row.style.width='';return {normal,wrapped};
    });
  });
  expect(alignment.length).toBeGreaterThan(0);
  for(const row of alignment){expect(row.normal).toBeLessThanOrEqual(1);expect(row.wrapped).toBeLessThanOrEqual(1);}
  await page.evaluate(()=>accountsPanel.accept({...accountsPanel.value,globalReset:{...accountsPanel.value.globalReset,state:'error',stale:true}}));
  await expect(card).toContainText('데이터 지연');
  await expect(card.locator('.accounts-global-odds')).toHaveCount(0);
  await page.evaluate(()=>accountsPanel.accept({...accountsPanel.value,resetDynamicEnabled:false,globalReset:null}));
  await expect(card).toBeHidden();
});

for(const surface of ['code','cowork','deepseek']){
 test(surface+' model settings on actual chat surface',async({page},testInfo)=>{
  await ready(page,'session-menu');await expect(page.locator('#login')).toBeHidden();
  await page.addScriptTag({url:'/__browser/agent-model-settings.browser.js'});
  await page.evaluate(surface=>runAgentModelSettingsChecks({provider:surface==='deepseek'?'deepseek':'claude',surface,leaveOpen:true}),surface);
  await expect(page.locator('.ds-model-dialog[open]')).toBeVisible();await expect(page.locator('#app')).toHaveClass(/chat-open/);
  for(const theme of ['light','dark']){await page.evaluate(theme=>document.documentElement.dataset.theme=theme,theme);await page.screenshot({path:testInfo.outputPath(surface+'-'+theme+'-model-settings.png')});}
 });
}

test('new chat folder error follows the language while the dialog is open',async({page})=>{
  await ready(page);
  await page.evaluate(async()=>{
    $('new-chat-type').replaceChildren(new Option('Codex App','desktop'));
    $('new-chat-project').replaceChildren(new Option('Project','test-key'));
    $('new-chat-dialog').showModal();
    const previous=api;
    try{
      api=async url=>{
        if(url==='/api/projects/trust')throw Error('项目目录已变化，请重新选择目录');
        throw Error('Unexpected request: '+url);
      };
      await $('new-chat-form').onsubmit({preventDefault(){}});
    }finally{api=previous;}
  });
  const message=page.locator('#new-chat-error span');
  for(const [language,expected] of [
    ['ko',['프로젝트 폴더가 변경되었습니다. 폴더를 다시 선택해 주세요.','채팅이 만들어졌는지 확실하지 않으면 다시 시도하기 전에 채팅 목록을 새로고침해 주세요.']],
    ['en',['The project folder has changed. Select it again.','If you’re unsure whether the chat was created, refresh the chat list before trying again.']],
    ['zh',['项目目录已变化，请重新选择目录','如果不确定聊天是否已创建，请先刷新聊天列表，再决定是否重试。']],
  ]){
    await page.evaluate(lang=>{
      const select=$('phone-language');select.value=lang;select.dispatchEvent(new Event('change'));
    },language);
    await expect(message).toHaveText(expected);
  }
});

test('Codex project trust cancellation prevents creation and confirmation stays scoped',async({page})=>{
 await ready(page);
 const result=await page.evaluate(async()=>{
  const oldApi=api,calls=[],dialog=$('new-chat-dialog'),form=$('new-chat-form');
  let confirmed=false;
  api=async(url,body)=>{calls.push({url,body});if(url==='/api/projects/trust'){
   if(body.confirmed){confirmed=true;return {trusted:true};}
   return {required:true,path:'/synthetic/project',environment:'SSH fixture · Codex App',confirmation:'bound-to-selection'};
  }if(url.startsWith('/api/sessions'))throw Error('synthetic creation boundary');throw Error('unexpected request '+url);};
  try{
   $('new-chat-type').replaceChildren(new Option('Codex App','desktop'));$('new-chat-project').replaceChildren(new Option('Project','synthetic-key'));$('new-chat-title').value='Synthetic';dialog.showModal();
   const tick=()=>new Promise(r=>setTimeout(r,0));
   let pending=form.onsubmit({preventDefault(){}});await tick();
   let trust=[...document.querySelectorAll('dialog[open]')].find(d=>d!==dialog);
   if(!trust?.textContent.includes('/synthetic/project')||!trust.textContent.includes('SSH fixture'))throw Error('Missing exact consent target');
   [...trust.querySelectorAll('button')].find(b=>b.textContent==='취소').click();await pending;
   const cancelled=calls.length===1&&!confirmed&&$('new-chat-title').value==='Synthetic';
   calls.length=0;pending=form.onsubmit({preventDefault(){}});await tick();trust=[...document.querySelectorAll('dialog[open]')].find(d=>d!==dialog);
   [...trust.querySelectorAll('button')].find(b=>b.textContent==='신뢰 확인').click();await pending;
   return {cancelled,calls,confirmed};
  }finally{api=oldApi;dialog.close();sessionStorage.removeItem('new-chat-attempt');}
 });
 expect(result.cancelled).toBe(true);expect(result.confirmed).toBe(true);
 expect(result.calls.map(c=>c.url)).toEqual(['/api/projects/trust','/api/projects/trust','/api/sessions']);
 expect(result.calls[1].body).toEqual({key:'synthetic-key',confirmed:true,confirmation:'bound-to-selection'});
});

test('message management keeps native Codex items visible and read only as the queue changes', async ({page}) => {
  await ready(page);await page.evaluate(()=>BridgeFeatures.load('chat'));
  await page.evaluate(async()=>{
    BridgeI18n.setLanguage('en');
    draftGateway='native-queue-fixture';currentId=crypto.randomUUID();currentHost='local';codexDraftScope=null;
    bindCodexDraft({draftAccountIdentity:'fixture-account'});
    window.__nativeQueueFixture={rows:[],writes:0,reads:0};
    const old=api;
    api=async (url,body,...rest)=>{
      if(!String(url).includes('/message-management'))return old(url,body,...rest);
      const fixture=window.__nativeQueueFixture;
      if(body){fixture.writes++;throw Error('Unexpected native write');}
      fixture.reads++;
      return {draftAccountIdentity:'fixture-account',version:'gateway-version',receipts:[],unknown:[],
        queue:[{id:'gateway-item',text:'Bridge draft',status:'queued'}],nativeQueue:fixture.rows};
    };
    messageManagement.request=(...args)=>api(...args);
    await openMessageManagement();
  });
  const dialog=page.locator('dialog.message-management[open]');
  await expect(dialog.getByText('Bridge draft')).toBeVisible();
  await page.evaluate(()=>{__nativeQueueFixture.rows=[{id:'desktop-item',text:'Queued on my computer',attachments:['report.png']}];});
  const native=dialog.locator('section').filter({has:page.getByRole('heading',{name:'Queued in Codex'})});
  await expect(native.getByText('Queued on my computer')).toBeVisible({timeout:7000});
  await expect(native.getByText('report.png')).toBeVisible();
  await expect(native.getByRole('button')).toHaveCount(0);
  await expect(dialog.getByRole('button',{name:'Edit',exact:true})).toHaveCount(1);
  await page.evaluate(()=>{__nativeQueueFixture.rows=[];});
  await expect(native).toHaveCount(0,{timeout:7000});
  await dialog.getByRole('button',{name:'Close',exact:true}).click();
  await expect(dialog).toHaveCount(0);
  await expect.poll(()=>page.evaluate(()=>messageManagement.panel.nativeTimer)).toBe(null);
  expect(await page.evaluate(()=>({writes:__nativeQueueFixture.writes,timer:messageManagement.panel.nativeTimer}))).toEqual({writes:0,timer:null});
});

test('Codex chat header uses the same host title when history is still unnamed', async ({page}) => {
  await ready(page);await page.evaluate(()=>BridgeFeatures.load('chat'));
  const titles=await page.evaluate(async()=>{
    const old=api,id=crypto.randomUUID(),opening=[];
    let persisted='自动生成的标题', titleIsDefault;
    const detail=title=>({id,title,host:'local',requests:[],submissions:[],connected:false,
      loadingHistory:false,historyComplete:true,status:'idle'});
    api=async (url,body,signal)=>{
      const path=new URL(url,location.origin);
      if(path.pathname==='/api/sessions')return {sessions:[{id,title:persisted,titleIsDefault,host:'local',cwd:'/fixture',recency:1,projectKey:'local|unassigned',projectName:'其他'}],remoteHosts:[],availableSources:['desktop']};
      if(path.pathname.endsWith('/timeline'))return new Promise(resolve=>opening.push(()=>resolve({epoch:id,sequence:1,rows:[],meta:detail('未命名聊天'),files:[]})));
      if(path.pathname.endsWith('/changes'))return new Promise((resolve,reject)=>signal.addEventListener('abort',()=>reject(new DOMException('aborted','AbortError')),{once:true}));
      if(path.pathname.endsWith('/notifications'))return {available:false};
      return {};
    };
    try{
      $('login').hidden=true;$('app').hidden=false;
      await loadList(true);
      listRows.unshift({...listRows[0],host:'remote:other',title:'错误主机上的同 ID'});
      const open=openChat(id,'local');
      for(let i=0;!opening.length&&i<100;i++)await new Promise(resolve=>setTimeout(resolve,10));
      const initial=$('chat-title').textContent;
      opening[0]();await open;
      const afterHistory=$('chat-title').textContent;
      persisted='列表收到更新后的名称';await loadList(true);
      const afterList=$('chat-title').textContent;
      renderState(detail('未命名聊天'));
      const afterStale=$('chat-title').textContent;
      renderState(detail('比列表更新的原生名称'));
      const afterNative=$('chat-title').textContent;
      BridgeI18n.setLanguage('ko');
      persisted='未命名聊天';await loadList(true);renderState(detail('未命名聊天'));
      const unnamed=[$('sessions').querySelector('.session strong').textContent,$('chat-title').textContent];
      titleIsDefault=false;await loadList(true);renderState({...detail(persisted),titleIsDefault});
      const saved=[$('sessions').querySelector('.session strong').textContent,$('chat-title').textContent];
      return {initial,afterHistory,afterList,afterStale,afterNative,unnamed,saved};
    }finally{chatTimeline?.dispose();chatTimeline=null;api=old;}
  });
  expect(titles).toEqual({initial:'自动生成的标题',afterHistory:'自动生成的标题',
    afterList:'列表收到更新后的名称',afterStale:'列表收到更新后的名称',afterNative:'比列表更新的原生名称',unnamed:['제목 없는 채팅','제목 없는 채팅'],
    saved:['未命名聊天','未命名聊天']});
});

test('lost send response reconciles once and preserves newer composer edits', async ({page}) => {
  await ready(page,'session-menu');
  await page.waitForFunction(()=>!listLoading&&listReadFinished);
  const results = await page.evaluate(async () => {
    await BridgeFeatures.load('chat');
    const originalFetch = window.fetch, originalStart=ChatTimeline.prototype.start, results = [];
    try {
      ChatTimeline.prototype.start=async function(){};
      draftGateway = 'receipt-fixture-' + crypto.randomUUID();currentHost = 'local';
      for (const edit of [false, true]) {
        const id=crypto.randomUUID();
        listRows=[{id,host:'local',cwd:'/synthetic/project',access:{source:'desktop',canReconnect:false}}];
        await openChat(id);
        if(currentId!==id||!chatTimeline?.active())throw Error('Receipt fixture did not open the requested timeline');
        state = {status:'idle',draftAccountIdentity:'receipt-account',access:{source:'desktop',canSend:true}};
        bindCodexDraft(state);
        let writes = 0, reads = 0, submitted;
        window.fetch = async (url, options) => {
          if (String(url).includes('/api/sessions/' + currentId + '/send?')) {
            writes++;submitted = JSON.parse(options.body);
            if (edit) {$('message').value = 'newer draft';$('message').dispatchEvent(new Event('input',{bubbles:true}));}
            throw new TypeError('Failed to fetch');
          }
          if (String(url).includes('/api/sessions/' + currentId + '/message-management?')) {
            reads++;return {ok:true,status:200,json:async()=>({draftAccountIdentity:'receipt-account',receipts:[{id:submitted.id,status:'accepted'}],queue:[],unknown:[]})};
          }
          return originalFetch.call(window,url,options);
        };
        $('message').value = 'submitted once';$('message').dispatchEvent(new Event('input',{bubbles:true}));
        await $('composer').onsubmit({preventDefault(){}});
        results.push({edit,writes,reads,text:$('message').value,draft:composerDrafts.load(codexDraftScope)?.text||'',pending:composerDrafts.pendingSend(codexDraftScope),error:$('send-error').textContent});
      }
      return results;
    } finally {window.fetch = originalFetch;ChatTimeline.prototype.start=originalStart;}
  });
  for (const row of results) {
    expect(row.writes).toBe(1);expect(row.reads).toBe(1);expect(row.pending).toBeNull();
    expect(row.text).toBe(row.edit?'newer draft':'');expect(row.draft).toBe(row.edit?'newer draft':'');
    expect(row.error).toBe('');
  }
});

test('independent Codex list and project picker stay in the selected configuration',async({page})=>{
 await ready(page);await page.evaluate(()=>BridgeFeatures.load('chat'));
 const result=await page.evaluate(async()=>{
  const originalApi=api,entry='codex:'+'a'.repeat(32),calls=[];
  try{
   api=async url=>{calls.push(url);if(url.startsWith('/api/projects'))return {projects:[{key:'cli|'+entry+'|fixture',name:'IDE project',cwd:'/fixture/project',host:entry,type:'cli'}],environments:[{key:'cli|'+entry,type:'cli',host:entry,name:'IDE fixture'}]};return {sessions:[],availableSources:['ide'],remoteHosts:['default-must-not-be-read'],complete:true};};
   currentHost=entry;selectedCodexEntry=entry;listRows=[];listHostIds=[];listFilterKey='';listSource='all';
   await loadList(true);const reads=[...calls];calls.length=0;
   await $('new-chat').onclick();
   return {reads,projects:[...calls],entry:newChatEntry,mode:$('new-chat-type').value,locked:$('new-chat-type').disabled,project:$('new-chat-project').value,host:newChatEnvironment().host};
  }finally{$('new-chat-dialog').close();api=originalApi;selectedCodexEntry=null;currentHost='local';}
 });
 expect(result.reads).toHaveLength(1);expect(new URL(result.reads[0],'http://fixture').searchParams.get('host')).toBe('codex:'+'a'.repeat(32));
 expect(result.projects).toEqual(['/api/projects?entry='+encodeURIComponent(result.entry)]);
 expect(result.mode).toBe('cli');expect(result.locked).toBe(true);expect(result.host).toBe(result.entry);expect(result.project).toContain(result.entry);
});

test('restored independent Codex selection creates in its own configuration',async({page})=>{
 const entry='codex:'+'a'.repeat(32),reads=[];
 await page.addInitScript(value=>localStorage.setItem('bridge-client',value),entry);
 await page.route('**/api/clients',route=>route.fulfill({json:{clients:[{id:'codex',name:'Codex',enabled:true},{id:entry,name:'일하다 Codex',kind:'codex-local',enabled:true,capabilities:{create:true,accounts:true}}]}}));
 await page.route('**/api/projects*',route=>{reads.push(new URL(route.request().url()).searchParams.get('entry'));return route.fulfill({json:{projects:[{key:'cli|'+entry+'|fixture',name:'독립 프로젝트',cwd:'/fixture',host:entry,type:'cli'}],environments:[{key:'cli|'+entry,type:'cli',host:entry,name:'일하다 Codex'}]}});});
 await ready(page,'session-menu');await expect(page.locator('.client-picker')).toContainText('일하다 Codex');
 await page.locator('#new-chat').click();await expect(page.locator('#new-chat-submit')).toBeEnabled();
 expect(reads).toEqual([entry]);await expect(page.locator('#new-chat-type')).toHaveValue('cli');await expect(page.locator('#new-chat-type')).toBeDisabled();
 expect(await page.evaluate(()=>newChatEnvironment().host)).toBe(entry);
});

test('independent Codex clients have separate navigation and account scopes',async({page},info)=>{
 await ready(page);await page.evaluate(()=>BridgeFeatures.load('chat'));
 const result=await page.evaluate(async()=>{
  const entry='codex:'+'a'.repeat(32),original=api,calls=[];
  try{
   api=async(url,body)=>{calls.push({url,write:!!body});if(url.startsWith('/api/accounts'))return {scope:'profile',scopeLabel:'일하다 Codex',current:{kind:'api',name:'독립적인 API'},accounts:[],switch:{phase:'idle'},management:{external:false},reminders:{},canSwitch:true,canManageDesktop:false};return {sessions:[],complete:true};};
   clientNavigation.applyClients({clients:[{id:'codex',name:'Codex',enabled:true,entries:[{id:'desktop',name:'Codex',enabled:true}]},{id:entry,name:'일하다 Codex',kind:'codex-local',enabled:true,capabilities:{create:true,accounts:true}}]});
   await clientNavigation.choose(entry);await openCurrentAccounts();await accountsPanel.refresh();
   return {selected:clientNavigation.activeClient(),buttons:[...document.querySelectorAll('.client-switch button')].map(b=>({text:b.textContent,selected:b.classList.contains('selected')})),entry:codexAccountEntry,selectorHidden:!accountEntryControls||accountEntryControls.hidden,calls,refreshHidden:accountsPanel.refreshButton.hidden,updateHidden:accountsPanel.updates.hidden};
  }finally{api=original;}
 });
 expect(result.buttons).toEqual([{text:'Codex',selected:false},{text:'일하다 Codex',selected:true}]);
 expect(result.selected).toBe(result.entry);expect(result.selectorHidden).toBe(true);expect(result.refreshHidden).toBe(false);expect(result.updateHidden).toBe(true);
 expect(result.calls.filter(x=>x.url.startsWith('/api/accounts')).every(x=>x.url.includes(encodeURIComponent(result.entry)))).toBe(true);
 await info.attach('independent-codex-accounts',{body:await page.screenshot(),contentType:'image/png'});
});

test('shared client shell preserves navigation scroll and switches exact instances from its heading',async({page},info)=>{
 const entry='codex:'+'a'.repeat(32),other='codex:'+'b'.repeat(32),reads=[];
 const clients=[{id:'codex',name:'Codex'}, {id:'claude',name:'Claude'}, {id:'deepseek',name:'DSH'}, {id:'zcode',name:'ZCode'}, {id:entry,name:'일하다 Codex'}, {id:other,name:'개인의 Codex'}].map(row=>({...row,enabled:true,configured:true,connected:true,capabilities:{accounts:true,create:true}}));
 await page.route('**/api/clients',route=>route.fulfill({json:{clients}}));
 await page.route('**/api/sessions?*',route=>{reads.push(new URL(route.request().url()).searchParams.get('host'));return route.fulfill({json:{sessions:[],remoteHosts:[],availableSources:[],complete:true}});});
 await ready(page,'session-menu');
 await expect(page.locator('.client-switch button')).toHaveCount(6);
 await expect(page.locator('.client-picker')).not.toContainText('채팅');
 const aligned=await page.locator('.client-picker').evaluate(node=>{const icon=node.querySelector('.client-icon').getBoundingClientRect(),name=node.querySelector('.client-badge-name').getBoundingClientRect();return Math.abs(icon.top+icon.height/2-name.top-name.height/2)<1;});expect(aligned).toBe(true);
 await info.attach('client-header',{body:await page.locator('.list-heading').screenshot(),contentType:'image/png'});
 await page.locator('.client-switch').hover();await page.mouse.wheel(140,0);
 await page.evaluate(()=>{window.__firstSwitch=document.querySelector('.client-switch button');});
 await expect.poll(()=>page.locator('.client-switch').evaluate(node=>Math.round(node.scrollLeft))).toBe(140);
 await page.locator('.client-picker').click();await expect(page.locator('.client-picker-options button')).toHaveCount(6);
 await page.locator('.client-picker-options [data-client-id="'+entry+'"]').click();
 await expect.poll(()=>page.evaluate(()=>clientNavigation.activeClient())).toBe(entry);
 await expect.poll(()=>page.evaluate(()=>selectedCodexEntry)).toBe(entry);
 await expect.poll(()=>reads.at(-1)).toBe(entry);
 await page.evaluate(()=>clientNavigation.applyClients({clients:clientNavigation.clients.map(row=>({...row}))}));
 await expect.poll(()=>page.locator('.client-switch').evaluate(node=>Math.round(node.scrollLeft))).toBe(140);
 expect(await page.evaluate(()=>window.__firstSwitch===document.querySelector('.client-switch button'))).toBe(true);
 await expect(page.locator('.client-switch-arrow.previous')).toBeVisible();
 const moreToRight=await page.locator('.client-switch').evaluate(node=>node.scrollLeft+node.clientWidth<node.scrollWidth-1);
 await expect(page.locator('.client-switch-arrow.next')).toBeVisible({visible:moreToRight});
 // Moving the same shell between provider lists must retain the user's position.
 await page.locator('.client-picker').click();await page.locator('.client-picker-options [data-client-id="claude"]').click();
 await expect.poll(()=>page.evaluate(()=>clientNavigation.activeClient())).toBe('claude');
 await expect.poll(()=>page.locator('.client-switch').evaluate(node=>Math.round(node.scrollLeft))).toBe(140);
 await page.locator('.client-picker').click();await page.locator('.client-picker-options [data-client-id="'+other+'"]').click();
 await expect.poll(()=>page.evaluate(()=>selectedCodexEntry)).toBe(other);
 await expect.poll(()=>page.locator('.client-switch').evaluate(node=>Math.round(node.scrollLeft))).toBe(140);
 await page.evaluate(()=>{clientNavigation.preference('switch:zcode',false);clientNavigation.paint();});
 await page.locator('.client-picker').click();await expect(page.locator('.client-picker-options [data-client-id="zcode"]')).toBeVisible();
 expect(await page.locator('.client-picker-options button').evaluateAll(nodes=>nodes.map(n=>n.dataset.clientId))).toEqual(clients.map(row=>row.id));
 await info.attach('client-picker',{body:await page.screenshot(),contentType:'image/png'});
 await page.locator('.client-picker-options [data-client-id="codex"]').click();await expect.poll(()=>page.evaluate(()=>selectedCodexEntry)).toBeNull();
 // A hidden chat/list transition should not overwrite the cached position with zero.
 const saved=await page.locator('.client-switch').evaluate(node=>node.scrollLeft);
 await page.evaluate(()=>{document.getElementById('sidebar').style.display='none';clientNavigation.paint();});
 await page.evaluate(()=>new Promise(requestAnimationFrame));
 await page.evaluate(()=>{document.getElementById('sidebar').style.display='';clientNavigation.paint();});
 await expect.poll(()=>page.locator('.client-switch').evaluate(node=>node.scrollLeft)).toBe(saved);
 expect(await page.evaluate(()=>__startupTest.errors)).toEqual([]);
});

test('every desktop client uses the shared next-level management shell',async({page},info)=>{
 const root=path.resolve(__dirname,'../..');
 const clients=[{id:'codex',name:'Codex'},{id:'claude',name:'Claude'},{id:'deepseek',name:'DSH'},{id:'zcode',name:'ZCode',configurationNotice:'기존 App 계정',capabilities:{accounts:true}}, {id:'codex:'+'a'.repeat(32),name:'일하다 Codex',kind:'codex-local'}, {id:'wsl:'+'b'.repeat(32),name:'Ubuntu Codex',kind:'wsl-cli'}].map(c=>({...c,enabled:true,configured:true,installed:true,connected:true}));
 const bootstrap=`window.testCalls=[];window.bridgeDesktop={};window.loadWslAccounts=async()=>{};
 window.testPanel=new DesktopConnectionsPanel({root:document.getElementById('desktop-connections'),feedback:message=>{throw Error(message)},api:{desktopSessions:async body=>{testCalls.push(body);return {accounts:[],activeIds:[],capabilities:{quota:false}}},cliAccess:async body=>{testCalls.push(body);return {provider:body.provider,entry:body.entry,available:true,accounts:[],capabilities:{}}}}});
 testPanel.clients=${JSON.stringify(clients)};testPanel.renderClients();document.querySelectorAll('[data-panel]').forEach(node=>node.hidden=!['accounts','account','desktop-sessions','harness'].includes(node.dataset.panel));GatewayLayout.tab('accounts');`;
 await page.route('**/desktop/**',async route=>{const filename=new URL(route.request().url()).pathname;
  if(filename==='/desktop/shell/renderer.js')return route.fulfill({contentType:'text/javascript',body:bootstrap});
  const file=path.resolve(root,'.'+filename);if(!file.startsWith(root+path.sep))return route.abort();
  try{let body=readFileSync(file);if(filename==='/desktop/index.html')body=Buffer.from(body.toString().replace('<script src="shell/layout.js">','<script src="../web/features/accounts/wsl-accounts.js"></script><script src="shell/layout.js">'));
  return route.fulfill({body,contentType:filename.endsWith('.html')?'text/html':filename.endsWith('.js')?'text/javascript':filename.endsWith('.css')?'text/css':'image/png'});}catch{return route.abort();}});
 await page.route('**/web/**',route=>{const filename=new URL(route.request().url()).pathname;try{return route.fulfill({body:readFileSync(path.resolve(root,'.'+filename)),contentType:filename.endsWith('.js')?'text/javascript':filename.endsWith('.css')?'text/css':'image/png'});}catch{return route.abort();}});
 const errors=[];page.on('pageerror',error=>errors.push(error.message));
 await page.setViewportSize({width:1200,height:950});await page.goto('/desktop/index.html');
 for(const client of clients){
  await page.locator('[data-client-id="'+client.id+'"] button').filter({hasText:/^관리$/}).click();
  await expect(page.locator('#clients-page')).toBeHidden();await expect(page.locator('.client-config-back')).toBeInViewport();
  const section=client.kind==='codex-local'?'codex':client.id;
  await expect(page.locator('[data-client-config="'+section+'"]:visible').first()).toBeVisible();
  expect((await page.locator('.client-config-back').boundingBox()).y).toBeLessThan((await page.locator('[data-client-config="'+section+'"]:visible').first().boundingBox()).y);await expect(page.locator('dialog[open]')).toHaveCount(0);
  if(client.id==='zcode')await info.attach('zcode-management-page',{body:await page.screenshot(),contentType:'image/png'});
  await page.locator('.client-config-back').click();await expect(page.locator('#clients-page')).toBeVisible();
 }
 expect(await page.evaluate(()=>testCalls.some(call=>call.provider==='zcode'&&call.action==='accounts'))).toBe(true);
 expect(await page.evaluate(()=>testCalls.some(call=>call.entry==='wsl:'+'b'.repeat(32)&&call.action==='wslAccounts'))).toBe(true);
 expect(errors).toEqual([]);
});

test('shared native API editors keep production form layout and synthetic model discovery',async({page},testInfo)=>{
  await ready(page);
  for(const provider of ['codex','claude','deepseek','zcode']){
    const result=await page.evaluate(async provider=>{
      const node=(tag,text)=>{const n=document.createElement(tag);if(text)n.textContent=text;return n;};
      const dialog=node('dialog');dialog.className='picker';dialog.id='native-api-layout';
      const heading=node('div');heading.className='picker-head';const title=node('h2',provider+' API');title.className='dialog-content-start';title.tabIndex=-1;heading.append(title);
      const root=node('div');dialog.append(heading,root);document.body.append(dialog);dialog.showModal();title.focus();
      const state=provider==='codex'?{codex:{accounts:[]}}:{accounts:[],activeIds:[],canSwitch:true,capabilities:{quota:false,addApi:true,...provider==='zcode'?{apiFormats:[{value:'openai-responses',label:'OpenAI Responses'}]}:{}}};
      const calls=[];const request=async value=>{calls.push({...value,apiKey:'[synthetic]'});return ['modelsDraft','models-draft'].includes(value.action)?{models:['fixture-model','fixture-alternate']}:state;};
      const panel=provider==='codex'?new CliAccessPanel({root,provider,formOnly:true,read:async()=>state,request}):new DesktopClientAccountsPanel({root,provider,desktop:true,read:async()=>state,request,visible:()=>false});
      if(provider==='codex')await panel.refresh();else{panel.accept(state);panel.addApiButton.click();}
      const editor=provider==='codex'?panel:panel.apiEditor;
      editor.name.input.value='독립적인 테스트 API';editor.baseUrl.input.value='https://synthetic.invalid/v1';editor.key.input.value='synthetic-key';
      editor.fetchModels.click();const end=performance.now()+1500;while(editor.draftLoading){if(performance.now()>end)throw Error('Synthetic discovery timed out');await new Promise(resolve=>setTimeout(resolve,10));}
      await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
      const controls=[...editor.form.querySelectorAll('input,select,textarea,button')].filter(n=>n.getClientRects().length),box=dialog.getBoundingClientRect();
      const result={provider,models:[...editor.modelSelect.options].map(n=>n.value).filter(Boolean),modelValue:editor.model.input.value,selectorVisible:!editor.modelSelect.hidden,
        labels:controls.filter(n=>['INPUT','TEXTAREA','SELECT'].includes(n.tagName)).every(n=>n.labels?.length||n.getAttribute('aria-label')),
        noOverflow:dialog.scrollWidth<=dialog.clientWidth+1&&controls.every(n=>{const r=n.getBoundingClientRect();return r.width>20&&r.left>=box.left-1&&r.right<=box.right+1;}),
        urlVisible:editor.baseUrl.input.getClientRects().length>0,protocolVisible:!!panel.editApiFormat?.getClientRects().length,
        actions:calls.map(x=>x.action),font:getComputedStyle(editor.name.input).fontSize};
      globalThis.__nativeApiLayout={dialog,panel};return result;
    },provider);
    expect(result.selectorVisible).toBe(true);expect(result.models).toEqual(['fixture-model','fixture-alternate']);expect(result.labels).toBe(true);expect(result.noOverflow).toBe(true);
    expect(result.urlVisible).toBe(provider!=='deepseek');expect(result.protocolVisible).toBe(provider==='zcode');expect(result.actions).toEqual([provider==='codex'?'modelsDraft':'models-draft']);
    if(provider!=='deepseek')expect(result.modelValue).toBe('fixture-model');
    await testInfo.attach(provider+'-api-layout',{body:await page.locator('#native-api-layout').screenshot(),contentType:'image/png'});
    await testInfo.attach(provider+'-api-checks',{body:JSON.stringify(result),contentType:'application/json'});
    await page.evaluate(()=>{__nativeApiLayout.panel.dispose();__nativeApiLayout.dialog.remove();delete globalThis.__nativeApiLayout;});
  }
});

test('native saved and connected composer keeps production control geometry and drafts',async({page},testInfo)=>{
  await ready(page);await page.evaluate(()=>BridgeFeatures.load('chat'));
  const before=await page.evaluate(async()=>{
    document.getElementById('login').hidden=true;
    const root=document.createElement('div');root.className='app';root.id='composer-layout-test';root.style.cssText='position:fixed;inset:0;background:var(--page);z-index:10';document.body.append(root);
    const select=document.createElement('select');for(const id of ['codex','zcode'])select.add(new Option(id,id));
    const session={id:'sess_fixture',title:'ZCode 연결 상태 레이아웃 승인',cwd:'/fixture',model:'account:zai-start-plan/GLM-5.3-Flash$low',modelDisplayName:'GLM-5.3-Flash',effort:'low',composerCapabilities:{models:true,skills:true,permissions:true,attachments:true,plan:true,goal:true}};
    const history={session:{...session,status:'unknown',readOnly:true,connectionState:'detached'},readOnly:true,capabilities:{send:false,resume:true,plan:false,goal:false},messages:Array.from({length:20},(_,i)=>({id:'reply-'+i,role:'assistant',text:'레이아웃 확인 전용 기록 메시지 '+i+'。계속해서 위치를 읽고 첨부파일을 업로드하세요。'}))};
    const live={session:{...session,status:'idle',runtimeKnown:true,connectionState:'ready',permissionMode:'build',permissionLabel:'변경 전 확인'},capabilities:{send:true,models:true,skills:true,permissions:true,attachments:true,uploadFiles:true,plan:true,goal:true},messages:history.messages};
    const view=new DesktopSessionsView({root,select,notify(){},onSelect(){},csrf:()=>'',onUnauthorized(){},request:async(url,body)=>{if(body)throw Error('Unexpected write');return url.includes('/detail')?history:url.includes('/workspace')?{entries:[],project:'/fixture'}:{sessions:[session]};}});
    view.setClientStates([{id:'zcode',enabled:true,connected:true,historyAvailable:true}]);await view.choose('zcode');await view.open(session.id);clearTimeout(view.timer);
    view.input.value='이 초안을 보내지 않은 상태로 유지';view.attachments.rows.push({id:'fixture-upload',name:'notes.txt',size:20,status:'ready'});view.attachments.render();view.messages.scrollTop=120;view.rememberReading();
    await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
    const items=[view.modelButton,view.skillsButton,view.permissionsButton,view.contextButton,view.toolbar.moreButton,view.attachButton,view.send];
    const measure=()=>items.map(node=>{const b=node.getBoundingClientRect();return {left:b.left,top:b.top,width:b.width,height:b.height,hidden:node.hidden,stored:node===view.skillsButton&&view.toolbar.layout.more.includes('skills')&&view.toolbar.sources.contains(node)};});
    globalThis.__composerLayout={root,view,live,measure,first:view.messageList.firstElementChild,scroll:view.messages.scrollTop};
    return {rects:measure(),disabled:[view.modelButton,view.skillsButton,view.permissionsButton,view.workMode,view.send].every(n=>n.disabled),text:view.modelName.textContent,modelLabelWidth:view.modelName.clientWidth,scroll:view.messages.scrollTop};
  });
  expect(before.disabled).toBe(true);expect(before.text).toBe('GLM-5.3-Flash');expect(before.modelLabelWidth).toBeGreaterThanOrEqual(50);expect(before.rects.every(r=>!r.hidden&&(r.stored||r.width>10))).toBe(true);
  await testInfo.attach('composer-before',{body:await page.locator('#composer-layout-test .ds-composer').screenshot(),contentType:'image/png'});
  const after=await page.evaluate(async()=>{const f=__composerLayout;f.view.applyDetail(f.live);await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));return {rects:f.measure(),draft:f.view.input.value,attachments:f.view.attachments.rows.map(row=>row.id),sameMessage:f.view.messageList.firstElementChild===f.first,scroll:f.view.messages.scrollTop,canSend:!f.view.send.disabled,formFits:f.view.form.scrollWidth<=f.view.form.clientWidth+1};});
  expect(after.canSend).toBe(true);expect(after.draft).toBe('이 초안을 보내지 않은 상태로 유지');expect(after.attachments).toEqual(['fixture-upload']);expect(after.sameMessage).toBe(true);expect(Math.abs(after.scroll-before.scroll)).toBeLessThanOrEqual(1);
  for(let i=0;i<after.rects.length;i++)for(const key of ['left','top','width','height'])expect(Math.abs(after.rects[i][key]-before.rects[i][key]),'control '+i+' '+key).toBeLessThanOrEqual(1);
  const width=testInfo.project.use.viewport.width;expect(after.formFits).toBe(true);expect(after.rects.slice(6).every(r=>r.left>=0&&r.left+r.width<=width+1)).toBe(true);
  await testInfo.attach('composer-after',{body:await page.locator('#composer-layout-test .ds-composer').screenshot(),contentType:'image/png'});
  await testInfo.attach('composer-geometry',{body:JSON.stringify({before,after}),contentType:'application/json'});
  await page.evaluate(()=>{__composerLayout.view.clear();__composerLayout.root.remove();delete globalThis.__composerLayout;});
});

test('shared native API save actions match Codex and remain reachable by dialog scrolling',async({page},testInfo)=>{
  await ready(page);
  for(const provider of ['claude','deepseek','zcode']){
    const result=await page.evaluate(async provider=>{
      const dialog=document.createElement('dialog');dialog.className='picker';dialog.id='native-api-footer';const root=document.createElement('div');dialog.append(root);document.body.append(dialog);dialog.showModal();
      const value={accounts:[],activeIds:[],canSwitch:true,capabilities:{quota:false,addApi:true,...provider==='zcode'?{apiFormats:[{value:'openai-responses',label:'OpenAI Responses'}]}:{}}};
      const panel=new DesktopClientAccountsPanel({root,provider,desktop:true,visible:()=>false,read:async()=>value,request:async()=>{throw Error('No API request expected');}});
      panel.accept(value);panel.addApiButton.click();panel.editName.input.value='독립적인 테스트 API';panel.editUrl.input.value='https://synthetic.invalid/v1';panel.editKey.input.value='synthetic-key';panel.editModels.input.value='fixture-model';
      panel.editSubmit.scrollIntoView({block:'end'});await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
      const box=dialog.getBoundingClientRect(),save=panel.editSubmit.getBoundingClientRect(),cancel=panel.editCancel.getBoundingClientRect();
      const style=getComputedStyle(panel.editSubmit),baseline=getComputedStyle(codexCliAccessPanel.save);globalThis.__nativeApiFooter={dialog,panel};return {primaryMatches:['backgroundColor','borderTopColor','color','fontWeight'].every(key=>style[key]===baseline[key]),scrollable:dialog.scrollHeight>dialog.clientHeight,visible:save.width>30&&save.top>=box.top&&save.bottom<=box.bottom+1&&save.left>=box.left&&save.right<=box.right,oneRow:Math.abs(save.top-cancel.top)<1};
    },provider);
    expect(result.visible).toBe(true);expect(result.oneRow).toBe(true);expect(result.primaryMatches).toBe(true);
    await testInfo.attach(provider+'-api-footer',{body:await page.locator('#native-api-footer').screenshot(),contentType:'image/png'});
    await page.evaluate(()=>{__nativeApiFooter.panel.dispose();__nativeApiFooter.dialog.remove();delete globalThis.__nativeApiFooter;});
  }
});

test('inline account connection methods confirm switches and keep normal lists quiet',async({page},testInfo)=>{
 const modes=[{id:'private-pipe',label:'로컬 연결',description:'게이트웨이에서 시작 ZCode，원본을 사용하세요 App 계정 및 프로젝트。',configured:true,available:true},{id:'official-remote',label:'공식 원격 연결',description:'원본을 사용하세요 App 동일한 공식 계정; 해당 대화는 공식 중계를 통해 이루어졌습니다.。',configured:true,available:true}];
 let client={id:'zcode',name:'ZCode',enabled:true,configured:true,installed:true,connected:true,running:true,historyAvailable:true,connectionMode:'private-pipe',connectionModes:modes,capabilities:{accounts:true,create:true}},writes=[];
 const clients=()=>[{id:'codex',name:'Codex',enabled:true,configured:true,connected:true},client];
 await page.route('**/api/clients',route=>{if(route.request().method()==='POST'){const body=route.request().postDataJSON();writes.push(body);client={...client,connectionMode:body.connectionMode};}return route.fulfill({json:{clients:clients(),gatewayRunning:true}});});
 await page.route('**/api/desktop-sessions/zcode/list',route=>route.fulfill({json:{sessions:[{id:'sess_fixture',title:'독립적인 레이아웃 승인 채팅',cwd:'/fixture',backend:'desktop'}],connected:false,readOnly:true,sessionAccess:true}}));
 await page.route('**/api/desktop-sessions/zcode/accounts',route=>route.fulfill({json:{accounts:[],activeIds:[],current:{name:'공식 계정'},capabilities:{quota:false,addApi:false}}}));
 await ready(page,'session-menu');await page.evaluate(()=>clientNavigation.choose('zcode'));
 await expect(page.locator('.ds-list-status')).toHaveText('');await expect(page.locator('.ds-list-status')).toBeHidden();
 await page.locator('#accounts-button').click();
 const options=page.locator('.accounts-management-action .client-connection-options'),local=options.locator('[data-connection-mode="private-pipe"]'),official=options.locator('[data-connection-mode="official-remote"]');
 await expect(local).toBeVisible();await expect(official).toBeVisible();await expect(official).toBeEnabled();
 const layout=await options.evaluate(node=>{const box=node.getBoundingClientRect(),buttons=[...node.children].map(button=>button.getBoundingClientRect());return {sameRow:Math.abs(buttons[0].top-buttons[1].top)<1,fits:buttons.every(b=>b.left>=box.left&&b.right<=box.right+1),labels:[...node.children].map(b=>b.textContent)};});
 expect(layout.sameRow).toBe(true);expect(layout.fits).toBe(true);expect(layout.labels).toEqual(['로컬 연결','공식 원격 연결']);
 await testInfo.attach('inline-account-methods',{body:await page.locator('dialog[open]').screenshot(),contentType:'image/png'});
 await official.click();const confirm=page.locator('.client-disable-dialog');await expect(confirm).toBeVisible();await expect(confirm).toContainText('앱 연결 방법을 전환하시겠습니까?');await expect(confirm).toContainText('데스크톱 앱을 종료하거나 다시 시작하지 않고도');expect(writes).toHaveLength(0);
 await confirm.getByRole('button',{name:'취소',exact:true}).click();expect(writes).toHaveLength(0);await expect(local).toHaveAttribute('aria-pressed','true');
 await official.click();await expect(confirm).toBeVisible();await testInfo.attach('mode-switch-confirmation',{body:await confirm.screenshot(),contentType:'image/png'});
 await confirm.getByRole('button',{name:'전환 확인',exact:true}).click();await expect(official).toHaveAttribute('aria-pressed','true');expect(writes).toEqual([{provider:'zcode',enabled:true,connectionMode:'official-remote'}]);await expect(page.locator('dialog[open]')).toHaveCount(1);
 await page.evaluate(()=>document.querySelector('dialog[open]').close());
 await page.evaluate(()=>clientNavigation.applyClients({clients:clientNavigation.clients.map(row=>row.id==='zcode'?{...row,connected:false,retryable:true,setupStatus:'needs-retry',reason:'테스트 연결 해제 프롬프트'}:row)}));
 await expect(page.locator('.ds-list-status')).toContainText('테스트 연결 해제 프롬프트');await expect(page.locator('.ds-list-status')).toBeVisible();
});

test('desktop project picker keeps the selected root and version through chat creation',async({page})=>{
  const projects=['one','two'].map((part,index)=>({
    key:'local|same|root:'+String(index).repeat(64),host:'local',type:'desktop',
    name:'프로젝트 · /fixture/'+part+'/src',cwd:'/fixture/'+part+'/src',projectVersion:'version-'+part
  }));
  const writes=[];
  await page.route('**/api/projects**',route=>route.fulfill({json:route.request().url().endsWith('/trust')
    ?{required:false}:{projects,environments:[{key:'desktop|local',type:'desktop',host:'local',name:'Local'}]}}));
  await page.route('**/api/sessions',route=>{
    if(route.request().method()!=='POST')return route.continue();
    writes.push(route.request().postDataJSON());
    return route.fulfill({status:400,json:{error:'项目目录已变化，请重新选择目录'}});
  });
  await ready(page,'session-menu');
  await page.locator('#new-chat').click();
  const dialog=page.locator('#new-chat-dialog'),picker=dialog.locator('#new-chat-project');
  await expect(picker).toHaveValue(projects[0].key);
  await picker.selectOption(projects[1].key);
  await expect(dialog.locator('#new-chat-location-summary')).toHaveText('two / src');
  await dialog.locator('#new-chat-location-summary').click();
  await expect(dialog.locator('#new-chat-path')).toHaveText(projects[1].cwd);
  await expect(dialog.locator('#new-chat-path')).toBeVisible();
  expect(await dialog.evaluate(node=>node.scrollWidth<=node.clientWidth+1)).toBe(true);
  await dialog.locator('#new-chat-submit').click();
  await expect(dialog.locator('#new-chat-error')).toContainText('폴더');
  await expect(picker).toHaveValue(projects[1].key);
  expect(writes).toHaveLength(1);
  expect(writes[0]).toMatchObject({project:projects[1].key,projectVersion:'version-two',kind:'desktop'});
});

test('new chat defaults to the current migrated project and matching root',async({page})=>{
  const projects=['a','b','c'].map(part=>({key:'local|app-'+part,host:'local',type:'desktop',
    name:'Workspace '+part,cwd:'/fixture/'+part,groupKey:part==='a'?'local|s1':'local|s2'}));
  await page.route('**/api/projects**',route=>route.fulfill({json:{projects,
    environments:[{key:'desktop|local',type:'desktop',host:'local',name:'Local'}]}}));
  await ready(page,'session-menu');
  await page.waitForFunction(()=>!listLoading&&listReadFinished);
  await page.evaluate(()=>{
    currentId='fixture-active';currentHost='local';
    listRows=[{id:currentId,host:currentHost,projectKey:'local|s2',cwd:'/fixture/c'}];
  });
  await page.locator('#new-chat').click();
  await expect(page.locator('#new-chat-project')).toHaveValue('local|app-c');
  await expect(page.locator('#new-chat-location-summary')).toHaveText('fixture / c');
});

test('past turn offers both branch actions and opens only the returned child',async({page})=>{
  await ready(page,'session-menu');
  await page.evaluate(async()=>{
    await BridgeFeatures.load('chat');
    const writes=[],opened=[],rows=new Map(),nodes=new Map();
    const group=document.createElement('section');group.id='previous-turn';
    Object.assign(group.style,{position:'fixed',top:'12px',left:'10px',zIndex:90,background:'white'});
    document.body.append(group);
    for(const key of ['question','answer']){
      const node=document.createElement('article');
      node.innerHTML='<div class="message-actions"></div>';group.append(node);
      const row={key,turnId:'previous',turnStatus:'completed',text:'과거 메시지',version:'v1',
        editable:key==='question',forkable:key==='answer'};
      rows.set(key,{row});nodes.set(key,{node});
    }
    const timeline=Object.assign(Object.create(ChatTimeline.prototype),{
      abort:new AbortController(),epoch:'sync',meta:{latestUserTurnId:'current'},rows,nodes,
      url:()=>'/api/sessions/source/message-action',canEdit:()=>true,
      onAction:(action,row,line)=>messageActions.open(action,row,line,{
        request:async(url,body)=>{writes.push(body);return {status:action==='fork'?'created':'accepted',id:'child',host:'local'};},
        refresh(){},openChat:(id,host)=>opened.push([id,host])
      })
    });
    timeline.refreshActions();
    window.branchFixture={writes,opened,timeline};
  });
  const group=page.locator('#previous-turn'),dialog=page.locator('#message-action-dialog');
  for(const action of ['여기에서 분기','새 지점에서 편집']){
    await group.getByRole('button',{name:action,exact:true}).click();
    await expect(dialog.locator('#message-action-heading')).toHaveText(action);
    if(action==='새 지점에서 편집'){
      await expect(dialog.locator('textarea')).toHaveValue('과거 메시지');
      await dialog.locator('textarea').fill('새 질문');
    }else await expect(dialog.locator('textarea')).toBeHidden();
    expect(await dialog.evaluate(node=>node.scrollWidth<=node.clientWidth+1)).toBe(true);
    await dialog.locator('#message-action-submit').click();
    await expect(dialog).toBeHidden();
  }
  const {writes,opened}=await page.evaluate(()=>({writes:branchFixture.writes,opened:branchFixture.opened}));
  expect(writes).toMatchObject([
    {action:'fork',turnId:'previous',key:'sync.answer',text:null},
    {action:'edit-fork',turnId:'previous',key:'sync.question',text:'새 질문'}
  ]);
  expect(opened).toEqual([['child','local'],['child','local']]);
  await page.evaluate(()=>{
    const {timeline}=branchFixture;
    timeline.rows.get('answer').row.forkable=false;
    timeline.rows.get('question').row.editable=false;
    timeline.refreshActions();
  });
  await expect(group.locator('button:visible')).toHaveCount(0);
});

test('new-chat models use shared choices before the first input', async ({page}, testInfo) => {
  test.setTimeout(30000);page.setDefaultTimeout(7000);
  const codexRequests=[];
  const catalog={models:[{id:'expensive-first',efforts:['high']},{id:'preferred',efforts:['low','high'],defaultEffort:'low'},{id:'alternate',efforts:['low','high'],defaultEffort:'low'}],currentModel:'preferred',currentEffort:'low',cache:{identity:'fixture-account'},capabilities:{models:true,effort:true}};
  await page.route('**/api/projects**',async route=>{
    const url=new URL(route.request().url());
    const value=url.pathname.endsWith('/models')?catalog:url.pathname.endsWith('/trust')?{required:false}:{createModels:true,projects:[{key:'local|fixture',host:'local',cwd:'/fixture/project',name:'Project',type:'desktop'}],environments:[{key:'desktop|local',type:'desktop',surface:'desktop',host:'local',name:'Local'}]};
    if(url.pathname.endsWith('/models'))codexRequests.push(url.search);
    await route.fulfill({status:200,contentType:'application/json',body:JSON.stringify(value)});
  });
  await page.route('**/api/sessions',async route=>{
    if(route.request().method()!=='POST')return route.continue();
    codexRequests.push(route.request().postDataJSON());
    await route.fulfill({status:400,contentType:'application/json',body:JSON.stringify({error:'Fixture intentionally stops before creating a thread'})});
  });
  await ready(page,'session-menu');await page.evaluate(async()=>{await BridgeFeatures.load('chat');BridgeI18n.setLanguage('ko');await document.fonts.ready;});
  await page.locator('#new-chat').click();
  const dialog=page.locator('#new-chat-dialog');
  await expect(dialog.locator('[aria-label="모델"]')).toHaveValue('preferred');
  await expect(dialog.locator('[aria-label="추론 강도"]')).toHaveValue('low');
  await dialog.getByRole('button',{name:'모델 새로 고침',exact:true}).click();
  await expect(dialog.getByRole('button',{name:'모델 새로 고침',exact:true})).toBeEnabled();
  expect(codexRequests.some(value=>typeof value==='string'&&value.includes('refresh=true'))).toBe(true);
  await dialog.locator('[aria-label="모델"]').selectOption('alternate');await dialog.locator('[aria-label="추론 강도"]').selectOption('high');
  expect(await dialog.evaluate(node=>node.scrollWidth<=node.clientWidth+1)).toBe(true);
  await testInfo.attach('creation-models-codex',{body:await page.screenshot(),contentType:'image/png'});
  await dialog.locator('#new-chat-submit').click();await expect.poll(()=>codexRequests.some(value=>value?.model==='alternate')).toBe(true);
  const submitted=codexRequests.find(value=>value?.model==='alternate');expect(submitted.effort).toBe('high');expect(submitted.modelCatalogIdentity).toBe('fixture-account');
  await dialog.getByRole('button',{name:'새 채팅 대화 상자 닫기',exact:true}).click();
  await page.evaluate(readFileSync(path.join(__dirname,'creation-models.browser.js'),'utf8'));
  for(const provider of ['claude','deepseek','zcode']){
    expect((await page.evaluate(provider=>runCreationModelsBrowserChecks(provider),provider)).passed).toBeGreaterThan(8);
    await testInfo.attach('creation-models-'+provider,{body:await page.screenshot(),contentType:'image/png'});
    expect((await page.evaluate(()=>window.__creationModelsPreview.submit())).passed).toBeGreaterThan(10);
  }
});

test('Codex cached new-chat models keep effort restrictions while refresh waits or fails',async({page})=>{
  const catalog={models:[{id:'ordinary',efforts:['high']},{id:'supported',efforts:['persistent']},{id:'unlisted',efforts:[]}],
    currentModel:'ordinary',currentEffort:'persistent',cache:{identity:'fixture-cache'},
    capabilities:{models:true,effort:true,manualModels:true,manualEffort:true,catalogOnlyEfforts:['persistent']}};
  let reads=0,release;
  const pending=new Promise(resolve=>{release=resolve;});
  await page.route('**/api/projects**',async route=>{
    const path=new URL(route.request().url()).pathname;
    if(path.endsWith('/models')){
      if(++reads===1)return route.fulfill({json:catalog});
      await pending;
      return route.fulfill({status:403,json:{error:'fixture unavailable'}});
    }
    return route.fulfill({json:path.endsWith('/trust')?{required:false}:{createModels:true,
      projects:[{key:'local|fixture',host:'local',cwd:'/fixture',name:'Project',type:'desktop'}],
      environments:[{key:'desktop|local',type:'desktop',surface:'desktop',host:'local',name:'Local'}]}});
  });
  await ready(page,'session-menu');
  await page.evaluate(async()=>{await BridgeFeatures.load('chat');BridgeI18n.setLanguage('ko');});
  const dialog=page.locator('#new-chat-dialog'),model=dialog.locator('[aria-label="모델"]');
  const effort=dialog.locator('[aria-label="추론 강도"]'),submit=dialog.locator('#new-chat-submit');
  await page.locator('#new-chat').click();
  await expect(model).toHaveValue('ordinary');
  await dialog.getByRole('button',{name:'새 채팅 대화 상자 닫기',exact:true}).click();
  await expect(dialog).toBeHidden();
  await page.locator('#new-chat').click();
  try{
    await expect.poll(()=>reads).toBe(2);
    await model.selectOption('unlisted');
    await expect(submit).toBeDisabled();
    await expect(dialog.getByText('이 모델은 선택한 추론 강도를 지원하지 않습니다.')).toBeVisible();
    await model.selectOption('ordinary');await effort.selectOption('__manual__');
    const manual=dialog.locator('[aria-label="추론 강도를 수동으로 입력하세요."]');
    await manual.fill('high');await expect(submit).toBeEnabled();
    await manual.fill('persistent');await expect(submit).toBeDisabled();
  }finally{release();}
  await expect(dialog.getByText(/fixture unavailable/)).toBeVisible();
  await expect(submit).toBeDisabled();
  await model.selectOption('unlisted');await expect(submit).toBeDisabled();
  await model.selectOption('supported');await effort.selectOption('persistent');
  await expect(submit).toBeEnabled();
  await expect(dialog.getByText('이 모델은 선택한 추론 강도를 지원하지 않습니다.')).toBeHidden();
});

test('Codex cached new-chat restrictions follow the project and reset on refresh',async({page})=>{
  await ready(page,'session-menu');
  const result=await page.evaluate(async()=>{
    await BridgeFeatures.load('chat');
    const cache=new Map(),namespace=['gateway','local','codex'],catalog=window.BridgeModelCatalogCache;
    const value={models:[{id:'other',efforts:[]}],cache:{identity:'shared'},
      capabilities:{catalogOnlyEfforts:['persistent']},currentEffort:'persistent'};
    catalog.bind(cache,'one',namespace,value);
    catalog.bind(cache,'two',namespace,{...value,currentEffort:'high'});
    const one=catalog.forScope(cache,'one'),two=catalog.forScope(cache,'two');
    catalog.bind(cache,'one',namespace,{...value,currentEffort:'high'});
    const refreshed=catalog.forScope(cache,'one');
    catalog.forget(cache,namespace);
    return [one.restrictedDefault,!!one.currentEffort,!!two.restrictedDefault,!!refreshed.restrictedDefault,cache.size];
  });
  expect(result).toEqual(['persistent',false,false,false,0]);
});

test('cached new-chat choices survive catalog verification', async ({page}) => {
  await ready(page,'session-menu');await page.evaluate(async()=>{await BridgeFeatures.load('chat');BridgeI18n.setLanguage('ko');});
  await page.evaluate(()=>{
    const catalog={models:[{id:'native-default',efforts:['high']},{id:'chosen',efforts:['low','high'],defaultEffort:'high'}],currentModel:'native-default',currentEffort:'high',cache:{identity:'account-a'},capabilities:{models:true,effort:true}};
    const cache=new Map(),root=document.createElement('section');root.id='creation-cache-race';root.style.cssText='position:fixed;inset:0;background:var(--page);z-index:30';document.body.append(root);
    BridgeModelCatalogCache.bind(cache,'scope',[],catalog);
    const picker=new BridgeCreationModelPicker({root,cache});
    window.__creationCacheRace={picker,catalog,root};
    window.__creationCacheRace.pending=picker.load('scope',()=>new Promise(resolve=>window.__creationCacheRace.finish=resolve));
  });
  const root=page.locator('#creation-cache-race'),model=root.locator('[aria-label="모델"]'),effort=root.locator('[aria-label="추론 강도"]');
  await model.selectOption('chosen');await effort.selectOption('low');
  await page.evaluate(async()=>{const value=window.__creationCacheRace;value.finish(value.catalog);await value.pending;});
  await expect(model).toHaveValue('chosen');await expect(effort).toHaveValue('low');
  expect(await page.evaluate(()=>window.__creationCacheRace.picker.selection())).toEqual({model:'chosen',effort:'low',modelCatalogIdentity:'account-a'});
  await page.evaluate(()=>{const value=window.__creationCacheRace;value.picker.clear();value.pending=value.picker.load('scope',()=>new Promise(resolve=>value.finish=resolve));});
  await model.selectOption('chosen');await effort.selectOption('low');
  await page.evaluate(async()=>{const value=window.__creationCacheRace;value.finish({...value.catalog,cache:{identity:'account-b'}});await value.pending;});
  await expect(model).toHaveValue('');expect(await page.evaluate(()=>window.__creationCacheRace.picker.valid())).toBe(false);
  await page.evaluate(()=>{window.__creationCacheRace.picker.dispose();window.__creationCacheRace.root.remove();delete window.__creationCacheRace;});
});

test('native interaction clocks and notification entry fit all chat surfaces', async ({page}, testInfo) => {
  await ready(page);
  await page.evaluate(()=>BridgeFeatures.load('chat'));
  await page.evaluate(readFileSync(path.join(__dirname,'chat-time.browser.js'),'utf8'));
  expect(await page.evaluate(()=>runChatTimeChecks())).toEqual({providers:4});
  await testInfo.attach('chat-time-checks',{body:JSON.stringify({providers:4}),contentType:'application/json'});
});

test('Antigravity shared chat preserves source identity and composer geometry while offline',async({page},info)=>{
 await ready(page);await page.evaluate(()=>BridgeFeatures.load('chat'));
 const result=await page.evaluate(async()=>{
  document.getElementById('login').hidden=true;const root=document.createElement('div');root.id='agy-chat';root.className='app';root.style.cssText='position:fixed;inset:0;background:var(--page);z-index:10';document.body.append(root);
  const select=document.createElement('select');for(const id of ['codex','antigravity'])select.add(new Option(id,id));
  const presentation={models:true,skills:true,permissions:true,attachments:true,plan:true,goal:true};
  const sessions=['app','cli','ide'].map((backend,index)=>({id:backend+'-session',title:['프로젝트 진행 계획','테스트 실패 문제 해결','인터페이스 문서 업데이트'][index],cwd:'/workspace/project',backend,model:'Gemini Pro',permissionMode:'desktop',permissionLabel:'PC 처리',composerCapabilities:presentation,updatedAt:1794200000-index*60}));
  const messages=[{id:'user',role:'user',text:'현재 프로젝트의 테스트 결과를 확인해주세요。',timestamp:1794200000000},{id:'reply',role:'assistant',text:'테스트 결과가 정리되었습니다. 이제 실패한 사용 사례를 확인하세요.。',timestamp:1794200060000}];
  const caps={send:true,models:true,effort:false,skills:false,permissions:true,attachments:true,plan:false,goal:false,queue:false,steer:false};
  const client={id:'antigravity',name:'Antigravity',enabled:true,connected:true,historyAvailable:true};let catalogCase='normal';
  const view=new DesktopSessionsView({root,select,notify(){},onSelect(){},csrf:()=>'',onUnauthorized(){},request:async(url,body)=>{
   if(body)throw Error('Unexpected write');if(url.includes('/catalog')){if(catalogCase==='error')throw Error('모델 디렉터리를 일시적으로 사용할 수 없습니다.');return {models:catalogCase==='empty'?[]:[{id:'Gemini Pro',name:'Gemini Pro'}],capabilities:{models:true,effort:false,manualModels:false},cache:{identity:'synthetic-source'}};}
   if(url.includes('/detail'))return {session:{...sessions.find(row=>url.includes(row.id))||sessions[0],status:'idle',connectionState:'ready'},capabilities:caps,messages};
   return url.includes('/workspace')?{entries:[],project:'/workspace/project'}:{connected:true,sessions};
  }});view.setClientStates([client]);await view.choose('antigravity');clearTimeout(view.timer);
  globalThis.__agyChat={root,view,sessions,messages,caps,client,setCatalog:value=>catalogCase=value};
  return {labels:[...root.querySelectorAll('.ds-session-type')].map(node=>node.textContent),options:[...view.surface.options].map(option=>option.value)};
 });
 expect(result.labels).toEqual(['APP','CLI','IDE']);expect(result.options).toEqual(['all','app','cli','ide']);
 await page.screenshot({path:path.join(__dirname,'../../.tmp/feedback-20261110/agy-'+info.project.name+'-list.png')});
 await page.locator('#agy-chat .ds-surface').selectOption('cli');await expect(page.locator('#agy-chat .ds-session-row')).toHaveCount(1);await page.locator('#agy-chat .ds-session-row').click();
 await expect(page.locator('#agy-chat .ds-title')).toHaveText('테스트 실패 문제 해결');
 const before=await page.evaluate(()=>{const v=__agyChat.view;clearTimeout(v.timer);v.input.value='请继续检查';v.input.oninput();const controls=[v.modelButton,v.skillsButton,v.permissionsButton,v.contextButton,v.toolbar.moreButton,v.attachButton,v.toolbar.submitControl.root,v.send];__agyChat.controls=controls;return controls.map(n=>{const b=n.getBoundingClientRect();return {left:b.left,top:b.top,width:b.width,height:b.height,hidden:n.hidden,disabled:n.disabled,stored:n===v.skillsButton&&v.toolbar.layout.more.includes('skills')&&v.toolbar.sources.contains(n)};});});
 expect(before.every(row=>!row.hidden&&(row.stored||row.width>10))).toBe(true);expect(before[1].disabled).toBe(true);expect(before[7].disabled).toBe(false);
 await page.screenshot({path:path.join(__dirname,'../../.tmp/feedback-20261110/agy-'+info.project.name+'-connected.png')});
 const after=await page.evaluate(()=>{const f=__agyChat,v=f.view;v.clientStates=[{...f.client,connected:false}];v.applyDetail({session:{...f.sessions[1],readOnly:true,status:'idle',connectionState:'detached'},capabilities:{...f.caps,send:false,models:false,permissions:false,attachments:false},messages:f.messages});return {controls:f.controls.map(n=>{const b=n.getBoundingClientRect();return {left:b.left,top:b.top,width:b.width,height:b.height,hidden:n.hidden,disabled:n.disabled,stored:n===v.skillsButton&&v.toolbar.layout.more.includes('skills')&&v.toolbar.sources.contains(n)};}),draft:v.input.value,overflow:v.form.scrollWidth>v.form.clientWidth+1};});
 expect(after.draft).toBe('请继续检查');expect(after.overflow).toBe(false);expect(after.controls.every(row=>!row.hidden)).toBe(true);expect(after.controls[7].disabled).toBe(true);
 for(let i=0;i<before.length;i++)for(const key of ['left','top','width','height'])expect(Math.abs(before[i][key]-after.controls[i][key]),i+' '+key).toBeLessThanOrEqual(1);
 await page.screenshot({path:path.join(__dirname,'../../.tmp/feedback-20261110/agy-'+info.project.name+'-offline.png')});
 await page.evaluate(async()=>{const f=__agyChat;f.view.clientStates=[f.client];f.view.applyDetail({session:{...f.sessions[1],status:'idle',connectionState:'ready'},capabilities:f.caps,messages:f.messages});f.setCatalog('empty');await f.view.models();});
 await expect(page.locator('.ds-model-dialog[open]')).toContainText('사용 가능한 모델이 없습니다.');await expect(page.locator('.ds-model-dialog[open] .primary')).toBeDisabled();await page.evaluate(()=>__agyChat.view.modelDialog.close());
 await page.evaluate(async()=>{__agyChat.setCatalog('error');await __agyChat.view.models();});await expect(page.locator('.ds-model-dialog[open]')).toContainText('모델 디렉터리를 일시적으로 사용할 수 없습니다.');await expect(page.locator('.ds-model-dialog[open] .primary')).toBeDisabled();
 await page.evaluate(()=>{__agyChat.view.clear();__agyChat.root.remove();delete globalThis.__agyChat;});
});

test('Antigravity shared installation form loads saved inventory and registers App IDE or CLI paths',async({page},info)=>{
 await page.setViewportSize({width:Math.max(820,page.viewportSize().width),height:900});
 const root=path.resolve(__dirname,'../..');
 const bootstrap=`window.testCalls=[];window.bridgeDesktop={};
 const client={id:'antigravity',name:'Antigravity',enabled:false,configured:true,installed:true,connected:false,capabilities:{management:true}};
 window.testPanel=new DesktopConnectionsPanel({root:document.getElementById('desktop-connections'),feedback(){},api:{desktopSessions:async body=>{testCalls.push(body);if(body.action==='client-profiles')return body.operation==='save'?{entry:'antigravity',instance:client}:{capabilities:[{family:'antigravity',kind:'default-application',supported:true}]};if(body.action==='antigravity-management')return {surfaces:[],plugin:{active:false},permissionOptions:[]};if(body.action==='status')return {backends:{}};return {clients:[client],inventoryAvailable:true};}}});
 document.querySelectorAll('[data-panel]').forEach(node=>node.hidden=!['accounts','account','desktop-sessions','harness'].includes(node.dataset.panel));GatewayLayout.tab('accounts');testPanel.loadClients().then(()=>window.inventoryReady=true);`;
 await page.route('**/desktop/**',async route=>{const filename=new URL(route.request().url()).pathname;if(filename==='/desktop/shell/renderer.js')return route.fulfill({contentType:'text/javascript',body:bootstrap});const file=path.resolve(root,'.'+filename);if(!file.startsWith(root+path.sep))return route.abort();try{return route.fulfill({body:readFileSync(file),contentType:filename.endsWith('.html')?'text/html':filename.endsWith('.js')?'text/javascript':filename.endsWith('.css')?'text/css':'image/png'});}catch{return route.abort();}});
 await page.route('**/web/**',route=>{const filename=new URL(route.request().url()).pathname;try{return route.fulfill({body:readFileSync(path.resolve(root,'.'+filename)),contentType:filename.endsWith('.js')?'text/javascript':filename.endsWith('.css')?'text/css':'image/png'});}catch{return route.abort();}});
 await page.goto('/desktop/index.html');await page.waitForFunction(()=>window.inventoryReady);
 expect(await page.evaluate(()=>testCalls.filter(body=>body.action==='scan').length)).toBe(0);
 for(const [language,application] of [['ko','/Applications/Antigravity.app'],['en','/user/.gemini/bin/agy']]){
  await page.evaluate(language=>{GatewayLayout.selectClient(null);BridgeI18n.setLanguage(language);},language);
  await page.locator('#add-client').click();await page.locator('dialog[open]').getByRole('button',{name:'Antigravity',exact:true}).click();
  const dialog=page.locator('dialog[open]');await expect(dialog.locator('input')).toHaveCount(1);
  await expect(dialog.locator('.hint')).toContainText('agy');
  await dialog.locator('input').fill(application);await page.screenshot({path:path.join(root,'.tmp/agy-add-'+info.project.name+'-'+language+'.png')});await dialog.getByRole('button',{name:language==='en'?'Save settings':'설정 저장',exact:true}).click();
  await expect(dialog).toHaveCount(0);await expect(page.locator('[data-antigravity-management]')).toBeVisible();
  const saved=await page.evaluate(()=>testCalls.filter(body=>body.operation==='save').at(-1));
  expect(saved).toEqual({action:'client-profiles',operation:'save',family:'antigravity',kind:'default-application',application});
 }
 expect(await page.evaluate(()=>testCalls.some(body=>body.action==='scan'||['send','start','toggle-client'].includes(body.action)))).toBe(false);
});

test('Antigravity desktop management configures existing models and approvals per source',async({page},info)=>{
 await page.setViewportSize({width:Math.max(820,page.viewportSize().width),height:900});
 const root=path.resolve(__dirname,'../..');
 const bootstrap=`window.testCalls=[];window.bridgeDesktop={};window.__agyFail=false;window.__agyModelsFail=false;
 const client={id:'antigravity',name:'Antigravity',enabled:true,configured:true,installed:true,connected:true,accountNotice:'계정 및 로그인은 원래 클라이언트에서 관리됩니다.',capabilities:{accounts:false,management:true}};
 const sources=['app','cli','ide'].map((id,index)=>({id,name:['Antigravity App','Antigravity CLI','Antigravity IDE'][index],historyAvailable:id!=='ide',connected:id==='cli',sessions:id==='ide'?[]:[{id:id+'-session',title:id==='cli'?'테스트 실패 문제 해결':'프로젝트 진행 계획',model:'',permissionMode:'desktop'}]}));
 const state=()=>({enabled:true,surfaces:sources,plugin:{active:true},permissionOptions:[{value:'desktop',label:'PC 처리'},{value:'mobile-ask',label:'모바일 앱 승인'},{value:'auto-allow',label:'자동으로 허용'}]});
 window.testPanel=new DesktopConnectionsPanel({root:document.getElementById('desktop-connections'),feedback(){},api:{desktopSessions:async body=>{testCalls.push(body);if(window.__agyFail)throw Error('구성 읽기 실패');if(body.operation==='catalog'&&window.__agyModelsFail)throw Error('모델 디렉터리를 일시적으로 사용할 수 없습니다.');if(body.operation==='catalog')return {models:[{id:'cli-model',name:'Gemini Pro'}],cache:{identity:'cli-account'},capabilities:{models:true,manualModels:true,manualEffort:false,effort:false}};if(['settings','access'].includes(body.operation)){if(body.surface!=='cli'||body.sessionId!=='cli-session')throw Error('Wrong source');const row=sources[1].sessions[0];if(body.operation==='settings')row.model=body.model;else row.permissionMode=body.mode;return {status:'accepted'};}return state();}}});testPanel.clients=[client];testPanel.renderClients();document.querySelectorAll('[data-panel]').forEach(node=>node.hidden=!['accounts','account','desktop-sessions','harness'].includes(node.dataset.panel));GatewayLayout.tab('accounts');`;
 await page.route('**/desktop/**',async route=>{const filename=new URL(route.request().url()).pathname;if(filename==='/desktop/shell/renderer.js')return route.fulfill({contentType:'text/javascript',body:bootstrap});const file=path.resolve(root,'.'+filename);if(!file.startsWith(root+path.sep))return route.abort();try{return route.fulfill({body:readFileSync(file),contentType:filename.endsWith('.html')?'text/html':filename.endsWith('.js')?'text/javascript':filename.endsWith('.css')?'text/css':'image/png'});}catch{return route.abort();}});
 await page.route('**/web/**',route=>{const filename=new URL(route.request().url()).pathname;try{return route.fulfill({body:readFileSync(path.resolve(root,'.'+filename)),contentType:filename.endsWith('.js')?'text/javascript':filename.endsWith('.css')?'text/css':'image/png'});}catch{return route.abort();}});
 await page.goto('/desktop/index.html');await page.locator('[data-client-id="antigravity"] button').filter({hasText:/^관리$/}).click();
 const panel=page.locator('[data-antigravity-management]');await expect(panel.locator(':scope > [role=status]')).toContainText('원주민 역사 사용 가능 · 기본 서비스가 연결되지 않았습니다');
 await expect(panel.getByRole('button',{name:'애플리케이션 모델',exact:true})).toBeDisabled();await panel.getByLabel('세션 소스',{exact:true}).selectOption('cli');await expect(panel.getByLabel('채팅',{exact:true})).toHaveValue('cli-session');
 await panel.getByLabel('모델',{exact:true}).selectOption('cli-model');await panel.getByRole('button',{name:'애플리케이션 모델',exact:true}).click();
 await page.evaluate(()=>window.__agyModelsFail=true);await panel.getByRole('button',{name:'모델 새로 고침',exact:true}).click();await expect(panel.locator('.project-picker-models [role=status]')).toContainText('모델 ID를 직접 입력할 수 있습니다.');await panel.getByLabel('모델',{exact:true}).selectOption('__manual__');await panel.getByLabel('모델 직접 입력',{exact:true}).fill('MODEL_PLACEHOLDER_M525');await expect(panel.getByRole('button',{name:'애플리케이션 모델',exact:true})).toBeEnabled();await panel.getByRole('button',{name:'애플리케이션 모델',exact:true}).click();await expect(panel.getByLabel('모델 직접 입력',{exact:true})).toHaveValue('MODEL_PLACEHOLDER_M525');
 await panel.getByLabel('승인방법',{exact:true}).selectOption('mobile-ask');await panel.getByRole('button',{name:'신청 승인 방법',exact:true}).click();await expect(panel.getByLabel('승인방법',{exact:true})).toHaveValue('mobile-ask');
 await page.screenshot({path:path.join(root,'.tmp/feedback-20261110/agy-'+info.project.name+'-management-'+page.viewportSize().width+'.png'),fullPage:true});
 const writes=await page.evaluate(()=>testCalls.filter(row=>['settings','access'].includes(row.operation)));expect(writes.map(row=>row.surface)).toEqual(['cli','cli','cli']);expect(writes.map(row=>row.sessionId)).toEqual(['cli-session','cli-session','cli-session']);expect(writes[0].modelCatalogIdentity).toBe('cli-account');expect(writes[1]).toMatchObject({model:'MODEL_PLACEHOLDER_M525',manualModel:true,modelCatalogIdentity:'cli-account'});expect(await page.evaluate(()=>testCalls.some(row=>row.action==='accounts'))).toBe(false);
 await panel.getByLabel('세션 소스',{exact:true}).selectOption('ide');await expect(panel.locator(':scope > [role=status]')).toContainText('지역 기록을 찾을 수 없습니다.');await expect(panel.getByRole('button',{name:'신청 승인 방법',exact:true})).toBeDisabled();
 await page.evaluate(()=>window.__agyFail=true);await panel.getByRole('button',{name:'다시 불러오기',exact:true}).click();await expect(panel.locator(':scope > [role=alert]')).toContainText('구성 읽기 실패');await expect(panel.getByRole('button',{name:'애플리케이션 모델',exact:true})).toBeDisabled();
});

test('shared session menu retains working chat notification settings without a composer reminder',async({page})=>{
 let writes=[];await page.route('**/api/desktop-sessions/claude/detail?*',route=>route.fulfill({json:{session:{id:'claude-synthetic-0',title:'Claude · 페이지 대화형 검증',cwd:'/synthetic/project',status:'idle'},capabilities:{send:true},messages:[]}}));
 await page.route('**/api/desktop-sessions/claude/notifications?*',route=>{const body=route.request().postDataJSON();if(body)writes.push(body);return route.fulfill({json:{available:true,requests:body?.requests||'inherit',completion:body?.completion||'off'}});});
 await ready(page,'session-menu');await page.evaluate(()=>BridgeI18n.setLanguage('zh'));await page.locator('#client-switch').getByRole('button',{name:'Claude',exact:true}).click();const row=page.locator('.ds-session-row:visible').filter({hasText:'Claude · 페이지 대화형 검증'}).first();await expect(row).toBeVisible();
 if(page.viewportSize().width<=640){await row.dispatchEvent('pointerdown',{pointerType:'touch',button:0,clientX:80,clientY:150});await expect(page.locator('dialog.session-menu')).toBeVisible();await row.dispatchEvent('pointerup',{pointerType:'touch',button:0});}else await row.click({button:'right'});
 await page.locator('dialog.session-menu').getByRole('button',{name:'聊天通知设置',exact:true}).click();const dialog=page.locator('dialog.picker[open]').filter({hasText:'聊天通知设置'});await expect(dialog).toBeVisible();await dialog.getByLabel('请求处理通知',{exact:true}).selectOption('on');await dialog.getByLabel('运行完毕通知',{exact:true}).selectOption('inherit');await dialog.getByRole('button',{name:'保存配置',exact:true}).click();await expect(dialog).toHaveCount(0);expect(writes).toEqual([{requests:'on',completion:'inherit'}]);expect(await page.locator('.ds-composer .composer-tools').getByRole('button',{name:/提醒/}).count()).toBe(0);
});


test('wide chat list collapse preserves conversation and drafts across clients and widths',async({page},info)=>{
 await page.setViewportSize({width:1440,height:900});await ready(page,'session-menu');await page.evaluate(()=>BridgeFeatures.load('chat'));
 const toggle=page.locator('.chat-list-toggle');await expect(toggle).toBeVisible();await expect(page.locator('#sidebar')).toBeVisible();
 await page.evaluate(()=>{window.collapseDraft={chat:currentId,host:currentHost,workbench:workbench.current};document.getElementById('message').value='unsent wide draft';});
 await toggle.click();await expect(page.locator('#sidebar')).toBeHidden();await expect(toggle).toHaveAttribute('aria-expanded','false');
 expect(await page.evaluate(()=>document.getElementById('message').value)).toBe('unsent wide draft');
 expect(await page.evaluate(()=>currentId===collapseDraft.chat&&currentHost===collapseDraft.host&&workbench.current===collapseDraft.workbench)).toBe(true);
 await page.setViewportSize({width:844,height:900});await expect(toggle).toBeHidden();await expect(page.locator('#sidebar')).toBeVisible();
 await page.setViewportSize({width:1440,height:900});await expect(page.locator('#sidebar')).toBeHidden();await toggle.click();await expect(page.locator('#sidebar')).toBeVisible();
 for(const provider of ['claude','deepseek']){
  await page.evaluate(async provider=>{await clientNavigation.choose(provider);desktopSessions.input.value='preserved '+provider;window.collapseSession=desktopSessions.sid;window.collapseState=desktopSessions.state;},provider);
  await expect(page.locator('.ds-list')).toBeVisible();await toggle.click();await expect(page.locator('.ds-list')).toBeHidden();
  expect(await page.evaluate(()=>desktopSessions.sid===collapseSession&&desktopSessions.state===collapseState)).toBe(true);expect(await page.evaluate(()=>desktopSessions.input.value)).toBe('preserved '+provider);
  await toggle.click();await expect(page.locator('.ds-list')).toBeVisible();
 }
 await page.evaluate(()=>BridgeI18n.setLanguage('en'));await expect(toggle).toHaveAttribute('aria-label','Collapse chat list');await toggle.click();await info.attach('collapsed-wide',{body:await page.screenshot(),contentType:'image/png'});
 await page.setViewportSize({width:390,height:844});await expect(toggle).toBeHidden();
});


test.describe('workbench split',()=>{

test.beforeEach(async({page})=>{
 await page.goto('/?case=success');
 await page.waitForFunction(()=>document.getElementById('bootstrap-status')?.hidden);
 await page.evaluate(async()=>{
  await BridgeFeatures.load('chat');
  for(const id of ['app','chat'])document.getElementById(id).hidden=false;
  for(const id of ['login','sessions','welcome'])document.getElementById(id).hidden=true;
  document.getElementById('app').classList.add('chat-open');BridgeI18n.setLanguage('zh');
  const wb=window.BridgeWorkbench;
  window.__workspaceReads=[];
  wb.request=async url=>{
   window.__workspaceReads.push(url);
   if(new URL(url,location.origin).pathname.endsWith('/preview'))return {kind:'image',mime:'image/png',data:window.__thumbnailData};
   return {project:'/project',path:'/project',parentPath:'/',projectPath:'',entries:[{kind:'file',name:'photo.png',path:'/project/photo.png',size:100}],total:1,nextOffset:null};
  };
  const canvas=document.createElement('canvas');canvas.width=400;canvas.height=200;
  canvas.getContext('2d').fillRect(0,0,400,200);window.__thumbnailData=canvas.toDataURL('image/png').split(',')[1];
  wb.openChat=(id,host)=>wb.open(id,host,{rootId:'parent',title:'侧边聊天'});
  wb.open('parent','local');
  document.getElementById('message').value='Unsent parent draft';
 });
});

test('split opens files directly from main and child chats and restores the last tool',async({page},testInfo)=>{
 const wide=await page.evaluate(()=>BridgeWorkbench.canSplit());
 const button=page.locator('#chat .wb-split-button');
 if(!wide){
  await expect(button).toBeHidden();await expect(button).toBeDisabled();
  expect(await page.evaluate(()=>{BridgeWorkbench.toggleSplit();return BridgeWorkbench.current.files.length;})).toBe(0);
  return;
 }
 await button.click();
 await expect(page.locator('#chat')).toHaveClass(/wb-split/);
 await expect(page.locator('#chat .wb-file-name')).toHaveText('photo.png');
 await expect(page.locator('#message')).toBeVisible();
 await button.click();
 await page.evaluate(()=>{
  const wb=BridgeWorkbench,tab={id:'file:/project/readme.txt',name:'readme.txt',body:wb.node('pre','','Saved tool content')};
  wb.current.files.push(tab);wb.select(tab.id);wb.select('chat');
 });
 await button.click();
 await expect(page.locator('#chat .workbench-panel')).toHaveText('Saved tool content');
 expect(await page.evaluate(()=>BridgeWorkbench.current.splitTab)).toBe('file:/project/readme.txt');
 await button.click();
 await page.evaluate(()=>{BridgeWorkbench.open('child','local',{rootId:'parent',title:'侧边聊天'});});
 await button.click();
 expect(await page.evaluate(()=>({chat:BridgeWorkbench.current.chatId,tool:BridgeWorkbench.current.splitTab}))).toEqual({chat:'child',tool:'file:/project/readme.txt'});
 await expect(page.locator('#chat .wb-tab[data-tab="child:child"] [role="tab"]')).toHaveAttribute('aria-selected','true');
 await expect(page.locator('#chat .wb-tab[data-tab="child:child"]')).toHaveAttribute('draggable','false');
 await expect(page.locator('#message')).toHaveValue('Unsent parent draft');
 await testInfo.attach('chat-and-tool-split',{body:await page.screenshot(),contentType:'image/png'});
});

test('fresh child chat opens files in the right pane without treating the child as a tool',async({page})=>{
 await page.evaluate(()=>BridgeWorkbench.open('child','local',{rootId:'parent',title:'侧边聊天'}));
 if(!await page.evaluate(()=>BridgeWorkbench.canSplit())){
  await expect(page.locator('#chat .wb-split-button')).toBeHidden();
  expect(await page.evaluate(()=>{BridgeWorkbench.split('child:child');BridgeWorkbench.toggleSplit();return BridgeWorkbench.splitMode;})).toBe(false);return;
 }
 await page.locator('#chat .wb-split-button').click();
 await expect(page.locator('#chat .wb-file-name')).toHaveText('photo.png');
 expect(await page.evaluate(()=>BridgeWorkbench.current.splitTab)).toBe('files');
 await page.evaluate(()=>BridgeWorkbench.split('child:child'));
 expect(await page.evaluate(()=>BridgeWorkbench.current.splitTab)).toBe('files');
 await expect(page.locator('#message')).toBeVisible();
});

for(const order of [['files','child:child','file:notes'],['file:notes','child:child','files']]){
 test('closing the split tool skips neighboring child tabs: '+order.join(', '),async({page})=>{
  test.skip(!await page.evaluate(()=>BridgeWorkbench.canSplit()),'Requires a wide split pane');
  await page.evaluate(order=>{
   const wb=BridgeWorkbench,s=wb.current;
   s.files=order.map(id=>({id,name:id,body:wb.node('div','','Tool '+id),...(id.startsWith('child:')?{chatId:'child'}:{})}));
   wb.split('files');
  },order);
  await page.locator('#chat .wb-tab[data-tab="files"] button[aria-label="关闭"]').click();
  expect(await page.evaluate(()=>({split:BridgeWorkbench.current.splitTab,chat:BridgeWorkbench.current.chatId}))).toEqual({split:'file:notes',chat:'parent'});
  await expect(page.locator('#chat .workbench-panel')).toHaveText('Tool file:notes');
  await page.locator('#chat .wb-tab[data-tab="file:notes"] button[aria-label="关闭"]').click();
  expect(await page.evaluate(()=>BridgeWorkbench.current.splitTab)).toBeNull();
  await expect(page.locator('#message')).toBeVisible();
  await expect(page.locator('#chat .workbench-panel')).toBeHidden();
 });
}

test('visible files render decoded thumbnails in the right split pane and narrow layout',async({page},testInfo)=>{
 await page.evaluate(()=>{const wb=BridgeWorkbench;wb.setThumbnails(true);if(wb.canSplit())wb.toggleSplit();else wb.files();});
 const image=page.locator('#chat .wb-file-icon .wb-thumbnail');
 await expect(image).toBeVisible();
 expect(await image.evaluate(node=>({width:node.naturalWidth,height:node.naturalHeight}))).toEqual({width:96,height:48});
 expect(await page.evaluate(()=>window.__workspaceReads.filter(url=>new URL(url,location.origin).pathname.endsWith('/preview')).length)).toBe(1);
 expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1)).toBe(true);
 await testInfo.attach('files-thumbnail',{body:await page.screenshot(),contentType:'image/png'});
});
});

test('desktop update cache and official version controls keep download and install separate in both languages',async({page},testInfo)=>{
 const root=path.resolve(__dirname,'../..'),errors=[];page.on('pageerror',error=>errors.push(error.message));
 await page.addInitScript(()=>{
  window.fixtureCacheCalls=[];window.fixtureVersionCalls=[];window.fixtureCancelDelete=true;window.fixtureInstalls=[];window.fixtureDownloads=[];
  window.fixtureEntries=[{id:'stable.zip',version:'2.2.2',platform:'darwin',arch:'arm64',format:'zip',size:1024,inUse:false},{id:'preview.zip',version:'2.2.2-preview.3',platform:'darwin',arch:'arm64',format:'zip',size:2048,inUse:true}];
  window.fixtureSnapshot={runtime:{running:false,portOccupied:false,supportsNotifications:true},preferences:{port:8787,lan:false,autoStart:false,connections:[]},auth:{mode:'password',username:'fixture'},notifications:{enabled:false,server:'https://ntfy.sh',topic:''},notificationStatus:{},watches:[],origins:[],urls:[],dataDir:'/fixture',credentialsAvailable:false,update:{state:'idle',current:'2.2.2',channel:'stable'}};
  const release=()=>({current:'2.2.2',platform:'darwin',arch:'arm64',releases:[{version:'2.2.2',channel:'stable',assets:[{id:'stable-zip',name:'Codex-Mobile-Bridge-2.2.2-arm64.zip',format:'zip',size:1024}]},{version:'2.2.2-preview.3',channel:'preview',assets:[{id:'preview-zip',name:'Codex-Mobile-Bridge-2.2.2-preview.3-arm64.zip',format:'zip',size:2048},{id:'preview-dmg',name:'Codex-Mobile-Bridge-2.2.2-preview.3-arm64.dmg',format:'dmg',size:3072}]}]});
  window.bridgeDesktop={platform:'darwin',language:async()=>'zh-CN',setLanguage:async value=>value,snapshot:async()=>structuredClone(fixtureSnapshot),logs:async()=>({text:''}),account:async()=>({visible:false}),transferSettings:async()=>({clickDownloadMiB:60}),
   updateCache:async body=>{fixtureCacheCalls.push(body);if(body.action==='delete'&&!fixtureCancelDelete)fixtureEntries=fixtureEntries.filter(entry=>!body.ids.includes(entry.id));return {entries:fixtureEntries,totalBytes:fixtureEntries.reduce((sum,entry)=>sum+entry.size,0),...(body.action==='delete'?fixtureCancelDelete?{cancelled:true}:{deleted:body.ids}:{})};},
   updateVersions:async body=>{fixtureVersionCalls.push(body);if(body.action==='list')return release();const item=release().releases.find(item=>item.assets.some(asset=>asset.id===body.id)),asset=item.assets.find(asset=>asset.id===body.id);fixtureSnapshot.update={state:'available',current:'2.2.2',selected:true,intent:'switch-version',version:item.version,candidateId:asset.id,format:asset.format,assetName:asset.name,manualInstall:asset.format==='dmg'};return fixtureSnapshot.update;},
   downloadUpdate:async body=>{fixtureDownloads.push(body);fixtureSnapshot.update={...fixtureSnapshot.update,state:'downloaded',path:'/fixture/cache/package.zip'};},installUpdate:async body=>{fixtureInstalls.push(body);},open:async()=>{throw Error('Unexpected external open');}};
 });
 // Retain production HTML, layout, translation and renderer; unrelated client panels
 // stay absent and every host call is served by the isolated bridge stub above.
 const omitted=new Set(['/desktop/features/clients/desktop-sessions.js','/desktop/features/clients/harness.js','/web/features/accounts/accounts.js','/web/features/accounts/client-accounts.js','/web/features/accounts/cli-access.js','/desktop/features/files/settings.js']);
 await page.route('**/*',async route=>{
  const filename=new URL(route.request().url()).pathname;
  if(filename==='/desktop/index.html')return route.fulfill({contentType:'text/html',body:readFileSync(path.join(root,'desktop/index.html'))});
  if(omitted.has(filename))return route.fulfill({contentType:'text/javascript',body:''});
  if(!filename.startsWith('/desktop/')&&!filename.startsWith('/web/'))return route.continue();
  const file=path.resolve(root,'.'+filename);if(!file.startsWith(root+path.sep))return route.abort();
  try{return route.fulfill({body:readFileSync(file),contentType:filename.endsWith('.js')?'text/javascript':filename.endsWith('.css')?'text/css':'image/png'});}catch{return route.abort();}
 });
 await page.setViewportSize({width:1200,height:950});await page.goto('/desktop/index.html');
 await expect(page.locator('#sidebar-status')).toHaveText('已停止');
 expect(await page.evaluate(()=>fixtureCacheCalls.length+fixtureVersionCalls.length)).toBe(0);
 await page.locator('[data-tab=advanced]').click();await page.locator('[data-maintenance-tab=updates]').click();
 await expect(page.locator('.update-cache-entry')).toHaveCount(2);
 await expect(page.locator('#update-cache-summary')).toHaveText('2 个更新包 · 3 KiB');
 await expect(page.locator('[data-update-cache-id="preview.zip"]')).toBeDisabled();
 await expect(page.locator('.update-cache-in-use')).toHaveText('使用中');
 await page.locator('#update-cache-all').check();await expect(page.locator('#update-cache-delete')).toBeEnabled();
 await page.locator('#update-cache-delete').click();await expect(page.locator('#update-cache-state')).toHaveText('已取消删除，缓存已保留。');
 await expect(page.locator('[data-update-cache-id="stable.zip"]')).toBeChecked();
 await page.locator('#language').selectOption('en');
 await expect(page.locator('#update-cache')).toBeVisible();await expect(page.locator('#update-cache h2')).toHaveText('Download cache');
 await expect(page.locator('#update-versions .update-version-fields label > span')).toHaveText(['Release channel','Version','Package format']);
 await expect(page.locator('.update-cache-in-use')).toHaveText('In use');
 await expect(page.locator('#update-cache-state')).toHaveText('Deletion cancelled. Downloaded packages were kept.');
 await page.locator('#update-versions-version').selectOption('2.2.2-preview.3');await expect(page.locator('#update-versions-download')).toBeEnabled();
 expect(await page.evaluate(()=>fixtureDownloads.length+fixtureInstalls.length)).toBe(0);
 await page.locator('#update-versions-download').click();await expect(page.locator('#update-state')).toContainText('current version is still running');
 expect(await page.evaluate(()=>fixtureDownloads.length)).toBe(1);expect(await page.evaluate(()=>fixtureInstalls.length)).toBe(0);
 await page.locator('#update-versions-install').click();expect(await page.evaluate(()=>fixtureInstalls.map(call=>call.candidateId))).toEqual(['preview-zip']);
 await page.locator('#update-versions-asset').selectOption('preview-dmg');await expect(page.locator('#update-versions-install')).toHaveText('Download and open installer');
 await page.locator('#update-versions-version').selectOption('2.2.2');await expect(page.locator('#update-versions-install')).toHaveText('Switch version and restart');
 await page.locator('#update-versions-install').click();expect(await page.evaluate(()=>fixtureInstalls.map(call=>call.candidateId))).toEqual(['preview-zip','stable-zip']);
 await page.evaluate(()=>{fixtureSnapshot.update.state='downloading';render(fixtureSnapshot);});
 await expect(page.locator('#update-cache-delete')).toBeDisabled();await expect(page.locator('[data-update-cache-id="stable.zip"]')).toBeDisabled();
 await page.evaluate(()=>{fixtureSnapshot.update.state='error';render(fixtureSnapshot);fixtureCancelDelete=false;});
 await expect(page.locator('#update-cache-delete')).toBeEnabled();await page.locator('#update-cache-delete').click();await expect(page.locator('.update-cache-entry')).toHaveCount(1);
 await expect(page.locator('#update-cache-state')).toHaveText('Selected downloaded packages were deleted.');
 for(const width of [1200,820,700]){
  await page.setViewportSize({width,height:950});
  const geometry=await page.locator('#update-cache').evaluate(node=>{const article=node.getBoundingClientRect(),toolbar=node.querySelector('.update-cache-toolbar').getBoundingClientRect(),check=node.querySelector('.update-cache-toolbar label').getBoundingClientRect(),actions=node.querySelector('.update-cache-toolbar .actions').getBoundingClientRect();return {fits:node.scrollWidth<=node.clientWidth+1&&toolbar.right<=article.right,overflow:document.documentElement.scrollWidth>innerWidth+1,sameRow:Math.abs(check.y+check.height/2-actions.y-actions.height/2)<2};});
  expect(geometry).toEqual({fits:true,overflow:false,sameRow:true});
  const versionFits=await page.locator('#update-versions').evaluate(node=>node.scrollWidth<=node.clientWidth+1);expect(versionFits).toBe(true);
  await testInfo.attach('desktop-updates-'+width,{body:await page.screenshot({fullPage:true}),contentType:'image/png'});
 }
 await page.evaluate(()=>{fixtureEntries=[];});await page.locator('#update-cache-refresh').click();await expect(page.locator('#update-cache-state')).toHaveText('No downloaded packages.');
 await expect(page.locator('#update-cache-all')).toBeDisabled();await expect(page.locator('#update-cache-delete')).toBeDisabled();
 await expect(page.getByLabel('Theme',{exact:true})).toBeVisible();
 await expect(page.locator('#appearance option')).toHaveText(['System','Light','Dark']);
 await page.evaluate(()=>{fixtureSnapshot.update.canInstall=false;render(fixtureSnapshot);});
 await expect(page.locator('#update-versions-install')).toBeHidden();await expect(page.locator('#install-update')).toBeHidden();
 await expect(page.locator('#update-versions-download')).toBeEnabled();
 await expect(page.locator('#update-state')).toContainText('Test app supports downloads');
 expect(errors).toEqual([]);
});

test('native connection section remains visible outside reminders on desktop and remote accounts',async({page})=>{
 await ready(page,'session-menu');await page.evaluate(()=>BridgeFeatures.load('accounts'));
 for(const desktop of [true,false]){
  await page.evaluate(desktop=>{
   const root=document.createElement('div');root.id='standalone-native-fixture';root.style.cssText='position:fixed;inset:10px;overflow:auto;background:white;z-index:9999';document.body.append(root);
   const value={accounts:[],current:{status:'ready',kind:'signedOut'},switch:{phase:'complete'},desktopRuntime:{supported:true,configured:true},canManageDesktop:true};
   const panel=new AccountsPanel({root,desktop,read:async()=>value,request:async()=>{throw Error('Unexpected write');}});panel.accept(value);panel.tools.open=false;
   window.standaloneNativePanel=panel;
  },desktop);
  await expect(page.locator('#standalone-native-fixture .accounts-native-runtime')).toBeVisible();
  expect(await page.locator('#standalone-native-fixture .accounts-native-runtime').evaluate(node=>node.parentElement.firstElementChild===node&&!node.closest('details'))).toBe(true);
  await expect(page.locator('#standalone-native-fixture .accounts-native-runtime button').first()).toBeVisible();
  await page.evaluate(()=>{standaloneNativePanel.clear();document.getElementById('standalone-native-fixture').remove();});
 }
});


test('official account subscription and quota pools keep compact spacing on web and desktop',async({page,baseURL})=>{
 await ready(page,'session-menu');await page.evaluate(()=>BridgeFeatures.load('accounts'));
 for(const desktop of [false,true]){
  if(desktop){const url=baseURL+'/__fixture_account_desktop.css';await page.route(url,route=>route.fulfill({path:path.resolve(__dirname,'../../desktop/shell/style.css'),contentType:'text/css'}));await page.addStyleTag({url});}
  await page.evaluate(desktop=>{
   const root=document.createElement('div');root.id='account-spacing-regression';root.style.cssText='position:fixed;inset:8px;overflow:auto;background:var(--page);padding:12px;z-index:99999';document.body.append(root);
   const now=Date.now()/1000,usage={status:'ready',updatedAt:now,subscription:{periodEndsAt:now+86400,source:'online'},limits:[{id:'codex',name:'Codex',windows:[{windowDurationMins:300,remainingPercent:75,resetsAt:now+3600}]}],resetCredits:{availableCount:0}};
   const value={activeId:'official',accounts:[{id:'official',kind:'chatgpt',name:'Official',email:'account@example.invalid',details:{usage}}],current:{kind:'chatgpt',id:'official',status:'ready'},switch:{phase:'complete'}};window.spacingRegression=new AccountsPanel({root,desktop,read:async()=>value,request:async()=>value});spacingRegression.accept(value);
  },desktop);
  const root=page.locator('#account-spacing-regression');
  const gap=()=>root.evaluate(node=>node.querySelector('.quota-pool').getBoundingClientRect().top-node.querySelector('.account-subscription-info').getBoundingClientRect().bottom);
  expect(await gap()).toBeGreaterThanOrEqual(4);expect(await gap()).toBeLessThanOrEqual(12);
  await root.locator('.account-subscription-info').click();await expect(root.locator('.account-subscription-note')).toBeVisible();
  await root.locator('.account-subscription-info').click();await expect(root.locator('.account-subscription-note')).toBeHidden();expect(await gap()).toBeLessThanOrEqual(12);
  expect(await root.evaluate(node=>node.scrollWidth<=node.clientWidth)).toBe(true);
  await page.evaluate(()=>{spacingRegression.clear();document.getElementById('account-spacing-regression').remove();});
 }
});
