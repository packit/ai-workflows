"""Coordinate downstream fix handoffs for triaged issues in one package stream.

When a live triage run has a downstream fix to hand off, it records a finding
in Jira, adds a request-specific Jira label and the display label
``ymir_triage_waiting_for_coordination``, and sends its handoffs to the Temporal
workflow identified by the package, downstream component, normalized
RHEL stream, dist-git namespace, and target branch. The coordinator discovers
new security-tracking siblings in New or Planning and gives its snapshot 20
minutes to finish triage.
It normally checks every 15 minutes and wakes early on a new finding. After
the deadline it plans from the findings it has received. Jira validation and
rebuild dependency checks continue to apply.

Monitoring
----------
Find the workflow ID in the Jira finding and query its state with
``temporal workflow query --workflow-id "$workflow_id" --type status``.
Inspect the sibling snapshot (``members``), findings still awaiting handoff
(``pending``), ``blockers``, and ``sibling_deadline`` (Unix seconds).
In Temporal history, check planner and release activity retries and compare
the released Jira keys with the issues linked on the downstream MR. A prepared
batch keeps its original handoffs across release retries. After Valkey accepts
the handoffs, Jira label cleanup retries separately from stream planning and
appears under ``label_cleanup`` in the workflow status. Coordination history
is in Temporal. Individual sibling analyses have separate traces.

Recovering split rebase batches
-------------------------------
Late findings can produce a second batch for the same package stream after
the first handoff has left. Issues that target another version or branch can
also require a separate batch. Check both batches in Temporal and verify
their Jira labels, downstream handoffs, and GitLab MRs before resubmitting.
If both MRs already exist, reconcile the Jira links and builds with the MR
that should carry the fixes in GitLab. The coordinator groups available
findings at release. If any dispatched work still needs to be replaced,
resolve the previous downstream work before requesting fresh triage for the
affected issues with ``ymir_todo``.

For orphaned, undelivered findings, run
``oc exec deployment/triage-controller -- python3 -m ymir.agents.triage.admin recover-coordination``.
Review the command's output before retrying by hand. It skips active owners
and flags signs of downstream work for inspection. Recovery discovers issues
from the Valkey index and Jira display label. It verifies the corresponding
Jira finding and request label before retrying. Older findings use the display
label for verification.

When a rebase already exists
----------------------------
If the target version appears to be shipped already, verify the completed
Brew build for the affected package and release stream. Record its NVR in
Jira's Fixed in Build for each affected issue it actually fixes. For a fresh
triage, provide the completed Jira issue whose Fixed in Build matches that
NVR. Triage can verify the existing build and publish an already-fixed result
without another rebase. Incomplete or inconsistent evidence leads to a
clarification request.
"""

import asyncio
import json
import os
import re
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import timedelta
from hashlib import sha256
from typing import Literal

from aiohttp import ClientResponseError
from opentelemetry import baggage
from opentelemetry import context as otel_context
from temporalio import activity, workflow
from temporalio.client import WorkflowExecutionStatus
from temporalio.common import RetryPolicy, WorkflowIDConflictPolicy
from temporalio.exceptions import ApplicationError, FailureError
from temporalio.service import RPCError, RPCStatusCode

from ymir.agents.triage.agent import TriageState, read_rebuild_buildroot
from ymir.agents.triage.analysis import _gateway
from ymir.agents.triage.client import (
    TriageBucket,
    TriageIntent,
    submit_triage_intent,
    triage_issue_workflow_id,
)
from ymir.agents.triage.coordination_ownership import (
    clear_coordination_owner,
    coordination_wait_label,
    is_coordination_wait_label,
    list_coordination_owners,
)
from ymir.agents.triage.publication import (
    PackageStream,
    RedisHandoff,
    TriagePublicationRequest,
    _run_activity,
    _task_handoff,
    apply_triage_labels,
    enqueue_triage_handoff,
    stream_rank,
)
from ymir.common.base_utils import redis_client
from ymir.common.constants import JiraLabels, is_sustaining_issue
from ymir.common.jira_api import jira_api_get, jira_api_post
from ymir.common.models import ConsolidatedIssue, RebaseData, RebuildData, Resolution, Task
from ymir.common.version_utils import get_fix_version_variants

WAIT_INTERVAL = timedelta(minutes=15)
SIBLING_WINDOW = timedelta(minutes=20)
WAITING = JiraLabels.TRIAGE_COORDINATION_WAITING.value
_SECURITY_LABEL = "SecurityTracking"
_SIBLING_STATUSES = ("New", "Planning")
_JIRA_FIELDS = ["labels", "status", "fixVersions", "updated"]
_JIRA_RECORD = re.compile(r"\{code:json\}\s*(\{.*?\})\s*\{code\}", re.DOTALL)
_TRIAGED = frozenset(
    {
        WAITING,
        JiraLabels.TRIAGED_NOT_AFFECTED.value,
        JiraLabels.TRIAGED_ALREADY_FIXED.value,
        JiraLabels.TRIAGED.value,
        JiraLabels.TRIAGED_BACKPORT.value,
        JiraLabels.TRIAGED_REBASE.value,
        JiraLabels.TRIAGED_REBUILD.value,
        JiraLabels.REBASED.value,
        JiraLabels.BACKPORTED.value,
        JiraLabels.REBUILT.value,
        JiraLabels.MERGED.value,
        JiraLabels.TRIAGE_ERRORED.value,
        JiraLabels.MANUAL_BRANCH_NEEDED.value,
        JiraLabels.NEEDS_ATTENTION.value,
        *JiraLabels.deferred_triage_labels(),
        *JiraLabels.postponement_labels(),
    }
)


@dataclass
class CoordinatedTriage:
    key: PackageStream
    request: TriagePublicationRequest
    state: TriageState
    handoffs: list[RedisHandoff]
    request_owned: bool = False

    @property
    def issue(self) -> str:
        return self.request.analysis.jira_issue


def _jira_literal(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


@dataclass
class JiraMember:
    issue: str
    labels: list[str]
    status: str
    versions: list[str]
    updated: str = "initial"

    @classmethod
    def from_fields(cls, issue: str, fields: dict):
        labels = fields["labels"]
        return cls(
            issue,
            labels,
            fields["status"]["name"],
            [version["name"] for version in fields["fixVersions"]],
            fields.get("updated") or "initial",
        )

    @property
    def triaged(self) -> bool:
        return self.status in {"Closed", "Done"} or (
            JiraLabels.TRIAGE_IN_PROGRESS.value not in self.labels
            and bool(_TRIAGED.intersection(self.labels))
        )

    @property
    def bucket(self) -> TriageBucket:
        return TriageBucket.SUSTAINING if is_sustaining_issue(self.labels) else TriageBucket.STANDARD


def _snapshot_entry(issue: str, bucket: TriageBucket) -> str:
    # Unprefixed entries preserve existing workflow histories and status data.
    return f"sustaining:{issue}" if bucket == TriageBucket.SUSTAINING else issue


def _snapshot_identity(entry: str) -> tuple[str, TriageBucket]:
    if entry.startswith("sustaining:"):
        return entry.removeprefix("sustaining:"), TriageBucket.SUSTAINING
    return entry, TriageBucket.STANDARD


async def _search_members(jql: str) -> list[JiraMember]:
    members = {}
    token = None
    for _ in range(10):
        query = {"jql": jql, "fields": _JIRA_FIELDS, "maxResults": 100}
        if token:
            query["nextPageToken"] = token
        page = await jira_api_post("search/jql", json=query, api_version="3", decode_response=True)
        for item in page["issues"]:
            members[item["key"]] = JiraMember.from_fields(item["key"], item["fields"])
        if page.get("isLast") is True:
            return list(members.values())
        next_token = page.get("nextPageToken")
        if not next_token or next_token == token:
            break
        token = next_token
    raise ApplicationError("Incomplete Jira package-stream discovery", type="IncompleteTriageDiscovery")


async def _discover(
    key: PackageStream, work: list[CoordinatedTriage], snapshot: list[str]
) -> list[JiraMember]:
    versions = ", ".join(
        _jira_literal(item)
        for item in dict.fromkeys([*get_fix_version_variants(key.version), key.version + ".0.z"])
    )
    package = _jira_literal(key.package)
    component = _jira_literal(key.component)
    package_selector = (
        f"cf[10669] = {component}"
        if "/" in key.component
        else f"(component = {package} OR cf[10669] = {component})"
    )

    current = await _read_pending_members(work)
    snapshot_keys = {_snapshot_identity(entry)[0] for entry in snapshot}
    known_keys = set(current) | snapshot_keys
    own_keys = ", ".join(map(_jira_literal, sorted(known_keys)))
    statuses = ", ".join(map(_jira_literal, _SIBLING_STATUSES))
    matches = await _search_members(
        f"project = RHEL AND (key in ({own_keys}) OR ({package_selector} "
        f"AND fixVersion in ({versions}) AND labels = {_jira_literal(_SECURITY_LABEL)} "
        f"AND status in ({statuses})))"
    )
    # Jira's search index can lag behind the waiting label we just wrote.
    discovered = {
        member.issue: member
        for member in matches
        if member.issue in known_keys
        or (_SECURITY_LABEL in member.labels and member.status in _SIBLING_STATUSES)
    }
    return list((discovered | current).values())


async def _read_pending_members(work: list[CoordinatedTriage]) -> dict[str, JiraMember]:
    fields = {"fields": ",".join(_JIRA_FIELDS)}
    current = {}
    for item in work:
        issue = await jira_api_get(f"issue/{item.issue}", params=fields)
        current[item.issue] = JiraMember.from_fields(item.issue, issue["fields"])
    return current


async def _triage_findings(issue: str, account: str) -> list[dict]:
    start = 0
    records = []
    for _ in range(30):
        page = await jira_api_get(f"issue/{issue}/comment", params={"startAt": start, "maxResults": 100})
        comments = page["comments"]
        if page["startAt"] != start:
            raise ValueError(f"Unexpected Jira comment page for {issue}")
        for comment in comments:
            if comment.get("author", {}).get("accountId") != account:
                continue
            if not isinstance(body := comment.get("body"), str):
                continue
            for match in _JIRA_RECORD.finditer(body):
                try:
                    record = json.loads(match.group(1))
                except ValueError:
                    continue
                if (
                    isinstance(record, dict)
                    and record.get("schema") == 1
                    and record.get("kind") == "triage-finding"
                ):
                    records.append(record)
        start += len(comments)
        if start >= page["total"]:
            return list(reversed(records))
        if not comments:
            break
    raise ValueError(f"Incomplete Jira comments for {issue}")


@dataclass
class PlannedRelease:
    handoffs: list[RedisHandoff]
    siblings: list[CoordinatedTriage] = field(default_factory=list)


def _dependency_cycle(item: CoordinatedTriage, pending: list[CoordinatedTriage]) -> bool:
    dependencies = {
        work.issue: data.dependency_issue
        for work in pending
        if isinstance(data := work.state.triage_result.data, RebuildData)
    }
    seen = set()
    issue = item.issue
    while issue in dependencies:
        if issue in seen:
            return True
        seen.add(issue)
        issue = dependencies[issue]
    return False


@dataclass
class CoordinationPlan:
    members: list[str]
    blockers: dict[str, str]
    ready: dict[str, PlannedRelease]
    stale: list[str]
    missing_triage: dict[str, str | dict[str, str]] = field(default_factory=dict)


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


@activity.defn
async def plan_package_stream(
    key: PackageStream,
    pending: list[CoordinatedTriage],
    snapshot: list[str],
    awaiting_cleanup: list[str] | None = None,
) -> CoordinationPlan:
    """Discover siblings and wait for their findings during the sibling window."""
    members = await _discover(key, pending, snapshot)
    return await _plan_package_stream(
        key,
        pending,
        snapshot,
        {member.issue: member for member in members},
        awaiting_cleanup=set(awaiting_cleanup or []),
    )


@activity.defn
async def plan_package_stream_after_sibling_window(
    key: PackageStream, pending: list[CoordinatedTriage], snapshot: list[str]
) -> CoordinationPlan:
    """Plan from registered findings with fresh Jira reads and dependency checks."""
    return await _plan_package_stream(
        key, pending, snapshot, await _read_pending_members(pending), wait_for_siblings=False
    )


async def _plan_package_stream(
    key: PackageStream,
    pending: list[CoordinatedTriage],
    snapshot: list[str],
    by_key: dict[str, JiraMember],
    *,
    wait_for_siblings: bool = True,
    awaiting_cleanup: set[str] | None = None,
) -> CoordinationPlan:
    target = stream_rank(key.version)
    # Each bucket gets a finite snapshot when its first finding joins the
    # shared stream. Keep old unprefixed snapshot entries as standard work.
    admitted = {item.issue: item.request.analysis.bucket for item in pending}

    def bucket_of(member: JiraMember) -> TriageBucket:
        return admitted.get(member.issue, member.bucket)

    existing_buckets = {_snapshot_identity(entry)[1] for entry in snapshot}
    active_buckets = {item.request.analysis.bucket for item in pending}
    new_buckets = active_buckets - existing_buckets
    snapshot = sorted(
        set(snapshot)
        | {
            _snapshot_entry(member.issue, bucket_of(member))
            for member in by_key.values()
            if bucket_of(member) in new_buckets
            and any(stream_rank(version) == target for version in member.versions)
        }
    )
    pending_keys = {item.issue for item in pending}
    request_marked = {
        issue for issue, member in by_key.items() if any(map(is_coordination_wait_label, member.labels))
    }
    released = (awaiting_cleanup or set()) - pending_keys
    siblings_by_bucket = {bucket: [] for bucket in TriageBucket}
    if wait_for_siblings:
        for entry in snapshot:
            issue, bucket = _snapshot_identity(entry)
            bucket = admitted.get(issue, bucket)
            if issue not in released and issue not in siblings_by_bucket[bucket]:
                siblings_by_bucket[bucket].append(issue)
    ready, blockers, stale = {}, {}, []
    for item in pending:
        siblings = [
            issue
            for issue in siblings_by_bucket[item.request.analysis.bucket]
            if issue not in by_key or bucket_of(by_key[issue]) == item.request.analysis.bucket
        ]
        missing = [issue for issue in siblings if issue not in by_key]
        unregistered = [
            issue
            for issue in siblings
            if issue in by_key
            and (issue in request_marked or WAITING in by_key[issue].labels)
            and issue not in pending_keys
            and by_key[issue].status not in {"Closed", "Done"}
        ]
        untriaged = [
            issue
            for issue in siblings
            if issue in by_key
            and not by_key[issue].triaged
            and (issue not in request_marked or JiraLabels.TRIAGE_IN_PROGRESS.value in by_key[issue].labels)
        ]
        current = by_key.get(item.issue)
        if not current:
            blockers[item.issue] = "Jira discovery did not return this issue."
            continue
        waiting = _wait_label(item) in current.labels
        if (
            not waiting
            or current.status in {"Closed", "Done"}
            or not any(stream_rank(version) == target for version in current.versions)
        ):
            stale.append(item.issue)
            continue
        if JiraLabels.TRIAGE_IN_PROGRESS.value in current.labels:
            blockers[item.issue] = "A newer triage request is in progress."
            continue
        if missing or untriaged or unregistered:
            blockers[item.issue] = "Waiting for sibling triage: " + ", ".join(
                missing + untriaged + unregistered
            )
            continue
        data = item.state.triage_result.data
        if isinstance(data, RebuildData) and (data.dependency_issue or data.dependency_component):
            if _dependency_cycle(item, pending):
                blockers[item.issue] = "The rebuild dependency graph contains a cycle."
                continue
            async with _gateway(item.issue, item.request.analysis.config_override) as tools:
                dependency = await read_rebuild_buildroot(item.state, tools)
            if dependency is None or not dependency[0]:
                blockers[item.issue] = "Waiting for the fixed dependency in the target buildroot."
                continue
        ready[item.issue] = PlannedRelease(item.handoffs.copy())
    missing_triage = {}
    for bucket in active_buckets:
        for issue in siblings_by_bucket[bucket]:
            member = by_key.get(issue)
            if (
                member
                and member.bucket == bucket
                and issue not in request_marked
                and not member.triaged
                and not any(label.startswith("ymir_") for label in member.labels)
            ):
                missing_triage[issue] = (
                    member.updated
                    if bucket == TriageBucket.STANDARD
                    else {"updated": member.updated, "bucket": bucket.value}
                )
    combine_compatible_handoffs(pending, ready)
    return CoordinationPlan(snapshot, blockers, ready, stale, missing_triage)


@activity.defn
async def release_coordinated_triage(
    item: CoordinatedTriage, release: PlannedRelease
) -> Literal["released", "stale", "recheck"]:
    """Validate fresh releases and resume committed handoffs from their receipts."""

    accepted = False
    remaining_handoffs = []
    if release.handoffs:
        async with redis_client(os.environ["REDIS_URL"]) as redis:
            receipts = await redis.mget([handoff.receipt_key for handoff in release.handoffs])
        for handoff, receipt in zip(release.handoffs, receipts, strict=True):
            if receipt is not None:
                fingerprint = sha256(handoff.payload.encode()).hexdigest()
                if receipt not in (fingerprint, fingerprint.encode()):
                    raise ApplicationError("A different payload already owns the triage handoff receipt")
                accepted = True
            else:
                remaining_handoffs.append(handoff)

    if not accepted:
        batch = [item, *release.siblings]
        account = (await jira_api_get("myself"))["accountId"]
        current = []
        for work in batch:
            status = await _release_finding_status(work, account)
            if status == "recheck":
                return "recheck"
            if status == "replaced":
                return "recheck" if release.siblings else "stale"
            if status == "current":
                current.append(work)
        if len(current) != len(batch):
            return "recheck" if current else "stale"
        label = {
            Resolution.BACKPORT: JiraLabels.TRIAGED_BACKPORT,
            Resolution.REBASE: JiraLabels.TRIAGED_REBASE,
            Resolution.REBUILD: JiraLabels.TRIAGED_REBUILD,
        }[item.state.triage_result.resolution]
        for work in current:
            await apply_triage_labels(work.request, [label.value], [])
    for handoff in remaining_handoffs:
        await enqueue_triage_handoff(handoff)
    return "released"


async def _release_finding_status(
    work: CoordinatedTriage, account: str
) -> Literal["current", "stale", "recheck", "replaced"]:
    fields = (await jira_api_get(f"issue/{work.issue}", params={"fields": "labels,status"}))["fields"]
    labels = fields["labels"]
    if fields["status"]["name"] in {"Closed", "Done"} or _wait_label(work) not in labels:
        return "stale"
    if JiraLabels.TRIAGE_IN_PROGRESS.value in labels:
        return "recheck"
    findings = await _triage_findings(work.issue, account)
    if not findings:
        return "recheck"
    return "current" if findings[0].get("request_id") == work.request.request_id else "replaced"


def _wait_label(work: CoordinatedTriage) -> str:
    return coordination_wait_label(work.issue, work.request.request_id) if work.request_owned else WAITING


@activity.defn
async def clear_released_triage_label(work: CoordinatedTriage) -> bool:
    """Retire a request's marker and index entry, and report inaccessible issues."""
    account = (await jira_api_get("myself"))["accountId"]
    unavailable = False
    try:
        current = await _release_finding_status(work, account) == "current"
        remove = [_wait_label(work)] if work.request_owned else []
        if current:
            remove.append(WAITING)
        if remove:
            await apply_triage_labels(work.request, [], remove)
    except ClientResponseError as error:
        if error.status not in {403, 404, 410}:
            raise
        activity.logger.info("Skipping label cleanup for inaccessible Jira issue %s", work.issue)
        unavailable = True
    if work.request_owned:
        await clear_coordination_owner(work.issue, work.request.request_id)
    return unavailable


@dataclass
class PreparedRelease:
    primary: CoordinatedTriage
    plan: PlannedRelease


@dataclass
class PackageStreamRun:
    key: PackageStream
    pending: list[CoordinatedTriage] = field(default_factory=list)
    snapshot: list[str] = field(default_factory=list)
    sibling_deadline: float | None = None
    prepared_release: PreparedRelease | None = None
    label_cleanup: list[CoordinatedTriage] = field(default_factory=list)


@workflow.defn
class PackageStreamWorkflow:
    """Own pending findings for one canonical stream across worker restarts."""

    @workflow.init
    def __init__(self, state: PackageStreamRun):
        self.pending = {item.issue: item for item in state.pending}
        self.snapshot = state.snapshot
        self.revision = 0
        self.blockers: dict[str, str] = {}
        self.sibling_deadline = state.sibling_deadline
        self.prepared_release = state.prepared_release
        self.label_cleanup = state.label_cleanup

    async def _release_prepared(self, prepared: PreparedRelease) -> None:
        outcome = await _run_activity(release_coordinated_triage, prepared.primary, prepared.plan)
        # If the activity fails, retain its exact payload for the next cycle.
        self.prepared_release = None
        if outcome == "recheck":
            self.blockers[prepared.primary.issue] = "Waiting to recheck changed Jira inputs."
            return
        batch = [prepared.primary, *prepared.plan.siblings]
        self.label_cleanup.extend(work for work in batch if outcome == "released" or work.request_owned)
        for work in batch:
            if self.pending.get(work.issue) == work:
                self.pending.pop(work.issue)

    async def _clean_released_labels(self) -> bool:
        cleanup = self.label_cleanup
        results = await asyncio.gather(
            *(
                workflow.execute_activity(
                    clear_released_triage_label,
                    work,
                    schedule_to_close_timeout=timedelta(seconds=30),
                    retry_policy=RetryPolicy(maximum_attempts=2),
                )
                for work in cleanup
            ),
            return_exceptions=True,
        )
        self.label_cleanup = []
        unavailable = set()
        for work, result in zip(cleanup, results, strict=True):
            if isinstance(result, FailureError):
                self.label_cleanup.append(work)
            elif isinstance(result, BaseException):
                raise result
            elif result:
                unavailable.add(work.issue)
        snapshot = [entry for entry in self.snapshot if _snapshot_identity(entry)[0] not in unavailable]
        changed = snapshot != self.snapshot
        self.snapshot = snapshot
        return changed

    async def _plan_and_release(self, key: PackageStream, window_open: bool) -> None:
        planning = list(self.pending.values())
        if window_open:
            plan = await _run_activity(
                plan_package_stream, key, planning, self.snapshot, [work.issue for work in self.label_cleanup]
            )
        else:
            plan = await _run_activity(plan_package_stream_after_sibling_window, key, planning, self.snapshot)
        self.snapshot = plan.members
        self.blockers = plan.blockers
        if plan.missing_triage and workflow.time() < self.sibling_deadline:
            await _run_activity(PackageStreamActivities.submit_sibling_triage, plan.missing_triage)
        for item in planning:
            if self.pending.get(item.issue) != item:
                continue
            if item.issue in plan.ready:
                release = plan.ready[item.issue]
                if any(self.pending.get(sibling.issue) != sibling for sibling in release.siblings):
                    continue
                self.prepared_release = PreparedRelease(item, release)
                await self._release_prepared(self.prepared_release)
            elif item.issue in plan.stale:
                self.pending.pop(item.issue)
                if item.request_owned:
                    self.label_cleanup.append(item)

    @workflow.signal
    def reconcile(self, item: CoordinatedTriage) -> None:
        self.pending[item.issue] = item
        self.revision += 1

    @workflow.query
    def status(self) -> dict:
        return {
            "members": [_snapshot_identity(entry)[0] for entry in self.snapshot],
            "pending": sorted(self.pending),
            "blockers": self.blockers,
            "sibling_deadline": self.sibling_deadline,
            "label_cleanup": sorted({work.issue for work in self.label_cleanup}),
        }

    @workflow.run
    async def run(self, state: PackageStreamRun) -> None:
        if workflow.info().workflow_id != state.key.workflow_id:
            raise ApplicationError("Expected the canonical package-stream workflow ID", non_retryable=True)
        if self.sibling_deadline is None:
            self.sibling_deadline = workflow.time() + SIBLING_WINDOW.total_seconds()
        while self.pending or self.label_cleanup:
            window_open = workflow.time() < self.sibling_deadline
            revision = self.revision
            try:
                if self.prepared_release:
                    await self._release_prepared(self.prepared_release)
                if self.pending:
                    await self._plan_and_release(state.key, window_open)
            except FailureError:
                self.blockers = dict.fromkeys(
                    self.pending, "Jira discovery or handoff temporarily unavailable"
                )
            snapshot_changed = self.label_cleanup and await self._clean_released_labels()
            if not self.pending and not self.label_cleanup:
                return
            if workflow.info().is_continue_as_new_suggested():
                workflow.continue_as_new(
                    PackageStreamRun(
                        state.key,
                        list(self.pending.values()),
                        self.snapshot,
                        self.sibling_deadline,
                        self.prepared_release,
                        self.label_cleanup,
                    )
                )
            if snapshot_changed:
                continue
            wait = WAIT_INTERVAL
            if window_open:
                remaining = self.sibling_deadline - workflow.time()
                if remaining <= 0:
                    continue
                wait = min(wait, timedelta(seconds=remaining))
            with suppress(TimeoutError):
                await workflow.wait_condition(
                    lambda revision=revision: self.revision != revision, timeout=wait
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

    @activity.defn
    async def submit_sibling_triage(self, issues: dict[str, str | dict[str, str]]) -> None:
        for issue, details in issues.items():
            updated = details if isinstance(details, str) else details["updated"]
            bucket = TriageBucket.STANDARD if isinstance(details, str) else TriageBucket(details["bucket"])
            with _independent_trace():
                await submit_triage_intent(
                    self.client,
                    TriageIntent(issue, f"discovery:{updated}", "discovery", dry_run=False, bucket=bucket),
                    task_queue=self.queue,
                )

    @activity.defn
    async def submit_package_coordination(self, item: CoordinatedTriage) -> None:
        with _independent_trace(PackageStreamWorkflow.__name__):
            await self.client.start_workflow(
                PackageStreamWorkflow.run,
                PackageStreamRun(item.key),
                id=item.key.workflow_id,
                task_queue=self.queue,
                id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
                start_signal="reconcile",
                start_signal_args=[item],
                rpc_timeout=timedelta(seconds=20),
            )


async def _running_workflow(client, workflow_id: str):
    handle = client.get_workflow_handle(workflow_id)
    try:
        status = (await handle.describe()).status
    except RPCError as error:
        if error.status == RPCStatusCode.NOT_FOUND:
            return None
        raise
    return handle if status == WorkflowExecutionStatus.RUNNING else None


async def recover_package_coordination(client, queue: str) -> dict[str, str]:
    """Submit fresh triage for waiting issues whose findings have lost their owner.

    A running triage workflow or a coordinator listing the issue as pending
    or awaiting label cleanup retains ownership. Downstream and in-progress
    labels require manual Jira and GitLab inspection. A bot-authored finding
    identifies the original stream and preserves the trigger mode and forced
    CVE setting.
    """
    account = (await jira_api_get("myself"))["accountId"]
    recovered = {}
    waiting = await _search_members(
        f'project = RHEL AND labels = "{WAITING}" AND status not in ("Closed", "Done")'
    )
    owners = await list_coordination_owners()
    issues = set(owners) | {member.issue for member in waiting}
    for issue in sorted(issues):
        try:
            fields = (
                await jira_api_get(f"issue/{issue}", params={"fields": "labels,status,updated,fixVersions"})
            )["fields"]
        except ClientResponseError as error:
            if error.status not in {403, 404, 410}:
                raise
            recovered[issue] = "Jira issue is inaccessible"
            continue
        labels = fields["labels"]
        if fields["status"]["name"] in {"Closed", "Done"}:
            if issue in owners:
                await clear_coordination_owner(issue, owners[issue])
            continue
        if {
            JiraLabels.TRIAGED_BACKPORT.value,
            JiraLabels.TRIAGED_REBASE.value,
            JiraLabels.TRIAGED_REBUILD.value,
            JiraLabels.BACKPORTED.value,
            JiraLabels.REBASED.value,
            JiraLabels.REBUILT.value,
            JiraLabels.MERGED.value,
        }.intersection(labels) or any(label.endswith("_in_progress") for label in labels):
            recovered[issue] = "Check Jira and GitLab for a downstream handoff before resubmitting"
            continue
        # Ingress can still be cleaning up its pod before signaling the coordinator.
        if await _running_workflow(client, triage_issue_workflow_id(issue)):
            continue
        findings = await _triage_findings(issue, account)
        finding = findings[0] if findings else {}
        if not (workflow_id := finding.get("coordination_workflow_id")):
            if WAITING in labels:
                recovered[issue] = "Waiting issue has no package-stream finding"
            continue
        if not finding.get("request_id"):
            recovered[issue] = (
                "Waiting issue has a finding without a request ID; inspect it before resubmitting"
            )
            continue
        if finding.get("coordination_owner") is True:
            marker = coordination_wait_label(issue, finding["request_id"])
            version = stream_rank(finding.get("coordination_version") or "")
            current_streams = {stream_rank(item["name"]) for item in fields["fixVersions"]}
            if marker not in labels or version is None or version not in current_streams:
                if owners.get(issue) == finding["request_id"]:
                    await clear_coordination_owner(issue, finding["request_id"])
                continue
        elif WAITING not in labels:
            continue
        try:
            bucket = TriageBucket(finding.get("bucket", TriageBucket.STANDARD))
        except ValueError:
            recovered[issue] = "Waiting issue has an unknown triage bucket in its finding"
            continue
        try:
            owner = await _running_workflow(client, workflow_id)
            if owner is not None:
                status = await owner.query("status")
                if issue in status["pending"] or issue in status.get("label_cleanup", []):
                    continue
        except RPCError as error:
            if error.status != RPCStatusCode.NOT_FOUND:
                raise
        recovered[issue] = await submit_triage_intent(
            client,
            TriageIntent(
                issue,
                f"coordination-recovery:{fields['updated']}",
                "user" if finding.get("user_triggered") is True else "retry",
                dry_run=False,
                force_cve_triage=finding.get("force_cve_triage") is True,
                retry_label=WAITING,
                recovery_finding_id=finding["request_id"],
                bucket=bucket,
            ),
            task_queue=queue,
        )
    return recovered
