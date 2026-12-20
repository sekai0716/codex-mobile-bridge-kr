import json
import os
import tempfile
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from bridge.app.lifecycle import private_json
from bridge.app.service import Bridge, LiveSession, SubmissionRejected
from bridge.clients.codex.ipc import IPCError
from bridge.features.sessions.question_skips import QuestionSkips

ROOT = Path(__file__).resolve().parents[1]


class QuestionSkipTests(unittest.TestCase):
    def test_isolation_by_configuration_host_thread_turn_and_question(self):
        with tempfile.TemporaryDirectory(dir=ROOT / '.tmp') as directory:
            first = QuestionSkips(directory, 'local:/one/.codex', private_json)
            first.skip('thread', 'async:turn:card', 'question')
            for scope in ('local:/two/.codex', 'ssh:/one/.codex'):
                self.assertFalse(QuestionSkips(directory, scope, private_json).contains('thread', 'async:turn:card', 'question'))
            self.assertFalse(first.contains('other-thread', 'async:turn:card', 'question'))
            self.assertFalse(first.contains('thread', 'async:other-turn:card', 'question'))
            self.assertFalse(first.contains('thread', 'async:turn:card', 'other-question'))
            restored = QuestionSkips(directory, 'local:/one/.codex', private_json)
            self.assertTrue(restored.contains('thread', 'async:turn:card', 'question'))
            if os.name != 'nt':
                self.assertEqual(restored.path.stat().st_mode & 0o777, 0o600)

    def test_failed_save_does_not_hide_question_or_leave_false_receipt(self):
        with tempfile.TemporaryDirectory(dir=ROOT / '.tmp') as directory:
            store = QuestionSkips(directory, 'fixture', Mock(side_effect=OSError('full disk')))
            request = {'id': 'card', 'method': 'bridge/requestUserInputAsync',
                       'params': {'questions': [{'id': 'one'}, {'id': 'two'}]}}
            with self.assertRaises(OSError):
                store.skip('thread', 'card', 'one')
            self.assertEqual(store.project('thread', [request]), [request])
            self.assertFalse(store.contains('thread', 'card', 'one'))

    def test_projection_preserves_approvals_and_never_mutates_native_history(self):
        with tempfile.TemporaryDirectory(dir=ROOT / '.tmp') as directory:
            store = QuestionSkips(directory, 'fixture', private_json)
            store.skip('thread', 'card', 'one')
            request = {'id': 'card', 'method': 'bridge/requestUserInputAsync',
                       'params': {'questions': [{'id': 'one'}, {'id': 'two'}]}}
            approval = {'id': 'card', 'method': 'item/tool/requestUserInput', 'params': request['params']}
            snapshot = json.dumps([request, approval])
            self.assertEqual(store.project('thread', [request, approval]), [
                {**request, 'params': {'questions': [{'id': 'two'}]}}, approval])
            self.assertEqual(json.dumps([request, approval]), snapshot)


class AsyncAnswerReceiptTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=ROOT / '.tmp')
        self.addCleanup(temporary.cleanup)
        directory = temporary.name
        self.thread = str(uuid.uuid4())
        self.bridge = bridge = object.__new__(Bridge)
        self.skips = bridge.question_skips = QuestionSkips(directory, 'fixture', private_json)
        session = self.session = LiveSession(self.thread, question_skips=self.skips)
        session.connected = True
        session.state = {
            'threadRuntimeStatus': {'type': 'idle'},
            'turns': [{'turnId': 'turn', 'status': 'completed', 'items': [
                {'id': 'card', 'type': 'agentMessage', 'text': 'Continue?', 'delivery': 'async',
                 'questions': [{'title': 'Continue?', 'options': ['Yes', 'No']}]},
            ]}],
        }
        bridge.ledger_path = Path(directory) / 'submissions.json'
        bridge.lock, bridge.submit_lock = threading.Lock(), threading.Lock()
        bridge.live, bridge.submissions = {self.thread: session}, {}
        bridge._target = Mock(return_value=session)
        bridge.session = Mock(return_value=session)
        bridge.uploads = SimpleNamespace(resolve=Mock(return_value=[]))
        bridge.cli_scope = SimpleNamespace(target=None)
        bridge._access = Mock(return_value={})
        bridge._resolve_skills = Mock(return_value=[])
        bridge._call = Mock(return_value={})
        self.request = session.pending_requests()[0]
        self.question = self.request['params']['questions'][0]['id']

    def answer(self, text):
        return self.bridge.respond(self.thread, self.request['id'], {'answers': {self.question: [text]}})

    def skip(self):
        return self.bridge.respond(self.thread, self.request['id'], {'action': 'skip', 'questionId': self.question})

    def reload_receipts(self):
        self.bridge.submissions = json.loads(self.bridge.ledger_path.read_text(encoding='utf-8'))

    def test_accepted_answer_is_identical_after_reload_and_owner_removes_card(self):
        result = self.answer('Yes')
        sent = self.bridge._call.call_args.args[2]['turnStart']['request']
        self.assertEqual(result['id'], str(uuid.uuid5(uuid.UUID(self.thread),
                         self.request['id'] + sent['input'][0]['text'])))
        self.reload_receipts()
        self.session.state['turns'] = []
        self.session.state['threadRuntimeStatus']['type'] = 'active'
        self.assertEqual(self.answer('Yes'), {'status': 'accepted', 'duplicate': True, 'id': result['id']})
        with self.assertRaisesRegex(ValueError, 'already submitted'):
            self.answer('No')
        self.bridge._call.assert_called_once()

    def test_accepted_answer_closes_exact_card_even_if_native_snapshot_is_stale(self):
        other = {'id': 'other', 'type': 'agentMessage', 'questions': [{'title': 'Continue?'}]}
        self.session.state['turns'][0]['items'].append(other)
        self.answer('Yes')
        self.assertEqual([r['id'] for r in self.session.pending_requests()], ['async:turn:other'])
        self.assertEqual([r['id'] for r in self.session.view()['requests']], ['async:turn:other'])
        self.assertTrue(self.answer('Yes')['duplicate'])
        self.bridge._call.assert_called_once()

    def test_only_confirmed_receipts_restore_card_dismissal_for_the_same_thread(self):
        self.answer('Yes')
        self.reload_receipts()
        key, entry = next(iter(self.bridge.submissions.items()))
        self.session.question_skips = self.bridge.question_skips = QuestionSkips(
            self.bridge.ledger_path.parent, 'fixture', private_json)
        for status in ('unknown', 'ignored', 'queued'):
            self.assertFalse(self.bridge._remember_accepted_answer(key, {**entry, 'status': status}))
        self.assertFalse(self.bridge._remember_accepted_answer(key, {**entry, 'asyncRequestId': 'async:another:card'}))
        self.assertEqual(self.session.pending_requests(), [self.request])
        self.assertTrue(self.bridge._remember_accepted_answer(key, entry))
        self.assertEqual(self.session.pending_requests(), [])
        self.assertEqual(self.session.question_skips.project('another', [self.request]), [self.request])
        self.assertFalse(self.session.question_skips.contains(self.thread, self.request['id'], self.question))

    def test_uncertain_answer_cannot_be_changed_or_skipped_after_reload(self):
        self.bridge._call.side_effect = IPCError('request-timeout')
        with self.assertRaisesRegex(IPCError, 'request-timeout'):
            self.answer('Yes')
        self.reload_receipts()
        expected = next(iter(self.bridge.submissions)).split(':', 1)[1]
        self.assertEqual(self.answer('Yes'), {'status': 'unknown', 'duplicate': True, 'id': expected})
        with self.assertRaisesRegex(ValueError, 'already submitted'):
            self.answer('No')
        with self.assertRaisesRegex(ValueError, 'already submitted'):
            self.skip()
        self.assertFalse(self.skips.contains(self.thread, self.request['id'], self.question))
        self.bridge._call.assert_called_once()

    def test_saved_answer_reconciles_exact_card_and_wakes_watch_only_after_durable_receipt(self):
        self.bridge.host = 'local'
        self.bridge.goal_commands = {}
        self.bridge._goal_activation_ids = Mock(return_value=set())
        self.bridge._refresh_saved_async = Mock()
        self.bridge._call.side_effect = IPCError('request-timeout')
        self.session.state['turns'][0]['items'].append(
            {'id': 'other', 'type': 'agentMessage', 'questions': [{'title': 'Next?'}]})
        with self.assertRaises(IPCError):
            self.answer('Yes')
        key, entry = next(iter(self.bridge.submissions.items()))
        identifier = key.split(':', 1)[1]
        revision = self.session.watch_revision
        saved = {'id': self.thread, 'persistedUserMessageIds': [identifier], 'turns': []}
        self.session.history_state = {**saved, 'hostId': 'different-host'}
        self.bridge._reconcile_submissions(self.session)
        self.assertEqual(entry['status'], 'unknown')
        self.session.history_state = saved
        with patch.object(self.bridge, '_save_ledger', side_effect=OSError('full')), self.assertRaises(OSError):
            self.bridge._reconcile_submissions(self.session)
        self.assertEqual(entry['status'], 'unknown')
        self.assertEqual(len(self.session.pending_requests()), 2)
        self.assertEqual(self.session.watch_revision, revision)
        view = self.session.view()
        self.bridge._submission_meta(self.session, view)
        self.assertEqual(entry['status'], 'accepted')
        for requests in (self.session.pending_requests(), self.session.view()['requests'], view['requests']):
            self.assertEqual([r['id'] for r in requests], ['async:turn:other'])
        self.assertEqual(self.session.watch_revision, revision + 1)
        self.bridge._reconcile_submissions(self.session)
        self.assertEqual(self.session.watch_revision, revision + 1)
        self.assertEqual(self.answer('Yes'), {'status': 'accepted', 'duplicate': True, 'id': identifier})
        self.bridge._call.assert_called_once()

    def test_ignoring_an_uncertain_answer_does_not_allow_a_second_write(self):
        self.bridge._call.side_effect = IPCError('request-timeout')
        with self.assertRaises(IPCError):
            self.answer('Yes')
        key = next(iter(self.bridge.submissions))
        identifier = key.split(':', 1)[1]
        self.bridge.ignore_submission(self.thread, identifier)
        self.reload_receipts()
        for legacy in (False, True):
            if legacy:
                del self.bridge.submissions[key]['asyncRequestId']
            with self.subTest(legacy=legacy):
                self.assertEqual(self.answer('Yes'), {'status': 'unknown', 'duplicate': True, 'id': identifier})
                with self.assertRaisesRegex(ValueError, 'already submitted'):
                    self.answer('No')
                with self.assertRaisesRegex(ValueError, 'already submitted'):
                    self.skip()
        self.bridge._call.assert_called_once()

    def test_rejected_before_dispatch_leaves_no_claim_and_allows_a_new_answer(self):
        with self.assertRaisesRegex(ValueError, '모든 질문에 답변해 주세요'):
            self.answer('')
        send = self.bridge.send

        def change_runtime_on_send(*args, **kwargs):
            self.session.state['threadRuntimeStatus']['type'] = 'active'
            return send(*args, **kwargs)

        with patch.object(self.bridge, 'send', side_effect=change_runtime_on_send):
            with self.assertRaises(SubmissionRejected):
                self.answer('Yes')
        self.session.state['threadRuntimeStatus']['type'] = 'idle'
        with patch.object(self.bridge, '_save_ledger', side_effect=OSError('full disk')):
            with self.assertRaisesRegex(SubmissionRejected, '本地保存失败') as failure:
                self.answer('Yes')
        self.assertIsInstance(failure.exception.__cause__, OSError)
        self.assertFalse(self.bridge.ledger_path.exists())
        self.assertFalse(self.bridge.submissions)
        self.bridge._call.assert_not_called()
        self.assertEqual(self.answer('No')['status'], 'accepted')
        self.bridge._call.assert_called_once()

    def test_prior_skip_remains_idempotent_and_blocks_the_stale_answer(self):
        receipt = self.skip()
        self.assertEqual(self.skip(), receipt)
        with self.assertRaisesRegex(ValueError, '처리되었거나 만료되었습니다'):
            self.answer('Yes')
        self.assertFalse(self.bridge.submissions)
        self.bridge._call.assert_not_called()

    def test_legacy_answer_claim_matches_its_request_and_native_write_id(self):
        text = self.bridge._async_reply_text(self.request, {'answers': {self.question: ['Yes']}})
        identifier = str(uuid.uuid5(uuid.UUID(self.thread), self.request['id'] + text))
        other_thread = str(uuid.uuid4())
        entry = {'text': text, 'status': 'accepted', 'mode': 'send', 'skills': []}
        self.bridge.submissions = {
            other_thread + ':' + identifier: entry,
            self.thread + ':' + str(uuid.uuid4()): entry,
        }
        self.assertEqual(self.answer('No')['status'], 'accepted')
        self.bridge.submissions = {self.thread + ':' + identifier: entry}
        self.assertEqual(self.answer('Yes'), {'status': 'accepted', 'duplicate': True, 'id': identifier})
        with self.assertRaisesRegex(ValueError, 'already submitted'):
            self.answer('No')
        self.bridge._call.assert_called_once()

    def test_different_tab_answers_cannot_both_dispatch_from_the_same_snapshot(self):
        ready = threading.Barrier(2, timeout=3)
        send = self.bridge.send

        def after_both_tabs_read(*args, **kwargs):
            ready.wait()
            return send(*args, **kwargs)

        def submit(text):
            try:
                return self.answer(text)['status']
            except ValueError as error:
                self.assertIn('already submitted', str(error))
                return 'conflict'

        with patch.object(self.bridge, 'send', side_effect=after_both_tabs_read):
            with ThreadPoolExecutor(max_workers=2) as pool:
                self.assertCountEqual(pool.map(submit, ('Yes', 'No')), ['accepted', 'conflict'])
        self.bridge._call.assert_called_once()
