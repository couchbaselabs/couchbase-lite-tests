"""Calls to the local docker CLI, for backend nodes that run as containers on this machine."""

import asyncio
from pathlib import Path

from cbltest.api.error import CblTestError


async def container_with_ip(ip: str) -> str | None:
    """
    Returns the name of the running container that has the given IP address on one of its networks, or None if no
    container has the address.

    :raises CblTestError: If the docker CLI is missing or fails
    """
    names = (await _docker("ps", "--format", "{{.Names}}")).split()
    if not names:
        return None
    # One line per container: its name, then the address on each of its networks.
    addresses = await _docker(
        "inspect", "--format", "{{.Name}}{{range .NetworkSettings.Networks}} {{.IPAddress}}{{end}}", *names
    )
    for line in addresses.splitlines():
        name, *ips = line.split()
        if ip in ips:
            return name.removeprefix("/")
    return None


async def run_in(container: str, command: list[str]) -> None:
    """
    Runs a command inside a container. This waits as long as the command runs, so a command that could hang needs its
    own limit, such as the timeout command.

    :raises CblTestError: If the command exits non-zero, with its stdout and stderr in the order it wrote them
    """
    await _docker("exec", container, *command)


async def copy_from(container: str, source: str, destination: Path) -> None:
    """
    Copies a file out of a container. docker cp streams it to disk.

    :raises CblTestError: If the file cannot be copied
    """
    await _docker("cp", f"{container}:{source}", str(destination))


async def _docker(*args: str) -> str:
    """
    Runs the docker CLI and returns its stdout and stderr together, in the order it wrote them.

    :raises CblTestError: If the docker CLI is missing or exits non-zero
    """
    try:
        process = await asyncio.create_subprocess_exec(
            "docker", *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
        )
    except FileNotFoundError:
        raise CblTestError("no docker CLI on PATH") from None
    output, _ = await process.communicate()
    if process.returncode:
        raise CblTestError(f"docker {' '.join(args)} exited {process.returncode}: {output.decode(errors='replace')}")
    return output.decode()
