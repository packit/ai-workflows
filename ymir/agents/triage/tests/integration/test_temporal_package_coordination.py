"""Exercise fixed package-stream batches with Temporal."""

import asyncio
import os
from datetime import timedelta
from uuid import uuid4

import pytest
from flexmock import flexmock
from pydantic_ai.durable_exec.temporal import PydanticAIPlugin
from temporalio import activity, workflow
from temporalio.client import Client, WorkflowFailureError
from temporalio.worker import Worker
from temporalio.worker.workflow_sandbox import SandboxedWorkflowRunner, SandboxRestrictions

from ymir.agents.triage import ingress, publication
from ymir.agents.triage import package_coordination as coordination
from ymir.agents.triage.agent import TriageState
from ymir.agents.triage.analysis import TriageAnalysisRequest, TriageAnalysisResult
from ymir.agents.triage.client import TriageBucket, TriageIntent, triage_issue_workflow_id
from ymir.agents.triage.coordination_findings import CoordinationSnapshot, SiblingCandidate
from ymir.agents.triage.package_coordination import (
    PackageStreamActivities,
    PackageStreamRun,
    PackageStreamWorkflow,
    PlannedRelease,
)
from ymir.agents.triage.publication import (
    CoordinatedTriage,
    TriagePublicationRequest,
    TriagePublicationResult,
    TriageRequestReceiptWorkflow,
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
async def test_freezes_existing_findings_and_releases_when_all_siblings_finish(monkeypatch):
    monkeypatch.setenv("YMIR_TRIAGE_SIBLING_WINDOW_SECONDS", "900")
    queue = f"batch-{uuid4().hex}"
    client = await Client.connect(ADDRESS, plugins=[PydanticAIPlugin()])
    controller = PackageStreamActivities(client, queue)
    seeded = finding("RHEL-2", queue)
    load_started = asyncio.Event()
    resume_load = asyncio.Event()
    submitted = asyncio.Event()
    dispatches = []

    @activity.defn(name="load_coordination_snapshot")
    async def seed(key, issue: str, not_before: float | None) -> CoordinationSnapshot:
        assert not_before is None  # A maintainer request can reuse findings across restarts.
        load_started.set()
        await resume_load.wait()
        return CoordinationSnapshot(
            [seeded],
            [
                SiblingCandidate("RHEL-4", TriageBucket.STANDARD),
                SiblingCandidate("RHEL-5", TriageBucket.STANDARD),
            ],
        )

    @activity.defn(name="submit_sibling_triages")
    async def submit(
        startup_id: str, workflow_id: str, run_id: str, candidates: list[SiblingCandidate]
    ) -> list[str]:
        assert [item.issue for item in candidates] == ["RHEL-4", "RHEL-5"]
        submitted.set()
        return []

    @activity.defn(name="plan_batch")
    async def plan(items: list[CoordinatedTriage]) -> list[CoordinatedTriage]:
        return items

    @activity.defn(name="release_batch_item")
    async def release(startup_id: str, item: CoordinatedTriage, batch: PlannedRelease) -> None:
        assert startup_id == controller.startup_id
        dispatches.append(batch)

    async with control_worker(client, queue, seed, submit, plan, release):
        first = finding("RHEL-1", queue, manual=True)
        await controller.submit_package_coordination(first)
        await asyncio.wait_for(load_started.wait(), timeout=10)
        handle = client.get_workflow_handle(first.key.workflow_id)
        deadline = (await handle.query(PackageStreamWorkflow.status))["deadline"]
        history = await handle.fetch_history()
        start = history.events[0].workflow_execution_started_event_attributes
        [settings] = await client.data_converter.decode(start.input.payloads, [PackageStreamRun])
        assert settings.sibling_window == timedelta(minutes=15)
        monkeypatch.setenv("YMIR_TRIAGE_SIBLING_WINDOW_SECONDS", "1800")
        await controller.submit_package_coordination(finding("RHEL-2", queue, version="3"))
        await controller.submit_package_coordination(finding("RHEL-3", queue))
        assert (await handle.query(PackageStreamWorkflow.status))["deadline"] == deadline
        resume_load.set()
        await asyncio.wait_for(submitted.wait(), timeout=10)
        await handle.signal(PackageStreamWorkflow.sibling_finished, args=["RHEL-4", None])
        assert (await handle.query(PackageStreamWorkflow.status))["awaiting_siblings"] == ["RHEL-5"]
        assert not dispatches
        await handle.signal(PackageStreamWorkflow.sibling_finished, args=["RHEL-5", finding("RHEL-5", queue)])
        await asyncio.wait_for(handle.result(), timeout=10)

    assert len(dispatches) == 1
    state = TriageState.model_validate(Task.model_validate_json(dispatches[0].handoffs[0].payload).metadata)
    assert state.jira_issue == first.issue
    assert [sibling.issue_key for sibling in state.triage_result.data.consolidated_issues] == [
        "RHEL-2",
        "RHEL-3",
        "RHEL-5",
    ]


@activity.defn(name="submit_sibling_triages")
async def accept_submissions(
    startup_id: str, workflow_id: str, run_id: str, candidates: list[SiblingCandidate]
) -> list[str]:
    return []


@pytest.mark.asyncio
@pytest.mark.parametrize("finish_before_deadline", [True, False])
async def test_batch_releases_after_sibling_admission_finishes_or_times_out(
    monkeypatch, finish_before_deadline
):
    window = timedelta(minutes=20) if finish_before_deadline else timedelta(seconds=2)
    monkeypatch.setattr(coordination, "SIBLING_WINDOW", window)
    queue = f"batch-{uuid4().hex}"
    sibling = f"RHEL-{uuid4().int}"
    client = await Client.connect(ADDRESS, plugins=[PydanticAIPlugin()])
    controller = PackageStreamActivities(client, queue)
    first = finding("RHEL-1", queue)
    dispatched = []
    checking = asyncio.Event()
    finish_check = asyncio.Event()

    @activity.defn(name="load_coordination_snapshot")
    async def seed(key, issue: str, not_before: float | None) -> CoordinationSnapshot:
        return CoordinationSnapshot([], [SiblingCandidate(sibling, TriageBucket.STANDARD)])

    @activity.defn(name="prepare_triage_intent")
    async def prepare(intent: TriageIntent) -> TriagePublicationRequest:
        assert intent.issue == sibling
        assert intent.triggered_by == "discovery"
        assert intent.coordination_workflow_id == first.key.workflow_id
        return TriagePublicationRequest(
            TriageAnalysisRequest(sibling, {}, 1), intent.request_id, dry_run=False
        )

    @activity.defn(name="check_triage_intent")
    async def check(request: TriagePublicationRequest, intent: TriageIntent) -> str:
        checking.set()
        await finish_check.wait()
        return "Issue already entered a Ymir workflow."

    @activity.defn(name="begin_triage_intent")
    async def begin(request: TriagePublicationRequest, intent: TriageIntent, skipped: bool) -> None:
        assert skipped

    @activity.defn(name="load_sponsored_sibling_finding")
    async def load_sponsored(issue: str, workflow_id: str, bucket: TriageBucket) -> CoordinatedTriage | None:
        return None

    @activity.defn(name="plan_batch")
    async def plan(items: list[CoordinatedTriage]) -> list[CoordinatedTriage]:
        return items

    @activity.defn(name="release_batch_item")
    async def release(startup_id: str, item: CoordinatedTriage, batch: PlannedRelease) -> None:
        dispatched.append(item.issue)

    async with Worker(
        client,
        task_queue=queue,
        workflows=[PackageStreamWorkflow, ingress.TriageIngressWorkflow, TriageRequestReceiptWorkflow],
        activities=[
            seed,
            controller.submit_sibling_triages,
            prepare,
            check,
            begin,
            load_sponsored,
            plan,
            release,
        ],
        workflow_runner=SandboxedWorkflowRunner(
            restrictions=SandboxRestrictions.default.with_passthrough_modules(
                coordination.__name__, ingress.__name__, publication.__name__
            )
        ),
    ):
        await controller.submit_package_coordination(first)
        handle = client.get_workflow_handle(first.key.workflow_id)
        await asyncio.wait_for(checking.wait(), timeout=10)
        if finish_before_deadline:
            finish_check.set()
        await asyncio.wait_for(handle.result(), timeout=10)
        assert dispatched == [first.issue]
        finish_check.set()
        ingress_handle = client.get_workflow_handle(triage_issue_workflow_id(sibling))
        await asyncio.wait_for(ingress_handle.result(), timeout=10)

    assert dispatched == [first.issue]


@pytest.mark.asyncio
async def test_replacement_batch_recovers_finding_from_running_sponsored_sibling(monkeypatch):
    monkeypatch.setattr(coordination, "SIBLING_WINDOW", timedelta(seconds=3))
    queue = f"batch-{uuid4().hex}"
    sibling = f"RHEL-{uuid4().int}"
    client = await Client.connect(ADDRESS, plugins=[PydanticAIPlugin()])
    controller = PackageStreamActivities(client, queue)
    first = finding("RHEL-1", queue)
    replacement = finding("RHEL-2", queue, manual=True)
    started = asyncio.Event()
    finish = asyncio.Event()
    replacement_enrolled = asyncio.Event()
    published = {}
    releases = []
    checks = []
    loads = []

    @activity.defn(name="load_coordination_snapshot")
    async def seed(key, issue: str, not_before: float | None) -> CoordinationSnapshot:
        return CoordinationSnapshot([], [SiblingCandidate(sibling, TriageBucket.STANDARD)])

    @activity.defn(name="prepare_triage_intent")
    async def prepare(intent: TriageIntent) -> TriagePublicationRequest:
        return TriagePublicationRequest(
            TriageAnalysisRequest(intent.issue, {}, 1), intent.request_id, dry_run=False
        )

    @activity.defn(name="check_triage_intent")
    async def check(request: TriagePublicationRequest, intent: TriageIntent) -> str | None:
        checks.append(intent.request_id)
        return ingress.TriageSkipReason.PENDING_PACKAGE_FINDING if published else None

    @activity.defn(name="begin_triage_intent")
    async def begin(request: TriagePublicationRequest, intent: TriageIntent, skipped: bool) -> None:
        pass

    @activity.defn(name="fixture_execute_triage")
    async def execute_activity(request: TriagePublicationRequest) -> TriagePublicationResult:
        started.set()
        await finish.wait()
        item = finding(sibling, queue)
        published[sibling] = item
        return TriagePublicationResult(
            TriageAnalysisResult(item.state, True), [], False, coordinated_handoffs=item.handoffs
        )

    async def execute(request: TriagePublicationRequest, execution_id: str, *, priority: bool = False):
        return await workflow.execute_activity(
            "fixture_execute_triage",
            request,
            result_type=TriagePublicationResult,
            start_to_close_timeout=timedelta(seconds=20),
        )

    flexmock(ingress).should_receive("execute_triage_request").replace_with(execute).once()

    @activity.defn(name="load_sponsored_sibling_finding")
    async def load_sponsored(issue: str, workflow_id: str, bucket: TriageBucket) -> CoordinatedTriage | None:
        loads.append((issue, workflow_id, bucket))
        return published.get(issue)

    @activity.defn(name="plan_batch")
    async def plan(items: list[CoordinatedTriage]) -> list[CoordinatedTriage]:
        return items

    @activity.defn(name="release_batch_item")
    async def release(startup_id: str, item: CoordinatedTriage, batch: PlannedRelease) -> None:
        releases.append((item, batch))

    @activity.defn(name="submit_sibling_triages")
    async def submit(
        startup_id: str, workflow_id: str, run_id: str, candidates: list[SiblingCandidate]
    ) -> list[str]:
        result = await controller.submit_sibling_triages(startup_id, workflow_id, run_id, candidates)
        if releases:
            replacement_enrolled.set()
        return result

    async with Worker(
        client,
        task_queue=queue,
        workflows=[PackageStreamWorkflow, ingress.TriageIngressWorkflow, TriageRequestReceiptWorkflow],
        activities=[seed, submit, prepare, check, begin, execute_activity, load_sponsored, plan, release],
        workflow_runner=SandboxedWorkflowRunner(
            restrictions=SandboxRestrictions.default.with_passthrough_modules(
                coordination.__name__, ingress.__name__, publication.__name__
            )
        ),
    ):
        await controller.submit_package_coordination(first)
        first_handle = client.get_workflow_handle(first.key.workflow_id)
        await asyncio.wait_for(started.wait(), timeout=10)
        await asyncio.wait_for(first_handle.result(), timeout=10)
        assert [item.issue for item, _ in releases] == [first.issue]

        monkeypatch.setattr(coordination, "SIBLING_WINDOW", timedelta(minutes=20))
        await controller.submit_package_coordination(replacement)
        replacement_handle = client.get_workflow_handle(replacement.key.workflow_id)
        await asyncio.wait_for(replacement_enrolled.wait(), timeout=10)
        assert (await replacement_handle.query(PackageStreamWorkflow.status))["awaiting_siblings"] == [
            sibling
        ]
        finish.set()
        await asyncio.wait_for(replacement_handle.result(), timeout=10)
        await asyncio.wait_for(
            client.get_workflow_handle(triage_issue_workflow_id(sibling)).result(), timeout=10
        )

    assert len(checks) == 2
    assert loads == [(sibling, first.key.workflow_id, TriageBucket.STANDARD)]
    assert len(releases) == 2
    item, batch = releases[1]
    assert item.issue == replacement.issue
    assert [work.issue for work in batch.siblings] == [sibling]


@pytest.mark.asyncio
async def test_restarted_controller_rejects_old_dispatch_and_accepts_fresh_batch(monkeypatch):
    monkeypatch.setattr(coordination, "SIBLING_WINDOW", timedelta(seconds=2))
    queue = f"batch-{uuid4().hex}"
    client = await Client.connect(ADDRESS, plugins=[PydanticAIPlugin()])
    first_controller = PackageStreamActivities(client, queue)
    loaded = asyncio.Event()

    @activity.defn(name="load_coordination_snapshot")
    async def seed(key, issue: str, not_before: float | None) -> CoordinationSnapshot:
        if issue == "RHEL-1":
            assert not_before == first_controller.started_at
        else:
            assert not_before is None
        loaded.set()
        candidates = [SiblingCandidate("RHEL-9", TriageBucket.STANDARD)] if issue == "RHEL-1" else []
        return CoordinationSnapshot([], candidates)

    @activity.defn(name="plan_batch")
    async def plan(items: list[CoordinatedTriage]) -> list[CoordinatedTriage]:
        return items

    abandoned = finding("RHEL-1", queue)
    async with control_worker(
        client, queue, seed, accept_submissions, plan, first_controller.release_batch_item
    ):
        await first_controller.submit_package_coordination(abandoned)
        await asyncio.wait_for(loaded.wait(), timeout=10)

    controller = PackageStreamActivities(client, queue)
    async with control_worker(client, queue, seed, accept_submissions, plan, controller.release_batch_item):
        handle = client.get_workflow_handle(abandoned.key.workflow_id)
        with pytest.raises(WorkflowFailureError) as failure:
            await asyncio.wait_for(handle.result(), timeout=10)
        assert "controller restart" in failure.value.cause.cause.message

    dispatched = []

    @activity.defn(name="release_batch_item")
    async def release(startup_id: str, item: CoordinatedTriage, batch: PlannedRelease) -> None:
        assert startup_id == controller.startup_id
        dispatched.append(item.issue)

    async with control_worker(client, queue, seed, accept_submissions, plan, release):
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

    @activity.defn(name="load_coordination_snapshot")
    async def seed(key, issue: str, not_before: float | None) -> CoordinationSnapshot:
        candidates = [SiblingCandidate("RHEL-9", TriageBucket.STANDARD)]
        if issue == fresh.issue:
            assert not_before is None
            seeded.set()
            return CoordinationSnapshot([original], candidates)
        return CoordinationSnapshot([], candidates)

    async with control_worker(client, queue, seed, accept_submissions):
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
