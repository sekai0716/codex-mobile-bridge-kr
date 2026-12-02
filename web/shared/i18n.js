'use strict';
// 문구는 언어팩에서 읽는다. 이 모듈은 등록된 UI 키의 선택과 표시만 담당한다.
const BridgeI18n=(()=>{
  const packs=typeof module!=='undefined'&&module.exports&&typeof require==='function'?{
    en:require('./locales/en.js'),'ko-KR':require('./locales/ko-KR.js'),
    'zh-CN':require('./locales/zh-CN.js'),legacy:require('./locales/legacy.js')
  }:globalThis.BridgeLanguagePacks;
  for(const name of ['en','ko-KR','zh-CN','legacy'])if(!packs?.[name])throw Error('Missing UI language pack: '+name);
  const en=packs.en,aliases=packs.legacy,translations={en,ko:packs['ko-KR'],zh:packs['zh-CN']};
  const own=(object,key)=>typeof key==='string'&&Object.hasOwn(object,key);
  function normalizeLanguage(value,fallback='ko'){
    const language=typeof value==='string'?value.toLowerCase().replaceAll('_','-'):'';
    return /^ko(?:-|$)/.test(language)?'ko':/^zh(?:-|$)/.test(language)?'zh':/^en(?:-|$)/.test(language)?'en':fallback;
  }
  const systemLanguage=typeof document!=='undefined'&&typeof navigator!=='undefined'&&navigator.language?normalizeLanguage(navigator.language,'en'):'ko';
  let lang=systemLanguage;
  try{const stored=localStorage.getItem('bridge-language');if(stored)lang=normalizeLanguage(stored,systemLanguage);}catch{}
  // 기존 한국어 호출 키와 표시 문구도 인식해 이전 화면·캐시와의 호환성을 유지한다.
  const legacyEnglish=Object.fromEntries(Object.entries(aliases).map(([source,key])=>[source,en[key]]));
  const byText=Object.create(null),legacyByText=Object.create(null);
  for(const [name,table]of Object.entries(translations))for(const[key,value]of Object.entries(table)){
    if(typeof value==='string'&&!own(byText,value))byText[value]=key;
    if(name==='en'&&!own(legacyEnglish,key)&&!/[^\x00-\x7f]/.test(key))legacyEnglish[key]=value;
  }
  for(const[source,key]of Object.entries(aliases))for(const table of Object.values(translations)){
    const value=table[key];if(typeof value==='string'&&!own(legacyByText,value))legacyByText[value]=source;
  }
  function keyFor(source){return own(aliases,source)?aliases[source]:own(en,source)?source:own(byText,source)?byText[source]:undefined;}
  function format(key,language,values){
    const text=translations[language][key]??en[key]??key;
    return text.replace(/\{([a-zA-Z_]+)\}/g,(token,name)=>own(values,name)?String(values[name]):token);
  }
  // Only match messages emitted by the gateway. Captured paths, IDs and tool output stay literal.
  const serverFormats = [
    '已释放的 CLI 尚未重新连接：{reason}', '聊天已创建，所选模型尚未应用：{reason}',
    '系统代理跟随设置已保存，CLI 服务尚未恢复：{reason}', 'CLI 连接恢复暂受阻：{reason}；原任务和未确认操作保持不变。',
    '本次只将此会话从 {before} 改为 {after}，保留会话 ID、历史和工作目录；之后的历史会由目标接入处理。',
    'Claude 尚未信任目录：{path}。请在 Claude Code 页面选择此目录并确认信任，再初始化连接。',
    '原项目路径不是目录：{path}', '原项目目录无访问权限：{path}', '原项目目录不可用：{path}',
    '原项目目录不存在：{path}，请在远端恢复该目录后重试',
    '目标接入缺少可核验的变量来源：{variables}；不会借用旧接入或网关终端的值，未启动服务。',
    '本机 Claude CLI · {path}', '{surface}：原生服务未连接', '{surface}：尚未登录', '{surface}：账号状态暂不可用',
    '{prefix}提问', '{prefix}执行终端命令', '{prefix}文件访问权限', '{prefix}操作权限确认', '{prefix}部署确认',
    '{prefix}MCP 授权确认 · {server_name}', '{prefix}MCP 信息补充 · {server_name}',
    '暂不支持的互动请求类型: {kind}', '重置时间 {text}', '将于 {value} 重置', '剩余 {value}%',
    '可用 Prompt 点数: {prompt} · Flow 点数: {flow}', '问题 {value}', '部署目标 {value}',
    'Antigravity 请求执行 {tool_name}', '文件：{path}\n{diff}', '写入文件：{path}\n{preview}', '文件：{path}',
    "网关客户端设置无法读取。请恢复当前用户对 {path} 的读取权限，然后重启网关。",
    "请在{where}退出 Codex；应用管理只停用手机访问，不会终止原任务",
    "已绑定的 Harness 档案“{profile}”尚未连接，请在原客户端重新加载接入插件；无需重复安装桌面接入。",
    "请先结束任务或处理待发送消息：{names}",
    "第三方来源报告了全局重置。个人剩余额度请查看账号卡片。\n数据：{source}",
    "第三方来源收录了重置预告，尚未确认完成。\n数据：{source}",
    "请填写完整 {scheme} 地址，不含路径、账号或参数",
    "入口返回 HTTP {code} 重定向；请直接填写网关的 HTTPS 根地址",
    "入口返回 HTTP {code}；检查反代上游、Host 和 HTTPS 配置",
    "中继拒绝请求，请检查邀请码、授权或服务地址（HTTP {code}）。",
    "更新后的应用未就绪：{reason}",
    "更新后的网关启动失败：{reason}",
    "更新后的应用未能启动（exit {code}）：{reason}",
    "网关尚未停止，更新已取消：{reason}",
    "{host}：IP {ip} 连续输错密码 {count} 次，已加入黑名单。\n关联登录已撤销。请在电脑网关 App 的“登录设备 → 自动封禁 IP”中查看或解除。",
    "在线查询的订阅周期将在 {days} 天内截止，续订状态请以 ChatGPT 订阅页面为准。",
    "登录记录中的订阅日期将在 {days} 天内到达。该记录并非实时账单信息，请以 ChatGPT 订阅页面为准。",
  ];
  const captureTypes = {
    where: '原 WSL 终端|原客户端', days: '[0-9]+', count: '[0-9]+', scheme: 'HTTPS?', code: '-?[0-9]+',
    ip: '[a-fA-F0-9:.]+', host: '[^\\n]+?', prefix: '(?:子智能体 · )?', surface: 'Antigravity (?:2\\.0|IDE|CLI)',
    kind: '[\\w.-]+', before: '[^\\s]+', after: '[^\\s]+',
    prompt: '[\\d.]+', flow: '[\\d.]+', variables: '[A-Za-z_][A-Za-z_0-9、]*',
  };
  const escapePattern=text=>text.replace(/[.*+?^${}()|[\]\\]/g,'\\$&');
  const serverPatterns=serverFormats.map(key=>{
    const names=[];
    const parts=key.split(/\{([A-Za-z_]+)\}/);
    const pattern=parts.map((part,index)=>{
      if(index%2===0)return escapePattern(part);
      names.push(part);
      const capture=captureTypes[part]||(part==='value'&&key!=='将于 {value} 重置'?'[\\d.]+':'[\\s\\S]+?');
      return '('+capture+')';
    }).join('');
    return {key,names,regex:new RegExp('^'+pattern+'$')};
  });
  const recoveryHeads=['原 CLI 使用的本机代理已失效，当前系统代理可用。','CLI 认证或配置已变化，需要核对共享服务后恢复。'];
  const confirmationLabels=new Set(['开启网页确认','读取网页确认','发送终端输入确认','MCP 工具执行确认','等待确认',
    '执行扩展代码确认','执行浏览器脚本确认','截取浏览器画面确认','浏览器点击确认','浏览器操作确认','开启浏览器设置确认','浏览器设置确认']);
  const recoveryParts=[
    '按此 home 当前原生配置继续本会话；不修改其 auth/config。',
    '이것을 사용 home 현재 선택 및 검증됨 CLI 이 세션을 계속하려면 로그인하세요.。',
    '恢复时会在此 CODEX_HOME 的 CLI 用户配置中保存 features.respect_system_proxy=true，使使用此配置的其他客户端今后加载的会话也跟随系统代理；不修改系统代理。',
    '세션 메뉴에서 확인해주세요. CLI 네트워크를 구축하고 복구를 확인합니다. 공유 서비스가 자동으로 종료되지 않습니다。',
  ];
  function gatewayMessage(text,language,depth){
    if(depth>5||!/[\u3400-\u9fff]/.test(text))return text;
    const agentPrefix='子智能体 · ';
    if(text.startsWith(agentPrefix)&&confirmationLabels.has(text.slice(agentPrefix.length)))
      return translateTo(agentPrefix,language)+translateTo(text.slice(agentPrefix.length),language);
    const pending='；本次操作未发送。';
    if(text.endsWith(pending)){
      const leading=text.slice(0,-pending.length),translated=translateTo(leading,language,depth+1);
      if(translated!==leading)return [translated,translateTo(pending,language)].join(language==='zh'?'':' ');
    }
    const head=recoveryHeads.find(value=>text.startsWith(value));
    if(head&&text!==head){
      // A recovery preview is assembled from a fixed sequence of sentences, sometimes in two languages.
      const translated=[translateTo(head,language)];
      let rest=text.slice(head.length);
      while(rest){
        const part=recoveryParts.find(value=>rest.startsWith(value))||
          /^本次只将此会话从 \S+? 改为 \S+?，保留会话 ID、历史和工作目录；之后的历史会由目标接入处理。/.exec(rest)?.[0];
        if(!part)return text;
        translated.push(translateTo(part,language,depth+1));
        rest=rest.slice(part.length);
      }
      return translated.join(language==='zh'?'':' ');
    }
    for(const {key,names,regex} of serverPatterns){
      const match=regex.exec(text);
      if(!match)continue;
      const values=Object.fromEntries(names.map((name,index)=>{
        const value=match[index+1];
        if(name==='prefix'||name==='reason'||name==='where')return [name,translateTo(value,language,depth+1)];
        return [name,value];
      }));
      return format(key,language,values);
    }
    return text;
  }
  function dynamic(source,language,depth){
    let match=/^macOS 종료 요청이 실패했습니다\. 클라이언트 상태를 확인하세요\.（quit: native-error; code: (-?\d+)）$/.exec(source)||/^macOS 退出请求失败，请检查客户端状态（quit: native-error; code: (-?\d+)）$/.exec(source);
    if(match)return format('The macOS quit request failed. Check the client status (quit: native-error; code: {code}).',language,{code:match[1]});
    match=/^파일이 초과되었습니다. (\d+) MB 다운로드 제한$/.exec(source)||/^文件超过 (\d+) MB 下载限制$/.exec(source);
    if(match)return format('The file exceeds the {size} MiB click-to-download limit.',language,{size:match[1]});
    match=/^일부 채널에서 전송하지 못했습니다.：(.+)；다른 채널에서 수신 여부를 휴대폰에서 확인해주세요.。$/.exec(source)||/^部分通道发送失败：(.+)；请在手机确认其他通道是否收到。$/.exec(source);
    if(match)return format('Some channels failed: {channels}. Check your phone for messages from the other channels.',language,{channels:match[1]});
    match=/^(Feishu|DingTalk|飞书|钉钉)(?:는|가)? ?(?:알림을 수락하지 않았습니다\.|未接受通知)（(-?\d+)：([^）]+)）$/.exec(source);
    if(match)return format('{provider} did not accept the notification ({code}: {reason}).',language,{provider:({'飞书':'Feishu','钉钉':'DingTalk'})[match[1]]||match[1],code:match[2],reason:translateTo(match[3],language)});
    match=/^(Feishu|DingTalk|Discord|Telegram|飞书|钉钉)\s*(응답 형식이 잘못되었습니다\.|알림이 수락되지 않았습니다\. 주소와 네트워크를 확인하세요\.|알림이 수락되지 않음（HTTP (\d+)）|响应格式不正确|未接受通知，请检查地址和网络|未接受通知（HTTP (\d+)）)$/.exec(source);
    if(match){const provider=({'飞书':'Feishu','钉钉':'DingTalk'})[match[1]]||match[1],http=match[3]||match[4];return format(http?'{provider} did not accept the notification (HTTP {code}).':/^(?:응답|响应)/.test(match[2])?'Invalid response from {provider}.':'{provider} did not accept the notification. Check the endpoint and network.',language,{provider,code:http});}
    match=/^当前 Antigravity 原生环境暂未提供 \/(\S+) (指令|模式)$/.exec(source);
    if(match)return format(match[2]==='模式'?'当前 Antigravity 原生环境暂未提供 /{name} 模式':'当前 Antigravity 原生环境暂未提供 /{name} 指令',language,{name:match[1]});
    return gatewayMessage(source,language,depth);
  }
  function translateTo(value,language,depth=0){
    if(typeof value!=='string'||value==='')return value;
    language=normalizeLanguage(language,lang);
    const text=value.replace(/^Error invoking remote method '[^']+': (?:Error: )?/,'');
    const key=keyFor(text);return key===undefined?dynamic(text,language,depth):(translations[language][key]??en[key]??text);
  }
  function t(source){return translateTo(source,lang);}
  function apply(root=document){
    document.documentElement.lang=lang==='ko'?'ko-KR':lang==='zh'?'zh-CN':'en';
    root.querySelectorAll('[data-i18n]').forEach(node=>{const value=t(node.dataset.i18n);if(node.children?.length){const text=[...node.childNodes].find(n=>n.nodeType===3);if(text)text.textContent=value;}else node.textContent=value;});
    for(const attr of ['placeholder','aria-label','title'])root.querySelectorAll('[data-i18n-'+attr+']').forEach(node=>node.setAttribute(attr,t(node.getAttribute('data-i18n-'+attr))));
    document.querySelectorAll('[data-language]').forEach(node=>node.value=lang);
  }
  function setLanguage(value){
    lang=normalizeLanguage(value,systemLanguage);try{localStorage.setItem('bridge-language',lang);}catch{}
    if(typeof document!=='undefined'&&typeof CustomEvent!=='undefined')document.dispatchEvent(new CustomEvent('bridge-language',{detail:lang}));
  }
  function source(text){return own(aliases,text)||own(en,text)?text:own(legacyByText,text)?legacyByText[text]:keyFor(text);}
  return {t,translateTo,translateEnglish:text=>translateTo(text,'en'),translateKorean:text=>translateTo(text,'ko'),normalizeLanguage,
    apply,setLanguage,source,language:()=>lang,locale:()=>lang==='en'?'en-US':lang==='zh'?'zh-CN':'ko-KR',
    dictionary:{...legacyEnglish,...en},canonicalDictionary:en,packs:translations};
})();
if(typeof module!=='undefined')module.exports=BridgeI18n;
