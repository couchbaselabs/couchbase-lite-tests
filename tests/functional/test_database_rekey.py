import asyncio
import copy
import functools
import json
from collections import Counter, defaultdict
from collections.abc import Awaitable, Iterable
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import aiohttp
import bcrypt
import pytest
from cbltest import CBLPyTest
from cbltest.api.cbltestclass import CBLTestClass
from cbltest.api.database import Database
from cbltest.api.edgeserver import BulkDocOperation, ConfigReloadResult, EdgeServer, ReplicationActivity
from cbltest.api.edgeservermanager import EdgeServerManager
from cbltest.api.error import CblEdgeServerBadResponseError
from cbltest.api.replicator import Replicator
from cbltest.api.replicator_types import (
    ReplicatorActivityLevel,
    ReplicatorBasicAuthenticator,
    ReplicatorCollectionEntry,
    ReplicatorType,
)
from cbltest.api.syncgateway import DatabaseConfig, DocumentUpdateEntry, ScopeConfig, get_basic_auth_headers
from cbltest.asyncfile import read_json_file, write_json_file

SCRIPT_DIR = Path(__file__).parent
BASE_CONFIG = SCRIPT_DIR / "edge_server_config" / "test_database_rekey.json"
# The config reads its own users file, so the provisioned users.json is never touched.
USERS_FILE = "/home/ec2-user/user/rekey_users.json"
DB_DIR = "/home/ec2-user/database"
REMOTE_CERT_DIR = "/home/ec2-user/cert/qe_rekey"
ES_PORT = 59840

PASSWORD = "pass"
NEW_PASSWORD = "newpass"
RW = ["read", "write"]
R = ["read"]

# A database key is a password or a raw AES256 key as 64 hex digits.  KEY_HEX covers the second form.
KEY_A = "rekey-password-a"
KEY_B = "rekey-password-b"
KEY_HEX = "00112233445566778899aabbccddeeff00112233445566778899aabbccddeeff"
BAD_KEY_REASON = "Invalid config: incorrect password/key for database travel"

HOTELS = "travel.hotels"
AIRLINES = "travel.airlines"
LANDMARKS = "travel.landmarks"
BULK = "travel.bulk"
PEOPLE = "names.people"
EXTRA = "names.extra"

SGW_DB = "travel"
SGW_USER = "sgw_user"
SGW_CHANNEL = "rekey"

# test_rekey_using_large_database: 50,000 x 50 KB is about 2.5 GB, and a rekey needs about as much
# again while it runs, so the Edge Server host needs 6 GB or more free.  Lower these for a quick run;
# the rekey must still last long enough for the checks made while it runs (they fail as inconclusive
# if it ends first).
LARGE_DOCS = 50_000
LARGE_DOC_BYTES = 50 * 1024
SEED_BATCH = 100
SEED_PARALLEL = 4
REKEY_TIMEOUT = 120
LARGE_REKEY_TIMEOUT = 1800

LOAD_WORKERS = 50
RELOAD_CYCLES = 20
CONCURRENT_RELOADS = 5

RETRYING = {ReplicatorActivityLevel.OFFLINE, ReplicatorActivityLevel.CONNECTING}
ES_RETRYING = {ReplicationActivity.OFFLINE, ReplicationActivity.CONNECTING}


@functools.cache
def _stable_hash(password: str) -> str:
    """The same bcrypt hash of `password` on every call, so rewriting a users file changes nothing."""
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt(rounds=5)).decode()


def _user(access: dict[str, list[str]], password: str = PASSWORD) -> dict[str, Any]:
    return {"password": _stable_hash(password), "access": access}


def _users(es: EdgeServerManager, **changes: dict[str, Any] | None) -> dict[str, Any]:
    """
    The users file every test starts from (the provisioned admin and `user1`), with `changes` applied:
    a user mapped to an entry is added or replaced, a user mapped to None is deleted.
    """
    users: dict[str, Any] = {
        es.admin_user: {"password": _stable_hash(es.admin_password), "roles": ["admin"]},
        "user1": _user({"travel.*": RW, "names.*": RW, "posts.*": RW}),
    }
    for name, entry in changes.items():
        if entry is None:
            users.pop(name, None)
        else:
            users[name] = entry
    return users


def _fresh_path(name: str) -> str:
    """A database path no other test uses.  /reset-all-dbs deletes it after the test."""
    return f"{DB_DIR}/rekey_{name}_{uuid4().hex[:8]}.cblite2"


async def _base_config() -> dict[str, Any]:
    """The base config, with a new unencrypted `travel` and an audit log of its own."""
    config = await read_json_file(BASE_CONFIG)
    config["databases"]["travel"]["path"] = _fresh_path("travel")
    config["logging"]["audit"]["file"] = f"/home/ec2-user/audit/rekey_{uuid4().hex[:8]}.txt"
    return config


def _with_db(config: dict[str, Any], db: str, **settings: Any) -> dict[str, Any]:
    """A copy of `config` with settings of database `db` set (a value of None removes the key)."""
    result = copy.deepcopy(config)
    database = result["databases"].setdefault(db, {})
    for key, value in settings.items():
        if value is None:
            database.pop(key, None)
        else:
            database[key] = value
    return result


def _keys(config: dict[str, Any], db: str, password: str | None, previous: str | None = None) -> dict[str, Any]:
    """
    A copy of `config` with the key settings of `db`.  None omits the setting: no `password` is an
    unencrypted database, and no `previous_password` is a rekey from no key.
    """
    return _with_db(config, db, password=password, previous_password=previous)


class _RekeyEnv:
    """One Edge Server, the config and users file it runs on, and helpers to change, reload and restart them."""

    def __init__(self, es: EdgeServerManager, tmp_path: Path) -> None:
        self.es = es
        self.tmp_path = tmp_path
        self.admin: EdgeServer | None = None

    async def restart(self, config: dict[str, Any]) -> EdgeServer:
        """Stop Edge Server, and start it on `config`, keeping the databases and the users file."""
        await self.es.kill_server()
        config_path = self.tmp_path / f"{self.es}_{uuid4().hex[:8]}.json"
        await write_json_file(str(config_path), config)
        self.admin = await self.es.start_server(str(config_path))
        return self.admin

    async def start(self, config: dict[str, Any], users: dict[str, Any]) -> EdgeServer:
        """Write `users` as the users file, and restart Edge Server on `config`."""
        await self.write(users=users)
        return await self.restart(config)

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

    async def assert_start_fails(self, config: dict[str, Any], db: str = "travel") -> None:
        """Assert that Edge Server does not start on `config`."""
        try:
            admin = await self.restart(config)
        except Exception:  # The sidecar reports the process exited, or nothing listens within 60 s.
            return
        status = await _status(admin.get_db_info(db))
        raise AssertionError(f"Edge Server {self.es} started on a config it should refuse (GET /{db} -> {status})")


async def _status(request: Awaitable[Any]) -> int:
    """The HTTP status a REST request was answered with, reporting any success as 200."""
    try:
        await request
        return 200
    except CblEdgeServerBadResponseError as e:
        return e.code


def _split(keyspace: str) -> tuple[str, str, str]:
    """`db.scope.collection` or `db` to (db, scope, collection) for the EdgeServer client."""
    db, _, rest = keyspace.partition(".")
    scope, _, collection = rest.partition(".")
    return db, scope, collection


def _keyspace(collection: str, db_name: str = "travel") -> str:
    """The Edge Server keyspace of a collection name (`travel.hotels` -> `travel.travel.hotels`)."""
    return f"{db_name}.{collection}"


async def _es_ids(client: EdgeServer, keyspace: str) -> set[str]:
    """The document IDs in `keyspace` on Edge Server."""
    return {row.id for row in (await client.get_all_documents(*_split(keyspace))).rows}


async def _put_es(client: EdgeServer, keyspace: str, doc_id: str, body: dict[str, Any] | None = None) -> None:
    """Create `doc_id` in `keyspace` on Edge Server."""
    await client.put_document_with_id(body or {"origin": "es"}, doc_id, *_split(keyspace))


async def _wait_es(client: EdgeServer, keyspace: str, doc_ids: list[str]) -> None:
    """Wait (up to 60 s) until every one of `doc_ids` is in `keyspace` on Edge Server."""
    db, scope, collection = _split(keyspace)
    await client.wait_for_documents(db, doc_ids, scope=scope, collection=collection)


async def _seed(client: EdgeServer, keyspace: str, count: int, prefix: str) -> list[str]:
    """Create `count` small docs in `keyspace` on Edge Server, and return their IDs."""
    doc_ids = [f"{prefix}_seed_{i}" for i in range(count)]
    await client.bulk_doc_op([BulkDocOperation({"n": i}, _id=d) for i, d in enumerate(doc_ids)], *_split(keyspace))
    return doc_ids


async def _seed_large_collection(es: EdgeServerManager, keyspace: str, count: int, size: int) -> None:
    """
    Fill `keyspace` with `count` docs of `size` bytes each.  Posts `_bulk_docs` with aiohttp directly,
    because the framework's HTTP log records every request body and would grow to the size of the data.
    """
    payload = "x" * size
    semaphore = asyncio.Semaphore(SEED_PARALLEL)
    headers = get_basic_auth_headers(es.admin_user, es.admin_password)
    async with aiohttp.ClientSession(f"http://{es}:{ES_PORT}", headers=headers) as session:

        async def post(start: int) -> None:
            docs = [
                {"_id": f"bulk_{i:06d}", "n": i, "payload": payload}
                for i in range(start, min(start + SEED_BATCH, count))
            ]
            async with semaphore, session.post(f"/{keyspace}/_bulk_docs", json={"docs": docs}) as resp:
                body = await resp.json()
                assert resp.status == 201, f"_bulk_docs from {start}: {resp.status} {body}"
                errors = [r for r in body if "error" in r]
                assert not errors, f"_bulk_docs from {start}: {len(errors)} failed, e.g. {errors[0]}"

        await asyncio.gather(*(post(start) for start in range(0, count, SEED_BATCH)))


async def _put_local(db: Database, collection: str, doc_ids: list[str]) -> None:
    """Create `doc_ids` in `collection` of the local database."""
    async with db.batch_updater() as updater:
        for doc_id in doc_ids:
            updater.upsert_document(collection, doc_id, [{"origin": "cbl"}])


async def _local_ids(db: Database, collection: str) -> set[str]:
    """The document IDs in `collection` of the local database."""
    return {doc.id for doc in (await db.get_all_documents(collection))[collection]}


async def _wait_local(db: Database, collection: str, doc_ids: list[str], timeout: float = 60) -> None:
    """Wait until every one of `doc_ids` is in `collection` of the local database."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while missing := set(doc_ids) - await _local_ids(db, collection):
        assert loop.time() < deadline, f"{sorted(missing)} never reached {db.name}.{collection}"
        await asyncio.sleep(1)


async def _start_replicator(db: Database, es: EdgeServer, user: str, collections: list[str]) -> Replicator:
    """Start a continuous push/pull replicator with Edge Server database `travel` as `user`."""
    replicator = Replicator(
        db,
        es.replication_url("travel"),
        replicator_type=ReplicatorType.PUSH_AND_PULL,
        continuous=True,
        authenticator=ReplicatorBasicAuthenticator(user, PASSWORD),
        collections=[ReplicatorCollectionEntry(collections)],
    )
    await replicator.start()
    return replicator


async def _assert_reconnects(replicator: Replicator, timeout: float = 120) -> None:
    """Wait until `replicator` is idle with no error, failing at once if it stops instead of retrying."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        status = await replicator.get_status()
        assert status.activity != ReplicatorActivityLevel.STOPPED, (
            f"{replicator} stopped with {status.error} instead of reconnecting after the rekey"
        )
        if status.activity == ReplicatorActivityLevel.IDLE and status.error is None:
            return
        assert loop.time() < deadline, f"{replicator} not idle within {timeout} s: {status.activity} {status.error}"
        await asyncio.sleep(0.5)


# The shape of a rekey task in /_active_tasks is not documented yet.  These three helpers are the only
# code that reads it, so correct them here once it is.
async def _rekey_tasks(admin: EdgeServer) -> list[dict[str, Any]]:
    """The rekey tasks `/_active_tasks` lists, active or waiting."""
    return [t for t in await admin.get_active_tasks() if "rekey" in str(t.get("type", "")).lower()]


def _task_db(task: dict[str, Any]) -> str:
    return str(task.get("database", task.get("db", "")))


def _is_waiting(task: dict[str, Any]) -> bool:
    return str(task.get("status", "")).lower() == "waiting"


async def _wait_rekey_active(admin: EdgeServer, db: str, timeout: float = 30) -> None:
    """Wait until a rekey of `db` is running (not waiting)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        tasks = await _rekey_tasks(admin)
        if any(_task_db(t) == db and not _is_waiting(t) for t in tasks):
            return
        assert loop.time() < deadline, f"No active rekey of {db} within {timeout} s: {tasks}"
        await asyncio.sleep(0.25)


async def _wait_rekeys_done(
    admin: EdgeServer, *, replicators: Iterable[Replicator] = (), timeout: float = REKEY_TIMEOUT
) -> set[ReplicatorActivityLevel]:
    """
    Poll `/_active_tasks` until it lists no rekey, asserting that no replicator in `replicators` stops
    meanwhile (a rekey must leave clients retrying).

    :return: Every activity level the replicators were seen in
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    seen: set[ReplicatorActivityLevel] = set()
    while tasks := await _rekey_tasks(admin):
        for replicator in replicators:
            status = await replicator.get_status()
            seen.add(status.activity)
            assert status.activity != ReplicatorActivityLevel.STOPPED, (
                f"{replicator} stopped with {status.error} while the database was rekeying, instead of retrying"
            )
        assert loop.time() < deadline, f"Rekey still running after {timeout} s: {tasks}"
        await asyncio.sleep(0.5)
    return seen


async def _wait_for_audit(env: _RekeyEnv, texts: tuple[str, ...], count: int, timeout: float = REKEY_TIMEOUT) -> None:
    """Wait until the audit log has `count` lines that contain all of `texts`."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while len(lines := await env.audit_lines(*texts)) < count:
        assert loop.time() < deadline, f"Expected {count} audit lines with {texts}, found {len(lines)}: {lines}"


async def _rekeys(env: _RekeyEnv, event: str, db: str) -> int:
    """How many `RekeyDatabaseStarted` or `RekeyDatabaseEnded` audit events there are for `db`."""
    return len(await env.audit_lines(event, f'"{db}"'))


def _lists_change(result: ConfigReloadResult, text: str) -> bool:
    """Whether the `configuration` section of a reload result mentions `text`, e.g. a collection."""
    return any(text in " ".join(entry) for entry in result.configuration)


@pytest.mark.min_test_servers(1)
@pytest.mark.min_edge_servers(1)
class TestDatabaseRekeyClients(CBLTestClass):
    @pytest.mark.asyncio(loop_scope="session")
    @pytest.mark.parametrize("old_key, new_key", [(None, KEY_B), (KEY_A, None)], ids=["encrypt", "decrypt"])
    async def test_rekey_on_reload(
        self, cblpytest: CBLPyTest, dataset_path: Path, tmp_path: Path, old_key: str | None, new_key: str | None
    ) -> None:
        es = cblpytest.edge_servers[0]
        ts = cblpytest.test_servers[0]
        await self.skip_if_es_not(es.get_admin_client(), ">= 1.2")
        await self.skip_if_not_edge_server_compatible(ts)
        env = _RekeyEnv(es, tmp_path)
        hotels = _keyspace(HOTELS)

        self.mark_test_step(
            "Start Edge Server with a new `travel` (hotels, airlines) on the old key and `user1`, seed 100 docs in "
            "`travel.hotels`, and start a continuous push/pull replicator on `travel.hotels` as `user1` that pulls them"
        )
        config = _keys(await _base_config(), "travel", old_key)
        admin = await env.start(config, _users(es))
        seeded = await _seed(admin, hotels, 100, "t1")
        (db1,) = await ts.create_and_reset_db(["db1"], collections=[HOTELS])
        replicator = await _start_replicator(db1, admin, "user1", [HOTELS])
        await replicator.wait_for(ReplicatorActivityLevel.IDLE, timeout=timedelta(seconds=90))
        await _wait_local(db1, HOTELS, seeded)

        self.mark_test_step(
            "Reload once with `password` set to the new key and `previous_password` to the old one, "
            "`travel.landmarks` added, and `user2` (read on `travel.travel.landmarks`) added"
        )
        rekeyed = _keys(
            _with_db(config, "travel", collections=[HOTELS, AIRLINES, LANDMARKS]), "travel", new_key, old_key
        )
        result = await env.reload(rekeyed, _users(es, user2=_user({"travel.travel.landmarks": R})))

        self.mark_test_step("Verify the reload returns 200 listing `travel.landmarks` and `users.added` = [`user2`]")
        assert result.status == 200, f"Reload: expected 200, got {result.status} {result.body}"
        assert _lists_change(result, LANDMARKS), f"travel.landmarks not listed: {result.body}"
        assert result.users.get("added") == ["user2"], result.body

        self.mark_test_step(
            "Create a doc in `db1` while the rekey runs, poll `/_active_tasks` until the rekey task is gone, and "
            "verify one `RekeyDatabaseStarted` and one `RekeyDatabaseEnded` audit event for `travel`"
        )
        await _put_local(db1, HOTELS, ["t1_during"])
        await _wait_rekeys_done(admin, replicators=[replicator])
        await _wait_for_audit(env, ("RekeyDatabaseEnded", '"travel"'), 1)
        assert await _rekeys(env, "RekeyDatabaseStarted", "travel") == 1

        self.mark_test_step(
            "Verify the replicator is idle again, the doc reaches `travel.hotels`, and `user2` reads a new doc in "
            "`travel.landmarks`"
        )
        await _assert_reconnects(replicator)
        await _wait_es(admin, hotels, ["t1_during"])
        await _put_es(admin, _keyspace(LANDMARKS), "t1_landmark")
        async with env.client("user2") as client:
            assert "t1_landmark" in await _es_ids(client, _keyspace(LANDMARKS))

        self.mark_test_step(
            "Reload the same files again (`previous_password` still set), and verify it returns 304 and starts no rekey"
        )
        result = await env.reload()
        assert result.status == 304, f"Reload: expected 304, got {result.status} {result.body}"
        assert not await _rekey_tasks(admin)
        assert await _rekeys(env, "RekeyDatabaseStarted", "travel") == 1

        self.mark_test_step(
            "Restart Edge Server without `previous_password`, and verify `travel` opens with the seeded docs and "
            "the doc created during the rekey"
        )
        admin = await env.restart(_keys(rekeyed, "travel", new_key))
        assert {*seeded, "t1_during"} <= await _es_ids(admin, hotels)

        if new_key is not None:
            self.mark_test_step("Restart Edge Server with only the old key, and verify it fails to start")
            await env.assert_start_fails(_keys(rekeyed, "travel", old_key))
        else:
            self.mark_test_step(
                "Restart Edge Server with only the old key on the now unencrypted `travel`, and verify Edge Server "
                "encrypts it at startup (a second `RekeyDatabaseEnded` for `travel`) and keeps its docs"
            )
            admin = await env.restart(_keys(rekeyed, "travel", old_key))
            await _wait_rekeys_done(admin)
            await _wait_for_audit(env, ("RekeyDatabaseEnded", '"travel"'), 2)
            assert {*seeded, "t1_during"} <= await _es_ids(admin, hotels)


WRONG_KEY_CASES: dict[str, dict[str, str | None]] = {
    "changed_without_previous": {"password": KEY_B},
    "wrong_previous": {"password": KEY_B, "previous_password": "not-the-key"},
    "removed_without_previous": {"password": None},
}


@dataclass
class _Load:
    """What the workers of test_reloads_and_rekeys_under_load saw."""

    stop: asyncio.Event = field(default_factory=asyncio.Event)
    counts: Counter[str] = field(default_factory=Counter)
    unexpected: Counter[str] = field(default_factory=Counter)
    written: defaultdict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    peak_active_rekeys: int = 0

    def record(self, what: str, status: int) -> int:
        """Count a response; anything but success or 503 (database rekeying) is unexpected."""
        self.counts[f"{what} {status}"] += 1
        if status not in (200, 503):
            self.unexpected[f"{what} {status}"] += 1
        return status


async def _load_status(request: Awaitable[Any]) -> int:
    """_status, reporting a dropped connection as -1."""
    try:
        return await _status(request)
    except (aiohttp.ClientError, TimeoutError):
        return -1


async def _crud_worker(load: _Load, client: EdgeServer, who: str, keyspace: str, index: int) -> None:
    db, scope, collection = _split(keyspace)
    n = 0
    while not load.stop.is_set():
        doc_id = f"load_{who}_{index}_{n}"
        n += 1
        if load.record(f"{who} PUT {keyspace}", await _load_status(_put_es(client, keyspace, doc_id))) == 200:
            load.written[keyspace].add(doc_id)
            load.record(f"{who} GET {keyspace}", await _load_status(client.get_document(db, doc_id, scope, collection)))
        await asyncio.sleep(0.1)


async def _query_worker(load: _Load, client: EdgeServer, who: str) -> None:
    db, scope, collection = _split(_keyspace(HOTELS))
    while not load.stop.is_set():
        query = client.adhoc_query(db, scope, collection, query="SELECT meta().id FROM travel.hotels LIMIT 5")
        load.record(f"{who} query", await _load_status(query))
        await asyncio.sleep(0.1)


async def _changes_worker(load: _Load, client: EdgeServer, who: str, keyspace: str) -> None:
    """Keep a changes feed open, opening a new one whenever Edge Server ends it (as a rekey does)."""
    while not load.stop.is_set():
        try:
            stream = await client.open_changes_stream(*_split(keyspace))
        except CblEdgeServerBadResponseError as e:
            load.record(f"{who} changes {keyspace}", e.code)
            await asyncio.sleep(0.5)
            continue
        except (aiohttp.ClientError, TimeoutError):
            load.record(f"{who} changes {keyspace}", -1)
            await asyncio.sleep(0.5)
            continue
        load.record(f"{who} changes {keyspace}", 200)
        async with stream:
            while not load.stop.is_set() and not stream.ended:
                await asyncio.sleep(0.5)


async def _monitor_rekeys(load: _Load, admin: EdgeServer) -> None:
    """Sample `/_active_tasks` until the load stops, keeping the most rekeys seen running at once."""
    while not load.stop.is_set():
        active = sum(1 for t in await _rekey_tasks(admin) if not _is_waiting(t))
        load.peak_active_rekeys = max(load.peak_active_rekeys, active)
        await asyncio.sleep(0.25)


def _load_config(config: dict[str, Any], current: str, previous: str | None, extra: bool) -> dict[str, Any]:
    """`config` with both databases on `current` (after `previous`), and `names.extra` if `extra`."""
    collections = [PEOPLE, EXTRA] if extra else [PEOPLE]
    config = _keys(_keys(config, "travel", current, previous), "names", current, previous)
    return _with_db(config, "names", collections=collections)


def _assert_rekeys_never_overlap(lines: list[str], expected: int) -> None:
    """Assert the rekey audit events pair up, Started then Ended for the same database, one rekey at a time."""
    running: str | None = None
    started = 0
    for line in lines:
        db = "travel" if '"travel"' in line else "names" if '"names"' in line else line
        if "RekeyDatabaseStarted" in line:
            assert running is None, f"Rekey of {db} started while {running} was rekeying: {lines}"
            running, started = db, started + 1
        elif "RekeyDatabaseEnded" in line:
            assert running == db, f"Rekey of {db} ended, but {running} was the one running: {lines}"
            running = None
    assert running is None and started == expected, f"Expected {expected} complete rekeys: {lines}"


@pytest.mark.min_edge_servers(1)
class TestDatabaseRekeyServer(CBLTestClass):
    @pytest.mark.asyncio(loop_scope="session")
    @pytest.mark.parametrize("case", list(WRONG_KEY_CASES))
    async def test_rekey_rejected_wrong_key(
        self, cblpytest: CBLPyTest, dataset_path: Path, tmp_path: Path, case: str
    ) -> None:
        es = cblpytest.edge_servers[0]
        await self.skip_if_es_not(es.get_admin_client(), ">= 1.2")
        env = _RekeyEnv(es, tmp_path)
        hotels = _keyspace(HOTELS)

        self.mark_test_step("Start Edge Server with a new `travel` encrypted with key A and `user1`, and seed 20 docs")
        good = _keys(await _base_config(), "travel", KEY_A)
        admin = await env.start(good, _users(es))
        seeded = await _seed(admin, hotels, 20, "t2")

        self.mark_test_step(f"Write a config with `{case}` key settings, and a users file that adds `user2`")
        bad = _with_db(good, "travel", **WRONG_KEY_CASES[case])
        await env.write(bad, _users(es, user2=_user({"travel.*": RW})))

        self.mark_test_step(
            f'Reload, and verify it returns 422 "{BAD_KEY_REASON}", no rekey starts, `travel` still serves its '
            "docs to `user1`, and `user2` gets 401"
        )
        result = await admin.reload_config()
        assert result.status == 422 and result.reason == BAD_KEY_REASON, f"Reload: {result.status} {result.body}"
        assert not await _rekey_tasks(admin)
        assert not await env.audit_lines("RekeyDatabaseStarted")
        async with env.client("user1") as client:
            assert set(seeded) <= await _es_ids(client, hotels)
        async with env.client("user2") as client:
            assert await _status(client.get_all_documents(*_split(hotels))) == 401

        self.mark_test_step("Restart Edge Server on the bad config, and verify it fails to start")
        await env.assert_start_fails(bad)

        self.mark_test_step("Restart Edge Server on the good config, and verify `travel` opens with its docs")
        admin = await env.restart(good)
        assert set(seeded) <= await _es_ids(admin, hotels)

    @pytest.mark.asyncio(loop_scope="session")
    async def test_reloads_and_rekeys_under_load(
        self, cblpytest: CBLPyTest, dataset_path: Path, tmp_path: Path
    ) -> None:
        es = cblpytest.edge_servers[0]
        await self.skip_if_es_not(es.get_admin_client(), ">= 1.2")
        env = _RekeyEnv(es, tmp_path)
        hotels, airlines, people = _keyspace(HOTELS), _keyspace(AIRLINES), _keyspace(PEOPLE, "names")

        self.mark_test_step(
            "Start Edge Server with new `travel` (hotels, airlines) and `names` (people) databases, both encrypted "
            "with key A, users `user1` and `user2`, the default audit events only (all would grow with the load), "
            "and seed docs in `travel.hotels` and `names.people`"
        )
        base = _with_db(await _base_config(), "names", path=_fresh_path("names"), create=True)
        base["logging"]["audit"].pop("enable")
        users = functools.partial(_users, es, user2=_user({"travel.*": RW}))
        admin = await env.start(_load_config(base, KEY_A, None, extra=False), users())
        await _seed(admin, hotels, 50, "t4")
        await _seed(admin, people, 50, "t4")

        self.mark_test_step(
            f"Start {LOAD_WORKERS} workers until the reloads end: CRUD as `user1` and `user2`, ad hoc queries, and "
            "changes feeds as the admin, and sample `/_active_tasks` for rekeys"
        )
        load = _Load()
        async with env.client("user1") as user1, env.client("user2") as user2:
            workers = []
            for i in range(LOAD_WORKERS):
                match i % 5:
                    case 0:
                        workers.append(_crud_worker(load, user1, "user1", hotels, i))
                    case 1:
                        workers.append(_crud_worker(load, user1, "user1", people, i))
                    case 2:
                        workers.append(_crud_worker(load, user2, "user2", airlines, i))
                    case 3:
                        workers.append(_query_worker(load, user1 if i % 2 else user2, "user1" if i % 2 else "user2"))
                    case _:
                        workers.append(_changes_worker(load, admin, "admin", hotels if i % 2 else people))
            tasks = [asyncio.create_task(w) for w in [*workers, _monitor_rekeys(load, admin)]]

            self.mark_test_step(
                f"Run {RELOAD_CYCLES} cycles of {CONCURRENT_RELOADS} concurrent reloads.  Odd cycles rekey `travel` "
                "and `names` (key A <-> raw hex key, with `previous_password`) and add `names.extra` and `user3`; "
                "even cycles remove them.  Verify each cycle has exactly one 200 listing the user and collection "
                "change and the others return 304, or 503 naming the rekey, then wait until the rekeys end"
            )
            current, previous = KEY_A, None
            rekeys = 0
            try:
                for cycle in range(1, RELOAD_CYCLES + 1):
                    odd = cycle % 2 == 1
                    if odd:
                        current, previous = (KEY_HEX if current == KEY_A else KEY_A), current
                    user3 = _user({"names.*": R}) if odd else None
                    await env.write(_load_config(base, current, previous, extra=odd), users(user3=user3))
                    results = await asyncio.gather(*(admin.reload_config() for _ in range(CONCURRENT_RELOADS)))

                    summary = [(r.status, r.body) for r in results]
                    statuses = [r.status for r in results]
                    assert statuses.count(200) == 1 and set(statuses) <= {200, 304, 503}, f"Cycle {cycle}: {summary}"
                    applied = next(r for r in results if r.status == 200)
                    assert applied.users.get("added" if odd else "removed") == ["user3"], f"Cycle {cycle}: {summary}"
                    assert _lists_change(applied, EXTRA), f"Cycle {cycle}: {EXTRA} not listed: {summary}"
                    for r in results:
                        assert r.status != 503 or "rekey" in r.reason.lower(), f"Cycle {cycle}: {summary}"
                        assert r.status != 304 or not r.body, f"Cycle {cycle}: {summary}"

                    if odd:
                        rekeys += 2
                        await _wait_for_audit(env, ("RekeyDatabaseEnded",), rekeys)
                    await _wait_rekeys_done(admin)
            finally:
                load.stop.set()
                outcomes = await asyncio.gather(*tasks, return_exceptions=True)

        self.mark_test_step(
            "Verify no worker failed or got a response other than success or 503, at most one rekey ran at a time, "
            "and the audit log pairs each `RekeyDatabaseStarted` with its `RekeyDatabaseEnded` without overlap"
        )
        failures = [o for o in outcomes if isinstance(o, BaseException)]
        assert not failures, f"Workers failed: {failures}"
        assert not load.unexpected, f"Unexpected responses: {dict(load.unexpected)} (all: {dict(load.counts)})"
        assert load.peak_active_rekeys <= 1, f"{load.peak_active_rekeys} rekeys were active at once"
        _assert_rekeys_never_overlap(await env.audit_lines("RekeyDatabase"), rekeys)

        self.mark_test_step("Verify every doc a worker wrote is on Edge Server")
        for keyspace, doc_ids in load.written.items():
            assert not (missing := doc_ids - await _es_ids(admin, keyspace)), f"{len(missing)} missing from {keyspace}"

        self.mark_test_step(
            "Restart Edge Server on the final key without `previous_password`, verify the docs are still there, then "
            "restart with only the other key and verify it fails to start"
        )
        admin = await env.restart(_load_config(base, current, None, extra=False))
        for keyspace, doc_ids in load.written.items():
            assert doc_ids <= await _es_ids(admin, keyspace), f"Docs missing from {keyspace} after restart"
        await env.assert_start_fails(_load_config(base, KEY_HEX if current == KEY_A else KEY_A, None, extra=False))


async def _set_up_sync_gateway(cblpytest: CBLPyTest) -> None:
    """Create Sync Gateway database `travel` (collection travel.hotels) with a user on channel `rekey`."""
    server = cblpytest.couchbase_servers[0]
    sync_gateway = cblpytest.sync_gateways[0]
    await server.create_bucket(SGW_DB)
    server.create_collections(SGW_DB, "travel", ["hotels"])
    sync = {"sync": "function(doc){channel(doc.channels);}"}
    payload = DatabaseConfig(
        bucket=SGW_DB, scopes={"travel": ScopeConfig(collections={"hotels": sync})}, num_index_replicas=0
    )
    await cblpytest.sync_gateway_cluster.create_database(SGW_DB, payload)
    access = sync_gateway.create_collection_access_dict({HOTELS: [SGW_CHANNEL]})
    await sync_gateway.add_user(SGW_DB, SGW_USER, PASSWORD, access)


async def _wait_replication_retrying(es: EdgeServer, task_id: int, timeout: float = 60) -> None:
    """Wait until a replication on `es` is retrying (offline or connecting), failing if it stops instead."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while (replication := await es.replication_status(task_id)).status not in ES_RETRYING:
        assert replication.status != ReplicationActivity.STOPPED, (
            f"Replication stopped instead of retrying: {replication}"
        )
        assert loop.time() < deadline, f"Replication not retrying within {timeout} s: {replication}"
        await asyncio.sleep(0.5)
    assert replication.error is None or replication.error.code == 503, f"Expected 503: {replication}"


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


@pytest.mark.min_test_servers(1)
@pytest.mark.min_edge_servers(2)
@pytest.mark.min_sync_gateways(1)
@pytest.mark.min_couchbase_servers(1)
class TestDatabaseRekeyTopology(CBLTestClass):
    @pytest.mark.asyncio(loop_scope="session")
    async def test_rekey_using_large_database(self, cblpytest: CBLPyTest, dataset_path: Path, tmp_path: Path) -> None:
        es1, es2 = cblpytest.edge_servers[0], cblpytest.edge_servers[1]
        ts = cblpytest.test_servers[0]
        sync_gateway = cblpytest.sync_gateways[0]
        await self.skip_if_es_not(es1.get_admin_client(), ">= 1.2")
        await self.skip_if_not_edge_server_compatible(ts)
        env1, env2 = _RekeyEnv(es1, tmp_path), _RekeyEnv(es2, tmp_path)
        hotels = _keyspace(HOTELS)
        carol = {"carol": _user({"names.*": RW})}

        self.mark_test_step("Set up Sync Gateway database `travel` (hotels) with `sgw_user` on channel `rekey`")
        await _set_up_sync_gateway(cblpytest)
        sgw_url = sync_gateway.replication_url(SGW_DB)

        self.mark_test_step(
            "Start Edge Server 1 with a new `travel` (hotels, bulk), `names` and a new `posts`, users `user1` and "
            "`carol`, and a continuous bidirectional replication of `travel.hotels` with Sync Gateway; wait until "
            "it is idle"
        )
        sgw_cert = f"{REMOTE_CERT_DIR}/sg_cert.pem"
        await es1.write_file(sgw_cert, sync_gateway.tls_cert() or "")
        replication = {
            "source": sgw_url,
            "target": "travel",
            "bidirectional": True,
            "continuous": True,
            "collections": [HOTELS],
            "pinned_cert": sgw_cert,
            "auth": {"user": SGW_USER, "password": PASSWORD},
        }
        config1 = _with_db(await _base_config(), "travel", collections=[HOTELS, BULK])
        config1 = _with_db(config1, "posts", path=_fresh_path("posts"), create=True, enable_client_sync=True)
        config1["replications"] = [replication]
        admin1 = await env1.start(config1, _users(es1, **carol))
        sgw_task = await _only_replication(admin1)

        self.mark_test_step(f"Fill `travel.bulk` on Edge Server 1 with {LARGE_DOCS} docs of {LARGE_DOC_BYTES} bytes")
        await _seed_large_collection(es1, _keyspace(BULK), LARGE_DOCS, LARGE_DOC_BYTES)

        self.mark_test_step(
            "Start Edge Server 2 with a new `travel` (hotels) and a continuous bidirectional replication of "
            "`travel.hotels` with Edge Server 1 as `user1`, and wait until it is idle"
        )
        config2 = _with_db(await _base_config(), "travel", collections=[HOTELS])
        config2["replications"] = [
            {
                "source": f"ws://{es1}:{ES_PORT}/travel",
                "target": "travel",
                "bidirectional": True,
                "continuous": True,
                "collections": [HOTELS],
                "auth": {"user": "user1", "password": PASSWORD},
            }
        ]
        admin2 = await env2.start(config2, _users(es2))
        es2_task = await _only_replication(admin2)

        self.mark_test_step(
            "Start a continuous push/pull replicator on `travel.hotels` with Edge Server 1 as `user1`, and verify a "
            "doc created on Sync Gateway reaches Edge Server 1, Edge Server 2 and the local database"
        )
        (db1,) = await ts.create_and_reset_db(["db1"], collections=[HOTELS])
        replicator = await _start_replicator(db1, admin1, "user1", [HOTELS])
        await replicator.wait_for(ReplicatorActivityLevel.IDLE, timeout=timedelta(seconds=90))
        entry = [DocumentUpdateEntry("t3_before", None, {"channels": [SGW_CHANNEL]})]
        await sync_gateway.update_documents(SGW_DB, entry, "travel", "hotels")
        await _wait_es(admin1, hotels, ["t3_before"])
        await _wait_es(admin2, hotels, ["t3_before"])
        await _wait_local(db1, HOTELS, ["t3_before"])

        self.mark_test_step(
            "Open a changes feed on `travel.hotels` of Edge Server 1, and reload it with key A on `travel`"
        )
        rekeyed = _keys(config1, "travel", KEY_A)
        async with await admin1.open_changes_stream(*_split(hotels)) as stream:
            await env1.reload_ok(rekeyed)

            self.mark_test_step(
                "While the rekey runs, verify GET `/travel` and `_all_docs` on `travel.hotels` return 503, GET "
                '`/names` and `/posts` return 200, and the changes feed ends with "database temporarily unavailable"'
            )
            await _wait_rekey_active(admin1, "travel")
            assert await _status(admin1.get_db_info("travel")) == 503
            assert await _status(admin1.get_all_documents(*_split(hotels))) == 503
            assert await _status(admin1.get_db_info("names")) == 200
            assert await _status(admin1.get_db_info("posts")) == 200
            assert await stream.wait_until_ended(30), "The changes feed stayed open during the rekey"
            assert "database temporarily unavailable" in stream.raw, f"Changes feed ended with: {stream.raw[-500:]}"

        self.mark_test_step(
            'Reload with `carol`\'s password changed, and verify it returns 503 "Database rekeying in progress" and '
            "`carol`'s old password still works"
        )
        carol_changed = {"carol": _user({"names.*": RW}, NEW_PASSWORD)}
        result = await env1.reload(users=_users(es1, **carol_changed))
        assert result.status == 503 and "Database rekeying in progress" in result.reason, f"Reload: {result.body}"
        async with env1.client("carol") as client:
            assert await _status(client.get_db_info("names")) == 200

        self.mark_test_step(
            "Create 10 docs on Sync Gateway and 10 in the local database, and verify Edge Server 2's replication "
            "retries with 503"
        )
        sgw_ids = [f"t3_sgw_{i}" for i in range(10)]
        cbl_ids = [f"t3_cbl_{i}" for i in range(10)]
        entries = [DocumentUpdateEntry(d, None, {"channels": [SGW_CHANNEL]}) for d in sgw_ids]
        await sync_gateway.update_documents(SGW_DB, entries, "travel", "hotels")
        await _put_local(db1, HOTELS, cbl_ids)
        await _wait_replication_retrying(admin2, es2_task)
        assert any(_task_db(t) == "travel" for t in await _rekey_tasks(admin1)), (
            "Inconclusive: the rekey ended before the checks made while it runs; raise LARGE_DOCS"
        )

        self.mark_test_step(
            "Wait until the rekey ends, verifying the local replicator retries and never stops, and verify one "
            "`RekeyDatabaseEnded` audit event for `travel`"
        )
        seen = await _wait_rekeys_done(admin1, replicators=[replicator], timeout=LARGE_REKEY_TIMEOUT)
        assert seen & RETRYING, f"{replicator} was never seen retrying during the rekey (seen {seen})"
        await _wait_for_audit(env1, ("RekeyDatabaseEnded", '"travel"'), 1)

        self.mark_test_step(
            "Verify every replication resumes without being recreated, and the docs converge: Sync Gateway's on Edge "
            "Server 1, Edge Server 2 and the local database, the local ones on Edge Server 1, Sync Gateway and Edge "
            "Server 2"
        )
        await _assert_reconnects(replicator)
        await admin1.wait_for_idle(replication_id=sgw_task, timeout=120)
        await admin2.wait_for_idle(replication_id=es2_task, timeout=120)
        await _wait_es(admin1, hotels, sgw_ids + cbl_ids)
        await _wait_es(admin2, hotels, sgw_ids + cbl_ids)
        await _wait_local(db1, HOTELS, sgw_ids)
        await sync_gateway.wait_for_documents(SGW_DB, cbl_ids, scope="travel", collection="hotels")

        self.mark_test_step(
            "Reload `carol`'s password change again, and verify it returns 200 listing `carol` as modified, and only "
            "her new password works"
        )
        result = await env1.reload_ok(users=_users(es1, **carol_changed))
        assert result.users.get("modified") == ["carol"], result.body
        async with env1.client("carol", NEW_PASSWORD) as client:
            assert await _status(client.get_db_info("names")) == 200
        async with env1.client("carol") as client:
            assert await _status(client.get_db_info("names")) == 401

        self.mark_test_step(
            "Restart Edge Server 1 with `travel` rekeyed to key B (`previous_password` key A) and `names` to the raw "
            "hex key, and verify it serves at once with the `travel` rekey active and the `names` one waiting: "
            "`/travel` returns 503, `/names` and `/posts` return 200"
        )
        both = _keys(_keys(rekeyed, "travel", KEY_B, KEY_A), "names", KEY_HEX)
        loop = asyncio.get_running_loop()
        started_at = loop.time()
        admin1 = await env1.restart(both)
        assert loop.time() - started_at < 30, f"Edge Server 1 took {loop.time() - started_at:.0f} s to serve"
        await _wait_rekey_active(admin1, "travel")
        tasks = await _rekey_tasks(admin1)
        assert sorted((_task_db(t), _is_waiting(t)) for t in tasks) == [("names", True), ("travel", False)], tasks
        assert await _status(admin1.get_db_info("travel")) == 503
        assert await _status(admin1.get_db_info("names")) == 200
        assert await _status(admin1.get_db_info("posts")) == 200

        self.mark_test_step(
            "Stop Edge Server 1 while `names` waits, start it on the same config, and verify `travel` is not rekeyed "
            "again and `names` is"
        )
        admin1 = await env1.restart(both)
        await _wait_rekeys_done(admin1, timeout=LARGE_REKEY_TIMEOUT)
        await _wait_for_audit(env1, ("RekeyDatabaseEnded", '"names"'), 1)
        assert await _rekeys(env1, "RekeyDatabaseStarted", "travel") == 2, "travel was rekeyed again after the restart"
        assert await _rekeys(env1, "RekeyDatabaseEnded", "travel") == 2, "travel's startup rekey did not finish"

        self.mark_test_step(
            "Restart Edge Server 1 without `previous_password`, and verify `travel`, `names` and `posts` open with "
            "their docs"
        )
        admin1 = await env1.restart(_keys(both, "travel", KEY_B))
        assert {"t3_before", *sgw_ids, *cbl_ids} <= await _es_ids(admin1, hotels)
        assert await _status(admin1.get_document("travel", f"bulk_{LARGE_DOCS - 1:06d}", "travel", "bulk")) == 200
        assert await _status(admin1.get_db_info("names")) == 200
        assert await _status(admin1.get_db_info("posts")) == 200

        self.mark_test_step(
            "Restart Edge Server 2 so its replication with Edge Server 1 starts fresh, wait until it is idle, then "
            "reload it with key A on `travel` and `dave` (read on `travel.*`) added"
        )
        admin2 = await env2.restart(config2)
        es2_task = await _only_replication(admin2)
        result = await env2.reload_ok(_keys(config2, "travel", KEY_A), _users(es2, dave=_user({"travel.*": R})))
        assert result.users.get("added") == ["dave"], result.body

        self.mark_test_step(
            "Verify Edge Server 2 rekeys `travel`, its replication resumes and pulls a new doc from Edge Server 1, "
            "and `dave` can read it"
        )
        await _wait_rekeys_done(admin2)
        await _wait_for_audit(env2, ("RekeyDatabaseEnded", '"travel"'), 1)
        await admin2.wait_for_idle(replication_id=es2_task, timeout=120)
        await _put_es(admin1, hotels, "t3_after")
        await _wait_es(admin2, hotels, ["t3_after"])
        async with env2.client("dave") as client:
            assert "t3_after" in await _es_ids(client, hotels)
