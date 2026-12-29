// Real renderers and layout, synthetic messages only; no native client is used.
async function runChatReadingStateChecks(){
  await BridgeFeatures.load('chat');
  const checks=[],frame=()=>new Promise(requestAnimationFrame);
  const check=(value,label)=>{if(!value)throw Error(label);checks.push(label);};
  const longText=Array.from({length:140},(_,i)=>'Reading line '+i+' — keep this position.').join('\n');
  for(const provider of ['deepseek','claude','codex']){
    const root=document.createElement('div');root.className='app';
    root.style.cssText='position:fixed;inset:0;background:var(--bg);z-index:20';document.body.append(root);
    let view,timeline,sequence=0,current=[];
    const row=(id,order,role='assistant',text=longText)=>({id,order,role,text,version:'v1'});
    let rows=[row('before',0),row('thought',1,'activity',longText),row('tool',2,'activity'),row('after',3)];
    const detail=messages=>({connected:true,session:{id:'reading',title:'Reading fixture',status:'idle',capabilities:{}},messages,files:[]});
    let apply,getNode,viewport,container;
    if(provider==='codex'){
      viewport=document.createElement('div');viewport.style.cssText='height:100%;overflow:auto';container=document.createElement('div');viewport.append(container);root.append(viewport);
      const older=document.createElement('button'),newer=document.createElement('button');root.append(older,newer);
      timeline=new ChatTimeline({url:action=>'/synthetic/'+action+'?',elements:{viewport,container,older,newer},
        renderMeta(){},renderText:(node,text)=>node.textContent=text,status(){},request:async url=>{
          const key=new URL(url,location.origin).searchParams.get('key').split('.').at(-1),message=current.find(row=>row.id===key);
          return {key,version:message.version,text:message.text,next:null,offset:0};
        }});
      apply=(messages,reset=false)=>{current=messages;timeline.apply({epoch:'reading',sequence:++sequence,meta:{requests:[]},files:[],hasMore:false,
        rows:messages.map(message=>({...message,key:message.id,role:message.role==='reasoning'?'activity':message.role,kind:message.role}))},reset);};
      getNode=id=>timeline.nodes.get(id).node;apply(rows,true);
    }else{
      const select=document.createElement('select');for(const id of ['codex','claude','deepseek'])select.add(new Option(id,id));
      view=new DesktopSessionsView({root,select,notify(){},onSelect(){},csrf:()=>'',onUnauthorized(){},request:async(url,body)=>{
        if(body)throw Error('Unexpected write');
        if(url.includes('/detail'))return detail(rows);
        if(url.includes('/workspace'))return {entries:[],total:0,project:'/synthetic'};
        return {sessions:[detail(rows).session]};
      }});
      await view.choose(provider);await view.open('reading');clearTimeout(view.timer);
      apply=messages=>view.applyDetail(detail(messages));getNode=id=>view.messageNodes.get(id).node;
      viewport=container=view.messages;
    }
    try{
      const positions={thought:210,tool:330};
      for(const id of Object.keys(positions)){
        const node=getNode(id);
        node.open=true;
      }
      await frame();await frame();
      for(const [id,top] of Object.entries(positions)){
        const body=getNode(id).querySelector('.activity-body');body.scrollTop=top;
        check(body.scrollTop===top,provider+' '+id+' is independently scrollable');
      }
      viewport.scrollTop=140;await frame();
      const outerTop=viewport.scrollTop,original=getNode('tool');
      const mutations=[];const observer=new MutationObserver(records=>mutations.push(...records));observer.observe(container,{childList:true});
      for(let i=0;i<3;i++)apply(rows);
      await frame();observer.disconnect();
      check(!mutations.length,provider+' unchanged refresh does not detach any message');
      check(getNode('tool')===original,provider+' unchanged message identity is stable');
      check(Math.abs(viewport.scrollTop-outerTop)<2,provider+' unchanged refresh retains outer reading position');
      const retained=label=>{for(const [id,top] of Object.entries(positions)){
        const node=getNode(id);check(node.open&&node.querySelector('.activity-body').scrollTop===top,provider+' '+label+' retains '+id+' expansion and inner position');
      }};
      retained('unchanged refresh');
      rows=[...rows,row('newer',4)];apply(rows);await frame();retained('appending a reply');
      rows=[row('older',-1),...rows];apply(rows);await frame();retained('prepending history');
      rows=rows.map(message=>message.id==='tool'?{...message,order:.5}:message).sort((a,b)=>a.order-b.order);
      apply(rows);await frame();await frame();retained('reordering rows');
      if(view){rows=rows.filter(message=>message.id!=='before');apply(rows);await frame();retained('removing a different row');}
      rows=rows.map(message=>message.id==='tool'?{...message,text:message.text+'\nNew activity line',version:'v2'}:message);
      apply(rows);await frame();await frame();retained('growing an expanded activity');
      check(getNode('tool').textContent.includes('New activity line'),provider+' updated activity is rendered');
      if(view){
        view.applyDetail({...detail(rows),files:[{id:'new-file',path:'example.md',reference:'example.md'}]});
      }else{
        rows=rows.map(message=>message.id==='tool'?{...message,status:'completed'}:message);apply(rows);
      }
      await frame();await frame();retained('metadata refresh');
      rows=rows.map(message=>message.id==='tool'?{...message,text:'Short activity',version:'v3'}:message);
      apply(rows);await frame();await frame();
      check(getNode('tool').open&&getNode('tool').querySelector('.activity-body').scrollTop===0,provider+' shrinking activity clamps to its actual range');
      if(view){view.prepareChat('different-chat');apply(rows);}else apply(rows,true);
      await frame();check(!getNode('tool').open&&getNode('tool').querySelector('.activity-body').scrollTop===0,provider+' new conversation does not inherit expansion or scroll');
      const start=1700000000000;
      rows=[row('turn-user',0,'user','First task'),row('turn-tool',1,'activity','Tool result'),row('turn-answer',2,'assistant','Final answer')]
        .map(message=>({...message,turnId:'native-first',turnStatus:'inProgress',turnStartedAt:start}));
      apply(rows,true);await frame();
      check(root.querySelector('.chat-turn-completion')?.disabled===true&&!getNode('turn-tool').classList.contains('chat-process-collapsed'),provider+' running task keeps its process visible');
      if(timeline)timeline.jumpBottom();
      else{viewport.scrollTop=viewport.scrollHeight;view.reading={top:viewport.scrollTop,following:true};}
      rows=rows.map(message=>({...message,turnStatus:'completed',turnCompletedAt:start+125000,...(message.id==='turn-answer'?{phase:'final_answer'}:{})}));
      apply(rows);await frame();
      const footer=root.querySelector('.chat-turn-completion');
      check(footer?.textContent===BridgeI18n.t('已完成，用时 {minutes} 分钟 {seconds} 秒').replace('{minutes}',2).replace('{seconds}',5)+' ▾',provider+' completion uses the native 125 second interval');
      check(footer.nextElementSibling===getNode('turn-tool'),provider+' completion is a flat control before the process');
      check(getNode('turn-tool').classList.contains('chat-process-collapsed')&&!getNode('turn-answer').classList.contains('chat-process-collapsed'),provider+' only process collapses after native success');
      footer.click();
      check(!getNode('turn-tool').classList.contains('chat-process-collapsed')&&footer.getAttribute('aria-expanded')==='true',provider+' manual expansion reveals the same process node');
      const language=BridgeI18n.language();BridgeI18n.setLanguage('en');timeline?.relabel();view?.relabel();
      check(root.querySelector('.chat-turn-completion').textContent==='Completed in 2 min 5 sec ▴',provider+' completion translates without changing native clocks');
      BridgeI18n.setLanguage(language);timeline?.relabel();view?.relabel();
      apply(rows);await frame();
      check(root.querySelectorAll('.chat-turn-completion').length===1&&root.querySelector('.chat-turn-completion')===footer,provider+' repeated refresh reuses exactly one footer');
      check(!getNode('turn-tool').classList.contains('chat-process-collapsed'),provider+' refresh preserves manual expansion');
      rows=[...rows,{...row('partial-history',3,'assistant','Older task without start'),turnId:'native-second',turnStatus:'completed',turnCompletedAt:start+500000}];
      apply(rows);await frame();
      check(root.querySelectorAll('.chat-turn-completion').length===1&&root.querySelector('.chat-turn-completion')===footer,provider+' a completed turn without steps does not add a footer');
      if(timeline){timeline.setVisibility({showProcess:false});timeline.setVisibility({showProcess:true});check(root.querySelectorAll('.chat-turn-completion').length===1,provider+' process visibility preserves completion metadata');}
    }finally{view?.clear();timeline?.dispose();root.remove();}
  }
  return {width:innerWidth,passed:checks.length,checks};
}

// 원본 ID 연결 메타데이터를 사용하는 실제 타임라인에서 표시 전환을 검사한다.
async function runToolReviewStatusChecks(){
  await BridgeFeatures.load('chat');
  const checks=[],check=(value,label)=>{if(!value)throw Error(label);checks.push(label);},frame=()=>new Promise(requestAnimationFrame);
  const until=async fn=>{const end=performance.now()+3000;while(!fn()){if(performance.now()>end)throw Error('Review fixture did not settle');await frame();}};
  const root=document.createElement('div');root.id='tool-review-fixture';root.style.cssText='position:fixed;inset:16px;z-index:30;background:var(--page);padding:8px;overflow:auto;box-sizing:border-box';document.body.append(root);
  const viewport=document.createElement('div'),container=document.createElement('div'),older=document.createElement('button'),newer=document.createElement('button');viewport.style.cssText='height:100%;max-width:760px;margin:auto;overflow:auto';viewport.append(container);root.append(viewport,older,newer);
  const command='git status --short '+('long-argument '.repeat(30));let sequence=0,reads=0,writes=0;
  let current={key:'tool-a',order:1,turnId:'turn-a',kind:'commandExecution',role:'activity',title:'명령을 실행하다',text:command,truncated:true,status:'inProgress',version:'v1',approvalReview:{id:'review-a',status:'inProgress'}};
  const review={key:'review-a',order:2,turnId:'turn-a',kind:'automaticApprovalReview',role:'activity',reviewLinked:true,approvalReview:{id:'review-a',status:'inProgress'},version:'v1',text:'review rationale'};
  const companion={key:'tool-b',order:3,turnId:'turn-a',kind:'mcpToolCall',role:'activity',title:'functions.read',text:'{}',status:'completed',success:true,version:'v1'};
  const timeline=new ChatTimeline({url:action=>'/review-fixture/'+action+'?',elements:{viewport,container,older,newer},renderMeta(){},renderText:(node,text)=>node.textContent=text,status(){},request:async(url,body)=>{
    if(body!==undefined){writes++;throw Error('Unexpected write');}if(!url.includes('/detail'))throw Error('Unexpected read');reads++;
    return {key:current.key,version:current.version,offset:0,next:null,text:current.text+'\n\n{"automaticApprovalReviews":[{"status":"denied","rationale":"Requires explicit authorization"}]}',files:[]};
  }});
  const node=()=>timeline.nodes.get('tool-a').node,heading=()=>node().firstElementChild;
  const apply=(strictReviewActive=false)=>{const reset=sequence===0;timeline.apply({epoch:'review-ui',sequence:++sequence,rows:[
    {key:'progress',order:0,role:'assistant',kind:'agentMessage',phase:'commentary',text:'검토 중인 도구와 실행 결과를 확인하고 있습니다.',version:'v1'},current,{...review,approvalReview:current.approvalReview},companion,
  ],meta:{requests:[],strictReviewActive},files:[],hasMore:false},reset);};
  const language=BridgeI18n.language();
  try{
    BridgeI18n.setLanguage('ko');apply();await frame();
    const group=container.querySelector('.activity-group');group.firstElementChild.click();await frame();await frame();
    check(!container.querySelector('[data-key="review-a"]')&&heading().querySelector('.activity-state').textContent==='ㆍ자동 검토 중','review progress is attached to its tool without a duplicate timeline row');
    apply(true);await frame();
    const status=()=>viewport.querySelector('[role="status"]'),notice=status(),announcement=notice.firstChild;
    check(notice.getAttribute('aria-live')==='polite'&&notice.textContent==='이 요청은 추가 안전 검사가 필요하여 시간이 더 걸릴 수 있습니다.','active additional checks use the official Korean status');
    apply(true);
    check(viewport.querySelectorAll('[role="status"]').length===1&&status().firstChild===announcement,'repeated updates retain a single announcement without reading it again');
    const bounds=notice.getBoundingClientRect(),pane=viewport.getBoundingClientRect();
    check(bounds.height>0&&bounds.left>=pane.left&&bounds.right<=pane.right+1,'the notice fits the current chat width');
    for(const [lang,message] of [['en','This request requires additional safety checks, which can take extra time.'],['zh','此请求需要额外的安全检查，可能需要更多时间。']]){
      BridgeI18n.setLanguage(lang);timeline.relabel();check(status()===notice&&notice.textContent===message,'live notice follows '+lang);
    }
    BridgeI18n.setLanguage('ko');timeline.relabel();
    const metaOnly=(seq,active)=>({epoch:'review-ui',sequence:seq,rows:[],meta:{requests:[],strictReviewActive:active},files:[]});
    timeline.apply(metaOnly(++sequence,false));
    check(!status()&&heading().textContent.includes('자동 검토 중'),'a metadata-only update removes the notice and preserves the tool review');
    timeline.apply(metaOnly(sequence-1,true),false,true);
    check(!status(),'older history cannot restore the notice');
    check(reads===0&&writes===0,'rendering a review or opening its group does not fetch output or approve an action');
    root.style.width='320px';await frame();
    const caption=heading().querySelector('.activity-caption'),badge=heading().querySelector('.activity-state');
    check(caption.scrollWidth>caption.clientWidth&&badge.getBoundingClientRect().right<=heading().getBoundingClientRect().right+1&&badge.getBoundingClientRect().width>20,'a long command truncates its caption while leaving review status visible at 320px');
    check(heading().getBoundingClientRect().height<=31,'tool and review status remain on one line');root.style.width='';
    current={...current,status:undefined,version:'v2',approvalReview:{id:'review-a',status:'approved'}};apply();await frame();
    check(heading().querySelector('.activity-state').hidden&&!heading().textContent.includes('자동 검토'),'approval removes the review badge and retains the tool caption');
    check(node().dataset.execution==='','review approval does not invent execution success');
    current={...current,status:'inProgress',version:'v3'};apply();await frame();check(heading().textContent.endsWith('ㆍ실행 중'),'actual execution progress appears independently after approval');
    current={...current,status:'completed',exitCode:0,version:'v4'};apply();await frame();
    check(node().dataset.execution==='succeeded'&&heading().querySelector('.activity-state').hidden&&heading().getAttribute('aria-label').includes('실행 완료'),'exit code zero shows successful execution without an approval label');
    current={...current,exitCode:2,version:'v5'};apply();await frame();check(heading().textContent.endsWith('ㆍ실행 실패')&&node().dataset.execution==='failed','an approved command can still fail during execution');
    current={...current,status:'declined',exitCode:null,version:'v6',approvalReview:{id:'review-a',status:'denied'}};apply();await frame();
    check(node().parentNode===container&&heading().textContent.endsWith('ㆍ거부됨'),'denial remains visible on the real tool outside collapsed groups');
    heading().click();await until(()=>reads===1&&node().querySelector('.activity-body').textContent.includes('Requires explicit authorization'));
    check(!container.querySelector('[data-key="review-a"]')&&reads===1&&writes===0,'denial reason is available through the existing paged detail read without an approval write');
    for(const [lang,label]of [['en','Denied'],['zh','已拒绝'],['ko','거부됨']]){
      BridgeI18n.setLanguage(lang);timeline.relabel();check(heading().querySelector('.activity-state').textContent==='ㆍ'+label&&heading().querySelector('.activity-caption').textContent===command.trim(),'review badge follows '+lang+' while literal command text is retained');
    }
    current={...current,status:'interrupted',version:'v7',approvalReview:{id:'review-a',status:'aborted'}};apply();await frame();check(heading().textContent.includes('검토 중단됨')&&heading().textContent.includes('중지됨'),'interrupted review and tool execution are distinguished');
    current={...current,status:undefined,version:'v8',approvalReview:{id:'review-a',status:'timedOut'}};apply();await frame();check(heading().textContent.endsWith('ㆍ검토 시간 초과'),'a review timeout is not presented as approval or execution success');
    current={...current,status:'declined',version:'v9',approvalReview:{id:'review-a',status:'denied'}};apply();await frame();
    timeline.apply(metaOnly(++sequence,true),true,false,true);
    check(!status(),'a cached page never displays a live review notice');
    apply(true);
    let offline=true;
    timeline.read=async()=>{if(offline)throw Error('offline fixture');return metaOnly(++sequence,true);};
    timeline.pause=async()=>{
      if(offline){
        timeline.relabel();check(!status(),'disconnect and language refresh clear the last live notice');
        offline=false;
      }else timeline.abort.abort();
    };
    await timeline.updates();
    check(!!status(),'reconnection can show the current live notice again');
    timeline.dispose();
    check(!status(),'leaving the chat removes its notice');
    return {width:innerWidth,passed:checks.length,checks};
  }finally{BridgeI18n.setLanguage(language);timeline.dispose();}
}

// 실제 타임라인·CSS를 사용하고 명령 실행 없이 메모리의 상세 응답만 읽는다.
async function runChatActivityGroupChecks(){
  await BridgeFeatures.load('chat');
  const checks=[],frame=()=>new Promise(requestAnimationFrame),check=(value,label)=>{if(!value)throw Error(label);checks.push(label);};
  const until=async fn=>{const end=performance.now()+3000;while(!fn()){if(performance.now()>end)throw Error('Timed out waiting for activity details');await frame();}};
  const root=document.createElement('div');root.id='activity-group-fixture';root.style.cssText='position:fixed;inset:0;z-index:30;background:var(--page);padding:16px;box-sizing:border-box';document.body.append(root);
  const viewport=document.createElement('div');viewport.style.cssText='height:100%;max-width:760px;margin:auto;overflow:auto;overflow-anchor:none';
  const container=document.createElement('div'),older=document.createElement('button'),newer=document.createElement('button');viewport.append(container);root.append(viewport,older,newer);
  let sequence=0,rows=[],reads=[];
  const source=(key,order,kind='commandExecution',text='python3 -B scripts/check-boundaries.py',extra={})=>({key,order,kind,role:'activity',title:kind==='commandExecution'?'명령을 실행하다':kind==='fileChange'?'파일 변경':kind,turnId:'turn-a',version:'v1',text,...extra});
  rows=[
    source('progress',0,'agentMessage','언어 설정과 도구줄을 확인하고 있습니다.',{role:'assistant',phase:'commentary'}),
    source('cmd1',1,'commandExecution','git status --short\nprintf second-line',{truncated:true}),
    source('cmd2',2,'commandExecution','npm test -- '+('long-command-argument '.repeat(20)),{truncated:true}),
    source('patch',3,'fileChange','web/features/chat/timeline.js\n+ grouped activity'),
    source('web',4,'webSearch','{"query":"activity grouping"}'),
    source('next-progress',5,'agentMessage','수정을 적용했고 모바일 화면을 확인하고 있습니다.',{role:'assistant',phase:'commentary'}),
    source('single',6),source('image',7,'imageView','Image preview'),source('cmd3',8),
    source('cmd4',9,'commandExecution',"printf '<img src=x onerror=alert(1)>'\nprintf second"),
    source('denied',10,'automaticApprovalReview','A request was declined',{status:'denied'}),
    source('error',11,'error','Synthetic system error',{role:'error'}),
    source('other-turn',12,'commandExecution','git diff --stat',{turnId:'turn-b'}),
    source('final',13,'agentMessage','실행 기록을 확인했습니다.',{role:'assistant',phase:'final_answer',turnId:'turn-b'}),
  ];
  const timeline=new ChatTimeline({url:action=>'/synthetic/'+action+'?',elements:{viewport,container,older,newer},
    renderMeta(){},renderText:(node,text)=>node.textContent=text,status(){},request:async(url,body)=>{
      if(body!==undefined)throw Error('Unexpected write');const path=new URL(url,location.origin);if(!path.pathname.endsWith('/detail'))throw Error('Unexpected read');
      const key=path.searchParams.get('key').slice('groups.'.length),row=rows.find(row=>row.key===key);reads.push(key);
      return {key,version:row.version,offset:0,text:row.text+'\n\n'+Array.from({length:200},(_,i)=>'Output line '+i).join('\n'),next:null,files:[]};
    }});
  const apply=(items=rows,reset=false,history=false)=>timeline.apply({epoch:'groups',sequence:++sequence,rows:items,meta:{requests:[{id:'pending'}]},files:[],hasMore:false},reset,history);
  const groups=()=>[...container.querySelectorAll(':scope > .activity-group')],node=key=>timeline.nodes.get(key).node;
  const language=BridgeI18n.language();
  try{
    BridgeI18n.setLanguage('ko');apply(rows,true);await frame();await frame();
    const group=groups()[0],summary=group.firstElementChild;
    check(groups().length===2&&!groups().some(group=>group.open),'activity runs are grouped and initially collapsed');
    check(summary.textContent==='명령을 실행함 · 파일 변경 · 웹 검색4','mixed activity header summarizes kinds once');
    check(node('progress').parentNode===container&&node('next-progress').parentNode===container&&node('final').parentNode===container,'commentary and final text remain outside activity groups');
    for(const key of ['single','image','denied','error','other-turn'])check(node(key).parentNode===container,key+' is an independent boundary');
    check(timeline.pendingRequests&&reads.length===0,'approval metadata remains available without eagerly loading activity output');
    summary.click();await frame();await frame();
    check(group.open&&reads.length===0,'opening a group shows rows without fetching their output');
    check(node('cmd1').firstElementChild.textContent==='git status --short','nested command shows only its first line');
    check(node('cmd4').firstElementChild.textContent==="printf '<img src=x onerror=alert(1)>'"&&!node('cmd4').firstElementChild.querySelector('img'),'command labels remain literal and cannot inject HTML');
    check([...group.lastElementChild.children].map(n=>n.dataset.key).join(',')==='cmd1,cmd2,patch,web','mixed activity preserves source order');
    node('cmd1').firstElementChild.click();await until(()=>reads.length===1&&node('cmd1').querySelector('.activity-body').textContent.includes('Output line 199'));
    let body=node('cmd1').querySelector('.activity-body');body.scrollTop=230;
    const original=node('cmd1');
    check(body.scrollTop===230&&node('cmd1').textContent.includes('printf second-line'),'individual expansion loads the full command and scrollable output');
    const mutations=[],observer=new MutationObserver(records=>mutations.push(...records));observer.observe(container,{childList:true});apply();apply();await frame();observer.disconnect();
    check(!mutations.length&&groups()[0]===group&&node('cmd1')===original,'unchanged refresh keeps group and row nodes attached');
    check(node('cmd1').open&&body.scrollTop===230&&reads.length===1,'refresh preserves inner reading position without duplicate detail requests');
    const updated={...rows.find(row=>row.key==='cmd2'),status:'inProgress'};rows=rows.map(row=>row.key===updated.key?updated:row);apply([updated]);await frame();
    check(groups()[0]===group&&group.open&&summary.textContent.includes('진행 중'),'live status updates keep the group open and report active work');
    check(node('cmd1').open&&body.scrollTop===230&&reads.length===1,'updating another activity preserves the expanded command');
    const earlier=source('earlier',.5,'commandExecution','git diff --check');rows.push(earlier);apply([earlier],false,true);await frame();
    check(groups()[0]===group&&group.open&&group.lastElementChild.firstElementChild===node('earlier'),'history extends the existing group instead of replacing it');
    check(node('cmd1').open&&body.scrollTop===230,'history extension preserves inner output scrolling');
    summary.click();await frame();
    const freshCommand={...rows.find(row=>row.key==='cmd1'),version:'v2',text:'git status --short\nprintf updated-second-line'};
    rows=rows.map(row=>row.key===freshCommand.key?freshCommand:row);apply([freshCommand]);await frame();await frame();
    check(!group.open&&node('cmd1').open&&reads.length===1,'a collapsed group keeps individual disclosure state without fetching changed hidden output');
    summary.click();await until(()=>reads.length===2&&node('cmd1').querySelector('.activity-body').textContent.includes('updated-second-line'));
    body=node('cmd1').querySelector('.activity-body');body.scrollTop=230;
    check(group.open&&node('cmd1').open&&reads.length===2,'revealing an already expanded command reads its latest output once');
    node('cmd1').open=false;await frame();
    viewport.scrollTop+=node('cmd2').getBoundingClientRect().top-viewport.getBoundingClientRect().top+2;timeline.following=false;
    const anchor=timeline.capture(),anchorNode=timeline.nodes.get(anchor.key)?.node||timeline.activityGroups.anchorNode(anchor.key);
    const offset=anchorNode.getBoundingClientRect().top-viewport.getBoundingClientRect().top;
    const backfill=source('backfill',.25,'commandExecution','git log -1');rows.push(backfill);apply([backfill],false,true);await frame();
    check(Math.abs(anchorNode.getBoundingClientRect().top-viewport.getBoundingClientRect().top-offset)<2,'prepending inside a group retains the visible row and pixel offset');
    timeline.setVisibility({showProcess:false});await frame();check(groups().every(group=>group.hidden)&&!node('final').hidden&&!node('error').hidden,'activity filter hides groups while replies and errors remain visible');
    timeline.setVisibility({showProcess:true});await frame();check(!group.hidden&&group.open,'restoring activity retains group expansion');
    for(const [lang,label]of [['en','Ran commands'],['zh','已运行命令'],['ko','명령을 실행함']]){
      BridgeI18n.setLanguage(lang);timeline.relabel();
      check(summary.textContent.startsWith(label)&&node('cmd1').firstElementChild.textContent==='git status --short'&&group.open,'language '+lang+' updates group labels without translating commands or closing them');
    }
    root.style.width='320px';viewport.scrollTop=0;await frame();
    const heading=node('cmd2').firstElementChild,rect=heading.getBoundingClientRect();
    const commandCaption=heading.querySelector('.activity-caption');
    check(getComputedStyle(heading).whiteSpace==='nowrap'&&rect.height<=31&&commandCaption.scrollWidth>commandCaption.clientWidth,'long command labels stay on one truncated line at 320px');
    check(container.scrollWidth<=container.clientWidth+1,'activity groups do not overflow the narrow conversation');
    // 기존 묶음의 첫 키보다 앞에 기록이 붙은 뒤 설명이 중간에 나타나도
    // 두 묶음의 키와 펼침 상태가 서로 섞이지 않아야 한다.
    apply([source('late-commentary',.75,'agentMessage','이 구간의 검사 결과를 정리하고 있습니다.',{role:'assistant',phase:'commentary'})]);await frame();
    check(groups().length===3&&new Set(groups().map(group=>group.dataset.key)).size===3,'splitting an extended group keeps unique stable group keys');
    check(node('cmd1').parentNode.parentNode.open&&node('late-commentary').parentNode===container,'a late commentary splits activity without hiding the previously expanded list');
    check(container.querySelectorAll('[data-key="cmd1"]').length===1,'group splitting never duplicates a command');
    root.style.width='';apply(rows,true);await frame();check(groups().every(group=>!group.open)&&!node('cmd1').open,'a new timeline does not inherit disclosure state from the previous one');
    groups()[0].firstElementChild.click();await frame();viewport.scrollTop=0;
    return {width:innerWidth,passed:checks.length,checks};
  }finally{BridgeI18n.setLanguage(language);timeline.dispose();}
}

// 명령 기록을 닫은 뒤 겹치지 않는 최신 페이지가 도착하거나 이미 보류된 상황을 검사한다.
async function runRefreshPositionChecks(){
  await BridgeFeatures.load('chat');
  const checks=[],frame=()=>new Promise(requestAnimationFrame);
  const settle=async()=>{await frame();await frame();await frame();};
  const viewport=document.createElement('div'),container=document.createElement('div');
  const elements={viewport,container,older:document.createElement('button'),newer:document.createElement('button')};
  viewport.style.cssText='position:fixed;inset:1rem 1rem auto;height:330px;overflow:auto;overflow-anchor:none';
  viewport.append(container);document.body.append(viewport);
  const request=async()=>{throw Error('Unexpected network request');};
  const timeline=new ChatTimeline({elements,request,url:()=>'/fixture?',syncTarget:{url:'/fixture',request},renderMeta(){},status(){},
    renderText:(body,text)=>{
      if(text!=='gallery'){body.textContent=text;return;}
      const image=document.createElement('img');image.style.cssText='display:block;height:90px;width:90px';
      body.append(image);
      for(let i=0;i<15;i++){
        const p=document.createElement('p');p.textContent='Paragraph '+i;body.append(p);
      }
    }});
  const row=i=>({key:'r'+i,turnId:'t'+i,kind:'agentMessage',role:'assistant',text:i===9?'gallery':'Message '+i,version:'v1'});
  let rows=Array.from({length:18},(_,i)=>row(i)),revision=0;
  const paint=(deleted=[])=>timeline.sync.mergeRecent({sourceVersion:'s'+(++revision),index:rows,rows,deleted,before:null,hasMore:false,meta:{requests:[]}});
  const node=i=>timeline.nodes.get('r'+i).node;
  const offset=element=>element.getBoundingClientRect().top-viewport.getBoundingClientRect().top;
  const check=(name,delta)=>checks.push([name,Math.round(delta)]);
  try{
    paint();await settle();
    viewport.scrollTop+=offset(node(6))+5;
    const start=offset(node(6));
    rows.push(row(18));paint();await settle();
    check('scroll before browser event',offset(node(6))-start);
    viewport.scrollTop+=offset(node(6))+5;await settle();
    const kept=offset(node(7));
    rows=rows.filter(r=>r.key!=='r6');paint(['r6']);await settle();
    check('first visible row removed',offset(node(7))-kept);
    const paragraph=node(9).querySelectorAll('p')[6];
    viewport.scrollTop+=offset(paragraph)+2;await settle();
    const reading=offset(paragraph);
    node(9).querySelector('img').style.height='240px';await settle();
    check('late image height inside a message',offset(paragraph)-reading);
    rows.push(row(19));paint();await settle();
    check('another live update',offset(paragraph)-reading);
    timeline.jumpBottom();await settle();rows.push(row(20));paint();await settle();
    check('following the bottom',viewport.scrollHeight-viewport.clientHeight-viewport.scrollTop);
    if(checks.some(([,delta])=>Math.abs(delta)>2))throw Error(JSON.stringify(checks));
    return {passed:checks.length,checks};
  }finally{timeline.dispose();viewport.remove();}
}

async function runProcessDetailReturnChecks(){
  await BridgeFeatures.load('chat');
  const checks=[],frame=()=>new Promise(requestAnimationFrame);
  const until=async(test,label)=>{
    const end=performance.now()+4000;
    while(!test()){
      if(performance.now()>end)throw Error(label);
      await frame();
    }
  };
  for(const path of ['scroll','refresh','foreground','network','transient','repeated','archive','handoff','busy-archive','offline-open']){
    const viewport=document.createElement('div'),container=document.createElement('div');
    viewport.style.cssText='position:fixed;inset:10px 10px auto;height:230px;overflow:auto;overflow-anchor:none';
    viewport.append(container);document.body.append(viewport);
    const elements={viewport,container,older:document.createElement('button'),newer:document.createElement('button')};
    const reads={left:0,right:0,body:0,diff:0,recent:0},blocked=[],writes=[];
    const archive=path==='archive',handoff=path==='handoff',busy=path==='busy-archive';
    const offlineOpen=path==='offline-open',lateReturn=busy||offlineOpen;
    const repeated=path==='repeated'||archive||handoff||lateReturn;
    const hold=()=>new Promise(resolve=>blocked.push(resolve));
    const interrupt=async()=>{
      if(archive){
        // 보관함 전환 시 원래 요청의 두 본문이 모두 시작된 뒤에 저장본 누락을 반환한다.
        await hold();timeline.syncTarget.offline=true;throw Error('Offline history unavailable');
      }
      await hold();
    };
    const check=(ok,what)=>{if(!ok)throw Error(path+' '+what+' '+JSON.stringify(reads));checks.push(path+' '+what);};
    let changed=false;
    const row=(key,role,text)=>({key,turnId:'t',role,text,kind:role==='user'?'userMessage':'agentMessage',version:'v1'});
    const command=(key,truncated=false)=>({...row(key,'activity','command '+key),kind:'commandExecution',
      title:'Command',status:'completed',detailCursor:key,truncated});
    const request=async(url,write)=>{
      if(write!==undefined){writes.push(url);throw Error('Unexpected write');}
      const q=new URL(url,location.href).searchParams,mode=q.get('mode'),key=q.get('key');
      if(mode==='watch')return new Promise(()=>{});
      if(mode==='recent'){
        const processes=['left','right'].map(key=>({...row(key,'activity',''),kind:'processPage',
          processCursor:key,version:changed&&key==='right'?'v2':'v1'}));
        const rows=[row('start','user','Start'),processes[0],row('comment','assistant','Progress '.repeat(96)),processes[1]];
        if(repeated)rows.push({...row('patch','activity',''),kind:'fileChange',
          fileSummary:{added:1,removed:1,files:[{path:'example.txt',hasDiff:true,added:1,removed:1}]}});
        return {index:rows,rows,turns:[{id:'t',status:'inProgress',processes}],meta:{status:'active',requests:[]},
          sourceVersion:'s'+(++reads.recent),before:null,hasMore:false};
      }
      if(mode==='process'){
        const rows=key==='left'?[command('one',true)]:[command('two'),...changed?[command('three')]:[]];
        if(++reads[key]===2&&key==='right')await hold();
        return {rows,index:rows,previous:null,next:null,deleted:[]};
      }
      if(mode==='body'&&key==='patch'){
        reads.diff++;
        if(offlineOpen&&reads.diff===1)throw Error('Offline history unavailable');
        if(busy&&reads.diff===1)throw Object.assign(Error('Busy'),{status:503});
        if(!lateReturn&&reads.diff<=2)await interrupt();
        return {key,fileIndex:0,version:'v1',offset:0,next:null,text:'@@ -1 +1 @@\n-old\n+new\n'};
      }
      if(mode!=='body'||key!=='one')throw Error('Unexpected read '+mode);
      if(++reads.body<=(repeated&&!lateReturn?2:1)){
        if(offlineOpen)throw Error('Offline history unavailable');
        if(path==='transient'||busy)throw Object.assign(Error('Busy'),{status:503});
        await interrupt();
      }
      return {key,version:'v1',offset:0,next:null,text:'full command and output',files:[]};
    };
    const timeline=new ChatTimeline({elements,request,url:()=>'/fixture?',syncTarget:{url:'/fixture',request},
      renderMeta(){},status(){},renderText:(body,text)=>body.textContent=text});
    const sync=timeline.sync,commandNode=()=>timeline.nodes.get('one')?.node;
    const scroll=async()=>{
      viewport.scrollTop=0;await frame();await frame();
      viewport.scrollTop=viewport.scrollHeight;await frame();await frame();
    };
    const original=window.BridgeChatForeground;
    try{
      await sync.start();void sync.updates();
      await until(()=>commandNode()&&timeline.nodes.has('two'),path+' initial processes');
      check(viewport.scrollHeight>viewport.clientHeight,'scrollable');
      await scroll();
      if(offlineOpen)timeline.syncTarget.offline=true;
      commandNode().open=true;
      await until(()=>reads.body===1,path+' open body');
      if(repeated){
        timeline.nodes.get('patch').node.open=true;
        await until(()=>reads.diff===1,path+' open diff');
      }
      if(lateReturn){
        timeline.syncTarget.offline=true;
        sync.cancelReads({refreshProcessView:true});
        await new Promise(resolve=>setTimeout(resolve,600));
        check(reads.body===1&&reads.diff===1,'no timer retry while offline');
        timeline.syncTarget.offline=false;
        await sync.start('manual');sync.retryVisibleReads();
        await until(()=>commandNode().querySelector('.detail-more').hidden&&container.querySelector('.wb-diff-line.added'),
          path+' missing body or diff after reconnect '+JSON.stringify(reads));
        check(reads.body===2&&reads.diff===2&&reads.left===1&&reads.right===1&&!writes.length,'resume after offline delay');
        continue;
      }
      if(archive||handoff){
        for(let i=1;i<=2;i++){
          await until(()=>reads.body===i&&reads.diff===i,path+' both reads '+i);
          if(archive){
            for(const release of blocked.splice(0))release();
            await frame();await frame();
          }else timeline.syncTarget.offline=true;
          sync.cancelReads({refreshProcessView:true});
          await frame();
          timeline.syncTarget.offline=false;
          await sync.start('manual');sync.retryVisibleReads();
        }
        await until(()=>commandNode().querySelector('.detail-more').hidden&&container.querySelector('.wb-diff-line.added'),
          path+' repeated fallback '+JSON.stringify(reads));
        check(reads.body===3&&reads.diff===3&&reads.left===1&&reads.right===1&&!writes.length,'both archive misses recover');
        continue;
      }
      changed=true;
      await sync.start('live');
      await until(()=>reads.right===2,path+' updating other process');
      await scroll();
      if(path==='refresh')sync.refreshLatest();
      if(path==='foreground'||repeated){
        window.BridgeChatForeground=false;window.dispatchEvent(new Event('bridge-chat-foreground'));
        await frame();
        window.BridgeChatForeground=original;window.dispatchEvent(new Event('bridge-chat-foreground'));
      }
      if(repeated)await until(()=>reads.body===2&&reads.diff===2&&timeline.nodes.has('three'),'first return '+path);
      if(path==='network'||repeated)window.dispatchEvent(new Event('bridge-channel-changed'));
      if(['refresh','foreground','network'].includes(path))await until(()=>reads.recent>=3,path+' refreshed');
      if(repeated)await until(()=>reads.recent>=4,'second return '+path);
      for(const release of blocked)release();
      await until(()=>timeline.nodes.has('three')&&commandNode().querySelector('.detail-more').hidden,
        path+' command and process did not finish');
      await scroll();await sync.start('live');await scroll();
      check(commandNode().open&&commandNode().querySelector('.activity-body').textContent==='full command and output','complete body');
      check(!container.querySelector('.chat-process-page:not([hidden])'),'no stale process pager');
      check(Array.from(container.querySelectorAll('[data-key]')).map(node=>node.dataset.key)
        .filter(key=>['one','comment','two','three'].includes(key)).join(',')==='one,comment,two,three','ordered rows');
      if(repeated)check(reads.diff===3&&container.querySelectorAll('.wb-diff-line.added').length===1,'diff resumed once per return');
      const interrupted=path==='foreground'||path==='network'||repeated;
      check(reads.left===1&&reads.right===(interrupted?3:2)&&reads.body===(repeated?3:interrupted||path==='transient'?2:1),
        'unchanged pages reused and interrupted reads resumed once');
      check(!writes.length&&elements.newer.hidden,'no writes or stale jump button');
    }finally{
      window.BridgeChatForeground=original;
      for(const release of blocked)release();
      timeline.dispose();viewport.remove();
    }
  }
  return {passed:checks.length,checks};
}

async function runArchiveGroupDisplayChecks(){
  await BridgeFeatures.load('chat');
  const viewport=document.createElement('div'),container=document.createElement('div');
  viewport.style.cssText='position:fixed;inset:10px 10px auto;height:320px;overflow:auto';
  viewport.append(container);document.body.append(viewport);
  const elements={viewport,container,older:document.createElement('button'),newer:document.createElement('button')};
  const keys=['a','b','c'],requests=[],checks=[];
  const check=(ok,label)=>{if(!ok)throw Error(label+' '+JSON.stringify(requests));checks.push(label);};
  const processes=keys.map((key,i)=>({key,order:i*2+1,kind:'processPage',role:'activity',
    turnId:'t',version:'v1',processCursor:key}));
  const rows=processes.flatMap((group,i)=>[{key:'q'+i,kind:'userMessage',role:'user',order:i*2,turnId:'t',
    text:'Question '+i,version:'v1'},group]);
  const request=async(url,body)=>{
    if(body!==undefined)throw Error('unexpected write');
    const q=new URL(url,location.href).searchParams,mode=q.get('mode'),key=q.get('key');
    if(mode==='recent')return {rows,index:rows,turns:[{id:'t',status:'inProgress',processes}],
      meta:{status:'active',requests:[]},sourceVersion:'same',before:null,hasMore:false};
    if(mode!=='process')throw Error('unexpected '+mode);
    if(target.offline)throw Error('Offline history unavailable');
    requests.push(key);
    const result=[{key:'cmd'+key,turnId:'t',kind:'commandExecution',role:'activity',
      text:'command '+key,version:'v1',status:'completed'}];
    return {rows:result,index:result,previous:null,next:null};
  };
  const target={offline:true,url:'/fixture',request};
  const timeline=new ChatTimeline({elements,request,url:()=>'/fixture?',syncTarget:target,
    renderMeta(){},status(){},renderText:(body,text)=>body.textContent=text});
  const settle=async()=>{await new Promise(requestAnimationFrame);await new Promise(requestAnimationFrame);};
  const visible=()=>[...container.querySelectorAll('.chat-process-page')].filter(n=>n.getClientRects().length);
  try{
    await timeline.sync.start();await settle();
    const questions=keys.map((_,i)=>timeline.nodes.get('q'+i).node);
    check(visible().length===3&&visible().every(n=>n.getAttribute('role')==='status'&&
      n.textContent===BridgeI18n.t('本机仅保存了部分内容')),'partial archive status instead of dead buttons');
    target.offline=false;
    await timeline.sync.start();await settle();
    await timeline.sync.start('live');await settle();
    check(requests.sort().join(',')==='a,b,c'&&!visible().length,'recovered and stable on second update');
    check(questions.every((node,i)=>node.isConnected&&node===timeline.nodes.get('q'+i).node),'no question replacement');
    const order=Array.from(container.querySelectorAll('[data-key]'),n=>n.dataset.key).filter(k=>/^(q\d|cmd[a-c])$/.test(k));
    check(order.join(',')==='q0,cmda,q1,cmdb,q2,cmdc','all three groups at original positions');
    return {passed:checks.length,checks};
  }finally{timeline.dispose();viewport.remove();}
}

async function runFoldedFileReturnChecks(){
  return runOfflineFileReturnChecks('folded');
}

async function runRefusedFileReturnChecks(){
  return runOfflineFileReturnChecks('refused');
}

async function runOfflineFileReturnChecks(scenario){
  await BridgeFeatures.load('chat');
  const checks=[],frame=()=>new Promise(requestAnimationFrame);
  const cases=scenario==='refused'?[[1,true,'denied'],[2,true,'denied'],[4,true,'denied']]:
    scenario==='folded'?[[2,false,'card'],[4,false,'list'],[2,false,'file'],[4,false,'denied'],
    [4,true,'list'],[2,true,'card']]:[[1,false],[1,true,'card'],[2,false],[4,true]];
  for(const [count,normalize,close] of cases){
    const viewport=document.createElement('div'),container=document.createElement('div');
    viewport.append(container);document.body.append(viewport);
    const elements={viewport,container,older:document.createElement('button'),newer:document.createElement('button')};
    const files=Array.from({length:count},(_,i)=>({path:'file-'+i+'.js',hasDiff:true,added:1,removed:1}));
    const patch={key:'edit',turnId:'t',order:0,role:'activity',kind:'fileChange',version:'v1',
      fileSummary:{basis:'recorded',added:count,removed:count,files}};
    const reads=[],target={offline:true,url:'/fixture',request:async(url,write)=>{
      if(write!==undefined)throw Error('unexpected write');
      const q=new URL(url,location.href).searchParams,mode=q.get('mode');
      if(mode==='recent'){
        const rows=[normalize&&target.offline?{...patch,attachments:[],editable:false,forkable:false}:patch];
        return {rows,index:rows,turns:[{id:'t',status:'completed',processes:[]}],sourceVersion:'s',
          meta:{status:'idle',requests:[]},before:null,hasMore:false};
      }
      if(mode!=='body')throw Error('unexpected '+mode);
      if(target.offline&&close==='denied')throw Object.assign(Error('Forbidden'),{status:403});
      if(target.offline)throw Error('Offline history unavailable');
      const fileIndex=Number(q.get('file'));reads.push(fileIndex);
      return {key:'edit',fileIndex,version:'v1',offset:0,next:null,text:'@@ -1 +1 @@\n-old\n+file '+fileIndex+'\n'};
    }};
    const timeline=new ChatTimeline({elements,request:target.request,url:()=>'/fixture?',syncTarget:target,
      renderMeta(){},status(){},renderText:(body,text)=>body.textContent=text});
    const card=()=>timeline.nodes.get('edit').node;
    const selected=()=>count===1?card():card().querySelectorAll('.turn-diff-file details')[count-1];
    const check=(ok,label)=>{if(!ok)throw Error(count+' files '+close+' normalized='+normalize+' '+label+' reads='+JSON.stringify(reads));checks.push(label);};
    try{
      await timeline.sync.start();await frame();
      card().open=true;
      if(count>3)card().querySelector('.turn-diff-files-toggle').click();
      selected().open=true;await frame();await frame();
      const listToggle=()=>card().querySelector('.turn-diff-files-toggle').click();
      if(close==='card')card().open=false;
      if(close==='file')selected().open=false;
      if(close==='list'||close==='denied'&&count>3)listToggle();
      await frame();
      target.offline=false;
      await timeline.sync.start('manual');timeline.sync.retryVisibleReads();
      await frame();await frame();
      if(close){
        check(!reads.length,'closed file has no background read');
        if(close==='card'){check(!card().open,'closed card stays closed');card().open=true;}
        if(close==='file'){check(!selected().open,'closed file stays closed');selected().open=true;}
        if(close==='list'||close==='denied'&&count>3)listToggle();
      }
      await frame();await frame();
      if(close==='denied'){
        check(!reads.length,'access refusal is not retried');
        if(scenario!=='refused')continue;
        const retry=selected().querySelector('button.turn-diff-action:not([hidden])');
        check(retry?.getClientRects().length,'explicit retry is available');retry.click();
        await frame();await frame();
      }
      check(card().open&&selected().open&&!selected().closest('[hidden]'),'open file is preserved');
      check(reads.length===1&&reads[0]===count-1&&selected().querySelector('.wb-diff-line.added code')?.textContent==='+file '+(count-1),
        'only selected file loaded once');
    }finally{timeline.dispose();viewport.remove();}
  }
  return {passed:checks.length,checks};
}

async function runActivityLiveFollowChecks(){
  await BridgeFeatures.load('chat');
  const checks=[],frame=()=>new Promise(requestAnimationFrame);
  const settle=async()=>{await frame();await frame();await frame();};
  const check=(value,label)=>{if(!value)throw Error(label);checks.push(label);};
  const viewport=document.createElement('div'),container=document.createElement('div');
  const elements={viewport,container,older:document.createElement('button'),newer:document.createElement('button')};
  viewport.style.cssText='position:fixed;inset:1rem 1rem auto;height:220px;overflow:auto;overflow-anchor:none';
  viewport.append(container);document.body.append(viewport);
  const request=async()=>{throw Error('Unexpected network request');};
  const timeline=new ChatTimeline({elements,url:action=>'/synthetic/'+action+'?',request,
    syncTarget:{url:'/synthetic/sync?',request},renderMeta(){},renderText:(node,text)=>node.textContent=text,status(){}});
  const answer=(key,text)=>({key,turnId:key,order:0,kind:'agentMessage',role:'assistant',text,version:'1'});
  const command=(key,order,text)=>({key,order,turnId:'old',kind:'commandExecution',role:'activity',text,version:'1'});
  const old=answer('old','Existing answer\n'.repeat(30)),tool=command('command',1,'Tool output\n'.repeat(30));
  const page=(sourceVersion,rows)=>({sourceVersion,index:rows,rows,before:sourceVersion+'-cursor',hasMore:true,meta:{requests:[]}});
  const merge=(version,rows)=>timeline.sync.mergeRecent(page(version,rows));
  const gap=()=>viewport.scrollHeight-viewport.scrollTop-viewport.clientHeight;
  try{
    merge('v1',[old,tool]);await settle();
    let activity=timeline.nodes.get(tool.key).node;
    activity.firstElementChild.click();await settle();
    timeline.jumpBottom();await settle();
    const expandedTop=viewport.scrollTop;
    activity.firstElementChild.click();await settle();
    check(!activity.open&&gap()<=1&&viewport.scrollTop<expandedTop,'closing a command clamps its open scroll position to the actual bottom');
    check(timeline.following,'a layout clamp keeps following the latest chat');
    merge('v2',[answer('new','New visible answer')]);await settle();
    check(container.textContent.includes('New visible answer')&&!timeline.sync.deferred,'the next disjoint page renders without a reload');

    merge('v3',[old,tool,command('second-command',2,'Another command')]);await settle();
    const group=container.querySelector('.activity-group');
    group.firstElementChild.click();await settle();
    activity=timeline.nodes.get(tool.key).node;
    activity.firstElementChild.click();await settle();
    timeline.jumpBottom();await settle();
    viewport.scrollTop-=35;await settle();
    check(gap()>1&&gap()<110&&!timeline.following,'a short manual scroll up leaves latest-follow even near the bottom');
    activity.firstElementChild.click();await settle();
    merge('v4',[answer('deferred','Previously deferred answer')]);await settle();
    check(!timeline.following&&timeline.sync.deferred?.sourceVersion==='v4'&&!container.textContent.includes('Previously deferred answer'),'closing while reading keeps the old window and holds a disjoint page');
    timeline.jumpBottom();await settle();
    check(group.open&&gap()<=1&&!elements.newer.hidden,'a held page is available when returning to the bottom');
    group.firstElementChild.click();await settle();
    check(timeline.following&&!timeline.sync.deferred&&elements.newer.hidden&&container.textContent.includes('Previously deferred answer'),'closing the activity group at bottom applies the ready page without another watch event');
    merge('v5',[old]);await settle();
    viewport.scrollTop-=170;await settle();
    check(!elements.newer.hidden&&!timeline.following,'scrolling up shows the jump button');
    viewport.style.height=(viewport.scrollHeight+50)+'px';await settle();
    check(gap()<=1&&elements.newer.hidden,'resizing to the physical end clears a stale jump button');
    merge('v6',[{...old,text:'Short answer',version:'2'}]);await settle();
    check(gap()<=1&&elements.newer.hidden,'refreshing short content at bottom leaves no jump button');
    return {width:innerWidth,passed:checks.length,checks};
  }finally{timeline.dispose();viewport.remove();}
}

async function runChatBodyRecoveryChecks(){
  await BridgeFeatures.load('chat');
  const checks=[],check=(result,label)=>{if(!result)throw Error(label);checks.push(label);};
  const viewport=document.createElement('div'),container=document.createElement('div');
  const elements={viewport,container,older:document.createElement('button'),newer:document.createElement('button')};
  viewport.style.cssText='position:fixed;inset:1rem 1rem auto;height:220px;overflow:auto';
  viewport.append(container);document.body.append(viewport);
  const row={key:'reply',turnId:'turn',order:0,kind:'agentMessage',role:'assistant',text:'Old preview',version:'v1',truncated:true,detailCursor:'reply'};
  const offsets=[];
  const request=async url=>{
    const offset=Number(new URL(url,location.href).searchParams.get('offset'));offsets.push(offset);
    if(offsets.length===2)return null;
    return offset===0?{key:'reply',version:'v1',text:'First chunk',offset:0,next:11}:
      {key:'reply',version:'v1',text:' and last chunk',offset:11,next:null};
  };
  const timeline=new ChatTimeline({elements,url:action=>'/synthetic/'+action+'?',request,
    syncTarget:{url:'/synthetic/sync?',request},renderMeta(){},renderText:(node,text)=>node.textContent=text,status(){}});
  try{
    timeline.sync.mergeRecent({sourceVersion:'one',index:[row],rows:[row],meta:{requests:[]}});
    const button=container.querySelector('.detail-more'),body=container.querySelector('.message-body');
    await button.onclick();
    check(body.textContent==='First chunk'&&!button.hidden,'the partial detail remains available');
    await button.onclick();
    check(body.textContent==='First chunk'&&!button.disabled&&!button.hidden&&button.textContent===BridgeI18n.t('로드할 수 없습니다. 다시 시도하려면 클릭하세요.'),'a discarded page leaves a retry control and keeps the previous body');
    await button.onclick();
    check(body.textContent==='First chunk and last chunk'&&button.hidden&&offsets.join(',')==='0,11,11','retry resumes the same offset without duplicating previous chunks');
    return {width:innerWidth,passed:checks.length,checks};
  }finally{timeline.dispose();viewport.remove();}
}
