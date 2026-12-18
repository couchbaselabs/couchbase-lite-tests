import asyncio
import contextlib
import copy
import functools
import json
import random
import re
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable, Coroutine
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any, Self
from uuid import uuid4

import aiohttp
import bcrypt
import pytest
from cbltest import CBLPyTest
from cbltest.api.cbltestclass import CBLTestClass
from cbltest.api.database import Database
from cbltest.api.edgeserver import BulkDocOperation, ConfigReloadResult, EdgeServer, ReplicationActivity
from cbltest.api.edgeservermanager import LIVE_CONFIG_PATH, EdgeServerManager
from cbltest.api.error import CblEdgeServerBadResponseError, CblRemoteBadResponseError
from cbltest.api.replicator import Replicator
from cbltest.api.replicator_types import (
    ReplicatorActivityLevel,
    ReplicatorAuthenticator,
    ReplicatorBasicAuthenticator,
    ReplicatorCollectionEntry,
    ReplicatorStatus,
    ReplicatorType,
)
from cbltest.api.syncgateway import DatabaseConfig, ScopeConfig, get_basic_auth_headers
from cbltest.api.testserver import TestServer
from cbltest.asyncfile import read_json_file, write_json_file
from cbltest.logging import cbl_info
from cbltest.responses import ServerVariant

SCRIPT_DIR = Path(__file__).parent
# The same base config as test_config_reload.py: travel (hotels, airlines, landmarks; queries hotel_ids and
# airline_ids) and names.  It reads its own users file, so the provisioned users.json is never touched.
BASE_CONFIG = SCRIPT_DIR / "edge_server_config" / "test_config_reload.json"
USERS_FILE = "/home/ec2-user/user/config_reload_users.json"
DB_DIR = "/home/ec2-user/database"
REMOTE_CERT_DIR = "/home/ec2-user/cert/qe_db_reload"
ES_PORT = 59840

PASSWORD = "pass"
RW = ["read", "write"]
R = ["read"]

HOTELS = "travel.hotels"
AIRLINES = "travel.airlines"
LANDMARKS = "travel.landmarks"
EXTRA = "travel.extra"
NAMES = "_default._default"
INV = "inv.items"
BOX = "other.box"
POSTS = "posts.items"
QE_NEW_KEY = "qe-new-password"

FEEDS = ("longpoll", "continuous", "sse")
NEVER_WRITTEN = ["never_written"]
# Audit events for a connection a reload closed: a sync, a changes feed, a `_replicate` task.
CLOSE_EVENTS = ("ReplicationDisconnect", "ChangesFeedEnded", "InterServerReplicationStop")
PULL_ONLY = "Attempting to push to a pull-only replicator"
AUTH_CODES = {10401, 10403}
RETRYING = {ReplicatorActivityLevel.OFFLINE, ReplicatorActivityLevel.CONNECTING}
UNSTEADY = RETRYING | {ReplicatorActivityLevel.STOPPED}
STOPPED_OR_GONE: set[ReplicationActivity | None] = {ReplicationActivity.STOPPED, None}

SGW_DB = "travel"
SGW_INV_DB = "inv"
SGW_USER = "sgw_user"
SGW_CHANNEL = "db_reload"


@functools.cache
def _stable_hash(password: str) -> str:
    """The same bcrypt hash of `password` on every call, so rewriting a users file changes nothing."""
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt(rounds=5)).decode()


def _user(access: dict[str, list[str]]) -> dict[str, Any]:
    return {"password": _stable_hash(PASSWORD), "access": access}


def _admin(password: str = PASSWORD) -> dict[str, Any]:
    return {"password": _stable_hash(password), "roles": ["admin"]}


def _users(es: EdgeServerManager, **changes: dict[str, Any] | None) -> dict[str, Any]:
    """
    The users file every test starts from, with `changes` applied: a user mapped to an entry is added or
    replaced, a user mapped to None is deleted.  Includes the provisioned admin, so the admin client keeps working.
    """
    users: dict[str, Any] = {
        es.admin_user: _admin(es.admin_password),
        "admin2": _admin(),
        "alice": _user({"travel.*": RW, "names.*": RW}),
        "bob": _user({"travel.*": RW, "names.*": RW}),
        "carol": _user({"travel.travel.hotels": RW, "travel.travel.airlines": R}),
        "airline_rw": _user({"travel.travel.airlines": RW}),
    }
    for name, entry in changes.items():
        if entry is None:
            users.pop(name, None)
        else:
            users[name] = entry
    return users


def _fresh_path(name: str) -> str:
    """A database path no other test uses.  /reset-all-dbs deletes it after the test."""
    return f"{DB_DIR}/{name}_{uuid4().hex[:8]}.cblite2"


async def _base_config() -> dict[str, Any]:
    """The base config, with an audit log of its own so each test reads only its own audit events."""
    config = await read_json_file(BASE_CONFIG)
    config["logging"]["audit"]["file"] = f"/home/ec2-user/audit/db_reload_{uuid4().hex[:8]}.txt"
    return config


def _new_db(collections: list[str] | dict[str, Any], path: str | None = None, **settings: Any) -> dict[str, Any]:
    """A database entry with a new file (`create: true`), REST writes, sync and ad hoc queries enabled."""
    return {
        "path": path or _fresh_path("qe"),
        "create": True,
        "enable_client_writes": True,
        "enable_client_sync": True,
        "enable_adhoc_queries": True,
        "collections": collections,
        **settings,
    }


def _with_db(config: dict[str, Any], db: str, **settings: Any) -> dict[str, Any]:
    """A copy of `config` with settings of database `db` set, adding it if missing (None removes a key)."""
    result = copy.deepcopy(config)
    database = result["databases"].setdefault(db, {})
    for key, value in settings.items():
        if value is None:
            database.pop(key, None)
        else:
            database[key] = value
    return result


def _add_db(config: dict[str, Any], db: str, collections: list[str], **settings: Any) -> dict[str, Any]:
    """A copy of `config` with a new database `db` (see _new_db)."""
    return _with_db(config, db, **_new_db(collections, path=_fresh_path(db), **settings))


def _without_db(config: dict[str, Any], db: str) -> dict[str, Any]:
    result = copy.deepcopy(config)
    del result["databases"][db]
    return result


def _without_collection(config: dict[str, Any], collection: str, *queries: str) -> dict[str, Any]:
    """A copy of `config` without `collection` of `travel`, and without the named `queries`."""
    result = copy.deepcopy(config)
    travel = result["databases"]["travel"]
    travel["collections"] = [c for c in travel["collections"] if c != collection]
    for query in queries:
        travel["queries"].pop(query)
    return result


def _travel_collections(config: dict[str, Any], settings: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    """
    A copy of `config` with travel's collections in object form, each with its entry in `settings` (indexes, ttl);
    a collection in `settings` that travel lacks is added.
    """
    collections: dict[str, Any] = {c: {} for c in config["databases"]["travel"]["collections"]}
    return _with_db(config, "travel", collections={**collections, **(settings or {})})


def _change(result: ConfigReloadResult, kind: str, keyspace: str, item: str | None = None) -> bool:
    """Whether a reload result's `configuration` lists [kind, keyspace] (and an item containing `item`)."""
    return any(
        entry[:2] == [kind, keyspace] and (item is None or (len(entry) > 2 and item in entry[2]))
        for entry in result.configuration
    )


class _ReloadEnv:
    """One Edge Server, the config and users file it runs on, and helpers to change, reload and restart them."""

    def __init__(self, es: EdgeServerManager, tmp_path: Path) -> None:
        self.es = es
        self.tmp_path = tmp_path
        self.admin: EdgeServer | None = None

    async def _config_file(self, config: dict[str, Any]) -> str:
        path = self.tmp_path / f"{self.es}_{uuid4().hex[:8]}.json"
        await write_json_file(str(path), config)
        return str(path)

    async def start(self, config: dict[str, Any], users: dict[str, Any]) -> EdgeServer:
        """Write `users` as the users file, and restart Edge Server on `config` with a fresh `travel`."""
        await self.write(users=users)
        self.admin = await self.es.configure_dataset(db_name="travel", config_file=await self._config_file(config))
        return self.admin

    async def restart(self, config: dict[str, Any]) -> EdgeServer:
        """Stop Edge Server and start it on `config`, keeping the databases and the users file."""
        await self.es.kill_server()
        self.admin = await self.es.start_server(await self._config_file(config))
        return self.admin

    async def start_error(self, config: dict[str, Any]) -> str | None:
        """
        Restart Edge Server on `config`; return the error if it fails to start, or None if it starts.  A sidecar
        failure's response body (start-edgeserver.sh's report, with edge.log for an early exit) is included.
        """
        try:
            await self.restart(config)
        except CblRemoteBadResponseError as e:  # The sidecar reports the process exited
            return f"{e}\n{e.body}"
        except Exception as e:  # e.g. nothing listens within the timeout
            return str(e) or type(e).__name__
        return None

    async def write(self, config: dict[str, Any] | None = None, users: dict[str, Any] | None = None) -> None:
        """Write a new config and/or users file, without reloading."""
        if users is not None:
            await self.es.write_file(USERS_FILE, json.dumps(users, indent=2))
        if config is not None:
            await self.es.write_live_config(config)

    async def reload(
        self, config: dict[str, Any] | None = None, users: dict[str, Any] | None = None
    ) -> ConfigReloadResult:
        """Write the given files, then reload as the provisioned admin."""
        await self.write(config, users)
        assert self.admin is not None, "Edge Server was not started"
        return await self.admin.reload_config()

    async def reload_ok(
        self, config: dict[str, Any] | None = None, users: dict[str, Any] | None = None
    ) -> ConfigReloadResult:
        """Reload, and assert that it was applied (200)."""
        result = await self.reload(config, users)
        assert result.status == 200, f"Reload: expected 200, got {result.status} {result.body}"
        return result

    def client(self, user: str, password: str = PASSWORD) -> Any:
        """A client signed in as `user` (an async context manager)."""
        return self.es.get_user_client(get_basic_auth_headers(user, password))

    async def audit_lines(self, *texts: str) -> list[str]:
        """The audit log lines that contain all of `texts`."""
        assert self.admin is not None, "Edge Server was not started"
        await asyncio.sleep(1)  # Let Edge Server flush its audit records.
        return [line for line in await self.admin.check_audit_log(texts[0]) if all(t in line for t in texts)]

    async def file_exists(self, path: str) -> bool:
        """Whether `path` exists on the Edge Server host (read through its Caddy file server)."""
        assert self.admin is not None, "Edge Server was not started"
        try:
            await self.admin.caddy.download(path.lstrip("/"), self.tmp_path / f"probe_{uuid4().hex[:8]}")
            return True
        except FileNotFoundError:
            return False


async def _status(request: Awaitable[Any]) -> int:
    """The HTTP status a REST request was answered with, reporting any success as 200."""
    try:
        await request
        return 200
    except CblEdgeServerBadResponseError as e:
        return e.code


async def _load_status(request: Awaitable[Any]) -> int:
    """_status, reporting a dropped connection as -1."""
    try:
        return await _status(request)
    except (aiohttp.ClientError, TimeoutError):
        return -1


def _split(keyspace: str) -> tuple[str, str, str]:
    """`db.scope.collection` or `db` to (db, scope, collection) for the EdgeServer client."""
    db, _, rest = keyspace.partition(".")
    scope, _, collection = rest.partition(".")
    return db, scope, collection


def _keyspace(collection: str, db_name: str = "travel") -> str:
    """The Edge Server keyspace of a local collection name (`travel.hotels` -> `travel.travel.hotels`)."""
    return db_name if collection == NAMES else f"{db_name}.{collection}"


async def _es_ids(client: EdgeServer, keyspace: str) -> set[str]:
    """The document IDs in `keyspace` on Edge Server."""
    return {row.id for row in (await client.get_all_documents(*_split(keyspace))).rows}


async def _put_es(client: EdgeServer, keyspace: str, doc_id: str, body: dict[str, Any] | None = None) -> None:
    """Create `doc_id` in `keyspace` on Edge Server."""
    await client.put_document_with_id(body or {"origin": "es"}, doc_id, *_split(keyspace))


async def _get_es(client: EdgeServer, keyspace: str, doc_id: str) -> dict[str, Any]:
    db, scope, collection = _split(keyspace)
    return (await client.get_document(db, doc_id, scope, collection)).body


async def _wait_es(client: EdgeServer, keyspace: str, doc_ids: list[str]) -> None:
    """Wait (up to 60 s) until every one of `doc_ids` is in `keyspace` on Edge Server."""
    db, scope, collection = _split(keyspace)
    await client.wait_for_documents(db, doc_ids, scope=scope, collection=collection)


async def _put_local(db: Database, collection: str, doc_ids: list[str]) -> None:
    """Create `doc_ids` in `collection` of the local database."""
    async with db.batch_updater() as updater:
        for doc_id in doc_ids:
            updater.upsert_document(collection, doc_id, [{"origin": "cbl"}])


async def _local_ids(db: Database, collection: str) -> set[str]:
    return {doc.id for doc in (await db.get_all_documents(collection))[collection]}


async def _wait_local(db: Database, collection: str, doc_ids: list[str] | set[str], timeout: float = 60) -> None:
    """Wait until every one of `doc_ids` is in `collection` of the local database."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while missing := set(doc_ids) - await _local_ids(db, collection):
        assert loop.time() < deadline, (
            f"{len(missing)} docs never reached {db.name}.{collection}: {sorted(missing)[:10]}"
        )
        await asyncio.sleep(1)


async def _start_replicator(
    db: Database,
    es: EdgeServer,
    auth: ReplicatorAuthenticator | None,
    collections: list[str],
    replicator_type: ReplicatorType = ReplicatorType.PUSH_AND_PULL,
    db_name: str = "travel",
) -> Replicator:
    """Start a continuous replicator with Edge Server database `db_name`."""
    replicator = Replicator(
        db,
        es.replication_url(db_name),
        replicator_type=replicator_type,
        continuous=True,
        authenticator=auth,
        collections=[ReplicatorCollectionEntry(collections)],
    )
    await replicator.start()
    return replicator


def _basic(user: str) -> ReplicatorBasicAuthenticator:
    return ReplicatorBasicAuthenticator(user, PASSWORD)


async def _wait_idle(*replicators: Replicator) -> None:
    """Wait until every replicator is idle, with no error."""
    for replicator in replicators:
        await replicator.wait_for(ReplicatorActivityLevel.IDLE, timeout=timedelta(seconds=90))


async def _assert_syncs(
    replicator: Replicator,
    db: Database,
    es: EdgeServer,
    collection: str,
    prefix: str,
    *,
    push: bool = True,
    pull: bool = True,
    db_name: str = "travel",
) -> None:
    """Assert that `replicator` is running and moves a new doc in each of its directions."""
    status = await replicator.get_status()
    assert status.error is None and status.activity in (ReplicatorActivityLevel.IDLE, ReplicatorActivityLevel.BUSY), (
        f"{replicator} should be running, but is {status.activity} with error {status.error}"
    )
    keyspace = _keyspace(collection, db_name)
    if push:
        doc_id = f"{prefix}_cbl_{uuid4().hex[:6]}"
        await _put_local(db, collection, [doc_id])
        await _wait_es(es, keyspace, [doc_id])
    if pull:
        doc_id = f"{prefix}_es_{uuid4().hex[:6]}"
        await _put_es(es, keyspace, doc_id)
        await _wait_local(db, collection, [doc_id])


async def _is_js(test_server: TestServer) -> bool:
    return (await test_server.info).variant == ServerVariant.JS


async def _watch_until_stopped(replicator: Replicator, timeout: float = 90) -> tuple[ReplicatorStatus, set[Any]]:
    """Poll `replicator` every 250 ms until it stops; return its final status and every activity seen."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    seen: set[Any] = set()
    while (status := await replicator.get_status()).activity != ReplicatorActivityLevel.STOPPED:
        seen.add(status.activity)
        assert loop.time() < deadline, f"{replicator} did not stop within {timeout} s (seen {seen})"
        await asyncio.sleep(0.25)
    return status, seen


async def _assert_keeps_running(replicator: Replicator, seconds: float = 3) -> None:
    """Assert that `replicator` stays connected (never stops, goes offline or reconnects) for `seconds`."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + seconds
    while loop.time() < deadline:
        status = await replicator.get_status()
        assert status.error is None and status.activity not in UNSTEADY, (
            f"{replicator} should keep running, but is {status.activity} with error {status.error}"
        )
        await asyncio.sleep(0.5)


async def _assert_closed(replicator: Replicator, test_server: TestServer, timeout: float = 90) -> int:
    """
    Wait until a reload has closed `replicator` for good, and return its error code: it stops with an error, or
    on CBL JS, which cannot read the status of a refused WebSocket upgrade, it goes offline with -1 and retries.
    """
    js = await _is_js(test_server)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        status = await replicator.get_status()
        if status.activity == ReplicatorActivityLevel.STOPPED:
            assert status.error is not None, f"{replicator} stopped without an error"
            return status.error.code
        if js and status.activity == ReplicatorActivityLevel.OFFLINE and status.error and status.error.code == -1:
            return -1
        assert loop.time() < deadline, f"{replicator} still {status.activity} after {timeout} s"
        await asyncio.sleep(0.5)


async def _assert_disconnected(replicator: Replicator, timeout: float = 60) -> None:
    """Wait until `replicator`'s connection breaks: it goes offline, reconnects or stops."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while (await replicator.get_status()).activity not in UNSTEADY:
        assert loop.time() < deadline, f"{replicator} was not disconnected within {timeout} s"
        await asyncio.sleep(0.25)


async def _assert_refused_not_retried(replicator: Replicator, test_server: TestServer) -> None:
    """
    Assert that `replicator` stops with an error and does not retry.  A missing collection is refused after the
    connection opens (collection negotiation), so CBL JS stops like native CBL instead of retrying with -1.
    """
    status, seen = await _watch_until_stopped(replicator, timeout=60)
    assert status.error is not None, f"{replicator} stopped without an error"
    assert ReplicatorActivityLevel.OFFLINE not in seen, f"{replicator} retried before stopping ({status.error})"


class _Watch:
    """Polls replicators every 250 ms until closed, recording every activity level and error each one reports."""

    def __init__(self, *replicators: Replicator) -> None:
        self._replicators = replicators
        self._seen: dict[int, set[ReplicatorActivityLevel]] = {id(r): set() for r in replicators}
        self._errors: dict[int, list[Any]] = {id(r): [] for r in replicators}
        self._task: asyncio.Task[None] | None = None

    async def __aenter__(self) -> Self:
        self._task = asyncio.create_task(self._poll())
        return self

    async def __aexit__(self, *_: object) -> None:
        assert self._task is not None
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task

    async def _poll(self) -> None:
        while True:
            for replicator in self._replicators:
                status = await replicator.get_status()
                self._seen[id(replicator)].add(status.activity)
                if status.error is not None:
                    self._errors[id(replicator)].append(status.error)
            await asyncio.sleep(0.25)

    def assert_steady(self, *replicators: Replicator) -> None:
        """Assert that each replicator never went offline, reconnected, stopped or reported an error."""
        assert self._task is not None and not self._task.done(), f"Watch stopped: {self._task}"
        for replicator in replicators or self._replicators:
            unsteady = self._seen[id(replicator)] & UNSTEADY
            errors = self._errors[id(replicator)]
            assert not unsteady and not errors, f"{replicator} went {unsteady} (errors: {errors[:3]})"

    def went_unsteady(self, replicator: Replicator) -> bool:
        """Whether `replicator` went offline, reconnected or stopped at any point."""
        return bool(self._seen[id(replicator)] & UNSTEADY)


class _Loop:
    """Repeats a REST request until stopped, counting the status of each response (-1: connection dropped)."""

    def __init__(self, request: Callable[[int], Awaitable[Any]]) -> None:
        self.statuses: Counter[int] = Counter()
        self._stop = asyncio.Event()
        self._task = asyncio.create_task(self._run(request))

    async def _run(self, request: Callable[[int], Awaitable[Any]]) -> None:
        n = 0
        while not self._stop.is_set():
            self.statuses[await _load_status(request(n))] += 1
            n += 1
            await asyncio.sleep(0.05)

    async def stop(self) -> Counter[int]:
        self._stop.set()
        await self._task
        return self.statuses


async def _wait_for_audit(env: _ReloadEnv, texts: tuple[str, ...], count: int, timeout: float = 15) -> list[str]:
    """Wait until the audit log has `count` lines that contain all of `texts`."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while len(lines := await env.audit_lines(*texts)) < count:
        assert loop.time() < deadline, f"Expected {count} audit lines with {texts}, found {len(lines)}: {lines}"
    return lines


async def _closes(env: _ReloadEnv) -> int:
    """
    How many connections Edge Server has closed so far, by the audit log (see CLOSE_EVENTS).  A changes request
    that ends normally also logs ChangesFeedEnded, with reason "complete" (wait_for_documents polls the feed), so
    those are left out.
    """
    total = 0
    for event in CLOSE_EVENTS:
        lines = await env.audit_lines(event)
        total += len([line for line in lines if not re.search(r'"reason":\s*"complete"', line)])
    return total


def _for_task(lines: list[str], task: int) -> list[str]:
    """The audit lines about `_replicate` task `task`."""
    return [line for line in lines if re.search(rf'"task_id":\s*{task}\b', line)]


async def _start_replicate(
    admin: EdgeServer, remote_db: str, local_db: str, collections: list[str], user: str = "admin2"
) -> int:
    """Start a continuous bidirectional `_replicate` between `local_db` and this Edge Server's `remote_db`."""
    return await admin.start_replication(
        f"ws://localhost:{ES_PORT}/{remote_db}",
        local_db,
        user,
        PASSWORD,
        bidirectional=True,
        continuous=True,
        collections=collections,
    )


async def _replicate_status(admin: EdgeServer, task: int) -> ReplicationActivity | None:
    """The status of `_replicate` task `task`, or None once Edge Server no longer lists it (~10 s after it ends)."""
    try:
        return (await admin.replication_status(task)).status
    except CblEdgeServerBadResponseError as e:
        if e.code == 404:
            return None
        raise


async def _wait_replicate_stopped(admin: EdgeServer, task: int, timeout: float = 30) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while (status := await _replicate_status(admin, task)) not in STOPPED_OR_GONE:
        assert loop.time() < deadline, f"_replicate #{task} still {status} after {timeout} s"
        await asyncio.sleep(1)


async def _assert_replicate_refused(
    admin: EdgeServer, remote_db: str, local_db: str, collections: list[str], user: str
) -> None:
    """Assert that Edge Server refuses a `_replicate`: a 4xx from POST, or a task that stops at once."""
    try:
        task = await _start_replicate(admin, remote_db, local_db, collections, user)
    except CblEdgeServerBadResponseError as e:
        assert 400 <= e.code < 500, f"_replicate into {local_db} {collections}: {e.code} {e}"
        return
    await _wait_replicate_stopped(admin, task)


async def _only_replication(es: EdgeServer, timeout: float = 90) -> int:
    """Wait until `es` lists exactly one replication, idle, and return its task ID."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        replications = await es.all_replication_status()
        if len(replications) == 1 and replications[0].status == ReplicationActivity.IDLE:
            return replications[0].task_id
        assert loop.time() < deadline, f"Expected one idle replication on {es.hostname}: {replications}"
        await asyncio.sleep(1)


async def _all_open(replicators: list[Replicator], feeds: dict[str, Any], admin: EdgeServer, tasks: list[int]) -> None:
    """Assert that every replicator is connected, no feed has ended and no `_replicate` task has stopped."""
    for replicator in replicators:
        status = await replicator.get_status()
        assert status.error is None and status.activity not in UNSTEADY, f"{replicator}: {status.activity}"
    assert not [name for name, feed in feeds.items() if feed.ended], "A feed ended"
    for task in tasks:
        assert await _replicate_status(admin, task) not in STOPPED_OR_GONE, f"_replicate #{task} stopped"


async def _every_route(admin: EdgeServer, keyspace: str) -> dict[str, int]:
    """The status of each REST route on `keyspace` as admin."""
    db, scope, collection = _split(keyspace)
    return {
        "GET keyspace": await _status(admin.get_db_info(db, scope, collection)),
        "_all_docs": await _status(admin.get_all_documents(db, scope, collection)),
        "GET doc": await _status(admin.get_document(db, "any_doc", scope, collection)),
        "PUT doc": await _status(admin.put_document_with_id({"x": 1}, "route_doc", db, scope, collection)),
        "DELETE doc": await _status(admin.delete_document("any_doc", "1-abc", db, scope, collection)),
        "_bulk_docs": await _status(
            admin.bulk_doc_op([BulkDocOperation({"x": 1}, _id="bulk_doc")], db, scope, collection)
        ),
        "_changes": await _status(admin.changes_feed(db, scope, collection)),
        "_query": await _status(admin.adhoc_query(db, scope, collection, query="SELECT meta().id FROM _")),
    }


def _invalid_case(base: dict[str, Any], case: str) -> tuple[dict[str, Any], list[str]]:
    """The config of a test_invalid_database_reload_changes_nothing case, and what its 422 reason must name."""
    match case:
        case "missing_database_file":
            path = f"{DB_DIR}/qe_missing_nonexistent.cblite2"
            return _with_db(base, "qe_missing", path=path, create=False), ["qe_missing"]
        case "query_statement_on_removed_collection":
            config = _without_collection(base, AIRLINES, "airline_ids")
            config["databases"]["travel"]["queries"]["airline_names"] = "SELECT meta().id FROM travel.airlines"
            return config, ["airline_names"]
        case "invalid_index_expression":
            return _travel_collections(base, {HOTELS: {"indexes": {"bad": "(("}}}), ["bad"]
        case "path_changed":
            # create: true, so the new path is valid and the reload reaches the restart-only check.
            return _with_db(base, "travel", path=_fresh_path("travel_moved"), create=True), ["path"]
        case "https_changed":
            https = {"tls_cert_path": "/nonexistent/cert.pem", "tls_key_path": "/nonexistent/key.pem"}
            return {**copy.deepcopy(base), "https": https}, ["https"]
    raise ValueError(case)


@pytest.mark.min_test_servers(1)
@pytest.mark.min_edge_servers(1)
class TestDatabaseReloadClients(CBLTestClass):
    async def _env(self, cblpytest: CBLPyTest, tmp_path: Path) -> _ReloadEnv:
        """Skip unless Edge Server reloads config at runtime and the test server can sync with it."""
        await self.skip_if_es_not(cblpytest.edge_servers[0].get_admin_client(), ">= 1.2")
        await self.skip_if_not_edge_server_compatible(cblpytest.test_servers[0])
        return _ReloadEnv(cblpytest.edge_servers[0], tmp_path)

    @pytest.mark.asyncio(loop_scope="session")
    async def test_database_added_and_removed_at_runtime(
        self, cblpytest: CBLPyTest, dataset_path: Path, tmp_path: Path
    ) -> None:
        env = await self._env(cblpytest, tmp_path)
        ts = cblpytest.test_servers[0]
        items = "qe_new.inv.items"
        async with AsyncExitStack() as stack:
            self.mark_test_step("Start on the base config, and reset `db1` and `db2` with travel.hotels and inv.items")
            base = await _base_config()
            admin = await env.start(base, _users(env.es))
            db1, db2 = await ts.create_and_reset_db(["db1", "db2"], collections=[HOTELS, INV])

            self.mark_test_step(
                "Start a replicator as `bob` on `travel.hotels` (`db1`), wait until it is idle, and record its status "
                "from here on"
            )
            bob_travel = await _start_replicator(db1, admin, _basic("bob"), [HOTELS])
            await _wait_idle(bob_travel)
            watch = await stack.enter_async_context(_Watch(bob_travel))

            self.mark_test_step(
                "Reload a config that adds `qe_new` (encrypted; travel.hotels and inv.items) with a users file giving "
                "`bob` read and write on `qe_new.*`, and verify 200 listing `/qe_new` as added"
            )
            with_new = _with_db(base, "qe_new", **_new_db([HOTELS, INV], password=QE_NEW_KEY))
            bob_rule = _user({"travel.*": RW, "names.*": RW, "qe_new.*": RW})
            result = await env.reload_ok(with_new, _users(env.es, bob=bob_rule))
            assert _change(result, "added", "/qe_new"), result.body

            self.mark_test_step(
                "As `bob`, PUT, GET and an ad hoc query on `qe_new.inv.items` succeed; as `carol` (no rule) each "
                "returns 403"
            )
            query = "SELECT meta().id FROM inv.items"
            async with env.client("bob") as bob:
                await _put_es(bob, items, "t1_bob")
                assert (await _get_es(bob, items, "t1_bob"))["origin"] == "es"
                assert await bob.adhoc_query(*_split(items), query=query)
            async with env.client("carol") as carol:
                assert await _status(_put_es(carol, items, "t1_carol")) == 403
                assert await _status(_get_es(carol, items, "t1_bob")) == 403
                assert await _status(carol.adhoc_query(*_split(items), query=query)) == 403

            self.mark_test_step(
                "Start a replicator as `bob` on `qe_new` inv.items (`db2`); `longpoll` (for a doc that is never "
                "written), `continuous` and `sse` feeds as `bob` on `qe_new.inv.items`; and, as admin, a continuous "
                "`_replicate` between `qe_new` and ws://localhost:59840/travel on travel.hotels as `bob`.  Create a "
                "doc in `qe_new.inv.items`: the continuous and sse feeds deliver it and the longpoll stays open"
            )
            bob_items = await _start_replicator(db2, admin, _basic("bob"), [INV], db_name="qe_new")
            await _wait_idle(bob_items)
            bob = await stack.enter_async_context(env.client("bob"))
            feeds = {}
            for kind in FEEDS:
                doc_ids = NEVER_WRITTEN if kind == "longpoll" else None
                stream = await bob.open_changes_stream(*_split(items), feed=kind, doc_ids=doc_ids)
                feeds[kind] = await stack.enter_async_context(stream)
            task = await _start_replicate(admin, "travel", "qe_new", [HOTELS], user="bob")
            await admin.wait_for_idle(replication_id=task, timeout=90)
            await _put_es(admin, items, "t1_feed_doc")
            for kind in ("continuous", "sse"):
                assert await feeds[kind].wait_for_text("t1_feed_doc", 15), f"The {kind} feed did not deliver the doc"
            assert not feeds["longpoll"].ended, "The longpoll ended, although its doc was never written"

            self.mark_test_step(
                "Reload a config without `qe_new`, with a users file that drops `bob`'s qe_new rule, and verify 200 "
                "listing `/qe_new` as removed"
            )
            result = await env.reload_ok(base, _users(env.es))
            assert _change(result, "removed", "/qe_new"), result.body

            self.mark_test_step(
                'All three feeds end (the longpoll without its closing `last_seq`), each with a `ChangesFeedEnded` "'
                'collection/database removed" audit event, and a new feed of each kind returns 404; the `db2` '
                "replicator is closed"
            )
            for kind, stream in feeds.items():
                assert await stream.wait_until_ended(15), f"The {kind} feed on qe_new is still open"
            assert "last_seq" not in feeds["longpoll"].raw, f"The longpoll ended normally: {feeds['longpoll'].raw}"
            await _wait_for_audit(env, ("ChangesFeedEnded", "collection/database removed"), len(FEEDS))
            for kind in FEEDS:
                status = await _status(admin.open_changes_stream(*_split(items), feed=kind))
                assert status == 404, f"A new {kind} feed on the removed qe_new returned {status}"

            self.mark_test_step(
                "The `_replicate` stops: the audit log has `InterServerReplicationStop` for task N, and its status is "
                "Stopped (or 404 once it expires)"
            )
            await _wait_replicate_stopped(admin, task)
            assert _for_task(await env.audit_lines("InterServerReplicationStop"), task), "No audit event for task"

            self.mark_test_step(
                "PUT a doc in `travel.travel.hotels`, wait 10 s, and verify task N is still Stopped or 404 and never "
                "resumed"
            )
            await _put_es(admin, _keyspace(HOTELS), "t1_after_removal")
            await asyncio.sleep(10)
            assert await _replicate_status(admin, task) in STOPPED_OR_GONE

            self.mark_test_step("The `travel` replicator never went offline or reconnected, and syncs a new doc")
            watch.assert_steady(bob_travel)
            await _assert_syncs(bob_travel, db1, admin, HOTELS, "t1t")

            self.mark_test_step(
                "A `_replicate` into `qe_new`, and one on `travel` that includes `travel.nosuch`, are refused"
            )
            await _assert_replicate_refused(admin, "travel", "qe_new", [HOTELS], "bob")
            await _assert_replicate_refused(admin, "travel", "travel", [HOTELS, "travel.nosuch"], "bob")

    @pytest.mark.asyncio(loop_scope="session")
    async def test_collection_changes_close_connections(
        self, cblpytest: CBLPyTest, dataset_path: Path, tmp_path: Path
    ) -> None:
        env = await self._env(cblpytest, tmp_path)
        ts = cblpytest.test_servers[0]
        hotels, airlines = _keyspace(HOTELS), _keyspace(AIRLINES)
        async with AsyncExitStack() as stack:
            self.mark_test_step(
                "Start on the base config plus `mirror` (new file; travel.hotels, travel.airlines).  Reset `db1`-`db4` "
                "with travel.hotels, travel.airlines, travel.landmarks and names"
            )
            base = _add_db(await _base_config(), "mirror", [HOTELS, AIRLINES])
            admin = await env.start(base, _users(env.es))
            db1, db2, db3, db4 = await ts.create_and_reset_db(
                ["db1", "db2", "db3", "db4"], collections=[HOTELS, AIRLINES, LANDMARKS, NAMES]
            )

            self.mark_test_step(
                "Start replicators as `bob` on travel.hotels (`db1`), travel.airlines (`db2`), both (`db3`) and names "
                "(`db4`); sse, continuous and longpoll feeds as `bob` on `travel.travel.airlines` and an sse feed on "
                "`travel.travel.hotels`; and as admin a `_replicate` between travel and ws://localhost:59840/mirror on "
                "travel.airlines and another on travel.hotels.  Wait until all are idle, then record `db1` and `db4`"
            )
            rep = {
                "db1": await _start_replicator(db1, admin, _basic("bob"), [HOTELS]),
                "db2": await _start_replicator(db2, admin, _basic("bob"), [AIRLINES]),
                "db3": await _start_replicator(db3, admin, _basic("bob"), [HOTELS, AIRLINES]),
                "db4": await _start_replicator(db4, admin, _basic("bob"), [NAMES], db_name="names"),
            }
            bob = await stack.enter_async_context(env.client("bob"))
            feeds = {}
            for kind in FEEDS:
                doc_ids = NEVER_WRITTEN if kind == "longpoll" else None
                stream = await bob.open_changes_stream(*_split(airlines), feed=kind, doc_ids=doc_ids)
                feeds[f"airlines_{kind}"] = await stack.enter_async_context(stream)
            feeds["hotels_sse"] = await stack.enter_async_context(await bob.open_changes_stream(*_split(hotels)))
            tasks = {c: await _start_replicate(admin, "mirror", "travel", [c]) for c in (AIRLINES, HOTELS)}
            await _wait_idle(*rep.values())
            for task in tasks.values():
                await admin.wait_for_idle(replication_id=task, timeout=90)
            watch = await stack.enter_async_context(_Watch(rep["db1"], rep["db4"]))
            closes = await _closes(env)

            self.mark_test_step("Rewrite the config with only a comment added, reload, and verify 304 and no close")
            await env.es.write_file(LIVE_CONFIG_PATH, f"// QE: comment only\n{json.dumps(base, indent=4)}\n")
            result = await admin.reload_config()
            assert result.status == 304, f"Reload: {result.status} {result.body}"
            await _all_open(list(rep.values()), feeds, admin, list(tasks.values()))
            assert await _closes(env) == closes, "An unchanged reload closed a connection"

            self.mark_test_step(
                'Reload a config without travel.airlines that still has `airline_ids`, and verify 422 ("has no '
                'collection") and that every connection is still open'
            )
            result = await env.reload(_without_collection(base, AIRLINES))
            assert result.status == 422 and "has no collection" in result.reason, f"Reload: {result.body}"
            await _all_open(list(rep.values()), feeds, admin, list(tasks.values()))
            assert await _closes(env) == closes, "A rejected reload closed a connection"

            self.mark_test_step(
                "As `bob`, start REST write loops on hotels and airlines and a `hotel_ids` query loop, and push 50 "
                "docs from `db1` (hotels) and 50 from `db2` (airlines).  Meanwhile reload a config without "
                "travel.airlines and `airline_ids`: 200 listing the collection and the query as removed, and a "
                "`ReloadDatabaseConfig` audit event with the caller and these changes"
            )
            loops = {
                "hotels writes": _Loop(lambda n: _put_es(bob, hotels, f"t5_rest_hotel_{n}")),
                "airlines writes": _Loop(lambda n: _put_es(bob, airlines, f"t5_rest_airline_{n}")),
                "hotel_ids": _Loop(lambda n: bob.named_query(*_split(hotels), name="hotel_ids")),
            }
            pushed = [f"t5_cbl_hotel_{i}" for i in range(50)]
            await _put_local(db1, HOTELS, pushed)
            await _put_local(db2, AIRLINES, [f"t5_cbl_airline_{i}" for i in range(50)])
            removed = _without_collection(base, AIRLINES, "airline_ids")
            result = await env.reload_ok(removed)
            assert _change(result, "removed", "/travel.travel.airlines"), result.body
            assert _change(result, "removed", "/travel", 'query "airline_ids"'), result.body
            reload_events = await env.audit_lines("ReloadDatabaseConfig", "/travel.travel.airlines")
            assert [e for e in reload_events if env.es.admin_user in e], f"No caller in {reload_events}"

            self.mark_test_step(
                "The `db2` and `db3` replicators are closed with an error that is not an authentication error; `db1` "
                "and `db4` never went offline or reconnected; the hotels loops never failed and all 50 pushed hotels "
                "are on Edge Server; the airlines loop got only success, 404 or a closed connection"
            )
            for name in ("db2", "db3"):
                code = await _assert_closed(rep[name], ts)
                assert code not in AUTH_CODES, f"{name} was closed with an authentication error ({code})"
            watch.assert_steady(rep["db4"])
            assert watch.went_unsteady(rep["db1"]), "The travel.hotels sync was not closed"
            if (await rep["db1"].get_status()).activity == ReplicatorActivityLevel.STOPPED:
                rep["db1"] = await _start_replicator(db1, admin, _basic("bob"), [HOTELS])
            await _wait_idle(rep["db1"])
            watch = await stack.enter_async_context(_Watch(rep["db1"], rep["db4"]))
            statuses = {name: await loop.stop() for name, loop in loops.items()}
            assert set(statuses["hotels writes"]) == {200} and set(statuses["hotel_ids"]) == {200}, statuses
            assert set(statuses["airlines writes"]) <= {200, 404, -1}, statuses
            await _wait_es(admin, hotels, pushed)
            assert await _status(admin.get_db_info("travel")) == 200, "Edge Server is not answering"

            self.mark_test_step(
                "All three travel.airlines feeds ended, a new changes request on it returns 404, and the hotels feed "
                "delivers a new doc"
            )
            for kind in FEEDS:
                assert await feeds[f"airlines_{kind}"].wait_until_ended(15), f"The airlines {kind} feed is open"
            assert await _status(bob.changes_feed(*_split(airlines))) == 404
            await _put_es(admin, hotels, "t7_feed_doc")
            assert await feeds["hotels_sse"].wait_for_text("t7_feed_doc", 15), "The hotels feed did not deliver"

            self.mark_test_step(
                "The airlines `_replicate` stopped and is still stopped after 30 s; the hotels one keeps running and "
                "replicates a new doc"
            )
            await _wait_replicate_stopped(admin, tasks[AIRLINES])
            await asyncio.sleep(30)
            assert await _replicate_status(admin, tasks[AIRLINES]) in STOPPED_OR_GONE
            assert await _replicate_status(admin, tasks[HOTELS]) not in STOPPED_OR_GONE
            await _put_es(admin, hotels, "t8_to_mirror")
            await _wait_es(admin, "mirror.travel.hotels", ["t8_to_mirror"])

            self.mark_test_step("A new replicator as `bob` on travel.airlines stops with an error and is not retried")
            await _assert_refused_not_retried(await _start_replicator(db2, admin, _basic("bob"), [AIRLINES]), ts)

            self.mark_test_step(
                "Reload the base config with a users file giving `carol` read on travel.travel.landmarks: 200, no "
                "connection closed"
            )
            closes = await _closes(env)
            carol = _user({"travel.travel.hotels": RW, "travel.travel.airlines": R, "travel.travel.landmarks": R})
            await env.reload_ok(base, _users(env.es, carol=carol))
            assert await _closes(env) == closes, "Adding back a collection closed a connection"
            watch.assert_steady(rep["db1"], rep["db4"])

            self.mark_test_step(
                "A pull replicator as `carol` on travel.landmarks pulls a new landmark, and a replicator as "
                "`airline_rw` on travel.airlines syncs again under its unchanged rule"
            )
            carol_pull = await _start_replicator(db3, admin, _basic("carol"), [LANDMARKS], ReplicatorType.PULL)
            await _wait_idle(carol_pull)
            await _put_es(admin, _keyspace(LANDMARKS), "t11_landmark")
            await _wait_local(db3, LANDMARKS, ["t11_landmark"])
            airline_rw = await _start_replicator(db2, admin, _basic("airline_rw"), [AIRLINES])
            await _wait_idle(airline_rw)
            await _assert_syncs(airline_rw, db2, admin, AIRLINES, "t11a")

            self.mark_test_step(
                "Reload with `enable_client_writes: false` on travel: every open replicator keeps running and pushes, "
                "a REST PUT on travel.travel.hotels returns 403, and nothing is closed"
            )
            closes = await _closes(env)
            await env.reload_ok(_with_db(base, "travel", enable_client_writes=False))
            open_syncs = [rep["db1"], airline_rw, carol_pull]
            for replicator in open_syncs:
                await _assert_keeps_running(replicator, seconds=2)
            await _assert_syncs(rep["db1"], db1, admin, HOTELS, "t12h", pull=False)
            await _assert_syncs(airline_rw, db2, admin, AIRLINES, "t12a", pull=False)
            assert await _status(_put_es(bob, hotels, "t12_rest")) == 403
            assert await _closes(env) == closes, "A REST-only setting closed a connection"

            self.mark_test_step(
                'Reload with `enable_client_sync: "pull"` on travel: every open sync on travel is closed and `db4` '
                "keeps running; a new pull replicator on travel.hotels syncs and a new push replicator is refused"
            )
            await env.reload_ok(_with_db(base, "travel", enable_client_sync="pull"))
            for replicator in open_syncs:
                await _assert_disconnected(replicator)
            watch.assert_steady(rep["db4"])
            pull = await _start_replicator(db1, admin, _basic("bob"), [HOTELS], ReplicatorType.PULL)
            await _wait_idle(pull)
            await _put_es(admin, hotels, "t13_pulled")
            await _wait_local(db1, HOTELS, ["t13_pulled"])
            await _put_local(db1, HOTELS, ["t13_push"])  # CBL JS only pushes once it has a local change
            await _assert_closed(await _start_replicator(db1, admin, _basic("bob"), [HOTELS], ReplicatorType.PUSH), ts)

            self.mark_test_step(
                "Reload with `enable_client_sync: false` on travel: the step 13 pull replicator stops, a new "
                "replicator is refused with 10403, a REST GET on travel returns 200, and the hotels feed is still open"
            )
            await env.reload_ok(_with_db(base, "travel", enable_client_sync=None))
            await _assert_closed(pull, ts)
            refused = await _start_replicator(db1, admin, _basic("bob"), [HOTELS])
            if await _is_js(ts):
                await refused.wait_for_error(ReplicatorActivityLevel.OFFLINE, timeout=timedelta(seconds=60), code=-1)
            else:
                await refused.wait_for_error(timeout=timedelta(seconds=60), code=10403)
            assert await _status(bob.get_all_documents(*_split(hotels))) == 200
            assert not feeds["hotels_sse"].ended, "The hotels feed ended"

            self.mark_test_step(
                "The audit log has a `ReplicationDisconnect` for each closed sync's user (`bob`'s at steps 5, 13 and "
                "14, `airline_rw`'s and `carol`'s at step 13), `ChangesFeedEnded` \"collection/database removed\" for "
                "the three airlines feeds, and `InterServerReplicationStop` for the airlines `_replicate`; none for "
                "steps 3, 4, 10 and 12 (checked as they ran)"
            )
            disconnects = await env.audit_lines("ReplicationDisconnect")
            for user, count in (("bob", 4), ("airline_rw", 1), ("carol", 1)):
                closed = [line for line in disconnects if f'"{user}"' in line]
                assert len(closed) >= count, f"{len(closed)} ReplicationDisconnect events for {user}, expected {count}"
            await _wait_for_audit(env, ("ChangesFeedEnded", "collection/database removed"), len(FEEDS))
            assert _for_task(await env.audit_lines("InterServerReplicationStop"), tasks[AIRLINES])

    @pytest.mark.asyncio(loop_scope="session")
    async def test_collection_added_to_existing_database(
        self, cblpytest: CBLPyTest, dataset_path: Path, tmp_path: Path
    ) -> None:
        env = await self._env(cblpytest, tmp_path)
        ts = cblpytest.test_servers[0]
        items = _keyspace(INV)
        async with AsyncExitStack() as stack:
            self.mark_test_step(
                "Start on the base config plus `mirror` (new file; inv.items), with `create: true` on travel.  Reset "
                "`db1` with travel.hotels and inv.items, start a replicator as `bob` on travel.hotels, and record it"
            )
            base = _with_db(_add_db(await _base_config(), "mirror", [INV]), "travel", create=True)
            admin = await env.start(base, _users(env.es))
            (db1,) = await ts.create_and_reset_db(["db1"], collections=[HOTELS, INV])
            hotels_rep = await _start_replicator(db1, admin, _basic("bob"), [HOTELS])
            await _wait_idle(hotels_rep)
            watch = await stack.enter_async_context(_Watch(hotels_rep))

            self.mark_test_step(
                "Reload a config that adds inv.items, with index `byName` on `name`, to travel, and a users file "
                'giving `bob` read and write on travel.inv.items: 200 listing ["added", "/travel.inv.items"], and the '
                "hotels replicator never reconnected"
            )
            added = _travel_collections(base, {INV: {"indexes": {"byName": "name"}}})
            bob_rule = _user({"travel.*": RW, "names.*": RW, "travel.inv.items": RW})
            result = await env.reload_ok(added, _users(env.es, bob=bob_rule))
            assert _change(result, "added", "/travel.inv.items"), result.body
            watch.assert_steady(hotels_rep)

            self.mark_test_step(
                "As `bob`, PUT, GET and an ad hoc query on travel.inv.items work, and an sse feed on it delivers a "
                "new doc"
            )
            async with env.client("bob") as bob:
                await _put_es(bob, items, "t3_item", {"name": "t3"})
                assert (await _get_es(bob, items, "t3_item"))["name"] == "t3"
                rows = await bob.adhoc_query(*_split(items), query="SELECT meta().id FROM inv.items WHERE name = 't3'")
                assert [row.get("id") for row in rows] == ["t3_item"], rows
                async with await bob.open_changes_stream(*_split(items)) as stream:
                    await _put_es(admin, items, "t3_feed_doc")
                    assert await stream.wait_for_text("t3_feed_doc", 15), "The sse feed did not deliver the doc"

            self.mark_test_step("A replicator as `bob` on inv.items (`db1`) becomes idle and syncs both ways")
            items_rep = await _start_replicator(db1, admin, _basic("bob"), [INV])
            await _wait_idle(items_rep)
            await _assert_syncs(items_rep, db1, admin, INV, "t4")

            self.mark_test_step(
                "As admin, a continuous `_replicate` between travel and ws://localhost:59840/mirror on inv.items "
                "becomes idle and a new doc reaches mirror"
            )
            task = await _start_replicate(admin, "mirror", "travel", [INV])
            await admin.wait_for_idle(replication_id=task, timeout=90)
            await _put_es(admin, items, "t5_to_mirror")
            await _wait_es(admin, "mirror.inv.items", ["t5_to_mirror"])
            watch.assert_steady(hotels_rep)

    @pytest.mark.asyncio(loop_scope="session")
    @pytest.mark.parametrize(
        "case",
        [
            "missing_database_file",
            "query_statement_on_removed_collection",
            "invalid_index_expression",
            "path_changed",
            "https_changed",
        ],
    )
    async def test_invalid_database_reload_changes_nothing(
        self, cblpytest: CBLPyTest, dataset_path: Path, tmp_path: Path, case: str
    ) -> None:
        env = await self._env(cblpytest, tmp_path)
        ts = cblpytest.test_servers[0]
        hotels = _keyspace(HOTELS)

        self.mark_test_step("Start on the base config, reset `db1` (travel.hotels) and start a replicator as `bob`")
        base = await _base_config()
        users = _users(env.es)
        admin = await env.start(base, users)
        (db1,) = await ts.create_and_reset_db(["db1"], collections=[HOTELS])
        bob = await _start_replicator(db1, admin, _basic("bob"), [HOTELS])
        await _wait_idle(bob)
        dbs = sorted(await admin.get_all_dbs())

        self.mark_test_step(f"Write the `{case}` config, and a users file that adds `gina`")
        invalid, named = _invalid_case(base, case)
        await env.write(invalid, _users(env.es, gina=_user({"travel.*": RW})))

        self.mark_test_step("Reload, and verify 422 with a reason that names every disallowed change")
        result = await admin.reload_config()
        assert result.status == 422, f"Reload: expected 422, got {result.status} {result.body}"
        for text in named:
            assert text in result.reason, f"{text!r} not in the reason: {result.reason}"

        self.mark_test_step(
            "Nothing was applied: `gina` gets 401, the databases are unchanged, travel.airlines and `airline_ids` "
            "still work, and `bob`'s replicator keeps running and syncs"
        )
        async with env.client("gina") as gina:
            assert await _status(gina.get_all_documents(*_split(hotels))) == 401
        assert sorted(await admin.get_all_dbs()) == dbs
        assert await _status(admin.get_all_documents(*_split(_keyspace(AIRLINES)))) == 200
        assert await _status(admin.named_query(*_split(_keyspace(AIRLINES)), name="airline_ids")) == 200
        await _assert_keeps_running(bob)
        await _assert_syncs(bob, db1, admin, HOTELS, "t5")

        self.mark_test_step("Restore the original files and reload: 304, as nothing had changed")
        result = await env.reload(base, users)
        assert result.status == 304, f"Reload: expected 304, got {result.status} {result.body}"

    @pytest.mark.asyncio(loop_scope="session")
    @pytest.mark.parametrize("disconnect", [False, True], ids=["allow_to_complete", "disconnect"])
    async def test_user_and_database_changes_in_one_reload(
        self, cblpytest: CBLPyTest, dataset_path: Path, tmp_path: Path, disconnect: bool
    ) -> None:
        env = await self._env(cblpytest, tmp_path)
        ts = cblpytest.test_servers[0]
        hotels = _keyspace(HOTELS)
        async with AsyncExitStack() as stack:
            self.mark_test_step("Start on the base config with the setting under test, and reset `db1`-`db4`")
            base = await _base_config()
            if disconnect:
                base["disconnect_on_user_change"] = True
            admin = await env.start(base, _users(env.es))
            db1, db2, db3, db4 = await ts.create_and_reset_db(["db1", "db2", "db3", "db4"], collections=[HOTELS, NAMES])

            self.mark_test_step(
                "Start replicators as `alice` on travel.hotels (`db1`) and names (`db2`), and as `bob` on names "
                "(`db3`) and travel.hotels (`db4`); open sse feeds as `alice` on names and on travel.travel.hotels"
            )
            alice_travel = await _start_replicator(db1, admin, _basic("alice"), [HOTELS])
            alice_names = await _start_replicator(db2, admin, _basic("alice"), [NAMES], db_name="names")
            bob_names = await _start_replicator(db3, admin, _basic("bob"), [NAMES], db_name="names")
            bob_travel = await _start_replicator(db4, admin, _basic("bob"), [HOTELS])
            alice = await stack.enter_async_context(env.client("alice"))
            names_feed = await stack.enter_async_context(await alice.open_changes_stream("names"))
            travel_feed = await stack.enter_async_context(await alice.open_changes_stream(*_split(hotels)))
            await _wait_idle(alice_travel, alice_names, bob_names, bob_travel)

            self.mark_test_step(
                "One reload: a config without the names database, and a users file that reduces `alice` to read on "
                "travel.travel.hotels; verify 200 listing `/names` as removed and `alice` as modified"
            )
            result = await env.reload_ok(_without_db(base, "names"), _users(env.es, alice=_user({hotels: R})))
            assert _change(result, "removed", "/names") and result.users.get("modified") == ["alice"], result.body

            self.mark_test_step("Both names replicators are closed and `alice`'s names feed ends (both runs)")
            for replicator in (alice_names, bob_names):
                await _assert_closed(replicator, ts)
            assert await names_feed.wait_until_ended(15), "alice's names feed is still open"

            if disconnect:
                self.mark_test_step(
                    "`alice`'s travel replicator is closed and ends with 10403 (pull-only) once it pushes"
                )
                if await _is_js(ts):
                    # CBL JS sends no push message until it has a local change, so the refusal needs a write.
                    await _put_local(db1, HOTELS, ["t5_alice_push"])
                    await alice_travel.wait_for_error(timeout=timedelta(seconds=90), code=10403, message=PULL_ONLY)
                else:
                    # Native CBL stops on the reload's close (11001) without reconnecting, until R2.3 is fixed.
                    status, _ = await _watch_until_stopped(alice_travel)
                    assert status.error is not None and status.error.code in {10403, 11001}, status.error
            else:
                self.mark_test_step("`alice`'s travel replicator keeps running and syncs a new doc both ways")
                await _assert_keeps_running(alice_travel)
                await _assert_syncs(alice_travel, db1, admin, HOTELS, "t5a")

            self.mark_test_step(
                "`alice`'s travel feed stays open and delivers a new doc, and `bob`'s travel replicator keeps running "
                "and syncs (both runs)"
            )
            await _put_es(admin, hotels, "t6_feed_doc")
            assert await travel_feed.wait_for_text("t6_feed_doc", 15), "alice's travel feed did not deliver"
            await _assert_keeps_running(bob_travel)
            await _assert_syncs(bob_travel, db4, admin, HOTELS, "t6b")

            self.mark_test_step(
                "Reload with names back and `alice` restored: 200, and a new replicator as `alice` on names syncs"
            )
            result = await env.reload_ok(base, _users(env.es))
            assert _change(result, "added", "/names") and result.users.get("modified") == ["alice"], result.body
            again = await _start_replicator(db2, admin, _basic("alice"), [NAMES], db_name="names")
            await _wait_idle(again)
            await _assert_syncs(again, db2, admin, NAMES, "t7", db_name="names")


@pytest.mark.min_edge_servers(1)
class TestDatabaseReloadServer(CBLTestClass):
    @pytest.mark.asyncio(loop_scope="session")
    async def test_queries_ttl_and_adhoc_setting_reloaded(
        self, cblpytest: CBLPyTest, dataset_path: Path, tmp_path: Path
    ) -> None:
        es = cblpytest.edge_servers[0]
        await self.skip_if_es_not(es.get_admin_client(), ">= 1.2")
        env = _ReloadEnv(es, tmp_path)
        hotels, landmarks = _keyspace(HOTELS), _keyspace(LANDMARKS)

        self.mark_test_step("Start on the base config, and create three hotel docs with type `t3`")
        base = await _base_config()
        admin = await env.start(base, _users(es))
        for i in range(3):
            await _put_es(admin, hotels, f"t3_hotel_{i}", {"type": "t3"})

        self.mark_test_step(
            "Reload: add named query `by_type` (WHERE type = $type, allow travel.hotels), change `hotel_ids` to "
            "LIMIT 1, and remove `airline_ids`; verify 200 listing each"
        )
        queries = dict(base["databases"]["travel"]["queries"])
        allow = {"collections": [HOTELS]}
        queries["by_type"] = {"statement": "SELECT meta().id FROM travel.hotels WHERE type = $type", "allow": allow}
        queries["hotel_ids"] = {"statement": "SELECT meta().id FROM travel.hotels LIMIT 1", "allow": allow}
        queries.pop("airline_ids")
        changed = _with_db(base, "travel", queries=queries)
        result = await env.reload_ok(changed)
        assert _change(result, "added", "/travel", 'query "by_type"'), result.body
        assert _change(result, "modified", "/travel", 'query "hotel_ids"'), result.body
        assert _change(result, "removed", "/travel", 'query "airline_ids"'), result.body

        self.mark_test_step("`by_type` returns the three docs, `hotel_ids` one row, and `airline_ids` 404")
        rows = await admin.named_query(*_split(hotels), name="by_type", params={"type": "t3"})
        assert sorted(row["id"] for row in rows) == [f"t3_hotel_{i}" for i in range(3)], rows
        assert len(await admin.named_query(*_split(hotels), name="hotel_ids")) == 1
        assert await _status(admin.named_query(*_split(_keyspace(AIRLINES)), name="airline_ids")) == 404

        self.mark_test_step("Reload with `enable_adhoc_queries: false` (ad hoc 403), then with it true (ad hoc works)")
        query = "SELECT meta().id FROM travel.hotels LIMIT 1"
        await env.reload_ok(_with_db(changed, "travel", enable_adhoc_queries=False))
        assert await _status(admin.adhoc_query(*_split(hotels), query=query)) == 403
        await env.reload_ok(changed)
        assert await _status(admin.adhoc_query(*_split(hotels), query=query)) == 200

        self.mark_test_step(
            "PUT `before_ttl`, reload with `ttl: 5` on travel.landmarks, and PUT `after_ttl`: it is there after 2 s "
            "and gone (404) within 30 s of its PUT, while `before_ttl` stays"
        )
        await _put_es(admin, landmarks, "before_ttl")
        with_ttl = _travel_collections(changed, {LANDMARKS: {"ttl": 5}})
        await env.reload_ok(with_ttl)
        loop = asyncio.get_running_loop()
        put_at = loop.time()
        await _put_es(admin, landmarks, "after_ttl")
        await asyncio.sleep(2)
        assert await _status(_get_es(admin, landmarks, "after_ttl")) == 200
        while await _status(_get_es(admin, landmarks, "after_ttl")) != 404:
            assert loop.time() - put_at < 30, "after_ttl was not purged within 30 s"
            await asyncio.sleep(1)
        assert await _status(_get_es(admin, landmarks, "before_ttl")) == 200

        self.mark_test_step(
            "Reload without the ttl, PUT `no_ttl` and wait 10 s: `no_ttl` and `before_ttl` are both still there"
        )
        await env.reload_ok(_travel_collections(changed))
        await _put_es(admin, landmarks, "no_ttl")
        await asyncio.sleep(10)
        assert await _status(_get_es(admin, landmarks, "no_ttl")) == 200
        assert await _status(_get_es(admin, landmarks, "before_ttl")) == 200

    @pytest.mark.asyncio(loop_scope="session")
    async def test_configured_replication_with_missing_collection_blocks_startup(
        self, cblpytest: CBLPyTest, dataset_path: Path, tmp_path: Path
    ) -> None:
        es = cblpytest.edge_servers[0]
        await self.skip_if_es_not(es.get_admin_client(), ">= 1.2")
        env = _ReloadEnv(es, tmp_path)

        self.mark_test_step(
            "Start on the base config plus `mirror` (new file; travel.hotels, travel.airlines), with a configured "
            "continuous replication between travel and ws://localhost:59840/mirror on both; wait until it is idle"
        )
        replication = {
            "source": f"ws://localhost:{ES_PORT}/mirror",
            "target": "travel",
            "bidirectional": True,
            "continuous": True,
            "collections": [HOTELS, AIRLINES],
            "auth": {"user": "admin2", "password": PASSWORD},
        }
        config = _add_db(await _base_config(), "mirror", [HOTELS, AIRLINES])
        config["replications"] = [replication]
        admin = await env.start(config, _users(es))
        task = await _only_replication(admin)

        self.mark_test_step(
            "Reload a config without travel.airlines (and `airline_ids`), replications unchanged: 422 naming the "
            "replication and travel.airlines, and the replication keeps running and replicates a new doc"
        )
        without_airlines = _without_collection(config, AIRLINES, "airline_ids")
        result = await env.reload(without_airlines)
        assert result.status == 422, f"Reload: expected 422, got {result.status} {result.body}"
        assert "travel.airlines" in result.reason and "replication" in result.reason, result.reason
        assert await _replicate_status(admin, task) not in STOPPED_OR_GONE, "The replication stopped"
        await _put_es(admin, _keyspace(HOTELS), "t2_to_mirror")
        await _wait_es(admin, "mirror.travel.hotels", ["t2_to_mirror"])

        self.mark_test_step(
            "Restart on that config (still on disk): startup fails with an error naming travel.airlines "
            "and the configured replication"
        )
        error = await env.start_error(without_airlines)
        assert error is not None, "Edge Server started with a replication on a missing collection"
        assert "travel.airlines" in error and "replication" in error.lower(), f"Startup error: {error}"

        self.mark_test_step(
            "Remove travel.airlines from the replication and restart: it starts and the replication is idle"
        )
        fixed = copy.deepcopy(without_airlines)
        fixed["replications"][0]["collections"] = [HOTELS]
        admin = await env.restart(fixed)
        await _only_replication(admin)

        self.mark_test_step(
            "Reload a config without the travel database (the replication's local database), and record whether the "
            "reload is rejected or applied with the replication stopped"
        )
        no_travel = _without_db(fixed, "travel")
        result = await env.reload(no_travel)
        replications = {r.task_id: r.status for r in await admin.all_replication_status()}
        cbl_info(f"Reload without travel: {result.status} {result.reason or result.body}; replications: {replications}")

        self.mark_test_step("Restart on the step 5 config, and record whether startup fails and what the error names")
        error = await env.start_error(no_travel)
        cbl_info(f"Restart without travel: {'started' if error is None else f'failed: {error}'}")

    @pytest.mark.asyncio(loop_scope="session")
    async def test_removed_collection_and_database_keep_their_data(
        self, cblpytest: CBLPyTest, dataset_path: Path, tmp_path: Path
    ) -> None:
        es = cblpytest.edge_servers[0]
        await self.skip_if_es_not(es.get_admin_client(), ">= 1.2")
        env = _ReloadEnv(es, tmp_path)
        airlines, scratch_items, scratch_box = _keyspace(AIRLINES), "scratch.inv.items", "scratch.other.box"

        self.mark_test_step("Start on the base config with `scratch`, and create `air_seed` and `item_seed`")
        base = _add_db(await _base_config(), "scratch", [INV])
        scratch_path = base["databases"]["scratch"]["path"]
        admin = await env.start(base, _users(es))
        await _put_es(admin, airlines, "air_seed", {"seed": "air"})
        await _put_es(admin, scratch_items, "item_seed", {"seed": "item"})

        self.mark_test_step(
            "Reload a config without travel.airlines (and `airline_ids`) and without `scratch`: 200, and "
            "scratch.cblite2 still exists"
        )
        await env.reload_ok(_without_db(_without_collection(base, AIRLINES, "airline_ids"), "scratch"))
        assert await env.file_exists(f"{scratch_path}/db.sqlite3"), "scratch.cblite2 was deleted"

        self.mark_test_step(
            "As admin, every route on travel.travel.airlines, scratch and scratch.inv.items returns 404"
        )
        for keyspace in (airlines, "scratch", scratch_items):
            routes = await _every_route(admin, keyspace)
            assert set(routes.values()) == {404}, f"{keyspace}: {routes}"

        self.mark_test_step("An ad hoc query on travel.airlines through travel.travel.hotels never returns `air_seed`")
        try:
            rows = await admin.adhoc_query(*_split(_keyspace(HOTELS)), query="SELECT meta().id FROM travel.airlines")
        except CblEdgeServerBadResponseError:
            rows = []
        assert not [row for row in rows if row.get("id") == "air_seed"], rows

        self.mark_test_step("Reload the base config with `scratch` again: 200")
        await env.reload_ok(base)

        self.mark_test_step(
            "`air_seed` and `item_seed` have their original bodies, and a new doc can be PUT and read in each "
            "collection"
        )
        assert (await _get_es(admin, airlines, "air_seed"))["seed"] == "air"
        assert (await _get_es(admin, scratch_items, "item_seed"))["seed"] == "item"
        for keyspace in (airlines, scratch_items):
            await _put_es(admin, keyspace, "t6_new", {"new": True})
            assert (await _get_es(admin, keyspace, "t6_new"))["new"] is True

        self.mark_test_step(
            "Reload a config in which `scratch` has other.box instead of inv.items, with REST writes and sync off: "
            "scratch.inv.items returns 404, and scratch.other.box is readable but refuses REST writes"
        )
        boxed = _with_db(base, "scratch", collections=[BOX], enable_client_writes=None, enable_client_sync=None)
        await env.reload_ok(boxed)
        assert await _status(admin.get_all_documents(*_split(scratch_items))) == 404
        assert await _status(admin.get_all_documents(*_split(scratch_box))) == 200
        assert await _status(_put_es(admin, scratch_box, "t7_refused")) == 403

        self.mark_test_step(
            "Record the databases, collections, named queries and docs; restart on the same config and verify they "
            "match and scratch.inv.items is still 404; then reload the base config and `item_seed` is served again"
        )
        keyspaces = [_keyspace(HOTELS), airlines, _keyspace(LANDMARKS), "names", scratch_items, scratch_box]
        queries = {"hotel_ids": _keyspace(HOTELS), "airline_ids": airlines}

        async def record() -> dict[str, Any]:
            assert env.admin is not None
            client = env.admin
            statuses = {ks: await _status(client.get_all_documents(*_split(ks))) for ks in keyspaces}
            return {
                "dbs": sorted(await client.get_all_dbs()),
                "statuses": statuses,
                "queries": {q: await _status(client.named_query(*_split(ks), name=q)) for q, ks in queries.items()},
                "docs": {ks: sorted(await _es_ids(client, ks)) for ks, status in statuses.items() if status == 200},
            }

        before = await record()
        admin = await env.restart(boxed)
        after = await record()
        assert before == after, {k: (before[k], after[k]) for k in before if before[k] != after[k]}
        assert after["statuses"][scratch_items] == 404
        await env.reload_ok(base)
        assert (await _get_es(admin, scratch_items, "item_seed"))["seed"] == "item"

        self.mark_test_step(
            "Reload a config without the prebuilt names database: 200 and names.cblite2 still exists; reload with it "
            "again: 200, and its docs are served unchanged"
        )
        names_path = base["databases"]["names"]["path"]
        names_ids = await _es_ids(admin, "names")
        await env.reload_ok(_without_db(base, "names"))
        assert await env.file_exists(f"{names_path}/db.sqlite3"), "names.cblite2 was deleted"
        await env.reload_ok(base)
        assert await _es_ids(admin, "names") == names_ids


# --- test_database_reload_stress ---

STRESS_SEED = 20261215
STRESS_CYCLES = 40
REQUEST_TIMEOUT = 30
REMOVABLE = {_keyspace(EXTRA), "scratch.inv.items"}
STABLE_FEEDS = {_keyspace(HOTELS), "names", "posts.posts.items"}
BY_TYPE = {
    1: {"statement": "SELECT meta().id FROM travel.hotels WHERE type = $type", "allow": {"collections": [HOTELS]}},
    2: {
        "statement": "SELECT meta().id FROM travel.hotels WHERE type = $type LIMIT 10",
        "allow": {"collections": [HOTELS]},
    },
}


@dataclass
class _StressState:
    """What the config in effect gives; each reload cycle flips some of it."""

    extra: bool = False  # travel.extra, and user4's rule for it
    scratch: bool = True
    by_type: int = 0  # 0: no query, else a key of BY_TYPE
    index: bool = False
    ttl: bool = False
    names_writes: bool = True
    names_adhoc: bool = True
    names_pull: bool = False

    def config(self, base: dict[str, Any], posts: str, scratch: str, invalid: bool = False) -> dict[str, Any]:
        config = copy.deepcopy(base)
        travel = config["databases"]["travel"]
        collections: dict[str, Any] = {c: {} for c in travel["collections"]}
        if self.index:
            collections[HOTELS] = {"indexes": {"byName": "name"}}
        if self.extra:
            collections[EXTRA] = {}
        travel.update(collections=collections, create=True)
        if self.by_type:
            travel["queries"]["by_type"] = BY_TYPE[self.by_type]
        if invalid:
            config["databases"]["names"].update(path="/home/ec2-user/database/names_moved.cblite2", create=True)
        config["databases"]["names"].update(
            enable_client_writes=self.names_writes,
            enable_adhoc_queries=self.names_adhoc,
            enable_client_sync="pull" if self.names_pull else True,
        )
        config["databases"]["posts"] = _new_db({POSTS: {"ttl": 3600} if self.ttl else {}}, path=posts)
        if self.scratch:
            config["databases"]["scratch"] = _new_db([INV], path=scratch)
        return config

    def users(self, es: EdgeServerManager) -> dict[str, Any]:
        full = _user({"travel.*": RW, "names.*": RW, "posts.*": RW, "scratch.*": RW})
        user4 = {"travel.travel.hotels": R, **({"travel.travel.extra": RW} if self.extra else {})}
        return {
            es.admin_user: _admin(es.admin_password),
            "admin2": _admin(),
            **dict.fromkeys(("user1", "user2", "user3"), full),
            "user4": _user(user4),
        }

    def expected(self) -> dict[str, Any]:
        """What _observe should find under this state."""
        return {
            "dbs": sorted(["travel", "names", "posts", *(["scratch"] if self.scratch else [])]),
            "extra": 200 if self.extra else 404,
            "scratch": 200 if self.scratch else 404,
            "by_type": 200 if self.by_type else 404,
            "names adhoc": 200 if self.names_adhoc else 403,
            "names write": 200 if self.names_writes else 403,
        }


STRESS_CHANGES: dict[str, Callable[[_StressState], None]] = {
    "travel.extra": lambda s: setattr(s, "extra", not s.extra),
    "scratch": lambda s: setattr(s, "scratch", not s.scratch),
    "by_type": lambda s: setattr(s, "by_type", (s.by_type + 1) % 3),
    "index": lambda s: setattr(s, "index", not s.index),
    "ttl": lambda s: setattr(s, "ttl", not s.ttl),
    "names writes": lambda s: setattr(s, "names_writes", not s.names_writes),
    "names adhoc": lambda s: setattr(s, "names_adhoc", not s.names_adhoc),
    "names sync": lambda s: setattr(s, "names_pull", not s.names_pull),
}


async def _observe(admin: EdgeServer) -> dict[str, Any]:
    """The REST-visible state of the config in effect (indexes, TTL and sync direction have no REST view)."""
    by_type = admin.named_query(*_split(_keyspace(HOTELS)), name="by_type", params={"type": "none"})
    return {
        "dbs": sorted(await admin.get_all_dbs()),
        "extra": await _status(admin.get_all_documents(*_split(_keyspace(EXTRA)))),
        "scratch": await _status(admin.get_all_documents(*_split("scratch.inv.items"))),
        "by_type": await _status(by_type),
        "names adhoc": await _status(admin.adhoc_query("names", query="SELECT meta().id FROM _ LIMIT 1")),
        "names write": await _status(_put_es(admin, "names", f"observe_{uuid4().hex[:6]}")),
    }


def _stress_allowed(keyspace: str, op: str, status: int) -> bool:
    """Whether a load response fits some config the load could have met (see the plan's step 3)."""
    if 200 <= status < 300:
        return True
    if status == 404:
        return keyspace in REMOVABLE
    if status == 403:
        return keyspace == _keyspace(EXTRA) or (keyspace == "names" and op in ("PUT", "DELETE", "adhoc"))
    return False


@dataclass
class _StressLoad:
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    counts: Counter[str] = field(default_factory=Counter)
    violations: list[str] = field(default_factory=list)
    written: defaultdict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    deleted: defaultdict[str, set[str]] = field(default_factory=lambda: defaultdict(set))

    def check(self, who: str, keyspace: str, op: str, status: int) -> int:
        self.counts[f"{op} {keyspace} {status}"] += 1
        if not _stress_allowed(keyspace, op, status):
            self.violate(f"{who} {op} {keyspace} -> {status}")
        return status

    def violate(self, what: str) -> None:
        loop = asyncio.get_running_loop()
        self.violations.append(f"[{loop.time():.1f}] {what}")


async def _timed(request: Awaitable[Any]) -> tuple[int, Any]:
    """(status, result) of a request with a timeout: -1 for a dropped connection, -2 for a timeout."""
    try:
        return 200, await asyncio.wait_for(request, REQUEST_TIMEOUT)
    except TimeoutError:
        return -2, None
    except CblEdgeServerBadResponseError as e:
        return e.code, None
    except aiohttp.ClientError:
        return -1, None


async def _stress_crud(load: _StressLoad, client: EdgeServer, who: str, keyspace: str, index: int) -> None:
    db, scope, collection = _split(keyspace)
    n = 0
    while not load.stop.is_set():
        doc_id = f"stress_{who}_{index}_{n}"
        n += 1
        status, body = await _timed(client.put_document_with_id({"by": who}, doc_id, db, scope, collection))
        if load.check(who, keyspace, "PUT", status) == 200:
            load.written[keyspace].add(doc_id)
            load.check(who, keyspace, "GET", (await _timed(client.get_document(db, doc_id, scope, collection)))[0])
            if n % 3 == 0 and isinstance(body, dict) and (rev := body.get("rev")):
                delete = client.delete_document(doc_id, rev, db, scope, collection)
                if load.check(who, keyspace, "DELETE", (await _timed(delete))[0]) == 200:
                    load.deleted[keyspace].add(doc_id)
        await asyncio.sleep(0.05)


async def _stress_query(load: _StressLoad, client: EdgeServer, who: str, keyspace: str, adhoc: bool) -> None:
    while not load.stop.is_set():
        if adhoc:
            query = (
                "SELECT meta().id FROM _ LIMIT 5"
                if keyspace == "names"
                else "SELECT meta().id FROM travel.hotels LIMIT 5"
            )
            status, _ = await _timed(client.adhoc_query(*_split(keyspace), query=query))
        else:
            status, _ = await _timed(client.named_query(*_split(keyspace), name="hotel_ids"))
        load.check(who, keyspace, "adhoc" if adhoc else "named", status)
        await asyncio.sleep(0.1)


async def _stress_feed(load: _StressLoad, client: EdgeServer, keyspace: str, rng: random.Random) -> None:
    """Open and close feeds in a loop; a feed on a collection that is never removed must not end on its own."""
    loop = asyncio.get_running_loop()
    while not load.stop.is_set():
        kind = rng.choice(FEEDS)
        status, stream = await _timed(client.open_changes_stream(*_split(keyspace), feed=kind))
        if load.check("admin", keyspace, f"changes {kind}", status) != 200 or stream is None:
            await asyncio.sleep(0.5)
            continue
        async with stream:
            until = loop.time() + rng.uniform(1, 5)
            while not load.stop.is_set() and loop.time() < until and not stream.ended:
                await asyncio.sleep(0.25)
            if stream.ended and kind != "longpoll" and keyspace in STABLE_FEEDS:
                load.violate(f"{kind} feed on {keyspace} ended")


async def _set_up_stress_sync_gateway(cblpytest: CBLPyTest) -> None:
    """
    Create Sync Gateway databases `travel` (travel.hotels) and `inv` (inv.items), each on its own bucket since a Sync
    Gateway database has a single scope, with a user on channel `db_reload`.
    """
    server = cblpytest.couchbase_servers[0]
    sync_gateway = cblpytest.sync_gateways[0]
    sync = {"sync": "function(doc){channel(doc.channels);}"}
    for db, scope, collection in ((SGW_DB, "travel", "hotels"), (SGW_INV_DB, "inv", "items")):
        await server.create_bucket(db)
        server.create_collections(db, scope, [collection])
        scopes = {scope: ScopeConfig(collections={collection: sync})}
        await cblpytest.sync_gateway_cluster.create_database(
            db, DatabaseConfig(bucket=db, scopes=scopes, num_index_replicas=0)
        )
        access = sync_gateway.create_collection_access_dict({f"{scope}.{collection}": [SGW_CHANNEL]})
        await sync_gateway.add_user(db, SGW_USER, PASSWORD, access)


@pytest.mark.min_test_servers(1)
@pytest.mark.min_edge_servers(1)
@pytest.mark.min_sync_gateways(1)
@pytest.mark.min_couchbase_servers(1)
class TestDatabaseReloadStress(CBLTestClass):
    @pytest.mark.asyncio(loop_scope="session")
    async def test_database_reload_stress(self, cblpytest: CBLPyTest, dataset_path: Path, tmp_path: Path) -> None:
        es = cblpytest.edge_servers[0]
        ts = cblpytest.test_servers[0]
        sync_gateway = cblpytest.sync_gateways[0]
        await self.skip_if_es_not(es.get_admin_client(), ">= 1.2")
        await self.skip_if_not_edge_server_compatible(ts)
        env = _ReloadEnv(es, tmp_path)
        rng = random.Random(STRESS_SEED)
        hotels, extra, names, posts, scratch = (
            _keyspace(HOTELS),
            _keyspace(EXTRA),
            "names",
            "posts.posts.items",
            "scratch.inv.items",
        )

        self.mark_test_step(
            "Set up Sync Gateway databases `travel` (travel.hotels) and `inv` (inv.items); start Edge Server on the "
            "base config plus `scratch` (inv.items) and `posts` (posts.items), users `user1`-`user4`, the default "
            "audit events only, and a configured replication of travel.hotels with Sync Gateway"
        )
        await _set_up_stress_sync_gateway(cblpytest)
        sgw_cert = f"{REMOTE_CERT_DIR}/sg_cert.pem"
        await es.write_file(sgw_cert, sync_gateway.tls_cert() or "")
        sgw_url = sync_gateway.replication_url(SGW_DB)
        sgw_auth = {"user": SGW_USER, "password": PASSWORD}
        base = await _base_config()
        base["logging"]["audit"].pop("enable")
        base["replications"] = [
            {
                "source": sgw_url,
                "target": "travel",
                "bidirectional": True,
                "continuous": True,
                "collections": [HOTELS],
                "pinned_cert": sgw_cert,
                "auth": sgw_auth,
            }
        ]
        posts_path, scratch_path = _fresh_path("posts"), _fresh_path("scratch")
        state = _StressState()
        admin = await env.start(state.config(base, posts_path, scratch_path), state.users(es))
        sgw_task = await _only_replication(admin)

        async def start_scratch_replicate() -> int:
            return await admin.start_replication(
                sync_gateway.replication_url(SGW_INV_DB),
                "scratch",
                SGW_USER,
                PASSWORD,
                bidirectional=True,
                continuous=True,
                collections=[INV],
                pinned_cert=sync_gateway.tls_cert(),
            )

        self.mark_test_step(
            "Start the CBL replicators (travel.hotels as `user1`, names pull-only as `user2`, scratch.inv.items as "
            "`user3`) and the scratch `_replicate` with Sync Gateway; record `/_active_tasks`"
        )
        db_hotels, db_names, db_scratch = await ts.create_and_reset_db(
            ["db_hotels", "db_names", "db_scratch"], collections=[HOTELS, NAMES, INV]
        )
        hotels_rep = await _start_replicator(db_hotels, admin, _basic("user1"), [HOTELS])
        # Pull-only, so toggling names between sync true and "pull" never refuses it.
        names_rep = await _start_replicator(db_names, admin, _basic("user2"), [NAMES], ReplicatorType.PULL, "names")
        scratch_rep = await _start_replicator(db_scratch, admin, _basic("user3"), [INV], db_name="scratch")
        scratch_task = await start_scratch_replicate()
        await _wait_idle(hotels_rep, names_rep, scratch_rep)
        await admin.wait_for_idle(replication_id=scratch_task, timeout=90)
        baseline_tasks = len(await admin.get_active_tasks())

        load = _StressLoad()
        async with AsyncExitStack() as stack:
            clients = {u: await stack.enter_async_context(env.client(u)) for u in ("user1", "user2", "user3", "user4")}
            workers: list[Coroutine[Any, Any, None]] = []
            for who, keyspace, count in (
                ("user1", hotels, 6),
                ("user2", names, 5),
                ("user3", posts, 5),
                ("user1", scratch, 5),
                ("user4", extra, 5),
            ):
                workers += [_stress_crud(load, clients[who], who, keyspace, i) for i in range(count)]
            workers += [_stress_query(load, clients[w], w, hotels, adhoc=False) for w in ("user1", "user2") * 3]
            workers += [_stress_query(load, clients["user1"], "user1", hotels, adhoc=True) for _ in range(4)]
            workers += [_stress_query(load, clients["user2"], "user2", names, adhoc=True) for _ in range(4)]
            for keyspace, count in ((hotels, 3), (names, 3), (posts, 2), (extra, 1), (scratch, 1)):
                workers += [_stress_feed(load, admin, keyspace, random.Random(rng.random())) for _ in range(count)]

            async def watch_servers() -> None:
                """The configured replication must never stop, nor the hotels and names replicators."""
                while not load.stop.is_set():
                    if await _replicate_status(admin, sgw_task) in STOPPED_OR_GONE:
                        load.violate("the configured replication with Sync Gateway stopped")
                    for name, replicator in (("hotels", hotels_rep), ("names", names_rep)):
                        if (await replicator.get_status()).activity == ReplicatorActivityLevel.STOPPED:
                            load.violate(f"the {name} CBL replicator stopped")
                    await asyncio.sleep(1)

            tasks = [asyncio.create_task(w) for w in [*workers, watch_servers()]]

            self.mark_test_step(
                f"Run {STRESS_CYCLES} reload cycles back to back (seed {STRESS_SEED}), each of 3 concurrent reloads "
                "that apply one to three changes; every 10th cycle writes an invalid config (a named query on a "
                "missing collection).  Exactly one 200 per cycle (422 for the invalid one), the others 304.  The last "
                "cycle brings travel.extra and scratch back.  Restart the scratch replicator and `_replicate` after "
                "each re-add"
            )
            cbl_info(f"test_database_reload_stress seed: {STRESS_SEED}")
            try:
                for cycle in range(1, STRESS_CYCLES + 1):
                    invalid = cycle % 10 == 0
                    picked: list[str] = []
                    if cycle == STRESS_CYCLES:
                        picked = [c for c, on in (("travel.extra", state.extra), ("scratch", state.scratch)) if not on]
                        picked = picked or ["index"]
                    elif not invalid:
                        picked = rng.sample(sorted(STRESS_CHANGES), rng.randint(1, 3))
                    had_scratch = state.scratch
                    for change in picked:
                        STRESS_CHANGES[change](state)
                    await env.write(state.config(base, posts_path, scratch_path, invalid), state.users(es))
                    results = await asyncio.gather(*(admin.reload_config() for _ in range(3)))
                    statuses = sorted(r.status for r in results)
                    expected = [422] * 3 if invalid else [200, 304, 304]
                    assert statuses == expected, f"Cycle {cycle} {picked}: {[(r.status, r.body) for r in results]}"

                    if state.scratch and not had_scratch:
                        await asyncio.sleep(2)
                        if (await scratch_rep.get_status()).activity == ReplicatorActivityLevel.STOPPED:
                            scratch_rep = await _start_replicator(
                                db_scratch, admin, _basic("user3"), [INV], db_name="scratch"
                            )
                        if await _replicate_status(admin, scratch_task) in STOPPED_OR_GONE:
                            scratch_task = await start_scratch_replicate()

                self.mark_test_step(
                    "Leave the final config in place, wait until every replicator and replication is idle, then "
                    "stop the load"
                )
                await _wait_idle(hotels_rep, names_rep, scratch_rep)
                for task in (sgw_task, scratch_task):
                    await admin.wait_for_idle(replication_id=task, timeout=180)
            finally:
                load.stop.set()
                outcomes = await asyncio.gather(*tasks, return_exceptions=True)

        self.mark_test_step(
            "Every load response fit a config in effect (2xx; 404 only for travel.extra and scratch; 403 only for "
            "names writes, names ad hoc queries and travel.extra; never 401, 503, 5xx or a timeout), no feed on "
            "travel.hotels, names or posts ended, and the configured replication and the hotels and names replicators "
            "never stopped"
        )
        failures = [o for o in outcomes if isinstance(o, BaseException)]
        assert not failures, f"Workers failed: {failures[:5]}"
        assert not load.violations, f"{len(load.violations)} violations, e.g. {load.violations[:20]}"

        self.mark_test_step(
            "Every acknowledged write is on Edge Server, and the travel.hotels, names and scratch docs reached CBL; "
            "the travel.hotels and scratch docs reached Sync Gateway"
        )
        live = {keyspace: ids - load.deleted[keyspace] for keyspace, ids in load.written.items()}
        for keyspace, ids in live.items():
            assert not (missing := ids - await _es_ids(admin, keyspace)), (
                f"{len(missing)} writes missing from {keyspace}"
            )
        await _wait_local(db_hotels, HOTELS, live.get(hotels, set()), timeout=300)
        await _wait_local(db_names, NAMES, live.get(names, set()), timeout=300)
        await _wait_local(db_scratch, INV, live.get(scratch, set()), timeout=300)
        loop = asyncio.get_running_loop()
        for keyspace, (sgw_db, scope, collection) in (
            (hotels, (SGW_DB, "travel", "hotels")),
            (scratch, (SGW_INV_DB, "inv", "items")),
        ):
            deadline = loop.time() + 300
            while missing := live.get(keyspace, set()) - {
                row.id for row in (await sync_gateway.get_all_documents(sgw_db, scope, collection)).rows
            }:
                assert loop.time() < deadline, f"{len(missing)} {keyspace} docs never reached Sync Gateway"
                await asyncio.sleep(5)

        self.mark_test_step(
            "`/_active_tasks` is back to its baseline count, and the audit log shows Edge Server started only once"
        )
        deadline = loop.time() + 60
        while (count := len(await admin.get_active_tasks())) != baseline_tasks:
            assert loop.time() < deadline, f"{count} active tasks, baseline {baseline_tasks}"
            await asyncio.sleep(2)
        assert len(starts := await env.audit_lines("EdgeServerStarted")) == 1, f"Edge Server restarted: {starts}"

        self.mark_test_step(
            "The databases, collections, queries and settings in effect match the final config; restart Edge Server "
            "on the same files and verify the same"
        )
        observed = await _observe(admin)
        assert observed == state.expected(), f"Observed {observed}, expected {state.expected()}"
        admin = await env.restart(state.config(base, posts_path, scratch_path))
        assert await _observe(admin) == observed
