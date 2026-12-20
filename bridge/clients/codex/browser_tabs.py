"""같은 채팅의 Codex 인앱 브라우저만 조회한다. 클라이언트의 코드나 URL은 받지 않는다."""
import base64
import hashlib
import json
import re
import secrets
import threading
import time
from contextlib import closing
from uuid import UUID

from .app_server import AppServerError, response_result
from .ipc import DesktopIPC, IPCError
from .ipc_json import StoredString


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
        # 공식 CUA는 작업 밖에서 요청된 직접 조회를 거부한다. 거부 사유를
        # 구분하되 실행 권한을 합성하거나 원본 도구 출력을 보내지 않는다.
        if (isinstance(result, dict) and result.get('isError') is True and
                isinstance(result.get('content'), list) and result['content'] and
                isinstance(result['content'][0], dict) and
                result['content'][0].get('text') == 'Cannot verify browser access without the current turn'):
            return {'requiresTurn': True}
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


def _captured_tabs(state, thread_id, wanted):
    """공식 도구 완료 이벤트에서 확인한 목록과 그 탭의 마지막 화면만 사용한다."""
    from bridge.features.sessions.model import ordered_turns
    unavailable = IPCError('Codex browser unavailable.')
    if not isinstance(state, dict) or state.get('id') != thread_id or state.get('hostId', 'local') != 'local':
        raise unavailable
    # 짧은 탭 번호는 다음 작업이나 브라우저에서 재사용된다. 같은 작업 안에서도
    # 중간에 닫힌 탭의 이미지를 다시 열린 탭에 붙이지 않는다.
    rows = None
    turns = ordered_turns(state)
    if not isinstance(turns, list):
        raise unavailable
    for turn in reversed(turns):
        if (not isinstance(turn, dict) or not isinstance(turn.get('turnId'), str) or not turn['turnId']
                or not isinstance(turn.get('items'), list)):
            raise unavailable
        for item in reversed(turn['items']):
            if (not isinstance(item, dict) or item.get('type') != 'mcpToolCall' or
                    item.get('server') != 'cua_repl' or item.get('tool') != 'js' or
                    item.get('status') != 'completed' or item.get('error')):
                continue
            result = item.get('result')
            if not isinstance(result, dict) or result.get('isError'):
                continue
            meta = result.get('_meta')
            surface = meta.get('codex/toolSurface') if isinstance(meta, dict) else None
            if (not isinstance(surface, dict) or surface.get('kind') != 'browserUse' or
                    surface.get('backend') != 'iab' or 'openTabIds' not in surface):
                continue
            ids, browser = surface['openTabIds'], surface.get('browserId')
            if (not valid_tab(browser) or not isinstance(ids, list) or len(ids) > 256 or
                    not all(isinstance(tab, str) and re.fullmatch(r'[0-9]{1,16}', tab) for tab in ids)
                    or len(set(ids)) != len(ids)):
                raise unavailable
            if rows is None:
                owner = browser
                scope = json.dumps([thread_id, turn['turnId'], browser]).encode()
                prefix = 'capture:' + hashlib.sha256(scope).hexdigest()[:32] + ':'
                rows = {tab: {'id': prefix + tab, 'number': tab} for tab in ids}
                pending = set(ids)
                images = {}
            if browser != owner:
                break
            pending.intersection_update(ids)
            if not pending:
                break
            shot = surface.get('screenshot')
            if not isinstance(shot, dict) or not isinstance(shot.get('tabId'), str) or shot['tabId'] not in pending:
                continue
            tab = shot['tabId']
            pending.remove(tab)
            url = shot.get('url')
            if (not isinstance(url, str) or not url.startswith(('data:image/jpeg;base64,', 'data:image/png;base64,'))
                    or not isinstance(item.get('id'), str) or not item['id']):
                continue
            row = rows[tab]
            when = item.get('completedAtMs')
            if type(when) is int and 0 < when < 8640000000000000:
                row['capturedAt'] = when
            row['captureId'] = hashlib.sha256(item['id'].encode()).hexdigest()
            images[row['id']] = url
        if rows is not None:
            break
    if rows is None:
        return {'tabs': [], 'captureOnly': True, 'noInventory': True}
    payload = {'tabs': list(rows.values()), 'captureOnly': True}
    if wanted not in images:
        return payload
    # 대형 IPC 문자열의 일반 표현은 잘린 미리보기다. 선택한 탭만 원본을 읽는다.
    url = images[wanted]
    if isinstance(url, StoredString):
        url = url.read(16 * 1024 * 1024 + 32)
    if not url:
        raise unavailable
    header, _, data = url.partition(',')
    if header not in ('data:image/jpeg;base64', 'data:image/png;base64') or len(data) > 16 * 1024 * 1024:
        raise unavailable
    mime = header[5:-7]
    try:
        raw = base64.b64decode(data, validate=True)
    except ValueError as exc:
        raise unavailable from exc
    if not raw.startswith(b'\x89PNG\r\n\x1a\n' if mime == 'image/png' else b'\xff\xd8\xff'):
        raise unavailable
    return {**payload, 'tabId': wanted, 'mime': mime, 'data': data}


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
        from bridge.features.sessions.model import ordered_turns
        op = validate(thread_id, body)
        live = bridge.session(thread_id, attach=False, background=True)
        with live.condition:
            owner = live.owner
            if live.origin != 'desktop' or bridge.host != 'local':
                raise PermissionError('Select a local Codex desktop chat.')
            if not live.connected or live.runtime != 'desktop' or not bridge.ipc.is_shared_owner(owner):
                raise IPCError('Codex browser unavailable.')
            state = getattr(live, 'state', None) or {}
            turns = ordered_turns(state)
            active_turn = None
            if (state.get('id') == thread_id and state.get('hostId', 'local') == 'local' and
                    (state.get('threadRuntimeStatus') or {}).get('type') == 'active' and
                    isinstance(turns, list) and turns and isinstance(turns[-1], dict) and
                    turns[-1].get('status') == 'inProgress'):
                active_turn = turns[-1].get('turnId')
            # 같은 작업의 거절은 기억한다. 다음 실제 작업의 목록만 새로 확인한다.
            capture_only = getattr(live, 'browser_capture_owner', None) == owner
            if op == 'list' and isinstance(active_turn, str) and active_turn and (
                    active_turn != getattr(live, 'browser_capture_turn', None)):
                capture_only = False
        with self.lock:
            if thread_id in self.pending:
                raise IPCError('Codex browser busy.')
            self.pending.add(thread_id)
        try:
            with closing(DesktopIPC('', codex_home=bridge.codex_home)) as channel:
                channel.connect(shared_only=True, deadline=time.monotonic()+4)
                if not channel.is_shared_owner(owner):
                    raise IPCError('Codex browser unavailable.')
                # 새 탭 요청은 이전 조회와 관계없이 한 번만 보낸다.
                probe = op == 'open' or not capture_only
                if probe:
                    response = channel.request('native-browser', {'threadId': thread_id, 'body': body},
                                               target=owner, timeout=25)
                    if response.get('handledByClientId') != owner:
                        raise IPCError('Codex browser unavailable.')
                    result = response['result']
                    if not isinstance(result, dict):
                        raise IPCError('Codex browser unavailable.')
                    capture_only = result.get('requiresTurn') is True
                with live.condition:
                    if (live.owner != owner or not live.connected or live.runtime != 'desktop' or
                            not bridge.ipc.is_shared_owner(owner)):
                        raise IPCError('Codex browser unavailable.')
                    if probe:
                        live.browser_capture_owner = owner if capture_only else None
                        live.browser_capture_turn = active_turn if capture_only else None
                    if not capture_only:
                        return result
                    if op == 'open':
                        return {'requiresTurn': True}
                    state = live.state
                captured = _captured_tabs(state, thread_id, body.get('tabId'))
                with live.condition:
                    if (live.owner != owner or not live.connected or live.runtime != 'desktop' or
                            not bridge.ipc.is_shared_owner(owner)):
                        raise IPCError('Codex browser unavailable.')
                    if live.state is not state and 'data' in captured:
                        latest = _captured_tabs(live.state, thread_id, None)
                        if latest['tabs'] != captured['tabs']:
                            return latest
                return captured
        except (IPCError, OSError, KeyError, ValueError) as exc:
            # 열기 요청의 응답이 유실되어도 두 번째 쓰기로 대체하지 않는다.
            raise IPCError('Check the Codex browser tabs.' if op == 'open' else 'Codex browser unavailable.') from exc
        finally:
            with self.lock:
                self.pending.discard(thread_id)
