import re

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
