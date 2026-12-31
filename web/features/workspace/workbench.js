'use strict';

const FileFont=(()=>{
  const key='bridge-file-font-size',controls=new Set();
  const allowed=value=>Number.isInteger(Number(value))&&Number(value)>=6&&Number(value)<=24;
  let size=14;try{const saved=localStorage.getItem(key);if(allowed(saved))size=Number(saved);}catch{}
  function paint(control){control.value.textContent=control.zoom?Math.round(size/14*100)+'%':size+'px';control.decrease.disabled=size<=6;control.increase.disabled=size>=24;}
  function update(value){
    if(!allowed(value))return;
    size=Number(value);document.documentElement?.style?.setProperty('--wb-file-font-size',size+'px');
    document.documentElement?.style?.setProperty('--wb-file-preview-zoom',String(size/14));
    for(const control of controls)paint(control);
  }
  globalThis.addEventListener?.('storage',event=>{if(event.key===key)update(event.newValue===null?14:event.newValue);});
  return {
    size:()=>size,
    set(value){if(!allowed(value))return;update(value);try{localStorage.setItem(key,String(size));}catch{}},
    control(workbench){
      const element=workbench.node('div','wb-file-font');element.setAttribute('role','group');
      element.dataset.i18nAriaLabel='모든 파일의 텍스트 크기';element.setAttribute('aria-label',BridgeI18n.t('모든 파일의 텍스트 크기'));
      const decrease=workbench.button('−',()=>FileFont.set(size-1),'모든 파일의 텍스트 크기 줄이기');
      const value=workbench.node('output','wb-file-font-value');
      const increase=workbench.button('+',()=>FileFont.set(size+1),'모든 파일의 텍스트 크기 늘리기');
      element.append(decrease,value,increase);
      const control={element,decrease,value,increase};controls.add(control);update(size);
      return {...control,setZoom(zoom){control.zoom=zoom;const label=zoom?'HTML 미리보기 확대/축소':'모든 파일의 텍스트 크기';element.dataset.i18nAriaLabel=label;element.setAttribute('aria-label',BridgeI18n.t(label));paint(control);},dispose:()=>controls.delete(control)};
    }
  };
})();

class Workbench {
  constructor({chat, request, csrf, notify, onUnauthorized, openChat, composer, onReference}) {
    Object.assign(this, {chat, request, csrf, notify, onUnauthorized, openChat, composer, onReference});
    window.BridgeFileActions?.register(chat,this);
    this.sessions = new Map();
    this.mermaidScope=window.BridgeMermaidCards?.createScope();
    this.scrollPositions = new WeakMap();
    this.strip = this.node('nav', 'workbench-tabs'); this.strip.dataset.i18nAriaLabel='워크벤치 탭';this.strip.setAttribute("data-i18n-aria-label",'워크벤치 탭');this.strip.setAttribute('aria-label', BridgeI18n.t('워크벤치 탭'));
    this.tabs = this.node('div', 'wb-tabs'); this.tabs.setAttribute('role', 'tablist');
    const add = this.button('＋', () => this.newTab(), BridgeI18n.t('새 탭')); add.className = 'wb-add';
    this.mainLabel=this.button('메인채팅',()=>{this.chat.querySelector('.timeline').focus();},'메인채팅');this.mainLabel.className='wb-main-label';
    this.toolStrip=this.node('div','wb-tool-strip');this.toolStrip.append(this.tabs,add);this.strip.append(this.mainLabel,this.toolStrip);
    const plus=document.createElementNS('http://www.w3.org/2000/svg','svg');plus.setAttribute('viewBox','0 0 24 24');plus.setAttribute('aria-hidden','true');plus.innerHTML='<path d="M12 5v14M5 12h14"/>';add.replaceChildren(plus);
    this.panel = this.node('section', 'workbench-panel'); this.panel.hidden = true;
    this.layout = this.node('div', 'wb-layout');
    this.mainPane = this.node('div', 'wb-main-pane');
    for (const child of [...chat.children]) if (!child.matches('.chat-head')) this.mainPane.append(child);
    this.divider = this.node('div', 'wb-divider'); this.divider.tabIndex=0;
    this.divider.setAttribute('role','separator'); this.divider.setAttribute('aria-orientation','vertical');
    this.divider.dataset.i18nAriaLabel='분할 창 크기 조정'; this.divider.setAttribute('aria-label',BridgeI18n.t('분할 창 크기 조정'));
    this.dropZone = this.node('div','wb-split-drop','여기로 내려오면 오른쪽에 열립니다.');
    this.layout.append(this.mainPane,this.divider,this.panel,this.dropZone);
    chat.querySelector('.chat-head').after(this.strip,this.layout);
    this.splitButton=this.button('',()=>this.toggleSplit(),'在右侧分屏');
    this.splitButton.className='wb-split-button';this.toolStrip.append(this.splitButton);
    const splitIcon=document.createElementNS('http://www.w3.org/2000/svg','svg');splitIcon.setAttribute('viewBox','0 0 24 24');splitIcon.setAttribute('aria-hidden','true');splitIcon.innerHTML='<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M12 4v16"/>';this.splitButton.append(splitIcon);
    this.divider.onpointerdown=event=>{
      if(event.button!==0||!this.splitMode)return;
      event.preventDefault();this.divider.setPointerCapture(event.pointerId);this.layout.classList.add('wb-resizing');
    };
    this.divider.onpointermove=event=>{
      if(this.divider.hasPointerCapture(event.pointerId)){const bounds=this.layout.getBoundingClientRect();this.setRatio((event.clientX-bounds.left)/bounds.width);}
    };
    this.divider.onpointerup=event=>{if(this.divider.hasPointerCapture(event.pointerId))this.divider.releasePointerCapture(event.pointerId);};
    this.divider.onlostpointercapture=()=>this.layout.classList.remove('wb-resizing');
    this.divider.onkeydown=event=>{if(['ArrowLeft','ArrowRight','Home'].includes(event.key)){event.preventDefault();this.setRatio(event.key==='Home'?.5:(this.current.splitRatio??.5)+(event.key==='ArrowLeft'?-.025:.025));}};
    this.dropZone.ondragover=event=>{if(this.dragTab&&this.canSplit()){event.preventDefault();event.dataTransfer.dropEffect='move';}};
    this.dropZone.ondrop=event=>{event.preventDefault();if(this.dragTab)this.split(this.dragTab);this.endDrag();};
    this.resizeObserver=new ResizeObserver(()=>{const eligible=this.canSplit();if(eligible!==this.splitEligible){this.rememberScroll();this.paint();}else if(this.splitMode)this.setRatio(this.current.splitRatio??.5,false);});
    this.resizeObserver.observe(chat);
    this.mobileObserver=new MutationObserver(()=>this.paint());this.mobileObserver.observe(document.documentElement,{attributes:true,attributeFilter:['class']});

  }
  canSplit(){return BridgeLayout.canSplit(this.chat.clientWidth);}
  primaryChatTab(session){return session.chatId&&session.chatId!==session.id?'child:'+session.chatId:'chat';}
  get splitMode(){return this.canSplit()&&!!this.current?.splitTab;}
  isVisible(session,tab){return this.current===session&&(this.splitMode?session.splitTab===tab.id:session.active===tab.id);}
  setRatio(value,remember=true){
    if(!this.current)return;
    const width=this.layout.clientWidth,divider=parseFloat(getComputedStyle(this.chat).getPropertyValue('--wb-divider-width'))||8;
    const minimum=Math.min(.5,(320+divider/2)/Math.max(width,1));
    const ratio=Math.max(minimum,Math.min(1-minimum,value));if(remember)this.current.splitRatio=ratio;
    this.chat.style.setProperty('--wb-left',`calc(${ratio*100}% - var(--wb-divider-width, 8px) / 2)`);
    this.divider.setAttribute('aria-valuemin',String(Math.round(minimum*100)));this.divider.setAttribute('aria-valuemax',String(Math.round((1-minimum)*100)));this.divider.setAttribute('aria-valuenow',String(Math.round(ratio*100)));
  }
  splitTarget(session=this.current){
    if(!session)return null;
    const eligible=tab=>tab&&!tab.chatId;
    if(eligible(session.files.find(t=>t.id===session.active)))return session.active;
    if(session.lastToolTab&&eligible(session.files.find(t=>t.id===session.lastToolTab)))return session.lastToolTab;
    return session.files.find(t=>t.id==='files')?.id||session.files.find(eligible)?.id||null;
  }
  toggleSplit(){
    if(!this.current)return;
    if(this.splitMode)return this.unsplit();
    if(!this.canSplit())return;
    const target=this.splitTarget();
    if(target)return this.split(target);
    this.files(true);
  }
  split(id){if(!this.canSplit()||!this.current?.files.some(t=>t.id===id&&!t.chatId))return;if(id!=='files')this.cancelLocate();this.rememberScroll();this.current.lastToolTab=id;this.current.splitTab=id;this.current.active=id;this.paint();}
  unsplit(){if(!this.current)return;this.current.active=this.current.splitTab||this.current.active;this.current.splitTab=null;this.paint();}
  endDrag(){this.dragTab=null;this.layout.classList.remove('wb-dragging');}
  node(tag, cls = '', text) { const n = document.createElement(tag); n.className = cls; if (text !== undefined) { n._rawText=text;n.textContent = ['pre','code'].includes(tag)?text:BridgeI18n.t(text); const source=BridgeI18n.source(text); if(source&&!['pre','code'].includes(tag))n.dataset.i18n=source; } return n; }
  button(text, action, title = text) { const b = this.node('button', '', text); b.type = 'button'; b._rawTitle=title;b.title = BridgeI18n.t(title); b.setAttribute('aria-label', BridgeI18n.t(title)); const source=BridgeI18n.source(title); if(source){b.dataset.i18nTitle=source;b.dataset.i18nAriaLabel=source;} b.onclick = action; return b; }
  raw(node) { if(node._rawText!==undefined)node.textContent=node._rawText;if(node._rawTitle!==undefined){node.title=node._rawTitle;node.setAttribute('aria-label',node._rawTitle);}delete node.dataset.i18n;delete node.dataset.i18nTitle;delete node.dataset.i18nAriaLabel;return node; }
  relabel() {
    // 세 언어의 표시값은 번역 키를 유지한다. 파일명 등 직접 바뀐 원문은 계속 보존한다.
    const refresh=root=>{for(const n of root.querySelectorAll('[data-i18n]'))if(![n.dataset.i18n,BridgeI18n.dictionary[n.dataset.i18n],BridgeI18n.translateKorean?.(n.dataset.i18n),BridgeI18n.translateTo?.(n.dataset.i18n,'zh')].includes(n.children.length?[...n.childNodes].find(c=>c.nodeType===3)?.textContent:n.textContent))delete n.dataset.i18n;BridgeI18n.apply(root);for(const n of root.querySelectorAll('.wb-status,.wb-empty'))if(!n.children.length)n.textContent=BridgeI18n.t(n.textContent);};
    refresh(this.strip);refresh(this.panel);
    for(const session of this.sessions.values())for(const tab of session.files){refresh(tab.body);tab.sideChat?.relabel();tab.childView?.relabel();}
    for(const dialog of document.querySelectorAll('.picker'))refresh(dialog);
  }
  size(bytes) { return bytes < 1024 ? bytes + ' B' : bytes < 1048576 ? (bytes / 1024).toFixed(1) + ' KB' : (bytes / 1048576).toFixed(1) + ' MB'; }
  fileIcon(entry) {
    const extension = entry.name.includes('.') ? entry.name.split('.').pop().toLowerCase() : '';
    const groups = {py:'python',pyw:'python',cmd:'terminal',bat:'terminal',sh:'terminal',bash:'terminal',zsh:'terminal',ps1:'terminal',js:'script',jsx:'script',ts:'typescript',tsx:'typescript',json:'config',yaml:'config',yml:'config',toml:'config',ini:'config',env:'config',md:'document',txt:'document',pdf:'pdf',png:'image',jpg:'image',jpeg:'image',gif:'image',webp:'image',svg:'image',zip:'archive',gz:'archive',tar:'archive','7z':'archive',rar:'archive',html:'web',css:'web',swift:'code',java:'code',go:'code',rs:'code',c:'code',cpp:'code'};
    const type = entry.kind === 'directory' ? 'folder' : entry.kind === 'blocked' ? 'blocked' : groups[extension] || 'file';
    const icon = this.node('span', 'wb-file-icon wb-icon-' + type); icon.setAttribute('aria-hidden', 'true');
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg'); svg.setAttribute('viewBox', '0 0 36 40'); svg.setAttribute('focusable', 'false');
    const path = (d, cls) => { const p = document.createElementNS(svg.namespaceURI, 'path'); p.setAttribute('d', d); p.setAttribute('class', cls); svg.append(p); };
    if (type === 'folder') {
      path('M3 11a3 3 0 0 1 3-3h8l4 4h12a3 3 0 0 1 3 3v17H3Z', 'wb-icon-fill');
      path('M3 16h30v15a3 3 0 0 1-3 3H6a3 3 0 0 1-3-3Z', 'wb-folder-front');
    } else if (type === 'terminal') {
      path('M5 4h26a3 3 0 0 1 3 3v26a3 3 0 0 1-3 3H5a3 3 0 0 1-3-3V7a3 3 0 0 1 3-3Z', 'wb-icon-fill');
      path('m9 11 5 5-5 5m10 0h7', 'wb-icon-stroke');
    } else {
      path('M7 2h15l9 9v24a3 3 0 0 1-3 3H7a3 3 0 0 1-3-3V5a3 3 0 0 1 3-3Z', 'wb-icon-paper');
      path('M22 2v9h9', 'wb-icon-stroke');
      if (type === 'image') path('M8 23l5-6 5 5 4-4 5 5M11 12h.01', 'wb-icon-stroke');
      if (type === 'blocked') path('M11 27 25 13m-10 0h10v10', 'wb-icon-stroke');
    }
    if (!['folder', 'blocked'].includes(type)) {
      const label = document.createElementNS(svg.namespaceURI, 'text'); label.setAttribute('x', '18'); label.setAttribute('y', type === 'terminal' ? '31' : '33'); label.setAttribute('text-anchor', 'middle');
      label.textContent = (extension || 'FILE').slice(0, 4).toUpperCase(); svg.append(label);
    }
    icon.append(svg);
    if (entry.kind === 'file' && /^(png|jpe?g|gif|webp)$/.test(extension) && entry.size <= 20 * 1024 * 1024) icon.dataset.imagePath = entry.path;
    return icon;
  }
  setThumbnails(enabled) {
    if (this.showThumbnails === enabled) return;
    this.showThumbnails = enabled;
    this.chat.classList.toggle('wb-show-thumbnails', enabled);
    this.refreshThumbnails();
  }
  stopThumbnails() { this.thumbnailObserver?.disconnect(); this.thumbnailController?.abort(); }
  refreshThumbnails() {
    this.stopThumbnails();
    const session = this.current;
    if (!this.showThumbnails || !session || !this.isVisible(session, {id: 'files'})) return;
    const controller = this.thumbnailController = new AbortController(), queue = [];
    let running = 0;
    const pump = () => {
      while (!controller.signal.aborted && running < 2 && queue.length) {
        const icon = queue.shift(); running++;
        this.thumbnail(session, icon, controller.signal).finally(() => { running--; pump(); });
      }
    };
    this.thumbnailObserver = new IntersectionObserver((entries, observer) => {
      for (const entry of entries) if (entry.isIntersecting) { observer.unobserve(entry.target); queue.push(entry.target); }
      pump();
    }, {root:this.panel, rootMargin:'80px'});
    for (const icon of this.panel.querySelectorAll('[data-image-path]')) if (!icon.querySelector('img') && !icon.dataset.thumbnailFailed) this.thumbnailObserver.observe(icon);
  }
  async thumbnail(session, icon, signal) {
    try {
      const result = await this.request(this.url(session, 'preview', icon.dataset.imagePath), undefined, signal);
      if (signal.aborted) return;
      if (result.kind !== 'image') throw Error('No image preview');
      const source = new Image(); source.src = 'data:' + result.mime + ';base64,' + result.data;
      await source.decode();
      if (signal.aborted) return;
      // Keep only a small bitmap in the list, not the original image payload.
      const canvas = document.createElement('canvas'), scale = Math.min(1, 96 / Math.max(source.naturalWidth, source.naturalHeight));
      canvas.width = Math.max(1, Math.round(source.naturalWidth * scale)); canvas.height = Math.max(1, Math.round(source.naturalHeight * scale));
      canvas.getContext('2d').drawImage(source, 0, 0, canvas.width, canvas.height);
      const image = this.node('img', 'wb-thumbnail'); image.alt = ''; image.src = canvas.toDataURL('image/png');
      icon.append(image); icon.classList.add('wb-has-thumbnail');
    } catch (error) { if (!signal.aborted) icon.dataset.thumbnailFailed = 'true'; }
  }
  async resolveChat(id, host, read) {
    let rootId=id, title, cwd;
    const seen=new Set();
    for (;;) {
      if(seen.has(rootId))throw Error('사이드 채팅 상위 대화 관계가 잘못되었습니다.');
      seen.add(rootId);
      const metadata=await read(rootId);
      if(rootId===id)title=metadata.title;
      cwd=metadata.cwd;
      const parent=metadata.attachedParent;
      if(!parent)break;
      if(!parent.available||typeof parent.id!=='string'||parent.host!==host)throw Error('기본 채팅을 사용할 수 없습니다');
      rootId=parent.id;
    }
    return {rootId,title,cwd};
  }
  // 지원하는 계정으로 인증한 뒤에만 탭 감시기를 한 번 등록한다.
  set browserTabsEnabled(enabled) {
    this._browserTabsEnabled=enabled;
    if(enabled)this.browserTabs??=new CodexBrowserTabs(this);
    this.browserTabs?.bind(enabled?this.current:null);
  }
  get browserTabsEnabled(){return !!this._browserTabsEnabled;}
  open(id, host, {rootId=id, title, cwd} = {}) {
    this.rememberScroll();
    const key = (this.provider&&this.provider!=='codex'?this.provider+'|':'')+host + '|' + rootId;
    if (this.current?.key !== key) this.cancelLocate();
    if (this.previewFullscreen && this.previewFullscreen.session.key !== key) this.closePreviewFullscreen();
    if (!this.sessions.has(key)) this.sessions.set(key, {id:rootId, host, key, provider:this.provider, active: 'chat', files: [], directory: '', search: '', hidden: false, scroll: 0});
    this.current = this.sessions.get(key);
    this.current.chatId = id;
    if(this.current.splitTab===this.primaryChatTab(this.current))this.current.splitTab=null;
    this.current.cwd = cwd;
    this.current.scroll = this.current.chatScroll?.get(id) || 0;
    if (id !== rootId) this.sideChatTab(this.current,{id,title});
    this.current.active = id === rootId ? 'chat' : 'child:'+id;
    this.browserTabs?.bind(this.current);
    this.paint();
  }
  reset(provider=null) {
    if(provider)window.BridgeMermaidCards?.resetScope(this.mermaidScope);
    else{window.BridgeMermaidCards?.clearScope(this.mermaidScope);this.mermaidScope=window.BridgeMermaidCards?.createScope();}
    if (!provider || this.locateState?.session.provider === provider) this.cancelLocate();
    if (this.previewFullscreen && (!provider || this.previewFullscreen.session.provider === provider)) this.closePreviewFullscreen();
    const visible=!provider||this.current?.provider===provider;
    if (visible) { this.browserTabs?.bind(null); this.activeBrowser = null; }
    if(visible){this.stopThumbnails();this.uploadController?.abort();this.activeAgentChat?.setVisible(false);this.activeAgentChat=null;this.activeSideView=null;}
    for(const [key,session] of this.sessions)if(!provider||session.provider===provider){for(const tab of session.files){tab.controller?.abort();tab.pdf?.dispose();tab.html?.dispose();tab.markdown?.dispose();tab.fileFont?.dispose();tab.git?.dispose();tab.terminal?.dispose();tab.agents?.dispose();tab.sideChat?.dispose();tab.childView?.dispose();}this.sessions.delete(key);}
    if(visible){this.current=null;this.chat.classList.remove('workbench-active','wb-split');this.endDrag();this.panel.replaceChildren();this.panel.hidden=true;this.tabs.replaceChildren();}
  }
  get isFileVisible() { return !!this.current && !this.splitMode && this.current.active !== this.primaryChatTab(this.current); }
  endpoint(session, action) {
    const path = session.provider && session.provider !== 'codex'
      ? ClientIdentity.path(session.provider,action,session.id)
      : '/api/sessions/'+session.id+'/'+action+'?host='+encodeURIComponent(session.host);
    return window.BridgeRelayURL?.(path)||path;
  }
  url(session, operation = '', path = '', scope = 'host') {
    return this.endpoint(session,'workspace'+(operation?'/'+operation:''))+'&path='+encodeURIComponent(path)+
      (scope==='host'&&['','info','preview','download','upload'].includes(operation)?'&scope=host':'');
  }
  rememberScroll() {
    const timeline=this.chat.querySelector('.timeline');
    if(!this.current||this.chat.classList.contains('workbench-active')||!timeline.clientHeight)return;
    // 첫 응답 전 탭을 바꾸거나 분할 화면이 열려도 빈 목록의 위치를 저장하지 않는다.
    // 실제 메시지를 맨 위에서 읽던 경우에는 0도 유효하다.
    if(timeline.id==='timeline'&&!timeline.querySelector('#messages [data-key]'))return;
    this.current.scroll=timeline.scrollTop;
    (this.current.chatScroll ||= new Map()).set(this.current.chatId||this.current.id,timeline.scrollTop);
  }
  select(id) {
    if (!this.current) return;
    const child = this.current.files.find(tab=>tab.id===id&&tab.chatId);
    if(id==='chat' && this.current.chatId && this.current.chatId!==this.current.id) return this.openChat(this.current.id,this.current.host);
    if(id==='sidechat'||(child&&id!==this.primaryChatTab(this.current)))this.current.splitTab=id;
    if(id!=='terminal')this.current.files.find(tab=>tab.id==='terminal')?.terminal?.clearCompletion?.();
    if (id !== 'files') this.cancelLocate();
    if (this.previewFullscreen && this.previewFullscreen.tab.id !== id) this.closePreviewFullscreen();
    this.rememberScroll(); this.current.active = id; const selectedTab=this.current.files.find(tab=>tab.id===id); if(selectedTab&&!selectedTab.chatId){this.current.lastToolTab=id;if(this.current.splitTab)this.current.splitTab=id;} this.paint();
    if(id==='terminal')this.current.files.find(tab=>tab.id==='terminal')?.terminal?.focusOnSelect?.();
    if(id==='sidechat')this.current.files.find(tab=>tab.id==='sidechat')?.sideChat?.load();
    if (id === 'chat') { const session = this.current; requestAnimationFrame(() => { if (session === this.current && session.active === 'chat') this.chat.querySelector('.timeline').scrollTop = session.scroll; }); }
  }
  paintTabs(session){
    const focused=document.activeElement,focusTab=focused?.closest?.('.wb-tab'),scroll=this.tabs.scrollLeft;
    const restoreFocus=focusTab&&this.tabs.contains(focusTab),wasClose=restoreFocus&&focused===focusTab.lastElementChild&&focusTab.children.length>1;
    this.tabs.replaceChildren();
    for (const tab of [{id: 'chat', name: BridgeI18n.t('채팅')}, ...session.files]) {
      const group = this.node('div', 'wb-tab');group.dataset.tab=tab.id; group.classList.toggle('selected', this.splitMode ? [this.primaryChatTab(session),session.splitTab].includes(tab.id) : session.active === tab.id);
      const unnamedChat=tab.chatId&&!tab.agent&&!knownChatTitle({name:tab.explicitChatName,title:tab.name,titleIsDefault:tab.titleIsDefault});
      const select = this.button(unnamedChat?'未命名聊天':tab.name, () => this.select(tab.id)); if(tab.id.startsWith('file:')||tab.agent||(tab.chatId&&!unnamedChat))this.raw(select); select.setAttribute('role', 'tab'); select.setAttribute('aria-selected', String(this.splitMode?[this.primaryChatTab(session),session.splitTab].includes(tab.id):session.active===tab.id));
      if(tab.browser)this.raw(select);
      group.append(select);
      group.draggable=this.splitEligible&&tab.id!=='chat'&&tab.id!==this.primaryChatTab(session);
      group.ondragstart=event=>{if(!group.draggable){event.preventDefault();return;}this.dragTab=tab.id;event.dataTransfer.setData('text/plain',tab.id);event.dataTransfer.effectAllowed='move';this.layout.classList.add('wb-dragging');};
      group.ondragend=()=>this.endDrag();
      if (tab.id !== 'chat') group.append(this.button('×', () => this.close(tab.id), BridgeI18n.t('닫기')));
      this.tabs.append(group);
      if(restoreFocus&&group.dataset.tab===focusTab.dataset.tab)(wasClose?group.lastElementChild:select).focus({preventScroll:true});
    }
    this.tabs.scrollLeft=scroll;
  }
  paint() {
    const session = this.current; if (!session) return;
    const restoreMain=this.chat.classList.contains('workbench-active')&&!this.isFileVisible;
    for (const node of this.panel.querySelectorAll('.wb-file-list,.wb-preview-content,.wb-git-list,.wb-git-diff,.wb-branch-list,.wb-side-messages')) this.scrollPositions.set(node, node.scrollTop);
    for (const stage of this.panel.querySelectorAll('.wb-pdf-stage,.wb-source-body')) this.scrollPositions.set(stage, {top:stage.scrollTop, left:stage.scrollLeft});
    this.splitEligible=this.canSplit();
    this.paintTabs(session);
    this.chat.classList.toggle('workbench-active', this.isFileVisible); this.panel.hidden = !this.isFileVisible&&!this.splitMode;
    this.chat.classList.toggle('wb-split',this.splitMode);this.splitButton.hidden=!this.splitEligible;this.splitButton.disabled=!this.splitEligible;
    const splitLabel=this.splitMode?'退出分屏':'在右侧分屏';this.splitButton.dataset.i18nTitle=splitLabel;this.splitButton.dataset.i18nAriaLabel=splitLabel;this.splitButton.title=BridgeI18n.t(splitLabel);this.splitButton.setAttribute('aria-label',BridgeI18n.t(splitLabel));this.splitButton.setAttribute('aria-pressed',String(this.splitMode));if(this.splitMode)this.setRatio(session.splitRatio??.5,false);
    const active = session.files.find(t => t.id !== this.primaryChatTab(session) && t.id === (this.splitMode?session.splitTab:session.active));
    if (this.activeBrowser !== active?.browser) {
      this.activeBrowser?.clear();
      this.activeBrowser = active?.browser;
      this.browserTabs?.select();
    }
    // Keep the visible tool mounted across resizing (including its focus and scroll).
    if(this.panel.firstElementChild!==active?.body)this.panel.replaceChildren(...(active?[active.body]:[]));
    this.showHtmlPreview(active?.html);
    if(active?.chatId&&!active.childView)active.childView=new SideChatView(this,session,active);
    if(this.activeSideView!==active?.childView){
      this.activeSideView?.setVisible(false);this.activeSideView=active?.childView;this.activeSideView?.setVisible(true);
    }
    if(active?.agent&&!active.agentChat)active.agentChat=new AgentChat(this,session,active);
    if(this.activeAgentChat!==active?.agentChat){
      this.activeAgentChat?.setVisible(false);
      this.activeAgentChat=active?.agentChat;
      this.activeAgentChat?.setVisible(true);
    }
    if (active) {
      for (const node of active.body.querySelectorAll('.wb-file-list,.wb-preview-content,.wb-git-list,.wb-git-diff,.wb-branch-list,.wb-side-messages')) node.scrollTop = this.scrollPositions.get(node) || 0;
      for (const stage of active.body.querySelectorAll('.wb-pdf-stage,.wb-source-body')) { const position=this.scrollPositions.get(stage); if(position){stage.scrollTop=position.top;stage.scrollLeft=position.left;} }
    }
    if(restoreMain)this.chat.querySelector('.timeline').scrollTop=session.scroll;
    this.refreshThumbnails();
  }
  showHtmlPreview(html) {
    if(this.activeHtml===html)return;
    this.activeHtml?.setVisible(false);this.activeHtml=html;html?.setVisible(true);
  }
  back() {
    if (this.previewFullscreen) { this.closePreviewFullscreen(); return true; }
    const floating=this.panel.querySelector('.wb-float'); if(floating){floating.querySelector('.wb-float-close').click();return true;}
    const session=this.current,files=session?.files.find(tab=>tab.id==='files');
    const viewingFiles=files&&(this.splitMode?session.splitTab==='files':session.active==='files');
    if(viewingFiles&&files.parentPath!=null&&session.directory!==files.initialDirectory){this.directory(session,files,files.parentPath);return true;}
    if(this.splitMode){if(!viewingFiles)return false;session.splitTab=null;this.select('chat');return true;}
    if(!this.isFileVisible)return false;
    this.select('chat');return true;
  }
  async close(id) {
    const session = this.current, index = session.files.findIndex(t => t.id === id);
    if (index < 0) return;
    const closingChat = !!session.files[index].chatId;
    if (session.files[index].chatId === session.chatId && session.chatId!==session.id) {
      const selected = session.chatId === session.files[index].chatId;
      session.files[index].childView?.dispose();
      session.files.splice(index, 1);
      if (selected) return this.openChat(session.id, session.host);
      this.paint(); return;
    }
    if (id === 'files') this.cancelLocate();
    if (this.previewFullscreen?.tab === session.files[index]) this.closePreviewFullscreen();
    if (!session.files[index] || session.files[index].id !== id) return;
    session.files[index].childView?.dispose();
    if(session.files[index].browser)this.browserTabs.dismiss(session.files[index].browser.id);
    if(session.files[index].agent){
      (session.dismissedAgents??=new Set()).add(id);session.files[index].agentChat?.dispose();
    }
    session.files[index].controller?.abort(); session.files[index].pdf?.dispose(); session.files[index].html?.dispose(); session.files[index].markdown?.dispose(); session.files[index].fileFont?.dispose(); session.files[index].git?.dispose(); session.files[index].terminal?.dispose(); session.files[index].agents?.dispose(); session.files[index].sideChat?.dispose(); session.files.splice(index, 1);
    if(session.splitTab===id){
      const primary=this.primaryChatTab(session);
      const adjacent=[...session.files.slice(index),...session.files.slice(0,index).reverse()].find(tab=>tab.id!==primary&&(closingChat||!tab.chatId));
      session.splitTab=!this.canSplit()&&id.startsWith('child:')?null:adjacent?.id||null;
    }
    if(session.lastToolTab===id)session.lastToolTab=session.splitTab||session.files.find(t=>!t.chatId)?.id||null;
    const wasActive=session.active===id;
    if(wasActive){
      const chatTab=session.chatId&&session.chatId!==session.id?'child:'+session.chatId:'chat';
      session.active=session.splitTab||(id.startsWith('agent:')||id.startsWith('child:')?chatTab:session.files.some(t=>t.id==='files')?'files':'chat');
    }
    if (this.current !== session) return;
    if (wasActive) this.select(session.active); else this.paint();
  }
  files(split = false) {
    const session = this.current; if (!session) return;
    if (!session.files.some(t => t.id === 'files')) {
      const tab = {id: 'files', name: BridgeI18n.t('파일'), body: this.node('div', 'wb-browser')}; session.files.unshift(tab);
      this.directory(session, tab, session.directory);
    }
    if (split && this.canSplit()) this.split('files');
    else this.select('files');
  }
  referenceFile(session, info) {
    const input=this.composer;
    if(session!==this.current||!input||input.disabled||input.readOnly)return false;
    if(info.projectPath===null){this.notify(BridgeI18n.t('현재 채팅 프로젝트의 파일만 첨부할 수 있습니다.'));return false;}
    if(typeof info.projectPath==='string')info={...info,path:info.projectPath};
    if(!this.attachReference?.(info))return false;
    this.select('chat');this.onReference?.();input.focus();return true;
  }
  cancelLocate() {
    this.locateGeneration=(this.locateGeneration||0)+1;
    const state=this.locateState;if(!state)return;
    this.locateState=null;
    if(state.frame!==undefined)cancelAnimationFrame(state.frame);
    if(state.timer!==undefined)clearTimeout(state.timer);
    this.stopLocateInput(state);
    state.row?.classList.remove('wb-locate-highlight');
  }
  stopLocateInput(state) {
    if(!state.motionList)return;
    for(const event of ['wheel','touchstart','pointerdown'])state.motionList.removeEventListener(event,state.motionInterrupt);
    state.motionList=null;
  }
  watchLocateInput(state,list) {
    state.motionList=list;
    state.motionInterrupt=()=>{if(this.locateState===state)this.cancelLocate();};
    for(const event of ['wheel','touchstart','pointerdown'])list.addEventListener(event,state.motionInterrupt,{passive:true});
  }
  locateValid(state) {
    return this.locateState===state&&this.current===state.session&&this.sessions.get(state.session.key)===state.session&&
      state.session.files.includes(state.tab)&&this.isVisible(state.session,state.tab)&&state.session.directory===state.directory;
  }
  async locate(session,path) {
    if(session!==this.current)return;
    this.cancelLocate();
    const generation=this.locateGeneration;
    if(!/^(?:[a-z]:[\\/]|\/)/i.test(path)){
      const info=await this.request(this.url(session,'info',path));
      if(session!==this.current||generation!==this.locateGeneration)return;
      path=info.absolutePath;
    }
    path=path.replaceAll('\\','/');
    const slash=path.lastIndexOf('/'),directory=path.slice(0,slash)||(path.startsWith('/')?'/':'');
    const parent=/^[a-z]:$/i.test(directory)?directory+'/':directory;
    let tab=session.files.find(t=>t.id==='files');
    const loadedRow=tab?.list&&Array.from(tab.list.children).find(row=>row.dataset.path===path);
    const reusable=tab?.loaded&&tab.list&&session.directory===parent&&session.search===''&&
      (loadedRow||(session.hidden&&Number.isInteger(tab.next)));
    session.search='';if(!reusable)session.hidden=true;
    if(!tab){tab={id:'files',name:BridgeI18n.t('파일'),body:this.node('div','wb-browser')};session.files.unshift(tab);}
    const state=this.locateState={session,tab,directory:parent,row:null};
    this.select('files');
    if(!reusable){const reading=this.directory(session,tab,parent,false,state);this.watchLocateInput(state,tab.list);await reading;}
    else{
      if(tab.loading&&loadedRow){tab.controller?.abort();tab.loading=false;}
      this.watchLocateInput(state,tab.list);
    }
    while(this.locateValid(state)&&Number.isInteger(tab.next)&&!Array.from(tab.list.children).some(row=>row.dataset.path===path)){
      const next=tab.next;await this.directory(session,tab,state.directory,true,state);if(tab.next===next)break;
    }
    if(!this.locateValid(state))return;
    const row=Array.from(tab.list.children).find(row=>row.dataset.path===path);
    if(!row){this.cancelLocate();return;}
    state.row=row;
    const list=tab.list,view=list.getBoundingClientRect(),bounds=row.getBoundingClientRect();
    const reduced=window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;
    const arrive=()=>{
      if(!this.locateValid(state)||tab.list!==list||!list.contains(row))return;
      state.frame=undefined;this.stopLocateInput(state);row.focus({preventScroll:true});row.classList.remove('wb-locate-highlight');
      // Restart the visual cue when the same row is located again.
      void row.offsetWidth;row.classList.add('wb-locate-highlight');
      state.timer=setTimeout(()=>{if(this.locateState===state){row.classList.remove('wb-locate-highlight');this.locateState=null;}},reduced?3000:3400);
    };
    if(bounds.top>=view.top&&bounds.bottom<=view.bottom){arrive();return;}
    const height=bounds.bottom-bounds.top;
    const target=Math.max(0,Math.min(list.scrollHeight-list.clientHeight,list.scrollTop+bounds.top-view.top-(list.clientHeight-height)/2));
    if(reduced){list.scrollTop=target;arrive();return;}
    const from=list.scrollTop,delta=target-from;
    if(!delta){arrive();return;}
    let start=null;
    const tick=now=>{
      if(!this.locateValid(state))return;
      if(!Number.isFinite(now)){list.scrollTop=target;arrive();return;}
      if(start===null)start=now;
      const progress=Math.min(1,(now-start)/300),eased=1-(1-progress)**3;
      list.scrollTop=from+delta*eased;
      if(progress<1)state.frame=requestAnimationFrame(tick);else arrive();
    };
    state.frame=requestAnimationFrame(tick);
  }
  newTab() {
    if (!this.current) return;
    const dialog = this.node('dialog', 'picker wb-new-tab'), head = this.node('div', 'picker-head');
    head.append(this.node('h2', '', BridgeI18n.t('새 탭')), this.button('×', () => dialog.close(), BridgeI18n.t('닫기')));
    const choices = this.node('div', 'wb-tab-choices');
    for (const [name, description, action] of [[BridgeI18n.t('파일'), BridgeI18n.t('프로젝트 파일 찾아보기, 업로드 및 다운로드'), () => this.files()], ['Git', BridgeI18n.t('기록, 준비, 커밋 및 분기'), () => this.git()], [BridgeI18n.t('단말기'), BridgeI18n.t('명령 실행, 출력 빌드 및 보기'), () => this.terminal()], [BridgeI18n.t('보조 채팅'), BridgeI18n.t('네이티브 보조 채팅 만들기 또는 이어가기'), () => this.sideChat()], [BridgeI18n.t('하위 에이전트'), BridgeI18n.t('작업 관계 및 실행 기록 보기'), () => this.agents()]]) {
      const button = this.button('', () => { dialog.close(); action(); }, name);
      button.append(this.node('strong', '', name), this.node('span', '', description));
      const capability=name===BridgeI18n.t('단말기')?'terminal':name===BridgeI18n.t('보조 채팅')?'sideChat':null;
      const unavailable=this.current.provider&&(name===BridgeI18n.t('보조 채팅')||name===BridgeI18n.t('하위 에이전트')&&this.current.capabilities?.tasks!==true)
        ||this.current.access?.canUseSideChat===false&&['보조 채팅','하위 에이전트'].map(BridgeI18n.t).includes(name)
        ||capability&&this.current.capabilities?.[capability]===false;
      if(unavailable){button.disabled=true;button.lastChild.textContent=BridgeI18n.t('이 클라이언트는 아직 이 기능을 제공하지 않습니다.');}
      choices.append(button);
    }
    if (this.browserTabsEnabled && this.current.host === 'local' && (!this.current.provider || this.current.provider === 'codex')) {
      const session=this.current, thread=session.chatId, tabs=this.browserTabs;
      const run=action=>{
        dialog.close();
        if(session===this.current&&thread===session.chatId&&tabs.session===session)action();
      };
      const find=this.button('Find open browser tabs',()=>run(()=>tabs.findTabs()));
      const create=this.button('',()=>run(()=>tabs.open()),'Browser');
      create.append(this.node('strong','','Browser'),this.node('span','','Open a new tab in Codex'));
      find.disabled=create.disabled=!!(tabs.opening||tabs.finding);
      choices.append(find,create);
    }
    dialog.append(head, choices); dialog.addEventListener('close', () => dialog.remove()); document.body.append(dialog); dialog.showModal();
  }
  git() {
    const session = this.current; if (!session) return;
    if (!session.files.some(tab => tab.id === 'git')) {
      const tab = {id: 'git', name: 'Git', body: this.node('div', 'wb-git')};
      session.files.push(tab); tab.git = new GitPanel(this, session, tab); tab.git.load();
    }
    this.select('git');
  }
  agents(agent=null,parentId=this.current?.id) {
    const session=this.current;if(!session)return;
    if(agent){
      const id='agent:'+agent.id;
      session.dismissedAgents?.delete(id);this.updateAgentTabs(parentId,[agent]);
      if(session.files.some(tab=>tab.id===id))this.select(id);
      return;
    }
    const id=parentId===session.id?'agents':'agents:'+parentId;
    let tab=session.files.find(tab=>tab.id===id);
    if(!tab) {
      tab={id,name:BridgeI18n.t('하위 에이전트'),body:this.node('div','wb-agents')};
      session.files.push(tab);tab.agents=new AgentsPanel(this,session,tab,parentId);
    }
    this.select(id);
  }
  updateAgentTabs(parentId,agents,directory=null){
    const session=this.current;
    if(!session||session.provider&&session.provider!=='codex')return;
    if(parentId===session.chatId&&session.access?.canUseSideChat===false)return;
    let previous;
    if(directory){
      const snapshots=session.agentDirectories??=new Map();
      previous=snapshots.get(parentId);
      snapshots.set(parentId,new Set(directory.agents.map(agent=>agent.id)));
      const index=session.files.find(tab=>tab.agents?.parentId===parentId);
      index?.agents.renderAgents(directory);
    }
    let changed=false;
    for(const agent of agents){
      if(!agent.id)continue;
      const id='agent:'+agent.id,tab=session.files.find(item=>item.id===id);
      const name=agent.nickname||agent.path?.split('/').filter(Boolean).pop()||agent.taskName||agent.title;
      if(tab){
        if(name&&name!==tab.name){tab.name=name;changed=true;}
      }else if(!session.dismissedAgents?.has(id)&&(!directory||!agent.archived&&
               (previous?!previous.has(agent.id):directory.createdSinceOpen?.has(agent.id)))){
        session.files.push({id,agent,parentId,name:name||BridgeI18n.t('하위 에이전트'),body:this.node('div','wb-agent-view')});
        changed=true;
      }
    }
    if(changed)this.paintTabs(session);
  }
  sideChatTab(session,chat){
    let tab=session.files.find(item=>item.chatId===chat.id);
    if(!tab){tab={id:'child:'+chat.id,chatId:chat.id,name:BridgeI18n.t('보조 채팅'),body:this.node('div','wb-child-view')};session.files.push(tab);}
    Object.assign(tab,{temporary:chat.temporary??tab.temporary,archived:chat.archived??tab.archived});
    if(chat.title){tab.name=chat.title;tab.explicitChatName=chat.name;tab.titleIsDefault=chat.titleIsDefault;}
    return tab;
  }
  sideChat() {
    const session=this.current;if(!session||session.access?.canUseSideChat===false)return;
    if(!session.files.some(tab=>tab.id==='sidechat')) {
      const tab={id:'sidechat',name:BridgeI18n.t('보조 채팅'),body:this.node('div','wb-side-content')};
      session.files.push(tab);tab.sideChat=new SideChatPanel(this,session,tab);
    }
    this.select('sidechat');
  }
  async terminal() {
    const session=this.current;if(!session)return;
    try { if(window.BridgeFeatures)await window.BridgeFeatures.load('terminal'); }
    catch(error){this.notify(BridgeI18n.t('터미널을 로드하지 못했습니다. 다시 시도해 주세요.'));return;}
    if(this.current!==session)return;
    if(!session.files.some(tab=>tab.id==='terminal')) {
      const tab={id:'terminal',name:BridgeI18n.t('단말기'),body:this.node('div','wb-terminal')};
      session.files.push(tab);tab.terminal=new TerminalPanel(this,session,tab);
    }
    this.select('terminal');
  }
  directoryParent(path){
    const value=path.replaceAll('\\','/').replace(/\/+$/,'');
    if(!/^(?:\/|[a-z]:\/)/i.test(value)||/^\/\/[^/]+\/[^/]+$/.test(value))return null;
    const parent=value.slice(0,value.lastIndexOf('/'))||'/';
    return /^[a-z]:$/i.test(parent)?parent+'/':parent;
  }
  async directory(session, tab, path, append = false, locateState = null) {
    if(this.locateState&&this.locateState!==locateState)this.cancelLocate();
    tab.controller?.abort(); const controller = tab.controller = new AbortController();tab.loading=true;
    if (!append) {
      if (session === this.current) this.stopThumbnails();
      session.directory = path; tab.parentPath=this.directoryParent(path);tab.next=null;tab.loaded=false;tab.body.replaceChildren();
      const toolbar = this.node('div', 'wb-toolbar');
      tab.up = this.button('‹', () => this.directory(session, tab, tab.parentPath), '상위 디렉터리');tab.up.disabled=true;
      const address=this.node('form','wb-address'),crumb=this.node('input','wb-path');crumb.value=path;crumb.type='text';crumb.spellcheck=false;
      crumb.dataset.i18nAriaLabel='전체 디렉터리 경로';crumb.setAttribute('aria-label',BridgeI18n.t('전체 디렉터리 경로'));crumb.placeholder=session.project||BridgeI18n.t('이 채팅의 프로젝트 디렉토리');
      address.onsubmit=event=>{event.preventDefault();session.search='';this.directory(session,tab,crumb.value.trim());};
      const go=this.button('前往',()=>address.requestSubmit());address.append(crumb,go);
      tab.upload=this.button('上传',()=>this.uploadDialog(session,tab,session.directory));tab.upload.disabled=true;
      toolbar.append(tab.up,address,this.button('↻',()=>this.directory(session,tab,session.directory),'刷新目录'),tab.upload);
      const filters = this.node('div', 'wb-filters');
      const search = this.node('input'); search.type = 'search'; search.setAttribute("data-i18n-placeholder",'이 디렉토리 검색');search.placeholder = BridgeI18n.t('이 디렉토리 검색'); search.setAttribute("data-i18n-aria-label",'이 디렉토리 검색');search.setAttribute('aria-label', BridgeI18n.t('이 디렉토리 검색')); search.value = session.search;
      const form = this.node('form', 'wb-search'); form.append(search, this.button(BridgeI18n.t('찾다'), () => { session.search = search.value; this.directory(session, tab, session.directory); }));
      form.onsubmit = e => { e.preventDefault(); session.search = search.value; this.directory(session, tab, session.directory); };
      const label = this.node('label'), hidden = this.node('input'); hidden.type = 'checkbox'; hidden.checked = session.hidden;
      hidden.onchange = () => { session.hidden = hidden.checked; this.directory(session, tab, session.directory); }; label.append(hidden, this.node('span', '', '숨겨진 파일'));
      filters.append(form, label); tab.list = this.node('div', 'wb-file-list'); tab.status = this.node('p', 'wb-status', BridgeI18n.t('파일 로드 중…')); tab.status.setAttribute('role', 'status');
      const summary=this.node('div','wb-file-summary');
      tab.project=this.button('프로젝트 폴더로 돌아가기',()=>{session.search='';this.directory(session,tab,session.project);});
      tab.project.disabled=!session.project||path===session.project;
      const sort=this.node('select','wb-file-sort');sort.setAttribute('aria-label',BridgeI18n.t('文件排序'));sort.dataset.i18nAriaLabel='文件排序';
      for(const [value,label] of [['name-asc','名称升序'],['name-desc','名称降序'],['modified-desc','修改时间降序'],['modified-asc','修改时间升序'],['size-desc','大小降序'],['size-asc','大小升序']]){
        const option=this.node('option','',label);option.value=value;sort.append(option);
      }
      sort.value=session.sort||'name-asc';sort.onchange=()=>{session.sort=sort.value;this.directory(session,tab,session.directory);};
      summary.append(tab.status,sort,tab.project);tab.body.append(toolbar, filters, summary, tab.list);
    }
    try {
      const url = this.url(session, '', path) + '&hidden=' + session.hidden + '&search=' + encodeURIComponent(session.search) + '&offset=' + (append ? tab.next : 0) + '&sort=' + (session.sort || 'name-asc');
      const result = await this.request(url, undefined, controller.signal);
      if (controller.signal.aborted || tab.controller!==controller || this.sessions.get(session.key)!==session || !session.files.includes(tab) || session.directory!==path) return;
      session.project=result.project;session.directory=result.path;
      tab.project.disabled=!result.project||result.path===result.project;
      if(!path)tab.initialDirectory=result.path;
      if(locateState)locateState.directory=result.path;
      tab.parentPath=result.parentPath;tab.projectPath=result.projectPath;tab.up.disabled=result.parentPath==null;tab.upload.disabled=false;
      const crumb=tab.body.querySelector('.wb-path');crumb.value=result.path;crumb.title=result.path;
      delete tab.status.dataset.i18n;
      tab.status.replaceChildren(...(result.total ? [this.node('span', '', String(result.total)), this.node('span', '', '아이템 ·'), this.node('span', '', session.host === 'local' ? '이 컴퓨터에 있는 파일' : 'SSH 호스트의 파일')] : [this.node('span', '', '이 디렉터리에 일치하는 파일이 없습니다.')]));
      tab.body.querySelector('.wb-load-more')?.remove();
      for (const entry of result.entries) {
        const row = this.raw(this.button('', () => { if (entry.kind === 'directory') { session.search = ''; this.directory(session, tab, entry.path); } else this.preview(session, entry); }, entry.name));
        row.dataset.path=entry.path;window.BridgeFileActions?.bindRow(row,this,session,entry);
        row.className = 'wb-file'; row.disabled = entry.kind === 'blocked';
        row.append(this.fileIcon(entry), this.raw(this.node('span', 'wb-file-name', entry.name)), this.node('span', 'wb-file-meta', entry.kind === 'directory' ? BridgeI18n.t('접는 사람') : entry.kind === 'blocked' ? BridgeI18n.t('링크 또는 특수 파일') : this.size(entry.size)));
        tab.list.append(row);
      }
      tab.next = result.nextOffset;tab.loaded=true;
      if (tab.next !== null) { const more = this.button(BridgeI18n.t('더 로드하기'), () => this.directory(session, tab, session.directory, true)); more.className = 'wb-load-more'; tab.body.append(more); }
      if (session === this.current) this.refreshThumbnails();
    } catch (error) { if (!controller.signal.aborted && this.sessions.has(session.key) && error.name !== 'AbortError') { tab.status.textContent=BridgeI18n.t(error.message); tab.status.classList.add('error'); } }
    finally {if(tab.controller===controller)tab.loading=false;}
  }
  openPreviewFullscreen(session, tab, content, trigger) {
    if (this.previewFullscreen || session !== this.current || !tab.body.contains(content)) return;
    const body = tab.body, inerted = [];
    for (let node = body; node.parentElement; node = node.parentElement) {
      for (const sibling of node.parentElement.children) if (sibling !== node && !sibling.inert) { sibling.inert = true; inerted.push(sibling); }
    }
    const onKeydown = event => {
      if (event.key === 'Escape') { event.preventDefault(); this.closePreviewFullscreen(); return; }
      if (event.key !== 'Tab') return;
      const controls = [...body.querySelectorAll('a[href],button,iframe,[tabindex]')].filter(node => !node.hidden && !node.disabled && node.getClientRects().length);
      const first = controls[0], last = controls.at(-1);
      if (!first) { event.preventDefault(); trigger.focus(); }
      else if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
      else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
    };
    const onFocus = event => { if (!body.contains(event.target)) trigger.focus(); };
    this.previewFullscreen = {body, trigger, tab, session, inerted, onKeydown, onFocus};
    body.classList.add('wb-preview-fullscreen');
    body.setAttribute('role', 'dialog'); body.setAttribute('aria-modal', 'true'); body.setAttribute('aria-label', tab.name);
    this.previewFullscreenLabel(trigger, true);
    document.addEventListener('keydown', onKeydown, true);
    document.addEventListener('focusin', onFocus, true);
    trigger.focus({preventScroll:true});
  }
  closePreviewFullscreen() {
    const state = this.previewFullscreen; if (!state) return;
    this.previewFullscreen = null;
    const {body, trigger, inerted, onKeydown, onFocus} = state;
    document.removeEventListener('keydown', onKeydown, true);
    document.removeEventListener('focusin', onFocus, true);
    body.classList.remove('wb-preview-fullscreen');
    body.removeAttribute('role'); body.removeAttribute('aria-modal'); body.removeAttribute('aria-label');
    for (const node of inerted) node.inert = false;
    this.previewFullscreenLabel(trigger, false);
    if (trigger.isConnected) trigger.focus({preventScroll:true});
  }
  previewFullscreenLabel(button, active) {
    const label = active ? '전체 화면 종료' : '전체화면', description = active ? '전체 화면 종료' : '전체 화면 미리보기';
    button.dataset.i18n = label; button.textContent = BridgeI18n.t(label);
    button.dataset.i18nAriaLabel = description; button.dataset.i18nTitle = description;
    button.setAttribute('aria-label', BridgeI18n.t(description)); button.title = BridgeI18n.t(description);
  }
  markdownPreview(session, tab, content, result) {
    const modes=this.node('div','wb-preview-modes');
    const reading=this.button('독서',()=>show('reading',true));
    const source=this.button('소스 코드',()=>show('source',true));
    const copy=this.button('복사',()=>window.BridgeClipboard.copyWithFeedback(()=>result.text,copy,this.notify),'코드 복사');
    reading.className=source.className='wb-preview-mode';copy.className='wb-source-copy message-copy';modes.append(reading,source);
    const positions={reading:{top:0,left:0},source:{top:0,left:0}};
    let mode=null,scope=null,sourceView=null,sourcePosition={top:0,left:0};
    const dispose=()=>{window.BridgeMermaidCards?.clearScope(scope);scope=null;};
    const show=(next,remember=false)=>{
      if(mode===next)return;
      if(mode)positions[mode]={top:content.scrollTop,left:content.scrollLeft};
      if(mode==='source'){const body=sourceView.querySelector('.wb-source-body');sourcePosition={top:body.scrollTop,left:body.scrollLeft};}
      dispose();mode=next;
      if(remember)try{localStorage.setItem('bridge-file-markdown-mode',mode);}catch{}
      reading.setAttribute('aria-pressed',String(mode==='reading'));source.setAttribute('aria-pressed',String(mode==='source'));
      if(mode==='reading'){
        scope=window.BridgeMermaidCards?.createScope();content.__mermaidScope=scope;content.__mermaidIdentity=session.key+'|'+tab.id;
        content.replaceChildren();renderMarkdown(content,result.text);
      }else{
        delete content.__mermaidScope;delete content.__mermaidIdentity;
        sourceView ||= BridgeSourceView.create({name:result.name,text:result.text,location:tab.sourceLocation});
        content.replaceChildren(sourceView);
        const body=sourceView.querySelector('.wb-source-body');body.scrollTop=sourcePosition.top;body.scrollLeft=sourcePosition.left;
      }
      content.scrollTop=positions[mode].top;content.scrollLeft=positions[mode].left;
      this.scrollPositions.set(content,content.scrollTop);
    };
    tab.markdown={dispose};
    tab.showSourceLocation=()=>{show('source');BridgeSourceView.locate(content.firstChild,tab.sourceLocation.start,tab.sourceLocation.end);};
    let initial='reading';try{if(localStorage.getItem('bridge-file-markdown-mode')==='source')initial='source';}catch{}
    show(tab.sourceLocation?'source':initial);
    return {modes,copy};
  }
  async openSourceLocation(session, path, start, end = start) {
    if (session !== this.current || !path || !Number.isInteger(start) || start < 1 || start > 1000000 || !Number.isInteger(end) || end < start || end > 1000000) return;
    await this.preview(session, {path, name:path.split('/').pop(), sourceLocation:{start,end}});
  }
  async preview(session, entry) {
    if (session !== this.current) return;
    const imageContext={provider:session.provider||'codex',id:session.id,host:session.host||'local'};
    const imageComposerScope=window.BridgeImageViewer?.composerScope(imageContext);
    const id = 'file:' + entry.path;
    if (session.files.some(t => t.id === id)) { this.select(id); const tab=session.files.find(t=>t.id===id); if(entry.sourceLocation) {tab.sourceLocation=entry.sourceLocation;tab.showSourceLocation?.();} return; }
    if (session.files.filter(t => t.id.startsWith('file:')).length >= 8) { this.notify(BridgeI18n.t('최대 8개의 파일을 열 수 있습니다. 먼저 탭을 닫으세요.')); return; }
    const tab = {id, name: entry.name, sourceLocation:entry.sourceLocation, body: this.node('div', 'wb-preview'), controller: new AbortController()}; session.files.push(tab);
    tab.body.append(this.node('p', 'wb-status', BridgeI18n.t('파일 로드 중…'))); this.select(id);
    try {
      const pdf = /\.pdf$/i.test(entry.name);
      const downloadUrl = this.url(session, 'download', entry.path);
      const result = pdf
        ? {...await this.request(downloadUrl + '&info=1', undefined, tab.controller.signal), kind:'pdf'}
        : await this.request(this.url(session, 'preview', entry.path), undefined, tab.controller.signal);
      if (window.BridgeFeatures && ['pdf','text'].includes(result.kind)) {
        await window.BridgeFeatures.load('files');
        if(result.kind==='text')await window.BridgeFeatures.load('syntax').catch(()=>{});
      }
      if (window.BridgeFeatures && result.kind === 'text' && /\.md$/i.test(result.name)) await window.BridgeFeatures.load('chat');
      if (tab.controller.signal.aborted || !this.sessions.has(session.key) || !session.files.includes(tab)) return;
      const head = this.node('div', 'wb-preview-head'), title = this.node('div', 'wb-preview-title'), actions = this.node('div', 'wb-preview-actions');
      title.append(this.raw(this.node('strong', '', result.name)), this.node('small', '', this.size(result.size) + ' · ' + entry.path));
      head.append(title, actions);
      { const download = this.node('a', 'wb-download', '다운로드'); download.href = pdf && result.size > result.clickDownloadMiB * 1024 * 1024 ? downloadUrl + '&explicit=1' : downloadUrl; download.download = result.name; download.dataset.i18nAriaLabel = '파일 내려받기'; download.setAttribute('aria-label', BridgeI18n.t('파일 내려받기')); actions.append(download); }
      const content = this.node('div', 'wb-preview-content');
      let modes = null, copyAction = null;
      if (result.kind === 'pdf') {
        tab.pdf = BridgePdfPreview.create({url:downloadUrl, info:result});
        content.classList.add('wb-pdf-content'); content.append(tab.pdf.element);
      } else if (result.kind === 'image') { const image = this.node('img'); image.src = 'data:' + result.mime + ';base64,' + result.data; image.alt = result.name; window.BridgeImageViewer?.registerWorkspaceImage(image, result, imageContext, imageComposerScope, downloadUrl); content.append(image); }
      else if (result.kind === 'text') {
        tab.fileFont=FileFont.control(this);actions.append(tab.fileFont.element);
        if (/\.md$/i.test(result.name)) { const markdown=this.markdownPreview(session,tab,content,result);modes=markdown.modes;copyAction=markdown.copy; }
        else if (/\.html?$/i.test(result.name)) {
          modes = this.node('div', 'wb-preview-modes');
          const preview = this.button('시사', () => show('preview'));
          const source = this.button('소스 코드', () => show('source'));
          const copy = this.button('복사', () => window.BridgeClipboard.copyWithFeedback(() => result.text, copy, this.notify), '코드 복사');
          preview.className = source.className = 'wb-preview-mode'; copy.className = 'wb-source-copy message-copy';
          modes.append(preview, source); copyAction = copy;
          const show = mode => {
            tab.html?.dispose(); tab.html = null;
            preview.setAttribute('aria-pressed', String(mode === 'preview'));
            source.setAttribute('aria-pressed', String(mode === 'source'));
            copy.hidden = mode !== 'source';
            tab.fileFont.setZoom(mode === 'preview');
            if (mode === 'preview') { tab.html = BridgeHtmlPreview.create({text:result.text, onEscape:() => { if (this.previewFullscreen?.tab === tab) this.closePreviewFullscreen(); }}); content.replaceChildren(tab.html.element); }
            else content.replaceChildren(BridgeSourceView.create({name:result.name, text:result.text, location:tab.sourceLocation}));
            if(content.isConnected)this.showHtmlPreview(tab.html||undefined);
          };
          tab.showSourceLocation = () => { show('source'); BridgeSourceView.locate(content.firstChild, tab.sourceLocation.start, tab.sourceLocation.end); };
          show(tab.sourceLocation ? 'source' : 'preview');
        }
        else {
          const copy = this.button('복사', () => window.BridgeClipboard.copyWithFeedback(() => result.text, copy, this.notify), '코드 복사');
          copy.className = 'wb-source-copy message-copy'; copyAction = copy;
          content.append(BridgeSourceView.create({name:result.name, text:result.text, location:tab.sourceLocation}));
        }
      } else content.append(this.node('p', 'wb-empty', BridgeI18n.t(result.size > 512 * 1024 ? '512 KB가 넘는 파일은 미리 볼 수 없습니다. 이 파일을 다운로드하여 열어보세요.' : '이 파일은 UTF-8 텍스트나 지원되는 이미지가 아닙니다. 다운로드하여 열어보세요.')));
      if (['pdf','image','text'].includes(result.kind)) {
        const fullscreen = this.button('전체화면', () => this.previewFullscreen?.tab === tab ? this.closePreviewFullscreen() : this.openPreviewFullscreen(session, tab, content, fullscreen), '전체 화면 미리보기');
        fullscreen.className = 'wb-preview-expand'; actions.append(fullscreen);
      }
      if (copyAction) actions.append(copyAction);
      tab.body.replaceChildren(...(modes ? [head, modes, content] : [head, content]));
      if(content.isConnected&&tab.html)this.showHtmlPreview(tab.html);
      if (result.kind === 'text') {
        tab.showSourceLocation ||= () => { content.replaceChildren(BridgeSourceView.create({name:result.name, text:result.text, location:tab.sourceLocation})); BridgeSourceView.locate(content.firstChild, tab.sourceLocation.start, tab.sourceLocation.end); };
        if (tab.sourceLocation) tab.showSourceLocation();
      }
      if (tab.pdf) tab.pdf.load();
    } catch (error) { if (error.name !== 'AbortError') tab.body.replaceChildren(this.node('p', 'wb-status error', error.message), this.button(BridgeI18n.t('다시 시도'), () => { this.close(id); this.preview(session, entry); })); }
  }
  uploadDialog(session, tab, directory) {
    if(typeof directory!=='string')return;
    const viewedDirectory=session.directory;
    const projectPath=typeof tab.projectPath==='string'?tab.projectPath:null;
    const hostUpload=projectPath===null;
    const dialog = this.node('dialog', 'picker wb-upload'), form = this.node('form');
    const file = this.node('input'); file.type = 'file'; file.required = true; file.setAttribute("data-i18n-aria-label",'업로드할 파일을 선택하세요');file.setAttribute('aria-label', BridgeI18n.t('업로드할 파일을 선택하세요'));
    const name = this.node('input'); name.required = true; name.setAttribute("data-i18n-aria-label",'파일 이름');name.setAttribute('aria-label', BridgeI18n.t('파일 이름')); name.setAttribute("data-i18n-placeholder",'파일 이름');name.placeholder = BridgeI18n.t('파일 이름');
    file.onchange = () => { name.value = file.files[0]?.name || ''; };
    const error = this.node('p', 'error'); error.setAttribute('role', 'alert'); const progress = this.node('progress'); progress.max = 100; progress.value = 0; progress.hidden = true;
    const status = this.node('p', 'wb-status'); status.setAttribute('role', 'status');
    const submit = this.node('button', 'primary', BridgeI18n.t('여기에 업로드하세요')); submit.type = 'submit';
    const cancel = this.button(BridgeI18n.t('취소'), () => dialog.close()); cancel.className = 'wb-upload-cancel'; const actions = this.node('div', 'wb-upload-actions'); actions.append(cancel, submit);
    const help=hostUpload?'单个文件最多 20 MB。同名文件不会被覆盖。':'Existing files are kept. Interrupted uploads can be resumed.';
    form.append(this.node('h2', '', BridgeI18n.t('파일 업로드')), this.node('p', 'wb-upload-target', BridgeI18n.t('다음 위치에 저장:') + directory), file, name, this.node('p', 'muted', BridgeI18n.t(help)), progress, status, error, actions);
    dialog.append(form); document.body.append(dialog);
    let transfer,hostController;
    const discard = () => {
      if (!transfer) return;
      transfer.controller.abort();
      this.uploadPart(transfer, 'cancel').catch(() => {});
      if (this.uploadController === transfer.controller) this.uploadController = null;
      transfer = null;
    };
    dialog.onclose = () => { discard(); hostController?.abort(); dialog.remove(); };
    form.onsubmit = async event => {
      event.preventDefault(); const selected = file.files[0]; if (!selected || submit.disabled) return;
      if (!name.value || /[\\/:\x00-\x1f]/.test(name.value) || ['.', '..'].includes(name.value)) { error.textContent = BridgeI18n.t('Enter a file name without a path.'); return; }
      if(hostUpload&&selected.size>20*1024*1024){error.textContent=BridgeI18n.t('请选择不超过 20 MB 的文件，并填写不含路径的文件名');return;}
      error.textContent = ''; progress.hidden = false; progress.value = 0; submit.disabled = true; file.disabled = name.disabled = true;
      const path=hostUpload?directory.replace(/\/+$/,'')+'/'+name.value:projectPath?projectPath+'/'+name.value:name.value;
      const report=value=>{progress.value=value;status.textContent=value===100?BridgeI18n.t('저장된 파일 확인 중…'):BridgeI18n.t('업로드 중')+value+'%';};
      try {
        let result;
        if(hostUpload){
          hostController=this.uploadController=new AbortController();
          result=await this.uploadHost(this.url(session,'upload',path),selected,report,hostController.signal);
          if(!dialog.open)return;
        }else{
          if (!transfer || transfer.file !== selected || transfer.path !== path) {
            discard();
            transfer = {file:selected, path, url:this.url(session, 'upload-part', path), id:uuid(), controller:new AbortController()};
          } else if (transfer.controller.signal.aborted) transfer.controller = new AbortController();
          const current = transfer;
          this.uploadController = current.controller;
          result = await this.upload(current, report);
          if (!dialog.open || current !== transfer) return;
          if (this.uploadController === current.controller) this.uploadController = null;
          transfer = null;
        }
        dialog.close(); this.notify(result.existing ? BridgeI18n.t('일치하는 파일이 이미 저장되었습니다.') : BridgeI18n.t('파일 업로드 완료'));
        if (this.sessions.has(session.key) && session.files.includes(tab) && session.directory === viewedDirectory) this.directory(session, tab, viewedDirectory);
      } catch (failure) { error.textContent=BridgeI18n.t(failure.message); status.textContent = ''; }
      finally { if(hostController&&this.uploadController===hostController)this.uploadController=null; submit.disabled = false; file.disabled = name.disabled = false; }
    };
    dialog.showModal();
  }
  async uploadHost(url,file,progress,signal){
    const uncertain=()=>Error(BridgeI18n.t('上传结果未确认，请刷新目录核对，或重试同一文件；不会覆盖已有文件。'));
    const headers={'X-CSRF-Token':this.csrf(),'Content-Type':'application/octet-stream'};
    if(window.BridgeChannelLink?.alternate){
      const controller=new AbortController(),abort=()=>controller.abort();
      if(signal.aborted)throw uncertain();
      signal.addEventListener('abort',abort,{once:true});
      const timeout=setTimeout(abort,120000);
      try{
        const response=await fetch(url,{method:'POST',headers,body:file,signal:controller.signal}).catch(()=>{throw uncertain();});
        const result=await response.json();
        if(response.status===401)this.onUnauthorized();
        if(!response.ok)throw Error(result.error||BridgeI18n.t('上传失败'));
        progress(100);
        return result;
      }finally{
        signal.removeEventListener('abort',abort);
        clearTimeout(timeout);
      }
    }
    return new Promise((resolve,reject)=>{
      const xhr=new XMLHttpRequest(),cancel=()=>xhr.abort();
      xhr.open('POST',url);xhr.timeout=120000;
      for(const [key,value] of Object.entries(headers))xhr.setRequestHeader(key,value);
      xhr.upload.onprogress=event=>{if(event.lengthComputable)progress(Math.round(event.loaded/event.total*100));};
      xhr.onerror=xhr.ontimeout=xhr.onabort=()=>reject(uncertain());
      xhr.onloadend=()=>signal.removeEventListener('abort',cancel);
      xhr.onload=()=>{
        try{
          const result=JSON.parse(xhr.responseText);
          if(xhr.status===401)this.onUnauthorized();
          if(xhr.status<200||xhr.status>=300)throw Error(result.error||BridgeI18n.t('上传失败'));
          resolve(result);
        }catch(error){reject(error);}
      };
      if(signal.aborted){reject(uncertain());return;}
      signal.addEventListener('abort',cancel,{once:true});xhr.send(file);
    });
  }
  async uploadPart(transfer, phase, offset = 0, body = null) {
    const options = new URLSearchParams({id:transfer.id, total:transfer.file.size, phase, offset});
    const controller = new AbortController();
    const parent = transfer.controller.signal;
    const abort = () => controller.abort();
    const timer = setTimeout(abort, 120000);
    if (phase !== 'cancel') {
      if (parent.aborted) abort();
      parent.addEventListener('abort', abort, {once:true});
    }
    try {
      const response = await fetch(transfer.url + '&' + options, {method:'POST', body, signal:controller.signal,
        headers:{'X-CSRF-Token':this.csrf(), 'Content-Type':'application/octet-stream'}});
      if (response.status === 401) this.onUnauthorized();
      if (response.status === 413) throw Error(BridgeI18n.t('The gateway or reverse proxy rejected the upload chunk size.'));
      if (response.status === 507) throw Error(BridgeI18n.t('Not enough disk space for the upload.'));
      let data;
      try { data = await response.json(); } catch { throw Error(BridgeI18n.t('Upload response unavailable') + ' (HTTP ' + response.status + ')'); }
      if (!response.ok) throw Error(data.error || BridgeI18n.t('업로드 실패'));
      return data;
    } catch (e) {
      if (e instanceof TypeError || e.name === 'AbortError') throw Error(BridgeI18n.t('Retry to resume the upload.'));
      throw e;
    } finally {
      clearTimeout(timer);
      parent.removeEventListener('abort', abort);
    }
  }
  async upload(transfer, progress) {
    const file = transfer.file;
    // The same ID is retained for retries in this dialog. The host owns the offset and receipt.
    let state = await this.uploadPart(transfer, 'start');
    if (state.state === 'done') return state;
    const step = 1024 * 1024;
    let offset = state.offset;
    if (!['pending','checking'].includes(state.state) || !Number.isSafeInteger(offset) || offset < 0 || offset > file.size
        || (state.state === 'checking' && offset !== file.size))
      throw Error(BridgeI18n.t('Invalid upload response.'));
    progress(file.size ? Math.floor(100 * offset / file.size) : 100);
    while (offset < file.size) {
      const end = Math.min(file.size, offset + step);
      state = await this.uploadPart(transfer, 'chunk', offset, file.slice(offset, end));
      if (state.state !== 'pending' || state.offset !== end) throw Error(BridgeI18n.t('Invalid upload response.'));
      offset = end;
      progress(Math.floor(100 * offset / file.size));
    }
    const finishDeadline = Date.now() + 120000;
    do {
      state = await this.uploadPart(transfer, 'finish');
      if (state.state === 'checking') {
        // The verified upload ID and offset can be resumed after a stuck check.
        if (transfer.controller.signal.aborted || Date.now() >= finishDeadline)
          throw Error(BridgeI18n.t('Retry to resume the upload.'));
        await new Promise(resolve => setTimeout(resolve, 250));
      }
    } while (state.state === 'checking');
    if (state.state !== 'done' || state.size !== file.size) throw Error(BridgeI18n.t('Invalid upload response.'));
    return state;
  }
}
