import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from environment.aws import download_tool
from environment.aws.common.versions import is_pinned_build
from environment.aws.server_setup import setup_server


@pytest.mark.parametrize(
    ("version", "expected"), [("8.0.5", False), ("8.5.0-1624", True), ("8.5.0-beta", False), ("8.5", False)]
)
def test_is_pinned_build(version: str, expected: bool) -> None:
    assert is_pinned_build(version) is expected


def test_server_image() -> None:
    assert setup_server.server_image("8.0.5") == "couchbase/server:enterprise-8.0.5"
    assert setup_server.server_image("8.5.0-1624") == "build-docker.couchbase.com/cb-vanilla/server:8.5.0-1624"


@pytest.mark.parametrize(
    ("version", "directory"),
    [
        ("8.0.5", "https://packages.couchbase.com/releases/8.0.5/"),
        (
            "8.5.0-1624",
            "https://latestbuilds.service.couchbase.com/builds/latestbuilds/couchbase-server/zz-versions/8.5.0/1624/",
        ),
    ],
)
def test_backup_manager_url(monkeypatch: pytest.MonkeyPatch, version: str, directory: str) -> None:
    install = MagicMock()
    monkeypatch.setattr(download_tool, "_install", install)

    download_tool.download_tool(download_tool.ToolName.BackupManager, version)

    assert install.call_args.args[2].startswith(f"{directory}couchbase-server-dev-tools-{version}-")


@pytest.mark.parametrize(("version", "pulls"), [("8.0.5", 0), ("8.5.0-1624", 1)])
def test_image_pulled_once_and_given_to_every_node(monkeypatch: pytest.MonkeyPatch, version: str, pulls: int) -> None:
    pull = MagicMock(return_value=Path("image.tar"))
    setup_node = MagicMock()
    monkeypatch.setattr(setup_server, "pull_internal_image", pull)
    monkeypatch.setattr(setup_server, "setup_node", setup_node)
    clusters = [MagicMock(version=version, public_hostnames=names) for names in (["a", "b"], ["c"])]

    setup_server.main(MagicMock(clusters=clusters))

    assert pull.call_count == pulls
    archive = Path("image.tar") if pulls else None
    given = [
        call.kwargs.get("image_archive", call.args[4] if len(call.args) > 4 else None) for call in setup_node.mock_calls
    ]
    assert given == [archive] * 3


def test_pulled_image_is_cached(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    run = MagicMock(side_effect=lambda command, check: Path(command[-1]).write_text("image"))
    monkeypatch.setattr(setup_server, "IMAGE_CACHE", tmp_path / "cache")
    monkeypatch.setattr(setup_server, "download_tool", MagicMock())
    monkeypatch.setattr(setup_server.subprocess, "run", run)

    first = setup_server.pull_internal_image("8.5.0-1624")
    second = setup_server.pull_internal_image("8.5.0-1624")

    assert first == second == tmp_path / "cache" / "couchbase-server-8.5.0-1624.tar"
    assert first.read_text() == "image"
    assert run.call_count == 1


def test_failed_pull_is_not_cached(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def fail(command: list, check: bool) -> None:
        Path(command[-1]).write_text("half an image")
        raise subprocess.CalledProcessError(1, "crane")

    monkeypatch.setattr(setup_server, "IMAGE_CACHE", tmp_path)
    monkeypatch.setattr(setup_server, "download_tool", MagicMock())
    monkeypatch.setattr(setup_server.subprocess, "run", fail)

    with pytest.raises(subprocess.CalledProcessError):
        setup_server.pull_internal_image("8.5.0-1624")

    assert list(tmp_path.iterdir()) == []
