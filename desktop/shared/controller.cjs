'use strict';
const {spawn}=require('node:child_process');
const path=require('node:path');
function runWorker({executable,prefix=[],dataDir},action,payload){
  const allowed=new Set(['tailscale-setup','read-credentials','server-setup','connection-credentials','snapshot','save','start','stop','logs','test-notification','webhook-endpoint','network-adaptation','deployment','export-deployment','check-entry','devices','pairing','account', 'accounts', 'cli-access', 'harness', 'desktop-sessions','notification-watches','transfer-settings','update-preflight','update-prepare','update-backup']);
  if(!allowed.has(action))return Promise.reject(Error('未知操作'));
  return new Promise((resolve,reject)=>{
    const child=spawn(executable,[...prefix,action,'--data-dir',dataDir],{stdio:['pipe','pipe','pipe'],windowsHide:true});
    let output='',error='';
    const timer=setTimeout(()=>{child.kill();reject(Error('로컬 작업 시간이 초과되었습니다. 실행 로그를 확인하세요.'));},action==='server-setup'?300000:action==='connection-credentials'?60000:action==='update-prepare'?180000:['account','accounts','cli-access','harness','desktop-sessions'].includes(action)?150000:action==='notification-watches'?45000:25000);
    child.stdout.setEncoding('utf8');child.stdout.on('data',data=>{output+=data;});
    child.stderr.setEncoding('utf8');child.stderr.on('data',data=>{error+=data;});
    child.on('error',err=>{clearTimeout(timer);reject(Error('게이트웨이 런타임을 시작할 수 없습니다.：'+err.message));});
    child.on('close',()=>{clearTimeout(timer);try{const value=JSON.parse(output.trim());if(!value.ok)throw Object.assign(Error(value.error),{validation:value.validation});resolve(value.result);}catch(e){reject(output.trim()?e:Error('게이트웨이가 실행 중일 때 결과가 반환되지 않았습니다. 로그를 확인하거나 앱을 다시 설치하세요.'));}});
    child.stdin.on('error',()=>{});child.stdin.end(payload===undefined?'':JSON.stringify(payload));
  });
}
function workerFor({packaged,resources,root,dataDir}){
  return packaged?{executable:path.join(resources,'gateway',process.platform==='win32'?'codex-mobile-gateway.exe':'codex-mobile-gateway'),dataDir}:
    {executable:process.env.CMB_PYTHON||(process.platform==='win32'?'python':'python3'),prefix:['-B',path.join(root,'desktop.py')],dataDir};
}
// One private read-only worker per controller. Writes remain one-shot commands.
function createSnapshotWorker({launch=spawn,timeout=25000}={}){
  let child,key,pending,buffer='';
  function close(error=Error('현황조회가 마감되었습니다')){
    const old=child;child=null;key=null;buffer='';
    if(pending){clearTimeout(pending.timer);pending.reject(error);pending=null;}
    old?.kill();
  }
  function read(options){
    const next=JSON.stringify(options);
    if(child&&key!==next)close();
    if(pending)return pending.promise;
    if(!child){
      child=launch(options.executable,[...(options.prefix||[]),'snapshot-stream','--data-dir',options.dataDir],{stdio:['pipe','pipe','pipe'],windowsHide:true});
      key=next;const current=child;
      const failed=error=>{if(child===current)close(error);};
      current.on('error',failed);current.on('close',()=>failed(Error('상태 쿼리 프로세스가 종료되었습니다.')));
      current.stdin.on('error',failed);current.stderr.on('data',()=>{});
      current.stdout.setEncoding('utf8');
      current.stdout.on('data',data=>{
        if(child!==current)return;
        buffer+=data;let end;
        while((end=buffer.indexOf('\n'))!==-1){
          const line=buffer.slice(0,end);buffer=buffer.slice(end+1);
          if(!pending)continue;
          const request=pending;pending=null;clearTimeout(request.timer);
          try{const value=JSON.parse(line);if(!value.ok)throw Error(value.error);request.resolve(value.result);}
          catch(error){request.reject(error);}
        }
      });
    }
    let resolve,reject;const promise=new Promise((yes,no)=>{resolve=yes;reject=no;});
    pending={promise,resolve,reject,timer:setTimeout(()=>close(Error('상태 쿼리 시간 초과')),timeout)};
    child.stdin.write(JSON.stringify({action:'snapshot'})+'\n');
    return promise;
  }
  return {read,close};
}

// Separate from snapshots: serialize private mutations and keep login state
// alive across requests. The worker hands ownership to the public gateway.
function createManagementWorker({launch=spawn,timeout=150000,queueTimeout=30000}={}){
  let owner,pending,queue=Promise.resolve(),generation=0;
  function finish(error,result){
    const request=pending;if(!request)return;
    pending=null;clearTimeout(request.timer);
    if(error)request.reject(error);else request.resolve(result);
    request.done();
  }
  function retire(current){
    if(!current||current.retiring)return;
    current.retiring=true;
    // Ending stdin lets Python finish its accepted operation and close local
    // services. Its process exit, not the UI timeout, releases ownership.
    current.child.stdin.end();
  }
  function close(error=Error('현지 관리가 종료되었습니다.')){
    generation++;
    if(pending){clearTimeout(pending.timer);pending.reject(error);}
    retire(owner);
  }
  async function ensure(options,epoch){
    const key=JSON.stringify(options);
    if(owner&&(owner.key!==key||owner.retiring)){
      const old=owner;retire(old);await old.exited;
    }
    if(epoch!==generation)throw Error('현지 관리가 종료되었습니다.');
    if(!owner){
      const child=launch(options.executable,[...(options.prefix||[]),'management-stream','--data-dir',options.dataDir],{stdio:['pipe','pipe','pipe'],windowsHide:true});
      let release;const exited=new Promise(resolve=>{release=resolve;});
      const current=owner={child,key,buffer:'',retiring:false,exited};
      const failed=error=>{
        if(owner!==current)return;
        if(pending){clearTimeout(pending.timer);pending.reject(error);}
        retire(current);
      };
      child.on('error',failed);
      child.on('close',()=>{
        if(owner===current){finish(Error('로컬 관리 프로세스가 종료되었습니다.'));owner=null;}
        release();
      });
      child.stdin.on('error',failed);child.stderr.on('data',()=>{});child.stdout.setEncoding('utf8');
      child.stdout.on('data',data=>{
        if(owner!==current)return;
        current.buffer+=data;let end;
        while((end=current.buffer.indexOf('\n'))!==-1){
          const line=current.buffer.slice(0,end);current.buffer=current.buffer.slice(end+1);
          if(!pending)continue;
          try{const value=JSON.parse(line);if(!value.ok)throw Object.assign(Error(value.error),{validation:value.validation});finish(null,value.result);}
          catch(error){finish(error);}
        }
      });
    }
    return owner;
  }
  function call(options,action,payload){
    const blocked=()=>Error('이전 로컬 작업의 결과를 기다리는 중입니다. 다시 시도하세요.');
    if(pending?.timedOut)return Promise.reject(blocked());
    const epoch=generation;
    let resolve,reject;const result=new Promise((yes,no)=>{resolve=yes;reject=no;});
    let expired=false;
    const deadline=performance.now()+queueTimeout;
    const expire=()=>{expired=true;reject(blocked());};
    // A caller whose queue wait expired must never run later behind a stalled write.
    const wait=setTimeout(expire,queueTimeout);
    const dispatch=queue.then(async()=>{
      if(expired)return;
      if(performance.now()>=deadline){expire();return;}
      const current=await ensure(options,epoch);
      if(expired)return;
      if(epoch!==generation)throw Error('현지 관리가 종료되었습니다.');
      if(performance.now()>=deadline){expire();return;}
      clearTimeout(wait);
      await new Promise(done=>{
        pending={resolve,reject,done,timer:setTimeout(()=>{
          // Tell the caller its outcome is unknown, but keep the internal queue
          // occupied until the original response or worker exit. Never replay.
          pending.timedOut=true;
          reject(Error('로컬 작업 시간이 초과되었습니다. 결과를 확인하려면 상태를 새로고침하세요.'));
        },timeout)};
        try{current.child.stdin.write(JSON.stringify({action,payload})+'\n');}
        catch(error){clearTimeout(pending.timer);reject(error);retire(current);}
      });
    }).catch(reject).finally(()=>clearTimeout(wait));
    queue=dispatch.catch(()=>{});
    return result;
  }
  return {call,close};
}

module.exports={runWorker,workerFor,createSnapshotWorker,createManagementWorker};
