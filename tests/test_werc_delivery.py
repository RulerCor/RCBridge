import asyncio
import json
import sys
import threading
import unittest
from concurrent.futures import TimeoutError
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'bridge'))
import config
import state
from test_werc import response, row
from werc_adapter import WeRC
from bridge_core import WeFlowBridge
from ob_protocol import _api_get_msg, _handle_ob_api, push_event


class Delivery(unittest.TestCase):
    def test_legacy_system_filter_keeps_ordinary_text_with_keywords(self):
        bridge = WeFlowBridge(None)
        for text in ('可以发一下邀请链接吗？', '他说有人撤回了一条消息', '那个[语音]听不清'):
            self.assertIsNone(bridge.ignore_reason({'type': 1, 'sourceName': 'fixture', 'content': text}))
        self.assertTrue(bridge.should_ignore({'type': '10000', 'content': '加入了群聊'}))
        self.assertTrue(bridge.should_ignore({'content': '"Alice" 拍了拍 "Bob"'}))

    def test_slow_websocket_write_is_submitted_once(self):
        loop = Mock(**{'is_running.return_value': True})
        future = Mock(**{'done.return_value': False})
        future.result.side_effect = [TimeoutError] * 11 + [None]
        ws = Mock()
        with patch.multiple(state, _ob_ws=ws, _ob_ws_loop=loop), patch(
            'ob_protocol.asyncio.run_coroutine_threadsafe', return_value=future
        ) as submit:
            self.assertTrue(push_event({'message_id': 11}, threading.Event()))
        submit.assert_called_once()
        ws.send.assert_called_once()
        future.cancel.assert_not_called()

    def test_group_batch_uses_distinct_keys_for_same_named_rooms(self):
        with patch.object(state, 'group_reply_mode', 'batch'):
            self.assertNotEqual(WeFlowBridge._buffer_key('a@chatroom', 'friend', True),
                                WeFlowBridge._buffer_key('b@chatroom', 'friend', True))

    def test_buffer_failure_releases_processing_for_new_input(self):
        bridge = WeFlowBridge(None)
        entry = bridge._ensure_entry('friend', {}, 'Friend', False, '', '', 'friend')
        entry['messages'].append('first')

        def fail(*args):
            entry['messages'].append('next')
            raise ValueError('fixture')

        with patch.object(bridge, '_forward_buffer', side_effect=fail), patch.object(bridge, '_schedule_flush') as schedule:
            with self.assertRaises(ValueError):
                bridge.process_sender('friend')
            self.assertFalse(entry['processing'])
            self.assertEqual(entry['messages'], ['next'])
            schedule.assert_called_once_with('friend', entry)
            bridge.stop_requested.set()
            bridge.process_sender('friend')
            self.assertEqual(entry['messages'], ['next'])

    def test_private_batch_restores_only_verified_images_and_keeps_quote_anchor(self):
        adapter = WeRC('http://127.0.0.1:5031', 'test-only', 'test-account')
        bridge = WeFlowBridge(adapter)
        text_row = row(position=13)
        first, second = row(type_=3, position=11), row(type_=3, position=12)
        as_event = lambda sample: adapter.event(sample, lambda _: None)
        text_event = as_event(text_row)
        entry = bridge._ensure_entry('friend', text_event, 'Friend', False, '', '', 'friend')
        entry['messages'] = ['hello']
        entry['pending_images'] = [as_event(first), as_event(second)]
        entry['werc_quote'] = text_event['_wercQuote']
        adapter.quoted_media = Mock(return_value={'type': 'image', 'data': {'file': 'base64://fixture'}})

        with TemporaryDirectory() as profile, patch.multiple(
            state, _msg_id_path=Path(profile) / 'message_id', _msg_id_seq=0, _msg_id_limit=0,
            _msg_store={}, set_contact=Mock(), set_session_id=Mock(), set_member_name=Mock(),
        ), patch.object(config, 'IMAGE_CAPTION_ENABLED', False), patch(
            'ob_protocol.current_account', return_value=adapter.account
        ), patch('ob_protocol.WeRC.from_config', return_value=adapter):
            bridge.process_sender('friend')
            mid = bridge._werc_delivery.get_nowait()['message_id']
            cached = state.get_message(mid)
            self.assertEqual([seg['type'] for seg in cached['segments']], ['text', 'text', 'text'])
            self.assertEqual(set(cached['native_images']), {0, 1})
            adapter.quoted_media.reset_mock()
            adapter.page = Mock(side_effect=[{'data': [first]}, {'data': [row('other', type_=3, position=12)]}])
            original = _api_get_msg({'message_id': mid})
            self.assertEqual([seg['type'] for seg in original['message']], ['image', 'text', 'text'])
            self.assertEqual(original['message'][2]['data']['text'], 'hello')
            self.assertEqual(adapter.quoted_media.call_args.args[0], (3, 11))
            adapter.quoted_media.assert_called_once()

            state._msg_store.clear()
            self.assertIsNone(state.werc_locator(adapter.account, mid=mid))
            adapter.page = Mock(return_value={'data': [text_row]})
            adapter.request = Mock(return_value=response({'state': 'queued', 'id': 'fixture'}))
            adapter._remember_sessions(('friend',))
            result = adapter.send_onebot('send_private_msg', {
                'user_id': state._wxid_to_int('friend'), 'message': f'[CQ:reply,id={mid}]reply',
            }, state, config)
            self.assertEqual(result['data']['receipts'][0]['kind'], 'quote')
            self.assertEqual(adapter.request.call_args.args, ('POST', 'messages/send/quote'))
            body = adapter.request.call_args.kwargs['json']['message']
            self.assertEqual((body['position'], body['server_id']),
                             (13, text_row['payload']['message']['native_message_id']))

    def test_legacy_alpha_generic_group_send_uses_native_peer_and_echo(self):
        sender = SimpleNamespace(send_text=Mock(return_value=True))
        ws = SimpleNamespace(send=AsyncMock())
        with patch.multiple(state, _ob_ws=ws, sender_instance=sender,
                            get_session_id=Mock(return_value='sample@chatroom'), get_message=Mock(return_value=None),
                            begin_send_batch=Mock(), note_sent_text=Mock(), note_send_progress=Mock()), \
             patch.object(config, 'SEND_METHOD', 'alpha_api'), patch('ob_protocol.fix_display_names', side_effect=lambda text: text):
            asyncio.run(_handle_ob_api({'action': 'send_msg', 'echo': 0,
                                        'params': {'group_id': '123', 'message': '[CQ:reply,id=7]hello'}}))
            sender.send_text.assert_called_once_with('sample@chatroom', 'hello')
            self.assertEqual(json.loads(ws.send.call_args.args[0])['echo'], 0)
            state.get_session_id.return_value = None
            asyncio.run(_handle_ob_api({'action': 'send_group_msg', 'params': {'group_id': 124, 'message': 'skip'}}))
            self.assertEqual(json.loads(ws.send.call_args.args[0])['status'], 'failed')
            sender.send_text.assert_called_once()

    def test_reconnect_keeps_order_and_message_id(self):
        bridge = WeFlowBridge(None)
        first_wait = threading.Event()
        finished = threading.Event()
        attempted = []

        def push(event, stop_requested):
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
            self.assertEqual([part['type'] for part in state.remember_message.call_args.kwargs['segments']],
                             ['at', 'text'])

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
