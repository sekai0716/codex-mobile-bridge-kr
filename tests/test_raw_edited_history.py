import json
import tempfile
import unittest
from pathlib import Path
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
