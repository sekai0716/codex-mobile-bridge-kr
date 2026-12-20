"""The optional chat diagnostics carry timings without conversation data."""
import logging
import unittest
import uuid
from contextlib import contextmanager
from unittest.mock import Mock, patch

import test_bridge as support


PATH = '/api/diagnostics/chat-render'


class ChatRenderDiagnosticsTests(unittest.TestCase):
    setUpClass = classmethod(support.HttpTests.setUpClass.__func__)
    setUp = support.HttpTests.setUp
    tearDown = support.HttpTests.tearDown
    request = support.HttpTests.request
    login = support.HttpTests.login

    @contextmanager
    def assert_no_render_logs(self):
        # Python 3.9 lacks assertNoLogs. Only the marker may reach this capture.
        with self.assertLogs('bridge.api.httpd', level='INFO') as captured:
            logging.getLogger('bridge.api.httpd').info('capture started')
            yield
        self.assertEqual([record.getMessage() for record in captured.records], ['capture started'])

    def test_requires_existing_session_and_csrf_and_only_logs_valid_timing(self):
        body = {'attempt': str(uuid.uuid4()), 'action': 'steer', 'event': 'response',
                'elapsedMs': 132, 'result': 'accepted'}
        with self.assert_no_render_logs():
            self.assertEqual(self.request('POST', PATH, body)[0], 401)
            headers = self.login()
            self.assertEqual(self.request('POST', PATH, body, {'Cookie': headers['Cookie']})[0], 403)
            wrong_origin = {**headers, 'Origin': 'https://other.example'}
            self.assertEqual(self.request('POST', PATH, body, wrong_origin)[0], 403)
        with self.assertLogs('bridge.api.httpd', level='INFO') as logs:
            status, _, receipt = self.request('POST', PATH, body, headers)
            self.assertEqual((status, receipt), (202, {'accepted': True}))
        self.assertEqual(logs.output, [
            f"INFO:bridge.api.httpd:Chat render attempt={body['attempt']} "
            "action=steer event=response elapsed_ms=132 result=accepted"])

    def test_rejects_unknown_metadata_malformed_payloads_and_oversized_body(self):
        headers = self.login()
        body = {'attempt': str(uuid.uuid4()), 'action': 'queue', 'event': 'queued', 'elapsedMs': 0}
        invalid = (
            {**body, 'attempt': 'hidden content\n'},
            {**body, 'action': ['queue']},
            {**body, 'event': 'tool input'},
            {**body, 'event': 'response'},
            {**body, 'elapsedMs': True},
            {**body, 'elapsedMs': -1},
            {**body, 'elapsedMs': 300001},
            {**body, 'elapsedMs': 12.5},
            {**body, 'result': None},
            {**body, 'result': 'raw exception text'},
            {**body, 'threadId': 'private identifier'},
            {**body, 'url': 'https://private.example'},
            {**body, 'message': 'private body'},
            {**body, 'extra': 'x' * 400},
            ['not a JSON object'],
        )
        with self.assert_no_render_logs():
            for index, payload in enumerate(invalid):
                with self.subTest(index=index):
                    self.assertEqual(self.request('POST', PATH, payload, headers)[0], 400)
            self.assertEqual(self.request('POST', PATH + '?threadId=private', body, headers)[0], 400)
            self.assertEqual(self.request('GET', PATH, headers=headers)[0], 405)

    def test_rate_limit_only_counts_valid_events(self):
        headers = self.login()
        body = {'attempt': str(uuid.uuid4()), 'action': 'queue-send', 'event': 'timeout', 'elapsedMs': 300000}
        with (patch('bridge.api.httpd.CHAT_RENDER_LIMIT', 2),
              self.assertLogs('bridge.api.httpd', level='INFO') as logs):
            self.assertEqual(self.request('POST', PATH, {**body, 'superfluous': True}, headers)[0], 400)
            self.assertEqual(self.request('POST', PATH, body, headers)[0], 202)
            self.assertEqual(self.request('POST', PATH, {**body, 'event': 'activity', 'elapsedMs': 0}, headers)[0], 202)
            self.assertEqual(self.request('POST', PATH, body, headers)[0], 429)
        self.assertEqual(len(logs.output), 2)

    def test_send_attempt_links_authenticated_transport_without_reaching_dispatch(self):
        backend = self.server.bridge
        backend.send = Mock(return_value={'status': 'accepted'})
        path = f'/api/sessions/{support.THREAD}/send?host=local'
        attempt = str(uuid.uuid4())
        body = {'text': 'private body', 'id': str(uuid.uuid4()), 'mode': 'steer', 'diagnosticAttempt': attempt}
        with self.assertLogs('bridge.api.httpd', level='INFO') as unauthorized:
            self.assertEqual(self.request('POST', path, body)[0], 401)
        self.assertTrue(all(attempt not in message for message in unauthorized.output))
        backend.send.assert_not_called()
        headers = self.login()
        with self.assertLogs('bridge.api.httpd', level='INFO') as authorized:
            status, response_headers, _ = self.request('POST', path, body, headers)
        self.assertEqual(status, 200)
        span = response_headers['X-Bridge-Request-Id']
        self.assertIn(f'INFO:bridge.api.httpd:Chat render transport id={span} attempt={attempt} route=send',
                      authorized.output)
        self.assertTrue(all('private body' not in message for message in authorized.output))
        backend.send.assert_called_once_with(support.THREAD, body['text'], body['id'], 'steer', [],
                                            work_mode=None, attachments=None, references=None, ui_locale=None)

    def test_queue_send_attempt_keeps_existing_exact_dispatch_keys(self):
        backend = self.server.bridge
        backend.send_queued_now = Mock(return_value={'status': 'accepted'})
        headers = self.login()
        path = f'/api/sessions/{support.THREAD}/queue-send?host=local'
        attempt = str(uuid.uuid4())
        body = {'id': str(uuid.uuid4()), 'version': 'version', 'expectedAccount': 'account',
                'diagnosticAttempt': attempt}
        self.assertEqual(self.request('POST', path, {**body, 'extra': 'invalid'}, headers)[0], 400)
        backend.send_queued_now.assert_not_called()
        with self.assertLogs('bridge.api.httpd', level='INFO') as valid:
            status, response_headers, _ = self.request('POST', path, body, headers)
        self.assertEqual(status, 200)
        span = response_headers['X-Bridge-Request-Id']
        self.assertIn(f'INFO:bridge.api.httpd:Chat render transport id={span} attempt={attempt} route=queue-send',
                      valid.output)
        backend.send_queued_now.assert_called_once_with(support.THREAD, body['id'], 'version', 'account')
        with self.assertLogs('bridge.api.httpd', level='INFO') as invalid:
            self.assertEqual(self.request('POST', path, {**body, 'diagnosticAttempt': 'raw unsafe detail'}, headers)[0], 200)
        self.assertTrue(all('attempt=' not in message and 'raw unsafe detail' not in message for message in invalid.output))
