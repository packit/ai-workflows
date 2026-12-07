"""Configure the control and analysis workers for Temporal triage."""

import asyncio
import os
import shutil
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path

from pydantic_ai.models import Model
from temporalio.client import Client
from temporalio.worker import Worker
from temporalio.worker.workflow_sandbox import SandboxedWorkflowRunner, SandboxRestrictions

from ymir.agents.temporal_worker import serve_worker_pod
from ymir.agents.temporal_worker_pods import PodProvisioner
from ymir.agents.triage import analysis
from ymir.agents.triage.admission import TriagePodAdmissionClient, TriagePodAdmissionWorkflow
from ymir.agents.triage.ingress import INGRESS_ACTIVITIES, TriageIngressWorkflow
from ymir.agents.triage.package_coordination import (
    PackageStreamActivities,
    PackageStreamWorkflow,
    clear_released_triage_label,
    plan_package_stream,
    plan_package_stream_after_sibling_window,
    release_coordinated_triage,
)
from ymir.agents.triage.provisioning import TriagePodActivities
from ymir.agents.triage.publication import PUBLICATION_ACTIVITIES, TriageRequestReceiptWorkflow
from ymir.agents.triage.pydantic_agent import configured_model
from ymir.agents.utils import resolve_chat_model_override
from ymir.common.mock_repos import cleanup_mock_gitconfig, load_all_fixture_configs, setup_mock_repos

CONTROL_WORKFLOWS = [
    TriageRequestReceiptWorkflow,
    TriageIngressWorkflow,
    PackageStreamWorkflow,
    TriagePodAdmissionWorkflow,
]


def _control_activities(client: Client, queue: str):
    coordination = PackageStreamActivities(client, queue)
    return [
        *INGRESS_ACTIVITIES,
        plan_package_stream,
        plan_package_stream_after_sibling_window,
        release_coordinated_triage,
        clear_released_triage_label,
        coordination.submit_package_coordination,
        coordination.submit_sibling_triage,
    ]


def create_triage_control_worker(client: Client, queue: str, provisioner: PodProvisioner) -> Worker:
    pods = TriagePodActivities(provisioner, TriagePodAdmissionClient(client, queue))
    return Worker(
        client,
        task_queue=queue,
        workflows=CONTROL_WORKFLOWS,
        activities=[*_control_activities(client, queue), pods.provision_pod, pods.watch_pod, pods.delete_pod],
        max_heartbeat_throttle_interval=timedelta(seconds=6),
        workflow_runner=SandboxedWorkflowRunner(
            restrictions=SandboxRestrictions.default.with_passthrough_modules(
                *(definition.__module__ for definition in CONTROL_WORKFLOWS)
            )
        ),
    )


async def create_analysis_worker(
    client: Client,
    task_queue: str,
    model: Model,
    *,
    gateway_connection_attempts: int = 1,
) -> Worker:
    plugins = await analysis.configure_triage_agents(model, gateway_connection_attempts)
    activities = [
        analysis.read_eligibility,
        analysis.prepare_publication_analysis,
        analysis.normalize_version,
        analysis.read_rebase_author,
        analysis.resolve_target,
        analysis.prepare_applicability,
        analysis.cleanup_applicability,
        analysis.verify_existing_build,
        analysis.verify_rebuild,
        *PUBLICATION_ACTIVITIES,
    ]
    return Worker(
        client,
        task_queue=task_queue,
        workflows=[analysis.TriageAnalysisWorkflow],
        activities=activities,
        plugins=plugins,
        workflow_runner=SandboxedWorkflowRunner(
            restrictions=SandboxRestrictions.default.with_passthrough_modules(analysis.__name__)
        ),
    )


@asynccontextmanager
async def start_triage_worker(workspace: Path, client: Client, task_queue: str):
    issue = os.environ["YMIR_TRIAGE_ISSUE"]
    mock_repos_dir = os.getenv("MOCK_REPOS_DIR")
    if mock_repos_dir and (
        os.getenv("MOCK_JIRA", "").lower() == "true" and os.getenv("DRY_RUN", "").lower() == "true"
    ):
        clones = workspace / "mock-repos"
        prepared = clones / ".prepared"
        if prepared.exists():
            os.environ["MOCK_BLOCKED_URLS"] = prepared.read_text()
        else:
            shutil.rmtree(clones, ignore_errors=True)
            clones.mkdir()
            cleanup_mock_gitconfig()
            configs = load_all_fixture_configs(mock_repos_dir)
            if repos := configs.get(issue, {}).get("repos"):
                await asyncio.to_thread(setup_mock_repos, repos, issue, clones)
            prepared.write_text(os.getenv("MOCK_BLOCKED_URLS", ""))
    resolve_chat_model_override("triage")
    async with (
        configured_model() as model,
        await create_analysis_worker(client, task_queue, model, gateway_connection_attempts=30),
    ):
        yield


if __name__ == "__main__":
    asyncio.run(serve_worker_pod(start_triage_worker))
