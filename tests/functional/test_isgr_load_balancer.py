import pytest
from cbltest import CBLPyTest
from cbltest.api.cbltestclass import CBLTestClass
from cbltest.api.cluster import CouchbaseCluster
from cbltest.api.database import Database
from cbltest.api.error import CblSyncGatewayBadResponseError
from cbltest.api.replicator import Replicator
from cbltest.api.replicator_types import (
    ReplicatorActivityLevel,
    ReplicatorBasicAuthenticator,
    ReplicatorType,
)
from cbltest.api.syncgateway import (
    DatabaseConfig,
    DocumentUpdateEntry,
    ISGRPayload,
    ScopeConfig,
    SyncGateway,
    UnsupportedSettings,
    get_basic_auth_headers,
)
from cbltest.api.test_functions import compare_local_and_remote
from cbltest.api.testserver import CouchbaseLiteFeature

_ISGR_REPLICATION_ID = "isgr-lb-link"
_DEFAULT_COLLECTION = "_default._default"


async def _setup_isgr_pair(
    cblpytest: CBLPyTest,
    db_name: str,
    channels: list[str],
    user_name: str,
    user_password: str,
    revs_limit: int | None = None,
) -> tuple[SyncGateway, SyncGateway, CouchbaseCluster]:
    """
    Gives a test two independent backends, SG1 and SG2, with the same database and user, kept in sync by ISGR. Each
    lives in its own cluster because `create_database` applies one config to every node of a cluster. Returns only once
    both ISGR legs are up, since each leg moves the counters the tests measure when it first connects.

    Returns SG1, SG2, and the cluster of SG1, on any node of which Sync Gateway can run the ISGR link.
    """
    cluster1, cluster2 = cblpytest.clusters[0], cblpytest.clusters[1]
    sg1, sg2 = cluster1.sync_gateways[0], cluster2.sync_gateways[0]

    for cluster, sg, bucket_name in (
        (cluster1, sg1, "bucket-isgr-lb-1"),
        (cluster2, sg2, "bucket-isgr-lb-2"),
    ):
        await cluster.create_database(
            db_name,
            DatabaseConfig(
                bucket=bucket_name,
                num_index_replicas=0,
                scopes={"_default": ScopeConfig(collections={"_default": {}})},
                unsupported=UnsupportedSettings(sgr_tls_skip_verify=True),
                revs_limit=revs_limit,
            ),
        )
        await sg.reset_user(db_name, user_name, user_password, channels)

    # pushAndPull covers both directions; a second link started from SG2 would fight this one.
    await sg1.start_isgr(
        db_name,
        ISGRPayload(
            replication_id=_ISGR_REPLICATION_ID,
            remote_url=sg2.http_url,
            remote_db=db_name,
            direction="pushAndPull",
            continuous=True,
            remote_username="admin",
            remote_password="password",
        ),
    )
    # Channel-less, so no CBL user ever replicates them.
    for writer, reader, doc_id in ((sg1, sg2, "isgr_push_leg_up"), (sg2, sg1, "isgr_pull_leg_up")):
        await writer.update_documents(db_name, [DocumentUpdateEntry(id=doc_id, revision=None, body={})])
        await _wait_for_propagation(reader, db_name, [doc_id], link_owner=sg1)
    return sg1, sg2, cluster1


async def _wait_for_propagation(
    secondary: SyncGateway,
    db_name: str,
    doc_ids: list[str],
    link_owner: SyncGateway,
    deleted: bool = False,
) -> None:
    """Waits for `doc_ids` to reach `secondary` via ISGR, so a broken link fails with its status, not a bare timeout."""
    try:
        await secondary.wait_for_documents(db_name, doc_ids, deleted=deleted)
    except TimeoutError as e:
        status = await link_owner.get_isgr_status(db_name, _ISGR_REPLICATION_ID)
        raise AssertionError(f"{e} -- ISGR status on {link_owner.hostname}: {status}") from e


async def _assert_still_deleted(sg: SyncGateway, db_name: str, doc_id: str) -> None:
    """Fails if `doc_id` is live on `sg`. Sync Gateway answers a GET for a tombstoned document with a 404."""
    try:
        doc = await sg.get_document(db_name, doc_id)
    except CblSyncGatewayBadResponseError as e:
        assert e.code == 404, f"Expected a 404 for the tombstoned {doc_id} on {sg.hostname}, got {e.code}"
        return
    raise AssertionError(f"{doc_id} was resurrected on {sg.hostname} at {doc.revid}")


async def _assert_no_isgr_reconnect(cluster: CouchbaseCluster, db_name: str, connects_before: int) -> None:
    """Fails if the ISGR link reconnected, which can move the same counters a pinned CBL call is judged by."""
    connects_after = await _connect_attempts(cluster, db_name)
    assert connects_after == connects_before, (
        f"ISGR link reconnected {connects_after - connects_before} time(s) during the pinned replication, so the "
        f"counters read around it are unreliable"
    )


async def _connect_attempts(cluster: CouchbaseCluster, db_name: str) -> int:
    """
    Counts the ISGR link's connect attempts, both directions, summed over every node of the cluster that runs it. Only
    a node that has run the link reports stats for it.
    """
    total = 0
    for sg in cluster.sync_gateways:
        link = (await sg.get_db_stats(db_name)).replications.get(_ISGR_REPLICATION_ID)
        if link is not None:
            total += link.sgr_num_connect_attempts_pull + link.sgr_num_connect_attempts_push
    return total


async def _pinned_replication(
    db: Database,
    repl_url: str,
    user_name: str,
    user_password: str,
    pin: dict[str, str],
    replicator_type: ReplicatorType,
) -> Replicator:
    """
    Runs one replication pinned to one backend. Repeated calls share one checkpoint ID across both backends, which is
    what these tests measure, so never pass `reset=True`.
    """
    replicator = Replicator(
        db,
        repl_url,
        replicator_type=replicator_type,
        continuous=False,
        authenticator=ReplicatorBasicAuthenticator(user_name, user_password),
        enable_document_listener=replicator_type == ReplicatorType.PULL,
        headers=pin,
    )
    replicator.add_default_collection()
    await replicator.start()
    status = await replicator.wait_for(ReplicatorActivityLevel.STOPPED)
    assert status.error is None, (
        f"Pinned {replicator_type} ({pin}) failed: ({status.error.domain} / {status.error.code}) {status.error.message}"
    )
    return replicator


@pytest.mark.min_test_servers(1)
@pytest.mark.min_sync_gateways(2)
@pytest.mark.min_couchbase_servers(1)
@pytest.mark.min_clusters(2)
class TestISGRLoadBalancer(CBLTestClass):
    async def _skip_if_unfixed_sgw(self, cblpytest: CBLPyTest) -> None:
        await self.skip_if_sgw_not(
            cblpytest.clusters[1].sync_gateways[0],
            "!=4.0.0,!=4.0.1,!=4.0.2,!=4.0.3,!=4.0.4,!=4.0.5,!=4.0.6,!=4.0.7,!=4.1.0.*,!=4.1.1",
            "ISGR channel-loss fix: CBG-5772 (4.0.8), CBG-5773 (4.1.2); 4.1.0.1 lacks it",
        )

    @pytest.mark.min_load_balancers(1)
    @pytest.mark.asyncio(loop_scope="session")
    async def test_checkpoint_divergence_behind_load_balancer(self, cblpytest: CBLPyTest) -> None:
        await self.skip_if_not_supports(cblpytest.test_servers[0], CouchbaseLiteFeature.CUSTOM_REPLICATOR_HEADERS)
        await self._skip_if_unfixed_sgw(cblpytest)

        db_name = "db_isgr_lb"
        channels = ["isgr_lb_test"]
        user_name, user_password = "isgr_lb_user", "pass"

        self.mark_test_step("Create the database and user on SG1 and SG2, and start the ISGR link")
        sg1, sg2, cluster = await _setup_isgr_pair(cblpytest, db_name, channels, user_name, user_password)
        self.mark_test_step("Add a seed doc on SG1 and wait for it on SG2")
        await sg1.update_documents(
            db_name,
            [DocumentUpdateEntry(id="seed_doc", revision=None, body={"channels": channels})],
            wait_for_caching_feed=True,
        )
        await _wait_for_propagation(sg2, db_name, ["seed_doc"], link_owner=sg1)

        self.mark_test_step("Create an empty local database")
        db: Database = (await cblpytest.test_servers[0].create_and_reset_db([db_name]))[0]
        lb = cblpytest.load_balancers[0]
        await lb.configure([sg1, sg2])
        repl_url = lb.replication_url(db_name)

        async def pinned_pull(pin: dict[str, str], sgw: SyncGateway, other: SyncGateway) -> tuple[int, int]:
            """
            Returns (docs transferred, `sgw`'s since-zero delta) of a pull pinned to `sgw`; fails if it hit `other`.
            """
            connects_before = await _connect_attempts(cluster, db_name)
            before = (await sgw.get_db_stats(db_name)).cbl_replication_pull.num_pull_repl_since_zero
            other_before = (await other.get_db_stats(db_name)).cbl_replication_pull.num_pull_repl_since_zero
            replicator = await _pinned_replication(db, repl_url, user_name, user_password, pin, ReplicatorType.PULL)
            await _assert_no_isgr_reconnect(cluster, db_name, connects_before)
            other_delta = (
                await other.get_db_stats(db_name)
            ).cbl_replication_pull.num_pull_repl_since_zero - other_before
            assert other_delta == 0, (
                f"Pull pinned with {pin} moved {other.hostname}'s since-zero count by {other_delta}, so the pin"
                f" reached {other.hostname} instead of {sgw.hostname}"
            )
            pulled = {update.document_id for update in replicator.document_updates if update.error is None}
            return len(pulled), (await sgw.get_db_stats(db_name)).cbl_replication_pull.num_pull_repl_since_zero - before

        self.mark_test_step("Pull pinned to SG1, then to SG2, the first contact with each")
        sg1_docs, sg1_since_zero = await pinned_pull(lb.pin(sg1), sg1, sg2)
        assert sg1_docs > 0, "Expected SG1's first-ever contact to transfer the seed doc"
        assert sg1_since_zero == 1, "Expected SG1's first-ever contact to start from since=0"
        _, sg2_since_zero = await pinned_pull(lb.pin(sg2), sg2, sg1)
        assert sg2_since_zero == 1, "Expected SG2's first-ever contact to also start from since=0"

        self.mark_test_step("Twice, pull pinned to SG1 then SG2 with no new writes")
        for _ in range(2):
            sg1_docs, sg1_since_zero = await pinned_pull(lb.pin(sg1), sg1, sg2)
            assert sg1_docs == 0, "Expected no redundant transfer"
            assert sg1_since_zero == 0, "Expected SG1 to continue, not restart from since=0"
            sg2_docs, sg2_since_zero = await pinned_pull(lb.pin(sg2), sg2, sg1)
            assert sg2_docs == 0, "Expected no redundant transfer"
            assert sg2_since_zero == 0, "Expected SG2 to continue, not restart from since=0"

        self.mark_test_step("Add a doc on SG1 and wait for it on SG2")
        await sg1.update_documents(
            db_name,
            [DocumentUpdateEntry(id="second_doc", revision=None, body={"channels": channels})],
            wait_for_caching_feed=True,
        )
        await _wait_for_propagation(sg2, db_name, ["second_doc"], link_owner=sg1)

        self.mark_test_step("Pull pinned to SG1, then to SG2, after the new write")
        sg1_docs, sg1_since_zero = await pinned_pull(lb.pin(sg1), sg1, sg2)
        assert sg1_docs > 0, "Expected SG1's next contact to transfer the new doc"
        assert sg1_since_zero == 0, "Expected SG1 to continue, not restart from since=0"
        _, sg2_since_zero = await pinned_pull(lb.pin(sg2), sg2, sg1)
        assert sg2_since_zero == 0, "Expected SG2 to continue, not restart from since=0"

        self.mark_test_step("Pull pinned to SG1 then SG2 once more")
        sg1_docs, sg1_since_zero = await pinned_pull(lb.pin(sg1), sg1, sg2)
        assert sg1_docs == 0, "Expected no redundant transfer"
        assert sg1_since_zero == 0, "Expected SG1 to continue, not restart from since=0"
        sg2_docs, sg2_since_zero = await pinned_pull(lb.pin(sg2), sg2, sg1)
        assert sg2_docs == 0, "Expected no redundant transfer"
        assert sg2_since_zero == 0, "Expected SG2 to continue, not restart from since=0"

        self.mark_test_step("Verify the local database matches SG1 and SG2 exactly")
        for sg in (sg1, sg2):
            await compare_local_and_remote(
                db, sg, ReplicatorType.PUSH_AND_PULL, db_name, [_DEFAULT_COLLECTION], doc_ids=["seed_doc", "second_doc"]
            )

        self.mark_test_step("Verify the ISGR link is not in an error state")
        link_status = await sg1.get_isgr_status(db_name, _ISGR_REPLICATION_ID)
        assert link_status.get("status") != "error", f"ISGR link entered an error state: {link_status}"

    @pytest.mark.min_load_balancers(1)
    @pytest.mark.asyncio(loop_scope="session")
    async def test_push_checkpoint_divergence_behind_load_balancer(self, cblpytest: CBLPyTest) -> None:
        await self.skip_if_not_supports(cblpytest.test_servers[0], CouchbaseLiteFeature.CUSTOM_REPLICATOR_HEADERS)
        await self._skip_if_unfixed_sgw(cblpytest)

        db_name = "db_isgr_lb_push"
        channels = ["isgr_lb_push_test"]
        user_name, user_password = "isgr_lb_push_user", "pass"
        doc_ids = [f"push_doc_{i}" for i in range(1, 6)]
        new_doc_id = "push_doc_6"

        self.mark_test_step("Create the database and user on SG1 and SG2, and start the ISGR link")
        sg1, sg2, cluster = await _setup_isgr_pair(cblpytest, db_name, channels, user_name, user_password)

        self.mark_test_step("Create an empty local database with 5 docs in the user's channel")
        db: Database = (await cblpytest.test_servers[0].create_and_reset_db([db_name]))[0]
        async with db.batch_updater() as updater:
            for doc_id in doc_ids:
                updater.upsert_document(_DEFAULT_COLLECTION, doc_id, [{"channels": channels}])
        lb = cblpytest.load_balancers[0]
        await lb.configure([sg1, sg2])
        repl_url = lb.replication_url(db_name)

        async def pinned_push(pin: dict[str, str], sgw: SyncGateway) -> int:
            """
            Returns `sgw`'s propose-count delta for one push pinned to `sgw`. Only a push pinned to SG2 can prove where
            it went, because ISGR also raises SG2's count.
            """
            sg1_stats = await sg1.get_db_stats(db_name)
            sg2_stats = await sg2.get_db_stats(db_name)
            sg2_before = sg2_stats.cbl_replication_push.propose_change_count
            connects = await _connect_attempts(cluster, db_name)
            sg1_before = sg1_stats.cbl_replication_push.propose_change_count
            await _pinned_replication(db, repl_url, user_name, user_password, pin, ReplicatorType.PUSH)
            sg1_stats_after = await sg1.get_db_stats(db_name)
            await _assert_no_isgr_reconnect(cluster, db_name, connects)
            sg1_delta = sg1_stats_after.cbl_replication_push.propose_change_count - sg1_before
            if sgw is sg1:
                return sg1_delta
            assert sg1_delta == 0, (
                f"Push pinned with {pin} moved {sg1.hostname}'s propose count by {sg1_delta}, so the pin reached"
                f" {sg1.hostname} instead of {sg2.hostname}"
            )
            return (await sg2.get_db_stats(db_name)).cbl_replication_push.propose_change_count - sg2_before

        self.mark_test_step("Push pinned to SG1, the first contact, and wait for the docs on SG2")
        assert await pinned_push(lb.pin(sg1), sg1) == 5, "Expected SG1's first-ever contact to propose all 5 local docs"
        await _wait_for_propagation(sg2, db_name, doc_ids, link_owner=sg1)

        self.mark_test_step("Push pinned to SG2, the first contact")
        assert await pinned_push(lb.pin(sg2), sg2) == 5, "Expected SG2's first-ever contact to propose all 5 docs again"

        self.mark_test_step("Twice, push pinned to SG1 then SG2 with no new writes")
        for _ in range(2):
            assert await pinned_push(lb.pin(sg1), sg1) == 0, "Expected SG1 to continue, not re-propose"
            assert await pinned_push(lb.pin(sg2), sg2) == 0, "Expected SG2 to continue, not re-propose"

        self.mark_test_step("Add a local doc, and push pinned to SG1 then SG2")
        async with db.batch_updater() as updater:
            updater.upsert_document(_DEFAULT_COLLECTION, new_doc_id, [{"channels": channels}])
        assert await pinned_push(lb.pin(sg1), sg1) == 1, "Expected SG1 to propose only the new doc"
        await _wait_for_propagation(sg2, db_name, [new_doc_id], link_owner=sg1)
        assert await pinned_push(lb.pin(sg2), sg2) == 1, "Expected SG2 to propose only the new doc, not restart"

        self.mark_test_step("Verify the local database matches SG1 and SG2 exactly")
        for sg in (sg1, sg2):
            await compare_local_and_remote(
                db, sg, ReplicatorType.PUSH_AND_PULL, db_name, [_DEFAULT_COLLECTION], doc_ids=[*doc_ids, new_doc_id]
            )

    @pytest.mark.asyncio(loop_scope="session")
    async def test_isgr_pull_preserves_channel_set(self, cblpytest: CBLPyTest) -> None:
        # Connects to SG1 directly, it passes no headers.
        await self._skip_if_unfixed_sgw(cblpytest)

        db_name = "db_isgr_lb_channels"
        channels = ["isgr_lb_channel_test"]
        user_name, user_password = "isgr_lb_channel_user", "pass"
        doc_id = "channel_set_doc"

        self.mark_test_step("Create the database and user on SG1 and SG2, and start the ISGR link")
        sg1, sg2, _ = await _setup_isgr_pair(cblpytest, db_name, channels, user_name, user_password)
        self.mark_test_step("Add a new doc with a channel on SG2")
        await sg2.update_documents(
            db_name, [DocumentUpdateEntry(id=doc_id, revision=None, body={"channels": channels})]
        )

        self.mark_test_step("Wait for the doc on SG1")
        await _wait_for_propagation(sg1, db_name, [doc_id], link_owner=sg1)

        self.mark_test_step("Verify the channel-restricted user sees the doc on SG1's _changes feed")
        async with sg1.get_user_client(get_basic_auth_headers(user_name, user_password)) as scoped_user:
            changes = await scoped_user.get_changes(db_name, request_plus=True)
            doc_ids = {entry.id for entry in changes.results}
            assert doc_id in doc_ids, f"Doc invisible on SG1's channel-scoped _changes feed despite no error: {doc_ids}"

        self.mark_test_step("Pull the doc through CBL directly from SG1, and verify it transferred")
        db: Database = (await cblpytest.test_servers[0].create_and_reset_db([db_name]))[0]
        replicator = Replicator(
            db,
            sg1.replication_url(db_name),
            replicator_type=ReplicatorType.PULL,
            continuous=False,
            authenticator=ReplicatorBasicAuthenticator(user_name, user_password),
            pinned_server_cert=sg1.tls_cert(),
            enable_document_listener=True,
        )
        replicator.add_default_collection()
        await replicator.start()
        status = await replicator.wait_for(ReplicatorActivityLevel.STOPPED)
        assert status.error is None, f"Pull from SG1 failed: {status.error}"
        pulled = {update.document_id for update in replicator.document_updates if update.error is None}
        assert doc_id in pulled, f"Expected the pull from SG1 to transfer {doc_id}, got {pulled}"

    @pytest.mark.min_load_balancers(1)
    @pytest.mark.asyncio(loop_scope="session")
    async def test_checkpoint_404_keeps_tombstoned_doc_deleted(self, cblpytest: CBLPyTest) -> None:
        await self.skip_if_not_supports(
            cblpytest.test_servers[0],
            CouchbaseLiteFeature.CUSTOM_REPLICATOR_HEADERS,
            CouchbaseLiteFeature.VERSION_VECTORS,
        )

        db_name = "db_isgr_lb_resurrection"
        channels = ["isgr_lb_resurrection_test"]
        user_name, user_password = "isgr_lb_resurrection_user", "pass"
        doc_id = "d1"
        revs_limit = 5

        self.mark_test_step("Create the database and user on SG1 and SG2, and start the ISGR link")
        sg1, sg2, cluster = await _setup_isgr_pair(
            cblpytest, db_name, channels, user_name, user_password, revs_limit=revs_limit
        )

        self.mark_test_step(f"Create doc {doc_id} directly on SG1, and wait for it to reach SG2 via ISGR")
        await sg1.update_documents(
            db_name,
            [DocumentUpdateEntry(id=doc_id, revision=None, body={"channels": channels})],
            wait_for_caching_feed=True,
        )
        await _wait_for_propagation(sg2, db_name, [doc_id], link_owner=sg1)

        self.mark_test_step("Create an empty local CBL database, and pull once pinned to SG1, its first contact")
        db: Database = (await cblpytest.test_servers[0].create_and_reset_db([db_name]))[0]
        lb = cblpytest.load_balancers[0]
        await lb.configure([sg1, sg2])
        repl_url = lb.replication_url(db_name)
        sg1_stats, sg2_stats = await sg1.get_db_stats(db_name), await sg2.get_db_stats(db_name)
        connects_before = await _connect_attempts(cluster, db_name)
        sg1_since_zero = sg1_stats.cbl_replication_pull.num_pull_repl_since_zero
        sg2_since_zero = sg2_stats.cbl_replication_pull.num_pull_repl_since_zero
        seed_pull = await _pinned_replication(db, repl_url, user_name, user_password, lb.pin(sg1), ReplicatorType.PULL)
        sg1_stats = await sg1.get_db_stats(db_name)
        await _assert_no_isgr_reconnect(cluster, db_name, connects_before)
        sg1_delta = sg1_stats.cbl_replication_pull.num_pull_repl_since_zero - sg1_since_zero
        assert sg1_delta == 1, f"Expected SG1's first contact to start from since=0 once, got {sg1_delta}"
        sg2_delta = (await sg2.get_db_stats(db_name)).cbl_replication_pull.num_pull_repl_since_zero - sg2_since_zero
        assert sg2_delta == 0, (
            f"Seed pull pinned with {lb.pin(sg1)} moved {sg2.hostname}'s since-zero count by {sg2_delta}, so the pin"
            f" reached {sg2.hostname} instead of {sg1.hostname}"
        )
        pulled = {u.document_id for u in seed_pull.document_updates if u.error is None}
        assert doc_id in pulled, f"Expected the seeding pull pinned to SG1 to transfer {doc_id}, got {pulled}"

        self.mark_test_step(
            f"Mutate {doc_id} on SG1 six times past its revs_limit ({revs_limit}), then tombstone it -- landing the"
            f" tombstone at revision generation 8 -- without the local CBL client ever being told"
        )
        current = await sg1.get_document(db_name, doc_id)
        num_mutations = 6
        for mutation_index in range(num_mutations):
            current = await sg1.update_document(
                db_name,
                doc_id,
                {"channels": channels, "mutation": mutation_index},
                current.revid,
            )
        tombstone = await sg1.delete_document(doc_id, current.revid, db_name)
        assert tombstone.revid.split("-")[0] == str(num_mutations + 2), (
            f"Expected the tombstone to land at revision generation {num_mutations + 2}, got {tombstone.revid}"
        )

        self.mark_test_step("Wait for the tombstone to propagate to SG2 via ISGR")
        await _wait_for_propagation(sg2, db_name, [doc_id], link_owner=sg1, deleted=True)

        self.mark_test_step(
            "Fire a one-shot bidirectional replication pinned to SG2 -- its first-ever contact with this CBL client, "
            "a genuine checkpoint-404. The client still offers only the stale generation-1 revision it pulled before"
        )
        sg1_stats, sg2_stats = await sg1.get_db_stats(db_name), await sg2.get_db_stats(db_name)
        connects_before = await _connect_attempts(cluster, db_name)
        sg1_proposed = sg1_stats.cbl_replication_push.propose_change_count
        sg2_proposed = sg2_stats.cbl_replication_push.propose_change_count
        await _pinned_replication(
            db,
            repl_url,
            user_name,
            user_password,
            lb.pin(sg2),
            replicator_type=ReplicatorType.PUSH_AND_PULL,
        )
        sg1_stats = await sg1.get_db_stats(db_name)
        await _assert_no_isgr_reconnect(cluster, db_name, connects_before)
        sg1_delta = sg1_stats.cbl_replication_push.propose_change_count - sg1_proposed
        assert sg1_delta == 0, (
            f"pushAndPull pinned with {lb.pin(sg2)} moved {sg1.hostname}'s propose count by {sg1_delta}, so the pin"
            f" reached {sg1.hostname} instead of {sg2.hostname}"
        )
        sg2_delta = (await sg2.get_db_stats(db_name)).cbl_replication_push.propose_change_count - sg2_proposed
        assert sg2_delta == 1, f"Expected the client to propose {doc_id} to SG2 exactly once, got {sg2_delta}"

        self.mark_test_step(f"Verify {doc_id} is still deleted on SG2")
        await _assert_still_deleted(sg2, db_name, doc_id)
