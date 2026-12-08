import asyncio
from concurrent.futures import Future
from contextlib import contextmanager
import ctypes
import json
from pathlib import Path
import socket
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'bridge'))
import config
import main
import ob_client
import state


class OneBotLifecycle(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.multiple(
            state, running=False, bridge_instance=None, bridge_thread=None,
            ob_thread=None, sender_instance=None, _ob_ws=None, _ob_ws_loop=None,
            _ob_ws_ready=threading.Event(), stop_event=threading.Event(),
            paused=threading.Event(), clear_werc_files=Mock(),
        ))
        self.enterContext(patch.multiple(
            config, MESSAGE_SOURCE='weflow', ASTRBOT_CONFIG_FILE='',
            ASTRBOT_OB_URL='ws://127.0.0.1:1/', config={'onebot_token': ''},
        ))
        self.enterContext(patch.object(ctypes, 'windll', SimpleNamespace(ole32=Mock()), create=True))
        self.enterContext(patch.object(main, 'create_sender', return_value=object()))
        self.enterContext(patch.object(main, '_check_source', return_value=True))
        self.addCleanup(self._stop_current_run)

    def _stop_current_run(self):
        main._stop_bridge()
        if state.bridge_thread is not None:
            state.bridge_thread.join(timeout=2)

    def _stop_in_background(self):
        result = Future()

        def stop():
            try:
                result.set_result(main._stop_bridge())
            except Exception as exc:
                result.set_exception(exc)

        threading.Thread(target=stop, daemon=True).start()
        return result

    def test_reconnect_preserves_serial_inflight_send_and_response_socket(self):
        async def scenario():
            stop = threading.Event()
            started, release, connected_again, finished = (asyncio.Event() for _ in range(4))
            seen = []

            class Connection:
                def __init__(self, first):
                    self.first = first

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *_):
                    pass

                async def __aiter__(self):
                    if self.first:
                        yield json.dumps({'action': 'first'})
                        await started.wait()
                        yield json.dumps({'action': 'stale'})
                    else:
                        yield json.dumps({'action': 'second'})
                        connected_again.set()
                        await finished.wait()
                        stop.set()

            async def handle(item, *, ws):
                seen.append((item['action'], ws))
                if item['action'] == 'first':
                    started.set()
                    await release.wait()
                else:
                    finished.set()

            old, new = Connection(True), Connection(False)
            sleep = asyncio.sleep

            async def short_reconnect(seconds):
                await sleep(0 if seconds == 5 else seconds)

            with patch.object(ob_client.websockets, 'connect', side_effect=[old, new]), \
                 patch.object(ob_client, '_handle_ob_api', side_effect=handle), \
                 patch.object(ob_client.asyncio, 'sleep', side_effect=short_reconnect):
                task = asyncio.create_task(ob_client._ob_client_main(stop))
                try:
                    await asyncio.wait_for(connected_again.wait(), timeout=1)
                    self.assertEqual(seen, [('first', old)])
                    release.set()
                    await asyncio.wait_for(task, timeout=1)
                    self.assertEqual(seen, [('first', old), ('second', new)])
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

        asyncio.run(scenario())

    def test_idle_sse_reader_owns_close_and_cannot_clear_the_next_run(self):
        old_started = threading.Event()
        new_started = threading.Event()
        release_old_read = threading.Event()
        stream = Mock()
        stream.close.side_effect = lambda: release_old_read.wait(6)

        def listen(bridge):
            if old_started.is_set():
                new_started.set()
                bridge.stop_requested.wait(6)
                return
            bridge._sse_session = stream
            old_started.set()
            try:
                release_old_read.wait(6)
            finally:
                stream.close()
                bridge._sse_session = None

        async def idle_onebot(*args):
            pass

        with patch.object(main.WeFlowBridge, 'listen_sse', listen), \
             patch.object(ob_client, '_ob_client_main', idle_onebot):
            main._start_bridge()
            old_bridge = state.bridge_instance
            old_reader = state.bridge_thread
            try:
                self.assertTrue(old_started.wait(2))
                self._stop_in_background().result(timeout=2)
                self.assertTrue(old_bridge.stop_requested.is_set())
                self.assertTrue(old_reader.is_alive())
                self.assertIsNone(state.bridge_instance)
                stream.close.assert_not_called()

                main._start_bridge()
                new_bridge = state.bridge_instance
                self.assertIsNot(new_bridge, old_bridge)
                self.assertTrue(new_started.wait(2))
                release_old_read.set()
                old_reader.join(timeout=2)
                self.assertFalse(old_reader.is_alive())
                stream.close.assert_called_once_with()
                self.assertIs(state.bridge_instance, new_bridge)
                self.assertTrue(state.running)
                self.assertFalse(new_bridge.stop_requested.is_set())
            finally:
                release_old_read.set()
                old_reader.join(timeout=2)

    def test_stop_cancels_an_unfinished_handshake_and_allows_immediate_start(self):
        listener = self.enterContext(socket.socket())
        listener.bind(('127.0.0.1', 0))
        listener.listen()
        listener.settimeout(2)
        address = f'ws://127.0.0.1:{listener.getsockname()[1]}/'
        self.enterContext(patch.object(config, 'ASTRBOT_OB_URL', address))
        self.enterContext(patch.object(
            main.WeFlowBridge, 'listen_sse', lambda bridge: bridge.stop_requested.wait(6),
        ))

        @contextmanager
        def accept_handshake():
            connection, _ = listener.accept()
            with connection:
                connection.settimeout(2)
                request = bytearray()
                while b'\r\n\r\n' not in request:
                    chunk = connection.recv(4096)
                    self.assertTrue(chunk, 'OneBot disconnected before sending its handshake')
                    request.extend(chunk)
                self.assertTrue(request.startswith(b'GET / HTTP/1.1\r\n'))
                yield

        main._start_bridge()
        with accept_handshake():
            with state.run_lock:
                old_client = state.ob_thread
            self._stop_in_background().result(timeout=2)
            self.assertFalse(old_client.is_alive())
            self.assertIsNone(state._ob_ws_loop)
            self.assertFalse(state._ob_ws_ready.is_set())

            main._start_bridge()
            with accept_handshake():
                with state.run_lock:
                    self.assertIsNot(state.ob_thread, old_client)
                self._stop_in_background().result(timeout=2)

    def test_stop_interrupts_the_normal_reconnect_delay(self):
        in_backoff = threading.Event()
        reported_delay = []

        class Refused:
            async def __aenter__(self):
                raise ConnectionRefusedError('synthetic')

            async def __aexit__(self, *_):
                pass

        real_sleep = asyncio.sleep

        async def sleep(delay):
            reported_delay.append(delay)
            in_backoff.set()
            await real_sleep(delay)

        self.enterContext(patch.object(
            main.WeFlowBridge, 'listen_sse', lambda bridge: bridge.stop_requested.wait(6),
        ))
        self.enterContext(patch.object(ob_client.websockets, 'connect', return_value=Refused()))
        self.enterContext(patch.object(ob_client.asyncio, 'sleep', sleep))
        main._start_bridge()
        self.assertTrue(in_backoff.wait(2))
        self._stop_in_background().result(timeout=2)
        self.assertEqual(reported_delay, [5])
        self.assertIsNone(state.ob_thread)
        self.assertIsNone(state._ob_ws_loop)
