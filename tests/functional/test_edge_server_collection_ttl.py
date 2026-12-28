import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import tenacity
from cbltest import CBLPyTest
from cbltest.api.cbltestclass import CBLTestClass
from cbltest.api.edgeserver import EdgeServer
from cbltest.api.error import CblEdgeServerBadResponseError
from cbltest.asyncfile import read_json_file, write_json_file
from cbltest.utils import async_retry_assert

SCRIPT_DIR = str(Path(__file__).parent)
CONFIG_FILE = f"{SCRIPT_DIR}/edge_server_config/test_edge_server_collection_ttl.json"
ES_DB_NAME = "db"

# The TTLs in test_edge_server_collection_ttl.json
DEFAULT_TTL = timedelta(seconds=10)
CARTS_TTL = timedelta(seconds=10)
ORDERS_TTL = timedelta(seconds=20)

# _exp may be rounded to whole seconds
EXPIRY_SLACK = timedelta(seconds=1)
# How long after its expiry a document may take to be purged
PURGE_SLACK = timedelta(seconds=5)
# How long before its expiry a document must still be present
EARLY_PURGE_MARGIN = timedelta(seconds=2)
# How long the update tests wait between creating a document and updating it
UPDATE_DELAY = timedelta(seconds=10)


def parse_expiry(value: Any) -> datetime:
    """
    Parse an expiry as Edge Server returns it, in `_exp` or a write response's `expires`:
    either an ISO-8601 time or a Unix timestamp in seconds.
    """
    if isinstance(value, int | float):
        return datetime.fromtimestamp(value, UTC)
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value)
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    raise AssertionError(f"Unexpected expiry value {value!r} ({type(value).__name__})")


async def wait_for_document_purged(
    edge_server: EdgeServer,
    doc_id: str,
    expiry: datetime,
    *,
    scope: str = "",
    collection: str = "",
) -> None:
    """
    Check doc_id is purged at its expiry, in two steps:

    1. Wait until EARLY_PURGE_MARGIN before `expiry` and GET doc_id, which must still be there,
       so a document purged too early fails.  Skipped once that time has passed, as for a
       document that was already overdue.
    2. Poll GET until Edge Server returns 404, as it does once the document has been purged.
       Raises TimeoutError if the document is still there PURGE_SLACK after `expiry`.

    Any error but a 404 is raised at once.
    """
    keyspace = edge_server.keyspace_builder(ES_DB_NAME, scope, collection)
    check_at = expiry - EARLY_PURGE_MARGIN
    if datetime.now(UTC) < check_at:
        await asyncio.sleep((check_at - datetime.now(UTC)).total_seconds())
        try:
            await edge_server.get_document(ES_DB_NAME, doc_id, scope=scope, collection=collection)
        except CblEdgeServerBadResponseError as e:
            if e.code == 404:
                raise AssertionError(
                    f"{doc_id} was purged from {keyspace} before {check_at}, {EARLY_PURGE_MARGIN} before its expiry {expiry}"
                ) from e
            raise

    async def _poll() -> None:
        try:
            await edge_server.get_document(ES_DB_NAME, doc_id, scope=scope, collection=collection)
        except CblEdgeServerBadResponseError as e:
            if e.code == 404:
                return
            raise
        raise AssertionError(f"{doc_id} is still in {keyspace}")

    timeout = max((expiry + PURGE_SLACK - datetime.now(UTC)).total_seconds(), 0)
    await async_retry_assert(_poll, tenacity.wait_fixed(1), tenacity.stop_after_delay(timeout))


async def put_timed(
    edge_server: EdgeServer,
    body: dict,
    doc_id: str,
    *,
    scope: str = "",
    collection: str = "",
    rev: str | None = None,
    ttl: int = 0,
    expires: int = 0,
) -> tuple[dict, tuple[datetime, datetime]]:
    """
    PUT doc_id, as a create or, given rev, an update, with the `ttl` and `expires` query
    parameters when non-zero.  Return the response and the times just before and just after the
    write, which bound the write time Edge Server bases the expiry on.
    """
    before = datetime.now(UTC)
    response = await edge_server.put_document_with_id(
        body, doc_id, ES_DB_NAME, scope=scope, collection=collection, rev=rev, ttl=ttl, expires=expires
    )
    return response, (before, datetime.now(UTC))


def assert_expiry_value(
    value: Any,
    write_window: tuple[datetime, datetime],
    duration: timedelta,
    label: str,
) -> datetime:
    """
    Assert an expiry value, such as `_exp` or a write response's `expires`, is the write time +
    duration, where the write happened within write_window (before, after), and return it.
    """
    expiry = parse_expiry(value)
    before, after = write_window
    earliest = before + duration - EXPIRY_SLACK
    latest = after + duration + EXPIRY_SLACK
    assert earliest <= expiry <= latest, f"{label} {expiry} is not between {earliest} and {latest}"
    return expiry


async def assert_expiry(
    edge_server: EdgeServer,
    doc_id: str,
    write_window: tuple[datetime, datetime],
    ttl: timedelta,
    *,
    scope: str = "",
    collection: str = "",
) -> datetime:
    """
    GET doc_id with show_exp=true, assert its `_exp` is the write time + ttl, where the write
    happened within write_window (before, after), and return the expiry.
    """
    doc = await edge_server.get_document(ES_DB_NAME, doc_id, scope=scope, collection=collection, show_exp=True)
    assert "_exp" in doc.body, f"{doc_id} has no _exp: {doc.body}"
    return assert_expiry_value(doc.body["_exp"], write_window, ttl, f"{doc_id} _exp")


@pytest.mark.min_edge_servers(1)
class TestEdgeServerCollectionTTL(CBLTestClass):
    @pytest.mark.asyncio(loop_scope="session")
    async def test_named_collection_ttl(self, cblpytest: CBLPyTest, dataset_path: Path) -> None:
        await self.skip_if_es_not(cblpytest.edge_servers[0].get_admin_client(), ">= 1.2")

        self.mark_test_step("Start Edge Server on an empty database `db` with `store.carts` TTL of 10 seconds.")
        edge_server = await cblpytest.edge_servers[0].configure_dataset(db_name=ES_DB_NAME, config_file=CONFIG_FILE)

        self.mark_test_step("Create a document `cart_1` in `store.carts` without an expiry.")
        _, write_window = await put_timed(edge_server, {"item": "apple"}, "cart_1", scope="store", collection="carts")

        self.mark_test_step("Retrieve `cart_1` with `show_exp=true` and verify `_exp` is the write time + 10 seconds.")
        expiry = await assert_expiry(edge_server, "cart_1", write_window, CARTS_TTL, scope="store", collection="carts")

        self.mark_test_step("Poll for `cart_1` until it returns 404 shortly after its expiry.")
        await wait_for_document_purged(
            edge_server,
            "cart_1",
            expiry,
            scope="store",
            collection="carts",
        )

    @pytest.mark.asyncio(loop_scope="session")
    async def test_default_collection_ttl(self, cblpytest: CBLPyTest, dataset_path: Path) -> None:
        await self.skip_if_es_not(cblpytest.edge_servers[0].get_admin_client(), ">= 1.2")

        self.mark_test_step("Start Edge Server on an empty database `db` with `_default` TTL of 10 seconds.")
        edge_server = await cblpytest.edge_servers[0].configure_dataset(db_name=ES_DB_NAME, config_file=CONFIG_FILE)

        self.mark_test_step("Create a document `doc_1` in `_default` without an expiry.")
        _, write_window = await put_timed(edge_server, {"item": "apple"}, "doc_1")

        self.mark_test_step("Retrieve `doc_1` with `show_exp=true` and verify `_exp` is the write time + 10 seconds.")
        expiry = await assert_expiry(edge_server, "doc_1", write_window, DEFAULT_TTL)

        self.mark_test_step("Poll for `doc_1` until it returns 404 shortly after its expiry.")
        await wait_for_document_purged(edge_server, "doc_1", expiry)

    @pytest.mark.asyncio(loop_scope="session")
    async def test_different_ttls(self, cblpytest: CBLPyTest, dataset_path: Path) -> None:
        await self.skip_if_es_not(cblpytest.edge_servers[0].get_admin_client(), ">= 1.2")

        self.mark_test_step(
            "Start Edge Server on an empty database `db` with `store.carts` TTL of 10 seconds "
            "and `store.orders` TTL of 20 seconds."
        )
        edge_server = await cblpytest.edge_servers[0].configure_dataset(db_name=ES_DB_NAME, config_file=CONFIG_FILE)

        self.mark_test_step(
            "Create a document `cart_1` in `store.carts` and a document `order_1` in `store.orders`, without an expiry."
        )
        _, cart_window = await put_timed(edge_server, {"item": "apple"}, "cart_1", scope="store", collection="carts")
        _, order_window = await put_timed(edge_server, {"item": "pear"}, "order_1", scope="store", collection="orders")

        self.mark_test_step(
            "Retrieve both with `show_exp=true` and verify `cart_1` expires at its write time + 10 seconds "
            "and `order_1` at its write time + 20 seconds."
        )
        cart_expiry = await assert_expiry(
            edge_server, "cart_1", cart_window, CARTS_TTL, scope="store", collection="carts"
        )
        order_expiry = await assert_expiry(
            edge_server, "order_1", order_window, ORDERS_TTL, scope="store", collection="orders"
        )

        self.mark_test_step(
            "Poll for `cart_1` until it returns 404 shortly after its expiry, and verify `order_1` is still present."
        )
        await wait_for_document_purged(
            edge_server,
            "cart_1",
            cart_expiry,
            scope="store",
            collection="carts",
        )
        await edge_server.get_document(ES_DB_NAME, "order_1", scope="store", collection="orders")

        self.mark_test_step("Poll for `order_1` until it returns 404 shortly after its expiry.")
        await wait_for_document_purged(
            edge_server,
            "order_1",
            order_expiry,
            scope="store",
            collection="orders",
        )

    @pytest.mark.asyncio(loop_scope="session")
    async def test_no_ttl_collection(self, cblpytest: CBLPyTest, dataset_path: Path) -> None:
        await self.skip_if_es_not(cblpytest.edge_servers[0].get_admin_client(), ">= 1.2")

        self.mark_test_step("Start Edge Server on an empty database `db` with `store.menu` having no TTL.")
        edge_server = await cblpytest.edge_servers[0].configure_dataset(db_name=ES_DB_NAME, config_file=CONFIG_FILE)

        self.mark_test_step("Create a document `menu_1` in `store.menu` without an expiry.")
        await edge_server.put_document_with_id({"item": "soup"}, "menu_1", ES_DB_NAME, scope="store", collection="menu")

        self.mark_test_step("Retrieve `menu_1` with `show_exp=true` and verify `_exp` is 0 (no expiry).")
        doc = await edge_server.get_document(ES_DB_NAME, "menu_1", scope="store", collection="menu", show_exp=True)
        assert doc.body.get("_exp") == 0, f"menu_1 in a collection with no TTL does not have _exp 0: {doc.body}"

        self.mark_test_step("Wait 25 seconds, past the longest TTL in the database (20 seconds) plus the purge slack.")
        await asyncio.sleep((ORDERS_TTL + PURGE_SLACK).total_seconds())

        self.mark_test_step("Verify `menu_1` is still present.")
        await edge_server.get_document(ES_DB_NAME, "menu_1", scope="store", collection="menu")

    @pytest.mark.asyncio(loop_scope="session")
    async def test_ttl_zero(self, cblpytest: CBLPyTest, dataset_path: Path, tmp_path: Path) -> None:
        await self.skip_if_es_not(cblpytest.edge_servers[0].get_admin_client(), ">= 1.2")

        self.mark_test_step(
            "Start Edge Server on an empty database `db` with `store.carts` TTL of 0, and verify it fails to start "
            "with an error that `ttl` must be in the range 2-1000000000000."
        )
        config = await read_json_file(CONFIG_FILE)
        config["databases"][ES_DB_NAME]["collections"]["store.carts"] = {"ttl": 0}
        config_path = str(tmp_path / "es_config.json")
        await write_json_file(config_path, config)
        with pytest.raises(CblEdgeServerBadResponseError) as error:
            await cblpytest.edge_servers[0].configure_dataset(db_name=ES_DB_NAME, config_file=config_path)
        assert "ttl must be in the range 2-1000000000000" in str(error.value.body), (
            f"Edge Server failed to start for another reason: {error.value.body}"
        )

    @pytest.mark.asyncio(loop_scope="session")
    async def test_put_no_expiry(self, cblpytest: CBLPyTest, dataset_path: Path) -> None:
        await self.skip_if_es_not(cblpytest.edge_servers[0].get_admin_client(), ">= 1.2")

        self.mark_test_step("Start Edge Server on an empty database `db` with `store.carts` TTL of 10 seconds.")
        edge_server = await cblpytest.edge_servers[0].configure_dataset(db_name=ES_DB_NAME, config_file=CONFIG_FILE)

        self.mark_test_step(
            "Create a document `cart_1` in `store.carts` without an expiry and verify the response has no `expires` field."
        )
        response, write_window = await put_timed(
            edge_server, {"item": "apple"}, "cart_1", scope="store", collection="carts"
        )
        assert "expires" not in response, f"PUT without an expiry returned an expires field: {response}"

        self.mark_test_step("Retrieve `cart_1` with `show_exp=true` and verify `_exp` is the write time + 10 seconds.")
        await assert_expiry(edge_server, "cart_1", write_window, CARTS_TTL, scope="store", collection="carts")

    @pytest.mark.asyncio(loop_scope="session")
    async def test_post_no_expiry(self, cblpytest: CBLPyTest, dataset_path: Path) -> None:
        await self.skip_if_es_not(cblpytest.edge_servers[0].get_admin_client(), ">= 1.2")

        self.mark_test_step("Start Edge Server on an empty database `db` with `store.carts` TTL of 10 seconds.")
        edge_server = await cblpytest.edge_servers[0].configure_dataset(db_name=ES_DB_NAME, config_file=CONFIG_FILE)

        self.mark_test_step("Create a document in `store.carts` via POST without an expiry, and note its generated ID.")
        before = datetime.now(UTC)
        response = await edge_server.add_document_auto_id(
            {"item": "apple"}, ES_DB_NAME, scope="store", collection="carts"
        )
        write_window = (before, datetime.now(UTC))
        assert "id" in response, f"POST response has no id: {response}"
        doc_id = response["id"]

        self.mark_test_step(
            "Retrieve the document with `show_exp=true` and verify `_exp` is the write time + 10 seconds."
        )
        await assert_expiry(edge_server, doc_id, write_window, CARTS_TTL, scope="store", collection="carts")

    @pytest.mark.asyncio(loop_scope="session")
    async def test_update_resets_expiry(self, cblpytest: CBLPyTest, dataset_path: Path) -> None:
        await self.skip_if_es_not(cblpytest.edge_servers[0].get_admin_client(), ">= 1.2")

        self.mark_test_step("Start Edge Server on an empty database `db` with `store.orders` TTL of 20 seconds.")
        edge_server = await cblpytest.edge_servers[0].configure_dataset(db_name=ES_DB_NAME, config_file=CONFIG_FILE)

        self.mark_test_step("Create a document `order_1` in `store.orders` without an expiry.")
        created, (_, created_at) = await put_timed(
            edge_server, {"item": "pear"}, "order_1", scope="store", collection="orders"
        )

        self.mark_test_step("Wait 10 seconds, then update `order_1` without an expiry.")
        await asyncio.sleep(UPDATE_DELAY.total_seconds())
        _, update_window = await put_timed(
            edge_server, {"item": "plum"}, "order_1", scope="store", collection="orders", rev=created["rev"]
        )

        self.mark_test_step(
            "Retrieve `order_1` with `show_exp=true` and verify `_exp` is the update time + 20 seconds."
        )
        expiry = await assert_expiry(
            edge_server, "order_1", update_window, ORDERS_TTL, scope="store", collection="orders"
        )

        self.mark_test_step("Wait until 5 seconds past the original expiry and verify `order_1` is still present.")
        await asyncio.sleep((created_at + ORDERS_TTL + PURGE_SLACK - datetime.now(UTC)).total_seconds())
        await edge_server.get_document(ES_DB_NAME, "order_1", scope="store", collection="orders")

        self.mark_test_step("Poll for `order_1` until it returns 404 shortly after its new expiry.")
        await wait_for_document_purged(
            edge_server,
            "order_1",
            expiry - datetime.now(UTC) + PURGE_SLACK,
            scope="store",
            collection="orders",
        )

    @pytest.mark.asyncio(loop_scope="session")
    async def test_same_body_update_resets_expiry(self, cblpytest: CBLPyTest, dataset_path: Path) -> None:
        await self.skip_if_es_not(cblpytest.edge_servers[0].get_admin_client(), ">= 1.2")

        self.mark_test_step("Start Edge Server on an empty database `db` with `store.orders` TTL of 20 seconds.")
        edge_server = await cblpytest.edge_servers[0].configure_dataset(db_name=ES_DB_NAME, config_file=CONFIG_FILE)

        self.mark_test_step("Create a document `order_1` in `store.orders` without an expiry.")
        created, (_, created_at) = await put_timed(
            edge_server, {"item": "pear"}, "order_1", scope="store", collection="orders"
        )

        self.mark_test_step("Wait 10 seconds, then update `order_1` with the same body and without an expiry.")
        await asyncio.sleep(UPDATE_DELAY.total_seconds())
        _, update_window = await put_timed(
            edge_server, {"item": "pear"}, "order_1", scope="store", collection="orders", rev=created["rev"]
        )

        self.mark_test_step(
            "Retrieve `order_1` with `show_exp=true` and verify `_exp` is the update time + 20 seconds."
        )
        expiry = await assert_expiry(
            edge_server, "order_1", update_window, ORDERS_TTL, scope="store", collection="orders"
        )

        self.mark_test_step("Wait until 5 seconds past the original expiry and verify `order_1` is still present.")
        await asyncio.sleep((created_at + ORDERS_TTL + PURGE_SLACK - datetime.now(UTC)).total_seconds())
        await edge_server.get_document(ES_DB_NAME, "order_1", scope="store", collection="orders")

        self.mark_test_step("Poll for `order_1` until it returns 404 shortly after its new expiry.")
        await wait_for_document_purged(
            edge_server,
            "order_1",
            expiry - datetime.now(UTC) + PURGE_SLACK,
            scope="store",
            collection="orders",
        )

    @pytest.mark.asyncio(loop_scope="session")
    async def test_ttl_param_shorter(self, cblpytest: CBLPyTest, dataset_path: Path) -> None:
        await self.skip_if_es_not(cblpytest.edge_servers[0].get_admin_client(), ">= 1.2")

        self.mark_test_step("Start Edge Server on an empty database `db` with `store.orders` TTL of 20 seconds.")
        edge_server = await cblpytest.edge_servers[0].configure_dataset(db_name=ES_DB_NAME, config_file=CONFIG_FILE)

        self.mark_test_step(
            "Create a document `order_1` in `store.orders` with `?ttl=5` "
            "and verify the response's `expires` is the write time + 5 seconds."
        )
        response, write_window = await put_timed(
            edge_server, {"item": "pear"}, "order_1", scope="store", collection="orders", ttl=5
        )
        assert "expires" in response, f"PUT with ?ttl=5 returned no expires field: {response}"
        assert_expiry_value(response["expires"], write_window, timedelta(seconds=5), "order_1 expires")

        self.mark_test_step("Retrieve `order_1` with `show_exp=true` and verify `_exp` is the write time + 5 seconds.")
        expiry = await assert_expiry(
            edge_server, "order_1", write_window, timedelta(seconds=5), scope="store", collection="orders"
        )

        self.mark_test_step("Poll for `order_1` until it returns 404 shortly after its expiry.")
        await wait_for_document_purged(
            edge_server,
            "order_1",
            expiry - datetime.now(UTC) + PURGE_SLACK,
            scope="store",
            collection="orders",
        )

    @pytest.mark.asyncio(loop_scope="session")
    async def test_ttl_param_capped(self, cblpytest: CBLPyTest, dataset_path: Path) -> None:
        await self.skip_if_es_not(cblpytest.edge_servers[0].get_admin_client(), ">= 1.2")

        self.mark_test_step("Start Edge Server on an empty database `db` with `store.carts` TTL of 10 seconds.")
        edge_server = await cblpytest.edge_servers[0].configure_dataset(db_name=ES_DB_NAME, config_file=CONFIG_FILE)

        self.mark_test_step(
            "Create a document `cart_1` in `store.carts` with `?ttl=3600` "
            "and verify the response's `expires` is the write time + 10 seconds."
        )
        response, write_window = await put_timed(
            edge_server, {"item": "apple"}, "cart_1", scope="store", collection="carts", ttl=3600
        )
        assert "expires" in response, f"PUT with ?ttl=3600 returned no expires field: {response}"
        assert_expiry_value(response["expires"], write_window, CARTS_TTL, "cart_1 expires")

        self.mark_test_step("Retrieve `cart_1` with `show_exp=true` and verify `_exp` is the write time + 10 seconds.")
        await assert_expiry(edge_server, "cart_1", write_window, CARTS_TTL, scope="store", collection="carts")

    @pytest.mark.asyncio(loop_scope="session")
    async def test_expires_param_shorter(self, cblpytest: CBLPyTest, dataset_path: Path) -> None:
        await self.skip_if_es_not(cblpytest.edge_servers[0].get_admin_client(), ">= 1.2")

        self.mark_test_step("Start Edge Server on an empty database `db` with `store.orders` TTL of 20 seconds.")
        edge_server = await cblpytest.edge_servers[0].configure_dataset(db_name=ES_DB_NAME, config_file=CONFIG_FILE)

        self.mark_test_step(
            "Create a document `order_1` in `store.orders` with `?expires` set to 5 seconds from now "
            "and verify the response's `expires` is that time."
        )
        expires_at = int((datetime.now(UTC) + timedelta(seconds=5)).timestamp())
        requested = datetime.fromtimestamp(expires_at, UTC)
        response, _ = await put_timed(
            edge_server, {"item": "pear"}, "order_1", scope="store", collection="orders", expires=expires_at
        )
        assert "expires" in response, f"PUT with ?expires returned no expires field: {response}"
        assert_expiry_value(response["expires"], (requested, requested), timedelta(0), "order_1 expires")

        self.mark_test_step("Retrieve `order_1` with `show_exp=true` and verify `_exp` is that time.")
        await assert_expiry(
            edge_server, "order_1", (requested, requested), timedelta(0), scope="store", collection="orders"
        )

    @pytest.mark.asyncio(loop_scope="session")
    async def test_expires_param_capped(self, cblpytest: CBLPyTest, dataset_path: Path) -> None:
        await self.skip_if_es_not(cblpytest.edge_servers[0].get_admin_client(), ">= 1.2")

        self.mark_test_step("Start Edge Server on an empty database `db` with `store.carts` TTL of 10 seconds.")
        edge_server = await cblpytest.edge_servers[0].configure_dataset(db_name=ES_DB_NAME, config_file=CONFIG_FILE)

        self.mark_test_step(
            "Create a document `cart_1` in `store.carts` with `?expires` set to 1 hour from now "
            "and verify the response's `expires` is the write time + 10 seconds."
        )
        expires_at = int((datetime.now(UTC) + timedelta(hours=1)).timestamp())
        response, write_window = await put_timed(
            edge_server, {"item": "apple"}, "cart_1", scope="store", collection="carts", expires=expires_at
        )
        assert "expires" in response, f"PUT with ?expires returned no expires field: {response}"
        assert_expiry_value(response["expires"], write_window, CARTS_TTL, "cart_1 expires")

        self.mark_test_step("Retrieve `cart_1` with `show_exp=true` and verify `_exp` is the write time + 10 seconds.")
        await assert_expiry(edge_server, "cart_1", write_window, CARTS_TTL, scope="store", collection="carts")

    @pytest.mark.asyncio(loop_scope="session")
    async def test_exp_capped(self, cblpytest: CBLPyTest, dataset_path: Path) -> None:
        await self.skip_if_es_not(cblpytest.edge_servers[0].get_admin_client(), ">= 1.2")

        self.mark_test_step("Start Edge Server on an empty database `db` with `store.carts` TTL of 10 seconds.")
        edge_server = await cblpytest.edge_servers[0].configure_dataset(db_name=ES_DB_NAME, config_file=CONFIG_FILE)

        self.mark_test_step(
            "Create a document `cart_1` in `store.carts` with `_exp` set to a Unix timestamp 1 hour from now, "
            "and verify the response's `expires` is the write time + 10 seconds."
        )
        exp = int((datetime.now(UTC) + timedelta(hours=1)).timestamp())
        response, write_window = await put_timed(
            edge_server, {"item": "apple", "_exp": exp}, "cart_1", scope="store", collection="carts"
        )
        assert "expires" in response, f"PUT with _exp returned no expires field: {response}"
        assert_expiry_value(response["expires"], write_window, CARTS_TTL, "cart_1 expires")

        self.mark_test_step("Retrieve `cart_1` with `show_exp=true` and verify `_exp` is the write time + 10 seconds.")
        await assert_expiry(edge_server, "cart_1", write_window, CARTS_TTL, scope="store", collection="carts")

    @pytest.mark.asyncio(loop_scope="session")
    async def test_query_param_beats_exp(self, cblpytest: CBLPyTest, dataset_path: Path) -> None:
        await self.skip_if_es_not(cblpytest.edge_servers[0].get_admin_client(), ">= 1.2")

        self.mark_test_step("Start Edge Server on an empty database `db` with `store.orders` TTL of 20 seconds.")
        edge_server = await cblpytest.edge_servers[0].configure_dataset(db_name=ES_DB_NAME, config_file=CONFIG_FILE)

        self.mark_test_step(
            "Create a document `order_1` in `store.orders` with `?ttl=10` and `_exp: 5` in the body, "
            "and verify the response's `expires` is the write time + 10 seconds."
        )
        response, write_window = await put_timed(
            edge_server, {"item": "pear", "_exp": 5}, "order_1", scope="store", collection="orders", ttl=10
        )
        assert "expires" in response, f"PUT with ?ttl and _exp returned no expires field: {response}"
        assert_expiry_value(response["expires"], write_window, timedelta(seconds=10), "order_1 expires")

        self.mark_test_step("Retrieve `order_1` with `show_exp=true` and verify `_exp` is the write time + 10 seconds.")
        await assert_expiry(
            edge_server, "order_1", write_window, timedelta(seconds=10), scope="store", collection="orders"
        )

        self.mark_test_step(
            "Create a document `order_2` in `store.orders` with `?expires` set to 10 seconds from now "
            "and `_exp: 5` in the body, and verify the response's `expires` is the `expires` time."
        )
        expires_at = int((datetime.now(UTC) + timedelta(seconds=10)).timestamp())
        requested = datetime.fromtimestamp(expires_at, UTC)
        response, _ = await put_timed(
            edge_server,
            {"item": "plum", "_exp": 5},
            "order_2",
            scope="store",
            collection="orders",
            expires=expires_at,
        )
        assert "expires" in response, f"PUT with ?expires and _exp returned no expires field: {response}"
        assert_expiry_value(response["expires"], (requested, requested), timedelta(0), "order_2 expires")

        self.mark_test_step("Retrieve `order_2` with `show_exp=true` and verify `_exp` is the `expires` time.")
        await assert_expiry(
            edge_server, "order_2", (requested, requested), timedelta(0), scope="store", collection="orders"
        )
