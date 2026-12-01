'use strict';

// Selection is observed, never cancelled: native copy and touch callouts remain available.
class ComposerQuotes {
  constructor({messages,input,container,scope,onChange,onPrompt,onError=()=>{},canQuote=()=>true,translate=text=>text}){
    Object.assign(this,{messages,input,scope,onChange,onPrompt,onError,canQuote,translate});this.quotes=[];this.snapshot=null;
    const doc=input.ownerDocument;this.doc=doc;this.dragPointer=null;
    this.root=doc.createElement('div');this.root.className='composer-quotes';this.root.hidden=true;
    this.action=doc.createElement('button');this.action.type='button';this.action.className='composer-quote-selection';this.action.hidden=true;
    this.action.dataset.i18n='引用所选文字';this.action.textContent=translate(this.action.dataset.i18n);
    const tools=input.closest('.composer')?.querySelector('.composer-tools');
    (tools||this.root).append(this.action);
    container.insertBefore(this.root,input);
    this.action.addEventListener('pointerdown',()=>{this.pressed=this.snapshot;});
    this.action.addEventListener('pointercancel',()=>{this.pressed=null;this.capture();});
    this.action.addEventListener('click',()=>{const selected=this.pressed||this.snapshot;if(this.valid(selected))this.add(selected.text,selected.source);this.clearSelection();});
    // 마우스를 놓을 때까지 직전 인용 버튼을 유지한다. 터치 핸들과 키보드 선택은 즉시 반영한다.
    messages.addEventListener('pointerdown',event=>{
      if(event.pointerType==='mouse'&&event.button===0){this.dragPointer=event.pointerId;this.pressed=null;}
    },true);
    const finishDrag=event=>{
      if(this.dragPointer===null||event.pointerId!==this.dragPointer)return;
      this.dragPointer=null;
      this.capture();
    };
    doc.addEventListener('pointerup',finishDrag,true);
    doc.addEventListener('pointercancel',finishDrag,true);
    // 창 밖에서 놓고 돌아온 경우에도 다음 선택을 처리할 수 있게 한다.
    messages.addEventListener('pointerenter',event=>{if(!event.buttons)finishDrag(event);});
    doc.defaultView?.addEventListener('blur',()=>{
      if(this.dragPointer!==null){this.dragPointer=null;this.clearSelection();}
    });
    doc.addEventListener('selectionchange',()=>this.capture());
    messages.addEventListener('bridge-compose-quote',event=>{
      if(!messages.contains(event.target)||!event.target.isConnected||!event.target.closest('.message.assistant,.message.user'))return;
      this.quoteMessage(event.detail?.getText,event.detail?.source,event.target);
    });
    input.addEventListener('focus',()=>this.clearSelection());
    messages.addEventListener('bridge-compose-prompt',event=>{
      if(!this.available()||!messages.contains(event.target)||!event.target.isConnected||!event.target.closest('.message.assistant'))return;
      const text=event.detail?.text;if(typeof text!=='string'||!text.trim())return;
      onPrompt(text);
    });
  }
  identity(){return JSON.stringify(this.scope()||null);}
  available(){return !!this.scope()&&this.messages.isConnected&&!this.messages.closest('[hidden]');}
  valid(value){return !!value&&this.canQuote()&&this.available()&&value.scope===this.identity()&&value.body.isConnected&&this.messages.contains(value.body);}
  clearSelection(){this.snapshot=null;this.pressed=null;this.action.hidden=true;this.visibility();}
  capture(){
    if(this.dragPointer!==null)return;
    const selection=this.doc.getSelection();
    if(!this.canQuote()||!this.available()||!selection||selection.isCollapsed||!selection.rangeCount){
      if(!this.pressed&&this.doc.activeElement!==this.action)this.clearSelection();
      return;
    }
    const element=node=>node?.nodeType===1?node:node?.parentElement;
    const range=selection.getRangeAt(0),body=element(range.startContainer)?.closest('.message-body');
    if(!body||!body.closest('.message.assistant')||!this.messages.contains(body)||!body.contains(range.endContainer)){this.clearSelection();return;}
    const text=selection.toString().trim();
    if(!text){this.clearSelection();return;}
    this.pressed=null;this.snapshot={text,body,scope:this.identity(),source:String(body.__mermaidIdentity||'')};this.action.hidden=false;this.visibility();
  }
  async quoteMessage(getText,source='',target){
    if(!this.canQuote()||!this.available()||typeof getText!=='function'||!target?.isConnected||!this.messages.contains(target))return;
    const scope=this.identity();
    try{
      const text=await getText();
      if(this.identity()===scope&&target.isConnected&&this.messages.contains(target)&&typeof text==='string')this.add(text,source);
    }catch(error){if(this.identity()===scope&&target.isConnected)this.onError(error.message||this.translate('전체 텍스트를 로드할 수 없습니다. 다시 시도해 보세요.'));}
  }
  reviewLine({repository,path,side,line,text,revision}){
    if(!this.canQuote()||!this.available()||!Number.isInteger(line)||line<1)return false;
    const scope=this.identity(),doc=this.doc;
    const dialog=doc.createElement('dialog'),form=doc.createElement('form');
    dialog.className='picker diff-review-dialog';
    const heading=doc.createElement('h2');heading.textContent=this.translate('Comment on line');
    const location=doc.createElement('p');
    const prefix=repository && !/^(?:[/\\]|[a-z]:)/i.test(path)?repository.replace(/[/\\]$/,'')+'/':'';
    location.textContent=prefix+path+':'+line+' · '+this.translate(side==='old'?'Before change':'After change');
    const origin=doc.createElement('small');origin.textContent=this.translate('Reviewed snapshot')+' · '+revision;
    const code=doc.createElement('pre');code.textContent=text;
    const comment=doc.createElement('textarea');comment.required=true;comment.rows=3;
    comment.setAttribute('aria-label',this.translate('Review comment'));
    const error=doc.createElement('p');error.setAttribute('role','alert');
    const cancel=doc.createElement('button');cancel.type='button';cancel.textContent=this.translate('취소');cancel.onclick=()=>dialog.close();
    const submit=doc.createElement('button');submit.type='submit';submit.className='primary';submit.textContent=this.translate('Add to chat draft');
    const actions=doc.createElement('div');actions.className='actions';actions.append(cancel,submit);
    form.append(heading,location,origin,code,comment,error,actions);dialog.append(form);
    dialog.addEventListener('close',()=>dialog.remove(),{once:true});
    form.onsubmit=event=>{
      event.preventDefault();
      if(scope!==this.identity()||!this.canQuote()||!this.available()){dialog.close();return;}
      if(!comment.value.trim()){comment.focus();return;}
      const quote=[location.textContent,origin.textContent,text,'',this.translate('Review comment')+' — '+comment.value.trim()].join('\n');
      // Save the reviewed snapshot with the existing session draft. Actual
      // transmission belongs to the user's normal send/queue action.
      if(this.quotes.length>=8||quote.length>100000){error.textContent=this.translate('The review does not fit in this draft.');return;}
      this.add(quote,location.textContent);dialog.close();
    };
    doc.body.append(dialog);dialog.showModal();comment.focus();return true;
  }
  add(text,source=''){if(!this.canQuote()||!this.available()||!text.trim()||this.quotes.length>=8)return;if(text.length>100000){this.onError(this.translate('따옴표를 포함한 메시지가 100,000자를 초과합니다. 보내기 전에 짧게 하세요.'));return;}this.quotes.push({text:text.slice(0,100000),source:String(source).slice(0,500),provider:this.scope().provider});this.onChange();this.render();}
  restore(quotes=[]){this.reset();this.quotes=ComposerQuotes.normalize(quotes);this.render();}
  reset(){this.quotes=[];this.dragPointer=null;this.snapshot=null;this.pressed=null;this.action.hidden=true;this.render();}
  render(){
    for(const node of [...this.root.children])if(node!==this.action)node.remove();
    this.quotes.forEach((quote,index)=>{const chip=this.doc.createElement('div');chip.className='composer-quote';const text=this.doc.createElement('details');const summary=this.doc.createElement('summary');summary.textContent=quote.text.slice(0,160);const full=this.doc.createElement('div');full.className='composer-quote-full';full.textContent=quote.text;text.append(summary,full);if(quote.source)text.title=[quote.provider,quote.source].filter(Boolean).join(' · ');const remove=this.doc.createElement('button');remove.type='button';remove.textContent='×';remove.setAttribute('aria-label',this.translate('견적 삭제'));remove.addEventListener('click',()=>{this.quotes.splice(index,1);this.onChange();this.render();});chip.append(text,remove);this.root.append(chip);});
    this.visibility();
  }
  visibility(){this.root.hidden=(!this.root.contains(this.action)||this.action.hidden)&&!this.quotes.length;}
  serialize(text){return ComposerQuotes.serialize(text,this.quotes);}
  static normalize(quotes){return Array.isArray(quotes)?quotes.filter(value=>value&&typeof value.text==='string'&&value.text.trim()).slice(0,8).map(value=>({text:value.text.slice(0,100000),source:typeof value.source==='string'?value.source.slice(0,500):'',provider:typeof value.provider==='string'?value.provider.slice(0,40):''})):[];}
  static serialize(text,quotes){const quoted=ComposerQuotes.normalize(quotes).map(value=>value.text.split('\n').map(line=>'> '+line).join('\n')).join('\n\n');return quoted?quoted+(text?'\n\n'+text:''):text;}
}
if(typeof module!=='undefined')module.exports={ComposerQuotes};
