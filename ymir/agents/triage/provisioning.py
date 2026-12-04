"""Pod configuration and Temporal activity names for triage."""

from datetime import timedelta

from temporalio import activity

from ymir.agents.temporal_worker_pods import (
    OpenShiftPodProvisioner,
    WorkerPod,
    WorkerPodActivities,
    WorkerPodConfig,
)

TRIAGE_PROVISION_TIMEOUT = timedelta(hours=3)

TRIAGE_WORKER_POD = WorkerPodConfig(
    workflow="triage",
    module="ymir.agents.triage.worker",
    image="beeai-agent:c10s",
    jira_issue_env="YMIR_TRIAGE_ISSUE",
    deadline_seconds=int((TRIAGE_PROVISION_TIMEOUT + timedelta(minutes=50)).total_seconds()),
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
    # Keep the names recorded in existing Temporal histories.
    @activity.defn(name="provision_triage_pod")
    async def provision_pod(self, pod: WorkerPod) -> None:
        await super().provision_pod(pod)

    @activity.defn(name="watch_triage_pod")
    async def watch_pod(self, pod: WorkerPod) -> None:
        await super().watch_pod(pod)

    @activity.defn(name="delete_triage_pod")
    async def delete_pod(self, pod: WorkerPod) -> None:
        await super().delete_pod(pod)
