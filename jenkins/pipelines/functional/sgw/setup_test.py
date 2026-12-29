#!/usr/bin/env python3

import os
import sys
from io import TextIOWrapper
from pathlib import Path

import click

SCRIPT_DIR = Path(os.path.dirname(os.path.realpath(__file__)))

if __name__ == "__main__":
    sys.path.append(str(SCRIPT_DIR.parents[3]))
    if isinstance(sys.stdout, TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8")

from jenkins.pipelines.shared.setup_test import VersionType, setup_test


@click.command()
@click.argument("cbl_versions", type=VersionType())
@click.argument("sgw_versions", type=VersionType())
@click.option("--es-version", default=None, help="Edge Server version (omit for the latest release)")
@click.option(
    "--cbs-version",
    default=None,
    help="Couchbase Server version, e.g. 8.0.5 or prerelease build 8.5.0-1624 (omit for the latest release)",
)
def cli_entry(
    cbl_versions: list[str],
    sgw_versions: list[str],
    es_version: str | None,
    cbs_version: str | None,
) -> None:
    """CBL_VERSIONS and SGW_VERSIONS are comma-separated version lists, e.g. "4.0.0,4.1.0".

    A single value is also accepted, e.g. "4.0.0".
    """
    setup_test(
        cbl_versions,
        sgw_versions,
        SCRIPT_DIR / "topology.json",
        SCRIPT_DIR / "config.json",
        "sgw",
        couchbase_version=cbs_version,
        es_version=es_version,
    )


if __name__ == "__main__":
    cli_entry()
