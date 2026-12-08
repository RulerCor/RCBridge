"""Synthetic regressions for the legacy UIA and Alpha paths."""

import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'bridge'))
import uia_sender as uia
import wx_msg_parser as parser


def make_alpha_source(account_id='fixture-account'):
    config = SimpleNamespace(
        ALPHA_ACCOUNT_ID=account_id,
        ALPHA_BASE_URL='http://alpha.invalid',
        ALPHA_ACCESS_TOKEN='fixture-token',
    )
    path = Path(__file__).resolve().parents[1] / 'bridge' / 'message_source.py'
    spec = importlib.util.spec_from_file_location('synthetic_message_source', path)
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {'config': config, 'state': SimpleNamespace()}):
        spec.loader.exec_module(module)
    return module.AlphaSource()


class UiaDestinationTest(unittest.TestCase):
    MESSAGES = (
        ('send_text', ('new text',)),
        ('send_image', ('fixture.png',)),
        ('send_file', ('fixture.txt',)),
        ('send_quote', ('original text', 'new text')),
    )

    def setUp(self):
        for module, attr in ((uia.os.path, 'isfile'), (uia.time, 'sleep')):
            fake = patch.object(module, attr, return_value=True)
            fake.start()
            self.addCleanup(fake.stop)

    @staticmethod
    def make_sender(title='Other', search_enabled=True):
        with patch.object(uia.UiaSender, '_init'):
            sender = uia.UiaSender(search_enabled=search_enabled)
        sender._ready = True
        sender._auto = Mock()
        sender._ensure_window = Mock(return_value=True)
        sender._activate = Mock()
        sender._current_chat_title = Mock(return_value=title)
        sender._switch_to_contact = Mock(return_value=False)
        sender._locate_input = Mock(return_value=True)
        sender._input_control = Mock()
        sender._send_current = Mock(return_value=True)
        sender._copy_image_to_clipboard = Mock()
        sender._copy_file_to_clipboard = Mock()
        sender.clear_input = Mock(return_value=True)
        sender._find_message_item = Mock(return_value=object())
        sender._right_click_until_menu = Mock(return_value=Mock())
        sender._read_quote_preview = Mock(return_value='Author: original text')
        return sender

    def test_failed_or_unverified_switch_stops_before_touching_input(self):
        for method, args in self.MESSAGES:
            for switch_result in (False, True, RuntimeError('synthetic switch error')):
                with self.subTest(method=method, switch_result=switch_result):
                    sender = self.make_sender()
                    if isinstance(switch_result, Exception):
                        sender._switch_to_contact.side_effect = switch_result
                    else:
                        sender._switch_to_contact.return_value = switch_result
                    self.assertFalse(getattr(sender, method)('Target', *args))
                    sender._switch_to_contact.assert_called_once_with('Target')
                    for mutation in (sender.clear_input, sender._copy_image_to_clipboard,
                                     sender._copy_file_to_clipboard, sender._find_message_item,
                                     sender._input_control.SetFocus, sender._auto.SendKeys,
                                     sender._send_current):
                        mutation.assert_not_called()

    def test_already_open_verified_switch_and_manual_mode_send(self):
        for method, args in self.MESSAGES:
            for mode in ('already_open', 'switched', 'manual'):
                with self.subTest(method=method, mode=mode):
                    sender = self.make_sender(search_enabled=mode != 'manual')
                    if mode == 'already_open':
                        sender._current_chat_title.return_value = 'Target (3)'
                    if mode == 'switched':
                        sender._current_chat_title.side_effect = ['Other', 'Target']
                        sender._switch_to_contact.return_value = True
                    self.assertTrue(getattr(sender, method)('Target', *args))
                    sender._send_current.assert_called_once()
                    if mode == 'switched':
                        sender._switch_to_contact.assert_called_once_with('Target')
                    else:
                        sender._switch_to_contact.assert_not_called()
                    if mode == 'manual':
                        sender._current_chat_title.assert_not_called()

    def test_missing_quote_in_verified_chat_falls_back_to_text(self):
        sender = self.make_sender(title='Target')
        sender._find_message_item.return_value = None
        self.assertTrue(sender.send_quote('Target', 'original text', 'new text'))
        sender._right_click_until_menu.assert_not_called()
        sender._send_current.assert_called_once_with(sender._input_control)

    def test_attachment_switch_respects_configured_method(self):
        for method in ('auto', 'list', 'search'):
            with self.subTest(method=method):
                sender = self.make_sender()
                sender._switch_to_contact = uia.UiaSender._switch_to_contact.__get__(sender)
                sender._switch_contact_by_list = Mock(return_value=method == 'list')
                sender._switch_contact = Mock(return_value=True)
                sender._current_chat_title.side_effect = ['Other', 'Target']
                with patch.dict(sys.modules, {'config': SimpleNamespace(SWITCH_METHOD=method)}):
                    self.assertTrue(sender.send_image('Target', 'fixture.png'))
                self.assertEqual(sender._switch_contact_by_list.call_count, int(method != 'search'))
                self.assertEqual(sender._switch_contact.call_count, int(method != 'list'))


class AlphaStartupTest(unittest.TestCase):
    def test_explicit_account_probes_authentication_and_http_status(self):
        for status in (401, 503):
            with self.subTest(status=status):
                source = make_alpha_source()
                with patch.object(requests, 'get', return_value=Mock(status_code=status)) as get:
                    ok, _, _ = source.check()
                self.assertFalse(ok)
                get.assert_called_once_with('http://alpha.invalid/api/v1/accounts',
                                            params={}, headers={'Authorization': 'Bearer fixture-token'},
                                            timeout=8)

    def test_explicit_account_remains_selected_after_successful_probe(self):
        source = make_alpha_source()
        response = Mock(status_code=200, **{'json.return_value': {'accounts': [
            {'id': 'other', 'selected': True}, {'id': 'fixture-account'},
        ]}})
        with patch.object(requests, 'get', return_value=response) as get:
            self.assertEqual(source.check()[:2], (True, 200))
            self.assertTrue(source.sse_url().endswith('?accountId=fixture-account'))
        get.assert_called_once()

    def test_unconfigured_account_still_auto_selects_in_one_request(self):
        source = make_alpha_source('')
        response = Mock(status_code=200, **{'json.return_value': {'accounts': [
            {'id': 'other'}, {'id': 'selected', 'selected': True, 'ready': True},
        ]}})
        with patch.object(requests, 'get', return_value=response) as get:
            self.assertEqual(source.check()[:2], (True, 200))
            self.assertTrue(source.sse_url().endswith('?accountId=selected'))
        get.assert_called_once()


class LegacyContentTest(unittest.TestCase):
    def test_alpha_preserves_inline_media_tag_and_explicit_text(self):
        source = make_alpha_source()
        for event in (
            {'content': 'Use an <img> tag.'},
            {'content': 'Use an <img> tag.', 'type': 1},
            {'content': '<img> is the tag name.', 'sourceType': '1'},
            {'content': '<voice> is the tag name.', 'source_type': 1},
        ):
            with self.subTest(event=event):
                self.assertEqual(source.normalize_event(event)['content'], event['content'])

    def test_alpha_still_normalizes_media_and_preserves_rich_xml(self):
        source = make_alpha_source()
        for event, expected in (
            ({'content': '<img length="12"/>'}, '[图片]'),
            ({'content': '<?xml version="1.0"?>\n<msg><img length="12"/></msg>'}, '[图片]'),
            ({'content': '<msg><videomsg/></msg>'}, '[视频]'),
            ({'content': '<msg><voipmsg/></msg>'}, '[语音]'),
            ({'content': '<voice/>'}, '[语音]'),
            ({'content': '', 'source_type': 3}, '[图片]'),
        ):
            with self.subTest(event=event):
                self.assertEqual(source.normalize_event(event)['content'], expected)
        for raw in ('<msg><emoji/></msg>', '<msg><appmsg><type>5</type><img/></appmsg></msg>'):
            with self.subTest(raw=raw):
                self.assertEqual(source.normalize_event({'content': raw})['content'], raw)

    def test_inline_wechat_tag_stays_text_and_notice_html_is_cleaned(self):
        text = 'In XML, use the <msg> tag.'
        parsed = parser.parse_content(text)
        self.assertEqual((parsed.kind, parsed.text), (parser.KIND_TEXT, text))
        notice = parser.parse_content('Notice: <a href="https://fixture.invalid">details</a><!-- comment -->')
        self.assertEqual((notice.kind, notice.text), (parser.KIND_TEXT, 'Notice: details'))

    def test_known_app_type_wins_over_title_keyword(self):
        raw = ('<?xml version="1.0"?>\n<msg><appmsg><title>邀请阅读</title><type>57</type>'
               '<refermsg><content>original text</content></refermsg></appmsg></msg>')
        quote = parser.parse_content(raw)
        self.assertEqual(quote.kind, parser.KIND_QUOTE)
        self.assertEqual(quote.quote_text, 'original text')
        self.assertTrue(quote.text.endswith('邀请阅读'))
        for system in ('<sysmsg type="revokemsg"><content>撤回了一条消息</content></sysmsg>',
                       '<msg><appmsg><type>62</type><title>拍了拍</title></appmsg></msg>'):
            with self.subTest(system=system):
                self.assertTrue(parser.parse_content(system).is_ignorable)
