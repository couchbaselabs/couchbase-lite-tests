import asyncio
import copy
import functools
import json
from collections.abc import AsyncIterator, Awaitable
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import bcrypt
import pytest
from cbltest import CBLPyTest
from cbltest.api.cbltestclass import CBLTestClass
from cbltest.api.database import Database
from cbltest.api.edgeserver import ConfigReloadResult, EdgeServer, LiteCoreErrorDomain, ReplicationActivity
from cbltest.api.edgeservermanager import LIVE_CONFIG_PATH, EdgeServerManager
from cbltest.api.error import CblEdgeServerBadResponseError
from cbltest.api.replicator import Replicator
from cbltest.api.replicator_types import (
    ReplicatorActivityLevel,
    ReplicatorAuthenticator,
    ReplicatorBasicAuthenticator,
    ReplicatorCollectionEntry,
    ReplicatorSessionAuthenticator,
    ReplicatorStatus,
    ReplicatorType,
)
from cbltest.api.syncgateway import DatabaseConfig, DocumentUpdateEntry, ScopeConfig, get_basic_auth_headers
from cbltest.api.testserver import TestServer
from cbltest.api.x509_certificate import CertKeyPair, create_ca_certificate, create_leaf_certificate
from cbltest.asyncfile import read_json_file, write_json_file
from cbltest.responses import ServerVariant
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from shared.jwt_helper import generate_jwt, generate_rsa_keypair, local_jwt_provider, public_key_to_jwk
from shared.replicator_helpers import wait_for_refused_connection

SCRIPT_DIR = Path(__file__).parent
BASE_CONFIG = SCRIPT_DIR / "edge_server_config" / "test_config_reload.json"
# The config reads its own users file, so the provisioned users.json is never touched.
USERS_FILE = "/home/ec2-user/user/config_reload_users.json"
MISSING_USERS_FILE = "/home/ec2-user/user/config_reload_never_written.json"
EDGE_LOG = "/home/ec2-user/log/edge.log"
REMOTE_CERT_DIR = "/home/ec2-user/cert/qe_config_reload"
ES_PORT = 59840

PASSWORD = "pass"
NEW_PASSWORD = "newpass"
RW = ["read", "write"]
R = ["read"]

HOTELS = "travel.hotels"
AIRLINES = "travel.airlines"
LANDMARKS = "travel.landmarks"
NAMES = "_default._default"

# PRD IDEA-2010 R2.3 asks for an authentication-specific close code when a reload closes a connection.
# Edge Server does not send one yet (SyncTask::stop() closes normally), so a client goes offline and
# reconnects once before it gets 401.  Set this to True when that is fixed: the tests then require
# that the client stops without going offline or reconnecting.
EXPECT_AUTH_CLOSE_CODE = False

RETRYING = {ReplicatorActivityLevel.OFFLINE, ReplicatorActivityLevel.CONNECTING}


def _hash(password: str) -> str:
    """A new bcrypt hash of `password`.  Each call returns a different hash (a new salt)."""
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt(rounds=5)).decode()


@functools.cache
def _stable_hash(password: str) -> str:
    """The same bcrypt hash of `password` on every call, so rewriting a users file changes nothing."""
    return _hash(password)


PASSWORD_HASH = _stable_hash(PASSWORD)
NEW_PASSWORD_HASH = _stable_hash(NEW_PASSWORD)


def _user(access: dict[str, list[str]] | None, password_hash: str | None = PASSWORD_HASH) -> dict[str, Any]:
    """A users-file entry: `access` as its access block (None omits it), and a password unless None."""
    entry: dict[str, Any] = {}
    if password_hash is not None:
        entry["password"] = password_hash
    if access is not None:
        entry["access"] = access
    return entry


def _users(es: EdgeServerManager, **changes: dict[str, Any] | None) -> dict[str, Any]:
    """
    The users file every test starts from, with `changes` applied: a user mapped to an entry is added
    or replaced, a user mapped to None is deleted.  Includes the provisioned admin, so the framework's
    admin client keeps working.
    """
    users: dict[str, Any] = {
        es.admin_user: {"password": _stable_hash(es.admin_password), "roles": ["admin"]},
        "admin2": {"password": PASSWORD_HASH, "roles": ["admin"]},
        "alice": _user({"travel.*": RW, "names.*": RW}),
        "bob": _user({"travel.*": RW, "names.*": RW}),
        "carol": _user({"travel.travel.hotels": RW, "travel.travel.airlines": R}),
        "dave": _user({"travel.travel.hotels": RW}),
        "erin": _user({"travel.*": RW}),
        "frank": _user({"travel.*": RW}),
        "henry": _user({"travel.*": RW}),
        "ivy": _user({"travel.*": RW}),
        "jack": _user({"travel.*": RW}),
        "airline_rw": _user({"travel.travel.airlines": RW}),
    }
    for name, entry in changes.items():
        if entry is None:
            users.pop(name, None)
        else:
            users[name] = entry
    return users


async def _base_config() -> dict[str, Any]:
    """The base config, with an audit log of its own so each test reads only its own audit events."""
    config = await read_json_file(BASE_CONFIG)
    config["logging"]["audit"]["file"] = f"/home/ec2-user/audit/config_reload_{uuid4().hex[:8]}.txt"
    return config


def _changed(config: dict[str, Any], **root: Any) -> dict[str, Any]:
    """A copy of `config` with the given top-level keys set."""
    result = copy.deepcopy(config)
    result.update(root)
    return result


def _with_db(config: dict[str, Any], db: str, **settings: Any) -> dict[str, Any]:
    """A copy of `config` with settings of database `db` set (a value of None removes the key)."""
    result = copy.deepcopy(config)
    for key, value in settings.items():
        if value is None:
            result["databases"][db].pop(key, None)
        else:
            result["databases"][db][key] = value
    return result


def _without_collection(config: dict[str, Any], collection: str, *queries: str) -> dict[str, Any]:
    """A copy of `config` without `collection` of `travel`, and without the named `queries`."""
    result = copy.deepcopy(config)
    travel = result["databases"]["travel"]
    travel["collections"] = [c for c in travel["collections"] if c != collection]
    for query in queries:
        travel["queries"].pop(query)
    return result


class _ReloadEnv:
    """One Edge Server, the config and users file it runs on, and helpers to change and reload them."""

    def __init__(self, es: EdgeServerManager, tmp_path: Path) -> None:
        self.es = es
        self.tmp_path = tmp_path
        self.admin: EdgeServer | None = None

    async def start(self, config: dict[str, Any], users: dict[str, Any], dataset: str = "travel") -> EdgeServer:
        """Write `users` as the users file, and restart Edge Server on `config` with a fresh `dataset`."""
        await self.es.write_file(USERS_FILE, json.dumps(users, indent=2))
        config_path = self.tmp_path / f"{self.es}_{uuid4().hex[:8]}.json"
        await write_json_file(str(config_path), config)
        self.admin = await self.es.configure_dataset(db_name=dataset, config_file=str(config_path))
        return self.admin

    async def write(self, config: dict[str, Any] | None = None, users: dict[str, Any] | str | None = None) -> None:
        """Write a new config and/or users file (a string is written as is, e.g. invalid JSON)."""
        if users is not None:
            await self.es.write_file(USERS_FILE, users if isinstance(users, str) else json.dumps(users, indent=2))
        if config is not None:
            await self.es.write_live_config(config)

    async def reload(
        self, config: dict[str, Any] | None = None, users: dict[str, Any] | str | None = None
    ) -> ConfigReloadResult:
        """Write the given files, then reload as the provisioned admin."""
        await self.write(config, users)
        assert self.admin is not None, "Edge Server was not started"
        return await self.admin.reload_config()

    async def reload_ok(
        self, config: dict[str, Any] | None = None, users: dict[str, Any] | str | None = None
    ) -> ConfigReloadResult:
        """Reload, and assert that it was applied (200)."""
        result = await self.reload(config, users)
        assert result.status == 200, f"Reload: expected 200, got {result.status} {result.body}"
        return result

    def client(self, user: str, password: str = PASSWORD) -> Any:
        """A client signed in as `user` (an async context manager)."""
        return self.es.get_user_client(get_basic_auth_headers(user, password))

    async def log_lines(self, *texts: str) -> list[str]:
        """The lines of Edge Server's console log that contain all of `texts`."""
        assert self.admin is not None, "Edge Server was not started"
        local = await self.admin.download_log_file(EDGE_LOG, self.tmp_path / f"edge_{uuid4().hex[:8]}.log")
        return [line for line in local.read_text(errors="replace").splitlines() if all(t in line for t in texts)]

    async def audit_lines(self, *texts: str) -> list[str]:
        """The audit log lines that contain all of `texts`."""
        assert self.admin is not None, "Edge Server was not started"
        await asyncio.sleep(1)  # Let Edge Server flush its audit records.
        return [line for line in await self.admin.check_audit_log(texts[0]) if all(t in line for t in texts)]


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


async def _es_ids(client: EdgeServer, keyspace: str) -> set[str]:
    """The document IDs in `keyspace` (`travel.travel.hotels` or `names`) on Edge Server."""
    return {row.id for row in (await client.get_all_documents(*_split(keyspace))).rows}


async def _put_es(client: EdgeServer, keyspace: str, doc_id: str, body: dict[str, Any] | None = None) -> None:
    """Create `doc_id` in `keyspace` on Edge Server."""
    await client.put_document_with_id(body or {"origin": "es"}, doc_id, *_split(keyspace))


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
    """The document IDs in `collection` of the local database."""
    return {doc.id for doc in (await db.get_all_documents(collection))[collection]}


async def _wait_local(db: Database, collection: str, doc_ids: list[str], timeout: float = 60) -> None:
    """Wait until every one of `doc_ids` is in `collection` of the local database."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while missing := set(doc_ids) - await _local_ids(db, collection):
        assert loop.time() < deadline, f"{sorted(missing)} never reached {db.name}.{collection}"
        await asyncio.sleep(1)


def _keyspace(collection: str, db_name: str = "travel") -> str:
    """The Edge Server keyspace of a local collection name (`travel.hotels` -> `travel.travel.hotels`)."""
    return db_name if collection == NAMES else f"{db_name}.{collection}"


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


def _basic(user: str, password: str = PASSWORD) -> ReplicatorBasicAuthenticator:
    return ReplicatorBasicAuthenticator(user, password)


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
    """Assert that `replicator` is idle and moves a new doc in each of its directions."""
    status = await replicator.get_status()
    assert status.error is None and status.activity in (
        ReplicatorActivityLevel.IDLE,
        ReplicatorActivityLevel.BUSY,
    ), f"{replicator} should be running, but is {status.activity} with error {status.error}"
    keyspace = _keyspace(collection, db_name)
    if push:
        doc_id = f"{prefix}_cbl_{uuid4().hex[:6]}"
        await _put_local(db, collection, [doc_id])
        await _wait_es(es, keyspace, [doc_id])
    if pull:
        doc_id = f"{prefix}_es_{uuid4().hex[:6]}"
        await _put_es(es, keyspace, doc_id)
        await _wait_local(db, collection, [doc_id])


async def _watch_until_stopped(replicator: Replicator, timeout: float = 90) -> tuple[ReplicatorStatus, set[Any]]:
    """
    Poll `replicator` every 250 ms until it stops.

    :return: Its final status, and every activity level seen on the way
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    seen: set[Any] = set()
    while True:
        status = await replicator.get_status()
        seen.add(status.activity)
        if status.activity == ReplicatorActivityLevel.STOPPED:
            return status, seen
        assert loop.time() < deadline, f"{replicator} did not stop within {timeout} s (seen {seen})"
        await asyncio.sleep(0.25)


async def _is_js(test_server: TestServer) -> bool:
    return (await test_server.info).variant == ServerVariant.JS


async def _assert_auth_closed(replicator: Replicator, test_server: TestServer) -> None:
    """
    Assert that a reload closed `replicator` with an authentication error.  Until Edge Server sends an
    authentication close code (EXPECT_AUTH_CLOSE_CODE), the client is allowed to reconnect once first.
    """
    status, seen = await _watch_until_stopped(replicator)
    error = status.error
    assert error is not None, f"{replicator} stopped without an error"
    expected = {10401, -1} if await _is_js(test_server) else {10401}
    assert error.code in expected, f"{replicator} stopped with {error.code} {error.message}, expected 10401"
    if EXPECT_AUTH_CLOSE_CODE:
        assert not seen & RETRYING, f"{replicator} went {seen & RETRYING} before stopping: it retried"


async def _assert_keeps_running(replicator: Replicator, seconds: float = 5) -> None:
    """Assert that `replicator` stays connected (never stops, goes offline or reconnects) for `seconds`."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + seconds
    while loop.time() < deadline:
        status = await replicator.get_status()
        assert status.error is None and status.activity not in RETRYING | {ReplicatorActivityLevel.STOPPED}, (
            f"{replicator} should keep running, but is {status.activity} with error {status.error}"
        )
        await asyncio.sleep(0.5)


async def _one_time_session(env: _ReloadEnv, user: str) -> str:
    """Mint a one-time session for `travel` as `user`."""
    async with env.client(user) as client:
        return str((await client.create_session("travel"))["one_time_session_id"])


async def _access_matrix(env: _ReloadEnv, users: dict[str, str], keyspaces: list[str]) -> dict[str, int]:
    """
    The HTTP status of a read (`_all_docs`) and a write (`PUT`) on each keyspace for each user.

    :param users: Username to password
    """
    matrix: dict[str, int] = {}
    for user, password in users.items():
        async with env.client(user, password) as client:
            for keyspace in keyspaces:
                db, scope, collection = _split(keyspace)
                matrix[f"{user} read {keyspace}"] = await _status(client.get_all_documents(db, scope, collection))
                doc_id = f"matrix_{user}_{uuid4().hex[:6]}"
                matrix[f"{user} write {keyspace}"] = await _status(
                    client.put_document_with_id({"by": user}, doc_id, db, scope, collection)
                )
    return matrix


def _create_certificates(server_host: str) -> tuple[CertKeyPair, CertKeyPair, CertKeyPair]:
    """A CA, a server certificate for `server_host`, and a client certificate for the framework (`qe-framework`)."""
    ca = create_ca_certificate("QE Config Reload CA")
    server = create_leaf_certificate(server_host, issuer_data=ca, sans=[server_host])
    framework_client = create_leaf_certificate("qe-framework", issuer_data=ca)
    return ca, server, framework_client


@asynccontextmanager
async def _framework_identity(ca: CertKeyPair, client: CertKeyPair) -> AsyncIterator[None]:
    """Put `ca` and `client` in ~/.cbl_certs so the harness can reach an mTLS Edge Server, then restore."""
    cert_dir = Path.home() / ".cbl_certs"
    cert_dir.mkdir(mode=0o700, exist_ok=True)
    files = {
        "ca_cert.pem": ca.pem_bytes(),
        "client_cert.pem": client.pem_bytes(),
        "client_key.pem": client.key_pem_bytes(),
    }
    saved = {name: (cert_dir / name).read_bytes() for name in files if (cert_dir / name).exists()}
    try:
        for name, data in files.items():
            (cert_dir / name).write_bytes(data)
        (cert_dir / "client_key.pem").chmod(0o600)
        yield
    finally:
        for name in files:
            if name in saved:
                (cert_dir / name).write_bytes(saved[name])
            else:
                (cert_dir / name).unlink(missing_ok=True)


async def _mtls_config(es: EdgeServerManager, ca: CertKeyPair, server: CertKeyPair) -> dict[str, Any]:
    """The base config with client certificates required, after writing the certificates to the host."""
    cert_path = f"{REMOTE_CERT_DIR}/server_cert.pem"
    key_path = f"{REMOTE_CERT_DIR}/server_key.pem"
    client_ca_path = f"{REMOTE_CERT_DIR}/client_ca.pem"
    await es.write_file(cert_path, server.pem_bytes())
    await es.write_file(key_path, server.key_pem_bytes())
    await es.write_file(client_ca_path, ca.pem_bytes())
    return _changed(
        await _base_config(),
        https={"tls_cert_path": cert_path, "tls_key_path": key_path, "client_cert_path": client_ca_path},
    )


async def _wait_for_log(env: _ReloadEnv, texts: tuple[str, ...], count: int, timeout: float = 15) -> list[str]:
    """Wait until Edge Server's console log has at least `count` lines containing all of `texts`."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        lines = await env.log_lines(*texts)
        if len(lines) >= count or loop.time() >= deadline:
            assert len(lines) >= count, f"Expected {count} log lines with {texts}, found {len(lines)}: {lines}"
            return lines
        await asyncio.sleep(1)


def _closing(user: str, connection: str = "sync") -> tuple[str, str]:
    """The log text of a reload closing one of `user`'s connections (`sync` or `changes feed`)."""
    return (f"Config reload: closing {connection} #", f"of user '{user}'")


async def _wait_running(replicator: Replicator, timeout: float = 90) -> None:
    """Wait until `replicator` is idle again after reconnecting, with no error."""
    await replicator.wait_for(ReplicatorActivityLevel.IDLE, timeout=timedelta(seconds=timeout))


async def _reaches_idle(replicator: Replicator, timeout: float = 30) -> bool:
    """Whether `replicator` becomes idle with no error (True) or stops (False) within `timeout`."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        status = await replicator.get_status()
        if status.activity == ReplicatorActivityLevel.IDLE and status.error is None:
            return True
        if status.activity == ReplicatorActivityLevel.STOPPED:
            return False
        await asyncio.sleep(0.5)
    return False


async def _assert_stopped_with_error(replicator: Replicator, *, not_codes: tuple[int, ...] = ()) -> int:
    """Wait for `replicator` to stop with an error whose code is not one of `not_codes`, and return the code."""
    status, _ = await _watch_until_stopped(replicator)
    assert status.error is not None, f"{replicator} stopped without an error"
    assert status.error.code not in not_codes, f"{replicator} stopped with {status.error.code} {status.error.message}"
    return status.error.code


async def _wait_busy(replicator: Replicator, timeout: float = 60) -> None:
    """
    Wait until `replicator` is busy.  Fails as inconclusive if it goes idle or stops first, since then
    there is no transfer left to interrupt.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while (status := await replicator.get_status()).activity != ReplicatorActivityLevel.BUSY:
        assert status.activity not in (ReplicatorActivityLevel.IDLE, ReplicatorActivityLevel.STOPPED), (
            f"Inconclusive: {replicator} went {status.activity} before it was seen busy (error {status.error})"
        )
        assert loop.time() < deadline, f"{replicator} was not busy within {timeout} s"
        await asyncio.sleep(0.1)


BLOBS = {
    "xl1.jpg": ("sha1-35626dfbdafb966833ee60121cb7edcf9884bd3f", 21200000),
    "xl2.jpg": ("sha1-49886561f8e26ed5e2ae549897a28aaab44881bd", 52428800),
}
"""Digest and length of each blob, from spec/dataset/blobs.md."""


def _blob_of(index: int) -> str:
    """The blob of the `index`-th doc of the large push: the largest first, then alternating."""
    return "xl2.jpg" if index % 2 == 0 else "xl1.jpg"


async def _assert_blob(client: EdgeServer, doc_id: str, blob: str) -> None:
    """Assert that `doc_id` in `travel.travel.hotels` on Edge Server has `blob` as `image`, whole."""
    body = (await client.get_document("travel", doc_id, "travel", "hotels")).body
    image = body.get("image")
    digest, length = BLOBS[blob]
    assert isinstance(image, dict) and image.get("@type") == "blob", f"{doc_id} has no blob: {body}"
    assert image.get("digest") == digest and image.get("length") == length, (
        f"{doc_id}'s blob is {image.get('digest')} / {image.get('length')}, expected {digest} / {length}"
    )


INVALID_CASES = {
    # Users file cases: the config also removes travel.landmarks, which must not be applied.
    "missing_users_file": "Invalid config:",
    "malformed_users_json": "Invalid config:",
    "empty_users_file": "Invalid config:",
    "unknown_role": "Invalid config:",
    "invalid_access": "Invalid config:",
    "access_not_a_list": "Invalid config:",
    "plaintext_password": "Invalid config:",
    "admin_without_password": "Invalid config: the users list must include an admin with a password",
    # Config cases: the users file also deletes alice, which must not be applied.
    "malformed_config_json": "New config is unreadable:",
    "misspelled_setting": "Invalid config:",
    "query_unknown_collection": "Invalid config:",
    "rolled_back_collection": "Invalid config:",
    "restart_needed": "Restart needed",
}
CONFIG_CASES = {
    "malformed_config_json",
    "misspelled_setting",
    "query_unknown_collection",
    "rolled_back_collection",
    "restart_needed",
}


def _invalid_input(
    case: str, es: EdgeServerManager, config: dict[str, Any]
) -> tuple[dict[str, Any] | str, dict[str, Any] | str]:
    """The (config, users file) to write for an invalid-reload case.  A string is written as is."""
    users = _users(es)
    no_landmarks = _without_collection(config, LANDMARKS)
    match case:
        case "missing_users_file":
            return _changed(no_landmarks, users=MISSING_USERS_FILE), users
        case "malformed_users_json":
            return no_landmarks, json.dumps(users)[:40]
        case "empty_users_file":
            return no_landmarks, " "  # (The sidecar cannot write a 0-byte file.)
        case "unknown_role":
            return no_landmarks, _users(es, alice={**users["alice"], "roles": ["superuser"]})
        case "invalid_access":
            return no_landmarks, _users(es, alice=_user({"travel.*": ["delete"]}))
        case "access_not_a_list":
            return no_landmarks, _users(es, alice={"password": PASSWORD_HASH, "access": {"travel.*": "read"}})
        case "plaintext_password":
            return no_landmarks, _users(es, alice=_user({"travel.*": RW}, password_hash=PASSWORD))
        case "admin_without_password":
            return no_landmarks, _users(es, **{es.admin_user: {"roles": ["admin"]}, "admin2": {"roles": ["admin"]}})

    without_alice = _users(es, alice=None)
    match case:
        case "malformed_config_json":
            return json.dumps(config)[:60], without_alice
        case "misspelled_setting":
            return _changed(config, disconnect_on_user_changes=True), without_alice
        case "query_unknown_collection":
            bad = copy.deepcopy(config)
            bad["databases"]["travel"]["queries"]["nosuch_ids"] = {
                "statement": "SELECT meta().id FROM travel.hotels",
                "allow": {"collections": ["travel.nosuch"]},
            }
            return bad, without_alice
        case "rolled_back_collection":
            # travel.newcoll is created (create: true), then its invalid `indexes` fails the reload.
            collections = {name: {} for name in config["databases"]["travel"]["collections"]}
            collections["travel.newcoll"] = {"indexes": 5}
            return _with_db(config, "travel", create=True, collections=collections), without_alice
        case "restart_needed":
            return _with_db(config, "travel", full_sync=True), _users(es, alice=None, gina=_user(None))
    raise ValueError(f"Unknown case {case}")


@pytest.mark.min_test_servers(1)
@pytest.mark.min_edge_servers(1)
class TestConfigReloadClients(CBLTestClass):
    async def _env(self, cblpytest: CBLPyTest, tmp_path: Path) -> _ReloadEnv:
        """Skip unless Edge Server reloads config at runtime and the test server can sync with it."""
        await self.skip_if_es_not(cblpytest.edge_servers[0].get_admin_client(), ">= 1.2")
        await self.skip_if_not_edge_server_compatible(cblpytest.test_servers[0])
        return _ReloadEnv(cblpytest.edge_servers[0], tmp_path)

    @pytest.mark.asyncio(loop_scope="session")
    async def test_deleted_user_sync_allowed_to_complete(
        self, cblpytest: CBLPyTest, dataset_path: Path, tmp_path: Path
    ) -> None:
        env = await self._env(cblpytest, tmp_path)
        ts = cblpytest.test_servers[0]

        self.mark_test_step(
            "Start Edge Server on the base config, and reset local databases `db1` to `db4` with `travel.hotels`"
        )
        admin = await env.start(await _base_config(), _users(env.es))
        db1, db2, db3, db4 = await ts.create_and_reset_db(["db1", "db2", "db3", "db4"], collections=[HOTELS])

        self.mark_test_step(
            "Mint two one-time sessions for `alice`, start replicators on `travel.hotels` as `alice` (`db1`), "
            "as `alice` with the first session (`db2`), as `carol` (`db3`) and as `bob` (`db4`), "
            "and wait until all are idle"
        )
        session, spare_session = await _one_time_session(env, "alice"), await _one_time_session(env, "alice")
        alice = await _start_replicator(db1, admin, _basic("alice"), [HOTELS])
        alice_session = await _start_replicator(db2, admin, ReplicatorSessionAuthenticator(session), [HOTELS])
        carol = await _start_replicator(db3, admin, _basic("carol"), [HOTELS])
        bob = await _start_replicator(db4, admin, _basic("bob"), [HOTELS])
        await _wait_idle(alice, alice_session, carol, bob)

        self.mark_test_step(
            "Write a users file that deletes `alice` and reduces `carol` to read on `travel.travel.hotels`, "
            "then send 5 reloads at the same time"
        )
        await env.write(users=_users(env.es, alice=None, carol=_user({"travel.travel.hotels": R})))
        results = await asyncio.gather(*(admin.reload_config() for _ in range(5)))

        self.mark_test_step(
            "Verify exactly one reload returns 200 listing `alice` as removed and `carol` as modified, the others "
            "return 304, and the log has the users summary, the cancelled session and a keeps-running entry "
            "for each affected sync"
        )
        assert sorted(r.status for r in results) == [200, 304, 304, 304, 304], [(r.status, r.body) for r in results]
        applied = next(r for r in results if r.status == 200)
        assert applied.users.get("removed") == ["alice"] and applied.users.get("modified") == ["carol"], applied.body
        await _wait_for_log(env, ("Users changed: 0 added, 1 removed, 1 modified",), 1)
        await _wait_for_log(env, ("Cancelled", "session token(s)"), 1)
        await _wait_for_log(env, ("keeps running with its previous access", "of user 'alice'"), 2)
        await _wait_for_log(env, ("keeps running with its previous access", "of user 'carol'"), 1)

        self.mark_test_step(
            "Create a doc in each local database and one on Edge Server, and verify every doc reaches both sides, "
            "including `carol`'s push to the collection that is now read-only for her"
        )
        for replicator, db, prefix in ((alice, db1, "t1a"), (alice_session, db2, "t1s"), (carol, db3, "t1c")):
            await _assert_syncs(replicator, db, admin, HOTELS, prefix)
        await _assert_syncs(bob, db4, admin, HOTELS, "t1b")

        self.mark_test_step(
            "Verify a REST GET as `alice` returns 401, a replicator with `alice`'s unused session is refused, "
            "and a REST PUT to `travel.hotels` as `carol` returns 403"
        )
        async with env.client("alice") as client:
            assert await _status(client.get_all_documents("travel", "travel", "hotels")) == 401
        spare = await _start_replicator(db2, admin, ReplicatorSessionAuthenticator(spare_session), [HOTELS])
        await wait_for_refused_connection(spare, ts)
        async with env.client("carol") as client:
            assert await _status(_put_es(client, "travel.travel.hotels", "t1_carol_rest")) == 403

        self.mark_test_step(
            "Verify as `carol` the named query `hotel_ids` and an ad hoc query on `travel.travel.hotels` return "
            "results, and the named query `airline_ids` and an ad hoc query on `travel.travel.airlines` return 403"
        )
        async with env.client("carol") as client:
            assert await client.named_query("travel", "travel", "hotels", name="hotel_ids")
            assert await client.adhoc_query("travel", "travel", "hotels", query="SELECT meta().id FROM travel.hotels")
            assert await _status(client.named_query("travel", "travel", "airlines", name="airline_ids")) == 403
            query = "SELECT meta().id FROM travel.airlines"
            assert await _status(client.adhoc_query("travel", "travel", "airlines", query=query)) == 403

        self.mark_test_step("Restart Edge Server on the same files, so every replicator reconnects on its own")
        await env.es.kill_server()
        admin = env.admin = await env.es.start_server()

        self.mark_test_step(
            "Verify both `alice` replicators stop with 10401, `carol`'s stops with 10403 (pull-only), "
            "and `bob`'s returns to idle and syncs a new doc"
        )
        await wait_for_refused_connection(alice, ts, timeout=timedelta(seconds=90))
        await wait_for_refused_connection(alice_session, ts, timeout=timedelta(seconds=90))
        await carol.wait_for_error(
            timeout=timedelta(seconds=90), code=10403, message="Attempting to push to a pull-only replicator"
        )
        await _wait_running(bob)
        await _assert_syncs(bob, db4, admin, HOTELS, "t1b2")

        self.mark_test_step("Start a new replicator as `alice`, and verify it stops with 10401")
        await wait_for_refused_connection(await _start_replicator(db1, admin, _basic("alice"), [HOTELS]), ts)

        self.mark_test_step(
            "Reload the original users file, and verify the reload returns 200 listing `alice` as added"
        )
        result = await env.reload_ok(users=_users(env.es))
        assert result.users.get("added") == ["alice"], result.body

        self.mark_test_step(
            "Start a new replicator as `alice` on `db1`, and verify it becomes idle and syncs a new doc "
            "in both directions"
        )
        again = await _start_replicator(db1, admin, _basic("alice"), [HOTELS])
        await _wait_idle(again)
        await _assert_syncs(again, db1, admin, HOTELS, "t1a2")

    @pytest.mark.asyncio(loop_scope="session")
    async def test_disconnect_on_user_change(self, cblpytest: CBLPyTest, dataset_path: Path, tmp_path: Path) -> None:
        env = await self._env(cblpytest, tmp_path)
        ts = cblpytest.test_servers[0]
        async with AsyncExitStack() as stack:
            self.mark_test_step(
                "Start Edge Server on the base config, and reset local databases `db1` to `db10` with "
                "`travel.hotels` and `travel.airlines`"
            )
            base = await _base_config()
            admin = await env.start(base, _users(env.es))
            dbs = await ts.create_and_reset_db([f"db{i}" for i in range(1, 11)], collections=[HOTELS, AIRLINES])
            db = dict(enumerate(dbs, start=1))

            self.mark_test_step(
                "Mint two one-time sessions for `erin`, then start replicators on `travel.hotels` as `frank` (`db1`), "
                "`alice` (`db2`), `erin` (`db3`), `erin` with the first session (`db4`), `carol` (`db5`), "
                "`dave` (`db6`), `bob` (`db7`), `ivy` (`db9`) and `jack` (`db10`), and on `names` as `alice` (`db8`)"
            )
            session, spare_session = await _one_time_session(env, "erin"), await _one_time_session(env, "erin")
            rep = {
                "frank": await _start_replicator(db[1], admin, _basic("frank"), [HOTELS]),
                "alice": await _start_replicator(db[2], admin, _basic("alice"), [HOTELS]),
                "erin": await _start_replicator(db[3], admin, _basic("erin"), [HOTELS]),
                "erin_session": await _start_replicator(
                    db[4], admin, ReplicatorSessionAuthenticator(session), [HOTELS]
                ),
                "carol": await _start_replicator(db[5], admin, _basic("carol"), [HOTELS]),
                "dave": await _start_replicator(db[6], admin, _basic("dave"), [HOTELS]),
                "bob": await _start_replicator(db[7], admin, _basic("bob"), [HOTELS]),
                "alice_names": await _start_replicator(db[8], admin, _basic("alice"), [NAMES], db_name="names"),
                "ivy": await _start_replicator(db[9], admin, _basic("ivy"), [HOTELS]),
                "jack": await _start_replicator(db[10], admin, _basic("jack"), [HOTELS]),
            }

            self.mark_test_step(
                "Start changes feeds on `travel.travel.hotels`: `longpoll` (for a doc that is never written) and "
                "`sse` as `alice`, and `sse` as `carol` and as `jack`, and wait until all replicators are idle"
            )
            feeds = {}
            for user, feed, doc_ids in (
                ("alice", "longpoll", ["t2_never_written"]),
                ("alice", "sse", None),
                ("carol", "sse", None),
                ("jack", "sse", None),
            ):
                client = await stack.enter_async_context(env.client(user))
                stream = await client.open_changes_stream("travel", "travel", "hotels", feed=feed, doc_ids=doc_ids)
                feeds[f"{user}_{feed}"] = await stack.enter_async_context(stream)
            await _wait_idle(*rep.values())

            self.mark_test_step(
                "Reload a users file that deletes `frank` (setting still absent), and verify the reload returns 200 "
                "and `frank`'s replicator keeps running and syncs a new doc"
            )
            await env.reload_ok(users=_users(env.es, frank=None))
            await _assert_keeps_running(rep["frank"])
            await _assert_syncs(rep["frank"], db[1], admin, HOTELS, "t2f")

            self.mark_test_step(
                "Reload a config with `disconnect_on_user_change: true` and a users file that deletes `alice`, "
                "changes `erin`'s password, reduces `carol` to read on `travel.travel.hotels`, gives `dave` read and "
                "write on `travel.travel.airlines`, reduces `jack` to read on `travel.travel.landmarks` only, and "
                "gives `ivy` a new hash of the same password; verify it returns 200 listing `alice` as removed and "
                "`carol`, `dave`, `erin`, `ivy` and `jack` as modified"
            )
            disconnect = _changed(base, disconnect_on_user_change=True)
            users = _users(
                env.es,
                frank=None,
                alice=None,
                erin=_user({"travel.*": RW}, password_hash=NEW_PASSWORD_HASH),
                carol=_user({"travel.travel.hotels": R, "travel.travel.airlines": R}),
                dave=_user({"travel.travel.hotels": RW, "travel.travel.airlines": RW}),
                jack=_user({"travel.travel.hotels": RW, "travel.travel.airlines": RW, "travel.travel.landmarks": R}),
                ivy=_user({"travel.*": RW}, password_hash=_hash(PASSWORD)),
            )
            result = await env.reload_ok(disconnect, users)
            assert result.users.get("removed") == ["alice"], result.body
            assert result.users.get("modified") == ["carol", "dave", "erin", "ivy", "jack"], result.body
            assert any("disconnect_on_user_change" in " ".join(change) for change in result.configuration), result.body

            self.mark_test_step(
                "Verify the Edge Server log shows the syncs of `alice` (2), `erin` (2), `carol`, `jack`, `ivy` and "
                "`frank` closed within 10 seconds, and none of `bob` or `dave`"
            )
            for user, count in (("alice", 2), ("erin", 2), ("carol", 1), ("jack", 1), ("ivy", 1), ("frank", 1)):
                await _wait_for_log(env, _closing(user), count, timeout=10)
            for user in ("bob", "dave"):
                assert not await env.log_lines(*_closing(user)), f"A reload closed {user}'s sync"

            self.mark_test_step(
                "Verify both `alice` replicators and both `erin` replicators end with an authentication error"
            )
            for name in ("alice", "alice_names", "erin", "erin_session"):
                await _assert_auth_closed(rep[name], ts)

            self.mark_test_step(
                "Verify both of `alice`'s feeds end (the `longpoll` response without its closing `last_seq`) "
                "and a new changes request as `alice` returns 401"
            )
            for name in ("alice_longpoll", "alice_sse"):
                assert await feeds[name].wait_until_ended(10), f"{name} is still open"
            assert "last_seq" not in feeds["alice_longpoll"].raw, (
                f"longpoll ended normally: {feeds['alice_longpoll'].raw}"
            )
            await _wait_for_log(env, _closing("alice", "changes feed"), 2)
            async with env.client("alice") as client:
                assert await _status(client.changes_feed("travel", "travel", "hotels")) == 401

            self.mark_test_step(
                "Create a doc in `travel.travel.hotels`, and verify the `carol` and `jack` feeds stay open and "
                "deliver it, because both can still read `travel.hotels`"
            )
            await _put_es(admin, "travel.travel.hotels", "t2_feed_doc")
            for name in ("carol_sse", "jack_sse"):
                assert await feeds[name].wait_for_text("t2_feed_doc", 15), f"{name} did not deliver the doc"

            self.mark_test_step(
                "Verify `frank`'s replicator, which kept running after the first reload, ends with an "
                "authentication error"
            )
            await _assert_auth_closed(rep["frank"], ts)

            self.mark_test_step(
                "Verify `carol`'s replicator ends with 10403 (pull-only), and `jack`'s and `ivy`'s reconnect "
                "(their credentials and `travel.hotels` access still work) and sync a new doc"
            )
            if EXPECT_AUTH_CLOSE_CODE:
                for name in ("carol", "jack", "ivy"):
                    await _assert_auth_closed(rep[name], ts)
            else:
                await rep["carol"].wait_for_error(
                    timeout=timedelta(seconds=90), code=10403, message="Attempting to push to a pull-only replicator"
                )
                for name, index in (("jack", 10), ("ivy", 9)):
                    await _wait_running(rep[name])
                    await _assert_syncs(rep[name], db[index], admin, HOTELS, f"t2{name}")

            self.mark_test_step(
                "Verify the `bob` and `dave` replicators keep running and sync a new doc, and a new replicator as "
                "`dave` on `travel.hotels` and `travel.airlines` pulls `travel.airlines`"
            )
            for name, index in (("bob", 7), ("dave", 6)):
                await _assert_keeps_running(rep[name], seconds=2)
                await _assert_syncs(rep[name], db[index], admin, HOTELS, f"t2{name}")
            await _put_es(admin, "travel.travel.airlines", "t2_dave_airline")
            dave_both = await _start_replicator(db[6], admin, _basic("dave"), [HOTELS, AIRLINES])
            await _wait_idle(dave_both)
            await _wait_local(db[6], AIRLINES, ["t2_dave_airline"])

            self.mark_test_step(
                "Verify the audit log has a `ReplicationDisconnect` event for each closed sync's user, and "
                '`ChangesFeedEnded` with reason "user changed by config reload" for both of `alice`\'s feeds'
            )
            for user in ("alice", "erin", "carol", "jack", "ivy", "frank"):
                assert await env.audit_lines("ReplicationDisconnect", f'"{user}"'), (
                    f"No ReplicationDisconnect for {user}"
                )
            ended = await env.audit_lines("ChangesFeedEnded", "user changed by config reload")
            assert len(ended) >= 2, f"Expected 2 ChangesFeedEnded events for the closed feeds: {ended}"

            self.mark_test_step(
                "Verify a replicator with `erin`'s unused session is refused, one as `erin` with the new password "
                "syncs, and one with the old password stops with 10401"
            )
            spare = await _start_replicator(db[4], admin, ReplicatorSessionAuthenticator(spare_session), [HOTELS])
            await wait_for_refused_connection(spare, ts)
            erin_new = await _start_replicator(db[3], admin, _basic("erin", NEW_PASSWORD), [HOTELS])
            await _wait_idle(erin_new)
            await _assert_syncs(erin_new, db[3], admin, HOTELS, "t2erin")
            await wait_for_refused_connection(await _start_replicator(db[3], admin, _basic("erin"), [HOTELS]), ts)

            self.mark_test_step(
                "Verify a push and pull replicator as `carol` stops with 10403, and a pull replicator as `carol` syncs"
            )
            carol_pp = await _start_replicator(db[5], admin, _basic("carol"), [HOTELS])
            await carol_pp.wait_for_error(code=10403, message="Attempting to push to a pull-only replicator")
            carol_pull = await _start_replicator(db[5], admin, _basic("carol"), [HOTELS], ReplicatorType.PULL)
            await _wait_idle(carol_pull)
            await _assert_syncs(carol_pull, db[5], admin, HOTELS, "t2carol", push=False)

            self.mark_test_step(
                "Record each user's REST read and write access to `travel.hotels`, `travel.airlines`, "
                "`travel.landmarks` and `names`, restart Edge Server on the same files, record it again, "
                "and verify both records are identical"
            )
            who = {u: PASSWORD for u in ("alice", "bob", "carol", "dave", "frank", "ivy", "jack")} | {
                "erin": NEW_PASSWORD
            }
            keyspaces = ["travel.travel.hotels", "travel.travel.airlines", "travel.travel.landmarks", "names"]
            before = await _access_matrix(env, who, keyspaces)
            await env.es.kill_server()
            env.admin = await env.es.start_server()
            after = await _access_matrix(env, who, keyspaces)
            assert before == after, {k: (before[k], after.get(k)) for k in before if before[k] != after.get(k)}

    @pytest.mark.asyncio(loop_scope="session")
    async def test_disconnect_during_large_push(self, cblpytest: CBLPyTest, dataset_path: Path, tmp_path: Path) -> None:
        env = await self._env(cblpytest, tmp_path)
        ts = cblpytest.test_servers[0]

        self.mark_test_step(
            "Start Edge Server on the base config with `disconnect_on_user_change: true`, and reset local "
            "database `db1` with `travel.hotels`"
        )
        config = _changed(await _base_config(), disconnect_on_user_change=True)
        admin = await env.start(config, _users(env.es))
        (db1,) = await ts.create_and_reset_db(["db1"], collections=[HOTELS])

        self.mark_test_step("Create 10 docs in `travel.hotels` of `db1`, each with blob `xl2.jpg` or `xl1.jpg`")
        doc_ids = [f"t3_blob_{i}" for i in range(10)]
        async with db1.batch_updater() as updater:
            for i, doc_id in enumerate(doc_ids):
                updater.upsert_document(HOTELS, doc_id, [{"n": i}], new_blobs={"image": _blob_of(i)})

        self.mark_test_step(
            "Start a push replicator as `henry`, and wait until it is busy pushing (inconclusive if it goes idle first)"
        )
        push = await _start_replicator(db1, admin, _basic("henry"), [HOTELS], ReplicatorType.PUSH)
        await _wait_busy(push)

        self.mark_test_step(
            "Reload a users file that changes `henry`'s password, and verify the replicator stops with an "
            "authentication error"
        )
        await env.reload_ok(users=_users(env.es, henry=_user({"travel.*": RW}, password_hash=NEW_PASSWORD_HASH)))
        await _assert_auth_closed(push, ts)

        self.mark_test_step(
            "Verify the push was cut short (fewer than 10 docs on Edge Server), and every doc that arrived has "
            "its whole blob"
        )
        arrived = sorted(set(doc_ids) & await _es_ids(admin, "travel.travel.hotels"))
        assert len(arrived) < len(doc_ids), "All 10 docs arrived before the reload, so nothing was tested"
        for doc_id in arrived:
            await _assert_blob(admin, doc_id, _blob_of(doc_ids.index(doc_id)))

        self.mark_test_step(
            "Start a push replicator as `henry` with the new password, wait until it is idle, and verify all 10 "
            "docs and their blobs are on Edge Server"
        )
        again = await _start_replicator(db1, admin, _basic("henry", NEW_PASSWORD), [HOTELS], ReplicatorType.PUSH)
        await again.wait_for(ReplicatorActivityLevel.IDLE, timeout=timedelta(minutes=10))
        await _wait_es(admin, "travel.travel.hotels", doc_ids)
        for i, doc_id in enumerate(doc_ids):
            await _assert_blob(admin, doc_id, _blob_of(i))

    @pytest.mark.asyncio(loop_scope="session")
    @pytest.mark.parametrize("disconnect", [False, True], ids=["allow_to_complete", "disconnect"])
    async def test_auth_settings_changed(
        self, cblpytest: CBLPyTest, dataset_path: Path, tmp_path: Path, disconnect: bool
    ) -> None:
        env = await self._env(cblpytest, tmp_path)
        ts = cblpytest.test_servers[0]
        async with AsyncExitStack() as stack:
            self.mark_test_step(
                "Start Edge Server on the open config (anonymous access on, access control off for `names`) "
                "with the setting under test, and reset local databases `db1` to `db3`"
            )
            root = {"disconnect_on_user_change": True} if disconnect else {}
            config = _with_db(
                _changed(await _base_config(), enable_anonymous_users=True, **root),
                "names",
                enable_user_access_control=False,
            )
            admin = await env.start(config, _users(env.es))
            db1, db2, db3 = await ts.create_and_reset_db(["db1", "db2", "db3"], collections=[HOTELS])

            self.mark_test_step(
                "Start replicators on `names` with no credentials (`db1`), as `carol` (`db2`) and as `bob` (`db3`), "
                "start an `sse` changes feed on `names` with no credentials, and wait until all replicators are idle"
            )
            anonymous = await _start_replicator(db1, admin, None, [NAMES], db_name="names")
            carol = await _start_replicator(db2, admin, _basic("carol"), [NAMES], db_name="names")
            bob = await _start_replicator(db3, admin, _basic("bob"), [NAMES], db_name="names")
            anonymous_client = await stack.enter_async_context(env.es.get_anonymous_client())
            feed = await stack.enter_async_context(await anonymous_client.open_changes_stream("names"))
            await _wait_idle(anonymous, carol, bob)

            self.mark_test_step(
                "Reload the same config with `enable_anonymous_users: false`, and verify the reload returns 200 "
                'with `anonymous_access` "disabled" and the log has "anonymous access disabled"'
            )
            no_anonymous = _changed(config, enable_anonymous_users=False)
            result = await env.reload_ok(no_anonymous)
            assert result.users.get("anonymous_access") == "disabled", result.body
            await _wait_for_log(env, ("anonymous access disabled",), 1)

            self.mark_test_step(
                "Verify a REST GET on `names` without credentials returns 401, and a new replicator without "
                "credentials is refused"
            )
            async with env.es.get_anonymous_client() as client:
                assert await _status(client.get_all_documents("names")) == 401
            await wait_for_refused_connection(await _start_replicator(db1, admin, None, [NAMES], db_name="names"), ts)

            self.mark_test_step(
                "Verify the anonymous replicator and feed keep running and deliver a new doc "
                "(`allow_to_complete`), or the replicator ends with an authentication error and the feed ends "
                "(`disconnect`)"
            )
            if disconnect:
                await _assert_auth_closed(anonymous, ts)
                assert await feed.wait_until_ended(15), "The anonymous feed is still open"
                await _wait_for_log(
                    env, ("Config reload: closing sync", "(anonymous)", "anonymous access was disabled"), 1
                )
            else:
                await _assert_keeps_running(anonymous)
                await _assert_syncs(anonymous, db1, admin, NAMES, "t4anon", db_name="names")
                await _put_es(admin, "names", "t4_feed_doc")
                assert await feed.wait_for_text("t4_feed_doc", 15), "The anonymous feed did not deliver the doc"

            self.mark_test_step("Reload a config that also turns on `enable_user_access_control` for `names`")
            await env.reload_ok(_with_db(no_anonymous, "names", enable_user_access_control=True))

            self.mark_test_step(
                "Verify a REST GET on `names` as `carol` (no `names` rule) returns 403, and as `bob` 200"
            )
            async with env.client("carol") as client:
                assert await _status(client.get_all_documents("names")) == 403
            async with env.client("bob") as client:
                assert await _status(client.get_all_documents("names")) == 200

            self.mark_test_step(
                "Verify `carol`'s replicator (and the anonymous one) keeps running and syncs (`allow_to_complete`), "
                "or Edge Server closes it because she no longer has sync access to `names` and it is refused "
                "when it reconnects (`disconnect`)"
            )
            if disconnect:
                await _wait_for_log(env, (*_closing("carol"), "user no longer has sync access to database names"), 1)
                if EXPECT_AUTH_CLOSE_CODE:
                    await _assert_auth_closed(carol, ts)
                else:
                    await carol.wait_for_error(timeout=timedelta(seconds=90), code=10403)
            else:
                await _assert_keeps_running(carol)
                await _assert_syncs(carol, db2, admin, NAMES, "t4carol", db_name="names")
                await _assert_keeps_running(anonymous, seconds=2)

            self.mark_test_step("Verify `bob`'s replicator keeps running and syncs a new doc in both directions")
            await _assert_keeps_running(bob, seconds=2)
            await _assert_syncs(bob, db3, admin, NAMES, "t4bob", db_name="names")

    @pytest.mark.asyncio(loop_scope="session")
    async def test_collection_changes_close_connections(
        self, cblpytest: CBLPyTest, dataset_path: Path, tmp_path: Path
    ) -> None:
        env = await self._env(cblpytest, tmp_path)
        ts = cblpytest.test_servers[0]
        removed_reason = "collection travel.travel.airlines was removed or its sync settings reduced"
        async with AsyncExitStack() as stack:
            self.mark_test_step(
                "Start Edge Server on the base config (default setting), and reset local databases `db1` to `db4` "
                "with `travel.hotels`, `travel.airlines` and `travel.landmarks`"
            )
            base = await _base_config()
            admin = await env.start(base, _users(env.es))
            db1, db2, db3, db4 = await ts.create_and_reset_db(
                ["db1", "db2", "db3", "db4"], collections=[HOTELS, AIRLINES, LANDMARKS]
            )

            self.mark_test_step(
                "Start replicators as `bob` on `travel.hotels` (`db1`), `travel.airlines` (`db2`), both (`db3`) and "
                "`names` (`db4`), start `sse` feeds as `bob` on `travel.travel.hotels` and `travel.travel.airlines`, "
                "and wait until all replicators are idle"
            )
            hotels = await _start_replicator(db1, admin, _basic("bob"), [HOTELS])
            airlines = await _start_replicator(db2, admin, _basic("bob"), [AIRLINES])
            both = await _start_replicator(db3, admin, _basic("bob"), [HOTELS, AIRLINES])
            names = await _start_replicator(db4, admin, _basic("bob"), [NAMES], db_name="names")
            bob_client = await stack.enter_async_context(env.client("bob"))
            hotels_feed = await stack.enter_async_context(
                await bob_client.open_changes_stream("travel", "travel", "hotels")
            )
            airlines_feed = await stack.enter_async_context(
                await bob_client.open_changes_stream("travel", "travel", "airlines")
            )
            await _wait_idle(hotels, airlines, both, names)

            self.mark_test_step(
                "Reload a config without `travel.airlines` that still has the named query `airline_ids`, and verify "
                'it returns 422 with a reason containing "has no collection", and every replicator and feed stays open'
            )
            result = await env.reload(_without_collection(base, AIRLINES))
            assert result.status == 422 and "has no collection" in result.reason, (result.status, result.body)
            for replicator in (hotels, airlines, both, names):
                await _assert_keeps_running(replicator, seconds=2)
            assert not hotels_feed.ended and not airlines_feed.ended, "A rejected reload closed a feed"

            self.mark_test_step(
                "Reload a config without `travel.airlines` and without `airline_ids`, and verify it returns 200 and "
                '`configuration` lists `["removed", "/travel.travel.airlines"]` and the removed query'
            )
            no_airlines = _without_collection(base, AIRLINES, "airline_ids")
            result = await env.reload_ok(no_airlines)
            assert ["removed", "/travel.travel.airlines"] in result.configuration, result.body
            assert any(c[0] == "removed" and "airline_ids" in " ".join(c) for c in result.configuration), result.body

            self.mark_test_step(
                "Verify Edge Server closes the `db1`, `db2` and `db3` syncs, including `db1`, which never replicated "
                "`travel.airlines`; `db2` and `db3` stop with an error that is not an authentication error when they "
                "reconnect, `db1` reconnects and syncs, and the `names` replicator keeps running"
            )
            await _wait_for_log(env, (*_closing("bob"), removed_reason), 3)
            await _assert_stopped_with_error(airlines, not_codes=(10401,))
            await _assert_stopped_with_error(both, not_codes=(10401,))
            await _wait_running(hotels)
            await _assert_syncs(hotels, db1, admin, HOTELS, "t5h")
            await _assert_keeps_running(names, seconds=2)
            await _assert_syncs(names, db4, admin, NAMES, "t5n", db_name="names")

            self.mark_test_step(
                'Verify the `travel.travel.airlines` feed ends with audit reason "collection/database removed", and '
                "the `travel.travel.hotels` feed stays open and delivers a new doc"
            )
            assert await airlines_feed.wait_until_ended(15), "The airlines feed is still open"
            assert await env.audit_lines("ChangesFeedEnded", "collection/database removed"), "No ChangesFeedEnded event"
            await _put_es(admin, "travel.travel.hotels", "t5_feed_doc")
            assert await hotels_feed.wait_for_text("t5_feed_doc", 15), "The hotels feed did not deliver the doc"

            self.mark_test_step(
                "Start a new replicator as `bob` on `travel.airlines`, and verify it stops with an error, while the "
                "`db1` replicator stays idle"
            )
            await _assert_stopped_with_error(await _start_replicator(db2, admin, _basic("bob"), [AIRLINES]))
            await _assert_keeps_running(hotels, seconds=2)

            self.mark_test_step(
                "Reload the base config (`travel.airlines` and `airline_ids` back) with a users file that gives "
                "`carol` read on `travel.travel.landmarks`, and verify it returns 200 and closes no sync"
            )
            closed = len(await env.log_lines("Config reload: closing sync"))
            carol_landmarks = _user(
                {"travel.travel.hotels": RW, "travel.travel.airlines": R, "travel.travel.landmarks": R}
            )
            await env.reload_ok(base, _users(env.es, carol=carol_landmarks))
            await _assert_keeps_running(hotels, seconds=3)
            assert len(await env.log_lines("Config reload: closing sync")) == closed, "Adding collections closed a sync"

            self.mark_test_step(
                "Verify a pull replicator as `carol` on `travel.landmarks` pulls a new landmark, and a replicator as "
                "`airline_rw` syncs `travel.airlines` again under its unchanged rule"
            )
            await _put_es(admin, "travel.travel.landmarks", "t5_landmark")
            carol = await _start_replicator(db3, admin, _basic("carol"), [LANDMARKS], ReplicatorType.PULL)
            await _wait_idle(carol)
            await _wait_local(db3, LANDMARKS, ["t5_landmark"])
            airline_rw = await _start_replicator(db2, admin, _basic("airline_rw"), [AIRLINES])
            await _wait_idle(airline_rw)
            await _assert_syncs(airline_rw, db2, admin, AIRLINES, "t5a")

            self.mark_test_step(
                "Reload a config with `enable_client_writes: false` for `travel`, and verify it returns 200, every open "
                "replicator keeps running and pushes a new doc, and a REST PUT to `travel.travel.hotels` as `bob` "
                "returns 403"
            )
            closed = len(await env.log_lines("Config reload: closing sync"))
            no_writes = _with_db(base, "travel", enable_client_writes=False)
            await env.reload_ok(no_writes)
            for replicator, db, collection in ((hotels, db1, HOTELS), (airline_rw, db2, AIRLINES)):
                await _assert_keeps_running(replicator, seconds=2)
                await _assert_syncs(replicator, db, admin, collection, "t5w", pull=False)
            assert len(await env.log_lines("Config reload: closing sync")) == closed, "REST-only setting closed a sync"
            assert await _status(_put_es(bob_client, "travel.travel.hotels", "t5_rest_write")) == 403

            self.mark_test_step(
                'Reload a config with `enable_client_sync: "pull"` for `travel`, verify Edge Server closes every '
                "open sync on `travel` and the `names` replicator keeps running, then start a new pull replicator and "
                "a new push replicator on `travel.hotels` and record which one syncs"
            )
            closed = len(await env.log_lines("Config reload: closing sync"))
            pull_only = _with_db(no_writes, "travel", enable_client_sync="pull")
            await env.reload_ok(pull_only)
            await _wait_for_log(env, ("Config reload: closing sync",), closed + 3)  # db1, airline_rw, carol
            await _assert_keeps_running(names, seconds=2)
            new_pull = await _start_replicator(db1, admin, _basic("bob"), [HOTELS], ReplicatorType.PULL)
            new_push = await _start_replicator(db3, admin, _basic("bob"), [HOTELS], ReplicatorType.PUSH)
            pull_works, push_works = await _reaches_idle(new_pull), await _reaches_idle(new_push)

            self.mark_test_step(
                "Reload a config with `enable_client_sync: false` for `travel`, and verify the replicator that synced "
                "in the previous step stops, a new replicator on `travel` is refused with 10403, a REST GET on "
                "`travel` as `bob` returns 200, and the `travel.travel.hotels` feed has stayed open"
            )
            await env.reload_ok(_with_db(no_writes, "travel", enable_client_sync=False))
            for replicator, works in ((new_pull, pull_works), (new_push, push_works)):
                if works:
                    await _assert_stopped_with_error(replicator)
            refused = await _start_replicator(db1, admin, _basic("bob"), [HOTELS])
            await refused.wait_for_error(code=10403)
            assert await _status(bob_client.get_db_info("travel")) == 200
            assert not hotels_feed.ended, "Turning sync off closed a changes feed"

            self.mark_test_step(
                "Verify the Edge Server log gives the reason for each closed sync, and that `enable_client_sync: "
                '"pull"` lets clients pull, not push, as the documentation says'
            )
            await _wait_for_log(env, ("Config reload: closing sync", "sync settings reduced"), 4)
            await _wait_for_log(env, ("Config reload: closing sync", "sync is no longer allowed on database travel"), 1)
            assert (pull_works, push_works) == (True, False), (
                f'With enable_client_sync "pull", a pull replicator {"synced" if pull_works else "was refused"} and '
                f"a push replicator {'synced' if push_works else 'was refused'}: the documentation says clients "
                "may pull but not push"
            )

    @pytest.mark.asyncio(loop_scope="session")
    async def test_sync_enabled_by_reload(self, cblpytest: CBLPyTest, dataset_path: Path, tmp_path: Path) -> None:
        env = await self._env(cblpytest, tmp_path)
        ts = cblpytest.test_servers[0]

        self.mark_test_step(
            "Start Edge Server on the no-sync config (`enable_client_sync: false` for both databases), and reset "
            "local database `db1` with `travel.hotels`"
        )
        base = await _base_config()
        no_sync = _with_db(_with_db(base, "travel", enable_client_sync=False), "names", enable_client_sync=False)
        admin = await env.start(no_sync, _users(env.es))
        (db1,) = await ts.create_and_reset_db(["db1"], collections=[HOTELS])

        self.mark_test_step("Start a replicator as `bob` on `travel.hotels`, and verify it is refused")
        await _assert_stopped_with_error(await _start_replicator(db1, admin, _basic("bob"), [HOTELS]))

        self.mark_test_step("Reload a config with `enable_client_sync: true` for `travel`, and verify it returns 200")
        await env.reload_ok(_with_db(no_sync, "travel", enable_client_sync=True))

        self.mark_test_step(
            "Start a replicator as `bob` on `travel.hotels`, and verify it becomes idle and syncs a new doc "
            "in both directions"
        )
        replicator = await _start_replicator(db1, admin, _basic("bob"), [HOTELS])
        await _wait_idle(replicator)
        await _assert_syncs(replicator, db1, admin, HOTELS, "t6")

    @pytest.mark.asyncio(loop_scope="session")
    @pytest.mark.parametrize("case", list(INVALID_CASES))
    async def test_invalid_reload_changes_nothing(
        self, cblpytest: CBLPyTest, dataset_path: Path, tmp_path: Path, case: str
    ) -> None:
        env = await self._env(cblpytest, tmp_path)
        ts = cblpytest.test_servers[0]

        self.mark_test_step(
            "Start Edge Server on the base config with `disconnect_on_user_change: true`, reset local database "
            "`db1` with `travel.hotels`, start a replicator as `alice`, and wait until it is idle"
        )
        config = _changed(await _base_config(), disconnect_on_user_change=True)
        admin = await env.start(config, _users(env.es))
        (db1,) = await ts.create_and_reset_db(["db1"], collections=[HOTELS])
        alice = await _start_replicator(db1, admin, _basic("alice"), [HOTELS])
        await _wait_idle(alice)

        self.mark_test_step(
            f"Write the invalid input for `{case}`, with a valid change to the other file (a config without "
            "`travel.landmarks`, or a users file without `alice`)"
        )
        bad_config, bad_users = _invalid_input(case, env.es, config)
        await env.write(users=bad_users)
        if isinstance(bad_config, str):
            await env.es.write_file(LIVE_CONFIG_PATH, bad_config)
        else:
            await env.write(config=bad_config)

        self.mark_test_step(
            f"Reload, and verify it returns 422 with a reason that starts with `{INVALID_CASES[case]}`, and the audit "
            "log has a `ReloadConfigFailed` event"
        )
        result = await admin.reload_config()
        assert result.status == 422, f"Expected 422, got {result.status} {result.body}"
        assert result.reason.startswith(INVALID_CASES[case]), f"Unexpected reason: {result.reason}"
        if case == "query_unknown_collection":
            assert "has no collection" in result.reason, result.reason
        if case == "restart_needed":
            assert "full_sync" in result.reason, result.reason
        assert await env.audit_lines("ReloadConfigFailed"), "No ReloadConfigFailed audit event"

        self.mark_test_step(
            "Verify `alice`'s replicator keeps running and syncs a new doc, a REST GET as `alice` returns 200, "
            "`travel.travel.landmarks` still exists, and (for `restart_needed`) `gina` was not added"
        )
        await _assert_keeps_running(alice, seconds=3)
        await _assert_syncs(alice, db1, admin, HOTELS, "t7")
        async with env.client("alice") as client:
            assert await _status(client.get_all_documents("travel", "travel", "hotels")) == 200
        assert await _status(admin.get_db_info("travel", "travel", "landmarks")) == 200
        if case == "restart_needed":
            async with env.client("gina") as client:
                assert await _status(client.get_all_documents("travel", "travel", "hotels")) == 401

        self.mark_test_step(
            "For `rolled_back_collection`, reload a config that lists `travel.newcoll` without `create`, and verify "
            'it returns 422 "No such collection": the rejected reload did not leave the collection behind'
        )
        if case == "rolled_back_collection":
            collections = [*config["databases"]["travel"]["collections"], "travel.newcoll"]
            with_newcoll = _with_db(config, "travel", collections=collections)
            result = await env.reload(with_newcoll, _users(env.es))
            assert result.status == 422 and "No such collection" in result.reason, (result.status, result.body)

        self.mark_test_step("Restore the original users file and config, reload, and verify it returns 304")
        result = await env.reload(config, _users(env.es))
        assert result.status == 304, f"Expected 304, got {result.status} {result.body}"


@pytest.mark.min_edge_servers(1)
class TestConfigReloadServer(CBLTestClass):
    @pytest.mark.asyncio(loop_scope="session")
    async def test_reload_over_mtls(self, cblpytest: CBLPyTest, dataset_path: Path, tmp_path: Path) -> None:
        es = cblpytest.edge_servers[0]
        await self.skip_if_es_not(es.get_admin_client(), ">= 1.2")
        env = _ReloadEnv(es, tmp_path)
        ca, server, framework_client = _create_certificates(str(es))
        cert_admin = {"qe-framework": {"roles": ["admin"]}}
        async with _framework_identity(ca, framework_client):
            self.mark_test_step(
                "Start Edge Server on the mTLS config, where the framework's client certificate is the "
                "certificate-only admin `qe-framework`"
            )
            config = await _mtls_config(es, ca, server)
            admin = await env.start(config, _users(es, **cert_admin))

            self.mark_test_step(
                "Write a users file that adds `gina`, reload with only the client certificate, and verify it returns "
                "401, `gina` is not added, and the audit log has `PublicUserAuthFailed` for `qe-framework` over TLS"
            )
            with_gina = _users(es, **cert_admin, gina=_user(None))
            await env.write(users=with_gina)
            async with es.get_anonymous_client() as cert_only:
                result = await cert_only.reload_config()
            assert result.status == 401, f"A certificate-only admin reload returned {result.status} {result.body}"
            async with env.client("gina") as client:
                assert await _status(client.get_all_documents("travel", "travel", "hotels")) == 401
            assert await env.audit_lines("PublicUserAuthFailed", "qe-framework", "TLS"), "No PublicUserAuthFailed event"

            self.mark_test_step(
                "Reload with the client certificate and the admin's password, and verify it returns 200 listing "
                "`gina` as added, and a REST GET as `gina` over TLS returns 200"
            )
            result = await admin.reload_config()
            assert result.status == 200 and result.users.get("added") == ["gina"], (result.status, result.body)
            async with env.client("gina") as client:
                assert await _status(client.get_all_documents("travel", "travel", "hotels")) == 200

            self.mark_test_step(
                "Write a users file in which `qe-framework` is the only admin, reload with the certificate and the "
                'admin\'s password, and verify it returns 422 "the users list must include an admin with a password"'
            )
            only_cert_admin = _users(es, **cert_admin, gina=_user(None), admin2=None)
            only_cert_admin.pop(es.admin_user)
            result = await env.reload(users=only_cert_admin)
            assert result.status == 422, f"Expected 422, got {result.status} {result.body}"
            assert result.reason == "Invalid config: the users list must include an admin with a password", (
                result.reason
            )

            self.mark_test_step(
                "Restore the users file with `gina`, reload, and verify it returns 304 and `gina` still has access"
            )
            result = await env.reload(users=with_gina)
            assert result.status == 304, f"Expected 304, got {result.status} {result.body}"
            async with env.client("gina") as client:
                assert await _status(client.get_all_documents("travel", "travel", "hotels")) == 200


SGW_DB = "travel"
SGW_USER = "sgw_user"
SGW_CHANNEL = "reload"
SGW_COLLECTIONS = ("hotels", "airlines", "landmarks")


async def _set_up_sync_gateway(cblpytest: CBLPyTest) -> RSAPrivateKey:
    """
    Create Sync Gateway database `travel` (collections hotels, airlines, landmarks) with a JWT provider, a
    basic-auth user and the JWT user, all with channel `reload`.

    :return: The key that signs JWTs for the JWT user (subject `user1`)
    """
    server = cblpytest.couchbase_servers[0]
    sync_gateway = cblpytest.sync_gateways[0]
    private_key, public_key = generate_rsa_keypair()
    await server.create_bucket(SGW_DB)
    server.create_collections(SGW_DB, "travel", list(SGW_COLLECTIONS))
    sync = {"sync": "function(doc){channel(doc.channels);}"}
    payload = DatabaseConfig(
        bucket=SGW_DB,
        scopes={"travel": ScopeConfig(collections=dict.fromkeys(SGW_COLLECTIONS, sync))},
        num_index_replicas=0,
        local_jwt={"test-provider": local_jwt_provider([public_key_to_jwk(public_key)])},
    )
    await cblpytest.sync_gateway_cluster.create_database(SGW_DB, payload)
    access = sync_gateway.create_collection_access_dict({f"travel.{c}": [SGW_CHANNEL] for c in SGW_COLLECTIONS})
    await sync_gateway.add_user(SGW_DB, SGW_USER, PASSWORD, access)
    await sync_gateway.add_user(SGW_DB, "test-provider_user1", PASSWORD, access)
    return private_key


async def _assert_replicates(cblpytest: CBLPyTest, es: EdgeServer, collection: str, prefix: str) -> None:
    """Assert that a new doc moves from Sync Gateway to Edge Server and one from Edge Server to Sync Gateway."""
    sync_gateway = cblpytest.sync_gateways[0]
    from_sgw, from_es = f"{prefix}_sgw_{uuid4().hex[:6]}", f"{prefix}_es_{uuid4().hex[:6]}"
    await sync_gateway.update_documents(
        SGW_DB, [DocumentUpdateEntry(from_sgw, None, {"channels": [SGW_CHANNEL]})], "travel", collection
    )
    await _wait_es(es, f"travel.travel.{collection}", [from_sgw])
    await _put_es(es, f"travel.travel.{collection}", from_es, {"channels": [SGW_CHANNEL]})
    await sync_gateway.wait_for_documents(SGW_DB, [from_es], scope="travel", collection=collection)


async def _replications(es: EdgeServer) -> dict[int, ReplicationActivity]:
    """Every replication Edge Server lists, by task ID, with its status."""
    return {r.task_id: r.status for r in await es.all_replication_status()}


async def _wait_replications_idle(es: EdgeServer, count: int, timeout: float = 90) -> set[int]:
    """Wait until Edge Server lists `count` replications, all idle, and return their task IDs."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        replications = await _replications(es)
        if len(replications) == count and all(s == ReplicationActivity.IDLE for s in replications.values()):
            return set(replications)
        assert loop.time() < deadline, f"Expected {count} idle replications, got {replications}"
        await asyncio.sleep(1)


@pytest.mark.min_edge_servers(1)
@pytest.mark.min_sync_gateways(1)
@pytest.mark.min_couchbase_servers(1)
class TestConfigReloadReplications(CBLTestClass):
    @pytest.mark.asyncio(loop_scope="session")
    @pytest.mark.parametrize("disconnect", [False, True], ids=["allow_to_complete", "disconnect"])
    async def test_server_replications_survive_reload(
        self, cblpytest: CBLPyTest, dataset_path: Path, tmp_path: Path, disconnect: bool
    ) -> None:
        es = cblpytest.edge_servers[0]
        await self.skip_if_es_not(es.get_admin_client(), ">= 1.2")
        env = _ReloadEnv(es, tmp_path)
        sync_gateway = cblpytest.sync_gateways[0]

        self.mark_test_step(
            "Set up Sync Gateway database `travel` (hotels, airlines, landmarks) with a basic-auth user and a JWT "
            "provider, and seed a doc in each collection"
        )
        jwt_key = await _set_up_sync_gateway(cblpytest)
        token = generate_jwt(jwt_key, subject="user1", expires_in=3600)
        for collection in SGW_COLLECTIONS:
            await sync_gateway.update_documents(
                SGW_DB,
                [DocumentUpdateEntry(f"t9_seed_{collection}", None, {"channels": [SGW_CHANNEL]})],
                "travel",
                collection,
            )

        self.mark_test_step(
            "Start Edge Server on the SGW config (a basic-auth replication into `travel.hotels` and a JWT "
            "replication into `travel.landmarks`) with the setting under test, and wait until both are idle"
        )
        sgw_cert = f"{REMOTE_CERT_DIR}/sg_cert.pem"
        await es.write_file(sgw_cert, sync_gateway.tls_cert() or "")
        source = sync_gateway.replication_url(SGW_DB)
        replication = {
            "source": source,
            "target": "travel",
            "bidirectional": True,
            "continuous": True,
            "pinned_cert": sgw_cert,
        }
        root: dict[str, Any] = {"disconnect_on_user_change": True} if disconnect else {}
        config = _changed(
            await _base_config(),
            replications=[
                {**replication, "collections": [HOTELS], "auth": {"user": SGW_USER, "password": PASSWORD}},
                {
                    **replication,
                    "collections": [LANDMARKS],
                    "auth": {"openid_token": token, "reconnect_on_token_change": False},
                },
            ],
            **root,
        )
        admin = await env.start(config, _users(es))
        await _wait_replications_idle(admin, 2)

        self.mark_test_step(
            "As `admin2`, start a continuous bidirectional `_replicate` from Sync Gateway into `travel.airlines`"
        )
        async with env.client("admin2") as admin2:
            rest_task = await admin2.start_replication(
                source,
                "travel",
                SGW_USER,
                PASSWORD,
                bidirectional=True,
                continuous=True,
                collections=[AIRLINES],
                pinned_cert=sync_gateway.tls_cert(),
            )
        await admin.wait_for_idle(replication_id=rest_task, timeout=90)

        self.mark_test_step("Record the task IDs of all three replications from `GET /_replicate`")
        task_ids = await _wait_replications_idle(admin, 3)
        assert rest_task in task_ids, f"{rest_task} not in {task_ids}"

        self.mark_test_step(
            "Reload a users file that deletes `admin2` and `alice` (config unchanged), and verify it returns 200"
        )
        await env.reload_ok(users=_users(es, admin2=None, alice=None))

        self.mark_test_step(
            "Verify all three replications keep their task IDs, are idle, and replicate a new doc from Sync Gateway "
            "to Edge Server and one from Edge Server to Sync Gateway"
        )
        assert await _wait_replications_idle(admin, 3) == task_ids
        for collection in SGW_COLLECTIONS:
            await _assert_replicates(cblpytest, admin, collection, "t9u")

        self.mark_test_step("Reload a config that adds a named query to `travel` and leaves `replications` unchanged")
        with_query = copy.deepcopy(config)
        with_query["databases"]["travel"]["queries"]["landmark_ids"] = {
            "statement": "SELECT meta().id FROM travel.landmarks",
            "allow": {"collections": [LANDMARKS]},
        }
        await env.reload_ok(with_query)

        self.mark_test_step(
            "Verify all three replications keep their task IDs and replicate a new doc in both directions"
        )
        assert await _wait_replications_idle(admin, 3) == task_ids
        for collection in SGW_COLLECTIONS:
            await _assert_replicates(cblpytest, admin, collection, "t9q")

        self.mark_test_step(
            "Reload a config that changes only the JWT replication's `openid_token`, and verify it returns 422 "
            '"Restart needed" naming the `replications` setting, and the task IDs are unchanged'
        )
        new_token = copy.deepcopy(with_query)
        new_token["replications"][1]["auth"]["openid_token"] = generate_jwt(jwt_key, subject="user1", expires_in=7200)
        result = await env.reload(new_token)
        assert result.status == 422 and result.reason.startswith("Restart needed"), (result.status, result.body)
        assert "replications" in result.reason, result.reason
        assert await _wait_replications_idle(admin, 3) == task_ids

        self.mark_test_step(
            "Reload a config without `travel.hotels` (and `hotel_ids`), and verify it returns 422 naming the "
            "configured replication, and the task IDs are unchanged"
        )
        result = await env.reload(_without_collection(with_query, HOTELS, "hotel_ids"))
        assert result.status == 422, (result.status, result.body)
        assert "has no collection" in result.reason and "configured replication" in result.reason, result.reason
        assert await _wait_replications_idle(admin, 3) == task_ids

        self.mark_test_step(
            "Reload a config without `travel.airlines` and `airline_ids`, and verify it returns 200, the `_replicate` "
            'stops (log "keyspace travel.travel.airlines no longer shared"), and both configured replications keep '
            "their task IDs and replicate a new doc"
        )
        await env.reload_ok(_without_collection(with_query, AIRLINES, "airline_ids"))
        await _wait_for_log(
            env, (f"Stopping replication #{rest_task}", "keyspace travel.travel.airlines no longer shared"), 1
        )
        configured = task_ids - {rest_task}
        assert await _wait_replications_idle(admin, 2) == configured
        for collection in ("hotels", "landmarks"):
            await _assert_replicates(cblpytest, admin, collection, "t9a")


@pytest.mark.min_edge_servers(2)
class TestConfigReloadEdgeToEdge(CBLTestClass):
    @pytest.mark.asyncio(loop_scope="session")
    async def test_cert_user_removed_closes_edge_to_edge_sync(
        self, cblpytest: CBLPyTest, dataset_path: Path, tmp_path: Path
    ) -> None:
        es1, es2 = cblpytest.edge_servers[0], cblpytest.edge_servers[1]
        await self.skip_if_es_not(es1.get_admin_client(), ">= 1.2")
        env1, env2 = _ReloadEnv(es1, tmp_path), _ReloadEnv(es2, tmp_path)
        cert_users = {"qe-framework": {"roles": ["admin"]}, "es-source": _user({"travel.*": RW}, password_hash=None)}

        self.mark_test_step(
            "Generate a CA, a server certificate for Edge Server 1, and a client certificate with CN `es-source` "
            "for Edge Server 2"
        )
        ca, server, framework_client = _create_certificates(str(es1))
        es_source = create_leaf_certificate("es-source", issuer_data=ca)
        rejected = "Client cert CN 'es-source' is not a registered user"

        async with _framework_identity(ca, framework_client):
            self.mark_test_step(
                "Start Edge Server 1 on the mTLS config with `disconnect_on_user_change: true`, and Edge Server 2 "
                "on the base config"
            )
            config1 = _changed(await _mtls_config(es1, ca, server), disconnect_on_user_change=True)
            admin1 = await env1.start(config1, _users(es1, **cert_users))
            admin2 = await env2.start(await _base_config(), _users(es2))

            async def start_pull() -> int:
                """Start a continuous replication on Edge Server 2 that pulls travel.hotels as `es-source`."""
                return await admin2.start_replication(
                    f"wss://{es1}:{ES_PORT}/travel",
                    "travel",
                    "",
                    "",
                    bidirectional=False,
                    continuous=True,
                    collections=[HOTELS],
                    trusted_root_certs=ca.pem_bytes().decode(),
                    tls_client_cert=es_source.pem_bytes().decode(),
                    tls_client_cert_key=es_source.key_pem_bytes().decode(),
                )

            self.mark_test_step(
                "On Edge Server 2, start a continuous replication pulling `travel.hotels` from Edge Server 1 with the "
                "`es-source` certificate, wait until it is idle, and verify a new doc comes through"
            )
            task = await start_pull()
            await admin2.wait_for_idle(replication_id=task, timeout=90)
            await _put_es(admin1, "travel.travel.hotels", "t10_before")
            await _wait_es(admin2, "travel.travel.hotels", ["t10_before"])

            self.mark_test_step("On Edge Server 1, reload a users file that deletes `es-source` and `alice`")
            await env1.reload_ok(users=_users(es1, alice=None, **{**cert_users, "es-source": None}))

            self.mark_test_step(
                "Verify Edge Server 1 logs the `es-source` sync closed because the user was deleted, with a "
                "`ReplicationDisconnect` audit event for `es-source`"
            )
            await _wait_for_log(env1, (*_closing("es-source"), "user was deleted or its password changed"), 1)
            assert await env1.audit_lines("ReplicationDisconnect", '"es-source"'), "No ReplicationDisconnect event"

            self.mark_test_step(
                "Verify Edge Server 2's replication stops with 403 after exactly one reconnect attempt "
                "(no reconnect once Edge Server sends an authentication close code)"
            )
            error = await admin2.wait_for_replication_error(
                replication_id=task, domain=LiteCoreErrorDomain.WEBSOCKET, code=403, timeout=90
            )
            assert error.code == 403
            attempts = len(await env1.log_lines(rejected))
            assert attempts == (0 if EXPECT_AUTH_CLOSE_CODE else 1), f"Edge Server 2 reconnected {attempts} times"

            self.mark_test_step(
                "Restart the replication on Edge Server 2, and verify it is refused with 403 "
                '"Client certificate not authorized"'
            )
            refused = await start_pull()
            await admin2.wait_for_replication_error(
                replication_id=refused, domain=LiteCoreErrorDomain.WEBSOCKET, code=403, timeout=60
            )

            self.mark_test_step("Verify a REST GET as `alice` returns 401 on Edge Server 1 and 200 on Edge Server 2")
            async with env1.client("alice") as client:
                assert await _status(client.get_all_documents("travel", "travel", "hotels")) == 401
            async with env2.client("alice") as client:
                assert await _status(client.get_all_documents("travel", "travel", "hotels")) == 200

            self.mark_test_step(
                "Reload Edge Server 1 with `es-source` added back, and verify a new replication on Edge Server 2 "
                "becomes idle and pulls a new doc"
            )
            await env1.reload_ok(users=_users(es1, alice=None, **cert_users))
            task = await start_pull()
            await admin2.wait_for_idle(replication_id=task, timeout=90)
            await _put_es(admin1, "travel.travel.hotels", "t10_after")
            await _wait_es(admin2, "travel.travel.hotels", ["t10_after"])
