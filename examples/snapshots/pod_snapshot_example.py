#!/usr/bin/env -S uv run --script --quiet
# /// script
# requires-python = ">=3.12"
# dependencies = [
#   "idegym-api==0.13.1",
#   "idegym-client==0.13.1",
#   "idegym-common-utils==0.13.1",
#   "python-dotenv>=1.0.0",
# ]
# ///
"""
Example: snapshot a running IdeGYM server and restore a second server from that snapshot.

The script reads top to bottom as one scenario:

1. Register a client with the orchestrator.
2. Start server #1, run a command, and write a file.
3. Snapshot server #1, then stop it.
4. Start server #2 from that snapshot and check the file is already there.
5. Stop server #2 and deregister the client.

Pod snapshots are GKE-only. The orchestrator must be deployed with ``podSnapshot.enabled=true``
(see "Pod Snapshots" in website/docs/reference/remote_deployment.md), and the servers must run
under gVisor on a node type GKE can snapshot. See README.md next to this file.

Environment variables
---------------------
IDEGYM_ORCHESTRATOR_URL          - orchestrator URL (required)
IDEGYM_AUTH_USERNAME             - orchestrator basic-auth username (read by IdeGYMClient)
IDEGYM_AUTH_PASSWORD             - orchestrator basic-auth password (read by IdeGYMClient)
IDEGYM_NAMESPACE                 - Kubernetes namespace (default: idegym)
IDEGYM_SNAPSHOT_IMAGE            - server image (default: the released IdeGYM Debian server image)
IDEGYM_SNAPSHOT_MACHINE_FAMILY   - GKE machine family both servers run on (default: n2)

Every server the script starts is stopped on exit, including after a failure, Ctrl+C, or SIGTERM.
The snapshot itself is kept: the orchestrator has no endpoint to delete it, so it expires through
the chart's ``podSnapshot.retentionConfig``. The script prints how to delete it sooner.
"""

import os
from asyncio import current_task, get_running_loop, run
from contextlib import suppress
from signal import SIGTERM
from typing import Optional

from dotenv import load_dotenv
from idegym.api.orchestrator.servers import ServerReuseStrategy, SnapshotRef
from idegym.api.orchestrator.snapshots import CreateSnapshotResponse
from idegym.client.client import IdeGYMClient, ServerCloseAction
from idegym.client.operations.utils import PollingConfig
from idegym.utils.logging import get_logger

load_dotenv()
logger = get_logger(__name__)

ORCHESTRATOR_URL = os.getenv("IDEGYM_ORCHESTRATOR_URL")
NAMESPACE = os.getenv("IDEGYM_NAMESPACE", "idegym")
IMAGE = os.getenv(
    "IDEGYM_SNAPSHOT_IMAGE",
    "ghcr.io/jetbrains-research/idegym/server-debian-bookworm-20250520-slim:0.13.1",
)
# GKE cannot snapshot pods on E2 machine types, and a restore must land on the same machine series
# and CPU architecture as the snapshot. Pinning the machine family on both servers covers both
# rules. Any non-E2 family your cluster can provision works ("n2", "n2d", "c3", ...).
MACHINE_FAMILY = os.getenv("IDEGYM_SNAPSHOT_MACHINE_FAMILY", "n2")

FILE_PATH = "/tmp/hello.txt"
FILE_CONTENT = "Hello from IdeGYM!\n"

# A restore only works when the new server's configuration matches the snapshotted one exactly:
# same image, name, runtime class, root flag, resources, and node placement. Both servers therefore
# start from this one set of arguments.
SERVER_CONFIG = {
    "image_tag": IMAGE,
    "server_name": "pod-snapshot-example",
    "namespace": NAMESPACE,
    "runtime_class_name": "gvisor",
    "run_as_root": True,
    "resources": {
        "requests": {"cpu": "250m", "memory": "512Mi"},
        "limits": {"cpu": "500m", "memory": "1Gi"},
    },
    "node_selector": {"cloud.google.com/machine-family": MACHINE_FAMILY},
    "server_start_wait_timeout_in_seconds": 300,
    # STOP (not the default FINISH) deletes each server on exit, so nothing keeps running after the
    # script, and the restore below cannot be handed server #1 back through reuse.
    "close_action": ServerCloseAction.STOP,
}


def cancel_on_sigterm() -> None:
    """Turn SIGTERM into a cancellation of the current task, like Ctrl+C, so cleanup still runs."""
    task = current_task()
    # add_signal_handler is not available on Windows; Ctrl+C still cancels there.
    with suppress(NotImplementedError):
        get_running_loop().add_signal_handler(SIGTERM, task.cancel)


async def read_file(server) -> str:
    result = await server.execute_bash(script=f"cat {FILE_PATH}", command_timeout=30.0)
    if result.exit_code != 0:
        raise RuntimeError(f"cat {FILE_PATH} failed: {result.stderr}")
    return result.stdout


async def main() -> None:
    if not ORCHESTRATOR_URL:
        raise SystemExit("Set IDEGYM_ORCHESTRATOR_URL to your orchestrator's URL (see README.md).")
    cancel_on_sigterm()

    snapshot: Optional[CreateSnapshotResponse] = None
    try:
        # Credentials come from IDEGYM_AUTH_USERNAME / IDEGYM_AUTH_PASSWORD. Leaving the client
        # context deregisters it, which also stops any server it still owns: a backstop for a run
        # interrupted while a server was still starting.
        async with IdeGYMClient(
            orchestrator_url=ORCHESTRATOR_URL,
            name="pod-snapshot-example-client",
            namespace=NAMESPACE,
        ) as client:
            # ---- Server #1: do some work, then snapshot it ------------------------------------
            async with client.with_server(**SERVER_CONFIG) as server:
                logger.info(f"[server #1] started (id={server.server_id})")

                result = await server.execute_bash(script="uname -a && whoami && pwd", command_timeout=30.0)
                if result.exit_code != 0:
                    raise RuntimeError(f"[server #1] command failed: {result.stderr}")
                logger.info(f"[server #1] {result.stdout.strip()}")

                await server.create_file(file_path=FILE_PATH, content=FILE_CONTENT)
                logger.info(f"[server #1] wrote {FILE_PATH}")

                # The orchestrator waits for GKE to finish the checkpoint, which can take longer
                # than the client's default 60-second polling budget. A failure raises.
                snapshot = await server.snapshot(
                    polling_config=PollingConfig(wait_timeout_in_sec=300, poll_interval_in_sec=2)
                )
                logger.info(f"[server #1] snapshot taken: id={snapshot.snapshot_id} tag={snapshot.snapshot_tag}")
            logger.info("[server #1] stopped")

            # ---- Server #2: restore from the snapshot -----------------------------------------
            # NONE skips reuse, so a fresh pod is always created from the snapshot.
            async with client.with_server(
                **SERVER_CONFIG,
                snapshot=SnapshotRef(id=snapshot.snapshot_id, tag=snapshot.snapshot_tag),
                reuse_strategy=ServerReuseStrategy.NONE,
            ) as server:
                logger.info(f"[server #2] started from snapshot (id={server.server_id})")

                # Nothing wrote this file on server #2; it is there because the pod came back from
                # the checkpoint of server #1 rather than from the image.
                content = await read_file(server)
                if content != FILE_CONTENT:
                    raise RuntimeError(f"[server #2] does not carry the snapshotted state: {content!r}")
                logger.info(f"[server #2] read back {content!r}")
            logger.info("[server #2] stopped")

        logger.info("Example completed successfully!")
    finally:
        if snapshot is not None and snapshot.snapshot_tag:
            logger.info(
                "The snapshot is kept until the chart's podSnapshot.retentionConfig expires it. "
                f"To delete it now: kubectl delete podsnapshots.podsnapshot.gke.io {snapshot.snapshot_tag} -n {NAMESPACE}"
            )


if __name__ == "__main__":
    run(main())
