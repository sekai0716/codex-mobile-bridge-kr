import json
import hashlib
import copy
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import ANY, Mock, patch

import test_bridge
from bridge.app.service import Bridge
from bridge.clients.codex.ipc import IPCError
from bridge.clients.manager import DesktopSessions
from bridge.features.sessions import sync
from bridge.features.sessions.model import merge_saved_turn_messages
from bridge.features.sessions.store import _live_rollout_activity
from bridge.features.sessions.timeline import Timeline
from relay.protocol import validate


def example_turns():
    return [{
        'id': f'turn-{i}', 'status': 'completed', 'messages': [
            {'id': f'question-{i}', 'role': 'user', 'kind': 'userMessage', 'text': f'question-{i}'},
            {'id': f'tool-{i}', 'role': 'activity', 'kind': 'commandExecution', 'text': f'PRIVATE_OUTPUT-{i}'},
            {'id': f'answer-{i}', 'role': 'assistant', 'kind': 'agentMessage', 'text': f'answer-{i}'},
        ],
    } for i in range(65)]


def projection(turns, sequence=1, **meta):
    timeline = Timeline()
    timeline.update({'sequence': sequence, 'turns': turns, **meta}, conversation=True)
    return timeline


class DesktopSnapshotEvidenceTests(unittest.TestCase):
    def test_shared_snapshot_failure_never_resubscribes(self):
        ipc = Mock()
        ipc.is_shared_owner.return_value = True
        ipc.hosted_snapshot_refresh = True
        ipc.request.side_effect = IPCError('transient read failure')
        bridge = SimpleNamespace(ipc=ipc, native_host='local')
        with self.assertRaises(IPCError):
            Bridge._request_desktop_snapshot(bridge, 'thread', 'owner')
        ipc.request.assert_called_once_with('thread-follower-refresh-snapshot', {'conversationId': 'thread'},
                                           target='owner', host='local', timeout=2, deadline=ANY)
        ipc.follow.assert_not_called()
        ipc.reset_mock()
        ipc.hosted_snapshot_refresh = False
        self.assertFalse(Bridge._request_desktop_snapshot(bridge, 'thread', 'owner'))
        ipc.request.assert_not_called()
        ipc.follow.assert_not_called()

    def test_recent_terminal_anchors_next_turn_without_the_prior_start(self):
        turns = {'turns': [{'turnId': 'previous', 'status': 'completed', 'items': []}]}
        evidence = {'previous': {'status': 'completed'}, 'new': {'started': True}}
        self.assertEqual(Bridge._desktop_snapshot_behind(turns, evidence), ('new-turn', 'new', None, None))
        self.assertEqual(Bridge._desktop_snapshot_behind(turns, {'new': {'status': 'completed'}}),
                         ('unanchored', 'new', 'completed', None))

    def test_rollout_evidence_requires_item_identity_and_ignores_metadata(self):
        def record(kind, **fields):
            return json.dumps({'type': 'event_msg', 'payload': {'type': kind, **fields}}).encode()

        message = {'type': 'AgentMessage', 'id': 'answer'}
        raw = b'\n'.join([
            record('task_complete', turn_id='previous'),
            record('task_started', turn_id='new'),
            record('item_completed', thread_id='other', turn_id='new', item=message),
            record('item_completed', thread_id='thread', item=message),
            record('item_completed', turn_id='new', item=message),
            record('token_count', thread_id='thread', turn_id='new'),
        ])
        expected = {'previous': {'status': 'completed'}, 'new': {'started': True}}
        self.assertEqual(_live_rollout_activity(raw, 'thread'), expected)
        raw += b'\n' + record('item_completed', thread_id='thread', turn_id='new', item=message)
        self.assertEqual(_live_rollout_activity(raw, 'thread')['new'], {'started': True, 'message': 'answer'})

    def test_later_reply_does_not_hide_missing_saved_user_message(self):
        def record(kind, **fields):
            return json.dumps({'type': 'event_msg', 'payload': {
                'type': kind, 'thread_id': 'thread', 'turn_id': 'turn', **fields}}).encode()

        raw = b'\n'.join([
            record('task_started'),
            record('item_completed', item={'type': 'UserMessage', 'id': 'first-user'}),
            record('item_completed', item={'type': 'SteeringUserMessage', 'id': 'steering'}),
            record('item_completed', item={'type': 'AgentMessage', 'id': 'final'}),
            record('task_complete'),
        ])
        native = {'turnId': 'turn', 'status': 'completed', 'items': [
            {'type': 'userMessage', 'id': 'first-user'}, {'type': 'agentMessage', 'id': 'final'},
        ]}

        def behind(turn):
            return Bridge._desktop_snapshot_behind({'turns': [turn]}, _live_rollout_activity(raw, 'thread'))

        self.assertEqual(behind(native), ('message', 'turn', 'steering'))
        self.assertIsNone(behind({**native, '_itemsComplete': False}))
        self.assertIsNone(behind({**native, 'items': [native['items'][0],
            {'type': 'steeringUserMessage', 'id': 'steering'}, native['items'][1]]}))

        request = str(uuid.uuid4())
        raw = b'\n'.join([record('task_started'), record('item_completed', item={
            'type': 'UserMessage', 'id': 'saved-id', 'clientId': request,
        })])
        self.assertIsNone(behind({'turnId': 'turn', 'status': 'inProgress', 'items': [
            {'type': 'userMessage', 'id': 'native-id', 'clientId': request}]}))


class TimelineSyncTests(unittest.TestCase):
    def test_process_prefix_survives_tail_updates_but_detects_earlier_edits(self):
        def pages(steps, edited=False):
            turn = {'id': 'run', 'status': 'inProgress', 'messages': [
                {'id': f'step-{i}', 'role': 'activity', 'kind': 'commandExecution',
                 'text': 'changed' if edited and i == 0 else str(i)} for i in range(steps)]}
            timeline = projection([turn])
            key, = timeline.process_groups
            latest = sync.process(timeline, key=key, after='latest', limit=3)
            earlier = sync.process(timeline, key=key, before=latest['previous'], limit=2)
            return latest, earlier

        recent, earlier = pages(10)
        cursor = recent['previous']
        self.assertEqual(recent['processPrefixes'][cursor], earlier['processPrefixes'][cursor])
        self.assertIn(earlier['previous'], earlier['processPrefixes'])
        appended, _ = pages(11)
        boundary = appended['previous']
        self.assertEqual(recent['processPrefixes'][boundary], appended['processPrefixes'][boundary])
        changed, _ = pages(11, edited=True)
        self.assertNotEqual(appended['processPrefixes'][boundary], changed['processPrefixes'][boundary])

    def test_cached_range_keeps_the_user_request_identity_without_resending_body(self):
        turn = example_turns()[0]
        turn['messages'][0]['requestId'] = 'submitted-once'
        timeline = projection([turn])
        recent = sync.read(timeline, 'recent')
        question = recent['index'][0]
        warm = sync.read(timeline, 'range', start=question['key'], end=question['key'],
                         known={question['key']: question['version']})
        self.assertEqual(warm['rows'], [])
        self.assertEqual(warm['unchanged'], [question['key']])
        self.assertEqual(warm['index'][0]['requestId'], 'submitted-once')

    def test_saved_tail_fills_an_answer_after_a_known_question_before_next_input(self):
        from bridge.app.service import LiveSession
        from bridge.features.sessions.model import normalize_state

        thread = test_bridge.THREAD
        session = LiveSession(thread)
        user = {'type': 'userMessage', 'id': 'open', 'content': [{'type': 'text', 'text': 'Start'}]}
        ask = {'type': 'agentMessage', 'id': 'ask', 'phase': 'final_answer', 'text': 'Which?',
               'questions': [{'title': 'Which?'}]}
        final = {'type': 'agentMessage', 'id': 'final', 'phase': 'final_answer', 'text': 'Done'}
        native = {'id': thread, 'turns': [{'turnId': 'a', 'status': 'inProgress', 'items': [user, ask]}]}
        view = normalize_state(native)
        for messages, expected in [([user, ask, final], ['Start', 'Which?', 'Done']),
                                   ([user, final], ['Start', 'Which?']),
                                   ([user, final, ask], ['Start', 'Which?'])]:
            saved = {'id': thread, 'turns': [
                {'turnId': 'a', 'status': 'completed', 'items': messages},
                {'turnId': 'b', 'status': 'inProgress', 'items': [{**user, 'id': 'next'}]}]}
            projected = Bridge._project_saved_tail(object(), session, view, native, saved, set())
            self.assertEqual([[m['text'] for m in turn['messages']] for turn in projected['turns']], [expected, ['Start']])
            self.assertEqual(projected['turns'][0]['status'], 'inProgress')
            self.assertEqual(projected['requests'], view['requests'])
        self.assertEqual(len(view['turns'][0]['messages']), 2)

    def test_omitted_question_stays_inactive_and_allows_the_saved_final(self):
        from bridge.app.service import LiveSession
        from bridge.clients.codex.cli_session import CliSessions
        from bridge.features.sessions.model import normalize_state

        thread = test_bridge.THREAD
        user = {'type': 'userMessage', 'id': 'open', 'content': [{'type': 'text', 'text': 'Start'}]}
        ask = {'type': 'agentMessage', 'id': 'ask', 'phase': 'final_answer', 'text': 'Which?',
               'questions': [{'title': 'Which?'}]}
        final = {'type': 'agentMessage', 'id': 'final', 'phase': 'final_answer', 'text': 'Done'}
        plain = {key: value for key, value in ask.items() if key != 'questions'}
        saved = {'id': thread, 'turns': [
            {'turnId': 'a', 'status': 'completed', 'items': [user, ask, final]},
            {'turnId': 'b', 'status': 'inProgress', 'items': [{**user, 'id': 'next'}]}]}
        restored = CliSessions._completed_items('a', [user, ask], [user])
        for previous in ([user, ask], restored):
            for incoming in ([], [plain], [dict(plain, questions=[])], [dict(plain, text='Changed')]):
                with self.subTest(restored=previous is restored, incoming=incoming):
                    updated = [CliSessions._merge_streamed_item(previous[1], row) for row in incoming]
                    items = CliSessions._completed_items('a', previous, [user, *updated])
                    native = {'id': thread, 'turns': [{'turnId': 'a', 'status': 'completed', 'items': items}]}
                    projected = Bridge._project_saved_tail(object(), LiveSession(thread), normalize_state(native),
                                                           native, saved, set())
                    self.assertEqual(projected['requests'], [])
                    expected = ['Start', 'Changed'] if items[1]['text'] == 'Changed' else ['Start', 'Which?', 'Done']
                    self.assertEqual([[m['text'] for m in t['messages']] for t in projected['turns']], [expected, ['Start']])

    def test_saved_final_follows_native_only_progress(self):
        question = {'id': 'question', 'role': 'user', 'kind': 'userMessage'}
        progress = {'id': 'progress', 'role': 'assistant', 'kind': 'agentMessage', 'phase': 'commentary'}
        final = {'id': 'final', 'role': 'assistant', 'kind': 'agentMessage', 'phase': 'final_answer'}
        saved = {'id': 'turn', 'messages': [question, final]}
        self.assertEqual(merge_saved_turn_messages([question, progress], saved, include_answer=True),
                         [question, progress, final])

    def test_restored_opener_is_the_only_original_user_message(self):
        question = {'id': 'question', 'role': 'user', 'kind': 'userMessage', '_firstUser': True}
        steering = {'id': 'steering', 'role': 'user', 'kind': 'steeringUserMessage', '_firstUser': True}
        saved = {'id': 'turn', 'messages': [question, {**steering, '_firstUser': False}]}
        merged = merge_saved_turn_messages([steering], saved, include_answer=False)
        timeline = projection([{'id': 'turn', 'messages': merged}])
        self.assertEqual([row['originalQuestion'] for row in sync.read(timeline, 'recent')['rows']], [True, False])
        self.assertTrue(steering['_firstUser'], 'the live message metadata must not be mutated')

    def test_opening_source_requires_a_stable_turn_and_a_known_first_input(self):
        from bridge.features.sessions.model import normalize_state

        def project(items, **options):
            turn = {'turnId': 'turn-id', 'items': items, 'status': 'inProgress',
                    'params': {'input': [{'type': 'text', 'text': 'same'}]}, **options}
            result = sync.read(projection(normalize_state({'id': 'thread', 'turns': [turn]}, False)['turns']), 'recent')
            self.assertEqual([r.get('openingSource') for r in result['rows']],
                             [r.get('openingSource') for r in result['index']])
            return [r.get('openingSource') for r in result['rows']]

        first = {'type': 'userMessage', 'id': 'first', 'content': [{'type': 'text', 'text': 'same'}]}
        second = {**first, 'id': 'second'}
        self.assertEqual(project([]), ['placeholder'])
        self.assertEqual(project([first, second]), ['confirmed', None])
        self.assertEqual(project([second], itemsPagination={'hasLoadedOldest': False}), [None])
        self.assertEqual(project([first], turnId=None), [None])
        self.assertEqual(project([{**first, 'type': 'steeringUserMessage'}]), [None])

    def test_file_edit_body_uses_selected_file_and_its_current_version(self):
        turn = example_turns()[0]
        patch = '@@ -1 +1 @@\n-before\n+after\n'
        turn['fileChanges'] = [{'path': 'file.txt', 'added': 1, 'removed': 1, 'diff': patch}]
        timeline = projection([turn])
        footer = next(row for row in timeline.rows if row.get('fileSummary'))
        key, version = footer['key'], footer['version']
        mode, options = sync.parse_query({'mode': ['body'], 'key': [key], 'version': [version], 'file': ['0']})
        body = sync.read(timeline, mode, **options)
        self.assertEqual((body['fileIndex'], body['text']), (0, patch))
        self.assertEqual(sync.body(timeline, key=key, version=version)['text'], '')
        with self.assertRaises(ValueError):
            sync.body(timeline, key=key, version='0' * 24, file=0)

    def test_changed_process_cursors_are_recoverable_without_replaying_a_write(self):
        timeline = projection(example_turns()[:1])
        key = next(iter(timeline.process_groups))
        for options in ({'key': 'process-missing'}, {'key': key, 'after': 'removed'},
                        {'key': key, 'before': 'removed'}):
            with self.assertRaises(sync.SyncCursorChanged) as error:
                sync.process(timeline, **options)
            self.assertEqual(error.exception.code, 'sync_cursor_changed')
        self.assertTrue(sync.process(timeline, key=key)['rows'])

    def test_exact_range_does_not_delete_cached_children_hidden_by_process_groups(self):
        timeline = projection(example_turns()[:2], syncSourceComplete=True)
        recent = sync.read(timeline, 'recent')
        group = next(iter(timeline.process_groups))
        process = sync.process(timeline, key=group)
        child = process['index'][0]
        ranged = sync.read(timeline, 'range', start=recent['range']['start'], end=recent['range']['end'],
                           known={child['key']: child['version']})
        self.assertTrue(ranged['range']['complete'])
        self.assertNotIn(child['key'], {row['key'] for row in ranged['index']})
        self.assertEqual(ranged['deleted'], [])

    def test_failed_turn_exposes_its_recorded_reason_on_cached_reopen(self):
        turn = {'id': 'failed', 'status': 'failed', 'error': {'message': 'Tool permission denied'},
                'messages': [{'id': 'tool', 'role': 'activity', 'kind': 'commandExecution', 'text': 'private output'}]}
        timeline = projection([turn])
        first = sync.read(timeline, 'recent')
        warm = sync.read(timeline, 'recent', ifVersion=first['version'])
        self.assertFalse(warm['rows'])
        self.assertEqual((warm['turns'][0]['status'], warm['turns'][0]['error']), ('failed', 'Tool permission denied'))

    def test_reply_metadata_refreshes_page_and_watch_without_resending_body(self):
        messages = [
            {'id': 'first', 'turnId': 'one', 'role': 'assistant', 'text': 'first body'},
            {'id': 'note', 'turnId': 'one', 'role': 'assistant', 'phase': 'commentary', 'text': 'note body'},
            {'id': 'next', 'turnId': 'two', 'role': 'assistant', 'text': 'another body'},
        ]
        session = {'status': 'idle', 'model': 'current-setting', 'effort': 'high'}
        old = projection(DesktopSessions._history_turns(messages, session))
        old_page = sync.page(old, 'recent')
        old_group, = old.process_groups
        old_process = sync.process(old, key=old_group)
        messages[0].update(model='recorded-first', effort='max')
        messages[1].update(model='recorded-note', effort='low', timestamp=1700000000000)
        messages[2].update(model='recorded-next', effort='off')
        current = projection(DesktopSessions._history_turns(messages, session))
        known = {row['key']: row['version'] for row in old_page['index']}
        page = sync.page(current, 'recent', known=known, ifVersion=old_page['version'])
        self.assertTrue(all(row.get('kind') == 'processPage' for row in page['rows']))
        self.assertFalse(page['notModified'])
        self.assertEqual([(row['model'], row['effort']) for row in page['index'] if row['role'] == 'assistant'],
                         [('recorded-first', 'max'), ('recorded-next', None)])
        known_process = {row['key']: row['version'] for row in old_process['index']}
        process = sync.process(current, key=old_group, known=known_process)
        self.assertEqual(process['rows'], [])
        self.assertEqual([(row['model'], row['effort']) for row in process['index']], [('recorded-note', 'low')])
        self.assertEqual(process['index'][0]['timestamp'], 1700000000000)
        self.assertNotEqual(current.conversation_rows[1]['version'], old.conversation_rows[1]['version'])
        self.assertNotEqual(sync.watch(current)['version'], sync.watch(old)['version'])
        self.assertEqual(sync.body(current, key=page['index'][0]['key'], ifVersion=page['index'][0]['version'])['notModified'], True)
        messages[1]['timestamp'] += 1000
        clock_update = projection(DesktopSessions._history_turns(messages, session))
        self.assertNotEqual(sync.watch(clock_update)['version'], sync.watch(current)['version'])
        self.assertNotEqual(clock_update.conversation_rows[1]['version'], current.conversation_rows[1]['version'])
        updated_process = sync.process(clock_update, key=old_group, known={row['key']: row['version'] for row in process['index']})
        self.assertEqual(updated_process['rows'], [])
        self.assertEqual(updated_process['index'][0]['timestamp'], 1700000001000)

    def test_recent_counts_primary_and_adds_initial_input_through_long_process(self):
        turn = {'id': 'long', 'status': 'inProgress', 'messages': [
            {'id': 'initial', 'kind': 'userMessage', 'role': 'user', 'text': 'initial'},
            *({'id': f'tool-{i}', 'kind': 'commandExecution', 'role': 'activity', 'text': 'private'} for i in range(1005)),
            *({'id': f'supplement-{i}', 'kind': 'steeringUserMessage', 'role': 'user', 'text': f'supplement-{i}'} for i in range(23)),
            {'id': 'final', 'kind': 'agentMessage', 'role': 'assistant', 'text': 'final'},
        ]}
        timeline = projection([turn])
        response = sync.read(timeline, 'recent')
        texts = [row['text'] for row in response['rows'] if sync.primary(row)]
        self.assertEqual(texts, ['initial', *(f'supplement-{i}' for i in range(4, 23)), 'final'])
        self.assertEqual(len(response['turns'][0]['processes']), 1)
        group = response['turns'][0]['processes'][0]['key']
        self.assertNotIn('private', json.dumps(response))
        latest = sync.read(timeline, 'process', key=group)
        self.assertTrue(latest['hasEarlier'])
        self.assertFalse(latest['hasMore'])
        index_only = sync.read(timeline, 'process', key=group, indexOnly=True)
        self.assertEqual(index_only['index'], latest['index'])
        self.assertEqual(index_only['previous'], latest['previous'])
        self.assertEqual(index_only['rows'], [])
        self.assertEqual(latest['rows'][0]['key'], timeline.process_groups[group][-20]['key'])
        previous = sync.read(timeline, 'process', key=group, before=latest['previous'])
        self.assertEqual(previous['processPrefixes'][latest['previous']], latest['processPrefixes'][latest['previous']])
        self.assertTrue(all(row['key'] in previous['processPrefixes'] for row in previous['index']))
        self.assertTrue(previous['hasMore'])
        self.assertTrue(set(row['key'] for row in latest['rows']).isdisjoint(row['key'] for row in previous['rows']))
        turn['status'] = 'completed'
        restarted = projection([turn], sequence=57)
        first = sync.read(restarted, 'process', key=group)
        self.assertFalse(first['hasEarlier'])
        self.assertTrue(first['hasMore'])
        self.assertEqual(first['rows'][0]['key'], timeline.process_groups[group][0]['key'])
        forward = sync.read(restarted, 'process', key=group, after=first['next'])
        self.assertEqual(forward['rows'][0]['key'], timeline.process_groups[group][20]['key'])

    def test_exact_range_deletion_and_omission_never_overread(self):
        turns = example_turns()[:4]
        timeline = projection(turns, syncSourceComplete=True)
        recent = sync.read(timeline, 'recent')
        options = {'start': recent['range']['start'], 'end': recent['range']['end'],
                   'known': {item['key']: item['version'] for item in recent['index']}}
        edited = example_turns()[:4]
        edited[1]['messages'][0]['text'] = 'changed input'
        removed_key = next(row['key'] for row in recent['rows'] if row['text'] == 'answer-2')
        edited[2]['messages'].pop()
        refreshed = projection(edited, syncSourceComplete=True)
        ranged = sync.read(refreshed, 'range', **options)
        self.assertTrue(ranged['range']['complete'])
        self.assertEqual(ranged['deleted'], [removed_key])
        self.assertEqual([row['text'] for row in ranged['rows']], ['changed input'])
        self.assertEqual(sync.read(refreshed, 'recent', known=options['known'])['deleted'], [])
        omitted = sync.read(refreshed, 'recent', omitTurn={'turn-1'})
        self.assertTrue(all(row['turnId'] != 'turn-1' for row in omitted['rows']))
        self.assertTrue(all(row['id'] != 'turn-1' for row in omitted['turns']))
        directory = sync.read(refreshed, 'recent', indexOnly=True)
        self.assertEqual(directory['rows'], [])
        self.assertTrue(directory['indexOnly'])
        self.assertIn('turn-1', {row['turnId'] for row in directory['index']})
        missing = projection(edited[1:], syncSourceComplete=False)
        self.assertTrue(sync.read(missing, 'range', **options)['reset'])
        self.assertEqual(sync.read(missing, 'range', **options)['deleted'], [])
        complete = projection(edited[1:], syncSourceComplete=True)
        self.assertIn(options['start'], sync.read(complete, 'range', **options)['deleted'])
        self.assertEqual(sync.read(refreshed, 'watch', ifVersion=omitted['sourceVersion'])['notModified'], True)

    def test_authorized_page_can_reuse_identical_legacy_text_without_reusing_metadata(self):
        timeline = projection(example_turns()[:1])
        fingerprint = hashlib.sha256(b'question-0').hexdigest()[:24]
        _, options = sync.parse_query({'heldText': [fingerprint]})
        page = sync.read(timeline, 'recent', **options)
        row = next(item for item in page['rows'] if item['role'] == 'user')
        self.assertEqual(row['textRef'], fingerprint)
        self.assertNotIn('text', row)
        self.assertEqual(next(item for item in page['rows'] if item['role'] == 'assistant')['text'], 'answer-0')
        with self.assertRaises(ValueError):
            sync.parse_query({'mode': ['range'], 'heldText': [fingerprint]})

    def test_process_read_includes_plain_text_and_a_bounded_log_preview(self):
        timeline = projection([{'id': 'turn', 'status': 'completed', 'messages': [
            {'id': 'plain', 'kind': 'step', 'role': 'activity', 'text': 'short step result'},
            {'id': 'log', 'kind': 'commandExecution', 'role': 'activity', 'text': 'output ' * 1000},
        ]}])
        group = sync.read(timeline, 'recent')['turns'][0]['processes'][0]['key']
        page = sync.read(timeline, 'process', key=group)
        self.assertEqual([(row['order'], row['truncated']) for row in page['rows']], [(0, False), (1, True)])
        self.assertEqual(page['rows'][0]['text'], 'short step result')
        self.assertLessEqual(len(page['rows'][1]['text'].encode()), 180)
        self.assertEqual(sync.read(timeline, 'body', key=page['rows'][1]['key'])['text'], 'output ' * 1000)

    def test_lazy_body_version_survives_restart_and_revalidates_chunks(self):
        messages = [{'id': 'tool', 'kind': 'commandExecution', 'role': 'activity', 'text': '',
                     '_detailSource': [{'type': 'commandExecution', 'id': 'tool', 'command': 'echo',
                                        'aggregatedOutput': 'q' * 50500}]}]
        turns = [{'id': 'run', 'status': 'completed', 'messages': messages}]
        left, right = projection(turns, 1), projection(turns, 87)
        key = left.rows[0]['key']
        first = sync.read(left, 'body', key=key)
        self.assertEqual(first['offset'], 0)
        self.assertEqual(first['next'], 16000)
        self.assertEqual(sync.read(right, 'body', key=key, ifVersion=first['version']),
                         {'key': key, 'version': first['version'], 'notModified': True, 'files': [],
                          'reusedBytes': len(first['text'].encode('utf-8'))})
        second = sync.read(right, 'body', key=key, offset=first['next'], version=first['version'])
        self.assertEqual(second['offset'], 16000)
        messages[0]['_detailSource'][0]['aggregatedOutput'] += 'new'
        edited = sync.read(projection(turns), 'body', key=key, offset=16000, version=first['version'])
        self.assertEqual(edited['offset'], 0)
        self.assertNotEqual(edited['version'], first['version'])


class DesktopProviderSyncTests(unittest.TestCase):
    def manager(self, provider, messages):
        def detail(family, action, sid, options):
            self.assertEqual((family, action, sid), (provider, 'detail', 'chat'))
            limit = options['historyLimit']
            self.assertLessEqual(limit, 100)
            end = int(options.get('historyBefore', len(messages)))
            start = max(0, end - limit)
            return {'connected': True, 'session': {'id': 'chat', 'status': 'idle'}, 'messages': copy.deepcopy(messages[start:end]),
                    'history': {'before': str(start) if start else None, 'hasMore': start > 0}}
        return SimpleNamespace(read_lock=threading.Lock(), binding_epochs={provider: 1}, history_scans=OrderedDict(),
                               call=Mock(side_effect=detail), require_enabled=Mock())

    def resume(self, manager, provider, mode, **options):
        result = DesktopSessions.history_sync(manager, provider, 'chat', mode, options)
        while result.get('scan'):
            before = manager.call.call_count
            result = DesktopSessions.history_sync(manager, provider, 'chat', mode, {**options, 'scan': result['scan']})
            self.assertLessEqual(manager.call.call_count - before, 6)
        return result

    def test_recent_and_older_conditional_transfer_across_provider_instances(self):
        turns = example_turns()
        messages = [dict(row, turnId=turn['id'], turnStatus=turn['status'])
                    for turn in turns for row in turn['messages']]
        for provider in ('claude', 'deepseek', 'zcode', 'antigravity'):
            with self.subTest(provider=provider):
                manager = self.manager(provider, messages)
                read = lambda mode, **options: DesktopSessions.history_sync(manager, provider, 'chat', mode, options)
                recent = read('recent')
                self.assertEqual(sum(sync.primary(row) for row in recent['rows']), 20)
                self.assertTrue(recent['connected'])
                self.assertNotIn('PRIVATE_OUTPUT', json.dumps(recent))
                older = read('older', before=recent['before'], limit=100)
                self.assertEqual(sum(sync.primary(row) for row in older['rows']), 100)
                self.assertLess(max(row['order'] for row in older['rows']), min(row['order'] for row in recent['rows']))
                self.assertIsNotNone(older['before'])
                self.assertTrue(set(row['key'] for row in older['rows']).isdisjoint(row['key'] for row in recent['rows']))
                manager = self.manager(provider, messages)
                repeated = read('older', before=recent['before'], limit=100, ifVersion=older['version'])
                self.assertTrue(repeated['notModified'])
                self.assertEqual(repeated['rows'], [])
                known = {item['key']: item['version'] for item in recent['index']}
                self.assertEqual(read('recent', known=known)['rows'], [])
                self.assertTrue(read('watch', ifVersion=recent['sourceVersion'])['notModified'])
                key = recent['turns'][-1]['processes'][0]['key']
                process = read('process', key=key)
                self.assertEqual(len(process['rows']), 1)
                self.assertTrue(read('body', key=process['rows'][0]['detailCursor'])['text'].startswith('PRIVATE_OUTPUT-'))
                manager.require_enabled.assert_called()

    def test_initial_input_is_recovered_from_paged_native_long_turn(self):
        records = [{'id': 'initial', 'role': 'user', 'text': 'first'},
                   *({'id': f'activity-{i}', 'role': 'activity', 'text': 'operation'} for i in range(1050)),
                   *({'id': f'supplement-{i}', 'role': 'user', 'text': str(i)} for i in range(21)),
                   {'id': 'answer', 'role': 'assistant', 'text': 'last'}]
        messages = [dict(row, turnId='long', turnStatus='completed') for row in records]
        manager = self.manager('deepseek', messages)
        initial = DesktopSessions.history_sync(manager, 'deepseek', 'chat', 'recent', {})
        self.assertTrue(initial['pending'])
        self.assertNotIn('deleted', initial)
        restarted = self.manager('deepseek', messages)
        self.assertEqual(DesktopSessions.history_sync(restarted, 'deepseek', 'chat', 'recent', {'scan': initial['scan']}),
                         {'pending': True, 'scanReset': True})
        result = self.resume(restarted, 'deepseek', 'recent')
        recovered = self.resume(manager, 'deepseek', 'recent', scan=initial['scan'])
        self.assertEqual(recovered['index'], result['index'])
        self.assertEqual(recovered['sourceVersion'], result['sourceVersion'])
        self.assertEqual([row['text'] for row in result['rows'] if sync.primary(row)],
                         ['first', *(str(i) for i in range(2, 21)), 'last'])
        self.assertGreater(manager.call.call_count, 1)
        manager.call.reset_mock()
        watch = DesktopSessions.history_sync(manager, 'deepseek', 'chat', 'watch', {'ifVersion': result['sourceVersion']})
        self.assertTrue(watch['notModified'])
        manager.call.assert_called_once()
        self.assertNotIn('operation', json.dumps(result))

    def test_body_locator_beyond_previous_source_ceiling_is_bounded_and_survives_restart(self):
        messages = [{'id': str(i), 'turnId': f'native-{i}', 'turnStatus': 'completed',
                     'role': 'user' if i % 2 == 0 else 'assistant', 'text': f'entry-{i}'} for i in range(3350)]
        source = projection(DesktopSessions._history_turns(messages, {'status': 'idle'}))
        key, version = source.rows[0]['key'], source.rows[0]['version']
        manager = self.manager('claude', messages)
        result = self.resume(manager, 'claude', 'body', key=key)
        self.assertGreater(manager.call.call_count, 32)
        self.assertEqual((result['key'], result['version'], result['text']), (key, version, 'entry-0'))
        restarted = self.manager('claude', messages)
        repeated = self.resume(restarted, 'claude', 'body', key=key, ifVersion=version)
        self.assertTrue(repeated['notModified'])
        self.assertNotIn('text', repeated)

    def test_scan_token_scope_and_source_drift_never_produce_deletion(self):
        messages = [{'id': str(i), 'turnId': f'turn-{i}', 'role': 'user', 'text': str(i)} for i in range(650)]
        manager = self.manager('claude', messages)
        options = {'key': projection(DesktopSessions._history_turns(messages, {})).rows[0]['key']}
        initial = DesktopSessions.history_sync(manager, 'claude', 'chat', 'body', options)
        self.assertTrue(initial['pending'])
        wrong = DesktopSessions.history_sync(manager, 'claude', 'other', 'body', {**options, 'scan': initial['scan']})
        self.assertEqual(wrong, {'pending': True, 'scanReset': True})
        messages[-1]['text'] = 'native change during scan'
        changed = DesktopSessions.history_sync(manager, 'claude', 'chat', 'body', {**options, 'scan': initial['scan']})
        self.assertEqual(changed, {'pending': True, 'scanReset': True})
        self.assertFalse(manager.history_scans)

    def test_no_older_claim_when_native_window_cannot_supply_one(self):
        turns = example_turns()[:3]
        messages = [dict(row, turnId=turn['id'], turnStatus=turn['status'])
                    for turn in turns for row in turn['messages']]
        manager = self.manager('zcode', messages)
        manager.call.side_effect = None
        manager.call.return_value = {'messages': messages, 'history': {'hasMore': False, 'complete': False}}
        response = DesktopSessions.history_sync(manager, 'zcode', 'chat', 'recent', {})
        self.assertFalse(response['hasMore'])
        self.assertIsNone(response['before'])
        self.assertEqual(response['deleted'], [])


def raw_example():
    return [{'turnId': turn['id'], 'status': 'completed', 'items': [
        {'id': user['id'], 'type': 'userMessage', 'content': [{'type': 'text', 'text': user['text']}]},
        {'id': tool['id'], 'type': 'commandExecution', 'command': 'echo', 'aggregatedOutput': tool['text']},
        {'id': assistant['id'], 'type': 'agentMessage', 'text': assistant['text']},
    ]} for turn in example_turns() for user, tool, assistant in [turn['messages']]]


class WslProviderSyncTests(unittest.TestCase):
    def test_wsl_stalled_native_history_preserves_current_connection(self):
        from bridge.features.endpoints.wsl import Session, WslEntry

        session = Session(test_bridge.THREAD)
        thread = {'thread': {'id': session.id, 'status': {'type': 'idle'}, 'canAcceptDirectInput': True}}
        first_turn = {'id': 'first', 'items': []}
        runtime = SimpleNamespace(request=Mock(), closed=False)
        endpoint = SimpleNamespace(store=Mock(), runtime=lambda: runtime, generation=1, _verify_thread=Mock(),
                                   released_cli=SimpleNamespace(contains=lambda _: False), _refresh_features=Mock())
        endpoint.store.get.return_value = {}
        good_pages = [thread, {'data': [first_turn], 'nextCursor': None}]
        runtime.request.side_effect = good_pages
        WslEntry._refresh(endpoint, session)
        current = session.state
        self.assertTrue(session.connected)
        for pages in ([{'data': [], 'nextCursor': 'stalled'}],
                      [{'data': [first_turn], 'nextCursor': 'stalled'},
                       {'data': [{'id': 'second', 'items': []}], 'nextCursor': 'stalled'}]):
            with self.subTest(pages=len(pages)):
                runtime.request.reset_mock()
                runtime.request.side_effect = [thread, *pages]
                WslEntry._refresh(endpoint, session)
                self.assertEqual(runtime.request.call_count, len(pages) + 1)
                self.assertIs(session.state, current)
                self.assertTrue(session.connected)
                self.assertIsNotNone(session.error)
        runtime.request.side_effect = good_pages
        WslEntry._refresh(endpoint, session)
        self.assertIsNone(session.error)
        self.assertEqual([turn['turnId'] for turn in session.state['turns']], ['first'])
        endpoint.store.history.assert_not_called()

    def test_wsl_late_disconnected_history_cannot_replace_newer_read(self):
        from bridge.features.endpoints.wsl import Session, WslEntry

        session = Session(test_bridge.THREAD)
        started, release = threading.Event(), threading.Event()
        store = Mock()
        store.history_revision.side_effect = [[1], [2]]

        def history(sid, turn_limit):
            if started.is_set():
                return {'id': sid, 'turns': [], 'latestModel': 'new', '_historyRevision': [3]}
            started.set()
            if not release.wait(3):
                raise TimeoutError('first saved read was not released')
            return {'id': sid, 'turns': [], 'latestModel': 'old'}

        store.history.side_effect = history
        endpoint = SimpleNamespace(store=store)
        with ThreadPoolExecutor(2) as pool:
            older = pool.submit(WslEntry._sync_saved_history, endpoint, session, refresh=True)
            try:
                self.assertTrue(started.wait(2))
                pool.submit(WslEntry._sync_saved_history, endpoint, session, refresh=True).result(2)
                self.assertEqual(session.sync_source_revision, [3])
            finally:
                release.set()
            older.result(2)
        self.assertEqual(session.sync_source_revision, [3])
        self.assertEqual(session.state['latestModel'], 'new')

    def test_wsl_queue_only_edit_invalidates_watch(self):
        from bridge.features.endpoints.wsl import Session, WslEntry

        session = Session(test_bridge.THREAD)
        session.connected = True
        session.loading = False
        submission = {'id': 'draft', 'text': 'before', 'version': 'v1'}
        endpoint = SimpleNamespace(session=Mock(return_value=session), view=lambda _, **options: {
            **session.view(process_bodies=options['process_bodies']), 'submissions': [dict(submission)]})
        read = lambda mode, **options: WslEntry.timeline_read(endpoint, session.id, 'sync', sync_mode=mode, **options)
        old = read('recent')
        submission.update(text='after', version='v2')
        changed = read('watch', ifVersion=old['sourceVersion'])
        recent = read('recent')
        self.assertFalse(changed['notModified'])
        self.assertEqual(recent['sourceVersion'], changed['version'])
        self.assertEqual(recent['meta']['submissions'][0]['text'], 'after')

    def test_wsl_draft_account_ready_invalidates_watch_with_empty_queue(self):
        from bridge.features.endpoints.wsl import Session, WslEntry

        session = Session(test_bridge.THREAD)
        session.connected = True
        session.loading = False
        identity = ''
        endpoint = SimpleNamespace(session=Mock(return_value=session), view=lambda _, **options: {
            **session.view(process_bodies=options['process_bodies']),
            'draftAccountIdentity': identity, 'queue': [], 'submissions': []})
        read = lambda mode, **options: WslEntry.timeline_read(endpoint, session.id, 'sync', sync_mode=mode, **options)
        old = read('recent')
        identity = 'verified-account'
        changed = read('watch', ifVersion=old['sourceVersion'])
        recent = read('recent')
        self.assertFalse(changed['notModified'])
        self.assertEqual(recent['sourceVersion'], changed['version'])
        self.assertEqual(recent['meta']['draftAccountIdentity'], identity)

    def test_temporary_queue_only_edit_without_precomputed_version_invalidates_watch(self):
        from bridge.features.sessions.temporary_session import TemporarySession

        submission = {'id': 'draft', 'text': 'before', 'status': 'queued', 'attachments': []}
        chat = SimpleNamespace(id='child', parent='parent', state={'turns': []}, condition=threading.Condition(),
                               timeline=Timeline(), sync_timeline=Timeline())
        chat.view = lambda **options: {'sequence': 1, 'turns': [], 'status': 'active', 'connected': True,
                                       'submissions': [dict(submission)]}
        bridge = SimpleNamespace(host='local', host_label='PC', closed=threading.Event(),
                                 store=SimpleNamespace(home=None))
        endpoint = TemporarySession(bridge, chat)
        read = lambda mode, **options: endpoint.timeline_read(chat.id, 'sync', sync_mode=mode, **options)
        old = read('recent')
        submission['text'] = 'after'
        changed = read('watch', ifVersion=old['sourceVersion'])
        recent = read('recent')
        self.assertFalse(changed['notModified'])
        self.assertEqual(recent['sourceVersion'], changed['version'])
        self.assertEqual(recent['meta']['submissions'][0]['text'], 'after')

    def test_wsl_passive_follow_and_remote_revision_do_not_activate_a_writer(self):
        from bridge.features.endpoints.wsl import Session, WslEntry
        session = Session(test_bridge.THREAD)
        read_store = Mock()
        read_store.history_revision.return_value = [7, 8, 9]
        read_store.history.return_value = {'id': test_bridge.THREAD, 'turns': raw_example()}
        endpoint = SimpleNamespace(store=read_store, session=Mock(return_value=session),
                                   view=lambda sid, **opts: session.view(process_bodies=opts['process_bodies']),
                                   _refresh=Mock())
        endpoint._sync_saved_history = lambda current, **opts: WslEntry._sync_saved_history(endpoint, current, **opts)
        read = lambda mode, **opts: WslEntry.timeline_read(endpoint, test_bridge.THREAD, 'sync', sync_mode=mode, **opts)
        recent = read('recent')
        older = read('older', before=recent['before'], limit=100)
        self.assertEqual(sum(sync.primary(row) for row in recent['rows']), 20)
        self.assertEqual(sum(sync.primary(row) for row in older['rows']), 100)
        self.assertTrue(read('older', before=recent['before'], limit=100, ifVersion=older['version'])['notModified'])
        self.assertTrue(read('watch', ifVersion=recent['sourceVersion'])['notModified'])
        self.assertEqual(read_store.history.call_count, 1)
        endpoint._refresh.assert_not_called()
        endpoint.session.assert_called_with(test_bridge.THREAD, attach=False)

    def test_cached_wsl_detail_after_gateway_restart_reaches_older_than_eight_windows(self):
        from bridge.features.endpoints.wsl import Session, WslEntry
        session = Session(test_bridge.THREAD)
        turns = [{'turnId': f't-{i}', 'status': 'completed', 'items': [
            {'id': f'a-{i}', 'type': 'agentMessage', 'text': f'answer {i}'}]} for i in range(901)]
        store = Mock()
        store.history_revision.return_value = [1, 2, 3]
        store.history.side_effect = lambda sid, turn_limit: {
            'id': sid, 'turns': turns[-turn_limit:],
            'turnsPagination': {'hasLoadedOldest': turn_limit >= len(turns)}}
        endpoint = SimpleNamespace(store=store, session=Mock(return_value=session),
                                   view=lambda sid, **opts: session.view(process_bodies=opts['process_bodies']),
                                   _refresh=Mock())
        endpoint._sync_saved_history = lambda current, **opts: WslEntry._sync_saved_history(endpoint, current, **opts)
        key = projection([{'id': 't-0', 'messages': [
            {'id': 'a-0', 'role': 'assistant', 'kind': 'agentMessage', 'text': 'answer 0'}]}]).rows[0]['key']
        result = WslEntry.timeline_read(endpoint, test_bridge.THREAD, 'sync', sync_mode='body', key=key)
        self.assertEqual(result['text'], 'answer 0')
        self.assertLess(store.history.call_count, 9)
        endpoint._refresh.assert_not_called()


class CodexProviderSyncTests(unittest.TestCase):
    setUp = test_bridge.IntegrationTests.setUp
    tearDown = test_bridge.IntegrationTests.tearDown

    def test_history_slot_rejects_contention_without_releasing_another_read(self):
        lock = threading.Lock()
        with lock, self.assertRaises(sync.HistoryReadBusy):
            with self.bridge._history_slot(lock, None, timeout=.01):
                self.fail('a busy historical read must not run')
        with self.bridge._history_slot(lock, None, timeout=.01):
            self.assertTrue(lock.locked())
        self.assertFalse(lock.locked())

    def test_slow_projection_does_not_queue_live_process_body_or_reconnect_requests(self):
        thread = test_bridge.THREAD
        self.fixture.state.update(turns=[{'turnId': 'work', 'status': 'inProgress', 'items': [
            raw_example()[0]['items'][0], {'id': 'cmd', 'type': 'commandExecution', 'command': 'check'}]}],
            threadRuntimeStatus={'type': 'active'})
        session = self.bridge.session(thread)
        def read(mode, **params):
            return self.bridge.timeline_read(thread, 'sync', sync_mode=mode, **params)
        initial = read('recent')
        key = initial['turns'][-1]['processes'][0]['key']
        activity = read('process', key=key, after='latest')['rows'][0]
        slot = self.bridge._history_slot
        cases = [
            (session.recent_lock, 'process', lambda: read('process', key=key, after='latest')),
            (session.recent_lock, 'body', lambda: read('body', key=activity['key'], version=activity['version'], offset=0)),
            (session.recent_lock, 'cursor', lambda: self.bridge._recent_process_evidence(session, key, None)),
            (session.recent_lock, 'projection', lambda: self.bridge._timeline_projection(
                session, thread, 'sync', 'process', None, False, {'key': key, 'after': 'latest'},
                recent_process=True, recent_sequence=session.sync_timeline.sequence)),
            (session.sync_recent_history_lock, 'source', lambda: read('recent')),
        ]
        with patch.object(self.bridge, '_history_slot', side_effect=lambda lock, trace: slot(lock, trace, timeout=.025)), \
                ThreadPoolExecutor(max_workers=2) as pool:
            for lock, name, request in cases:
                with self.subTest(name=name):
                    with lock:
                        waiting = pool.submit(request)
                        with self.assertRaises(sync.HistoryReadBusy):
                            waiting.result(.5)
                        self.assertIn('version', pool.submit(read, 'watch').result(2))
        self.assertEqual(read('process', key=key, after='latest')['rows'][0]['key'], activity['key'])
        self.assertEqual(read('recent')['turns'][-1]['id'], 'work')
        self.assertFalse(session.history_reads)

    def test_retried_history_read_never_reuses_a_changed_source(self):
        session = SimpleNamespace(id=test_bridge.THREAD, condition=threading.Condition(), history_reads={},
                                  connected=True, runtime='desktop', owner='app', connection_epoch=1, watch_revision=1)
        read = self.bridge._shared_history_read
        stamp = [1]
        def produce():
            pending, = session.history_reads.values()
            def joining(timeout):
                stamp[0] += 1
                return {'text': 'stale'}
            with patch.object(pending, 'result', joining), self.assertRaises(sync.HistoryReadBusy):
                read(session, 'body', {'key': 'a'}, lambda: self.fail('duplicate'), None)
            return {'text': 'first'}
        with patch.object(self.bridge.store, 'history_revision', side_effect=lambda _: list(stamp)):
            self.assertEqual(read(session, 'body', {'key': 'a'}, produce, None), {'text': 'first'})
            self.assertFalse(session.history_reads)
            with self.assertRaises(sync.SyncCursorChanged):
                read(session, 'body', {'key': 'a'}, Mock(side_effect=sync.SyncCursorChanged()), None)
            self.assertFalse(session.history_reads)
            def reconnected():
                session.connection_epoch += 1
                return {'text': 'old owner'}
            with self.assertRaises(sync.HistoryReadBusy):
                read(session, 'body', {'key': 'a'}, reconnected, None)
            self.assertFalse(session.history_reads)
        with patch.object(self.bridge.store, 'history_revision', side_effect=FileNotFoundError()):
            with self.assertRaises(sync.HistoryReadBusy):
                read(session, 'body', {'key': 'a'}, reconnected, None)
            self.assertFalse(session.history_reads)

    def test_retried_history_reads_join_a_pending_scan_and_leave_no_queue_after_success(self):
        thread = test_bridge.THREAD
        self.fixture.state['turns'] = raw_example()
        session = self.bridge.session(thread)
        key = self.bridge.timeline_read(thread, 'sync', sync_mode='recent')['turns'][-1]['processes'][0]['key']
        # 원본이 바뀌어 최근 인덱스의 즉시 응답을 쓸 수 없는 경우
        session.sync_timeline.meta['syncStaleSource'] = True
        ready, release = threading.Event(), threading.Event()
        original = self.bridge._sync_history_source
        def slow(*args):
            ready.set()
            self.assertTrue(release.wait(10))
            return original(*args)
        def read():
            return self.bridge.timeline_read(thread, 'sync', sync_mode='process', key=key)
        with patch.object(self.bridge, '_sync_history_source', side_effect=slow) as calls, ThreadPoolExecutor(max_workers=4) as pool:
            first = pool.submit(read)
            self.assertTrue(ready.wait(3))
            pending, = session.history_reads.values()
            joined = threading.Barrier(4, timeout=5)
            original_result = pending.result
            def joining(timeout):
                joined.wait()
                return original_result(timeout)
            with patch.object(pending, 'result', joining):
                retries = [pool.submit(read) for _ in range(3)]
                try:
                    joined.wait()
                finally:
                    release.set()
            page = first.result(3)
            for retry in retries:
                self.assertEqual(retry.result(3), page)
            self.assertEqual(calls.call_count, 1)
            self.assertEqual(read(), page)
            self.assertEqual(calls.call_count, 2)

    def test_repeated_process_read_after_recent_refresh_keeps_a_bounded_window(self):
        import sqlite3
        from contextlib import closing

        thread = test_bridge.THREAD
        rollout = self.root / 'sessions/fixture.jsonl'
        rollout.write_bytes(b'')
        with closing(sqlite3.connect(self.root / 'thread_history_1.sqlite')) as db:
            db.executescript("""
                CREATE TABLE thread_items(thread_id,turn_id,rollout_ordinal,item_json,PRIMARY KEY(thread_id,rollout_ordinal));
                CREATE TABLE thread_turns(thread_id,turn_id,status,error_json,started_at,first_user_item_id);
                CREATE TABLE thread_history_projection_state(thread_id,next_rollout_byte_offset);
            """)
            db.execute('INSERT INTO thread_history_projection_state VALUES(?,0)', (thread,))
            for n in range(180):
                turn = f'turn{n}'
                items = [{'type': 'userMessage', 'id': f'q{n}', 'content': [{'type': 'text', 'text': f'Q{n}'}]},
                         {'type': 'commandExecution', 'id': f'c{n}', 'command': f'echo {n}', 'status': 'completed'},
                         {'type': 'agentMessage', 'id': f'a{n}', 'text': f'A{n}'}]
                db.execute('INSERT INTO thread_turns VALUES(?,?,?,?,?,?)', (thread, turn, 'completed', None, n, f'q{n}'))
                db.executemany('INSERT INTO thread_items VALUES(?,?,?,?)',
                               ((thread, turn, n * 3 + i, json.dumps(row)) for i, row in enumerate(items)))

            def advance():
                with rollout.open('ab') as stream:
                    stream.write(b'{"type":"event_msg","payload":{"type":"token_count"}}\n')
                db.execute('UPDATE thread_history_projection_state SET next_rollout_byte_offset=?', (rollout.stat().st_size,))
                db.commit()

            def read(mode, **options):
                return self.bridge.timeline_read(thread, 'sync', sync_mode=mode, **options)

            advance()
            latest = self.bridge.store.history(thread, turn_limit=1, item_limit=3)['turns'][-1]
            self.fixture.state.update(turns=[latest], turnsPagination={'hasLoadedOldest': False})
            self.assertTrue(self.bridge.session(thread).connected)
            first = read('recent')
            older = read('older', before=first['rows'][0]['key'], limit=20)
            key = next(r['key'] for r in older['rows'] if r.get('kind') == 'processPage')
            expected = read('process', key=key)['rows']
            self.assertEqual(len(expected), 1)
            with patch.object(self.bridge.store, 'history', wraps=self.bridge.store.history) as history:
                for _ in range(64):
                    advance()
                    self.assertEqual(read('recent')['rows'], first['rows'])
                    self.assertEqual(read('process', key=key)['rows'], expected)
                    self.assertLessEqual(max(c.kwargs['item_limit'] for c in history.call_args_list), 140)
                    self.assertLessEqual(max(c.kwargs['turn_limit'] for c in history.call_args_list), 22)
            # 이전에 없던 위치까지 실제로 요청하면 계속 탐색할 수 있어야 한다.
            deeper = read('older', before=older['rows'][0]['key'], limit=100)
            self.assertEqual(sum(sync.primary(row) for row in deeper['rows']), 100)

    def test_changed_rollout_recovers_missing_desktop_snapshot_without_reopening(self):
        thread = test_bridge.THREAD
        rollout = self.root / 'sessions/fixture.jsonl'
        turn_id = 'active-turn'
        question = {'id': 'question', 'type': 'userMessage',
                    'content': [{'type': 'text', 'text': 'Question from desktop'}]}
        answer = {'id': 'answer', 'type': 'agentMessage', 'text': 'Answer from the original owner'}

        def write(*records):
            with rollout.open('a', encoding='utf-8') as stream:
                for kind, fields in records:
                    stream.write(json.dumps({'type': 'event_msg',
                                             'payload': {'type': kind, 'thread_id': thread, **fields}}) + '\n')

        self.fixture.state.update(threadRuntimeStatus={'type': 'active'}, turns=[
            {'turnId': turn_id, 'status': 'inProgress', 'items': [question]}])
        write(('task_started', {'turn_id': turn_id}))
        session = self.bridge.session(thread)
        self.assertTrue(session.connected)
        owner, epoch = session.owner, session.connection_epoch
        read = lambda mode, **options: self.bridge.timeline_read(thread, 'sync', sync_mode=mode, **options)
        original = read('recent')
        self.assertIn(question['content'][0]['text'], [row['text'] for row in original['rows']])

        def wait_for_check():
            revision = self.bridge.store.history_revision(thread)
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                read('watch', ifVersion=original['sourceVersion'])
                with session.condition:
                    if (not session.desktop_snapshot_pending
                            and session.desktop_snapshot_check == ((owner, epoch), revision)):
                        return
                    session.condition.wait(.03)
            self.fail('The latest persisted revision was not checked')

        wait_for_check()
        with patch.object(self.bridge.ipc, 'follow', wraps=self.bridge.ipc.follow) as follow:
            write(('token_count', {'info': {'last_token_usage': {'total_tokens': 20}, 'model_context_window': 100}}))
            wait_for_check()
            follow.assert_not_called()

            # 원본 앱 안에는 최신 상태가 있지만 자발적으로 보내는 IPC 갱신만 생략한다.
            self.fixture.state.update(threadRuntimeStatus={'type': 'idle'}, turns=[
                {'turnId': turn_id, 'status': 'completed', 'items': [question, answer]}])
            self.fixture.revision += 1
            write(('task_complete', {'turn_id': turn_id}))
            # A watch may have acknowledged the file revision before its scan is due.
            with session.condition:
                session.desktop_snapshot_scan = ((owner, epoch), time.monotonic())
                stale = read('recent')
            self.assertNotIn(answer['text'], [row['text'] for row in stale['rows']])
            updated = sync.wait_for_watch(lambda: read('watch', ifVersion=stale['sourceVersion']), 3000,
                                          self.bridge.sync_watch_source(thread))
            self.assertFalse(updated['notModified'])
            wait_for_check()
            self.assertEqual(session.state['threadRuntimeStatus']['type'], 'idle')
            latest = read('recent')
            follow.assert_called_once_with(thread, owner, host=self.bridge.native_host)
            self.assertIn(answer['text'], [row['text'] for row in latest['rows']])
            self.assertEqual((session.owner, session.connection_epoch), (owner, epoch))
            self.assertTrue(read('watch', ifVersion=latest['sourceVersion'])['notModified'])
            self.opened_desktop.assert_not_called()

    def test_live_snapshot_queue_latest_page_and_process_do_not_wait_for_old_projection(self):
        thread = test_bridge.THREAD
        self.fixture.state['turns'] = raw_example()
        session = self.bridge.session(thread)
        read = lambda mode, **options: self.bridge.timeline_read(thread, 'sync', sync_mode=mode, **options)
        initial = read('recent')
        entered, resume = threading.Event(), threading.Event()
        project = type(session)._project_view

        def delayed_projection(snapshot, **options):
            if threading.current_thread().name.startswith('stored-history'):
                entered.set()
                if not resume.wait(8):
                    raise TimeoutError('test did not release the old projection')
            return project(snapshot, **options)

        items = [{'id': 'now-user', 'type': 'userMessage', 'content': [{'type': 'text', 'text': 'new request'}]},
                 {'id': 'now-tool', 'type': 'commandExecution', 'command': 'actual latest tool'}]
        newer = {**self.fixture.state, 'threadRuntimeStatus': {'type': 'active'},
                 'turns': [*self.fixture.state['turns'], {'turnId': 'now', 'status': 'inProgress', 'items': items}]}
        event = {'method': 'thread-stream-state-changed', 'sourceClientId': session.owner, 'version': 11,
                 'params': {'hostId': self.bridge.native_host, 'conversationId': thread,
                            'change': {'type': 'snapshot', 'revision': session.revision + 1, 'conversationState': newer}}}
        with (ThreadPoolExecutor(max_workers=1, thread_name_prefix='stored-history') as old,
              ThreadPoolExecutor(max_workers=1) as live, patch.object(type(session), '_project_view', delayed_projection),
              patch.object(self.bridge, '_draft_account_identity', return_value='account-a')):
            historical = old.submit(read, 'range', start=initial['range']['start'], end=initial['range']['end'])
            try:
                self.assertTrue(entered.wait(3))
                live.submit(self.bridge._event, event).result(2)
                self.assertEqual(session.state['threadRuntimeStatus']['type'], 'active')
                identifier = str(uuid.uuid4())
                self.assertEqual(live.submit(self.bridge.send, thread, 'queued now', identifier, 'queue').result(2)['status'],
                                 'queued')
                watch = live.submit(read, 'watch', ifVersion=initial['sourceVersion']).result(2)
                self.assertFalse(watch['notModified'])
                recent = live.submit(read, 'recent').result(2)
                self.assertEqual(watch['version'], recent['sourceVersion'])
                self.assertEqual(recent['meta']['submissions'][0]['text'], 'queued now')
                # Keep the first question of a turn whose answer lands at the
                # start of the last 20 rows.
                self.assertEqual(sum(sync.primary(row) for row in recent['rows']), 21)
                turn = next(value for value in recent['turns'] if value['id'] == 'now')
                group = turn['processes'][0]['key']
                latest = live.submit(read, 'process', key=group, after='latest').result(2)
                self.assertEqual([row['kind'] for row in latest['rows']], ['commandExecution'])
                self.assertFalse(historical.done())
            finally:
                resume.set()
            self.assertTrue(historical.result(5)['range']['complete'])

    def test_live_steering_does_not_rebuild_old_tools_to_fill_twenty_messages(self):
        from bridge.app.service import LiveSession

        thread = test_bridge.THREAD
        session = LiveSession(thread)
        session.owner, session.connected = 'desktop', True
        start = raw_example()[-1]['items'][0]
        items = [start, *({'id': f'job-{i}', 'type': 'commandExecution', 'command': str(i)} for i in range(31))]
        active = {'turnId': 'live', 'status': 'inProgress', 'items': items}
        prior = raw_example()[:-1]
        prior[-1]['items'][1:1] = [{'type': 'commandExecution', 'id': f'old-{i}', 'command': str(i)}
                                  for i in range(4000)]
        revision = [1, 2, 100, 100, 100]
        session.state = {'id': thread, 'turns': [active], 'turnsPagination': {'hasLoadedOldest': False},
                         'threadRuntimeStatus': {'type': 'active'}}

        def saved(sid, *, turn_limit, item_limit):
            left = item_limit
            turns = []
            for turn in reversed([*prior, active]):
                if left <= 0:
                    break
                turns.append({**turn, 'items': turn['items'][-left:], '_itemsComplete': left >= len(turn['items'])})
                left -= len(turn['items'])
            return {'id': sid, 'turns': list(reversed(turns)), '_historyRevision': revision,
                    'turnsPagination': {'hasLoadedOldest': left >= 0}, 'historyReadSource': 'native-index'}

        def read(mode, **options):
            return self.bridge.timeline_read(thread, 'sync', sync_mode=mode, **options)

        with (patch.object(self.bridge, 'session', return_value=session),
              patch.object(self.bridge, '_check_desktop_snapshot'),
              patch.object(self.bridge.store, 'history_status', side_effect=lambda *a, **k: {'revision': revision}),
              patch.object(self.bridge.store, 'live_rollout_activity', return_value={}),
              patch.object(self.bridge.store, 'history', side_effect=saved) as history):
            initial = read('recent')
            # 20번째 대화가 답변이면 같은 턴의 원래 질문도 포함한다.
            self.assertEqual(sum(map(sync.primary, initial['index'])), 21)
            known = {row['key']: row['version'] for row in initial['index']}
            anchor = initial['liveInput']
            self.assertEqual(anchor, initial['index'][-2]['key'])
            mode, args = sync.parse_query({'mode': ['recent'], 'liveInput': [anchor],
                                           'known': [f'{key}:{version}' for key, version in known.items()]})
            guide = {'id': 'guide', 'type': 'steeringUserMessage', 'status': 'accepted',
                     'input': [{'type': 'text', 'text': 'new guide'}]}
            active = {**active, 'items': [*items, guide, {'id': 'next', 'type': 'commandExecution', 'command': 'next'}]}
            revision = [1, 2, 101, 101, 101]
            with session.condition:
                session.state = {**session.state, 'turns': [active]}
                session.changed()
            history.reset_mock()
            latest = read(mode, **args)
            self.assertTrue(latest['liveTail'])
            self.assertEqual(latest['liveInput'], anchor)
            self.assertEqual({row['turnId'] for row in latest['index']}, {'live'})
            self.assertEqual(latest['before'], anchor)
            self.assertEqual([row['text'] for row in latest['rows'] if row['role'] == 'user'], ['new guide'])
            self.assertTrue(latest['hasMore'])
            self.assertIn(initial['index'][-2]['key'], latest['unchanged'])
            self.assertEqual([call.kwargs['item_limit'] for call in history.call_args_list], [40])
            # 다른 화면의 키나 본문이 바뀐 입력은 현재 대화의 연결 지점으로 사용할 수 없다.
            stale = {key: '0' * 24 for key in known}
            self.assertEqual(sum(map(sync.primary, read('recent', liveInput=anchor, known=stale)['index'])), 20)
            # 이전 화면의 디스크 캐시만 가진 첫 조회는 반드시 전체 페이지를 채운다.
            reopened = read('recent', known=known)
            self.assertNotIn('liveTail', reopened)
            self.assertEqual(sum(map(sync.primary, reopened['index'])), 20)

            # 데스크톱에는 없는 가이드가 저장본 마지막 40개 밖으로 밀려난 경우.
            extra = [{'id': f'later-{i}', 'type': 'commandExecution', 'command': str(i)} for i in range(55)]
            missing = {**guide, 'id': 'saved-guide', 'input': [{'type': 'text', 'text': 'recorded only'}]}
            native = {**active, 'items': [*active['items'], *extra]}
            active = {**active, 'items': [*active['items'], missing, *extra]}
            revision = [1, 2, 102, 102, 102]
            with session.condition:
                session.state = {**session.state, 'turns': [native]}
                session.changed()
            history.reset_mock()
            activity = {'live': {'userMessages': {'saved-guide': None}}}
            with (patch.object(self.bridge.store, 'live_rollout_activity', return_value=activity),
                  patch.object(self.bridge.store, 'history_revision', return_value=revision)):
                recovered = read(mode, **args)
            self.assertEqual([row['text'] for row in recovered['rows'] if row['role'] == 'user'],
                             ['new guide', 'recorded only'])
            self.assertEqual([call.kwargs['item_limit'] for call in history.call_args_list], [40, 140])

            # 데스크톱이 긴 현재 턴의 끝만 제공할 때는 이미 확인한 해당 턴 길이를 활용한다.
            active = {**active, 'items': [*active['items'], *(
                {'id': f'long-{i}', 'type': 'commandExecution', 'command': str(i)} for i in range(800))]}
            with session.condition:
                last = {**active, 'items': active['items'][-15:], 'itemsPagination': {'hasLoadedOldest': False}}
                session.state = {**session.state, 'turns': [last]}
                session.changed()
            revision = [1, 2, 103, 103, 103]
            loaded = read(mode, **args)
            self.assertEqual(loaded['liveInput'], anchor)
            revision = [1, 2, 104, 104, 104]
            history.reset_mock()
            repeated = read(mode, **args)
            self.assertEqual([row['key'] for row in repeated['index']], [row['key'] for row in loaded['index']])
            self.assertEqual(len(history.call_args_list), 1)
            self.assertLess(history.call_args.kwargs['item_limit'], 1000)
            # 최신 읽기 도중에 과거 조회가 더 작은 창을 게시해도 같은 원본의
            # 완전한 현재 턴은 한 번에 응답하고 과거 조회의 저장본은 건드리지 않는다.
            session.set_history(saved(thread, turn_limit=2, item_limit=40))
            revision = [1, 2, 105, 105, 105]
            def concurrent_save(sid, **limits):
                response = saved(sid, **limits)
                session.set_history(saved(sid, turn_limit=2, item_limit=40))
                return response
            with (patch.object(self.bridge.store, 'history', side_effect=concurrent_save) as concurrent,
                  patch.object(self.bridge.store, 'history_revision', return_value=revision)):
                separate = read(mode, **args)
            self.assertEqual(concurrent.call_count, 1)
            self.assertTrue(separate['liveTail'])
            self.assertEqual(separate['liveInput'], anchor)
            self.assertEqual(len(session.history_state['turns'][-1]['items']), 40)
            self.assertEqual([row['key'] for row in separate['index']], [row['key'] for row in loaded['index']])
            session.set_history(saved(thread, turn_limit=2, item_limit=1000))
            # 과거 조회가 공용 저장본을 좁힌 직후에도, 화면에 있던 묶음은 독립적으로 복원한다.
            key = repeated['turns'][-1]['processes'][-1]['key']
            latest = read('process', key=key, after='latest')
            self.assertIsNotNone(latest['previous'])
            with ThreadPoolExecutor(max_workers=1) as pool:
                for cursor in ({'before': latest['previous']}, {'after': 'latest'}):
                    session.set_history(saved(thread, turn_limit=2, item_limit=40))
                    with session.sync_history_lock:
                        chunk = pool.submit(read, 'process', key=key, **cursor).result(3)
                        previous = pool.submit(read, 'process', key=key, before=chunk['previous'], limit=100).result(3)
                        again = pool.submit(read, 'process', key=key, before=previous['previous'], limit=100).result(3)
                    self.assertEqual(len(chunk['rows']), 20)
                    end = 800 if 'after' in cursor else 780
                    self.assertEqual([row['text'] for row in again['rows'] + previous['rows'] + chunk['rows']],
                                     [str(n) for n in range(end-220, end)])

            # 독립 응답에서 새 가이드와 직후 작업이 처음 보인 경우에는 공용 창에 새 키가 없다.
            revision = [1, 2, 106, 106, 106]
            added = {**guide, 'id': 'new-input', 'input': [{'type': 'text', 'text': 'another guide'}]}
            active = {**active, 'items': [*active['items'], added, *(
                {'id': f'after-{i}', 'type': 'commandExecution', 'command': str(i)} for i in range(40))]}
            with session.condition:
                session.state = {**session.state, 'turns': [{**last, 'items': active['items'][-15:]}]}
                session.changed()
            with (patch.object(self.bridge.store, 'history', side_effect=concurrent_save),
                  patch.object(self.bridge.store, 'history_revision', return_value=revision)):
                changed = read(mode, **args)
            changed_key = changed['turns'][-1]['processes'][-1]['key']
            self.assertNotEqual(changed_key, key)
            self.assertNotIn(changed_key, session.sync_timeline.process_groups)
            history.reset_mock()
            with (patch.object(self.bridge.store, 'history_revision', return_value=revision),
                  ThreadPoolExecutor(max_workers=1) as pool, session.sync_history_lock):
                last_page = pool.submit(read, 'process', key=changed_key, after='latest').result(3)
                prev = pool.submit(read, 'process', key=changed_key, before=last_page['previous']).result(3)
            self.assertEqual([row['text'] for row in prev['rows'] + last_page['rows']], [str(i) for i in range(40)])
            self.assertEqual(history.call_count, 1)

    def test_running_process_previous_page_bypasses_busy_range_reader(self):
        thread = test_bridge.THREAD
        items = [raw_example()[0]['items'][0], *({'id': str(i), 'type': 'commandExecution', 'command': str(i)}
                                                  for i in range(56))]
        self.fixture.state.update(turns=[{'turnId': 'run', 'status': 'inProgress', 'items': items}],
                                  threadRuntimeStatus={'type': 'active'})
        session = self.bridge.session(thread)
        def read(mode, **options):
            return self.bridge.timeline_read(thread, 'sync', sync_mode=mode, **options)

        initial = read('recent')
        group = initial['turns'][-1]['processes'][0]['key']
        # 원본이 갱신돼도 최신 작업 한 페이지를 읽는 일이 화면의 과거 커서를 지우면 안 된다.
        with session.condition:
            session.changed()
        page = read('process', key=group, after='latest')
        self.assertIsNotNone(page['previous'])
        with ThreadPoolExecutor(max_workers=1) as pool:
            with session.sync_history_lock:
                earlier = pool.submit(read, 'process', key=group, before=page['previous'], limit=100).result(2)
        self.assertEqual([row['text'] for row in earlier['rows'] + page['rows']], [str(i) for i in range(56)])

    def test_current_tool_details_and_file_diff_bypass_an_unrelated_history_scan(self):
        from test_tool_images import image

        thread = test_bridge.THREAD
        diff = '@@ -1 +1 @@\n-before\n+after\n'
        items = [raw_example()[0]['items'][0],
                 {'id': 'cmd', 'type': 'commandExecution', 'command': 'check', 'status': 'completed',
                  'aggregatedOutput': 'output' * 2000},
                 {'id': 'shot', 'type': 'mcpToolCall', 'server': 'cua_repl', 'tool': 'js',
                  'arguments': {'title': 'Preview'}, 'status': 'completed', 'result': {'content': [image()]}},
                 {'id': 'patch', 'type': 'fileChange', 'status': 'completed',
                  'changes': [{'path': 'a.py', 'diff': diff}]},
                 {'id': 'reply', 'type': 'agentMessage', 'text': 'done', 'phase': 'final_answer'}]
        self.fixture.state.update(turns=[{'turnId': 'done', 'status': 'completed', 'items': items}],
                                  threadRuntimeStatus={'type': 'idle'})
        session = self.bridge.session(thread)

        def read(mode, **options):
            return self.bridge.timeline_read(thread, 'sync', sync_mode=mode, **options)

        recent = read('recent')
        group = recent['turns'][-1]['processes'][0]['key']
        process = read('process', key=group)
        cmd = next(row for row in process['rows'] if row['kind'] == 'commandExecution')
        shot = next(row for row in process['rows'] if row.get('computerUse'))
        patch_row = next(row for row in recent['rows'] if row.get('fileSummary'))
        with ThreadPoolExecutor(max_workers=3) as pool, session.sync_history_lock:
            results = [pool.submit(read, 'body', key=row['key'], version=row['version'], **options)
                       for row, options in ((cmd, {}), (shot, {}), (patch_row, {'file': 0}))]
            command, screenshot, patch_data = [future.result(2) for future in results]
        self.assertIn('output' * 1000, command['text'])
        self.assertTrue(screenshot['attachments'][0]['desktopId'])
        self.assertEqual(patch_data['text'], diff)
        index = session.sync_timeline
        owner, revision = index.meta['syncProcessSource']
        for change in [{'syncPartialTurns': {cmd['turnId']}}, {'syncStaleSource': True},
                       {'syncProcessSource': (('other', 0), revision)}, {'syncProcessSource': (owner, 'obsolete')}]:
            with self.subTest(change=change), patch.dict(index.meta, change):
                self.assertIsNone(self.bridge._current_detail(session, {'key': cmd['key'], 'version': cmd['version']}))
        # 파일 목록을 확인하는 동안 연결이 바뀌면 기존 연결에서 준비한 본문을 버린다.
        def changed(*_):
            with session.condition:
                session.changed()
        with patch.object(self.bridge, '_timeline_files', side_effect=changed):
            self.assertIsNone(self.bridge._current_detail(session, {'key': cmd['key'], 'version': cmd['version']}))
        with patch.object(self.bridge, '_sync_history_source', wraps=self.bridge._sync_history_source) as history:
            with self.assertRaises(ValueError):
                read('body', key=patch_row['key'], version='0' * 24, file=0)
            history.assert_called_once()
        self.opened_desktop.assert_not_called()

    def test_confirmed_completed_process_does_not_queue_behind_old_history(self):
        thread = test_bridge.THREAD
        items = [raw_example()[0]['items'][0], *({'id': str(i), 'type': 'commandExecution',
                 'command': str(i), 'status': 'completed'} for i in range(145))]
        self.fixture.state.update(turns=[{'turnId': 'done', 'status': 'completed', 'items': items}],
                                  threadRuntimeStatus={'type': 'idle'})
        session = self.bridge.session(thread)
        def read(mode, **options):
            return self.bridge.timeline_read(thread, 'sync', sync_mode=mode, **options)
        group = read('recent')['turns'][-1]['processes'][0]['key']
        with ThreadPoolExecutor(max_workers=1) as pool, session.sync_history_lock:
            first = pool.submit(read, 'process', key=group, limit=100).result(2)
            last = pool.submit(read, 'process', key=group, after=first['next'], limit=100).result(2)
        self.assertIsNone(last['next'])
        self.assertEqual([row['text'] for row in first['rows'] + last['rows']], [str(i) for i in range(145)])
        self.opened_desktop.assert_not_called()

    def test_slow_file_lookup_during_completed_read_does_not_block_live_process(self):
        thread = test_bridge.THREAD
        done, active = raw_example()[:2]
        active.update(status='inProgress', items=active['items'][:2])
        self.fixture.state.update(turns=[done, active], threadRuntimeStatus={'type': 'active'})
        self.bridge.session(thread)
        def read(mode, **options):
            return self.bridge.timeline_read(thread, 'sync', sync_mode=mode, **options)
        turns = read('recent')['turns']
        first, latest = (turn['processes'][0]['key'] for turn in turns[-2:])
        entered, release = threading.Event(), threading.Event()
        def delayed_files(*args):
            if threading.current_thread().name.startswith('finished-files'):
                entered.set()
                if not release.wait(6):
                    raise TimeoutError('file test not released')
            return {}
        with (ThreadPoolExecutor(max_workers=1, thread_name_prefix='finished-files') as saved,
              ThreadPoolExecutor(max_workers=1) as live, patch('bridge.app.service.artifact_paths', delayed_files)):
            historical = saved.submit(read, 'process', key=first)
            try:
                self.assertTrue(entered.wait(2))
                page = live.submit(read, 'process', key=latest, after='latest').result(2)
                self.assertEqual(page['rows'][0]['turnId'], active['turnId'])
            finally:
                release.set()
            self.assertEqual(historical.result(2)['rows'][0]['turnId'], done['turnId'])

    def test_completed_process_rechecks_source_owner_and_partial_turns(self):
        thread = test_bridge.THREAD
        self.fixture.state['turns'] = raw_example()
        session = self.bridge.session(thread)
        def read(mode, **options):
            return self.bridge.timeline_read(thread, 'sync', sync_mode=mode, **options)
        initial = read('recent')
        turn = initial['turns'][-1]
        key = turn['processes'][0]['key']
        projection = session.sync_timeline
        owner, revision = projection.meta['syncProcessSource']
        for change in [{'syncPartialTurns': {turn['id']}}, {'syncStaleSource': True},
                       {'syncProcessSource': (('other', 0), revision)}, {'syncProcessSource': (owner, 'obsolete')}]:
            with self.subTest(fields=change.keys()), patch.dict(projection.meta, change), \
                    patch.object(self.bridge, '_sync_history_source', wraps=self.bridge._sync_history_source) as history:
                page = read('process', key=key)
                self.assertTrue(any(row['text'] == 'echo' for row in page['rows']))
                history.assert_called_once()
        original = self.bridge._timeline_projection
        def changed(*args, **kwargs):
            value = original(*args, **kwargs)
            if kwargs.get('recent_process'):
                with session.condition:
                    session.changed()
                value['rows'] = []
            return value
        with patch.object(self.bridge, '_timeline_projection', side_effect=changed):
            self.assertTrue(read('process', key=key)['rows'])

    def test_process_wait_includes_reacquiring_the_index_before_cursor_validation(self):
        thread = test_bridge.THREAD
        session = self.bridge.session(thread)
        trace = {'wait_ms': 125.0}
        with patch('bridge.app.service.time') as clock, self.assertRaises(sync.SyncCursorChanged):
            clock.monotonic.side_effect = [10.0, 10.25]
            self.bridge._timeline_projection(session, thread, 'sync', 'process', None, False,
                                             {'key': 'no-such-group'}, recent_process=True,
                                             recent_sequence=-1, process_trace=trace)
        self.assertEqual(trace['wait_ms'], 375.0)

    def test_process_failure_diagnostics_do_not_record_chat_data(self):
        with patch.object(self.bridge, 'session', side_effect=TimeoutError('private reason')), \
                self.assertLogs('bridge.app.service', level='WARNING') as log:
            with self.assertRaises(TimeoutError):
                self.bridge.timeline_read('private thread', 'sync', sync_mode='process',
                                          key='private key', before='private cursor')
        self.assertRegex(log.output[0], 'direction=earlier path=session outcome=timeout wait_ms=.* elapsed_ms=')
        self.assertNotIn('private', log.output[0])

    def test_recent_keeps_recovered_process_cursor_when_the_rollout_grows(self):
        thread = test_bridge.THREAD
        question = {'id': 'question', 'type': 'userMessage', 'content': [{'type': 'text', 'text': 'Question'}]}
        tools = [{'id': f'tool-{i}', 'type': 'commandExecution', 'command': f'check item {i}', 'status': 'completed'}
                 for i in range(75)]
        turn = {'turnId': 'active', 'status': 'inProgress'}
        prior = raw_example()[0]
        self.fixture.state.update(turns=[prior, {**turn, 'itemsPagination': {'hasLoadedOldest': False}, 'items': tools[-15:]}],
                                  turnsPagination={'hasLoadedOldest': True}, threadRuntimeStatus={'type': 'active'})
        session = self.bridge.session(thread)
        self.assertTrue(session.connected)
        owner, epoch = session.owner, session.connection_epoch
        revision = [1, 2, 100, 100, 100]

        def saved(sid, *, turn_limit, item_limit):
            items = [question, *tools]
            complete = item_limit >= len(items)
            return {'id': sid, '_historyRevision': revision, 'historyReadSource': 'native-index',
                    'turnsPagination': {'hasLoadedOldest': item_limit >= len(items) + len(prior['items'])},
                    'turns': [{**turn, 'itemsPagination': {'hasLoadedOldest': complete}, 'items': items[-item_limit:]}]}

        def read(mode, **options):
            return self.bridge.timeline_read(thread, 'sync', sync_mode=mode, **options)

        def process_key(page):
            process, = [row['key'] for row in page['index'] if row['kind'] == 'processPage' and row['turnId'] == 'active']
            return process

        with (patch.object(self.bridge, '_check_desktop_snapshot'),
              patch.object(self.bridge.store, 'history_revision', side_effect=lambda _: revision),
              patch.object(self.bridge.store, 'history_status', side_effect=lambda *a, **k: {'revision': revision}),
              patch.object(self.bridge.store, 'history', side_effect=saved) as history,
              patch.object(self.bridge.store, 'live_rollout_activity', return_value={}),
              patch.object(self.bridge, '_call', side_effect=AssertionError('process expansion issued a native write'))):
            original = process_key(read('recent'))
            history.assert_called_once_with(thread, turn_limit=2, item_limit=40)
            with self.assertRaises(sync.SyncCursorChanged):
                read('process', key=original, after='latest')
            history.reset_mock()
            with self.assertRaises(sync.SyncCursorChanged):
                read('process', key=original, after='latest')
            history.assert_not_called()

            for size, appended in ((120, 1), (140, 1), (145, 22)):
                previous_count = 1 + len(tools)
                tools.extend({'id': f'tool-{i}', 'type': 'commandExecution', 'command': f'check item {i}', 'status': 'completed'}
                             for i in range(len(tools), len(tools) + appended))
                with session.condition:
                    session.state = {**session.state, 'turns': [prior, {**turn,
                        'itemsPagination': {'hasLoadedOldest': False}, 'items': tools[-15:]}]}
                    session.revision += 1
                    session.changed(watch=True)
                history.reset_mock()
                revision = [1, 2, size, size, size]
                latest = read('recent')
                key = process_key(latest)
                self.assertNotEqual(key, original)
                self.assertIn(original, latest['deleted'])
                self.assertIn('Question', [row['text'] for row in latest['rows']])
                page = read('process', key=key, after='latest')
                commands = [row['text'] for row in page['rows']]
                while page['previous']:
                    page = read('process', key=key, before=page['previous'])
                    commands[0:0] = [row['text'] for row in page['rows']]
                self.assertEqual(commands, [row['command'] for row in tools])
                widths = [call.kwargs['item_limit'] for call in history.call_args_list]
                self.assertEqual(widths, [previous_count + 20, 1 + len(tools)] if appended > 20 else [previous_count + 20])
            self.assertEqual((session.owner, session.connection_epoch), (owner, epoch))

            full = {**turn, 'items': [question, *tools]}
            self._receive_fixture_snapshot(session, full)
            revision = [1, 2, 150, 150, 150]
            history.reset_mock()
            self.assertIn(original, read('recent')['deleted'])
            history.assert_not_called()

            next_turn = {'turnId': 'next', 'status': 'inProgress', 'itemsPagination': {'hasLoadedOldest': False},
                         'items': [{'id': 'next-tool', 'type': 'commandExecution', 'command': 'next'}]}
            with session.condition:
                session.state = {**session.state, 'turns': [full, next_turn]}
                session.changed(watch=True)
            revision = [1, 2, 155, 155, 155]
            self.assertIn(original, read('recent')['deleted'])
            history.assert_called_once_with(thread, turn_limit=2, item_limit=40)

            with session.condition:
                session.connection_epoch += 1
                session.state = {**session.state, 'turns': self.fixture.state['turns']}
                session.changed(watch=True)
            revision = [1, 2, 160, 160, 160]
            latest = read('recent')
            self.assertEqual(process_key(latest), original)
            self.assertNotIn(original, latest['deleted'])
            self.assertEqual(history.call_args.kwargs['item_limit'], 40)

            # An already hydrated range may replace the shared history window between recent and process.
            session.set_history(saved(thread, turn_limit=22, item_limit=140))
            history.reset_mock()
            with self.assertRaises(sync.SyncCursorChanged):
                read('process', key=original, after='latest')
            history.assert_not_called()
            revision = [1, 2, 180, 180, 180]
            latest = read('recent')
            self.assertNotEqual(process_key(latest), original)
            self.assertIn(original, latest['deleted'])
            history.assert_called_once_with(thread, turn_limit=2, item_limit=1 + len(tools) + 20)

    def test_process_replacement_requires_every_old_activity_in_order(self):
        turn = {'id': 'turn', 'messages': []}
        one = {'id': 'first', 'kind': 'commandExecution', 'role': 'activity', 'text': 'first command'}
        two = {'id': 'second', 'kind': 'commandExecution', 'role': 'activity', 'text': 'second command'}
        original = {'id': 'original', 'kind': 'userMessage', 'role': 'user', 'text': 'Initial input'}
        steering = {'id': 'steering', 'kind': 'steeringUserMessage', 'role': 'user', 'text': 'Follow-up input'}
        before = projection([{**turn, 'messages': [one, two]}])
        cursor, = before.process_groups
        children = tuple(row['key'] for row in before.process_groups[cursor])
        after = projection([{**turn, 'messages': [original, one, steering, two]}])
        self.assertEqual(Bridge._replacement_process_groups(after, cursor, 'turn', children), tuple(after.process_groups))
        self.assertFalse(Bridge._replacement_process_groups(after, cursor, 'another-turn', children))
        self.assertFalse(Bridge._replacement_process_groups(after, cursor, 'turn', children[::-1]))
        missing = projection([{**turn, 'messages': [original, one, steering]}])
        self.assertFalse(Bridge._replacement_process_groups(missing, cursor, 'turn', children))

    def test_recent_page_keeps_pending_questions_from_earlier_turns(self):
        thread = test_bridge.THREAD
        question = {'type': 'agentMessage', 'id': 'question', 'text': '', 'questions': [
            {'title': 'Which option?', 'options': ['first', 'second']}]}
        self.fixture.state['turns'] = [{'turnId': 'old-question', 'status': 'completed', 'items': [question]}, *raw_example(),
                                       {'turnId': 'commentary-only', 'status': 'inProgress',
                                        'items': [{'type': 'agentMessage', 'phase': 'commentary', 'id': f'note-{i}',
                                                   'text': f'progress {i}'} for i in range(22)]}]
        session = self.bridge.session(thread)
        self.assertTrue(session.connected)
        page = self.bridge.timeline_read(thread, 'sync', sync_mode='recent')
        request, = page['meta']['requests']
        self.assertEqual(request['id'], 'async:old-question:question')
        self.assertEqual(sum(sync.primary(row) for row in page['rows']), 20)
        self.assertNotIn('old-question', {row['turnId'] for row in page['rows']})
        self.bridge._skip_question(thread, request['id'], {
            'action': 'skip', 'questionId': request['params']['questions'][0]['id']})
        self.assertFalse(self.bridge.timeline_read(thread, 'sync', sync_mode='watch',
                                                  ifVersion=page['sourceVersion'])['notModified'])

    def test_queue_only_watch_uses_visible_account_and_native_goal_file_changes(self):
        thread = test_bridge.THREAD
        self.fixture.state['threadRuntimeStatus'] = {'type': 'active'}
        self.assertTrue(self.bridge.session(thread).connected)
        read = lambda mode, **options: self.bridge.timeline_read(thread, 'sync', sync_mode=mode, **options)
        with patch.object(self.bridge, '_draft_account_identity', return_value='account-a'):
            before = read('recent')
            other = str(uuid.uuid4())
            with self.bridge.submit_lock:
                self.bridge.submissions[thread + ':' + other] = {'text': 'private', 'status': 'queued',
                                                                 'deliveryAccount': 'account-b'}
            self.assertTrue(read('watch', ifVersion=before['sourceVersion'])['notModified'])
            own = str(uuid.uuid4())
            self.bridge.send(thread, 'own message', own, 'queue')
            after = read('recent')
            self.assertFalse(read('watch', ifVersion=before['sourceVersion'])['notModified'])
            self.assertEqual([(row['id'], row['text']) for row in after['meta']['submissions']], [(own, 'own message')])
            self.assertTrue(read('watch', ifVersion=after['sourceVersion'])['notModified'])
            (self.root / 'goals_1.sqlite-wal').write_bytes(b'new goal revision')
            self.assertFalse(read('watch', ifVersion=after['sourceVersion'])['notModified'])

    def test_connected_recent_reads_latest_recorded_usage_without_loading_history(self):
        from bridge.app.service import LiveSession

        thread = test_bridge.THREAD
        session = LiveSession(thread)
        session.state = {'id': thread, 'turns': []}
        session.connected = True
        rollout = self.root / 'sessions/fixture.jsonl'

        def record(amount):
            with rollout.open('a') as stream:
                stream.write(json.dumps({'type': 'event_msg', 'payload': {'type': 'token_count', 'info': {
                    'last_token_usage': {'total_tokens': amount}, 'model_context_window': 100}}}) + '\n')

        def read(mode, **options):
            return self.bridge.timeline_read(thread, 'sync', sync_mode=mode, **options)

        with patch.object(self.bridge, 'session', return_value=session), patch.object(self.bridge, '_refresh_async'), \
                patch.object(self.bridge.store, 'history', side_effect=AssertionError('complete live history')):
            record(20)
            recent = read('recent')
            self.assertEqual(recent['meta']['contextUsage'], {'usedTokens': 20, 'contextWindow': 100, 'cached': True})
            self.assertTrue(read('watch', ifVersion=recent['sourceVersion'])['notModified'])
            with patch('bridge.features.sessions.store._rollout_metadata_tail', side_effect=AssertionError('unchanged rollout')):
                self.assertEqual(read('recent')['meta']['contextUsage']['usedTokens'], 20)
            with session.condition:
                session.state.update(latestTokenUsageInfo={'last': {'totalTokens': 20}, 'modelContextWindow': 100},
                                     tokenUsageFromHistory=True)
                session.changed()
            record(35)
            self.assertFalse(read('watch', ifVersion=recent['sourceVersion'])['notModified'])
            self.assertEqual(read('recent')['meta']['contextUsage']['usedTokens'], 35)
            with session.condition:
                session.state['latestTokenUsageInfo'] = {'last': {'totalTokens': 12}, 'modelContextWindow': 100}
                session.state.pop('tokenUsageFromHistory')
                session.changed()
            record(41)
            self.assertEqual(read('recent')['meta']['contextUsage'], {'usedTokens': 12, 'contextWindow': 100, 'cached': False})

    def test_saved_codex_sync_has_large_pages_and_existing_owner_is_passive(self):
        read = lambda mode, **options: self.bridge.timeline_read(test_bridge.THREAD, 'sync', sync_mode=mode, **options)
        with patch.object(self.bridge, '_attach') as attach, patch.object(self.bridge.store, 'history',
                return_value={'id': test_bridge.THREAD, 'cwd': '/workspace', 'turns': raw_example()}):
            recent = read('recent')
            earlier = read('older', before=recent['before'], limit=100)
            self.assertEqual(sum(sync.primary(row) for row in recent['rows']), 20)
            self.assertEqual(sum(sync.primary(row) for row in earlier['rows']), 100)
            self.assertFalse(recent['meta']['connected'])
            self.assertEqual(read('older', before=recent['before'], limit=100, ifVersion=earlier['version'])['rows'], [])
            attach.assert_not_called()

    def test_native_index_reaches_question_beyond_twelve_windows_and_reuses_completed_pages(self):
        import sqlite3
        from contextlib import closing

        thread = test_bridge.THREAD
        total = 1601
        rollout = self.root / 'sessions/fixture.jsonl'
        rollout.write_text(json.dumps({'type': 'event_msg', 'payload': {'type': 'token_count', 'info': {
            'last_token_usage': {'total_tokens': 425}, 'model_context_window': 2000}}}) + '\n')
        with closing(sqlite3.connect(self.root / 'thread_history_1.sqlite')) as db, db:
            db.executescript("""
                CREATE TABLE thread_items(thread_id,turn_id,rollout_ordinal,item_json);
                CREATE TABLE thread_turns(thread_id,turn_id,status,error_json,started_at,first_user_item_id);
                CREATE TABLE thread_history_projection_state(thread_id,next_rollout_byte_offset);
            """)
            db.execute('INSERT INTO thread_history_projection_state VALUES(?,?)', (thread, rollout.stat().st_size))
            db.execute('INSERT INTO thread_turns VALUES(?,?,?,?,?,?)', (thread, 't', 'completed', None, 1, 'q'))
            items = [{'id': 'q', 'type': 'userMessage', 'content': [{'type': 'text', 'text': 'original'}]},
                     *({'id': str(i), 'type': 'commandExecution', 'command': str(i)} for i in range(total)),
                     {'id': 'a', 'type': 'agentMessage', 'text': 'answer'}]
            db.executemany('INSERT INTO thread_items VALUES(?,?,?,?)',
                           ((thread, 't', i, json.dumps(item)) for i, item in enumerate(items)))
        read = lambda mode, **kw: self.bridge.timeline_read(thread, 'sync', sync_mode=mode, **kw)
        recent = read('recent')
        self.assertEqual([r['text'] for r in recent['rows'] if sync.primary(r)], ['original', 'answer'])
        self.assertEqual(recent['meta']['contextUsage'], {'usedTokens': 425, 'contextWindow': 2000, 'cached': True})
        group = recent['turns'][0]['processes'][0]['key']
        orders = []
        page = {}
        with patch.object(self.bridge.store, 'history', side_effect=AssertionError('unnecessary source reread')):
            while not orders or page.get('next'):
                page = read('process', key=group, limit=100, **({'after': page['next']} if orders else {}))
                orders.extend(row['order'] for row in page['rows'])
        self.assertEqual(orders, list(range(total)))

    def test_large_saved_process_reopens_command_and_screenshot_in_order_after_reconnect(self):
        import sqlite3
        from contextlib import closing
        from test_tool_images import PNG, image

        thread = test_bridge.THREAD
        rollout = self.root / 'sessions/fixture.jsonl'
        rollout.write_text('')
        body = '작업 기록 🖥' * 5000
        items = [
            {'id': 'q', 'type': 'userMessage', 'content': [{'type': 'text', 'text': 'original'}]},
            {'id': 'shot', 'type': 'mcpToolCall', 'server': 'cua_repl', 'tool': 'js',
             'arguments': {'title': '화면 확인'}, 'result': {'content': [
                 {'type': 'text', 'text': 'capture-' + body}, image()]}},
            *({'id': str(i), 'type': 'commandExecution', 'command': str(i),
               'aggregatedOutput': f'output-{i}-' + body} for i in range(24)),
            {'id': 'a', 'type': 'agentMessage', 'text': 'answer'}]
        with closing(sqlite3.connect(self.root / 'thread_history_1.sqlite')) as db, db:
            db.executescript("""
                CREATE TABLE thread_items(thread_id,turn_id,rollout_ordinal,item_json);
                CREATE TABLE thread_turns(thread_id,turn_id,status,error_json,started_at,first_user_item_id);
                CREATE TABLE thread_history_projection_state(thread_id,next_rollout_byte_offset);
            """)
            db.execute('INSERT INTO thread_history_projection_state VALUES(?,?)', (thread, 0))
            db.execute('INSERT INTO thread_turns VALUES(?,?,?,?,?,?)', (thread, 't', 'completed', None, 1, 'q'))
            db.executemany('INSERT INTO thread_items VALUES(?,?,?,?)',
                           ((thread, 't', i, json.dumps(item, ensure_ascii=False)) for i, item in enumerate(items)))
        read = lambda mode, **kw: self.bridge.timeline_read(thread, 'sync', sync_mode=mode, **kw)
        stats = []
        self.bridge.store.read_stats = lambda **values: stats.append(values)
        for _ in range(2):
            recent = read('recent')
            self.assertEqual([r['text'] for r in recent['rows'] if sync.primary(r)], ['original', 'answer'])
            group = recent['turns'][0]['processes'][0]['key']
            page = read('process', key=group, limit=50)
            self.assertEqual([row['order'] for row in page['rows']], list(range(25)))
            for row in page['rows'][:2]:
                detail = read('body', key=row['key'], version=row['version'])
                if row['order'] == 0:
                    self.assertEqual(len(detail['attachments']), 1)
                    self.assertNotIn(PNG, json.dumps(detail))
                    self.assertIn('capture-', detail['text'])
                else:
                    self.assertIn('output-0-', detail['text'])
            json.dumps([recent, page], ensure_ascii=False)
            self.assertGreater(self.bridge.performance_counts()['timeline_rows'], 0)
            self.bridge.live.clear()
        self.assertTrue(any(sample.get('spill_bytes') for sample in stats))

    def test_partial_owner_turn_joins_saved_prefix_without_restoring_an_obsolete_answer(self):
        from bridge.app.service import LiveSession

        thread = test_bridge.THREAD
        session = LiveSession(thread)
        tool = {'id': 'tool', 'type': 'commandExecution', 'command': 'visible boundary'}
        saved = {'id': thread, 'turns': [{'turnId': 't', 'status': 'completed', 'items': [
            {'type': 'userMessage', 'id': 'q', 'content': [{'type': 'text', 'text': 'original'}]},
            tool, {'type': 'agentMessage', 'id': 'old', 'text': 'superseded'}]}]}
        native = {'turnId': 't', 'status': 'inProgress', 'itemsPagination': {'hasLoadedOldest': False},
                  'items': [tool, {'type': 'agentMessage', 'id': 'live', 'text': 'current'}]}
        with session.condition:
            session.state = {'id': thread, 'turns': [native]}
            session.connected = True
            session.changed()
        with patch.object(self.bridge, 'session', return_value=session), \
                patch.object(self.bridge.store, 'history', return_value=saved):
            data = self.bridge.timeline_read(thread, 'sync', sync_mode='recent')
        self.assertEqual([r['text'] for r in data['rows'] if sync.primary(r)], ['original', 'current'])
        self.assertEqual([r['id'] for r in native['items']], ['tool', 'live'])
        self.assertEqual(data['turns'][0]['status'], 'inProgress')

    def test_recent_rollout_fallback_does_not_expand_the_explicit_history_window(self):
        from bridge.app.service import LiveSession

        thread = test_bridge.THREAD
        turns = raw_example()
        session = LiveSession(thread)
        session.sync_history_turn_limit = 176
        session.sync_history_item_limit = 6400
        session.history_limit = 88
        session.timeline_limit = 3200
        native = {**turns[-1], 'status': 'inProgress', 'itemsPagination': {'hasLoadedOldest': False},
                  'items': [turns[-1]['items'][1], {'id': 'live', 'type': 'agentMessage', 'text': 'current'}]}
        with session.condition:
            session.state = {'id': thread, 'turns': [native], 'turnsPagination': {'hasLoadedOldest': False},
                             'threadRuntimeStatus': {'type': 'active'}}
            session.connected = True
            session.changed()

        def saved_history(sid, *, turn_limit, item_limit):
            # An index lag ignores the item limit and falls back to whole turns.
            return {'id': sid, 'turns': turns[-turn_limit:], 'historyReadSource': 'rollout',
                    'turnsPagination': {'hasLoadedOldest': turn_limit >= len(turns)}}

        with patch.object(self.bridge, 'session', return_value=session), \
                patch.object(self.bridge.store, 'history', side_effect=saved_history) as history:
            recent = self.bridge.timeline_read(thread, 'sync', sync_mode='recent')
            history.assert_called_once_with(thread, turn_limit=2, item_limit=40)
            self.assertEqual(recent['meta']['status'], 'active')
            self.assertEqual([row['text'] for row in recent['rows'] if sync.primary(row)],
                             ['question-63', 'answer-63', 'question-64', 'current'])
            self.assertTrue(recent['hasMore'])
            self.assertIsNotNone(recent['before'])
            self.assertEqual((session.sync_history_turn_limit, session.sync_history_item_limit), (176, 6400))

            history.reset_mock()
            older = self.bridge.timeline_read(thread, 'sync', sync_mode='older', before=recent['before'], limit=100)
            self.assertGreaterEqual(history.call_args_list[0].kwargs['turn_limit'], 176)
            self.assertGreaterEqual(history.call_args_list[0].kwargs['item_limit'], 6400)
            messages = [row['text'] for row in older['rows'] if sync.primary(row)]
            self.assertEqual(len(messages), 100)
            self.assertEqual(messages[-1], 'answer-62')

    def test_concurrent_local_recent_requests_share_a_saved_read_without_blocking_watch(self):
        from bridge.app.service import LiveSession

        thread = test_bridge.THREAD
        session = LiveSession(thread)
        saved = {'id': thread, 'turns': raw_example()[-2:], 'historyReadSource': 'rollout',
                 'turnsPagination': {'hasLoadedOldest': False}}
        entered, second_started, release = threading.Event(), threading.Event(), threading.Event()

        def saved_history(sid, *, turn_limit, item_limit):
            if not entered.is_set():
                entered.set()
                if not release.wait(5):
                    raise TimeoutError('test did not release the saved read')
            return saved

        def recent():
            return self.bridge.timeline_read(thread, 'sync', sync_mode='recent')

        def second_recent():
            second_started.set()
            return recent()

        with (ThreadPoolExecutor(max_workers=3) as pool,
              patch.object(self.bridge, 'session', return_value=session),
              patch.object(self.bridge, '_refresh_async'),
              patch.object(self.bridge.store, 'history', side_effect=saved_history) as history):
            first = pool.submit(recent)
            try:
                self.assertTrue(entered.wait(2))
                second = pool.submit(second_recent)
                self.assertTrue(second_started.wait(2))
                watch = pool.submit(self.bridge.timeline_read, thread, 'sync', sync_mode='watch').result(2)
                self.assertFalse(watch['notModified'])
                with self.assertRaises(FutureTimeoutError):
                    second.result(.2)
            finally:
                release.set()
            page = first.result(2)
            self.assertEqual(page, second.result(2))
            self.assertEqual(page['rows'][-1]['text'], 'answer-64')
            history.assert_called_once_with(thread, turn_limit=2, item_limit=40)

    def test_watch_updates_from_saved_revision_without_resending_upstream_bodies(self):
        read = lambda mode, **options: self.bridge.timeline_read(test_bridge.THREAD, 'sync', sync_mode=mode, **options)
        saved = {'id': test_bridge.THREAD, 'turns': raw_example()}
        with patch.object(self.bridge, '_refresh_async') as attach, patch.object(self.bridge.store, 'history', return_value=saved) as history, \
                patch.object(self.bridge.store, 'history_revision', return_value=[1, 2, 3]) as revision:
            recent = read('recent')
            history.assert_called_once()
            self.assertTrue(read('watch', ifVersion=recent['sourceVersion'])['notModified'])
            revision.return_value = [1, 2, 4]
            self.assertFalse(read('watch', ifVersion=recent['sourceVersion'])['notModified'])
            history.assert_called_once()
            read('recent')
            self.assertEqual(history.call_count, 2)
            self.assertEqual(attach.call_count, 2)

    def test_recent_displays_persisted_turn_while_complete_owner_snapshot_lags(self):
        import sqlite3
        from contextlib import closing

        thread = test_bridge.THREAD
        request_id = str(uuid.uuid4())
        rollout = self.root / 'sessions/fixture.jsonl'

        def turn(identifier, question, answer, client_id=None):
            user = {'id': identifier + '-q', 'type': 'userMessage',
                    'content': [{'type': 'text', 'text': question}]}
            if client_id:
                user['clientId'] = client_id
            return {'turnId': identifier, 'status': 'completed', 'items': [user,
                    {'id': identifier + '-a', 'type': 'agentMessage', 'text': answer}]}

        previous = turn('previous', 'Earlier question', 'Earlier answer')
        sent = turn('sent', 'Just submitted', 'Persisted answer', request_id)
        previous['turnStartedAtMs'] = 1797120000000
        sent['turnStartedAtMs'] = 1797120004000
        self.fixture.state.update(turns=[previous], turnsPagination={'hasLoadedOldest': True},
                                  requests=[{'id': 7, 'method': 'item/commandExecution/requestApproval',
                                             'params': {'command': 'pwd'}}])
        read = lambda mode, **options: self.bridge.timeline_read(thread, 'sync', sync_mode=mode, **options)

        with closing(sqlite3.connect(self.root / 'thread_history_1.sqlite')) as db:
            db.executescript('''
                CREATE TABLE thread_items(thread_id,turn_id,rollout_ordinal,item_json);
                CREATE TABLE thread_turns(thread_id,turn_id,status,error_json,started_at,first_user_item_id);
                CREATE TABLE thread_history_projection_state(thread_id PRIMARY KEY,next_rollout_byte_offset);
            ''')

            def persist(row, ordinal):
                identifier = row['turnId']
                first, final = row['items']
                records = ({'type': 'task_started'},
                           {'type': 'item_completed', 'item': {**first, 'type': 'UserMessage'}},
                           {'type': 'item_completed', 'item': {**final, 'type': 'AgentMessage'}},
                           {'type': 'task_complete'})
                with rollout.open('a', encoding='utf-8') as stream:
                    for i, payload in enumerate(records):
                        stream.write(json.dumps({'type': 'event_msg', 'timestamp': f'2026-12-13T00:00:{ordinal + i:02}Z',
                            'payload': {**payload, 'thread_id': thread, 'turn_id': identifier}}) + '\n')
                with db:
                    db.execute('INSERT INTO thread_turns VALUES(?,?,?,?,?,?)',
                               (thread, identifier, 'completed', None, 1797120000 + ordinal, first['id']))
                    db.executemany('INSERT INTO thread_items VALUES(?,?,?,?)',
                                   [(thread, identifier, ordinal + i, json.dumps(item))
                                    for i, item in enumerate(row['items'])])
                    db.execute('INSERT OR REPLACE INTO thread_history_projection_state VALUES(?,?)',
                               (thread, rollout.stat().st_size))

            persist(previous, 0)
            session = self.bridge.session(thread)
            owner, epoch, stale = session.owner, session.connection_epoch, session.state
            self.assertTrue(session.connected)
            with (patch.object(self.bridge, '_request_desktop_snapshot', return_value=False),
                  patch.object(self.bridge, '_call', side_effect=AssertionError('recent read issued a native write'))):
                before = read('recent')
                self.assertEqual([row['text'] for row in before['rows'] if sync.primary(row)],
                                 ['Earlier question', 'Earlier answer'])
                persist(sent, 4)
                self.assertFalse(read('watch', ifVersion=before['sourceVersion'])['notModified'])
                latest = read('recent')
                self.assertEqual([row['text'] for row in latest['rows'] if sync.primary(row)],
                                 ['Earlier question', 'Earlier answer', 'Just submitted', 'Persisted answer'])
                question, answer = [row for row in latest['rows'] if row['turnId'] == 'sent']
                self.assertEqual(question['requestId'], request_id)
                self.assertFalse(question['editable'])
                self.assertFalse(answer['forkable'])
                self.assertTrue(read('watch', ifVersion=latest['sourceVersion'])['notModified'])
                self.assertEqual(latest['meta']['status'], before['meta']['status'])
                self.assertEqual([request['id'] for request in latest['meta']['requests']], [7])
                self.assertEqual(latest['meta']['requests'], before['meta']['requests'])
                self.assertIs(session.state, stale)
                self.assertEqual((session.owner, session.connection_epoch), (owner, epoch))

                self.bridge._event({'method': 'thread-stream-state-changed', 'sourceClientId': owner, 'version': 11,
                    'params': {'hostId': self.bridge.native_host, 'conversationId': thread,
                               'change': {'type': 'snapshot', 'revision': session.revision + 1,
                                          'conversationState': {**stale, 'turns': [previous, sent]}}}})
                confirmed = read('recent')
                self.assertEqual([row['key'] for row in confirmed['index']],
                                 [row['key'] for row in latest['index']])
                self.assertTrue(next(row for row in confirmed['index'] if row['key'] == question['key'])['editable'])

                # The owner can rewind before its file moves. Already confirmed rows stay gone.
                self.bridge._event({'method': 'thread-stream-state-changed', 'sourceClientId': owner, 'version': 11,
                    'params': {'hostId': self.bridge.native_host, 'conversationId': thread,
                               'change': {'type': 'snapshot', 'revision': session.revision + 1,
                                          'conversationState': {**stale, 'turns': [previous]}}}})
                self.assertNotIn(question['key'], {row['key'] for row in read('recent')['index']})

                # A short stored item window can be disjoint from the owner snapshot.
                newest = {**turn('new-window', 'Newest question', 'Newest answer'),
                          'turnStartedAtMs': 1797120012000}
                persist(newest, 12)
                stored = self.bridge.store.history(thread, turn_limit=4, item_limit=40)
                with patch.object(self.bridge.store, 'history', return_value={**stored, 'turns': [newest],
                        'savedHistoryPartial': True, 'turnsPagination': {'hasLoadedOldest': False}}):
                    separated = read('recent')
                self.assertEqual([row['text'] for row in separated['rows'] if sync.primary(row)],
                                 ['Newest question', 'Newest answer'])
                self.assertTrue(separated['hasMore'])
                self.assertTrue(read('watch', ifVersion=separated['sourceVersion'])['notModified'])

                # After an owner update, the stored item can recover the input without a second row.
                active = {'turnId': 'new-window', 'status': 'inProgress', 'items': [],
                          'params': {'input': [{'type': 'text', 'text': 'Newest question'}]}}
                self.bridge._event({'method': 'thread-stream-state-changed', 'sourceClientId': owner, 'version': 11,
                    'params': {'hostId': self.bridge.native_host, 'conversationId': thread,
                               'change': {'type': 'snapshot', 'revision': session.revision + 1,
                                          'conversationState': {**stale, 'turns': [active],
                                                                'threadRuntimeStatus': {'type': 'active'}}}}})
                recovered = read('recent')
                self.assertEqual([row['text'] for row in recovered['rows'] if row['role'] == 'user'],
                                 ['Newest question'])
                self.assertEqual(recovered['meta']['status'], 'active')

                # A file revision can advance between the watch probe and the stored page read.
                persist(turn('late', 'Late question', 'Late answer'), 20)
                original_history = self.bridge.store.history

                def extend_then_read(*args, **options):
                    persist(turn('during-read', 'Racing question', 'Racing answer'), 28)
                    return original_history(*args, **options)

                with patch.object(self.bridge.store, 'history', side_effect=extend_then_read) as store_read:
                    latest = read('recent')
                store_read.assert_called_once()
                self.assertIn('Racing answer', [row['text'] for row in latest['rows']])
                self.assertTrue(read('watch', ifVersion=latest['sourceVersion'])['notModified'])
                self.assertEqual(self.bridge.submissions, {})
                self.opened_desktop.assert_not_called()

    def _receive_fixture_snapshot(self, session, turn):
        self.bridge._event({'method': 'thread-stream-state-changed', 'sourceClientId': session.owner, 'version': 11,
            'params': {'hostId': self.bridge.native_host, 'conversationId': session.id,
                       'change': {'type': 'snapshot', 'revision': session.revision + 1,
                                  'conversationState': {**session.state, 'turns': [turn],
                                      'turnsPagination': {'hasLoadedOldest': True},
                                      'threadRuntimeStatus': {'type': 'active'}}}}})

    def test_recent_preserves_message_order_until_native_snapshot_catches_up(self):
        thread = test_bridge.THREAD
        session = self.bridge.session(thread)
        self.assertTrue(session.connected)
        owner, epoch = session.owner, session.connection_epoch

        def read():
            return self.bridge.timeline_read(thread, 'sync', sync_mode='recent')

        for number, status in enumerate(('inProgress', 'completed'), 1):
            with self.subTest(status=status):
                turn_id = f'turn-{number}'
                request_id = str(uuid.uuid4())
                first = {'id': 'first-user', 'type': 'userMessage',
                         'content': [{'type': 'text', 'text': 'Initial request'}]}
                native_before = {'id': 'native-command', 'type': 'commandExecution',
                                 'status': 'completed', 'command': 'pwd'}
                before = {'id': 'first-update', 'type': 'agentMessage', 'phase': 'commentary',
                          'text': 'First progress update'}
                steering = {'id': 'steering', 'type': 'steeringUserMessage', 'status': 'accepted',
                            'clientId': request_id, 'input': [{'type': 'text', 'text': 'Follow-up input'}]}
                after = {'id': 'second-update', 'type': 'agentMessage', 'phase': 'commentary',
                         'text': 'Second progress update'}
                native_after = {'id': 'native-tool', 'type': 'mcpToolCall', 'status': 'completed',
                                'server': 'host', 'tool': 'check'}
                final = [{'id': 'final', 'type': 'agentMessage', 'phase': 'final_answer',
                          'text': 'Final answer'}] if status == 'completed' else []
                turn = {'turnId': turn_id, 'status': status}
                self._receive_fixture_snapshot(session, {**turn,
                    'items': [first, native_before, before, after, native_after, *final]})
                stale = session.state
                revision = [1, 2, 100 * number, 100 * number, 100 * number]
                saved = {'id': thread, '_historyRevision': revision,
                         'turns': [{**turn, 'items': [first, before, steering, after, *final]}]}
                activity = {turn_id: {'started': True, 'message': steering['id'],
                                      'userMessages': {first['id']: None, steering['id']: request_id}}}
                if final:
                    activity[turn_id].update(message=final[0]['id'], status='completed')
                with (patch.object(self.bridge.store, 'live_rollout_activity', return_value=activity),
                      patch.object(self.bridge.store, 'history', return_value=saved),
                      patch.object(self.bridge.store, 'history_status', return_value={'revision': revision}),
                      patch.object(self.bridge.store, 'history_revision', return_value=revision),
                      patch.object(self.bridge, '_request_desktop_snapshot', return_value=False),
                      patch.object(self.bridge, '_call', side_effect=AssertionError('recent read issued a native write'))):
                    recovered = read()
                    primary = [row for row in recovered['rows'] if sync.primary(row)]
                    self.assertEqual([row['text'] for row in primary], [first['content'][0]['text'],
                                     'Follow-up input', *[row['text'] for row in final]])
                    self.assertEqual(primary[1]['requestId'], request_id)
                    self.assertFalse(primary[1]['originalQuestion'])
                    self.assertIs(session.state, stale)
                    self.assertEqual((session.owner, session.connection_epoch), (owner, epoch))
                    order = [(row['key'], row['kind'], row['text']) for row in session.sync_timeline.rows]
                    self.assertEqual([(kind, body) for _, kind, body in order[1:6]], [
                        ('commandExecution', ''), ('agentMessage', 'First progress update'),
                        ('steeringUserMessage', 'Follow-up input'), ('agentMessage', 'Second progress update'),
                        ('mcpToolCall', ''),
                    ])

                    self._receive_fixture_snapshot(session, {**turn,
                        'items': [first, native_before, before, steering, after, native_after, *final]})
                    confirmed = read()
                    self.assertEqual([(row['key'], row['kind'], row['text']) for row in session.sync_timeline.rows], order)
                    self.assertEqual([row['key'] for row in confirmed['index']],
                                     [row['key'] for row in recovered['index']])

    def test_recent_waits_for_native_order_before_acknowledging_ambiguous_saved_input(self):
        thread = test_bridge.THREAD
        session = self.bridge.session(thread)
        self.assertTrue(session.connected)

        def read(mode='recent', **options):
            return self.bridge.timeline_read(thread, 'sync', sync_mode=mode, **options)

        def steering(identifier):
            return {'id': identifier, 'type': 'steeringUserMessage', 'status': 'accepted',
                    'input': [{'type': 'text', 'text': identifier}]}

        original = {'id': 'initial', 'type': 'userMessage',
                    'content': [{'type': 'text', 'text': 'Initial request'}]}
        before, between, native_only, after = [
            {'id': identifier, 'type': 'agentMessage', 'phase': 'commentary', 'text': identifier}
            for identifier in ('before', 'between', 'native-only', 'after')
        ]
        clear = steering('clearly ordered steering')
        ambiguous = steering('steering with unknown position')
        for number, status in enumerate(('inProgress', 'completed'), 1):
            with self.subTest(status=status):
                turn_id = f'turn-{number}'
                turn = {'turnId': turn_id, 'status': status}
                final = [{'id': 'final', 'type': 'agentMessage', 'phase': 'final_answer',
                          'text': 'Final answer'}] if status == 'completed' else []
                self._receive_fixture_snapshot(session, {**turn,
                    'items': [original, before, between, native_only, after, *final]})
                revision = [1, 2, 100 * number, 100 * number, 100 * number]
                saved = {'id': thread, '_historyRevision': revision,
                         'turns': [{**turn, 'items': [original, before, clear, between, ambiguous, after, *final]}]}
                activity = {turn_id: {'started': True, 'message': final[0]['id'] if final else after['id'],
                                      'userMessages': {row['id']: None for row in (original, clear, ambiguous)}}}
                with (patch.object(self.bridge.store, 'live_rollout_activity', return_value=activity),
                      patch.object(self.bridge.store, 'history', return_value=saved),
                      patch.object(self.bridge.store, 'history_status', return_value={'revision': revision}),
                      patch.object(self.bridge.store, 'history_revision', return_value=revision),
                      patch.object(self.bridge, '_request_desktop_snapshot', return_value=False),
                      patch.object(self.bridge, '_call', side_effect=AssertionError('recent read issued a native write'))):
                    provisional = read()
                    expected = ['Initial request', before['text'], clear['id'], between['text']]
                    remaining = [native_only['text'], after['text'], *[row['text'] for row in final]]
                    self.assertEqual([row['text'] for row in session.sync_timeline.rows], expected + remaining)
                    self.assertFalse(read('watch', ifVersion=provisional['sourceVersion'])['notModified'])

                    self._receive_fixture_snapshot(session, {**turn,
                        'items': [original, before, clear, between, ambiguous, native_only, after, *final]})
                    confirmed = read()
                    self.assertEqual([row['text'] for row in session.sync_timeline.rows],
                                     expected + [ambiguous['id']] + remaining)
                    self.assertTrue(read('watch', ifVersion=confirmed['sourceVersion'])['notModified'])

    def test_overlapping_recent_and_older_reads_keep_their_rows_and_revision(self):
        from bridge.app.service import LiveSession

        thread = test_bridge.THREAD
        turns = raw_example()
        revisions = {64: [1, 2, 100, 100, 100], 65: [1, 2, 120, 120, 120]}
        saved_count = 64

        def read(mode, **options):
            return self.bridge.timeline_read(thread, 'sync', sync_mode=mode, **options)

        for first in ('recent', 'older'):
            with self.subTest(first=first):
                session = LiveSession(thread)
                saved_count = 64
                entered = {mode: threading.Event() for mode in ('recent', 'older')}
                release = {mode: threading.Event() for mode in entered}

                def saved_history(sid, *, turn_limit, item_limit):
                    worker = threading.current_thread().name.split('_', 1)[0]
                    count = 64 if worker == 'older' else saved_count
                    if worker in entered:
                        entered[worker].set()
                        if not release[worker].wait(5):
                            raise TimeoutError(f'{worker} fixture read was not released')
                    return {'id': sid, 'turns': turns[:count][-turn_limit:], '_historyRevision': revisions[count],
                            'turnsPagination': {'hasLoadedOldest': turn_limit >= count}}

                with (patch.object(self.bridge, 'session', return_value=session),
                      patch.object(self.bridge, '_refresh_async'),
                      patch.object(self.bridge.store, 'history', side_effect=saved_history) as history,
                      patch.object(self.bridge.store, 'history_revision', side_effect=lambda _: revisions[saved_count]),
                      ThreadPoolExecutor(max_workers=1, thread_name_prefix='older') as older_worker,
                      ThreadPoolExecutor(max_workers=1, thread_name_prefix='recent') as recent_worker):
                    initial = read('recent')
                    older = older_worker.submit(read, 'older', before=initial['before'], limit=100)
                    try:
                        self.assertTrue(entered['older'].wait(2))
                        saved_count = 65
                        recent = recent_worker.submit(read, 'recent')
                        self.assertTrue(entered['recent'].wait(2))
                        release[first].set()
                        {'recent': recent, 'older': older}[first].result(3)
                    finally:
                        for event in release.values():
                            event.set()
                    earlier, latest = older.result(3), recent.result(3)
                    self.assertFalse(earlier['reset'])
                    self.assertTrue(earlier['hasMore'])
                    self.assertIsNotNone(earlier['before'])
                    primary = [row['text'] for row in earlier['rows'] if sync.primary(row)]
                    self.assertEqual((len(primary), primary[-1]), (100, 'answer-61'))
                    self.assertEqual(latest['rows'][-1]['text'], 'answer-64')
                    # 같은 출처를 해시한 watch는 본문을 다시 읽을 필요가 없다.
                    calls = history.call_count
                    self.assertTrue(read('watch', ifVersion=latest['sourceVersion'])['notModified'])
                    self.assertEqual(history.call_count, calls)

    def test_narrow_rollout_keeps_visible_diff_until_its_source_is_replaced(self):
        from bridge.app.service import LiveSession

        thread = test_bridge.THREAD
        native = raw_example()
        saved = copy.deepcopy(native)
        hunk = '@@ -1 +1 @@\n-before\n+after\n'
        saved[60]['_nativeFileChanges'] = [{'path': 'edited.txt', 'added': 1, 'removed': 1, 'diff': hunk}]
        original = [1, 2, 100, 100, 100]
        appended = [1, 2, 120, 120, 120]
        replaced = [1, 3, 140, 140, 140]
        revision = original
        session = LiveSession(thread)
        with session.condition:
            session.connected = True
            session.state = {'id': thread, 'turns': native[-10:], 'turnsPagination': {'hasLoadedOldest': False}}
            session.changed()
        def read_history(sid, *, turn_limit, item_limit):
            turns = native if revision == replaced else saved
            return {'id': sid, 'turns': turns[-turn_limit:], '_historyRevision': revision,
                    'turnsPagination': {'hasLoadedOldest': turn_limit >= len(turns)}}

        def read(mode, **options):
            return self.bridge.timeline_read(thread, 'sync', sync_mode=mode, **options)

        def footer(page):
            return next((row for row in page['rows'] if row.get('fileSummary') and row['turnId'] == 'turn-60'), None)

        with (patch.object(self.bridge, 'session', return_value=session),
              patch.object(self.bridge.store, 'history', side_effect=read_history) as history,
              patch.object(self.bridge.store, 'history_status', side_effect=lambda *args, **kwargs: {'revision': revision})):
            # 과거 구간 조회가 넓은 원본 및 편집 근거를 이미 캐시에 적재했다.
            initial = read('recent')
            read('older', before=initial['before'], limit=18)
            before = footer(read('recent'))
            self.assertIsNotNone(before)
            history.reset_mock()
            revision = appended
            after = footer(read('recent'))
            history.assert_called_once_with(thread, turn_limit=2, item_limit=40)
            self.assertIsNotNone(after)
            self.assertEqual((after['key'], after['version']), (before['key'], before['version']))
            detail = read('body', key=after['key'], version=after['version'], file=0)
            self.assertEqual(detail['text'], hunk)

            revision = replaced
            page = read('recent')
            self.assertIn('answer-60', [row['text'] for row in page['rows']])
            self.assertIsNone(footer(page))
            with self.assertRaises(sync.SyncCursorChanged):
                read('body', key=after['key'], version=after['version'], file=0)

    def test_older_can_finish_while_every_history_read_is_overtaken_by_recent(self):
        from bridge.app.service import LiveSession
        from bridge.features.sessions.tool_images import ToolImageCache
        from test_tool_images import PNG

        thread = test_bridge.THREAD
        session = LiveSession(thread, image_cache=ToolImageCache())
        turns = raw_example()
        turns[14]['items'].insert(1, {'id': 'old-screenshot', 'type': 'mcpToolCall', 'server': 'cua_repl', 'tool': 'js',
                                    'result': {'_meta': {'codex/toolSurface': {'screenshot': {'url': 'data:image/png;base64,' + PNG}}}}})
        generation = 100
        historical_limits = []

        def revision(_):
            return [1, 2, generation, generation, generation]

        def read(mode, **options):
            return self.bridge.timeline_read(thread, 'sync', sync_mode=mode, **options)

        def read_history(sid, *, turn_limit, item_limit):
            nonlocal generation
            stamp = revision(sid)
            if turn_limit > 2:
                historical_limits.append(turn_limit)
                generation += 1
                self.assertEqual(read('recent')['rows'][-1]['text'], 'answer-64')
            return {'id': sid, 'turns': turns[-turn_limit:], '_historyRevision': stamp,
                    'turnsPagination': {'hasLoadedOldest': turn_limit >= len(turns)}}

        with (patch.object(self.bridge, 'session', return_value=session),
              patch.object(self.bridge.store, 'history', side_effect=read_history),
              patch.object(self.bridge.store, 'history_revision', side_effect=revision)):
            recent = read('recent')
            older = read('older', before=recent['before'], limit=100)
            messages = [row['text'] for row in older['rows'] if sync.primary(row)]
            self.assertEqual((len(messages), messages[-1]), (100, 'answer-62'))
            self.assertTrue(older['hasMore'])
            self.assertIsNotNone(older['before'])
            self.assertEqual(historical_limits, [22, 44, 88])
            self.assertEqual(len(session.history_state['turns']), 2)
            self.assertNotIn('_requestHistory', older['meta'])
            json.dumps(older)  # 내부 이미지 원본 객체는 공개 응답에 포함될 수 없다.

            group = next(item['processCursor'] for item in older['index']
                         if item.get('processCursor') and item['turnId'] == 'turn-14')
            activity = read('process', key=group)
            screenshot = next(row for row in activity['rows'] if row['kind'] == 'mcpToolCall')
            detail = read('body', key=screenshot['key'], version=screenshot['version'])
            image, = detail['attachments']
            self.assertNotIn(PNG, json.dumps(detail))
            sequence = session.sequence
            # A separate state read only sees the recent saved source while
            # the browser is loading an image from the published older page.
            session.view()
            self.assertEqual(session.sequence, sequence)
            preview, source = self.bridge.desktop_image_preview(thread, image['desktopId'])
            self.assertEqual((source, preview['previewMime']), ('tool', 'image/png'))

            # 구 접두 구간의 응답에서는 최신 원본의 행 삭제를 확정하지 않는다.
            missing = 'a' * 24 + '-0'
            refreshed = read('range', start=older['range']['start'], end=older['range']['end'],
                             limit=100, known={missing: 'b' * 24})
            self.assertFalse(refreshed['range']['complete'])
            self.assertEqual(refreshed['deleted'], [])
            cases = [('older', {'before': missing}),
                     ('range', {'start': older['before'], 'end': missing}),
                     ('body', {'key': missing}),
                     ('process', {'key': 'process-' + 'a' * 24})]
            for mode, options in cases:
                with self.subTest(mode=mode):
                    with self.assertRaises(sync.SyncCursorChanged):
                        read(mode, **options)

    def test_saved_tail_images_follow_projected_turns_and_current_owner(self):
        import base64
        from bridge.app.service import LiveSession
        from test_tool_images import PNG

        thread = test_bridge.THREAD
        session = LiveSession(thread)
        raw = base64.b64decode(PNG)
        preview, generated, hidden, overlap, markdown = [self.root / f'preview-{i}.png' for i in range(5)]
        for path in (preview, generated, hidden, overlap, markdown):
            path.write_bytes(raw)
        first, last = raw_example()[-2:]
        last['items'][1:1] = [
            {'type': 'ImageView', 'id': 'preview', 'path': str(preview), 'status': 'completed'},
            {'type': 'imageGeneration', 'id': 'drawing', 'savedPath': str(generated), 'status': 'completed'},
            {'type': 'agentMessage', 'id': 'link', 'text': f'![example]({markdown})'},
        ]
        desktop, steering, replaced = [self.root / f'user-{i}.png' for i in range(3)]
        for path in (desktop, steering, replaced):
            path.write_bytes(raw)
        last['items'][0]['content'].append({'type': 'localImage', 'path': str(desktop)})
        anchor = copy.deepcopy(first)
        anchor['items'][0]['content'].append({'type': 'localImage', 'path': str(replaced)})
        anchor['items'].append({'type': 'ImageView', 'id': 'old', 'path': str(overlap)})
        active = {'turnId': 'pending', 'status': 'inProgress',
                  'items': [{'type': 'steeringUserMessage', 'id': 'steering', 'input': [
                      {'type': 'text', 'text': 'Desktop attachment'}, {'type': 'localImage', 'path': str(steering)}]},
                      {'type': 'ImageView', 'id': 'not-shown', 'path': str(hidden)}]}
        revision = [1, 2, 100, 100, 100]
        saved = {'id': thread, 'turns': [anchor, last, active], '_historyRevision': revision,
                 'turnsPagination': {'hasLoadedOldest': True}}
        activity = {turn['turnId']: {'started': True, 'status': turn['status']} for turn in (first, last)}
        with session.condition:
            session.state = {'id': thread, 'turns': [first], 'threadRuntimeStatus': {'type': 'idle'},
                             'turnsPagination': {'hasLoadedOldest': True}}
            session.connected, session.owner = True, 'fixture-owner'
            session.changed()

        def read(mode, **options):
            return self.bridge.timeline_read(thread, 'sync', sync_mode=mode, **options)

        with (patch.object(self.bridge, 'session', return_value=session),
              patch.object(self.bridge.store, 'history', return_value=saved),
              patch.object(self.bridge.store, 'history_status', return_value={'revision': revision}),
              patch.object(self.bridge.store, 'history_revision', return_value=revision) as current,
              patch.object(self.bridge.store, 'live_rollout_activity', return_value=activity),
              patch.object(self.bridge, '_check_desktop_snapshot')):
            recent = read('recent')
            user_images = {}
            for row in recent['index']:
                if row.get('role') == 'user' and row['turnId'] in (last['turnId'], active['turnId']):
                    detail = read('body', key=row['key'], version=row['version'])
                    user_images[row['turnId']] = detail['attachments'][0]['desktopId']
            self.assertEqual(set(user_images), {last['turnId'], active['turnId']})
            for image_id in user_images.values():
                self.assertEqual(self.bridge.desktop_image_preview(thread, image_id)[0]['previewBytes'], raw)
            key = next(row['processCursor'] for row in recent['index']
                       if row.get('processCursor') and row['turnId'] == last['turnId'])
            rows = read('process', key=key)['rows']
            self.assertEqual({row['kind'] for row in rows}, {'ImageView', 'imageGeneration'})
            for row in rows:
                detail = read('body', key=row['key'], version=row['version'])
                image_id = detail['attachments'][0]['desktopId']
                self.assertEqual(self.bridge.desktop_image_preview(thread, image_id)[0]['previewBytes'], raw)
            for path in (hidden, overlap, markdown, replaced):
                with self.assertRaises(KeyError):
                    self.bridge.desktop_image_preview(thread, hashlib.sha256(str(path.resolve()).encode()).hexdigest())
            current.return_value = [1, 3, 100, 100, 100]
            with self.assertRaises(KeyError):
                self.bridge.desktop_image_preview(thread, user_images[last['turnId']])
            current.return_value = revision
            session.owner = 'other-owner'
            for detached in (image_id, *user_images.values()):
                with self.assertRaises(KeyError):
                    self.bridge.desktop_image_preview(thread, detached)

    def test_generated_preview_checks_saved_prefix_and_rollout_revision(self):
        import base64
        import hashlib
        from bridge.app.service import LiveSession
        from test_tool_images import PNG

        thread = test_bridge.THREAD
        session, other = LiveSession(thread), LiveSession(str(uuid.uuid4()))
        raw = base64.b64decode(PNG)
        image = self.root / 'generated.png'
        markdown = self.root / 'markdown-only.png'
        overlap = self.root / 'old-tail.png'
        user_image = self.root / 'desktop-user.png'
        for path in (image, markdown, overlap, user_image):
            path.write_bytes(raw)

        def generated(path, identifier):
            return {'id': identifier, 'type': 'imageGeneration', 'status': 'completed', 'savedPath': str(path)}

        older, tail = raw_example()[-2:]
        older['items'][0]['content'].append({'type': 'localImage', 'path': str(user_image)})
        older['items'][1:1] = [generated(image, 'generated'), {
            'id': 'old-markdown', 'type': 'agentMessage', 'text': f'![example]({markdown})'}]
        initial = [1, 2, 100, 100, 100]
        grown = [1, 2, 120, 120, 120]
        replacement = [1, 3, 120, 120, 120]
        revision = initial
        saved_tail = {**tail, 'items': [*tail['items'], generated(overlap, 'old-tail-image')]}
        saved = {'id': thread, 'turns': [older, saved_tail], '_historyRevision': initial,
                 'turnsPagination': {'hasLoadedOldest': True}}
        session.set_history(saved)
        with session.condition:
            session.connected = True
            session.owner = 'fixture-owner'
            session.state = {'id': thread, 'turns': [tail], 'turnsPagination': {'hasLoadedOldest': False}}
            session.changed()

        def read(mode, **options):
            return self.bridge.timeline_read(thread, 'sync', sync_mode=mode, **options)

        with (patch.object(self.bridge, 'session', side_effect=lambda sid, **kw: session if sid == thread else other),
              patch.object(self.bridge.store, 'history_status', side_effect=lambda *a, **kw: {'revision': revision}),
              patch.object(self.bridge.store, 'history_revision', side_effect=lambda sid: revision)):
            recent = read('recent')
            opener = next(row for row in recent['index'] if row.get('role') == 'user' and row['turnId'] == older['turnId'])
            attachment = read('body', key=opener['key'], version=opener['version'])['attachments'][0]
            self.assertEqual(self.bridge.desktop_image_preview(thread, attachment['desktopId'])[0]['previewBytes'], raw)
            group = next(item['processCursor'] for item in recent['index'] if item.get('processCursor'))
            activity = read('process', key=group)
            row = next(item for item in activity['rows'] if item['kind'] == 'imageGeneration')
            detail = read('body', key=row['key'], version=row['version'])
            image_id = detail['attachments'][0]['desktopId']
            self.assertEqual(self.bridge.desktop_image_preview(thread, image_id)[0]['previewBytes'], raw)
            with self.assertRaises(KeyError):
                self.bridge.desktop_image_preview(other.id, image_id)
            for path in (markdown, overlap):
                with self.assertRaises(KeyError):
                    self.bridge.desktop_image_preview(thread, hashlib.sha256(str(path.resolve()).encode()).hexdigest())
            with patch.object(self.bridge.store, 'history_revision', side_effect=[initial, replacement]):
                with self.assertRaises(KeyError):
                    self.bridge.desktop_image_preview(thread, image_id)
            checks = 0

            def disconnect_after_read(_):
                nonlocal checks
                checks += 1
                if checks == 2:
                    with session.condition:
                        session.connected = False
                        session.owner = None
                        session.changed()
                return initial

            with patch.object(self.bridge.store, 'history_revision', side_effect=disconnect_after_read):
                with self.assertRaises(KeyError):
                    self.bridge.desktop_image_preview(thread, image_id)
            with session.condition:
                session.connected = True
                session.owner = 'fixture-owner'
                session.changed()
            revision = grown
            with self.assertRaises(KeyError):
                self.bridge.desktop_image_preview(thread, image_id)
            revision = replacement
            with self.assertRaises(KeyError):
                self.bridge.desktop_image_preview(thread, image_id)

    def test_narrow_rollout_recovers_only_images_matching_the_visible_tool_call(self):
        import base64
        from bridge.app.service import LiveSession
        from bridge.features.sessions.tool_images import ToolImageCache
        from test_tool_images import PNG

        thread = test_bridge.THREAD
        full = base64.b64encode(base64.b64decode(PNG) + bytes(range(256))).decode()
        clipped = f'{full[:40]}…{len(full) - 80} chars truncated…{full[-40:]}'
        native = raw_example()[-2:]
        native[-1]['items'][1:1] = [{'id': f'command-{i}', 'type': 'commandExecution', 'command': 'true'} for i in range(50)]

        def image_call(identifier, encoded):
            return {'id': identifier, 'type': 'mcpToolCall', 'server': 'cua_repl', 'tool': 'js',
                    'result': {'_meta': {'codex/toolSurface': {'screenshot': {'url': 'data:image/png;base64,' + encoded}}}}}

        def state(turns, inode, size):
            return {'id': thread, 'turns': turns, '_historyRevision': [1, inode, size, size, size],
                    'turnsPagination': {'hasLoadedOldest': False}}

        stored = copy.deepcopy(native)
        stored[0]['items'].insert(1, image_call('screenshot', full))
        for boundary in ('raw', 'projection', 'complete-projection', 'replaced', 'other-call'):
            with self.subTest(boundary=boundary):
                session = LiveSession(thread, image_cache=ToolImageCache())
                session.timeline_limit = 100
                session.connected = True
                live_turns = copy.deepcopy(native)
                live_turns[0]['items'].insert(1, image_call('changed' if boundary == 'other-call' else 'screenshot', clipped))
                session.state = state(live_turns, 2, 100)
                session.set_history(state(stored, 2, 100))
                session.timeline_limit = 40
                retained = boundary in ('raw', 'projection', 'complete-projection')
                refreshed = state(stored if 'projection' in boundary else stored[-1:], 3 if boundary == 'replaced' else 2, 120)
                refreshed['turnsPagination']['hasLoadedOldest'] = boundary == 'complete-projection'
                session.set_history(refreshed)
                with patch.object(self.bridge, 'session', return_value=session), \
                        patch.object(self.bridge.store, 'history_status', return_value={'revision': session.sync_history_revision}):
                    page = self.bridge.timeline_read(thread, 'sync', sync_mode='recent')
                    group = next(item['processCursor'] for item in page['index'] if item.get('processCursor'))
                    projection = session.sync_timeline
                    result = sync.process(projection, key=group, limit=20)
                    attached = [image for row in result['rows'] for image in row.get('attachments', ())]
                    self.assertEqual(bool(attached), retained)


class HttpSyncAuthorizationTests(unittest.TestCase):
    setUpClass = classmethod(test_bridge.HttpTests.setUpClass.__func__)
    setUp = test_bridge.HttpTests.setUp
    tearDown = test_bridge.HttpTests.tearDown
    request = test_bridge.HttpTests.request
    login = test_bridge.HttpTests.login

    def test_contention_returns_a_temporary_error_without_disclosing_it_before_login(self):
        path = f'/api/sessions/{test_bridge.THREAD}/sync?mode=older&before={"a" * 24}-0'
        target = self.server.bridge.timeline_read = Mock(side_effect=sync.HistoryReadBusy())
        self.assertEqual(self.request('GET', path)[0], 401)
        target.assert_not_called()
        status, _, result = self.request('GET', path, headers=self.login())
        self.assertEqual((status, result['code']), (503, 'sync_history_busy'))
        self.assertNotIn('reset', result)

    def test_resuming_legacy_changes_skips_only_the_wait(self):
        path = f'/api/sessions/{test_bridge.THREAD}/changes?after=7&epoch=same&paged=1'
        condition = threading.Condition()
        released = threading.Event()

        class Session(SimpleNamespace):
            # HTTP 본문을 받은 뒤에도 서버에서 조회자 정리가 진행 중일 수 있다.
            def __setattr__(self, name, value):
                super().__setattr__(name, value)
                if name == 'touched':
                    released.set()

        session = Session(condition=condition, viewers=0, sequence=7, timeline=SimpleNamespace(epoch='same'))
        self.server.bridge.session = Mock(return_value=session)
        read = self.server.bridge.timeline_read = Mock(return_value={'sequence': 7, 'rows': []})
        with patch.object(condition, 'wait_for') as wait:
            self.assertEqual(self.request('GET', path + '&immediate=1')[0], 401)
            read.assert_not_called()
            headers = self.login()
            self.assertEqual(self.request('GET', path + '&immediate=1', headers=headers)[0], 200)
            self.assertTrue(released.wait(2))
            released.clear()
            wait.assert_not_called()
            read.assert_called_once_with(test_bridge.THREAD, 'changes', after=7, epoch='same',
                                         start='', paged=True, through=None)
            self.assertEqual(self.request('GET', path, headers=headers)[0], 200)
            self.assertTrue(released.wait(2))
            wait.assert_called_once()
            self.assertEqual(session.viewers, 0)

    def test_sync_requires_login_before_disclosing_a_version(self):
        path = f'/api/sessions/{test_bridge.THREAD}/sync?mode=watch&ifVersion={"0" * 24}'
        target = self.server.bridge.timeline_read = Mock(return_value={'version': 'secret'})
        self.assertEqual(self.request('GET', path)[0], 401)
        target.assert_not_called()
        response = self.request('GET', path, headers=self.login())
        self.assertEqual(response[0], 200)
        self.assertEqual(response[2], {'version': 'secret', 'waitSupported': True})
        target.assert_called_once_with(test_bridge.THREAD, 'sync', sync_mode='watch', ifVersion='0' * 24)

    def test_watch_wakes_on_source_change_and_does_not_reuse_revoked_auth(self):
        seen = threading.Event()
        condition = threading.Condition()
        marker = [0]

        def wait(previous, delay):
            with condition:
                condition.wait_for(lambda: marker[0] != previous, delay)

        def version(*args, **kwargs):
            seen.set()
            return {'version': str(marker[0]) * 24, 'notModified': marker[0] == 0}

        self.server.bridge.timeline_read = Mock(side_effect=version)
        self.server.bridge.sync_watch_source = Mock(return_value=(lambda: marker[0], wait, 2))
        path = f'/api/sessions/{test_bridge.THREAD}/sync?mode=watch&ifVersion={"0" * 24}&waitMs=4000'
        for revoked in (False, True):
            with self.subTest(revoked=revoked):
                marker[0] = 0
                seen.clear()
                headers = self.login()
                response = []
                poller = threading.Thread(target=lambda: response.append(self.request('GET', path, headers=headers)))
                poller.start()
                self.assertTrue(seen.wait(2))
                if revoked:
                    self.server.auth.logout(headers['Cookie'].split('=', 1)[1])
                start = time.monotonic()
                with condition:
                    marker[0] = 1
                    condition.notify_all()
                poller.join(2)
                self.assertFalse(poller.is_alive())
                self.assertLess(time.monotonic() - start, 1)
                self.assertEqual(response[0][0], 401 if revoked else 200)
                if revoked:
                    self.assertNotIn('version', response[0][2])
                else:
                    self.assertEqual(response[0][2], {'version': '1' * 24, 'notModified': False, 'waitSupported': True})

    def test_desktop_enabled_guard_precedes_version_only_reads(self):
        path = '/api/desktop-sessions/claude/sync?sessionId=chat&mode=watch'
        manager = self.server.desktop_sessions = Mock()
        manager.require_enabled.side_effect = ValueError('disabled')
        self.assertEqual(self.request('GET', path)[0], 401)
        manager.require_enabled.assert_not_called()
        response = self.request('GET', path, headers=self.login())
        self.assertEqual(response[0], 400)
        manager.require_enabled.assert_called_once_with('claude')
        manager.history_sync.assert_not_called()


class SyncAuthorizationTests(unittest.TestCase):
    def test_relay_only_allows_read_operations_for_supported_routes(self):
        urls = [f'/api/sessions/{test_bridge.THREAD}/sync',
                *(f'/api/desktop-sessions/{provider}/sync?sessionId=chat' for provider in ('claude', 'deepseek', 'zcode', 'antigravity'))]
        for url in urls:
            validate('GET', url)
            with self.assertRaises(PermissionError):
                validate('POST', url)
        with self.assertRaises(PermissionError):
            validate('GET', '/api/desktop-sessions/unknown/sync')

    def test_unchanged_watch_holds_a_bound_without_rebuilding_projection(self):
        marker = [1]
        initial = Mock(return_value={'version': '0' * 24, 'notModified': True})
        start = time.monotonic()
        value = sync.wait_for_watch(initial, 80, (lambda: marker[0], lambda old, seconds: time.sleep(seconds), .01))
        self.assertGreaterEqual(time.monotonic() - start, .075)
        self.assertLess(time.monotonic() - start, 1)
        self.assertEqual(initial.call_count, 1)
        self.assertEqual(value, {'version': '0' * 24, 'notModified': True, 'waitSupported': True})

    def test_watch_wait_parameter_is_bounded_and_watch_only(self):
        self.assertEqual(sync.parse_query({'mode': ['watch'], 'waitMs': ['8000']}),
                         ('watch', {'waitMs': 8000}))
        for query in ({'mode': ['watch'], 'waitMs': ['8001']}, {'mode': ['recent'], 'waitMs': ['1']},
                      {'mode': ['watch'], 'waitMs': ['-1']}):
            with self.subTest(query=query), self.assertRaises(ValueError):
                sync.parse_query(query)

    def test_parse_page_limits_and_reject_excessive_conditional_indexes(self):
        key, version = '0' * 24 + '-0', '1' * 24
        self.assertEqual(sync.parse_query({'known': [key + ':' + version], 'omitTurn': ['turna']}),
                         ('recent', {'known': {key: version}, 'omitTurn': frozenset({'turna'})}))
        for query in ({'limit': ['101']}, {'known': [key + ':' + version] * 101}, {'mode': ['process']},
                      {'omitTurn': ['turn'] * 101}, {'mode': ['recent', 'watch']}):
            with self.subTest(query=query), self.assertRaises(ValueError):
                sync.parse_query(query)


if __name__ == '__main__':
    unittest.main()
