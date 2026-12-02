"""
Changes to Edge Server state, and the `EdgeServer` clients that talk to it.

A client is fixed to one config: the port, the scheme and the credentials it talks on come
from the config it was built with, so take a fresh client after every restart.  The manager
closes every client it hands out.
"""

import base64
import json
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aiofiles
import tenacity
from aiohttp import ClientConnectorError
from opentelemetry.trace import get_tracer

from cbltest.api.edgeserver import EdgeServer, EdgeServerConfig
from cbltest.api.error import CblEdgeServerBadResponseError, CblTestError
from cbltest.api.jsonserializable import JSONDictionary
from cbltest.api.syncgateway import get_basic_auth_headers
from cbltest.configparser import EdgeServerInfo
from cbltest.logging import cbl_warning
from cbltest.shell2http import DEFAULT_SHELL2HTTP_TIMEOUT, Shell2HttpClient
from cbltest.utils import async_retry_assert
from cbltest.version import VERSION

LIVE_CONFIG_PATH = "/opt/couchbase-edge-server/etc/config.json"


async def _read_config(config_file: str) -> dict:
    """Read a local Edge Server config file."""
    async with aiofiles.open(config_file) as f:
        return json.loads(await f.read())


class EdgeServerManager:
    """Changes one Edge Server through the shell2http sidecar on its host."""

    def __init__(self, info: EdgeServerInfo) -> None:
        # What the host was provisioned with, which reset_to_initial_state() goes back to.
        self.__info = info
        self.__tracer = get_tracer(__name__, VERSION)
        self.__sidecar = Shell2HttpClient("Edge Server", info.hostname, error=CblEdgeServerBadResponseError)
        self.__config_file = info.config_path
        self.__clients: list[EdgeServer] = []
        # Whether the host may differ from its provisioned state.  It starts out True,
        # because a previous run may have been interrupted before cleaning up.
        self.__changed = True

    def __str__(self) -> str:
        return self.__info.hostname

    def __declares_users(self) -> bool:
        """Whether the running config declares users.  One that does not rejects any credentials."""
        return EdgeServerConfig.load(self.__config_file).declares_users

    @property
    def changed_since_reset(self) -> bool:
        """
        Whether anything may have changed the host since :func:`reset_to_initial_state`
        last finished.  True until the first reset.

        Every sidecar call but log collection counts, e.g. a restart, a new config or a
        firewall rule.  So does handing out a client, whatever is done with it: a test
        that takes one is expected to write to the Edge Server, by adding documents or
        starting a replication, and requests are not tracked to tell.  A test that only
        reads is unlikely to exist, and one that does pays for a reset it did not need.
        """
        return self.__changed

    @property
    def admin_user(self) -> str:
        """The admin user the host was provisioned with, which :func:`get_admin_client` signs in as."""
        return self.__info.admin_user

    @property
    def admin_password(self) -> str:
        """That admin user's password, for a test that writes its own users file."""
        return self.__info.admin_password

    def get_admin_client(self) -> EdgeServer:
        """
        A client that authenticates as the admin user, or sends no credentials if the running
        config declares no users.  Closed when the manager is.
        """
        self.__changed = True
        return self.__admin_client()

    def __admin_client(self) -> EdgeServer:
        """
        :func:`get_admin_client` for the manager's own reads, which change nothing and so
        leave :attr:`changed_since_reset` alone.
        """
        headers = (
            get_basic_auth_headers(self.__info.admin_user, self.__info.admin_password)
            if self.__declares_users()
            else None
        )
        client = EdgeServer(self.__info.hostname, self.__config_file, headers)
        self.__clients.append(client)
        return client

    async def close(self) -> None:
        """Close the sidecar session and every client handed out."""
        await self.__sidecar.close()
        for client in self.__clients:
            await client.close()
        self.__clients.clear()

    async def _call_sidecar(
        self,
        method: str,
        path: str,
        payload: JSONDictionary | None = None,
        timeout: float = DEFAULT_SHELL2HTTP_TIMEOUT,
        changes_state: bool = True,
    ) -> str:
        """Call a shell2http endpoint on the Edge Server host, raising unless the script succeeded.

        :param timeout: Total HTTP timeout in seconds.  See :meth:`Shell2HttpClient.call`.
        :param changes_state: False for an endpoint that only reads the host, such as log
            collection, which leaves :attr:`changed_since_reset` alone
        :return: The response body, which every endpoint but this one ignores
        """
        if changes_state:
            self.__changed = True
        return await self.__sidecar.call(
            method,
            path,
            data="" if payload is None else payload.serialize(),
            content_type="application/json" if payload is not None else None,
            timeout=timeout,
        )

    async def kill_server(self) -> None:
        """Stop the Edge Server process."""
        with self.__tracer.start_as_current_span("kill edge server"):
            await self._call_sidecar("post", "/kill-edgeserver")

    async def __start_process(self, config_file: str | None) -> None:
        """
        Start the Edge Server on `config_file`, or on whatever the host already holds, and
        wait for it to answer and to list the replications in that config.
        """
        config = await _read_config(config_file) if config_file else {}
        await self._call_sidecar("post", "/start-edgeserver", JSONDictionary(config))
        if config_file is not None:
            self.__config_file = config_file

        async with self.get_anonymous_client() as probe:
            await self.__wait_until_serving(probe)
        await self.__wait_until_replications_listed()

    async def __wait_until_replications_listed(self) -> None:
        """
        Poll ``GET /_replicate`` until it lists every replication in the running config.  Edge
        Server creates them a few ms after it starts to listen.  It lists one that cannot
        connect, but never one it rejects, such as one whose target database the config lacks.
        """
        expected = len(EdgeServerConfig.load(self.__config_file).replications)
        if expected == 0:
            return

        client = self.__admin_client()

        async def _poll() -> None:
            listed = await client.all_replication_status()
            assert len(listed) >= expected, (
                f"Edge Server {self} lists {len(listed)} of the {expected} replications in {self.__config_file}: {listed}"
            )

        await async_retry_assert(_poll, tenacity.wait_fixed(0.1), tenacity.stop_after_delay(10))

    @tenacity.retry(
        wait=tenacity.wait_fixed(1),
        stop=tenacity.stop_after_delay(60),
        reraise=True,
        retry=tenacity.retry_if_exception_type(ClientConnectorError),
    )
    async def __wait_until_serving(self, client: EdgeServer) -> None:
        """
        Poll ``GET /`` until the Edge Server answers.  /start-edgeserver returns once the
        process exists, which is before it is listening.
        """
        try:
            await client._send_request("get", "/", log_failure=False)
        except CblEdgeServerBadResponseError:
            # A rejection is still an answer, so the Edge Server is serving.  A config
            # that declares users answers 401 here.
            pass

    async def start_server(self, config_file: str | None = None) -> EdgeServer:
        """
        Start the Edge Server process, and return a client on the config it now runs.

        :param config_file: Config to write out before starting, or None to start on
            whatever config the host already holds
        """
        with self.__tracer.start_as_current_span("start edge server"):
            await self.__start_process(config_file)
            return self.get_admin_client()

    async def configure_dataset(self, db_name: str = "db", config_file: str | None = None) -> EdgeServer:
        """
        Restart the Edge Server on `config_file` with a freshly seeded database, and return
        a client for it.

        :param db_name: Dataset to seed, without the .cblite2 extension
        :param config_file: Config to start on, or None for the provisioned one
        """
        with self.__tracer.start_as_current_span("configure edge server dataset"):
            await self.kill_server()
            await self._call_sidecar("post", "/reset-db", JSONDictionary({"filename": f"{db_name}.cblite2"}))
            await self.__start_process(config_file or self.__info.config_path)
            return self.get_admin_client()

    async def add_user(self, name: str, password: str, role: str = "admin") -> None:
        """
        Add a user, restarting the Edge Server so it takes effect.  To talk to the Edge
        Server as that user, use :func:`create_user_client`.

        :param name: The user to add
        :param password: That user's password
        :param role: The role to give the user
        """
        with self.__tracer.start_as_current_span("add edge server user"):
            await self.kill_server()
            payload = {"name": name, "password": password, "role": role}
            await self._call_sidecar("post", "/add-user", JSONDictionary(payload))
            await self.__start_process(None)

    @asynccontextmanager
    async def get_user_client(self, headers: Mapping[str, str]) -> AsyncIterator[EdgeServer]:
        """
        Yields a client that authenticates as an existing user, closing it on exit.
        To add the user first, use :func:`create_user_client`.

        :param headers: Headers that authenticate the user, e.g. from :func:`get_basic_auth_headers`
        """
        if not self.__declares_users():
            raise CblTestError(
                f"Edge Server [{self.__info.hostname}] is running a config that declares no users, "
                "so it would reject any user client"
            )
        self.__changed = True
        client = EdgeServer(self.__info.hostname, self.__config_file, headers)
        try:
            yield client
        finally:
            await client.close()

    @asynccontextmanager
    async def get_anonymous_client(self) -> AsyncIterator[EdgeServer]:
        """Yields a client that sends no credentials, closing it on exit."""
        self.__changed = True
        client = EdgeServer(self.__info.hostname, config_file=self.__config_file)
        try:
            yield client
        finally:
            await client.close()

    @asynccontextmanager
    async def create_user_client(self, username: str, password: str, role: str = "admin") -> AsyncIterator[EdgeServer]:
        """
        Add a user, then yield a client that authenticates as them, closing it on exit.

        :param username: The user to add
        :param password: That user's password
        :param role: The role to give the user
        """
        # The client comes first, so a config that declares no users is rejected before
        # add_user restarts the Edge Server.
        async with self.get_user_client(get_basic_auth_headers(username, password)) as client:
            await self.add_user(username, password, role)
            yield client

    async def write_file(self, path: str, content: str | bytes) -> None:
        """
        Write a file on the Edge Server host, for the certificates and tokens a config
        names by path.

        :param path: Absolute path on the host
        :param content: File content.  Bytes are written exactly, so binary files such as
            DER certificates survive; they travel base64-encoded, since the sidecar reads
            its request as JSON text.
        """
        with self.__tracer.start_as_current_span("write file on edge server host"):
            payload: dict[str, str] = {"path": path}
            if isinstance(content, bytes):
                payload["content"] = base64.b64encode(content).decode("ascii")
                payload["encoding"] = "base64"
            else:
                payload["content"] = content

            await self._call_sidecar("post", "/write-file", JSONDictionary(payload))

    async def write_live_config(self, config: Mapping[str, Any]) -> None:
        """
        Overwrite the config file the running Edge Server reads, without restarting it.  Call
        :func:`EdgeServer.reload_config` to apply it.  The client keeps the port and scheme of the
        config it was built with, so do not change ``interface`` or ``https`` this way.

        :param config: The new config
        """
        with self.__tracer.start_as_current_span("write live edge server config"):
            await self.write_file(LIVE_CONFIG_PATH, json.dumps(config, indent=2))

    async def collect_logs(self, output_dir: Path) -> Path:
        """
        Bundle the host's logs, audit logs, live config and system info into an archive,
        then download it.

        :param output_dir: Local directory to download the archive into
        :return: Local path of the downloaded archive
        """
        with self.__tracer.start_as_current_span("collect edge server logs"):
            timestamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
            safe_host = self.__info.hostname.replace(".", "-").replace(":", "-")
            filename = f"es-collect-{safe_host}-{timestamp}.tar.gz"
            response = await self._call_sidecar(
                "post", "/collect-logs", JSONDictionary({"filename": filename}), changes_state=False
            )
            # tar reports a file that changed as it was read, which still leaves a usable
            # archive.  A body that is not the JSON the script emits is not worth losing it over.
            with suppress(json.JSONDecodeError, AttributeError):
                if warnings := json.loads(response).get("warnings"):
                    cbl_warning(f"Edge Server [{self.__info.hostname}] archived its logs with warnings: {warnings}")

            client = self.__admin_client()
            return await client.caddy.download(f"collect/{filename}", output_dir / filename)

    async def set_firewall_rules(self, allow: list[str] | None = None, deny: list[str] | None = None) -> None:
        """
        Add firewall rules to the host, to cut it off from a Sync Gateway.

        :param allow: The IPs allowed to reach the Edge Server
        :param deny: The IPs denied access to the Edge Server
        """
        with self.__tracer.start_as_current_span("set edge server firewall rules"):
            payload: dict[str, list[str]] = {}
            if allow:
                payload["allow"] = allow
            if deny:
                payload["deny"] = deny
            await self._call_sidecar("post", "/firewall", JSONDictionary(payload))

    async def reset_firewall(self) -> None:
        """Drop every firewall rule on the host."""
        with self.__tracer.start_as_current_span("reset edge server firewall"):
            await self._call_sidecar("post", "/firewall")

    async def reset_to_initial_state(self) -> None:
        """
        Restore the config, admin credentials, databases and audit logs the host was
        provisioned with.  Files written through :func:`write_file`, and users added, remain.
        """
        with self.__tracer.start_as_current_span("reset edge server"):
            # First: a leftover DROP rule hides the host from everything below.
            await self.reset_firewall()
            await self.kill_server()
            await self._call_sidecar("post", "/reset-all-dbs")
            await self.__start_process(self.__info.config_path)
            self.__changed = False
