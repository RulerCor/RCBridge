import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'bridge'))
import config
import state
from test_werc import row
from werc_adapter import WeRC
from bridge_core import WeFlowBridge


class Delivery(unittest.TestCase):
    def test_reconnect_keeps_order_and_message_id(self):
        bridge = WeFlowBridge(None)
        first_wait = threading.Event()
        finished = threading.Event()
        attempted = []

        def push(event):
            attempted.append(event['message_id'])
            if len(attempted) == 1:
                state._ob_ws = None
                first_wait.set()
                return False
            if len(attempted) == 3:
                finished.set()
            return True

        with patch.object(state, '_ob_ws', object()), patch('bridge_core.push_event', side_effect=push):
            t = threading.Thread(target=bridge._werc_delivery_worker)
            t.start()
            try:
                bridge._werc_delivery.put({'message_id': 11})
                bridge._werc_delivery.put({'message_id': 12})
                self.assertTrue(first_wait.wait(2))
                self.assertEqual(attempted, [11])
                state._ob_ws = object()
                self.assertTrue(finished.wait(3))
                self.assertEqual(attempted, [11, 11, 12])
            finally:
                bridge.stop_requested.set()
                t.join(3)
            self.assertFalse(t.is_alive())

    def test_mention_only_attaches_media_when_known_sender_matches(self):
        room = 'sample@chatroom'
        adapter = WeRC('http://127.0.0.1:5031', 'test-only', 'test-account')
        bridge = WeFlowBridge(adapter)
        adapter.quoted_media = Mock(return_value={'type': 'image', 'data': {'file': 'base64://example'}})
        authors = ('alice', 'bob', None)

        def event(pos, kind, author):
            sample = row(room, type_=kind, position=pos)
            if author:
                sample['author'] = {'id': author, 'source': 'wechat_message_database'}
            if kind == 1:
                sample['payload']['message']['text'] = '@Testbot hello'
            return adapter.event(sample, lambda _: None)

        with patch.object(config, 'BOT_NICKNAMES', ['Testbot']), patch.object(state, 'running', True), \
             patch.object(state, 'group_reply_mode', 'mention'), patch.object(bridge, '_werc_message_id', return_value=10), \
             patch.multiple(state, remember_message=Mock(), remember_person=Mock(), set_contact=Mock(),
                            set_session_id=Mock(), set_member_name=Mock(), add_group_member=Mock()):
            for i, author in enumerate(authors, 1):
                bridge._forward_werc_single(event(i, 3, author), adapter)
            adapter.quoted_media.assert_not_called()
            bridge._forward_werc_single(event(4, 1, 'alice'), adapter)
            adapter.quoted_media.assert_called_once()
            self.assertEqual(adapter.quoted_media.call_args.args[0], (3, 1))
            result = bridge._werc_delivery.get_nowait()
            self.assertEqual([part['type'] for part in result['message']], ['at', 'text', 'image'])

    def test_mention_only_prefers_database_members_over_text(self):
        adapter = WeRC('http://127.0.0.1:5031', 'test-only', 'test-account')
        bridge = WeFlowBridge(adapter)
        with patch.object(config, 'BOT_NICKNAMES', ['Testbot']), patch.object(state, 'running', True), \
             patch.object(state, 'group_reply_mode', 'mention'), patch.object(bridge, '_werc_message_id', return_value=10), \
             patch.multiple(state, remember_message=Mock(), set_contact=Mock(), set_session_id=Mock()):
            cases = [
                ('@NewName hello', ['me'], False, 'wechat_message_database', '@NewName hello'),
                ('@Testbot no', ['someone'], False, 'wechat_message_database', None),
                ('@Testbot no', [], True, 'wechat_message_database', None),
                ('@Testbot no', [], False, 'wechat_message_database', None),
                ('@Testbot legacy', [], False, 'unknown', 'legacy'),
                ('@NewName no', ['me'], False, 'unknown', None),
            ]
            for pos, (text, ids, everyone, source, expected) in enumerate(cases, 1):
                with self.subTest(text=text, ids=ids, source=source):
                    sample = row('sample@chatroom', position=pos)
                    sample['payload']['message']['text'] = text
                    sample['mentions'] = {'member_ids': ids, 'all': everyone, 'source': source}
                    bridge._forward_werc_single(adapter.event(sample, lambda _: None), adapter)
                    if expected is None:
                        self.assertTrue(bridge._werc_delivery.empty())
                    else:
                        sent = bridge._werc_delivery.get_nowait()
                        self.assertEqual(sent['message'], [
                            {'type': 'at', 'data': {'qq': str(state._self_id_int)}},
                            {'type': 'text', 'data': {'text': expected}},
                        ])

    def test_person_registry_skips_unchanged_writes(self):
        with patch.object(state, '_persons', {}), patch.object(state, '_persons_dirty', False), \
             patch.object(state, '_save_persons', return_value=True) as save:
            state.remember_person('writer', 'First')
            state.remember_person('writer', 'First')
            state.remember_person('writer', '')
            state.remember_person('writer', 'Second')
            self.assertEqual(save.call_count, 2)
            self.assertEqual(state._persons['writer']['names'], ['Second', 'First'])
