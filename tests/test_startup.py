"""Exercise desktop startup settings with synthetic profiles and registry calls."""
from io import BytesIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Lock
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

from desktop import desktop_service as desktop


class LogonStartupTest(unittest.TestCase):
    def test_register_and_remove_only_this_profile(self):
        with TemporaryDirectory(prefix='RCBridge startup ') as folder:
            home = Path(folder) / 'local profile'
            exe = Path(folder) / 'production app' / 'RCBridge.exe'
            exe.parent.mkdir()
            exe.touch()
            startup = desktop.LogonStartup(home, exe)
            self.assertNotEqual(startup.name, desktop.LogonStartup(home.with_name('another profile'), exe).name)
            self.assertEqual(startup.command, f'"{exe}" --profile "{home}"')
            key = MagicMock()
            with (
                patch.object(desktop.winreg, 'OpenKey', return_value=key) as opening,
                patch.object(desktop.winreg, 'CreateKeyEx', return_value=key) as creating,
                patch.object(desktop.winreg, 'QueryValueEx', side_effect=FileNotFoundError) as query,
                patch.object(desktop.winreg, 'SetValueEx') as write,
                patch.object(desktop.winreg, 'DeleteValue') as delete,
            ):
                self.assertFalse(startup.enabled())
                startup.set_enabled(True)
                creating.assert_called_once_with(desktop.winreg.HKEY_CURRENT_USER, desktop.RUN_KEY, 0, desktop.winreg.KEY_SET_VALUE)
                write.assert_called_once_with(key.__enter__(), startup.name, 0, desktop.winreg.REG_SZ, startup.command)
                query.side_effect = None
                query.return_value = (startup.command, desktop.winreg.REG_SZ)
                self.assertTrue(startup.enabled())
                startup.set_enabled(False)
                opening.assert_called_with(desktop.winreg.HKEY_CURRENT_USER, desktop.RUN_KEY, 0, desktop.winreg.KEY_SET_VALUE)
                delete.assert_called_once_with(key.__enter__(), startup.name)

    def test_no_registration_without_the_desktop_executable(self):
        with TemporaryDirectory() as folder:
            startup = desktop.LogonStartup(Path(folder) / 'profile', Path(folder) / 'missing.exe')
            with patch.object(desktop.winreg, 'CreateKeyEx') as create, self.assertRaises(ValueError):
                startup.set_enabled(True)
            create.assert_not_called()


class StartupSettingsTest(unittest.TestCase):
    def test_registry_read_failure_does_not_block_profile_settings(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'config.json'
            path.write_text('{"web_port": 18766}', encoding='utf8')
            logon = Mock(spec=desktop.LogonStartup)
            logon.enabled.side_effect = PermissionError('Startup registry unavailable')
            modules = {
                'config': SimpleNamespace(CONFIG_FILE=path),
                'state': SimpleNamespace(),
                'web_panel': SimpleNamespace(
                    WebHandler=object,
                    _read_config=lambda: json.loads(path.read_text(encoding='utf8')),
                    _atomic_write_json=lambda target, data: target.write_text(json.dumps(data), encoding='utf8'),
                ),
                'werc_adapter': SimpleNamespace(WeRC=object),
            }
            with patch.dict(sys.modules, modules):
                panel = desktop.make_handler('synthetic-session', logon)()
            panel.path = '/api/startup'
            panel.headers = {'X-RCBridge-Session': 'synthetic-session'}
            panel.server = SimpleNamespace(edit_lock=Lock())
            panel.send_json = Mock()

            with self.subTest(method='GET'):
                panel.do_GET()
                panel.send_json.assert_called_once_with({
                    'ok': True, 'launch_at_logon': None,
                    'auto_start_bridge': False, 'window_close_behavior': 'tray',
                })

            persisted = {'web_port': 18766}
            for change, expected in (
                ({'auto_start_bridge': True}, {'auto_start_bridge': True, 'window_close_behavior': 'tray'}),
                ({'window_close_behavior': 'exit'}, {'auto_start_bridge': True, 'window_close_behavior': 'exit'}),
            ):
                with self.subTest(change=change):
                    body = json.dumps(change).encode('utf8')
                    panel.headers['Content-Length'] = str(len(body))
                    panel.rfile = BytesIO(body)
                    panel.send_json.reset_mock()
                    panel.do_POST()
                    persisted.update(change)
                    self.assertEqual(json.loads(path.read_text(encoding='utf8')), persisted)
                    panel.send_json.assert_called_once_with({'ok': True, 'launch_at_logon': None, **expected})
            logon.set_enabled.assert_not_called()
