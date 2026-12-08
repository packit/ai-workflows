"""Read reusable package-stream findings from Jira without changing issues."""

from __future__ import annotations

import base64
import json
import re
import zlib
from dataclasses import dataclass
from datetime import datetime

from pydantic import ValidationError
from temporalio import activity
from temporalio.exceptions import ApplicationError

from ymir.agents.triage.agent import TriageState
from ymir.agents.triage.analysis import TriageAnalysisRequest
from ymir.agents.triage.client import TriageBucket
from ymir.agents.triage.publication import (
    CoordinatedTriage,
    PackageStream,
    RedisHandoff,
    TriagePublicationRequest,
    package_stream,
    stream_rank,
)
from ymir.common.constants import JiraLabels
from ymir.common.jira_api import jira_api_get, jira_api_post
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


async def _triage_findings(issue: str, account: str, not_before: float | None = None) -> list[dict]:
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
            if not_before is not None and records:
                try:
                    created = datetime.fromisoformat(records[0][1].replace("Z", "+00:00"))
                    if created.tzinfo is None or created.timestamp() < not_before:
                        return []
                except (AttributeError, TypeError, ValueError, OverflowError):
                    return []
            return [record for record, _ in records]
        if not comments:
            break
    raise ValueError(f"Incomplete Jira comments for {issue}")


@activity.defn
async def load_reusable_findings(
    key: PackageStream, issue: str, not_before: float | None = None
) -> list[CoordinatedTriage]:
    """Load the latest eligible bot finding for each discovered sibling once."""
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
    handed_off = _TRIAGED
    reusable = []
    for member in members:
        if (
            member.issue == issue
            or member.status not in _SIBLING_STATUSES
            or _SECURITY_LABEL not in member.labels
            or not any(stream_rank(version) == stream_rank(key.version) for version in member.versions)
            or handed_off.intersection(member.labels)
            or any(label.endswith("_in_progress") for label in member.labels)
        ):
            continue
        findings = await _triage_findings(member.issue, account, not_before)
        if not findings:
            continue
        finding = findings[0]
        try:
            if finding.get("coordination_workflow_id") != key.workflow_id:
                continue
            data = json.loads(
                zlib.decompress(base64.b64decode(finding["coordination_data_zlib"], validate=True))
            )
            raw_request = dict(data["request"])
            analysis = dict(raw_request.pop("analysis"))
            analysis["bucket"] = TriageBucket(analysis.get("bucket", TriageBucket.STANDARD))
            request = TriagePublicationRequest(analysis=TriageAnalysisRequest(**analysis), **raw_request)
            state = TriageState.model_validate(data["state"])
            handoffs = [RedisHandoff(**item) for item in data["handoffs"]]
            if (
                request.analysis.jira_issue != member.issue
                or state.jira_issue != member.issue
                or request.request_id != finding.get("request_id")
                or package_stream(state) != key
                or not handoffs
            ):
                continue
            reusable.append(CoordinatedTriage(key, request, state, handoffs))
        except (KeyError, TypeError, ValueError, ValidationError, zlib.error):
            # An older or malformed finding cannot safely reconstruct a handoff.
            continue
    return reusable


async def has_pending_finding(issue: str, labels: list[str]) -> bool:
    """Prevent automatic rediscovery from retrying a held or orphaned finding."""
    if _TRIAGED.intersection(labels) or any(label.endswith("_in_progress") for label in labels):
        return False
    account = (await jira_api_get("myself"))["accountId"]
    records = await _triage_findings(issue, account)
    return bool(records and records[0].get("coordination_workflow_id"))
