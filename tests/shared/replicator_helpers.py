from datetime import timedelta

from cbltest.api.edgeserver import EdgeServer
from cbltest.api.replicator import Replicator
from cbltest.api.replicator_types import ReplicatorActivityLevel, ReplicatorStatus
from cbltest.api.testserver import TestServer
from cbltest.responses import ServerVariant
from packaging.version import Version


async def wait_for_refused_connection(
    replicator: Replicator,
    test_server: TestServer,
    interval: timedelta = timedelta(seconds=1),
    timeout: timedelta = timedelta(seconds=30),
) -> ReplicatorStatus:
    """
    Waits for the Replicator to stop, and asserts that the server refused its WebSocket upgrade with
    HTTP 401 (error code 10401).  A browser cannot see the status of a refused upgrade, so on CBL JS this asserts
    -1 "Failed to connect" instead.  Use wait_for_error when the server sends its status any other way,
    such as after the upgrade, or in reply to the _session request CBL JS makes for basic auth.

    :param replicator: The Replicator to wait on
    :param test_server: The test server that runs the Replicator
    :param interval: The polling interval (default 1s)
    :param timeout: The time limit to wait for the replicator to stop (default 30s)
    """
    stopped = ReplicatorActivityLevel.STOPPED
    if (await test_server.info).variant == ServerVariant.JS:
        return await replicator.wait_for_error(stopped, interval, timeout, code=-1, message="Failed to connect")
    return await replicator.wait_for_error(stopped, interval, timeout, code=10401)


async def wait_for_no_access_error(
    replicator: Replicator,
    test_server: TestServer,
    edge_server: EdgeServer | None = None,
    interval: timedelta = timedelta(seconds=1),
    timeout: timedelta = timedelta(seconds=30),
) -> ReplicatorStatus:
    """
    Waits for the Replicator to stop, and asserts that Edge Server refused it because the user has no
    access to any collection of the database.  Native platforms get the refusal at the WebSocket upgrade.
    Edge Server 1.1 gives the reason there.  Later versions send a bare 403, which CBL C reports as "forbidden"
    and the other platforms as "Forbidden".
    CBL JS sends basic auth to _session first, and Edge Server refuses it there with a different message.

    :param replicator: The Replicator to wait on
    :param test_server: The test server that runs the Replicator
    :param edge_server: A client for the Edge Server, to check its version.  Without one, a bare 403 from 1.1 passes too
    :param interval: The polling interval (default 1s)
    :param timeout: The time limit to wait for the replicator to stop (default 30s)
    """
    if (await test_server.info).variant == ServerVariant.JS:
        messages = ["No read or write access to this database"]
    else:
        messages = ["No accessible collections for sync"]
        if edge_server is None or Version((await edge_server.get_version()).version) >= Version("1.2"):
            messages += ["Forbidden", "forbidden"]
    status = await replicator.wait_for_error(ReplicatorActivityLevel.STOPPED, interval, timeout, code=10403)
    assert status.error is not None and any(message in status.error.message for message in messages), (
        f"{replicator} stopped with {status.error}; expected a message containing one of {messages}"
    )
    return status
