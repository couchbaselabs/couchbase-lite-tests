"""
This module provides the abstract base class TestServer for managing Couchbase Lite test servers on various platforms.
It includes functions for initializing, registering, creating, building, downloading, compressing, and uncompressing test servers.

Classes:
    TestServer: An abstract base class for managing Couchbase Lite test servers on various platforms.

Functions:
    initialize(cls) -> None:
        Initialize the test server registry by importing platform-specific modules.

    register(cls, name: str) -> Callable[[Type[TestServer]], Type[TestServer]]:
        Register a test server subclass with a given name.

    create(cls, name: str, version: str) -> TestServer:
        Create an instance of a registered test server subclass.

    version(self) -> str:
        Get the version of the test server.

    platform(self) -> str:
        Get the platform of the test server.

    latestbuilds_path(self) -> str:
        Get the path for the latest builds of the test server.

    build(self) -> None:
        Build the test server.

    download(self) -> None:
        Download the test server package from the latestbuilds server.

    compress_package(self) -> str:
        Compress the test server package.

    uncompress_package(self, path: Path) -> None:
        Uncompress the test server package.

    create_bridge(self) -> PlatformBridge:
        Create a platform bridge for the test server.
"""

from __future__ import annotations

import importlib
from abc import ABC, abstractmethod
from collections.abc import Callable
from pathlib import Path
from typing import Any, ClassVar, Final

import click
import requests

from environment.aws.common.io import download_progress_bar
from environment.aws.common.output import header
from environment.aws.topology_setup.test_server_platforms.platform_bridge import (
    PlatformBridge,
)

SCRIPT_DIR = Path(__file__).resolve().parent
TEST_SERVER_DIR = (SCRIPT_DIR / ".." / ".." / ".." / "servers").resolve()
DOWNLOADED_TEST_SERVER_DIR = TEST_SERVER_DIR / "downloaded"


def listen_port(platform: str) -> int:
    """The port the test server for the given platform key listens on."""
    if platform.startswith("dotnet"):
        return 5555
    return 5173 if platform == "js" else 8080


# A React Native test server serves nothing: the app connects back to the pytest
# WebSocket router on this port of the host instead.
REACT_NATIVE_ROUTER_PORT = 8765


class TestServer(ABC):
    """
    An abstract base class for managing Couchbase Lite test servers on various platforms.

    Methods:
        initialize(cls) -> None:
            Initialize the test server registry by importing platform-specific modules.

        register(cls, name: str) -> Callable[[Type[TestServer]], Type[TestServer]]:
            Register a test server subclass with a given name.

        create(cls, name: str, version: str) -> TestServer:
            Create an instance of a registered test server subclass.

        version(self) -> str:
            Get the version of the test server.

        platform(self) -> str:
            Get the platform of the test server.

        latestbuilds_path(self) -> str:
            Get the path for the latest builds of the test server.

        build(self) -> None:
            Build the test server.

        download(self) -> None:
            Download the test server package from the latestbuilds server.

        compress_package(self) -> str:
            Compress the test server package.

        uncompress_package(self, path: Path) -> None:
            Uncompress the test server package.

        create_bridge(self) -> PlatformBridge:
            Create a platform bridge for the test server.
    """

    __registry: ClassVar[dict[str, type[TestServer]]] = {}
    __initialized: ClassVar[bool] = False
    __version_filename: Final[str] = ".version"
    __build_no_cache: ClassVar[dict[str, dict[str, str]]] = {}

    def __init__(self, version: str) -> None:
        if self.product not in self.__build_no_cache:
            self.__build_no_cache[self.product] = {}

        self.__version = self.__normalize_version(version)
        self._downloaded = False

    def __normalize_version(self, version: str) -> str:
        if "-" in version:
            if version.split("-")[1] == "0":
                return version.split("-")[0]

            return version

        click.secho(
            f"Version {version} does not contain a build number, looking up latest good build...",
            fg="yellow",
        )

        if version in self.__build_no_cache[self.product]:
            build_no = self.__build_no_cache[self.product][version]
            if build_no == "0":
                click.secho(f"Version {version} is a release version [CACHED]", fg="blue")
                return version

            click.secho(f"Found latest good build: {build_no} [CACHED]", fg="blue")
            return f"{version}-{build_no}"

        resp = requests.get(
            f"http://proget.build.couchbase.com:8080/api/get_version?product={self.product}&version={version}"
        )
        resp.raise_for_status()
        resp_body = resp.json()
        if resp_body["IsRelease"] is True:
            click.secho(
                f"Version {version} is a release version, no build number needed",
                fg="green",
            )
            self.__build_no_cache[self.product][version] = "0"
            return version

        build_no = resp_body["BuildNumber"]
        click.secho(f"Found latest good build: {build_no}", fg="green")
        self.__build_no_cache[self.product][version] = build_no
        return f"{version}-{build_no}"

    @classmethod
    def initialize(cls) -> None:
        """
        Initialize the test server registry by importing platform-specific modules.
        """
        # A direct import of one platform module also registers it, so a non-empty registry is not enough.
        if cls.__initialized:
            return

        platforms_path = SCRIPT_DIR / "test_server_platforms"
        for platform in platforms_path.iterdir():
            if platform.is_file() and platform.stem.endswith("_register") and platform.suffix == ".py":
                importlib.import_module(f"environment.aws.topology_setup.test_server_platforms.{platform.stem}")

        cls.__initialized = True

    @classmethod
    def register(cls, name: str) -> Callable[[type[TestServer]], type[TestServer]]:
        """
        Register a test server subclass with a given name.

        Args:
            name (str): The name to register the test server subclass with.

        Returns:
            Callable[[Type[TestServer]], Type[TestServer]]: A decorator function to register the subclass.
        """

        def decorator(subclass: type[TestServer]) -> type[TestServer]:
            cls.__registry[name] = subclass
            return subclass

        return decorator

    @classmethod
    def create(cls, name: str, version: str) -> TestServer:
        """
        Create an instance of a registered test server subclass.

        Args:
            name (str): The name of the registered test server subclass.
            version (str): The version of the test server.
            dataset_version (str): The dataset version to use when building.

        Returns:
            TestServer: An instance of the registered test server subclass.

        Raises:
            ValueError: If the test server type is unknown.
        """
        cls.initialize()

        if name not in cls.__registry:
            raise ValueError(f"Unknown test server type: {name}. Valid names {cls.__registry.keys()}")

        return cls.__registry[name](version)

    @property
    def version(self) -> str:
        """
        Get the version of the test server.

        Returns:
            str: The version of the test server.
        """
        return self.__version

    @property
    @abstractmethod
    def platform(self) -> str:
        """
        Get the platform of the test server.

        Returns:
            str: The platform of the test server.
        """

    @property
    @abstractmethod
    def product(self) -> str:
        """
        Get the product name of the test server (for use with gvr and latestbuidls)

        Returns:
            str: The product name of the test server.
        """

    @property
    @abstractmethod
    def latestbuilds_path(self) -> str:
        """
        Get the path for the latest builds of the test server.

        Returns:
            str: The path for the latest builds of the test server.
        """

    @property
    def is_release(self) -> bool:
        """
        Whether this test server's CBL version is a public release (no build number).
        """
        return "-" not in self.version

    @property
    def bare_version(self) -> str:
        """
        The CBL version with any build-number suffix stripped off.
        """
        return self.version.split("-", 1)[0]

    @property
    def build_number(self) -> str | None:
        """
        The CBL build number, or None if this is a release version.
        """
        if self.is_release:
            return None

        return self.version.split("-", 1)[1]

    @property
    def artifact_root(self) -> str:
        """
        Root path (under latestbuilds.service.couchbase.com) that this test server's
        build artifacts live under. Prerelease CBL builds are ephemeral CI output
        and live under 'latestbuilds'; release builds are uploaded to the permanent
        'releases/mobile' area instead.
        """
        return "releases/mobile" if self.is_release else "latestbuilds"

    def artifact_path(self, filename: str) -> str:
        """
        Build the {product}/{version}[/{build}]/{filename} path for a build
        artifact of this test server, omitting the build segment for release
        versions.

        Args:
            filename (str): The filename of the artifact.

        Returns:
            str: The artifact path, relative to `artifact_root`.
        """
        if self.is_release:
            return f"{self.product}/{self.bare_version}/{filename}"

        return f"{self.product}/{self.bare_version}/{self.build_number}/{filename}"

    @abstractmethod
    def build(self) -> None:
        """
        Build the test server.
        """

    def download(self) -> None:
        """
        Download the test server package from the latestbuilds server.

        A cached copy is reused only when the published artifact still matches it.
        Rebuilding a test server at the same version and build number overwrites the
        artifact in place, so the download path alone cannot tell a current copy from
        a stale one -- a node that fetched the old binary would otherwise keep running
        it forever, silently, however many times the server was rebuilt. The marker
        file therefore records the artifact's identity rather than merely its
        existence, and a mismatch re-downloads.

        Raises:
            FileNotFoundError: If the test server package is not found on the latestbuilds server.
        """
        url = f"https://latestbuilds.service.couchbase.com/builds/{self.artifact_root}/{self.latestbuilds_path}"
        header(f"Downloading {url}")
        download_dir = DOWNLOADED_TEST_SERVER_DIR / self.platform / self.version
        download_dir.mkdir(parents=True, exist_ok=True)
        marker = download_dir / ".downloaded"

        response = requests.head(url)
        if response.status_code == 404:
            raise FileNotFoundError(f"Test server not found at {url}")
        response.raise_for_status()

        # Blank when the server sends neither header, which forces a re-download
        # rather than trusting a copy whose freshness cannot be established.
        published = f"{response.headers.get('Last-Modified', '')}|{response.headers.get('Content-Length', '')}"
        if published.strip("|") and marker.exists() and marker.read_text() == published:
            click.secho("Already downloaded", fg="green")
            click.echo()
            self._downloaded = True
            return

        response = requests.get(url, stream=True)
        file_path = download_dir / Path(url).name
        download_progress_bar(response, file_path)
        self.uncompress_package(file_path)
        marker.write_text(published)
        self._downloaded = True

    @abstractmethod
    def compress_package(self) -> str:
        """
        Compress the test server package.

        Returns:
            str: The path to the compressed package.
        """

    @abstractmethod
    def uncompress_package(self, path: Path) -> None:
        """
        Uncompress the test server package.

        Args:
            path (Path): The path to the compressed package.
        """

    @abstractmethod
    def create_bridge(self, **kwargs: Any) -> PlatformBridge:
        """
        Create a platform bridge for the test server.

        .. warning::
            If self._downloaded is true your implementation must
            use the path DOWNLOADED_TEST_SERVER_DIR / self.platform / self.version
            to find the downloaded test server. Otherwise, it should
            use whatever path is appropriate for the output of the build system.

        Args:
            device_id (str | None): For a test server that connects back to the WebSocket
                router, the ID it must announce (see websocket_device_ids); None otherwise.

        Returns:
            PlatformBridge: The platform bridge for the test server.
        """

    def _check_downloaded(self, location: Path) -> bool:
        """
        Check if the C test server package is already downloaded.

        Args:
            location (Path): The path to the downloaded package.

        Returns:
            bool: True if the package is downloaded, False otherwise.
        """
        if (location / self.__version_filename).exists():
            with open(location / self.__version_filename) as f:
                saved_version = f.read().strip()
                return saved_version == self.version

        return False

    def _mark_downloaded(self, location: Path) -> None:
        """
        Mark the C test server package as downloaded.

        Args:
            location (Path): The path to the downloaded package.
            version (str): The version of the test server.
            build (int): The build number of the test server.
        """
        with open(location / self.__version_filename, "w") as f:
            f.write(self.version)


assert __name__ != "__main__", "This module is not meant to be run directly"
