"""Read-only discovery and history for existing Codex chats."""
import copy
import hashlib
import uuid
import re
import os
import sys
import threading
from collections import OrderedDict
import json
import logging
import shlex
import shutil
import sqlite3
import tempfile
import time
from contextlib import closing, contextmanager, ExitStack
from pathlib import Path

try:
    from compression import zstd
except ImportError:
    try:
        from backports import zstd
    except ImportError:
        zstd = None  # Optional in source and remote Python environments.

ROLLOUT_TIME_BYTES = 2 * 1024 * 1024
LIVE_ROLLOUT_BYTES = 64 * 1024
INDEX_SEEK_ROWS = 65536
CONCURRENT_INTERVAL_ROWS = 1024
CONCURRENT_INTERVAL_BYTES = 4 * 1024 * 1024
INDEXED_RESOURCE_STATUSES = frozenset(('completed', 'interrupted', 'failed', 'cancelled', 'aborted'))
HIDDEN_INDEX_TYPES = ('strictReviewNotice', 'sleep', 'enteredReviewMode', 'exitedReviewMode')


class HistoryIndexPending(Exception):
    """The current SQLite snapshot must be reopened to match the rollout."""
    def __init__(self, stamp, segment):
        self.stamp = stamp
        self.revision = list(_rollout_revision(stamp))
        self.segment = segment
        super().__init__('저장된 대화 색인을 갱신하고 있습니다.')


def map_body_parts(value, convert, depth=0, field=None):
    """Copy only changed branches of recognized tool result envelopes."""
    if isinstance(value, (SavedBody, str)):
        return convert(value, field)
    if depth == 8:
        return value
    result = value
    if isinstance(value, dict):
        keys = ('text', 'content', 'contentItems', 'result', 'data', 'image_url', 'imageUrl',
                'url', '_meta', 'codex/toolSurface', 'screenshot')
    elif isinstance(value, list):
        keys = range(len(value))
    else:
        return value
    for key in keys:
        if isinstance(value, dict) and key not in value:
            continue
        image_data = key == 'data' and value.get('type') in ('image', 'image_url', 'output_image', 'input_image', 'inputImage')
        part = map_body_parts(value[key], convert, depth + 1, 'image_data' if image_data else key)
        if part is not value[key]:
            if result is value:
                result = value.copy()
            result[key] = part
    return result


class SavedBody:
    """A local display value. Never part of an IPC snapshot or the SSH protocol."""

    __slots__ = ('storage', 'offset', 'size', 'digest', 'chars', 'image_prefix', 'maybe_json')

    def __init__(self, storage, offset, raw, chars, image_prefix, maybe_json):
        self.storage, self.offset = storage, offset
        self.size, self.chars = len(raw), chars
        self.digest = hashlib.sha256(raw).hexdigest()
        self.image_prefix = image_prefix
        self.maybe_json = maybe_json

    def __deepcopy__(self, memo):
        return self

    def __eq__(self, other):
        return isinstance(other, SavedBody) and self.digest == other.digest

    def unpack(self):
        with self.storage.lock:
            self.storage.file.seek(self.offset)
            raw = self.storage.file.read(self.size)
        if len(raw) != self.size:
            raise OSError('Incomplete saved activity body')
        return raw.decode('utf-8', errors='surrogatepass')


class _HistoryBodies:
    """One private, automatically removed file per large read, shared by its views."""

    def __init__(self):
        self.lock = threading.Lock()
        self.file = None
        self.size = self.resident = 0
        self.image_offsets = {}
        self.unavailable = False

    def __del__(self):
        if self.file is not None:
            self.file.close()

    def _append(self, raw):
        offset = self.size
        if self.file is None:
            self.file = tempfile.TemporaryFile(buffering=0)
        else:
            self.file.seek(offset)
        if self.file.write(raw) != len(raw):
            raise OSError('Incomplete saved activity write')
        self.size += len(raw)
        return offset

    def retain_image(self, data):
        """Share validated image bytes extracted from JSON strings between projections."""
        if len(data) <= 4096:
            return None
        raw = data.encode('ascii')
        digest = hashlib.sha256(raw).hexdigest()
        with self.lock:
            offset = self.image_offsets.get(digest)
            if offset is None:
                if self.unavailable:
                    return None
                try:
                    offset = self._append(raw)
                except OSError:
                    self.unavailable = True
                    return None
                self.image_offsets[digest] = offset
        return offset, digest

    def _store(self, text, field):
        if type(text) is not str or len(text) <= 4096 or self.unavailable:
            return text
        # 짧은 최근 조회는 디스크를 쓰지 않는다. 큰 조회의 긴 본문만 상세 열기까지 분리한다.
        self.resident += sys.getsizeof(text)
        if self.resident <= 1024 * 1024:
            return text
        raw = text.encode('utf-8', errors='surrogatepass')
        try:
            with self.lock:
                offset = self._append(raw)
        except OSError:
            # 이미 보관한 본문은 유지하고 이번 조회의 나머지는 원래 문자열로 둔다.
            self.unavailable = True
            return text
        # ASCII 이미지의 문자와 바이트 위치는 같다. 기존 IPC 이미지 판독기를 재사용한다.
        image = text.isascii() and (field == 'image_data'
                                    or field in ('url', 'image_url', 'imageUrl') and text.startswith('data:image/'))
        prefix = text[:256].lstrip()
        return SavedBody(self, offset, raw, len(text), text[:256] if image else None,
                         not prefix or prefix.startswith(('{', '[')))

    def add(self, item):
        if item.get('type') == 'imageGeneration':
            src = item.get('src')
            if type(src) is str and src.startswith('data:image/'):
                item['src'] = self._store(src, 'url')
            return
        if item.get('type') == 'commandExecution':
            fields = ('aggregatedOutput',)
        elif item.get('type') in ('function_call_output', 'custom_tool_call_output'):
            fields = ('output',)
        elif item.get('type') in ('mcpToolCall', 'dynamicToolCall') and item.get('tool') != 'automation_update':
            fields = ('result', 'content', 'contentItems')
        else:
            return
        for field in fields:
            if field in item:
                item[field] = map_body_parts(item[field], self._store)


def _rollout_revision(stat):
    # Windows path stat and fstat can disagree on the meaning of ctime.
    # Use creation time for both the saved window and live tail where available.
    stamp = stat.st_ctime_ns
    if sys.platform == 'win32':
        stamp = getattr(stat, 'st_birthtime_ns', stamp)
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stamp


def _retained_history_revision(snapshot):
    return ['native-index-retained', *snapshot['file'], snapshot['end'], *snapshot['signature'],
            *(snapshot['lastTurn'].get(key) for key in ('status', 'started_at', 'completed_at', 'error_json'))]


def _reverse_matching_lines(stream, end, markers, *, split_cr=False):
    """Yield (offset, line) backwards, materializing only candidate records."""
    position = line_end = end
    overlap = max(map(len, markers)) - 1
    marker_pattern = re.compile(b'|'.join(re.escape(marker) for marker in markers))
    right_prefix = b''
    pending_match = False
    while position:
        size = min(position, 64 * 1024)
        position -= size
        stream.seek(position)
        block = stream.read(size)
        # Keep offsets in the original bytes, including CRLF. The history
        # reader also accepts bare CR, like its forward splitlines parser.
        separators = block.replace(b'\r', b'\n') if split_cr else block
        # Search the block once. The prefix recognizes a marker split across
        # blocks, without collecting the rest of an unrelated long record.
        matches = [m.start() for m in marker_pattern.finditer(block + right_prefix) if m.start() < len(block)]
        if pending_match:
            matches.append(len(block))
        pending_match = False
        before = len(block) + 1
        for index in reversed(matches):
            if index >= before:
                continue  # Already processed this record.
            start = separators.rfind(b'\n', 0, index) + 1
            before = start
            if start == 0 and position:
                pending_match = True
                break
            stop = separators.find(b'\n', index)
            if stop < 0:
                stop = line_end - position
            if stop <= len(block):
                yield position + start, block[start:stop]
            else:
                stream.seek(position + start)
                yield position + start, stream.read(stop - start)
        first_break = separators.find(b'\n')
        if first_break >= 0:
            line_end = position + first_break
        right_prefix = block[:overlap]


def chat_title_fields(title, fallback=None):
    """Keep the origin of a stored title when adding a display fallback."""
    return {'title': title or fallback, 'titleIsDefault': not bool(title)}


def rollout_activity(item):
    """Convert the serialized Rust event at the rollout boundary; never rewrite tool argument keys."""
    raw = item.get('type')
    if not isinstance(raw, str) or not raw:
        return None
    if raw == 'Extension' and item.get('kind') == 'web.search':
        raw = 'webSearch'
    kind = raw[0].lower() + raw[1:]
    if kind in ('agentMessage', 'userMessage', 'collabAgentToolCall'):
        return None  # Message acceptance and collaboration have dedicated identity rules.
    row = {**item, 'type': kind}
    aliases = {
        'agent_thread_id': 'agentThreadId', 'agent_path': 'agentPath', 'summary_text': 'summary',
        'saved_path': 'savedPath', 'revised_prompt': 'revisedPrompt', 'generation_id': 'generationId',
        'content_items': 'contentItems', 'parsed_cmd': 'commandActions', 'exit_code': 'exitCode',
        'aggregated_output': 'aggregatedOutput', 'additional_details': 'additionalDetails', 'will_retry': 'willRetry',
        'mcp_app_ui': 'mcpAppUi', 'mcp_app_resource_uri': 'mcpAppResourceUri', 'app_context': 'appContext',
    }
    for source, target in aliases.items():
        if source in row:
            row.setdefault(target, row.pop(source))
    if row.get('status') == 'in_progress':
        row['status'] = 'inProgress'
    if kind == 'mcpToolCall':
        for field in ('appContext', 'mcpAppUi'):
            ui = row.get(field)
            if isinstance(ui, dict) and 'resource_uri' in ui and 'resourceUri' not in ui:
                row[field] = {**ui, 'resourceUri': ui['resource_uri']}
    if kind == 'commandExecution':
        args = row.get('command')
        if isinstance(args, list) and all(isinstance(arg, str) for arg in args):
            # The runtime records shell wrappers as argv. Preserve the original shell command when available.
            row['command'] = args[-1] if len(args) == 3 and args[1] in ('-lc', '-c', '/c', '-Command') else shlex.join(args)
        for action in row.get('commandActions') or []:
            if isinstance(action, dict) and action.get('type') == 'list_files':
                action['type'] = 'listFiles'
        duration = row.get('duration')
        if isinstance(duration, dict) and type(duration.get('secs')) is int and type(duration.get('nanos')) is int:
            row.setdefault('durationMs', duration['secs'] * 1000 + duration['nanos'] // 1_000_000)
    if kind == 'reasoning':
        row.pop('raw_content', None)
    if kind == 'dynamicToolCall' and isinstance(row.get('contentItems'), list):
        row['contentItems'] = [{**part, 'type': 'inputText'} if part.get('type') == 'input_text' else part for part in row['contentItems'] if isinstance(part, dict)]
    if kind == 'webSearch' and isinstance(row.get('action'), dict):
        action = row['action']
        row['action'] = {**action, 'type': {'open_page': 'openPage', 'find_in_page': 'findInPage'}.get(action.get('type'), action.get('type'))}
    return row


def stored_collab_call(item):
    """Convert native collaboration field names without interpreting the receiving agent's status."""
    call = {'type': 'collabAgentToolCall', 'id': item.get('id')}
    for source, dest in (('sender_thread_id', 'senderThreadId'), ('receiver_thread_ids', 'receiverThreadIds'),
                         ('agents_states', 'agentsStates'), ('prompt', 'prompt')):
        if source in item:
            call[dest] = item[source]
    for key in ('tool', 'status'):
        value = item.get(key)
        if isinstance(value, str):
            call[key] = re.sub(r'_([a-z])', lambda match: match[1].upper(), value)
    receivers = item.get('receiver_agents')
    if isinstance(receivers, list):
        call['receiverAgents'] = [{'threadId': agent.get('thread_id'), 'agentNickname': agent.get('agent_nickname')}
                                  for agent in receivers if isinstance(agent, dict)]
    return call


def project_root_key(path, platform=None):
    """Compare registered roots for display without resolving filesystem paths."""
    if not isinstance(path, str) or not path:
        return None
    windows = path.replace('\\', '/')
    if windows.startswith('//?/'):
        extended = windows[4:]
        if extended[:4].lower() == 'unc/':
            windows = '//' + extended[4:]
        elif re.match(r'^[A-Za-z]:/', extended):
            windows = extended
    drive = re.match(r'^/?([A-Za-z]:/.*)$', windows)
    if drive:
        return 'windows', drive[1].rstrip('/').lower()
    unc = path.startswith('\\\\') or path.startswith('//?/') or (
        path.startswith('//') and (sys.platform if platform is None else platform) == 'win32')
    if (unc and not windows.startswith(('//?/', '//./'))
            and re.match(r'^//[^/]+/[^/]+', windows)):
        return 'windows', windows.rstrip('/').lower()
    return 'posix', path.rstrip('/') or '/'


def _interval_keys(conn, segment, concurrent):
    page = ('SELECT turn_id, item_id, item_type, rollout_ordinal FROM thread_items '
            'WHERE thread_id=? ORDER BY rollout_ordinal DESC LIMIT ?')
    args = (segment, INDEX_SEEK_ROWS + 1)
    if not concurrent:
        return conn.execute(page, args)
    # Avoid crossing from SQLite into Python for every tool while another
    # thread is decoding a deep scan. Preserve the edges of *each run*, not
    # just the turn, so interleaving still disables the shortcut. Invalid
    # metadata and over-budget pages must still reach the locator as a miss.
    return conn.execute(f"""
        WITH page AS ({page}), edges AS (
            SELECT *, LAG(turn_id) OVER w AS previous, LEAD(turn_id) OVER w AS following,
                   LAG(rollout_ordinal) OVER w AS prior_ordinal, ROW_NUMBER() OVER w AS position
            FROM page WINDOW w AS (ORDER BY rollout_ordinal DESC)
        )
        SELECT CASE WHEN position <= ? AND prior_ordinal IS NOT rollout_ordinal THEN turn_id END,
               item_id, item_type, rollout_ordinal
        FROM edges
        WHERE previous IS NOT turn_id OR following IS NOT turn_id OR position > ?
           OR prior_ordinal IS rollout_ordinal OR typeof(rollout_ordinal) != 'integer'
           OR typeof(item_type) != 'text' OR NOT length(turn_id)
           OR item_type COLLATE NOCASE IN ('userMessage','steeringUserMessage','hookPrompt',
                                          'agentMessage','assistantMessage')
        ORDER BY rollout_ordinal DESC
    """, (*args, INDEX_SEEK_ROWS, INDEX_SEEK_ROWS))


def _partial_turns(conn, where, args, rows, cutoff, starts):
    # A late command can follow messages from other turns. A single omitted
    # row does not tell us which of the retained turns began before the page.
    ids = {row['turn_id'] for row in rows}
    if not ids:
        return {}
    if starts is None:
        where += ' AND rollout_ordinal <= ?'
        args = (*args, cutoff)
        if len(ids) <= 512:
            where += ' AND turn_id IN (' + ','.join('?' for _ in ids) + ')'
            args = (*args, *ids)
        starts = dict(conn.execute('SELECT turn_id, MIN(rollout_ordinal) FROM thread_items WHERE '
                                   + where + ' GROUP BY turn_id', args))
    return {key: starts[key] for key in ids if key in starts and starts[key] <= cutoff}


def _index_body_rows(conn, fields, where, args, maximum):
    """Read at most one requested window at a time, even on unordered stores."""
    order = ' ORDER BY rollout_ordinal DESC'
    query = 'SELECT ' + ', '.join(fields) + ', rollout_ordinal FROM thread_items WHERE ' + where
    window = order + ' LIMIT ? OFFSET ?'
    plan = conn.execute('EXPLAIN QUERY PLAN ' + query + window, (*args, maximum, 0))
    if any('TEMP B-TREE' in row[-1] for row in plan):
        # Sorting the body column reads every screenshot and terminal output
        # before the first row is returned. Sort only ordinals in this case.
        query += ' AND rollout_ordinal IN (SELECT rollout_ordinal FROM thread_items WHERE ' + where + window + ')' + order
        args = (*args, *args)
        maximum = min(maximum, 256)
    else:
        query += window
    # Hidden events do not count towards the caller's limit. Fetch another
    # page only when the visible rows (including the sentinel) did not fit.
    offset = 0
    while True:
        count = 0
        for row in conn.execute(query, (*args, maximum, offset)):
            yield row
            count += 1
        if not count or count < maximum:
            return
        offset += count


def _indexed_item_clock(row, item_id):
    if not isinstance(item_id, str) or not item_id or 'item_id' not in row.keys() or row['item_id'] != item_id:
        return {}
    for field, source in (('completed_at_ms', 'native-index-item-completed'),
                          ('started_at_ms', 'native-index-item-started')):
        value = row[field] if field in row.keys() else None
        if type(value) in (int, float) and value > 0:
            return {'timestamp': value, '_timestampSource': source}
    return {}


def recorded_turn_label(payload):
    collaboration = payload.get('collaboration_mode')
    settings = collaboration.get('settings') if isinstance(collaboration, dict) else None
    settings = settings if isinstance(settings, dict) else {}
    effort = payload['effort'] if 'effort' in payload else settings.get('reasoning_effort')
    return {'model': payload.get('model') or settings.get('model'), 'effort': effort}


def _records(lines):
    for line in lines:
        try:
            record = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if isinstance(record, dict):
            yield record


class HistoryRevisionChanged(OSError):
    """Only a timestamp race on the same leaf permits a fresh read."""
    def __init__(self, current=None):
        self.current = current
        super().__init__('过程记录已变化，正在更新')


class HistorySegmentChanged(ValueError):
    """The pinned segment cannot be used for this read or transfer."""


def _verify_history_segment(stream, dev, ino, size, modified, changed=None, *, error, active_leaf=False):
    current = os.fstat(stream.fileno())
    if (current.st_dev, current.st_ino) != (dev, ino) or current.st_size < size:
        raise HistorySegmentChanged(error)
    if current.st_size == size and (current.st_mtime_ns != modified
                                    or changed is not None and _rollout_revision(current)[-1] != changed):
        if active_leaf:
            raise HistoryRevisionChanged(current)
        raise HistorySegmentChanged(error)


def _history_lines(segments):
    """Read the pinned prefix of each physical segment, holding at most one open file."""
    for path, stat, start, end in segments:
        stamp = _rollout_revision(stat)
        leaf = path == segments[-1][0]
        with path.open('rb') as stream:
            _verify_history_segment(stream, *stamp, error='过程记录已变化，正在更新', active_leaf=leaf)
            stream.seek(start)
            remaining = end - start
            partial = bytearray()
            while remaining:
                block = stream.read(min(remaining, 128 * 1024))
                if not block:
                    raise HistorySegmentChanged('过程记录已变化，正在更新')
                remaining -= len(block)
                for line in block.splitlines(keepends=True):
                    if not line.endswith((b'\r', b'\n')):
                        partial.extend(line)
                    elif partial:
                        partial.extend(line)
                        yield partial
                        partial = bytearray()
                    else:
                        yield line
            if partial:
                yield partial
            _verify_history_segment(stream, *stamp, error='过程记录已变化，正在更新', active_leaf=leaf)


def _recorded_token_usage(payload):
    info = payload.get('info')
    last = info.get('last_token_usage') if isinstance(info, dict) else None
    used = last.get('total_tokens') if isinstance(last, dict) else None
    if type(used) is int and used >= 0:
        return {'last': {'totalTokens': used}, 'modelContextWindow': info.get('model_context_window')}
    return None


def _check_rollout_identity(stamp, current):
    if not os.path.samestat(stamp, current) or current.st_size < stamp.st_size:
        raise HistoryRevisionChanged()


def _check_rollout_prefix(stamp, current):
    # A growing rollout can still supply the prefix pinned by an earlier read.
    _check_rollout_identity(stamp, current)
    if current.st_size == stamp.st_size and _rollout_revision(current) != _rollout_revision(stamp):
        raise HistoryRevisionChanged(current)


def _parents_current(parents):
    try:
        return all(_rollout_revision(path.stat()) == revision for path, revision in parents)
    except OSError:
        return False


def _stat_pinned_rollout(path):
    try:
        return path.stat()
    except FileNotFoundError as error:
        raise HistoryRevisionChanged() from error


def _verify_raw_window(path, pinned, parents):
    if not _parents_current(parents):
        raise HistoryRevisionChanged()
    _check_rollout_prefix(pinned, _stat_pinned_rollout(path))


@contextmanager
def _open_rollout_prefix(path, stamp):
    with path.open('rb') as stream:
        _check_rollout_prefix(stamp, os.fstat(stream.fileno()))
        yield stream
        _check_rollout_prefix(stamp, os.fstat(stream.fileno()))


@contextmanager
def _open_index_segment(path, stamp):
    with _open_rollout_prefix(path, stamp) as raw:
        if path.suffix != '.zst':
            yield raw
            return
        # History offsets in the index refer to the original JSONL, not the
        # compressed bytes. Pin the archive and bound the decoder's window.
        if not zstd or _rollout_revision(os.fstat(raw.fileno())) != _rollout_revision(stamp):
            raise OSError('History archive unavailable')
        try:
            with zstd.open(raw, 'rb', options={zstd.DecompressionParameter.window_log_max: 26}) as stream:
                yield stream
        except (zstd.ZstdError, EOFError) as exc:
            raise OSError('Invalid history archive') from exc
        if _rollout_revision(path.stat()) != _rollout_revision(stamp):
            raise OSError('History archive changed')


def _advance_archive(stream, target):
    """Skip unneeded output with bounded forward reads, never by rewinding a decoder."""
    last = None
    while stream.tell() < target:
        chunk = stream.read(min(target - stream.tell(), 512 * 1024))
        if not chunk:
            raise ValueError('Truncated history archive')
        last = chunk[-1:]
    return last


def _segment_labels(stream, thread_id, offsets, end, *, compressed):
    groups, recovered = {}, {}
    for offset, turn_id in offsets:
        groups.setdefault(offset, set()).add(turn_id)
    positions = sorted(groups)
    last = None
    for offset, stop in zip(positions, positions[1:] + [end]):
        if compressed:
            _advance_archive(stream, offset)
        else:
            stream.seek(offset)
        started = None
        while stream.tell() < stop:
            line = stream.readline(min(stop - stream.tell(), 1024 * 1024))
            if not line:
                break
            # A missing label may be followed by a large image or a terminal
            # dump. Consume the rest of that record without retaining it.
            relevant = b'"task_started"' in line or b'"turn_context"' in line
            last = line[-1:]
            while last != b'\n' and stream.tell() < stop:
                chunk = stream.readline(min(stop - stream.tell(), 1024 * 1024))
                if not chunk:
                    break
                last = chunk[-1:]
                if relevant:
                    line += chunk
            if not relevant:
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if not isinstance(record, dict) or not isinstance(record.get('payload'), dict):
                continue
            payload = record['payload']
            if record.get('type') == 'event_msg' and payload.get('type') == 'task_started':
                if started or payload.get('turn_id') not in groups[offset]:
                    break
                started = payload['turn_id']
            if record.get('type') == 'turn_context' and payload.get('thread_id', thread_id) == thread_id:
                turn_id = payload.get('turn_id') or started
                if turn_id in groups[offset] and (not started or turn_id == started):
                    recovered[turn_id] = recorded_turn_label(payload)
                    break
    if compressed and (_advance_archive(stream, end) or last) != b'\n':
        raise ValueError('Invalid compressed history boundary')
    return recovered


def _rollout_metadata_tail(path, stat):
    size = stat.st_size
    offset = max(0, size - ROLLOUT_TIME_BYTES)
    with _open_rollout_prefix(path, stat) as stream:
        stream.seek(offset)
        raw = stream.read(size - offset)
    # At a bounded start, the first record may already be partial.
    return raw.partition(b'\n')[2] if offset else raw


def _last_recorded_usage(raw, thread_id):
    lines = (line for line in reversed(raw.splitlines()) if b'"token_count"' in line)
    for record in _records(lines):
        payload = record.get('payload')
        if (record.get('type') == 'event_msg' and isinstance(payload, dict) and
                payload.get('type') == 'token_count' and payload.get('thread_id', thread_id) == thread_id):
            usage = _recorded_token_usage(payload)
            if usage is not None:
                return usage
    return None


def _rollback_turn_count(payload, thread_id):
    # Native ThreadRolledBackEvent carries only num_turns. A pinned ancestor
    # segment can therefore replay the same event without the child's ID.
    if payload.get('type') != 'thread_rolled_back' or payload.get('thread_id', thread_id) != thread_id:
        return 0
    count = payload.get('num_turns')
    return count if type(count) is int and 0 < count <= 0xffffffff else 0


def _live_rollout_activity(raw, thread_id):
    """채팅 기록 끝에서 원본 상태가 뒤처졌는지 확인할 사건만 추린다."""
    markers = (b'"task_started"', b'"task_complete"', b'"turn_aborted"', b'"item_completed"', b'"thread_rolled_back"')
    inputs = ('UserMessage', 'userMessage', 'SteeringUserMessage', 'steeringUserMessage')
    activity, started = {}, None
    turn_starts, starts_after_rollback = [], None
    for record in _records(line for line in raw.splitlines() if any(marker in line for marker in markers)):
        payload = record.get('payload')
        if record.get('type') != 'event_msg' or not isinstance(payload, dict):
            continue
        kind = payload.get('type')
        if payload.get('thread_id', thread_id) != thread_id:
            if kind == 'task_started':
                started = None
            continue
        if kind == 'task_started':
            turn = payload.get('turn_id')
            if isinstance(turn, str) and turn:
                started = turn
                turn_starts.append(turn)
                if starts_after_rollback is not None:
                    starts_after_rollback.add(turn)
                activity.pop(turn, None)
                activity[turn] = {'started': True}
            continue
        if count := _rollback_turn_count(payload, thread_id):
            # 잘린 꼬리에서 제거 대상의 시작을 모두 확인하지 못하면 이전 단서를 보류한다.
            removed = turn_starts[-count:] if count <= len(turn_starts) else tuple(activity)
            for turn in removed:
                activity.pop(turn, None)
            del turn_starts[-count:]
            started, starts_after_rollback = None, set()
            continue
        turn = payload.get('turn_id') or started
        if (not isinstance(turn, str) or not turn
                or starts_after_rollback is not None and turn not in starts_after_rollback):
            continue
        if kind in ('task_complete', 'turn_aborted'):
            evidence = activity.pop(turn, {})
            evidence['status'] = 'completed' if kind == 'task_complete' else 'interrupted'
            activity[turn] = evidence
        elif kind == 'item_completed' and payload.get('thread_id') == thread_id and payload.get('turn_id') == turn:
            item = payload.get('item')
            if (isinstance(item, dict) and item.get('type') in ('AgentMessage', 'agentMessage', *inputs)
                    and isinstance(item.get('id'), str) and item['id']):
                evidence = activity.pop(turn, {})
                evidence['message'] = item['id']
                if item['type'] in inputs:
                    # 마지막 답변이 저장된 뒤에도 앞선 발송 기록의 누락을 확인한다.
                    evidence.setdefault('userMessages', {})[item['id']] = request_id(item)
                activity[turn] = evidence
    return activity


class _RolloutClocks:
    """Accumulate native timestamp evidence as each history record is decoded."""

    def __init__(self, thread_id, *, include_labels=False):
        self.thread_id = thread_id
        self.include_labels = include_labels
        self.turn_id = None
        self.times = {}
        self.completed_turns = {}
        self.labels = {}

    def remove_turns(self, removed):
        self.turn_id = None
        self.times = {key: value for key, value in self.times.items() if key[0] not in removed}
        for turn in removed:
            self.completed_turns.pop(turn, None)
            self.labels.pop(turn, None)

    def observe(self, record):
        payload = record.get('payload') or {}
        kind = payload.get('type')
        if record.get('type') == 'event_msg' and kind == 'task_started':
            self.turn_id = payload.get('turn_id') if payload.get('thread_id', self.thread_id) == self.thread_id else None
            return
        if self.include_labels and record.get('type') == 'turn_context' and payload.get('thread_id', self.thread_id) == self.thread_id:
            identity = payload.get('turn_id') or self.turn_id
            if isinstance(identity, str) and identity:
                self.labels[identity] = recorded_turn_label(payload)
            return
        if record.get('type') == 'event_msg' and kind in ('task_complete', 'turn_aborted'):
            identity, stamp = payload.get('turn_id') or self.turn_id, record.get('timestamp')
            if payload.get('thread_id', self.thread_id) == self.thread_id and isinstance(identity, str) and identity and stamp is not None:
                self.completed_turns.setdefault(identity, []).append(stamp)
            return
        if record.get('type') == 'response_item' and payload.get('thread_id', self.thread_id) == self.thread_id:
            role = payload.get('role') if kind == 'message' else 'assistant' if kind in ('agent_message', 'agentMessage') else None
            native_kind = {'user': 'userMessage', 'assistant': 'agentMessage'}.get(role)
            key = (payload.get('turn_id') or self.turn_id, payload.get('id'), native_kind, role)
            stamp, source = record.get('timestamp'), 'rollout-response-item'
        elif record.get('type') == 'event_msg' and kind == 'item_completed' and payload.get('thread_id') == self.thread_id:
            item = payload.get('item') or {}
            role = {'AgentMessage': 'assistant', 'UserMessage': 'user'}.get(item.get('type'))
            native_kind = {'user': 'userMessage', 'assistant': 'agentMessage'}.get(role)
            key = (payload.get('turn_id'), item.get('id'), native_kind, role)
            stamp, source = payload.get('completed_at_ms'), 'rollout-item-completed'
            if type(stamp) not in (int, float):
                stamp = record.get('timestamp')
        else:
            return
        if not all(isinstance(value, str) and value for value in key) or stamp is None:
            return
        self.times.setdefault(key, {}).setdefault(source, []).append(stamp)

    def result(self, include_turns=False):
        result = {}
        for key, sources in self.times.items():
            if all(len(values) == 1 for values in sources.values()):
                source = 'rollout-item-completed' if 'rollout-item-completed' in sources else 'rollout-response-item'
                result[key] = (sources[source][0], source)
        if include_turns:
            completed = {identity: values[0] for identity, values in self.completed_turns.items() if len(values) == 1}
            return (result, completed, self.labels) if self.include_labels else (result, completed)
        return result


def rollout_message_times(raw, thread_id, include_turns=False, include_labels=False, *, records=None):
    """Native identities only; text and rollout positions are not clock evidence."""
    clocks = _RolloutClocks(thread_id, include_labels=include_labels)
    if records is None:
        markers = (b'"task_started"', b'"response_item"', b'"item_completed"', b'"task_complete"', b'"turn_aborted"', b'"turn_context"')
        records = _records(line for line in raw.splitlines() if any(marker in line for marker in markers))
    for record in records:
        clocks.observe(record)
    return clocks.result(include_turns)


def apply_rollout_message_times(turns, times):
    rows = {}
    for turn in turns:
        for item in items_array(turn.get('items')):
            role = {'userMessage': 'user', 'agentMessage': 'assistant'}.get(item.get('type'))
            if role and not item.get('_syntheticId'):
                key = (turn.get('turnId'), item.get('id'), item['type'], role)
                rows.setdefault(key, []).append(item)
    for key, items in rows.items():
        if (len(items) == 1 and key in times and
                (items[0].get('timestamp') is None or items[0].get('_timestampSource') == 'rollout-response-item')):
            items[0]['timestamp'], items[0]['_timestampSource'] = times[key]


def request_id(item):
    """Return the bridge submission id attached to a desktop user message."""
    return item.get('clientId') or item.get('clientUserMessageId') or item.get('client_id')


def _match_rollout_user(response, completed):
    """같은 턴에서 바로 이어진 사용자 본문과 수신 이벤트 한 쌍만 연결한다."""
    identifier, client = completed.get('id'), request_id(completed)
    if not isinstance(identifier, str) or not identifier or not isinstance(client, str) or not client:
        return
    # 기록의 response_item과 UserMessage는 서로 다른 ID를 쓴다. 모호한 입력에는
    # 영수증을 붙이지 않고 파일과 표시 원문은 항상 response_item에서 가져온다.
    body, content = response.get('content'), completed.get('content')
    if not isinstance(body, list) or not isinstance(content, list):
        return
    original = [p.get('text') for p in body if isinstance(p, dict) and p.get('type') in ('input_text', 'text')]
    accepted = [p.get('text') for p in content if isinstance(p, dict) and p.get('type') == 'text']
    if (original and len(body) == len(original) and len(content) == len(accepted)
            and all(type(text) is str and text for text in original + accepted) and original == accepted):
        response.update(id=identifier, client_id=client, _syntheticId=False)


def _merge_rollout_questions(items):
    """같은 턴의 비동기 질문만 원본 ID로 합친다. 본문과 완료 이벤트 순서는 보장되지 않는다."""
    questions = {row['id'] for row in items if row.get('_historicalQuestion')}
    if not questions:
        return items
    merged, by_id = [], {}
    for row in items:
        key = row.get('id')
        if row.get('type') != 'agentMessage' or row.get('_syntheticId') or key not in questions:
            merged.append(row)
            continue
        if key not in by_id:
            by_id[key] = row
            merged.append(row)
        else:
            previous = by_id[key]
            text, old_text = row.get('text'), previous.get('text')
            if (isinstance(text, str) and text.strip()
                    and (not row.get('_historicalQuestion') or not isinstance(old_text, str) or not old_text.strip())):
                previous.update(row)
        if not by_id[key].get('phase'):
            by_id[key]['phase'] = 'final_answer'
    return merged


def items_array(items):
    if isinstance(items, list):
        return items
    if isinstance(items, dict):
        entities = items.get("entitiesByKey", {})
        if entities:
            return [entities[e["value"]] for island in items.get("islands", []) for e in island.get("entries", []) if e.get("value") in entities]
        return list(items.get("items", []))
    return []


def persisted_submission_ids(state, thread_id):
    """Positive receipt evidence from saved native history, never prepared UI turns."""
    if not state or state.get('id') != thread_id:
        return set()
    identifiers = list(state.get('persistedUserMessageIds', []))
    for turn in state.get('turns', []):
        if not turn.get('turnId'):
            continue
        for item in items_array(turn.get('items')):
            if item.get('type') == 'userMessage':
                identifiers.append(item.get('clientId') or item.get('client_id'))
    result = set()
    for identifier in identifiers:
        if not isinstance(identifier, str):
            continue
        try:
            if str(uuid.UUID(identifier)) == identifier:
                result.add(identifier)
        except ValueError:
            pass
    return result


def native_patch_counts(diff):
    """File headers are metadata only before a hunk; hunk text can start +++/---."""
    added = removed = 0
    in_hunk = False
    unified = diff.startswith(('diff --git ', '--- ', '+++ '))
    for line in diff.splitlines():
        if line.startswith('@@'):
            in_hunk = True
            continue
        if line.startswith('diff --git '):
            in_hunk = False
            unified = True
            continue
        if unified and not in_hunk:
            continue
        added += line.startswith('+')
        removed += line.startswith('-')
    return added, removed


def native_file_changes(items):
    """Keep native patch evidence separate from tool prose and workspace state."""
    files, seen = {}, set()
    for item in items:
        if item.get('type') not in ('fileChange', 'FileChange') or item.get('status') in ('failed', 'declined', 'inProgress'):
            continue
        identity = item.get('id')
        if identity and identity in seen:
            continue
        if identity:
            seen.add(identity)
        changes = item.get('changes') or []
        if isinstance(changes, dict):
            changes = [dict(change, path=path) for path, change in changes.items() if isinstance(change, dict)]
        for change in changes:
            if not isinstance(change, dict) or not isinstance(change.get('path'), str):
                continue
            kind = change.get('kind')
            operation = kind.get('type') if isinstance(kind, dict) else change.get('type')
            diff = change.get('diff', change.get('unified_diff', ''))
            content_diff = not diff and operation in ('add', 'delete') and isinstance(change.get('content'), str)
            if content_diff:
                prefix = '+' if operation == 'add' else '-'
                diff = '\n'.join(prefix + line for line in change['content'].splitlines())
            if not isinstance(diff, str):
                continue
            path = change['path']
            entry = files.setdefault(path, {'path': path, 'added': 0, 'removed': 0, 'diff': ''})
            if operation == 'add':
                entry['created'] = True
            elif operation == 'delete':
                entry.pop('created', None)
            if content_diff:
                lines = len(change['content'].splitlines())
                added, removed = (lines, 0) if operation == 'add' else (0, lines)
            else:
                added, removed = native_patch_counts(diff)
            entry['added'] += added
            entry['removed'] += removed
            entry['diff'] += ('\n' if entry['diff'] else '') + diff
    return list(files.values())


def _git_diff_path(value):
    if not value.startswith('"'):
        return value
    try:
        return json.loads(value)
    except ValueError:
        # Git core.quotePath는 UTF-8의 각 바이트를 세 자리 8진수로 이스케이프한다.
        import codecs
        if not re.fullmatch(r'"(?:[^"\\]|\\(?:[abfnrtv"\\]|[0-3][0-7]{2}))*"', value):
            return None
        try:
            return codecs.escape_decode(value[1:-1].encode('utf-8'))[0].decode('utf-8')
        except UnicodeError:
            return None


def native_diff_file_changes(diff):
    if not isinstance(diff, str) or not diff.startswith('diff --git '):
        return []
    changes = []
    for section in re.split(r'(?=^diff --git )', diff, flags=re.MULTILINE):
        if not section:
            continue
        hunk = section.find('\n@@ ')
        header = section[:hunk] if hunk >= 0 else section
        target = re.search(r'^\+\+\+ ([^\t\r\n]+)', header, re.MULTILINE)
        original = re.search(r'^--- ([^\t\r\n]+)', header, re.MULTILINE)
        source = target if target and target.group(1) != '/dev/null' else original
        # rename to에는 a/ 또는 b/ 접두사가 없다. 파일명의 공백도 보존한다.
        match = source or re.search(r'^rename to ([^\r\n]+)', header, re.MULTILINE)
        path = _git_diff_path(match.group(1)) if match else None
        if path:
            change = {'path': path[2:] if source and path.startswith(('a/', 'b/')) else path, 'diff': section}
            if (original and original.group(1) == '/dev/null') or re.search(r'^new file mode \d+$', section, re.MULTILINE):
                change['type'] = 'add'
            changes.append(change)
    return native_file_changes([{'type': 'fileChange', 'changes': changes}])


def native_turn_file_changes(turn):
    if '_nativeFileChanges' in turn:
        return turn['_nativeFileChanges']
    return native_diff_file_changes(turn.get('diff')) or native_file_changes(items_array(turn.get('items', [])))


class StoreUnavailable(RuntimeError):
    pass


class StoreMissing(StoreUnavailable):
    """A legacy installation may not have a native session database yet."""


def _retained_index_module():
    # SSH source injection supplies the same module without installing Bridge remotely.
    module = globals().get('_bridge_index_archive')
    if module is None:
        from bridge.features.sessions import index_archive
        module = index_archive
    return module


class SessionStore:
    DESKTOP_ORIGINATORS = ('Codex Desktop', 'codex_work_desktop', 'codex_mobile_bridge')
    CLI_ORIGINATORS = ('codex-tui', 'codex_cli_rs', 'codex_exec', 'codex-mobile-bridge-cli',
                       'codex_mobile_bridge_wsl', 'codex_mobile_bridge')

    def __init__(self, codex_home, source='all', *, compact_history=False, read_stats=None):
        if source not in ('all', 'desktop', 'cli', 'ide'):
            raise ValueError('알 수 없는 세션 소스')
        self.source = source
        self.compact_history = compact_history
        self.read_stats = read_stats
        self.home = Path(codex_home).resolve()
        self.history_cache = OrderedDict()
        self.input_time_cache = OrderedDict()
        self.history_lock = threading.Lock()
        self.cli_inputs_lock = threading.Lock()
        self.cli_inputs_cache = None

    def _cli_inputs(self, query=''):
        """CLI resume labels/search, without changing saved titles or ownership."""
        if self.source != 'cli': return {}, set()
        path = self.home/'history.jsonl'
        try:
            st = path.stat()
            signature = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, query)
        except OSError:
            return {}, set()
        with self.cli_inputs_lock:
            if self.cli_inputs_cache and self.cli_inputs_cache[0] == signature:
                return self.cli_inputs_cache[1:]
            latest, matches = {}, set()
            needle = query.casefold()
            try:
                with path.open(encoding='utf-8', errors='replace') as stream:
                    for line in stream:
                        try: record = json.loads(line)
                        except ValueError: continue
                        if not isinstance(record, dict): continue
                        identifier, text = record.get('session_id'), record.get('text')
                        if not isinstance(identifier, str) or not isinstance(text, str) or not text.strip(): continue
                        latest[identifier] = ' '.join(text.split())[:200]
                        if needle and needle in text.casefold(): matches.add(identifier)
            except OSError:
                return {}, set()
            self.cli_inputs_cache = (signature, latest, matches)
            return latest, matches

    def _owner_filter(self, columns):
        if self.source == 'all':
            return self._user_origin_filter(columns)
        return self._source_filter(columns, self.source)

    def _matches(self, row):
        origin = self._origin(row)
        if self.source == 'all':
            return origin in ('desktop', 'cli', 'ide')
        if self.source == 'cli':
            return (origin == 'cli' or row.get('originator') in self.CLI_ORIGINATORS or
                    (row.get('originator') is None and row.get('source') == 'cli'))
        return origin == self.source

    @contextmanager
    def _connect(self):
        database = None
        try:
            databases = sorted(self.home.glob("state_*.sqlite"), key=lambda p: p.stat().st_mtime, reverse=True)
            if not databases:
                raise StoreMissing("Codex 채팅 데이터베이스를 일시적으로 사용할 수 없습니다. 데스크톱 Codex를 열고 다시 시도하세요.")
            database = databases[0]
            with ExitStack() as stack:
                target = database
                wal = Path(str(database) + '-wal')
                with database.open('rb') as source:
                    wal_mode = source.read(20)[18:20] == b'\x02\x02'
                if wal_mode and not wal.exists():
                    # macOS SQLite can fail on a read-only WAL database with no
                    # sidecars. Read a stable, private copy; never initialize or
                    # mark the live database immutable, which would miss WAL data.
                    def fingerprint():
                        stat = database.stat()
                        return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns
                    before = fingerprint()
                    folder = stack.enter_context(tempfile.TemporaryDirectory(prefix='codex-mobile-history-'))
                    target = Path(folder) / 'history.sqlite'
                    if wal.exists():
                        raise StoreUnavailable("Codex가 채팅 데이터베이스를 업데이트 중입니다. 잠시 후 다시 시도해 주세요.")
                    shutil.copyfile(database, target)
                    if wal.exists() or fingerprint() != before:
                        raise StoreUnavailable("Codex가 채팅 데이터베이스를 업데이트 중입니다. 잠시 후 다시 시도해 주세요.")
                mode = 'ro' if target == database else 'rw'
                conn = stack.enter_context(closing(sqlite3.connect(target.as_uri() + '?mode=' + mode, uri=True, timeout=3)))
                conn.row_factory = sqlite3.Row
                yield conn
        except (OSError, sqlite3.Error) as exc:
            logging.getLogger(__name__).warning('Session database read failed: database=%s sqlite=%s wal=%s shm=%s error=%s',
                database, getattr(exc, 'sqlite_errorname', type(exc).__name__),
                bool(database and Path(str(database) + '-wal').exists()),
                bool(database and Path(str(database) + '-shm').exists()), exc)
            raise StoreUnavailable("지금은 Codex 채팅 데이터베이스를 읽을 수 없습니다. 잠시 다시 시도하거나 데스크톱 Codex를 다시 열어보세요.") from exc

    def native_project_roots(self):
        """현재 Codex DB의 로컬 루트와 프로젝트당 전체 루트 수를 읽는다."""
        with self._connect() as conn:
            tables = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('projects', 'project_roots')")}
            if tables != {'projects', 'project_roots'}:
                return []
            projects = []
            for row in conn.execute('SELECT p.id, p.name, roots.path, COUNT(*) OVER (PARTITION BY p.id) AS root_count '
                                    'FROM project_roots AS roots '
                                    'JOIN projects AS p ON p.id = roots.project_id'):
                path = row['path']
                if not isinstance(path, str) or not os.path.isabs(path) or '\x00' in path:
                    continue
                # Windows의 로컬 폴더 확인이 관련 없는 네트워크 경로에 접근하면 안 된다.
                if os.name == 'nt':
                    windows_path = path.replace('\\', '/')
                    if re.match(r'^//\?/[A-Za-z]:/', windows_path):
                        path = path[4:]
                    elif windows_path.startswith('//'):
                        continue
                projects.append({'id': row['id'], 'name': row['name'], 'cwd': path, 'rootCount': row['root_count']})
            return projects

    def native_projects_at(self, cwd):
        """읽기 전용으로 현재 Codex DB의 프로젝트 등록 경로를 확인한다."""
        canonical = os.path.normcase(os.path.realpath(cwd))
        projects = {row['id']: {'id': row['id'], 'name': row['name']} for row in self.native_project_roots()
                    if os.path.normcase(os.path.realpath(row['cwd'])) == canonical}
        return list(projects.values())

    def list(self, query="", limit=100, offset=0, archived=False, source='all', pinned_ids=(), exclude_sources=(),
             transfer=False, project_roots=False, project_scope=False):
        if source not in ('all', 'desktop', 'cli', 'ide'):
            raise ValueError('지원되지 않는 세션 소스')
        labels, matches = self._cli_inputs(query)
        with self._connect() as conn:
            columns = {r[1] for r in conn.execute("PRAGMA table_info(threads)")}
            fields = [name for name in ("id", "name", "title", "cwd", "updated_at", "updated_at_ms", "recency_at", "recency_at_ms", "model_provider", "model", "originator", "source", "thread_source", "archived", "is_pinned", "project_id", "attached_thread_parent_id", "rollout_path") if name in columns]
            where = ["archived = ?"]
            params = [int(archived)]
            where.append(self._user_origin_filter(columns))
            # The selected source narrows the otherwise shared user inventory.
            if self.source != 'all':
                where[-1] = self._owner_filter(columns)
            if "thread_source" in columns:
                where.append("COALESCE(thread_source, '') != 'subagent'")
            if "source" in columns:
                where.append("COALESCE(source, '') NOT LIKE '%\"subagent\"%'")
            if source != 'all':
                where.append(self._source_filter(columns, source))
            for excluded in exclude_sources:
                if excluded not in ('desktop', 'cli', 'ide'):
                    raise ValueError('지원되지 않는 세션 소스')
                where.append('NOT (' + self._source_filter(columns, excluded) + ')')
            if 'attached_thread_parent_id' in columns:
                # Only the native attachment relation hides a child. A normal
                # fork remains a root; a missing/out-of-scope parent must not
                # make its child disappear from the registered configuration.
                parent_filter = self._owner_filter(columns)
                for excluded in exclude_sources:
                    parent_filter += ' AND NOT (' + self._source_filter(columns, excluded) + ')'
                parent_filter = re.sub(r'\b(' + '|'.join(re.escape(name) for name in columns) + r')\b',
                                       lambda match: 'parent.' + match.group(), parent_filter)
                where.append("(attached_thread_parent_id IS NULL OR attached_thread_parent_id = '' OR NOT EXISTS "
                             '(SELECT 1 FROM threads AS parent WHERE parent.id = threads.attached_thread_parent_id AND ' + parent_filter + '))')
            if query:
                search_fields = [name for name in ("name", "title", "cwd") if name in columns]
                # History can contain many matching IDs; a read-only function
                # avoids SQLite's placeholder limit, before sorting/pagination.
                conn.create_function('bridge_cli_input_match', 1, lambda identifier: identifier in matches)
                where.append("(" + " OR ".join([name + " LIKE ?" for name in search_fields] + ['bridge_cli_input_match(id)']) + ")")
                params += ["%" + query + "%"] * len(search_fields)
            recency = "COALESCE(recency_at_ms, recency_at * 1000, updated_at * 1000)" if "recency_at_ms" in columns else "COALESCE(recency_at, updated_at)" if "recency_at" in columns else "updated_at"
            pinned = set(pinned_ids)
            if pinned:
                conn.create_function('bridge_session_pinned', 1, lambda identifier: int(identifier in pinned))
            priority = 'bridge_session_pinned(id) DESC, ' if pinned else ''
            rows = conn.execute("SELECT " + ",".join(fields) + " FROM threads WHERE " + " AND ".join(where) + " ORDER BY " + priority + recency + " DESC, id DESC LIMIT ? OFFSET ?", params + [limit, offset]).fetchall()
            result = []
            native_projects = None
            project_tables = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('projects', 'project_roots')")}
            root_projects = {}
            if 'project_id' in columns and 'projects' in project_tables:
                identifiers = list({row['project_id'] for row in rows if row['project_id']})
                native_projects = {row['id']: dict(row) for row in conn.execute(
                    'SELECT id,name FROM projects WHERE id IN (' + ','.join('?' for _ in identifiers) + ')', identifiers)} if identifiers else {}
            if project_roots and {'projects', 'project_roots'} <= project_tables and 'cwd' in columns:
                directories = {project_root_key(row['cwd']) for row in rows if row['cwd'] and
                               ('project_id' not in columns or not row['project_id'])}
                if directories:
                    conn.create_function('bridge_list_directory', 1, lambda path: project_root_key(path) in directories)
                    for project in conn.execute('SELECT roots.path, p.id, p.name FROM project_roots AS roots '
                                                'JOIN projects AS p ON p.id = roots.project_id '
                                                'WHERE bridge_list_directory(roots.path)'):
                        root_projects.setdefault(project_root_key(project['path']), []).append(
                            {'id': project['id'], 'name': project['name']})
            for row in rows:
                item = dict(row)
                rollout_path = item.pop('rollout_path', None)
                if transfer:
                    try:
                        path = Path(rollout_path).resolve(strict=True)
                        if self._rollout_in_home(path):
                            item['sourceBytes'] = path.stat().st_size
                            item['sourceHome'] = str(self.home.resolve())
                    except (OSError, TypeError, ValueError):
                        pass
                else:
                    item['lastUserInputAt'] = self.last_user_input(rollout_path, item['id'])
                if native_projects is not None:
                    item['_nativeProject'] = native_projects.get(item.get('project_id'))
                    if project_scope and item['_nativeProject'] is not None:
                        item['_nativeProjectHome'] = str(self.home)
                if root_projects and not item.get('project_id'):
                    candidates = root_projects.get(project_root_key(item.get('cwd')))
                    if candidates:
                        item['_nativeRootProjects'] = candidates
                origin = self._origin(item)
                if self.source == 'cli' and self._matches(item):
                    origin = 'cli'
                item['origin'] = origin
                if item.get('attached_thread_parent_id'):
                    item['attachedParentId'] = item['attached_thread_parent_id']
                    item['orphanedSideChat'] = True
                if self.source == 'cli':
                    item['display_title'] = item.get('name') or labels.get(item['id']) or item.get('title')
                result.append(item)
            return result

    def last_user_input(self, path, thread_id):
        """Read native input events backwards, independently of activity/mtime."""
        if not isinstance(path, str) or not path:
            return None
        try:
            resolved = Path(path).resolve()
            if not self._rollout_in_home(resolved):
                return None
            with resolved.open('rb') as stream:
                before = os.fstat(stream.fileno())
                identity = (str(resolved), thread_id, before.st_dev, before.st_ino,
                            before.st_size, before.st_mtime_ns, before.st_ctime_ns)
                with self.history_lock:
                    if identity in self.input_time_cache:
                        self.input_time_cache.move_to_end(identity)
                        return self.input_time_cache[identity]
                value = None
                for _, line in _reverse_matching_lines(stream, before.st_size, (b'"user_message"', b'"item_completed"')):
                    try:
                        event = json.loads(line)
                    except (ValueError, UnicodeError):
                        continue
                    payload = event.get('payload')
                    if event.get('type') != 'event_msg' or not isinstance(payload, dict) or payload.get('thread_id', thread_id) != thread_id:
                        continue
                    if payload.get('type') == 'user_message':
                        value = event.get('timestamp')
                        break
                    if payload.get('type') == 'item_completed' and (payload.get('item') or {}).get('type') == 'UserMessage':
                        value = payload.get('completed_at_ms', event.get('timestamp'))
                        break
                after = os.fstat(stream.fileno())
                if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                        after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                    return None
            with self.history_lock:
                self.input_time_cache[identity] = value
                while len(self.input_time_cache) > 512:
                    self.input_time_cache.popitem(last=False)
            return value
        except OSError:
            return None

    def available_sources(self):
        """Original sources across the complete visible inventory, independent of list filters."""
        with self._connect() as conn:
            columns = {r[1] for r in conn.execute("PRAGMA table_info(threads)")}
            where = [self._owner_filter(columns)]
            if 'thread_source' in columns:
                where.append("COALESCE(thread_source, '') != 'subagent'")
            if 'source' in columns:
                where.append("COALESCE(source, '') NOT LIKE '%\"subagent\"%'")
            fields = [name for name in ('originator', 'source', 'thread_source') if name in columns]
            if not fields:
                return []
            rows = conn.execute('SELECT DISTINCT ' + ','.join(fields) + ' FROM threads WHERE ' + ' AND '.join(where)).fetchall()
            return sorted({self._origin(dict(row)) for row in rows})

    @classmethod
    def _native_cli_filter(cls, columns):
        if not {'thread_source', 'originator'} <= columns:
            return '0'
        origins = ','.join(repr(origin) for origin in cls.DESKTOP_ORIGINATORS)
        return "(COALESCE(thread_source, '') = 'cli' AND COALESCE(originator, '') IN (" + origins + '))'

    def _source_filter(self, columns, source):
        if source == 'ide':
            return "COALESCE(originator, '') = 'codex_vscode'" if 'originator' in columns else '0'
        if source == 'desktop':
            originators = "originator IN ('Codex Desktop', 'codex_work_desktop', 'codex_mobile_bridge')" if 'originator' in columns else '0'
            legacy = "(originator IS NULL AND source = 'vscode')" if 'originator' in columns and 'source' in columns else "source = 'vscode'" if 'source' in columns else '0'
            return '(' + originators + ' OR ' + legacy + ') AND NOT ' + self._native_cli_filter(columns)
        origins = self.CLI_ORIGINATORS if self.source == 'cli' else tuple(
            origin for origin in self.CLI_ORIGINATORS if origin != 'codex_mobile_bridge')
        originators = 'originator IN (' + ','.join(repr(origin) for origin in origins) + ')' if 'originator' in columns else '0'
        legacy = "(originator IS NULL AND source = 'cli')" if 'originator' in columns and 'source' in columns else "source = 'cli'" if 'source' in columns else '0'
        return '(' + originators + ' OR ' + legacy + ' OR ' + self._native_cli_filter(columns) + ')'

    @staticmethod
    def _user_origin_filter(columns):
        if 'originator' in columns:
            recognized = "originator IN ('Codex Desktop', 'codex_work_desktop', 'codex_mobile_bridge', 'codex-tui', 'codex_cli_rs', 'codex_exec', 'codex-mobile-bridge-cli', 'codex_mobile_bridge_wsl', 'codex_vscode')"
            if 'source' in columns:
                return '(' + recognized + " OR (originator IS NULL AND source IN ('vscode', 'cli')))"
            return recognized
        return "source IN ('vscode', 'cli')" if 'source' in columns else '0'

    @classmethod
    def _origin(cls, row):
        if row.get('thread_source') == 'subagent' or '"subagent"' in (row.get('source') or ''):
            return 'subagent'
        if row.get('originator') == 'codex_vscode':
            return 'ide'
        if row.get('thread_source') == 'cli' and row.get('originator') in cls.DESKTOP_ORIGINATORS:
            return 'cli'
        if row.get('originator') in cls.DESKTOP_ORIGINATORS or (row.get('originator') is None and row.get('source') == 'vscode'):
            return 'desktop'
        if row.get('originator') in cls.CLI_ORIGINATORS or (row.get('originator') is None and row.get('source') == 'cli'):
            return 'cli'
        return 'other'

    def notification_changes(self, since=0):
        """Only metadata changed since discovery; never read rollout history."""
        with self._connect() as conn:
            columns = {r[1] for r in conn.execute('PRAGMA table_info(threads)')}
            clocks = [name + ('' if name.endswith('_ms') else ' * 1000')
                      for name in ('updated_at', 'updated_at_ms', 'recency_at', 'recency_at_ms') if name in columns]
            clock = 'MAX(' + ','.join('COALESCE(' + c + ',0)' for c in clocks) + ',0)'
            owner = self._user_origin_filter(columns)
            if self.source != 'all':
                owner = self._owner_filter(columns)
            filters = [owner, clock + ' >= ?']
            if 'thread_source' in columns:
                filters.append("COALESCE(thread_source, '') != 'subagent'")
            if 'source' in columns:
                filters.append("COALESCE(source, '') NOT LIKE '%\"subagent\"%'")
            return [dict(row) for row in conn.execute('SELECT id, ' + clock +
                    ' AS changed_at FROM threads WHERE ' + ' AND '.join(filters), (since,))]

    def lifecycle_threads(self, root_id=None):
        """Desktop roots and complete attached/agent subtree, using metadata only."""
        with self._connect() as conn:
            columns = {r[1] for r in conn.execute('PRAGMA table_info(threads)')}
            fields = [name for name in ('id', 'originator', 'source', 'thread_source', 'attached_thread_parent_id') if name in columns]
            rows = [dict(row) for row in conn.execute('SELECT ' + ','.join(fields) + ' FROM threads')]
        if root_id is not None:
            if not any(row['id'] == root_id for row in rows):
                raise KeyError('이것을 찾을 수 없습니다 Codex 대화')
            roots = {root_id}
        elif self.source == 'all':
            roots = {row['id'] for row in rows if
                     ('originator' not in columns and row.get('source') != 'cli') or
                     self._origin(row) == 'desktop'}
        else:
            roots = {row['id'] for row in rows if self._matches(row)}
        children = {}
        for row in rows:
            for parent in (self._agent_source(row).get('parent_thread_id'), row.get('attached_thread_parent_id')):
                if isinstance(parent, str) and parent:
                    children.setdefault(parent, []).append(row['id'])
        pending = list(roots)
        while pending:
            for child in children.get(pending.pop(), []):
                if child not in roots:
                    roots.add(child)
                    pending.append(child)
        return [{'id': identifier} for identifier in sorted(roots)]

    def attached_children(self, thread_id):
        """All native children, including archives; no process or owner activation."""
        self.get(thread_id)
        with self._connect() as conn:
            columns = {row[1] for row in conn.execute('PRAGMA table_info(threads)')}
            if 'attached_thread_parent_id' not in columns:
                return []
            fields = [name for name in ('id', 'name', 'title', 'cwd', 'archived', 'updated_at', 'originator', 'source', 'thread_source') if name in columns]
            rows = conn.execute('SELECT ' + ','.join(fields) + ' FROM threads WHERE attached_thread_parent_id = ? ORDER BY updated_at DESC,id DESC', (thread_id,)).fetchall()
            return [dict(row, attachedParentId=thread_id) for row in rows if self._matches(dict(row)) and self._origin(dict(row)) in ('desktop', 'cli', 'ide')]

    def attached_parent(self, thread_id):
        row = self.get(thread_id)
        parent = row.get('attached_thread_parent_id')
        if not parent:
            return None
        try:
            source = self.get(parent)
        except KeyError:
            return {'id': parent, 'available': False}
        return {'id': parent, 'available': True, **chat_title_fields(source.get('name') or source.get('title'), '이름없는 채팅')}

    def existing_ids(self, identifiers):
        """Metadata receipts for an already authorized lifecycle scope."""
        identifiers = tuple(set(identifiers))
        if not identifiers:
            return set()
        with self._connect() as conn:
            return {row['id'] for row in conn.execute('SELECT id FROM threads WHERE id IN (' +
                    ','.join('?' for _ in identifiers) + ')', identifiers)}

    def archive_flags(self, thread_id):
        """Complete archive metadata for one authorized root and its descendants."""
        self.get(thread_id)
        identifiers = {row['id'] for row in self.lifecycle_threads(root_id=thread_id)}
        with self._connect() as conn:
            flags = {row['id']: bool(row['archived']) for row in conn.execute('SELECT id, archived FROM threads')
                     if row['id'] in identifiers}
        if flags.keys() != identifiers:
            raise StoreUnavailable("이 채팅 및 해당 하위 에이전트의 보관 상태를 완전히 확인할 수 없습니다.")
        return flags

    def recencies(self, identifiers):
        if not identifiers:
            return {}
        with self._connect() as conn:
            columns = {r[1] for r in conn.execute('PRAGMA table_info(threads)')}
            fields = [name for name in ('recency_at_ms', 'recency_at', 'updated_at_ms', 'updated_at') if name in columns]
            rows = conn.execute('SELECT id,' + ','.join(fields) + ' FROM threads WHERE id IN (' + ','.join('?' for _ in identifiers) + ')', identifiers)
            return {r['id']: next((r[k] * (1 if k.endswith('_ms') else 1000) for k in fields if r[k]), 0) for r in rows}

    def get(self, thread_id):
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM threads WHERE id = ?", (thread_id,)).fetchone()
            if not row:
                raise KeyError("이것을 찾을 수 없습니다 Codex 대화")
            result = dict(row)
            origin = self._origin(result)
            if origin not in ('desktop', 'cli', 'ide'):
                raise KeyError("접근 불가 Codex 대화")
            if not self._matches(result):
                raise KeyError("접근 불가 Codex 대화")
            if self.source == 'cli':
                origin = 'cli'
                labels, _ = self._cli_inputs()
                result['display_title'] = result.get('name') or labels.get(thread_id) or result.get('title')
            result['origin'] = origin
            return result

    def _rollout_in_home(self, resolved):
        for base in (self.home / 'sessions', self.home / 'archived_sessions'):
            root = base.resolve()
            if root in resolved.parents:
                return True
            if os.name == 'nt':
                # Native Windows metadata may use \\?\ paths while CODEX_HOME
                # uses a drive path. Compare actual directories only in that case.
                for parent in resolved.parents:
                    try:
                        if root.samefile(parent):
                            return True
                    except OSError:
                        continue
        return False

    def discovery_diagnostics(self, thread_id=None):
        """Return aggregate source and read status, never chat content or private paths."""
        with self._connect() as conn:
            columns = {r[1] for r in conn.execute('PRAGMA table_info(threads)')}
            fields = [name for name in ('id', 'originator', 'source', 'thread_source', 'archived', 'rollout_path') if name in columns]
            rows = [dict(row) for row in conn.execute('SELECT ' + ','.join(fields) + ' FROM threads')]
        counts = {'desktop': 0, 'cli': 0, 'ide': 0, 'other': 0, 'subagent': 0, 'visible': 0, 'archived': 0}
        target = None
        for row in rows:
            origin = self._origin(row)
            counts[origin] += 1
            if row.get('archived'):
                counts['archived'] += 1
            elif origin in ('desktop', 'cli', 'ide'):
                counts['visible'] += 1
            if thread_id is not None and row['id'] == thread_id:
                target = row
        result = {'status': 'ok', 'phase': 'discovery', 'homeSource': 'provided', 'counts': counts,
                  'schema': {'originator': 'originator' in columns, 'source': 'source' in columns,
                             'threadSource': 'thread_source' in columns, 'rolloutPath': 'rollout_path' in columns}}
        if thread_id is not None:
            if target is None:
                result['target'] = {'found': False, 'origin': None, 'archived': None,
                                    'reason': 'missing', 'read': 'unavailable'}
            else:
                origin = self._origin(target)
                reason = 'subagent' if origin == 'subagent' else 'unsupported_origin' if origin == 'other' else 'readable'
                if reason == 'readable':
                    path = target.get('rollout_path')
                    if not path:
                        reason = 'rollout_missing'
                    else:
                        resolved = Path(path).resolve()
                        if not self._rollout_in_home(resolved):
                            reason = 'rollout_outside_home'
                        elif not resolved.is_file():
                            reason = 'rollout_missing'
                        else:
                            try:
                                with resolved.open('rb') as stream:
                                    stream.read(1)
                            except OSError:
                                reason = 'rollout_unreadable'
                result['target'] = {'found': True, 'origin': origin, 'archived': bool(target.get('archived')), 'reason': reason,
                                    'read': 'ready' if reason == 'readable' else 'unavailable'}
        return result

    @staticmethod
    def _recent_range(path, turn_limit, end=None):
        """Pin the byte range covering the requested complete turns."""
        segment, complete, starts, _ = SessionStore._rollout_range(path, turn_limit, end)
        return segment, complete, starts

    @staticmethod
    def _rollout_range(path, turn_limit, end, *, thread_id=None, excluded=0, parent_stamp=None):
        with path.open('rb') as stream:
            stat = os.fstat(stream.fileno())
            if parent_stamp is not None:
                # Validate the selected parent before interpreting its saved offset.
                _check_rollout_prefix(parent_stamp, stat)
            position = stat.st_size
            if end is not None:
                if not 0 <= end <= position:
                    raise ValueError('聊天历史分界点无效')
                if end:
                    stream.seek(end - 1)
                    if stream.read(1) != b'\n':
                        if parent_stamp is not None:
                            _check_rollout_prefix(stat, os.fstat(stream.fileno()))
                        raise ValueError('聊天历史分界点不在记录边界')
                position = end
            if turn_limit is None:
                return (path, stat, 0, position), True, 0, 0
            starts, offset = 0, 0
            markers = (b'"task_started"', b'"thread_rolled_back"')
            for start, line in _reverse_matching_lines(stream, position, markers, split_cr=True):
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                payload = record.get('payload')
                if record.get('type') != 'event_msg' or not isinstance(payload, dict):
                    continue
                if count := _rollback_turn_count(payload, thread_id):
                    excluded += count
                elif payload.get('type') == 'task_started':
                    # 요청한 과거 기록 개수에는 되돌린 턴을 포함하지 않는다.
                    if excluded:
                        excluded -= 1
                    else:
                        starts += 1
                        if starts >= turn_limit:
                            offset = start
                            break
            return (path, stat, offset, position), offset == 0, starts, excluded

    @staticmethod
    def _segment_header(path, stamp):
        with _open_index_segment(path, stamp) as stream:
            line = stream.readline(1024 * 1024 if path.suffix == '.zst' else min(stamp.st_size, 1024 * 1024))
        try:
            record = json.loads(line)
        except (ValueError, UnicodeError):
            return {}
        payload = record.get('payload') if isinstance(record, dict) and record.get('type') == 'session_meta' else None
        return payload if isinstance(payload, dict) else {}

    def _history_tail(self, path, thread_id, limit):
        # An edit starts a new physical segment of the same logical thread.
        # Only the parent's records before the recorded byte boundary survive.
        parts, seen, end, excluded = [], set(), None, 0
        parent_stamp = None
        while True:
            segment, complete, starts, excluded = self._rollout_range(
                path, limit, end, thread_id=thread_id, excluded=excluded, parent_stamp=parent_stamp)
            parts.append(segment)
            if not complete:
                break
            header = self._segment_header(path, segment[1])
            base = header.get('history_base')
            if not base:
                break
            parent = base.get('thread_id') if isinstance(base, dict) else None
            if (not isinstance(thread_id, str) or not re.fullmatch(r'[0-9a-f-]{36}', thread_id)
                    or (header.get('id') != thread_id if not seen else not isinstance(header.get('id'), str)) or not isinstance(parent, str)
                    or not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', parent)
                    or parent in seen or type(base.get('end_byte_offset')) is not int):
                raise ValueError('无法核验聊天历史来源')
            if limit is not None:
                limit -= starts
                if limit <= 0:
                    complete = False
                    break
            seen.add(parent)
            end = base['end_byte_offset']
            if end == 0:
                break
            source = self._parent_rollout(thread_id, parent)
            if source is None:
                complete = False
                break
            path, parent_stamp = source
        parts.reverse()
        return parts, complete

    def _parent_rollout(self, thread_id, parent, *, indexed=False):
        # history_base identifies a physical segment. A fork may retain its
        # source chat's logical id; validate the filename/header instead of
        # assuming that every ancestor was renamed to the child chat.
        matches = []
        for directory in (self.home/'sessions', self.home/'archived_sessions'):
            for path in directory.rglob('rollout-*' + parent + '.jsonl*'):
                archived = indexed and zstd and path.name.endswith('.jsonl.zst')
                if not archived and path.suffix != '.jsonl':
                    continue
                name = path.stem if archived else path.name
                resolved = path.resolve()
                if resolved != path or not self._rollout_in_home(resolved):
                    continue
                stamp = resolved.stat()
                meta = self._segment_header(resolved, stamp)
                logical = meta.get('id')
                if not isinstance(logical, str) or not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', logical):
                    continue
                if meta.get('session_id', logical) != logical:
                    continue
                if (name.endswith('-' + logical + '_' + parent + '.jsonl') or
                        logical == parent and name.endswith('-' + parent + '.jsonl')):
                    matches.append((path, stamp))
        return matches[0] if len(matches) == 1 else None

    def _index_tail(self, conn, rollout, thread_id, stamp, limit, segments, *, metadata=False, seek=None,
                    only_turn=None, locate=None, concurrent=False):
        # Newer rollouts can be branches: their filename supplies the physical
        # index key, while every segment's header identifies the logical chat.
        columns = {row[1] for row in conn.execute('PRAGMA table_info(thread_items)')}
        extras = [name for name in ('item_id', 'item_type', 'started_at_ms', 'completed_at_ms') if name in columns]
        if metadata and not {'item_id', 'item_type'} <= columns:
            return []
        fields = ['thread_id', 'turn_id', *([] if metadata else ['CAST(item_json AS BLOB) AS item_json']), *extras]
        bodies = _HistoryBodies() if self.compact_history and not metadata else None
        item_filter = ("AND item_type IN ('AgentMessage','agentMessage','assistantMessage','UserMessage','userMessage','steeringUserMessage') "
                       if metadata else '')
        segment = thread_id
        size = stamp.st_size
        header = self._segment_header(rollout, stamp)
        if header.get('history_base'):
            segment = rollout.stem.rsplit('_', 1)[-1]
            if not (header.get('id') == thread_id and
                    re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', segment)
                    and rollout.name.endswith('-' + thread_id + '_' + segment + '.jsonl')):
                return None
        # Keep the normal lookahead. While locating a past interval, continue the
        # same reverse cursor through its opening turn instead of restarting at
        # the newest row on every doubling. A hint is never proof of membership.
        # A new read transaction starts the message count again, including
        # when the previous snapshot changed during the scan.
        seek = copy.copy(seek)
        maximum = max(limit, getattr(seek, 'max_rows', INDEX_SEEK_ROWS) + 1) if seek else limit
        matched_turn = None
        rows, seen, end, source = [], set(), None, (rollout, stamp)
        row_budget, byte_budget = CONCURRENT_INTERVAL_ROWS, CONCURRENT_INTERVAL_BYTES
        while segment not in seen:
            seen.add(segment)
            if end is not None and segment == thread_id:
                source = self._parent_rollout(thread_id, segment, indexed=True)
            segments[segment] = (source, size)
            projection = conn.execute('SELECT next_rollout_byte_offset FROM thread_history_projection_state '
                                      'WHERE thread_id=?', (segment,)).fetchone()
            if (end is None and not metadata and projection is not None
                    and type(projection[0]) is int and 0 <= projection[0] < size):
                raise HistoryIndexPending(stamp, segment)
            if projection is None or (end is None and projection[0] != size):
                return None
            # Historical segments may have grown past the edit. Verify the exact
            # excluded turn boundary before taking any rows from that segment.
            if end is not None and not conn.execute(
                    'SELECT 1 FROM thread_turns WHERE thread_id=? AND rollout_ordinal=? AND rollout_byte_offset=?',
                    (segment, end, size)).fetchone():
                return None
            clause = '' if end is None else 'AND rollout_ordinal < ? AND COALESCE(updated_at_ordinal, rollout_ordinal) < ? '
            args = (segment,) if end is None else (segment, end, end)
            if only_turn is not None:
                clause += 'AND turn_id=? '
                args += (only_turn,)
            if locate:
                if not {'item_id', 'item_type'} <= columns:
                    return None
                # Resolve both bounds and read their bodies in one transaction.
                # A range crossing an edit must follow the regular segment walk.
                # A body can be an interior command, invisible to a directory
                # of chat messages and turn boundaries after a watch refresh.
                edges_only = concurrent and not getattr(locate, 'requires_tool_keys', False)
                keys = _interval_keys(conn, segment, edges_only)
                bounds = locate(keys, bool(header.get('history_base')), INDEX_SEEK_ROWS)
                if not bounds:
                    return None
                clause += 'AND rollout_ordinal BETWEEN ? AND ? '
                args += bounds
            if concurrent:
                # Ordinals include events with no item row. Charge actual rows
                # and bytes in this snapshot, also across edited segments.
                size_bytes, count = conn.execute(
                    'SELECT SUM(size), COUNT(*) FROM (SELECT length(CAST(item_json AS BLOB)) AS size '
                    'FROM thread_items WHERE thread_id=? ' + clause + 'LIMIT ?)', (*args, row_budget + 1)).fetchone()
                if count > row_budget or (count and (not size_bytes or size_bytes > byte_budget)):
                    return None
                row_budget -= count
                byte_budget -= size_bytes or 0
            where = 'thread_id=? ' + clause + item_filter
            if metadata:
                cursor = conn.execute('SELECT ' + ', '.join(fields) + ' FROM thread_items WHERE ' + where
                                      + 'ORDER BY rollout_ordinal DESC LIMIT ?', (*args, maximum - len(rows)))
            else:
                cursor = _index_body_rows(conn, fields, where, args, maximum - len(rows))
            raw_size = count = 0
            prior = bodies.size if bodies else 0
            starts = earliest = None
            segment_start = len(rows)
            for row in cursor:
                if metadata:
                    rows.append(row)
                    continue
                # 원문을 목록에 모으면 큰 조회에서 JSON 전체와 해석 결과가 동시에 남는다.
                # 마지막 한 행은 앞쪽 턴이 잘렸는지 판단하는 용도로만 쓴다.
                raw_size += len(row['item_json'] or b'')
                count += 1
                if seek and count % 512 == 0:
                    # Stop a superseded scan early. A simple append still has
                    # the original prefix and does not invalidate older rows.
                    _check_rollout_prefix(stamp, rollout.stat())
                    if getattr(seek, 'progress', None):
                        seek.progress()
                # Decode each body once. SQL json_valid + json_extract rescans even
                # multi-megabyte images, and the limit must count only visible rows.
                hard_limit = len(rows) == maximum - 1
                lookahead = hard_limit or (len(rows) >= limit - 1 and matched_turn is not None
                                           and matched_turn != row['turn_id'])
                if lookahead and not hard_limit and getattr(seek, 'whole_turns', False):
                    # A command from a previous turn can arrive *after* the
                    # requested start. Include its original opening too, or
                    # the late command becomes a spurious middle turn.
                    if starts is None:
                        starts = dict(conn.execute('SELECT turn_id, MIN(rollout_ordinal) FROM thread_items WHERE '
                                                   + where + 'GROUP BY turn_id', args))
                        earliest = min((starts[r['turn_id']] for r in rows[segment_start:]), default=None)
                    if earliest is not None and row['rollout_ordinal'] >= earliest:
                        lookahead = False
                try:
                    item = json.loads(row['item_json'])
                except (ValueError, TypeError):
                    if not lookahead:
                        raise
                    item = None
                if isinstance(item, dict) and item.get('type') in HIDDEN_INDEX_TYPES:
                    continue
                if lookahead:
                    partial = _partial_turns(conn, where, args, rows[segment_start:], row['rollout_ordinal'], starts)
                    rows.append({'turn_id': row['turn_id'], 'partial': partial})
                    break
                if not isinstance(item, dict) or not isinstance(item.get('type'), str):
                    return None
                if seek and matched_turn is None and seek(row['turn_id'], item):
                    matched_turn = row['turn_id']
                if starts and earliest is not None:
                    earliest = min(earliest, starts[row['turn_id']])
                if bodies:
                    bodies.add(item)
                if item['type'] in ('agentMessage', 'assistantMessage', 'userMessage', 'steeringUserMessage') and item.get('timestamp') is None:
                    item.update(_indexed_item_clock(row, item.get('id')))
                if item['type'] == 'CollabAgentToolCall':
                    item = stored_collab_call(item)
                rows.append({'thread_id': row['thread_id'], 'turn_id': row['turn_id'], 'item': item})
            if self.read_stats and not metadata:
                self.read_stats(index_rows=count, index_bytes=raw_size,
                                spill_bytes=bodies.size - prior if bodies else 0,
                                spill_errors=int(bool(bodies and bodies.unavailable)))
            if locate or len(rows) >= maximum or (seek and rows and 'item' not in rows[-1]) or not header.get('history_base'):
                return rows
            base = header['history_base']
            if not isinstance(base, dict):
                return None
            segment, end, size = base.get('thread_id'), base.get('end_ordinal_exclusive'), base.get('end_byte_offset')
            if (not isinstance(segment, str) or not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', segment)
                    or type(end) is not int or type(size) is not int or min(end, size) < 0):
                return None
            if size == 0:
                return rows
            if segment == thread_id:
                header = {}  # Original physical index, possibly already compacted off disk.
            else:
                source = self._parent_rollout(thread_id, segment, indexed=True)
                if source is None:
                    return None
                header = self._segment_header(*source)
        return None

    def history_revision(self, thread_id):
        return self.history_status(thread_id)['revision']

    def history_status(self, thread_id, *, include_usage=False, known_revision=None):
        rollout = Path(self.get(thread_id)['rollout_path']).resolve()
        if not self._rollout_in_home(rollout):
            raise ValueError('会话记录路径不在 Codex 数据目录中')
        try:
            stat = rollout.stat()
        except FileNotFoundError:
            saved = _retained_index_module().pin(self.home, thread_id)
            return {'revision': _retained_history_revision(saved)}
        revision = list(_rollout_revision(stat))
        result = {'revision': revision}
        if include_usage and revision != known_revision:
            result['tokenUsage'] = _last_recorded_usage(_rollout_metadata_tail(rollout, stat), thread_id)
        return result

    def live_rollout_activity(self, thread_id, revision):
        """확인한 로컬 파일 버전의 끝만 읽으며 다른 기록에 접근하지 않는다."""
        rollout = Path(self.get(thread_id)['rollout_path']).resolve()
        if not self._rollout_in_home(rollout):
            raise ValueError('会话记录路径不在 Codex 数据目录中')
        with rollout.open('rb') as stream:
            stat = os.fstat(stream.fileno())
            if list(_rollout_revision(stat)) != revision:
                return None
            offset = max(0, stat.st_size - LIVE_ROLLOUT_BYTES)
            start = max(0, offset - 1)
            stream.seek(start)
            raw = stream.read(stat.st_size - start)
            if list(_rollout_revision(rollout.stat())) != revision:
                return None
        # 끝에서 잘린 줄에는 아직 완전히 게시되지 않은 레코드가 들어 있을 수 있다.
        if not raw.endswith(b'\n'):
            raw = raw.rpartition(b'\n')[0]
        if offset:
            raw = raw.partition(b'\n')[2]
        return _live_rollout_activity(raw, thread_id)

    def transfer_snapshot(self, thread_id):
        """Pin the existing rollout prefix. A later append cannot enter this read."""
        meta = self.get(thread_id)
        path = Path(meta['rollout_path']).resolve()
        if not self._rollout_in_home(path):
            raise ValueError('会话记录路径不在 Codex 数据目录中')
        try:
            stamp = path.stat()
        except FileNotFoundError:
            return {'meta': meta, 'segments': [], 'nativeIndex': _retained_index_module().pin(self.home, thread_id),
                    'warnings': ['原始历史文件已缺失，已读取原生保存记录，较早内容可能不完整']}
        segments, seen, end = [], set(), None
        while True:
            with _open_rollout_prefix(path, stamp) as stream:
                offset = stamp.st_size if end is None else end
                if not 0 <= offset <= stamp.st_size:
                    raise ValueError('聊天历史分界点无效')
                while offset:
                    start = max(0, offset - 65536)
                    stream.seek(start)
                    last_newline = stream.read(offset - start).rfind(b'\n')
                    if last_newline >= 0:
                        offset = start + last_newline + 1
                        break
                    offset = start
                if end is not None and offset != end:
                    raise ValueError('聊天历史分界点不在记录边界')
            segments.append([str(path), *_rollout_revision(stamp), offset])
            header = self._segment_header(path, stamp)
            base = header.get('history_base')
            if not base:
                break
            parent = base.get('thread_id') if isinstance(base, dict) else None
            end = base.get('end_byte_offset') if isinstance(base, dict) else None
            if ((header.get('id') != thread_id if not seen else not isinstance(header.get('id'), str)) or not isinstance(parent, str) or parent in seen
                    or not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', parent)
                    or type(end) is not int or end < 0):
                raise ValueError('无法核验聊天历史来源')
            if end == 0:
                break
            seen.add(parent)
            source = self._parent_rollout(thread_id, parent)
            if source is None:
                return {'meta': {key: meta.get(key) for key in ('name', 'title', 'cwd', 'model', 'model_provider')},
                        'segments': list(reversed(segments)),
                        'warnings': ['较早历史分段暂不可读取，已保留当前可读取部分，记录可能不完整']}
            path, stamp = source
        return {'meta': {key: meta.get(key) for key in ('name', 'title', 'cwd', 'model', 'model_provider')},
                'segments': list(reversed(segments))}

    def transfer_index_turns(self, snapshot):
        yield from _retained_index_module().turns(self.home, snapshot)

    def transfer_index_page(self, thread_id, snapshot, offset=-1):
        self.get(thread_id)
        if snapshot.get('id') != thread_id:
            raise ValueError('聊天历史来源不匹配')
        turn = next(_retained_index_module().turns(self.home, snapshot, after=offset), None)
        return {'turn': turn, 'next': turn['_archiveNextOrdinal'] if turn else snapshot['end']}

    def transfer_page(self, thread_id, meta, segment, offset=0, page_bytes=2 * 1024 * 1024, record_reader=None,
                      join_text=None):
        """Read complete turns from a pinned segment and preserve native row identities."""
        # Older transfers have only four revision fields. The end offset stays last.
        if len(segment) not in (6, 7):
            raise ValueError('聊天记录已改写，请重新准备传输')
        name, *stamp, end = segment
        path = Path(name)
        if not self._rollout_in_home(path) or path.resolve(strict=True) != path:
            raise ValueError('会话记录路径不在 Codex 数据目录中')
        records = []
        with path.open('rb') as stream:
            _verify_history_segment(stream, *stamp, error='聊天记录已改写，请重新准备传输')
            stream.seek(offset)
            while stream.tell() < end:
                position = stream.tell()
                if record_reader:
                    record = record_reader(stream, end)
                else:
                    record = next(_records([stream.readline(end - position)]), {})
                if stream.tell() <= position:
                    raise ValueError('聊天记录已经缩短，请重新准备传输')
                if records and position - offset >= page_bytes:
                    if record.get('type') == 'event_msg' and (record.get('payload') or {}).get('type') == 'task_started':
                        stream.seek(position)
                        break
                if record.get('type') in ('event_msg', 'turn_context', 'response_item'):
                    records.append(record)
            _verify_history_segment(stream, *stamp, error='聊天记录已改写，请重新准备传输')
            next_offset = stream.tell()
        return {'state': self._decode_history(thread_id, meta, records, next_offset == end, join_text=join_text),
                'next': next_offset}

    def history(self, thread_id, turn_limit=None, item_limit=None, *, seek=None):
        started = time.monotonic()
        try:
            return self._read_history(thread_id, turn_limit, item_limit, seek=seek)
        finally:
            if self.read_stats:
                self.read_stats(reads=1, source_ms=round((time.monotonic() - started) * 1000))

    def _read_history(self, thread_id, turn_limit, item_limit, *, seek=None):
        meta = self.get(thread_id)
        path = Path(meta['rollout_path']).resolve()
        if not self._rollout_in_home(path):
            raise ValueError('会话记录路径不在 Codex 数据目录中')
        try:
            start = path.stat()
        except FileNotFoundError:
            index = _retained_index_module()
            snapshot = index.pin(self.home, thread_id)
            bodies = _HistoryBodies() if self.compact_history else None
            count = size = 0

            def decode(raw):
                nonlocal count, size
                count += 1
                size += len(raw.encode('utf-8') if isinstance(raw, str) else raw)
                item = json.loads(raw)
                if bodies and isinstance(item, dict):
                    bodies.add(item)
                return item

            retained = index.history(self.home, meta, snapshot, max(1, int(item_limit or 40)), decode=decode)
            if self.read_stats:
                self.read_stats(index_rows=count, index_bytes=size, spill_bytes=bodies.size if bodies else 0,
                                spill_errors=int(bool(bodies and bodies.unavailable)))
            return {**retained,
                    '_historyRevision': _retained_history_revision(snapshot)}
        if item_limit is None:
            return self._history(thread_id, meta, turn_limit, pinned=start)

        limit = max(1, int(item_limit))
        seek_args = {'seek': seek} if seek else {}
        for reopened in (False, True):
            try:
                indexed = self._indexed_history(thread_id, meta, limit, **seek_args)
            except HistoryIndexPending as pending:
                _check_rollout_identity(start, pending.stamp)
                if getattr(seek, 'allow_prefix', False) and 0 <= time.time_ns() - pending.revision[3] < 2_000_000_000:
                    _check_rollout_identity(pending.stamp, _stat_pinned_rollout(path))
                    raise
                # An index that stays behind must not block the raw reader.
                # Only its original file and chat may supply the fallback.
                current = self._recheck_history_meta(thread_id, meta, path)
                saved = self._history(thread_id, current, turn_limit, pinned=pending.stamp)
                if saved.get('_historyRevision') == pending.revision:
                    return {**saved, '_pendingIndex': pending.segment}
                return saved
            if indexed is not None:
                return indexed
            if reopened:
                if seek:
                    after = _stat_pinned_rollout(path)
                    _check_rollout_prefix(start, after)
                    if after.st_size != start.st_size:
                        raise HistoryRevisionChanged()
                break
            # A growing file or a rewritten seek window permits one fresh
            # transaction. Never combine its rows with the first snapshot.
            latest = _stat_pinned_rollout(path)
            if seek:
                _check_rollout_identity(start, latest)
            growing = latest.st_size > start.st_size and os.path.samestat(start, latest)
            if not (growing or seek and _rollout_revision(latest) != _rollout_revision(start)):
                break
            meta = self._recheck_history_meta(thread_id, meta, path)
            start = latest
        return self._history(thread_id, meta, turn_limit, pinned=start)

    def _recheck_history_meta(self, thread_id, meta, path):
        current = self.get(thread_id)
        if (Path(current['rollout_path']).resolve() != path or
                any(current.get(key) != meta.get(key) for key in ('cwd', 'model_provider', 'origin'))):
            raise HistoryRevisionChanged()
        return current

    def indexed_turns(self, thread_id, *, turn_id=None, locate=None, concurrent=False, resource=False):
        """Read completed turns. Only resource checks may reopen another terminal state."""
        if (turn_id is None) == (locate is None) or (resource and not turn_id):
            raise ValueError('Expected one history selector')
        started = time.monotonic()
        try:
            return self._indexed_history(thread_id, self.get(thread_id), INDEX_SEEK_ROWS, only_turn=turn_id,
                                         locate=locate, concurrent=concurrent, resource=resource)
        finally:
            if self.read_stats:
                self.read_stats(reads=1, source_ms=round((time.monotonic() - started) * 1000))

    def _indexed_history(self, thread_id, meta, item_limit, *, seek=None, only_turn=None, locate=None,
                         concurrent=False, resource=False):
        """Read the native persisted projection, without starting/resuming Codex.

        Internal schema support is optional. Missing/incompatible/empty indexes
        retain the rollout reader. The projection is display history only: it
        cannot establish live status, permissions, pending approvals or ownership.
        """
        # 파일 추가와 색인 반영 사이의 짧은 틈에 전체 원본을 다시 읽지 않는다.
        # 대기 전 트랜잭션을 끝내고 파일이 바뀌면 호출자가 경로를 다시 검증한다.
        for delay in (.025, .090, None):
            try:
                return self._indexed_snapshot(thread_id, meta, item_limit, seek=seek, only_turn=only_turn, locate=locate,
                                              concurrent=concurrent, resource=resource)
            except HistoryIndexPending as pending:
                if delay is None:
                    if only_turn is not None or locate:
                        return None
                    raise
                revision = pending.revision
            time.sleep(delay)
            try:
                current = Path(meta['rollout_path']).stat()
            except OSError:
                return None
            if list(_rollout_revision(current)) != revision:
                return None

    def _history_database(self):
        database = self.home / 'thread_history_1.sqlite'
        with database.open('rb') as stream:
            wal_mode = stream.read(20)[18:20] == b'\x02\x02'
        # Never initialize WAL sidecars in the user's native history store.
        if wal_mode and not all(Path(str(database) + suffix).exists() for suffix in ('-wal', '-shm')):
            raise FileNotFoundError('History database sidecars are unavailable')
        return closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=.2))

    def history_index_ready(self, segment, revision):
        """Probe only the committed offset after a previously observed lag."""
        try:
            with self._history_database() as conn:
                row = conn.execute('SELECT next_rollout_byte_offset FROM thread_history_projection_state '
                                   'WHERE thread_id=?', (segment,)).fetchone()
                return bool(row and row[0] == revision[2])
        except (OSError, sqlite3.Error):
            return False

    def _indexed_snapshot(self, thread_id, meta, item_limit, *, seek, only_turn, locate, concurrent=False, resource=False):
        rollout_stat = None
        try:
            rollout = Path(meta['rollout_path']).resolve()
            if not self._rollout_in_home(rollout):
                return None
            rollout_stat = rollout.stat()
            with self._history_database() as conn:
                conn.row_factory = sqlite3.Row
                conn.execute('BEGIN')
                segments, sources = {}, {}
                columns = {row[1] for row in conn.execute('PRAGMA table_info(thread_turns)')}
                has_offsets = 'rollout_byte_offset' in columns
                rows = self._index_tail(conn, rollout, thread_id, rollout_stat, item_limit + 1, segments,
                                        seek=seek, only_turn=only_turn, locate=locate, concurrent=concurrent)
                if not rows:
                    return None
                more = 'item' not in rows[-1]
                partial = rows.pop()['partial'] if more else {}
                selected = only_turn is not None or locate is not None
                if selected:
                    if more or len({row['thread_id'] for row in rows}) != 1:
                        return None
                    metadata_rows = []
                else:
                    metadata_rows = self._index_tail(conn, rollout, thread_id, rollout_stat,
                                                     100, segments, metadata=True) or []
                turns, headers = {}, {}

                def header_for(row):
                    if row['turn_id'] not in headers:
                        header = conn.execute('SELECT turn_id, status, error_json, started_at, first_user_item_id, '
                                              + ('rollout_byte_offset ' if has_offsets else 'NULL AS rollout_byte_offset ')
                                              + 'FROM thread_turns WHERE thread_id=? AND turn_id=?',
                                              (row['thread_id'], row['turn_id'])).fetchone()
                        if header is None:
                            raise ValueError('Native item has no turn header')
                        source, size = segments[row['thread_id']]
                        if source is not None and type(header['rollout_byte_offset']) is int:
                            sources[row['turn_id']] = (*source, header['rollout_byte_offset'], size)
                        # Native index clocks use Unix seconds, like thread/read.
                        # Normalize here before joining rollout ISO completion times.
                        headers[row['turn_id']] = {'turnId': row['turn_id'], 'status': header['status'],
                                                'turnStartedAtMs': header['started_at'] * 1000 if header['started_at'] else None,
                                                '_firstUserItemId': header['first_user_item_id'],
                                                'error': json.loads(header['error_json']) if header['error_json'] else None,
                                                'items': []}
                    return headers[row['turn_id']]

                # 역순으로 읽은 구간을 원래 대화 순서로 조립한다.
                while rows:
                    row = rows.pop()
                    if row['turn_id'] not in turns:
                        turns[row['turn_id']] = {**header_for(row), 'items': [],
                                                '_itemsComplete': row['turn_id'] not in partial}
                    turns[row['turn_id']]['items'].append(row['item'])
                if partial:
                    # Keep each turn's own item order but place the truncated
                    # openings in the same order as a complete index read.
                    turns = {**{key: turns[key] for key in sorted(partial, key=partial.get)}, **turns}
                if only_turn is not None and list(turns) != [only_turn]:
                    return None
                allowed = INDEXED_RESOURCE_STATUSES if resource and only_turn else ('completed',)
                if selected and any(turn['status'] not in allowed for turn in turns.values()):
                    return None
                metadata_turns = {}
                for row in reversed(metadata_rows):
                    if not isinstance(row['item_id'], str) or not row['item_id']:
                        continue
                    kind = {'AgentMessage': 'agentMessage', 'UserMessage': 'userMessage'}.get(row['item_type'], row['item_type'])
                    role = 'assistant' if kind in ('agentMessage', 'assistantMessage') else 'user'
                    native = header_for(row)
                    turn = metadata_turns.setdefault(row['turn_id'], {
                        'id': row['turn_id'], 'status': native['status'], 'startedAt': native['turnStartedAtMs'],
                        'model': None, 'effort': None, 'messages': []})
                    turn['messages'].append({'id': row['item_id'], 'kind': kind, 'role': role,
                                             **_indexed_item_clock(row, row['item_id'])})
                metadata_keys = {(turn['id'], item['id'], item['kind'])
                                 for turn in metadata_turns.values() for item in turn['messages']}
                # Older body pages already loaded their own native metadata.
                # Keep those fields as well, without expanding the independent
                # adjacent-message query or rereading any additional bodies.
                for native in turns.values():
                    turn = metadata_turns.setdefault(native['turnId'], {
                        'id': native['turnId'], 'status': native['status'], 'startedAt': native['turnStartedAtMs'],
                        'model': None, 'effort': None, 'messages': []})
                    for item in native['items']:
                        kind = item.get('type')
                        if (kind not in ('agentMessage', 'assistantMessage', 'userMessage', 'steeringUserMessage')
                                or not isinstance(item.get('id'), str) or not item['id']):
                            continue
                        if (native['turnId'], item.get('id'), kind) in metadata_keys:
                            continue
                        turn['messages'].append({'kind': kind, 'role': 'assistant' if kind in ('agentMessage', 'assistantMessage') else 'user',
                                                 **{k: item[k] for k in ('id', 'timestamp', '_timestampSource', '_syntheticId') if k in item}})
                for turn in turns.values():
                    calls = {item.get('call_id', item.get('id')) for item in turn['items']
                             if item.get('type') in ('function_call', 'custom_tool_call')}
                    if any(item.get('type') in ('function_call_output', 'custom_tool_call_output')
                           and item.get('call_id') not in calls for item in turn['items']):
                        # Legacy raw items need their call to keep row identities
                        # stable. Fall back to a complete-turn tail at this edge.
                        return None
            message_times, completed_turns, labels, token_usage = self._indexed_message_times(
                thread_id, rollout, rollout_stat, include_usage=True)
            # Only the leaf revision owns the cached labels. Parents can change independently.
            labels = dict(labels)
            by_segment = {}
            for turn_id, (path, stamp, offset, end) in sources.items():
                if 0 <= offset < end:
                    by_segment.setdefault((path, stamp, end), []).append((offset, turn_id))
            # Read an archive in ascending uncompressed offset order. Reopening
            # it per turn would decompress the same prefix hundreds of times.
            for (path, stamp, end), offsets in by_segment.items():
                cache_key = None
                if path.suffix == '.zst' and len(offsets) <= 1024:
                    # Pin the physical file, the edit boundary and each
                    # turn's original offset. Never cache the decoded stream.
                    cache_key = (path, _rollout_revision(stamp), thread_id, ('labels', end, tuple(offsets)))
                    with self.history_lock:
                        cached = self.history_cache.get(cache_key)
                    if cached is not None:
                        if _rollout_revision(path.stat()) != cache_key[1]:
                            return None
                        labels.update(cached)
                        continue
                with _open_index_segment(path, stamp) as stream:
                    recovered = _segment_labels(stream, thread_id, offsets, end, compressed=path.suffix == '.zst')
                labels.update(recovered)
                if cache_key is not None:
                    self._cache_history(cache_key, recovered)
            for turn in turns.values():
                turn['_recordedReplyLabel'] = labels.get(turn['turnId'], {})
            for turn in metadata_turns.values():
                turn['_recordedReplyLabel'] = labels.get(turn['id'], {})
                if turn['id'] in completed_turns:
                    turn['completedAt'] = completed_turns[turn['id']]
                for item in turn['messages']:
                    key = (turn['id'], item['id'], item['kind'], item['role'])
                    if item.get('timestamp') is None and key in message_times:
                        item['timestamp'], item['_timestampSource'] = message_times[key]
            apply_rollout_message_times(turns.values(), message_times)
            for turn in turns.values():
                if turn['status'] in ('completed', 'interrupted', 'failed') and turn['turnId'] in completed_turns:
                    turn['completedAt'] = completed_turns[turn['turnId']]
            latest = rollout.stat()
            if _rollout_revision(latest) != _rollout_revision(rollout_stat):
                if not (locate or (only_turn and not resource) or getattr(seek, 'allow_prefix', False)):
                    return None
                # Keep the revision actually parsed. Watch will still observe
                # subsequent appends, and stale ranges cannot prove deletion.
                _check_rollout_prefix(rollout_stat, latest)
            return {'id': thread_id, **chat_title_fields(meta.get('name') or meta.get('title')), 'cwd': meta['cwd'],
                    'modelProvider': meta.get('model_provider'), 'latestModel': meta.get('model'),
                    'latestTokenUsageInfo': token_usage, 'tokenUsageFromHistory': True,
                    **({'_historyMetadata': {'id': thread_id, 'turns': list(metadata_turns.values())}} if metadata_turns else {}),
                    'turns': list(turns.values()), 'turnsPagination': {'hasLoadedOldest': not more and not selected},
                    'requests': [], 'threadRuntimeStatus': {'type': 'notLoaded'}, 'historyReadSource': 'native-index',
                    '_historyRevision': list(_rollout_revision(rollout_stat))}
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
            # Both a cold metadata read and the final prefix check can
            # discover a same-size rewrite. Retry with a fresh transaction,
            # never reuse the unverified selection or follow a replacement.
            if locate and rollout_stat is not None:
                try:
                    latest = rollout.stat()
                except OSError:
                    return None
                if (os.path.samestat(latest, rollout_stat) and latest.st_size == rollout_stat.st_size
                        and _rollout_revision(latest) != _rollout_revision(rollout_stat)):
                    raise HistoryIndexPending(latest, thread_id) from None
            return None

    def _indexed_message_times(self, thread_id, rollout, stat, include_turns=False, include_labels=False,
                               *, include_usage=False):
        def result(data):
            return data if include_usage else data[:3] if include_labels else data[:2] if include_turns else data[0]

        key = (rollout, _rollout_revision(stat), thread_id, 'message-times')
        with self.history_lock:
            if key in self.history_cache:
                self.history_cache.move_to_end(key)
                return result(self.history_cache[key])
        raw = _rollout_metadata_tail(rollout, stat)
        usage = _last_recorded_usage(raw, thread_id)
        times = (*rollout_message_times(raw, thread_id, True, True), usage)
        self._cache_history(key, times)
        return result(times)

    def _cache_history(self, key, value):
        path, revision, _, _ = key
        with self.history_lock:
            # A slower reader of the previous revision can finish after the
            # current one. Only the current reader may replace cached windows.
            try:
                if _rollout_revision(path.stat()) != revision:
                    return False
            except OSError:
                return False
            for old in list(self.history_cache):
                if old[0] == path and old[1] != revision:
                    del self.history_cache[old]
            if value is None:
                return False
            self.history_cache[key] = value
            while len(self.history_cache) > 8:
                self.history_cache.popitem(last=False)
            return True

    @staticmethod
    def _agent_source(meta):
        try:
            source = json.loads(meta.get('source') or '{}')
            spawn = source.get('subagent', {}).get('thread_spawn', {})
            return spawn if isinstance(spawn, dict) else {}
        except (ValueError, AttributeError):
            return {}

    def subagents(self, thread_id):
        self.get(thread_id)  # Only a desktop parent can authorize this subtree.
        result, pending, seen = [], [thread_id], {thread_id}
        with self._connect() as conn:
            while pending and len(result) < 128:
                parent = pending.pop(0)
                rows = conn.execute("SELECT * FROM threads WHERE source LIKE ? ORDER BY updated_at DESC LIMIT 129", ('%' + parent + '%',))
                for row in rows:
                    meta = dict(row); spawn = self._agent_source(meta)
                    if spawn.get('parent_thread_id') != parent or meta['id'] in seen: continue
                    seen.add(meta['id']); pending.append(meta['id'])
                    result.append({'id': meta['id'], 'parentId': parent,
                                   'title': meta.get('name') or meta.get('title') or '子智能体',
                                   'nickname': meta.get('agent_nickname') or spawn.get('agent_nickname'),
                                   'role': meta.get('agent_role') or spawn.get('agent_role'),
                                   'path': meta.get('agent_path') or spawn.get('agent_path'),
                                   'updated': meta.get('updated_at'), 'archived': bool(meta.get('archived'))})
                    if len(result) >= 128: break
        return {'agents': result, 'limited': len(result) >= 128}

    def subagent_metadata(self, thread_id, agent_id):
        parent = self.get(thread_id)
        with self._connect() as conn:
            current = agent_id; seen = set(); target = None
            while current != thread_id:
                if current in seen or len(seen) >= 32: raise KeyError('하위 에이전트는 이 채팅에 속하지 않습니다.')
                seen.add(current)
                row = conn.execute('SELECT * FROM threads WHERE id = ?', (current,)).fetchone()
                if not row: raise KeyError('하위 에이전트가 존재하지 않습니다.')
                meta = dict(row)
                if target is None: target = meta
                current = self._agent_source(meta).get('parent_thread_id')
                if not current: raise KeyError('하위 에이전트는 이 채팅에 속하지 않습니다.')
        if target is None: raise KeyError('하위 에이전트를 선택하세요.')
        if not self._rollout_in_home(Path(target['rollout_path']).resolve()):
            raise ValueError('하위 에이전트의 기록 경로가 올바르지 않습니다.')
        return {**target, 'rootOrigin': parent['origin'], 'rootId': thread_id,
                'parentId': self._agent_source(target)['parent_thread_id']}

    def subagent_history(self, thread_id, agent_id):
        return self._history(agent_id, self.subagent_metadata(thread_id, agent_id), 10)

    def _history(self, thread_id, meta, turn_limit=None, *, pinned=None):
        path = Path(meta["rollout_path"])
        # The file path must be an actual rollout in this user's Codex home.
        resolved = path.resolve()
        if not self._rollout_in_home(resolved):
            raise ValueError("세션 레코드 경로가 다음 위치에 없습니다. Codex 데이터 디렉토리에")
        stat = resolved.stat() if pinned is None else _stat_pinned_rollout(resolved)
        if pinned is not None:
            _check_rollout_identity(pinned, stat)
        retried = False
        while True:
            try:
                return self._raw_window(thread_id, meta, resolved, stat, turn_limit)
            except FileNotFoundError as error:
                raise HistoryRevisionChanged() from error
            except HistoryRevisionChanged as exc:
                # Only the same leaf publishing a timestamp before its new
                # bytes may retry. Revalidate its identity on both attempts.
                if exc.current is None:
                    raise
                _check_rollout_identity(stat, exc.current)
                stat = _stat_pinned_rollout(resolved)
                _check_rollout_identity(exc.current, stat)
                if retried:
                    raise
                retried = True

    def _raw_window(self, thread_id, meta, resolved, stat, turn_limit):
        cache_key = (resolved, _rollout_revision(stat), thread_id, turn_limit)
        with self.history_lock:
            cached = self.history_cache.get(cache_key)
            if cached is not None:
                self.history_cache.move_to_end(cache_key)
        if cached is not None and _parents_current(cached[0]):
            if self.read_stats:
                self.read_stats(cache_hits=1)
            result = copy.deepcopy(cached[1])
            result.update(chat_title_fields(meta.get('name') or meta.get('title')), cwd=meta['cwd'])
            result['modelProvider'] = meta.get('model_provider')
            if meta.get('model'):
                result['latestModel'] = meta['model']
            _verify_raw_window(resolved, stat, cached[0])
            return result
        segments, complete = self._history_tail(resolved, thread_id, turn_limit)
        pinned = segments[-1][1]
        _check_rollout_identity(stat, pinned)
        cacheable = sum(end - start for _, _, start, end in segments) <= 4 * 1024 * 1024
        bodies = _HistoryBodies() if self.compact_history else None
        result = self._decode_history(thread_id, meta, _records(_history_lines(segments)), complete, bodies=bodies)
        if self.read_stats:
            self.read_stats(rollout_bytes=sum(end - start for _, _, start, end in segments),
                            spill_bytes=bodies.size if bodies else 0,
                            spill_errors=int(bool(bodies and bodies.unavailable)))
        # The leaf revision cannot tell us if an inherited segment was restored
        # or replaced. Never retain a window that stopped at a missing parent.
        parents = tuple((path, _rollout_revision(stamp)) for path, stamp, _, _ in segments[:-1])
        # 이미 가장 이른 파일의 처음까지 읽었지만 부모 구간을 찾지 못한 경우다.
        # 마지막 파일에 새 행이 계속 추가돼도 같은 요청에서 탐색 범위를 늘릴 수 없다.
        if not complete and segments[0][2] == 0:
            result['_missingHistoryBase'] = True
            if self.read_stats:
                self.read_stats(missing_base=1)
        cacheable = cacheable and not result.get('_missingHistoryBase')
        # 조회 중 추가된 내용도 실제로 읽은 파일 버전에만 보관한다.
        revision = _rollout_revision(pinned)
        result['_historyRevision'] = list(revision)
        # A parent can be replaced while the leaf is decoded. A cache miss or
        # a window too large to cache must still validate the entire chain.
        if cacheable:
            _verify_raw_window(resolved, pinned, parents)
        stored = self._cache_history((resolved, revision, thread_id, turn_limit), (parents, result) if cacheable else None)
        reply = copy.deepcopy(result) if stored else result
        _verify_raw_window(resolved, pinned, parents)
        return reply

    @staticmethod
    def _decode_history(thread_id, meta, records, complete, join_text=None, *, bodies=None):
        items, turns, current = [], [], None
        positions = {}
        completed = set()
        typed_calls = set()

        def put(item, done):
            key = item.get('type'), item.get('id')
            if not isinstance(key[1], str) or not key[1]:
                if done:
                    items.append(item)
                return
            pos = positions.get(key)
            if pos is None:
                positions[key] = len(items)
                items.append(item)
            elif done or key not in completed:
                items[pos] = {**items[pos], **item}
            if done:
                completed.add(key)

        persisted_user_ids = []
        pending_user = None
        token_usage = None
        saved_citations = {}
        clocks = _RolloutClocks(thread_id)
        for record in records:
            clocks.observe(record)
            previous_user, pending_user = pending_user, None
            payload = record.get("payload", {})
            if record.get("type") == "event_msg" and payload.get("type") == "task_started":
                current = {"turnId": payload.get("turn_id"), "status": "inProgress", "items": [],
                           "startedAt": record.get("timestamp"), "_recordedReplyLabel": {}}
                turns.append(current)
                items = current["items"]
                positions.clear()
                completed.clear()
            elif record.get('type') == 'event_msg' and (count := _rollback_turn_count(payload, thread_id)):
                # 원본 앱의 기록 투영처럼 마지막 턴들을 제거한다. 같은 ID로
                # 새 기록이 생겨도 이전 시간·첨부 참조를 섞지 않는다.
                removed = {turn['turnId'] for turn in turns[-count:]}
                del turns[-count:]
                clocks.remove_turns(removed)
                typed_calls = {key for key in typed_calls if key[0] not in removed}
                saved_citations = {key: value for key, value in saved_citations.items() if key[0] not in removed}
                # 원래 입력의 전송 영수증은 되돌린 뒤에도 유지해야 중복 발송을 막을 수 있다.
                current, items, token_usage = None, [], None
                positions.clear()
                completed.clear()
            elif record.get("type") == "event_msg" and payload.get("type") == "token_count":
                token_usage = _recorded_token_usage(payload) or token_usage
            elif record.get("type") == "turn_context" and current is not None:
                settings = (payload.get('collaboration_mode') or {}).get('settings') or {}
                current['params'] = {'model':payload.get('model') or settings.get('model'),
                                     'effort':payload.get('effort') or settings.get('reasoning_effort')}
                if (payload.get('thread_id', thread_id) == thread_id and
                        payload.get('turn_id', current['turnId']) == current['turnId']):
                    current['_recordedReplyLabel'] = recorded_turn_label(payload)
            elif record.get("type") == "event_msg" and payload.get("type") in ("task_complete", "turn_aborted"):
                if (current and payload.get('thread_id', thread_id) == thread_id
                        and payload.get('turn_id', current['turnId']) == current['turnId']):
                    current["status"] = "completed" if payload["type"] == "task_complete" else "interrupted"
                    if record.get('timestamp') is not None:
                        current['completedAt'] = record['timestamp']
            elif record.get("type") == "event_msg" and payload.get("type") == "item_completed":
                item = payload.get("item", {})
                # Match both envelope identities before projecting a call. A later completion updates its original row.
                if (isinstance(item, dict) and current is not None and payload.get('thread_id') == thread_id
                        and payload.get('turn_id') == current.get('turnId')):
                    done = payload['type'] == 'item_completed'
                    if item.get('type') == 'CollabAgentToolCall':
                        call = stored_collab_call(item)
                        if not done:
                            call.setdefault('status', 'inProgress')
                        put(call, done)
                    elif item.get('type') == 'AgentMessage' and done and isinstance(item.get('id'), str):
                        citation = item.get('memoryCitation', item.get('memory_citation'))
                        if isinstance(citation, dict):
                            saved_citations[(current['turnId'], item['id'])] = citation
                        # 비동기 질문은 별도 응답 본문 없이 도구 호출과 완료 메시지만 남기도 한다.
                        # 과거 질문의 표시만 복원하고 대기 중인 요청을 만들지 않는다.
                        if (item['id'] and item.get('phase') == 'final_answer' and item.get('questions')
                                and isinstance(item.get('content'), list)):
                            parts = [p['text'] for p in item['content'] if isinstance(p, dict)
                                     and p.get('type') in ('Text', 'text') and isinstance(p.get('text'), str)]
                            if parts:
                                typed_calls.add((current['turnId'], item['id']))
                                items.append({'type': 'agentMessage', 'id': item['id'], 'phase': item['phase'],
                                              'text': (join_text or '\n'.join)(parts), '_historicalQuestion': True})
                    elif item.get('type') not in ('UserMessage', 'AgentMessage', 'FileChange', 'fileChange', 'ImageView', 'imageView'):
                        entry = rollout_activity(item)
                        if entry:
                            if bodies:
                                bodies.add(entry)
                            put(entry, done)
                            if (entry['type'] in ('commandExecution', 'dynamicToolCall', 'mcpToolCall')
                                    and isinstance(entry.get('id'), str)):
                                typed_calls.add((current['turnId'], entry['id']))
                if payload['type'] == 'item_started':
                    continue
                if (isinstance(item, dict) and item.get('type') == 'UserMessage' and current is not None and
                        payload.get('thread_id') == thread_id and payload.get('turn_id') == current.get('turnId')):
                    # The response_item supplies display text; this separate
                    # persisted event supplies the native acceptance identity.
                    persisted_user_ids.append(item.get('client_id'))
                    if previous_user is not None and clocks.turn_id == current['turnId']:
                        _match_rollout_user(previous_user, item)
                if (isinstance(item, dict) and item.get('type') in ('ImageView', 'imageView', 'FileChange', 'fileChange')
                        and payload.get('thread_id', thread_id) == thread_id):
                    if current is None and item.get('type') in ('ImageView', 'imageView') and not payload.get('turn_id'):
                        current = {'turnId': 'history', 'status': 'completed', 'items': []}
                        turns.append(current)
                        items = current['items']
                    if current is not None and payload.get('turn_id', current.get('turnId')) == current.get('turnId'):
                        image = item.get('type') in ('ImageView', 'imageView')
                        put({**item, 'type': 'ImageView' if image else 'fileChange', 'status': item.get('status', 'completed')}, True)
            elif record.get("type") == "response_item":
                if current is None:
                    current = {"turnId": "history", "status": "completed", "items": []}
                    turns.append(current)
                    items = current["items"]
                if payload.get("type") == "message" and payload.get("role") in ("user", "assistant"):
                    role = payload["role"]
                    native_id = payload.get('id')
                    identity = {'id': native_id if isinstance(native_id, str) and native_id else str(len(items)),
                                '_syntheticId': not isinstance(native_id, str) or not native_id,
                                '_timestampSource': 'rollout-response-item'}
                    if role == "user":
                        items.append({**identity, "type": "userMessage", "content": payload.get("content", []), "timestamp": record.get("timestamp")})
                        if (current['turnId'] and current['turnId'] != 'history'
                                and payload.get('thread_id', thread_id) == thread_id
                                and payload.get('turn_id', current['turnId']) == current['turnId']):
                            pending_user = items[-1]
                    else:
                        texts = [x.get('text', '') for x in payload.get('content', []) if isinstance(x, dict)]
                        text = (join_text or '\n'.join)(texts)
                        items.append({**identity, "type": "agentMessage", "text": text, "phase": payload.get("phase"), "timestamp": record.get("timestamp"),
                                      **{k: payload[k] for k in ('model', 'effort') if k in payload},
                                      **({"memoryCitation": payload.get("memoryCitation", payload.get("memory_citation"))}
                                         if "memoryCitation" in payload or "memory_citation" in payload else {})})
                elif payload.get("type") in ("agent_message", "agentMessage"):
                    native_id = payload.get('id')
                    items.append({"id": native_id if isinstance(native_id, str) and native_id else str(len(items)),
                                  '_syntheticId': not isinstance(native_id, str) or not native_id,
                                  '_timestampSource': 'rollout-response-item',
                                  "type": "agentMessage", "text": payload.get("text", ""), "timestamp": record.get("timestamp"),
                                  **{k: payload[k] for k in ('model', 'effort') if k in payload}})
                elif payload.get('type') in ('web_search_call', 'reasoning', 'compaction'):
                    kind = {'web_search_call': 'webSearch', 'reasoning': 'reasoning', 'compaction': 'contextCompaction'}[payload['type']]
                    data = {'type': kind, 'id': payload.get('id') or 'rollout-' + str(len(items))}
                    if kind == 'reasoning':
                        texts = [p.get('text') if isinstance(p, dict) else p for p in payload.get('summary') or []]
                        data['summary'] = [p for p in texts if isinstance(p, str) and p.strip()]
                        if not data['summary']:
                            continue
                    elif kind == 'webSearch':
                        data.update(action=payload.get('action'), query=payload.get('query'), results=payload.get('results'))
                        data = rollout_activity(data)
                    else:
                        data['completed'] = True
                    if payload.get('id') and (kind, payload['id']) in completed:
                        continue
                    if not payload.get('id') and items and items[-1].get('type') == kind and (kind, items[-1].get('id')) in completed:
                        # Old Responses records may follow their native item with no id and no extra display evidence.
                        if kind == 'contextCompaction' or (kind == 'reasoning' and items[-1].get('summary') == data['summary']) or (kind == 'webSearch' and items[-1].get('action') == data.get('action')):
                            continue
                    put(data, True)
                elif payload.get("type") in ("function_call", "custom_tool_call", "function_call_output", "custom_tool_call_output"):
                    entry = {"id": payload.get("call_id", str(len(items))), "type": "storedToolEvent", **payload}
                    if bodies:
                        bodies.add(entry)
                    items.append(entry)
        if typed_calls:
            for turn in turns:
                turn['items'] = [item for item in turn['items'] if not (item.get('type') in
                                 ('function_call', 'custom_tool_call', 'function_call_output', 'custom_tool_call_output')
                                 and (turn['turnId'], item.get('call_id')) in typed_calls)]
                turn['items'] = _merge_rollout_questions(turn['items'])
        if saved_citations:
            for turn in turns:
                for item in turn['items']:
                    key = (turn.get('turnId'), item.get('id'))
                    if item.get('type') == 'agentMessage' and not item.get('_syntheticId') and key in saved_citations:
                        item.setdefault('memoryCitation', saved_citations[key])
        apply_rollout_message_times(turns, clocks.result())
        # Rollout parsing already visited these records. Retain the native patch
        # projection once so a later bounded item window need not reopen bodies.
        for turn in turns:
            turn['_nativeFileChanges'] = native_turn_file_changes(turn)
            turn['_nativeFileChangesBasis'] = 'recorded'
        return {"id": thread_id, **chat_title_fields(meta.get("name") or meta.get("title")), "cwd": meta["cwd"],
                "latestModel": meta.get('model') or next((t['params']['model'] for t in reversed(turns) if (t.get('params') or {}).get('model')), None),
                "latestReasoningEffort": next((t['params']['effort'] for t in reversed(turns) if (t.get('params') or {}).get('effort')), None),
                "modelProvider": meta.get("model_provider"),
                "latestTokenUsageInfo": token_usage, "tokenUsageFromHistory": True,
                "persistedUserMessageIds": persisted_user_ids,
                "turns": turns, "turnsPagination": {"hasLoadedOldest": complete}, "requests": [], "threadRuntimeStatus": {"type": "notLoaded"}}
