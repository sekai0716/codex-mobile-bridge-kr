const fs=require('node:fs'),path=require('node:path'),vm=require('node:vm');
const {webcrypto,randomUUID}=require('node:crypto');
const [root,profile,firstSave]=process.argv.slice(2),stats={starts:0,sends:0,trust:0,files:0,attempts:0};
const counts=path.join(root,'counts.json');
// Python may inspect the counters while the fixture is still running.
function publishCounts(){
  fs.writeFileSync(counts+'.tmp',JSON.stringify(stats));
  fs.renameSync(counts+'.tmp',counts);
}
function increment(key){
  const value=++stats[key];
  publishCounts();
  return value;
}
publishCounts();
const api={
  getAll:async()=>[],checkTrust:async cwd=>{increment('trust');return {trusted:cwd===root};},
  readFileAtCwd:async(cwd,name)=>({contents:fs.readFileSync(path.join(cwd,name),'utf8')}),
  writeSessionFile:async()=>{throw Error('no session exists');},
  start:async()=>{increment('starts');throw Error('unexpected model turn');},
  sendMessage:async()=>{increment('sends');throw Error('unexpected model turn');},
};
const app={'claude.web':{LocalSessions:api,FileSystem:{async savePastedFile(base64,mime,name){
  if(increment('attempts')===1&&firstSave==='reject')throw Error('first staging failed');
  const file=path.join(profile,randomUUID()+'-'+name);
  fs.writeFileSync(file,Buffer.from(base64,'base64'));increment('files');return {path:file};
}}}};
const source=fs.readFileSync(path.join(root,'console-connect.js'),'utf8');
vm.runInNewContext(source,{window:app,crypto:webcrypto,btoa,TextEncoder,Uint8Array,console,setTimeout,clearTimeout})
  .catch(error=>{console.error(error);process.exitCode=1;});
