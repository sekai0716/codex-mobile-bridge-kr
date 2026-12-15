'use strict';

// 같은 채팅의 목록만 보관한다. 창을 바꾸거나 숨길 때 화면 바이트부터 폐기한다.
class CodexBrowserTabs {
  constructor(wb) {
    this.wb=wb;
    this.revision=0;
    this.visible=true;
    this.changed=event=>{
      if(event.type==='pagehide')this.visible=false;
      if(event.type==='pageshow')this.visible=true;
      this.pause();
      if(this.active())this.schedule(0);
    };
    for(const name of ['pagehide','pageshow','bridge-channel-changed','bridge-chat-foreground','online','offline'])
      window.addEventListener(name,this.changed);
    for(const name of ['visibilitychange','bridge-hot-offline'])document.addEventListener(name,this.changed);
    // 목록 화면에서는 참조가 남은 채팅을 폴링하지 않는다.
    const app=wb.chat.closest('#app');
    if(app){
      const shown=()=>!app.hidden&&app.classList.contains('chat-open');
      let previous=shown();
      new MutationObserver(()=>{
        if(shown()!==previous){previous=shown();this.changed({});}
      }).observe(app,{attributes:true,attributeFilter:['class','hidden']});
    }
  }
  active(){
    const app=this.wb.chat.closest('#app');
    return this.session&&this.wb.current===this.session&&this.wb.browserTabsEnabled&&
      this.session.chatId===this.thread&&this.visible&&!document.hidden&&!app?.hidden&&
      (!app||app.classList.contains('chat-open'))&&navigator.onLine!==false&&
      window.BridgeChatForeground!==false&&!window.OfflineChatReader?.enabled;
  }
  pause(){
    this.revision++;
    clearTimeout(this.timer);
    this.controller?.abort();
    this.wb.activeBrowser?.clear();
  }
  // 1개 작업공간을 공유하는 사이드 채팅도 실제로 선택한 채팅의 ID로 분리한다.
  bind(session){
    this.pause();
    if(this.session)this.removeTabs(this.session,new Set());
    this.session=null;
    this.opening=null;
    this.finding=false;
    this.listNext=false;
    this.missingLists=0;
    this.dismissed=new Set();
    if(!session||session.host!=='local'||session.provider&&session.provider!=='codex')return;
    this.session=session;
    this.thread=session.chatId;
    this.url=this.wb.endpoint({...session,id:this.thread},'browser');
    this.schedule(0);
  }
  schedule(delay){
    clearTimeout(this.timer);
    if(this.active())this.timer=setTimeout(()=>this.poll(),delay);
  }
  select(){
    this.missingLists=0;
    this.listNext=false;
    this.finding=false;
    this.pause();
    this.schedule(0);
  }
  reconnect(panel){
    if(!this.active()||this.wb.activeBrowser!==panel||this.opening)return;
    this.select();
  }
  // PC에서 활성 채팅을 바꾸거나 탭을 분리할 필요 없이 현재 채팅의 목록만 새로 읽는다.
  findTabs(){
    if(!this.active()||this.opening||this.finding)return;
    this.finding=true;
    if(this.controller)this.again=true;
    this.schedule(0);
  }
  // Bridge의 닫기 버튼으로 원본 탭을 닫지 않는다. 채팅을 다시 열면 모든 탭을 재조회한다.
  dismiss(id){this.dismissed.add(id);}
  removeTabs(session,ids){
    const stale=session.files.filter(tab=>tab.browser&&!ids.has(tab.browser.id));
    if(!stale.length)return false;
    for(const tab of stale){
      tab.browser.clear();
      if(session.splitTab===tab.id)session.splitTab=null;
      if(session.active===tab.id)session.active=this.wb.primaryChatTab(session);
      if(session.lastToolTab===tab.id)session.lastToolTab=null;
    }
    session.files=session.files.filter(tab=>!stale.includes(tab));
    return true;
  }
  reconcile(rows,keepId){
    const session=this.session,ids=new Set(rows.map(t=>t.id));
    if(keepId)ids.add(keepId);
    let changed=this.removeTabs(session,ids);
    for(const id of this.dismissed)if(!ids.has(id))this.dismissed.delete(id);
    for(const entry of rows){
      if(this.dismissed.has(entry.id))continue;
      const id='browser:'+entry.id;
      const name=entry.number?BridgeI18n.t('Browser')+' · '+entry.number:
        entry.title&&entry.title!=='about:blank'?entry.title:BridgeI18n.t('Browser');
      let tab=session.files.find(t=>t.id===id);
      if(!tab){
        tab={id,name,body:this.wb.node('div','wb-browser-share')};
        tab.browser=new BrowserPanel(this.wb,entry.id,tab.body);
        session.files.push(tab);
        changed=true;
      }else if(tab.name!==name){tab.name=name;changed=true;}
    }
    if(changed)this.wb.paint();
  }
  open(){
    if(!this.active()||this.opening||this.finding)return;
    // 한 번만 요청한다. 응답이 끊겨도 이후에는 목록만 다시 읽는다.
    this.opening={sent:false};
    if(this.controller)this.again=true;
    this.schedule(0);
  }
  async poll(){
    if(!this.active())return;
    if(this.controller){this.again=true;return;}
    const revision=this.revision,controller=this.controller=new AbortController();
    const current=()=>this.active()&&revision===this.revision&&!controller.signal.aborted;
    const request=body=>this.wb.request(this.url,body,controller.signal,current,true);
    const panel=this.wb.activeBrowser, opening=this.opening, finding=this.finding;
    const frame=panel&&!opening&&!finding&&!this.listNext&&!panel.captureId;
    let delay=panel?1600:8000;
    const timer=setTimeout(()=>controller.abort(),30000);
    try{
      this.listNext=false;
      const create=opening&&!opening.sent;
      if(create)opening.sent=true;
      const result=await request(create?{op:'open'}:frame?{op:'frame',tabId:panel.id}:{op:'list'});
      if(!current())return;
      if(create&&result.requiresTurn){
        this.opening=null;
        this.wb.notify(BridgeI18n.t('Codex could not verify the active turn. No tab was opened.'));
        delay=0;
        return;
      }
      if(!Array.isArray(result.tabs))throw Error();
      if(result.captureOnly)delay=panel?2000:5000;
      if(finding){
        this.finding=false;
        this.dismissed.clear();
        this.reconcile(result.tabs);
        if(!current())return;
        if(result.tabs.length===1)this.wb.select('browser:'+result.tabs[0].id);
        else this.wb.notify(BridgeI18n.t(result.tabs.length?'Choose a browser tab above.':
          result.noInventory?'No browser activity recorded by Codex in this chat.':'No browser tabs in this chat.'));
        delay=0;
        return;
      }
      // 창 이동 중 목록이 잠시 비면 이전 화면은 즉시 지우고 원래 ID만 기다린다.
      // 제목이나 주소가 같은 다른 탭을 선택하거나 새 창을 중복 요청하지 않는다.
      if(panel&&!opening&&panel===this.wb.activeBrowser){
        const found=result.tabs.some(t=>t.id===panel.id);
        if(!found&&!result.captureOnly&&this.missingLists<2){
          this.missingLists++;
          panel.clear('Reconnecting to the same Codex tab…');
          this.listNext=true;
          delay=1000;
          this.reconcile(result.tabs,panel.id);
          return;
        }
        if(found&&this.missingLists)delay=0;
        this.missingLists=0;
      }
      this.reconcile(result.tabs);
      if(!current())return;
      if(opening&&opening===this.opening){
        this.opening=null;
        if(create&&result.opened&&result.tabs.some(t=>t.id===result.opened))this.wb.select('browser:'+result.opened);
        else this.wb.notify(BridgeI18n.t('Check the Codex browser tabs.'));
      }else if(panel&&panel===this.wb.activeBrowser){
        const entry=result.tabs.find(t=>t.id===panel.id);
        if(result.captureOnly&&!entry?.captureId){
          panel.clear('Waiting for Codex to capture this tab.');
          this.listNext=true;
        }else if(frame){
          await panel.render(result,current,result.captureOnly?entry:null);
        }else if(result.captureOnly?panel.captureId!==entry.captureId:panel.captureId){
          // 첫 캡처가 도착했을 때도 다음 목록 주기까지 기다리지 않는다.
          panel.clear();
          delay=0;
        }
      }
    }catch{
      if(revision!==this.revision||!this.active())return;
      if(finding){
        this.finding=false;
        this.wb.notify(BridgeI18n.t('Codex browser unavailable.'));
      }
      this.listNext=true;
      delay=panel?(frame?750:3000):12000;
      panel?.unavailable();
      if(opening&&opening===this.opening){
        this.opening=null;
        this.wb.notify(BridgeI18n.t('Check the Codex browser tabs.'));
        delay=1500;
      }
    }finally{
      clearTimeout(timer);
      this.controller=null;
      this.schedule(this.again||revision!==this.revision?0:delay);
      this.again=false;
    }
  }
}

// 선택된 탭만 원본 해상도로 받는다. 화면에 맞추기는 캡처 크기를 바꾸지 않는다.
class BrowserPanel {
  constructor(wb,id,body){
    this.id=id;
    this.zoom=1;
    const head=wb.node('div','wb-browser-actions');
    head.append(wb.button('Zoom out',()=>this.changeZoom(-.25)),
      wb.button('Zoom in',()=>this.changeZoom(.25)),
      wb.button('Fit to pane',()=>{this.zoom=this.zoom?0:1;this.resize();}),
      wb.button('Reconnect to this tab',()=>wb.browserTabs.reconnect(this)));
    this.status=wb.node('p','wb-status');
    this.status.setAttribute('role','status');
    this.caption=wb.node('small','wb-browser-capture');
    const label=wb.node('span','','Last capture');
    this.time=wb.node('time');
    this.caption.append(label,this.time);
    this.stage=wb.node('div','wb-browser-stage');
    this.picture=new Image();
    this.picture.alt=BridgeI18n.t('Shared browser page');
    this.stage.append(this.picture);
    body.append(head,this.caption,this.status,this.stage);
    this.clear();
  }
  resize(){this.picture.style.width=this.zoom?this.width*this.zoom+'px':'100%';}
  changeZoom(delta){
    this.zoom=Math.max(.25,Math.min(3,(this.zoom||this.stage.clientWidth/(this.width||1))+delta));
    this.resize();
  }
  clear(message='Loading Codex browser…'){
    this.captureId=null;
    this.caption.hidden=true;
    this.time.textContent='';
    this.picture.removeAttribute('src');
    this.stage.hidden=true;
    this.status.hidden=false;
    this.status.dataset.i18n=message;
    this.status.textContent=BridgeI18n.t(this.status.dataset.i18n);
  }
  unavailable(){
    this.clear('Codex browser unavailable.');
  }
  async render(result,current,entry){
    if(result.tabId!==this.id||!['image/png','image/jpeg'].includes(result.mime)||!result.data)throw Error();
    const image=new Image();
    image.src='data:'+result.mime+';base64,'+result.data;
    await image.decode();
    if(!current())return;
    this.picture.src=image.src;
    this.captureId=entry?.captureId;
    this.caption.hidden=!this.captureId;
    this.time.textContent=entry?.capturedAt?' · '+new Date(entry.capturedAt).toLocaleString():'';
    this.width=image.naturalWidth;
    this.resize();
    this.stage.hidden=false;
    this.status.hidden=true;
  }
}
