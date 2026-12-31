import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from bridge.features.sessions.store import SessionStore


THREAD = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
SEGMENT = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'
OLD_RECEIPT = 'cccccccc-cccc-4ccc-8ccc-cccccccccccc'
EDIT_RECEIPT = 'dddddddd-dddd-4ddd-8ddd-dddddddddddd'


def record(kind, timestamp=None, **payload):
    value = {'type': kind, 'payload': payload}
    if timestamp:
        value['timestamp'] = timestamp
    return value


def event(kind, **fields):
    return record('event_msg', type=kind, thread_id=THREAD, **fields)


def rollback(count):
    return record('event_msg', type='thread_rolled_back', num_turns=count)


def turn(turn_id, text, *, stamp=None, citation=None, receipt=None):
    return [
        event('task_started', turn_id=turn_id),
        record('response_item', stamp, type='message', role='user', id='question', content=[
            {'type': 'input_text', 'text': text}, {'type': 'input_image', 'image_url': f'file:///fixture/{text}.png'},
        ]),
        *([event('item_completed', turn_id=turn_id,
                 item={'type': 'UserMessage', 'id': 'question', 'client_id': receipt})] if receipt else []),
        record('response_item', stamp, type='message', role='assistant', id='answer', phase='final_answer',
               content=[{'type': 'output_text', 'text': f'Answer {text}'}]),
        event('item_completed', turn_id=turn_id,
              item={'type': 'AgentMessage', 'id': 'answer', 'memoryCitation': citation}),
        event('task_complete', turn_id=turn_id),
    ]


def jsonl(records):
    return b''.join(json.dumps(row).encode() + b'\n' for row in records)


class RawEditedHistoryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        (self.home / 'sessions').mkdir()
        self.path = self.home / 'sessions' / f'rollout-2026-01-01T00-00-00-{THREAD}.jsonl'
        self.store = SessionStore(self.home)

    def metadata(self, path=None):
        return patch.object(self.store, 'get',
                            return_value={'id': THREAD, 'cwd': '/fixture', 'rollout_path': str(path or self.path)})

    def test_saved_opening_and_question_share_native_keys_with_the_live_turn(self):
        prompt = record('response_item', type='message', role='user', id='response-id',
                        content=[{'type': 'input_text', 'text': 'Start'}])
        user = {'type': 'UserMessage', 'id': 'native-id', 'client_id': OLD_RECEIPT,
                'content': [{'type': 'text', 'text': 'Start'}]}
        question = {'type': 'AgentMessage', 'id': 'ask', 'phase': 'final_answer',
                    'questions': [{'question': 'Which?'}], 'content': [{'type': 'Text', 'text': 'Which?'}]}
        records = [event('task_started', turn_id='a'), prompt,
                   event('item_completed', turn_id='a', completed_at_ms=1234567890000, item=user),
                   record('response_item', type='function_call', name='request_user_input_async', call_id='ask'),
                   event('item_completed', turn_id='a', item=question),
                   record('event_msg', type='item_completed', turn_id='a', item={**question, 'id': 'other'}, thread_id=SEGMENT),
                   record('response_item', type='message', id='final', role='assistant', phase='final_answer',
                          content=[{'type': 'output_text', 'text': 'Done'}])]
        self.path.write_bytes(jsonl(records))
        with self.metadata():
            state = self.store.history(THREAD)
        items = state['turns'][0]['items']
        self.assertEqual([row['id'] for row in items], ['native-id', 'ask', 'final'])
        self.assertEqual(items[0]['client_id'], OLD_RECEIPT)
        self.assertEqual(items[0]['timestamp'], 1234567890000)
        self.assertEqual(items[0]['content'], prompt['payload']['content'])
        self.assertEqual((items[1]['type'], items[1]['phase'], items[1]['text']),
                         ('agentMessage', 'final_answer', 'Which?'))
        self.assertEqual(state['requests'], [])

    def test_question_survives_a_blank_response_in_either_record_order(self):
        question = event('item_completed', turn_id='a', item={'type': 'AgentMessage', 'id': 'ask',
                         'questions': [{'title': 'Which?'}], 'phase': 'final_answer',
                         'content': [{'type': 'Text', 'text': 'Which?'}]})
        for text in ('', 'Updated'):
            response = record('response_item', type='message', id='ask', role='assistant',
                              content=[{'type': 'output_text', 'text': text}])
            blank = record('response_item', type='agent_message', id='ask', text='')
            for pair in ([response, question], [question, response], [question, question, response],
                         [question, blank, response], [response, question, blank, question],
                         [response, blank, question], [response, response, question]):
                with self.subTest(text=text, order=[row['payload']['type'] for row in pair]):
                    state = SessionStore._decode_history(THREAD, {'cwd': '/fixture'},
                                                         [event('task_started', turn_id='a'), *pair], True)
                    self.assertEqual([(row['text'], row['phase']) for row in state['turns'][0]['items']],
                                     [(text or 'Which?', 'final_answer')])

    def test_repeated_question_id_is_scoped_to_its_turn_and_preserves_other_replies(self):
        answer = record('response_item', type='agent_message', id='same', text='Progress', phase='commentary')
        question = event('item_completed', turn_id='a', item={'type': 'AgentMessage', 'id': 'same',
                         'questions': [{'title': 'Which?'}], 'phase': 'final_answer',
                         'content': [{'type': 'Text', 'text': 'Which?'}]})
        records = [event('task_started', turn_id='a'), question, question, event('task_started', turn_id='b'),
                   answer, answer, record('response_item', type='agent_message', text='Progress')]
        state = SessionStore._decode_history(THREAD, {'cwd': '/fixture'}, records, True)
        self.assertEqual([[item['text'] for item in turn['items']] for turn in state['turns']],
                         [['Which?'], ['Progress', 'Progress', 'Progress']])

    def test_unrelated_completions_cannot_rekey_a_saved_input(self):
        user = {'type': 'UserMessage', 'id': 'native', 'client_id': OLD_RECEIPT,
                'content': [{'type': 'text', 'text': 'Same'}]}
        prompt = record('response_item', type='message', role='user', id='original',
                        content=[{'type': 'input_text', 'text': 'Same'}])
        for followup in ([event('item_completed', turn_id='b', item=user)],
                         [record('event_msg', type='item_completed', turn_id='a', item=user, thread_id=SEGMENT)],
                         [event('item_completed', turn_id='a', item={**user, 'content': []})],
                         [event('item_completed', turn_id='a', item={**user, 'content': [
                             *user['content'], {'type': 'image', 'url': 'file:///fixture/other.png'}]})],
                         [event('token_count'), event('item_completed', turn_id='a', item=user)]):
            with self.subTest(followup=followup):
                state = SessionStore._decode_history(THREAD, {'cwd': '/fixture'},
                                                     [event('task_started', turn_id='a'), prompt, *followup], True)
                first = state['turns'][0]['items'][0]
                self.assertEqual(first['id'], 'original')
                self.assertNotIn('client_id', first)

    def test_raw_rollback_replaces_only_its_suffix_in_full_and_bounded_history(self):
        old_stamp, new_stamp = '2026-01-01T01:00:00Z', '2026-01-01T02:00:00Z'
        self.path.write_bytes(jsonl([
            *turn('first', 'first'), *turn('prior', 'prior'),
            *turn('edited-turn', 'old', stamp=old_stamp, citation={'path': '/fixture/old'}, receipt=OLD_RECEIPT),
            rollback(1),
            *turn('edited-turn', 'edited', stamp=new_stamp, receipt=EDIT_RECEIPT),
        ]))
        with self.metadata():
            full, recent = self.store.history(THREAD), self.store.history(THREAD, turn_limit=2)
            evidence = self.store.live_rollout_activity(THREAD, full['_historyRevision'])
        self.assertEqual([value['turnId'] for value in full['turns']], ['first', 'prior', 'edited-turn'])
        self.assertEqual(recent['turns'], full['turns'][-2:])
        self.assertFalse(recent['turnsPagination']['hasLoadedOldest'])
        prior, replacement = recent['turns']
        self.assertEqual(prior['items'][0]['content'][1]['image_url'], 'file:///fixture/prior.png')
        self.assertEqual(replacement['items'][0]['content'][1]['image_url'], 'file:///fixture/edited.png')
        self.assertEqual(replacement['items'][1]['text'], 'Answer edited')
        self.assertEqual(replacement['items'][1]['timestamp'], new_stamp)
        self.assertNotIn('memoryCitation', replacement['items'][1])
        self.assertEqual(list(evidence), ['first', 'prior', 'edited-turn'])
        self.assertEqual(evidence['edited-turn']['userMessages'], {'question': EDIT_RECEIPT})
        self.assertEqual(full['persistedUserMessageIds'], [OLD_RECEIPT, EDIT_RECEIPT])

    def test_raw_reader_repins_one_leaf_revision_without_mixing_old_and_new_records(self):
        from bridge.features.sessions import store as storage
        for phase in ('header', 'body', 'end'):
            with self.subTest(phase=phase), self.metadata():
                self.store.history_cache.clear()
                old, new = jsonl(turn('first', 'alpha')), jsonl(turn('first', 'bravo'))
                self.assertEqual(len(old), len(new))
                self.path.write_bytes(old)
                original = self.path.stat()
                def publish():
                    self.path.write_bytes(new)
                    os.utime(self.path, ns=(original.st_atime_ns, original.st_mtime_ns + 2_000_000_000))

                header = self.store._segment_header
                history_lines = storage._history_lines
                revisions = []
                def read_header(path, stamp):
                    revisions.append(stamp)
                    if len(revisions) == 1 and phase == 'header':
                        publish()
                    return header(path, stamp)

                def read_lines(segments):
                    if len(revisions) == 1 and phase == 'body':
                        publish()
                    for index, line in enumerate(history_lines(segments)):
                        yield line
                        if not index and len(revisions) == 1 and phase == 'end':
                            publish()

                with patch.object(self.store, '_segment_header', read_header), patch.object(storage, '_history_lines', read_lines):
                    current = self.store.history(THREAD)
                self.assertEqual(len(revisions), 2)
                self.assertEqual(current['_historyRevision'], self.store.history_revision(THREAD))
                self.assertIn('bravo', str(current['turns']))
                self.assertNotIn('alpha', str(current['turns']))
                self.assertEqual(self.store.history(THREAD)['turns'], current['turns'])

    def test_raw_cache_copy_rechecks_the_timestamp_before_display(self):
        from bridge.features.sessions import store as storage
        original = storage.copy.deepcopy
        self.path.write_bytes(jsonl(turn('first', 'alpha')))
        with self.metadata():
            self.store.history(THREAD)
            stamp = self.path.stat()
            def publish(*args, **kwargs):
                result = original(*args, **kwargs)
                if self.path.stat().st_mtime_ns == stamp.st_mtime_ns:
                    self.path.write_bytes(jsonl(turn('first', 'bravo')))
                    os.utime(self.path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 2_000_000_000))
                return result
            with patch.object(storage.copy, 'deepcopy', publish):
                page = self.store.history(THREAD)
            self.assertIn('bravo', str(page['turns']))
            self.assertNotIn('alpha', str(page['turns']))
            self.assertEqual(page['_historyRevision'], self.store.history_revision(THREAD))

    def test_raw_reader_rejects_replaced_leaf_after_decode_or_cache_copy(self):
        from bridge.features.sessions import store as storage
        decode, clone = self.store._decode_history, storage.copy.deepcopy
        for stage in ('decoded', 'cached'):
            with self.subTest(stage=stage), self.metadata():
                self.store.history_cache.clear()
                self.path.write_bytes(jsonl(turn('first', 'original')))
                if stage == 'cached':
                    self.store.history(THREAD)
                def swap(*args, **kwargs):
                    value = (decode if stage == 'decoded' else clone)(*args, **kwargs)
                    newer = self.home / 'replacement.jsonl'
                    newer.write_bytes(jsonl(turn('other', 'new text')))
                    newer.replace(self.path)
                    return value

                target = (self.store, '_decode_history') if stage == 'decoded' else (storage.copy, 'deepcopy')
                with patch.object(*target, swap), self.assertRaises(OSError):
                    self.store.history(THREAD)
                self.assertEqual([t['turnId'] for t in self.store.history(THREAD)['turns']], ['other'])

    def test_truncation_during_first_or_repeated_pin_never_publishes_a_complete_empty_window(self):
        header, tail = self.store._segment_header, self.store._history_tail
        for truncate_at in (1, 2):
            with self.subTest(truncate_at=truncate_at), self.metadata():
                self.store.history_cache.clear()
                self.path.write_bytes(jsonl(turn('first', 'original')))
                calls = []
                def truncate(path, *args):
                    calls.append(path)
                    if len(calls) == truncate_at:
                        path.write_bytes(b'')
                    return tail(path, *args)

                def touch(path, stamp):
                    if truncate_at == 2 and len(calls) == 1:
                        os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 2_000_000_000))
                    return header(path, stamp)

                with patch.object(self.store, '_history_tail', truncate), patch.object(self.store, '_segment_header', touch):
                    with self.assertRaises(OSError):
                        self.store.history(THREAD)
                self.assertEqual(len(calls), truncate_at)
                self.assertFalse(self.store.history_cache)

    def test_append_before_pinning_caches_the_file_version_actually_read(self):
        self.path.write_bytes(jsonl(turn('first', 'original')))
        read = self.store._history_tail

        def append(path, *args):
            with path.open('ab') as stream:
                stream.write(jsonl(turn('later', 'appended')))
            return read(path, *args)

        with self.metadata():
            with patch.object(self.store, '_history_tail', append):
                current = self.store.history(THREAD)
            self.assertEqual([row['turnId'] for row in current['turns']], ['first', 'later'])
            self.assertEqual(current['_historyRevision'], self.store.history_revision(THREAD))
            with patch.object(self.store, '_history_tail', side_effect=AssertionError('lost pinned revision')):
                self.assertEqual(self.store.history(THREAD)['turns'], current['turns'])

    def test_temporarily_swapped_directory_cannot_seed_the_original_cache(self):
        self.path.write_bytes(jsonl(turn('first', 'original')))
        directory = self.path.parent
        saved = self.home / 'saved'
        temporary = self.home / 'alternate'
        temporary.mkdir()
        (temporary / self.path.name).write_bytes(jsonl(turn('other', 'replaced')))
        read = self.store._history_tail

        def switch(*args):
            directory.rename(saved)
            temporary.rename(directory)
            return read(*args)

        with self.metadata():
            for limit in (None, 1):
                with self.subTest(limit=limit):
                    try:
                        with patch.object(self.store, '_history_tail', switch), self.assertRaises(OSError):
                            self.store.history(THREAD, turn_limit=limit)
                    finally:
                        if saved.exists():
                            directory.rename(temporary)
                            saved.rename(directory)
                    current = self.store.history(THREAD, turn_limit=limit)
                    self.assertEqual([row['turnId'] for row in current['turns']], ['first'])
                    self.assertEqual(current['_historyRevision'], self.store.history_revision(THREAD))

    def test_windows_edited_history_and_live_tail_use_the_same_revision(self):
        self.path.write_bytes(jsonl([
            *turn('first', 'first'), *turn('edit', 'old'), rollback(1),
            *turn('edit', 'new', receipt=EDIT_RECEIPT),
        ]))
        with self.metadata(), patch('bridge.features.sessions.store.sys.platform', 'win32'):
            revision = self.store.history_revision(THREAD)
            device, inode, size, mtime, created = revision
            handle = SimpleNamespace(st_dev=device, st_ino=inode, st_size=size, st_mtime_ns=mtime,
                                     st_ctime_ns=created + 100, st_birthtime_ns=created)
            with patch('bridge.features.sessions.store.os.fstat', return_value=handle):
                for limit in (None, 1):
                    with self.subTest(limit=limit):
                        history = self.store.history(THREAD, turn_limit=limit)
                        self.assertEqual(history['turns'][-1]['items'][1]['text'], 'Answer new')
                        evidence = self.store.live_rollout_activity(THREAD, history['_historyRevision'])
                        self.assertIsNotNone(evidence)
                        self.assertEqual(evidence['edit']['userMessages'], {'question': EDIT_RECEIPT})
                        self.assertEqual(history['_historyRevision'], revision)
                        self.assertEqual(self.store.history(THREAD, turn_limit=limit)['_historyRevision'], revision)

    def test_live_tail_windows_handle_change_time_can_differ_from_path_creation_time(self):
        self.path.write_bytes(jsonl(turn('latest', 'new')))
        with self.metadata(), patch('bridge.features.sessions.store.sys.platform', 'win32'):
            revision = self.store.history_revision(THREAD)
            device, inode, size, mtime, created = revision
            handle = SimpleNamespace(st_dev=device, st_ino=inode, st_size=size, st_mtime_ns=mtime,
                                     st_ctime_ns=created + 100, st_birthtime_ns=created)
            with patch('bridge.features.sessions.store.os.fstat', return_value=handle):
                with patch('bridge.features.sessions.store.sys.platform', 'linux'):
                    self.assertIsNone(self.store.live_rollout_activity(THREAD, revision))
                self.assertEqual(list(self.store.live_rollout_activity(THREAD, revision)), ['latest'])
                for field in ('st_dev', 'st_ino', 'st_size', 'st_mtime_ns', 'st_birthtime_ns'):
                    with self.subTest(field=field), patch.object(handle, field, getattr(handle, field) + 1):
                        self.assertIsNone(self.store.live_rollout_activity(THREAD, revision))
                # A matching change time cannot hide a different creation time.
                with patch.object(handle, 'st_ctime_ns', created), patch.object(handle, 'st_birthtime_ns', created + 1):
                    self.assertIsNone(self.store.live_rollout_activity(THREAD, revision))
                # Older Python releases expose creation time only as ctime.
                del handle.st_birthtime_ns
                self.assertIsNone(self.store.live_rollout_activity(THREAD, revision))
                with patch.object(handle, 'st_ctime_ns', created):
                    self.assertEqual(list(self.store.live_rollout_activity(THREAD, revision)), ['latest'])
                    # The pathname must still match after reading through the pinned handle.
                    self.path.write_bytes(jsonl(turn('later', 'changed contents')))
                    self.assertIsNone(self.store.live_rollout_activity(THREAD, revision))

    def test_clipped_rollback_evidence_never_reintroduces_an_unseen_start(self):
        previous = turn('original', 'old')
        boundary = [
            rollback(2),
            event('item_completed', turn_id='original', item={'type': 'UserMessage', 'id': 'stale'}),
            *turn('replacement', 'edited'),
        ]
        tail = jsonl([*previous[-2:], *boundary])
        self.path.write_bytes(jsonl(previous[:-2]) + tail)
        with (self.metadata(), patch('bridge.features.sessions.store.LIVE_ROLLOUT_BYTES', len(tail))):
            revision = self.store.history_revision(THREAD)
            evidence = self.store.live_rollout_activity(THREAD, revision)
        self.assertEqual(list(evidence), ['replacement'])

    def test_paginated_revert_keeps_the_exact_physical_prefix(self):
        inherited = [record('session_meta', id=THREAD), *turn('prior', 'prior'),
                     *turn('earlier-original', 'earlier old'), rollback(1)]
        prior = jsonl(inherited)
        self.path.write_bytes(prior + jsonl(turn('original', 'old')))
        new = self.home / 'sessions' / f'rollout-2026-01-01T00-00-01-{THREAD}_{SEGMENT}.jsonl'
        new.write_bytes(jsonl([
            record('session_meta', id=THREAD, history_base={
                'thread_id': THREAD, 'end_byte_offset': len(prior), 'end_ordinal_exclusive': len(inherited),
            }),
            *turn('replacement', 'edited'),
        ]))
        with self.metadata(new):
            view = self.store.history(THREAD)
        self.assertEqual([value['turnId'] for value in view['turns']], ['prior', 'replacement'])

    def test_bounded_rollback_can_cross_into_a_pinned_parent(self):
        inherited = [record('session_meta', id=THREAD), *turn('prior', 'prior'), *turn('original', 'old')]
        prefix = jsonl(inherited)
        self.path.write_bytes(prefix)
        new = self.home / 'sessions' / f'rollout-2026-01-01T00-00-01-{THREAD}_{SEGMENT}.jsonl'
        new.write_bytes(jsonl([
            record('session_meta', id=THREAD, history_base={
                'thread_id': THREAD, 'end_byte_offset': len(prefix), 'end_ordinal_exclusive': len(inherited),
            }),
            rollback(1), *turn('replacement', 'edited'),
        ]))
        with self.metadata(new):
            full, recent = self.store.history(THREAD), self.store.history(THREAD, turn_limit=2)
        self.assertEqual([value['turnId'] for value in full['turns']], ['prior', 'replacement'])
        self.assertEqual(recent['turns'], full['turns'])

    def test_unrecognized_and_foreign_rollback_events_cannot_remove_turns(self):
        invalid = [rollback(value) for value in (False, True, 0, -1, '1', 2**32)]
        invalid.append(record('event_msg', type='thread_rolled_back', num_turns=1, thread_id=SEGMENT))
        self.path.write_bytes(jsonl([*turn('prior', 'prior'), *invalid, *turn('next', 'next')]))
        with self.metadata():
            view = self.store.history(THREAD)
        self.assertEqual([value['turnId'] for value in view['turns']], ['prior', 'next'])
