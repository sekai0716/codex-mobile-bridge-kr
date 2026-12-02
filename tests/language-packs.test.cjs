'use strict';
const test=require('node:test'),assert=require('node:assert/strict');
const {loadLanguagePacks}=require('./helpers/language-packs.cjs');
const {execFileSync}=require('node:child_process'),path=require('node:path');

test('Korean system messages cover Chinese gateway error literals',()=>{
  const ui=loadLanguagePacks(),han=/\p{Script=Han}/u;
  const script=path.join(__dirname,'fixtures','gateway-language-errors.py');
  const errors=JSON.parse(execFileSync(process.platform==='win32'?'python':'python3',['-B',script],{encoding:'utf8',maxBuffer:4*1024*1024}));
  const sources=Object.entries(errors).filter(([source])=>han.test(source));
  assert.ok(sources.length>0,'No Chinese gateway errors were discovered');
  const missing=sources.filter(([source])=>han.test(ui.translateTo(source,'ko')));
  assert.deepEqual(missing,[],'Untranslated gateway errors: '+JSON.stringify(missing));
  assert.deepEqual(Object.entries(ui.packs.ko).filter(([,text])=>han.test(text)),[]);
});

test('Chinese, English and Korean packs keep the same registered UI message set',()=>{
  const ui=loadLanguagePacks(),keys=Object.keys(ui.canonicalDictionary);
  assert.ok(keys.length>=3903);
  for(const locale of ['en','ko','zh'])assert.deepEqual(Object.keys(ui.packs[locale]).sort(),keys.slice().sort());
  for(const [locale,expected]of [['en','Side chat'],['ko','사이드 채팅'],['zh','侧边聊天']]){
    ui.setLanguage(locale);assert.equal(ui.t('보조 채팅'),expected);
    assert.equal(ui.t('constructor'),'constructor');assert.equal(ui.t('__proto__'),'__proto__');assert.equal(ui.t(''),'');
    for(const value of ['사용자가 정한 보조 채팅 제목','echo "보조 채팅"','/tmp/단말기.txt','用户自己的聊天标题'])assert.equal(ui.t(value),value);
  }
});

test('saved Chinese aliases and Korean selections remain explicit across reloads',()=>{
  for(const [saved,expected]of [['zh','zh'],['zh-CN','zh'],['ko','ko'],['ko-KR','ko'],['en','en']]){
    let written;const ui=loadLanguagePacks({localStorage:{getItem:()=>saved,setItem:(key,value)=>written=[key,value]}});
    assert.equal(ui.language(),expected);ui.setLanguage(saved);assert.deepEqual(written,['bridge-language',expected]);
  }
});

test('English and original Chinese inputs resolve through the Korean pack',()=>{
  const ui=loadLanguagePacks();ui.setLanguage('ko');
  assert.equal(ui.t('思考摘要'),'추론 요약');assert.equal(ui.t('Side chat'),'사이드 채팅');
  assert.equal(ui.t('이 채팅 이어가기…'),'메시지를 입력하세요');
  ui.setLanguage('zh');assert.equal(ui.t('Message…'),'输入消息…');
  ui.setLanguage('en');assert.equal(ui.t('이 채팅 이어가기…'),'Message…');
});

test('desktop connection errors from the gateway use the selected language',()=>{
  const ui=loadLanguagePacks();
  const missingConnection='桌面 App 未连接，请打开 Codex App。';
  const messages=[
    "原生桌面连接身份无法核验，请在账号管理中检查连接状态。",
    "桌面读取超时；尚未取得实时会话状态。",
    "桌面 App 未连接，请打开 Codex App。",
    "原生桌面连接在握手期间已变化。",
    "消息过大",
    "桌面连接已断开",
    "桌面连接已断开；请检查会话后再决定是否重发。",
    "桌面请求未完成",
    "桌面响应超时；操作可能已提交，请查看会话后再决定是否重发。",
    "桌面 IPC 帧长度不兼容",
  ];
  for(const source of messages){
    assert.match(ui.translateTo(source,'ko'),/[가-힣]/u,source);
    assert.doesNotMatch(ui.translateTo(source,'ko'),/\p{Unified_Ideograph}/u,source);
    assert.match(ui.translateTo(source,'en'),/^[\x20-\x7e]+$/,source);
    assert.equal(ui.translateTo(source,'zh'),source);
  }
  assert.equal(ui.translateTo(missingConnection,'ko'),'Codex 데스크톱 앱에 연결할 수 없습니다. PC에서 Codex를 열어 주세요.');
  assert.equal(ui.translateTo(missingConnection,'en'),'Unable to connect to the Codex desktop app. Open Codex on your computer.');
});

test('project folder and creation result errors have distinct localized messages',()=>{
  const ui=loadLanguagePacks();
  for(const [source,expected] of [
    ['当前目录已变化，请刷新后新建','현재 폴더가 변경되었습니다. 새로고침한 뒤 폴더를 만들어 주세요.'],
    ['文件夹已存在，请刷新后选择','이미 있는 폴더입니다. 새로고침한 뒤 해당 폴더를 선택해 주세요.'],
    ['聊天已创建，但模型或思考强度尚未确认，请检查原会话；不会重复创建','채팅을 만들었습니다. 새로 만들 필요 없이 기존 채팅에서 모델과 추론 강도를 확인해 주세요.'],
  ]){
    assert.equal(ui.translateTo(source,'ko'),expected);
    assert.equal(ui.translateTo(source,'zh'),source);
    assert.match(ui.translateTo(source,'en'),/^[A-Za-z]/);
  }
});

test('Git, attachment, account and connection messages use the selected language',()=>{
  const ui=loadLanguagePacks(),{translate}=require('../desktop/shared/i18n.js');
  const messages=[
    ['提交历史','커밋 기록','Commit history'],
    ['正在读取本机附件…','첨부파일을 불러오는 중…','Loading the saved attachment…'],
    ['此附件未保存到本机，请联网上看。','이 기기에 저장되지 않은 첨부파일입니다. 인터넷에 연결해 확인하세요.','This attachment is not saved on this device. Connect to view it.'],
    ['消息内容已变化，请重试','메시지 내용이 바뀌었습니다. 다시 시도하세요.','The message changed. Try again.'],
    ['官方账号额度','공식 계정 한도','Official account quota'],
    ['请先发送附件和 Skill，再单独设定目标','첨부파일과 스킬을 먼저 보낸 뒤 목표를 따로 설정하세요.','Send attachments and skills before setting the goal separately.'],
    ['粘贴浏览器完成授权后的完整回调地址','브라우저에서 인증을 마친 뒤 전체 콜백 주소를 붙여넣으세요.','Paste the full callback URL after authorizing in the browser.'],
    ['网关操作未完成','게이트웨이 작업을 완료하지 못했습니다.','Gateway action failed'],
  ];
  for(const [source,korean,english] of messages){
    assert.equal(ui.translateTo(source,'ko'),korean);
    assert.equal(ui.translateTo(source,'en'),english);
    assert.equal(ui.translateTo(source,'zh'),source);
  }
  assert.equal(translate("Error invoking remote method 'start': Error: 网关操作未完成",'ko-KR'),messages.at(-1)[1]);
});

test('history transfer errors and mobile connection controls switch languages without changing user paths',()=>{
  const ui=loadLanguagePacks();
  for(const [source,expected] of [
    ['전화 액세스만 비활성화',['모바일 연결만 끄기','Disable phone access only','仅停用手机接入']],
    ['전화 연결 해제',['기기 연결 해제','Unlink phone','解除绑定']],
    ['手机访问地址（HTTPS）',['모바일 접속 주소(HTTPS)','Phone access address (HTTPS)','手机访问地址（HTTPS）']],
    ['入口通知',['접속 주소 알림','Gateway address notifications','入口通知']],
    ['스캔하여 연결',['QR 코드로 연결','Scan to connect','扫码连接电脑']],
  ]){
    assert.deepEqual(['ko','en','zh'].map(language=>ui.translateTo(source,language)),expected,source);
  }
  for(const [language,reason,channel] of [
    ['ko','전송 파일 조각이 올바르지 않습니다.','연결 경로'],
    ['en','Invalid transfer chunk.','Connection channels'],
    ['zh','传输分段无效','连接信道'],
  ]){
    ui.setLanguage(language);
    assert.equal(ui.t('传输分段无效'),reason);
    assert.equal(ui.t('Connection channels'),channel);
    assert.equal(ui.t('/work/连接信道.txt'),'/work/连接信道.txt');
  }
});

test('gateway diagnostics for shared Codex, Git, terminal and offline delivery use the selected language',()=>{
  const ui=loadLanguagePacks(),{translate}=require('../desktop/shared/i18n.js');
  const messages=[
    ['共享接入仍在使用或退出中，请稍后重试','공유 연결을 사용 중이거나 종료 중입니다. 잠시 후 다시 시도하세요.','The shared connection is in use or shutting down. Try again shortly.'],
    ['网关程序已变化，请重新初始化 Codex 原生连接','게이트웨이 실행 파일이 변경됐습니다. Codex 데스크톱 연결을 다시 초기화하세요.','The gateway executable has changed. Initialize the native Codex connection again.'],
    ['无法读取 Git 仓库位置','Git 저장소 경로를 확인할 수 없습니다.','Could not determine the Git repository location.'],
    ['终端已关闭，请重新打开','터미널이 닫혔습니다. 다시 여세요.','The terminal is closed. Open it again.'],
    ['此接入暂不支持离线投递','이 연결에서는 오프라인 메시지 전송을 아직 지원하지 않습니다.','This connection does not support offline message delivery yet.'],
  ];
  for(const [source,korean,english] of messages){
    assert.equal(ui.translateTo(source,'ko'),korean);
    assert.equal(ui.translateTo(source,'en'),english);
    assert.equal(ui.translateTo(source,'zh'),source);
    assert.equal(translate("Error invoking remote method 'accounts': Error: "+source,'ko-KR'),korean);
  }
  const source='Codex 原生共享连接尚未就绪，可在账号管理中查看自动准备状态；不会另起运行时重试写入';
  assert.match(ui.translateTo(source,'ko'),/계정 관리.*전송을 다시 시도하지 않았습니다\./);
  assert.equal(ui.translateTo(source,'zh'),source);
  assert.equal(ui.translateTo('echo "终端已关闭，请重新打开"','ko'),'echo "终端已关闭，请重新打开"');
});
