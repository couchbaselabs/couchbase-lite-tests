"""Tests for CouchbaseServer.collect_logs, through the shell2http + Caddy sidecars or a local container."""

import json
import logging
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

import pytest
from cbltest import docker_client
from cbltest.api.caddy import Caddy
from cbltest.api.couchbaseserver import _COLLECT_LOGS_TIMEOUT, CouchbaseServer
from cbltest.api.error import CblTestError

SidecarCall = tuple[str, str, str | None, float | None]


def make_server() -> CouchbaseServer:
    with (
        patch("cbltest.api.couchbaseserver.Cluster", autospec=True),
        patch("cbltest.api.couchbaseserver.AsyncHTTPClient", autospec=True),
        patch("cbltest.api.caddy.AsyncHTTPClient", autospec=True),
    ):
        return CouchbaseServer(url="https://cbs.example.com", username="user", password="pass")


def _redacted_echo(data: str | None) -> str:
    """Default sidecar response: reports back the redacted archive collect-logs.sh would
    actually produce for the requested filename (see collect-logs.sh), not that name itself."""
    assert data is not None
    requested = json.loads(data)["filename"]
    return json.dumps(
        {"file": f"{requested.removesuffix('.zip')}-redacted.zip", "pruned": {"removed": 0, "failed": []}}
    )


def stub_sidecar(
    monkeypatch: pytest.MonkeyPatch,
    server: CouchbaseServer,
    response: str | Callable[[str | None], str] = _redacted_echo,
) -> list[SidecarCall]:
    """Record what a server sends to its sidecar, so nothing reaches the network."""
    calls: list[SidecarCall] = []

    monkeypatch.setattr("cbltest.api.couchbaseserver.is_sidecar_reachable", lambda host, port: True)

    async def _call_sidecar(method: str, path: str, data: str | None = None, timeout: float | None = None) -> str:
        calls.append((method, path, data, timeout))
        return response if isinstance(response, str) else response(data)

    monkeypatch.setattr(server, "_call_sidecar", _call_sidecar)
    return calls


def stub_download(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Path]]:
    """Record what Caddy is asked to download, so nothing reaches the network."""
    downloads: list[tuple[str, Path]] = []

    async def fake_download(self: Caddy, filename: str, local_path: str | Path) -> Path:
        downloads.append((filename, Path(local_path)))
        return Path(local_path)

    monkeypatch.setattr(Caddy, "download", fake_download)
    return downloads


@pytest.mark.asyncio
async def test_collect_logs_downloads_the_archive_the_sidecar_made(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    downloads = stub_download(monkeypatch)
    server = make_server()
    calls = stub_sidecar(monkeypatch, server)

    try:
        archive = await server.collect_logs(tmp_path)
    finally:
        await server.close()

    assert [(method, path) for method, path, _, _ in calls] == [("post", "/collect-logs")]
    (_, _, body, timeout) = calls[0]
    assert body is not None
    requested_filename = json.loads(body)["filename"]
    assert requested_filename.startswith("cbcollect-cbs-example-com-"), requested_filename
    assert requested_filename.endswith(".zip"), requested_filename
    assert timeout == _COLLECT_LOGS_TIMEOUT, (
        "the whole collection budget, sent as ?timeout= so the host stops the script before "
        "this client gives up, not aiohttp's shorter 300s default"
    )
    downloaded_filename = f"{requested_filename.removesuffix('.zip')}-redacted.zip"
    assert downloads == [(downloaded_filename, tmp_path / downloaded_filename)], (
        "the archive fetched is the one the sidecar reports back in its response -- the "
        "redacted copy --, not necessarily the plain name originally requested"
    )
    assert archive == tmp_path / downloaded_filename


@pytest.mark.parametrize(
    ("pruned", "level", "message"),
    [
        ({"removed": 2, "failed": []}, logging.INFO, "deleted 2 old cbcollect archive(s)"),
        ({"removed": 1, "failed": ["cbcollect-old.zip"]}, logging.WARNING, "could not delete old cbcollect archives"),
    ],
)
@pytest.mark.asyncio
async def test_collect_logs_logs_the_prune_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    pruned: dict[str, object],
    level: int,
    message: str,
) -> None:
    downloads = stub_download(monkeypatch)
    server = make_server()
    archive_name = "cbcollect-cbs-example-com-x-redacted.zip"
    stub_sidecar(monkeypatch, server, response=json.dumps({"file": archive_name, "pruned": pruned}))

    with caplog.at_level(logging.INFO, logger="CBL"):
        try:
            archive = await server.collect_logs(tmp_path)
        finally:
            await server.close()

    assert downloads == [(archive_name, tmp_path / archive_name)], (
        "a failed prune must not stop the new archive from being downloaded"
    )
    assert archive == tmp_path / archive_name
    records = [record for record in caplog.records if message in record.message]
    assert records, "collect_logs must log what the prune did, success and failure alike"
    assert all(record.levelno == level for record in records), (
        "a failed prune lets the host's disk fill, so it is a warning; a clean one is info"
    )


def stub_container(
    monkeypatch: pytest.MonkeyPatch, fail_copy: bool = False, exists: bool = True, fail_rm: bool = False
) -> list[list[str]]:
    """Give the node no sidecar but a local container, and record what is run in it and copied out of it."""
    calls: list[list[str]] = []
    container = "cbs-node"

    async def container_with_ip(ip: str) -> str | None:
        assert ip == "cbs.example.com"
        return container if exists else None

    async def run_in(target: object, command: list[str]) -> None:
        assert target is container
        calls.append(command)
        if fail_rm and command[0] == "rm":
            raise CblTestError("container is not running")

    async def copy_from(target: object, source: str, destination: Path) -> None:
        assert target is container
        calls.append(["copy", source, str(destination)])
        if fail_copy:
            raise CblTestError("copy failed")

    monkeypatch.setattr("cbltest.api.couchbaseserver.is_sidecar_reachable", lambda host, port: False)
    monkeypatch.setattr(docker_client, "container_with_ip", container_with_ip)
    monkeypatch.setattr(docker_client, "run_in", run_in)
    monkeypatch.setattr(docker_client, "copy_from", copy_from)
    return calls


@pytest.mark.asyncio
async def test_collect_logs_copies_the_archive_out_of_a_local_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = make_server()
    calls = stub_container(monkeypatch)
    monkeypatch.setattr(server, "_call_sidecar", None)

    try:
        archive = await server.collect_logs(tmp_path)
    finally:
        await server.close()

    assert archive.parent == tmp_path
    assert archive.name.startswith("cbcollect-cbs-example-com-"), archive.name
    staged = f"/tmp/{archive.name}"
    assert calls == [
        [
            "timeout",
            "--kill-after=1",
            str(_COLLECT_LOGS_TIMEOUT),
            "/opt/couchbase/bin/cbcollect_info",
            staged,
        ],
        ["copy", staged, str(archive)],
        ["rm", "-f", staged],
    ]


@pytest.mark.asyncio
async def test_collect_logs_removes_the_container_archive_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = make_server()
    calls = stub_container(monkeypatch, fail_copy=True)

    try:
        with pytest.raises(CblTestError, match="copy failed"):
            await server.collect_logs(tmp_path)
    finally:
        await server.close()

    assert calls[-1][:2] == ["rm", "-f"]


@pytest.mark.parametrize("fail_copy", [False, True])
@pytest.mark.asyncio
async def test_collect_logs_warns_when_the_container_archive_cannot_be_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, fail_copy: bool
) -> None:
    server = make_server()
    calls = stub_container(monkeypatch, fail_copy=fail_copy, fail_rm=True)

    with caplog.at_level(logging.WARNING, logger="CBL"):
        try:
            if fail_copy:
                with pytest.raises(CblTestError, match="copy failed"):
                    await server.collect_logs(tmp_path)
            else:
                archive = await server.collect_logs(tmp_path)
                assert ["copy", f"/tmp/{archive.name}", str(archive)] in calls
        finally:
            await server.close()

    assert calls[-1][:2] == ["rm", "-f"]
    assert any("could not delete" in r.message and r.levelno == logging.WARNING for r in caplog.records)


@pytest.mark.asyncio
async def test_collect_logs_fails_without_a_sidecar_or_a_local_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = make_server()
    calls = stub_container(monkeypatch, exists=False)

    try:
        with pytest.raises(CblTestError, match="no shell2http sidecar and no local container"):
            await server.collect_logs(tmp_path)
    finally:
        await server.close()

    assert calls == []
