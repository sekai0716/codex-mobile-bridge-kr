'use strict';
// Native adapters supply identifiers; each chat surface supplies its authorized
// preview route. Keep attachment markup and the existing image viewer shared.
function renderChatAttachments(node,items,{url,fileUrl,showToolImages=true,offlineTurnId,deferOriginals=false,loading='lazy'}={}){
  if(!items?.length)return;
  node.__refreshAttachmentLinks=()=>renderChatAttachments(node,items,{url,fileUrl,showToolImages,offlineTurnId,deferOriginals,loading});
  node.querySelector?.('.timeline-attachments')?.remove();
  const t=value=>BridgeI18n.t(value),attachments=document.createElement('div');attachments.className='timeline-attachments';
  const offline=()=>globalThis.window?.OfflineChatReader?.enabled;
  const originalLinks=new Map();
  const bodyLinks=[...(node.querySelectorAll?.('.message-body a[href]')||[])];
  const hasBodyLink=(item,name)=>bodyLinks.some(link=>{
    const href=fileUrl?.(item),mapped=link.dataset?.chatFilePath,mappedName=link.dataset?.chatFileName;
    return !!link.textContent.trim()&&((href&&link.getAttribute('href')===href)||
      (item.path&&mapped===item.path)||(!item.path&&mapped&&mappedName===name));
  });
  const openOffline=(target,item)=>target.addEventListener('click',event=>{
    if(!offline())return;
    event.preventDefault();
    const label=target.textContent,button=target.localName==='button';
    if(button){if(target.disabled)return;target.disabled=true;target.textContent=t('正在读取本机附件…');}
    window.OfflineChatReader.openAttachment(item,offlineTurnId,target).catch(error=>{
      if(button)target.textContent=t(error.message);
    }).then(()=>{
      if(button){target.disabled=false;if(target.textContent===t('正在读取本机附件…'))target.textContent=label;}
    });
  });
  for(const item of items){
    const kind=item.type||item.kind;
    if(kind==='toolImage'&&!showToolImages)continue;
    if(!['localImage','image','toolImage'].includes(kind)&&!(kind==='file'&&item.desktopId))continue;
    if(offline())continue;
    const source=url(item);if(!source)continue;
    const link=document.createElement('a');link.href=source.original;link.target='_blank';link.rel='noopener';
    link.dataset.imagePreview=source.original;link.dataset.imageName=item.name||t('图片附件');
    if(offlineTurnId)openOffline(link,item);
    if(deferOriginals&&(!item.thumb||source.preview===source.original)){
      link.textContent=link.dataset.imageName;originalLinks.set(item,link);continue;
    }
    const makePreview=mode=>{
      const image=document.createElement('img');image.className='attachment-image';image.alt=link.dataset.imageName;
      image.loading=mode;image.decoding='async';return image;
    };
    const image=makePreview(loading);
    image.onerror=()=>{
      // img 오류에서는 권한 거부와 일시 장애를 구분할 수 없다. 원본은 직접 열 때만
      // 요청하고, 재시도도 선택한 미리보기의 기존 주소로만 보낸다.
      const failed=document.createElement('div'),notice=document.createElement('small');
      notice.className='muted';notice.dataset.i18n='Image preview unavailable';notice.textContent=t(notice.dataset.i18n);
      const retry=document.createElement('button');
      retry.type='button';retry.className='plain attachment-retry';retry.dataset.i18n='重试';retry.textContent=t(retry.dataset.i18n);
      link.replaceWith(failed);
      link.dataset.i18n='查看原图';link.textContent=t(link.dataset.i18n);
      failed.append(link.dataset.imageName+' · ',notice,' ',link,' ',retry);
      if(offlineTurnId)openOffline(retry,item);
      retry.onclick=()=>{
        if(!retry.isConnected||retry.disabled||offline())return;
        retry.disabled=true;retry.dataset.i18n='正在加载图片…';retry.textContent=t(retry.dataset.i18n);
        // WebKit은 실패한 img에 같은 src를 다시 주면 재요청 없이 이전 오류를 반환한다.
        const replacement=makePreview('eager');
        replacement.onerror=()=>{retry.disabled=false;retry.dataset.i18n='重试';retry.textContent=t(retry.dataset.i18n);};
        replacement.onload=()=>{
          replacement.onload=replacement.onerror=null;
          delete link.dataset.i18n;link.replaceChildren(replacement);failed.replaceWith(link);
        };
        replacement.src=source.preview;
      };
    };
    link.append(image);attachments.append(link);image.src=source.preview;
  }
  const label=document.createElement('small');label.className='muted';
  const prefix=document.createElement('span');prefix.className='attachment-caption-prefix';prefix.textContent=t('附件：');label.append(prefix);
  let count=0;
  items.forEach(item=>{
    const kind=item.type||item.kind,name=item.name||item.path?.split(/[\\/]/).pop()||kind||t('文件');
    if(!offline()&&hasBodyLink(item,name))return;
    if(count++)label.append(document.createTextNode('、'));
    if(originalLinks.has(item)){label.append(originalLinks.get(item));return;}
    if(offline()&&offlineTurnId){
      const button=document.createElement('button');
      button.type='button';button.className='plain';button.textContent=name;
      openOffline(button,item);label.append(button);return;
    }
    if(kind!=='file'||!item.path){label.append(document.createTextNode(name));return;}
    const href=fileUrl?.(item);
    if(!href){label.append(document.createTextNode(name));return;}
    const link=document.createElement('a');link.textContent=name;link.href=href;
    if(offlineTurnId)openOffline(link,item);
    label.append(link);
    const player=href && window.BridgeChatMedia?.create(name,href);
    if(player)attachments.append(player);
  });
  if(count)attachments.append(label);
  if(attachments.children.length)node.append(attachments);
}
class ChatAttachments {
  constructor({root,button,input,upload,onChange,onDraftChange,preview,paste,drop,thumbnail,captureUploadScope,chooseReference,canReference=()=>true,menuChoices=()=>[],canUpload=()=>true,anchor=()=>button}){
    this.captureUploadScope=captureUploadScope;
    this.uploadScopes=new WeakMap();
    this.draftOwners=new WeakMap();
    Object.assign(this,{root,button,input,upload,onChange,onDraftChange,preview,thumbnail,canUpload});this.key=null;this.rows=[];this.drafts=new Map();this.locked=false;
    button.onclick=()=>{
      if(!this.key||this.locked)return;
      const key=this.key,valid=action=>(...args)=>{if(this.key===key&&!this.locked)action(...args);};
      const extra=window.BridgeFileActions?menuChoices():[];
      if(window.BridgeFileActions&&(chooseReference||extra.length)){
        const upload=this.canUpload()?valid(source=>{if(source&&window.BridgeUploadSource&&!window.BridgeUploadSource(source,input.accept))return;input.click();}):null;
        const reference=chooseReference&&canReference()?valid(chooseReference):null;
        const choices=extra.map(choice=>({...choice,action:valid(choice.action)}));
        window.BridgeFileActions.attach(anchor(),upload,reference,choices);
      }else if(this.canUpload())input.click();
    };input.onchange=()=>{this.add([...input.files]);input.value='';};
    paste?.addEventListener('paste',event=>{
      const files=[...event.clipboardData?.files||[]];
      if(files.length){event.preventDefault();this.add(files);}
    });
    drop?.addEventListener('dragover',event=>event.preventDefault());
    drop?.addEventListener('drop',event=>{
      event.preventDefault();
      const files=[...event.dataTransfer?.files||[]];
      if(files.length)this.add(files);
    });
  }
  open(key){this.key=key;this.error='';if(!this.drafts.has(key)){let saved=[];try{saved=JSON.parse(sessionStorage.getItem('attachments:'+key)||'[]');}catch{}this.drafts.set(key,saved.map(row=>({...row,status:'ready'})));}this.rows=this.drafts.get(key);this.render();}
  save(key,rows){try{sessionStorage.setItem('attachments:'+key,JSON.stringify(rows.filter(r=>r.status==='ready').map(({id,name,size,image,thumb,thumbWidth,thumbHeight,reference,kind})=>({id,name,size,image,thumb,thumbWidth,thumbHeight,reference,kind}))));}catch{}}
  draftRows(){
    return this.rows.map(({id,name,size,image,thumb,thumbWidth,thumbHeight,reference,kind,status})=>
      ({id,name,size,image,thumb,thumbWidth,thumbHeight,reference,kind,status:status==='ready'?'ready':'reselect'}));
  }
  restoreDraftRows(snapshot){
    if(!this.key||!Array.isArray(snapshot))return;
    const existing=new Map(this.rows.map(row=>[row.id,row]));
    const restored=snapshot.filter(row=>typeof row?.id==='string'&&typeof row.name==='string').slice(0,10).map(row=>{
      const {id,name,size,image,thumb,thumbWidth,thumbHeight,reference,kind}=row;
      const draft={id,name,size,image,thumb,thumbWidth,thumbHeight,reference,kind};
      return existing.get(id)||(row.status==='ready'?{...draft,status:'ready'}:{
        ...draft,status:'failed',needsReselect:true,error:'文件尚未上传，请重新选择后上传。',
      });
    });
    for(const row of this.rows)if(!restored.includes(row))this.releaseSource(row);
    this.rows.splice(0,this.rows.length,...restored);
    this.save(this.key,this.rows);this.render();
  }
  addReference(info){
    if(!this.key||this.locked||!['file','directory'].includes(info.kind)||!info.path||!info.absolutePath)return false;
    if(this.rows.some(row=>row.reference?.absolutePath===info.absolutePath))return true;
    if(this.rows.length>=10){this.error='메시지당 최대 10개의 파일 첨부';this.render();return false;}
    this.rows.push({id:uuid(),name:info.name,size:info.size,kind:info.kind,status:'ready',reference:{path:info.path,absolutePath:info.absolutePath}});
    this.error='';this.save(this.key,this.rows);this.render();this.onDraftChange?.();return true;
  }
  bindAccount(key,account){
    const rows=this.drafts.get(key);
    if(!rows||this.draftOwners.get(rows)?.account===account)return;
    // Changing tabs must not restore the previous owner's permission to retry.
    this.draftOwners.set(rows,{account});
    for(const row of rows)row.uploadController?.abort();
  }
  add(files){
    if(!this.key||this.locked||!this.canUpload())return;
    if(this.rows.length+files.length>10){this.error='메시지당 최대 10개의 파일 첨부';this.render();return;}
    if(files.some(f=>!Number.isSafeInteger(f.size)||f.size<=0)){this.error='첨부파일은 1바이트 이상이어야 합니다.';this.render();return;}
    this.error='';const key=this.key,rows=this.rows;
    const owner=this.draftOwners.get(rows),scope=this.captureUploadScope?.(key);
    const inScope=()=>this.draftOwners.get(rows)===owner&&(!scope||scope());
    for(const file of files){
      const row={id:uuid(),name:file.name,size:file.size,file,status:'pending'};
      this.uploadScopes.set(row,inScope);
      rows.push(row);
    }
    this.render();this.onDraftChange?.();this.uploadPending(key,rows);
  }
  async uploadPending(key,rows){
    for(const row of rows.filter(r=>r.status==='pending')){
      if(this.drafts.get(key)!==rows)return;
      if(row.status!=='pending'||!rows.includes(row))continue;
      // A later selection can run this loop while the first file is still retrying.
      const inScope=this.uploadScopes.get(row)||(()=>true);
      row.status='uploading';if(this.key===key)this.render();
      const controller=typeof AbortController==='function'?new AbortController():null;
      row.uploadController=controller;
      try{
        if(!inScope())throw Error('文件尚未上传，请重新选择后上传。');
        const result=await this.upload(key,row.id,row.file,controller?.signal,inScope);
        if(this.drafts.get(key)!==rows||!rows.includes(row))continue;
        if(!inScope())throw Error('文件尚未上传，请重新选择后上传。');
        Object.assign(row,result,{status:'ready'});
        // The file is only needed for retries and thumbnail generation. A surface
        // without a server preview owns its local image URL until the row leaves.
        const file=row.file;
        this.uploadScopes.delete(row);
        delete row.file;
        if(row.image&&!this.preview&&typeof File!=='undefined'&&file instanceof File&&globalThis.URL?.createObjectURL){
          try{row.objectUrl=URL.createObjectURL(file);}catch{}
        }
        if(row.image&&this.thumbnail){
          // Optional previews cannot hold the upload queue or message composer.
          const current=()=>inScope()&&this.drafts.get(key)===rows&&rows.includes(row);
          void Promise.resolve().then(()=>{
            if(current())return this.thumbnail(key,row.id,file,current);
          }).then(thumb=>{
            if(!thumb||!current())return;
            Object.assign(row,thumb,{thumb:thumb.mime||thumb.image||'image/webp'});
            this.save(key,rows);if(this.key===key)this.render();
          }).catch(()=>{});
        }
      }
      catch(error){
        row.status='failed';row.error=error.message;
        if(!inScope()){row.needsReselect=true;row.error='文件尚未上传，请重新选择后上传。';this.releaseSource(row);}
      }
      finally{delete row.uploadController;}
      if(this.drafts.get(key)===rows){this.save(key,rows);if(this.key===key){this.render();this.onDraftChange?.();}}
    }
  }
  ready(){return this.rows.every(r=>r.status==='ready');}
  ids(){return this.rows.filter(r=>!r.reference).map(r=>r.id);}
  references(){return this.rows.filter(r=>r.reference).map(r=>({...r.reference}));}
  setLocked(value){this.locked=value;this.render();}
  releaseSource(row){
    row.uploadController?.abort();
    if(row.objectUrl){URL.revokeObjectURL(row.objectUrl);delete row.objectUrl;}
    delete row.file;
  }
  clear(key,ids){
    const rows=this.drafts.get(key)||[];
    for(let i=rows.length-1;i>=0;i--)if(ids.includes(rows[i].id)){
      this.releaseSource(rows[i]);
      rows.splice(i,1);
    }
    if(this.drafts.get(key)===rows){this.save(key,rows);if(this.key===key)this.render();}
  }
  forget(matches){
    for(const [key,rows] of this.drafts)if(matches(key)){for(const row of rows)this.releaseSource(row);rows.splice(0);this.drafts.delete(key);try{sessionStorage.removeItem('attachments:'+key);}catch{}}
    try{for(let i=sessionStorage.length-1;i>=0;i--){const key=sessionStorage.key(i);if(key?.startsWith('attachments:')&&matches(key.slice(12)))sessionStorage.removeItem(key);}}catch{}
    if(this.key&&matches(this.key)){this.key=null;this.rows=[];this.error='';this.render();}
  }
  reset(){
    for(const rows of this.drafts.values())for(const row of rows)this.releaseSource(row);
    this.key=null;this.rows=[];this.drafts.clear();this.error='';this.render();
  }
  async thumbnailBlob(file){
    let width,height,source,decodeUrl;
    const canvas=document.createElement('canvas');
    try{
      if(typeof createImageBitmap==='function'){
        source=await createImageBitmap(file);width=source.width;height=source.height;
      }else if(typeof Image==='function'&&typeof URL?.createObjectURL==='function'){
        decodeUrl=URL.createObjectURL(file);
        source=await new Promise((resolve,reject)=>{const image=new Image();image.onload=()=>resolve(image);image.onerror=()=>reject(new Error('사진을 디코딩할 수 없습니다.'));image.src=decodeUrl;});
        width=source.naturalWidth;height=source.naturalHeight;
      }else throw Error('미리보기 이미지를 만들 수 없습니다.');
      const scale=Math.min(1,640/Math.max(width,height));
      canvas.width=Math.max(1,Math.round(width*scale));canvas.height=Math.max(1,Math.round(height*scale));
      canvas.getContext('2d').drawImage(source,0,0,canvas.width,canvas.height);
    }finally{
      source?.close?.();
      if(decodeUrl)URL.revokeObjectURL(decodeUrl);
    }
    const encode=type=>canvas.convertToBlob
      ?canvas.convertToBlob({type,quality:.8})
      :new Promise((resolve,reject)=>canvas.toBlob(value=>value?resolve(value):reject(new Error('미리보기 이미지를 만들 수 없습니다.')),type,.8));
    let blob=await encode('image/webp');
    if(blob.type!=='image/webp')blob=await encode('image/jpeg');
    return {data:blob,width:canvas.width,height:canvas.height,mime:blob.type||'image/jpeg'};
  }
  render(){
    const t=BridgeI18n.t,node=(tag,text,cls)=>{const n=document.createElement(tag);if(text)n.textContent=text;if(cls)n.className=cls;return n;};
    this.root.replaceChildren();this.button.disabled=!this.key||this.locked;
    if(this.error)this.root.append(node('p',t(this.error),'error'));
    for(const row of this.rows){
      const card=node('div',null,'attachment-chip'),info=node('div',null,'attachment-info');
      if(row.image){
        const image=node('img',null,'attachment-thumb');image.alt='';image.decoding='async';
        image.src=(row.status==='ready'&&row.thumb&&this.preview&&this.key)?this.preview(this.key,row.id):(row.objectUrl||'');
        if(row.status==='ready'&&this.preview&&this.key){image.src=this.preview(this.key,row.id);image.dataset.imagePreview=image.src+(image.src.includes('?')?'&':'?')+'variant=original';image.dataset.imageName=row.name;image.tabIndex=0;image.setAttribute('role','button');image.setAttribute('aria-label',t('이미지 첨부')+' '+row.name);}
        image.onerror=()=>image.remove();card.append(image);
      }
      info.append(node('strong',row.name));
      const status=row.reference?t('电脑项目引用'):row.status==='ready'?t('已上传'):row.status==='failed'?t(row.error):t('正在上传…');
      info.append(node('small',(row.kind==='directory'?t('文件夹'):row.size/1024/1024>=1?(row.size/1024/1024).toFixed(1)+' MB':Math.ceil(row.size/1024)+' KB')+' · '+status,row.status==='failed'?'error':''));card.append(info);
      if(row.status==='failed'&&!row.needsReselect){
        const retry=node('button',t('重试'),'plain');retry.type='button';retry.disabled=this.locked||!this.canUpload();
        retry.onclick=()=>{if(this.locked||!this.canUpload())return;row.status='pending';this.uploadPending(this.key,this.rows);};card.append(retry);
      }
      const remove=node('button','×','attachment-remove');remove.type='button';remove.disabled=this.locked&&!globalThis.window?.OfflineChatReader?.enabled;remove.setAttribute('aria-label',t('移除附件')+' '+row.name);
      const key=this.key;
      remove.onclick=()=>{this.error='';this.clear(key,[row.id]);this.onDraftChange?.();};card.append(remove);this.root.append(card);
    }
    this.root.hidden=!this.rows.length&&!this.error;this.onChange?.();
  }
}
if(typeof module!=='undefined')module.exports={ChatAttachments};
