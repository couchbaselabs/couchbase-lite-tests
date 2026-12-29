import asyncio
import random
from pathlib import Path

import pytest
from cbltest import CBLPyTest
from cbltest.api.cbltestclass import CBLTestClass
from cbltest.api.error import CblSyncGatewayBadResponseError
from cbltest.api.syncgateway import DatabaseConfig, SyncGateway
from packaging.version import Version

DB_NAME = "posts"

# Upserts keep the default timeout, because they can retry on registry conflicts for a long time.
WRITE_TIMEOUT_SECONDS = 30

OPERATIONS_PER_NODE = 15


async def _upsert_config(sg: SyncGateway, config: DatabaseConfig) -> None:
    """Upsert the config on one node.  Allows a deleted database, or a config another node deleted first."""
    try:
        await sg._send_request("post", f"/{DB_NAME}/_config", config)
    except CblSyncGatewayBadResponseError as e:
        # Database deleted: 403 with admin auth on, 404 with it off.
        if e.code == 403 or (e.code == 404 and "no such database" in e.body):
            return
        # Another node deleted the config first.
        if e.code == 404 and "missing" in e.body:
            return
        raise


async def _recreate_database(sg: SyncGateway, config: DatabaseConfig) -> None:
    """Create the database on one node.  Allows a database that already exists."""
    try:
        await sg._send_request("put", f"/{DB_NAME}/", config, timeout=WRITE_TIMEOUT_SECONDS)
    except CblSyncGatewayBadResponseError as e:
        # Database already exists.
        if e.code == 412 and "Duplicate database name" in e.body:
            return
        raise


async def _delete_database(sg: SyncGateway, config: DatabaseConfig) -> None:
    """Delete the database on one node.  Allows a database already deleted, and the CBG-6190 500 before 4.2.0."""
    try:
        await sg._send_request("delete", f"/{DB_NAME}/", timeout=WRITE_TIMEOUT_SECONDS)
    except CblSyncGatewayBadResponseError as e:
        # Database deleted: 403 with admin auth on, 404 with it off or when another node deleted it first.
        if e.code == 403 or (e.code == 404 and "no such database" in e.body):
            return
        # CBG-6190, fixed in 4.2.0.
        version = Version((await sg.get_version()).version)
        if e.code == 500 and "bucket name cannot be empty" in e.body and version < Version("4.2.0"):
            return
        raise


# Writers pick from these at random.
WRITE_OPERATIONS = [_upsert_config, _recreate_database, _delete_database]


async def _write(sg: SyncGateway, config: DatabaseConfig) -> None:
    """Send OPERATIONS_PER_NODE random write operations to one node, one after another."""
    for _ in range(OPERATIONS_PER_NODE):
        await random.choice(WRITE_OPERATIONS)(sg, config)


@pytest.mark.min_sync_gateways(1)
class TestDbConfigConcurrency(CBLTestClass):
    @pytest.mark.asyncio(loop_scope="session")
    async def test_concurrent_db_config_operations(self, cblpytest: CBLPyTest, dataset_path: Path) -> None:
        self.mark_test_step("Configure the `posts` dataset on the Sync Gateway cluster")
        cloud = cblpytest.clusters[0]
        await cloud.configure_dataset(dataset_path, DB_NAME)
        sg_cluster = cloud.sync_gateway_cluster

        self.mark_test_step(
            "Read the config of the database, to send with the upsert config and recreate database operations"
        )
        config = await sg_cluster.sync_gateways[0].get_database_config(DB_NAME)

        async with asyncio.TaskGroup() as group:
            self.mark_test_step(
                f"On every node, start a writer that sends {OPERATIONS_PER_NODE} random operations, one after another"
            )
            writes = [group.create_task(_write(sg, config)) for sg in sg_cluster.sync_gateways]

            self.mark_test_step(
                "Until the writers finish, read the database status and the database list from every node, round after "
                "round. Every request must succeed or return an error its operation allows"
            )
            while not all(write.done() for write in writes):
                async with asyncio.TaskGroup() as reads:
                    for sg in sg_cluster.sync_gateways:
                        reads.create_task(sg.get_database_status(DB_NAME))
                        reads.create_task(sg.get_all_database_names())
