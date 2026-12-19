import pytest

from environment.aws.topology_setup.setup_topology import (
    connects_back_natively,
    connects_back_over_websocket,
    websocket_device_ids,
)


def test_device_ids_count_only_websocket_test_servers() -> None:
    assert websocket_device_ids(["js", "c_macos", "reactnative_ios"]) == ["ws0", None, "ws1"]


def test_no_device_ids_without_websocket_test_servers() -> None:
    assert websocket_device_ids(["c_macos", "swift_ios"]) == [None, None]


@pytest.mark.parametrize(
    ("platform", "over_websocket", "natively"),
    [
        ("js", True, False),
        ("reactnative_android", True, True),
        ("reactnative_ios", True, True),
        ("swift_ios", False, False),
        ("c_macos", False, False),
    ],
)
def test_how_each_platform_connects(platform: str, over_websocket: bool, natively: bool) -> None:
    assert connects_back_over_websocket(platform) == over_websocket
    assert connects_back_natively(platform) == natively
