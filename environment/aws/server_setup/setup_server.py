"""
This module sets up Couchbase Server on AWS EC2 instances. It includes functions for executing remote commands,
setting up individual nodes, and configuring the server topology.

Functions:
    remote_exec(ssh: paramiko.SSHClient, command: str, desc: str, fail_on_error: bool = True) -> None:
        Execute a remote command via SSH with a description and optional error handling.

    setup_node(hostname: str, pkey: paramiko.Ed25519Key, version: str, cluster: Optional[str] = None) -> None:
        Set up a Couchbase Server node on an EC2 instance.

    main(version: str, topology: TopologyConfig) -> None:
        Main function to set up the Couchbase Server topology.
"""

import subprocess
import tempfile
from pathlib import Path

import click
import paramiko

from environment.aws.common.docker import start_container
from environment.aws.common.io import (
    get_ec2_hostname,
    realtime_output,
    sftp_progress_bar,
    upload_shell2http_scripts,
)
from environment.aws.common.output import header
from environment.aws.common.ssh import connect_ssh
from environment.aws.common.versions import is_pinned_build
from environment.aws.download_tool import ToolName, download_tool, tool_path
from environment.aws.topology_setup.setup_topology import TopologyConfig

SCRIPT_DIR = Path(__file__).resolve().parent
current_ssh = ""

# Holds the Enterprise images of internal builds.  It is only reachable from the Couchbase network,
# so the EC2 instances cannot pull from it.
INTERNAL_IMAGE = "build-docker.couchbase.com/cb-vanilla/server"

# Outside the repo, so that a Jenkins workspace cleanup does not force another 1 GB download.
IMAGE_CACHE = Path.home() / ".cache" / "cbl-tdk"


def server_image(version: str) -> str:
    """The Docker image of a Couchbase Server release ("8.0.5") or internal build ("8.5.0-1624")."""
    if is_pinned_build(version):
        return f"{INTERNAL_IMAGE}:{version}"

    return f"couchbase/server:enterprise-{version}"


def pull_internal_image(version: str) -> Path:
    """
    Pull the image of an internal build to this machine, for `load_image` to copy to the nodes.
    An image that is already in `IMAGE_CACHE` is not pulled again.

    Args:
        version (str): The internal build, e.g. "8.5.0-1624".

    Returns:
        Path: The image archive.
    """
    image = server_image(version)
    archive = IMAGE_CACHE / f"couchbase-server-{version}.tar"
    header(f"Pulling {image}")
    if archive.exists():
        click.secho(f"\t...already in {archive}", fg="green")
        return archive

    download_tool(ToolName.Crane)
    IMAGE_CACHE.mkdir(parents=True, exist_ok=True)
    # Pull next to the archive and rename, so that an interrupted pull never looks complete
    with tempfile.TemporaryDirectory(dir=IMAGE_CACHE) as tmpdir:
        partial = Path(tmpdir) / archive.name
        # The Couchbase Server instances in main.tf are arm64
        subprocess.run([tool_path(ToolName.Crane), "pull", "--platform", "linux/arm64", image, partial], check=True)
        partial.replace(archive)
    return archive


def load_image(hostname: str, pkey: paramiko.Ed25519Key, archive: Path) -> None:
    """
    Copy an image archive to a node and load it into Docker there.

    Args:
        hostname (str): The hostname or IP address of the EC2 instance.
        pkey (paramiko.Ed25519Key): The private key for SSH access.
        archive (Path): The image archive to load.
    """
    remote_path = f"/home/ec2-user/{archive.name}"
    with connect_ssh(hostname, pkey) as ssh:
        with ssh.open_sftp() as sftp:
            sftp_progress_bar(sftp, archive, remote_path)
        remote_exec(ssh, f"docker load -i {remote_path} && rm {remote_path}", f"Loading {archive.name}")


def remote_exec(ssh: paramiko.SSHClient, command: str, desc: str, fail_on_error: bool = True) -> None:
    """
    Execute a remote command via SSH with a description and optional error handling.

    Args:
        ssh (paramiko.SSHClient): The SSH client.
        command (str): The command to execute.
        desc (str): A description of the command.
        fail_on_error (bool): Whether to raise an exception if the command fails.

    Raises:
        Exception: If the command fails and fail_on_error is True.
    """
    header(desc)

    _, stdout, stderr = ssh.exec_command(command)
    realtime_output(stdout)

    exit_status = stdout.channel.recv_exit_status()
    if fail_on_error and exit_status != 0:
        click.secho(stderr.read().decode(), fg="red")
        raise Exception(f"Command '{command}' failed with exit status {exit_status}")

    header("Done!")
    click.echo()


def remote_exec_bg(ssh: paramiko.SSHClient, command: str, desc: str) -> None:
    """
    Execute a remote command in background via SSH.

    Args:
        ssh (paramiko.SSHClient): The SSH client.
        command (str): The command to execute.
        desc (str): A description of the command.
    """
    header(desc)
    ssh.exec_command(command, get_pty=False)
    header("Done!")
    click.echo()


def setup_node(
    hostname: str,
    pkey: paramiko.Ed25519Key,
    version: str,
    cluster: str | None = None,
    image_archive: Path | None = None,
) -> None:
    """
    Set up a Couchbase Server node on an EC2 instance.

    Args:
        hostname (str): The hostname or IP address of the EC2 instance.
        pkey (paramiko.Ed25519Key): The private key for SSH access.
        version (str): The version of Couchbase Server to install.
        cluster (Optional[str]): The cluster to join, if any.
        image_archive (Optional[Path]): The image to load on the node, if it cannot pull it itself.
    """
    header(f"Setting up server {hostname} with version {version}")
    ssh = connect_ssh(hostname, pkey)

    sftp = ssh.open_sftp()
    sftp_progress_bar(sftp, SCRIPT_DIR / "configure-node.sh", "/tmp/configure-node.sh")
    sftp_progress_bar(sftp, SCRIPT_DIR / "configure-system.sh", "/tmp/configure-system.sh")
    sftp_progress_bar(sftp, SCRIPT_DIR / "Caddyfile", "/home/ec2-user/Caddyfile")

    global current_ssh
    current_ssh = hostname

    remote_exec(
        ssh,
        "chmod +x /tmp/configure-node.sh && bash /tmp/configure-system.sh",
        "Setting up machine",
    )

    # Directory created by configure-system.sh
    upload_shell2http_scripts(sftp, SCRIPT_DIR)
    sftp.close()

    # Make shell2http scripts executable
    remote_exec(
        ssh,
        "chmod +x /home/ec2-user/shell2http/*.sh",
        "Making shell2http scripts executable",
    )

    remote_exec(ssh, "/home/ec2-user/caddy start", "Starting CBS log fileserver")
    remote_exec_bg(ssh, "bash /home/ec2-user/shell2http/start.sh", "Starting CBS management server")
    ssh.close()

    if image_archive is not None:
        load_image(hostname, pkey, image_archive)

    ec2_hostname = get_ec2_hostname(hostname)
    docker_args = [
        "--network",
        "host",
        "-v",
        "/tmp/configure-node.sh:/etc/service/couchbase-config/run",
        "-v",
        "/home/ec2-user/log:/opt/couchbase/var/lib/couchbase/logs",
        "-e",
        f"E2E_PUBLIC_HOSTNAME={hostname}",
    ]

    if cluster is not None:
        docker_args.extend(
            [
                "-e",
                f"E2E_PARENT_CLUSTER={cluster}",
            ]
        )
    start_container(
        "cbs-e2e",
        server_image(version),
        ec2_hostname,
        pkey,
        docker_args,
        replace_existing=True,
    )


def main(topology: TopologyConfig) -> None:
    """
    Set up the Couchbase Server topology on EC2 instances.

    Args:
        topology (TopologyConfig): The topology configuration.
    """

    if len(topology.clusters) == 0:
        return

    internal_builds = {cluster.version for cluster in topology.clusters if is_pinned_build(cluster.version)}
    archives = {version: pull_internal_image(version) for version in internal_builds}

    for cluster_config in topology.clusters:
        archive = archives.get(cluster_config.version)
        setup_node(
            cluster_config.public_hostnames[0],
            topology.ssh_key,
            cluster_config.version,
            image_archive=archive,
        )
        for server in cluster_config.public_hostnames[1:]:
            setup_node(
                server,
                topology.ssh_key,
                cluster_config.version,
                cluster_config.public_hostnames[0],  # Use public hostname for external access
                archive,
            )
