"""Simulated WeRC directory snapshots and OneBot's account-scoped read API."""
import asyncio
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, Mock, patch

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'bridge'))
import config
import ob_protocol as ob
import state
import werc_directory as directory
from werc_adapter import WeRC, WeRCError


def contact(username, category, nickname='', remark=''):
    return dict(username=username, category=category, nickname=nickname, remark=remark)


class DirectoryTest(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(TemporaryDirectory())
        self.path = Path(root)
        self.cache = directory.ConversationDirectory(root)
        self.enterContext(patch.object(ob, 'roster', self.cache))
        self.enterContext(patch.object(directory, 'roster', self.cache))
        self.enterContext(patch.object(config, 'MESSAGE_SOURCE', 'werc'))
        self.enterContext(patch.object(config, 'config', {'werc_account_id': 'a'}))
        self.legacy = WeRC('http://127.0.0.1', 'fake', 'a')
        self.legacy.request = Mock()
        self.set_rows([])

    def set_rows(self, rows, *, account='a'):
        self.legacy.request.side_effect = None
        self.legacy.request.return_value.json.return_value = {
            'account_id': account, 'data_mode': 'local_categorized_directory', 'data': rows,
        }

    def set_friend_rows(self, rows):
        self.set_rows(rows)
        response = self.legacy.request.return_value
        response.json.return_value['data_mode'] = 'local_friend_directory'
        self.legacy.request.side_effect = [WeRCError('contacts/directory', 403), response]

    def test_startup_and_periodic_refresh_find_new_and_renamed_group(self):
        gid = state._wxid_to_int('room@chatroom')
        self.cache.note_groups('a', ['room@chatroom'])
        self.assertEqual(ob._api_get_group_info({'group_id': gid})['group_name'], '')
        self.set_rows([contact('room@chatroom', 'group', 'First title', 'wxid_not_a_name')])
        stop = Mock()
        stop.is_set.return_value = False
        results = iter(['First title', 'Renamed with remark'])

        def tick(seconds):
            self.assertGreater(seconds, 0)
            expect = next(results)
            self.assertEqual(ob._api_get_group_list({}), [{'group_id': gid, 'group_name': expect}])
            self.assertEqual(ob._api_get_group_info({'group_id': gid})['group_name'], expect)
            if expect == 'First title':
                self.set_rows([contact('room@chatroom', 'group', 'New nickname', 'Renamed with remark')])
            return expect != 'First title'

        stop.wait.side_effect = tick
        with patch.object(directory.WeRC, 'from_config', return_value=self.legacy):
            directory.refresh_loop(stop)
        self.assertEqual(self.legacy.request.call_count, 2)

    def test_friend_and_official_categories_and_no_raw_identifiers_as_names(self):
        self.set_rows([
            contact('wxid_ok', 'friend', 'Good nickname', '123456'),
            contact('wxid_empty', 'friend', 'WXID_EMPTY', 'gh_not_a_name'),
            contact('gh_sub', 'subscription', 'Headline', 'Preferred'),
            contact('gh_official', 'official_service', 'Official'),
            contact('gh_generic', 'service', 'Generic official'),
            contact('filehelper', 'service', 'File helper'),
            contact('gh_wrong', 'friend', 'Not a friend'),
            contact('nonfriend', 'former', 'Former'),
            contact('enterprise@im.chatroom', 'enterprise_group', 'Not a native group'),
            contact('unknown@chatroom', 'group', 'unknown@chatroom', '0099'),
        ])
        self.cache.refresh(self.legacy)
        self.legacy.request.reset_mock()
        self.legacy.request.side_effect = AssertionError('OneBot should read only the cache')
        friends = ob._api_get_friend_list({})
        self.assertEqual(friends, [
            dict(user_id=state._wxid_to_int('wxid_ok'), nickname='Good nickname', remark=''),
            dict(user_id=state._wxid_to_int('wxid_empty'), nickname='', remark=''),
        ])
        self.assertEqual(ob._api_get_group_list({}), [dict(group_id=state._wxid_to_int('unknown@chatroom'), group_name='')])
        ws = Mock(send=AsyncMock())
        with patch.object(state, '_ob_ws', ws):
            asyncio.run(ob._handle_ob_api({'action': 'get_conversation_directory', 'params': {'account_id': 'b'}, 'echo': 'roster'}))
        reply = json.loads(ws.send.call_args.args[0])
        self.assertEqual((reply['status'], reply['retcode'], reply['echo']), ('ok', 0, 'roster'))
        self.assertEqual({(r['kind'], r['onebot_id']): r['display_name'] for r in reply['data']}, {
            ('group', state._wxid_to_int('unknown@chatroom')): '',
            ('friend', state._wxid_to_int('wxid_ok')): 'Good nickname',
            ('friend', state._wxid_to_int('wxid_empty')): '',
            ('official', state._wxid_to_int('gh_sub')): 'Preferred',
            ('official', state._wxid_to_int('gh_official')): 'Official',
            ('official', state._wxid_to_int('gh_generic')): 'Generic official',
        })
        self.legacy.request.assert_not_called()

    def test_disconnect_blank_unauthorized_wrong_account_retain_cached_names(self):
        self.cache.note_groups('a', ['seen@chatroom'])
        self.set_rows([contact('shared@chatroom', 'group', 'Name A'), contact('friend1', 'friend', 'Friend A')])
        self.cache.refresh(self.legacy)
        expected = ob._api_get_conversation_directory({})
        for exc in (requests.ConnectionError('offline'), WeRCError('contacts/directory', 403)):
            with self.subTest(exc=exc):
                self.legacy.request.side_effect = exc
                with self.assertRaises((ValueError, requests.ConnectionError)):
                    self.cache.refresh(self.legacy)
                self.assertEqual(ob._api_get_conversation_directory({}), expected)
        self.set_rows([contact('shared@chatroom', 'group', '123'), contact('friend1', 'friend', 'wxid_bad')])
        self.cache.refresh(self.legacy)
        self.set_rows([])
        self.cache.refresh(self.legacy)
        self.assertEqual(ob._api_get_conversation_directory({}), expected)
        self.set_rows([contact('shared@chatroom', 'group', 'Wrong account title')], account='b')
        with self.assertRaises(ValueError):
            self.cache.refresh(self.legacy)
        self.assertEqual(ob._api_get_conversation_directory({}), expected)

    def test_account_switch_and_reload_do_not_mix_even_with_identical_group_id(self):
        shared = 'shared@chatroom'
        gid = state._wxid_to_int(shared)
        (self.path / 'werc_group_names.json').write_text(json.dumps({'a': {'manual@chatroom': 'Manual A'}}), encoding='utf-8')
        self.cache = directory.ConversationDirectory(self.path)
        self.set_rows([contact(shared, 'group', 'Name A'), contact('friendA', 'friend', 'Friend A')])
        self.cache.refresh(self.legacy)
        reloaded = directory.ConversationDirectory(self.path)
        with patch.object(ob, 'roster', reloaded), patch.object(state, 'known_groups', return_value={shared: 'Legacy'}):
            self.assertEqual(ob._api_get_group_info({'group_id': gid})['group_name'], 'Name A')
            config.config['werc_account_id'] = 'b'
            self.assertEqual(ob._api_get_conversation_directory({'account_id': 'a'}), [])
            self.assertEqual(ob._api_get_group_list({}), [])
            self.assertEqual(ob._api_get_friend_list({}), [])
            self.assertEqual(ob._api_get_group_info({'group_id': gid})['group_name'], '')
            reloaded.refresh(Mock(account='b', **{'fetch_directory.return_value': [contact(shared, 'group', 'Name B')]}))
            self.assertEqual(ob._api_get_group_list({}), [dict(group_id=gid, group_name='Name B')])
            config.config['werc_account_id'] = 'a'
            self.assertEqual({e['group_name'] for e in ob._api_get_group_list({})}, {'Name A', 'Manual A'})

    def test_legacy_friends_only_fallback_and_reclassification(self):
        self.set_friend_rows([contact('f', 'friend', 'Friend'), contact('gh_fake', 'friend', 'Fake')])
        self.cache.refresh(self.legacy)
        self.assertEqual(ob._api_get_friend_list({}), [dict(user_id=state._wxid_to_int('f'), nickname='Friend', remark='')])
        self.set_rows([contact('f', 'former', 'Friend'), contact('gh_true', 'subscription', 'Official')])
        self.cache.refresh(self.legacy)
        self.assertEqual(ob._api_get_friend_list({}), [])

    def test_legacy_friend_snapshot_replaces_friends_and_preserves_other_kinds(self):
        self.set_rows([
            contact('room@chatroom', 'group', 'Room'),
            contact('official', 'official_service', 'Official feed'),
        ])
        self.cache.refresh(self.legacy)
        other_rows = ob._api_get_conversation_directory({})

        self.set_friend_rows([contact('removed', 'friend', 'Removed contact'), contact('kept', 'friend', 'Kept contact')])
        self.cache.refresh(self.legacy)
        self.assertEqual({row['user_id'] for row in ob._api_get_friend_list({})},
                         {state._wxid_to_int('removed'), state._wxid_to_int('kept')})

        self.set_friend_rows([contact('kept', 'friend'), contact('official', 'friend', 'Wrong name')])
        self.cache.refresh(self.legacy)
        expected = [dict(user_id=state._wxid_to_int('kept'), nickname='Kept contact', remark='')]
        self.assertEqual(ob._api_get_friend_list({}), expected)
        self.assertEqual([row for row in ob._api_get_conversation_directory({}) if row['kind'] != 'friend'], other_rows)

        for rows in ([], [contact('gh_invalid', 'friend'), contact('official', 'friend')]):
            with self.subTest(rows=rows):
                self.set_friend_rows(rows)
                self.cache.refresh(self.legacy)
                self.assertEqual(ob._api_get_friend_list({}), expected)

        self.legacy.request.side_effect = [WeRCError('contacts/directory', 403), requests.ConnectionError('offline')]
        with self.assertRaises(requests.ConnectionError):
            self.cache.refresh(self.legacy)
        self.assertEqual(ob._api_get_friend_list({}), expected)
        with patch.object(ob, 'roster', directory.ConversationDirectory(self.path)):
            self.assertEqual(ob._api_get_friend_list({}), expected)
