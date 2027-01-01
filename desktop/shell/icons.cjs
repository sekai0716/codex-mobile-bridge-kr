'use strict';
const path=require('node:path');

function createIconTheme({app,nativeTheme,nativeImage,assetsDir,getWindow,getTray,platform=process.platform}){
  const images=new Map(),linuxImages=new Map();
  let listening=false;
  function dark(){
    return platform==='win32'?(nativeTheme.shouldUseDarkColorsForSystemIntegratedUI??nativeTheme.shouldUseDarkColors):nativeTheme.shouldUseDarkColors;
  }
  function file(extension='png'){return path.join(assetsDir,`icon${dark()?'-dark':''}.${extension}`);}
  function scaledIcon(source,size,scales){
    if(source.isEmpty())return;
    // 축소한 픽셀만 새 이미지에 넣어 캐시가 1024px 원본을 붙잡지 않게 한다.
    const icon=nativeImage.createEmpty();
    for(const scaleFactor of scales){
      const side=size*scaleFactor;
      const buffer=source.resize({width:side,height:side}).toPNG();
      icon.addRepresentation({scaleFactor,buffer});
    }
    const available=icon.getScaleFactors();
    if(scales.every(scale=>available.includes(scale)))return icon;
  }
  function image(filename){
    if(!images.has(filename))images.set(filename,nativeImage.createFromPath(filename));
    return images.get(filename);
  }
  function linuxIcons(){
    const filename=file();
    if(!linuxImages.has(filename)){
      const window=scaledIcon(nativeImage.createFromPath(filename),256,[1]);
      if(!window)return;
      linuxImages.set(filename,{window});
    }
    return linuxImages.get(filename);
  }
  function windowIcon(){
    if(platform==='linux')return linuxIcons()?.window;
    return file(platform==='win32'?'ico':'png');
  }
  function trayIcon(){
    if(platform==='linux'){
      const icons=linuxIcons();
      if(!icons)return;
      // 2배 이미지를 명시해 Electron이 트레이용 이미지를 다시 확대하지 않게 한다.
      icons.tray??=scaledIcon(icons.window,32,[1,2]);
      return icons.tray;
    }
    if(platform!=='darwin')return windowIcon();
    const template=image(path.join(assetsDir,'trayTemplate.png'));
    template.setTemplateImage(true);
    return template;
  }
  function update(){
    const window=getWindow();
    if(platform==='darwin')app.dock?.setIcon(image(file()));
    else if(window&&!window.isDestroyed()){
      const icon=windowIcon();
      if(!icon)return;
      window.setIcon(icon);
    }
    const tray=getTray();
    if(tray){
      const icon=trayIcon();
      if(icon)tray.setIcon(icon);
    }
  }
  return {windowIcon,trayIcon,update,
    start(){if(!listening){nativeTheme.on('updated',update);listening=true;}update();},
    dispose(){
      if(listening)nativeTheme.removeListener('updated',update);
      listening=false;images.clear();linuxImages.clear();
    },
  };
}
module.exports={createIconTheme};
