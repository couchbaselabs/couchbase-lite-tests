from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import tenacity
from cbltest import CBLPyTest
from cbltest.api.cbltestclass import CBLTestClass
from cbltest.api.edgeserver import EdgeServer
from cbltest.api.error import CblEdgeServerBadResponseError
from cbltest.utils import async_retry_assert

SCRIPT_DIR = str(Path(__file__).parent)
CONFIG_FILE = f"{SCRIPT_DIR}/edge_server_config/test_edge_server_collection_ttl.json"
ES_DB_NAME = "db"

# The TTLs in test_edge_server_collection_ttl.json
CARTS_TTL = timedelta(seconds=10)

# _exp may be rounded to whole seconds
EXPIRY_SLACK = timedelta(seconds=1)
# How long after its expiry a document may take to be purged
PURGE_SLACK = timedelta(seconds=5)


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
    timeout: timedelta,
    *,
    scope: str = "",
    collection: str = "",
) -> None:
    """
    Poll GET for doc_id until Edge Server returns 404, as it does once the document has been
    purged.  Raises TimeoutError if the document is still there after `timeout`, or any
    error but a 404 at once.
    """

    async def _poll() -> None:
        try:
            await edge_server.get_document(ES_DB_NAME, doc_id, scope=scope, collection=collection)
        except CblEdgeServerBadResponseError as e:
            if e.code == 404:
                return
            raise
        raise AssertionError(f"{doc_id} is still in {scope}.{collection}")

    await async_retry_assert(_poll, tenacity.wait_fixed(1), tenacity.stop_after_delay(timeout.total_seconds()))


@pytest.mark.min_edge_servers(1)
class TestEdgeServerCollectionTTL(CBLTestClass):
    @pytest.mark.asyncio(loop_scope="session")
    async def test_ttl_on_named_collection(self, cblpytest: CBLPyTest, dataset_path: Path) -> None:
        self.mark_test_step("Start Edge Server on an empty database `db` with `store.carts` TTL of 10 seconds.")
        edge_server = await cblpytest.edge_servers[0].configure_dataset(db_name=ES_DB_NAME, config_file=CONFIG_FILE)

        self.mark_test_step("Create a document `cart_1` in `store.carts` without an expiry.")
        before = datetime.now(UTC)
        await edge_server.put_document_with_id(
            {"item": "apple"}, "cart_1", ES_DB_NAME, scope="store", collection="carts"
        )
        after = datetime.now(UTC)

        self.mark_test_step("Retrieve `cart_1` with `show_exp=true` and verify `_exp` is the write time + 10 seconds.")
        doc = await edge_server.get_document(ES_DB_NAME, "cart_1", scope="store", collection="carts", show_exp=True)
        assert "_exp" in doc.body, f"cart_1 has no _exp: {doc.body}"
        expiry = parse_expiry(doc.body["_exp"])
        earliest = before + CARTS_TTL - EXPIRY_SLACK
        latest = after + CARTS_TTL + EXPIRY_SLACK
        assert earliest <= expiry <= latest, f"cart_1 _exp {expiry} is not between {earliest} and {latest}"

        self.mark_test_step("Poll for `cart_1` until it returns 404 shortly after its expiry.")
        await wait_for_document_purged(
            edge_server,
            "cart_1",
            expiry - datetime.now(UTC) + PURGE_SLACK,
            scope="store",
            collection="carts",
        )
