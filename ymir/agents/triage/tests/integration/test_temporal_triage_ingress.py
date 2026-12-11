"""Test concurrent triage submissions against Temporal."""

import asyncio
import os
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

import pytest
from flexmock import flexmock
from pydantic_ai.durable_exec.temporal import PydanticAIPlugin
from temporalio import activity, workflow
from temporalio.client import Client, WorkflowExecutionStatus, WorkflowFailureError, WorkflowUpdateFailedError
from temporalio.common import RetryPolicy
from temporalio.exceptions import ApplicationError
from temporalio.worker import Worker
from temporalio.worker.workflow_sandbox import SandboxedWorkflowRunner, SandboxRestrictions

from ymir.agents.temporal_worker_pods import WorkerPod
from ymir.agents.triage import ingress as ingress
from ymir.agents.triage import publication as publication
from ymir.agents.triage.analysis import TriageAnalysisRequest
from ymir.agents.triage.client import (
    TriageBucket,
    TriageIntent,
    submit_triage_admission,
    submit_triage_intent,
    triage_issue_workflow_id,
)
from ymir.agents.triage.ingress import TriageIngressWorkflow
from ymir.agents.triage.publication import TriagePublicationRequest, TriageRequestReceiptWorkflow
from ymir.common.constants import JiraLabels

ADDRESS = os.getenv("TEMPORAL_TEST_ADDRESS")
pytestmark = pytest.mark.skipif(not ADDRESS, reason="Set TEMPORAL_TEST_ADDRESS to a local Temporal server")


@pytest.mark.asyncio
async def test_ingress_serializes_requests_and_reports_failure(monkeypatch):
    client = await Client.connect(ADDRESS, plugins=[PydanticAIPlugin()])
    publisher = await Client.connect(ADDRESS)
    queue = f"triage-ingress-test-{uuid4().hex}"
    issue = f"RHEL-{uuid4().int}"
    monkeypatch.setenv("TEMPORAL_TRIAGE_CONTROL_QUEUE", queue)
    first_provisioned = asyncio.Event()
    release_first = asyncio.Event()
    steps = []
    pods = set()
    provisioning_attempts = []

    @activity.defn(name="prepare_triage_intent")
    async def prepare(intent: TriageIntent) -> TriagePublicationRequest:
        steps.append(("prepare", intent.request_id))
        return TriagePublicationRequest(
            TriageAnalysisRequest(issue, {}, 1, user_triggered=intent.triggered_by == "user"),
            intent.request_id,
            dry_run=intent.dry_run,
        )

    @activity.defn(name="check_triage_intent")
    async def check(request: TriagePublicationRequest, intent: TriageIntent) -> str | None:
        if intent.triggers:
            return "Fixture manual triage needs no analysis."
        return None

    @activity.defn(name="acknowledge_triage_request")
    async def acknowledge(request: TriagePublicationRequest, skipped: str | None) -> None:
        steps.append(("ack", request.request_id, skipped))

    @activity.defn(name="begin_triage_intent")
    async def begin(request: TriagePublicationRequest, intent: TriageIntent, skipped: bool) -> None:
        steps.append(("begin", intent.request_id, skipped))

    @activity.defn(name="provision_triage_pod")
    async def provision(pod: WorkerPod) -> None:
        attempt = activity.info().attempt
        provisioning_attempts.append(attempt)
        if attempt == 1:
            assert not pods
            pods.add(pod.name)
            steps.append(("provision", pod.name))
            first_provisioned.set()
            await release_first.wait()
        else:
            assert pods == {pod.name}
        # Exercise one retry and then a terminal error without waiting out the
        # production provisioning deadline.
        raise ApplicationError("Fixture pod startup failed", non_retryable=attempt > 1)

    @activity.defn(name="delete_triage_pod")
    async def delete(pod: WorkerPod) -> None:
        pods.remove(pod.name)
        steps.append(("delete", pod.name))

    async def post_comment(request: TriagePublicationRequest, step: str, body: str) -> None:
        assert step == "failed"
        steps.append(("failure", request.request_id, body))

    async def apply_labels(request: TriagePublicationRequest, add: list[str], remove: list[str]) -> None:
        assert add == [JiraLabels.TRIAGE_ERRORED.value]
        assert remove == [JiraLabels.TRIAGE_IN_PROGRESS.value]

    flexmock(ingress).should_receive("_post_comment").replace_with(post_comment).once()
    flexmock(ingress).should_receive("apply_triage_labels").replace_with(apply_labels).once()

    first = TriageIntent(issue, "cli:request", "user", dry_run=False)
    automatic = TriageIntent(issue.lower(), "discovery:fixture", "discovery", dry_run=False)
    manual = TriageIntent(
        issue,
        "jira:event-1",
        "user",
        dry_run=False,
        triggers={JiraLabels.TODO.value: "1"},
    )
    handle = publisher.get_workflow_handle(triage_issue_workflow_id(issue))
    async with Worker(
        client,
        task_queue=queue,
        workflows=[TriageIngressWorkflow, TriageRequestReceiptWorkflow],
        activities=[prepare, check, acknowledge, begin, provision, delete, ingress.record_triage_failure],
        workflow_runner=SandboxedWorkflowRunner(
            restrictions=SandboxRestrictions.default.with_passthrough_modules(
                TriageIngressWorkflow.__module__, TriageRequestReceiptWorkflow.__module__
            )
        ),
    ):
        assert await submit_triage_intent(publisher, first) == "accepted"
        await asyncio.wait_for(first_provisioned.wait(), timeout=15)
        active = await handle.describe()
        assert active.status == WorkflowExecutionStatus.RUNNING
        history = await handle.fetch_history()
        first_update = next(
            event.workflow_execution_update_accepted_event_attributes
            for event in history.events
            if event.HasField("workflow_execution_update_accepted_event_attributes")
            and event.workflow_execution_update_accepted_event_attributes.protocol_instance_id
            == first.update_id
        )
        assert first_update.accepted_request.input.name == "enqueue"
        with pytest.raises(WorkflowUpdateFailedError) as rejected:
            await submit_triage_intent(
                publisher,
                replace(automatic, request_id="different-bucket", bucket=TriageBucket.SUSTAINING),
            )
        assert "different bucket" in str(rejected.value.cause)
        assert await submit_triage_intent(publisher, automatic) == "coalesced"
        manual_result = asyncio.create_task(submit_triage_intent(publisher, manual, wait=True))
        async with asyncio.timeout(10):
            while True:
                history = await handle.fetch_history()
                if any(
                    event.HasField("workflow_execution_update_accepted_event_attributes")
                    and event.workflow_execution_update_accepted_event_attributes.protocol_instance_id
                    == manual.update_id
                    for event in history.events
                ):
                    break
                await asyncio.sleep(0.05)
        assert not manual_result.done()
        assert (await handle.describe()).run_id == active.run_id
        assert ("prepare", manual.request_id) not in steps
        release_first.set()
        with pytest.raises(WorkflowFailureError, match="Workflow execution failed"):
            await asyncio.wait_for(handle.result(), timeout=20)
        assert await manual_result == {
            "status": "skipped",
            "detail": "Fixture manual triage needs no analysis.",
            "output": None,
        }
        assert not pods
        assert provisioning_attempts == [1, 2]
        assert [(step[0], step[1]) for step in steps if step[0] not in {"provision", "delete"}] == [
            ("prepare", first.request_id),
            ("ack", first.request_id),
            ("begin", first.request_id),
            ("failure", first.request_id),
            ("prepare", manual.request_id),
            ("ack", manual.request_id),
            ("begin", manual.request_id),
        ]
        failure = next(step for step in steps if step[0] == "failure")
        assert active.run_id in failure[2]
        assert '"kind": "triage-failure"' in failure[2]
        repeated = await submit_triage_intent(publisher, manual, wait=True)
        assert repeated["status"] in {"skipped", "duplicate"}
        # A repeated Update can return its earlier response, even after the
        # workflow closed. The receipt also guards against a new Workflow Run.
        latest = await handle.describe()
        if latest.run_id != active.run_id:
            retry_handle = publisher.get_workflow_handle(handle.id, run_id=latest.run_id)
            assert await retry_handle.result() == [
                {"request_id": manual.request_id, "status": "duplicate", "detail": None, "preview": None}
            ]
        follow_up = TriageIntent(
            issue,
            "jira:event-2",
            "user",
            dry_run=False,
            triggers={JiraLabels.TODO.value: "2"},
        )
        assert await submit_triage_intent(publisher, follow_up) == "accepted"
        latest = await handle.describe()
        assert latest.run_id != active.run_id
        follow_up_handle = publisher.get_workflow_handle(handle.id, run_id=latest.run_id)
        result = await asyncio.wait_for(follow_up_handle.result(), timeout=20)
        assert [(item["request_id"], item["status"]) for item in result] == [
            (follow_up.request_id, "skipped")
        ]
        assert len([step for step in steps if step[:2] == ("ack", manual.request_id)]) == 1


@pytest.mark.asyncio
async def test_admission_outcome_survives_closed_run_and_corrected_bucket(monkeypatch):
    client = await Client.connect(ADDRESS, plugins=[PydanticAIPlugin()])
    queue = f"triage-admission-result-{uuid4().hex}"
    issue = f"RHEL-{uuid4().int}"
    monkeypatch.setenv("TEMPORAL_TRIAGE_CONTROL_QUEUE", queue)
    created = asyncio.Event()
    release = asyncio.Event()
    begun = []

    @activity.defn(name="prepare_triage_intent")
    async def prepare(intent: TriageIntent) -> TriagePublicationRequest:
        return TriagePublicationRequest(
            TriageAnalysisRequest(issue, {}, 1, bucket=intent.bucket), intent.request_id, dry_run=False
        )

    @activity.defn(name="check_triage_intent")
    async def check(request: TriagePublicationRequest, intent: TriageIntent) -> str | None:
        return ingress.TriageSkipReason.BUCKET_MISMATCH if intent.bucket == TriageBucket.STANDARD else None

    @activity.defn(name="begin_triage_intent")
    async def begin(request: TriagePublicationRequest, intent: TriageIntent, skipped: bool) -> None:
        begun.append((intent.request_id, skipped))

    @activity.defn(name="provision_triage_pod")
    async def provision(pod: WorkerPod) -> None:
        created.set()
        await release.wait()
        raise ApplicationError("Fixture stop", non_retryable=True)

    @activity.defn(name="delete_triage_pod")
    async def delete(pod: WorkerPod) -> None:
        pass

    @activity.defn(name="record_triage_failure")
    async def fail(request: TriagePublicationRequest, run_id: str) -> None:
        pass

    def receipt(intent):
        request = TriagePublicationRequest(
            TriageAnalysisRequest(issue, {}, 1), intent.request_id, dry_run=False
        )
        return request.receipt_workflow_id()

    standard = TriageIntent(issue, "fixture:standard", "retry", dry_run=False)
    sustaining = TriageIntent(
        issue, "fixture:sustaining", "retry", dry_run=False, bucket=TriageBucket.SUSTAINING
    )
    async with Worker(
        client,
        task_queue=queue,
        workflows=[TriageIngressWorkflow, TriageRequestReceiptWorkflow],
        activities=[prepare, check, begin, provision, delete, fail],
        workflow_runner=SandboxedWorkflowRunner(
            restrictions=SandboxRestrictions.default.with_passthrough_modules(
                TriageIngressWorkflow.__module__, TriageRequestReceiptWorkflow.__module__
            )
        ),
    ):
        skipped = await submit_triage_admission(client, standard, receipt_workflow_id=receipt(standard))
        assert skipped == {"status": "skipped", "detail": ingress.TriageSkipReason.BUCKET_MISMATCH.value}
        first = client.get_workflow_handle(triage_issue_workflow_id(issue))
        await asyncio.wait_for(first.result(), timeout=15)
        # A lost script response must recover the same decision even after the
        # ingress closes, rather than starting a new duplicate workflow.
        assert (
            await submit_triage_admission(client, standard, receipt_workflow_id=receipt(standard)) == skipped
        )
        assert begun == []

        admitted = await submit_triage_admission(client, sustaining, receipt_workflow_id=receipt(sustaining))
        assert admitted == {"status": "admitted", "detail": None}
        await asyncio.wait_for(created.wait(), timeout=15)
        assert begun == [(sustaining.request_id, False)]
        result = await submit_triage_admission(client, sustaining, receipt_workflow_id=receipt(sustaining))
        assert result == admitted
        release.set()
        with pytest.raises(WorkflowFailureError):
            await asyncio.wait_for(client.get_workflow_handle(first.id).result(), timeout=15)
        result = await submit_triage_admission(client, sustaining, receipt_workflow_id=receipt(sustaining))
        assert result == admitted
        assert begun == [(sustaining.request_id, False)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "failures", "publication_started", "expected_status"),
    [
        ("activity", 1, False, "completed"),
        ("finding", 1, False, "completed"),
        ("activity", 3, False, "failed"),
        ("finding", 3, False, "failed"),
        ("activity", 3, True, "failed"),
        ("activity", 0, False, "skipped"),
    ],
)
async def test_ingress_retries_failed_triage_attempts_before_publication(
    monkeypatch, failure, failures, publication_started, expected_status
):
    client = await Client.connect(ADDRESS, plugins=[PydanticAIPlugin()])
    queue = f"triage-retry-test-{uuid4().hex}"
    issue = f"RHEL-{uuid4().int}"
    monkeypatch.setenv("TEMPORAL_TRIAGE_CONTROL_QUEUE", queue)
    monkeypatch.setattr(publication, "TRIAGE_RETRY_INITIAL_DELAY", timedelta(milliseconds=1), raising=False)
    events = []
    attempts = 0

    @activity.defn(name="prepare_triage_intent")
    async def prepare(intent: TriageIntent) -> TriagePublicationRequest:
        events.append(("prepare", intent.request_id))
        return TriagePublicationRequest(
            TriageAnalysisRequest(issue, {}, 1, user_triggered=True), intent.request_id, dry_run=False
        )

    @activity.defn(name="check_triage_intent")
    async def check(request: TriagePublicationRequest, intent: TriageIntent) -> str | None:
        events.append(("check", intent.request_id))
        return None

    @activity.defn(name="acknowledge_triage_request")
    async def acknowledge(request: TriagePublicationRequest, skipped: str | None) -> None:
        events.append(("ack", request.request_id))

    @activity.defn(name="begin_triage_intent")
    async def begin(request: TriagePublicationRequest, intent: TriageIntent, skipped: bool) -> None:
        events.append(("begin", intent.request_id))

    @activity.defn(name="provision_triage_pod")
    async def provision(pod: WorkerPod) -> None:
        assert pod.priority
        events.append(("create", pod.name))

    @activity.defn(name="watch_triage_pod")
    async def watch(pod: WorkerPod) -> None:
        await asyncio.Event().wait()

    @activity.defn(name="delete_triage_pod")
    async def delete(pod: WorkerPod) -> None:
        events.append(("delete", pod.name))

    @activity.defn(name="triage_retry_test_failure")
    async def fail_activity() -> None:
        raise ApplicationError("Transient fixture failure")

    @activity.defn(name="record_triage_failure")
    async def record_failure(request: TriagePublicationRequest, run_id: str) -> None:
        events.append(("terminal", request.request_id))

    @activity.defn(name="apply_triage_labels")
    async def apply_labels(request: TriagePublicationRequest, add: list[str], remove: list[str]) -> None:
        assert not add and remove == [JiraLabels.TRIAGE_IN_PROGRESS.value]
        events.append(("clear-in-progress", request.request_id))

    async def run_request(request, execution_id, *, task_queue, on_publication=None):
        nonlocal attempts
        attempts += 1
        events.append(("attempt", execution_id))
        if publication_started:
            assert on_publication is not None
            on_publication()
        if attempts <= failures:
            if failure == "finding":
                raise ApplicationError("Fixture error finding", type="TriageErrorFinding", non_retryable=True)
            await workflow.execute_activity(
                fail_activity,
                task_queue=queue,
                start_to_close_timeout=timedelta(seconds=5),
                retry_policy=RetryPolicy(maximum_attempts=1),
            )
        return publication.TriagePublicationResult(
            None,
            [],
            False,
            skipped_reason="Issue closed while waiting." if expected_status == "skipped" else None,
        )

    monkeypatch.setattr(publication, "_run_request", run_request)
    intent = TriageIntent(
        issue, "retry-fixture", "user", dry_run=False, triggers={JiraLabels.TODO.value: "event"}
    )
    async with Worker(
        client,
        task_queue=queue,
        workflows=[TriageIngressWorkflow, TriageRequestReceiptWorkflow],
        activities=[
            prepare,
            check,
            acknowledge,
            begin,
            provision,
            watch,
            delete,
            fail_activity,
            record_failure,
            apply_labels,
        ],
        workflow_runner=SandboxedWorkflowRunner(
            restrictions=SandboxRestrictions.default.with_passthrough_modules(
                TriageIngressWorkflow.__module__, TriageRequestReceiptWorkflow.__module__
            )
        ),
    ):
        result = await asyncio.wait_for(submit_triage_intent(client, intent, wait=True), timeout=30)
        assert result["status"] == expected_status, (result, events)
        handle = client.get_workflow_handle(triage_issue_workflow_id(issue))
        if expected_status == "failed":
            with pytest.raises(WorkflowFailureError):
                await asyncio.wait_for(handle.result(), timeout=10)
        else:
            await asyncio.wait_for(handle.result(), timeout=10)
        expected_attempts = 1 if publication_started else min(failures + 1, 3)
        assert attempts == expected_attempts, (result, events)
        assert [name for name, _ in events if name in {"prepare", "check", "ack", "begin"}] == [
            "prepare",
            "check",
            "ack",
            "begin",
        ]
        assert sum(name == "terminal" for name, _ in events) == (expected_status == "failed")
        assert sum(name == "clear-in-progress" for name, _ in events) == (expected_status == "skipped")
        created = [value for name, value in events if name == "create"]
        deleted = [value for name, value in events if name == "delete"]
        assert len(created) == expected_attempts == len(set(created))
        assert deleted == created
        for index in range(1, len(created)):
            assert events.index(("delete", created[index - 1])) < events.index(("create", created[index]))
        history = await handle.fetch_history()
        receipts = [
            event.start_child_workflow_execution_initiated_event_attributes
            for event in history.events
            if event.HasField("start_child_workflow_execution_initiated_event_attributes")
            and event.start_child_workflow_execution_initiated_event_attributes.workflow_type.name
            == "TriageRequestReceiptWorkflow"
        ]
        assert len(receipts) == 1
        retry_delays = [
            event.timer_started_event_attributes.start_to_fire_timeout.ToTimedelta()
            for event in history.events
            if event.HasField("timer_started_event_attributes")
        ]
        assert retry_delays == [timedelta(milliseconds=2**index) for index in range(expected_attempts - 1)]
