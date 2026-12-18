"""Collect and release one batch of completed triage findings per package stream."""

import asyncio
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
from temporalio.client import WithStartWorkflowOperation, WorkflowUpdateFailedError, WorkflowUpdateStage
from temporalio.common import WorkflowIDConflictPolicy
from temporalio.exceptions import ActivityError, ApplicationError, is_cancelled_exception
from temporalio.service import RPCError, RPCStatusCode

from ymir.agents.triage.agent import TriageState, read_rebuild_buildroot
from ymir.agents.triage.analysis import TriageAnalysisResult, _gateway
from ymir.agents.triage.client import TriageBucket, TriageIntent, submit_triage_intent
from ymir.agents.triage.coordination_findings import SiblingCandidate, load_coordination_snapshot
from ymir.agents.triage.provisioning import read_positive_seconds
from ymir.agents.triage.publication import (
    WRITE_RETRY,
    CoordinatedTriage,
    PackageStream,
    RedisHandoff,
    _downstream_handoff,
    _publish_triage_finding,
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
    sibling_window: timedelta = SIBLING_WINDOW


def configured_sibling_window() -> timedelta:
    return read_positive_seconds("YMIR_TRIAGE_SIBLING_WINDOW_SECONDS", SIBLING_WINDOW)


@workflow.defn
class PackageStreamWorkflow:
    @workflow.init
    def __init__(self, state: PackageStreamRun):
        self.state = state
        self.pending: dict[str, CoordinatedTriage] = {}
        self.awaiting_siblings: set[str] = set()
        self.deadline: float | None = None
        self.sealed = False

    @workflow.update
    def collect(self, item: CoordinatedTriage, startup_id: str) -> str:
        if self.state.startup_id != startup_id:
            return "abandoned"
        if self.sealed or (self.deadline is not None and workflow.time() >= self.deadline):
            return "sealed"
        if self.deadline is None:
            self.deadline = workflow.time() + self.state.sibling_window.total_seconds()
        self.pending.setdefault(item.issue, item)
        self.awaiting_siblings.discard(item.issue)
        return "accepted"

    @workflow.signal
    def sibling_finished(self, issue: str, finding: CoordinatedTriage | None) -> None:
        if issue not in self.awaiting_siblings or self.sealed or workflow.time() >= self.deadline:
            return
        if finding is not None and finding.issue == issue and finding.key == self.state.key:
            self.pending.setdefault(issue, finding)
        self.awaiting_siblings.discard(issue)

    @workflow.query
    def status(self) -> dict:
        return {
            "pending": sorted(self.pending),
            "awaiting_siblings": sorted(self.awaiting_siblings),
            "deadline": self.deadline,
            "sealed": self.sealed,
        }

    async def _wait_for_siblings(self, candidates: list[SiblingCandidate], deadline: float) -> None:
        remaining = deadline - workflow.time()
        if not candidates or remaining <= 0:
            return
        self.awaiting_siblings.update(item.issue for item in candidates)
        info = workflow.info()
        submit = workflow.start_activity_method(
            PackageStreamActivities.submit_sibling_triages,
            args=[self.state.startup_id, info.workflow_id, info.run_id, candidates],
            schedule_to_close_timeout=timedelta(seconds=remaining),
            start_to_close_timeout=timedelta(seconds=min(remaining, 60)),
            retry_policy=WRITE_RETRY,
        )
        try:
            await workflow.wait_condition(
                lambda: not self.awaiting_siblings or submit.done(), timeout=remaining
            )
            if not self.awaiting_siblings:
                return
            try:
                self.awaiting_siblings.difference_update(await submit)
            except ActivityError as error:
                if is_cancelled_exception(error):
                    raise
                # Some submissions may have been accepted before the activity failed.
                workflow.logger.warning("Could not confirm all sibling submissions: %s", error)
            remaining = deadline - workflow.time()
            if self.awaiting_siblings and remaining > 0:
                await workflow.wait_condition(lambda: not self.awaiting_siblings, timeout=remaining)
        except TimeoutError:
            workflow.logger.info("Sibling triage deadline reached for %s", sorted(self.awaiting_siblings))
        finally:
            if not submit.done():
                submit.cancel()

    @workflow.run
    async def run(self, state: PackageStreamRun) -> None:
        if workflow.info().workflow_id != state.key.workflow_id:
            raise ApplicationError("Expected the canonical package-stream workflow ID", non_retryable=True)
        await workflow.wait_condition(lambda: self.deadline is not None)
        first = next(iter(self.pending.values()))
        snapshot = await _run_activity(
            load_coordination_snapshot,
            state.key,
            first.issue,
            None if first.request.analysis.user_triggered else state.started_at,
        )
        # Snapshot findings take precedence over arrivals during the Jira read.
        self.pending.update({item.issue: item for item in snapshot.findings if item.issue != first.issue})
        buckets = {item.request.analysis.bucket for item in self.pending.values()}
        await self._wait_for_siblings(
            [
                item
                for item in snapshot.candidates
                if item.issue not in self.pending and item.bucket in buckets
            ],
            self.deadline,
        )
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
                PackageStreamRun(item.key, self.startup_id, self.started_at, configured_sibling_window()),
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
    async def submit_sibling_triages(
        self, startup_id: str, workflow_id: str, run_id: str, candidates: list[SiblingCandidate]
    ) -> list[str]:
        """Submit through regular triage ingress and let that workflow report completion."""
        if startup_id != self.startup_id:
            raise ApplicationError(
                "Batch abandoned after coordination controller restart", non_retryable=True
            )

        async def submit(candidate: SiblingCandidate) -> str | None:
            intent = TriageIntent(
                candidate.issue,
                f"sibling:{run_id}",
                "discovery",
                dry_run=False,
                bucket=candidate.bucket,
                coordination_workflow_id=workflow_id,
                coordination_run_id=run_id,
            )
            try:
                with _independent_trace():
                    await submit_triage_intent(self.client, intent, task_queue=self.queue)
            except WorkflowUpdateFailedError as error:
                activity.logger.info("Sibling triage was rejected for %s: %s", candidate.issue, error)
                return candidate.issue
            return None

        # Complete the other submissions even if one RPC needs an activity retry.
        results = await asyncio.gather(*(submit(item) for item in candidates), return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result
        return [result for result in results if isinstance(result, str)]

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
                result = TriageAnalysisResult(work.state, follow_up_requested=True)
                if work.state.triage_result.resolution == Resolution.POSTPONED_DEPENDENCY:
                    # The dependency sweep reads the latest triage comment as soon as the label is visible.
                    await _publish_triage_finding(
                        work.request, result, work.handoffs, step="rebuild-postponement"
                    )
                add, remove = _terminal_labels(result)
                await apply_triage_labels(work.request, add, remove)
        for handoff in remaining:
            await enqueue_triage_handoff(handoff)
