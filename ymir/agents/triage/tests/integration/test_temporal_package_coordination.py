"""Exercise fixed package-stream batches with Temporal."""

import asyncio
import os
from datetime import timedelta
from uuid import uuid4

import pytest
from flexmock import flexmock
from pydantic_ai.durable_exec.temporal import PydanticAIPlugin
from temporalio import activity
from temporalio.client import Client, WorkflowFailureError
from temporalio.worker import Worker
from temporalio.worker.workflow_sandbox import SandboxedWorkflowRunner, SandboxRestrictions

from ymir.agents.triage import package_coordination as coordination
from ymir.agents.triage import publication
from ymir.agents.triage.agent import TriageState
from ymir.agents.triage.analysis import TriageAnalysisRequest, TriageAnalysisResult
from ymir.agents.triage.package_coordination import (
    PackageStreamActivities,
    PackageStreamWorkflow,
    PlannedRelease,
)
from ymir.agents.triage.publication import (
    CoordinatedTriage,
    TriagePublicationRequest,
    _downstream_handoff,
    package_stream,
)
from ymir.common.constants import JiraLabels
from ymir.common.models import ConfidenceAssessment, RebaseData, Resolution, Task, TriageOutputSchema

ADDRESS = os.getenv("TEMPORAL_TEST_ADDRESS")
pytestmark = pytest.mark.skipif(not ADDRESS, reason="TEMPORAL_TEST_ADDRESS is not set")


def finding(issue: str, package: str, version: str = "2", *, manual: bool = False) -> CoordinatedTriage:
    request = TriagePublicationRequest(
        TriageAnalysisRequest(issue, {}, 1, user_triggered=manual), uuid4().hex, dry_run=False
    )
    state = TriageState(
        jira_issue=issue,
        target_branch="rhel-9.8.0",
        triage_result=TriageOutputSchema(
            resolution=Resolution.REBASE,
            data=RebaseData(package=package, version=version, jira_issue=issue, fix_version="rhel-9.8.z"),
        ),
    )
    return CoordinatedTriage(
        package_stream(state),
        request,
        state,
        [_downstream_handoff(request, TriageAnalysisResult(state, True))],
    )


def control_worker(client, queue, *activities):
    return Worker(
        client,
        task_queue=queue,
        workflows=[PackageStreamWorkflow],
        activities=activities,
        workflow_runner=SandboxedWorkflowRunner(
            restrictions=SandboxRestrictions.default.with_passthrough_modules(coordination.__name__)
        ),
    )


@pytest.mark.asyncio
async def test_freezes_existing_findings_and_collects_new_ones_until_fixed_deadline(monkeypatch):
    monkeypatch.setattr(coordination, "SIBLING_WINDOW", timedelta(seconds=2))
    queue = f"batch-{uuid4().hex}"
    client = await Client.connect(ADDRESS, plugins=[PydanticAIPlugin()])
    controller = PackageStreamActivities(client, queue)
    seeded = finding("RHEL-2", queue)
    load_started = asyncio.Event()
    resume_load = asyncio.Event()
    dispatches = []

    @activity.defn(name="load_reusable_findings")
    async def seed(key, issue: str, not_before: float | None) -> list[CoordinatedTriage]:
        assert not_before is None  # A maintainer request can reuse findings across restarts.
        load_started.set()
        await resume_load.wait()
        return [seeded]

    @activity.defn(name="plan_batch")
    async def plan(items: list[CoordinatedTriage]) -> list[CoordinatedTriage]:
        return items

    @activity.defn(name="release_batch_item")
    async def release(startup_id: str, item: CoordinatedTriage, batch: PlannedRelease) -> None:
        assert startup_id == controller.startup_id
        dispatches.append(batch)

    async with control_worker(client, queue, seed, plan, release):
        first = finding("RHEL-1", queue, manual=True)
        await controller.submit_package_coordination(first)
        await asyncio.wait_for(load_started.wait(), timeout=10)
        handle = client.get_workflow_handle(first.key.workflow_id)
        deadline = (await handle.query(PackageStreamWorkflow.status))["deadline"]
        await controller.submit_package_coordination(finding("RHEL-2", queue, version="3"))
        await controller.submit_package_coordination(finding("RHEL-3", queue))
        assert (await handle.query(PackageStreamWorkflow.status))["deadline"] == deadline
        resume_load.set()
        await asyncio.wait_for(handle.result(), timeout=10)

    assert len(dispatches) == 1
    state = TriageState.model_validate(Task.model_validate_json(dispatches[0].handoffs[0].payload).metadata)
    assert state.jira_issue == first.issue
    assert [sibling.issue_key for sibling in state.triage_result.data.consolidated_issues] == [
        "RHEL-2",
        "RHEL-3",
    ]


@pytest.mark.asyncio
async def test_restarted_controller_rejects_old_dispatch_and_accepts_fresh_batch(monkeypatch):
    monkeypatch.setattr(coordination, "SIBLING_WINDOW", timedelta(seconds=2))
    queue = f"batch-{uuid4().hex}"
    client = await Client.connect(ADDRESS, plugins=[PydanticAIPlugin()])
    first_controller = PackageStreamActivities(client, queue)
    loaded = asyncio.Event()

    @activity.defn(name="load_reusable_findings")
    async def seed(key, issue: str, not_before: float | None) -> list[CoordinatedTriage]:
        if issue == "RHEL-1":
            assert not_before == first_controller.started_at
        else:
            assert not_before is None
        loaded.set()
        return []

    @activity.defn(name="plan_batch")
    async def plan(items: list[CoordinatedTriage]) -> list[CoordinatedTriage]:
        return items

    abandoned = finding("RHEL-1", queue)
    async with control_worker(client, queue, seed, plan, first_controller.release_batch_item):
        await first_controller.submit_package_coordination(abandoned)
        await asyncio.wait_for(loaded.wait(), timeout=10)

    controller = PackageStreamActivities(client, queue)
    async with control_worker(client, queue, seed, plan, controller.release_batch_item):
        handle = client.get_workflow_handle(abandoned.key.workflow_id)
        with pytest.raises(WorkflowFailureError) as failure:
            await asyncio.wait_for(handle.result(), timeout=10)
        assert "controller restart" in failure.value.cause.cause.message

    dispatched = []

    @activity.defn(name="release_batch_item")
    async def release(startup_id: str, item: CoordinatedTriage, batch: PlannedRelease) -> None:
        assert startup_id == controller.startup_id
        dispatched.append(item.issue)

    async with control_worker(client, queue, seed, plan, release):
        fresh = finding("RHEL-2", queue, manual=True)
        await controller.submit_package_coordination(fresh)
        await asyncio.wait_for(client.get_workflow_handle(fresh.key.workflow_id).result(), timeout=10)
    assert dispatched == ["RHEL-2"]


@pytest.mark.asyncio
async def test_manual_recovery_replaces_an_open_batch_from_previous_startup(monkeypatch):
    monkeypatch.setattr(coordination, "SIBLING_WINDOW", timedelta(minutes=20))
    queue = f"batch-{uuid4().hex}"
    client = await Client.connect(ADDRESS, plugins=[PydanticAIPlugin()])
    previous = PackageStreamActivities(client, queue)
    original = finding("RHEL-1", queue)
    fresh = finding("RHEL-2", queue, manual=True)
    seeded = asyncio.Event()

    @activity.defn(name="load_reusable_findings")
    async def seed(key, issue: str, not_before: float | None) -> list[CoordinatedTriage]:
        if issue == fresh.issue:
            assert not_before is None
            seeded.set()
            return [original]
        return []

    async with control_worker(client, queue, seed):
        await previous.submit_package_coordination(original)
        run = client.get_workflow_handle(original.key.workflow_id)
        old = client.get_workflow_handle(run.id, run_id=(await run.describe()).run_id)

        replacement = PackageStreamActivities(client, queue)
        with pytest.raises(
            coordination.ApplicationError, match="Previous package coordination batch is closing"
        ):
            await replacement.submit_package_coordination(fresh)
        with pytest.raises(WorkflowFailureError):
            await asyncio.wait_for(old.result(), timeout=10)

        await replacement.submit_package_coordination(fresh)
        await asyncio.wait_for(seeded.wait(), timeout=10)
        async with asyncio.timeout(10):
            while (await run.query(PackageStreamWorkflow.status))["pending"] != [original.issue, fresh.issue]:
                await asyncio.sleep(0.05)
        await run.terminate()


@pytest.mark.parametrize("level", [None, "low", "medium", "high"])
def test_publication_replaces_previous_confidence_label(level):
    work = finding("RHEL-1", "sample")
    if level:
        work.state.triage_result.confidence = ConfidenceAssessment(level=level, reason="Source evidence")
    confidence_labels = {
        JiraLabels.APPLICABILITY_CONFIDENCE_LOW.value,
        JiraLabels.APPLICABILITY_CONFIDENCE_MEDIUM.value,
        JiraLabels.APPLICABILITY_CONFIDENCE_HIGH.value,
    }
    expected = {f"ymir_applicability_confidence_{level}"} if level else set()

    add, remove = publication._terminal_labels(TriageAnalysisResult(work.state, True))

    assert set(add) & confidence_labels == expected
    assert set(remove) & confidence_labels == confidence_labels - expected


@pytest.mark.asyncio
@pytest.mark.parametrize("branch_exists", [False, True])
async def test_publication_reports_manual_branch_hold(branch_exists):
    work = finding("RHEL-1", "sample")
    work.state.automatic_branch_creation_disabled = True
    work.state.target_branch_exists = branch_exists
    result = TriageAnalysisResult(work.state, follow_up_requested=True)
    waiting = not branch_exists

    async def post_comment(request, step, body):
        assert request is work.request
        assert step == "finding"
        assert ("Automatic branch creation is disabled" in body) is waiting
        assert ("create the branch manually" in body) is waiting
        assert ("`ymir_todo` label to RHEL-1" in body) is waiting

    flexmock(publication).should_receive("_post_comment").replace_with(post_comment).once()

    handoff = publication._downstream_handoff(work.request, result)
    assert (handoff is None) is waiting
    await publication.publish_triage_finding(work.request, result, [handoff] if handoff else [])
    add, _ = publication._terminal_labels(result)
    assert (JiraLabels.MANUAL_BRANCH_NEEDED.value in add) is waiting
