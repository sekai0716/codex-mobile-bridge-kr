'use strict';

// The manager edits its own draft. The chat composer is never an edit buffer.
class MessageManagementBinding {
  constructor({target,request,notify,translate,beforeOpen=()=>{},onChanged,Panel=MessageManagement}){
    Object.assign(this,{target,request,notify,translate,beforeOpen,onChanged});
    this.reads=new Map();
    this.panel=new Panel({scope:()=>this.current().scope,t:translate,uuid:()=>this.current().uuid(),
      beforeOpen,load:scope=>this.load(scope),localRecords:scope=>this.records(this.current(scope)),
      reorder:(scope,value)=>this.change(scope,'reorder',value),withdraw:(scope,value)=>this.change(scope,'withdraw',value),
      ignore:(scope,value)=>this.change(scope,'ignore',value),ignoreLocal:(scope,record)=>this.ignoreLocal(scope,record),
      edit:(scope,value)=>this.change(scope,'edit',value),loadEditor:scope=>this.loadEditor(scope),
      saveEditor:(scope,value,previous)=>this.saveEditor(scope,value,previous),onError:notify,onChanged:()=>onChanged?.()});
  }
  current(scope){
    const target=this.target();
    if(!target?.scope||!target.drafts?.key(target.scope)||scope&&target.drafts.key(scope)!==target.drafts.key(target.scope))throw Error('채팅 또는 계정이 변경되었습니다. 메시지 관리를 다시 엽니다.');
    return target;
  }
  options(target,records){return {temporary:target.temporary,temporaryKey:target.temporaryKey,...(records?{records}:{})};}
  records(target){return target.drafts.pendingRecords(target.scope,this.options(target));}
  async readReceipts(url,scope){
    const controller=new AbortController();
    let timer;
    const deadline=new Promise((_,reject)=>{timer=setTimeout(()=>{
      reject(Error('连接超时'));
      controller.abort();
    },10000);});
    const current=()=>{
      if(controller.signal.aborted)return false;
      try{return !!this.current(scope);}catch{return false;}
    };
    try{return await Promise.race([deadline,this.request(url,undefined,controller.signal,current)]);}
    finally{clearTimeout(timer);}
  }
  async load(scope){
    const target=this.current(scope),records=this.records(target);
    if(!target.url)return {version:'',queue:[],unknown:[],receipts:[],capabilities:{reorder:false,withdraw:false,edit:false},reason:'이 연결은 네이티브 앱의 대기열을 사용합니다. 컴퓨터에서 관리하세요.'};
    const editor=this.loadEditor(scope),ids=[...new Set([...records.map(row=>row.id),editor?.id,editor?.sourceId].filter(Boolean))];
    let result,identityRetries=0;
    // Legacy and editor receipts stay bounded; repeated reads do not dispatch work.
    for(let index=0;index<Math.max(1,ids.length);index+=16){
      const query=ids.slice(index,index+16).map(id=>'id='+encodeURIComponent(id)).join('&');
      let response;
      for(;;){
        response=await this.readReceipts(target.url+(query?(target.url.includes('?')?'&':'?')+query:''),scope);
        this.current(scope);
        if(response.draftAccountIdentity===scope.account)break;
        if(response.identityPending!==true||response.draftAccountIdentity||identityRetries===3)throw Error('아직 계좌가 확인되지 않았습니다. 잠시 후 다시 시도하세요.');
        await new Promise(resolve=>setTimeout(resolve,[250,500,1000][identityRetries++]));
        this.current(scope);
      }
      result=result?{...response,receipts:[...result.receipts,...response.receipts]}:response;
    }
    const recovery=await target.drafts.reconcilePending(scope,{scope,receipts:result.receipts},this.options(target,records));
    this.current(scope);this.onChanged?.(recovery);return result;
  }
  reconcile(){
    let target;try{target=this.current();}catch{return Promise.resolve(null);}
    if(!target.url||!this.records(target).length)return Promise.resolve(null);
    const key=target.drafts.key(target.scope);
    if(this.reads.has(key))return this.reads.get(key);
    const identity=key+JSON.stringify(this.records(target).map(row=>[row.source,row.id,row.version]));
    if(this.retry?.identity===identity&&Date.now()<this.retry.at)return Promise.resolve(null);
    const delay=this.retry?.identity===identity?Math.min(30000,this.retry.delay*2):1000;
    const task=this.load(target.scope).catch(()=>null).finally(()=>{this.reads.delete(key);this.retry={identity,delay,at:Date.now()+delay};});
    this.reads.set(key,task);return task;
  }
  async change(scope,action,value){
    const target=this.current(scope);
    if(!target.url)throw Error('이 연결은 네이티브 앱의 대기열을 사용합니다. 컴퓨터에서 관리하세요.');
    const current=()=>{try{return !!this.current(scope);}catch{return false;}};
    const result=await this.request(target.url,{...value,action,expectedAccount:scope.account},
      undefined,current,false,{confirmSend:true});
    this.current(scope);this.onChanged?.();return result;
  }
  async ignoreLocal(scope,record){
    const target=this.current(scope);
    const result=await target.drafts.ignoreLocalPending(scope,record,this.options(target));
    this.current(scope);this.onChanged?.();return result;
  }
  loadEditor(scope){const target=this.current(scope);return target.drafts.read(target.drafts.key(scope,'queue-editor'));}
  async saveEditor(scope,value,previous){
    const target=this.current(scope),key=target.drafts.key(scope,'queue-editor');
    const expected=JSON.stringify(previous===undefined?this.loadEditor(scope):previous);
    const result=await target.drafts.coordinate(()=>{
      this.current(scope);
      if(JSON.stringify(target.drafts.read(key))!==expected)return {conflict:true};
      if(value===null){target.drafts.remove(key);return {ok:target.drafts.read(key)===null};}
      return {ok:target.drafts.write(key,value)};
    });
    if(result?.conflict)throw Error('이 수정사항은 다른 페이지에서 변경되었습니다. 메시지 관리를 다시 엽니다.');
    if(!result?.ok)throw Error('수정사항을 저장할 수 없습니다. 기기 저장 공간을 확인하고 다시 시도하세요.');
    return true;
  }
  async open(editId){try{return await this.panel.open(editId);}catch(error){this.notify(this.translate(error.message));}}
}
if(typeof module!=='undefined')module.exports={MessageManagementBinding};
