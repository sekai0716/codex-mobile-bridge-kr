"""Desktop host compatibility without starting a second native executor."""
import json
import copy
import socket
import tempfile
import threading
import unittest
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from unittest.mock import Mock

from bridge.clients.codex import desktop_runtime as runtime
from bridge.clients.codex.desktop_stdio import DesktopStdio
from bridge.clients.codex.app_server import (AppServerRequestNotSent, AppServerUnavailable, AppServerUnknownResult,
                                            AppServerUnsupported)
from bridge.clients.codex.desktop_host import HostedSessions, CONTROL_METHODS, _Follower, MetadataClient
from bridge.clients.codex.ipc import DesktopIPC, IPCError, validate_stream_state
from bridge.features.sessions.model import permission_mode, pending_requests


class HostedOwnerTests(unittest.TestCase):
    def test_desktop_readiness_uses_native_endpoint_or_real_desktop_snapshot(self):
        from bridge.app.service import Bridge
        bridge = SimpleNamespace(local=True, observation_enabled=lambda:True, codex_home=Path('/fixture'),
            ipc=SimpleNamespace(lock=threading.RLock(), socket=object(), client_id='client'),
            lock=threading.RLock(), live={})
        with patch.object(runtime, 'hosted_endpoint', return_value=None) as endpoint:
            self.assertFalse(Bridge.desktop_connection_ready(bridge))
            bridge.live['ide'] = SimpleNamespace(origin='ide', runtime='desktop', connected=True)
            self.assertFalse(Bridge.desktop_connection_ready(bridge))
            bridge.live['desktop'] = SimpleNamespace(origin='desktop', runtime='desktop', connected=True)
            self.assertTrue(Bridge.desktop_connection_ready(bridge))
            bridge.ipc.socket = None
            self.assertFalse(Bridge.desktop_connection_ready(bridge))
            endpoint.return_value = {'path':'/verified.sock', 'generation':'g'}
            self.assertFalse(Bridge.desktop_connection_ready(bridge))
            bridge.ipc.socket = object()
            bridge.ipc.hosted = True
            bridge.ipc.path = '/verified.sock'
            bridge.ipc.hosted_generation = 'g'
            self.assertTrue(Bridge.desktop_connection_ready(bridge))
            bridge.ipc.hosted_generation = 'previous'
            self.assertFalse(Bridge.desktop_connection_ready(bridge))
            endpoint.side_effect = ValueError('process generation changed')
            self.assertFalse(Bridge.desktop_connection_ready(bridge))

    def test_primary_app_and_its_bundled_host_have_the_same_verified_owner(self):
        app = {'pid': 1, 'parent': 99, 'image': '/Applications/Codex.app/Contents/MacOS/Codex'}
        host = {'pid': 2, 'parent': 1, 'image': '/Applications/Codex.app/Contents/Frameworks/Runtime.framework/Helpers/Host.app/Contents/MacOS/Host'}
        with patch.object(runtime.sys, 'platform', 'darwin'), \
             patch.object(runtime, 'process_identity', side_effect=lambda pid: dict({1: app, 2: host}[pid])):
            self.assertEqual(runtime.desktop_owner(app, app['image']), (app, None))
            self.assertEqual(runtime.desktop_owner(host, app['image']), (app, host))

    def test_unrelated_host_and_replaced_ancestor_are_rejected(self):
        app = {'pid': 1, 'parent': 99, 'image': '/Applications/Codex.app/Contents/MacOS/Codex'}
        host = {'pid': 2, 'parent': 1, 'image': '/tmp/Host'}
        with patch.object(runtime.sys, 'platform', 'darwin'), \
             patch.object(runtime, 'process_identity', return_value=app):
            with self.assertRaises(ValueError): runtime.desktop_owner(host, app['image'])
        host['image'] = '/Applications/Codex.app/Contents/Frameworks/Host'
        with patch.object(runtime.sys, 'platform', 'darwin'), \
             patch.object(runtime, 'process_identity', return_value={**app, 'image': '/Applications/Other.app/Contents/MacOS/Other'}):
            with self.assertRaises(ValueError): runtime.desktop_owner(host, app['image'])

    def test_native_host_launch_scopes_are_preserved(self):
        args = ['-c', 'features.code_mode_host=true', 'app-server', '--analytics-default-enabled',
                '--plugin-mcp-launch-cwd', 'plugin@source', 'cua_repl', '/project',
                '--mcp-launch-cwd', 'node_repl', '/runtime/node_repl', '/project']
        self.assertEqual(runtime.server_arguments(args, '/private/runtime.sock'),
                         args + ['--listen', 'unix:///private/runtime.sock'])
        self.assertIsNone(runtime.server_arguments(args[:-1], '/private/runtime.sock'))

    def test_windows_utility_host_and_legacy_main_are_distinguished_by_ancestry(self):
        main = {'pid': 1, 'parent': 99, 'image': 'C:/Codex/Codex.exe'}
        host = {'pid': 2, 'parent': 1, 'image': main['image']}
        identities = {1: main, 2: host, 99: {'image': 'C:/Windows/explorer.exe'}}
        with patch.object(runtime.sys, 'platform', 'win32'), \
             patch.object(runtime, 'process_identity', side_effect=lambda pid: identities[pid]):
            self.assertEqual(runtime.desktop_owner(main, main['image']), (main, None))
            self.assertEqual(runtime.desktop_owner(host, main['image']), (main, host))

    def test_invalid_hosted_record_never_falls_back_to_the_legacy_socket(self):
        ipc = DesktopIPC('/legacy.sock', codex_home='/fixture')
        with patch.object(runtime, 'hosted_endpoint', side_effect=ValueError('generation changed')), \
             patch('bridge.clients.codex.ipc.connect_stream') as connect:
            with self.assertRaises(IPCError): ipc.connect()
            connect.assert_not_called()

    def test_windows_follower_owns_a_duplicate_and_closes_it_on_setup_failure(self):
        from bridge.platforms.windows import local_service
        api = Mock(); api.GetCurrentProcess.return_value = 1
        api.DuplicateHandle.return_value = 12; api.DUPLICATE_SAME_ACCESS = 2
        connection = Mock(); connection.fileno.return_value = 11
        with patch.dict('sys.modules', {'_winapi': api}), patch.object(local_service, 'WindowsPipe') as pipe:
            local_service.byte_stream(connection, duplicate=True)
            api.DuplicateHandle.assert_called_once_with(1, 11, 1, 0, False, 2)
            pipe.assert_called_once_with(12)
            connection.close.assert_not_called()
            api.SetNamedPipeHandleState.side_effect = OSError('pipe mode')
            with self.assertRaises(OSError): local_service.byte_stream(connection, duplicate=True)
            api.CloseHandle.assert_called_once_with(12)


class HostedStdioTests(unittest.TestCase):
    def setUp(self):
        self.writes, self.app = [], []
        self.written = threading.Event()
        def write(data):
            self.writes.append(json.loads(data)); self.written.set()
        self.router = DesktopStdio(write, self.app.append, lambda info: None,
                                   control_methods={'thread/loaded/list', 'turn/start'})
        self.addCleanup(self.router.close)
        self.router.from_app({'id': 1, 'method': 'initialize', 'params': {}})
        self.router.from_native({'id': self.writes[-1]['id'], 'result': {'codexHome': '/fixture'}})
        self.written.clear()

    def test_native_control_reply_is_private_and_the_app_keeps_receiving_events(self):
        with ThreadPoolExecutor(max_workers=1) as pool:
            call = pool.submit(self.router.request_packet, 'turn/start', {'threadId': 't'})
            self.assertTrue(self.written.wait(2))
            request = self.writes[-1]
            self.router.from_native({'id': request['id'], 'result': {'turn': {'id': 'turn'}}})
            self.assertEqual(call.result(2)['result']['turn']['id'], 'turn')
        event = {'method': 'turn/started', 'params': {'threadId': 't', 'turn': {'id': 'turn'}}}
        self.router.from_native(event)
        self.assertEqual(self.app[-1], event)
        self.assertEqual(len(self.app), 2)
        with self.assertRaises(AppServerRequestNotSent):
            self.router.request_packet('thread/resume', {'threadId': 't'})

    def test_desktop_and_phone_cannot_answer_the_same_approval_twice(self):
        approval = {'id': 7, 'method': 'item/commandExecution/requestApproval',
                    'params': {'threadId': 't', 'turnId': 'turn'}}
        self.router.from_native(approval)
        self.router.respond(7, {'decision': 'decline'}, thread_id='t')
        count = len(self.writes)
        self.router.from_app({'id': 7, 'result': {'decision': 'accept'}})
        self.assertEqual(len(self.writes), count)
        with self.assertRaises(AppServerRequestNotSent):
            self.router.respond(7, {'decision': 'accept'}, thread_id='t')
        self.router.from_native({**approval, 'id': 8})
        self.router.from_app({'id': 8, 'result': {'decision': 'decline'}})
        with self.assertRaises(AppServerRequestNotSent):
            self.router.respond(8, {'decision': 'accept'}, thread_id='t')

    def test_approval_cannot_cross_thread_boundaries(self):
        self.router.from_native({'id': 7, 'method': 'item/fileChange/requestApproval',
                                 'params': {'threadId': 'other'}})
        count = len(self.writes)
        with self.assertRaises(AppServerRequestNotSent):
            self.router.respond(7, {'decision': 'accept'}, thread_id='t')
        self.assertEqual(len(self.writes), count)

    def test_resolved_approval_cannot_be_replayed_by_either_view(self):
        self.router.from_native({'id': 7, 'method': 'item/fileChange/requestApproval',
                                 'params': {'threadId': 't'}})
        self.router.from_native({'method': 'serverRequest/resolved',
                                 'params': {'threadId': 't', 'requestId': 7}})
        count = len(self.writes)
        self.router.from_app({'id': 7, 'result': {'decision': 'accept'}})
        with self.assertRaises(AppServerRequestNotSent):
            self.router.respond(7, {'decision': 'accept'}, thread_id='t')
        self.assertEqual(len(self.writes), count)


class HostedSessionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.thread = {'id': 't', 'cwd': self.temp.name, 'modelProvider': 'original-provider',
                       'model': 'original-model', 'status': {'type': 'idle'}, 'historyMode': 'paginated',
                       'path': '/fixture/rollout.jsonl', 'ephemeral': False, 'turns': []}
        self.turns = [{'id': 'turn', 'status': 'completed', 'items': []}]
        self.items = [{'turnId': 'turn', 'item': {'type': 'agentMessage', 'id': 'answer', 'text': 'history'}}]
        self.writes, self.app, self.states = [], [], []
        self.drop_start = False
        def write(data):
            message = json.loads(data); self.writes.append(message)
            method = message.get('method')
            if method is None:
                return
            params = message.get('params') or {}
            if method == 'initialize': value = {'codexHome': self.temp.name}
            elif method == 'thread/loaded/list': value = {'data': ['t'], 'nextCursor': None}
            elif method == 'mcpServerStatus/list':
                value = {'data': [{'name': params['serverName'], 'tools': {'js': {'name': 'js'}}}], 'nextCursor': None}
            elif method == 'thread/read': value = {'thread': copy.deepcopy(self.thread)}
            elif method == 'thread/turns/list': value = {'data': copy.deepcopy(list(reversed(self.turns[-params['limit']:]))),
                'nextCursor': 'older' if len(self.turns) > params['limit'] else None}
            elif method == 'thread/items/list':
                rows = [copy.deepcopy(row) for row in self.items if params.get('turnId', row['turnId']) == row['turnId']]
                if params.get('sortDirection') == 'desc': rows.reverse()
                limit = params.get('limit', len(rows))
                value = {'data': rows[:limit], 'nextCursor': 'older-items' if len(rows) > limit else None}
            elif method == 'turn/start':
                if self.drop_start: return
                value = {'turn': {'id': 'new-turn', 'status': 'inProgress'}}
            elif method in ('thread/revert', 'thread/rollback'):
                self.router.from_native({'method': 'thread/status/changed',
                    'params': {'threadId': 't', 'status': {'type': 'notLoaded'}}})
                self.turns = []
                self.items = []
                value = {'thread': copy.deepcopy(self.thread)}
            elif method == 'turn/steer': value = {'turnId': params['expectedTurnId']}
            elif method == 'thread/settings/update': value = {}
            else: raise AssertionError(method)
            self.router.from_native({'id': message['id'], 'result': value})
        self.router = DesktopStdio(write, self.app.append, lambda value: None, control_methods=CONTROL_METHODS)
        self.state_changed = threading.Event()
        self.sessions = HostedSessions(self.temp.name, self.router,
            lambda tid, state: (self.states.append(state), self.state_changed.set()), lambda *args: None)
        self.addCleanup(self.sessions._disconnect)
        self.addCleanup(self.router.close)
        self.router.from_app({'id': 1, 'method': 'initialize', 'params': {}})

    def test_additive_features_fields_items_and_notifications_preserve_baseline_control(self):
        self.thread['newFeature'] = {'enabled': True}
        self.turns[0]['newFeature'] = {'enabled': True}
        self.items.append({'turnId': 'turn', 'item': {'id': 'future', 'type': 'futureWidget', 'newField': [1, 2]}})
        state = self.sessions.attach('t')
        validate_stream_state(101, {**state, 'futureState': {'enabled': True}})
        event = {'method': 'futureFeature/progress', 'params': {'threadId':'t', 'newField': {'x':1}}}
        self.router.from_native(event)
        self.assertEqual(self.app[-1], event)
        result = self.sessions.call('t', 'thread-follower-start-turn', {'message':'baseline after additive update'})
        self.assertIsInstance(result, dict)
        self.assertTrue(any(packet.get('method') == 'turn/start' for packet in self.writes))

    def test_passive_attach_reads_paged_history_without_resuming(self):
        state = self.sessions.attach('t')
        validate_stream_state(99, state)
        self.assertEqual(state['turns'][0]['items'][0]['text'], 'history')
        self.assertEqual(state['modelProvider'], 'original-provider')
        methods = [m.get('method') for m in self.writes]
        self.assertNotIn('thread/resume', methods)
        self.assertNotIn('thread/start', methods)
        self.assertNotIn('turn/start', methods)
        with self.assertRaises(AppServerRequestNotSent): self.sessions.attach('saved-only')

    def test_question_from_closed_turn_never_reopens_when_its_answer_leaves_the_page(self):
        self.items.append({'turnId': 'turn', 'item': {'type': 'agentMessage', 'id': 'old',
            'questions': [{'title': 'Already answered?'}]}})
        self.sessions.attach('t')
        self.turns.append({'id': 'next', 'status': 'completed'})
        self.items.extend({'turnId': 'next', 'item': {'type': 'reasoning', 'id': str(i)}} for i in range(270))
        self.items[-270]['item'] = {'type': 'userMessage', 'id': 'reply', 'content': [
            {'type': 'text', 'text': '<send_user_message_question_reply>' + json.dumps([
                {'questionItemId': '["request_user_input_async","old",0]', 'answer': 'Yes'}])
                + '</send_user_message_question_reply>'}]}
        state = self.sessions.refresh('t')
        self.assertEqual(len(state['turns'][-1]['items']), 100)
        self.assertEqual(pending_requests(state), [])
        state['requests'] = [{'id': 'native', 'method': 'item/commandExecution/requestApproval', 'params': {}}]
        self.assertEqual([r['id'] for r in pending_requests(state)], ['native'])

    def test_live_question_closes_on_completion_and_never_returns_on_reconnect(self):
        self.thread['status'] = {'type': 'active'}
        self.turns[0]['status'] = 'inProgress'
        item = {'type': 'agentMessage', 'id': 'live', 'questions': [{'title': 'Proceed?'}]}
        self.sessions.attach('t')
        self.router.from_native({'method': 'item/started', 'params': {
            'threadId': 't', 'turnId': 'turn', 'item': item}})
        self.items.append({'turnId': 'turn', 'item': item})
        self.assertEqual([r['id'] for r in pending_requests(self.sessions.refresh('t'))], ['async:turn:live'])
        self.router.from_native({'method': 'turn/completed', 'params': {
            'threadId': 't', 'turn': {'id': 'turn', 'status': 'completed', 'items': [item]}}})
        self.assertEqual(pending_requests(self.sessions.states['t']), [])
        self.sessions._invalidate('t')
        self.assertEqual(pending_requests(self.sessions.attach('t')), [])

    def test_active_question_survives_trimming_but_acknowledged_steer_closes_it(self):
        self.thread['status'] = {'type': 'active'}
        self.turns[0]['status'] = 'inProgress'
        self.sessions.attach('t')
        def emit(item):
            self.router.from_native({'method': 'item/started', 'params': {
                'threadId': 't', 'turnId': 'turn', 'item': item}})
        emit({'type': 'agentMessage', 'id': 'live', 'questions': [{'title': 'Continue?'}]})
        for index in range(105):
            emit({'type': 'reasoning', 'id': 'activity-' + str(index)})
        request, = pending_requests(self.sessions.states['t'])
        answer = {'type': 'steeringUserMessage', 'id': 'steer', 'status': 'rejected',
                  'input': [{'type': 'text', 'text': '<send_user_message_question_reply>' + json.dumps([
                      {'questionItemId': request['params']['questions'][0]['id'], 'answer': 'Yes'}])
                      + '</send_user_message_question_reply>'}]}
        emit(answer)
        self.assertEqual(pending_requests(self.sessions.states['t']), [request])
        emit({**answer, 'status': 'pending', 'steerAcknowledged': True})
        self.assertEqual(pending_requests(self.sessions.states['t']), [])

    def test_live_questions_follow_native_partial_answers_and_removal_without_history_replay(self):
        self.thread['status'] = {'type': 'active'}
        self.turns[0]['status'] = 'inProgress'
        self.sessions.attach('t')
        item = {'type': 'agentMessage', 'id': 'two', 'questions': [{'title': 'First'}, {'title': 'Second'}]}
        self.router.from_native({'method': 'item/started', 'params': {
            'threadId': 't', 'turnId': 'turn', 'item': item}})
        first, second = pending_requests(self.sessions.states['t'])[0]['params']['questions']
        self.items.append({'turnId': 'turn', 'item': item})
        self.items.append({'turnId': 'turn', 'item': {'type': 'userMessage', 'id': 'receipt', 'content':
            '<send_user_message_question_reply>' + json.dumps({
                'questionItemId': first['id'], 'question': 'First', 'answer': 'Yes'})
            + '</send_user_message_question_reply>'}})
        remaining, = pending_requests(self.sessions.refresh('t'))
        self.assertEqual(remaining['params']['questions'], [second])
        self.items = self.items[:1]
        self.assertEqual(pending_requests(self.sessions.refresh('t')), [])
        self.items.append({'turnId': 'turn', 'item': item})
        self.assertEqual(pending_requests(self.sessions.refresh('t')), [])

    def test_new_paginated_turn_keeps_visible_history_before_any_output(self):
        from bridge.app.service import LiveSession
        before = self.sessions.attach('t')
        display = LiveSession('t')
        with display.condition:
            display.set_history(before)
            display.connected = True
            display.state = before
        self.assertEqual(display.view()['turns'][0]['messages'][0]['text'], 'history')
        self.turns.append({'id': 'new-turn', 'status': 'inProgress', 'items': []})
        self.items.append({'turnId': 'new-turn', 'item': {
            'type': 'userMessage', 'id': 'input', 'content': [{'type': 'inputText', 'text': 'new input'}]}})
        self.thread['status'] = {'type': 'active'}
        display.state = self.sessions.refresh('t')
        visible = display.view()
        self.assertEqual([turn['id'] for turn in visible['turns']], ['turn', 'new-turn'])
        self.assertEqual(visible['turns'][0]['messages'][0]['text'], 'history')
        self.assertEqual(visible['turns'][1]['messages'][0]['text'], 'new input')

    def test_paginated_tail_uses_only_observed_native_confirmed_items(self):
        self.sessions.attach('t')
        for i in range(45):
            tid = 'next-' + str(i)
            self.turns.append({'id': tid, 'status': 'completed', 'items': []})
            self.items.append({'turnId': tid, 'item': {'id': tid, 'type': 'agentMessage', 'text': tid}})
            state = self.sessions.refresh('t')
            self.assertEqual([t['turnId'] for t in state['turns']], [t['id'] for t in self.turns[-40:]])
        queries = [m['params'] for m in self.writes if m.get('method') == 'thread/items/list']
        self.assertEqual([p['turnId'] for p in queries], ['turn'] + ['next-' + str(i) for i in range(45)])
        self.assertFalse(state['turnsPagination']['hasLoadedOldest'])

    def test_rollback_and_complete_snapshots_discard_removed_cached_turns(self):
        self.sessions.attach('t')
        self.turns.append({'id': 'new-turn', 'status': 'completed', 'items': []})
        self.sessions.refresh('t')
        # Native headers no longer confirm the old turn, even if the tail id stays.
        self.turns = self.turns[-1:]
        state = self.sessions.refresh('t')
        self.assertEqual([t['turnId'] for t in state['turns']], ['new-turn'])
        self.assertTrue(state['turnsPagination']['hasLoadedOldest'])
        self.thread.update(historyMode='full', turns=[])
        self.assertEqual(self.sessions.refresh('t')['turns'], [])

    def test_reconnect_does_not_reuse_previous_connection_history(self):
        self.sessions.attach('t')
        self.sessions._invalidate('t')
        self.turns.append({'id': 'new-turn', 'status': 'completed', 'items': []})
        state = self.sessions.attach('t')
        self.assertEqual([t['turnId'] for t in state['turns']], ['new-turn'])
        self.assertFalse(state['turnsPagination']['hasLoadedOldest'])

    def test_cached_tail_respects_byte_limit_without_loading_old_items(self):
        self.items[0]['item']['text'] = 'a' * 4096
        self.sessions.attach('t')
        self.turns.append({'id': 'new-turn', 'status': 'inProgress', 'items': []})
        with patch('bridge.clients.codex.desktop_host.MAX_LINE', 2048):
            state = self.sessions.refresh('t')
        self.assertEqual([t['turnId'] for t in state['turns']], ['new-turn'])
        self.assertFalse(state['turnsPagination']['hasLoadedOldest'])
        queries = [m['params']['turnId'] for m in self.writes if m.get('method') == 'thread/items/list']
        self.assertEqual(queries, ['turn', 'new-turn'])

    def test_cached_tail_status_comes_from_current_native_headers(self):
        self.turns[0]['status'] = 'inProgress'
        self.sessions.attach('t')
        self.turns[0].update(status='completed', completedAt=123)
        self.turns.append({'id': 'new-turn', 'status': 'inProgress', 'items': []})
        state = self.sessions.refresh('t')
        self.assertEqual(state['turns'][0]['status'], 'completed')
        self.assertEqual(state['turns'][0]['turnCompletedAtMs'], 123000)

    def test_same_status_delta_during_read_is_not_overwritten(self):
        self.turns[0]['status'] = 'inProgress'
        self.sessions.attach('t')
        original = self.sessions.client.request
        def request(method, params=None, *args, **kwargs):
            result = original(method, params, *args, **kwargs)
            if method == 'thread/read' and (params or {}).get('includeTurns'):
                self.router.from_native({'method': 'item/agentMessage/delta', 'params': {
                    'threadId': 't', 'turnId': 'turn', 'itemId': 'answer', 'delta': ' fresh'}})
            return result
        with patch.object(self.sessions.client, 'request', side_effect=request):
            state = self.sessions.refresh('t')
        self.assertEqual(state['turns'][0]['items'][0]['text'], 'history fresh')

    def test_newer_turn_event_wins_over_paginated_read(self):
        self.sessions.attach('t')
        original = self.sessions.client.request
        def request(method, params=None, *args, **kwargs):
            result = original(method, params, *args, **kwargs)
            if method == 'thread/read' and (params or {}).get('includeTurns'):
                self.router.from_native({'method': 'turn/started', 'params': {'threadId': 't',
                    'turn': {'id': 'event-turn', 'status': 'inProgress', 'items': []}}})
            return result
        with patch.object(self.sessions.client, 'request', side_effect=request):
            state = self.sessions.refresh('t')
        self.assertEqual([t['turnId'] for t in state['turns']], ['turn', 'event-turn'])
        self.assertEqual(state['threadRuntimeStatus']['type'], 'active')

    def test_attach_with_an_oversized_older_turn_only_reads_current_turn(self):
        self.turns.insert(0, {'id': 'old', 'status': 'completed', 'items': []})
        self.items.insert(0, {'turnId': 'old', 'item': {'type': 'agentMessage', 'text': 'x' * 8192}})
        with patch('bridge.clients.codex.desktop_host.MAX_LINE', 4096):
            state = self.sessions.attach('t')
        self.assertEqual(state['turnsPagination'], {'hasLoadedOldest': False})
        self.assertEqual([turn['turnId'] for turn in state['turns']], ['turn'])
        queries = [m['params'] for m in self.writes if m.get('method') == 'thread/items/list']
        self.assertEqual([p.get('turnId') for p in queries], ['turn'])

    def test_paginated_empty_thread_is_readable_before_materialization(self):
        self.thread['path'] = None
        state = self.sessions.attach('t')
        self.assertEqual(state['turns'], [])
        self.assertFalse(any(m.get('method') == 'thread/turns/list' for m in self.writes))

    def test_long_current_turn_connects_without_fetching_every_item_page(self):
        self.items = [{'turnId': 'turn', 'item': {'type': 'agentMessage', 'id': str(i), 'text': 'x'}} for i in range(2000)]
        state = self.sessions.attach('t')
        self.assertEqual(len(state['turns'][0]['items']), 100)
        self.assertEqual(state['turns'][0]['items'][-1]['id'], '1999')
        self.assertFalse(state['turnsPagination']['hasLoadedOldest'])
        self.assertEqual(len([m for m in self.writes if m.get('method') == 'thread/items/list']), 1)

    def test_slow_projection_does_not_block_native_app_or_reply(self):
        self.sessions.attach('t')
        entered, release, delivered = threading.Event(), threading.Event(), threading.Event()
        original = self.sessions.publish_state
        def slow(thread_id, state):
            entered.set()
            release.wait(2)
            return original(thread_id, state)
        event = {'method': 'item/agentMessage/delta', 'params': {'threadId': 't', 'turnId': 'turn', 'itemId': 'answer', 'delta': '!'}}
        self.addCleanup(release.set)
        with patch.object(self.sessions, 'publish_state', side_effect=slow):
            worker = threading.Thread(target=lambda: (self.router.from_native(event), delivered.set()), daemon=True)
            worker.start()
            try:
                self.assertTrue(entered.wait(1))
                self.assertTrue(delivered.wait(.2), 'Desktop output waited for history projection')
                self.assertIn(event, self.app)
            finally:
                release.set()
                worker.join(2)

    def test_last_follower_release_discards_observation_without_closing_runtime(self):
        follower = _Follower(Mock(), 'owner', 'token', 'generation', self.sessions)
        follower.authenticated = True
        request = {'method': 'thread-stream-following-changed', 'sourceClientId': follower.client_id,
                   'params': {'hostId': 'local', 'conversationId': 't', 'following': True}}
        follower.handle(request)
        follower.handle({**request, 'params': {**request['params'], 'following': False}})
        self.assertNotIn('t', self.sessions.joined)
        self.assertNotIn('t', self.sessions.states)
        self.assertTrue(self.router.ready)

    def test_unknown_control_state_refuses_attachment_and_mutations(self):
        self.sessions.attach('t')
        self.thread['status'] = {'type': 'future-state'}
        with self.assertRaises(AppServerUnavailable): self.sessions.attach('t')
        with self.assertRaises(AppServerUnavailable):
            self.sessions.call('t', 'thread-follower-start-turn', {'turnStart': {'request': {'input': []}}})
        self.assertFalse(any(m.get('method') == 'turn/start' for m in self.writes))

    def test_unknown_turn_shape_also_refuses_mutations_before_native_dispatch(self):
        self.sessions.attach('t')
        self.sessions.states['t']['turns'][0]['status'] = 'future-status'
        with self.assertRaises(AppServerRequestNotSent):
            self.sessions.call('t', 'thread-follower-start-turn', {'turnStart': {'request': {'input': []}}})
        self.assertFalse(any(m.get('method') == 'turn/start' for m in self.writes))

    def test_unknown_send_result_is_not_replayed(self):
        self.sessions.attach('t'); self.drop_start = True
        with self.assertRaises(AppServerUnknownResult):
            self.sessions.call('t', 'thread-follower-start-turn',
                {'turnStart': {'request': {'input': [{'type': 'text', 'text': 'hello'}],
                                           'clientUserMessageId': 'submission'}}}, timeout=.01)
        sent = [m for m in self.writes if m.get('method') == 'turn/start']
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]['params']['threadId'], 't')
        self.assertNotIn('modelProvider', sent[0]['params'])
        self.assertNotIn('cwd', sent[0]['params'])

    def test_desktop_permission_presets_are_confirmed_by_the_native_event(self):
        state = self.sessions.attach('t')
        for mode, profile, approval, reviewer, sandbox in (
                ('ask', ':workspace', 'on-request', 'user', 'workspaceWrite'),
                ('auto-review', ':workspace', 'on-request', 'auto_review', 'workspaceWrite'),
                ('full-access', ':danger-full-access', 'never', 'user', 'dangerFullAccess')):
            with self.subTest(mode=mode):
                settings = {'permissions': profile, 'approvalPolicy': approval, 'approvalsReviewer': reviewer}
                descriptor = {'id': profile, 'extends': None}
                desktop_settings = {**settings, 'activePermissionProfile': descriptor}
                start = len(self.writes)
                result = self.sessions.call('t', 'thread-follower-update-thread-settings',
                                            {'threadSettings': desktop_settings})
                sent = [m['params'] for m in self.writes[start:] if m.get('method') == 'thread/settings/update']
                self.assertEqual(sent, [{'threadId': 't', **settings}])
                self.assertEqual(desktop_settings['activePermissionProfile'], descriptor)
                self.assertEqual(result, {'applied': True})
                self.assertEqual(permission_mode(self.sessions.states['t']), permission_mode(state))
                self.router.from_native({'method': 'thread/settings/updated', 'params': {'threadId': 't',
                    'threadSettings': {'activePermissionProfile': descriptor, 'sandboxPolicy': {'type': sandbox},
                                       'approvalPolicy': approval, 'approvalsReviewer': reviewer}}})
                state = self.sessions.refresh('t')
                self.assertEqual(permission_mode(state), mode)

    def test_desktop_permission_profile_must_match_the_requested_native_preset(self):
        self.sessions.attach('t')
        settings = {'permissions': ':workspace', 'approvalPolicy': 'on-request', 'approvalsReviewer': 'user'}
        for descriptor in (None, ':workspace', {}, {'id': ':danger-full-access'},
                           {'id': ':workspace', 'extends': ':custom'}, {'id': ':workspace', 'extra': True}):
            with self.subTest(descriptor=descriptor), self.assertRaises(AppServerRequestNotSent):
                self.sessions.call('t', 'thread-follower-update-thread-settings',
                                   {'threadSettings': {**settings, 'activePermissionProfile': descriptor}})
        with self.assertRaises(AppServerRequestNotSent):
            self.sessions.call('t', 'thread-follower-update-thread-settings', {'threadSettings': {
                'model': 'original-model', 'activePermissionProfile': {'id': ':workspace'}}})
        for extra in ({'cwd': '/other'}, {'approvalPolicy': 'never'}):
            with self.subTest(extra=extra), self.assertRaises(AppServerUnsupported):
                self.sessions.call('t', 'thread-follower-update-thread-settings', {'threadSettings': {
                    **settings, 'activePermissionProfile': {'id': ':workspace'}, **extra}})
        self.assertFalse(any(m.get('method') == 'thread/settings/update' for m in self.writes))

    def test_native_edit_preserves_attachments_and_reverts_only_the_confirmed_turn(self):
        self.items.insert(0, {'turnId': 'turn', 'item': {'type': 'userMessage', 'id': 'user',
            'content': [{'type': 'text', 'text': 'original'}, {'type': 'localImage', 'path': '/fixture/image.png'}]}})
        self.sessions.attach('t')
        self.sessions.call('t', 'thread-follower-edit-last-user-turn', {'turnId': 'turn', 'message': 'edited'})
        writes = [m for m in self.writes if m.get('method') in ('thread/revert', 'turn/start')]
        self.assertEqual([m['method'] for m in writes], ['thread/revert', 'turn/start'])
        self.assertEqual(writes[0]['params'], {'threadId': 't', 'beforeTurnId': 'turn'})
        self.assertEqual(writes[1]['params']['input'], [{'type': 'text', 'text': 'edited', 'text_elements': []},
                                                     {'type': 'localImage', 'path': '/fixture/image.png'}])
        self.assertNotIn('modelProvider', writes[1]['params'])

    def test_edit_unknown_send_cannot_report_the_whole_operation_unsent(self):
        self.items = [{'turnId': 'turn', 'item': {'type': 'userMessage', 'content': [{'type': 'text', 'text': 'old'}]}}]
        self.sessions.attach('t')
        self.drop_start = True
        with self.assertRaises(AppServerUnknownResult):
            self.sessions.call('t', 'thread-follower-edit-last-user-turn', {'turnId': 'turn', 'message': 'new'}, timeout=.01)
        self.assertEqual(len([m for m in self.writes if m.get('method') == 'thread/revert']), 1)

    def test_edit_retains_the_native_file_reference_wrapper(self):
        from bridge.features.sessions.model import attachment_prompt
        original = attachment_prompt('old', [{'name': 'spec', 'path': '/fixture/spec.txt'}])
        self.items = [{'turnId': 'turn', 'item': {'type': 'userMessage', 'content': [{'type': 'text', 'text': original}]}}]
        self.sessions.attach('t')
        self.sessions.call('t', 'thread-follower-edit-last-user-turn', {'turnId': 'turn', 'message': 'new'})
        sent = next(m for m in self.writes if m.get('method') == 'turn/start')['params']['input'][0]['text']
        self.assertEqual(sent, attachment_prompt('new', [{'name': 'spec', 'path': '/fixture/spec.txt'}]))

    def test_edit_rejects_a_changed_turn_before_any_write(self):
        self.sessions.attach('t')
        with self.assertRaises(AppServerRequestNotSent):
            self.sessions.call('t', 'thread-follower-edit-last-user-turn', {'turnId': 'stale', 'message': 'new'})
        self.assertFalse(any(m.get('method') in ('thread/revert', 'turn/start') for m in self.writes))

    def test_running_followup_preserves_images_and_file_context(self):
        file_path = str(Path('/fixture/spec.txt').resolve())
        self.turns[0]['status'] = 'inProgress'
        self.sessions.attach('t')
        self.sessions.call('t', 'thread-follower-steer-turn', {
            'input': [{'type': 'text', 'text': 'follow up'}, {'type': 'localImage', 'path': '/fixture/image.png'}],
            'attachments': [{'path': '/fixture/image.png'}],
            'restoreMessage': {'context': {'fileAttachments': [{'path': file_path}]}}})
        call = next(m for m in self.writes if m.get('method') == 'turn/steer')
        self.assertEqual(call['params']['expectedTurnId'], 'turn')
        self.assertIn(file_path, call['params']['input'][0]['text'])
        self.assertEqual(call['params']['input'][1], {'type': 'localImage', 'path': '/fixture/image.png'})

    def test_one_follower_leaving_keeps_the_other_subscription_and_state(self):
        self.sessions.retain('t', 'one')
        self.sessions.retain('t', 'two')
        self.sessions.release('t', 'one')
        self.assertIn('t', self.sessions.joined)
        self.sessions.release('t', 'two')
        self.assertNotIn('t', self.sessions.states)

    def test_following_a_cold_chat_does_not_disconnect_other_chats(self):
        follower = _Follower(Mock(), 'owner', 'token', 'generation', self.sessions)
        follower.authenticated = True
        self.sessions.on_disconnect = lambda tid=None: follower.close() if tid in follower.following else None
        request = {'method': 'thread-stream-following-changed', 'sourceClientId': follower.client_id,
                   'params': {'hostId': 'local', 'conversationId': 't', 'following': True}}
        follower.handle(request)
        with self.assertRaises(AppServerRequestNotSent):
            follower.handle({**request, 'params': {**request['params'], 'conversationId': 'cold'}})
        self.assertFalse(follower.closed)
        self.assertIn('t', self.sessions.joined)
        self.assertEqual(follower.following, {'t'})

    def test_streamed_new_turn_keeps_previously_observed_history(self):
        self.sessions.attach('t')
        for tid in ('second', 'third'):
            self.turns.append({'id': tid, 'status': 'completed', 'items': []})
            self.items.append({'turnId': tid, 'item': {'id': tid, 'type': 'agentMessage', 'text': tid}})
            self.sessions.refresh('t')
        self.sessions.native_event({'method': 'turn/started', 'params': {'threadId': 't',
            'turn': {'id': 'fourth', 'status': 'inProgress', 'items': []}}})
        self.sessions.native_event({'method': 'item/agentMessage/delta', 'params': {'threadId': 't',
            'turnId': 'fourth', 'itemId': 'output', 'delta': 'new output'}})
        state = self.sessions.states['t']
        self.assertEqual([turn['turnId'] for turn in state['turns']], ['turn', 'second', 'third', 'fourth'])
        self.assertEqual(state['turns'][0]['items'][0]['text'], 'history')
        self.assertEqual(state['turns'][-1]['items'][0]['text'], 'new output')

    def test_cached_truncated_items_cannot_claim_complete_history(self):
        self.items = [{'turnId': 'turn', 'item': {'type': 'agentMessage', 'id': str(i), 'text': 'x'}}
                      for i in range(101)]
        self.sessions.attach('t')
        self.turns.append({'id': 'next', 'status': 'inProgress', 'items': []})
        state = self.sessions.refresh('t')
        self.assertEqual([turn['turnId'] for turn in state['turns']], ['turn', 'next'])
        self.assertFalse(state['turns'][0]['_itemsComplete'])
        self.assertFalse(state['turnsPagination']['hasLoadedOldest'])

    def test_streamed_turns_and_revision_evidence_remain_bounded(self):
        self.sessions.attach('t')
        for i in range(45):
            self.sessions.native_event({'method': 'turn/started', 'params': {'threadId': 't',
                'turn': {'id': 'stream-' + str(i), 'status': 'inProgress', 'items': []}}})
        turns = self.sessions.states['t']['turns']
        self.assertEqual([turn['turnId'] for turn in turns], ['stream-' + str(i) for i in range(5, 45)])
        self.assertLessEqual(len(self.sessions.turn_revisions['t']), 40)
        self.assertFalse(self.sessions.states['t']['turnsPagination']['hasLoadedOldest'])

    def test_streaming_state_is_bounded_and_deltas_remain_ordered(self):
        self.sessions.attach('t')
        for i in range(250):
            self.sessions.native_event({'method': 'item/started', 'params': {'threadId': 't', 'turnId': 'turn',
                'item': {'type': 'agentMessage', 'id': str(i), 'text': ''}}})
            self.sessions.native_event({'method': 'item/agentMessage/delta', 'params': {'threadId': 't', 'turnId': 'turn',
                'itemId': str(i), 'delta': str(i)}})
        state = self.sessions.states['t']
        self.assertEqual(len(state['turns'][0]['items']), 100)
        self.assertEqual(state['turns'][0]['items'][-1]['text'], '249')
        self.assertFalse(state['turns'][0]['_itemsComplete'])
        self.assertFalse(state['turnsPagination']['hasLoadedOldest'])

    def test_native_events_and_approvals_reach_both_views(self):
        self.sessions.attach('t')
        self.state_changed.clear()
        event = {'method': 'turn/started', 'params': {'threadId': 't',
                 'turn': {'id': 'active', 'status': 'inProgress', 'items': []}}}
        self.router.from_native(event)
        self.router.from_native({'method': 'item/agentMessage/delta',
            'params': {'threadId': 't', 'turnId': 'active', 'itemId': 'output', 'delta': 'live text'}})
        self.assertTrue(self.state_changed.wait(2))
        self.state_changed.clear()
        self.assertEqual(self.states[-1]['turns'][-1]['items'][0]['text'], 'live text')
        self.assertIn(event, self.app)
        approval = {'id': 41, 'method': 'item/commandExecution/requestApproval',
                    'params': {'threadId': 't', 'turnId': 'active'}}
        self.router.from_native(approval)
        self.assertTrue(self.state_changed.wait(2))
        self.state_changed.clear()
        self.assertEqual(self.states[-1]['requests'], [approval])
        self.sessions.call('t', 'thread-follower-command-approval-decision', {'requestId': 41, 'decision': 'decline'})
        self.assertEqual([m for m in self.writes if m.get('id') == 41],
                         [{'id': 41, 'result': {'decision': 'decline'}}])

    def test_production_ipc_handshake_follow_and_owner_use_the_same_runtime(self):
        from bridge.app.service import Bridge

        left, right = socket.socketpair()
        self.addCleanup(left.close); self.addCleanup(right.close)
        token, generation, owner = 'a' * 64, 'fixture-generation', 'desktop-runtime:fixture-generation'
        follower = _Follower(right, owner, token, generation, self.sessions)
        self.addCleanup(follower.close)
        self.sessions.on_state = follower.snapshot
        threading.Thread(target=follower.read, daemon=True).start()
        delivered = threading.Event(); snapshots = []
        def event(value):
            snapshots.append(value); delivered.set()
        endpoint = {'path': '/fixture/host.sock', 'generation': generation, 'controlToken': token}
        ipc = DesktopIPC('/fixture/old.sock', event, codex_home=self.temp.name)
        self.addCleanup(ipc.close)
        with patch('bridge.clients.codex.ipc.connect_stream', return_value=left), \
             patch.object(runtime, 'hosted_endpoint', return_value=endpoint):
            ipc.connect()
            self.assertEqual(ipc.owner('t'), owner)
            ipc.follow('t', owner)
            self.assertTrue(delivered.wait(2))
            self.assertEqual(snapshots[-1]['params']['change']['conversationState']['id'], 't')
            bridge = SimpleNamespace(ipc=ipc, native_host='local')
            entered, release, normal_read = threading.Event(), threading.Event(), threading.Event()
            native_request = self.sessions.client.request

            def slow_snapshot(method, params=None, timeout=30, **options):
                if method == 'thread/read' and params.get('includeTurns'):
                    if timeout == 2:
                        entered.set()
                        release.wait(3)
                        raise AppServerUnavailable('temporary read failure')
                    normal_read.set()
                return native_request(method, params, timeout=timeout, **options)

            with (patch.object(self.sessions.client, 'request', side_effect=slow_snapshot),
                  ThreadPoolExecutor(1) as user_read):
                try:
                    self.assertTrue(Bridge._request_desktop_snapshot(bridge, 't', owner))
                    self.assertTrue(entered.wait(2))
                    self.assertFalse(Bridge._request_desktop_snapshot(bridge, 't', owner))
                    self.assertEqual(ipc.owner('t'), owner)
                    ordinary = user_read.submit(self.sessions.refresh, 't')
                    self.assertFalse(normal_read.wait(.1))
                    self.items[0]['item']['text'] = 'latest recorded native response'
                    delivered.clear()
                finally:
                    release.set()
                ordinary.result(2)
            self.assertEqual(follower.following, {'t'})
            self.assertEqual(self.sessions.subscribers['t'], {follower.client_id})
            self.assertTrue(delivered.wait(2))
            self.assertEqual(snapshots[-1]['sourceClientId'], owner)
            latest = snapshots[-1]['params']['change']['conversationState']['turns'][-1]
            self.assertEqual(latest['items'][0]['text'], 'latest recorded native response')
            ipc.follow('t', owner, False)
            with patch.object(ipc, '_legacy_connection') as old:
                with self.assertRaisesRegex(IPCError, 'no-client-found'):
                    ipc.owner('cold', shared_only=True)
                old.assert_not_called()
            legacy = Mock()
            legacy.request.return_value = {'resultType': 'success', 'handledByClientId': 'original-ide-owner',
                                           'result': {'ok': True}}
            with patch.object(ipc, '_legacy_connection', return_value=legacy):
                self.assertEqual(ipc.owner('ide-thread'), 'original-ide-owner')
                ipc.follow('ide-thread', 'original-ide-owner')
                legacy.follow.assert_called_once_with('ide-thread', 'original-ide-owner', True, 'local')
                ipc.request('thread-follower-interrupt-turn', {'conversationId': 'ide-thread'},
                            target='original-ide-owner')
                self.assertEqual(legacy.request.call_args.args[0], 'thread-follower-interrupt-turn')
        self.assertFalse(any(m.get('method') in ('thread/resume', 'turn/start') for m in self.writes))

    def test_quota_preflight_reads_fresh_native_failure_through_hosted_ipc(self):
        from bridge.app.service import Bridge
        from bridge.features.sessions.quota_continue import candidate
        self.thread.update(modelProvider='openai', status={'type': 'systemError'})
        self.turns = [{'id': 'quota-turn', 'status': 'failed', 'items': [],
                       'error': {'codexErrorInfo': 'usageLimitExceeded'}}]
        left, right = socket.socketpair()
        self.addCleanup(left.close); self.addCleanup(right.close)
        owner = 'desktop-runtime:fixture-generation'
        follower = _Follower(right, owner, 'a' * 64, 'fixture-generation', self.sessions)
        self.addCleanup(follower.close)
        self.sessions.on_state = follower.snapshot
        threading.Thread(target=follower.read, daemon=True).start()
        bridge = Bridge.__new__(Bridge)
        bridge.host = 'local'; bridge.codex_home = Path(self.temp.name)
        bridge.ipc = SimpleNamespace(path='/fixture/old.sock', original_path='/fixture/old.sock', codex_home=self.temp.name)
        bridge.accounts = Mock(); bridge.accounts.blockers.return_value = []
        bridge.live = {}; bridge.remote_bridges = {}; bridge.lock = threading.RLock()
        observed = []
        def validate(state, actual_owner):
            observed.append(candidate(SimpleNamespace(connected=True, runtime='desktop', origin='desktop',
                state=state, owner=actual_owner)))
        endpoint = {'path': '/fixture/host.sock', 'generation': 'fixture-generation', 'controlToken': 'a' * 64}
        with patch('bridge.clients.codex.ipc.connect_stream', return_value=left), \
                patch.object(runtime, 'hosted_endpoint', return_value=endpoint) as endpoint_lookup:
            bridge.assert_desktop_idle(timeout=3, identifiers={'t'}, validate_state=validate, allow_quota_error=True)
        self.assertTrue(endpoint_lookup.called)
        self.assertTrue(observed)
        self.assertTrue(all(row and row['turnId'] == 'quota-turn' and row['owner'] == owner for row in observed))
        self.assertFalse(any(m.get('method') in ('thread/resume', 'thread/start', 'turn/start') for m in self.writes))

    def test_branch_source_reads_through_shared_desktop_without_turn_control(self):
        from bridge.features.sessions.fork_source import verified_message
        from bridge.features.sessions.model import normalize_state
        from bridge.features.sessions.timeline import Timeline

        self.items.insert(0, {'turnId': 'turn', 'item': {'id': 'input', 'type': 'userMessage',
                           'content': [{'type': 'text', 'text': 'original'}]}})
        turn = {'turnId': 'turn', 'status': 'completed', 'items': [row['item'] for row in self.items]}
        view = normalize_state({'id': 't', 'turns': [turn]}, process_bodies=False)
        timeline = Timeline()
        timeline.update({**view, 'sequence': 1}, conversation=True)
        follower = _Follower(Mock(), 'owner', 'token', 'generation', self.sessions)
        self.addCleanup(follower.close)
        client = follower.handle({'type': 'request', 'method': 'initialize',
                                  'params': {'controlToken': 'token', 'generation': 'generation'}})
        metadata = MetadataClient(self.temp.name)
        def relay(method, params, timeout):
            packet = follower.handle({'type': 'request', 'method': method, 'sourceClientId': client['clientId'],
                                      'params': params, 'timeoutMs': int(timeout * 1000)})
            return {'result': packet}

        before = len(self.writes)
        with patch.object(metadata.client, 'request', side_effect=relay):
            for row in timeline.rows:
                result = verified_message(metadata.request, 't', self.temp.name, 'original-provider', 'turn',
                                          row['key'], row['version'], None, editing=row['role']=='user')
                self.assertEqual(result['text'], row['text'])
            for method in ('turn/start', 'thread/resume', 'thread/rollback'):
                with self.assertRaises(AppServerRequestNotSent):
                    metadata.request(method, {'threadId': 't'})
        self.assertEqual([m['method'] for m in self.writes[before:]],
                         ['thread/read', 'thread/turns/list', 'thread/items/list'] * 2)

    def test_hosted_metadata_lists_tools_for_a_thread_without_allowing_tool_execution(self):
        follower = _Follower(Mock(), 'owner', 'token', 'generation', self.sessions)
        self.addCleanup(follower.close)
        client = follower.handle({'type': 'request', 'method': 'initialize',
                                  'params': {'controlToken': 'token', 'generation': 'generation'}})

        def request(method, params):
            return follower.handle({'type': 'request', 'method': 'native-metadata', 'sourceClientId': client['clientId'],
                                    'params': {'method': method, 'params': params}})

        scope = {'threadId': 't', 'serverName': 'node_repl', 'limit': 1}
        method = 'mcpServerStatus/list'
        before = len(self.writes)
        for query in (scope, {**scope, 'detail': 'toolsAndAuthOnly'}):
            reply = request(method, query)
            self.assertIn('js', reply['result']['data'][0]['tools'])
            self.assertEqual(self.writes[-1]['params'], {**scope, 'detail': 'toolsAndAuthOnly'})

        for fields in ({'threadId': ''}, {'serverName': None}, {'detail': 'full'}, {'environmentId': 'other'}):
            with self.subTest(fields=fields), self.assertRaises(AppServerRequestNotSent):
                request(method, {**scope, **fields})
        with self.assertRaises(AppServerRequestNotSent):
            request('mcpServer/tool/call', {'threadId': 't', 'server': 'node_repl', 'tool': 'js'})
        self.assertEqual([call['method'] for call in self.writes[before:]], [method, method])

    def test_metadata_preserves_native_errors_and_explicit_not_sent_results(self):
        client = MetadataClient(self.temp.name)
        with patch.object(client.client, 'request', return_value={'result': {
                'id': 'native', 'error': {'code': -32600, 'message': 'already has an active writer'}}}):
            with self.assertRaisesRegex(Exception, 'active writer') as error:
                client.request('thread/fork', {'threadId': 't'})
            self.assertEqual(error.exception.rpc_error['code'], -32600)
        failure = IPCError('generation changed'); failure.not_sent = True
        with patch.object(client.client, 'request', side_effect=failure):
            with self.assertRaises(AppServerRequestNotSent): client.request('thread/fork', {'threadId': 't'})


if __name__ == '__main__':
    unittest.main()
