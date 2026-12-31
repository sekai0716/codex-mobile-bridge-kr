"""An edit keeps only the prefix named by the new rollout's history_base."""
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from bridge.features.sessions.store import SessionStore

try:
    from compression import zstd
except ImportError:
    try:
        from backports import zstd
    except ImportError:
        zstd = None


class EditedHistoryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        directory = self.home / 'sessions'
        directory.mkdir()
        self.store = SessionStore(self.home)
        self.thread, child = str(uuid.uuid4()), str(uuid.uuid4())
        self.child = child
        self.root = directory / ('rollout-date-' + self.thread + '.jsonl')
        self.path = directory / ('rollout-date-' + self.thread + '_' + child + '.jsonl')
        header = {'type': 'session_meta', 'payload': {'id': self.thread, 'session_id': self.thread}}
        def turn(key):
            return [{'type': 'event_msg', 'payload': {'type': 'task_started', 'turn_id': key}},
                    {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user',
                     'content': [{'type': 'text', 'text': key}]}}]
        def lines(records):
            return b''.join(json.dumps(record).encode() + b'\n' for record in records)
        prefix = lines([header, *turn('earlier'), *turn('keep')])
        self.cut = len(prefix)
        self.root.write_bytes(prefix + lines(turn('replaced')))
        header['payload']['history_base'] = {'thread_id': self.thread, 'end_byte_offset': self.cut,
                                             'end_ordinal_exclusive': 5}
        self.path.write_bytes(lines([header, *turn('edited')]))
        self.meta = {'rollout_path': str(self.path), 'cwd': '/test'}
        self.store.get = lambda _: self.meta

    def test_rollout_backfill_stops_at_the_edit_boundary(self):
        for count, expected in ((1, ['edited']), (2, ['keep', 'edited']), (8, ['earlier', 'keep', 'edited'])):
            snapshot = self.store.history(self.thread, turn_limit=count)
            self.assertEqual([t['turnId'] for t in snapshot['turns']], expected)
            self.assertEqual(snapshot['turnsPagination']['hasLoadedOldest'], count == 8)

    def test_header_and_previous_segment_must_match_the_pinned_files(self):
        alternate = self.home / 'other.jsonl'
        alternate.write_bytes(self.root.read_bytes().replace(b'keep', b'fake'))
        original = Path.open
        header = self.store._segment_header
        parent = self.store._parent_rollout

        def different_header(path, *args):
            with patch.object(Path, 'open', lambda _, *a, **kw: original(alternate, *a, **kw)):
                return header(path, *args)

        saved = self.home / 'saved.jsonl'

        def different_parent(*args):
            source = parent(*args)
            self.root.rename(saved)
            alternate.rename(self.root)
            return source

        for name, replacement in (('_segment_header', different_header), ('_parent_rollout', different_parent)):
            for limit in (None, 2, 'transfer'):
                with self.subTest(name=name, limit=limit):
                    self.store.history_cache.clear()
                    try:
                        with patch.object(self.store, name, replacement), self.assertRaises(OSError):
                            if limit == 'transfer':
                                self.store.transfer_snapshot(self.thread)
                            else:
                                self.store.history(self.thread, turn_limit=limit)
                    finally:
                        if saved.exists():
                            self.root.rename(alternate)
                            saved.rename(self.root)
                    self.assertFalse(self.store.history_cache)
                    result = self.store.history(self.thread)
                    self.assertEqual([row['turnId'] for row in result['turns']], ['earlier', 'keep', 'edited'])

    def test_missing_or_changed_parent_does_not_freeze_the_edited_window(self):
        saved = self.home / 'archived.jsonl'
        self.root.rename(saved)
        partial = self.store.history(self.thread)
        self.assertFalse(partial['turnsPagination']['hasLoadedOldest'])
        saved.rename(self.root)
        self.assertEqual([row['turnId'] for row in self.store.history(self.thread)['turns']], ['earlier', 'keep', 'edited'])
        other = self.home / 'replacement.jsonl'
        other.write_bytes(self.root.read_bytes().replace(b'keep', b'next'))
        other.replace(self.root)
        self.assertEqual([row['turnId'] for row in self.store.history(self.thread)['turns']], ['earlier', 'next', 'edited'])

    def test_replaced_parent_after_decode_cannot_be_returned_with_a_valid_leaf(self):
        decode = self.store._decode_history
        original = self.root.read_bytes()
        for large in (False, True):
            with self.subTest(large=large):
                self.store.history_cache.clear()
                self.root.write_bytes(original)
                if large:
                    with self.path.open('ab') as stream:
                        stream.write(b' ' * (4 * 1024 * 1024) + b'\n')
                def replace(*args, **kwargs):
                    result = decode(*args, **kwargs)
                    other = self.home / 'other.jsonl'
                    other.write_bytes(original.replace(b'keep', b'next'))
                    other.replace(self.root)
                    return result
                with patch.object(self.store, '_decode_history', replace), self.assertRaises(OSError):
                    self.store.history(self.thread)
                self.assertFalse(self.store.history_cache)
                self.assertEqual([turn['turnId'] for turn in self.store.history(self.thread)['turns']],
                                 ['earlier', 'next', 'edited'])

    def test_unavailable_parent_stops_this_read_even_while_new_events_arrive(self):
        from bridge.app.service import Bridge, LiveSession

        bridge = Bridge.__new__(Bridge)
        bridge.store, bridge.host = self.store, 'local'
        archive = self.home / 'missing.jsonl'
        read = self.store.history
        for mode, options in [('body', {'key': 'old'}), ('process', {'key': 'old'}),
                              ('older', {'before': 'old'}), ('range', {'start': 'old', 'end': 'other'})]:
            with self.subTest(mode=mode):
                session = LiveSession(self.thread)
                self.root.rename(archive)
                limits = []

                def growing(*args, **kwargs):
                    limits.append(kwargs['turn_limit'])
                    self.assertLessEqual(len(limits), 3, 'repeatedly scanning the same unavailable prefix')
                    with self.path.open('ab') as stream:
                        stream.write(b'{"type":"event_msg","payload":{"type":"token_count"}}\n')
                    return read(*args, **kwargs)

                try:
                    with patch.object(self.store, 'history', side_effect=growing):
                        _, partial, _, _ = bridge._sync_history_source(session, mode, options)
                    self.assertEqual(limits, [2])
                    self.assertFalse(partial['historyComplete'])
                    self.assertEqual([row['id'] for row in partial['turns']], ['edited'])
                finally:
                    archive.rename(self.root)
                _, restored, _, _ = bridge._sync_history_source(session, mode, options)
                self.assertTrue(restored['historyComplete'])
                self.assertEqual([row['id'] for row in restored['turns']], ['earlier', 'keep', 'edited'])

    def test_complete_saved_source_stops_expanding_until_the_partial_owner_has_a_matching_edge(self):
        from bridge.app.service import Bridge, LiveSession

        bridge = Bridge.__new__(Bridge)
        bridge.store, bridge.host = self.store, 'local'
        bridge._check_desktop_snapshot = lambda *_: None
        bridge._access = lambda *_: {}
        owner = {'id': 'tool', 'type': 'commandExecution', 'command': 'check'}
        question = {'type': 'userMessage', 'id': 'q', 'content': [{'type': 'text', 'text': 'original'}]}
        for source in ('native-index', 'rollout'):
            for mode, options in [('recent', {}), ('body', {'key': 'old'}), ('process', {'key': 'old'}),
                                  ('older', {'before': 'old'}), ('range', {'start': 'old', 'end': 'other'})]:
                with self.subTest(mode=mode, source=source):
                    session = LiveSession(self.thread)
                    session.connected, session.owner = True, 'desktop-agent'
                    session.state = {'id': self.thread, 'turnsPagination': {'hasLoadedOldest': False},
                                     'turns': [{'turnId': 'edited', 'status': 'inProgress', 'items': [owner],
                                                'itemsPagination': {'hasLoadedOldest': False}}]}
                    reads = []
                    matched = False
                    def revision(_):
                        return [1, 2, len(reads) + 10, 1, 1]
                    def read(sid, **kw):
                        reads.append(kw)
                        self.assertLessEqual(len(reads), 3, 'expanding past the start of the complete saved source')
                        return {'id': sid, '_historyRevision': revision(sid), 'historyReadSource': source,
                                'turnsPagination': {'hasLoadedOldest': True},
                                'turns': [{'turnId': 'edited', 'status': 'inProgress',
                                           'items': [question, owner if matched else {**owner, 'id': 'other'}]}]}
                    with (patch.object(self.store, 'history_revision', side_effect=revision),
                          patch.object(self.store, 'history', side_effect=read)):
                        _, partial, _, _ = bridge._sync_history_source(session, mode, options)
                        self.assertEqual(len(reads), 1)
                        self.assertFalse(partial['turns'][0]['itemsComplete'])
                        matched = True
                        reads.append('tick')
                        _, recovered, _, _ = bridge._sync_history_source(session, mode, options)
                        self.assertEqual(len(reads), 3)
                        self.assertEqual([r['id'] for r in recovered['turns'][0]['messages']], ['q', 'tool'])

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Requires a file change clock independent of mtime')
    def test_same_length_parent_rewrite_with_restored_mtime_invalidates_pinned_reads(self):
        original = self.root.stat()
        snapshot = self.store.transfer_snapshot(self.thread)
        read_tail = self.store._history_tail

        def rewrite_after_pin(*args):
            result = read_tail(*args)
            time.sleep(0.02)
            self.root.write_bytes(self.root.read_bytes().replace(b'keep', b'next'))
            os.utime(self.root, ns=(original.st_atime_ns, original.st_mtime_ns))
            self.assertNotEqual(self.root.stat().st_ctime_ns, original.st_ctime_ns)
            return result

        with self.subTest(read='history'), patch.object(self.store, '_history_tail', rewrite_after_pin):
            with self.assertRaises(ValueError):
                self.store.history(self.thread)
        with self.subTest(read='transfer'), self.assertRaises(ValueError):
            self.store.transfer_page(self.thread, snapshot['meta'], snapshot['segments'][0])
        fresh = self.store.history(self.thread)
        self.assertEqual([t['turnId'] for t in fresh['turns']], ['earlier', 'next', 'edited'])

    def test_transfer_preserves_pinned_end_after_append_and_accepts_previous_format(self):
        snapshot = self.store.transfer_snapshot(self.thread)
        segment = snapshot['segments'][0]
        legacy = [*segment[:5], segment[-1]]
        with self.root.open('ab') as stream:
            stream.write(b'{}\n')
        for entry in (segment, legacy):
            with self.subTest(fields=len(entry)):
                page = self.store.transfer_page(self.thread, snapshot['meta'], entry)
                self.assertEqual(page['next'], self.cut)
                self.assertEqual([t['turnId'] for t in page['state']['turns']], ['earlier', 'keep'])

    def _create_index(self):
        db = sqlite3.connect(self.home / 'thread_history_1.sqlite')
        self.addCleanup(db.close)
        db.executescript('''
            CREATE TABLE thread_items(thread_id,turn_id,rollout_ordinal,updated_at_ordinal,item_json);
            CREATE TABLE thread_turns(thread_id,turn_id,status,error_json,started_at,first_user_item_id,
                                      rollout_ordinal,rollout_byte_offset);
            CREATE TABLE thread_history_projection_state(thread_id,next_rollout_byte_offset);
        ''')
        with db:
            for key, size in ((self.child, self.path.stat().st_size), (self.thread, self.root.stat().st_size)):
                db.execute('INSERT INTO thread_history_projection_state VALUES(?,?)', (key, size))
            for key, turn, ordinal in ((self.thread,'earlier',1),(self.thread,'keep',3),
                                       (self.thread,'replaced',5),(self.child,'edited',6)):
                item = {'id': turn, 'type': 'userMessage', 'content': [{'type':'text','text':turn}]}
                db.execute('INSERT INTO thread_items VALUES(?,?,?,?,?)', (key,turn,ordinal,ordinal,json.dumps(item)))
                db.execute('INSERT INTO thread_turns VALUES(?,?,?,?,?,?,?,?)',
                           (key,turn,'completed',None,1,turn,ordinal,self.cut if turn=='replaced' else 0))
        return db

    def test_parent_label_does_not_leak_into_child_cache_after_replacement(self):
        self._create_index()
        original = self.root.read_bytes()
        rows = original.splitlines(keepends=True)
        context = b'{"type":"turn_context","payload":{"turn_id":"earlier","model":"before","effort":"high"}}'
        rows[2] = context.ljust(len(rows[2]) - 1) + b'\n'
        self.root.write_bytes(b''.join(rows))
        self.assertEqual(self.root.stat().st_size, len(original))

        def check_label(expected):
            result = self.store.history(self.thread, item_limit=5)
            self.assertEqual(result['historyReadSource'], 'native-index')
            for window in (result, result['_historyMetadata']):
                self.assertEqual(window['turns'][0]['_recordedReplyLabel'], expected)

        check_label({'model': 'before', 'effort': 'high'})
        other = self.home / 'replacement.jsonl'
        other.write_bytes(original)
        other.replace(self.root)
        check_label({})

    def test_index_backfill_uses_physical_keys_and_excludes_the_replaced_turn(self):
        db = self._create_index()
        for size in (2, 5):
            result = self.store.history(self.thread, turn_limit=1, item_limit=size)
            self.assertEqual(result['historyReadSource'], 'native-index')
            self.assertEqual([t['turnId'] for t in result['turns']], ['earlier','keep','edited'][-size:])
            self.assertEqual(result['turnsPagination']['hasLoadedOldest'], size == 5)
        # An unrelated or stale projection cannot supply the retained prefix.
        with db:
            db.execute("UPDATE thread_turns SET rollout_byte_offset=1 WHERE turn_id='replaced'")
        result = self.store.history(self.thread, turn_limit=2, item_limit=2)
        self.assertNotIn('historyReadSource', result)
        self.assertEqual([t['turnId'] for t in result['turns']], ['keep', 'edited'])

    @unittest.skipUnless(zstd, 'Optional desktop Zstandard support')
    def test_compressed_history_does_not_rewind_on_missing_turn_context(self):
        db = self._create_index()
        records = self.root.read_bytes().splitlines(keepends=True)
        records[2] = b'{"type":"large","text":"' + b'x' * (3 * 1024 * 1024) + b'"}\n'
        records[4] = b'{"type":"turn_context","payload":{"turn_id":"keep","model":"kept"}}\n'
        cut = len(b''.join(records[:5]))
        self.root.with_suffix('.jsonl.zst').write_bytes(zstd.compress(b''.join(records)))
        self.root.unlink()
        child = self.path.read_bytes().splitlines(keepends=True)
        header = json.loads(child[0])
        header['payload']['history_base']['end_byte_offset'] = cut
        self.path.write_bytes(json.dumps(header).encode() + b'\n' + b''.join(child[1:]))
        with db:
            db.execute("UPDATE thread_turns SET rollout_byte_offset=? WHERE turn_id='keep'",
                       (len(b''.join(records[:3])),))
            db.execute("UPDATE thread_turns SET rollout_byte_offset=? WHERE turn_id='replaced'", (cut,))
            db.execute('UPDATE thread_history_projection_state SET next_rollout_byte_offset=? WHERE thread_id=?',
                       (self.path.stat().st_size, self.child))
        seek, readline = zstd.ZstdFile.seek, zstd.ZstdFile.readline
        rewinds, lengths = [], []
        def checked_seek(stream, offset, *args):
            if offset < stream.tell():
                rewinds.append((stream.tell(), offset))
            return seek(stream, offset, *args)
        def checked_readline(stream, *args):
            line = readline(stream, *args)
            lengths.append(len(line))
            return line
        with patch.object(zstd.ZstdFile, 'seek', checked_seek), patch.object(zstd.ZstdFile, 'readline', checked_readline):
            result = self.store.history(self.thread, item_limit=50)
        self.assertEqual(result['turns'][1]['_recordedReplyLabel']['model'], 'kept')
        self.assertEqual(rewinds, [])
        self.assertLessEqual(max(lengths), 1024 * 1024)

    @unittest.skipUnless(zstd, 'Optional desktop Zstandard support')
    def test_compressed_intermediate_segment_respects_both_edit_boundaries(self):
        db = self._create_index()
        original = self.root.read_bytes()
        self.root.with_suffix('.jsonl.zst').write_bytes(zstd.compress(original))
        self.root.unlink()
        prefix = self.path.read_bytes()
        parent = self.path.with_suffix('.jsonl.zst')
        parent.write_bytes(zstd.compress(prefix+b'{"type":"event_msg","payload":{"type":"task_started"}}\n'))
        self.path.unlink()
        leaf = str(uuid.uuid4())
        self.path = self.path.with_name(f'rollout-date-{self.thread}_{leaf}.jsonl')
        self.path.write_text(json.dumps({'type': 'session_meta', 'payload': {'id': self.thread, 'history_base': {
            'thread_id': self.child, 'end_byte_offset': len(prefix), 'end_ordinal_exclusive': 8}}})+'\n')
        self.meta['rollout_path'] = str(self.path)
        with db:
            db.execute('INSERT INTO thread_history_projection_state VALUES(?,?)',(leaf, self.path.stat().st_size))
            for key, turn, order, offset in [(self.child, 'discard', 8, len(prefix)), (leaf, 'latest', 10, 0)]:
                item = {'id': turn, 'type': 'agentMessage', 'text': turn}
                db.execute('INSERT INTO thread_items VALUES(?,?,?,?,?)', (key, turn, order, order, json.dumps(item)))
                db.execute('INSERT INTO thread_turns VALUES(?,?,?,?,?,?,?,?)',
                           (key, turn, 'completed', None, 1, turn, order, offset))
        def read():
            return self.store.history(self.thread, turn_limit=5, item_limit=50)
        result = read()
        self.assertEqual(result.get('historyReadSource'), 'native-index')
        self.assertEqual([t['turnId'] for t in result['turns']], ['earlier','keep','edited','latest'])
        self.assertTrue(result['turnsPagination']['hasLoadedOldest'])
        from bridge.features.sessions.store import _segment_labels
        with patch('bridge.features.sessions.store._segment_labels', wraps=_segment_labels) as labels:
            self.assertEqual(read()['turns'], result['turns'])
            self.assertFalse(any(call.kwargs['compressed'] for call in labels.call_args_list))
        # A compressed filename alone does not authorize a different chat or a truncated prefix.
        for invalid in (b'broken', zstd.compress(prefix[:-5]), zstd.compress(prefix.replace(
                self.thread.encode(), str(uuid.uuid4()).encode()))):
            with self.subTest(size=len(invalid)):
                parent.write_bytes(invalid)
                partial = read()
                self.assertFalse(partial['turnsPagination']['hasLoadedOldest'])
                self.assertNotIn('edited', [t['turnId'] for t in partial['turns']])
