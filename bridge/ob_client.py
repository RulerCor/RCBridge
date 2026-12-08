"""
OneBot WebSocket 客户端模块。

维护到 AstrBot aiocqhttp 服务端的 WebSocket 长连接，
推送事件并从 AstrBot 接收 API 请求。
"""

import asyncio
import json
import logging
import threading

import websockets

import state
import config
from ob_protocol import _handle_ob_api

log = logging.getLogger("ob11-bridge")


class OneBotClient(threading.Thread):
    def __init__(self, stop_requested):
        super().__init__(daemon=True, name="ob11-client")
        self.stop_requested = stop_requested
        self._cancel_target = None

    def request_stop(self):
        self.stop_requested.set()
        target = self._cancel_target
        if target is None:
            return
        loop, task = target

        def cancel():
            if not task.cancelling():
                task.cancel()

        try:
            loop.call_soon_threadsafe(cancel)
        except RuntimeError:
            if not loop.is_closed():
                raise

    def run(self):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        task = loop.create_task(_ob_client_main(self.stop_requested))
        self._cancel_target = (loop, task)
        state._ob_ws_loop = loop
        try:
            # Stop can arrive before the cancellation target is published.
            if self.stop_requested.is_set():
                task.cancel()
            loop.run_until_complete(task)
        except asyncio.CancelledError:
            pass
        finally:
            self._cancel_target = None
            if state._ob_ws_loop is loop:
                state._ob_ws = None
                state._ob_ws_ready.clear()
                state._ob_ws_loop = None
            loop.close()


async def _ob_client_main(stop_requested):
    # A started send may still be running in a thread when its connection closes.
    # Keep it in the same serial queue as the requests from the next connection.
    api_q = asyncio.Queue()
    worker = asyncio.create_task(_api_worker(api_q))
    try:
        await _connect_ob(stop_requested, api_q)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


async def _api_worker(api_q):
    while True:
        ws, item = await api_q.get()
        try:
            if state._ob_ws is not ws:
                continue
            start = asyncio.get_running_loop().time()
            try:
                await _handle_ob_api(item, ws=ws)
            except Exception as error:
                log.error(f"[OB11] 处理 API 异常: {error}")
            elapsed = asyncio.get_running_loop().time() - start
            if elapsed >= 30:
                log.warning(f"[OB11] 单条 API 处理耗时 {elapsed:.1f}s（{item.get('action')}）")
        finally:
            api_q.task_done()


async def _connect_ob(stop_requested, api_q):
    """WebSocket 客户端主协程：连接 AstrBot，发送事件，接收 API 响应。"""
    while not stop_requested.is_set():
        try:
            log.info(f"[OB11] 正在连接 AstrBot: {config.ASTRBOT_OB_URL}")
            async with websockets.connect(
                config.ASTRBOT_OB_URL,
                # 收帧上限：websockets ≥10 默认 1MB。AstrBot 侧发来的 send_group_msg
                # 带图片时是 base64 内联（arknights 公告卡片实测 1.5MB JPEG → ~2MB 帧），
                # 2026-10-03 超帧直接压断连接 → AstrBot 挂满 180s 超时 → 卡片丢失。
                # 抬到 16MB 兜住常规渲染卡片（AstrBot 侧 aiocqhttp 服务端同样不设限）。
                max_size=16 * 1024 * 1024,
                close_timeout=2,
                additional_headers={
                    **({"Authorization": "Bearer " + config.config["onebot_token"]} if config.config.get("onebot_token") else {}),
                    "X-Self-ID": str(state._self_id_int),
                    "X-Client-Role": "Universal",
                    "User-Agent": "OneBot/11",
                }
            ) as ws:
                if stop_requested.is_set():
                    break
                state._ob_ws = ws
                state._ob_ws_ready.set()
                log.info(f"[OB11] ✅ 已连接到 AstrBot")

                # 心跳保活：每 15 秒发 ping
                async def _keepalive():
                    while True:
                        await asyncio.sleep(15)
                        try:
                            await ws.ping()
                        except Exception:
                            break
                ka_task = asyncio.create_task(_keepalive())

                try:
                    # 持续接收 API 请求：这里只入队，慢活在 worker 里顺序做
                    async for raw in ws:
                        try:
                            data = json.loads(raw)
                            if isinstance(data, dict):
                                await api_q.put((ws, data))
                        except json.JSONDecodeError:
                            log.warning(f"[OB11] 收到无效 JSON")
                        except Exception as e:
                            log.error(f"[OB11] 接收异常: {e}")
                finally:
                    state._ob_ws = None
                    state._ob_ws_ready.clear()
                    ka_task.cancel()
                    await asyncio.gather(ka_task, return_exceptions=True)

        except websockets.exceptions.ConnectionClosed:
            log.warning(f"[OB11] 连接断开，5 秒后重连")
        except (ConnectionRefusedError, OSError) as e:
            log.warning(f"[OB11] 无法连接 AstrBot ({e})，5 秒后重试")
        except Exception as e:
            log.error(f"[OB11] 连接异常: {e}")

        if stop_requested.is_set():
            break
        await asyncio.sleep(5)
