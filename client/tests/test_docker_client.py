"""Tests for cbltest.docker_client, against a fake docker CLI on PATH."""

from pathlib import Path

import pytest
from cbltest import docker_client
from cbltest.api.error import CblTestError


@pytest.fixture
def fake_docker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Puts a docker script that logs its arguments ahead of the real one. Each test writes the script's body."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "docker"
    monkeypatch.setenv("PATH", str(bin_dir))
    return script


def write_script(script: Path, body: str) -> None:
    script.write_text(f"#!/bin/sh\n{body}\n")
    script.chmod(0o755)


@pytest.mark.asyncio
async def test_container_with_ip_matches_any_network_of_a_container(fake_docker: Path) -> None:
    write_script(
        fake_docker,
        """case "$1" in
  ps) printf 'one\\ntwo\\n' ;;
  inspect) printf '/one 172.17.0.2\\n/two 172.18.0.3 10.0.0.1\\n' ;;
esac""",
    )

    assert await docker_client.container_with_ip("10.0.0.1") == "two"
    assert await docker_client.container_with_ip("10.0.0.9") is None


@pytest.mark.asyncio
async def test_container_with_ip_with_no_running_containers(fake_docker: Path) -> None:
    write_script(fake_docker, '[ "$1" = ps ] || exit 1')

    assert await docker_client.container_with_ip("10.0.0.1") is None


@pytest.mark.asyncio
async def test_run_in_reports_stdout_and_stderr_in_order_on_failure(fake_docker: Path) -> None:
    write_script(fake_docker, "echo progress; echo fatal >&2; echo done; exit 3")

    with pytest.raises(CblTestError) as error:
        await docker_client.run_in("cbs", ["cbcollect_info", "/tmp/x.zip"])

    assert str(error.value) == "docker exec cbs cbcollect_info /tmp/x.zip exited 3: progress\nfatal\ndone\n"


@pytest.mark.asyncio
async def test_copy_from_runs_docker_cp(fake_docker: Path, tmp_path: Path) -> None:
    write_script(fake_docker, 'echo "$@" > "${0%/*}/args"')

    await docker_client.copy_from("cbs", "/tmp/x.zip", tmp_path / "x.zip")

    assert (fake_docker.parent / "args").read_text() == f"cp cbs:/tmp/x.zip {tmp_path / 'x.zip'}\n"


@pytest.mark.asyncio
async def test_missing_docker_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))

    with pytest.raises(CblTestError, match="no docker CLI on PATH"):
        await docker_client.container_with_ip("10.0.0.1")
