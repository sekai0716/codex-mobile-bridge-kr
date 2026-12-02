import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import test_bridge as support
from bridge.app.service import LiveSession
from bridge.features.notifications.channels import Notifications, save_settings


class NotificationQueueContentionTests(unittest.TestCase):
    setUp = support.IntegrationTests.setUp
    tearDown = support.IntegrationTests.tearDown

    def notifications(self):
        directory = self.root / 'notifications'
        directory.mkdir()
        save_settings(directory, {'enabled': True, 'topic': 'test'})
        manager = Notifications(self.bridge, directory)
        self.addCleanup(manager.close)
        return manager

    def test_slow_mobile_activity_leaves_queue_available(self):
        self.fixture.state['threadRuntimeStatus'] = {'type': 'active'}
        self.assertTrue(self.bridge.view(support.THREAD)['connected'])
        manager = self.notifications()
        updating, release = threading.Event(), threading.Event()

        def update_activity(row, phase):
            self.assertEqual((row['id'], phase), (support.THREAD, 'running'))
            updating.set()
            release.wait(5)

        message = str(uuid.uuid4())
        with patch.object(manager.mobile_push, 'update_activity', side_effect=update_activity), ThreadPoolExecutor(2) as pool:
            scan = pool.submit(manager.scan, deliver=False)
            try:
                self.assertTrue(updating.wait(3))
                send = pool.submit(self.bridge.send, support.THREAD, 'queued once', message, 'queue')
                self.assertEqual(send.result(timeout=2)['status'], 'queued')
                self.assertEqual(self.bridge.submissions[support.THREAD + ':' + message]['status'], 'queued')
                self.assertFalse(scan.done())
            finally:
                release.set()
            scan.result(timeout=3)
        self.assertFalse(any(request['method'] == 'thread-follower-start-turn' for request in self.fixture.requests))

    def test_request_resolved_during_slow_push_is_not_delivered(self):
        self.fixture.state['requests'] = [
            {'id': 'old', 'method': 'item/commandExecution/requestApproval', 'params': {}}]
        self.assertTrue(self.bridge.view(support.THREAD)['connected'])
        session = self.bridge.live[support.THREAD]
        manager = self.notifications()

        def resolve_request(row, phase):
            with session.condition:
                session.state = {**session.state, 'requests': []}
                session.changed()

        with patch.object(manager.mobile_push, 'update_activity', side_effect=resolve_request) as push, \
                patch('bridge.features.notifications.channels.publish') as publish:
            manager.scan()
        self.assertEqual(push.call_args.args[1], 'waiting')
        publish.assert_not_called()

    def test_retirement_yields_to_queue_writers_and_rechecks_on_retry(self):
        session = LiveSession(support.THREAD)
        session.activity_only = session.watched = session.connected = True
        session.state = {'id': support.THREAD, 'turns': []}
        with ThreadPoolExecutor(1) as pool, patch.object(self.bridge.ipc, 'follow') as follow:
            for lock in (self.bridge.submit_lock, session.action_lock):
                with self.subTest(lock=type(lock).__name__):
                    acquired = threading.Event()

                    def writer():
                        with lock:
                            acquired.set()
                            if not session.condition.acquire(timeout=1):
                                return False
                            session.condition.release()
                            return True

                    with session.condition:
                        writing = pool.submit(writer)
                        self.assertTrue(acquired.wait(2))
                        self.assertFalse(self.bridge.release_notification_session(session))
                        self.assertTrue(session.watched)
                    self.assertTrue(writing.result(timeout=2))
            with patch.dict(self.bridge.submissions, {support.THREAD + ':pending': {'status': 'queued'}}):
                self.assertTrue(self.bridge.release_notification_session(session))
                self.assertTrue(session.connected)
                follow.assert_not_called()
            self.assertTrue(self.bridge.release_notification_session(session))
            self.assertFalse(session.connected)
            self.assertIsNone(session.state)
            follow.assert_called_once()
