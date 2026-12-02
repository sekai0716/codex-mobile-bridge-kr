"""Messages sent to notification providers, which cannot run the web language pack."""
import json
from pathlib import Path


def gateway_language(data_dir, fallback='zh'):
    try:
        value = json.loads((Path(data_dir) / 'ui-language.json').read_text(encoding='utf-8'))
        language = value.get('language') if isinstance(value, dict) else None
        return language if language in ('ko', 'en', 'zh') else fallback
    except (OSError, ValueError):
        return fallback


def notice(source, language, /, **values):
    translations = MESSAGES[source]
    template = translations[0] if language == 'ko' else translations[1] if language == 'en' else source
    return template.format_map(values)


MESSAGES = {
    'Codex 额度不足': (
        'Codex 사용 한도가 얼마 남지 않았습니다',
        'Codex quota is running low'),
    '某个额度窗口剩余不超过 10%，请打开账号与额度查看。': (
        '남은 사용량이 10% 이하인 기간이 있습니다. 계정 및 사용 한도에서 확인하세요.',
        'At least one quota window has 10% or less remaining. Check Accounts and usage limits.'),
    'Codex 额度已恢复': (
        'Codex 사용 한도가 회복되었습니다',
        'Codex quota restored'),
    '额度窗口已更新，查询已确认可用额度增加。': (
        '사용 한도 기간이 갱신되어 사용 가능한 양이 늘었습니다.',
        'The quota window was updated and the available quota has increased.'),
    'Codex 重置卡即将到期': (
        'Codex 한도 초기화 카드가 곧 만료됩니다',
        'A Codex quota reset card expires soon'),
    '有一张重置卡将在 24 小时内到期，请查看后决定是否使用。': (
        '24시간 안에 만료될 한도 초기화 카드가 있습니다. 확인 후 사용할지 결정하세요.',
        'A quota reset card expires within 24 hours. Review it before deciding whether to use it.'),
    '订阅周期提醒': (
        '구독 기간 알림',
        'Subscription period reminder'),
    '订阅登录记录提醒': (
        '로그인 기록 기준 구독 알림',
        'Subscription reminder from sign-in records'),
    '在线查询的订阅周期将在 {days} 天内截止，续订状态请以 ChatGPT 订阅页面为准。': (
        '조회한 구독 기간이 {days}일 이내에 끝납니다. 갱신 여부는 ChatGPT 구독 페이지에서 확인하세요.',
        'The online subscription period ends within {days} days. Check the ChatGPT subscription page for renewal status.'),
    '登录记录中的订阅日期将在 {days} 天内到达。该记录并非实时账单信息，请以 ChatGPT 订阅页面为准。': (
        '로그인 기록의 구독일이 {days}일 이내로 다가왔습니다. 실제 결제 정보는 ChatGPT 구독 페이지에서 확인하세요.',
        'The subscription date in the sign-in record is within {days} days. For current billing information, check the ChatGPT subscription page.'),
    'Codex 重置动态': (
        'Codex 사용 한도 초기화 소식',
        'Codex quota reset update'),
    'Codex 重置预告动态': (
        'Codex 사용 한도 초기화 예고',
        'Upcoming Codex quota reset'),
    'Codex Desktop 有新版本': (
        '새 Codex 데스크톱 버전이 있습니다',
        'A new Codex desktop version is available'),
    '官方更新渠道发布了新版本，请在客户端管理的 Codex 版本与更新中查看。': (
        '공식 채널에 새 버전이 출시됐습니다. 앱 관리의 Codex 버전 및 업데이트에서 확인하세요.',
        'A new version was released on the official channel. See Codex versions and updates in App management.'),
    '入口通知测试': (
        '접속 주소 알림 테스트',
        'Connection address notification test'),
    '网关已启动': (
        '게이트웨이가 시작되었습니다',
        'Gateway started'),
    '访问入口已更新': (
        '접속 주소가 변경되었습니다',
        'Connection address updated'),
    '运行遇到问题，需要你处理': (
        '실행 중 문제가 발생했습니다. 확인해 주세요.',
        'A run encountered a problem that needs your attention.'),
    '本轮已结束': (
        '이번 턴이 끝났습니다.',
        'This turn has finished.'),
    '有任务等待你确认': (
        '확인을 기다리는 작업이 있습니다.',
        'A task is waiting for your confirmation.'),
    'Codex Mobile Bridge · IP 已自动封禁': (
        'Codex Mobile Bridge · IP 자동 차단',
        'Codex Mobile Bridge · IP address blocked automatically'),
    '第三方来源报告了全局重置。个人剩余额度请查看账号卡片。\n数据：{source}': (
        '외부 출처에서 전체 사용 한도가 초기화됐다고 보고했습니다. 개인 잔여 한도는 계정 카드에서 확인하세요.\n출처: {source}',
        'An external source reported a global quota reset. Check your account card for your remaining quota.\nSource: {source}'),
    '第三方来源收录了重置预告，尚未确认完成。\n数据：{source}': (
        '외부 출처에 한도 초기화 예고가 등록됐습니다. 완료 여부는 아직 확인되지 않았습니다.\n출처: {source}',
        'An external source reported a planned quota reset. Completion is unconfirmed.\nSource: {source}'),
    '{host}：IP {ip} 连续输错密码 {count} 次，已加入黑名单。\n关联登录已撤销。请在电脑网关 App 的“登录设备 → 自动封禁 IP”中查看或解除。': (
        '{host}에서 비밀번호가 연속 {count}회 일치하지 않아 {ip} 주소를 차단하고 관련 로그인을 해제했습니다. PC 게이트웨이의 로그인 기기 → 자동 차단된 IP에서 확인하거나 차단을 해제할 수 있습니다.',
        '{host} blocked IP {ip} after {count} consecutive incorrect passwords and revoked the associated sign-ins. Review or unblock it under Signed-in devices → Automatically blocked IPs in the computer gateway app.'),
    '{name}已启动。': (
        '{name} 게이트웨이가 시작되었습니다.',
        '{name} has started.'),
    '{name}的当前访问入口如下。': (
        '{name}의 현재 접속 주소입니다.',
        'Current addresses for {name}.'),
    '访问地址：': (
        '접속 주소',
        'Connection addresses'),
    '局域网地址需在同一网络访问；固定域名需要先完成部署。\n请使用原网关登录方式访问。': (
        'LAN 주소는 같은 네트워크에서 접속할 수 있습니다. 고정 도메인은 먼저 설정을 마치세요. 기존 게이트웨이 로그인 방식으로 접속하세요.',
        'LAN addresses require the same network. Set up the fixed domain before using it. Sign in using the existing gateway login method.'),
    '{client} 需要你处理': (
        '{client} 작업 확인 필요',
        '{client} needs your attention'),
    '{client} 运行完成': (
        '{client} 실행 완료',
        '{client} run complete'),
    '{client} 需要你确认': (
        '{client} 승인 요청',
        '{client} needs your approval'),
    '运行遇到问题，请打开聊天检查后继续，或调整模型。': (
        '실행 중 문제가 발생했습니다. 채팅을 열어 확인한 뒤 작업을 이어가거나 모델을 변경하세요.',
        'The run encountered a problem. Open the chat to review it, then continue or change the model.'),
    '有 {count} 项运行已完成，请打开聊天查看。': (
        '완료된 작업이 {count}건 있습니다. 채팅에서 확인하세요.',
        'Completed runs: {count}. Open the chat for details.'),
    '有 {count} 个请求等待处理，请打开聊天查看。': (
        '처리를 기다리는 요청이 {count}개 있습니다. 채팅에서 확인하세요.',
        'Pending requests: {count}. Open the chat to review them.'),
}
