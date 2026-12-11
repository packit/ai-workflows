"""Run the shared triage worker in OpenShift or local Compose."""

import asyncio
import os
import signal
import socket
from contextlib import suppress
from pathlib import Path

from temporalio.worker import Worker

from ymir.agents.temporal_worker import connect_worker_client
from ymir.agents.temporal_worker_pods import InClusterPodAPI, PodmanPodProvisioner
from ymir.agents.triage.client import CONTROL_QUEUE
from ymir.agents.triage.health import HEARTBEAT_INTERVAL_SECONDS, controller_heartbeat_path
from ymir.agents.triage.package_coordination import configured_sibling_window
from ymir.agents.triage.provisioning import (
    TRIAGE_WORKER_POD,
    OpenShiftTriagePodProvisioner,
    configured_triage_analysis_timeout,
    configured_triage_provision_timeout,
)
from ymir.agents.triage.worker import create_triage_control_worker


def _openshift_pod_limit() -> int:
    setting = "YMIR_TRIAGE_MAX_ACTIVE_PODS"
    try:
        limit = int(os.getenv(setting, "6"))
    except ValueError as error:
        raise ValueError(f"{setting} must be a positive integer") from error
    if limit <= 0:
        raise ValueError(f"{setting} must be a positive integer")
    return limit


async def _heartbeat_until_stopped(worker: Worker, stop: asyncio.Event, heartbeat: Path) -> None:
    """Refresh health on the same event loop as the Temporal worker."""
    try:
        while not stop.is_set():
            if worker.is_shutdown:
                raise RuntimeError("Temporal triage controller worker stopped")
            # The SDK validates the worker asynchronously after __aenter__.
            if worker.is_running:
                heartbeat.touch()
            with suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=HEARTBEAT_INTERVAL_SECONDS)
    finally:
        heartbeat.unlink(missing_ok=True)


async def main() -> None:
    heartbeat = controller_heartbeat_path()
    heartbeat.unlink(missing_ok=True)
    configured_triage_provision_timeout()
    configured_triage_analysis_timeout()
    configured_sibling_window()
    address = os.environ["TEMPORAL_ADDRESS"]
    queue = os.getenv("TEMPORAL_TRIAGE_CONTROL_QUEUE", CONTROL_QUEUE)
    client = await connect_worker_client(
        address, os.getenv("TEMPORAL_NAMESPACE", "default"), shared_workstream=True
    )
    if os.getenv("YMIR_PODMAN_URL"):
        provisioner = await PodmanPodProvisioner.from_compose(
            socket.gethostname(), address, client.namespace, TRIAGE_WORKER_POD
        )
        for entry in provisioner.gateway["Config"]["Env"]:
            key, _, value = entry.partition("=")
            if key in {"JIRA_URL", "JIRA_EMAIL", "JIRA_TOKEN"} and value:
                os.environ.setdefault(key, value)
    else:
        namespace = Path("/var/run/secrets/kubernetes.io/serviceaccount/namespace").read_text().strip()
        provisioner = OpenShiftTriagePodProvisioner(
            namespace,
            Path(__file__).resolve().parents[3] / "temporal-worker-pod.yml",
            address,
            client.namespace,
            TRIAGE_WORKER_POD,
            api=InClusterPodAPI(namespace),
            max_active_pods=_openshift_pod_limit(),
        )

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    try:
        async with create_triage_control_worker(client, queue, provisioner) as worker:
            await _heartbeat_until_stopped(worker, stop, heartbeat)
    finally:
        if isinstance(provisioner, PodmanPodProvisioner):
            await provisioner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
