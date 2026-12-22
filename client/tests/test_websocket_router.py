import asyncio
import contextlib
import re
import socket

import aiohttp
import pytest
from cbltest.websocket_router import WebSocketRouter, is_native_ws_url

JS_URL = "http://10.0.0.5:5173"
RN_URL = "ws://localhost:8765/ws1"


def test_is_native_ws_url() -> None:
    assert is_native_ws_url(RN_URL)
    assert not is_native_ws_url(JS_URL)


class TestEnsureConnected:
    @pytest.mark.asyncio
    async def test_returns_at_once_for_a_url_it_does_not_route(self) -> None:
        router = WebSocketRouter([RN_URL])

        await router.ensure_connected("ws://localhost:8765/ws9", timeout=0.01)

    @pytest.mark.asyncio
    async def test_raises_when_the_test_server_does_not_connect(self) -> None:
        router = WebSocketRouter([RN_URL])

        with pytest.raises(ConnectionError, match="did not reconnect"):
            await router.ensure_connected(RN_URL, timeout=0.01)


class TestBeginReconnect:
    @pytest.mark.asyncio
    async def test_fails_only_the_requests_to_that_url(self) -> None:
        router = WebSocketRouter([JS_URL, RN_URL])
        to_rn = router.register(1, RN_URL)
        to_js = router.register(2, JS_URL)

        router.begin_reconnect(RN_URL)

        with pytest.raises(ConnectionError, match=re.escape(f"connection to {RN_URL} lost")):
            await to_rn
        assert not to_js.done()


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def _say_hello(session: aiohttp.ClientSession, port: int, device: str) -> aiohttp.ClientWebSocketResponse:
    """Connect to the router as *device*, retrying while the router starts listening."""
    for _ in range(100):
        try:
            ws = await session.ws_connect(f"ws://127.0.0.1:{port}/")
        except aiohttp.ClientConnectionError:
            await asyncio.sleep(0.05)
            continue
        await ws.send_json({"device": device})
        return ws
    raise AssertionError(f"The router never listened on port {port}")


class TestStart:
    @pytest.mark.asyncio
    async def test_waits_for_every_test_server_when_one_connects_twice(self) -> None:
        port = _free_port()
        router = WebSocketRouter([f"ws://localhost:{port}/ws0", f"ws://localhost:{port}/ws1"])
        start = asyncio.create_task(router.start())
        clients: list[aiohttp.ClientWebSocketResponse] = []
        async with aiohttp.ClientSession() as session:
            try:
                # An app can connect twice after one failed dial
                clients.append(await _say_hello(session, port, "ws0"))
                clients.append(await _say_hello(session, port, "ws0"))
                await asyncio.sleep(0.3)
                assert not start.done(), "start() returned before ws1 connected"

                clients.append(await _say_hello(session, port, "ws1"))
                await asyncio.wait_for(start, timeout=5)
            finally:
                # Close the clients first, so the router has no open connection to wait for
                for ws in clients:
                    await ws.close()
                if start.done():
                    await router.stop()
                else:
                    # start() stops the router itself when it is cancelled
                    start.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await start
