"""Synthetic exact-reference regressions, including expired and restarted caches."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from test_werc import quoted, row
import config
import state
from ob_protocol import _api_get_msg
from werc_adapter import WeRC, WeRCError


def native_reply(peer, pos, target, account='test-account'):
    event = row(peer, type_=49, position=pos)
    event['payload']['account_id'] = account
    event['payload']['message'].update(text='not current body', metadata=(
        '<msg><appmsg><type>57</type><title>current body</title><refermsg>'
        f'<svrid>{target}</svrid><content>preview only</content>'
        '<displayname>Mon3tr</displayname><chatusr>me</chatusr></refermsg></appmsg></msg>'
    ))
    return event


class InboundQuote(unittest.TestCase):
    def setUp(self):
        profile = self.enterContext(tempfile.TemporaryDirectory())
        self.profile = Path(profile)
        self.enterContext(patch.multiple(state, _msg_id_path=self.profile/'data'/'onebot_message_id',
                                        _msg_id_seq=state._MSG_ID_START, _msg_id_limit=state._MSG_ID_START,
                                        _msg_store={}, _self_id_int=123, _MSG_STORE_MAX=1))
        self.w = WeRC('http://127.0.0.1:5031', 'test-only', 'test-account')
        self.rows = []
        self.reads = []

        def page(after, limit=100, **kw):
            self.reads.append((after, limit))
            rows = [r for r in self.rows if r['position'] > after][:min(2, limit)]
            return {'data': rows, 'next_cursor': rows[-1]['position'] if rows else after}

        self.w.page = page
        self.lookup = self.enterContext(patch.object(self.w, 'request', side_effect=WeRCError(
            'messages/native/lookup', 404, 'NOT_FOUND', retryable=False)))
        self.enterContext(patch.object(config, 'MESSAGE_SOURCE', 'werc'))
        self.enterContext(patch.dict(config.config, {'werc_account_id': self.w.account}))
        self.enterContext(patch.object(WeRC, 'from_config', return_value=self.w))

    def resolve(self, peer, pos, target):
        event = self.w.event(native_reply(peer, pos, target), lambda _: 'Mon3tr')
        self.assertEqual(event['content'], 'current body')
        self.assertEqual(event['_wercReference']['preview'], 'preview only')
        return self.w.resolve_inbound_reference(event)

    def send_group_reply(self, peer, mid, chain=None):
        self.w._remember_sessions((peer,))
        return self.w.send_onebot('send_group_msg', {
            'group_id': state._wxid_to_int(peer), 'message': quoted(mid) if chain is None else chain,
        }, state, SimpleNamespace(MENTION_AS_TEXT=True, ASTRBOT_ATTACHMENTS=''))

    def test_native_lookup_is_used_without_scanning_and_keeps_full_id(self):
        source = row(position=2, server_id='18446744073709551615')
        self.lookup.side_effect = None
        self.lookup.return_value = Mock(**{'json.return_value': {'data': source}})
        mid = self.resolve('friend', 700, '-1')
        self.assertIsNotNone(mid)
        self.assertEqual(self.reads, [])
        self.lookup.assert_called_once_with('GET', 'messages/native/lookup', params={
            'account_id': self.w.account, 'conversation': 'friend', 'server_id': '18446744073709551615',
        }, timeout=(1, 3))
        self.assertEqual(_api_get_msg({'message_id': mid})['raw_message'], source['payload']['message']['text'])

    def test_native_lookup_miss_or_conflict_never_scans(self):
        self.rows = [row(position=1, server_id='77')]
        for status, code in ((404, 'MESSAGE_NOT_IN_OBSERVATIONS'), (409, 'MESSAGE_ID_AMBIGUOUS'),
                             (403, 'FORBIDDEN'), (429, 'BUSY')):
            with self.subTest(code=code):
                self.lookup.side_effect = WeRCError('messages/native/lookup', status, code)
                self.assertIsNone(self.resolve('friend', 2, '77'))
        self.assertEqual(self.reads, [])

    def test_native_lookup_verifies_the_returned_identity_and_position(self):
        wrong_account = row(position=1, server_id='77')
        wrong_account['payload']['account_id'] = 'different-account'
        self.lookup.side_effect = None
        for source in (None, wrong_account, row('elsewhere', position=1, server_id='77'),
                       row(position=1, server_id='78'), row(position=2, server_id='77')):
            with self.subTest(source=source):
                self.lookup.return_value = Mock(**{'json.return_value': {'data': source}})
                self.assertIsNone(self.resolve('friend', 2, '77'))
        self.assertEqual(self.reads, [])

    def test_eviction_and_fresh_process_restore_same_id_by_exact_position(self):
        source = row(position=2, server_id='9007199254740993')
        source['payload']['message']['text'] = 'original body ' * 28
        self.rows = [source, row(position=100, server_id='9007199254740994'), row(position=600)]
        mid = self.resolve('friend', 700, '9007199254740993')
        self.assertIsNotNone(mid)
        state.remember_message(state.next_message_id(), 'later', 'new body', '')
        self.assertIsNone(state.get_message(mid))
        self.reads.clear()
        self.assertEqual(_api_get_msg({'message_id': mid})['raw_message'], source['payload']['message']['text'])
        self.assertEqual(self.reads, [(1, 1)])
        self.assertEqual(mid, self.resolve('friend', 701, '9007199254740993'))
        # A real fresh interpreter with only the locator DB and public history.
        child = '''
import json, sys
from werc_adapter import WeRC
import state
w = WeRC('http://127.0.0.1:5031', 'mock', 'test-account')
row = json.loads(sys.argv[2])
def page(after, limit, **kw):
    assert (after, limit) == (row['position'] - 1, 1)
    return {'data': [row]}
w.page = page
assert state.get_message(sys.argv[1]) is None
record = w.restore_message(int(sys.argv[1]))
assert record['content'] == row['payload']['message']['text']
assert record['user_id'] == state._wxid_to_int('friend')
assert state.next_message_id() > int(sys.argv[1])
'''
        env = dict(os.environ, RCBRIDGE_HOME=str(self.profile))
        subprocess.run([sys.executable, '-c', child, str(mid), json.dumps(source)], check=True,
                       cwd=Path(__file__).resolve().parents[1]/'bridge', env=env, timeout=8)
        self.rows.remove(source)
        state._msg_store.clear()
        self.assertEqual(_api_get_msg({'message_id': mid}), {})
        self.assertIsNone(self.resolve('friend', 702, '9007199254740993'))

    def test_group_reply_reuses_restored_inbound_quote_target(self):
        peer = 'sample@chatroom'
        original = row(peer, position=2, server_id='18446744073709551615')
        ticket = Mock(**{'json.return_value': {'data': {'state': 'queued'}}})
        lookup = Mock(**{'json.return_value': {'data': original}})
        self.lookup.side_effect = [lookup, ticket]
        mid = self.resolve(peer, 3, '18446744073709551615')
        self.assertEqual(state.get_message(mid)['native_position'], 2)
        result = self.send_group_reply(peer, mid)
        self.assertEqual(result['data']['receipts'][0]['kind'], 'quote')
        message = self.lookup.call_args.kwargs['json']['message']
        self.assertEqual((message['position'], message['server_id']), (2, '18446744073709551615'))
        self.assertEqual(self.reads, [])

    def test_group_reply_recovers_position_via_exact_server_id(self):
        peer = 'sample@chatroom'
        source = row(peer, position=5, server_id='9007199254740995')
        event = self.w.event({k: v for k, v in source.items() if k != 'position'}, lambda _: '')
        self.assertNotIn('_wercQuote', event)
        mid = state.next_message_id()
        state.remember_message(mid, 'sender', 'hello', peer, is_group=True, native_key=event['_wercNativeKey'])
        ticket = Mock(**{'json.return_value': {'data': {'state': 'queued'}}})
        wrong_account = row(peer, position=5, server_id='9007199254740995')
        wrong_account['payload']['account_id'] = 'other-account'
        for observation, reason in ((source, None), (wrong_account, 'source_scope_mismatch'),
                                    (row(peer, server_id='77'), 'source_identity_unconfirmed'),
                                    (None, 'source_identity_unconfirmed')):
            with self.subTest(reason=reason):
                lookup = Mock(**{'json.return_value': {'data': observation}})
                self.lookup.reset_mock()
                self.lookup.side_effect = [lookup, ticket]
                result = self.send_group_reply(peer, mid)
                self.assertEqual(self.lookup.call_args_list[0].kwargs['params'], {
                    'account_id': 'test-account', 'conversation': peer, 'server_id': '9007199254740995',
                })
                actual = self.lookup.call_args
                if reason:
                    self.assertEqual(result['data']['quote_reason'], reason)
                    self.assertEqual(actual.args, ('POST', 'messages/send-text'))
                else:
                    self.assertEqual(actual.args, ('POST', 'messages/send/quote'))
                    self.assertEqual(actual.kwargs['json']['message']['position'], 5)
        self.assertEqual(self.reads, [])

    def test_group_reply_diagnoses_missing_identity_and_unsupported_body(self):
        peer = 'sample@chatroom'
        mid = state.next_message_id()
        state.remember_message(mid, 'sender', 'same text', peer, is_group=True, native_type=1, native_position=5)
        self.lookup.side_effect = None
        self.lookup.return_value = Mock(**{'json.return_value': {'data': {'state': 'queued'}}})
        with self.assertLogs('ob11-bridge', 'INFO') as log:
            result = self.send_group_reply(peer, mid)
        self.assertEqual(result['data']['quote_reason'], 'native_identifier_missing')
        self.assertIn('omitted/native_identifier_missing', log.output[0])
        self.lookup.assert_called_once()
        self.lookup.reset_mock()
        with self.assertLogs('ob11-bridge', 'WARNING') as log:
            result = self.send_group_reply(peer, mid, quoted(mid)[:1])
        self.assertEqual(result['data']['error']['quote_reason'], 'reply_body_unsupported')
        self.assertIn('reply_body_unsupported', log.output[0])
        self.lookup.assert_not_called()

    def test_account_peer_position_and_ambiguity_never_guess(self):
        wrong_account = row(position=1, server_id='81')
        wrong_account['payload']['account_id'] = 'other-account'
        self.rows = [wrong_account, row('somebody', position=2, server_id='81'),
                     row(position=4, server_id='82'), row(position=5, server_id='82'),
                     row(position=11, server_id='83')]
        for target in ('81', '82', '83', '84'):
            self.assertIsNone(self.resolve('friend', 10, target))
        mid = self.resolve('friend', 12, '83')
        self.assertIsNotNone(mid)
        with patch.dict(config.config, {'werc_account_id': 'other-account'}):
            self.assertEqual(_api_get_msg({'message_id': mid}), {})
        state._msg_store.clear()
        self.assertIsNone(WeRC('http://127.0.0.1:5031', 'mock', 'other-account').restore_message(mid))
        self.rows[-1] = row('somebody', position=11, server_id='83')  # same position reused
        self.assertEqual(_api_get_msg({'message_id': mid}), {})

    def test_verified_group_author_survives_exact_quote_lookup_after_eviction(self):
        group = 'friends@chatroom'
        source = row(group, position=3, server_id='61')
        source['author'] = {'id': 'friend', 'source': 'wechat_message_database'}
        source['payload']['message']['text'] = 'not_the_author:\noriginal message'
        self.rows = [source]
        mid = self.resolve(group, 4, '61')
        self.assertIsNotNone(mid)
        for cached in (True, False):
            if not cached:
                state._msg_store.clear()
            payload = _api_get_msg({'message_id': mid})
            self.assertEqual(payload['user_id'], state._wxid_to_int('friend'))
            self.assertEqual(payload['sender']['user_id'], payload['user_id'])
            self.assertEqual(payload['raw_message'], 'original message')

    def test_group_member_is_unknown_even_if_preview_claims_bot(self):
        group = 'friends@chatroom'
        source = row(group, position=3, server_id='61')
        source['payload']['message']['text'] = 'me:\ntext of another group member'
        self.rows = [source]
        mid = self.resolve(group, 4, '61')
        payload = _api_get_msg({'message_id': mid})
        self.assertEqual(payload['sender']['user_id'], 0)
        self.assertEqual(payload['raw_message'], 'text of another group member')
        self.assertEqual(payload['group_id'], state._wxid_to_int(group))

    def test_preview_only_uses_projected_body_when_reference_xml_missing(self):
        source = row(type_=49)
        source['card'] = dict(kind='quote', text='actual answer', author='Mon3tr', quoted_type=3)
        event = self.w.event(source, lambda _: 'Mon3tr')
        self.assertEqual(event['content'], 'actual answer')
        self.assertEqual(event['_wercReference'], {'key': None, 'preview': '[图片]'})
        self.assertIsNone(self.w.resolve_inbound_reference(event))
        self.assertEqual(self.reads, [])

    def test_media_failure_only_uses_confirmed_position_and_never_retries_422(self):
        source = row(type_=3, position=22, server_id='66')
        self.rows = [source]
        mid = self.resolve('friend', 23, '66')
        self.assertIsNotNone(mid)
        path = 'messages/native/22/image'
        with patch.object(self.w, 'request', side_effect=[WeRCError(path, 404, 'RECEIVED_MEDIA_NOT_FOUND'),
                WeRCError(path, 422, 'RECEIVED_MEDIA_INVALID', retryable=False)]) as request:
            payload = _api_get_msg({'message_id': mid})
            self.assertEqual(payload['message'], [{'type': 'text', 'data': {'text': '[图片]'}}])
            self.assertEqual([c.args for c in request.call_args_list], [('GET', path), ('POST', path)])
            self.assertTrue(all(c.kwargs['params'] == {'account_id': self.w.account} for c in request.call_args_list))


if __name__ == '__main__':
    unittest.main()
