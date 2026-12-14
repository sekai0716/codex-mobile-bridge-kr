"""같은 채팅의 Codex 인앱 브라우저만 조회한다. 클라이언트의 코드나 URL은 받지 않는다."""
import base64
import json
import re
import secrets
import threading
import time
from contextlib import closing
from uuid import UUID

from .app_server import AppServerError, response_result
from .ipc import DesktopIPC, IPCError


def validate(thread_id, body):
    """HTTP와 데스크톱 양쪽에서 고정된 세 가지 요청만 허용한다."""
    if not isinstance(thread_id, str) or str(UUID(thread_id)) != thread_id or not isinstance(body, dict):
        raise ValueError('Invalid browser request.')
    op = body.get('op')
    if op in ('list', 'open') and set(body) == {'op'}:
        return op
    if op == 'frame' and set(body) == {'op', 'tabId'} and valid_tab(body['tabId']):
        return op
    raise ValueError('Invalid browser request.')


def valid_tab(value):
    return isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_.:-]{1,256}', value) is not None


# 현재 REPL에 연결된 브라우저의 채팅 ID도 대조한다. 런타임의 짧은 탭 번호는
# 바뀔 수 있어 사용자에게 전달하거나 다음 조회에서 재사용하지 않는다.
_BROWSER = """{
  const thread = %s, wanted = %s, tag = %s, create = %s;
  let browserId;
  const scope = async () => {
    const browsers = await cua.listBrowsers({emit:false});
    const iab = browsers.filter(b => b.type === 'iab');
    if (iab.length !== 1 || iab[0].metadata?.codexSessionId !== thread) throw Error('Browser scope changed');
    // 창 이동·재연결 전후에 짧은 번호가 재사용되어도 이전 화면을 전달하지 않는다.
    browserId ??= iab[0].id;
    if (!browserId || browserId !== iab[0].id) throw Error('Browser connection changed');
    const tabs = await cua.listTabs({browser:'iab',emit:false});
    if (tabs.some(t => t.browserId !== browserId || !t.id || !t.providerTabId) ||
        new Set(tabs.map(t => t.id)).size !== tabs.length ||
        new Set(tabs.map(t => t.providerTabId)).size !== tabs.length) throw Error('Unknown browser tab');
    return tabs;
  };
  let tabs = await scope(), opened = null;
  if (create) {
    const view = await cua.createBrowserTab('iab',undefined,{visible:true});
    const previous = tabs;
    tabs = await scope();
    opened = tabs.find(t => t.id === view.id)?.providerTabId;
    if (!opened || previous.some(t => t.providerTabId === opened)) throw Error('Unconfirmed browser tab');
    // 사용자가 직접 추가한 새 탭만 작업 종료 후에도 남긴다.
    await view.markDeliverable?.();
  }
  if (wanted !== null) {
    const tab = tabs.find(t => t.providerTabId === wanted);
    if (!tab) throw Error('Browser tab closed');
    const view = await cua.getTab(tab.id, {browser:'iab'});
    if (view.id !== tab.id) throw Error('Browser tab changed');
    const bytes = await view.getScreenshot({emit:false});
    if (!(await scope()).some(t => t.id === view.id && t.providerTabId === wanted)) throw Error('Browser tab changed');
    await nodeRepl.emitImage(bytes);
  }
  nodeRepl.write(tag + JSON.stringify({opened,tabs:tabs.map(t => ({id:t.providerTabId,title:(t.title || '').slice(0,256)}))}));
}"""


def browser_call(send, thread_id, body, timeout):
    """공유 어댑터 내부에서만 고정 호출을 만든다. 도구의 원문과 접근성 트리는 전송하지 않는다."""
    op = validate(thread_id, body)
    tag = secrets.token_hex(16) + ':'
    code = _BROWSER % tuple(json.dumps(x) for x in (thread_id, body.get('tabId'), tag, op == 'open'))
    # 첫 실행은 도구가 준비되는 시간까지 필요하다. 바깥 요청의 기한 전에 끝낸다.
    params = dict(threadId=thread_id, server='cua_repl', tool='js',
                  arguments={'code': code, 'timeout_ms': 18000,
                             'title': 'Codex browser tabs'})
    method = 'mcpServer/tool/call'
    try:
        result = response_result(method, params, send(method, params, timeout))
        if not isinstance(result, dict) or result.get('isError') or not isinstance(result.get('content'), list):
            raise ValueError()
        parts = result['content']
        matches = [line[len(tag):] for part in parts if isinstance(part, dict) and
                   part.get('type') == 'text' and isinstance(part.get('text'), str)
                   for line in part['text'].split('\n') if line.startswith(tag)]
        if len(matches) != 1:
            raise ValueError()
        info = json.loads(matches[0])
        tabs = info.get('tabs') if isinstance(info, dict) else None
        if not isinstance(tabs, list) or not all(isinstance(tab, dict) and valid_tab(tab.get('id')) and
                                                 isinstance(tab.get('title'), str) for tab in tabs):
            raise ValueError()
        ids = {tab['id'] for tab in tabs}
        if len(ids) != len(tabs):
            raise ValueError()
        payload = {'tabs': [{'id': t['id'], 'title': t['title'][:256]} for t in tabs]}
        if op == 'open':
            if info.get('opened') not in ids:
                raise ValueError()
            payload['opened'] = info['opened']
        if op == 'frame':
            images = [p for p in parts if isinstance(p, dict) and p.get('type') == 'image']
            if body['tabId'] not in ids or len(images) != 1:
                raise ValueError()
            mime, data = images[0].get('mimeType'), images[0].get('data')
            if mime not in ('image/jpeg', 'image/png') or not isinstance(data, str) or not 0 < len(data) <= 16*1024*1024:
                raise ValueError()
            raw = base64.b64decode(data, validate=True)
            if not raw.startswith(b'\x89PNG\r\n\x1a\n' if mime == 'image/png' else b'\xff\xd8\xff'):
                raise ValueError()
            payload.update(tabId=body['tabId'], mime=mime, data=data)
        return payload
    except (AppServerError, ValueError, TypeError) as exc:
        raise AppServerError('Codex browser unavailable.') from exc


class BrowserTabs:
    """화면 조회가 채팅의 전송·승인 응답을 가로막지 않도록 별도 연결을 사용한다."""
    def __init__(self):
        self.lock = threading.Lock()
        self.pending = set()

    @staticmethod
    def available(bridge):
        # 최초 인증 때 채팅의 IPC 연결은 아직 열리지 않았을 수 있다. 실제 소유자는 매 요청마다 확인한다.
        from .desktop_runtime import settings
        if getattr(getattr(bridge, 'ipc', None), 'hosted', False):
            return True
        home = getattr(bridge, 'codex_home', None)
        try:
            return bool(home and (settings(home) or {}).get('transport') == 'desktop-stdio')
        except (OSError, TypeError, ValueError):
            return False

    def request(self, bridge, thread_id, body):
        op = validate(thread_id, body)
        live = bridge.session(thread_id, attach=False, background=True)
        with live.condition:
            owner = live.owner
            if live.origin != 'desktop' or bridge.host != 'local':
                raise PermissionError('Select a local Codex desktop chat.')
            if not live.connected or live.runtime != 'desktop' or not bridge.ipc.is_shared_owner(owner):
                raise IPCError('Codex browser unavailable.')
        with self.lock:
            if thread_id in self.pending:
                raise IPCError('Codex browser busy.')
            self.pending.add(thread_id)
        try:
            with closing(DesktopIPC('', codex_home=bridge.codex_home)) as channel:
                channel.connect(shared_only=True, deadline=time.monotonic()+4)
                if not channel.is_shared_owner(owner):
                    raise IPCError('Codex browser unavailable.')
                response = channel.request('native-browser', {'threadId': thread_id, 'body': body},
                                           target=owner, timeout=25)
                with live.condition:
                    if (response.get('handledByClientId') != owner or live.owner != owner or
                            not live.connected or not bridge.ipc.is_shared_owner(owner)):
                        raise IPCError('Codex browser unavailable.')
                return response['result']
        except (IPCError, OSError, KeyError, ValueError) as exc:
            # 열기 요청의 응답이 유실되어도 두 번째 쓰기로 대체하지 않는다.
            raise IPCError('Check the Codex browser tabs.' if op == 'open' else 'Codex browser unavailable.') from exc
        finally:
            with self.lock:
                self.pending.discard(thread_id)
