import copy
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from bridge.app.service import Bridge, LiveSession
from bridge.features.sessions.store import SessionStore

ROOT = Path(__file__).resolve().parents[1]
STAMP = 1794268800000
ISO = '2026-11-10T00:00:00Z'


class SavedMessageTimeJoinTests(unittest.TestCase):
    def state(self, item_id='native-reply', turn_id='turn', session_id='thread', **message):
        return {'id': session_id, 'turns': [{'turnId': turn_id, 'status': 'completed', 'items': [
            {'id': item_id, 'type': 'agentMessage', 'text': 'same reply', **message}]}]}

    def join(self, saved, live):
        session = LiveSession('thread')
        with session.condition:
            session.set_history(saved)
            session.state = copy.deepcopy(live)
            session.connected = True
            result = session.view()
            self.assertEqual(session.state, live)
            return result

    def test_connected_view_preserves_unique_saved_native_message_time(self):
        saved = self.state(timestamp=ISO, _timestampSource='rollout-response-item')
        rows = self.join(saved, self.state())['turns'][0]['messages']
        self.assertEqual(rows[0].get('timestamp'), ISO)
        self.assertEqual(rows[0].get('_timestampSource'), 'rollout-response-item')
        self.assertEqual(self.join(saved, self.state(timestamp=STAMP))['turns'][0]['messages'][0]['timestamp'], STAMP)

    def test_connected_view_enriches_terminal_turn_clocks_only_for_unique_matching_native_turns(self):
        saved = self.state()
        saved['turns'][0].update(startedAt=ISO, completedAt='2026-11-10T00:02:05Z')
        turn = self.join(saved, self.state())['turns'][0]
        self.assertEqual((turn['startedAt'], turn['completedAt']), (ISO, '2026-11-10T00:02:05Z'))
        live = self.state()
        live['turns'][0].update(turnStartedAtMs=STAMP, turnCompletedAtMs=STAMP + 1000)
        self.assertEqual(self.join(saved, live)['turns'][0]['completedAt'], STAMP + 1000)
        for status in ('inProgress', 'interrupted'):
            live = self.state()
            live['turns'][0]['status'] = status
            self.assertIsNone(self.join(saved, live)['turns'][0]['completedAt'])
        saved['turns'] *= 2
        self.assertIsNone(self.join(saved, self.state())['turns'][0]['completedAt'])

    def test_text_position_session_turn_and_kind_cannot_substitute_for_native_identity(self):
        saved = self.state(timestamp=ISO)
        variants = [self.state(item_id='different'), self.state(turn_id='different'),
                    self.state(session_id='different'), self.state(type='userMessage'),
                    self.state(item_id=None)]
        for live in variants:
            with self.subTest(live=live):
                self.assertNotIn('timestamp', self.join(saved, live)['turns'][0]['messages'][0])
        synthetic = self.state(_syntheticId=True, timestamp=ISO)
        self.assertNotIn('timestamp', self.join(synthetic, self.state())['turns'][0]['messages'][0])

    def test_duplicate_keys_on_either_side_are_ambiguous_even_with_identical_text(self):
        for duplicate_saved in (True, False):
            saved, live = self.state(timestamp=ISO), self.state()
            target = saved if duplicate_saved else live
            target['turns'][0]['items'] *= 2
            rows = self.join(saved, live)['turns'][0]['messages']
            self.assertTrue(all('timestamp' not in row for row in rows))

    def test_native_message_time_supersedes_user_turn_start_fallback_only(self):
        saved = self.state(type='userMessage', timestamp=ISO)
        live = self.state(type='userMessage')
        live['turns'][0]['turnStartedAtMs'] = STAMP - 1000
        row = self.join(saved, live)['turns'][0]['messages'][0]
        self.assertEqual(row['timestamp'], ISO)
        self.assertNotEqual(row['_timestampSource'], 'native-turn-start')
        live['turns'][0]['items'][0]['timestamp'] = STAMP - 500
        self.assertEqual(self.join(saved, live)['turns'][0]['messages'][0]['timestamp'], STAMP - 500)

    def test_connected_reply_refreshes_new_native_clock_without_reconnecting(self):
        session = LiveSession('thread')
        with session.condition:
            session.set_history(self.state())
            session.state = self.state()
            session.connected = True
        native = copy.deepcopy(session.state)
        bridge = object.__new__(Bridge)
        bridge.store = SimpleNamespace()
        bridge.closed = threading.Event()
        bridge._saved_history = Mock(return_value=self.state(timestamp=STAMP))
        bridge._reconcile_submissions = Mock()
        # Execute the existing background callback deterministically.
        worker = lambda *, target, daemon: SimpleNamespace(start=target)
        with patch('bridge.app.service.threading.Thread', side_effect=worker):
            bridge._refresh_saved_async(session)
            self.assertEqual(session.timeline_view()['turns'][0]['messages'][0].get('timestamp'), STAMP)
            bridge._refresh_saved_async(session)
        self.assertEqual(bridge._saved_history.call_count, 1)
        self.assertEqual(session.state, native)
        self.assertTrue(session.connected)

    def test_first_empty_rollout_preserves_live_sequence_until_clock_arrives(self):
        session = LiveSession('thread')
        with session.condition:
            session.state = self.state()
            session.connected = True
            before = session.timeline_view()
            empty = {'id': 'thread', 'turns': []}
            session.set_history(empty)
            self.assertIs(session.history_state, empty)
            self.assertEqual(session.timeline_view(), before)
            session.set_history(self.state(timestamp=STAMP))
            updated = session.timeline_view()
        self.assertEqual(updated['sequence'], before['sequence'] + 1)
        self.assertEqual(updated['turns'][0]['messages'][0]['timestamp'], STAMP)

    def test_missing_live_clock_retries_are_bounded_and_new_turn_can_retry(self):
        session = LiveSession('thread')
        with session.condition:
            session.set_history(self.state())
            session.state = self.state()
            session.connected = True
        bridge = object.__new__(Bridge)
        bridge.store = SimpleNamespace()
        bridge.closed = threading.Event()
        bridge._saved_history = Mock(return_value=self.state())
        bridge._reconcile_submissions = Mock()
        worker = lambda *, target, daemon: SimpleNamespace(start=target)
        with patch('bridge.app.service.threading.Thread', side_effect=worker), patch('bridge.app.service.time.monotonic', return_value=100):
            bridge._refresh_saved_async(session)
            bridge._refresh_saved_async(session)
            self.assertEqual(bridge._saved_history.call_count, 1)
            for _ in range(8):
                session.history_retry_at = 0
                bridge._refresh_saved_async(session)
            self.assertEqual(bridge._saved_history.call_count, 4)
            with session.condition:
                session.state = self.state(item_id='next-reply', turn_id='next-turn')
                session.changed()
            bridge._saved_history.return_value = self.state(item_id='next-reply', turn_id='next-turn', timestamp=STAMP)
            bridge._refresh_saved_async(session)
            self.assertEqual(bridge._saved_history.call_count, 5)
            self.assertEqual(session.view()['turns'][0]['messages'][0].get('timestamp'), STAMP)

    def test_recorded_running_model_can_arrive_after_its_message_clock(self):
        live = self.state(timestamp=STAMP); live['turns'][0]['status'] = 'inProgress'
        saved = copy.deepcopy(live)
        saved['turns'][0]['_recordedReplyLabel'] = {'model': 'recorded-running', 'effort': 'high'}
        session = LiveSession('thread')
        with session.condition:
            session.set_history(live); session.state = copy.deepcopy(live); session.connected = True
        bridge = object.__new__(Bridge); bridge.store = SimpleNamespace(); bridge.closed = threading.Event()
        bridge._saved_history = Mock(return_value=saved); bridge._reconcile_submissions = Mock()
        worker = lambda *, target, daemon: SimpleNamespace(start=target)
        with patch('bridge.app.service.threading.Thread', side_effect=worker):
            bridge._refresh_saved_async(session)
        turn = session.view()['turns'][0]
        self.assertEqual(turn['_recordedReplyLabel'], {'model': 'recorded-running', 'effort': 'high'})
        self.assertEqual(turn['messages'][0]['timestamp'], STAMP)
        self.assertEqual(session.state, live)
        self.assertEqual(bridge._saved_history.call_count, 1)


class RolloutMessageTimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=ROOT / '.tmp')
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        (self.home / 'sessions').mkdir()
        self.path = self.home / 'sessions' / 'rollout.jsonl'
        self.store = SessionStore(self.home)
        self.meta = {'rollout_path': str(self.path), 'cwd': '/fixture', 'title': 'Fixture'}

    def records(self, native_id='native-reply', thread_id='thread', turn_id='turn', completed=STAMP):
        return [
            {'type': 'event_msg', 'payload': {'type': 'task_started', 'turn_id': 'turn'}},
            {'type': 'response_item', 'timestamp': ISO, 'payload': {'type': 'message', 'id': native_id,
                'role': 'assistant', 'content': [{'type': 'output_text', 'text': 'same reply'}]}},
            {'type': 'event_msg', 'timestamp': ISO, 'payload': {'type': 'item_completed',
                'thread_id': thread_id, 'turn_id': turn_id, 'completed_at_ms': completed,
                'item': {'type': 'AgentMessage', 'id': native_id, 'content': []}}}]

    def write(self, records):
        self.path.write_text(''.join(json.dumps(record) + '\n' for record in records))

    def make_index(self, items):
        with closing(sqlite3.connect(self.home / 'thread_history_1.sqlite')) as conn, conn:
            conn.execute('CREATE TABLE thread_items(thread_id,turn_id,rollout_ordinal,item_json)')
            conn.execute('CREATE TABLE thread_turns(thread_id,turn_id,status,error_json,started_at,first_user_item_id)')
            conn.execute('CREATE TABLE thread_history_projection_state(thread_id,next_rollout_byte_offset)')
            conn.execute('INSERT INTO thread_history_projection_state VALUES(?,?)', ('thread', self.path.stat().st_size))
            conn.execute('INSERT INTO thread_turns VALUES(?,?,?,?,?,?)', ('thread', 'turn', 'completed', None, None, None))
            conn.executemany('INSERT INTO thread_items VALUES(?,?,?,?)', [
                ('thread', 'turn', i, json.dumps(item)) for i, item in enumerate(items)])

    def test_rollout_preserves_native_id_source_and_exact_completed_time(self):
        self.write(self.records())
        saved = self.store._history('thread', self.meta)
        row = saved['turns'][0]['items'][0]
        self.assertEqual(row['id'], 'native-reply')
        self.assertEqual(row['timestamp'], STAMP)
        self.assertEqual(row['_timestampSource'], 'rollout-item-completed')
        self.write(self.records(native_id=None))
        self.assertTrue(self.store._history('thread', self.meta)['turns'][0]['items'][0]['_syntheticId'])

    def test_overlapping_local_pages_do_not_keep_full_index_json_or_expanded_tool_text(self):
        import tracemalloc
        from bridge.features.sessions.model import normalize_state
        from bridge.features.sessions.timeline import Timeline

        self.write([])
        body = ('한글 로그 🖥\n' * 2048)
        self.make_index([{'id': str(i), 'type': 'commandExecution', 'command': 'ls',
                          'aggregatedOutput': body + str(i)} if i % 2 else
                         {'id': str(i), 'type': 'mcpToolCall', 'tool': 'js', 'server': 'cua_repl',
                          'arguments': {'title': 'view'}, 'result': {'content': [
                              {'type': 'text', 'text': body + str(i)}]}} for i in range(96)])
        original = self.store._indexed_history('thread', self.meta, 96)
        self.store.compact_history = True
        tracemalloc.start()
        try:
            earlier = self.store._indexed_history('thread', self.meta, 95)
            latest = self.store._indexed_history('thread', self.meta, 96)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertLess(peak, 4 * 1024**2)
        self.assertFalse(earlier['turns'][0]['_itemsComplete'])
        self.assertEqual([it['id'] for it in earlier['turns'][0]['items']], list(map(str, range(1, 96))))
        self.assertEqual(normalize_state(original, False), normalize_state(latest, False))
        timelines = []
        for state in (original, latest):
            timeline = Timeline()
            view = normalize_state(state, False, process_bodies=False)
            timeline.update({**view, 'sequence': 1}, conversation=True)
            timelines.append(timeline)
        self.assertEqual(timelines[0].rows, timelines[1].rows)
        self.assertEqual(len(timelines[0].rows), 96)
        for row in timelines[0].rows[:2] + timelines[0].rows[-2:]:
            key = row['key']
            for offset in (0, 16000):
                self.assertEqual(*(t.detail(t.cursor(key), offset=offset)['text'] for t in timelines))

    def test_rollout_large_bodies_are_shared_until_last_reader_and_survive_spool_failure(self):
        from concurrent.futures import ThreadPoolExecutor
        from bridge.features.sessions.model import normalize_state
        from bridge.features.sessions.store import SavedBody

        payloads = [('메시지' + str(n)) * 24000 for n in range(10)]
        self.write([self.records()[0]] + [
            {'type': 'event_msg', 'payload': {'type': 'item_completed', 'turn_id': 'turn', 'thread_id': 'thread',
             'item': {'type': 'CommandExecution', 'id': str(i), 'command': 'check', 'aggregated_output': s}}}
            for i, s in enumerate(payloads)])
        self.store.compact_history = True
        def read():
            self.store.history_cache.clear()
            return self.store._history('thread', self.meta)
        history = read()
        values = [i['aggregatedOutput'] for i in history['turns'][0]['items']]
        self.assertIsInstance(values[-2], SavedBody)
        self.assertIs(values[-1].storage, values[-2].storage)
        file = values[-1].storage.file
        duplicate = copy.deepcopy(history)
        with ThreadPoolExecutor(max_workers=4) as pool:
            texts = list(pool.map(lambda v: v.unpack(), values[-2:] * 16))
        self.assertEqual(texts, payloads[-2:] * 16)
        del history, values
        self.assertFalse(file.closed)
        with patch('bridge.features.sessions.store.tempfile.TemporaryFile', side_effect=OSError):
            self.assertEqual(normalize_state(duplicate, False), normalize_state(read(), False))
        del duplicate
        self.assertTrue(file.closed)

    def test_rollout_releases_duplicate_tool_outputs_and_preserves_unpaired_bodies(self):
        import tracemalloc
        from bridge.features.sessions.model import normalize_state
        from bridge.features.sessions.store import _HistoryBodies
        from test_tool_images import image, PNG

        long = '메모리 🖥' * 4096
        def records(order):
            yield self.records()[0]
            for n in range(64):
                key = str(n)
                name = 'custom_tool_call' if n % 2 else 'function_call'
                yield {'type': 'response_item', 'payload': {'type': name, 'call_id': key, 'name': 'tool'}}
                item = {'type': 'CommandExecution', 'id': key, 'command': 'check', 'aggregated_output': long + key}
                typed = {'type': 'event_msg', 'payload': {'type': 'item_completed', 'turn_id': 'turn',
                                                         'thread_id': 'thread', 'item': item}}
                if order == 'typed-first':
                    yield typed
                output = long + key if n % 2 else [{'type': 'text', 'text': long + key}, image()]
                yield {'type': 'response_item', 'payload': {'type': name + '_output', 'call_id': key, 'output': output}}
                if order == 'typed-last':
                    yield typed
            yield {'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant',
                                                         'content': [{'type': 'output_text', 'text': 'answer'}]}}
            yield {'type': 'response_item', 'payload': {'type': 'function_call_output', 'call_id': 'orphan',
                                                        'output': long + 'orphan'}}
        for order in ('typed-first', 'typed-last', 'raw'):
            with self.subTest(order=order):
                expected = self.store._decode_history('thread', self.meta, records(order), True)
                tracemalloc.start()
                try:
                    state = self.store._decode_history('thread', self.meta, records(order), True, bodies=_HistoryBodies())
                    _, peak = tracemalloc.get_traced_memory()
                finally:
                    tracemalloc.stop()
                self.assertLess(peak, 3 * 1024**2)
                self.assertEqual(normalize_state(expected, False), normalize_state(state, False))
                if order == 'raw':
                    messages = normalize_state(state, False)['turns'][0]['messages']
                    self.assertEqual(messages[-2]['text'], 'answer')
                    self.assertIn('orphan', messages[-1]['text'])
                    self.assertNotIn(PNG, messages[0]['output'])

    def test_large_history_and_opening_every_detail_do_not_retain_the_expanded_transcript(self):
        import base64
        import tracemalloc
        from bridge.features.sessions.model import normalize_state
        from bridge.features.sessions.timeline import Timeline
        from test_tool_images import PNG, image

        data = base64.b64encode(base64.b64decode(PNG) + b'x' * 65536).decode()
        self.write([])
        self.make_index([{'type': 'mcpToolCall', 'id': str(i), 'server': 'node_repl', 'tool': 'js',
                          'arguments': {'title': 'view'}, 'result': {'content': [image(data)]}}
                         if i % 2 else {'type': 'commandExecution', 'id': str(i), 'command': 'cmd',
                                        'aggregatedOutput': 'x' * 100000 + str(i)} for i in range(96)])
        self.store.compact_history = True
        timeline = Timeline()
        tracemalloc.start()
        try:
            state = self.store._indexed_history('thread', self.meta, 96)
            view = normalize_state(state, False, process_bodies=False)
            timeline.update({**view, 'sequence': 1}, conversation=True)
            self.assertLess(tracemalloc.get_traced_memory()[0], 3 * 1024**2)
            for row in timeline.rows:
                cursor = timeline.cursor(row['key'])
                detail = timeline.detail(cursor)
                if row['kind'] == 'commandExecution':
                    self.assertTrue(detail['text'].startswith('cmd\n\nx'))
                    tail = timeline.detail(cursor, offset=99998, version=row['version'])
                    self.assertTrue(tail['text'].endswith(str(row['order'])))
                else:
                    self.assertEqual(len(detail['attachments']), 1)
                    self.assertNotIn(data, detail['text'])
                    if row['order'] == 1:
                        from bridge.features.sessions.tool_images import ToolImageCache
                        evidence = timeline.detail_image_evidence[row['key']][0]
                        self.assertEqual(ToolImageCache().preview(evidence), base64.b64decode(data))
            self.assertLess(tracemalloc.get_traced_memory()[0], 4 * 1024**2)
        finally:
            tracemalloc.stop()

    def test_saved_live_window_does_not_retain_expanded_bodies_or_expose_private_references(self):
        import tracemalloc
        from bridge.features.sessions.model import normalize_state
        from test_tool_images import PNG, image

        body = '🖥한글 ' * 10000
        self.write([])
        self.make_index([{'id': str(i), 'type': 'commandExecution', 'command': 'pwd',
                          'aggregatedOutput': body + str(i)} if i % 2 else
                         {'id': str(i), 'type': 'mcpToolCall', 'tool': 'js', 'arguments': {'title': 'view'},
                          'result': {'content': [{'type': 'text', 'text': body + str(i)}, image(PNG)]}}
                         for i in range(40)])
        self.store.compact_history = True
        state = self.store._indexed_history('thread', self.meta, 40)
        session = LiveSession('thread')
        tracemalloc.start()
        try:
            session.set_history(state)
            self.assertLess(tracemalloc.get_traced_memory()[0], 2 * 1024**2)
        finally:
            tracemalloc.stop()
        self.assertEqual(session.saved_image_calls[('turn', '38')][0]['data'], PNG)
        expected = [m['output'] for m in normalize_state(state, False)['turns'][0]['messages']]
        for connected in (False, True):
            with self.subTest(connected=connected):
                session.connected = connected
                session.state = {'id': session.id, 'turns': [], 'turnsPagination': {'hasLoadedOldest': False}}
                exposed = json.loads(json.dumps(session.view()))
                self.assertEqual([m['output'] for m in exposed['turns'][0]['messages']], expected)
                self.assertNotIn('_detailSource', exposed['turns'][0]['messages'][0])

    def test_large_detail_pages_restore_each_output_once_and_survive_temp_space_failure(self):
        from bridge.features.sessions.model import normalize_state
        from bridge.features.sessions.store import SavedBody
        from bridge.features.sessions.timeline import Timeline

        self.write([])
        body = '한🖥b' * 180000
        self.make_index([{'id': 'a', 'type': 'commandExecution', 'command': 'cmd', 'aggregatedOutput': body},
                         {'id': 'b', 'type': 'mcpToolCall', 'tool': 'js', 'result': {'text': body}}])
        self.store.compact_history = True
        state = self.store._indexed_history('thread', self.meta, 2)
        timeline = Timeline()
        timeline.update({**normalize_state(state, False, process_bodies=False), 'sequence': 1}, conversation=True)
        messages = normalize_state(state, False)['turns'][0]['messages']
        self.assertEqual(len(messages), 2)
        self.assertEqual(len(timeline.rows), len(messages))
        for row, message in zip(timeline.rows, messages):
            with self.subTest(kind=row['kind']), patch.object(SavedBody, 'unpack', autospec=True, side_effect=SavedBody.unpack) as unpack:
                cursor = timeline.cursor(row['key'])
                offset, pages = 0, []
                while offset is not None:
                    page = timeline.detail(cursor, offset=offset, version=row['version'])
                    pages.append(page['text'])
                    offset = page['next']
                self.assertEqual(''.join(pages), message['text'] + '\n\n' + message['output'])
                self.assertLessEqual(unpack.call_count, 1)
        timeline.update({**normalize_state(state, False, process_bodies=False), 'sequence': 2}, conversation=True)
        with patch.object(SavedBody, 'unpack', autospec=True, side_effect=SavedBody.unpack) as unpack:
            for offset in (0, 16000, 32000):
                for row in timeline.rows:
                    timeline.detail(timeline.cursor(row['key']), offset=offset, version=row['version'])
            self.assertLessEqual(unpack.call_count, 2)
        timeline.update({**normalize_state(state, False, process_bodies=False), 'sequence': 3}, conversation=True)
        first = timeline.rows[0]
        with patch('bridge.clients.codex.ipc_json.tempfile.TemporaryFile', side_effect=OSError('full')):
            page = timeline.detail(timeline.cursor(first['key']), offset=16000, version=first['version'])
        self.assertEqual(page['text'], ('cmd\n\n' + body)[16000:32000])

    def test_generated_image_urls_stay_file_backed_after_expansion_and_prefer_saved_path(self):
        import base64
        from bridge.features.sessions.model import normalize_item
        from bridge.features.sessions.store import SavedBody, _HistoryBodies
        from bridge.features.sessions.tool_images import ToolImageCache
        from test_tool_images import PNG

        raw = base64.b64decode(PNG) + b'x' * 65536
        item = {'type': 'imageGeneration', 'src': 'data:image/png;base64,' + base64.b64encode(raw).decode()}
        storage = _HistoryBodies()
        storage.add({'type': 'commandExecution', 'aggregatedOutput': 'x' * 1100000})
        storage.add(item)
        self.assertIsInstance(item['src'], SavedBody)
        attachment = normalize_item(item)['attachments'][0]
        self.assertNotIsInstance(attachment['data'], str)
        self.assertEqual(ToolImageCache().preview(attachment), raw)
        item['savedPath'] = '/tmp/fixture.png'
        self.assertEqual(normalize_item(item)['attachments'][0]['path'], item['savedPath'])

    def test_nested_image_evidence_is_shared_across_saved_and_detail_reads(self):
        import base64
        from bridge.features.sessions.model import normalize_state
        from bridge.features.sessions.store import _HistoryBodies
        from bridge.features.sessions.timeline import Timeline
        from bridge.features.sessions.tool_images import ToolImageCache
        from test_tool_images import PNG, image

        raw = base64.b64decode(PNG) + b'X' * 65536
        encoded = base64.b64encode(raw).decode()
        payload = json.dumps({'content': [image(encoded)]}).replace('/', '\\/')
        items = [{'type': 'mcpToolCall', 'arguments': {'title': 'nested'}, 'tool': 'js', 'id': 'a',
                  'result': {'content': [{'type': 'text', 'text': payload}]}},
                 {'type': 'function_call', 'call_id': 'b', 'name': 'js', 'arguments': '{"title":"nested"}'},
                 {'type': 'function_call_output', 'call_id': 'b', 'output': payload}]
        state = {'id': 'thread', 'turns': [{'turnId': 'turn', 'items': items, 'status': 'completed'}]}
        expected = normalize_state(state, False)
        storage = _HistoryBodies()
        storage.add({'type': 'commandExecution', 'aggregatedOutput': 'a' * 1100000})
        for item in items:
            storage.add(item)
        session = LiveSession('thread')
        session.set_history(state)
        size = storage.size
        timeline = Timeline(ToolImageCache())
        timeline.update({**normalize_state(state, False, process_bodies=False), 'sequence': 1}, conversation=True)
        messages = expected['turns'][0]['messages']
        self.assertEqual(len(messages), 2)
        self.assertEqual(len(timeline.rows), len(messages))
        for row, original in zip(timeline.rows, messages):
            with self.subTest(kind=row['kind']):
                page = timeline.detail(timeline.cursor(row['key']))
                self.assertIn(original['output'], page['text'])
                evidence = timeline.detail_image_evidence[row['key']][0]
                saved = session.saved_image_calls[('turn', original['id'])][0]
                for attachment in (evidence, saved):
                    self.assertFalse(isinstance(attachment['data'], str))
                    self.assertEqual(timeline.image_cache.preview(attachment), raw)
                self.assertEqual(evidence['data'], saved['data'])
        self.assertEqual(storage.size, size)
        self.assertEqual(timeline.image_cache.output_bytes, 0)

        # An image may be validated after the volume fills. Its source must still read back.
        other = _HistoryBodies()
        other.add({'type': 'commandExecution', 'aggregatedOutput': 'a' * 1100000})
        fresh = {'type': 'mcpToolCall', 'tool': 'js', 'result': payload}
        other.add(fresh)
        from bridge.features.sessions.model import normalize_item
        with patch.object(other, '_append', side_effect=OSError('full')):
            result = normalize_item(fresh)
        self.assertTrue(other.unavailable)
        self.assertEqual(timeline.image_cache.preview(result['attachments'][0]), raw)
        self.assertEqual(fresh['result'].unpack(), payload)

    def test_releasing_the_last_json_image_preview_closes_its_file_without_a_gc_cycle(self):
        import base64
        import gc
        from bridge.features.sessions.model import normalize_item
        from bridge.features.sessions.store import _HistoryBodies
        from test_tool_images import PNG, image

        data = base64.b64encode(base64.b64decode(PNG) + b'z' * 65536).decode()
        payload = json.dumps({'content': [image(data)]})
        item = {'type': 'dynamicToolCall', 'tool': 'js', 'result': payload}
        storage = _HistoryBodies()
        storage.add({'type': 'commandExecution', 'aggregatedOutput': 'x' * 1100000})
        storage.add(item)
        file = storage.file
        enabled = gc.isenabled()
        gc.disable()
        try:
            preview = normalize_item(item)['attachments'][0]
            del item, storage
            self.assertFalse(file.closed)
            del preview
            self.assertTrue(file.closed)
        finally:
            if enabled:
                gc.enable()

    def test_unconsumed_image_urls_inside_tool_results_are_complete_in_public_json(self):
        import base64
        from bridge.features.sessions.store import _HistoryBodies
        from test_tool_images import PNG

        url = 'data:image/png;base64,' + base64.b64encode(base64.b64decode(PNG) + b'x' * 5000).decode()
        for result in ({'url': url}, {'content': [{'type': 'resource', 'url': url}]},
                       {'data': {'type': 'image', 'url': url}}):
            with self.subTest(keys=tuple(result)):
                item = {'id': 'm', 'type': 'mcpToolCall', 'tool': 'js', 'result': result}
                storage = _HistoryBodies()
                storage.add({'type': 'commandExecution', 'aggregatedOutput': 'a' * 1100000})
                storage.add(item)
                session = LiveSession('thread')
                session.set_history({'id': 'thread', 'turns': [{'turnId': 'turn', 'items': [item]}]})
                messages = json.loads(json.dumps(session.view()))['turns'][0]['messages']
                self.assertEqual(json.loads(messages[0]['output']), result)

    def test_tool_budget_counts_full_stored_images_including_nested_urls(self):
        from bridge.features.sessions.model import normalize_item
        from bridge.features.sessions.store import _HistoryBodies
        from bridge.features.sessions import tool_images
        from test_tool_images import image

        for size in (5100, 16100, 53000):
            data = 'A' * size
            url = 'data:image/png;base64,' + data
            for entry in (image(data), {'type': 'image', 'image_url': {'url': url}},
                          {'type': 'resource', 'url': url}, {'content': [image(data)] * 4}):
                with self.subTest(size=size, fields=tuple(entry)), patch.object(tool_images, 'MAX_NODES', 6):
                    item = {'type': 'mcpToolCall', 'result': {'content': [None] * 4 + [entry]}}
                    expected = normalize_item(item)['output']
                    storage = _HistoryBodies()
                    storage.add({'type': 'commandExecution', 'aggregatedOutput': 'x' * 1100000})
                    storage.add(item)
                    actual = normalize_item(item)['output']
                    self.assertEqual(len(actual), len(expected))
                    self.assertEqual(actual, expected)

    def test_large_text_in_non_image_data_round_trips_display_json(self):
        from bridge.features.sessions.model import normalize_item
        from bridge.features.sessions.store import _HistoryBodies

        tool = {'type': 'mcpToolCall', 'tool': 'js', 'result': {'data': 'a' * 1100000, 'text': 'result'}}
        expected = normalize_item(tool)
        _HistoryBodies().add(tool)
        current = normalize_item(tool)
        self.assertEqual(type(current['output']), str)
        self.assertEqual(current, expected)

    def test_mixed_tool_results_restore_the_same_nesting_limit_before_image_inspection(self):
        from bridge.features.sessions.model import normalize_item
        from bridge.features.sessions.store import _HistoryBodies
        from bridge.features.sessions.tool_images import ToolImageCache

        for kind in ('mcpToolCall', 'dynamicToolCall'):
            with self.subTest(kind=kind):
                nested = '한글' * 3000
                for _ in range(8):
                    nested = {'result': nested}
                tool = {'type': kind, 'tool': 'js', 'result': nested, 'content': [{'type': 'text', 'text': 'ok'}]}
                expected = normalize_item(tool, image_cache=ToolImageCache())
                storage = _HistoryBodies()
                storage.add({'type': 'commandExecution', 'aggregatedOutput': 'x' * 1100000})
                storage.add(tool)
                self.assertEqual(normalize_item(tool, image_cache=ToolImageCache()), expected)

    def test_touch_during_a_range_scan_rechecks_the_index_instead_of_reporting_empty_history(self):
        self.write([])
        self.make_index([{'id': 'q', 'type': 'userMessage', 'content': []},
                         {'id': 'a', 'type': 'agentMessage', 'text': 'answer'}])
        self.store.get = lambda _: self.meta
        original = self.store._index_tail
        changes = []
        def touch(*args, **kwargs):
            result = original(*args, **kwargs)
            if not changes:
                path = Path(self.meta['rollout_path'])
                stamp = path.stat()
                os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 5_000_000_000))
                changes.append(True)
            return result
        with patch.object(self.store, '_index_tail', side_effect=touch):
            result = self.store.history('thread', item_limit=1, seek=lambda *_: False)
        self.assertEqual(result.get('historyReadSource'), 'native-index')
        self.assertEqual([row['id'] for row in result['turns'][0]['items']], ['q','a'])

    def test_index_lookahead_only_needs_the_omitted_turn_identity(self):
        self.write([])
        self.make_index([{'type': 'reasoning'}, {'type': 'agentMessage', 'text': 'kept', 'id': 'a'}])
        with closing(sqlite3.connect(self.home / 'thread_history_1.sqlite')) as conn, conn:
            conn.execute("UPDATE thread_items SET item_json='invalid' WHERE rollout_ordinal=0")
        tail = self.store._indexed_history('thread', self.meta, 1)
        self.assertFalse(tail['turns'][0]['_itemsComplete'])
        self.assertEqual(tail['turns'][0]['items'][0]['text'], 'kept')
        self.assertIsNone(self.store._indexed_history('thread', self.meta, 2))
        with closing(sqlite3.connect(self.home / 'thread_history_1.sqlite')) as conn, conn:
            conn.execute('UPDATE thread_items SET item_json=NULL WHERE rollout_ordinal=0')
        self.assertIsNotNone(self.store._indexed_history('thread', self.meta, 1))

    def test_indexed_replies_recover_exact_turn_labels_outside_rollout_tail(self):
        source, offsets = [], {}
        for number, label in enumerate(({'model': 'first-model', 'effort': 'max'},
                                       {'model': 'second-model', 'effort': None,
                                        'collaboration_mode': {'settings': {'reasoning_effort': 'high'}}},
                                       {})):
            turn = f'turn-{number}'
            offsets[turn] = sum(map(len, source))
            events = [{'type': 'event_msg', 'payload': {'type': 'task_started', 'thread_id': 'thread', 'turn_id': turn}},
                      {'type': 'turn_context', 'payload': {'thread_id': 'thread', 'turn_id': turn, **label}},
                      {'type': 'irrelevant', 'payload': {'content': 'x' * 2048}}]
            source.extend((json.dumps(event) + '\n').encode() for event in events)
        self.path.write_bytes(b''.join(source))
        self.make_index([])
        with closing(sqlite3.connect(self.home / 'thread_history_1.sqlite')) as conn, conn:
            conn.execute('DELETE FROM thread_turns')
            conn.execute('ALTER TABLE thread_turns ADD COLUMN rollout_byte_offset')
            for number, (turn, offset) in enumerate(offsets.items()):
                conn.execute('INSERT INTO thread_turns VALUES(?,?,?,?,?,?,?)',
                             ('thread', turn, 'completed', None, None, None, offset))
                conn.execute('INSERT INTO thread_items VALUES(?,?,?,?)',
                             ('thread', turn, number, json.dumps({'id': turn, 'type': 'agentMessage', 'text': turn})))
        with patch('bridge.features.sessions.store.ROLLOUT_TIME_BYTES', 128):
            state = self.store._indexed_history('thread', self.meta, 20)
        self.assertEqual(state['historyReadSource'], 'native-index')
        self.assertEqual([turn['_recordedReplyLabel'] for turn in state['turns']],
                         [{'model': 'first-model', 'effort': 'max'}, {'model': 'second-model', 'effort': None},
                          {'model': None, 'effort': None}])

    def test_index_retains_bounded_rollout_time_evidence_and_stat_invalidates_cache(self):
        self.write(self.records())
        self.make_index([{'id': 'native-reply', 'type': 'agentMessage', 'text': 'same reply'}])
        def read():
            with closing(sqlite3.connect(self.home / 'thread_history_1.sqlite')) as conn, conn:
                conn.execute('UPDATE thread_history_projection_state SET next_rollout_byte_offset=?', (self.path.stat().st_size,))
            with patch.object(self.store, '_recent_range', side_effect=AssertionError('unbounded rollout reader')):
                return self.store._indexed_history('thread', self.meta, 40)['turns'][0]['items'][0]
        self.assertEqual(read().get('timestamp'), STAMP)
        self.write(self.records(completed=STAMP + 1000))
        self.assertEqual(read().get('timestamp'), STAMP + 1000)
        self.write(self.records(thread_id='other'))
        self.assertEqual(read().get('timestamp'), ISO)
        self.write(self.records(turn_id='other'))
        self.assertEqual(read().get('timestamp'), ISO)

    def test_native_index_clocks_do_not_depend_on_recent_rollout_tail(self):
        self.write(self.records() + [{'type': 'irrelevant', 'payload': {'text': 'x' * 4096}}])
        self.make_index([{'id': 'native-reply', 'type': 'agentMessage', 'text': 'same reply'}])
        with closing(sqlite3.connect(self.home / 'thread_history_1.sqlite')) as conn, conn:
            for name, kind in [('item_id', 'TEXT'), ('item_type', 'TEXT'), ('started_at_ms', 'INTEGER'), ('completed_at_ms', 'INTEGER')]:
                conn.execute(f'ALTER TABLE thread_items ADD COLUMN {name} {kind}')
            conn.execute('UPDATE thread_items SET item_id=?,item_type=?,started_at_ms=?,completed_at_ms=?',
                         ('native-reply', 'AgentMessage', STAMP - 1000, STAMP))
        with patch('bridge.features.sessions.store.ROLLOUT_TIME_BYTES', 64), \
                patch.object(self.store, '_recent_range', side_effect=AssertionError('no full rollout scan')):
            row = self.store._indexed_history('thread', self.meta, 1)['turns'][0]['items'][0]
        self.assertEqual(row.get('timestamp'), STAMP)
        self.assertEqual(row.get('_timestampSource'), 'native-index-item-completed')
        with closing(sqlite3.connect(self.home / 'thread_history_1.sqlite')) as conn, conn:
            conn.execute('UPDATE thread_items SET item_id=?', ('different-native-id',))
        with patch('bridge.features.sessions.store.ROLLOUT_TIME_BYTES', 64):
            row = self.store._indexed_history('thread', self.meta, 1)['turns'][0]['items'][0]
        self.assertNotIn('timestamp', row, 'native clock identity must agree with the selected message')

    def test_reply_metadata_survives_a_one_item_body_window_and_running_turn(self):
        source, offsets = [], {}
        for turn, model in [('older', 'old-recorded-model'), ('running', 'running-recorded-model')]:
            offsets[turn] = sum(map(len, source))
            records = [{'type': 'event_msg', 'payload': {'type': 'task_started', 'turn_id': turn}},
                       {'type': 'turn_context', 'payload': {'turn_id': turn, 'model': model, 'effort': 'high'}}]
            source.extend((json.dumps(row) + '\n').encode() for row in records)
        self.path.write_bytes(b''.join(source))
        with closing(sqlite3.connect(self.home / 'thread_history_1.sqlite')) as conn, conn:
            conn.execute('CREATE TABLE thread_items(thread_id,turn_id,rollout_ordinal,item_json,item_id,item_type,started_at_ms,completed_at_ms)')
            conn.execute('CREATE TABLE thread_turns(thread_id,turn_id,status,error_json,started_at,first_user_item_id,rollout_byte_offset)')
            conn.execute('CREATE TABLE thread_history_projection_state(thread_id,next_rollout_byte_offset)')
            conn.execute('INSERT INTO thread_history_projection_state VALUES(?,?)', ('thread', self.path.stat().st_size))
            for ordinal, (turn, offset) in enumerate(offsets.items()):
                status = 'inProgress' if turn == 'running' else 'completed'
                item = {'id': turn + '-reply', 'type': 'agentMessage', 'text': 'Reply ' + turn, 'phase': 'commentary'}
                conn.execute('INSERT INTO thread_turns VALUES(?,?,?,?,?,?,?)', ('thread', turn, status, None, None, None, offset))
                conn.execute('INSERT INTO thread_items VALUES(?,?,?,?,?,?,?,?)',
                             ('thread', turn, ordinal, json.dumps(item) if turn == 'running' else '{unread older body', item['id'], 'AgentMessage', STAMP - 1000, STAMP + ordinal))
        saved = self.store._indexed_history('thread', self.meta, 1)
        self.assertEqual(len(saved['turns']), 1, 'the body remains bounded to one item')
        live = {'id': 'thread', 'turns': [
            {'turnId': turn, 'status': 'inProgress' if turn == 'running' else 'completed',
             'items': [{'id': turn + '-reply', 'type': 'agentMessage', 'text': 'Reply ' + turn, 'phase': 'commentary'}]}
            for turn in offsets]}
        session = LiveSession('thread'); session.timeline_limit = 1
        with session.condition:
            session.set_history(saved); session.state = live; session.connected = True
            view = session.view()
        from bridge.features.sessions.timeline import Timeline
        timeline = Timeline(); timeline.update({**view, 'sequence': 1})
        self.assertEqual([(row.get('model'), row.get('effort'), row.get('timestamp')) for row in timeline.rows],
                         [('old-recorded-model', 'high', STAMP), ('running-recorded-model', 'high', STAMP + 1)])
        self.assertNotIn('timestamp', live['turns'][0]['items'][0], 'presentation cannot patch the owner state')
        from bridge.features.sessions.model import normalize_state
        from bridge.features.sessions import sync
        before = Timeline(); before.update({**normalize_state(live), 'sequence': 1})
        for key in before.process_groups:
            cached = sync.process(before, key=key)
            updated = sync.process(timeline, key=key, known={row['key']: row['version'] for row in cached['index']})
            self.assertEqual(updated['rows'], [], 'metadata arrival must reuse the cached message body')
            self.assertTrue(updated['index'][0].get('timestamp'))
            self.assertTrue(updated['index'][0].get('model'))

    def test_body_page_metadata_is_not_lost_outside_adjacent_metadata_window(self):
        self.write(self.records())
        items = [{'id': f'native-{i}', 'type': 'agentMessage', 'text': str(i), 'timestamp': STAMP + i}
                 for i in range(140)]
        self.make_index(items)
        saved = self.store._indexed_history('thread', self.meta, 140)
        session = LiveSession('thread'); session.timeline_limit = 1
        with session.condition:
            session.set_history(saved)
            session.state = {'id': 'thread', 'turns': [{'turnId': 'turn', 'status': 'completed',
                'items': [{k: v for k, v in item.items() if k != 'timestamp'} for item in items]}]}
            session.connected = True
            view = session.view()
        self.assertEqual([row.get('timestamp') for row in view['turns'][0]['messages']],
                         [STAMP + i for i in range(140)])

    def test_terminal_event_clocks_survive_rollout_tail_index_and_cache_without_using_last_message(self):
        records = self.records()
        records[0]['timestamp'] = ISO
        completion = '2026-11-10T00:02:05Z'
        records.append({'type': 'event_msg', 'timestamp': completion,
                        'payload': {'type': 'task_complete', 'turn_id': 'turn', 'thread_id': 'thread'}})
        self.write(records)
        self.make_index([{'id': 'native-reply', 'type': 'agentMessage', 'text': 'same reply'}])
        for turn_limit in (None, 1):
            with self.subTest(turn_limit=turn_limit):
                self.assertEqual(self.store._history('thread', self.meta, turn_limit)['turns'][0]['completedAt'], completion)
        with patch.object(self.store, '_recent_range', side_effect=AssertionError('unbounded rollout read')):
            for _ in range(2):
                indexed = self.store._indexed_history('thread', self.meta, 1)
                self.assertEqual(indexed['turns'][0]['completedAt'], completion)
        self.write(records[:-1])
        saved = self.store._history('thread', self.meta)
        self.assertNotIn('completedAt', saved['turns'][0])

    def test_index_converts_native_seconds_before_late_clock_enrichment(self):
        from bridge.features.sessions.model import normalize_state
        from bridge.features.sessions.timeline import Timeline
        completion = '2026-11-10T00:02:05Z'
        self.write(self.records() + [{'type': 'event_msg', 'timestamp': completion,
            'payload': {'type': 'task_complete', 'turn_id': 'turn', 'thread_id': 'thread'}}])
        self.make_index([{'id': 'native-reply', 'type': 'agentMessage', 'text': 'same reply'}])
        timeline = Timeline()
        previous = None
        for sequence, seconds in enumerate((None, 0, STAMP // 1000), 1):
            with self.subTest(seconds=seconds):
                with closing(sqlite3.connect(self.home / 'thread_history_1.sqlite')) as conn, conn:
                    conn.execute('UPDATE thread_turns SET started_at=?', (seconds,))
                state = self.store._indexed_history('thread', self.meta, 1)
                timeline.update({**normalize_state(state), 'sequence': sequence})
                page = timeline.page(1)
                row = page['rows'][0]
                self.assertEqual(row.get('turnStartedAt'), STAMP if seconds else None)
                self.assertEqual(row['turnCompletedAt'], completion)
                if seconds:
                    delta = timeline.changes(previous['sequence'], previous['epoch'], previous['before'])
                    self.assertEqual(delta['rows'][0]['turnStartedAt'], STAMP)
                    self.assertEqual(delta['rows'][0]['key'], previous['rows'][0]['key'])
                    self.assertEqual(delta['rows'][0]['version'], previous['rows'][0]['version'])
                previous = page

    def test_terminal_event_joins_only_its_native_turn_and_thread(self):
        from bridge.features.sessions.store import rollout_message_times
        terminal = {'type': 'event_msg', 'timestamp': ISO,
                    'payload': {'type': 'turn_aborted', 'turn_id': 'turn', 'thread_id': 'thread'}}
        for payload in ({'turn_id': 'other'}, {'thread_id': 'other'}):
            self.write(self.records() + [{**terminal, 'payload': {**terminal['payload'], **payload}}])
            self.assertNotIn('completedAt', self.store._history('thread', self.meta)['turns'][0])
        self.write(self.records() + [terminal])
        saved = self.store._history('thread', self.meta)['turns'][0]
        self.assertEqual((saved['status'], saved['completedAt']), ('interrupted', ISO))
        self.write([terminal, terminal])
        self.assertEqual(rollout_message_times(self.path.read_bytes(), 'thread', True)[1], {})
        self.write([{**terminal, 'payload': {'type': 'task_complete'}}])
        self.assertEqual(rollout_message_times(self.path.read_bytes(), 'thread', True)[1], {})

    def test_index_never_joins_duplicate_ids_or_same_text_with_different_ids(self):
        self.write(self.records())
        self.make_index([{'id': 'native-reply', 'type': 'agentMessage', 'text': 'same reply'},
                         {'id': 'native-reply', 'type': 'agentMessage', 'text': 'same reply'},
                         {'id': 'different', 'type': 'agentMessage', 'text': 'same reply'}])
        rows = self.store._indexed_history('thread', self.meta, 40)['turns'][0]['items']
        self.assertTrue(all('timestamp' not in row for row in rows))

    def test_index_preserves_item_native_timestamp_and_rejects_repeated_rollout_keys(self):
        self.write(self.records())
        self.make_index([{'id': 'native-reply', 'type': 'agentMessage', 'text': 'reply', 'timestamp': STAMP - 1000}])
        row = self.store._indexed_history('thread', self.meta, 40)['turns'][0]['items'][0]
        self.assertEqual(row['timestamp'], STAMP - 1000)
        from bridge.features.sessions.store import rollout_message_times
        records = self.records()
        records.append(records[-1])
        self.write(records)
        self.assertEqual(rollout_message_times(self.path.read_bytes(), 'thread'), {})

    def test_index_time_scan_is_bounded_skips_partial_first_line_and_is_thread_scoped(self):
        terminal = {'type': 'event_msg', 'timestamp': ISO,
                    'payload': {'type': 'task_complete', 'turn_id': 'turn', 'thread_id': 'thread'}}
        line = (json.dumps(self.records()[-1]) + '\n' + json.dumps(terminal) + '\n').encode()
        self.path.write_bytes(b'incomplete-record' * 1000 + b'\n' + line)
        opened, sizes = Path.open, []
        class Reader:
            def __init__(self, stream): self.stream = stream
            def __enter__(self): return self
            def __exit__(self, *args): self.stream.close()
            def fileno(self): return self.stream.fileno()
            def seek(self, offset): return self.stream.seek(offset)
            def read(self, size):
                sizes.append(size)
                return self.stream.read(size)
        with patch('bridge.features.sessions.store.ROLLOUT_TIME_BYTES', 512), \
                patch.object(Path, 'open', autospec=True, side_effect=lambda path, *args, **kwargs: Reader(opened(path, *args, **kwargs))):
            times = self.store._indexed_message_times('thread', self.path, self.path.stat())
            self.assertEqual(times[('turn', 'native-reply', 'agentMessage', 'assistant')][0], STAMP)
            self.assertEqual(self.store._indexed_message_times('thread', self.path, self.path.stat()), times)
            messages, completed = self.store._indexed_message_times('thread', self.path, self.path.stat(), True)
            self.assertEqual(messages, times)
            self.assertEqual(completed, {'turn': ISO})
            self.assertEqual(sizes, [512])
            self.assertEqual(self.store._indexed_message_times('other', self.path, self.path.stat()), {})
            self.assertEqual(sizes, [512, 512])

    def test_swapped_handle_cannot_supply_times_or_usage_for_the_original_file(self):
        self.write([*self.records(), {'type': 'event_msg', 'payload': {'type': 'token_count',
                    'info': {'last_token_usage': {'total_tokens': 123}}}}])
        other = self.home / 'other.jsonl'
        other.write_bytes(self.path.read_bytes().replace(b'native-reply', b'other--reply').replace(b'123', b'456'))
        stat = self.path.stat()
        original = Path.open
        with patch.object(Path, 'open', lambda path, *args, **kw: original(other, *args, **kw)):
            with self.assertRaises(OSError):
                self.store._indexed_message_times('thread', self.path, stat)
            with patch.object(self.store, 'get', return_value=self.meta), self.assertRaises(OSError):
                self.store.history_status('thread', include_usage=True)
        self.assertFalse(self.store.history_cache)
        self.assertIn(('turn', 'native-reply', 'agentMessage', 'assistant'),
                      self.store._indexed_message_times('thread', self.path, stat))
        with patch.object(self.store, 'get', return_value=self.meta):
            self.assertEqual(self.store.history_status('thread', include_usage=True)['tokenUsage']['last']['totalTokens'], 123)

    def test_same_file_rewrite_does_not_attach_new_usage_to_an_old_revision(self):
        self.write([{'type': 'event_msg', 'payload': {'type': 'token_count',
                    'info': {'last_token_usage': {'total_tokens': 123}}}}])
        opened = Path.open
        stamp = self.path.stat()
        data = self.path.read_bytes()

        def rewrite(path, *args, **kwargs):
            with opened(path, 'wb') as stream:
                stream.write(data.replace(b'123', b'456'))
            os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 2_000_000_000))
            return opened(path, *args, **kwargs)

        with patch.object(self.store, 'get', return_value=self.meta):
            with patch.object(Path, 'open', rewrite), self.assertRaises(OSError):
                self.store.history_status('thread', include_usage=True)
            self.assertEqual(self.store.history_status('thread', include_usage=True)['tokenUsage']['last']['totalTokens'], 456)

    def test_index_rejects_rollout_mutation_during_time_scan(self):
        self.write(self.records())
        self.make_index([{'id': 'native-reply', 'type': 'agentMessage', 'text': 'reply'}])
        read = self.store._indexed_message_times
        def changed(*args, **kwargs):
            result = read(*args, **kwargs)
            with self.path.open('ab') as stream:
                stream.write(b'\n')
            return result
        original_size = self.path.stat().st_size
        with patch.object(self.store, '_indexed_message_times', side_effect=changed):
            self.assertIsNone(self.store._indexed_history('thread', self.meta, 40))
        self.assertEqual(self.path.stat().st_size, original_size + 1)

    def test_history_reopens_a_growing_index_without_reading_the_raw_turns(self):
        self.write(self.records())
        self.make_index([{'id': 'native-reply', 'type': 'agentMessage', 'text': 'same reply'}])
        read = self.store._indexed_message_times
        def append_once(*args, **kwargs):
            result = read(*args, **kwargs)
            if times.call_count == 1:
                with self.path.open('ab') as stream:
                    stream.write(b'{"type":"event_msg","payload":{"type":"task_complete"}}\n')
                with closing(sqlite3.connect(self.home / 'thread_history_1.sqlite')) as conn, conn:
                    conn.execute('UPDATE thread_history_projection_state SET next_rollout_byte_offset=?',
                                 (self.path.stat().st_size,))
                    conn.execute('INSERT INTO thread_items VALUES(?,?,?,?)', ('thread', 'turn', 1,
                                 json.dumps({'id': 'last', 'type': 'agentMessage', 'text': 'latest'})))
            return result
        with patch.object(self.store, 'get', return_value=self.meta), \
                patch.object(self.store, '_indexed_message_times', side_effect=append_once) as times, \
                patch.object(self.store, '_history', side_effect=AssertionError('raw fallback')):
            saved = self.store.history('thread', turn_limit=2, item_limit=40)
        self.assertEqual(times.call_count, 2)
        self.assertEqual(saved['_historyRevision'][2], self.path.stat().st_size)
        self.assertEqual([row['id'] for row in saved['turns'][0]['items']], ['native-reply', 'last'])

    def test_past_range_keeps_a_single_pinned_read_during_continuous_appends(self):
        from bridge.features.sessions import sync
        self.write(self.records())
        self.make_index([{'id': 'q', 'type': 'userMessage', 'content': []},
                         {'id': 'a', 'type': 'agentMessage', 'text': 'reply'}])
        original_size = self.path.stat().st_size
        read = self.store._indexed_message_times

        def append(*args, **kwargs):
            result = read(*args, **kwargs)
            with self.path.open('ab') as stream:
                stream.write(b'{}\n')
            with closing(sqlite3.connect(self.home / 'thread_history_1.sqlite')) as conn, conn:
                conn.execute('UPDATE thread_history_projection_state SET next_rollout_byte_offset=?',
                             (self.path.stat().st_size,))
            return result

        with patch.object(self.store, 'get', return_value=self.meta), \
                patch.object(self.store, '_indexed_message_times', side_effect=append) as times, \
                patch.object(self.store, '_history', side_effect=AssertionError('raw fallback')):
            saved = self.store.history('thread', turn_limit=2, item_limit=1,
                                       seek=sync.RangeAnchor(sync.item_key('turn', 'q', 'userMessage')))
        self.assertEqual(times.call_count, 1)
        self.assertEqual(saved['_historyRevision'][2], original_size)
        self.assertEqual([row['id'] for row in saved['turns'][0]['items']], ['q', 'a'])

    def test_moving_recent_window_keeps_its_read_revision_and_sees_the_append_next_time(self):
        from bridge.features.sessions import sync
        self.write(self.records())
        self.make_index([{'id': 'q', 'type': 'userMessage', 'content': []},
                         {'id': 'a', 'type': 'agentMessage', 'text': 'reply'}])
        read = self.store._indexed_message_times
        initial = self.path.stat().st_size

        def append(*args, **kwargs):
            result = read(*args, **kwargs)
            with self.path.open('ab') as stream:
                stream.write(b'{}\n')
            with closing(sqlite3.connect(self.home / 'thread_history_1.sqlite')) as conn, conn:
                conn.execute('UPDATE thread_history_projection_state SET next_rollout_byte_offset=?',
                             (self.path.stat().st_size,))
                conn.execute('INSERT INTO thread_items VALUES(?,?,?,?)', ('thread', 'turn', 1 + times.call_count,
                             json.dumps({'id': 'more-' + str(times.call_count), 'type': 'agentMessage', 'text': 'more'})))
            return result

        with patch.object(self.store, 'get', return_value=self.meta), \
                patch.object(self.store, '_indexed_message_times', side_effect=append) as times, \
                patch.object(self.store, '_history', side_effect=AssertionError('raw fallback')):
            for count, ids in enumerate((['q', 'a'], ['q', 'a', 'more-1'])):
                saved = self.store.history('thread', turn_limit=2, item_limit=1, seek=sync.RecentAnchor())
                self.assertEqual(saved['_historyRevision'][2], initial + count * 3)
                self.assertEqual([row['id'] for row in saved['turns'][0]['items']], ids)
                self.assertEqual(times.call_count, count + 1)

    def test_small_history_requests_bound_sqlite_body_reads_with_and_without_order_index(self):
        self.write(self.records())
        self.make_index([{'id': str(i), 'type': 'agentMessage', 'text': str(i)} for i in range(120)])
        with closing(sqlite3.connect(self.home / 'thread_history_1.sqlite')) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute('ALTER TABLE thread_items RENAME TO originals')
            reads = []
            def body(value):
                reads.append(1)
                return value
            conn.create_function('body', 1, body)
            conn.execute('CREATE VIEW thread_items AS SELECT thread_id, turn_id, rollout_ordinal, '
                         'body(item_json) AS item_json FROM originals')
            for indexed in (False, True):
                if indexed:
                    conn.execute('CREATE INDEX ordering ON originals(thread_id,rollout_ordinal)')
                for hidden in (0, 10):
                    with self.subTest(indexed=indexed, hidden=hidden):
                        conn.execute("UPDATE originals SET item_json=json_set(item_json,'$.type',"
                                     "CASE WHEN rollout_ordinal>=? THEN 'strictReviewNotice' ELSE 'agentMessage' END)",
                                     (120-hidden,))
                        reads.clear()
                        rows = self.store._index_tail(conn, self.path, 'thread', self.path.stat(), 4, {})
                        self.assertEqual([r['item']['id'] for r in rows[:-1]],
                                         [str(119-hidden-i) for i in range(3)])
                        self.assertEqual(rows[-1], {'turn_id': 'turn', 'partial': {'turn': 0}})
                        self.assertLessEqual(len(reads), hidden + 8)

    def test_short_projection_lag_releases_the_read_transaction_and_preserves_the_latest_row(self):
        from bridge.features.sessions import sync
        self.write(self.records())
        self.make_index([{'id': 'last', 'type': 'agentMessage', 'text': 'latest'}])
        with self.path.open('ab') as stream:
            stream.write(b'{}\n')

        def project(_):
            # A writer must be able to commit between snapshots, including in rollback mode.
            with closing(sqlite3.connect(self.home / 'thread_history_1.sqlite', timeout=0)) as conn, conn:
                conn.execute('UPDATE thread_history_projection_state SET next_rollout_byte_offset=?',
                             (self.path.stat().st_size,))

        with patch.object(self.store, 'get', return_value=self.meta), \
                patch('bridge.features.sessions.store.time.sleep', side_effect=project) as wait, \
                patch.object(self.store, '_history', side_effect=AssertionError('premature raw fallback')):
            saved = self.store.history('thread', turn_limit=2, item_limit=1, seek=sync.RecentAnchor())
        self.assertEqual(wait.call_count, 1)
        self.assertEqual(saved['turns'][0]['items'][0]['id'], 'last')
        self.assertEqual(saved['_historyRevision'][2], self.path.stat().st_size)

    def test_permanently_behind_or_ahead_projection_cannot_starve_the_fallback(self):
        self.write(self.records())
        self.make_index([{'id': 'last', 'type': 'agentMessage', 'text': 'latest'}])
        for delta in (-2, 1):
            with closing(sqlite3.connect(self.home / 'thread_history_1.sqlite')) as conn, conn:
                conn.execute('UPDATE thread_history_projection_state SET next_rollout_byte_offset=?',
                             (self.path.stat().st_size + delta,))
            with patch.object(self.store, 'get', return_value=self.meta), \
                    patch('bridge.features.sessions.store.time.sleep') as wait, \
                    patch.object(self.store, '_history', return_value={'turns': []}) as raw:
                self.store.history('thread', turn_limit=2, item_limit=1)
            raw.assert_called_once()
            self.assertEqual(wait.call_count, 2 if delta < 0 else 0)
            self.assertLess(sum(call.args[0] for call in wait.call_args_list), .2)

    def test_pending_index_fallback_keeps_source_identity_and_refreshes_only_its_revision(self):
        from bridge.features.sessions.store import HistoryIndexPending, HistoryRevisionChanged
        for mutation in ('unchanged', 'append', 'replace', 'shrink', 'remove', 'cwd', 'path'):
            with self.subTest(mutation=mutation):
                self.store.history_cache.clear()
                self.write(self.records())
                other = self.path.with_name('other.jsonl')
                other.write_bytes(self.path.read_bytes())
                current = dict(self.meta)
                if mutation == 'cwd':
                    current['cwd'] = '/changed'
                elif mutation == 'path':
                    current['rollout_path'] = str(other)
                checks = []

                def behind(*args, **kwargs):
                    stamp = self.path.stat()
                    checks.append(stamp)
                    if len(checks) == 3:
                        if mutation == 'replace':
                            other.replace(self.path)
                        elif mutation == 'shrink':
                            self.path.write_bytes(b'')
                        elif mutation == 'remove':
                            self.path.unlink()
                        elif mutation == 'append':
                            with self.path.open('ab') as stream:
                                stream.write(b'{}\n')
                    raise HistoryIndexPending(stamp, 'segment')

                with patch.object(self.store, 'get', side_effect=[self.meta, current]), \
                        patch.object(self.store, '_indexed_snapshot', behind), \
                        patch('bridge.features.sessions.store.time.sleep'):
                    if mutation in ('unchanged', 'append'):
                        saved = self.store.history('thread', item_limit=40)
                        self.assertEqual([t['turnId'] for t in saved['turns']], ['turn'])
                        self.assertEqual(saved.get('_pendingIndex'), 'segment' if mutation == 'unchanged' else None)
                    else:
                        with self.assertRaises(HistoryRevisionChanged):
                            self.store.history('thread', item_limit=40)
                        self.assertFalse(self.store.history_cache)
                    self.assertEqual(len(checks), 3)

    def test_index_retry_requires_same_growing_file_and_falls_back_once(self):
        for mutation in ('append', 'replace', 'shrink', 'rewrite', 'unchanged', 'rebind'):
            with self.subTest(mutation=mutation):
                self.write(self.records())
                checked = []
                def missed(*args):
                    checked.append(self.path.stat())
                    if mutation in ('append', 'rebind'):
                        with self.path.open('ab') as stream:
                            stream.write(b'\n')
                    elif mutation == 'replace':
                        new = self.path.with_suffix('.new')
                        new.write_bytes(self.path.read_bytes() + b'\n')
                        new.replace(self.path)
                    elif mutation == 'shrink':
                        self.path.write_bytes(b'')
                    elif mutation == 'rewrite':
                        self.path.write_bytes(b' ' * self.path.stat().st_size)
                current = {**self.meta, 'cwd': '/other'} if mutation == 'rebind' else self.meta
                with patch.object(self.store, 'get', side_effect=[self.meta, current]), \
                        patch.object(self.store, '_indexed_history', side_effect=missed) as read, \
                        patch.object(self.store, '_history', return_value='raw') as raw:
                    if mutation == 'rebind':
                        with self.assertRaises(OSError):
                            self.store.history('thread', turn_limit=2, item_limit=40)
                        raw.assert_not_called()
                        self.assertEqual(read.call_count, 1)
                        continue
                    self.assertEqual(self.store.history('thread', turn_limit=2, item_limit=40), 'raw')
                self.assertEqual(read.call_count, 2 if mutation == 'append' else 1)
                raw.assert_called_once_with('thread', self.meta, 2, pinned=checked[-1])
