"""Verify a branch point against the original paginated desktop session."""
import os
import time

from .identity import same_cwd
from .model import normalize_state
from .timeline import Timeline


CHANGED = '消息位置已变化，请刷新后重试'


def _pages(request, method, params, direction='desc'):
    cursor, seen = None, set()
    while True:
        page = request(method, {**params, 'cursor': cursor, 'sortDirection': direction})
        rows = page.get('data')
        if not isinstance(rows, list) or len(rows) > params['limit']:
            raise ValueError(CHANGED)
        yield rows
        cursor = page.get('nextCursor')
        if cursor is None:
            return
        if not isinstance(cursor, str) or not cursor or cursor in seen:
            raise ValueError(CHANGED)
        seen.add(cursor)


def verified_message(read, thread_id, cwd, provider, turn_id, key, version, label, *, editing):
    deadline = time.monotonic() + 20

    def request(method, params):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError('원본 대화 확인 시간이 초과되었습니다. 다시 시도해 주세요.')
        return read(method, params, timeout=remaining)

    thread = request('thread/read', {'threadId': thread_id, 'includeTurns': False})['thread']
    if (thread.get('id') != thread_id or thread.get('modelProvider') != provider or not provider or
            not same_cwd(cwd, thread.get('cwd'), os.name == 'nt') or
            (thread.get('status') or {}).get('type') not in ('idle', 'active')):
        raise ValueError(CHANGED)
    # 과거 대화 전체나 도구 출력을 가져오지 않고, 선택한 턴의 완료 여부를 먼저 확인한다.
    headers = {'threadId': thread_id, 'limit': 100, 'itemsView': 'notLoaded'}
    turn = next((row for rows in _pages(request, 'thread/turns/list', headers)
                 for row in rows if row['id'] == turn_id), None)
    allowed = ('completed', 'interrupted', 'failed') if editing else ('completed',)
    if turn is None or turn.get('status') not in allowed:
        raise ValueError(CHANGED)
    params = {'threadId': thread_id, 'turnId': turn_id, 'limit': 20}
    for rows in _pages(request, 'thread/items/list', params, 'asc' if editing else 'desc'):
        messages = []
        for row in rows:
            item = row['item']
            if row.get('turnId') != turn_id or not isinstance(item, dict):
                raise ValueError(CHANGED)
            if editing:
                # 첫 입력이 달라졌다면 그 뒤에 같은 본문이 있어도 편집하지 않는다.
                if item.get('type') in ('userMessage', 'steeringUserMessage'):
                    if not item.get('id') or item['type'] != 'userMessage':
                        raise ValueError(CHANGED)
                    messages.append(item)
                    break
            elif item.get('type') in ('agentMessage', 'assistantMessage') and item.get('id'):
                messages.append(item)
        if not messages:
            continue
        # 저장된 모델 표시는 행 버전의 일부다. 실제 ID·본문·단계는 원본에서만 가져온다.
        # 색인 기록에는 표시용 모델 정보만 있다. 이미 화면에서 벗어난 경우 두 기록 형식을 확인한다.
        labels = [label] if label is not None else [{}, {'model': turn.get('model'), 'effort': turn.get('reasoningEffort')}]
        for params_label in labels:
            native = {'turnId': turn_id, 'status': turn['status'], 'items': messages[::-1], 'params': params_label}
            view = normalize_state({'id': thread_id, 'turns': [native]}, process_bodies=False)
            timeline = Timeline()
            timeline.update({**view, 'sequence': 1}, conversation=True)
            position = timeline.positions.get(key)
            if position is None:
                break
            message = timeline.rows[position]
            if not message['editable' if editing else 'forkable']:
                raise ValueError(CHANGED)
            if message['version'] == version:
                return message
        if position is not None:
            raise ValueError(CHANGED)
        if editing:
            raise ValueError(CHANGED)
    raise ValueError(CHANGED)
