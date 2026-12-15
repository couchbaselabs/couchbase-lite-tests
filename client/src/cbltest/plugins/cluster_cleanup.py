"""
Return the backend to a clean slate between tests: every load balancer left with no
upstreams, Edge Servers reset to their provisioned state, every Sync Gateway database
removed, and every Couchbase Server bucket emptied.

An Edge Server reset restarts the process, so it only runs where it matters: before a test
marked ``min_edge_servers``, and for any Edge Server something changed since its last reset,
through its sidecar or by taking a client for it.
The second case covers a test without Edge Servers that follows one with them, so a
replication the earlier test left running cannot write into the Sync Gateway databases that
the cleanup deletes.

``--bucketpool`` decides how a bucket is emptied: ``delete`` drops it, ``purge`` empties it
in place.

Failures are never swallowed: running against a half-cleaned environment fails later in a
much harder way to diagnose.
"""

import asyncio
from collections.abc import Sequence

import pytest
import pytest_asyncio
from cbltest import CBLPyTest
from cbltest.api.cluster import CouchbaseCluster
from cbltest.api.edgeservermanager import EdgeServerManager
from cbltest.api.loadbalancer import LoadBalancer
from cbltest.api.syncgateway import SyncGateway
from cbltest.api.syncgatewaycluster import SyncGatewayCluster
from cbltest.logging import cbl_info, cbl_trace


@pytest_asyncio.fixture(scope="function", autouse=True)
async def cluster_cleanup(cblpytest: CBLPyTest, request: pytest.FixtureRequest) -> None:
    """
    Remove every load balancer's upstreams and reset the Edge Servers that need it (see the
    module docstring), then remove all Sync Gateway databases and empty all Couchbase Server
    buckets.

    This runs at the start of each test (rather than as a teardown) to ensure a
    clean slate even if a previous test run was interrupted and left behind a
    dirty environment.

    Tests that reuse a shared database/bucket across multiple test functions
    (e.g. `TestQueryConsistency`) can shadow this fixture with a class-scoped
    override that calls `perform_cleanup` once for the whole class instead of
    once per test. Such a class keeps its Edge Servers and load balancers between tests too.
    """
    uses_edge_servers = request.node.get_closest_marker("min_edge_servers") is not None
    await asyncio.gather(
        reset_all_load_balancers(cblpytest.load_balancers),
        reset_all_edge_servers(cblpytest.edge_servers, only_changed=not uses_edge_servers),
    )
    # After the Edge Server reset: their provisioned config declares no replications,
    # so nothing pulls from the Sync Gateway databases that this deletes.
    await perform_cleanup(cblpytest)


async def reset_all_load_balancers(load_balancers: Sequence[LoadBalancer]) -> None:
    """Remove every load balancer's upstreams, so a test that needs one must configure it."""
    async with asyncio.TaskGroup() as group:
        for load_balancer in load_balancers:
            group.create_task(load_balancer.reset())


async def reset_all_edge_servers(managers: Sequence[EdgeServerManager], only_changed: bool = False) -> None:
    """
    Reset Edge Servers to their provisioned state, in parallel.

    :param only_changed: Skip the Edge Servers that nothing changed since their last reset
    """
    if only_changed:
        managers = [manager for manager in managers if manager.changed_since_reset]
    if not managers:
        return

    cbl_trace(f"🧹 resetting {len(managers)} edge server(s)...")
    async with asyncio.TaskGroup() as group:
        for manager in managers:
            group.create_task(manager.reset_to_initial_state())


async def perform_cleanup(cblpytest: CBLPyTest) -> None:
    """
    Remove all Sync Gateway databases and empty all Couchbase Server buckets.

    No-ops when no Sync Gateway is configured (e.g. framework unit/smoke tests),
    since there is nothing to clean up and `SyncGatewayCluster` requires at least
    one node.
    """
    if not cblpytest.clusters:
        return

    cbl_info("🧹 Couchbase Server and Sync Gateway cleanup started")

    # Databases are deleted before their backing buckets are emptied, so a failure in
    # the first phase stops the second rather than purging data out from under a
    # Sync Gateway database that is still configured to use it.
    async with asyncio.TaskGroup() as group:
        for cluster in cblpytest.clusters:
            group.create_task(delete_all_databases(cluster.sync_gateway_cluster))

    async with asyncio.TaskGroup() as group:
        for cluster in cblpytest.clusters:
            group.create_task(clean_all_buckets(cluster))

    cbl_info("🧹 Couchbase Server and Sync Gateway cleanup finished")


async def delete_all_databases(cluster: SyncGatewayCluster) -> None:
    """
    Delete every database the given Sync Gateway cluster serves.

    Each node is asked for its own list, since a node that never learned about a database
    is not covered by deleting it elsewhere.  Each database is then deleted on one node
    only: Sync Gateway keeps a single registry document per bucket, and deleting the same
    database from every node at once makes those writes collide on it, which fails the
    delete after five attempts.  The other nodes drop the database when they next re-read
    the config, which is what the wait below is for.

    Each database deletes and then waits in its own task, so one slow delete does not hold
    up the waits for the others, and every node is polled at once.

    Once this returns no node serves any database, so the backing buckets are safe to empty.
    """
    node_databases = await asyncio.gather(*(sg.get_all_databases_verbose() for sg in cluster.sync_gateways))

    # Databases in different buckets have separate registries, so deleting them at the
    # same time does not contend.
    owners: dict[str, SyncGateway] = {}
    for sg, databases in zip(cluster.sync_gateways, node_databases, strict=True):
        cbl_trace(f"🧹 {sg}: found databases {list(databases)}")
        for db_name in databases:
            owners.setdefault(db_name, sg)

    async def delete_and_wait(db_name: str, sg: SyncGateway) -> None:
        """Delete one database, then wait for the nodes that did not take the write."""
        await sg._delete_database(db_name)
        await cluster.wait_for_no_database(db_name)

    if owners:
        cbl_trace(f"🧹 deleting databases {sorted(owners)}...")
        async with asyncio.TaskGroup() as group:
            for db_name, sg in owners.items():
                group.create_task(delete_and_wait(db_name, sg))

    # Rosmar bucket data outlives the database that used it, and each node has its own.  Ask each node for its
    # buckets, since a test that deleted its database leaves a bucket that no database names.
    for sg in cluster.sync_gateways:
        if not await sg.using_rosmar:
            continue
        # Sync Gateway can leave a bucket with an empty name, which DELETE /_rosmar/{bucket} cannot address.
        bucket_names = [name for name in await sg.list_rosmar_buckets() if name]
        cbl_trace(f"🧹 {sg}: dropping Rosmar buckets {bucket_names}...")
        async with asyncio.TaskGroup() as group:
            for bucket_name in bucket_names:
                group.create_task(sg.drop_rosmar_bucket(bucket_name))


async def clean_all_buckets(cluster: CouchbaseCluster) -> None:
    """
    Empty every bucket in the given cluster, the way the server's cleanup mode asks for.

    Purging keeps the bucket, so the next test reuses its collections and indexes instead of
    paying to rebuild them, and the bucket pool caps how many are kept.  It removes every
    document and every xattr, including the Sync Gateway tombstones that a query cannot see.
    Deleting drops the bucket instead, and the next test creates a new one.

    Buckets are cluster-wide, so the work is issued against a single node. No-ops for a
    cluster with no Couchbase Server nodes (e.g. Rosmar).
    """
    if not cluster.couchbase_servers:
        return

    cbs = cluster.couchbase_servers[0]
    bucket_names = await cbs.get_bucket_names()
    if not bucket_names:
        cbl_trace(f"🧹 {cbs}: no buckets to clean")
        return

    cbl_trace(f"🧹 {cbs}: found buckets {bucket_names}, cleaning ({cbs.cleanup_mode})...")
    async with asyncio.TaskGroup() as group:
        for bucket_name in bucket_names:
            group.create_task(cbs.clean_bucket(bucket_name))
