import { i18n } from '@kit.LocalizationKit';

// 앱에서 생성한 문구만 조회한다. 이름, 채팅 본문, 첨부 파일명은 호출부에서 그대로 표시한다.
const messages: Record<string, string[]> = {
  "无法保存附件，请重试": ["첨부 파일을 저장할 수 없습니다. 다시 시도하세요.", "Could not save the attachment. Try again."],
  "无法读取本机配置或离线存储": ["기기 설정이나 오프라인 저장소를 읽을 수 없습니다.", "Could not read the device settings or offline storage."],
  "打开另一地址或重新配对": ["다른 주소 열기 또는 다시 페어링", "Open another address or pair again"],
  "这会重新加载工作台，当前页面的未发送内容可能丢失。是否继续？": ["화면을 다시 불러오면 아직 보내지 않은 내용이 사라질 수 있습니다. 계속할까요?", "Reloading the workspace may discard unsent content on this page. Continue?"],
  "取消": ["취소", "Cancel"],
  "继续": ["계속", "Continue"],
  "无法打开地址，请检查网关地址和本机存储": ["주소를 열 수 없습니다. 게이트웨이 주소와 기기 저장소를 확인하세요.", "Could not open the address. Check the gateway address and device storage."],
  "未能保存地址列表": ["주소 목록을 저장하지 못했습니다.", "Could not save the address list."],
  "扫码未完成，可手动输入地址": ["QR 코드를 읽지 못했습니다. 주소를 직접 입력할 수 있습니다.", "The scan did not finish. You can enter the address manually."],
  "登录状态需要验证，请使用原账号重新连接": ["로그인을 확인해야 합니다. 기존 계정으로 다시 연결하세요.", "Sign-in needs verification. Reconnect with the original account."],
  "身份验证未完成，请使用设备屏幕锁验证": ["본인 확인을 완료하지 못했습니다. 기기 화면 잠금으로 인증하세요.", "Verification did not finish. Use your device screen lock."],
  "清除离线缓存？": ["오프라인 캐시를 지울까요?", "Clear the offline cache?"],
  "清除“{name}”保存在此设备上的聊天、附件、草稿和待发送内容，电脑上的内容和绑定保持不变。": ["이 기기에 저장된 ‘{name}’의 채팅, 첨부 파일, 초안, 전송 대기 메시지를 지웁니다. 컴퓨터의 데이터와 연결 정보는 유지됩니다.", "Clear the chats, attachments, drafts and queued messages saved on this device for “{name}”? The computer’s data and pairing will be kept."],
  "清除": ["지우기", "Clear"],
  "请先扫码或输入原电脑地址": ["먼저 QR 코드를 스캔하거나 기존 컴퓨터의 주소를 입력하세요.", "Scan the QR code or enter the original computer’s address first."],
  "Codex Bridge · Harmony 实验版": ["Codex Bridge · HarmonyOS 실험 버전", "Codex Bridge · HarmonyOS experimental"],
  "扫码或输入电脑网关地址，登录后打开工作台。": ["QR 코드를 스캔하거나 컴퓨터의 게이트웨이 주소를 입력한 뒤 로그인하세요.", "Scan the QR code or enter your computer’s gateway address, then sign in."],
  "电脑继续执行任务，手机查看并继续对话。": ["컴퓨터에서 진행 중인 작업을 휴대폰에서 확인하고 대화를 이어가세요.", "View tasks running on your computer and continue the conversation on your phone."],
  "https://… 或 http://192.168.x.x:端口": ["https://… 또는 http://192.168.x.x:포트", "https://… or http://192.168.x.x:port"],
  "连接": ["연결", "Connect"],
  "扫码连接": ["QR 코드로 연결", "Scan to connect"],
  "保存的离线记录": ["저장된 오프라인 기록", "Saved offline history"],
  "无法读取离线缓存": ["오프라인 캐시를 읽을 수 없습니다.", "Could not read the offline cache."],
  "重命名": ["이름 변경", "Rename"],
  "移除": ["삭제", "Remove"],
  "电脑列表": ["컴퓨터 목록", "Computers"],
  "更多": ["더 보기", "More"],
  "连接中断，请检查电脑网关；页面和未发送内容仍保留。": ["연결이 끊겼습니다. 컴퓨터 게이트웨이를 확인하세요. 현재 화면과 작성 중인 내용은 보관되어 있습니다.", "Connection interrupted. Check the gateway on your computer. This page and your unsent content are still here."],
  "HTTPS 证书校验失败": ["HTTPS 인증서를 확인할 수 없습니다.", "HTTPS certificate verification failed."],
  "无法开始下载，请检查登录和附件地址": ["다운로드를 시작할 수 없습니다. 로그인 상태와 첨부 파일 주소를 확인하세요.", "Could not start the download. Check your sign-in and the attachment URL."],
  "已下载 {size}": ["{size} 다운로드됨", "Downloaded {size}"],
  "保存文件": ["파일 저장", "Save file"],
  "无法保存文件，请重试": ["파일을 저장할 수 없습니다. 다시 시도하세요.", "Could not save the file. Try again."],
  "取消下载": ["다운로드 취소", "Cancel download"],
  "关闭": ["닫기", "Close"],
  "手机设置": ["휴대폰 설정", "Phone settings"],
  "外观与显示": ["화면 설정", "Appearance"],
  "刷新页面": ["새로고침", "Refresh"],
  "关闭当前电脑前台任务提醒": ["이 컴퓨터의 앱 사용 중 작업 알림 끄기", "Turn off foreground task alerts for this computer"],
  "开启当前电脑前台任务提醒": ["이 컴퓨터의 앱 사용 중 작업 알림 켜기", "Turn on foreground task alerts for this computer"],
  "请先登录电脑，并允许系统通知": ["컴퓨터 게이트웨이에 로그인하고 시스템 알림을 허용하세요.", "Sign in to the computer gateway and allow system notifications."],
  "返回电脑列表": ["컴퓨터 목록으로 돌아가기", "Back to computers"],
  "HarmonyOS 实验版 · 0.1.0": ["HarmonyOS 실험 버전 · 0.1.0", "HarmonyOS experimental · 0.1.0"],
  "暂无保留的离线记录": ["저장된 오프라인 기록이 없습니다.", "No saved offline history."],
  "无法清除离线缓存": ["오프라인 캐시를 지울 수 없습니다.", "Could not clear the offline cache."],
  "无法重新连接电脑": ["컴퓨터에 다시 연결할 수 없습니다.", "Could not reconnect to the computer."],
  "重命名电脑": ["컴퓨터 이름 변경", "Rename computer"],
  "保存": ["저장", "Save"],
  "未能保存电脑名称": ["컴퓨터 이름을 저장하지 못했습니다.", "Could not save the computer name."],
  "无法读取离线资源，请重新编译安装包": ["오프라인 화면을 불러올 수 없습니다. 앱을 다시 빌드해 설치하세요.", "Could not load offline resources. Rebuild and install the app."],
  "返回": ["뒤로", "Back"],
  "离线": ["오프라인", "Offline"],
  "离线 · 只读": ["오프라인 · 읽기 전용", "Offline · Read only"],
  "显示设置": ["화면 설정", "Display settings"],
  "重新连接": ["다시 연결", "Reconnect"],
  "下载失败，请重新下载": ["다운로드하지 못했습니다. 다시 다운로드하세요.", "Download failed. Download the file again."],
  "任务提醒": ["작업 알림", "Task alert"],
  "电脑任务有新进展": ["컴퓨터에서 진행 중인 작업에 새 소식이 있습니다.", "There is an update to a task on your computer."],
  "查看离线聊天": ["오프라인 채팅 열기", "View offline chats"],
};

export class NativeLocale {
  static language(saved: string): string {
    const code = (saved || i18n.System.getSystemLanguage()).toLowerCase().split(/[-_]/)[0];
    return code === 'ko' || code === 'zh' ? code : 'en';
  }

  static text(key: string, language: string): string {
    const row = messages[key];
    return row && language !== 'zh' ? row[language === 'ko' ? 0 : 1] : key;
  }
}
