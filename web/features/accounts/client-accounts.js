'use strict';
// Shared account snapshots for native clients; only the desktop host can enroll them.
class DesktopClientAccountsPanel {
  constructor({root,provider,read,request,readModels=null,desktop=false,toolbar=null,visible=null,onChanged=()=>{},onUpdate=()=>{}}){
    Object.assign(this,{root,provider,read,request,readModels,desktop,toolbar,onChanged,onUpdate});
    this.visible=visible||(()=>!document.hidden&&!root.closest('[hidden]')&&(!root.closest('dialog')||root.closest('dialog').open));
    this.value=null;this.generation=0;this.checkedAt=0;this.busy=false;this.loading=false;this.queryingId=null;this.error='';this.models=null;this.modelsOpen=false;this.modelsRevision=0;this.syncLocalCliIds=new Set();
    this.languageListener=()=>{BridgeI18n.apply(this.root);this.render();};this.visibilityListener=()=>this.resume();
    document.addEventListener('bridge-language',this.languageListener);document.addEventListener('visibilitychange',this.visibilityListener);
    this.build();this.render();
  }
  text(value){return typeof BridgeI18n==='undefined'?value:BridgeI18n.t(value);}
  node(tag,text,cls){const node=document.createElement(tag);if(text!==undefined){node.textContent=this.text(text);if(typeof BridgeI18n!=='undefined'&&Object.hasOwn(BridgeI18n.dictionary,text))node.dataset.i18n=text;}if(cls)node.className=cls;return node;}
  button(text,fn){const button=this.node('button',text);button.type='button';button.onclick=fn;return button;}
  build(){
    this.root.classList.add('accounts-panel');this.root.replaceChildren();
    const toolbar=this.toolbar||this.node('div',undefined,'accounts-toolbar');if(!this.toolbar){this.heading=this.node('h3','저장된 연결');toolbar.append(this.heading);}
    this.refreshButton=this.button(this.toolbar?'새로고침':'다시 불러오기',()=>this.refresh());if(this.toolbar)this.refreshButton.className='accounts-refresh';toolbar.append(this.refreshButton);if(!this.toolbar)this.root.append(toolbar);
    this.status=this.node('p',undefined,'account-muted');this.status.setAttribute('role','status');this.errorNode=this.node('p',undefined,'error');this.errorNode.setAttribute('role','alert');
    this.current=this.node('p',undefined,'accounts-current');this.modelsButton=this.button('사용 가능한 모델 보기',()=>this.toggleModels());this.modelsBox=this.node('div',undefined,'accounts-models');this.modelsBox.ontouchstart=()=>{this.modelsTouching=true;};this.modelsBox.ontouchend=this.modelsBox.ontouchcancel=()=>{this.modelsTouching=false;};this.modelsControls=this.node('div',undefined,'accounts-model-controls');this.modelsRefreshButton=this.button('모델 새로 고침',()=>this.loadModels(true));this.modelsUpdated=this.node('small',undefined,'account-muted');this.modelsContent=this.node('div');this.modelsControls.append(this.modelsRefreshButton,this.modelsUpdated);this.modelsBox.append(this.modelsControls,this.modelsContent);this.rows=this.node('div',undefined,'accounts-list');this.modelFallback=this.node('div',undefined,'accounts-model-fallback');this.modelFallback.append(this.modelsButton,this.modelsBox);this.root.append(this.status,this.errorNode,this.current,this.rows,this.modelFallback);
    this.management=ApiAccessEditor.management(this.root,this.node.bind(this));
    this.managementSlot=this.node('div',undefined,'accounts-management-action');this.managementSlot.hidden=true;
    this.managementDescription=this.node('p',undefined,'account-muted');this.managementButton=this.button('',()=>{});this.managementSlot.append(this.managementDescription,this.managementButton);this.management.append(this.managementSlot);
    this.hint=this.node('p',undefined,'account-muted');
    if(this.desktop){
      this.buildEditor();
      this.scanDetails=ApiAccessEditor.section(this.management,this.node.bind(this),'로컬 구성 스캔');
      const name=this.node('label',undefined,'accounts-import-name');this.importName=name;this.nameInput=this.node('input');this.nameInput.type='text';this.nameInput.maxLength=80;name.append(this.node('span','연결 이름(선택 사항)'),this.nameInput);
      this.importButton=this.button(this.provider==='deepseek'?'현재 계정 저장':'현재 연결 저장',()=>this.importCurrent());this.scanDetails.append(name,this.importButton);
      if(this.provider==='deepseek'){this.importApiButton=this.button('현재 API 저장',()=>this.importCurrent('api'));this.scanDetails.append(this.importApiButton);}this.scanDetails.append(this.hint);
    }else this.root.append(this.hint);
  }
  setManagementAction(value){
    this.managementAction=value;this.managementSlot.hidden=!value;
    if(!value)return;
    if(value.client){
      this.managementDescription.hidden=this.managementButton.hidden=true;
      this.managementConnection??=ClientLifecycle.mountConnectionModes(this.managementSlot);
      this.managementConnection.update(value.client,{disabled:!!value.disabled||this.busy||this.loading,select:value.select});return;
    }
    if(this.managementConnection)this.managementConnection.element.hidden=true;this.managementButton.hidden=false;
    this.managementDescription.textContent=this.text(value.description||'');this.managementDescription.hidden=!value.description;
    this.managementButton.textContent=this.text(value.label);this.managementButton.disabled=!!value.disabled||this.busy||this.loading;
    this.managementButton.onclick=()=>{if(!this.managementButton.disabled)return value.onClick?.();};
  }
  buildEditor(){
    this.apiDetails=ApiAccessEditor.section(this.management,this.node.bind(this),this.provider==='deepseek'?'DeepSeek 공식 API 추가':'API 연결 추가');
    this.addApiButton=this.apiDetails.children[0];this.addApiButton.onclick=event=>{event?.preventDefault();if(this.apiDetails.open)this.closeEditor();else this.openEditor({kind:'api',api:{}});};
    this.editorRoot=this.node('div');this.editor=this.node('form',undefined,'cli-access-form');this.editor.hidden=true;this.editorRoot.append(this.editor);this.apiDetails.append(this.editorRoot);
    const field=(label,type='text')=>{const wrap=this.node('label'),input=this.node(type==='textarea'?'textarea':'input');if(type!=='textarea')input.type=type;wrap.append(this.node('span',label),input);return {wrap,input};};
    this.editName=field('이름');this.editName.input.maxLength=this.provider==='claude'?120:100;this.editName.input.required=true;this.editName.input.placeholder=this.text('예: 내 API');
    this.editUrl=field('API URL','url');this.editUrl.input.maxLength=2048;this.editUrl.input.placeholder='https://api.example.com/v1';
    this.editKey=field('API 키','password');this.editKey.input.maxLength=8192;this.editKey.input.autocomplete='new-password';
    this.editModels=field('모델 ID(한 줄에 하나씩)','textarea');this.editModels.input.rows=3;
    this.authWrap=this.node('label');this.authWrap.append(this.node('span','인증방법'));this.editAuth=this.node('select');for(const value of ['bearer','x-api-key']){const option=this.node('option',value==='bearer'?'Bearer':'x-api-key');option.value=value;this.editAuth.append(option);}this.authWrap.append(this.editAuth);
    this.apiFormatWrap=this.node('label');this.apiFormatWrap.append(this.node('span','API 프로토콜'));this.editApiFormat=this.node('select');this.apiFormatWrap.append(this.editApiFormat);
    this.editHint=this.node('p',undefined,'account-muted');this.editSubmit=this.node('button','API 액세스 저장');this.editSubmit.type='submit';this.editSubmit.className='primary';this.editCancel=this.button('취소',()=>this.closeEditor());
    const actions=this.node('div',undefined,'cli-access-form-actions');actions.append(this.editCancel,this.editSubmit);
    const asField=value=>({label:value.wrap,input:value.input});
    this.apiEditor={root:this.editorRoot,form:this.editor,node:(tag,key,cls)=>this.node(tag,key??undefined,cls),t:this.text.bind(this),button:this.button.bind(this),model:asField(this.editModels),name:asField(this.editName),baseUrl:asField(this.editUrl),key:asField(this.editKey),save:this.editSubmit,busy:false,
      request:value=>this.request(value),draftModelRequest:()=>this.modelDraft(),draftModelContext:()=>JSON.stringify([this.generation,this.editing?.id,this.editing?.kind,this.editUrl.input.value,this.editKey.input.value,this.editAuth.value,this.editApiFormat.value])};
    ApiAccessEditor.mount(this.apiEditor,{connectionFields:[this.editName.wrap,this.editUrl.wrap,this.apiFormatWrap,this.authWrap,this.editKey.wrap],actions,caption:this.provider==='deepseek'?'공급자 모델':'모델 ID(한 줄에 하나씩)',mode:this.provider==='deepseek'?'readonly':'multiple'});
    this.editor.insertBefore(this.editHint,actions);
    for(const input of [this.editUrl.input,this.editKey.input])input.oninput=()=>ApiAccessEditor.clear(this.apiEditor);
    this.editAuth.onchange=this.editApiFormat.onchange=()=>ApiAccessEditor.clear(this.apiEditor);
    this.editor.onsubmit=event=>{event.preventDefault();return this.saveEditor();};
    this.apiDetails.ontoggle=()=>{if(!this.apiDetails.open&&this.editing)this.closeEditor();};
  }
  modelDraft(){
    const value={action:'models-draft',apiKey:this.editKey.input.value,...(this.editing?.id?{id:this.editing.id}:{})};
    if(this.provider!=='deepseek')value.baseUrl=this.editUrl.input.value.trim();
    if(this.value?.capabilities?.apiFormats?.length)value.apiFormat=this.editApiFormat.value;
    else if(this.provider==='claude')value.authScheme=this.editAuth.value;
    return value;
  }
  openEditor(value){
    if(!this.desktop||this.busy||this.loading)return;
    ApiAccessEditor.clear(this.apiEditor);this.editing=value;this.apiDetails.open=true;this.editor.hidden=false;this.editName.input.value=value.name||'';this.editKey.input.value='';this.editUrl.input.value=value.api?.baseUrl||'';this.editAuth.value=value.api?.authScheme||'bearer';this.editModels.input.value=(value.api?.models||[]).join('\n');
    const api=!!value.api,claude=api&&this.provider==='claude',formats=api?this.value?.capabilities?.apiFormats:[],custom=claude||!!formats?.length;this.editKey.wrap.hidden=!api;this.editKey.input.required=api&&!value.api.hasKey;this.editKey.input.placeholder=this.text(value.api?.hasKey?'기존 키를 유지하려면 비워 두세요.':'API 키를 입력하세요');
    this.editApiFormat.replaceChildren();for(const format of formats||[]){const option=this.node('option',format.label);option.value=format.value;this.editApiFormat.append(option);}this.editApiFormat.value=value.api?.apiFormat||formats?.[0]?.value||'';
    this.apiFormatWrap.hidden=!formats?.length;this.authWrap.hidden=!claude;this.editUrl.wrap.hidden=!custom;this.apiEditor.modelSection.hidden=!api;this.editModels.wrap.hidden=!custom;this.editUrl.input.required=custom;this.editModels.input.required=custom;
    this.render();
  }
  closeEditor(){if(!this.editor)return;ApiAccessEditor.clear(this.apiEditor);this.editor.hidden=true;this.apiDetails.open=false;this.editing=null;this.editKey.input.value='';this.apiDetails.hidden=this.value?.readOnly===true||this.value?.capabilities?.addApi===false;this.addApiButton.textContent=this.text(this.provider==='deepseek'?'DeepSeek 공식 API 추가':'API 연결 추가');}
  async editAccount(row){
    if(!this.desktop||this.busy||this.loading||row.saved===false)return;
    const generation=this.generation;this.busy=true;this.error='';this.render();let value;
    try{value=await this.request({action:'edit',id:row.id});}catch(error){if(generation===this.generation)this.error=error.message;}
    finally{if(generation===this.generation){this.busy=false;if(value)this.openEditor(value);this.render();}}
  }
  async saveEditor(){
    if(!this.desktop||!this.editing||this.busy||this.loading||this.apiEditor?.draftLoading)return;
    const value={action:this.editing.api?'save-api':'rename',name:this.editName.input.value.trim(),...(this.editing.id?{id:this.editing.id}:{})};
    if(this.editing.api){value.apiKey=this.editKey.input.value;const formats=this.value?.capabilities?.apiFormats;if(this.provider==='claude'||formats?.length)Object.assign(value,{baseUrl:this.editUrl.input.value.trim(),models:this.editModels.input.value.split(/\r?\n/).map(row=>row.trim()).filter(Boolean)},formats?.length?{apiFormat:this.editApiFormat.value}:{authScheme:this.editAuth.value});}
    if(await this.perform(value))this.closeEditor();
  }
  removeAccount(row){
    if(!this.desktop||this.busy||this.loading||row.saved===false)return;
    if(window.confirm(this.text('저장된 연결을 삭제하시겠습니까? 이렇게 하면 게이트웨이 복사본만 제거되고 데스크톱 앱은 로그아웃되지 않습니다.')))return this.perform({action:'remove',id:row.id});
  }
  dispose(){this.generation++;clearTimeout(this.timer);clearTimeout(this.modelsTimer);this.closeEditor();this.disposed=true;document.removeEventListener('bridge-language',this.languageListener);document.removeEventListener('visibilitychange',this.visibilityListener);}
  resume(){clearTimeout(this.timer);this.scheduleModels();if(this.disposed||!this.visible())return;if(!this.checkedAt||Date.now()-this.checkedAt>=300000)return this.refresh(false);this.schedule();}
  schedule(){clearTimeout(this.timer);if(!this.disposed&&this.visible())this.timer=setTimeout(()=>this.resume(),Math.max(0,300000-(Date.now()-this.checkedAt)));}
  activeIds(value=this.value){return new Set(value?.activeIds||[value?.activeId].filter(Boolean));}
  accept(value,notifyChange=true){
    if(!value||!Array.isArray(value.accounts))throw Error(this.text('계정 정보를 일시적으로 사용할 수 없습니다.'));
    if(value.readOnly===true)this.closeEditor();
    const previous=this.value,changed=this.value&&(JSON.stringify([...this.activeIds()].sort())!==JSON.stringify([...this.activeIds(value)].sort())||(this.value.modelCatalogIdentity||'')!==(value.modelCatalogIdentity||''));this.value=value;
    if(changed){this.modelsRevision++;this.modelsLoading=false;this.models=null;this.modelsOpen=false;if(notifyChange)this.onChanged(value,previous);}this.onUpdate(value);this.render();
  }
  async refresh(force=true){
    if(this.disposed||this.loading||this.busy)return;clearTimeout(this.timer);this.loading=true;this.error='';this.render();const generation=this.generation;
    try{
      const value=await this.read();if(generation!==this.generation)return;this.accept(value);
      if(this.provider!=='claude'&&this.value.capabilities?.quota!==false&&this.visible())for(const row of this.value.accounts){
        if(!this.visible()||generation!==this.generation)break;
        if(row.canReadQuota===false)continue;
        const details=await this.request({action:'details',id:row.id,refresh:force});if(generation!==this.generation)return;this.accept(details);
      }
    }catch(error){if(generation===this.generation)this.error=error.message;}
    finally{if(generation===this.generation){this.checkedAt=Date.now();this.loading=false;this.render();if(this.value)this.onUpdate(this.value);this.schedule();}}
  }
  async perform(value){
    if(this.disposed||this.busy||this.loading)return false;clearTimeout(this.timer);this.busy=true;this.queryingId=this.provider==='claude'&&value.action==='details'?value.id:null;this.error='';this.render();const generation=this.generation;
    try{const result=await this.request(value);if(generation!==this.generation)return false;if(['switch','import-current','save-api','remove'].includes(value.action)){this.modelsRevision++;this.models=null;this.modelsOpen=false;}this.accept(result,!['import-current','save-api','rename','remove'].includes(value.action));return true;}
    catch(error){if(generation===this.generation)this.error=error.message;return false;}
    finally{if(generation===this.generation){this.busy=false;this.queryingId=null;this.checkedAt=Date.now();this.render();if(this.value)this.onUpdate(this.value);this.schedule();}}
  }
  async importCurrent(kind){
    if(!this.desktop||this.busy||this.loading)return;
    if(this.provider==='claude'&&!window.confirm(this.text('현재 계정을 저장하면 앱이 잠시 다시 시작됩니다. 실행 중인 작업은 이 작업을 방지합니다.')+'\n\n'+this.text('Claude Desktop을 다시 시작한 후 연결을 초기화하려면 컴퓨터 잠금을 해제해야 합니다. 정말 그만두시겠어요?')))return;
    const name=(this.nameInput?.value||'').trim();
    if(await this.perform({action:'import-current',...(kind?{kind}:{}),...(name?{name}:{})})){this.nameInput.value='';await this.refresh(false);}
  }
  choose(row){
    if(this.busy||this.loading||this.value?.canSwitch!==true||row.canSwitch===false||this.activeIds().has(row.id))return;
    const prompt=this.text(this.value.switchConfirmation||(this.value.capabilities?.switchRequiresStopped?'이 저장된 구성을 적용하기 전에 전화 액세스를 비활성화하고 원래 앱을 정상적으로 종료하십시오. API 구성은 공식 로그인을 유지합니다. 다시 시작한 후 채팅에서 해당 모델을 선택하십시오. 구성을 적용하시겠습니까?':'전환하면 이 데스크톱 앱이 다시 시작됩니다. 보내지 않은 초안은 계정에 남아 있습니다. 보류 중인 첨부 파일을 다시 추가해야 합니다. 전환하기 전에 작업을 완료하고 작업 내용을 저장하세요. 계속하다?'))+(this.provider==='claude'?'\n\n'+this.text('Claude Desktop을 다시 시작한 후 연결을 초기화하려면 컴퓨터 잠금을 해제해야 합니다. 정말 그만두시겠어요?'):'');
    if(window.confirm(prompt))return this.perform({action:'switch',id:row.id,
      ...(this.provider==='claude'&&this.value.canSyncLocalCli!==false&&this.syncLocalCliIds.has(row.id)?{syncLocalCli:true}:{})});
  }
  duration(minutes){return !minutes?'사용량 창':minutes%1440===0?minutes/1440+this.text('일'):minutes%60===0?minutes/60+this.text('시간'):minutes+this.text('분');}
  queryTime(seconds){const date=new Date(seconds*1000),pad=value=>String(value).padStart(2,'0');return `${date.getFullYear()}-${pad(date.getMonth()+1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;}
  usageControls(row){
    const usage=row.usage||row.quota,controls=this.node('div',undefined,'accounts-usage-controls');
    const label=this.text(this.queryingId===row.id?'확인 중…':this.provider==='zcode'?'앱에서 최신 할당량 읽기':this.provider==='claude'?'남은 할당량 보기':'잔액 새로고침');
    const refresh=this.button('',()=>this.perform({action:'details',id:row.id,refresh:true}));
    refresh.title=label;refresh.setAttribute('aria-label',label);refresh.className='accounts-usage-refresh';
    refresh.innerHTML='<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false"><path d="M20 12a8 8 0 1 1-2.34-5.66L20 8M20 3v5h-5"/></svg>';
    refresh.disabled=this.busy||this.loading;
    if(usage?.checkedAt)controls.append(this.node('small',this.text(usage.source==='nativeSnapshot'?'앱에서 마지막으로 확인한 날짜:':this.provider==='claude'?'쿼리 위치:':'업데이트 날짜:')+(this.provider==='claude'?this.queryTime(usage.checkedAt):new Date(usage.checkedAt*1000).toLocaleString(BridgeI18n.locale())),'account-updated'));
    controls.append(refresh);return controls;
  }
  usage(box,row){
    const usage=row.usage||row.quota;
    if(row.kind==='api'&&!usage?.balance)return;
    const heading=this.node('div',undefined,'accounts-client-usage-heading');
    heading.append(this.node('strong',this.provider==='zcode'?'오늘 남은 할당량':this.provider==='claude'?'남은 할당량':'계좌잔고'));
    box.append(heading);
    const results=this.node('div',undefined,'accounts-client-usage-results');
    let shown=false;
    if(usage?.limits?.some(bucket=>bucket.windows?.length)){results.append(QuotaDisplay.pools(usage.limits,{stale:usage.status==='error'}));shown=true;}
    for(const wallet of usage?.balance?.wallets||[]){
      const line=this.node('div',undefined,'accounts-window');line.append(this.node('span','계좌잔고'),this.node('strong',[wallet.currency,wallet.remaining].filter(value=>value!=null).join(' ')));
      if(wallet.toppedUp!=null||wallet.granted!=null)line.append(this.node('small',[wallet.toppedUp!=null?this.text('지불 잔액:')+wallet.toppedUp:'',wallet.granted!=null?this.text('보너스 잔액:')+wallet.granted:''].filter(Boolean).join(' · '),'account-reset-time'));
      results.append(line);shown=true;
    }
    const unavailable=this.provider==='claude'?'아직 사용량 한도를 확인할 수 없습니다.':'잔액 정보를 확인할 수 없습니다.',failure=this.provider==='claude'?'할당량을 로드할 수 없습니다.':'부하를 분산할 수 없습니다.';
    if(!shown)results.append(this.node('span',usage?.source==='nativeSnapshot'?'현재 계정에는 아직 일일 할당량 스냅샷이 없습니다.':usage?.status==='error'?(usage.error||failure):usage?.status==='loading'?'확인 중…':usage?.status==='unsupported'?unavailable:!usage&&this.provider==='claude'?'아직 쿼리되지 않음':!usage&&this.provider==='zcode'?'사용량 불러오는 중…':!usage?'잔액 로드 중…':unavailable,'account-muted'));
    if(shown&&usage?.status==='error')results.append(this.node('small',this.text(usage.error||failure)+' · '+this.text('마지막 결과를 표시합니다. 데이터가 업데이트되지 않았습니다'),'account-muted'));
    box.append(results);
  }
  scheduleModels(){
    clearTimeout(this.modelsTimer);
    const hasWindows=this.models?.models?.some(row=>row.quotaWindows?.length)||this.models?.groups?.some(group=>group.models?.some(row=>row.quotaWindows?.length));
    if(!this.disposed&&this.visible()&&this.modelsOpen&&hasWindows)this.modelsTimer=setTimeout(async()=>{if(this.disposed||!this.visible()||!this.modelsOpen)return;if(!this.modelsLoading&&!this.busy&&!this.loading)await this.loadModels(false);else this.scheduleModels();},60000);
  }
  async toggleModels(){
    this.modelsOpen=!this.modelsOpen;if(!this.modelsOpen){clearTimeout(this.modelsTimer);this.render();return;}
    if(!this.value?.modelCatalogIdentity)this.models=null;
    return this.loadModels();
  }
  async loadModels(refresh=false){
    const focused=refresh&&document.activeElement===this.modelsRefreshButton,generation=this.generation,revision=++this.modelsRevision,identity=this.value?.modelCatalogIdentity||'';this.modelsError='';this.modelsLoading=true;this.render();
    try{const value=await this.readModels(refresh);if(generation!==this.generation||revision!==this.modelsRevision)return;if(identity&&value.cache?.identity!==identity){this.models=null;throw Error(this.text('계정이 변경되었습니다. 모델 설정을 다시 엽니다.'));}this.models=value;}
    catch(error){if(generation===this.generation&&revision===this.modelsRevision)this.modelsError=error.message;}
    finally{if(generation===this.generation&&revision===this.modelsRevision){this.modelsLoading=false;this.render();this.scheduleModels();if(focused&&this.modelsRefreshButton.isConnected&&(document.activeElement===document.body||document.activeElement===this.modelsRefreshButton)&&!this.modelsTouching)this.modelsRefreshButton.focus({preventScroll:true});}}
  }
  renderModels(box){
    const expanded=new Set([...(box.querySelectorAll?.('details')||[])].filter(row=>row.open).map(row=>row.dataset.quotaKey));
    box.replaceChildren();this.modelsRefreshButton.disabled=this.modelsLoading;
    const updated=this.models?.cache?.updatedAt;this.modelsUpdated.hidden=!(Number.isFinite(updated)&&updated>0);this.modelsUpdated.textContent=this.modelsUpdated.hidden?'':this.text('업데이트 날짜:')+new Date(updated*1000).toLocaleString(BridgeI18n.locale());
    if(this.modelsLoading&&!this.models)box.append(this.node('p','모델 로드 중…','account-muted'));
    if(this.modelsError||this.models?.modelError)box.append(this.node('p',this.modelsError||this.models.modelError,'error'));
    if(!this.models&&(this.modelsLoading||this.modelsError))return;
    if(this.models?.notice)box.append(this.node('p',this.models.notice,'account-muted'));
    let count=0;const groups=this.models?.groups?.length?this.models.groups:[{models:this.models?.models||this.models?.catalog?.models||[],usageSummary:this.models?.usageSummary}];
    for(const group of groups){
      if(!group.models?.length&&!group.notice)continue;count+=group.models?.length||0;
      box.append(this.node('strong',[group.surface==='code'?'Code':group.surface==='cowork'?'Cowork':group.label||group.name||group.id,this.text(group.source==='session-history'?'历史模型':group.source==='desktop-config'?'配置模型':'可用模型')].filter(Boolean).join(' · ')));
      if(group.notice)box.append(this.node('p',group.notice,'account-muted account-model-notice'));
      const slots=QuotaDisplay.columns((group.models||[]).map(model=>model.quotaWindows));
      if(group.usageSummary){const summary=this.node('div');QuotaDisplay.summary(summary,group.usageSummary,{slots,models:group.models});box.append(summary);}
      const list=this.node('ul',undefined,'accounts-model-list');
      for(const model of group.models||[]){
        const row=this.node('li',undefined,'accounts-model-row'),main=this.node('span',typeof model==='string'?model:model.name||model.id,'accounts-model-main');
        if(model.efforts?.length)main.append(this.node('small',model.efforts.map(effort=>this.text(typeof effort==='string'?effort:effort.name||effort.id)).join(' / '),'account-muted'));
        if(model.quotaWindows?.length){const detail=this.node('details'),head=this.node('summary',undefined,'accounts-model-top');detail.dataset.quotaKey=(group.surface||'')+':'+model.id;head.append(main,QuotaDisplay.badges(model.quotaWindows,{slots,stale:group.usageSummary?.status==='stale'}));detail.append(head,QuotaDisplay.details(model.quotaWindows));row.append(detail);}
        else{row.append(main);if(model.quotaTag)row.append(this.node('small',[model.quotaTag,model.resetNote].filter(Boolean).join(' · '),'account-muted'));}
        list.append(row);
      }
      box.append(list);
    }
    for(const detail of box.querySelectorAll?.('details')||[])detail.open=expanded.has(detail.dataset.quotaKey);
    if(!count&&!this.models?.notice&&!groups.some(group=>group.notice))box.append(this.node('p','当前客户端未返回可用模型，请检查客户端登录与模型配置。','account-muted'));
  }
  reconcileRows(cards,modelTargetId){
    const previous=new Map([...this.rows.children].filter(card=>card.accountRowId).map(card=>[card.accountRowId,card]));
    const next=cards.map(card=>{
      const old=previous.get(card.accountRowId);if(!old)return card;
      const keep=card.accountRowId===modelTargetId&&this.modelsBox.parentNode===old?this.modelsBox:null;
      for(const child of [...old.children])if(child!==keep)child.remove();
      for(const child of [...card.children])old.insertBefore(child,keep);
      old.className=card.className;return old;
    });
    for(const child of [...this.rows.children])if(!next.includes(child))child.remove();
    next.forEach((card,index)=>{if(this.rows.children[index]!==card)this.rows.insertBefore(card,this.rows.children[index]||null);});
    const target=next.find(card=>card.accountRowId===modelTargetId);
    if(target){if(this.modelsBox.parentNode!==target)target.append(this.modelsBox);}
    else this.modelFallback.append(this.modelsButton,this.modelsBox);
  }
  render(){
    const value=this.value;this.refreshButton.disabled=this.busy||this.loading;if(this.managementAction)this.setManagementAction(this.managementAction);
    for(const control of [this.apiDetails,this.scanDetails])if(control)control.hidden=value?.readOnly===true;
    if(this.heading)this.heading.textContent=this.text(value?.readOnly?'현재 계정':'저장된 연결');
    if(this.desktop)(value?.readOnly?this.root:this.scanDetails).append(this.hint);
    if(this.apiDetails){
      const editingName=!!this.editing&&!this.editing.api;
      this.apiDetails.hidden=value?.readOnly===true||value?.capabilities?.addApi===false&&!editingName;
      this.addApiButton.textContent=this.text(editingName?'편집':this.provider==='deepseek'?'DeepSeek 공식 API 추가':'API 연결 추가');
    }
    this.status.textContent=this.text(this.busy?'처리…':this.loading?'로드 중…':value?.message||(value?.gatewayRunning===false?'게이트웨이 중지됨':''));this.errorNode.textContent=this.text(this.error||'');
    this.current.textContent=this.text('현재 연결: ')+(value?.current?.name||value?.current?.label||value?.accounts.find(row=>row.id===value.activeId)?.name||this.text('아직 식별되지 않음'))+(value?.current?.routes?.length?' · '+this.text('구성된 연결:')+value.current.routes.map(route=>this.text(({'deepseek-account':'공식 계정','deepseek-official':'API 연결'})[route]||route)).join(' / '):'');
    if(value?.cliSync?.status==='verified')this.current.textContent+=' · '+this.text('로컬 CLI가 확인되었습니다.');
    else if(value?.cliSync?.status==='failed')this.current.textContent+=' · '+this.text('로컬 CLI 동기화 실패:')+this.text(value.cliSync.error||'연결 상태 확인');
    this.hint.textContent=this.text(value?.enrollmentHint|| (value?.readOnly?'바인딩된 타사 클라이언트에서 계정 및 API를 관리합니다.':this.desktop?'공식 계정의 경우 먼저 데스크톱 앱에 로그인한 후 현재 연결을 저장하세요. 여기에 API 연결을 추가합니다. 저장 후 전환을 선택하여 적용하세요.':'컴퓨터에 계정이나 API를 추가하세요.'))+(this.provider==='deepseek'?' '+this.text('기존 채팅은 선택한 모델 연결을 계속 사용합니다.'):'');
    this.modelsButton.hidden=!this.readModels;this.modelsButton.textContent=this.text(this.modelsOpen?'모델 숨기기':'사용 가능한 모델 보기');this.modelsButton.disabled=this.busy||this.modelsLoading;this.modelsBox.hidden=!this.modelsOpen;
    if(this.modelsOpen){
      const key=JSON.stringify([this.models,this.modelsError,this.modelsLoading&&!this.models,BridgeI18n.locale()]);
      if(this.modelsRenderKey!==key){this.modelsRenderKey=key;this.renderModels(this.modelsContent);}
      if(this.modelsRefreshButton)this.modelsRefreshButton.disabled=this.modelsLoading;
    }else if(this.modelsRenderKey){this.modelsRenderKey=null;this.modelsContent.replaceChildren();this.modelsUpdated.textContent='';}
    if(this.nameInput)this.nameInput.disabled=this.busy||this.loading;
    for(const button of [this.importButton,this.importApiButton])if(button)button.disabled=this.busy||this.loading||!value||value.canImport===false;
    if(this.editor){
      for(const control of [this.addApiButton,this.editSubmit,this.editCancel,this.editName.input,this.editUrl.input,this.editKey.input,this.editAuth,this.editApiFormat,this.editModels.input])control.disabled=this.busy||this.loading;this.apiEditor.busy=this.busy||this.loading;this.apiEditor.fetchModels.disabled=this.apiEditor.busy||!!this.apiEditor.draftLoading;this.editSubmit.disabled=this.apiEditor.busy||!!this.apiEditor.draftLoading;this.editSubmit.textContent=this.text(this.editing&&!this.editing.api?'이름 저장':'API 액세스 저장');
      this.editHint.textContent=this.text(this.editing?.api?(value?.capabilities?.apiFormats?.length?'업스트림 프로토콜을 선택하고 해당 모델 ID를 입력합니다. 구성은 이 컴퓨터에만 저장됩니다. 저장 시 모델을 호출하거나 원본 앱에 적용하지 않습니다.':this.provider==='claude'?'엔드포인트는 Anthropic 메시지 API를 지원해야 합니다. 지원되는 Claude 모델 ID를 입력하세요. 자격 증명은 이 컴퓨터에 남아 있습니다. 저장해도 연결이 전환되지 않습니다.':'DeepSeek 공식 API 키를 구성합니다. Harness에서 사용자 정의 엔드포인트를 구성합니다. 저장해도 연결이 전환되지 않습니다.'):'여기에서 저장된 연결 이름을 편집하세요. 데스크톱 앱에서 로그인 자격 증명을 업데이트한 다음 연결을 다시 저장하세요.');
    }
    let modelsPlaced=false,modelTargetId=null;const cards=[];
    const activeIds=this.activeIds(),accounts=[...(value?.accounts||[])].sort((a,b)=>Number(activeIds.has(b.id))-Number(activeIds.has(a.id)));
    if(value&&!accounts.length)cards.push(this.node('p',value.readOnly?'현재 클라이언트는 로그인 계정을 반환하지 않습니다。':'이 클라이언트에 대해 저장된 연결이 없습니다.','account-muted'));
    for(const row of accounts){
      const active=activeIds.has(row.id),card=this.node('section',undefined,'account-bucket accounts-client-card'+(active?' is-current':'')),identity=this.node('div',undefined,'accounts-identity'),name=this.node('div',undefined,'accounts-name'),heading=this.node('div',undefined,'accounts-name-heading');card.accountRowId=row.id;
      const providerConfig=row.kind==='api'&&value?.capabilities?.apiFormats?.length;
      heading.append(this.node('h3',row.name||row.email||row.id));if(active)heading.append(this.node('span',providerConfig?'구성됨':'현재 계정','accounts-plan'));else if(providerConfig&&row.saved)heading.append(this.node('span','적용되지 않음','account-muted'));if(row.saved===false&&!value.readOnly)heading.append(this.node('span','저장 안 됨','account-muted'));name.append(heading);
      name.append(this.node('p',row.kind==='api'?'API 연결':'공식 계정','account-muted'));if(row.email)name.append(this.node('p',row.email,'account-muted'));identity.append(name);
      const canReadQuota=value?.capabilities?.quota!==false&&row.canReadQuota!==false&&(row.kind!=='api'||(row.usage||row.quota)?.balance);
      card.append(identity);
      if(canReadQuota){const usage=this.node('div',undefined,'accounts-usage accounts-client-usage');this.usage(usage,row);if(usage.children.length)card.append(usage);}
      const actions=this.node('div',undefined,'accounts-actions'),switcher=this.button(providerConfig?(active?'구성됨':'구성 적용'):active?'현재 계정':'이 계정으로 전환',()=>this.choose(row));switcher.disabled=active||this.busy||this.loading||value.canSwitch!==true||row.canSwitch===false;actions.append(switcher);
      if(this.provider==='claude'&&value.canSyncLocalCli!==false&&!active){const label=this.node('label',undefined,'account-reminder'),checkbox=this.node('input');checkbox.type='checkbox';checkbox.checked=row.kind==='api'&&this.syncLocalCliIds.has(row.id);checkbox.disabled=row.kind!=='api'||this.busy||this.loading;checkbox.onchange=()=>{if(checkbox.checked)this.syncLocalCliIds.add(row.id);else this.syncLocalCliIds.delete(row.id);};label.append(checkbox,this.node('span','로컬 CLI에도 적용'));actions.append(label);if(row.kind!=='api')actions.append(this.node('small','Claude 데스크톱 로그인을 Claude Code CLI에 복사할 수 없습니다.','account-muted'));}
      if(this.desktop&&row.saved!==false){for(const [label,fn] of [['편집',()=>this.editAccount(row)],['삭제',()=>this.removeAccount(row)]]){const button=this.button(label,fn);button.disabled=this.busy||this.loading;actions.append(button);}}
      card.append(actions);const footer=this.node('div',undefined,'accounts-card-footer');if(active&&!modelsPlaced&&this.readModels){footer.append(this.modelsButton);modelsPlaced=true;modelTargetId=row.id;}if(canReadQuota)footer.append(this.usageControls(row));if(footer.children.length)card.append(footer);cards.push(card);
    }
    this.reconcileRows(cards,modelTargetId);
  }
}
if(typeof module!=='undefined')module.exports={DesktopClientAccountsPanel};
