"""Pod configuration and Temporal activity names for triage."""

import asyncio
import logging
import os
from datetime import timedelta

from aiohttp import ClientError
from temporalio import activity
from temporalio.exceptions import TemporalError

from ymir.agents.temporal_worker_pods import (
    ContainerCommandError,
    OpenShiftPodProvisioner,
    PodmanPodProvisioner,
    PodProvisioner,
    WorkerPod,
    WorkerPodActivities,
    WorkerPodConfig,
    _pod_capacity_unavailable,
)
from ymir.agents.triage.admission import (
    CREATE_ATTEMPT_TIMEOUT_SECONDS,
    AdmissionAttempt,
    AdmissionDecision,
    AdmissionResult,
    TriagePodAdmissionClient,
)

TRIAGE_PROVISION_TIMEOUT = timedelta(hours=3)
TRIAGE_ANALYSIS_TIMEOUT = timedelta(minutes=43)
TRIAGE_POD_DEADLINE_BUFFER = timedelta(minutes=7)
logger = logging.getLogger(__name__)


def read_positive_seconds(setting: str, default: timedelta) -> timedelta:
    """Read a positive duration in seconds from the environment."""
    try:
        seconds = int(os.getenv(setting, str(int(default.total_seconds()))))
        if seconds > 0:
            return timedelta(seconds=seconds)
    except (ValueError, OverflowError):
        pass
    raise ValueError(f"{setting} must be a positive integer number of seconds")


def configured_triage_provision_timeout() -> timedelta:
    return read_positive_seconds("YMIR_TRIAGE_PROVISION_TIMEOUT_SECONDS", TRIAGE_PROVISION_TIMEOUT)


def configured_triage_analysis_timeout() -> timedelta:
    return read_positive_seconds("YMIR_TRIAGE_ANALYSIS_TIMEOUT_SECONDS", TRIAGE_ANALYSIS_TIMEOUT)


TRIAGE_WORKER_POD = WorkerPodConfig(
    workflow="triage",
    module="ymir.agents.triage.worker",
    image="beeai-agent:c10s",
    jira_issue_env="YMIR_TRIAGE_ISSUE",
    deadline_seconds=int(
        (TRIAGE_PROVISION_TIMEOUT + TRIAGE_ANALYSIS_TIMEOUT + TRIAGE_POD_DEADLINE_BUFFER).total_seconds()
    ),
)


class OpenShiftTriagePodProvisioner(OpenShiftPodProvisioner):
    def manifest(self, pod: WorkerPod) -> dict:
        manifest = super().manifest(pod)
        spec = manifest["spec"]
        worker = next(container for container in spec["containers"] if container["name"] == "worker")
        worker["env"].append({"name": "SUSTAINING", "value": str(pod.sustaining).lower()})
        if pod.sustaining:
            manifest["metadata"]["labels"]["billing-bucket"] = "sustaining"
            worker["envFrom"].extend(
                {"configMapRef": {"name": name}} for name in ("agents-env-sustaining", "chat-env-sustaining")
            )
            vertex_mount = next(mount for mount in worker["volumeMounts"] if mount["name"] == "vertex-key")
            vertex_mount.update(
                mountPath="/etc/secrets/jotnar-vertex-sustaining.json",
                subPath="jotnar-vertex-sustaining.json",
            )
            vertex_volume = next(volume for volume in spec["volumes"] if volume["name"] == "vertex-key")
            vertex_volume["secret"]["secretName"] = "vertex-key-sustaining"  # pragma: allowlist secret
        return manifest


class TriagePodActivities(WorkerPodActivities):
    def __init__(self, provisioner: PodProvisioner, admission: TriagePodAdmissionClient):
        super().__init__(provisioner)
        self.admission = admission

    # Keep the names recorded in existing Temporal histories.
    @activity.defn(name="provision_triage_pod")
    async def provision_pod(self, pod: WorkerPod) -> None:
        activity.heartbeat()
        info = activity.info()
        attempt_id = f"{info.workflow_run_id}/{info.activity_id}/{info.attempt}"
        decision = await self.admission.acquire(AdmissionAttempt(pod.name, attempt_id, pod.priority))
        if decision == AdmissionDecision.WAIT:
            raise _pod_capacity_unavailable("Waiting for a turn to provision a triage pod")
        activity.heartbeat()
        if decision == AdmissionDecision.CREATE:
            await self._create_admitted_pod(pod, attempt_id)
        activity.heartbeat()
        await self._wait_until_ready(pod)

    async def _create_admitted_pod(self, pod: WorkerPod, attempt_id: str) -> None:
        created = False
        release_claim = True
        openshift = isinstance(self.provisioner, OpenShiftPodProvisioner)
        try:
            if isinstance(self.provisioner, PodmanPodProvisioner):
                await self.provisioner.create(pod, wait_for_capacity=False)
            elif openshift:
                # Bound the inspect/count/create sequence below the admission
                # claim's lifetime. Readiness is polled after releasing it.
                async with asyncio.timeout(CREATE_ATTEMPT_TIMEOUT_SECONDS):
                    await self.provisioner.create(pod)
            else:
                await self.provisioner.create(pod)
            created = True
        except (TimeoutError, ClientError, ContainerCommandError, asyncio.CancelledError):
            # OpenShift could still be processing a create whose response was
            # lost. Give it the rest of the claim lifetime before another count.
            release_claim = not openshift
            raise
        finally:
            if release_claim:
                try:
                    await self.admission.finish(AdmissionResult(pod.name, attempt_id, created))
                except TemporalError:
                    logger.warning(
                        "Could not release the triage creation claim for %s", pod.name, exc_info=True
                    )

    @activity.defn(name="watch_triage_pod")
    async def watch_pod(self, pod: WorkerPod) -> None:
        await super().watch_pod(pod)

    @activity.defn(name="delete_triage_pod")
    async def delete_pod(self, pod: WorkerPod) -> None:
        try:
            await self.admission.cancel(pod.name)
        except TemporalError:
            logger.warning("Could not cancel triage admission for %s", pod.name, exc_info=True)
        await super().delete_pod(pod)
