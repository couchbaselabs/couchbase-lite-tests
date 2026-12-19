import asyncio
import json
import re
import socket
import time
from asyncio import Future, wait_for
from contextlib import AsyncExitStack
from logging import FileHandler, Formatter, getLogger
from pathlib import Path
from typing import cast
from urllib.parse import urlencode, urlparse

import netifaces
from aiohttp import web
from playwright.async_api import Browser, ConsoleMessage, async_playwright

from cbltest.globals import CBLPyTestGlobal
from cbltest.logging import cbl_error, cbl_info, cbl_warning


def _format_console(msg: ConsoleMessage) -> str:
    """Applies console.log style substitutions to LogTape output, dropping the CSS that %c consumes"""
    args = [str(arg) for arg in msg.args]
    # LogTape's format string always starts with %c; other first arguments may not be strings
    if not args or not args[0].startswith("%c"):
        return msg.text

    remaining = iter(args[1:])

    def substitute(match: re.Match[str]) -> str:
        spec = match.group(1)
        if spec == "%":
            return "%"

        value = next(remaining, None)
        if value is None:
            return match.group(0)

        return "" if spec == "c" else value

    formatted = re.sub(r"%([%csdifoO])", substitute, args[0])
    return " ".join([formatted, *remaining])


def is_native_ws_url(url: str) -> bool:
    """A ws:// URL names a test server that dials the router itself (an app such as
    React Native). An http:// URL names a JS browser page that the router opens."""
    return urlparse(url).scheme == "ws"


class WebSocketRouter:
    def __init__(self, server_urls: list[str]) -> None:
        self.__app = web.Application()
        self.__app.router.add_get("/", self._websocket_handler)
        # Each in-flight request with the URL of the test server it was sent to
        self.__pending: dict[int, tuple[str, Future]] = {}
        self.__close_tasks: set[asyncio.Future[None]] = set()
        self.__server_urls = server_urls
        self.__connections: dict[str, web.WebSocketResponse] = {}
        self.__runner = web.AppRunner(self.__app)
        self.__stopping = False
        self.__browser_cleanup = AsyncExitStack()
        self.__browser_log_path = Path("browser_log")
        self.__connected_events: dict[str, asyncio.Event] = {url: asyncio.Event() for url in server_urls}

    async def _open_tdk_page(self, browser: Browser, url: str, device: str, query: str) -> None:
        self.__browser_log_path.mkdir(exist_ok=True)
        handler = FileHandler(self.__browser_log_path / f"{device}.log", mode="w", encoding="utf-8")
        handler.setFormatter(Formatter("%(asctime)s %(message)s"))
        browser_log = getLogger(f"CBL.browser.{device}")
        browser_log.propagate = False
        browser_log.addHandler(handler)
        self.__browser_cleanup.callback(handler.close)
        self.__browser_cleanup.callback(browser_log.removeHandler, handler)

        def write_log(level: str, text: str) -> None:
            browser_log.info(f"[{level}] {text}")
            if level in ("error", "pageerror", "crash"):
                cbl_error(f"[{url}] {text}", include_stack=False)

        # A context per device keeps each test server's browser storage separate
        context = await browser.new_context(ignore_https_errors=True)
        page = await context.new_page()
        page.on("console", lambda msg: write_log(msg.type, _format_console(msg)))
        page.on("pageerror", lambda err: write_log("pageerror", str(err)))
        page.on("crash", lambda _: write_log("crash", "TDK page crashed"))
        # The WebSocket connect timeout in start() decides success, not the page load
        await page.goto(f"{url}/tdk.html?{query}", wait_until="commit")

    async def start(self) -> None:
        if len(self.__server_urls) == 0:
            cbl_info("No WS test servers to connect to; skipping router start")
            return

        self.__stopping = False
        await self.__runner.setup()

        # Native WebSocket test servers (ws:// URLs, e.g. React Native) connect back to a
        # fixed port given in their URL. Otherwise let the OS choose one.
        bind_port = next(
            (urlparse(u).port or 0 for u in self.__server_urls if is_native_ws_url(u)),
            0,
        )

        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("", bind_port))
        sock.listen(128)
        site = web.SockSite(self.__runner, sock)
        chosen_port = sock.getsockname()[1]
        await site.start()
        cbl_info(f"WebSocket router listening on port {chosen_port}")

        try:
            browser: Browser | None = None
            # Only the JS test server needs a browser page; native WebSocket test servers launch themselves
            needs_browser = any(not is_native_ws_url(u) for u in self.__server_urls)
            if CBLPyTestGlobal.auto_start_tdk_page and needs_browser:
                playwright = await self.__browser_cleanup.enter_async_context(async_playwright())
                browser = await playwright.chromium.launch()
                self.__browser_cleanup.push_async_callback(browser.close)

            for ws_index, url in enumerate(self.__server_urls):
                cbl_info(f"Connecting to test server at {url}...")
                is_native_ws = is_native_ws_url(url)
                timeout = 90 if is_native_ws else 30
                if not is_native_ws:
                    # The JS test page learns the router's address from its query string
                    local_ip = self._lookup_ip(url)
                    params = {
                        "tdkURL": f"ws://{local_ip}:{chosen_port}/",
                        "autostart": "true",
                        "device": f"ws{ws_index}",
                    }
                    if browser is not None:
                        await self._open_tdk_page(browser, url, params["device"], urlencode(params))

                t0 = time.monotonic()
                try:
                    await self._wait_for_connection(url, timeout)
                except TimeoutError:
                    cbl_error(f"No connection from {url} after {time.monotonic() - t0:.1f}s (limit {timeout}s)")
                    raise
                cbl_info(f"Connected to test server at {url} (took {time.monotonic() - t0:.1f}s)")
        except BaseException:
            await self.stop()
            raise

    async def _wait_for_connection(self, url: str, timeout: float) -> None:
        """Wait until the test server at *url* has connected, logging a heartbeat every 10 s.

        Each URL has its own event, so a test server that connects twice (an app can retry
        twice after one failed dial) cannot stand in for one that has not connected yet.
        """
        event = self.__connected_events[url]
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            chunk = min(10.0, remaining)
            try:
                await wait_for(event.wait(), timeout=chunk)
                return
            except TimeoutError:
                elapsed = timeout - (deadline - time.monotonic())
                cbl_info(
                    f"Still waiting for {url} to connect ({elapsed:.0f}s elapsed, {timeout - elapsed:.0f}s remaining)"
                )

    async def stop(self) -> None:
        self.__stopping = True

        # Close the pages first, so that they do not report the shutdown of the sockets as an error
        try:
            await self.__browser_cleanup.aclose()
        except Exception as e:
            cbl_warning(f"Failed to shut down the TDK browser ({e})")

        for ws in list(self.__connections.values()):
            if not ws.closed:
                try:
                    await ws.close(code=1001, message=b"Server shutting down")
                except Exception:
                    pass

        if self.__runner:
            await self.__runner.cleanup()

        for _, fut in self.__pending.values():
            if not fut.done():
                fut.set_exception(RuntimeError("WebSocket router stopped before response received"))

        self.__pending.clear()

    async def ensure_connected(self, url: str, timeout: float = 120.0) -> None:
        """Wait until a live WebSocket connection for *url* is available.

        Returns immediately if already connected; blocks while a reconnect
        is in progress.
        """
        event = self.__connected_events.get(url)
        if event is None or event.is_set():
            return
        cbl_info(f"Waiting up to {timeout:.0f}s for test server to reconnect at {url}")
        try:
            await wait_for(event.wait(), timeout=timeout)
        except TimeoutError:
            raise ConnectionError(f"Device at {url} did not reconnect within {timeout:.0f} s") from None

    def get_websocket_for_write(self, url: str) -> web.WebSocketResponse:
        if not self.is_known_ws_url(url):
            raise IndexError(f"No WebSocket connection for the given URL ({url})")

        return self.__connections[url]

    def is_known_ws_url(self, url: str) -> bool:
        return url in self.__connections

    async def _websocket_handler(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(protocols=request.headers.getall("Sec-WebSocket-Protocol", []))
        await ws.prepare(request)

        current_url: str | None = None

        async for msg in ws:
            if self.__stopping:
                break

            if msg.type == web.WSMsgType.TEXT:
                data = cast(dict, json.loads(msg.data))
                ts_id = data.get("ts_id")
                if ts_id is not None and ts_id in self.__pending:
                    _, future = self.__pending.pop(ts_id)
                    if not future.done():
                        future.set_result(data)
                else:
                    device = data.get("device")
                    if device is not None:
                        try:
                            url_index = int(device[2:])
                            current_url = self.__server_urls[url_index]
                            self.__connections[current_url] = ws
                            self.__connected_events[current_url].set()
                        except (ValueError, IndexError):
                            cbl_error(f"Unknown or invalid device ID received: {device}")
                            await ws.close(message=b"Unknown or invalid device ID")
            elif msg.type == web.WSMsgType.ERROR:
                cbl_error(f"WebSocket connection closed with exception {ws.exception()}")

        # Only act if this ws is still the active connection for the URL.
        # begin_reconnect() may already have dropped it, and a newer connection
        # from the same test server may already have replaced it.
        if current_url is not None and not self.__stopping and self.__connections.get(current_url) is ws:
            cbl_warning(f"WebSocket connection from {current_url} dropped")

            del self.__connections[current_url]
            self.__connected_events[current_url].clear()

            self._fail_pending_futures(current_url)

        return ws

    def unregister(self, ts_id: int) -> None:
        self.__pending.pop(ts_id, None)

    def begin_reconnect(self, url: str) -> None:
        """Drop the connection for *url* after a request to it timed out.

        Called synchronously from send(), so the connected event is cleared before
        send() raises, and the next request's ensure_connected() waits for the test
        server to connect again instead of using the stale connection.  Native
        WebSocket test servers reconnect on their own once the connection closes.
        """
        self.__connected_events[url].clear()

        ws = self.__connections.pop(url, None)
        cbl_warning(f"Request timeout on {url}; closing the connection so the test server reconnects")

        self._fail_pending_futures(url)

        if ws is not None and not ws.closed:
            # Keep a reference until the close finishes, so the task is not garbage collected
            task = asyncio.ensure_future(self._close_quietly(ws))
            self.__close_tasks.add(task)
            task.add_done_callback(self.__close_tasks.discard)

    def register(self, ts_id: int, url: str) -> Future[dict]:
        future: Future[dict] = Future()
        self.__pending[ts_id] = (url, future)
        return future

    def _fail_pending_futures(self, url: str) -> None:
        """Fail the in-flight requests to *url*, whose connection was lost."""
        pending_ids = [ts_id for ts_id, (pending_url, _) in self.__pending.items() if pending_url == url]
        if pending_ids:
            cbl_warning(f"Failing {len(pending_ids)} in-flight request(s) to {url}")
        for ts_id in pending_ids:
            _, fut = self.__pending.pop(ts_id)
            if not fut.done():
                fut.set_exception(ConnectionError(f"WebSocket connection to {url} lost while waiting for response"))

    @staticmethod
    async def _close_quietly(ws: web.WebSocketResponse) -> None:
        try:
            await ws.close(code=1011, message=b"Request timed out, forcing reconnect")
        except Exception:
            pass

    def _lookup_ip(self, remote_url: str) -> str:
        if "localhost" in remote_url:
            return "localhost"

        for interface in netifaces.interfaces():
            if interface == "lo":
                continue

            addr = netifaces.ifaddresses(interface)
            if netifaces.AF_INET in addr:
                if "addr" not in addr[netifaces.AF_INET][0]:
                    continue

                ip = addr[netifaces.AF_INET][0]["addr"]
                if ip.startswith("169.254"):
                    continue

                if not WebSocketRouter._reachable(ip, remote_url.split("/")[2].split(":")[0], 5173):
                    continue

                return ip

        raise RuntimeError("No valid network interface found!")

    @staticmethod
    def _reachable(local_ip: str, remote_host: str, remote_port: int, timeout: float = 0.5) -> bool:
        """Bind to local_ip and attempt a TCP connect; returns True if succeeds or gets a
        connection refused (host reachable), False on timeout / network unreachable."""
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.settimeout(timeout)
                s.bind((local_ip, 0))
                s.connect((remote_host, remote_port))
                return True
        except ConnectionRefusedError:
            return True
        except OSError:
            return False
