import asyncio
from collections.abc import AsyncGenerator, Generator, Sequence
from pathlib import Path
from typing import Any, Final

import pytest
import pytest_asyncio
from cbltest import CBLPyTest
from cbltest.api.edgeservermanager import EdgeServerManager
from cbltest.logging import cbl_error, cbl_info


async def run_es_collects(edge_servers: Sequence[EdgeServerManager], output_dir: Path) -> list[Path]:
    """
    Collects logs from every given Edge Server node in parallel, downloading each resulting
    archive into output_dir, and logs a summary.

    A node that fails costs only its own archive, since a chaos test can leave one host
    unreachable and the others still hold the evidence.  Losing every node is different: it
    means the run produced no diagnostics at all, so that raises.

    :param edge_servers: The Edge Server nodes to collect from
    :param output_dir: Local directory to download the resulting archives into
    :return: The local paths of the archives that were successfully collected
    :raises ExceptionGroup: If every node failed, holding one exception per node
    """

    async def _collect_one(es: EdgeServerManager) -> Path | Exception:
        # Kept rather than raised, so one bad host does not cancel the rest of the group.
        try:
            return await es.collect_logs(output_dir)
        except Exception as e:
            cbl_error(
                f"es-collect: failed to collect logs from {es}: {e}",
                include_stack=False,
            )
            return e

    async with asyncio.TaskGroup() as group:
        tasks = [group.create_task(_collect_one(es)) for es in edge_servers]

    results = [task.result() for task in tasks]
    collected = [result for result in results if isinstance(result, Path)]
    failures = [result for result in results if isinstance(result, Exception)]
    cbl_info(
        f"es-collect: collected {len(collected)}/{len(results)} node(s) to {output_dir}: {[str(p) for p in collected]}"
    )
    if failures:
        cbl_error(
            f"es-collect: {len(failures)}/{len(results)} node(s) failed to collect logs, see errors above",
            include_stack=False,
        )
    if failures and not collected:
        raise ExceptionGroup("es-collect collected nothing: every Edge Server node failed", failures)
    return collected


# Whether a test failed in setup or call, recorded by pytest_runtest_makereport for the
# function-scoped fixture below, whose teardown runs before pytest makes the teardown report.
_test_failed_key: Final = pytest.StashKey[bool]()


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo[None]) -> Generator[None, Any]:
    outcome = yield
    report: pytest.TestReport = outcome.get_result()
    if report.when in ("setup", "call") and report.failed:
        item.stash[_test_failed_key] = True


async def collect_after_failed_test(
    edge_servers: Sequence[EdgeServerManager], test_name: str, output_dir: Path
) -> list[Path]:
    """
    Collects logs from every Edge Server right after a test fails, and never raises.

    It runs before the next test restarts the Edge Servers, which overwrites their console log
    and, with the default rotateCount of 0, drops their file logs too, so this is the only
    point at which the failed test's Edge Server logs still exist.

    :param edge_servers: The Edge Server nodes to collect from
    :param test_name: The failed test, for the log message
    :param output_dir: Local directory to download the resulting archives into
    :return: The local paths of the archives that were successfully collected
    """
    if not edge_servers:
        return []

    cbl_info(f"es-collect: {test_name} failed, collecting Edge Server logs before the next test restarts them")
    collected: list[Path] = []
    try:
        collected = await run_es_collects(edge_servers, output_dir)
    except* Exception as eg:
        # Diagnostics collection must never turn into an error of its own in the test's teardown.
        cbl_error(f"es-collect: giving up for {test_name}, no logs collected: {eg.exceptions}", include_stack=False)
    return collected


@pytest_asyncio.fixture(scope="function", autouse=True)
async def es_collect_on_test_failure(cblpytest: CBLPyTest, request: pytest.FixtureRequest) -> AsyncGenerator[None]:
    yield
    if not request.config.getoption("--es-collect-on-test-failure"):
        return
    if not request.node.stash.get(_test_failed_key, False):
        return
    if request.node.get_closest_marker("min_edge_servers") is None:
        return
    await collect_after_failed_test(cblpytest.edge_servers, request.node.nodeid, Path.cwd())


@pytest_asyncio.fixture(scope="session", autouse=True)
async def es_collect_session(cblpytest: CBLPyTest, request: pytest.FixtureRequest) -> AsyncGenerator[None]:
    yield
    if request.config.getoption("--es-collect") and request.session.testsfailed:
        await run_es_collects(cblpytest.edge_servers, Path.cwd())


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("CBL E2E Testing")
    group.addoption(
        "--es-collect",
        action="store_true",
        default=False,
        help="Collect Edge Server logs, config and system info from every "
        "Edge Server node when at least one test in the session fails, and "
        "download the resulting archive(s) into the current working directory "
        "at the end of the tests",
    )
    group.addoption(
        "--es-collect-on-test-failure",
        action="store_true",
        default=False,
        help="Collect Edge Server logs, config and system info from every "
        "Edge Server node right after each failed test that uses an Edge Server, "
        "before the next test restarts it, and download the resulting archive(s) "
        "into the current working directory",
    )
