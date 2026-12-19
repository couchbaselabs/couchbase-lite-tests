"""
Registers the React Native test servers (reactnative_android, reactnative_ios).

A React Native test server is an app that dials out. The AndroidBridge or iOSBridge
installs and launches it with two launch arguments: deviceID ("ws<N>", its position
among the WebSocket test servers) and wsURL (ws://<host-ip>:8765, the pytest
WebSocket router). The app connects to the router and retries until the router
answers. The generic bridges only pass the launch arguments and restart the app.
"""

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import click
import netifaces

from environment.aws.common.io import unzip_directory, zip_directory
from environment.aws.common.output import header
from environment.aws.topology_setup.test_server import (
    DOWNLOADED_TEST_SERVER_DIR,
    REACT_NATIVE_ROUTER_PORT,
    TEST_SERVER_DIR,
    TestServer,
)
from environment.aws.topology_setup.test_server_platforms.android_bridge import AndroidBridge
from environment.aws.topology_setup.test_server_platforms.ios_bridge import iOSBridge
from environment.aws.topology_setup.test_server_platforms.platform_bridge import (
    PlatformBridge,
)

RN_TEST_SERVER_DIR = TEST_SERVER_DIR / "reactnative"
ZIP_FOLDER_NAME = "compressed"
ZIP_DIR = RN_TEST_SERVER_DIR / ZIP_FOLDER_NAME

APP_BUNDLE_ID = "com.cbltestserver"


def _host_ws_url() -> str:
    """The URL of the pytest WebSocket router as a device on the host's network sees it:
    the first non-loopback, non-link-local IPv4 address of this machine.

    This takes the first such interface that netifaces lists, which is the LAN address on
    the lab hosts today. If a Docker bridge (docker0, br-*), a VPN or other tunnel (utun*,
    tun*, wg*) or a second network card comes first, the device gets an address it cannot
    reach: the app never connects, and the router gives up with "No connection from
    ws://localhost:8765/ws<N>". If that starts happening, compare the address logged here
    with the host's LAN address, and pick the interface that holds the default route
    (netifaces.gateways()) instead.
    """
    for iface in netifaces.interfaces():
        if iface == "lo" or iface.startswith("lo"):
            continue
        addrs = netifaces.ifaddresses(iface)
        if netifaces.AF_INET in addrs:
            ip = addrs[netifaces.AF_INET][0].get("addr", "")
            if ip and not ip.startswith("169.254") and not ip.startswith("127."):
                url = f"ws://{ip}:{REACT_NATIVE_ROUTER_PORT}"
                click.echo(f"React Native devices will dial the WebSocket router at {url} (interface {iface})")
                return url

    raise RuntimeError("Cannot determine a host IP address that the test device can reach")


# ---------------------------------------------------------------------------
# Test Server classes
# ---------------------------------------------------------------------------


class _ReactNativeTestServerBase(TestServer):
    """Shared logic for React Native test servers on both platforms."""

    def __init__(self, version: str) -> None:
        super().__init__(version)

    @property
    def product(self) -> str:
        return "couchbase-lite-react-native"

    def _prepare_npm(self) -> None:
        """Pin the cbl-reactnative dependency to the ProGet build for this version.

        package.json ships with a default version of @couchbase/couchbase-lite-react-native.
        This method overwrites that entry with the exact build version
        (e.g. 1.1.1-3) so that ``npm install`` fetches the correct artifact
        from the ProGet cbl-npm feed.
        """
        pkg_path = RN_TEST_SERVER_DIR / "package.json"
        with open(pkg_path) as f:
            pkg = json.load(f)
        pkg["dependencies"]["cbl-reactnative"] = f"npm:@couchbase/couchbase-lite-react-native@{self.version}"
        with open(pkg_path, "w") as f:
            json.dump(pkg, f, indent=2)
            f.write("\n")


@TestServer.register("reactnative_android")
class ReactNativeAndroidTestServer(_ReactNativeTestServerBase):
    def __init__(self, version: str) -> None:
        super().__init__(version)

    @property
    def platform(self) -> str:
        return "reactnative_android"

    @property
    def latestbuilds_path(self) -> str:
        return self.artifact_path("testserver_android.apk")

    def build(self) -> None:
        """Build the release APK; npm install also bundles the datasets (package.json postinstall)."""
        header(f"Building React Native Android test server {self.version}")
        self._prepare_npm()
        subprocess.run(["npm", "install"], check=True, cwd=RN_TEST_SERVER_DIR)
        subprocess.run(
            ["./gradlew", "assembleRelease"],
            check=True,
            cwd=RN_TEST_SERVER_DIR / "android",
        )

    def compress_package(self) -> str:
        """Copy the release APK into the upload folder as testserver_android.apk."""
        header("Compressing React Native Android test server")
        apk_path = RN_TEST_SERVER_DIR / "android" / "app" / "build" / "outputs" / "apk" / "release" / "app-release.apk"
        ZIP_DIR.mkdir(parents=True, exist_ok=True)
        dest = ZIP_DIR / "testserver_android.apk"
        shutil.copy(apk_path, dest)
        return str(dest)

    def uncompress_package(self, path: Path) -> None:
        """Nothing to do: the APK is downloaded as is."""
        click.secho("No uncompressing needed for Android APK", fg="yellow")

    def create_bridge(self, **kwargs: Any) -> PlatformBridge:
        """An AndroidBridge that launches the app with its device ID and the router URL."""
        if self._downloaded:
            apk_path = DOWNLOADED_TEST_SERVER_DIR / self.platform / self.version / "testserver_android.apk"
        else:
            apk_path = (
                RN_TEST_SERVER_DIR / "android" / "app" / "build" / "outputs" / "apk" / "release" / "app-release.apk"
            )
        # The app connects back to the pytest WebSocket router with these launch arguments.
        device_id = kwargs.get("device_id")
        launch_extras = {"deviceID": device_id, "wsURL": _host_ws_url()} if device_id else None
        return AndroidBridge(
            str(apk_path),
            APP_BUNDLE_ID,
            needs_permissions=False,
            launch_extras=launch_extras,
            restart_on_run=True,
        )


@TestServer.register("reactnative_ios")
class ReactNativeIOSTestServer(_ReactNativeTestServerBase):
    def __init__(self, version: str) -> None:
        super().__init__(version)

    @property
    def platform(self) -> str:
        return "reactnative_ios"

    @property
    def latestbuilds_path(self) -> str:
        return self.artifact_path("testserver_ios.zip")

    @staticmethod
    def _find_pod() -> str:
        """The `pod` executable. CocoaPods must already be installed on the build machine."""
        pod = shutil.which("pod")
        if pod:
            return pod

        raise RuntimeError(
            "CocoaPods (pod) is not installed on this build machine; install it once (brew install cocoapods)"
        )

    @staticmethod
    def _find_node() -> str:
        """The `node` executable. npm install has just run from this PATH, and npm runs on node, so node is on it."""
        node = shutil.which("node")
        if node:
            return node

        raise RuntimeError("node is not on PATH, although npm install just ran; install Node.js 18 or later")

    def build(self) -> None:
        """Build the release app for a device; npm install also bundles the datasets (package.json postinstall)."""
        header(f"Building React Native iOS test server {self.version}")
        working = RN_TEST_SERVER_DIR
        self._prepare_npm()
        subprocess.run(["npm", "install"], check=True, cwd=working)

        # React Native's Xcode build phases (including the Hermes Replace
        # script) all resolve node via NODE_BINARY, which .xcode.env sets to
        # `$(command -v node)`. That fails in non-login CI shells where node
        # is not on PATH. Writing .xcode.env.local before pod install ensures
        # every subsequent phase — including pod install's node invocations —
        # uses the correct binary.
        node_binary = self._find_node()
        xcode_env_local = working / "ios" / ".xcode.env.local"
        xcode_env_local.write_text(f"export NODE_BINARY={node_binary}\n")

        pod_cmd = self._find_pod()
        subprocess.run([pod_cmd, "install"], check=True, cwd=working / "ios")

        # The Xcode "Bundle React Native code and images" phase expects a
        # pre-built ios/main.jsbundle. Generate it now before xcodebuild runs.
        # The generated src/datasetBundle.ts is a single multi-MB module (all
        # datasets plus base64 blobs inlined), so Metro's jest-worker blows the
        # default ~2 GB V8 old-space transforming it. Raise the heap for the
        # bundle run; NODE_OPTIONS propagates to Metro's worker children.
        rn_cli = working / "node_modules" / ".bin" / "react-native"
        bundle_env = os.environ.copy()
        bundle_env["NODE_OPTIONS"] = "--max-old-space-size=8192"
        subprocess.run(
            [
                node_binary,
                str(rn_cli),
                "bundle",
                "--platform",
                "ios",
                "--dev",
                "false",
                "--entry-file",
                "index.js",
                "--bundle-output",
                "ios/main.jsbundle",
                "--assets-dest",
                "ios",
            ],
            check=True,
            cwd=working,
            env=bundle_env,
        )

        xcode_env = os.environ.copy()
        xcode_env["LANG"] = "en_US.UTF-8"
        xcode_env["LC_ALL"] = "en_US.UTF-8"
        # Set NODE_BINARY explicitly so any build phase that reads it directly
        # (rather than via .xcode.env.local) also gets the right value.
        xcode_env["NODE_BINARY"] = node_binary
        xcode_env["PATH"] = f"{Path(node_binary).parent}{os.pathsep}{xcode_env.get('PATH', '')}"
        subprocess.run(
            [
                "xcodebuild",
                "-workspace",
                "CblTestServer.xcworkspace",
                "-scheme",
                "CblTestServer",
                "-sdk",
                "iphoneos",
                "-configuration",
                "Release",
                "-derivedDataPath",
                str(working / "ios" / "build"),
                "-allowProvisioningUpdates",
            ],
            check=True,
            cwd=working / "ios",
            env=xcode_env,
        )

    def compress_package(self) -> str:
        """Zip the release app into the upload folder as testserver_ios.zip."""
        header("Compressing React Native iOS test server")
        app_dir = RN_TEST_SERVER_DIR / "ios" / "build" / "Build" / "Products" / "Release-iphoneos" / "CblTestServer.app"
        ZIP_DIR.mkdir(parents=True, exist_ok=True)
        zip_path = ZIP_DIR / "testserver_ios.zip"
        zip_directory(app_dir, zip_path)
        return str(zip_path)

    def uncompress_package(self, path: Path) -> None:
        """Unzip the downloaded app next to the zip, then delete the zip."""
        unzip_directory(path, path.parent / "CblTestServer.app")
        path.unlink()

    def create_bridge(self, **kwargs: Any) -> PlatformBridge:
        """An iOSBridge that launches the app with its device ID and the router URL."""
        if self._downloaded:
            app_path = DOWNLOADED_TEST_SERVER_DIR / self.platform / self.version / "CblTestServer.app"
        else:
            app_path = (
                RN_TEST_SERVER_DIR / "ios" / "build" / "Build" / "Products" / "Release-iphoneos" / "CblTestServer.app"
            )
        # The app connects back to the pytest WebSocket router with these launch arguments.
        device_id = kwargs.get("device_id")
        launch_args = ["-deviceID", device_id, "-wsURL", _host_ws_url()] if device_id else []
        return iOSBridge(str(app_path), APP_BUNDLE_ID, launch_args=launch_args, restart_on_run=True)
