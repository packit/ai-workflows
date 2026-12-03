"""Pod configuration and Temporal activity names for triage."""

from datetime import timedelta

from temporalio import activity

from ymir.agents.temporal_worker_pods import WorkerPod, WorkerPodActivities, WorkerPodConfig

TRIAGE_OPENSHIFT_POD_LIMIT = 4
TRIAGE_PROVISION_TIMEOUT = timedelta(hours=3)

TRIAGE_WORKER_POD = WorkerPodConfig(
    workflow="triage",
    module="ymir.agents.triage.worker",
    image="beeai-agent:c10s",
    jira_issue_env="YMIR_TRIAGE_ISSUE",
    deadline_seconds=int((TRIAGE_PROVISION_TIMEOUT + timedelta(minutes=50)).total_seconds()),
)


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
