"""Collect and release one batch of completed triage findings per package stream."""

import os
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import uuid4

from aiohttp import ClientResponseError
from opentelemetry import baggage
from opentelemetry import context as otel_context
from temporalio import activity, workflow
from temporalio.client import WithStartWorkflowOperation, WorkflowUpdateStage
from temporalio.common import WorkflowIDConflictPolicy
from temporalio.exceptions import ApplicationError
from temporalio.service import RPCError, RPCStatusCode

from ymir.agents.triage.agent import TriageState, read_rebuild_buildroot
from ymir.agents.triage.analysis import TriageAnalysisResult, _gateway
from ymir.agents.triage.client import TriageBucket
from ymir.agents.triage.coordination_findings import load_reusable_findings
from ymir.agents.triage.publication import (
    CoordinatedTriage,
    PackageStream,
    RedisHandoff,
    _downstream_handoff,
    _run_activity,
    _task_handoff,
    _terminal_labels,
    apply_triage_labels,
    enqueue_triage_handoff,
    stream_rank,
)
from ymir.common.base_utils import redis_client
from ymir.common.constants import JiraLabels, is_sustaining_issue
from ymir.common.jira_api import jira_api_get
from ymir.common.models import (
    ConsolidatedIssue,
    PostponedData,
    RebaseData,
    RebuildData,
    Resolution,
    Task,
    TriageOutputSchema,
)

SIBLING_WINDOW = timedelta(minutes=20)
_HANDOFF_LABELS = {
    JiraLabels.TRIAGED_REBASE.value,
    JiraLabels.TRIAGED_REBUILD.value,
    JiraLabels.REBASED.value,
    JiraLabels.REBUILT.value,
    JiraLabels.MERGED.value,
}


@dataclass
class PlannedRelease:
    handoffs: list[RedisHandoff]
    siblings: list[CoordinatedTriage] = field(default_factory=list)


def combine_compatible_handoffs(pending: list[CoordinatedTriage], ready: dict[str, PlannedRelease]) -> None:
    """Group ready rebases by target version and rebuilds by dependency and side tag.

    A maintainer-triggered finding takes priority as batch primary. Within a
    trigger mode, Jira-key order breaks ties. Backports keep individual handoffs.
    """
    groups = {}
    for item in sorted(pending, key=lambda work: work.issue):
        if item.issue not in ready:
            continue
        data = item.state.triage_result.data
        if isinstance(data, RebaseData):
            kind = ("rebase", data.version)
        elif isinstance(data, RebuildData) and data.dependency_issue and data.dependency_component:
            kind = ("rebuild", data.dependency_issue, data.dependency_component, data.side_tag)
        else:
            continue
        groups.setdefault((item.request.analysis.bucket, *kind), []).append(item)

    for group in groups.values():
        if len(group) < 2:
            continue
        # The shared downstream task inherits the primary's queue and trigger mode.
        # Give an explicit request priority, using Jira key order within each mode.
        primary = next((item for item in group if item.request.analysis.user_triggered), group[0])
        siblings = [item for item in group if item is not primary]
        decision = ready[primary.issue]
        resolution = primary.state.triage_result.resolution.value
        for index, handoff in enumerate(decision.handoffs):
            if handoff.purpose != resolution:
                continue
            state = TriageState.model_validate(Task.model_validate_json(handoff.payload).metadata)
            finding = state.triage_result
            for sibling in siblings:
                data = sibling.state.triage_result.data
                finding.data.consolidated_issues.append(
                    ConsolidatedIssue(
                        issue_key=sibling.issue,
                        cve_id=data.cve_id,
                        dependency_issue=getattr(data, "dependency_issue", None),
                        dependency_component=getattr(data, "dependency_component", None),
                    )
                )
            decision.handoffs[index] = _task_handoff(
                primary.request, handoff.destination, state.model_dump(mode="json"), handoff.purpose
            )
        decision.siblings = siblings
        for sibling in siblings:
            sibling_plan = ready.pop(sibling.issue)
            decision.handoffs.extend(
                handoff for handoff in sibling_plan.handoffs if handoff.purpose != resolution
            )


async def _postpone_rebuild(item: CoordinatedTriage) -> CoordinatedTriage:
    output = item.state.triage_result
    data = output.data
    if not isinstance(data, RebuildData) or not (data.dependency_issue or data.dependency_component):
        return item
    if not data.dependency_issue or not data.dependency_component:
        raise ApplicationError("Incomplete rebuild dependency", non_retryable=True)

    async with _gateway(item.issue, item.request.analysis.config_override) as tools:
        dependency = await read_rebuild_buildroot(item.state, tools)
    if dependency and dependency[0]:
        return item

    postponed = TriageOutputSchema(
        resolution=Resolution.POSTPONED_DEPENDENCY,
        confidence=output.confidence,
        data=PostponedData(
            summary=f"Waiting for {data.dependency_component} from {data.dependency_issue} in the buildroot.",
            jira_issue=item.issue,
            pending_issues=[data.dependency_issue],
            blocker_references=[data.dependency_issue],
            package=data.package,
            fix_version=data.fix_version,
            cve_id=data.cve_id,
            dependency_issue=data.dependency_issue,
            dependency_component=data.dependency_component,
        ),
    )
    state = item.state.model_copy(update={"triage_result": postponed})
    handoff = _downstream_handoff(item.request, TriageAnalysisResult(state, follow_up_requested=True))
    return replace(item, state=state, handoffs=[handoff] if handoff else [])


@activity.defn
async def plan_batch(findings: list[CoordinatedTriage]) -> list[CoordinatedTriage]:
    """Recheck Jira state at release while retaining the frozen findings."""
    ready = []
    for item in findings:
        try:
            fields = (
                await jira_api_get(f"issue/{item.issue}", params={"fields": "labels,status,fixVersions"})
            )["fields"]
        except ClientResponseError as error:
            if error.status not in {403, 404, 410}:
                raise
            continue
        labels = fields["labels"]
        version = stream_rank(item.key.version)
        if (
            fields["status"]["name"] in {"Closed", "Done", "Resolved"}
            or _HANDOFF_LABELS.intersection(labels)
            or any(label.endswith("_in_progress") for label in labels)
            or is_sustaining_issue(labels) != (item.request.analysis.bucket == TriageBucket.SUSTAINING)
            or not any(stream_rank(current["name"]) == version for current in fields["fixVersions"])
        ):
            continue
        ready.append(await _postpone_rebuild(item))
    return ready


@dataclass
class PackageStreamRun:
    key: PackageStream
    startup_id: str
    started_at: float


@workflow.defn
class PackageStreamWorkflow:
    @workflow.init
    def __init__(self, state: PackageStreamRun):
        self.state = state
        self.pending: dict[str, CoordinatedTriage] = {}
        self.deadline: float | None = None
        self.sealed = False

    @workflow.update
    def collect(self, item: CoordinatedTriage, startup_id: str) -> str:
        if self.state.startup_id != startup_id:
            return "abandoned"
        if self.sealed or (self.deadline is not None and workflow.time() >= self.deadline):
            return "sealed"
        if self.deadline is None:
            self.deadline = workflow.time() + SIBLING_WINDOW.total_seconds()
        self.pending.setdefault(item.issue, item)
        return "accepted"

    @workflow.query
    def status(self) -> dict:
        return {"pending": sorted(self.pending), "deadline": self.deadline, "sealed": self.sealed}

    @workflow.run
    async def run(self, state: PackageStreamRun) -> None:
        if workflow.info().workflow_id != state.key.workflow_id:
            raise ApplicationError("Expected the canonical package-stream workflow ID", non_retryable=True)
        await workflow.wait_condition(lambda: self.deadline is not None)
        first = next(iter(self.pending.values()))
        siblings = await _run_activity(
            load_reusable_findings,
            state.key,
            first.issue,
            None if first.request.analysis.user_triggered else state.started_at,
        )
        # Snapshot findings take precedence over arrivals during the Jira read.
        self.pending.update({item.issue: item for item in siblings if item.issue != first.issue})
        await workflow.sleep(max(0.0, self.deadline - workflow.time()))
        self.sealed = True
        items = await _run_activity(plan_batch, list(self.pending.values()))
        ready = {item.issue: PlannedRelease(item.handoffs.copy()) for item in items}
        combine_compatible_handoffs(items, ready)
        by_issue = {item.issue: item for item in items}
        for issue, plan in ready.items():
            await _run_activity(
                PackageStreamActivities.release_batch_item, state.startup_id, by_issue[issue], plan
            )


@contextmanager
def _independent_trace(workflow_name: str | None = None):
    """Start a fresh trace without inheriting the submitting workflow's Jira baggage."""
    context = otel_context.Context()
    if workflow_name:
        context = baggage.set_baggage("workflow.name", workflow_name, context=context)
    token = otel_context.attach(context)
    try:
        yield
    finally:
        otel_context.detach(token)


class PackageStreamActivities:
    def __init__(self, client, queue: str):
        self.client = client
        self.queue = queue
        self.startup_id = uuid4().hex
        self.started_at = datetime.now(UTC).timestamp()

    @activity.defn
    async def submit_package_coordination(self, item: CoordinatedTriage) -> None:
        if activity.in_activity() and activity.info().scheduled_time.timestamp() < self.started_at:
            # A retried registration from the previous controller must not open a new batch.
            return
        with _independent_trace(PackageStreamWorkflow.__name__):
            start = WithStartWorkflowOperation(
                PackageStreamWorkflow.run,
                PackageStreamRun(item.key, self.startup_id, self.started_at),
                id=item.key.workflow_id,
                task_queue=self.queue,
                id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
            )
            update = await self.client.start_update_with_start_workflow(
                PackageStreamWorkflow.collect,
                args=[item, self.startup_id],
                start_workflow_operation=start,
                wait_for_stage=WorkflowUpdateStage.COMPLETED,
                rpc_timeout=timedelta(seconds=20),
            )
            decision = await update.result()
            if decision == "accepted":
                return
            if decision == "abandoned":
                old_run = self.client.get_workflow_handle(item.key.workflow_id, run_id=update.workflow_run_id)
                try:
                    await old_run.terminate("Package coordination controller restarted")
                except RPCError as error:
                    if error.status != RPCStatusCode.NOT_FOUND:
                        raise
            raise ApplicationError("Previous package coordination batch is closing")

    @activity.defn
    async def release_batch_item(
        self, startup_id: str, item: CoordinatedTriage, release: PlannedRelease
    ) -> None:
        if startup_id != self.startup_id:
            raise ApplicationError(
                "Batch abandoned after coordination controller restart", non_retryable=True
            )

        if not release.handoffs:
            return

        # Accepted handoffs allow retries to resume without replaying Jira labels.
        async with redis_client(os.environ["REDIS_URL"]) as redis:
            receipts = await redis.mget([handoff.receipt_key for handoff in release.handoffs])
        remaining = []
        for handoff, receipt in zip(release.handoffs, receipts, strict=True):
            if receipt is None:
                remaining.append(handoff)
                continue
            fingerprint = sha256(handoff.payload.encode()).hexdigest()
            if receipt not in (fingerprint, fingerprint.encode()):
                raise ApplicationError(
                    "A different payload already owns the triage handoff receipt", non_retryable=True
                )

        if len(remaining) == len(release.handoffs):
            for work in [item, *release.siblings]:
                add, remove = _terminal_labels(TriageAnalysisResult(work.state, follow_up_requested=True))
                await apply_triage_labels(work.request, add, remove)
        for handoff in remaining:
            await enqueue_triage_handoff(handoff)
