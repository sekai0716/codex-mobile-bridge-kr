"""Admission and receipt projection for reconnecting mobile outboxes."""
import hashlib
import json
import re
import uuid

from bridge.features.sessions.store import items_array, request_id


class DeliveryBlocked(ValueError):
    def __init__(self, message, *, wait=False):
        super().__init__(message)
        self.code = 'offline_delivery_wait' if wait else 'offline_delivery_rejected'


def request(query, gateway, sid, body=None):
    def field(name):
        values = query.get(name, [])
        if len(values) != 1:
            raise DeliveryBlocked('离线投递标识无效')
        return values[0]

    identifier, account = field('id'), field('account')
    try:
        if str(uuid.UUID(identifier)) != identifier:
            raise ValueError()
    except ValueError as exc:
        raise DeliveryBlocked('离线投递标识无效') from exc
    if not re.fullmatch(r'[0-9a-f]{64}', account) or not gateway or field('gatewayId') != gateway:
        raise DeliveryBlocked('离线投递的网关或账号已变化')
    if not isinstance(sid, str) or not sid or len(sid) > 512:
        raise DeliveryBlocked('离线会话标识无效')
    if body is not None:
        if (body.get('sessionId') != sid or body.get('id') != identifier or
                body.get('mode', 'send') != 'send' or body.get('workMode') not in (None, 'default', 'plan') or
                set(body) - {'id','sessionId','text','mode','workMode','skills','attachments','references','uiLocale','plugins'}):
            raise DeliveryBlocked('离线发件箱只支持普通发送')
        if any(key in body and not isinstance(body[key], list) for key in ('skills','attachments','references','plugins')):
            raise DeliveryBlocked('离线投递的附件或 Skill 格式无效')
        text = body.get('text')
        if not isinstance(text, str) or len(text) > 100000 or not (text.strip() or body.get('attachments') or body.get('references')):
            raise DeliveryBlocked('请输入 1–100000 字的消息')
    return identifier, account


def fingerprint(body):
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def require_intent(existing, supplied):
    if supplied is not None and existing != supplied:
        # The original request may already have been sent. This is not proof
        # that the caller may safely edit and replay it under another ID.
        raise ValueError('同一消息标识不能用于不同内容')


def delivery_turn_id(turn):
    return turn.get('turnId') or turn.get('id')


def waiting_for_turn(entry, turns, account, *, submission_id=None):
    if entry.get('deliveryAccount') not in (None, account):
        return False
    if entry.get('status') in ('unknown', 'queued', 'uncertain'):
        return True
    if entry.get('status') != 'accepted' or 'deliveryBeforeTurn' not in entry:
        return False
    if not turns:
        return True
    latest = turns[-1]
    terminal = ('completed', 'failed', 'interrupted', 'cancelled')
    if latest.get('status') not in terminal or not delivery_turn_id(latest):
        return True
    if before := entry['deliveryBeforeTurn']:
        if delivery_turn_id(latest) == before:
            return True
        if any(delivery_turn_id(turn) == before for turn in turns[:-1]):
            return False
    # 이전 버전에서 누락된 턴 ID는 다른 턴이 끝났다는 사실만으로 복구할 수 없다.
    for turn in reversed(turns):
        if turn.get('status') not in terminal:
            continue
        if entry.get('turnId') and delivery_turn_id(turn) == entry['turnId']:
            return False
        if submission_id and (turn.get('params') or {}).get('clientUserMessageId') == submission_id:
            return False
        if submission_id and any(request_id(item) == submission_id for item in items_array(turn.get('items'))
                                 if item.get('type') in ('UserMessage', 'userMessage')):
            return False
    return True


def outbox_waiting(entries, turns, account):
    latest = None
    for identifier, entry in entries:
        if entry.get('queueAccount', entry.get('deliveryAccount', account)) != account:
            continue
        if entry.get('status') == 'queued' and entry.get('queueInputError'):
            continue
        if entry.get('status') in ('unknown', 'queued', 'uncertain'):
            return True
        if entry.get('status') == 'accepted' and 'deliveryBeforeTurn' in entry:
            latest = (identifier, entry)
    # 발송 원장은 등록 순서로 저장된다. 이미 지나간 오프라인 발송에 대해
    # 잘린 기록에서 완료 근거를 다시 찾게 하면 이후 발송이 막힐 수 있다.
    return bool(latest and waiting_for_turn(latest[1], turns, account, submission_id=latest[0]))


def proof(current, expected, *, ready=False, status='notFound'):
    return {'deliveryVersion': 1, 'account': current if current == expected else '',
            'ready': current == expected and ready and status == 'notFound',
            'status': status if current == expected else 'notFound'}


def admit(current, expected, ready, archived=False):
    if not current:
        raise DeliveryBlocked('暂时无法核验会话账号', wait=True)
    if current != expected or archived:
        raise DeliveryBlocked('离线会话的账号已变化或会话已归档')
    if not ready:
        raise DeliveryBlocked('请等待原会话空闲并可发送', wait=True)
