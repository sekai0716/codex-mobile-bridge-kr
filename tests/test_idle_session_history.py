"""A sidebar follower retains native state without pinning unused chat views."""
import gc
import time
import unittest
import weakref
from unittest.mock import patch

import test_bridge as support
from bridge.app.service import LiveSession


THREAD = support.THREAD


def turn(key, text):
    return {'turnId': key, 'status': 'completed',
            'items': [{'type': 'agentMessage', 'id': key + '-reply', 'text': text}]}


class HistoryMemoryTests(unittest.TestCase):
    def test_cache_hits_and_empty_refreshes_do_not_postpone_release_indefinitely(self):
        from bridge.app.history_memory import HistoryMemory
        now = 1000
        memory = HistoryMemory()
        with (patch('bridge.app.history_memory._release_free_pages', return_value=True) as trim,
              patch('bridge.app.history_memory.time.monotonic', side_effect=lambda: now)):
            with memory.reading():
                memory.record(index_bytes=36*1024*1024)
            for _ in range(6):
                now += 3
                with memory.reading():
                    memory.record(reads=1, cache_hits=1, index_bytes=0)
                memory.idle()
            trim.assert_called_once_with()

    def test_large_reads_release_only_unused_pages_once_idle_and_rate_limited(self):
        from bridge.app.history_memory import HistoryMemory
        now = 1000
        memory = HistoryMemory()
        with (patch('bridge.app.history_memory._release_free_pages', return_value=True) as trim,
              patch('bridge.app.history_memory.time.monotonic', side_effect=lambda: now)):
            memory.record(index_bytes=1024)
            now += 60
            memory.idle()
            trim.assert_not_called()
            with memory.reading(), self.assertRaises(ValueError):
                memory.record(index_bytes=40*1024*1024)
                now += 60
                memory.idle()
                trim.assert_not_called()
                raise ValueError('interrupted read')
            memory.idle()
            trim.assert_not_called()
            now += 15
            memory.idle()
            trim.assert_called_once_with()
            memory.record(rollout_bytes=50*1024*1024)
            now += 20
            memory.idle()
            trim.assert_called_once_with()
            now += 60
            memory.idle()
            self.assertEqual(trim.call_count, 2)
            now += 60
            memory.idle()
            self.assertEqual(trim.call_count, 2)

    def test_no_native_allocator_call_on_unsupported_platform_or_libc(self):
        from bridge.app.history_memory import _release_free_pages
        with patch('sys.platform', 'win32'), patch('ctypes.CDLL') as dll:
            self.assertFalse(_release_free_pages())
            dll.assert_not_called()
        with patch('sys.platform','linux'), patch('ctypes.CDLL',return_value=object()):
            self.assertFalse(_release_free_pages())


class IdleSessionHistoryTests(unittest.TestCase):
    setUp = support.IntegrationTests.setUp
    tearDown = support.IntegrationTests.tearDown

    def test_sidebar_releases_only_the_unused_timeline_and_keeps_live_updates(self):
        self.fixture.state.update(turnsPagination={'hasLoadedOldest': False},
                                  turns=[turn('live', 'Native tail')])
        saved = {**support.state(), 'turns': [turn('older', 'Saved prefix'), turn('live', 'Native tail')]}
        self.bridge.list()
        with patch.object(self.bridge.store, 'history', return_value=saved):
            session = self.bridge.session(THREAD)
            with session.condition:
                session.set_history(saved)
            page = self.bridge.timeline_read(THREAD)
            self.bridge.timeline_read(THREAD, 'sync', sync_mode='recent')
            with session.condition:
                self.assertTrue(session.condition.wait_for(lambda: not session.history_refreshing, 2))
            previous = weakref.ref(session.timeline), weakref.ref(session.sync_timeline)
            self.assertTrue(all(item().rows for item in previous))
            original_owner, original_state, revision = session.owner, session.state, session.revision
            visible = self.bridge.activity([THREAD])
            self.assertEqual([r['text'] for r in page['rows']], ['Saved prefix', 'Native tail'])
            session.touched = time.monotonic() - 301
            with patch.object(self.bridge.ipc, 'follow') as follow:
                self.assertEqual(self.bridge.activity([THREAD]), visible)
                self.bridge._maintain_session(session)
                gc.collect()
                self.assertIsNone(previous[0]())
                self.assertIs(previous[1](), session.sync_timeline)
                self.assertIsNotNone(session.saved_view)
                self.assertIs(session.state, original_state)
                self.assertIs(session.history_state, saved)
                self.assertEqual((session.owner, session.revision), (original_owner, revision))
                self.assertEqual(self.bridge.activity([THREAD]), visible)
                self.assertIs(self.bridge.live[THREAD], session)
                follow.assert_not_called()
            # An ordinary owner patch applies while only the sync projection is retained.
            self.bridge._event({'method': 'thread-stream-state-changed', 'sourceClientId': original_owner,
                                'version': 11, 'params': {'conversationId': THREAD, 'hostId': self.bridge.native_host,
                                'change': {'type': 'patches', 'baseRevision': revision, 'revision': revision + 1,
                                           'patches': [{'op': 'replace', 'path': ['turns', 0, 'items', 0, 'text'],
                                                        'value': 'Updated tail'}]}}})
            self.assertEqual(session.revision, revision + 1)
            self.assertEqual(session.owner, original_owner)
            reopened = self.bridge.timeline_read(THREAD)
            self.assertEqual([r['text'] for r in reopened['rows']], ['Saved prefix', 'Updated tail'])
            self.assertNotEqual(reopened['epoch'], page['epoch'])
            synced = self.bridge.timeline_read(THREAD, 'sync', sync_mode='recent')
            self.assertEqual([r['text'] for r in session.sync_timeline.rows], ['Saved prefix', 'Updated tail'])
            self.assertTrue(synced)
            self.bridge._maintain_session(session)
            self.assertIsNotNone(session.saved_view)

    def test_last_ordinary_page_keeps_its_cursor_and_old_changes_recover(self):
        self.fixture.state['turns'] = [turn('a', 'First reply')]
        session = self.bridge.session(THREAD)
        first = self.bridge.timeline_read(THREAD)
        self.bridge.timeline_read(THREAD, 'sync', sync_mode='recent')
        old_sync = weakref.ref(session.sync_timeline)
        with session.condition:
            session.state['turns'].append(turn('b', 'New reply'))
            session.changed()
        latest = self.bridge.timeline_read(THREAD)
        with session.condition:
            self.assertTrue(session.condition.wait_for(lambda: not session.history_refreshing, 2))
        self.assertIn(first['sequence'], session.timeline.versions)
        self.bridge.list()
        self.bridge.activity([THREAD])
        session.touched = time.monotonic() - 301
        self.bridge._maintain_session(session)
        gc.collect()
        self.assertIsNone(old_sync())
        self.assertEqual(list(session.timeline.versions), [latest['sequence']])
        self.assertEqual(session.timeline.epoch, latest['epoch'])
        detail = self.bridge.timeline_read(THREAD, 'detail', cursor=latest['before'])
        self.assertEqual(detail['text'], 'First reply')
        reset = self.bridge.timeline_read(THREAD, 'changes', after=first['sequence'],
                                         epoch=first['epoch'], start=first['before'])
        self.assertTrue(reset['reset'])
        self.assertEqual([r['text'] for r in reset['rows']], ['First reply', 'New reply'])

    def test_recent_read_active_work_and_maintenance_in_flight_keep_views(self):
        for attrs, state in [
                ({'touched': time.monotonic()}, {}), ({'viewers': 1}, {}), ({'watched': True}, {}),
                ({'runtime': 'cli'}, {}), ({'runtime': 'cli-observer'}, {}), ({'origin': 'ide'}, {}),
                ({'connecting': True}, {}), ({'activating': True}, {}), ({'owner_probe_inflight': True}, {}),
                ({'history_refreshing': True}, {}), ({'notification_connecting': True}, {}),
                ({'approval_claims': {'claim'}}, {}), ({}, {'requests': [{'id': 'r', 'method': 'example'}]}),
                ({}, {'threadRuntimeStatus': {'type': 'active'}}), ({}, {'turns': [{'status': 'inProgress'}]}),
                ({}, {'threadGoal': {'status': 'active'}})]:
            with self.subTest(attrs=attrs, state=state):
                session = LiveSession(THREAD)
                session.touched = time.monotonic() - 301
                session.state = {**support.state(), **state}
                for key, value in attrs.items():
                    setattr(session, key, value)
                other = session.sync_timeline
                other.sequence = session.sequence
                session.release_idle_views()
                self.assertIs(session.sync_timeline, other)
        with session.sync_history_lock:
            session.state = support.state()
            session.release_idle_views()
        self.assertIs(session.sync_timeline, other)

    def test_read_started_after_maintenance_check_preserves_original_view(self):
        session = self.bridge.session(THREAD)
        self.bridge.timeline_read(THREAD, 'sync', sync_mode='recent')
        self.bridge.timeline_read(THREAD)
        self.bridge.list()
        self.bridge.activity([THREAD])
        original = session.sync_timeline
        release = session.release_idle_views
        session.touched = time.monotonic() - 301

        def reopen_before_release():
            self.bridge.timeline_read(THREAD)
            release()

        with patch.object(session, 'release_idle_views', side_effect=reopen_before_release) as attempted:
            self.bridge._maintain_session(session)
        attempted.assert_called_once_with()
        self.assertIs(session.sync_timeline, original)

    def test_follower_still_expires_when_sidebar_and_chat_are_both_closed(self):
        session = self.bridge.session(THREAD)
        self.bridge.list()
        self.bridge.activity([THREAD])
        session.touched = session.sidebar_touched = time.monotonic() - 301
        with patch.object(self.bridge.ipc, 'follow') as follow:
            self.bridge._maintain_session(session)
        self.assertNotIn(THREAD, self.bridge.live)
        follow.assert_called_once_with(THREAD, session.owner, False, host=self.bridge.native_host)

    def test_paused_queue_is_protected_even_if_no_entry_can_be_delivered(self):
        session = self.bridge.session(THREAD)
        self.bridge.timeline_read(THREAD, 'sync', sync_mode='recent')
        self.bridge.timeline_read(THREAD)
        other = session.sync_timeline
        self.bridge.list()
        self.bridge.activity([THREAD])
        session.touched = time.monotonic() - 301
        self.bridge.submissions[THREAD + ':paused'] = {'status': 'queued', 'cliRelease': True}
        with patch.object(self.bridge, '_settle_scope_queued'), patch.object(self.bridge, '_account_submissions', return_value=[]):
            self.bridge._maintain_session(session)
        self.assertIs(session.sync_timeline, other)
