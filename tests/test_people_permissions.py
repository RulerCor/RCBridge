"""Exercise the desktop permissions endpoint with a synthetic AstrBot config."""
import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'bridge'))
import config
import people
import state
from web_panel import WebHandler


class PeoplePermissionsTest(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.path = Path(folder) / 'cmd_config.json'
        self.enterContext(patch.object(config, 'ASTRBOT_CONFIG_FILE', str(self.path)))
        self.enterContext(patch.object(config, 'MESSAGE_SOURCE', 'weflow'))
        self.enterContext(patch.object(people, 'load_admins', return_value=[]))
        self.group_id = str(state._wxid_to_int('known@chatroom'))
        self.enterContext(patch.object(state, 'known_groups', return_value={'known@chatroom': 'Known'}))

    def write_config(self, entries):
        self.path.write_text(json.dumps({
            'platform': [{'type': 'other', 'id': 'other'}, {'type': 'aiocqhttp', 'id': 'bridge-custom'}],
            'platform_settings': {'enable_id_white_list': True, 'id_whitelist': entries},
        }), encoding='utf-8-sig')

    def settings(self):
        return json.loads(self.path.read_text(encoding='utf-8-sig'))['platform_settings']

    def request(self, path, data=None):
        handler = WebHandler.__new__(WebHandler)
        handler.path = path
        handler.send_json = Mock()
        if data is None:
            handler.do_GET()
        else:
            body = json.dumps(data).encode()
            handler.headers = {'Content-Length': str(len(body))}
            handler.rfile = io.BytesIO(body)
            handler.do_POST()
        handler.send_json.assert_called_once()
        return handler.send_json.call_args.args[0]

    def test_private_delta_preserves_raw_entries_and_uses_configured_platform(self):
        before = [
            '9001', 9002, '200', 'other:FriendMessage:200', 'bridge-custom:GroupMessage:200',
            'bridge-custom:FriendMessage:200', 'bridge-custom:FriendMessage:201',
            'wechat_bridge:FriendMessage:202', 'bridge-custom:FriendMessage:extra:200',
            '  custom-entry  ', 'bridge-custom:FriendMessage:200', '9001',
        ]
        self.write_config(before)
        overview = self.request('/api/people')
        self.assertEqual(overview['id_whitelist'], before)
        self.assertEqual(overview['astrbot_platform_id'], 'bridge-custom')

        # A different caller added an entry after the desktop loaded the list.
        latest = before + ['75001']
        self.write_config(latest)
        delta = {'friend_whitelist_changes': {'200': False, '201': True, '202': True}}
        expected = [entry for entry in latest if entry != 'bridge-custom:FriendMessage:200']
        expected.append('bridge-custom:FriendMessage:202')
        for _ in range(2):
            self.assertTrue(self.request('/api/astrbot', delta)['ok'])
            self.assertEqual(self.settings()['id_whitelist'], expected)
            self.assertTrue(self.settings()['enable_id_white_list'])
        self.assertTrue(self.path.read_bytes().startswith(b'\xef\xbb\xbf'))

    def test_private_delta_rejects_full_umos_and_non_boolean_values(self):
        self.write_config(['9001', 'bridge-custom:FriendMessage:200'])
        before = self.path.read_bytes()
        for changes in ({'other:FriendMessage:200': False}, {'200': 'false'}):
            with self.subTest(changes=changes):
                self.assertFalse(self.request('/api/astrbot', {'friend_whitelist_changes': changes})['ok'])
                self.assertEqual(self.path.read_bytes(), before)

    def test_generic_whitelist_replacement_still_works(self):
        self.write_config(['previous'])
        result = self.request('/api/astrbot', {
            'id_whitelist_enable': False,
            'id_whitelist': ['3456', self.group_id, 'other:FriendMessage:20'],
        })
        self.assertTrue(result['ok'])
        self.assertEqual(self.settings(), {
            'enable_id_white_list': False,
            'id_whitelist': [self.group_id, 'wechat_bridge:FriendMessage:3456', 'other:FriendMessage:20'],
        })
