'use strict';
const test=require('node:test'),assert=require('node:assert/strict');
const fs=require('node:fs'),path=require('node:path'),vm=require('node:vm');
const {EventEmitter}=require('node:events');
const main=path.resolve(__dirname,'../desktop/main.cjs'),requireMain=require('node:module').createRequire(main);
const trayModule=requireMain('./shell/tray.cjs');
const tick=()=>new Promise(setImmediate);

async function boot({platform='linux',host=async()=>true,fail,missing=new Set()}={}){
  const app=new EventEmitter(),calls=[],windows=[],icons=[],resizes=[];
  let ready;
  Object.assign(app,{requestSingleInstanceLock:()=>true,whenReady:()=>({then(fn){ready=fn;}}),
    getLocale:()=>'ko-KR',getPath:()=>'/fixture',setAppUserModelId(){},quit(){calls.push('quit');app.emit('before-quit');}});
  class BrowserWindow extends EventEmitter{
    constructor(options){
      super();windows.push(this);this.visible=options.show;this.initialIcon=this.icon=options.icon;
      this.webContents=Object.assign(new EventEmitter(),{setWindowOpenHandler(){}});
    }
    loadFile(){} setIcon(icon){this.icon=icon;} isDestroyed(){return false;} isMinimized(){return false;}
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
  function image(filename){
    return {filename,representations:[],setTemplateImage(){},
      isEmpty(){return !this.filename;},
      getScaleFactors(){return this.representations.map(item=>item.scaleFactor);},
      resize({width,height}){
        if(this.isEmpty())return {toPNG:()=>Buffer.alloc(0)};
        const pixels={file:path.basename(this.filename),width,height};
        resizes.push(pixels);
        return {toPNG:()=>Buffer.from(JSON.stringify(pixels))};
      },
      addRepresentation({buffer,scaleFactor}){
        if(!buffer.length||missing.has(scaleFactor))return;
        const pixels=JSON.parse(buffer);
        this.filename=pixels.file;
        this.representations.push({...pixels,scaleFactor});
      },
    };
  }
  const electron={app,BrowserWindow,Tray,Menu:{buildFromTemplate:items=>items},nativeTheme:new EventEmitter(),
    nativeImage:{createFromPath:file=>image(missing.has(path.basename(file))?null:file),createEmpty:()=>image()},
    dialog:{showErrorBox:()=>calls.push('error')},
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
  return {app,icons,window:windows[0],calls,theme:electron.nativeTheme,resizes};
}

function checkWindow(icon,file){
  assert.deepEqual(icon.representations,[{file,width:256,height:256,scaleFactor:1}]);
}
function checkTray(icon,file){
  assert.deepEqual(icon.representations,[
    {file,width:32,height:32,scaleFactor:1},
    {file,width:64,height:64,scaleFactor:2},
  ]);
}
test('Linux reuses bounded window and tray images across repeated theme changes',async()=>{
  const {window,icons:[tray],theme,resizes}=await boot();
  checkWindow(window.initialIcon,'icon.png');
  assert.equal(window.icon,window.initialIcon);
  checkTray(tray.icon,'icon.png');
  const light=[window.icon,tray.icon];
  theme.shouldUseDarkColors=true;theme.emit('updated');
  checkWindow(window.icon,'icon-dark.png');
  checkTray(tray.icon,'icon-dark.png');
  const dark=[window.icon,tray.icon];
  for(let i=0;i<100;i++){
    theme.shouldUseDarkColors=i%2===1;theme.emit('updated');
    const expected=theme.shouldUseDarkColors?dark:light;
    assert.equal(window.icon,expected[0]);assert.equal(tray.icon,expected[1]);
  }
  assert.equal(resizes.length,6);
});
test('Linux waits for a tray host and registers the current appearance when it arrives',async()=>{
  let finish;
  const ui=await boot({host:()=>new Promise(resolve=>{finish=resolve;})});
  ui.theme.shouldUseDarkColors=true;ui.theme.emit('updated');
  assert.equal(ui.icons.length,0);
  assert.deepEqual(ui.resizes.map(item=>item.width),[256,256]);
  finish(true);await tick();
  checkTray(ui.icons[0].icon,'icon-dark.png');
  checkWindow(ui.window.icon,'icon-dark.png');
});
for(const unavailable of ['icon-dark.png',2])test('Linux retries an unavailable icon without installing a broken tray image: '+unavailable,async()=>{
  const missing=new Set();
  const {theme,window,icons:[tray]}=await boot({missing});
  const previous=tray.icon;
  missing.add(unavailable);
  theme.shouldUseDarkColors=true;theme.emit('updated');
  assert.equal(tray.icon,previous);
  if(unavailable==='icon-dark.png')assert.equal(window.icon,window.initialIcon);
  missing.clear();theme.emit('updated');
  checkWindow(window.icon,'icon-dark.png');
  checkTray(tray.icon,'icon-dark.png');
});
test('Linux never hides the window behind an empty tray icon at startup',async()=>{
  const ui=await boot({missing:new Set(['icon.png'])});
  assert.equal(ui.icons.length,0);
  ui.window.close();assert.deepEqual(ui.calls,['quit']);
});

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
    assert.ok(probes>0);ui.theme.shouldUseDarkColors=true;ui.theme.emit('updated');checkTray(tray.icon,'icon-dark.png');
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
