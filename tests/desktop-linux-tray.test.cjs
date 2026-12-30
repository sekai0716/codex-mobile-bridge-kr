'use strict';
const test=require('node:test'),assert=require('node:assert/strict');
const fs=require('node:fs'),path=require('node:path'),vm=require('node:vm');
const {EventEmitter}=require('node:events');
const main=path.resolve(__dirname,'../desktop/main.cjs'),requireMain=require('node:module').createRequire(main);
const trayModule=requireMain('./shell/tray.cjs');
const tick=()=>new Promise(setImmediate);

async function boot({platform='linux',host=async()=>true,fail}={}){
  const app=new EventEmitter(),calls=[],windows=[],icons=[];
  let ready;
  Object.assign(app,{requestSingleInstanceLock:()=>true,whenReady:()=>({then(fn){ready=fn;}}),
    getLocale:()=>'ko-KR',getPath:()=>'/fixture',setAppUserModelId(){},quit(){calls.push('quit');app.emit('before-quit');}});
  class BrowserWindow extends EventEmitter{
    constructor(options){
      super();windows.push(this);this.visible=options.show;
      this.webContents=Object.assign(new EventEmitter(),{setWindowOpenHandler(){}});
    }
    loadFile(){} setIcon(){} isDestroyed(){return false;} isMinimized(){return false;}
    focus(){} show(){this.visible=true;} hide(){this.visible=false;} isVisible(){return this.visible;}
    close(){
      let prevented=false;this.emit('close',{preventDefault(){prevented=true;}});
      if(!prevented){this.emit('closed');app.emit('window-all-closed');}
    }
  }
  class Tray extends EventEmitter{
    constructor(icon){super();if(fail==='icon')throw Error('icon unavailable');icons.push(this);this.icon=icon;}
    setToolTip(){} setImage(icon){this.icon=icon;} destroy(){this.destroyed=true;}
    setContextMenu(menu){if(fail==='menu')throw Error('no menu');this.menu=menu;}
  }
  const electron={app,BrowserWindow,Tray,Menu:{buildFromTemplate:items=>items},nativeTheme:new EventEmitter(),
    nativeImage:{createFromPath:()=>({setTemplateImage(){}})},dialog:{showErrorBox:()=>calls.push('error')},
    clipboard:{writeText:url=>calls.push('copy '+url)},shell:{openExternal:url=>calls.push('open '+url)}};
  const worker=async action=>{
    if(action!=='snapshot')calls.push(action);
    return {runtime:{running:true},urls:['https://test.invalid']};
  };
  const context=vm.createContext({__dirname:path.dirname(main),process:{env:{},platform,argv:[]},workerStub:worker,
    require(name){
      if(name==='electron')return electron;
      if(name==='./shell/tray.cjs')return {...trayModule,linuxTrayHost:host,
        createTray:opts=>trayModule.createTray({...opts,setTimer:()=>0,clearTimer(){}})};
      if(name==='./features/connections/qr.cjs')return {};
      if(name==='./shared/gateway-language.cjs')return {publishLanguage(){}};
      if(name==='./login-startup.cjs')return {restoreDevelopmentEnvironment(){},createLoginStartup:()=>({hidden:()=>false})};
      if(name==='./shared/controller.cjs')return {createSnapshotWorker:()=>({close(){}}),createManagementWorker:()=>({close(){}})};
      if(name==='node:fs')return {readFileSync(){throw Error('no saved language');}};
      return requireMain(name);
    }});
  vm.runInContext(fs.readFileSync(main,'utf8'),context);
  vm.runInContext("loadDataDir=()=>'/fixture';setupUpdater=register=appearance=restoreOfficialService=()=>{};worker=workerStub;",context);
  await ready();await tick();
  assert.equal(windows.length,1);assert.equal(windows[0].visible,true);assert.deepEqual(calls,[]);
  return {app,icons,window:windows[0],calls,theme:electron.nativeTheme};
}

test('Linux host check is bounded and rejects missing tools, errors and a watcher without a panel',async()=>{
  for(const [error,reply,expected] of [[null,'(<true>,)\n',true],[null,'(<false>,)',false],
    [null,'true',false],[Error('timeout'),'(<true>,)',false],[Error('ENOENT'),'',false]]){
    let request;
    const present=await trayModule.linuxTrayHost((file,args,options,cb)=>{request={file,args,options};cb(error,reply);});
    assert.equal(request.file,'/usr/bin/gdbus');assert.equal(request.args.at(-1),'IsStatusNotifierHostRegistered');
    assert.ok(request.options.timeout>0&&request.options.timeout<=2000);assert.ok(!request.options.shell);
    assert.equal(present,expected);
  }
});
for(const platform of ['linux','win32','darwin'])test(platform+' restores the same window and distinguishes both exit commands',async()=>{
  let probes=0;
  const ui=await boot({platform,host:async()=>{probes++;return true;}});
  assert.equal(ui.icons.length,1);
  const [tray]=ui.icons,find=label=>tray.menu.find(i=>i.label?.includes(label));
  ui.window.close();await tick();assert.equal(ui.window.visible,false);assert.deepEqual(ui.calls,[]);
  tray.emit(platform==='linux'?'click':'double-click');assert.equal(ui.window.visible,true);
  ui.window.close();ui.app.emit('second-instance',{},[]);await tick();assert.equal(ui.window.visible,true);
  ui.window.close();find('제어판 열기').click();assert.equal(ui.window.visible,true);
  if(platform==='linux'){
    assert.ok(probes>0);ui.theme.shouldUseDarkColors=true;ui.theme.emit('updated');assert.match(tray.icon,/icon-dark\.png$/);
  }else assert.equal(probes,0);
  await find('접속 주소 열기').click();await find('접속 주소 복사').click();
  find('게이트웨이 유지').click();assert.equal(tray.destroyed,true);
  assert.deepEqual(ui.calls,['open https://test.invalid','copy https://test.invalid','quit']);
  const other=await boot({platform});await other.icons[0].menu.find(i=>i.label?.includes('중지 후 종료')).click();
  assert.deepEqual(other.calls,['stop','quit']);
});
for(const fail of ['absent','icon','menu'])test('Linux keeps normal window close without a usable tray: '+fail,async()=>{
  const ui=await boot({host:async()=>fail!=='absent',fail});
  if(fail==='menu')assert.equal(ui.icons[0]?.destroyed,true);
  else assert.equal(ui.icons.length,0);
  ui.window.close();assert.deepEqual(ui.calls,['quit']);
});
test('Linux does not block startup or create a tray after quit when the bus stalls',async()=>{
  let finish;
  const ui=await boot({host:()=>new Promise(resolve=>{finish=resolve;})});
  ui.window.close();finish(true);await tick();assert.deepEqual(ui.calls,['quit']);assert.equal(ui.icons.length,0);
});
test('Linux falls back after panel loss without closing a reactivated controller',async()=>{
  let present=true;
  const ui=await boot({host:async()=>present});
  present=false;ui.window.close();ui.app.emit('second-instance',{},[]);await tick();
  assert.equal(ui.window.visible,true);assert.deepEqual(ui.calls,[]);
  ui.window.close();await tick();assert.deepEqual(ui.calls,['quit']);
});
test('a delayed failed panel check cannot quit after a second successful hide',async()=>{
  const answers=[];
  const ui=await boot({host:()=>answers.length?answers.shift():Promise.resolve(true)});
  let finish;
  answers.push(new Promise(resolve=>{finish=resolve;}),Promise.resolve(true));
  ui.window.close();ui.icons[0].emit('click');ui.window.close();await tick();
  finish(false);await tick();
  assert.deepEqual(ui.calls,[]);assert.equal(ui.window.visible,false);
  ui.icons[0].emit('click');assert.equal(ui.window.visible,true);
});
