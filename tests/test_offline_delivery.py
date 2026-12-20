import unittest
import uuid
from threading import Lock, RLock
from types import SimpleNamespace
from unittest.mock import Mock

from bridge.app.service import Bridge, DispatchInputUnavailable, LiveSession, SubmissionRejected
from bridge.clients.codex.ipc import IPCError
from bridge.clients.codex.remote import RemoteUnavailable
from bridge.features.sessions.message_management import mutate, queue_version, snapshot
from bridge.features.sessions.offline_delivery import DeliveryBlocked


class OfflineQueueAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.thread = str(uuid.uuid4())
        self.account = 'a' * 64
        self.bridge = object.__new__(Bridge)
        self.session = LiveSession(self.thread)
        self.session.connected = True
        self.session.owner = 'desktop-owner'
        self.session.state = {'threadRuntimeStatus': {'type': 'idle'}, 'turns': []}
        self.bridge.lock = RLock()
        self.bridge.goal_lock = RLock()
        self.bridge.submit_lock = Lock()
        self.bridge.live = {self.thread: self.session}
        self.bridge.submissions = {}
        self.bridge.goal_commands = {}
        self.bridge.host = 'local'
        self.bridge.cli_scope = SimpleNamespace(target=None)
        self.bridge.store = SimpleNamespace(get=lambda _: {'archived': False})
        self.bridge.uploads = SimpleNamespace(resolve=Mock(return_value=[]))
        self.bridge.session = Mock(return_value=self.session)
        self.bridge._target = Mock(return_value=self.session)
        self.bridge._access = Mock(return_value={'canSend': True, 'readOnly': False})
        self.bridge._management_identity = Mock(return_value=self.account)
        self.bridge._resolve_skills = Mock(return_value=[])
        self.bridge._settle_scope_queued = Mock(return_value=False)
        self.bridge._goal_activation_ids = Mock(return_value=set())
        self.bridge._save_ledger = Mock()
        self.bridge._call = Mock(return_value={})

    def enqueue(self, **changes):
        identifier = str(uuid.uuid4())
        key = f'{self.thread}:{identifier}'
        self.bridge.submissions[key] = {
            'status': 'queued', 'mode': 'queue', 'text': 'Preserve the queued message',
            'queueAccount': self.account, **changes,
        }
        return identifier, key

    def ready(self):
        return self.bridge._delivery_admission(self.session)[1]

    def test_old_account_queue_is_invisible_and_does_not_block_the_active_offline_account(self):
        self.enqueue(queueAccount='b' * 64)
        self.assertEqual(self.bridge._account_submissions(self.thread, self.account), [])
        self.assertTrue(self.ready())
        self.enqueue()
        self.assertFalse(self.ready())
        self.bridge._call.assert_not_called()

    def test_a_missing_attachment_pauses_only_its_queue_item_and_remains_editable(self):
        attached = str(uuid.uuid4())
        identifier, key = self.enqueue(attachments=[attached])
        self.bridge.uploads.resolve.side_effect = FileNotFoundError('/private/fixture/missing')
        self.bridge._send_queued(self.session, key, self.bridge.submissions[key])
        paused = self.bridge.submissions[key]
        self.assertEqual(paused['status'], 'queued')
        self.assertEqual(paused['attachments'], [attached])
        self.assertNotIn('/private/fixture', paused['queueInputError'])
        self.assertTrue(self.ready())
        self.bridge.uploads.resolve.reset_mock()
        self.bridge._send_queued(self.session, key, paused)
        self.bridge.uploads.resolve.assert_not_called()
        self.bridge._call.assert_not_called()

        listed = snapshot([(identifier, paused)])
        self.assertEqual(listed['queue'][0]['queueInputError'], paused['queueInputError'])
        edited, _ = mutate([(identifier, paused)], {
            'action': 'edit', 'version': listed['version'], 'id': identifier,
            'editId': str(uuid.uuid4()), 'text': 'Corrected text',
        })
        self.bridge.submissions[key] = dict(edited)[identifier]
        self.assertNotIn('queueInputError', self.bridge.submissions[key])
        self.bridge._send_queued(self.session, key, self.bridge.submissions[key])
        self.assertEqual(self.bridge.submissions[key]['text'], 'Corrected text')
        self.assertIn('queueInputError', self.bridge.submissions[key])
        self.assertTrue(self.ready())
        self.bridge._call.assert_not_called()

        _, next_key = self.enqueue()
        self.bridge.uploads.resolve.side_effect = None
        self.bridge._send_queued(self.session, next_key, self.bridge.submissions[next_key])
        self.assertEqual(self.bridge.submissions[next_key]['status'], 'accepted')
        self.bridge._call.assert_called_once()

    def test_explicit_retry_revalidates_input_without_releasing_an_uncertain_write(self):
        identifier, key = self.enqueue(attachments=[str(uuid.uuid4())])
        self.bridge.uploads.resolve.side_effect = ValueError('/private/fixture/invalid')
        with self.assertRaises(DispatchInputUnavailable):
            self.bridge.send_queued_now(self.thread, identifier, queue_version(identifier, self.bridge.submissions[key]), self.account)
        paused = self.bridge.submissions[key]
        self.assertEqual(paused['status'], 'queued')
        self.assertTrue(self.ready())
        self.bridge._call.assert_not_called()

        self.bridge.uploads.resolve.side_effect = None
        self.bridge._call.side_effect = IPCError('response lost after transport')
        with self.assertRaises(IPCError):
            self.bridge.send_queued_now(self.thread, identifier, queue_version(identifier, paused), self.account)
        self.assertEqual(self.bridge.submissions[key]['status'], 'unknown')
        self.assertFalse(self.ready())
        repeated = self.bridge.send_queued_now(self.thread, identifier, queue_version(identifier, paused), self.account)
        self.assertEqual(repeated['status'], 'unknown')
        self.bridge._call.assert_called_once()

    def test_inaccessible_queued_reference_does_not_become_an_uncertain_send(self):
        reference = {'path': 'notes.txt', 'absolutePath': '/private/project/notes.txt'}
        _, key = self.enqueue(references=[reference])
        self.bridge.workspace = Mock(side_effect=PermissionError('/private/project/notes.txt'))

        self.bridge._send_queued(self.session, key, self.bridge.submissions[key])

        paused = self.bridge.submissions[key]
        self.assertEqual(paused['status'], 'queued')
        self.assertEqual(paused['references'], [reference])
        self.assertNotIn('/private/project', paused['queueInputError'])
        self.assertTrue(self.ready())
        self.bridge._call.assert_not_called()

    def test_reference_errors_before_offline_transport_leave_a_durable_rejected_receipt(self):
        reference = {'path': 'notes.txt', 'absolutePath': '/private/project/notes.txt'}
        file = {'name': 'notes.txt', 'path': '/private/project/notes.txt', 'image': None}
        for successful_preflights, error in ((0, OSError), (1, OSError), (0, RemoteUnavailable), (1, RemoteUnavailable)):
            with self.subTest(successful_preflights=successful_preflights, error=error):
                identifier = str(uuid.uuid4())
                body = {'id': identifier, 'sessionId': self.thread, 'text': 'Draft', 'references': [reference]}
                self.bridge.workspace = Mock(side_effect=[[file]] * successful_preflights + [
                    error('Could not access /private/project/notes.txt'),
                ])
                with self.assertRaises(DeliveryBlocked) as problem:
                    self.bridge.offline_delivery(self.thread, identifier, self.account, body)
                self.assertEqual(problem.exception.code, 'offline_delivery_rejected')
                self.assertNotIn('/private/project', str(problem.exception))
                self.assertEqual(self.bridge.offline_delivery(self.thread, identifier, self.account)['status'], 'rejected')
                self.assertTrue(self.ready())
                self.bridge._call.assert_not_called()

    def test_remote_reference_error_is_queued_but_transport_error_stays_uncertain(self):
        _, key = self.enqueue(references=[{'path': 'notes.txt'}])
        self.bridge.workspace = Mock(side_effect=RemoteUnavailable('SSH offline'))
        self.bridge._send_queued(self.session, key, self.bridge.submissions[key])
        self.assertEqual(self.bridge.submissions[key]['status'], 'queued')
        self.assertTrue(self.bridge.submissions[key]['queueInputError'])
        self.bridge._call.assert_not_called()
        self.check_transport_error(RemoteUnavailable)

    def test_unsaved_submission_never_reaches_the_queue_worker(self):
        for mode in ('queue', 'send', 'steer'):
            with self.subTest(mode=mode):
                self.session.state['threadRuntimeStatus']['type'] = 'idle' if mode == 'send' else 'active'
                self.bridge._save_ledger.side_effect = OSError('disk full')
                identifier = str(uuid.uuid4())
                with self.assertRaises(SubmissionRejected):
                    self.bridge.send(self.thread, 'Not saved', identifier, mode=mode)
                self.assertNotIn(self.thread + ':' + identifier, self.bridge.submissions)
                self.bridge._call.assert_not_called()

    def test_worker_does_not_spend_the_next_message_on_an_idle_snapshot_older_than_the_turn_receipt(self):
        self.session.viewers = 1
        self.session.state['turns'] = [{'turnId': 'before', 'status': 'completed'}]
        del self.bridge._call
        self.bridge.ipc = Mock()
        self.bridge.ipc.request.side_effect = [
            {'result': {'turn': {'id': 'first', 'status': 'inProgress'}}},
            {'result': {'turn': {'id': 'second', 'status': 'inProgress'}}},
        ]
        first, key = self.enqueue()
        second, waiting = self.enqueue()
        for _ in range(2):
            self.bridge._maintain_session(self.session)
        self.assertEqual(self.bridge.ipc.request.call_count, 1)
        self.assertEqual(self.bridge.submissions[key]['status'], 'accepted')
        self.assertEqual(self.bridge.submissions[waiting]['status'], 'queued')
        self.session.state['turns'].append({'turnId': 'first', 'status': 'inProgress'})
        self.bridge._maintain_session(self.session)
        self.assertEqual(self.bridge.ipc.request.call_count, 1)
        self.session.state['turns'][-1]['status'] = 'completed'
        self.bridge._maintain_session(self.session)
        self.assertEqual(self.bridge.submissions[waiting]['status'], 'accepted')
        self.assertEqual([call.args[1]['turnStart']['request']['clientUserMessageId']
                          for call in self.bridge.ipc.request.call_args_list], [first, second])

    def test_queue_follows_the_current_turn_in_canonical_history(self):
        turn = {'turnId':'first', 'status':'inProgress', 'items':[]}
        self.session.state['turnHistory'] = {'kind':'canonical','history':{
            'entitiesByKey':{'a':turn}, 'islands':[{'entries':[{'value':'a'}]}]}}
        with self.session.condition:
            self.assertFalse(self.session.queue_idle())
            for status in ('completed','failed','interrupted','cancelled','aborted'):
                self.session.queue_started_turn = 'first'
                turn['status'] = status
                self.assertTrue(self.session.queue_idle())
                self.assertIsNone(self.session.queue_started_turn)

    def test_stale_idle_receipt_protects_ordinary_offline_and_send_now_without_losing_queue(self):
        self.session.queue_started_turn = 'first'
        self.assertFalse(self.ready())
        with self.assertRaises(SubmissionRejected):
            self.bridge.send(self.thread, 'second', str(uuid.uuid4()))
        self.assertFalse(self.bridge.submissions)
        identifier, key = self.enqueue()
        version = queue_version(identifier, self.bridge.submissions[key])
        with self.assertRaises(ValueError):
            self.bridge.send_queued_now(self.thread, identifier, version, self.account)
        self.assertEqual(self.bridge.submissions[key]['status'], 'queued')
        self.bridge._call.assert_not_called()
        self.session.state.update(threadRuntimeStatus={'type':'active'},
                                  turns=[{'turnId':'first','status':'inProgress'}])
        self.bridge.send_queued_now(self.thread, identifier, version, self.account)
        self.assertEqual(self.bridge._call.call_args.args[1], 'thread-follower-steer-turn')
        self.assertEqual(self.bridge.submissions[key]['status'], 'accepted')

    def test_worker_preserves_saved_queue_on_ledger_failure_and_dispatches_once_after_recovery(self):
        _, key = self.enqueue()
        entry = self.bridge.submissions[key].copy()
        self.bridge._save_ledger.side_effect = OSError('disk full')
        with self.assertRaises(OSError):
            self.bridge._send_queued(self.session, key, entry)
        self.assertEqual(self.bridge.submissions[key], entry)
        self.bridge._call.assert_not_called()
        self.bridge._save_ledger.side_effect = None
        self.bridge._send_queued(self.session, key, entry)
        self.bridge._send_queued(self.session, key, entry)
        self.assertEqual(self.bridge.submissions[key]['status'], 'accepted')
        self.bridge._call.assert_called_once()

    def test_offline_admission_does_not_keep_a_claim_if_storage_is_full(self):
        identifier = str(uuid.uuid4())
        self.bridge._save_ledger.side_effect = OSError('disk full')
        with self.assertRaises(DeliveryBlocked) as error:
            self.bridge.offline_delivery(self.thread, identifier, self.account, {'text': 'Draft'})
        self.assertEqual(error.exception.code, 'offline_delivery_wait')
        self.assertFalse(self.bridge.submissions)
        self.bridge._call.assert_not_called()

    def test_online_input_rejection_releases_only_the_unsent_attempt(self):
        file = {'name': 'notes.txt', 'path': '/private/notes.txt', 'image': None}
        for checks, error in ((0, PermissionError('/private/notes.txt')), (1, PermissionError('/private/notes.txt')),
                              (0, ValueError('Missing upload'))):
            identifier = str(uuid.uuid4())
            self.bridge.uploads.resolve.side_effect = [[file]] * checks + [error]
            with self.assertRaises(SubmissionRejected) as rejected:
                self.bridge.send(self.thread, 'Draft', identifier, attachments=['upload'])
            self.assertNotIn('/private/', str(rejected.exception))
            self.assertNotIn(self.thread + ':' + identifier, self.bridge.submissions)
            self.bridge._call.assert_not_called()
        self.bridge.uploads.resolve.side_effect = None
        self.bridge._call.side_effect = IPCError('Lost response')
        with self.assertRaises(IPCError):
            self.bridge.send(self.thread, 'Draft', identifier, attachments=['upload'])
        self.bridge.uploads.resolve.side_effect = PermissionError('/private/notes.txt')
        with self.assertRaises(PermissionError):
            self.bridge.send(self.thread, 'Draft', identifier, attachments=['upload'])
        self.assertEqual(self.bridge.submissions[self.thread + ':' + identifier]['status'], 'unknown')
        self.bridge._call.assert_called_once()

    def test_native_oserror_after_offline_transport_starts_stays_uncertain(self):
        self.check_transport_error(OSError)

    def check_transport_error(self, error):
        identifier = str(uuid.uuid4())
        body = {'id': identifier, 'sessionId': self.thread, 'text': 'Draft'}
        self.bridge._call.side_effect = error('transport did not confirm the write')

        with self.assertRaises(error):
            self.bridge.offline_delivery(self.thread, identifier, self.account, body)

        receipt = self.bridge.offline_delivery(self.thread, identifier, self.account, body)
        self.assertEqual(receipt['status'], 'unknown')
        self.assertTrue(receipt['duplicate'])
        self.assertFalse(self.ready())
        self.bridge._call.assert_called_once()
