"""Verify package-stream gating against local Temporal and mocked Jira."""

import asyncio
import json
import os
from contextlib import asynccontextmanager
from datetime import timedelta
from hashlib import sha256
from uuid import uuid4

import pytest
from aiohttp import ClientResponseError
from flexmock import flexmock
from opentelemetry import baggage, context
from opentelemetry.sdk.trace import TracerProvider
from pydantic_ai.durable_exec.temporal import PydanticAIPlugin
from temporalio import activity
from temporalio.client import Client, WorkflowExecutionStatus
from temporalio.exceptions import ApplicationError
from temporalio.service import RPCError, RPCStatusCode
from temporalio.worker import Worker
from temporalio.worker.workflow_sandbox import SandboxedWorkflowRunner, SandboxRestrictions

from ymir.agents.observability import AgentSpanProcessor
from ymir.agents.triage import ingress as ingress
from ymir.agents.triage import package_coordination as coordination
from ymir.agents.triage import publication as publication
from ymir.agents.triage.agent import TriageState
from ymir.agents.triage.analysis import TriageAnalysisRequest, TriageAnalysisResult
from ymir.agents.triage.client import TriageBucket
from ymir.agents.triage.coordination_ownership import (
    clear_coordination_owner,
    coordination_wait_label,
    list_coordination_owners,
    write_coordination_owner,
)
from ymir.agents.triage.package_coordination import (
    WAITING,
    CoordinatedTriage,
    JiraMember,
    PackageStreamActivities,
    PackageStreamWorkflow,
    PlannedRelease,
    plan_package_stream,
)
from ymir.agents.triage.publication import (
    PublicationInputs,
    TriagePublicationRequest,
    _task_handoff,
    package_stream,
)
from ymir.common.constants import JiraLabels, RedisQueues
from ymir.common.models import (
    BackportData,
    ConfidenceAssessment,
    RebaseData,
    RebuildData,
    Resolution,
    Task,
    TriageOutputSchema,
)

ADDRESS = os.getenv("TEMPORAL_TEST_ADDRESS")
REDIS_URL = os.getenv("TEMPORAL_TEST_REDIS_URL")


@activity.defn(name="clear_released_triage_label")
async def _label_already_cleared(_work: CoordinatedTriage) -> bool:
    return False


def test_already_fixed_member_is_triaged():
    member = JiraMember("RHEL-1", [JiraLabels.TRIAGED_ALREADY_FIXED.value], "New", ["rhel-9.8"])
    assert member.triaged


@pytest.mark.parametrize(
    "previous", [WAITING, JiraLabels.TRIAGED_BACKPORT.value, JiraLabels.TRIAGED_ALREADY_FIXED.value]
)
def test_open_member_with_triage_in_progress_is_not_triaged(previous):
    member = JiraMember("RHEL-1", [previous, JiraLabels.TRIAGE_IN_PROGRESS.value], "New", ["rhel-9.8"])
    assert not member.triaged


def test_open_member_with_downstream_work_in_progress_remains_triaged():
    member = JiraMember("RHEL-1", ["ymir_backport_in_progress", JiraLabels.TRIAGED_BACKPORT.value], "New", [])
    assert member.triaged


@pytest.mark.parametrize("status", ["Done", "Closed"])
def test_closed_member_remains_triaged_with_in_progress_label(status):
    member = JiraMember("RHEL-1", [WAITING, JiraLabels.TRIAGE_IN_PROGRESS.value], status, ["rhel-9.8"])
    assert member.triaged


def make_work(issue: str, *, package="sample") -> CoordinatedTriage:
    state = TriageState(
        jira_issue=issue,
        target_branch="rhel-9.8.0",
        triage_result=TriageOutputSchema(
            resolution=Resolution.BACKPORT,
            data=BackportData(
                package=package,
                jira_issue=issue,
                fix_version="rhel-9.8.z",
                justification="Fixture",
                patch_urls=["https://github.com/upstream/sample/pull/1.patch"],
            ),
        ),
    )
    request = TriagePublicationRequest(TriageAnalysisRequest(issue, {}, 1), uuid4().hex, dry_run=False)
    return CoordinatedTriage(
        package_stream(state),
        request,
        state,
        [_task_handoff(request, "backport_queue_c9s", state.model_dump(mode="json"), "backport")],
    )


def make_rebuild_work(issue: str, *, package="sample") -> CoordinatedTriage:
    work = make_work(issue, package=package)
    work.state.triage_result = TriageOutputSchema(
        resolution=Resolution.REBUILD,
        data=RebuildData(
            package=package,
            jira_issue=work.issue,
            dependency_issue="RHEL-2",
            dependency_component="golang",
            fix_version="rhel-9.8.z",
        ),
    )
    work.handoffs = [
        _task_handoff(work.request, "rebuild_queue_c9s", work.state.model_dump(mode="json"), "rebuild")
    ]
    return work


@pytest.mark.asyncio
async def test_coordination_and_sibling_triage_start_independent_traces():
    provider = TracerProvider()
    provider.add_span_processor(AgentSpanProcessor())
    tracer = provider.get_tracer(__name__)
    submissions = {}

    async def submit_sibling(_client, intent, *, task_queue):
        assert task_queue == "triage"
        assert intent.triggered_by == "discovery"
        assert not intent.force_cve_triage
        record_trace(intent.issue)

    async def start_coordination(_workflow, _request, *, id, **_options):
        record_trace(id, workflow_name="PackageStreamWorkflow")

    def record_trace(name, workflow_name=None):
        assert baggage.get_baggage("jira.issue") is None
        with tracer.start_as_current_span(name) as span:
            assert span.parent is None
            assert span.attributes.get("workflow.name") == workflow_name
            submissions[name] = span.get_span_context().trace_id

    flexmock(coordination).should_receive("submit_triage_intent").replace_with(submit_sibling).twice()
    client = flexmock(start_workflow=start_coordination)
    activities = PackageStreamActivities(client, "triage")
    work = make_work("RHEL-1")

    token = context.attach(baggage.set_baggage("jira.issue", work.issue))
    try:
        with tracer.start_as_current_span("origin") as origin:
            await activities.submit_package_coordination(work)
            await activities.submit_sibling_triage({"RHEL-2": "first", "RHEL-3": "second"})
            assert len({origin.get_span_context().trace_id, *submissions.values()}) == 4
            assert baggage.get_baggage("jira.issue") == work.issue
    finally:
        context.detach(token)

    assert submissions.keys() == {work.key.workflow_id, "RHEL-2", "RHEL-3"}


@pytest.mark.asyncio
@pytest.mark.skipif(not ADDRESS, reason="Set TEMPORAL_TEST_ADDRESS to a local Temporal server")
async def test_package_workflow_waits_without_pod_and_releases_independent_work():
    token = uuid4().hex
    package = f"sample-{token}"
    issue = make_rebuild_work("RHEL-1", package=package)
    independent = make_work("RHEL-3", package=package)
    member = JiraMember(issue.issue, [WAITING], "New", ["rhel-9.8.z"])
    neighbor = JiraMember(independent.issue, [], "New", ["rhel-9.8.z"])
    other_stream = JiraMember("RHEL-4", [], "New", ["rhel-10.2"])
    installed = False
    released = []
    capacity = asyncio.Event()

    async def discover(_key, _pending, _snapshot):
        return [member, neighbor, other_stream]

    @asynccontextmanager
    async def shared_gateway(*_args):
        yield []

    async def buildroot(state, tools):
        assert state == issue.state and tools == []
        return installed, "golang-1.2.3-4.el9"

    flexmock(coordination).should_receive("_discover").replace_with(discover)
    flexmock(coordination).should_receive("_gateway").replace_with(shared_gateway)
    flexmock(coordination).should_receive("read_rebuild_buildroot").replace_with(buildroot)

    @activity.defn(name="submit_sibling_triage")
    async def submit_missing(issues: dict[str, str]) -> None:
        assert issues == {neighbor.issue: "initial"}
        capacity.set()

    @activity.defn(name="release_coordinated_triage")
    async def release(item: CoordinatedTriage, decision: PlannedRelease) -> str:
        released.append((item.issue, decision))
        if item.issue == neighbor.issue:
            neighbor.labels.remove(WAITING)
            neighbor.labels.append(JiraLabels.TRIAGED_BACKPORT.value)
        return "released"

    client = await Client.connect(ADDRESS, plugins=[PydanticAIPlugin()])
    queue = f"package-test-{token}"
    submit = PackageStreamActivities(client, queue)
    worker_config = {
        "task_queue": queue,
        "workflows": [PackageStreamWorkflow],
        "activities": [plan_package_stream, submit_missing, release, _label_already_cleared],
        "workflow_runner": SandboxedWorkflowRunner(
            restrictions=SandboxRestrictions.default.with_passthrough_modules(
                PackageStreamWorkflow.__module__
            )
        ),
    }
    handle = client.get_workflow_handle_for(PackageStreamWorkflow.run, issue.key.workflow_id)
    async with Worker(client, patch_activation_callback=lambda _: False, **worker_config):
        await submit.submit_package_coordination(issue)
        await asyncio.wait_for(capacity.wait(), 15)
        status = await handle.query(PackageStreamWorkflow.status)
        assert status["members"] == [issue.issue, neighbor.issue]
        assert neighbor.issue in status["blockers"][issue.issue]
        assert not released
        active = (await handle.describe()).run_id

    # The same workflow keeps its snapshot across replacement of the control worker.
    neighbor.labels.append(WAITING)
    async with Worker(client, **worker_config):
        await submit.submit_package_coordination(independent)
        async with asyncio.timeout(15):
            while not released:
                await asyncio.sleep(0.02)
        assert [key for key, _ in released] == [independent.issue]
        assert (await handle.describe()).run_id == active
        status = await handle.query(PackageStreamWorkflow.status)
        assert "target buildroot" in status["blockers"][issue.issue]
        assert released[0][1].handoffs == independent.handoffs
        installed = True
        await submit.submit_package_coordination(issue)
        await asyncio.wait_for(handle.result(), 15)
        assert [key for key, _ in released] == [independent.issue, issue.issue]
        assert released[-1][1].handoffs == issue.handoffs

    history = await handle.fetch_history()
    activities = {
        event.activity_task_scheduled_event_attributes.activity_type.name
        for event in history.events
        if event.HasField("activity_task_scheduled_event_attributes")
    }
    assert activities == {
        "plan_package_stream",
        "submit_sibling_triage",
        "release_coordinated_triage",
        "clear_released_triage_label",
    }


@pytest.mark.asyncio
@pytest.mark.skipif(not ADDRESS, reason="Set TEMPORAL_TEST_ADDRESS to a local Temporal server")
async def test_sibling_deadline_releases_available_finding_without_searching_jira_again(monkeypatch):
    item = make_work("RHEL-1", package=f"sample-{uuid4().hex}")
    sibling = JiraMember("RHEL-2", [], "New", ["rhel-9.8.z"])
    registered = JiraMember(item.issue, [WAITING], "New", ["rhel-9.8.z"])
    submitted = asyncio.Event()
    released = []
    monkeypatch.setattr(coordination, "SIBLING_WINDOW", timedelta(seconds=4))

    async def discover(*_args):
        return [registered, sibling]

    async def jira_get(path, *, params):
        assert path == f"issue/{item.issue}"
        return {
            "fields": {
                "status": {"name": registered.status},
                "labels": registered.labels,
                "fixVersions": [{"name": version} for version in registered.versions],
            }
        }

    flexmock(coordination).should_receive("_discover").replace_with(discover).once()
    flexmock(coordination).should_receive("jira_api_get").replace_with(jira_get).once()

    @activity.defn(name="submit_sibling_triage")
    async def submit_missing(issues: dict[str, str]) -> None:
        assert issues == {sibling.issue: "initial"}
        submitted.set()

    @activity.defn(name="release_coordinated_triage")
    async def release(work: CoordinatedTriage, decision: PlannedRelease) -> str:
        released.append((work.issue, decision))
        return "released"

    client = await Client.connect(ADDRESS, plugins=[PydanticAIPlugin()])
    queue = f"package-test-{uuid4().hex}"
    submit = PackageStreamActivities(client, queue)
    async with Worker(
        client,
        task_queue=queue,
        workflows=[PackageStreamWorkflow],
        activities=[
            plan_package_stream,
            coordination.plan_package_stream_after_sibling_window,
            submit_missing,
            release,
            _label_already_cleared,
        ],
        workflow_runner=SandboxedWorkflowRunner(
            restrictions=SandboxRestrictions.default.with_passthrough_modules(
                PackageStreamWorkflow.__module__
            )
        ),
    ):
        await submit.submit_package_coordination(item)
        await asyncio.wait_for(submitted.wait(), 15)
        handle = client.get_workflow_handle(item.key.workflow_id)
        status = await handle.query(PackageStreamWorkflow.status)
        assert sibling.issue in status["blockers"][item.issue]
        assert not released
        await asyncio.wait_for(handle.result(), 15)
        assert released == [(item.issue, PlannedRelease(item.handoffs))]


@pytest.mark.asyncio
@pytest.mark.skipif(not ADDRESS, reason="Set TEMPORAL_TEST_ADDRESS to a local Temporal server")
@pytest.mark.parametrize("cleanup", ["normal", "already_cleared", "deleted", "transient"])
async def test_partially_dispatched_release_resumes_before_planning_late_sibling(monkeypatch, cleanup):
    token = uuid4().hex
    package = f"sample-{token}"
    first, late = (make_work(issue, package=package) for issue in ("RHEL-1", "RHEL-2"))
    for item in (first, late):
        item.state.triage_result = TriageOutputSchema(
            resolution=Resolution.REBASE,
            data=RebaseData(package=package, version="2.0", jira_issue=item.issue, fix_version="rhel-9.8.z"),
        )
        fix = publication._downstream_handoff(item.request, TriageAnalysisResult(item.state, True))
        assert fix is not None
        item.handoffs = [fix]
    first.handoffs.append(_task_handoff(first.request, "reproducer_queue", {}, "reproducer"))
    cases = {item.issue: item for item in (first, late)}
    labels = {issue: [WAITING] for issue in cases}
    receipts = {}
    dispatched = []
    planned = []
    primary_accepted = asyncio.Event()
    late_registered = asyncio.Event()
    failed = False
    cleanup_attempts = 0
    monkeypatch.setenv("REDIS_URL", "redis://fixture")
    monkeypatch.setattr(coordination, "WAIT_INTERVAL", timedelta(milliseconds=50))

    async def discover(_key, pending, snapshot):
        pending_keys = [item.issue for item in pending]
        planned.append(pending_keys)
        return [
            JiraMember(issue, labels[issue], "New", ["rhel-9.8"])
            for issue in dict.fromkeys([*snapshot, *pending_keys])
            if issue in labels
        ]

    async def jira(path, **_kwargs):
        if path == "myself":
            return {"accountId": "bot"}
        issue = path.split("/")[-1]
        if issue not in labels:
            assert dispatched == [*first.handoffs, *late.handoffs]
            raise ClientResponseError(flexmock(real_url=f"https://jira.example/{path}"), (), status=404)
        return {"fields": {"labels": labels[issue], "status": {"name": "New"}}}

    async def findings(issue, _account):
        return [{"request_id": cases[issue].request.request_id}]

    async def edit(request, add, remove):
        nonlocal cleanup_attempts
        issue = request.analysis.jira_issue
        if issue == first.issue and remove:
            cleanup_attempts += 1
            if cleanup == "transient" and cleanup_attempts <= 2:
                assert dispatched == [*first.handoffs, *late.handoffs]
                raise TimeoutError("Injected transient Jira label failure")
        labels[issue] = [*sorted(set(labels[issue]).union(add).difference(remove))]

    async def enqueue(handoff):
        nonlocal failed
        if handoff == first.handoffs[1] and not failed:
            primary_accepted.set()
            await late_registered.wait()
            failed = True
            raise ApplicationError("Injected failure after primary enqueue", non_retryable=True)
        assert handoff.receipt_key not in receipts
        receipts[handoff.receipt_key] = sha256(handoff.payload.encode()).hexdigest().encode()
        dispatched.append(handoff)

    async def mget(keys):
        return [receipts.get(key) for key in keys]

    @asynccontextmanager
    async def redis(_url):
        yield flexmock(mget=mget)

    for name, stub in (
        ("_discover", discover),
        ("jira_api_get", jira),
        ("_triage_findings", findings),
        ("apply_triage_labels", edit),
        ("enqueue_triage_handoff", enqueue),
        ("redis_client", redis),
    ):
        flexmock(coordination).should_receive(name).replace_with(stub)

    client = await Client.connect(ADDRESS, plugins=[PydanticAIPlugin()])
    queue = f"package-test-{token}"
    submit = PackageStreamActivities(client, queue)
    async with Worker(
        client,
        task_queue=queue,
        workflows=[PackageStreamWorkflow],
        activities=[
            plan_package_stream,
            coordination.release_coordinated_triage,
            coordination.clear_released_triage_label,
        ],
        workflow_runner=SandboxedWorkflowRunner(
            restrictions=SandboxRestrictions.default.with_passthrough_modules(
                PackageStreamWorkflow.__module__
            )
        ),
    ):
        await submit.submit_package_coordination(first)
        await asyncio.wait_for(primary_accepted.wait(), 15)
        if cleanup == "already_cleared":
            labels[first.issue].remove(WAITING)
        elif cleanup == "deleted":
            del labels[first.issue]
        await submit.submit_package_coordination(late)
        late_registered.set()
        handle = client.get_workflow_handle(first.key.workflow_id)
        await asyncio.wait_for(handle.result(), 15)
    assert dispatched == [*first.handoffs, *late.handoffs]
    assert planned == [[first.issue], [late.issue]]
    assert all(value == [JiraLabels.TRIAGED_REBASE.value] for value in labels.values())
    if cleanup == "transient":
        assert cleanup_attempts == 3


@pytest.mark.asyncio
@pytest.mark.skipif(not (ADDRESS and REDIS_URL), reason="Requires local Temporal and Valkey")
@pytest.mark.parametrize("lost_index", [False, True])
async def test_old_label_cleanup_cannot_erase_newer_finding(monkeypatch, lost_index):
    monkeypatch.setenv("REDIS_URL", REDIS_URL)
    token = uuid4()
    issue = f"RHEL-{token.int}"
    old, new = (make_work(issue, package=f"sample-{token}") for _ in range(2))
    for work in (old, new):
        work.request_owned = True
    labels = []
    findings = []
    dispatched = []
    old_cleanup_checked = asyncio.Event()
    resume_old_cleanup = asyncio.Event()

    async def discover(_key, _pending, _snapshot):
        return [JiraMember(issue, labels.copy(), "New", ["rhel-9.8"])]

    async def jira(path, **_kwargs):
        if path == "myself":
            return {"accountId": "bot"}
        assert path == f"issue/{issue}"
        return {"fields": {"labels": labels.copy(), "status": {"name": "New"}}}

    async def read_findings(_issue, _account):
        return findings.copy()

    async def post_finding(request, step, body):
        assert step == "finding"
        record = json.loads(coordination._JIRA_RECORD.search(body).group(1))
        assert record["request_id"] == request.request_id and record["coordination_owner"] is True
        findings.insert(0, record)

    async def edit(request, add, remove):
        if request.request_id == old.request.request_id and WAITING in remove:
            old_cleanup_checked.set()
            await resume_old_cleanup.wait()
        labels[:] = sorted(set(labels).union(add).difference(remove))

    async def enqueue(handoff):
        if handoff in new.handoffs:
            assert WAITING not in labels
            owner = (await list_coordination_owners()).get(issue)
            assert owner == (None if lost_index else new.request.request_id)
        dispatched.append(handoff)

    for name, stub in (
        ("_discover", discover),
        ("jira_api_get", jira),
        ("_triage_findings", read_findings),
        ("apply_triage_labels", edit),
        ("enqueue_triage_handoff", enqueue),
    ):
        flexmock(coordination).should_receive(name).replace_with(stub)
    flexmock(publication).should_receive("_post_comment").replace_with(post_finding)

    async def publish(work):
        result = TriageAnalysisResult(work.state, True, coordination_workflow_id=work.key.workflow_id)
        await publication.publish_triage_finding(work.request, result, work.handoffs)
        labels[:] = [WAITING, coordination_wait_label(issue, work.request.request_id)]

    client = await Client.connect(ADDRESS, plugins=[PydanticAIPlugin()])
    queue = f"package-test-{token}"
    submit = PackageStreamActivities(client, queue)
    async with Worker(
        client,
        task_queue=queue,
        workflows=[PackageStreamWorkflow],
        activities=[
            plan_package_stream,
            coordination.release_coordinated_triage,
            coordination.clear_released_triage_label,
        ],
        workflow_runner=SandboxedWorkflowRunner(
            restrictions=SandboxRestrictions.default.with_passthrough_modules(
                PackageStreamWorkflow.__module__
            )
        ),
    ):
        await publish(old)
        await submit.submit_package_coordination(old)
        try:
            await asyncio.wait_for(old_cleanup_checked.wait(), 15)
            await publish(new)
            if lost_index:
                await clear_coordination_owner(issue, new.request.request_id)
            await submit.submit_package_coordination(new)
        finally:
            resume_old_cleanup.set()
        handle = client.get_workflow_handle(old.key.workflow_id)
        await asyncio.wait_for(handle.result(), 15)
    assert dispatched == [*old.handoffs, *new.handoffs]
    assert issue not in await list_coordination_owners()


@pytest.mark.asyncio
@pytest.mark.skipif(not (ADDRESS and REDIS_URL), reason="Requires local Temporal and Valkey")
@pytest.mark.parametrize(
    ("status", "version", "new_owner"),
    [("Closed", "rhel-9.8", False), ("New", "rhel-9.9", False), ("New", "rhel-9.9", True)],
)
async def test_stale_work_retires_only_its_own_index_entry(monkeypatch, status, version, new_owner):
    monkeypatch.setenv("REDIS_URL", REDIS_URL)
    token = uuid4()
    issue = f"RHEL-{token.int}"
    work = make_work(issue, package=f"sample-{token}")
    work.request_owned = True
    old_marker = coordination_wait_label(issue, work.request.request_id)
    new_marker = coordination_wait_label(issue, "newer")
    labels = {WAITING, old_marker}
    edits = []

    async def discover(_key, _pending, _snapshot):
        return [JiraMember(issue, list(labels), status, [version])]

    async def jira(path, **_kwargs):
        if path == "myself":
            return {"accountId": "bot"}
        return {"fields": {"labels": list(labels), "status": {"name": status}}}

    async def findings(_issue, _account):
        return [{"request_id": work.request.request_id}]

    async def edit(_request, _add, remove):
        edits.append(remove)
        if new_owner:
            await write_coordination_owner(issue, "newer")
            labels.add(new_marker)
        labels.difference_update(remove)

    for name, stub in (
        ("_discover", discover),
        ("jira_api_get", jira),
        ("_triage_findings", findings),
        ("apply_triage_labels", edit),
    ):
        flexmock(coordination).should_receive(name).replace_with(stub)

    client = await Client.connect(ADDRESS, plugins=[PydanticAIPlugin()])
    queue = f"package-test-{token}"
    await write_coordination_owner(issue, work.request.request_id)
    try:
        async with Worker(
            client,
            task_queue=queue,
            workflows=[PackageStreamWorkflow],
            activities=[plan_package_stream, coordination.clear_released_triage_label],
            workflow_runner=SandboxedWorkflowRunner(
                restrictions=SandboxRestrictions.default.with_passthrough_modules(
                    PackageStreamWorkflow.__module__
                )
            ),
        ):
            await PackageStreamActivities(client, queue).submit_package_coordination(work)
            handle = client.get_workflow_handle(work.key.workflow_id)
            await asyncio.wait_for(handle.result(), 15)
        assert len(edits) == 1 and old_marker not in labels
        assert (new_marker in labels) is new_owner
        assert (await list_coordination_owners()).get(issue) == ("newer" if new_owner else None)
    finally:
        await clear_coordination_owner(issue, work.request.request_id)
        if new_owner:
            await clear_coordination_owner(issue, "newer")


@pytest.mark.asyncio
async def test_request_owner_does_not_hide_sibling_triage_in_progress():
    first, sibling = make_work("RHEL-1"), make_work("RHEL-2")
    first.request_owned = sibling.request_owned = True
    members = {
        first.issue: JiraMember(first.issue, [coordination._wait_label(first)], "New", ["rhel-9.8"]),
        sibling.issue: JiraMember(
            sibling.issue,
            [coordination._wait_label(sibling), JiraLabels.TRIAGE_IN_PROGRESS.value],
            "New",
            ["rhel-9.8"],
        ),
    }
    plan = await coordination._plan_package_stream(first.key, [first, sibling], [], members)
    assert not plan.ready
    assert sibling.issue in plan.blockers[first.issue]


@pytest.mark.parametrize("resolution", [Resolution.REBASE, Resolution.REBUILD])
@pytest.mark.parametrize(
    ("trigger_modes", "primary_index"),
    [((False, False), 0), ((True, True), 0), ((True, False), 0), ((False, True), 1)],
)
def test_compatible_fixes_use_one_handoff_across_trigger_modes(resolution, trigger_modes, primary_index):
    if resolution == Resolution.REBASE:
        work = (make_work("RHEL-1"), make_work("RHEL-2"))
        for item in work:
            item.state.triage_result = TriageOutputSchema(
                resolution=Resolution.REBASE,
                data=RebaseData(
                    package="sample", version="2.0", jira_issue=item.issue, fix_version="rhel-9.8.z"
                ),
            )
    else:
        work = (make_rebuild_work("RHEL-1"), make_rebuild_work("RHEL-2"))
    reproducer_handoffs = {}
    for item, user_triggered in zip(work, trigger_modes, strict=True):
        item.request.analysis.user_triggered = user_triggered
        fix_handoff = publication._downstream_handoff(item.request, TriageAnalysisResult(item.state, True))
        assert fix_handoff is not None
        reproducer_handoffs[item.issue] = _task_handoff(
            item.request,
            RedisQueues.get_reproducer_queue(user_triggered),
            {"jira_issue": item.issue},
            "reproducer",
        )
        item.handoffs = [fix_handoff, reproducer_handoffs[item.issue]]

    primary, sibling = work[primary_index], work[1 - primary_index]
    ready = {item.issue: PlannedRelease(item.handoffs.copy()) for item in work}
    coordination.combine_compatible_handoffs(list(reversed(work)), ready)
    assert list(ready) == [primary.issue]
    decision = ready[primary.issue]
    assert [item.issue for item in decision.siblings] == [sibling.issue]
    handoff, primary_reproducer, sibling_reproducer = decision.handoffs
    assert primary_reproducer == reproducer_handoffs[primary.issue]
    assert sibling_reproducer == reproducer_handoffs[sibling.issue]
    assert handoff.purpose == resolution.value
    suffix = "_todo" if any(trigger_modes) else ""
    assert handoff.destination == f"{resolution.value}_queue_c9s{suffix}"
    task = Task.model_validate_json(handoff.payload)
    assert task.user_triggered is any(trigger_modes)
    data = TriageState.model_validate(task.metadata).triage_result.data
    assert data.all_jira_issues == [primary.issue, sibling.issue]


@pytest.mark.asyncio
async def test_rebuild_dependency_is_checked_only_in_shared_planner():
    work = make_rebuild_work("RHEL-1")

    async def discover(_key, _pending, _snapshot):
        return [JiraMember(work.issue, [WAITING], "New", ["rhel-9.8.z"])]

    @asynccontextmanager
    async def shared_gateway(*_args):
        yield []

    installed = False

    async def buildroot(state, tools):
        assert state == work.state and tools == []
        return installed, "golang-1.2.3-4.el9"

    flexmock(coordination).should_receive("_discover").replace_with(discover)
    flexmock(coordination).should_receive("_gateway").replace_with(shared_gateway)
    flexmock(coordination).should_receive("read_rebuild_buildroot").replace_with(buildroot)
    blocked = await plan_package_stream(work.key, [work], [])
    assert not blocked.ready and "target buildroot" in blocked.blockers[work.issue]
    installed = True
    ready = await plan_package_stream(work.key, [work], blocked.members)
    assert ready.ready[work.issue].handoffs == work.handoffs


@pytest.mark.asyncio
@pytest.mark.parametrize(("user_triggered", "triggered_by"), [(True, "user"), (False, "retry")])
@pytest.mark.parametrize("bucket", [None, "sustaining"])
async def test_recovery_resumes_waiting_intent_and_preserves_manual_override(
    user_triggered, triggered_by, bucket
):
    accepted = []

    async def jira(path, params=None):
        if path == "myself":
            return {"accountId": "bot"}
        labels = [WAITING]
        if path.endswith("RHEL-2"):
            labels.append(JiraLabels.TRIAGED_BACKPORT.value)
        return {"fields": {"labels": labels, "status": {"name": "New"}, "updated": "1"}}

    async def findings(issue, account):
        assert account == "bot"
        assert issue != "RHEL-2"
        finding = {
            "coordination_workflow_id": "package-stream/fixture",
            "user_triggered": user_triggered,
            "request_id": "original",
        }
        if bucket:
            finding["bucket"] = bucket
        return [finding]

    async def submit(_client, intent, *, task_queue):
        accepted.append((intent, task_queue))
        return "accepted"

    def workflow_handle(workflow_id):
        async def describe():
            if workflow_id in {"triage/RHEL-3", "package-stream/fixture"}:
                return flexmock(status=WorkflowExecutionStatus.RUNNING)
            raise RPCError("Workflow absent", RPCStatusCode.NOT_FOUND, b"")

        async def query(name):
            assert workflow_id == "package-stream/fixture" and name == "status"
            return {"pending": ["RHEL-4"], "label_cleanup": ["RHEL-5"]}

        return flexmock(describe=describe, query=query)

    async def waiting(_jql):
        return [JiraMember(f"RHEL-{number}", [WAITING], "New", []) for number in range(1, 6)]

    async def owners():
        return {}

    flexmock(coordination).should_receive("list_coordination_owners").replace_with(owners)
    flexmock(coordination).should_receive("_search_members").replace_with(waiting)
    client = flexmock(get_workflow_handle=workflow_handle)
    flexmock(coordination).should_receive("jira_api_get").replace_with(jira)
    flexmock(coordination).should_receive("_triage_findings").replace_with(findings)
    flexmock(coordination).should_receive("submit_triage_intent").replace_with(submit)
    result = await coordination.recover_package_coordination(client, "control")
    assert result["RHEL-1"] == "accepted"
    assert "Jira and GitLab" in result["RHEL-2"]
    assert set(result) == {"RHEL-1", "RHEL-2"}
    [(intent, queue)] = accepted
    assert queue == "control"
    assert intent.triggered_by == triggered_by and intent.retry_label == WAITING and not intent.dry_run
    assert intent.recovery_finding_id == "original"
    assert intent.bucket == (TriageBucket.SUSTAINING if bucket else TriageBucket.STANDARD)

    request = TriagePublicationRequest(
        TriageAnalysisRequest(intent.issue, {}, 1), intent.request_id, dry_run=intent.dry_run
    )

    async def apply_labels(publication_request, add, remove):
        assert publication_request is request
        assert add == [JiraLabels.TRIAGE_IN_PROGRESS.value]
        assert set(remove) == {WAITING, JiraLabels.RETRY_NEEDED.value}

    async def read_inputs(_request):
        return PublicationInputs(
            [
                WAITING,
                JiraLabels.RETRY_NEEDED.value,
                ingress.coordination_wait_label(intent.issue, "original"),
            ],
            "New",
            False,
        )

    flexmock(ingress).should_receive("apply_triage_labels").replace_with(apply_labels).once()
    flexmock(ingress).should_receive("read_publication_inputs").replace_with(read_inputs).once()
    await ingress.begin_triage_intent(request, intent, skipped=False)


@pytest.mark.asyncio
async def test_recovery_checks_durable_marker_and_stream():
    async def owners():
        return {"RHEL-1": "current", "RHEL-2": "newer", "RHEL-5": "current", "RHEL-6": "current"}

    async def waiting(_jql):
        return [JiraMember(f"RHEL-{number}", [WAITING], "New", []) for number in (2, 3, 4, 5)]

    async def jira(path, params=None):
        if path == "myself":
            return {"accountId": "bot"}
        issue = path.rsplit("/", 1)[1]
        labels = [WAITING] if issue in {"RHEL-2", "RHEL-3", "RHEL-4", "RHEL-5"} else []
        if issue not in {"RHEL-2", "RHEL-4"}:
            labels.append(coordination_wait_label(issue, "current"))
        return {
            "fields": {
                "labels": labels,
                "status": {"name": "Closed" if issue == "RHEL-6" else "New"},
                "fixVersions": [{"name": "rhel-9.9" if issue == "RHEL-5" else "rhel-9.8"}],
                "updated": "1",
            }
        }

    async def findings(issue, _account):
        finding = {"coordination_workflow_id": "package-stream/fixture", "request_id": "current"}
        if issue != "RHEL-4":
            finding["coordination_owner"] = True
            finding["coordination_version"] = "rhel-9.8.z"
        return [finding]

    async def no_running(_client, _workflow_id):
        return None

    async def submit(_client, _intent, *, task_queue):
        return "accepted"

    flexmock(coordination).should_receive("list_coordination_owners").replace_with(owners)
    flexmock(coordination).should_receive("_search_members").replace_with(waiting)
    flexmock(coordination).should_receive("jira_api_get").replace_with(jira)
    flexmock(coordination).should_receive("_triage_findings").replace_with(findings)
    flexmock(coordination).should_receive("_running_workflow").replace_with(no_running)
    flexmock(coordination).should_receive("submit_triage_intent").replace_with(submit)
    cleared = []

    async def clear(issue, request_id):
        cleared.append((issue, request_id))

    flexmock(coordination).should_receive("clear_coordination_owner").replace_with(clear)
    result = await coordination.recover_package_coordination(None, "control")
    assert result == {"RHEL-1": "accepted", "RHEL-3": "accepted", "RHEL-4": "accepted"}
    assert cleared == [("RHEL-5", "current"), ("RHEL-6", "current")]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [403, 404, 410, 500])
async def test_recovery_handles_inaccessible_indexed_issues(status):
    async def owners():
        return {"RHEL-1": "original"}

    async def waiting(_jql):
        return []

    async def jira(path, params=None):
        if path == "myself":
            return {"accountId": "bot"}
        raise ClientResponseError(None, (), status=status)

    flexmock(coordination).should_receive("list_coordination_owners").replace_with(owners)
    flexmock(coordination).should_receive("_search_members").replace_with(waiting)
    flexmock(coordination).should_receive("jira_api_get").replace_with(jira)
    flexmock(coordination).should_receive("clear_coordination_owner").never()
    if status == 500:
        with pytest.raises(ClientResponseError):
            await coordination.recover_package_coordination(None, "control")
    else:
        result = await coordination.recover_package_coordination(None, "control")
        assert result == {"RHEL-1": "Jira issue is inaccessible"}


@pytest.mark.asyncio
@pytest.mark.parametrize("resolution", [Resolution.BACKPORT, Resolution.REBASE])
async def test_publication_records_the_handoff_for_the_coordinator_without_dispatch(resolution):
    work = make_work("RHEL-1")
    labels = []
    if resolution == Resolution.REBASE:
        work.state.triage_result = TriageOutputSchema(
            resolution=resolution,
            data=RebaseData(package="sample", version="2.0", jira_issue=work.issue, fix_version="rhel-9.8.z"),
        )
        labels = ["ymir_rebase_sibling", "ymir_rebase_waiting_for_siblings"]
    work.request.analysis.follow_up_requested = True
    result = TriageAnalysisResult(work.state, follow_up_requested=True)
    written = []

    async def child(*_args, **_kwargs):
        return result

    async def execute(fn, *args, **_kwargs):
        written.append((fn.__name__, args))
        if fn == publication.read_publication_inputs:
            return PublicationInputs(labels, "New", False)
        return None

    flexmock(publication.workflow).should_receive("info").and_return(flexmock(workflow_id="triage/RHEL-1"))
    flexmock(publication.workflow).should_receive("execute_child_workflow").replace_with(child)
    flexmock(publication).should_receive("_run_activity").replace_with(execute)

    result = await publication._run_request(work.request, "fixture", task_queue="fixture-pod")
    assert result.destinations == []
    assert [handoff.purpose for handoff in result.coordinated_handoffs] == [resolution.value]
    assert [name for name, _ in written] == [
        "read_publication_inputs",
        "publish_triage_finding",
        "apply_triage_labels",
    ]
    assert written[1][1][1].coordination_workflow_id == work.key.workflow_id
    assert WAITING in written[-1][1][1]


@pytest.mark.parametrize("level", [None, "low", "medium", "high"])
def test_publication_replaces_previous_confidence_label(level):
    work = make_work("RHEL-1")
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
    work = make_work("RHEL-1")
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

    async def clear_old_owner(issue, request_id):
        assert (issue, request_id) == (work.issue, None)

    flexmock(publication).should_receive("write_coordination_owner").replace_with(clear_old_owner).once()
    handoff = publication._downstream_handoff(work.request, result)
    assert (handoff is None) is waiting
    await publication.publish_triage_finding(work.request, result, [handoff] if handoff else [])
    add, _ = publication._terminal_labels(result)
    assert (JiraLabels.MANUAL_BRANCH_NEEDED.value in add) is waiting


@pytest.mark.asyncio
async def test_package_discovery_uses_current_labels_for_the_submitting_issue():
    work = make_work("RHEL-1")

    async def latest(path, params):
        assert path == "issue/RHEL-1" and "labels" in params["fields"]
        return {
            "fields": {"labels": [WAITING], "status": {"name": "New"}, "fixVersions": [{"name": "rhel-9.8"}]}
        }

    async def search(jql):
        assert 'component = "sample"' in jql
        assert "AND fixVersion in (" in jql
        assert 'key in ("RHEL-1", "RHEL-5")' in jql
        assert 'AND labels = "SecurityTracking" AND status in ("New", "Planning")' in jql
        return [
            JiraMember(work.issue, [], "New", ["rhel-9.8"]),
            JiraMember("RHEL-2", [], "New", ["rhel-9.8"]),
            JiraMember("RHEL-3", ["SecurityTracking"], "Planning", ["rhel-9.8"]),
            JiraMember("RHEL-4", ["SecurityTracking"], "In Progress", ["rhel-9.8"]),
            JiraMember("RHEL-5", [], "Done", ["rhel-9.8"]),
        ]

    flexmock(coordination).should_receive("jira_api_get").replace_with(latest)
    flexmock(coordination).should_receive("_search_members").replace_with(search)
    members = await coordination._discover(work.key, [work], ["RHEL-5"])
    by_issue = {member.issue: member for member in members}
    assert by_issue.keys() == {"RHEL-1", "RHEL-3", "RHEL-5"}
    assert by_issue[work.issue].labels == [WAITING]
    plan = await coordination._plan_package_stream(work.key, [work], ["RHEL-5"], by_issue)
    assert plan.members == ["RHEL-5"]
    plan = await coordination._plan_package_stream(
        work.key, [work], [], {key: by_issue[key] for key in ("RHEL-1", "RHEL-3")}
    )
    assert plan.missing_triage == {"RHEL-3": "initial"}


@pytest.mark.asyncio
async def test_bucket_barriers_and_sibling_submissions_are_isolated():
    standard = make_work("RHEL-1")
    sustaining = make_work("RHEL-2")
    sustaining.request.analysis.bucket = TriageBucket.SUSTAINING
    members = {
        "RHEL-1": JiraMember("RHEL-1", [WAITING], "New", ["rhel-9.8"]),
        "RHEL-2": JiraMember("RHEL-2", [WAITING, "sustaining"], "New", ["rhel-9.8"]),
        "RHEL-3": JiraMember("RHEL-3", [], "New", ["rhel-9.8"], "s1"),
        "RHEL-4": JiraMember("RHEL-4", ["sustaining"], "New", ["rhel-9.8"], "s2"),
    }
    plan = await coordination._plan_package_stream(standard.key, [standard, sustaining], [], members)
    assert plan.blockers["RHEL-1"].endswith("RHEL-3")
    assert plan.blockers["RHEL-2"].endswith("RHEL-4")
    assert plan.missing_triage == {"RHEL-3": "s1", "RHEL-4": {"updated": "s2", "bucket": "sustaining"}}

    members["RHEL-3"].labels = [JiraLabels.TRIAGED.value]
    plan = await coordination._plan_package_stream(
        standard.key, [standard, sustaining], plan.members, members
    )
    assert "RHEL-1" in plan.ready and "RHEL-2" not in plan.ready


@pytest.mark.asyncio
async def test_sustaining_sibling_submitted_with_bucket():
    seen = []

    async def submit(_client, intent, *, task_queue):
        seen.append((intent, task_queue))

    flexmock(coordination).should_receive("submit_triage_intent").replace_with(submit).once()
    await PackageStreamActivities(None, "control").submit_sibling_triage(
        {"RHEL-4": {"updated": "s2", "bucket": "sustaining"}}
    )
    assert seen[0][0].bucket == TriageBucket.SUSTAINING and seen[0][1] == "control"


@pytest.mark.asyncio
async def test_admitted_finding_keeps_bucket_after_jira_label_change():
    work = make_work("RHEL-1")
    work.request.analysis.bucket = TriageBucket.SUSTAINING
    member = JiraMember(work.issue, [WAITING], "New", ["rhel-9.8"])
    plan = await coordination._plan_package_stream(work.key, [work], [], {work.issue: member})
    assert work.issue in plan.ready
    assert not plan.missing_triage


@pytest.mark.asyncio
async def test_new_bucket_gets_its_own_snapshot_after_standard_started():
    standard, sustaining = make_work("RHEL-1"), make_work("RHEL-2")
    sustaining.request.analysis.bucket = TriageBucket.SUSTAINING
    members = {
        "RHEL-1": JiraMember("RHEL-1", [WAITING], "New", ["rhel-9.8"]),
        "RHEL-2": JiraMember("RHEL-2", [WAITING, "sustaining"], "New", ["rhel-9.8"]),
        "RHEL-3": JiraMember("RHEL-3", ["sustaining"], "New", ["rhel-9.8"]),
    }
    first = await coordination._plan_package_stream(standard.key, [standard], [], members)
    assert first.members == ["RHEL-1"] and "RHEL-1" in first.ready
    second = await coordination._plan_package_stream(
        standard.key, [standard, sustaining], first.members, members
    )
    assert "RHEL-1" in second.ready and second.blockers["RHEL-2"].endswith("RHEL-3")


def test_compatible_handoffs_do_not_combine_buckets():
    standard, sustaining = make_work("RHEL-1"), make_work("RHEL-2")
    sustaining.request.analysis.bucket = TriageBucket.SUSTAINING
    for item in (standard, sustaining):
        item.state.triage_result = TriageOutputSchema(
            resolution=Resolution.REBASE,
            data=RebaseData(package="sample", version="2.0", jira_issue=item.issue, fix_version="rhel-9.8.z"),
        )
    ready = {item.issue: PlannedRelease(item.handoffs.copy()) for item in (standard, sustaining)}
    coordination.combine_compatible_handoffs([standard, sustaining], ready)
    assert set(ready) == {"RHEL-1", "RHEL-2"}
