"""Bounded phone projections. Original desktop state stays authoritative.

Cursors belong to one in-memory timeline epoch. Replacement/reordered desktop
history invalidates them explicitly; appending or editing text does not.
"""
import hashlib
import json
import uuid
from collections import OrderedDict

from bridge.clients.codex.ipc_json import StoredString, store_text
from bridge.features.sessions.store import SavedBody

PAGE_BYTES = 192 * 1024
TEXT_PREVIEW = 8000
DETAIL_CHARS = 16000


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


def item_key(turn_id, item_id, kind, ordinal=0):
    return hashlib.sha256(encoded((turn_id, item_id, kind))).hexdigest()[:24] + '-' + str(ordinal)


def _text_size(value):
    return value.chars if isinstance(value, StoredString) else len(value)


def _text_slice(parts, start, end):
    result = []
    for part in parts:
        size = _text_size(part)
        if start < size and end > 0:
            result.append(part.slice(max(0, start), min(size, end)) if isinstance(part, StoredString)
                          else part[max(0, start):end])
        start -= size
        end -= size
        if end <= 0:
            break
    return ''.join(result)


def _content_identity(value):
    if isinstance(value, (StoredString, SavedBody)):
        return {'ipcTextSha256': value.digest, 'chars': value.chars}
    if isinstance(value, str) and len(value) > 4096:
        return {'ipcTextSha256': hashlib.sha256(value.encode(errors='surrogatepass')).hexdigest(), 'chars': len(value)}
    if isinstance(value, dict):
        return {key: _content_identity(part) for key, part in value.items()}
    if isinstance(value, (list, tuple)):
        return [_content_identity(part) for part in value]
    return value


def _command_annotations(message):
    parts, labels = [], []
    line = (message.get('text') or '').count('\n') + 2
    for label, value in message.get('commandInfo') or ():
        if len(labels) < 128:
            labels.append(line)
        parts.append(label + '\n' + value)
        line += 3 + value.count('\n')
    return '\n\n'.join(parts), labels


def _message_text(message):
    parts = [message.get('text') or '']
    annotations, _ = _command_annotations(message)
    if annotations:
        parts.extend(('\n\n', annotations))
    if output := message.get('output'):
        parts.extend(('\n\n', output))
    if reviews := message.get('approvalReviews'):
        parts.extend(('\n\n', json.dumps({'automaticApprovalReviews': reviews}, ensure_ascii=False, indent=2)))
    if len(parts) == 1:
        return parts[0]
    return tuple(parts) if any(isinstance(part, StoredString) for part in parts) else ''.join(parts)


def _process_preview(row, text, sources):
    """The process directory is independent of whether the user opened its body."""
    plain = row['role'] in ('assistant', 'reasoning', 'user') or row.get('kind') in ('step', 'reasoning', 'todo/write', 'plan')
    cap = 1200 if plain else 180
    if sources and row.get('kind') == 'reasoning':
        from .model import reasoning_parts
        # One extra character distinguishes complete summaries from stored previews.
        parts = reasoning_parts(sources[0])
        joined = (piece for i, s in enumerate(parts) for piece in (('\n', s) if i else (s,)))
        text = _text_slice(joined, 0, cap + 1)
    elif sources and row.get('kind') == 'commandExecution':
        text = sources[0].get('command') or ''
    if isinstance(text, StoredString):
        text = _text_slice((text,), 0, cap + 1)
    preview = text[:cap].encode()[:cap].decode(errors='ignore') if isinstance(text, str) else ''
    complete_summary = sources and row.get('kind') == 'reasoning' and text == preview and bool(text)
    return preview, bool(preview != text or sources and not complete_summary)


def _error_key(turn_id):
    return hashlib.sha256(encoded([turn_id, 'error'])).hexdigest()[:24] + '-error'


class _RangeDirectory:
    """Request-local membership and turn boundaries, without expanding tool bodies."""
    def __init__(self, entries):
        self.entries = entries
        self._hidden = None
        self.positions = {}
        turn_id = None
        boundary = 'start'
        group = None
        for position, (identity, turn, message, _) in enumerate(entries):
            if turn['id'] != turn_id:
                turn_id, boundary, group = turn['id'], 'start', None
            if message is not None and process_row(message):
                if group is None:
                    group = process_key({'turnId': turn_id}, boundary)
                    self.positions[group] = position
            else:
                key = item_key(*identity) if message is not None else _error_key(turn_id)
                self.positions[key] = position
                boundary, group = key, None

    def contains(self, key):
        if key in self.positions:
            return True
        if key.startswith('process-'):
            return False
        # Only a missing flat key could refer to a hidden process child. A
        # normal range of visible rows needs no per-command hash directory.
        if self._hidden is None:
            self._hidden = {item_key(*identity) for identity, _, message, _ in self.entries
                            if message is not None and process_row(message)}
        return key in self._hidden

    def window(self, start, end):
        first, last = self.positions.get(start), self.positions.get(end)
        if first is None or last is None or first > last:
            return [], 0
        # The preceding visible row gives a process its key. Keep both edge
        # turns intact, including any steps which follow the final anchor.
        entries = self.entries
        while first and entries[first-1][1] is entries[first][1]:
            first -= 1
        while last+1 < len(entries) and entries[last+1][1] is entries[last][1]:
            last += 1
        return entries[first:last+1], first


class Timeline:
    def __init__(self, image_cache=None, *, track_changes=True):
        self.image_cache = image_cache
        self.track_changes = track_changes
        self.epoch = uuid.uuid4().hex
        self.sequence = -1
        self.rows = []
        self.image_views = {}
        self.order_origin = 0
        self.details = {}
        self.detail_sources = {}
        self.opened_previews = {}
        self.large_detail_sources = OrderedDict()
        self.file_patches = {}
        self.detail_image_evidence = {}
        self.source_attachments = {}
        self.initial_users = set()
        self.conversation_rows = []
        self.conversation_positions = {}
        self.process_groups = {}
        self.positions = {}
        self.versions = OrderedDict()
        self.meta = {}
        self.limit = None
        self.conversation = False
        self.window_anchor = None
        self.source_anchor = None
        self.window_more = False
        self.interval = self.directory = None

    @staticmethod
    def _entries(view, activation_ids):
        entries = []
        created_agents = {}
        for turn in view['turns']:
            occurrences = {}
            first_user = next((m for m in turn['messages'] if m['role'] == 'user'), None)
            for message in turn['messages']:
                if message.get('requestId') and message['requestId'] in activation_ids:
                    continue
                identity = (turn['id'], message.get('id'), message.get('kind'))
                ordinal = message.get('_timelineOrdinal', occurrences.get(identity, 0))
                occurrences[identity] = ordinal + 1
                if message.get('spawnedAgents'):
                    # 같은 생성을 여러 프로토콜 항목으로 받아도 자식 ID 하나에 한 행을 유지한다.
                    for agent in message['spawnedAgents']:
                        child = agent['id']
                        if child in created_agents:
                            prior = created_agents[child]
                            for field in ('nickname', 'taskName'):
                                if not prior.get(field) and agent.get(field):
                                    prior[field] = agent[field]
                            continue
                        created_agents[child] = dict(agent)
                        creation = {'role': 'activity', 'kind': 'subAgentCreated', 'agent': created_agents[child],
                                    '_sourceIdentity': identity + (ordinal,)}
                        entries.append(((None, child, 'subAgentCreated', 0), turn, creation, False))
                    continue
                entries.append((identity + (ordinal,), turn, message, message.get('_firstUser', message is first_user)))
                if message.get('memorySources'):
                    citation = {'role': 'activity', 'kind': 'memoryCitation', 'title': 'Memory sources',
                                'text': message['memorySources'], '_sourceIdentity': identity + (ordinal,)}
                    entries.append(((turn['id'], message.get('id'), 'memoryCitation', ordinal), turn, citation, False))

            if turn.get('status') == 'completed' and turn.get('fileChanges'):
                changes = turn['fileChanges']
                added = sum(change['added'] for change in changes)
                removed = sum(change['removed'] for change in changes)
                summary = {'id': 'native-file-changes', 'kind': 'fileChanges', 'role': 'fileChanges',
                           'fileSummary': {'count': len(changes), 'added': added, 'removed': removed, 'basis': turn.get('fileChangesBasis', 'recorded'),
                                           'files': [{**{k: c[k] for k in ('path', 'added', 'removed')},
                                                      **({'created': True} if c.get('created') else {}),
                                                      'hasDiff': bool(c.get('diff'))} for c in changes]},
                           'text': ''}
                entries.append(((turn['id'], summary['id'], summary['kind'], 0), turn, summary, False))
            if turn.get('error'):
                entries.append(((turn['id'], 'error'), turn, None, False))
        return entries

    def update(self, view, limit=None, conversation=False, *, retain_attachments=False, interval=None):
        same = self.sequence == view['sequence'] and self.limit == limit and self.conversation == conversation
        if same and self.interval == interval:
            return
        activation_ids = set(view.get('goalActivationIds') or ())
        self.interval = interval
        if interval is None:
            self.directory = None
            entries = self._entries(view, activation_ids)
        else:
            if not same or self.directory is None:
                self.directory = _RangeDirectory(self._entries(view, activation_ids))
            entries, first_position = self.directory.window(*interval)
        visible = [i for i, entry in enumerate(entries) if entry[2] is None or not process_row(entry[2])]
        start = (visible[-limit] if len(visible) > limit else 0) if conversation and limit else max(0, len(entries) - limit) if limit is not None else 0
        # Keep the loaded prefix while new replies arrive. Expanding history
        # must not hash/copy bodies outside the requested presentation window.
        if self.window_anchor is not None and limit is not None:
            anchor = next((i for i, entry in enumerate(entries) if entry[0] == self.window_anchor), None)
            if anchor is not None:
                start = min(start, anchor)
        self.limit = limit
        self.conversation = conversation
        self.window_more = start > 0 or view.get('historyWindowMore', False)
        self.window_anchor = entries[start][0] if start < len(entries) else None
        # A tool call carried only to interpret a recent result must not expand
        # the next source read to every intervening historical item.
        self.source_anchor = next((entry[2].get('_sourceIdentity', entry[0]) for entry in entries[start:]
                                   if entry[2] is not None and entry[2].get('kind') != 'fileChanges' and not entry[2].get('_historyCarry')), None)
        rows, details, detail_sources, file_patches = [], {}, {}, {}
        initial_users = set()
        self.source_attachments = {}
        for identity, turn, message, first_user in entries[start:]:
            if message is not None:
                key = item_key(*identity)
                text = _message_text(message)
                parts = text if isinstance(text, tuple) else (text,)
                activity = message['role'] in ('activity', 'fileChanges') and not assistant_output(message)
                preview_limit = 180 if activity else TEXT_PREVIEW
                size = sum(_text_size(part) for part in parts)
                preview = _message_text({**message, 'approvalReviews': None}) if message.get('approvalReviews') else text
                preview_parts = preview if isinstance(preview, tuple) else (preview,)
                attachments = [{k: str(a[k])[:4096 if k == 'path' else 300] for k in ('type', 'name', 'path', 'desktopId') if k in a}
                               for a in (message.get('attachments') or [])[:20]]
                patch_revision = None
                if message.get('fileSummary'):
                    patches = tuple(c.get('diff') or '' for c in turn['fileChanges'])
                    previous = self.file_patches.get(key)
                    if previous and patches == previous[1]:
                        patch_revision = previous[0]
                    else:
                        # 최신 페이지와 전체 기록의 색인에서 같은 diff 버전을 사용한다.
                        patch_revision = hashlib.sha256(encoded(_content_identity(patches))).hexdigest()
                    file_patches[key] = (patch_revision, patches)
                fields = ('role', 'kind', 'status', 'title', 'phase', 'requestId', 'interaction', 'toolName',
                          'activityFiles', 'forkMessageId', 'editMessageId', 'exitCode', 'success', 'approvalReview',
                          'reviewLinked', 'source', 'completed', 'agent', 'collab', 'computerUse', 'activityCard',
                          'appView', 'commandActions', 'revertStepIndex', 'revertMessageId')
                row = {k: message[k] for k in fields if k in message}
                if first_user and message.get('_openingSource'):
                    row['openingSource'] = message['_openingSource']
                if message.get('commandInfo') and (label_lines := _command_annotations(message)[1]):
                    row['commandLabelLines'] = label_lines
                if isinstance(message.get('reviewActionLabel'), str):
                    row['reviewActionLabel'] = message['reviewActionLabel'][:180].split('\n', 1)[0]
                version = hashlib.sha256(encoded([_content_identity(text), turn.get('model'), turn.get('effort'), attachments, row,
                                                 message.get('fileSummary'), patch_revision,
                                                 _content_identity(message.get('_detailSource'))])).hexdigest()[:24]
                row.update(key=key, turnId=turn['id'], order=len(rows), version=version,
                           text=_text_slice(preview_parts, 0, preview_limit),
                           truncated=(activity and bool(text)) or size > TEXT_PREVIEW, turnStatus=turn.get('status'),
                           editable=turn.get('actionable', True) and first_user and message.get('kind') == 'userMessage',
                           forkable=turn.get('actionable', True) and message['role'] == 'assistant' and message.get('phase') != 'commentary' and turn.get('status') == 'completed')
                if turn.get('startedAt') is not None:
                    row['turnStartedAt'] = turn['startedAt']
                if turn.get('completedAt') is not None:
                    row['turnCompletedAt'] = turn['completedAt']
                if turn.get('completionKnown') is False:
                    row['turnCompletionKnown'] = False
                timestamp = message.get('timestamp')
                if timestamp is None and first_user:
                    timestamp = turn.get('startedAt')
                if timestamp is not None:
                    row['timestamp'] = timestamp
                if message['role'] == 'user':
                    row['originalQuestion'] = first_user
                if message.get('fileSummary'):
                    row['fileSummary'] = message['fileSummary']
                    row['text'] = ''
                    row['truncated'] = False
                if assistant_output(message):
                    recorded = turn.get('_recordedReplyLabel', turn)
                    label = message if message.get('model') else recorded
                    model = label.get('model')
                    effort = label.get('effort')
                    if isinstance(model, str) and model.strip() and model.strip() != '<synthetic>':
                        row['model'] = model.strip()[:160]
                        if isinstance(effort, str) and effort.strip().lower() not in ('', 'off', 'none', 'disabled', 'false', '0', '关闭', '无'):
                            row['effort'] = effort.strip()[:80]
                if attachments:
                    row['attachments'] = attachments
                if retain_attachments and (source := message.get('_transferAttachments') or message.get('attachments')):
                    self.source_attachments[key] = source
                rows.append(row)
                if first_user and row['role'] == 'user' and row.get('interaction') != 'response':
                    initial_users.add(key)
                details[key] = text
                if message.get('_detailSource'):
                    detail_sources[key] = message['_detailSource']
                    row['truncated'] = True
            else:
                key = _error_key(turn['id'])
                error = turn['error']
                text = error if isinstance(error, str) else json.dumps(error, ensure_ascii=False)
                if isinstance(error, dict) and isinstance(error.get('message'), str) and error['message'].strip():
                    text = '\n'.join(value for value in (error['message'], error.get('additionalDetails')) if isinstance(value, str) and value)
                if isinstance(error, dict) and isinstance(error.get('codexErrorInfo'), dict) and 'responseStreamDisconnected' in error['codexErrorInfo'] and error.get('additionalDetails') == 'Connection failed: error sending request':
                    text = '电脑上的 Codex 无法连接模型服务。使用本机 CLI 时，可在聊天详情中检查 CLI 网络。'
                rows.append(dict(key=key, turnId=turn['id'], turnStatus=turn.get('status'), order=len(rows),
                                 role='error', text=text[:TEXT_PREVIEW],
                                 truncated=len(text) > TEXT_PREVIEW, version=hashlib.sha256(text.encode()).hexdigest()[:24]))
                details[key] = text
        old_keys = [row['key'] for row in self.rows]
        new_keys = [row['key'] for row in rows]
        conversation_keys, seen_process, boundary, turn_id = [], set(), 'start', None
        for row in rows:
            if row['turnId'] != turn_id:
                boundary, turn_id = 'start', row['turnId']
            if process_row(row):
                key = process_key(row, boundary)
                if key in seen_process:
                    continue
                seen_process.add(key)
            else:
                key = row['key']
                boundary = key
            conversation_keys.append(key)
        old_conversation = [row['key'] for row in self.conversation_rows]
        previous_keys = set(old_conversation)
        retained = [key for key in conversation_keys if key in previous_keys]
        # Prepending saved turns preserves existing row keys and cursors.
        first = new_keys.index(old_keys[0]) if old_keys and old_keys[0] in new_keys else 0
        if old_keys != new_keys[first:first + len(old_keys)] and not (conversation and old_conversation and retained == old_conversation):
            self.epoch = uuid.uuid4().hex
            self.versions.clear()
            self.order_origin = 0
        elif old_keys:
            self.order_origin -= first
        if interval is not None:
            self.order_origin = first_position
        for index, row in enumerate(rows):
            row['order'] = self.order_origin + index
        self.sequence = view['sequence']
        # Keep native image evidence separate from response attachments, whose
        # private paths are removed by the authenticated presentation layer.
        self.image_views = {row['key']: [a['path'] for a in row.get('attachments', [])
                                       if a.get('type') == 'localImage' and a.get('path')]
                            for row in rows if row.get('kind') in ('ImageView', 'imageView')}
        for key, sources in detail_sources.items():
            paths = [item['path'] for item in sources
                     if item.get('type') in ('ImageView', 'imageView') and item.get('path')]
            if paths:
                self.image_views[key] = paths
        self.rows, self.details = rows, details
        self.detail_sources = detail_sources
        self.opened_previews.clear()
        self.large_detail_sources.clear()
        self.file_patches = file_patches
        self.initial_users = initial_users
        self.detail_image_evidence.clear()
        self.positions = {row['key']: i for i, row in enumerate(rows)}
        self.conversation_rows, self.process_groups, boundary, turn_id = [], {}, 'start', None
        for row in rows:
            if row['turnId'] != turn_id:
                boundary, turn_id = 'start', row['turnId']
            if not process_row(row):
                self.conversation_rows.append(row)
                boundary = row['key']
                continue
            key = process_key(row, boundary)
            if key not in self.process_groups:
                summary = {k: row[k] for k in ('turnId', 'turnStatus', 'turnStartedAt', 'turnCompletedAt', 'order') if k in row}
                summary.update(key=key, role='activity', kind='processPage', text='', title='执行过程', processCursor=self.cursor(key))
                self.conversation_rows.append(summary)
                self.process_groups[key] = []
            self.process_groups[key].append(row)
        for row in self.conversation_rows:
            if row.get('processCursor'):
                entries = [(r['key'], r['version'], r.get('status'), r.get('title'), r.get('toolName'),
                            r.get('timestamp'), r.get('model'), r.get('effort'))
                           for r in self.process_groups[row['key']]]
                row['version'] = hashlib.sha256(encoded(entries)).hexdigest()[:24]
        self.conversation_positions = {row['key']: i for i, row in enumerate(self.conversation_rows)}
        self.meta = {k: v for k, v in view.items() if k != 'turns'}
        self.meta['latestUserTurnId'] = next((t['id'] for t in reversed(view['turns'])
                                              if any(m['role'] == 'user'
                                                     and (not m.get('requestId') or m['requestId'] not in activation_ids)
                                                     for m in t['messages'])), None)
        # Only the legacy changes endpoint compares complete sequence snapshots.
        if self.track_changes:
            self.versions[self.sequence] = {row['key']: hashlib.sha256(encoded(row)).digest() for row in rows + self.conversation_rows}
            while len(self.versions) > 16:
                self.versions.popitem(last=False)

    def cursor(self, key):
        return self.epoch + '.' + key

    def position(self, cursor):
        epoch, _, key = cursor.partition('.')
        if epoch != self.epoch or key not in self.positions:
            return None
        return self.positions[key]

    def page(self, limit=20, before=None, projection=None):
        rows = self.conversation_rows if projection == 'conversation' else self.rows
        positions = self.conversation_positions if projection == 'conversation' else self.positions
        end = positions.get(before.partition('.')[2]) if before and before.partition('.')[0] == self.epoch else None if before else len(rows)
        if end is None:
            return {**self.page(projection=projection), 'reset': True}
        limit = max(1, min(100, limit))
        selected, size = [], 0
        for row in reversed(rows[max(0, end - limit):end]):
            cost = len(encoded(row))
            if selected and size + cost > PAGE_BYTES:
                break
            selected.append(row)
            size += cost
        selected.reverse()
        start = end - len(selected)
        return {'epoch': self.epoch, 'sequence': self.sequence, 'rows': selected,
                'before': self.cursor(selected[0]['key']) if selected else None,
                'hasMore': start > 0 or self.window_more or self.meta.get('savedHistoryMore', False), 'meta': self.meta}

    def changes(self, after, epoch, start, paged=False, through=None, projection=None):
        source = self.conversation_rows if projection == 'conversation' else self.rows
        positions = self.conversation_positions if projection == 'conversation' else self.positions
        position_of = lambda cursor: positions.get(cursor.partition('.')[2]) if cursor and cursor.partition('.')[0] == self.epoch else None
        first = position_of(start) if start else None
        if epoch != self.epoch or (not paged and after not in self.versions) or (start and first is None):
            return {**self.page(projection=projection), 'reset': True}
        previous, current = self.versions.get(after, {}), self.versions[self.sequence]
        rows = [row for row in source[first or 0:]
                if previous.get(row['key']) != current[row['key']]]
        if paged:
            # Revision expiry requires a bounded resync, not replacement of the
            # reader's loaded history. A true source replacement changes epoch.
            position = position_of(through) if through else None
            if through and position is None:
                return {**self.page(projection=projection), 'reset': True}
            if position is not None:
                rows = [row for row in rows if positions[row['key']] > position]
            selected, size = [], 0
            for row in rows:
                cost = len(encoded(row))
                if selected and (len(selected) >= 100 or size + cost > PAGE_BYTES):
                    break
                selected.append(row)
                size += cost
            return {'epoch': self.epoch, 'sequence': self.sequence, 'rows': selected,
                    'next': self.cursor(selected[-1]['key']) if len(selected) < len(rows) else None,
                    'meta': self.meta}
        if len(rows) > 100 or sum(len(encoded(row)) for row in rows) > PAGE_BYTES:
            return {**self.page(projection=projection), 'reset': True}
        return {'epoch': self.epoch, 'sequence': self.sequence, 'rows': rows, 'meta': self.meta}

    def detail(self, cursor, offset=0, version=None, file_index=None):
        position = self.position(cursor)
        if position is None:
            raise ValueError('내용이 업데이트되었습니다. 채팅을 다시 열어주세요.')
        row = self.rows[position]
        key = row['key']
        text = self.details[key]
        if key in self.large_detail_sources:
            self.large_detail_sources.move_to_end(key)
        elif key in self.detail_sources:
            from .model import normalize_state
            preview = _process_preview(row, text, self.detail_sources[key])
            value = normalize_state({'turns': [{'items': self.detail_sources[key]}]}, image_cache=self.image_cache)['turns'][0]['messages'][0]
            text = _message_text(value)
            # 긴 출력을 펼친 뒤 전체 문자열을 행마다 남기지 않는다.
            # 두 작업을 번갈아 읽는 경우까지 다음 페이지를 재사용한다.
            if type(text) is str and len(text) > 4096:
                try:
                    if len(text) > 512 * 1024:
                        text = store_text(text)
                except OSError:
                    # 임시 공간이 없더라도 요청한 페이지와 원본을 유지한다.
                    pass
                else:
                    self.large_detail_sources[key] = self.details[key], self.detail_sources.pop(key)
                    self.opened_previews[key] = preview
                    self.details[key] = text
                    if len(self.large_detail_sources) > 2:
                        previous, original = self.large_detail_sources.popitem(last=False)
                        self.details[previous], self.detail_sources[previous] = original
                        del self.opened_previews[previous]
            else:
                self.opened_previews[key] = preview
                self.details[key] = text
                self.detail_sources.pop(key)
            if value.get('attachments'):
                self.detail_image_evidence[row['key']] = [a for a in value['attachments']
                    if a.get('type') == 'toolImage' and a.get('desktopId') and a.get('data')]
                row['attachments'] = [{k: v for k, v in a.items() if k != 'data'} for a in value['attachments']]
        if file_index is not None:
            patches = self.file_patches.get(row['key'])
            if not patches or type(file_index) is not int or not 0 <= file_index < len(patches[1]) or version != row['version']:
                raise ValueError('메시지가 변경되었습니다. 다시 열어보세요.')
            text = patches[1][file_index]
        parts = text if isinstance(text, tuple) else (text,)
        size = sum(_text_size(part) for part in parts)
        offset = max(0, min(offset, size)) if version == row['version'] else 0
        end = min(size, offset + DETAIL_CHARS)
        if file_index is not None and end < size:
            newline = text.rfind('\n', offset, end)
            if newline >= offset:
                end = newline + 1
        return {'key': row['key'], 'version': row['version'], 'text': _text_slice(parts, offset, end),
                **({'attachments': row['attachments']} if row.get('attachments') else {}),
                **({'fileIndex': file_index} if file_index is not None else {}),
                'offset': offset, 'next': end if end < size else None}

    def process(self, cursor, after=None, limit=20, *, before=None, sync=False):
        epoch, _, key = cursor.partition('.')
        if epoch != self.epoch or key not in self.process_groups:
            raise ValueError('过程记录已变化，请重新展开')
        rows = self.process_groups[key]
        # The live preview needs the recent end, including under the byte cap.
        # Historical reads keep their ordinary forward cursors.
        latest = after == 'latest'
        start, end = 0, len(rows)
        if before:
            keys = [row['key'] for row in rows]
            if before not in keys:
                raise ValueError('过程记录已变化，请重新展开')
            end = keys.index(before)
        if after and not latest:
            keys = [row['key'] for row in rows]
            if after not in keys:
                raise ValueError('过程记录已变化，请重新展开')
            start = keys.index(after) + 1
        limit = max(1, min(100, limit))
        backward = latest or before is not None
        candidates = reversed(rows[max(0, end - limit):end]) if backward else rows[start:start + limit]
        selected, size = [], 0
        for row in candidates:
            fields = ('key', 'version', 'role', 'kind', 'title', 'toolName', 'status', 'turnId', 'turnStatus', 'timestamp',
                      'interaction', 'phase', 'originalQuestion', 'model', 'effort', 'turnStartedAt', 'turnCompletedAt',
                      'turnCompletionKnown', 'commandActions', 'exitCode', 'success', 'approvalReview', 'reviewLinked',
                      'reviewActionLabel', 'computerUse', 'source', 'completed', 'agent', 'collab')
            entry = {field: row[field] for field in fields if field in row}
            entry['detailCursor'] = self.cursor(row['key'])
            key = row['key']
            entry['hasDetail'] = bool(self.details.get(key) or key in self.detail_sources or key in self.opened_previews
                                      or row.get('attachments'))
            if sync:
                # Opaque tool bodies, image evidence and large payloads remain
                # on the item detail route. Do not forward unresolved paths.
                preview, truncated = self.opened_previews.get(key) or _process_preview(
                    row, self.details.get(key, ''), self.detail_sources.get(key))
                entry.update(order=row['order'] - rows[0]['order'], text=preview,
                             truncated=bool(truncated or row.get('attachments')),
                             **({field: row[field] for field in ('phase', 'turnStartedAt', 'turnCompletedAt', 'turnCompletionKnown', 'model', 'effort') if field in row}))
                if assistant_output(row):
                    entry.update(model=row.get('model'), effort=row.get('effort'))
                safe_attachments = [{k: v for k, v in attachment.items() if k != 'path'} for attachment in row.get('attachments', [])
                                    if attachment.get('desktopId') or attachment.get('uploadId')]
                if safe_attachments:
                    entry['attachments'] = safe_attachments
            else:
                entry['text'] = row.get('text', '')[:TEXT_PREVIEW] if row['role'] == 'assistant' else ''

            cost = len(encoded(entry))
            if selected and size + cost > PAGE_BYTES:
                break
            selected.append(entry)
            size += cost
        if sync:
            first = end - len(selected) if backward else start
            last = first + len(selected)
            return {'rows': selected[::-1] if backward else selected,
                    'previous': rows[first]['key'] if selected and first > 0 else None,
                    'next': rows[last - 1]['key'] if selected and last < len(rows) else None}
        if latest:
            return {'epoch': self.epoch, 'sequence': self.sequence, 'rows': selected[::-1],
                    'next': None, 'hasEarlier': len(selected) < len(rows)}
        return {'epoch': self.epoch, 'sequence': self.sequence, 'rows': selected,
                'next': selected[-1]['key'] if selected and start + len(selected) < len(rows) else None}


def assistant_output(row):
    return row.get('role') in ('assistant', 'reasoning') or row.get('kind') == 'reasoning'


def process_row(row):
    if row.get('fileSummary') or row.get('role') in ('fileChanges', 'error'):
        return False
    return (row.get('role') in ('activity', 'reasoning') or row.get('kind') == 'reasoning'
            or row.get('role') == 'user' and row.get('interaction') == 'response'
            or row.get('role') == 'assistant' and row.get('phase') == 'commentary')


def process_key(row, boundary):
    return 'process-' + hashlib.sha256(encoded([row.get('turnId'), boundary])).hexdigest()[:24]
