import asyncio
import contextlib
import json
import ssl
import tempfile
import urllib.parse
import uuid
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from enum import IntEnum, StrEnum
from json import dumps
from pathlib import Path
from typing import Any, Self, cast
from urllib.parse import urljoin

import pyjson5 as json5
import tenacity
from aiohttp import ClientError, ClientResponse, ClientTimeout, TCPConnector
from opentelemetry.trace import get_tracer
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from cbltest.api import caddy
from cbltest.api.bulk_docs import analyze_bulk_docs_response
from cbltest.api.error import (
    CblEdgeServerBadResponseError,
    CblTestError,
)
from cbltest.api.jsonserializable import JSONDictionary, JSONSerializable
from cbltest.api.syncgateway import (
    AllDocumentsResponse,
    CouchbaseVersion,
    RemoteDocument,
)
from cbltest.assertions import _assert_not_null
from cbltest.httpclient import AsyncHTTPClient
from cbltest.httplog import get_next_writer
from cbltest.jsonhelper import _get_typed_required
from cbltest.logging import cbl_warning
from cbltest.utils import async_retry_assert
from cbltest.version import VERSION


class _EdgeServerModel(BaseModel):
    """A part of the config, keeping keys it does not declare, since Edge Server adds them between versions."""

    model_config = ConfigDict(extra="allow")


class HttpsConfig(_EdgeServerModel):
    """The ``https`` block, whose presence is what makes the Edge Server serve TLS."""

    tls_cert_path: str | None = None
    tls_key_path: str | None = None
    client_cert_path: str | None = None


class AuditConfig(_EdgeServerModel):
    """The ``logging.audit`` block."""

    file: str | None = None
    enable: str | None = None
    disable: str | None = None


class LoggingConfig(_EdgeServerModel):
    """The ``logging`` block."""

    audit: AuditConfig | None = None


class ReplicationConfig(_EdgeServerModel):
    """One entry of ``replications``, which Edge Server starts when it starts."""

    class Auth(_EdgeServerModel):
        """The ``auth`` block, which holds one way to sign in to the remote."""

        user: str | None = None
        password: str | None = None
        session_cookie: str | None = None
        openid_token: str | dict[str, Any] | None = None
        reconnect_on_token_change: bool | None = None
        tls_client_cert: str | None = None
        tls_client_cert_key: str | None = None

    source: str
    target: str
    bidirectional: bool | None = None
    continuous: bool | None = None
    collections: list[str] | dict[str, Any] | None = None
    channels: list[str] | None = None
    doc_ids: list[str] | None = None
    headers: dict[str, str] | None = None
    pinned_cert: str | None = None
    trusted_root_certs: str | None = None
    auth: Auth | None = None


class EdgeServerConfig(_EdgeServerModel):
    """One Edge Server config file."""

    interface: str = "0.0.0.0:59840"
    https: HttpsConfig | None = None
    users: str | None = None
    logging: LoggingConfig | None = None
    replications: list[ReplicationConfig] = []

    @classmethod
    def load(cls, config_file: str | Path) -> "EdgeServerConfig":
        """
        Reads and parses an Edge Server config file, which is JSON5.

        :param config_file: Local path to the config file
        :return: The parsed config
        """
        with open(config_file, encoding="utf-8") as file:
            return cls.model_validate(json5.loads(file.read()))

    @property
    def port(self) -> int:
        """The port the Edge Server listens on."""
        return int(self.interface.split(":")[1])

    @property
    def is_tls(self) -> bool:
        """Whether the Edge Server serves TLS."""
        return self.https is not None

    @property
    def is_mtls(self) -> bool:
        """Whether the Edge Server asks the client for a certificate."""
        return self.https is not None and self.https.client_cert_path is not None

    @property
    def declares_users(self) -> bool:
        """Whether the config declares users, so the Edge Server accepts credentials."""
        return bool(self.users)

    @property
    def audit_log(self) -> str | None:
        """Where the Edge Server writes its audit log, or None if the config declares none."""
        return self.logging.audit.file if self.logging is not None and self.logging.audit is not None else None


class ReplicationActivity(StrEnum):
    """The ``status`` Edge Server reports for a replication."""

    STOPPED = "Stopped"
    OFFLINE = "Offline"
    CONNECTING = "Connecting"
    IDLE = "Idle"
    ACTIVE = "Active"


class LiteCoreErrorDomain(IntEnum):
    """The ``x-litecore-domain`` of a replication error, which says how to read its code."""

    LITECORE = 1
    POSIX = 2
    SQLITE = 3
    FLEECE = 4
    NETWORK = 5
    WEBSOCKET = 6
    """The code is an HTTP status or a WebSocket close code."""
    MBEDTLS = 7


class ReplicationError(_EdgeServerModel):
    """The ``error`` of a replication that failed."""

    message: str = Field(alias="error")
    domain: LiteCoreErrorDomain = Field(alias="x-litecore-domain")
    code: int = Field(alias="x-litecore-code")


class ReplicationStatus(_EdgeServerModel):
    """One replication, as ``/_replicate`` reports it."""

    task_id: int
    status: ReplicationActivity
    source: str
    target: str
    error: ReplicationError | None = None
    progress: int | None = None
    docs_transferred: int | None = None


_REPLICATION_LIST = TypeAdapter(list[ReplicationStatus])


@dataclass(frozen=True)
class ConfigReloadResult:
    """What ``POST /_config/_reload`` answered.  A 422 or 304 is a result here, not an error."""

    status: int
    """The HTTP status: 200 applied, 304 unchanged, 401/403 not an admin, 422 nothing applied"""

    body: dict[str, Any] = field(default_factory=dict)
    """The JSON body, or empty if there was none (as for a 304)"""

    @property
    def reason(self) -> str:
        """Why a reload was refused (``reason`` in the body), or an empty string"""
        return str(self.body.get("reason", ""))

    @property
    def users(self) -> dict[str, Any]:
        """The ``users`` section of a 200 (``added``, ``removed``, ``modified``, ``anonymous_access``)"""
        return cast(dict[str, Any], self.body.get("users", {}))

    @property
    def configuration(self) -> list[list[str]]:
        """The ``configuration`` section of a 200: ``[type, keyspace, item]`` for each config change"""
        return cast(list[list[str]], self.body.get("configuration", []))


class ChangesStream:
    """
    A changes feed that Edge Server keeps open (``longpoll`` with a heartbeat, ``continuous`` or ``sse``),
    read in the background so a test can do other things while it runs.  Use it as an async context
    manager, or call :meth:`close`.
    """

    def __init__(self, response: ClientResponse) -> None:
        self.__response = response
        self.__chunks: list[str] = []
        self.__ended = asyncio.Event()
        self.__task = asyncio.create_task(self.__read())

    @property
    def raw(self) -> str:
        """Everything Edge Server has sent on the feed so far"""
        return "".join(self.__chunks)

    @property
    def ended(self) -> bool:
        """Whether Edge Server has closed the feed (or the connection dropped)"""
        return self.__ended.is_set()

    async def __read(self) -> None:
        try:
            async for chunk in self.__response.content.iter_any():
                self.__chunks.append(chunk.decode(errors="replace"))
        except (ClientError, TimeoutError):
            pass
        finally:
            self.__ended.set()

    async def wait_until_ended(self, timeout: float) -> bool:
        """
        :param timeout: Seconds to wait
        :return: True if the feed ended within `timeout`
        """
        try:
            await asyncio.wait_for(self.__ended.wait(), timeout)
            return True
        except TimeoutError:
            return False

    async def wait_for_text(self, text: str, timeout: float) -> bool:
        """
        :param text: Text to wait for, such as a document ID
        :param timeout: Seconds to wait
        :return: True if `text` arrived on the feed within `timeout`
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while text not in self.raw:
            if self.ended or loop.time() >= deadline:
                return text in self.raw
            await asyncio.sleep(0.25)
        return True

    async def close(self) -> None:
        """Stops reading and closes the connection.  Safe to call more than once."""
        self.__task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self.__task
        self.__response.close()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()


class EdgeServerVersion(CouchbaseVersion):
    """
    A class for parsing Edge Server Version
    """

    def parse(self, input: str) -> tuple[str, int]:
        first_lparen = input.find("(")
        first_rparen = input.find(")", first_lparen + 1)
        if first_lparen == -1 or first_rparen == -1:
            cbl_warning(f"Could not parse Edge Server version string: '{input}'")
            return ("unknown", 0)

        version = input[0:first_lparen].strip()
        if not version:
            cbl_warning(f"Could not extract version from Edge Server version string: '{input}'")
            version = "unknown"
        raw_build = input[first_lparen + 1 : first_rparen].strip()
        try:
            build = int(raw_build.split(";", 1)[0])
        except ValueError:
            cbl_warning(f"Could not parse build number from Edge Server version string: '{input}'")
            build = 0

        return (version, build)


class BulkDocOperation(JSONSerializable):
    # optype should be  "create", "update" or "delete". by default it is create
    def __init__(
        self,
        body: dict,
        _id: str | None = None,
        rev: str | None = None,
        optype: str = "create",
    ) -> None:
        if _id is None:
            _id = body.get("_id")
        if optype == "update":
            if _id is None:
                optype = "create"
                _id = str(uuid.uuid4())
            if rev is None:
                raise CblTestError("Update cannot be performed without rev id")
            body["_rev"] = rev
        if optype == "delete":
            if _id is None:
                raise CblTestError("Delete cannot be performed without id")
            if rev is None:
                raise CblTestError("Delete cannot be performed without rev id")
            body["_deleted"] = True
            body["_rev"] = rev
        body["_id"] = _id
        self._body = body
        self._id = _id

    @property
    def body(self) -> dict:
        return self._body

    def to_json(self) -> Any:
        return self._body


class EdgeServer:
    """
    A class for interacting with a given Edge Server instance
    """

    def __init__(
        self,
        url: str,
        config_file: str | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        """
        :param url: Hostname of the Edge Server
        :param config_file: Config the Edge Server is running on, which decides the port
            and the scheme
        :param headers: Headers to send with every request, e.g. `Authorization` from
            :func:`get_basic_auth_headers`.  None for a client that sends no credentials.
        """
        self.__tracer = get_tracer(__name__, VERSION)
        if config_file is None:
            raise CblTestError("Config file cannot be None")
        self.__config = EdgeServerConfig.load(config_file)
        self._caddy = caddy.Caddy(url)
        self.__secure: bool = self.__config.is_tls
        self.__mtls: bool = self.__config.is_mtls
        self.__hostname: str = url
        self.__port: int = self.__config.port
        ws_scheme = "wss://" if self.__secure else "ws://"
        self.__replication_url = f"{ws_scheme}{url}:{self.__port}"
        self.scheme = "https://" if self.__secure else "http://"
        self.__session = self._create_session(headers or {})

    async def close(self) -> None:
        """Close the session this client requests on, and its Caddy's."""
        await self.__session.close()
        await self._caddy.close()

    @property
    def hostname(self) -> str:
        return self.__hostname

    @property
    def caddy(self) -> caddy.Caddy:
        """Gets the Caddy file server running alongside this Edge Server"""
        return self._caddy

    @property
    def audit_log_path(self) -> str:
        """
        Where the running config writes its audit log on the Edge Server host.

        :raises CblTestError: If the config declares no audit log
        """
        audit_log = self.__config.audit_log
        if audit_log is None:
            raise CblTestError(f"Edge Server [{self.__hostname}] runs a config that declares no audit log")

        return audit_log

    def _create_session(self, headers: Mapping[str, str]) -> AsyncHTTPClient:
        """Create a session that sends `headers` with every request."""
        connector = None
        if self.__secure:
            CERT_DIR = Path.home() / ".cbl_certs"
            ssl_context = ssl.create_default_context(cafile=CERT_DIR / "ca_cert.pem")
            ssl_context.check_hostname = False
            if self.__mtls:
                ssl_context.load_cert_chain(
                    certfile=str(CERT_DIR / "client_cert.pem"),
                    keyfile=str(CERT_DIR / "client_key.pem"),
                )

            connector = TCPConnector(ssl=ssl_context)
        return AsyncHTTPClient(
            f"{self.scheme}{self.__hostname}:{self.__port}",
            headers=headers,
            connector=connector,
        )

    async def _send_request(
        self,
        method: str,
        path: str,
        payload: JSONSerializable | None = None,
        log_failure: bool = True,
    ) -> Any:
        """
        :param log_failure: Whether to log a request that gets no response in testserver.log.  Pass
                            False for a poll that expects failures until the server is up; the HTTP
                            log still records them.
        """
        with self.__tracer.start_as_current_span("send_request", attributes={"http.method": method, "http.path": path}):
            headers = {"Content-Type": "application/json"} if payload is not None else None
            data = "" if payload is None else payload.serialize()
            writer = get_next_writer()
            writer.write_begin(f"Edge Server [{self.__hostname}] -> {method.upper()} {path}", data)
            with writer.record_failure(f"Edge Server [{self.__hostname}] <- {method.upper()} {path}", log=log_failure):
                resp = await self.__session.request(method, path, data=data, headers=headers)
                if resp.content_type.startswith("application/json"):
                    ret_val = await resp.json()
                    data = dumps(ret_val, indent=2)
                else:
                    data = await resp.text()
                    ret_val = data

            writer.write_end(
                f"Edge Server [{self.__hostname}] <- {method.upper()} {path} {resp.status}",
                data,
            )

            if not resp.ok:
                raise CblEdgeServerBadResponseError(
                    resp.status,
                    f"{method} {path} returned {resp.status} for payload {data}",
                    body=data,
                )

            return ret_val

    def keyspace_builder(self, db_name: str = "", scope: str = "", collection: str = "") -> str:
        keyspace = db_name
        if scope:
            keyspace += f".{scope}"
        if collection:
            keyspace += f".{collection}"
        return keyspace

    async def get_version(self) -> CouchbaseVersion:
        resp = await self._send_request("get", "/")
        assert isinstance(resp, dict)
        resp_dict = cast(dict, resp)
        vendor = _get_typed_required(resp_dict, "vendor", dict)
        raw_version = _get_typed_required(vendor, "version", str)
        return EdgeServerVersion(raw_version)

    async def get_all_documents(
        self,
        db_name: str,
        scope: str = "",
        collection: str = "",
        descending: bool = False,
        endkey: str | None = None,
        keys: list[str] | None = None,
        startkey: str | None = None,
        include_docs: bool = False,
    ) -> AllDocumentsResponse:
        with self.__tracer.start_as_current_span(
            "get_all_documents",
            attributes={
                "cbl.database.name": db_name,
                "cbl.scope.name": scope,
                "cbl.collection.name": collection,
            },
        ):
            keyspace = self.keyspace_builder(db_name, scope, collection)
            query_params = []
            if descending:
                query_params.append("descending=true")
            if endkey:
                query_params.append(f"endkey={urllib.parse.quote(endkey)}")
            if keys:
                keys_json = json.dumps(keys)  # Convert to JSON
                encoded_keys = urllib.parse.quote(keys_json)  # URL-encode
                query_params.append(f"keys={encoded_keys}")
            if startkey:
                query_params.append(f"startkey={urllib.parse.quote(startkey)}")
            if include_docs:
                query_params.append("include_docs=true")
            request_url = f"?{'&'.join(query_params)}" if query_params else ""
            resp = await self._send_request("get", f"/{keyspace}/_all_docs{request_url}")
            assert isinstance(resp, dict)
            return AllDocumentsResponse(cast(dict, resp))

    async def wait_for_documents(
        self,
        db_name: str,
        doc_ids: Collection[str],
        *,
        scope: str = "",
        collection: str = "",
        deleted: bool = False,
        since: int = 0,
    ) -> dict[str, dict]:
        """
        Retry the changes feed until every doc in doc_ids has appeared in the wanted state,
        then return the entry that matched for each.  Raises TimeoutError if they have not
        all arrived within 60s.

        Each poll resumes from the last one's `last_seq`, so a document is matched once and
        never looked at again.  When the documents are already on the feed in another state,
        pass `since` so that those earlier entries cannot satisfy the wait.

        :param db_name: The name of the Edge Server database to query
        :param doc_ids: The documents to wait for
        :param scope: The scope to use when querying Edge Server
        :param collection: The collection to use when querying Edge Server
        :param deleted: If True, wait for each document to appear as a tombstone instead of alive
        :param since: Start the wait from this sequence instead of the beginning of the feed
        """
        wanted = set(doc_ids)
        found: dict[str, dict] = {}
        state = "tombstoned" if deleted else "present"

        async def _poll() -> dict[str, dict]:
            nonlocal since
            changes = await self.changes_feed(db_name, scope, collection, since=since)
            since = changes["last_seq"]
            for entry in changes["results"]:
                if entry["id"] in wanted and entry.get("deleted", False) == deleted:
                    found[entry["id"]] = entry

            missing = wanted - found.keys()
            assert not missing, f"Documents not {state} on {self.hostname} in {db_name}: {sorted(missing)}"
            return dict(found)

        return await async_retry_assert(_poll, tenacity.wait_fixed(1), tenacity.stop_after_delay(60))

    async def delete_document(
        self,
        doc_id: str,
        revid: str,
        db_name: str,
        scope: str = "",
        collection: str = "",
        expires: int = 0,
        ttl: int = 0,
    ) -> Any:
        with self.__tracer.start_as_current_span(
            "delete_document",
            attributes={
                "cbl.database.name": db_name,
                "cbl.scope.name": scope,
                "cbl.collection.name": collection,
                "cbl.document.id": doc_id,
            },
        ):
            keyspace = self.keyspace_builder(db_name, scope, collection)
            params = [f"rev={revid}"]
            if expires != 0:
                params.append(f"expires={expires}")
            if ttl != 0:
                params.append(f"ttl={ttl}")
            qp = "?" + "&".join(params)
            return await self._send_request("delete", f"/{keyspace}/{doc_id}{qp}")

    async def get_document(
        self,
        db_name: str,
        doc_id: str,
        scope: str = "",
        collection: str = "",
        revid: str | None = None,
    ) -> RemoteDocument:
        with self.__tracer.start_as_current_span(
            "get_document",
            attributes={
                "cbl.database.name": db_name,
                "cbl.scope.name": scope,
                "cbl.collection.name": collection,
                "cbl.document.id": doc_id,
            },
        ):
            keyspace = self.keyspace_builder(db_name, scope, collection)
            qp = f"?rev={revid}" if revid else ""
            response = await self._send_request("get", f"/{keyspace}/{doc_id}{qp}")
            if not isinstance(response, dict):
                raise ValueError("Inappropriate response from edge server get /doc (not JSON)")

            return RemoteDocument(cast(dict, response))

    async def wait_for_document_body(
        self,
        db_name: str,
        doc_id: str,
        expected: Mapping[str, Any],
        *,
        scope: str = "",
        collection: str = "",
    ) -> RemoteDocument:
        """
        Retry get_document until the document body holds every key and value in expected,
        then return the document.  Raises the last mismatch or 404 if that has not happened within 60s,
        or any other error at once.  An expected value of None also matches a missing key.

        :param db_name: The name of the Edge Server database to query
        :param doc_id: The document to wait for
        :param expected: The properties the body must hold
        :param scope: The scope to use when querying Edge Server
        :param collection: The collection to use when querying Edge Server
        """

        async def _poll() -> RemoteDocument:
            doc = await self.get_document(db_name, doc_id, scope=scope, collection=collection)
            mismatched = {k: doc.body.get(k) for k, v in expected.items() if doc.body.get(k) != v}
            assert not mismatched, f"{doc_id} on Edge Server does not match {dict(expected)}: {mismatched}"
            return doc

        # A document that has not replicated yet reads as a 404.
        retrying = tenacity.AsyncRetrying(
            wait=tenacity.wait_fixed(1),
            stop=tenacity.stop_after_delay(60),
            retry=tenacity.retry_if_exception(
                lambda e: (
                    isinstance(e, AssertionError) or (isinstance(e, CblEdgeServerBadResponseError) and e.code == 404)
                )
            ),
            reraise=True,
        )
        return await retrying(_poll)

    async def get_all_dbs(self) -> list:
        with self.__tracer.start_as_current_span("get all database"):
            response = await self._send_request("get", "/_all_dbs")
            if isinstance(response, list):
                return response
            raise CblEdgeServerBadResponseError(
                500,
                f"Unexpected response type from _all_dbs: {type(response)}",
                body=str(response),
            )

    async def get_active_tasks(self) -> list:
        with self.__tracer.start_as_current_span("get all active tasks"):
            response = await self._send_request("get", "/_active_tasks")
            if isinstance(response, list):
                return response

            raise CblEdgeServerBadResponseError(
                500,
                f"Unexpected response type from get_active_tasks: {type(response)}",
                body=str(response),
            )

    async def get_db_info(self, db_name: str, scope: str = "", collection: str = "") -> dict:
        with self.__tracer.start_as_current_span(
            "get database info",
            attributes={
                "cbl.database.name": db_name,
                "cbl.scope.name": scope,
                "cbl.collection.name": collection,
            },
        ):
            keyspace = self.keyspace_builder(db_name, scope, collection)
            response = await self._send_request("get", f"/{keyspace}")
            if not isinstance(response, dict):
                raise ValueError("Inappropriate response from edge server get / (not JSON)")

            return cast(dict, response)

    async def start_replication(
        self,
        source: str,
        target: str,
        user: str,
        password: str,
        bidirectional: bool,
        continuous: bool,
        collections: list[str] | None = None,
        channels: list[str] | None = None,
        doc_ids: list[str] | None = None,
        headers: dict[str, str] | None = None,
        trusted_root_certs: str | None = None,
        pinned_cert: str | None = None,
        session_cookie: str | None = None,
        openid_token: str | None = None,
        tls_client_cert: str | None = None,
        tls_client_cert_key: str | None = None,
    ) -> int:
        """
        :return: The task ID of the new replication, for ``replication_status`` and ``stop_replication``
        """
        with self.__tracer.start_as_current_span(
            "Start Replication with Edge Server",
            attributes={
                "cbl.source.name": source,
                "cbl.target.name": target,
                "cbl.collection.name": collections or [],
            },
        ):
            payload: dict[str, Any] = {
                "source": source,
                "target": target,
                "bidirectional": bidirectional,
                "continuous": continuous,
            }
            optional = {"collections": collections, "channels": channels, "doc_ids": doc_ids, "headers": headers}
            payload.update({key: value for key, value in optional.items() if value is not None})

            if trusted_root_certs:
                payload["trusted_root_certs"] = trusted_root_certs
            if pinned_cert:
                payload["pinned_cert"] = pinned_cert
            auth: dict[str, str] = {}
            if user:
                auth["user"] = user
            if password:
                auth["password"] = password
            if session_cookie:
                auth["session_cookie"] = session_cookie
            if openid_token:
                auth["openid_token"] = openid_token
            if tls_client_cert:
                auth["tls_client_cert"] = tls_client_cert
            if tls_client_cert_key:
                auth["tls_client_cert_key"] = tls_client_cert_key
            if auth:
                payload["auth"] = auth

            response = await self._send_request("post", "/_replicate", JSONDictionary(payload))
            if not isinstance(response, dict):
                raise ValueError("Inappropriate response from edge server post /_replicate (not JSON)")

            return int(cast(dict, response)["task_id"])

    async def replication_status(self, replication_id: int) -> ReplicationStatus:
        """
        :param replication_id: The task ID of the replication, as ``start_replication`` returns it.
            Configured replications usually get 1, 2, ... in config file order, but an incoming
            connection that arrives before they start takes the next ID first.
        :raises CblEdgeServerBadResponseError: 404 if no such replication is listed, which includes
            one that stopped about 8 seconds ago or earlier
        """
        with self.__tracer.start_as_current_span(
            "get replication status with Edge Server",
            attributes={"cbl.replicator.id": replication_id},
        ):
            return ReplicationStatus.model_validate(await self._send_request("get", f"/_replicate/{replication_id}"))

    async def all_replication_status(self) -> list[ReplicationStatus]:
        """
        :return: Every listed replication, in no particular order
        """
        with self.__tracer.start_as_current_span("All Replication status with Edge Server"):
            return _REPLICATION_LIST.validate_python(await self._send_request("get", "/_replicate"))

    async def stop_replication(self, replication_id: int) -> None:
        """
        :param replication_id: The task ID of a running replication
        :raises CblEdgeServerBadResponseError: 404 if the replication is unknown or already finished
        """
        with self.__tracer.start_as_current_span(
            "Stop Replication with Edge Server",
            attributes={"cbl.replicator.id": replication_id},
        ):
            response = await self._send_request("delete", f"/_replicate/{replication_id}")

            if response and not isinstance(response, dict):
                raise ValueError("Inappropriate response from edge server stop /_replicate (not JSON)")

    def replication_url(self, db_name: str) -> str:
        _assert_not_null(db_name, "db_name")
        return urljoin(self.__replication_url, db_name)

    async def changes_feed(
        self,
        db_name: str,
        scope: str = "",
        collection: str = "",
        since: int | None = 0,
        feed: str | None = "normal",
        limit: int | None = None,
        filter_type: str | None = None,
        doc_ids: list[str] | None = None,
        include_docs: bool | None = False,
        active_only: bool | None = False,
        descending: bool | None = False,
        heartbeat: int | None = None,
        timeout: int | None = None,
    ) -> dict:
        with self.__tracer.start_as_current_span(
            "Changes feed",
            attributes={
                "cbl.database.name": db_name,
                "cbl.scope.name": scope,
                "cbl.collection.name": collection,
                "since": since or 0,
            },
        ):
            body = {
                "since": since,
                "feed": feed,
                "limit": limit,
                "filter": filter_type,
                "doc_ids": doc_ids,
                "include_docs": include_docs,
                "active_only": active_only,
                "descending": descending,
                "heartbeat": heartbeat,
                "timeout": timeout,
            }
            payload = {k: v for k, v in body.items() if v is not None}
            keyspace = self.keyspace_builder(db_name, scope, collection)
            response = await self._send_request("post", f"{keyspace}/_changes", payload=JSONDictionary(payload))

            if not isinstance(response, dict):
                raise ValueError("Inappropriate response from edge server post /_changes (not JSON)")

            return cast(dict, response)

    async def named_query(
        self,
        db_name: str,
        scope: str = "",
        collection: str = "",
        name: str | None = None,
        params: dict | None = None,
    ) -> list:
        with self.__tracer.start_as_current_span(
            "Named query",
            attributes={
                "cbl.database.name": db_name,
                "cbl.scope.name": scope,
                "cbl.collection.name": collection,
            },
        ):
            keyspace = self.keyspace_builder(db_name, scope, collection)
            payload = {}
            if params:
                for key, value in params.items():
                    payload[key] = value
            response = await self._send_request("post", f"/{keyspace}/_query/{name}", payload=JSONDictionary(payload))

            if isinstance(response, list):
                return response

            raise CblEdgeServerBadResponseError(
                500,
                f"Unexpected response type from named query: {type(response)}",
                body=str(response),
            )

    async def adhoc_query(
        self,
        db_name: str,
        scope: str = "",
        collection: str = "",
        query: str | None = None,
        params: dict[str, Any] | None = None,
    ) -> list:
        with self.__tracer.start_as_current_span(
            "Adhoc query",
            attributes={
                "cbl.database.name": db_name,
                "cbl.scope.name": scope,
                "cbl.collection.name": collection,
            },
        ):
            payload: dict[str, Any] = {"query": query}
            if params is not None:
                payload["params"] = params
            keyspace = self.keyspace_builder(db_name, scope, collection)
            response = await self._send_request("post", f"/{keyspace}/_query", payload=JSONDictionary(payload))

            if isinstance(response, list):
                return response

            raise CblEdgeServerBadResponseError(
                500,
                f"Unexpected response type from adhoc query: {type(response)}",
                body=str(response),
            )

    async def add_document_auto_id(
        self,
        document: dict,
        db_name: str,
        scope: str = "",
        collection: str = "",
        expires: int = 0,
        ttl: int = 0,
    ) -> dict:
        with self.__tracer.start_as_current_span(
            "add document with auto ID",
            attributes={
                "cbl.database.name": db_name,
                "cbl.scope.name": scope,
                "cbl.collection.name": collection,
            },
        ):
            keyspace = self.keyspace_builder(db_name, scope, collection)
            params = []
            if expires != 0:
                params.append(f"expires={expires}")
            if ttl != 0:
                params.append(f"ttl={ttl}")
            qp = "?" + "&".join(params) if params else ""

            response = await self._send_request("post", f"/{keyspace}/{qp}", payload=JSONDictionary(document))

            if not isinstance(response, dict):
                raise ValueError("Inappropriate response from edge server add doc auto ID (not JSON)")

            return cast(dict, response)

    # single create or update . For update provide rev_id
    async def put_document_with_id(
        self,
        document: dict,
        id: str,
        db_name: str,
        scope: str = "",
        collection: str = "",
        rev: str | None = None,
        expires: int = 0,
        ttl: int = 0,
    ) -> dict:
        with self.__tracer.start_as_current_span(
            "add document with ID",
            attributes={
                "cbl.database.name": db_name,
                "cbl.scope.name": scope,
                "cbl.collection.name": collection,
            },
        ):
            keyspace = self.keyspace_builder(db_name, scope, collection)

            if rev:
                document["_rev"] = rev
            params = []
            if rev:
                params.append(f"rev={rev}")
            if expires != 0:
                params.append(f"expires={expires}")
            if ttl != 0:
                params.append(f"ttl={ttl}")

            qp = "?" + "&".join(params) if params else ""

            response = await self._send_request("put", f"/{keyspace}/{id}{qp}", payload=JSONDictionary(document))

            if not isinstance(response, dict):
                raise ValueError("Inappropriate response from edge server add doc (not JSON)")

            return cast(dict, response)

    async def delete_sub_document(
        self,
        id: str,
        revid: str,
        key: str,
        db_name: str,
        scope: str = "",
        collection: str = "",
    ) -> dict:
        with self.__tracer.start_as_current_span(
            "delete sub-document",
            attributes={
                "cbl.database.name": db_name,
                "cbl.scope.name": scope,
                "cbl.collection.name": collection,
            },
        ):
            # Perform the DELETE request to the edge server
            keyspace = self.keyspace_builder(db_name, scope, collection)
            response = await self._send_request("delete", f"{keyspace}/{id}/{key}?rev={revid}")

            if not isinstance(response, dict):
                raise ValueError("Inappropriate response from edge server delete sub-document (not JSON)")

            return cast(dict, response)

    async def put_sub_document(
        self,
        id: str,
        revid: str,
        key: str,
        db_name: str,
        scope: str = "",
        collection: str = "",
        value: Any = None,
    ) -> dict:
        with self.__tracer.start_as_current_span(
            "put sub-document",
            attributes={
                "cbl.database.name": db_name,
                "cbl.scope.name": scope,
                "cbl.collection.name": collection,
            },
        ):
            keyspace = self.keyspace_builder(db_name, scope, collection)
            response = await self._send_request(
                "put",
                f"{keyspace}/{id}/{key}?rev={revid}",
                payload=JSONDictionary({key: value}),
            )

            if not isinstance(response, dict):
                raise ValueError("Inappropriate response from edge server put sub-document (not JSON)")

            return cast(dict, response)

    async def get_sub_document(self, id: str, key: str, db_name: str, scope: str = "", collection: str = "") -> Any:
        with self.__tracer.start_as_current_span(
            "get sub-document",
            attributes={
                "cbl.database.name": db_name,
                "cbl.scope.name": scope,
                "cbl.collection.name": collection,
            },
        ):
            keyspace = self.keyspace_builder(db_name, scope, collection)
            return await self._send_request("get", f"{keyspace}/{id}/{key}")

    async def bulk_doc_op(
        self,
        docs: list[BulkDocOperation],
        db_name: str,
        scope: str = "",
        collection: str = "",
        new_edits: bool = True,
    ) -> list:
        with self.__tracer.start_as_current_span(
            "bulk_documents_operation",
            attributes={
                "cbl.database.name": db_name,
                "cbl.scope.name": scope,
                "cbl.collection.name": collection,
            },
        ):
            keyspace = self.keyspace_builder(db_name, scope, collection)
            body = {"docs": [u.body for u in docs], "new_edits": new_edits}
            resp = await self._send_request("post", f"/{keyspace}/_bulk_docs", JSONDictionary(body))

            if not isinstance(resp, list):
                raise CblEdgeServerBadResponseError(
                    500,
                    f"Unexpected response type from _bulk_docs: {type(resp)}",
                    body=str(resp),
                )

            return analyze_bulk_docs_response(resp, CblEdgeServerBadResponseError)

    async def download_log_file(self, log_file: str, local_path: str | Path) -> Path:
        """
        Downloads a log file from the Edge Server host via its Caddy HTTP server
        (port :data:`~cbltest.api.caddy.DEFAULT_PORT`), writing it straight to disk so a log of
        any size never has to fit in memory.

        :param log_file: Path to the log file on the Edge Server host, absolute or relative to Caddy's root
        :param local_path: Local path to write the log file to
        :return: The local path the log file was written to
        :raises FileNotFoundError: If the log file does not exist
        :raises CblTimeoutError: If the transfer stops making progress
        :raises CblTestError: For other HTTP or network errors
        """
        with self.__tracer.start_as_current_span("download_log_file", attributes={"cbl.log_file": log_file}):
            return await self._caddy.download(log_file.lstrip("/"), local_path)

    async def check_audit_log(self, search_string: str) -> list[str]:
        """
        Downloads the audit log the running config declares and returns the lines that contain
        search_string.  Matches on raw bytes, one line at a time, so a log of any size never
        has to fit in memory and a record quoting bytes that are not valid UTF-8 still scans.

        :param search_string: String to search for (e.g. audit event id).
        :return: The matching lines, or an empty list if the audit log does not exist
        :raises CblTimeoutError: If the transfer stops making progress
        :raises CblTestError: If the config declares no audit log, or for HTTP or network errors
        """
        log_file = self.audit_log_path
        with (
            self.__tracer.start_as_current_span(
                "check_audit_log",
                attributes={
                    "cbl.search_string": search_string,
                    "cbl.log_file": log_file,
                },
            ),
            tempfile.TemporaryDirectory() as tmpdir,
        ):
            try:
                local_path = await self.download_log_file(log_file, Path(tmpdir) / Path(log_file).name)
            except FileNotFoundError:
                # Nothing was ever logged, so there are no matching lines.  Every other
                # failure raises, or an unreachable host would read as an empty log.
                cbl_warning(f"{log_file} does not exist on {self.__hostname}, treating as empty")
                return []

            needle = search_string.encode()
            with local_path.open("rb") as f:
                return [line.decode(errors="replace").rstrip("\r\n") for line in f if needle in line]

    async def wait_for_replication_status(
        self, *, replication_id: int, status: ReplicationActivity, timeout: float = 60
    ) -> ReplicationStatus:
        """
        Poll a replication until it reports ``status``.

        :param replication_id: The task ID of the replication, see ``replication_status``
        :param status: The status that ends the wait
        :param timeout: Seconds to wait in total
        :return: The replication's status
        :raises TimeoutError: If the replication does not reach ``status`` within ``timeout``
        :raises CblEdgeServerBadResponseError: The code of the replication's error if it stops first,
            since a stopped replication never resumes, or 404 if Edge Server does not list it
        """

        async def _poll() -> ReplicationStatus:
            replication = await self.replication_status(replication_id)
            if replication.status == ReplicationActivity.STOPPED and status != ReplicationActivity.STOPPED:
                raise CblEdgeServerBadResponseError(
                    replication.error.code if replication.error is not None else 500,
                    f"Replication {replication_id} on {self.hostname} stopped before reaching {status}: {replication}",
                    body=replication.model_dump_json(by_alias=True),
                )

            assert replication.status == status, (
                f"Replication {replication_id} on {self.hostname} is {replication.status}, expected {status}: {replication}"
            )
            return replication

        return await async_retry_assert(_poll, tenacity.wait_fixed(2), tenacity.stop_after_delay(timeout))

    async def wait_for_idle(self, *, replication_id: int, timeout: float = 60) -> ReplicationStatus:
        """
        :param replication_id: The task ID of the replication, see ``replication_status``
        :param timeout: Seconds to wait in total
        :return: The replication's status
        """
        return await self.wait_for_replication_status(
            replication_id=replication_id, status=ReplicationActivity.IDLE, timeout=timeout
        )

    async def wait_for_replication_error(
        self, *, replication_id: int, domain: LiteCoreErrorDomain, code: int | None = None, timeout: float = 60
    ) -> ReplicationError:
        """
        Wait for a replication to stop with an error, and check that error.

        :param replication_id: The task ID of the replication, see ``replication_status``
        :param domain: The domain the error must be in
        :param code: The code the error must have, or None to accept any code in ``domain``
        :param timeout: Seconds to wait in total
        :return: The replication's error
        :raises AssertionError: If the replication stops with a different error
        :raises TimeoutError: If the replication does not stop with an error within ``timeout``
        """
        expected = domain.name if code is None else f"{domain.name} {code}"

        async def _poll() -> ReplicationStatus:
            replication = await self.replication_status(replication_id)
            # A task that Edge Server restarts, e.g. on a JWT change, reports Stopped before its error
            assert replication.status == ReplicationActivity.STOPPED and replication.error is not None, (
                f"Replication {replication_id} on {self.hostname} has not stopped with an error: {replication}"
            )
            return replication

        replication = await async_retry_assert(_poll, tenacity.wait_fixed(2), tenacity.stop_after_delay(timeout))
        error = replication.error
        assert error is not None and error.domain == domain and (code is None or error.code == code), (
            f"Replication {replication_id} on {self.hostname} stopped without a {expected} error: {replication}"
        )
        return error

    async def reload_config(self) -> ConfigReloadResult:
        """
        Asks Edge Server to re-read its config file and users file (``POST /_config/_reload``).
        Write the files first, e.g. with :func:`EdgeServerManager.write_live_config` and
        :func:`EdgeServerManager.write_file`.

        :return: The status and body; a 304 or 422 is returned, not raised
        """
        with self.__tracer.start_as_current_span("reload_config"):
            writer = get_next_writer()
            writer.write_begin(f"Edge Server [{self.__hostname}] -> POST /_config/_reload", "")
            resp = await self.__session.request("post", "/_config/_reload")
            async with resp:
                text = await resp.text()
            writer.write_end(f"Edge Server [{self.__hostname}] <- POST /_config/_reload {resp.status}", text)
            body: Any = {}
            if text and resp.content_type.startswith("application/json"):
                with contextlib.suppress(ValueError):
                    body = json.loads(text)
            return ConfigReloadResult(resp.status, body if isinstance(body, dict) else {})

    async def open_changes_stream(
        self,
        db_name: str,
        scope: str = "",
        collection: str = "",
        *,
        feed: str = "sse",
        heartbeat_ms: int = 5000,
        doc_ids: list[str] | None = None,
    ) -> ChangesStream:
        """
        Opens a changes feed that stays open, from the current sequence (``since=now``).  Edge Server
        sends a heartbeat, so the feed has no timeout: a ``longpoll`` ends with the first change (pass
        `doc_ids` to wait for specific documents only), ``continuous`` and ``sse`` run until closed.

        :param feed: ``longpoll``, ``continuous`` or ``sse``
        :param heartbeat_ms: Heartbeat interval in ms (Edge Server clamps it to 5000-60000)
        :param doc_ids: Only report these documents (``filter=doc_ids``)
        :raises CblEdgeServerBadResponseError: If Edge Server refuses the request
        """
        keyspace = self.keyspace_builder(db_name, scope, collection)
        query = {"feed": feed, "since": "now", "heartbeat": str(heartbeat_ms)}
        if doc_ids:
            query["filter"] = "doc_ids"
            query["doc_ids"] = ",".join(doc_ids)
        path = f"/{keyspace}/_changes?{urllib.parse.urlencode(query)}"
        with self.__tracer.start_as_current_span("open_changes_stream", attributes={"cbl.feed": feed}):
            resp = await self.__session.request("get", path, timeout=ClientTimeout(total=None, sock_read=None))
            if resp.status != 200:
                async with resp:
                    text = await resp.text()
                raise CblEdgeServerBadResponseError(resp.status, f"GET {path} returned {resp.status}", body=text)
            return ChangesStream(resp)

    async def create_session(self, db_name: str, one_time: bool | str | None = True) -> dict:
        """
        :param db_name: Database to mint the session for
        :param one_time: True or False to send ``one_time=true`` / ``one_time=false``, a string
            to send verbatim, or None to leave the query parameter off
        :return: The response body, ``{"ok": true, "one_time_session_id": "<32 hex chars>"}``
        """
        with self.__tracer.start_as_current_span("create_session", attributes={"es.database.name": db_name}):
            path = f"/{db_name}/_session"
            if one_time is not None:
                value = str(one_time).lower() if isinstance(one_time, bool) else one_time
                path += f"?one_time={urllib.parse.quote(value, safe='')}"
            resp = await self._send_request("post", path)
            if not isinstance(resp, dict):
                raise CblEdgeServerBadResponseError(
                    500, f"Unexpected response type from POST {path}: {type(resp)}", body=str(resp)
                )
            return cast(dict, resp)
