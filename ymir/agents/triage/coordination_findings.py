"""Read reusable package-stream findings from Jira without changing issues."""

import json
import re
from dataclasses import dataclass
from datetime import datetime

from aiohttp import ClientResponseError
from pydantic import ValidationError
from temporalio import activity
from temporalio.exceptions import ApplicationError

from ymir.agents.triage.agent import TriageState, _build_reproducer_input
from ymir.agents.triage.analysis import TriageAnalysisRequest, TriageAnalysisResult
from ymir.agents.triage.client import TriageBucket
from ymir.agents.triage.publication import (
    CoordinatedTriage,
    PackageStream,
    RedisHandoff,
    TriagePublicationRequest,
    _downstream_handoff,
    _reproducer_handoff,
    package_stream,
    stream_rank,
)
from ymir.common.constants import JiraLabels, is_sustaining_issue
from ymir.common.jira_api import jira_api_get, jira_api_post
from ymir.common.models import Resolution
from ymir.common.version_utils import get_fix_version_variants

_SECURITY_LABEL = "SecurityTracking"
_SIBLING_STATUSES = ("New", "Planning")
_JIRA_FIELDS = ["labels", "status", "fixVersions"]
_JIRA_RECORD = re.compile(r"\{code:json\}\s*(\{.*?\})\s*\{code\}", re.DOTALL)
_TRIAGED = frozenset(
    {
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


def _jira_literal(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


@dataclass
class JiraMember:
    issue: str
    labels: list[str]
    status: str
    versions: list[str]

    @classmethod
    def from_fields(cls, issue: str, fields: dict):
        labels = fields["labels"]
        return cls(
            issue,
            labels,
            fields["status"]["name"],
            [version["name"] for version in fields["fixVersions"]],
        )


@dataclass
class SiblingCandidate:
    issue: str
    bucket: TriageBucket


@dataclass
class CoordinationSnapshot:
    findings: list[CoordinatedTriage]
    candidates: list[SiblingCandidate]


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


async def _triage_finding_records(issue: str, account: str) -> list[tuple[dict, str | None]]:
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
                    records.append((record, comment.get("created")))
        start += len(comments)
        if start >= page["total"]:
            records.reverse()
            return records
        if not comments:
            break
    raise ValueError(f"Incomplete Jira comments for {issue}")


def _fresh_records(records: list[tuple[dict, str | None]], not_before: float | None) -> list[dict]:
    if not_before is not None and records:
        try:
            created = datetime.fromisoformat(records[0][1].replace("Z", "+00:00"))
            if created.tzinfo is None or created.timestamp() < not_before:
                return []
        except (AttributeError, TypeError, ValueError, OverflowError):
            return []
    return [record for record, _ in records]


async def _triage_findings(issue: str, account: str, not_before: float | None = None) -> list[dict]:
    return _fresh_records(await _triage_finding_records(issue, account), not_before)


def _restore_coordination(record: dict) -> tuple[TriagePublicationRequest, TriageState, list[RedisHandoff]]:
    coordination = record["coordination"]
    state = TriageState.model_validate(
        {
            **coordination["state"],
            "jira_issue": record["issue"],
            "triage_result": record["finding"],
            "target_branch": record["target_branch"],
            "dist_git_namespace": record["dist_git_namespace"],
            "triage_only": record["triage_only"],
            "applicability_check_skipped": record["applicability_check_skipped"],
        }
    )
    output = state.triage_result
    if output is None or output.resolution not in (Resolution.REBASE, Resolution.REBUILD):
        raise ValueError("Expected a coordinated rebase or rebuild finding")
    purposes = record["planned_follow_up"]
    if purposes not in ([output.resolution.value], [output.resolution.value, "reproducer"]):
        raise ValueError("Unexpected coordinated follow-up plan")
    user_triggered = coordination["user_triggered"]
    if not isinstance(user_triggered, bool) or record["follow_up_requested"] is not True:
        raise ValueError("Invalid coordinated triage request")
    request = TriagePublicationRequest(
        TriageAnalysisRequest(
            jira_issue=state.jira_issue,
            model_settings={},
            request_limit=0,
            user_triggered=user_triggered,
            follow_up_requested=True,
            config_override=coordination.get("config_override"),
            bucket=TriageBucket(record["bucket"]),
        ),
        record["request_id"],
        dry_run=False,
        enqueue_reproducer="reproducer" in purposes,
    )
    handoff = _downstream_handoff(request, TriageAnalysisResult(state, follow_up_requested=True))
    if handoff is None:
        raise ValueError("Missing coordinated fix handoff")
    handoffs = [handoff]
    if "reproducer" in purposes:
        if (reproducer := _build_reproducer_input(state)) is None:
            raise ValueError("Missing coordinated reproducer input")
        handoffs.append(_reproducer_handoff(request, reproducer))
    return request, state, handoffs


def _matching_finding(record: dict, member: JiraMember, workflow_id: str) -> CoordinatedTriage | None:
    if record.get("coordination_workflow_id") != workflow_id:
        return None
    try:
        request, state, handoffs = _restore_coordination(record)
        key = package_stream(state)
        if key is not None and key.workflow_id == workflow_id and state.jira_issue == member.issue:
            return CoordinatedTriage(key, request, state, handoffs)
    except (KeyError, TypeError, ValueError, ValidationError):
        # Skip records that cannot reconstruct a handoff.
        pass
    return None


@activity.defn
async def load_sponsored_sibling_finding(
    issue: str, workflow_id: str, bucket: TriageBucket
) -> CoordinatedTriage | None:
    """Recover a finding that finished after the sponsoring batch's snapshot."""
    try:
        fields = (await jira_api_get(f"issue/{issue}", params={"fields": ",".join(_JIRA_FIELDS)}))["fields"]
    except ClientResponseError as error:
        if error.status not in {403, 404, 410}:
            raise
        return None
    member = JiraMember.from_fields(issue, fields)
    if (
        member.status not in _SIBLING_STATUSES
        or _SECURITY_LABEL not in member.labels
        or is_sustaining_issue(member.labels) != (bucket == TriageBucket.SUSTAINING)
        or _TRIAGED.intersection(member.labels)
        or any(label.endswith("_in_progress") for label in member.labels)
    ):
        return None
    account = (await jira_api_get("myself"))["accountId"]
    records = await _triage_findings(issue, account)
    if (
        records
        and (finding := _matching_finding(records[0], member, workflow_id))
        and finding.request.analysis.bucket == bucket
        and any(stream_rank(version) == stream_rank(finding.key.version) for version in member.versions)
    ):
        return finding
    return None


@activity.defn
async def load_coordination_snapshot(
    key: PackageStream, issue: str, not_before: float | None = None
) -> CoordinationSnapshot:
    """Snapshot reusable findings and untriaged discovery candidates for a stream."""
    versions = ", ".join(
        _jira_literal(v)
        for v in dict.fromkeys([*get_fix_version_variants(key.version), key.version + ".0.z"])
    )
    package, component = _jira_literal(key.package), _jira_literal(key.component)
    selector = (
        f"cf[10669] = {component}"
        if "/" in key.component
        else f"(component = {package} OR cf[10669] = {component})"
    )
    statuses = ", ".join(map(_jira_literal, _SIBLING_STATUSES))
    members = await _search_members(
        f"project = RHEL AND {selector} AND fixVersion in ({versions}) "
        f"AND labels = {_jira_literal(_SECURITY_LABEL)} AND status in ({statuses})"
    )
    account = (await jira_api_get("myself"))["accountId"]
    reusable = []
    candidates = []
    for member in members:
        if (
            member.issue == issue
            or member.status not in _SIBLING_STATUSES
            or _SECURITY_LABEL not in member.labels
            or not any(stream_rank(version) == stream_rank(key.version) for version in member.versions)
            or _TRIAGED.intersection(member.labels)
            or any(
                label.endswith("_in_progress") and label != JiraLabels.TRIAGE_IN_PROGRESS.value
                for label in member.labels
            )
        ):
            continue
        triaging = JiraLabels.TRIAGE_IN_PROGRESS.value in member.labels
        records = [] if triaging else await _triage_finding_records(member.issue, account)
        if (
            not any(
                label.startswith("ymir_") and label != JiraLabels.TRIAGE_IN_PROGRESS.value
                for label in member.labels
            )
            and not records
        ):
            bucket = TriageBucket.SUSTAINING if is_sustaining_issue(member.labels) else TriageBucket.STANDARD
            candidates.append(SiblingCandidate(member.issue, bucket))
        findings = _fresh_records(records, not_before)
        if findings and (finding := _matching_finding(findings[0], member, key.workflow_id)):
            reusable.append(finding)
    return CoordinationSnapshot(reusable, candidates)


async def has_pending_finding(issue: str, labels: list[str]) -> bool:
    """Prevent automatic rediscovery from retrying a held or orphaned finding."""
    if _TRIAGED.intersection(labels) or any(label.endswith("_in_progress") for label in labels):
        return False
    account = (await jira_api_get("myself"))["accountId"]
    records = await _triage_findings(issue, account)
    return bool(
        records
        and records[0].get("coordination_workflow_id")
        and isinstance(records[0].get("coordination"), dict)
    )
