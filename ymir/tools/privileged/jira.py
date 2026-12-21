import asyncio
import datetime
import logging
import os
import re
from enum import Enum
from typing import Any
from urllib.parse import urljoin

import aiohttp
from beeai_framework.context import RunContext
from beeai_framework.emitter import Emitter
from beeai_framework.tools import (
    JSONToolOutput,
    StringToolOutput,
    ToolError,
    ToolRunOptions,
)
from pydantic import BaseModel, Field

from ymir.common import (
    CVEEligibilityResult,
    ShippedZStreamCandidate,
    TriageEligibility,
    load_rhel_config,
)
from ymir.common.base_utils import get_jira_auth_headers
from ymir.common.brew import _get_koji_build
from ymir.common.constants import AIOHTTP_TIMEOUT, CENTOS_STREAM_KOJIHUB_URL, YMIR_COMMENT_MARKER
from ymir.common.cve import CVE_ID_PATTERN
from ymir.common.cve import extract_cve_ids as extract_cve_ids
from ymir.common.http_utils import aiohttp_get_with_retries
from ymir.common.jira_api import JiraRateLimitError, jira_api_get, jira_api_post, jira_api_put
from ymir.common.version_utils import (
    get_fix_version_variants,
    get_maintenance_majors,
    normalize_fix_version,
    nvr_to_cs_nvr,
    parse_module_stream,
    parse_rhel_version,
)
from ymir.tools.base import CloneableTool as Tool
from ymir.tools.base import tool_error_context

if os.getenv("MOCK_JIRA", "False").lower() == "true":
    from ymir.tools.privileged.aiohttp_client_session_mock import (
        aiohttpClientSessionMock as aiohttpClientSession,
    )
else:
    from aiohttp import ClientSession as aiohttpClientSession

# Jira custom field IDs
SEVERITY_CUSTOM_FIELD = "customfield_10840"
TARGET_END_CUSTOM_FIELD = "customfield_10023"
EMBARGO_CUSTOM_FIELD = "customfield_10860"
FIXED_IN_BUILD_CUSTOM_FIELD = "customfield_10578"
DOWNSTREAM_COMPONENT_CUSTOM_FIELD = "customfield_10669"  # Downstream Component Name
TEST_COVERAGE_CUSTOM_FIELD = "customfield_10638"
PRELIMINARY_TESTING_CUSTOM_FIELD = "customfield_10879"
ASSIGNED_TEAM_CUSTOM_FIELD = "customfield_10371"
ERRATA_LINK_CUSTOM_FIELD = "customfield_10418"
ERRATA_LINK_FALLBACK_CUSTOM_FIELD = "customfield_10626"

# Fields requested from the Jira API by GetJiraDetailsTool.
# Passed as the ``fields`` query parameter so the server only returns what
# agents actually consume (see Jira API best-practices for field filtering).
_REQUESTED_FIELDS = [
    "summary",
    "description",
    "status",
    "labels",
    "components",
    "fixVersions",
    "comment",
    "issuelinks",
    "versions",
    "attachment",
    "resolution",
    "issuetype",
    "priority",
    "reporter",
    "assignee",
    "creator",
    "created",
    "updated",
    "security",
    FIXED_IN_BUILD_CUSTOM_FIELD,
    DOWNSTREAM_COMPONENT_CUSTOM_FIELD,
    TEST_COVERAGE_CUSTOM_FIELD,
    PRELIMINARY_TESTING_CUSTOM_FIELD,
    ASSIGNED_TEAM_CUSTOM_FIELD,
    ERRATA_LINK_CUSTOM_FIELD,
    ERRATA_LINK_FALLBACK_CUSTOM_FIELD,
    SEVERITY_CUSTOM_FIELD,
    TARGET_END_CUSTOM_FIELD,
    EMBARGO_CUSTOM_FIELD,
]

RH_EMPLOYEE_GROUP = "Red Hat Employee"

logger = logging.getLogger(__name__)


async def fetch_jira_issue_issuelinks(issue_key: str) -> list[dict[str, Any]]:
    """Fetch ``fields.issuelinks`` for a Jira issue (minimal API query)."""
    headers = get_jira_auth_headers()
    jira_url = urljoin(os.getenv("JIRA_URL"), f"rest/api/3/issue/{issue_key}")
    logger.info("Fetching Jira issuelinks for %s", issue_key)

    async with aiohttpClientSession(timeout=AIOHTTP_TIMEOUT) as session:
        with tool_error_context(f"Failed to get issuelinks for issue {issue_key}", url=jira_url):
            async with aiohttp_get_with_retries(
                session,
                jira_url,
                params={"fields": "issuelinks"},
                headers=headers,
            ) as response:
                response.raise_for_status()
                issue_data = await response.json()

    fields = issue_data.get("fields") or {}
    issuelinks = fields.get("issuelinks")
    return issuelinks if isinstance(issuelinks, list) else []


def _skip_jira_writes() -> bool:
    return os.getenv("JIRA_DRY_RUN", "False").lower() == "true"


class Severity(Enum):
    NONE = "None"
    INFORMATIONAL = "Informational"
    LOW = "Low"
    MODERATE = "Moderate"
    IMPORTANT = "Important"
    CRITICAL = "Critical"


class PreliminaryTesting(Enum):
    NONE = "None"
    PASS = "Pass"  # noqa: S105
    FAIL = "Fail"
    REQUESTED = "Requested"


class FixApproach(Enum):
    CS_FIRST = "cs_first"
    RHEL_FIRST = "rhel_first"
    PENDING = "pending"
    NO_ZSTREAM_CLONES = "no_zstream_clones"


class GetJiraDetailsToolInput(BaseModel):
    issue_key: str = Field(description="Jira issue key (e.g. RHEL-12345)")


class GetJiraDetailsTool(Tool[GetJiraDetailsToolInput, ToolRunOptions, JSONToolOutput[dict[str, Any]]]):
    name = "get_jira_details"
    timeout = 120
    description = """
    Gets details about the specified Jira issue, including all comments and remote links.
    Returns a dictionary with issue details and comments.
    """
    input_schema = GetJiraDetailsToolInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "jira", self.name],
            creator=self,
        )

    @staticmethod
    def _remove_avatar_urls(obj: Any) -> Any:
        """Recursively strip ``avatarUrls`` keys from dicts and lists."""
        if isinstance(obj, dict):
            return {k: GetJiraDetailsTool._remove_avatar_urls(v) for k, v in obj.items() if k != "avatarUrls"}
        if isinstance(obj, list):
            return [GetJiraDetailsTool._remove_avatar_urls(item) for item in obj]
        return obj

    @staticmethod
    def _filter_remote_links(remote_links: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Trim remote link objects to only the data agents use."""
        cleaned = []
        for link in remote_links:
            obj = link.get("object", {})
            entry: dict[str, Any] = {"id": link.get("id")}
            if link.get("relationship"):
                entry["relationship"] = link["relationship"]
            if obj:
                entry["object"] = {k: v for k, v in obj.items() if k in ("url", "title", "summary")}
            cleaned.append(entry)
        return cleaned

    @staticmethod
    def _postprocess_issue_data(issue_data: dict[str, Any]) -> dict[str, Any]:
        """Clean up a Jira API response before returning it to agents.

        Field selection is handled at the API level via the ``fields`` query
        parameter (``_REQUESTED_FIELDS``).  This function handles the
        remaining cleanup that the Jira API cannot do: stripping
        ``avatarUrls`` and trimming remote-link objects.
        """
        result: dict[str, Any] = {
            "key": issue_data.get("key"),
            "id": issue_data.get("id"),
            "fields": issue_data.get("fields", {}),
        }

        remote_links = issue_data.get("remote_links")
        if isinstance(remote_links, list):
            result["remote_links"] = GetJiraDetailsTool._filter_remote_links(remote_links)
        else:
            result["remote_links"] = remote_links

        return GetJiraDetailsTool._remove_avatar_urls(result)

    @staticmethod
    async def _complete_comment_thread(
        session, headers: dict[str, str], issue_key: str, embedded: Any
    ) -> Any:
        """Return the complete comment thread, following Jira's pagination.

        ``expand=comments`` embeds only the first page of the comment
        thread. The triage model reads the thread and the maintainer-answer
        verifier matches previously asked questions in it, so a partial page
        must never be treated as the complete history: follow the comment
        endpoint's pagination metadata until every page is fetched.

        When the embedded page already covers the whole thread (small
        tickets, mock fixtures) no extra request is made. When Jira does
        not report a ``total`` there is nothing to paginate against: the
        embedded page is returned unchanged rather than guessing.

        Fail closed: when the remaining pages cannot be fetched the error
        propagates, so callers retry instead of working with a partial
        thread.
        """
        embedded = embedded if isinstance(embedded, dict) else {}
        comments = list(embedded.get("comments") or [])
        start_at = embedded.get("startAt") or 0
        total = embedded.get("total")
        if total is None or start_at + len(comments) >= total:
            return embedded
        fetched = start_at + len(comments)
        while fetched < total:
            page = await jira_api_get(
                f"issue/{issue_key}/comment",
                params={"startAt": fetched, "maxResults": 100},
                headers=headers,
                api_version="3",
                base_url=os.getenv("JIRA_URL"),
                session=session,
            )
            if page.get("startAt") != fetched:
                raise ValueError(f"Jira returned an unexpected comment offset for {issue_key}")
            page_comments = page.get("comments") or []
            if not page_comments or fetched + len(page_comments) > total:
                raise ValueError(f"Jira returned an incomplete comment page for {issue_key}")
            comments.extend(page_comments)
            fetched += len(page_comments)
        return {
            **embedded,
            "startAt": start_at,
            "maxResults": len(comments),
            "total": total,
            "comments": comments,
        }

    async def _run(
        self,
        tool_input: GetJiraDetailsToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> JSONToolOutput[dict[str, Any]]:
        issue_key = tool_input.issue_key
        headers = get_jira_auth_headers()
        jira_url = urljoin(os.getenv("JIRA_URL"), f"rest/api/3/issue/{issue_key}")
        logger.info(f"Connecting to JIRA API to get issue details: {jira_url}")

        async with aiohttpClientSession(timeout=AIOHTTP_TIMEOUT) as session:
            with tool_error_context(f"Failed to get details about issue {issue_key}", url=jira_url):
                issue_data = await jira_api_get(
                    f"issue/{issue_key}",
                    params={"fields": ",".join(_REQUESTED_FIELDS), "expand": "comments"},
                    headers=headers,
                    api_version="3",
                    base_url=os.getenv("JIRA_URL"),
                    session=session,
                )

            with tool_error_context(f"Failed to fetch the complete comment history for {issue_key}"):
                embedded_comment = issue_data.get("fields", {}).get("comment")
                if embedded_comment is not None:
                    issue_data["fields"]["comment"] = await self._complete_comment_thread(
                        session, headers, issue_key, embedded_comment
                    )

            try:
                remote_links = await jira_api_get(
                    f"issue/{issue_key}/remotelink",
                    headers=headers,
                    api_version="3",
                    base_url=os.getenv("JIRA_URL"),
                    session=session,
                )
                issue_data["remote_links"] = remote_links
            except (aiohttp.ClientError, TimeoutError, JiraRateLimitError) as e:
                logger.debug("Remote links fetch failed for %s, defaulting to empty: %s", issue_key, e)
                issue_data["remote_links"] = []

        return JSONToolOutput(result=self._postprocess_issue_data(issue_data))


class SetJiraFieldsToolInput(BaseModel):
    issue_key: str = Field(description="Jira issue key (e.g. RHEL-12345)")
    fix_versions: list[str] | None = Field(
        default=None,
        description="List of Fix Version/s values (e.g., ['rhel-9.8'], ['rhel-9.7.z'])",
    )
    severity: Severity | None = Field(default=None, description="Severity value")
    target_end: datetime.date | None = Field(default=None, description="Target End value")


class SetJiraFieldsTool(Tool[SetJiraFieldsToolInput, ToolRunOptions, StringToolOutput]):
    name = "set_jira_fields"
    timeout = 120
    description = """
    Updates the specified Jira issue, setting only the fields that are currently empty/unset.
    """
    input_schema = SetJiraFieldsToolInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "jira", self.name],
            creator=self,
        )

    async def _run(
        self,
        tool_input: SetJiraFieldsToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> StringToolOutput:
        issue_key = tool_input.issue_key
        fix_versions = tool_input.fix_versions
        severity = tool_input.severity
        target_end = tool_input.target_end
        if os.getenv("SKIP_SETTING_JIRA_FIELDS", "False").lower() == "true":
            return StringToolOutput(
                result="Skipping of setting Jira fields requested, "
                "not doing anything (this is expected, not an error)"
            )
        if os.getenv("DRY_RUN", "False").lower() == "true":
            return StringToolOutput(
                result="Dry run, not updating Jira fields (this is expected, not an error)"
            )
        if _skip_jira_writes():
            return StringToolOutput(
                result=f"JIRA_DRY_RUN is set, not updating fields "
                f"on {issue_key} (this is expected, not an error)"
            )

        async with aiohttpClientSession(timeout=AIOHTTP_TIMEOUT) as session:
            jira_url = urljoin(os.getenv("JIRA_URL"), f"rest/api/3/issue/{issue_key}")
            logger.info(f"Connecting to JIRA API to set fields for issue: {jira_url}")
            with tool_error_context(f"Failed to get current issue details for {issue_key}", url=jira_url):
                async with aiohttp_get_with_retries(
                    session,
                    jira_url,
                    headers=get_jira_auth_headers(),
                ) as response:
                    response.raise_for_status()
                    current_issue = await response.json()

            fields = {}
            current_fields = current_issue.get("fields", {})

            if fix_versions is not None:
                current_fix_versions = current_fields.get("fixVersions", [])
                if not current_fix_versions:
                    fields["fixVersions"] = [{"name": fv} for fv in fix_versions]

            if severity is not None:
                current_severity = current_fields.get(SEVERITY_CUSTOM_FIELD)
                if current_severity is None or not current_severity.get("value"):
                    fields[SEVERITY_CUSTOM_FIELD] = {"value": severity.value}

            if target_end is not None:
                current_target_end = current_fields.get(TARGET_END_CUSTOM_FIELD)
                if not current_target_end:
                    fields[TARGET_END_CUSTOM_FIELD] = target_end.strftime("%Y-%m-%d")

            if not fields:
                return StringToolOutput(result=f"No fields needed updating in {issue_key}")

        async with aiohttpClientSession(timeout=AIOHTTP_TIMEOUT) as session:
            with tool_error_context(f"Failed to set fields on {issue_key}", fields=list(fields.keys())):
                async with session.put(
                    urljoin(os.getenv("JIRA_URL"), f"rest/api/3/issue/{issue_key}"),
                    json={"fields": fields},
                    headers=get_jira_auth_headers(),
                ) as response:
                    response.raise_for_status()

        return StringToolOutput(result=f"Successfully updated {issue_key}")


class AddJiraCommentToolInput(BaseModel):
    issue_key: str = Field(description="Jira issue key (e.g. RHEL-12345)")
    comment: str = Field(description="Comment text to add")
    private: bool = Field(default=False, description="Whether the comment should be hidden from public")


class AddJiraCommentTool(Tool[AddJiraCommentToolInput, ToolRunOptions, StringToolOutput]):
    name = "add_jira_comment"
    timeout = 120
    description = """
    Adds a comment to the specified Jira issue.
    """
    input_schema = AddJiraCommentToolInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "jira", self.name],
            creator=self,
        )

    async def _run(
        self,
        tool_input: AddJiraCommentToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> StringToolOutput:
        issue_key = tool_input.issue_key
        comment = tool_input.comment
        private = tool_input.private
        if os.getenv("DRY_RUN", "False").lower() == "true":
            return StringToolOutput(
                result=f"Dry run, not adding comment to {issue_key} (this is expected, not an error)"
            )
        if _skip_jira_writes():
            return StringToolOutput(
                result=f"JIRA_DRY_RUN is set, not adding comment "
                f"to {issue_key} (this is expected, not an error)"
            )

        jira_url = urljoin(os.getenv("JIRA_URL"), f"rest/api/2/issue/{issue_key}/comment")
        logger.info(f"Connecting to JIRA API to add comment: {jira_url}")
        async with aiohttpClientSession(timeout=AIOHTTP_TIMEOUT) as session:
            with tool_error_context(f"Failed to add comment to {issue_key}", private=private):
                async with session.post(
                    jira_url,
                    json={
                        "body": comment,
                        **(
                            {
                                "visibility": {
                                    "type": "group",
                                    "value": RH_EMPLOYEE_GROUP,
                                }
                            }
                            if private
                            else {}
                        ),
                    },
                    headers=get_jira_auth_headers(),
                ) as response:
                    response.raise_for_status()
        return StringToolOutput(result=f"Successfully added the specified comment to {issue_key}")


class FindJiraCommentOperationToolInput(BaseModel):
    issue_key: str = Field(description="Jira issue key")
    operation_id: str = Field(pattern=r"^[a-f0-9]{64}$", description="Ymir comment operation identifier")


class FindJiraCommentOperationTool(
    Tool[FindJiraCommentOperationToolInput, ToolRunOptions, JSONToolOutput[dict[str, bool]]]
):
    name = "find_jira_comment_operation"
    description = "Check whether the authenticated Jira account already posted a marked Ymir comment."
    input_schema = FindJiraCommentOperationToolInput
    timeout = 120

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(namespace=["tool", "jira", self.name], creator=self)

    async def _run(
        self,
        tool_input: FindJiraCommentOperationToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> JSONToolOutput[dict[str, bool]]:
        issue = tool_input.issue_key
        marker = f"Ymir operation: {tool_input.operation_id}"
        heading = YMIR_COMMENT_MARKER.substitute(AGENT_TYPE="Triage") + ":"
        async with aiohttpClientSession(timeout=AIOHTTP_TIMEOUT) as session:
            with tool_error_context(f"Failed to reconcile Jira comments for {issue}"):
                account_id = (await jira_api_get("myself", session=session))["accountId"]
                start = 0
                while True:
                    page = await jira_api_get(
                        f"issue/{issue}/comment",
                        params={"startAt": start, "maxResults": 100},
                        session=session,
                    )
                    comments = page["comments"]
                    if page["startAt"] != start:
                        raise ValueError(f"Jira returned an unexpected comment offset for {issue}")
                    for comment in comments:
                        if comment.get("author", {}).get("accountId") == account_id:
                            lines = [line.rstrip() for line in comment["body"].splitlines()[:3]]
                            if lines == [heading, "", marker]:
                                return JSONToolOutput(result={"exists": True})
                    start += len(comments)
                    if start >= page["total"]:
                        return JSONToolOutput(result={"exists": False})
                    if not comments:
                        raise ValueError(f"Jira returned an incomplete comment page for {issue}")


def extract_cve_id(summary: str) -> str | None:
    match = CVE_ID_PATTERN.search(summary)
    return match.group(1) if match else None


class ZStreamDependencyResult(BaseModel):
    """Dependency status plus shipped builds usable by Y-stream inheritance."""

    any_shipped: bool
    pending_keys: list[str] = Field(default_factory=list)
    shipped_candidates: list[ShippedZStreamCandidate] = Field(default_factory=list)


async def _check_zstream_clones_shipped(
    cve_id: str, component: str, exclude_key: str
) -> ZStreamDependencyResult:
    """Check whether any Z-stream clone has shipped (Critical/Important Y-stream path).

    Used for Critical/Important CVEs where the Y-stream fix requires an internal
    build — we wait for at least one relevant Z-stream clone to reach Done-Errata
    before the Y-stream becomes eligible for triage. The dependency gate checks
    configured current and upcoming Z-streams for each non-maintenance major, while
    only shipped current Z-stream clones are returned as inheritance candidates.
    """
    escaped_cve_id = cve_id.replace('"', '\\"')
    escaped_component = component.replace('"', '\\"')
    jql = (
        f'summary ~ "{escaped_cve_id}" AND component = "{escaped_component}"'
        f' AND labels = "SecurityTracking" AND key != "{exclude_key}"'
    )
    logger.info(f"Searching for Z-stream clones with JQL: {jql}")

    tool = SearchJiraIssuesTool()
    output = await tool.run(
        input={
            "jql": jql,
            "fields": [
                "fixVersions",
                FIXED_IN_BUILD_CUSTOM_FIELD,
                "status",
                "resolution",
            ],
            "max_results": 50,
        }
    )
    issues = output.result

    if not issues:
        logger.info(f"No clones found for {cve_id} in component {component}, proceeding with triage")
        return ZStreamDependencyResult(any_shipped=True)

    logger.info(f"Found {len(issues)} clone(s) for {cve_id} in component {component}")

    rhel_config = await load_rhel_config()
    current_z_streams = rhel_config.get("current_z_streams", {})
    upcoming_z_streams = rhel_config.get("upcoming_z_streams") or {}
    maintenance_majors = get_maintenance_majors(rhel_config)
    if maintenance_majors:
        logger.info(f"Maintenance-phase major versions (excluded): {sorted(maintenance_majors)}")

    relevant_z_streams = {
        variant.lower()
        for streams in (current_z_streams, upcoming_z_streams)
        for major, version in streams.items()
        if major not in maintenance_majors
        for variant in get_fix_version_variants(version)
    }
    inheritance_z_streams = {
        variant.lower()
        for major, version in current_z_streams.items()
        if major not in maintenance_majors
        for variant in get_fix_version_variants(version)
    }
    logger.info(f"Dependency Z-streams from config: {sorted(relevant_z_streams)}")
    logger.info(f"Current inheritance Z-streams from config: {sorted(inheritance_z_streams)}")

    any_shipped = False
    pending_keys = []
    shipped_candidates: list[ShippedZStreamCandidate] = []
    for issue in issues:
        key = issue.get("key", "")
        fix_versions = issue.get("fields", {}).get("fixVersions", [])
        fv_names = [fv.get("name", "") for fv in fix_versions]
        has_relevant_zstream = any(fv.lower() in relevant_z_streams for fv in fv_names)
        has_inheritance_zstream = any(fv.lower() in inheritance_z_streams for fv in fv_names)
        status_name = issue.get("fields", {}).get("status", {}).get("name", "")

        resolution_name = issue.get("fields", {}).get("resolution", {})
        resolution_name = resolution_name.get("name", "") if resolution_name else ""

        if not has_relevant_zstream:
            logger.info(f"  {key}: fixVersions={fv_names} — not a relevant Z-stream, skipping")
            continue

        if status_name == "Closed" and resolution_name in ("Done-Errata", "Done"):
            logger.info(f"  {key}: fixVersions={fv_names}, resolution={resolution_name} — shipped")
            any_shipped = True
            fixed_in_build = issue.get("fields", {}).get(FIXED_IN_BUILD_CUSTOM_FIELD)
            if has_inheritance_zstream and isinstance(fixed_in_build, str) and fixed_in_build.strip():
                shipped_candidates.append(
                    ShippedZStreamCandidate(
                        issue_key=key,
                        fixed_in_build=fixed_in_build.strip(),
                        fix_versions=sorted(filter(None, fv_names), key=str.casefold),
                    )
                )
            elif has_inheritance_zstream:
                logger.info(f"  {key}: shipped without a usable Fixed in Build NVR")
            else:
                logger.info(f"  {key}: shipped outside the current inheritance Z-streams")
        elif status_name == "Closed":
            logger.info(
                f"  {key}: fixVersions={fv_names}, resolution={resolution_name} — closed but not shipped"
            )
        else:
            logger.info(f"  {key}: fixVersions={fv_names}, status={status_name} — not shipped")
            pending_keys.append(key)

    if any_shipped:
        shipped_candidates.sort(
            key=lambda candidate: (
                tuple(version.casefold() for version in candidate.fix_versions),
                candidate.issue_key,
            )
        )
        if pending_keys:
            logger.info(
                f"At least one Z-stream clone shipped for {cve_id}, proceeding (remaining: {pending_keys})"
            )
        else:
            logger.info(f"All relevant Z-stream clones shipped for {cve_id}")
        return ZStreamDependencyResult(
            any_shipped=True,
            shipped_candidates=shipped_candidates,
        )

    if pending_keys:
        logger.info(f"No Z-stream clones shipped yet for {cve_id}, waiting for: {pending_keys}")
        return ZStreamDependencyResult(any_shipped=False, pending_keys=pending_keys)

    logger.info(f"No relevant Z-stream clones found for {cve_id}, proceeding with triage")
    return ZStreamDependencyResult(any_shipped=True)


_REJECTED_RESOLUTIONS = frozenset({"NOTABUG", "WONTFIX", "WON'T DO", "DUPLICATE", "CANTFIX", "DROPPED"})


class _DuplicateTrackerBlocked(Exception):
    """Raised when a blocking duplicate tracker is found."""

    def __init__(self, duplicate_of: str, reason: str) -> None:
        super().__init__(reason)
        self.duplicate_of = duplicate_of
        self.reason = reason


def _issue_number(key: str) -> int:
    """Extract the numeric suffix from a Jira key like RHEL-12345."""
    return int(key.rsplit("-", 1)[1])


async def _check_duplicate_tracker(
    cve_id: str,
    component: str,
    fix_version: str,
    issue_key: str,
    module_stream: tuple[str, str] | None = None,
) -> tuple[str | None, bool]:
    """Check for duplicate CVE trackers (same CVE + component + fix version).

    *module_stream* is the ``(module, stream)`` pair of the current issue
    (e.g. ``("postgresql", "16")``), or ``None`` for non-modular issues.
    Candidates must have the exact same module:stream to count as duplicates.

    Returns (older_tracker_key, should_block):
      - (None, False): no duplicate found
      - ("RHEL-123", True): active older tracker exists, should block triage
      - ("RHEL-123", False): older tracker exists but closed/rejected, flag only
    """
    project = issue_key.rsplit("-", 1)[0]
    escaped_cve_id = cve_id.replace('"', '\\"')
    escaped_component = component.replace('"', '\\"')
    escaped_fix_version = fix_version.replace('"', '\\"')
    jql = (
        f'project = "{project}"'
        f' AND summary ~ "{escaped_cve_id}" AND component = "{escaped_component}"'
        f' AND fixVersion = "{escaped_fix_version}"'
        f' AND labels = "SecurityTracking" AND key != "{issue_key}"'
    )
    logger.info(f"Checking for duplicate trackers with JQL: {jql}")

    tool = SearchJiraIssuesTool()
    output = await tool.run(
        input={"jql": jql, "fields": ["status", "resolution", "summary"], "max_results": 50}
    )
    issues = [
        i
        for i in output.result
        if parse_module_stream(i.get("fields", {}).get("summary"), component) == module_stream
    ]

    if not issues:
        logger.info(f"No duplicate trackers found for {cve_id} in {component}/{fix_version}")
        return (None, False)

    current_num = _issue_number(issue_key)
    active_older: list[str] = []
    rejected_older: list[str] = []

    for issue in issues:
        key = issue.get("key", "")
        try:
            num = _issue_number(key)
        except (ValueError, IndexError):
            continue
        if not key.startswith(f"{project}-") or num >= current_num:
            continue

        resolution = issue.get("fields", {}).get("resolution")
        resolution_name = resolution.get("name", "") if isinstance(resolution, dict) else ""

        if resolution_name.upper() in _REJECTED_RESOLUTIONS:
            logger.info(f"  {key}: resolution={resolution_name} — rejected older tracker")
            rejected_older.append(key)
        else:
            status_name = (issue.get("fields", {}).get("status") or {}).get("name", "")
            logger.info(f"  {key}: status={status_name}, resolution={resolution_name} — active older tracker")
            active_older.append(key)

    if active_older:
        oldest = min(active_older, key=_issue_number)
        logger.info(f"Active duplicate tracker found: {oldest} (blocking {issue_key})")
        return (oldest, True)

    if rejected_older:
        oldest = min(rejected_older, key=_issue_number)
        logger.info(f"Rejected duplicate tracker found: {oldest} (flagging {issue_key}, not blocking)")
        return (oldest, False)

    logger.info(f"No older trackers found for {cve_id} in {component}/{fix_version}")
    return (None, False)


async def _check_zstream_fix_approach(
    cve_id: str, component: str, exclude_key: str, major_version: str
) -> tuple[FixApproach, list[str], str]:
    """Determine fix approach from Z-stream clone NVR (Low/Moderate Y-stream path).

    Used for Low/Moderate CVEs where the fix may come through CentOS Stream
    (no triage needed) or internally (triage needed).  Checks the Fixed in Build
    NVR on the same-major Z-stream clone and looks it up in CS Koji to decide.

    Returns (approach, pending_keys, detail) where detail describes why
    the decision was made (clone key, NVR checked, Koji result).
    """
    escaped_cve_id = cve_id.replace('"', '\\"')
    escaped_component = component.replace('"', '\\"')
    jql = (
        f'summary ~ "{escaped_cve_id}" AND component = "{escaped_component}"'
        f' AND labels = "SecurityTracking" AND key != "{exclude_key}"'
    )
    logger.info(f"Checking Z-stream fix approach for {cve_id} (major={major_version})")

    tool = SearchJiraIssuesTool()
    output = await tool.run(
        input={
            "jql": jql,
            "fields": ["fixVersions", FIXED_IN_BUILD_CUSTOM_FIELD, "status", "resolution"],
            "max_results": 50,
        }
    )
    issues = output.result or []

    rhel_config = await load_rhel_config()
    current_z_streams = rhel_config.get("current_z_streams", {})
    upcoming_z_streams = rhel_config.get("upcoming_z_streams", {})
    maintenance_majors = get_maintenance_majors(rhel_config)

    relevant_z_streams = {
        variant.lower()
        for streams in (current_z_streams, upcoming_z_streams)
        for major, v in streams.items()
        if major not in maintenance_majors and major == major_version
        for variant in get_fix_version_variants(v)
    }

    def _build_rhel_first_result(clone_key: str, detail: str) -> tuple[FixApproach, list, str]:
        """Helper to construct RHEL_FIRST result tuple consistently."""
        return (FixApproach.RHEL_FIRST, [], f"{clone_key} {detail}")

    pending_keys = []
    rhel_first_fallback = None  # Track RHEL_FIRST result if found, but keep checking for CS_FIRST

    for issue in issues:
        key = issue.get("key", "")
        fix_versions = issue.get("fields", {}).get("fixVersions", [])
        fv_names = [fv.get("name", "") for fv in fix_versions]
        if not any(fv.lower() in relevant_z_streams for fv in fv_names):
            continue

        status_name = (issue.get("fields", {}).get("status") or {}).get("name", "")
        resolution_name = (issue.get("fields", {}).get("resolution") or {}).get("name", "")

        if status_name.upper() == "CLOSED":
            if resolution_name.upper() in _REJECTED_RESOLUTIONS:
                logger.info(f"  {key}: Closed/{resolution_name} — rejected, skipping")
                continue
            if resolution_name.upper() in ("DONE-ERRATA", "DONE"):
                fixed_in_build = issue.get("fields", {}).get(FIXED_IN_BUILD_CUSTOM_FIELD)
                if fixed_in_build:
                    pass  # fall through to existing Koji check below
                else:
                    logger.info(
                        f"  {key}: Closed/{resolution_name} but no Fixed in Build NVR, "
                        "would assume RHEL first but checking remaining clones for CS builds"
                    )
                    if not rhel_first_fallback:
                        rhel_first_fallback = _build_rhel_first_result(
                            key, f"is Closed/{resolution_name} (no Fixed in Build NVR to check CS Koji)"
                        )
                    continue  # Keep checking other clones for CS_FIRST
            else:
                # Closed with a resolution that's not Done/Done-Errata/rejected - skip it
                logger.info(f"  {key}: Closed/{resolution_name} (not a shipping resolution) — skipping")
                continue

        fixed_in_build = issue.get("fields", {}).get(FIXED_IN_BUILD_CUSTOM_FIELD)
        if not fixed_in_build:
            logger.info(f"  {key}: no Fixed in Build yet")
            pending_keys.append(key)
            continue

        cs_nvr = nvr_to_cs_nvr(fixed_in_build)
        if not cs_nvr:
            logger.warning(
                f"  {key}: cannot derive CS NVR from {fixed_in_build}, "
                "would assume RHEL first but checking remaining clones"
            )
            if not rhel_first_fallback:
                rhel_first_fallback = _build_rhel_first_result(
                    key, f"has Fixed in Build {fixed_in_build} (could not derive CentOS Stream NVR)"
                )
            continue  # Keep checking for CS_FIRST

        logger.info(f"  {key}: Fixed in Build={fixed_in_build}, checking CS NVR={cs_nvr}")
        cs_build = await asyncio.to_thread(_get_koji_build, CENTOS_STREAM_KOJIHUB_URL, cs_nvr)
        if cs_build is not None:
            logger.info(f"  {key}: CS build {cs_nvr} found — CentOS Stream first approach")
            return (
                FixApproach.CS_FIRST,
                [],
                f"{key} has Fixed in Build {fixed_in_build}, "
                f"matching CentOS Stream build {cs_nvr} found in CS Koji",
            )
        logger.info(f"  {key}: CS build {cs_nvr} not found — RHEL first approach for this clone")
        if not rhel_first_fallback:
            rhel_first_fallback = _build_rhel_first_result(
                key,
                f"has Fixed in Build {fixed_in_build}, no matching CentOS Stream build {cs_nvr} in CS Koji",
            )
        # Continue checking remaining clones for CS_FIRST

    # If we found any RHEL_FIRST evidence, return it (shipped clone wins over pending)
    if rhel_first_fallback:
        logger.info("No CS build found across all clones, using RHEL first approach")
        return rhel_first_fallback

    # If all we found were pending clones, wait for them
    if pending_keys:
        logger.info(f"No Z-stream clone has Fixed in Build yet for {cve_id}, waiting: {pending_keys}")
        return (FixApproach.PENDING, pending_keys, "")

    logger.info(f"No relevant Z-stream clones for {cve_id} (major={major_version})")
    return (
        FixApproach.NO_ZSTREAM_CLONES,
        [],
        f"no relevant RHEL-{major_version} Z-stream clones",
    )


async def _get_applicable_zstream_variants(major_version: str) -> set[str] | None:
    """Get the applicable Z-stream version variants for a major version.

    Uses version mapper precedence: upcoming Z-stream first, falls back to current.
    This prevents older current-stream clones from overriding applicable upcoming clones.

    Returns a set of lowercase variant strings (e.g., {"rhel-9.9.z"}), or None if
    no applicable Z-stream exists or the major version is in maintenance.
    """
    rhel_config = await load_rhel_config()
    current_z_streams = rhel_config.get("current_z_streams", {})
    upcoming_z_streams = rhel_config.get("upcoming_z_streams", {})
    maintenance_majors = get_maintenance_majors(rhel_config)

    if major_version in maintenance_majors:
        logger.info(f"Major version {major_version} is in maintenance, no applicable Z-stream")
        return None

    # Use version mapper precedence: upcoming first, fall back to current
    applicable_z_stream = upcoming_z_streams.get(major_version) or current_z_streams.get(major_version)

    if not applicable_z_stream:
        logger.info(f"No applicable Z-stream found for major version {major_version}")
        return None

    variants = {variant.lower() for variant in get_fix_version_variants(applicable_z_stream)}
    logger.info(f"Applicable Z-stream for RHEL-{major_version}: {applicable_z_stream} (variants: {variants})")
    return variants


async def _check_zstream_not_affected(
    cve_id: str, component: str, exclude_key: str, major_version: str, summary: str
) -> list[str]:
    """Check if any Z-stream clone was triaged as NOT_AFFECTED.

    Used for Y-stream CVEs where we detected a CS_FIRST approach or are waiting
    for Z-stream to ship. Before skipping or postponing the Y-stream, we check
    if the Z-stream clones were actually not affected — in that case, the
    Y-stream should also be triaged to confirm it's not affected.

    For modular trackers, only matches clones with the same module stream.

    Returns list of Z-stream issue keys that have ymir_triaged_not_affected label.
    """
    # Check if there's an applicable Z-stream first (early return to avoid unnecessary Jira search)
    relevant_z_streams = await _get_applicable_zstream_variants(major_version)
    if not relevant_z_streams:
        logger.info(f"No applicable Z-stream for major version {major_version}, skipping NOT_AFFECTED check")
        return []

    # Parse module stream from current issue to filter modular clones
    current_module_stream = parse_module_stream(summary, component)

    escaped_cve_id = cve_id.replace('"', '\\"')
    escaped_component = component.replace('"', '\\"')
    # Build fixVersion filter from variants to narrow the search and avoid hitting max_results limit
    fv_filter = " OR ".join(f'fixVersion = "{fv}"' for fv in relevant_z_streams)
    jql = (
        f'summary ~ "{escaped_cve_id}" AND component = "{escaped_component}"'
        f' AND labels = "SecurityTracking" AND labels = "ymir_triaged_not_affected"'
        f" AND ({fv_filter})"
        f' AND key != "{exclude_key}"'
    )
    logger.info(
        f"Checking for NOT_AFFECTED Z-stream clones for {cve_id} "
        f"(major={major_version}, modular={current_module_stream is not None})"
    )

    tool = SearchJiraIssuesTool()
    output = await tool.run(
        input={
            "jql": jql,
            "fields": ["fixVersions", "summary"],
            "max_results": 50,
        }
    )
    issues = output.result or []

    not_affected_keys = []
    for issue in issues:
        key = issue.get("key", "")
        fix_versions = issue.get("fields", {}).get("fixVersions", [])
        fv_names = [fv.get("name", "") for fv in fix_versions]

        # Check if fix version matches
        if not any(fv.lower() in relevant_z_streams for fv in fv_names):
            continue

        # Check if module stream matches (both modular with same module/stream, or both non-modular)
        issue_summary = issue.get("fields", {}).get("summary", "")
        issue_module_stream = parse_module_stream(issue_summary, component)

        if current_module_stream != issue_module_stream:
            logger.info(
                f"  {key}: module stream mismatch (current={current_module_stream}, "
                f"clone={issue_module_stream}) — skipping"
            )
            continue

        logger.info(f"  {key}: fixVersions={fv_names} — NOT_AFFECTED Z-stream clone found")
        not_affected_keys.append(key)

    if not_affected_keys:
        logger.info(
            f"Found {len(not_affected_keys)} NOT_AFFECTED Z-stream clone(s) for {cve_id}: {not_affected_keys}"
        )
    else:
        logger.info(f"No NOT_AFFECTED Z-stream clones found for {cve_id} (major={major_version})")

    return not_affected_keys


async def _check_zstream_pending_triage(
    cve_id: str, component: str, exclude_key: str, major_version: str, summary: str
) -> list[str]:
    """Check if Z-stream clones exist but haven't been triaged yet.

    Used for Y-stream CVEs where CS_FIRST approach was detected. If Z-stream
    clones exist but don't have any ymir_triaged* terminal labels, we should
    wait for them to be triaged before deciding whether the Y-stream should be
    skipped or triaged.

    For modular trackers, only matches clones with the same module stream.

    Returns list of Z-stream issue keys without ymir_triaged* terminal labels.
    """
    # Check if there's an applicable Z-stream first (early return to avoid unnecessary Jira search)
    relevant_z_streams = await _get_applicable_zstream_variants(major_version)
    if not relevant_z_streams:
        logger.info(
            f"No applicable Z-stream for major version {major_version}, skipping pending-triage check"
        )
        return []

    # Parse module stream from current issue to filter modular clones
    current_module_stream = parse_module_stream(summary, component)

    escaped_cve_id = cve_id.replace('"', '\\"')
    escaped_component = component.replace('"', '\\"')
    # Build fixVersion filter from variants to narrow the search and avoid hitting max_results limit
    fv_filter = " OR ".join(f'fixVersion = "{fv}"' for fv in relevant_z_streams)
    # Search for Z-stream clones without any terminal SUCCESS labels.
    # Terminal success labels indicate the Z-stream fix path is working:
    # - ymir_triaged_* (backport/rebase/rebuild/not_affected - triage decision made)
    # - ymir_postponed_* (dependency/no_patch/pr_pending - postponed with reason, also terminal)
    # - ymir_*ed (backported/rebased/rebuilt - action completed successfully)
    # - ymir_needs_attention (clarification needed - terminal blocked state)
    # - ymir_triage_errored (exhausted retries - terminal error state)
    #
    # Note: Failed/errored action labels (ymir_*_failed, ymir_*_errored) are NOT
    # excluded because they indicate the Z-stream path is blocked/stuck, so the
    # Y-stream should not be skipped (it might be needed as a fallback or the
    # failure might be retried).
    #
    # ymir_triaged_postponed is deprecated (never applied by current code, replaced
    # by ymir_postponed_* labels with specific reasons).
    #
    # Non-terminal labels like ymir_triage_in_progress are also not excluded.
    jql = (
        f'summary ~ "{escaped_cve_id}" AND component = "{escaped_component}"'
        f' AND labels = "SecurityTracking"'
        f' AND labels != "ymir_triaged_backport"'
        f' AND labels != "ymir_triaged_rebase"'
        f' AND labels != "ymir_triaged_rebuild"'
        f' AND labels != "ymir_triaged_deferred_backport"'
        f' AND labels != "ymir_triaged_deferred_rebase"'
        f' AND labels != "ymir_triaged_deferred_rebuild"'
        f' AND labels != "ymir_triaged_postponed"'
        f' AND labels != "ymir_triaged_not_affected"'
        f' AND labels != "ymir_triaged_already_fixed"'
        f' AND labels != "ymir_triaged"'
        f' AND labels != "ymir_postponed_dependency"'
        f' AND labels != "ymir_postponed_no_patch"'
        f' AND labels != "ymir_postponed_pr_pending"'
        f' AND labels != "ymir_backported"'
        f' AND labels != "ymir_rebased"'
        f' AND labels != "ymir_rebuilt"'
        f' AND labels != "ymir_needs_attention"'
        f' AND labels != "ymir_triage_errored"'
        f" AND ({fv_filter})"
        f' AND key != "{exclude_key}"'
    )
    logger.info(
        f"Checking for pending-triage Z-stream clones for {cve_id} "
        f"(major={major_version}, modular={current_module_stream is not None})"
    )

    tool = SearchJiraIssuesTool()
    output = await tool.run(
        input={
            "jql": jql,
            "fields": ["fixVersions", "labels", "summary"],
            "max_results": 50,
        }
    )
    issues = output.result or []

    pending_keys = []
    for issue in issues:
        key = issue.get("key", "")
        fix_versions = issue.get("fields", {}).get("fixVersions", [])
        fv_names = [fv.get("name", "") for fv in fix_versions]
        labels = issue.get("fields", {}).get("labels", [])

        # Check if fix version matches
        if not any(fv.lower() in relevant_z_streams for fv in fv_names):
            continue

        # Check if module stream matches (both modular with same module/stream, or both non-modular)
        issue_summary = issue.get("fields", {}).get("summary", "")
        issue_module_stream = parse_module_stream(issue_summary, component)

        if current_module_stream != issue_module_stream:
            logger.info(
                f"  {key}: module stream mismatch (current={current_module_stream}, "
                f"clone={issue_module_stream}) — skipping"
            )
            continue

        logger.info(f"  {key}: fixVersions={fv_names}, labels={labels} — pending triage")
        pending_keys.append(key)

    if pending_keys:
        logger.info(
            f"Found {len(pending_keys)} pending-triage Z-stream clone(s) for {cve_id}: {pending_keys}"
        )
    else:
        logger.info(f"No pending-triage Z-stream clones found for {cve_id} (major={major_version})")

    return pending_keys


class CheckCveTriageEligibilityToolInput(BaseModel):
    issue_key: str = Field(description="Jira issue key (e.g. RHEL-12345)")


class CheckCveTriageEligibilityTool(
    Tool[
        CheckCveTriageEligibilityToolInput,
        ToolRunOptions,
        JSONToolOutput[CVEEligibilityResult],
    ]
):
    name = "check_cve_triage_eligibility"
    timeout = 120
    description = """
    Analyzes if a Jira issue represents a CVE and determines when it should be processed by triage agent.

    Returns CVEEligibilityResult with eligibility:
    - IMMEDIATELY: proceed to triage
    - PENDING_DEPENDENCIES: waiting for Z-stream dependency (errata to ship, or Fixed in Build NVR)
    - NEVER: reject (embargoed, CentOS Stream first approach, missing data, etc.)
    """
    input_schema = CheckCveTriageEligibilityToolInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "jira", self.name],
            creator=self,
        )

    async def _run(
        self,
        tool_input: CheckCveTriageEligibilityToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> JSONToolOutput[dict[str, Any]]:
        issue_key = tool_input.issue_key
        headers = get_jira_auth_headers()
        jira_url = urljoin(os.getenv("JIRA_URL"), f"rest/api/3/issue/{issue_key}")
        logger.info(f"Connecting to JIRA API to check CVE eligibility: {jira_url}")

        async with aiohttpClientSession(timeout=AIOHTTP_TIMEOUT) as session:
            with tool_error_context(
                f"Failed to get Jira data for {issue_key}",
                issue_key=issue_key,
            ):
                async with aiohttp_get_with_retries(
                    session,
                    jira_url,
                    headers=headers,
                ) as response:
                    response.raise_for_status()
                    jira_data = await response.json()

        fields = jira_data.get("fields", {})
        labels = fields.get("labels", [])

        if "SecurityTracking" not in labels:
            return JSONToolOutput(
                CVEEligibilityResult(
                    is_cve=False,
                    eligibility=TriageEligibility.IMMEDIATELY,
                    reason="Not a CVE",
                ).model_dump()
            )

        fix_versions = fields.get("fixVersions", [])
        if not fix_versions:
            return JSONToolOutput(
                CVEEligibilityResult(
                    is_cve=True,
                    eligibility=TriageEligibility.NEVER,
                    reason="CVE has no target release specified (Fix Versions field is empty)",
                    error="CVE has no target release specified (Fix Versions field is empty)",
                ).model_dump()
            )

        target_version = fix_versions[0].get("name", "")

        rhel_config = await load_rhel_config()
        target_version = normalize_fix_version(target_version, rhel_config)

        # --- Duplicate tracker check (runs before Y/Z-stream branching) ---
        try:
            duplicate_of = await self._check_for_duplicate(issue_key, fields, target_version)
        except _DuplicateTrackerBlocked as dup:
            return JSONToolOutput(
                CVEEligibilityResult(
                    is_cve=True,
                    eligibility=TriageEligibility.NEVER,
                    reason=dup.reason,
                    duplicate_of=dup.duplicate_of,
                ).model_dump()
            )

        if re.match(r"^rhel-\d+\.\d+$", target_version.lower()):
            return await self._check_ystream_eligibility(
                issue_key,
                fields,
                target_version,
                duplicate_of=duplicate_of,
            )

        embargo = fields.get(EMBARGO_CUSTOM_FIELD, {}).get("value", "")
        if embargo == "True":
            return JSONToolOutput(
                CVEEligibilityResult(
                    is_cve=True,
                    eligibility=TriageEligibility.NEVER,
                    reason="CVE is embargoed",
                ).model_dump()
            )

        upcoming_z_streams = rhel_config.get("upcoming_z_streams", {})
        current_z_streams = rhel_config.get("current_z_streams", {})
        latest_z_streams = current_z_streams | upcoming_z_streams

        needs_internal_fix = False
        severity = fields.get(SEVERITY_CUSTOM_FIELD, {}).get("value", "")

        if target_version.lower() not in [v.lower() for v in latest_z_streams.values()]:
            needs_internal_fix = True
            reason = f"Z-stream CVE ({target_version}) not in latest z-streams, internal fix is needed first"
        elif severity not in (Severity.LOW.value, Severity.MODERATE.value):
            needs_internal_fix = True
            reason = (
                f"High severity Z-stream CVE ({target_version}, {severity}) — "
                "RHEL first approach, internal fix is needed first"
            )
        else:
            reason = (
                f"Z-stream CVE ({target_version}, {severity} severity) — "
                "CentOS Stream first approach, fix will be inherited"
            )

        return JSONToolOutput(
            CVEEligibilityResult(
                is_cve=True,
                eligibility=TriageEligibility.IMMEDIATELY,
                reason=reason,
                needs_internal_fix=needs_internal_fix,
                duplicate_of=duplicate_of,
            ).model_dump()
        )

    async def _check_for_dependency_blocker(
        self,
        issue_key: str,
        fields: dict[str, Any],
        target_version: str,
        duplicate_of: str | None = None,
    ) -> tuple[JSONToolOutput[dict[str, Any]] | None, list[ShippedZStreamCandidate]]:
        """Return a blocker response and any shipped inheritance candidates."""
        summary = fields.get("summary", "")
        cve_id = extract_cve_id(summary)

        if not cve_id:
            logger.warning(f"Cannot extract CVE ID from summary: {summary!r}")
            return (
                JSONToolOutput(
                    CVEEligibilityResult(
                        is_cve=True,
                        eligibility=TriageEligibility.NEVER,
                        reason=f"CVE ({target_version}): cannot extract CVE ID from summary",
                    ).model_dump()
                ),
                [],
            )

        logger.info(f"Extracted CVE ID: {cve_id}")
        components = fields.get("components", [])
        component = components[0].get("name", "") if components else ""
        if not component:
            logger.warning(f"No component set on {issue_key}")
            return (
                JSONToolOutput(
                    CVEEligibilityResult(
                        is_cve=True,
                        eligibility=TriageEligibility.NEVER,
                        reason=f"CVE {cve_id} ({target_version}): no component set on issue",
                    ).model_dump()
                ),
                [],
            )

        logger.info(f"Checking clones for {cve_id}, component={component}, exclude={issue_key}")
        try:
            dependency = await _check_zstream_clones_shipped(cve_id, component, issue_key)
        except Exception as e:
            logger.warning(f"Clone dependency check failed for {cve_id}: {e}")
            return (
                JSONToolOutput(
                    CVEEligibilityResult(
                        is_cve=True,
                        eligibility=TriageEligibility.NEVER,
                        reason=f"CVE {cve_id} ({target_version}): clone dependency check failed: {e}",
                        error=str(e),
                    ).model_dump()
                ),
                [],
            )

        if dependency.any_shipped:
            logger.info(
                f"Dependency check for {issue_key} ({target_version}): "
                f"at least one clone for {cve_id} shipped"
            )
            return None, dependency.shipped_candidates

        # Before postponing, check if any Z-stream clones were NOT_AFFECTED
        parsed = parse_rhel_version(target_version)
        major_version = parsed[0] if parsed else None
        if major_version:
            try:
                not_affected_clones = await _check_zstream_not_affected(
                    cve_id, component, issue_key, major_version, summary
                )
            except Exception as e:
                logger.warning(f"Z-stream NOT_AFFECTED check failed for {cve_id}: {e}")
                return (
                    JSONToolOutput(
                        CVEEligibilityResult(
                            is_cve=True,
                            eligibility=TriageEligibility.NEVER,
                            reason=f"CVE {cve_id} ({target_version}): NOT_AFFECTED check failed: {e}",
                            error=str(e),
                        ).model_dump()
                    ),
                    [],
                )

            if not_affected_clones:
                logger.info(
                    f"Z-stream clone(s) {not_affected_clones} for {cve_id} were NOT_AFFECTED, "
                    "Y-stream should also be triaged"
                )
                # Return a result with NOT_AFFECTED-specific reason (don't return None)
                return (
                    JSONToolOutput(
                        CVEEligibilityResult(
                            is_cve=True,
                            eligibility=TriageEligibility.IMMEDIATELY,
                            reason=(
                                f"Y-stream CVE ({target_version}): "
                                f"Z-stream clone {not_affected_clones[0]} was NOT_AFFECTED, "
                                "checking if Y-stream is also not affected"
                            ),
                            needs_internal_fix=False,
                            duplicate_of=duplicate_of,
                        ).model_dump()
                    ),
                    [],
                )

        logger.info(
            f"Dependency check for {issue_key} ({target_version}): PENDING_DEPENDENCIES "
            f"(no clones shipped yet, waiting for: {dependency.pending_keys})"
        )
        return (
            JSONToolOutput(
                CVEEligibilityResult(
                    is_cve=True,
                    eligibility=TriageEligibility.PENDING_DEPENDENCIES,
                    reason=(
                        f"CVE {cve_id} ({target_version}): "
                        "waiting for at least one Z-stream clone to ship — "
                        "RHEL first approach, internal fix is needed first"
                    ),
                    needs_internal_fix=False,
                    pending_zstream_issues=dependency.pending_keys,
                ).model_dump()
            ),
            [],
        )

    async def _check_for_duplicate(
        self,
        issue_key: str,
        fields: dict[str, Any],
        target_version: str,
    ) -> str | None:
        """Run the duplicate tracker check and return early for blocking duplicates.

        Returns the ``duplicate_of`` key (for non-blocking flagging) or *None*.
        For blocking duplicates, returns the key directly — the caller must
        check and short-circuit.  We intentionally return just the key here
        so the caller can decide whether to block (NEVER) based on context;
        the blocking decision is made by ``_check_duplicate_tracker`` already.
        """
        summary = fields.get("summary", "")
        cve_id = extract_cve_id(summary)
        components = fields.get("components", [])
        component = components[0].get("name", "") if components else ""

        if not cve_id or not component:
            return None

        try:
            dup_key, should_block = await _check_duplicate_tracker(
                cve_id,
                component,
                target_version,
                issue_key,
                module_stream=parse_module_stream(summary, component),
            )
        except Exception as e:
            logger.warning(f"Duplicate tracker check failed for {issue_key}: {e}")
            return None

        if dup_key and should_block:
            raise _DuplicateTrackerBlocked(
                duplicate_of=dup_key,
                reason=(
                    f"Duplicate tracker: {issue_key} duplicates older active tracker "
                    f"{dup_key} (same CVE {cve_id}, component {component}, "
                    f"fix version {target_version})"
                ),
            )

        return dup_key

    async def _check_ystream_eligibility(
        self,
        issue_key: str,
        fields: dict[str, Any],
        target_version: str,
        *,
        duplicate_of: str | None = None,
    ) -> JSONToolOutput[dict[str, Any]]:
        logger.info(f"Y-stream CVE detected ({target_version})")

        severity = fields.get(SEVERITY_CUSTOM_FIELD, {}).get("value", "")
        is_low_moderate = severity in (Severity.LOW.value, Severity.MODERATE.value)
        parsed = parse_rhel_version(target_version)
        major_version = parsed[0] if parsed else None

        if is_low_moderate:
            return await self._check_lowmod_ystream_eligibility(
                issue_key,
                fields,
                target_version,
                severity,
                major_version,
                duplicate_of=duplicate_of,
            )

        logger.info(f"Severity is {severity or 'unset'}, checking Z-stream dependencies")
        blocker, shipped_candidates = await self._check_for_dependency_blocker(
            issue_key, fields, target_version, duplicate_of=duplicate_of
        )
        if blocker is not None:
            return blocker

        return JSONToolOutput(
            CVEEligibilityResult(
                is_cve=True,
                eligibility=TriageEligibility.IMMEDIATELY,
                reason=(
                    f"Y-stream CVE ({target_version}): "
                    "at least one Z-stream clone shipped, eligible for triage"
                ),
                needs_internal_fix=False,
                duplicate_of=duplicate_of,
                shipped_zstream_candidates=(
                    shipped_candidates
                    if severity in (Severity.IMPORTANT.value, Severity.CRITICAL.value)
                    else []
                ),
            ).model_dump()
        )

    async def _check_lowmod_ystream_eligibility(
        self,
        issue_key: str,
        fields: dict[str, Any],
        target_version: str,
        severity: str,
        major_version: str | None,
        *,
        duplicate_of: str | None = None,
    ) -> JSONToolOutput[dict[str, Any]]:
        logger.info(
            f"Y-stream CVE {issue_key} has {severity} severity, "
            "checking Z-stream fix approach via Fixed in Build NVR"
        )

        summary = fields.get("summary", "")
        cve_id = extract_cve_id(summary)
        if not cve_id:
            return JSONToolOutput(
                CVEEligibilityResult(
                    is_cve=True,
                    eligibility=TriageEligibility.NEVER,
                    reason=f"CVE ({target_version}): cannot extract CVE ID from summary",
                ).model_dump()
            )

        components = fields.get("components", [])
        component = components[0].get("name", "") if components else ""
        if not component:
            return JSONToolOutput(
                CVEEligibilityResult(
                    is_cve=True,
                    eligibility=TriageEligibility.NEVER,
                    reason=f"CVE {cve_id} ({target_version}): no component set on issue",
                ).model_dump()
            )

        if not major_version:
            return JSONToolOutput(
                CVEEligibilityResult(
                    is_cve=True,
                    eligibility=TriageEligibility.NEVER,
                    reason=f"CVE {cve_id} ({target_version}): cannot parse major version",
                ).model_dump()
            )

        try:
            approach, pending_keys, detail = await _check_zstream_fix_approach(
                cve_id, component, issue_key, major_version
            )
        except Exception as e:
            logger.warning(f"Z-stream fix approach check failed for {cve_id}: {e}")
            return JSONToolOutput(
                CVEEligibilityResult(
                    is_cve=True,
                    eligibility=TriageEligibility.NEVER,
                    reason=f"CVE {cve_id} ({target_version}): fix approach check failed: {e}",
                    error=str(e),
                ).model_dump()
            )

        if approach is FixApproach.PENDING or approach is FixApproach.CS_FIRST:
            # Before skipping the Y-stream, check if Z-stream clones were NOT_AFFECTED
            try:
                not_affected_clones = await _check_zstream_not_affected(
                    cve_id, component, issue_key, major_version, summary
                )
            except Exception as e:
                logger.warning(f"Z-stream NOT_AFFECTED check failed for {cve_id}: {e}")
                return JSONToolOutput(
                    CVEEligibilityResult(
                        is_cve=True,
                        eligibility=TriageEligibility.NEVER,
                        reason=f"CVE {cve_id} ({target_version}): NOT_AFFECTED check failed: {e}",
                        error=str(e),
                    ).model_dump()
                )

            if not_affected_clones:
                logger.info(
                    f"Z-stream clone(s) {not_affected_clones} for {cve_id} were NOT_AFFECTED, "
                    "Y-stream should also be triaged"
                )
                return JSONToolOutput(
                    CVEEligibilityResult(
                        is_cve=True,
                        eligibility=TriageEligibility.IMMEDIATELY,
                        reason=(
                            f"Y-stream CVE ({target_version}, {severity} severity): "
                            f"Z-stream clone {not_affected_clones[0]} was not affected, "
                            "checking if Y-stream is also not affected"
                        ),
                        needs_internal_fix=False,
                        duplicate_of=duplicate_of,
                    ).model_dump()
                )

            # Check if Z-stream clones exist but haven't been triaged yet
            try:
                pending_triage = await _check_zstream_pending_triage(
                    cve_id, component, issue_key, major_version, summary
                )
            except Exception as e:
                logger.warning(f"Z-stream pending triage check failed for {cve_id}: {e}")
                return JSONToolOutput(
                    CVEEligibilityResult(
                        is_cve=True,
                        eligibility=TriageEligibility.NEVER,
                        reason=f"CVE {cve_id} ({target_version}): pending triage check failed: {e}",
                        error=str(e),
                    ).model_dump()
                )

            if pending_triage:
                logger.info(
                    f"Z-stream clone(s) {pending_triage} for {cve_id} pending triage, "
                    "waiting for results before deciding Y-stream eligibility"
                )
                return JSONToolOutput(
                    CVEEligibilityResult(
                        is_cve=True,
                        eligibility=TriageEligibility.PENDING_DEPENDENCIES,
                        reason=(
                            f"Y-stream CVE ({target_version}, {severity} severity): "
                            f"waiting for Z-stream clone triage results to determine if CVE is affected "
                            f"(CentOS Stream first approach detected via {detail})"
                        ),
                        needs_internal_fix=False,
                        pending_zstream_issues=pending_triage,
                    ).model_dump()
                )

            # No NOT_AFFECTED clones and no pending-triage clones found
            if approach is FixApproach.PENDING:
                # Still waiting for Fixed in Build to determine fix approach
                return JSONToolOutput(
                    CVEEligibilityResult(
                        is_cve=True,
                        eligibility=TriageEligibility.PENDING_DEPENDENCIES,
                        reason=(
                            f"Y-stream CVE ({target_version}, {severity} severity): "
                            f"waiting for RHEL-{major_version} Z-stream clone Fixed in Build "
                            "to determine fix path (CentOS Stream first or RHEL first approach)"
                        ),
                        needs_internal_fix=False,
                        pending_zstream_issues=pending_keys,
                    ).model_dump()
                )
            # Z-stream clones were triaged and ARE affected (CS-first path applies)
            return JSONToolOutput(
                CVEEligibilityResult(
                    is_cve=True,
                    eligibility=TriageEligibility.NEVER,
                    reason=(
                        f"Y-stream CVE ({target_version}, {severity} severity): "
                        f"CentOS Stream first approach, fix will be inherited — {detail}"
                    ),
                    needs_internal_fix=False,
                ).model_dump()
            )

        if approach is FixApproach.NO_ZSTREAM_CLONES:
            return JSONToolOutput(
                CVEEligibilityResult(
                    is_cve=True,
                    eligibility=TriageEligibility.IMMEDIATELY,
                    reason=(
                        f"Y-stream CVE ({target_version}, {severity} severity): {detail}, eligible for triage"
                    ),
                    needs_internal_fix=False,
                    duplicate_of=duplicate_of,
                ).model_dump()
            )

        return JSONToolOutput(
            CVEEligibilityResult(
                is_cve=True,
                eligibility=TriageEligibility.IMMEDIATELY,
                reason=(
                    f"Y-stream CVE ({target_version}, {severity} severity): RHEL first approach — {detail}"
                ),
                needs_internal_fix=False,
                duplicate_of=duplicate_of,
            ).model_dump()
        )


class ChangeJiraStatusToolInput(BaseModel):
    issue_key: str = Field(description="Jira issue key (e.g. RHEL-12345)")
    status: str = Field(
        description="New status to transition to (e.g. 'In Progress', 'Done', 'Closed')",
    )


class ChangeJiraStatusTool(Tool[ChangeJiraStatusToolInput, ToolRunOptions, StringToolOutput]):
    name = "change_jira_status"
    timeout = 120
    description = """
    Transitions a Jira issue to the requested status when available.
    """
    input_schema = ChangeJiraStatusToolInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "jira", self.name],
            creator=self,
        )

    async def _run(
        self,
        tool_input: ChangeJiraStatusToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> StringToolOutput:
        issue_key = tool_input.issue_key
        status = tool_input.status
        if os.getenv("DRY_RUN", "False").lower() == "true":
            return StringToolOutput(
                result=f"Dry run, not changing status of {issue_key} "
                f"to {status} (this is expected, not an error)"
            )
        if _skip_jira_writes():
            return StringToolOutput(
                result=f"JIRA_DRY_RUN is set, not changing status "
                f"of {issue_key} (this is expected, not an error)"
            )

        headers = get_jira_auth_headers()
        jira_url = urljoin(os.getenv("JIRA_URL"), f"rest/api/3/issue/{issue_key}/transitions")
        logger.info(f"Connecting to JIRA API to change status: {jira_url}")

        async with aiohttpClientSession(timeout=AIOHTTP_TIMEOUT) as session:
            try:
                async with aiohttp_get_with_retries(
                    session,
                    urljoin(os.getenv("JIRA_URL"), f"rest/api/3/issue/{issue_key}"),
                    params={"fields": "status"},
                    headers=headers,
                ) as response:
                    response.raise_for_status()
                    current_issue = await response.json()
                    current_status = current_issue.get("fields", {}).get("status", {}).get("name", "")
                    if current_status.lower() == status.lower():
                        return StringToolOutput(
                            result=(
                                f"JIRA issue {issue_key} is already in status '{current_status}', "
                                "no change needed (this is expected, not an error)"
                            )
                        )
            except (aiohttp.ClientError, TimeoutError):
                pass

            with tool_error_context(
                f"Failed to get available transitions for {issue_key}", target_status=status
            ):
                async with aiohttp_get_with_retries(session, jira_url, headers=headers) as resp:
                    resp.raise_for_status()
                    transitions = (await resp.json()).get("transitions", [])

            transition = next(
                (t for t in transitions if t.get("to", {}).get("name", "").lower() == status.lower()),
                None,
            )

            if not transition:
                available = ", ".join(t.get("to", {}).get("name", "?") for t in transitions)
                raise ToolError(f"Status '{status}' is not available for {issue_key}. Available: {available}")

            with tool_error_context(
                f"Failed to change status of {issue_key} to {status}",
                issue_key=issue_key,
                status=status,
            ):
                async with session.post(
                    jira_url,
                    json={"transition": {"id": transition["id"]}},
                    headers=headers,
                ) as resp:
                    resp.raise_for_status()

        return StringToolOutput(result=f"Successfully changed status of {issue_key} to {status}")


class EditJiraLabelsToolInput(BaseModel):
    issue_key: str = Field(description="Jira issue key (e.g. RHEL-12345)")
    labels_to_add: list[str] | None = Field(default=None, description="List of labels to add to the issue")
    labels_to_remove: list[str] | None = Field(
        default=None, description="List of labels to remove from the issue"
    )


class EditJiraLabelsTool(Tool[EditJiraLabelsToolInput, ToolRunOptions, StringToolOutput]):
    name = "edit_jira_labels"
    timeout = 120
    description = """
    Edits labels on a Jira issue by adding and/or removing specified labels.
    """
    input_schema = EditJiraLabelsToolInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "jira", self.name],
            creator=self,
        )

    async def _run(
        self,
        tool_input: EditJiraLabelsToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> StringToolOutput:
        issue_key = tool_input.issue_key
        labels_to_add = tool_input.labels_to_add
        labels_to_remove = tool_input.labels_to_remove
        if not (labels_to_add or labels_to_remove):
            return StringToolOutput(result=f"No label changes requested for {issue_key}")

        if os.getenv("DRY_RUN", "False").lower() == "true":
            return StringToolOutput(
                result=f"Dry run, not editing labels on {issue_key} (this is expected, not an error)"
            )
        if _skip_jira_writes():
            return StringToolOutput(
                result=f"JIRA_DRY_RUN is set, not editing labels "
                f"on {issue_key} (this is expected, not an error)"
            )

        jira_url = urljoin(os.getenv("JIRA_URL"), f"rest/api/3/issue/{issue_key}")
        logger.info(f"Connecting to JIRA API to edit labels: {jira_url}")
        headers = get_jira_auth_headers()

        update_payload = []
        if labels_to_add:
            update_payload.extend([{"add": label} for label in labels_to_add])
        if labels_to_remove:
            update_payload.extend([{"remove": label} for label in labels_to_remove])

        payload = {"update": {"labels": update_payload}}

        async with aiohttpClientSession(timeout=AIOHTTP_TIMEOUT) as session:
            with tool_error_context(
                f"Failed to edit labels on {issue_key}",
                adding=labels_to_add,
                removing=labels_to_remove,
            ):
                await jira_api_put(
                    f"issue/{issue_key}",
                    json=payload,
                    headers=headers,
                    api_version="3",
                    base_url=os.getenv("JIRA_URL"),
                    session=session,
                )

        return StringToolOutput(result=f"Successfully edited labels on {issue_key}.")


class VerifyIssueAuthorToolInput(BaseModel):
    issue_key: str = Field(description="Jira issue key (e.g. RHEL-12345)")


class VerifyIssueAuthorTool(Tool[VerifyIssueAuthorToolInput, ToolRunOptions, JSONToolOutput[bool]]):
    name = "verify_issue_author"
    timeout = 120
    description = """
    Verifies if the author of the Jira issue is a Red Hat employee by checking their group membership.
    Supports both Jira Server (using 'key') and Jira Cloud (using 'accountId').
    """
    input_schema = VerifyIssueAuthorToolInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "jira", self.name],
            creator=self,
        )

    async def _run(
        self,
        tool_input: VerifyIssueAuthorToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> JSONToolOutput[bool]:
        issue_key = tool_input.issue_key
        headers = get_jira_auth_headers()
        jira_url = urljoin(os.getenv("JIRA_URL"), f"rest/api/3/issue/{issue_key}")
        logger.info(f"Connecting to JIRA API to verify issue author: {jira_url}")

        async with aiohttpClientSession(timeout=AIOHTTP_TIMEOUT) as session:
            with tool_error_context(
                f"Failed to get Jira data for {issue_key}",
                issue_key=issue_key,
            ):
                async with aiohttp_get_with_retries(
                    session,
                    jira_url,
                    headers=headers,
                ) as response:
                    response.raise_for_status()
                    issue_data = await response.json()

            reporter = issue_data.get("fields", {}).get("reporter", {})

            author_key = reporter.get("key")
            author_account_id = reporter.get("accountId")

            if not author_key and not author_account_id:
                return JSONToolOutput(result=False)

            params = {"expand": "groups"}
            if author_account_id:
                params["accountId"] = author_account_id
            elif author_key:
                params["key"] = author_key

            with tool_error_context(
                f"Failed to get user groups for issue {issue_key}",
                issue_key=issue_key,
            ):
                async with aiohttp_get_with_retries(
                    session,
                    urljoin(os.getenv("JIRA_URL"), "rest/api/3/user"),
                    params=params,
                    headers=headers,
                ) as user_response:
                    user_response.raise_for_status()
                    user_data = await user_response.json()

            ok = any(
                group.get("name") == RH_EMPLOYEE_GROUP
                for group in user_data.get("groups", {}).get("items", [])
            )
            return JSONToolOutput(result=ok)


class SearchJiraIssuesToolInput(BaseModel):
    jql: str = Field(
        description=(
            'JQL query string (e.g., \'component = "fence-agents" AND summary ~ "fix missing statuses"\')'
        ),
    )
    fields: list[str] | None = Field(
        default=None,
        description=(
            "List of fields to return (e.g., ['key', 'id', 'summary', 'fixVersions']). "
            "Defaults to key, id, summary, fixVersions."
        ),
    )
    max_results: int = Field(default=50, description="Maximum number of results to return")
    fetch_all: bool = Field(
        default=False, description="Follow Jira page tokens to return all matching issues"
    )


class SearchJiraIssuesTool(
    Tool[SearchJiraIssuesToolInput, ToolRunOptions, JSONToolOutput[list[dict[str, Any]]]]
):
    name = "search_jira_issues"
    timeout = 120
    description = """
    Searches Jira using the provided JQL query and returns matching issues
    with the specified fields.
    """
    input_schema = SearchJiraIssuesToolInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "jira", self.name],
            creator=self,
        )

    async def _run(
        self,
        tool_input: SearchJiraIssuesToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> JSONToolOutput[list[dict[str, Any]]]:
        jql = tool_input.jql
        fields = tool_input.fields if tool_input.fields is not None else ["key", "summary", "fixVersions"]
        max_results = tool_input.max_results

        headers = get_jira_auth_headers()
        logger.info(f"Searching Jira with JQL: {jql}")

        json_payload = {
            "jql": jql,
            "maxResults": max_results,
            "fields": fields,
        }

        issues = []
        seen_tokens = set()
        async with aiohttpClientSession(timeout=AIOHTTP_TIMEOUT) as session:
            with tool_error_context("Failed to search Jira issues", jql=jql):
                while True:
                    data = await jira_api_post(
                        "search/jql",
                        json=json_payload,
                        headers=headers,
                        api_version="3",
                        base_url=os.getenv("JIRA_URL"),
                        session=session,
                        decode_response=True,
                    )
                    page = data.get("issues")
                    if not isinstance(page, list):
                        raise ValueError("Jira search returned an invalid issues list")
                    issues.extend(page)
                    if not tool_input.fetch_all or data.get("isLast") is True:
                        break
                    token = data.get("nextPageToken")
                    if not token:
                        if data.get("isLast") is False:
                            raise ValueError("Jira search omitted the next page token")
                        break
                    if token in seen_tokens:
                        raise ValueError("Jira search pagination did not make progress")
                    seen_tokens.add(token)
                    json_payload["nextPageToken"] = token

        logger.info(f"Jira search returned {len(issues)} issues")

        out = [
            {
                "key": issue.get("key"),
                "id": issue.get("id"),
                "fields": {f: issue.get("fields", {}).get(f) for f in fields if f not in ("key", "id")},
            }
            for issue in issues
        ]
        return JSONToolOutput(result=out)


async def _fetch_dev_status_details(
    session: Any,
    issue_key: str,
    headers: dict,
    jira_base: str,
    summary_category: str,
    data_type: str,
) -> list[dict[str, Any]]:
    """Resolve a Jira issue ID, fetch the dev-status summary, and return
    aggregated detail records for every application type found under
    *summary_category* (e.g. ``"repository"`` or ``"pullrequest"``)."""
    issue_url = urljoin(jira_base, f"rest/api/3/issue/{issue_key}")
    with tool_error_context(
        f"Failed to resolve issue ID for {issue_key}",
        issue_key=issue_key,
    ):
        async with aiohttp_get_with_retries(
            session, issue_url, params={"fields": ""}, headers=headers
        ) as response:
            response.raise_for_status()
            issue_data = await response.json()
            issue_id = issue_data["id"]

    summary_url = urljoin(jira_base, f"rest/dev-status/1.0/issue/summary?issueId={issue_id}")
    with tool_error_context(
        f"Failed to get dev status summary for {issue_key}", issue_id=issue_id, summary_url=summary_url
    ):
        async with aiohttp_get_with_retries(session, summary_url, headers=headers) as response:
            response.raise_for_status()
            summary_data = await response.json()

    app_types = list(
        summary_data.get("summary", {}).get(summary_category, {}).get("byInstanceType", {}).keys()
    )

    details: list[dict[str, Any]] = []
    for app_type in app_types:
        detail_url = urljoin(
            jira_base,
            f"rest/dev-status/1.0/issue/detail?issueId={issue_id}"
            f"&applicationType={app_type}&dataType={data_type}",
        )
        try:
            async with aiohttp_get_with_retries(session, detail_url, headers=headers) as response:
                response.raise_for_status()
                dev_data = await response.json()
        except (aiohttp.ClientError, TimeoutError) as e:
            logger.warning(
                f"Failed to get dev-status detail for {issue_key} (applicationType={app_type}): {e}"
            )
            continue

        details.extend(dev_data.get("detail", []))

    return details


class GetJiraDevStatusToolInput(BaseModel):
    issue_key: str = Field(description="Jira issue key (e.g. RHEL-12345)")


class GetJiraDevStatusTool(
    Tool[GetJiraDevStatusToolInput, ToolRunOptions, JSONToolOutput[dict[str, list[dict[str, Any]]]]]
):
    name = "get_jira_dev_status"
    timeout = 120
    description = """
    Gets development status (linked commits) for a Jira issue using the
    Jira Dev-Status API. Returns a dictionary with a 'commits' key containing
    a list of commit objects with url, message, and repository_url fields.
    """
    input_schema = GetJiraDevStatusToolInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "jira", self.name],
            creator=self,
        )

    async def _run(
        self,
        tool_input: GetJiraDevStatusToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> JSONToolOutput[dict[str, list[dict[str, Any]]]]:
        issue_key = tool_input.issue_key
        headers = get_jira_auth_headers()
        jira_base = os.getenv("JIRA_URL")
        logger.info(f"Fetching development status for {issue_key}")

        async with aiohttpClientSession(timeout=AIOHTTP_TIMEOUT) as session:
            details = await _fetch_dev_status_details(
                session,
                issue_key,
                headers,
                jira_base,
                summary_category="repository",
                data_type="repository",
            )

        commits = [
            {
                "url": commit.get("url", ""),
                "message": commit.get("message", ""),
                "repository_url": repo.get("url", ""),
            }
            for detail in details
            for repo in detail.get("repositories", [])
            for commit in repo.get("commits", [])
        ]

        logger.info(f"Found {len(commits)} commits in development status for {issue_key}")
        return JSONToolOutput(result={"commits": commits})


class GetJiraPullRequestsToolInput(BaseModel):
    issue_key: str = Field(description="Jira issue key (e.g. RHEL-12345)")


class GetJiraPullRequestsTool(
    Tool[
        GetJiraPullRequestsToolInput,
        ToolRunOptions,
        JSONToolOutput[dict[str, list[dict[str, Any]]]],
    ]
):
    name = "get_jira_pull_requests"
    timeout = 120
    description = """
    Gets pull/merge requests linked to a Jira issue via the dev-status API.
    Returns a dictionary with a 'pull_requests' key containing a list of pull
    request dicts with keys: id, name, status, url, source, destination,
    repositoryName, repositoryUrl.
    """
    input_schema = GetJiraPullRequestsToolInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "jira", self.name],
            creator=self,
        )

    async def _run(
        self,
        tool_input: GetJiraPullRequestsToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> JSONToolOutput[dict[str, list[dict[str, Any]]]]:
        issue_key = tool_input.issue_key
        headers = get_jira_auth_headers()
        jira_base = os.getenv("JIRA_URL")
        logger.info(f"Fetching pull requests for {issue_key}")

        async with aiohttpClientSession(timeout=AIOHTTP_TIMEOUT) as session:
            details = await _fetch_dev_status_details(
                session,
                issue_key,
                headers,
                jira_base,
                summary_category="pullrequest",
                data_type="pullrequest",
            )

        pull_requests: list[dict[str, Any]] = []
        for detail in details:
            pull_requests.extend(detail.get("pullRequests", []))

        logger.info(f"Found {len(pull_requests)} pull requests for {issue_key}")
        return JSONToolOutput(result={"pull_requests": pull_requests})


class SetPreliminaryTestingToolInput(BaseModel):
    issue_key: str = Field(description="Jira issue key (e.g. RHEL-12345)")
    value: PreliminaryTesting = Field(description="Value to set for Preliminary Testing field")
    comment: str | None = Field(default=None, description="Optional comment to add to the issue")


class SetPreliminaryTestingTool(Tool[SetPreliminaryTestingToolInput, ToolRunOptions, StringToolOutput]):
    name = "set_preliminary_testing"
    timeout = 120
    description = """
    Updates the Preliminary Testing custom field on a Jira issue.
    Optionally adds a comment at the same time.
    """
    input_schema = SetPreliminaryTestingToolInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "jira", self.name],
            creator=self,
        )

    async def _resolve_field_id(self, session: Any, headers: dict) -> str:
        jira_base = os.getenv("JIRA_URL")
        url = urljoin(jira_base, "rest/api/3/field")
        async with aiohttp_get_with_retries(session, url, headers=headers) as response:
            response.raise_for_status()
            fields = await response.json()
        for field in fields:
            if field["name"] == "Preliminary Testing":
                return field["id"]
        raise ToolError("Could not find 'Preliminary Testing' custom field in Jira")

    async def _run(
        self,
        tool_input: SetPreliminaryTestingToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> StringToolOutput:
        issue_key = tool_input.issue_key
        value = tool_input.value
        comment = tool_input.comment

        if os.getenv("DRY_RUN", "False").lower() == "true":
            return StringToolOutput(
                result=f"Dry run, not setting Preliminary Testing "
                f"on {issue_key} (this is expected, not an error)"
            )

        headers = get_jira_auth_headers()
        jira_base = os.getenv("JIRA_URL")

        async with aiohttpClientSession(timeout=AIOHTTP_TIMEOUT) as session:
            field_id = await self._resolve_field_id(session, headers)

            body: dict[str, Any] = {
                "fields": {field_id: {"value": str(value.value)}},
            }
            if comment is not None:
                body["update"] = {
                    "comment": [{"add": {"body": comment}}],
                }

            url = urljoin(jira_base, f"rest/api/2/issue/{issue_key}")
            with tool_error_context(
                f"Failed to set Preliminary Testing on {issue_key}",
                preliminary_testing_field_id=field_id,
                preliminary_testing_value=value.value,
            ):
                async with session.put(url, json=body, headers=headers) as response:
                    response.raise_for_status()

        return StringToolOutput(
            result=f"Successfully set Preliminary Testing to {value.value} on {issue_key}"
        )


class UpdateJiraCommentToolInput(BaseModel):
    issue_key: str = Field(description="Jira issue key (e.g. RHEL-12345)")
    comment_id: str = Field(description="ID of the comment to update")
    comment: str = Field(description="New comment text")


class UpdateJiraCommentTool(Tool[UpdateJiraCommentToolInput, ToolRunOptions, StringToolOutput]):
    name = "update_jira_comment"
    timeout = 120
    description = """
    Updates an existing comment on a Jira issue.
    """
    input_schema = UpdateJiraCommentToolInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "jira", self.name],
            creator=self,
        )

    async def _run(
        self,
        tool_input: UpdateJiraCommentToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> StringToolOutput:
        issue_key = tool_input.issue_key
        comment_id = tool_input.comment_id
        comment = tool_input.comment

        if os.getenv("DRY_RUN", "False").lower() == "true":
            return StringToolOutput(
                result=f"Dry run, not updating comment {comment_id} on {issue_key} "
                f"(this is expected, not an error)"
            )
        if _skip_jira_writes():
            return StringToolOutput(
                result=f"JIRA_DRY_RUN is set, not updating comment {comment_id} "
                f"on {issue_key} (this is expected, not an error)"
            )

        jira_url = urljoin(os.getenv("JIRA_URL"), f"rest/api/2/issue/{issue_key}/comment/{comment_id}")
        logger.info("Updating comment %s on %s", comment_id, issue_key)

        async with aiohttpClientSession(timeout=AIOHTTP_TIMEOUT) as session:
            with tool_error_context(
                f"Failed to update comment {comment_id} on {issue_key}",
                issue_key=issue_key,
                comment_id=comment_id,
            ):
                async with session.put(
                    jira_url,
                    json={"body": comment},
                    headers=get_jira_auth_headers(),
                ) as response:
                    response.raise_for_status()

        return StringToolOutput(result=f"Successfully updated comment {comment_id} on {issue_key}")


class AddJiraAttachmentsToolInput(BaseModel):
    issue_key: str = Field(description="Jira issue key (e.g. RHEL-12345)")
    attachments: list[dict[str, str]] = Field(
        description="List of attachments, each with 'filename' and 'content' (text content) keys"
    )


class AddJiraAttachmentsTool(Tool[AddJiraAttachmentsToolInput, ToolRunOptions, StringToolOutput]):
    name = "add_jira_attachments"
    timeout = 120
    description = """
    Adds attachments to a Jira issue.
    """
    input_schema = AddJiraAttachmentsToolInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "jira", self.name],
            creator=self,
        )

    async def _run(
        self,
        tool_input: AddJiraAttachmentsToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> StringToolOutput:
        issue_key = tool_input.issue_key
        attachments = tool_input.attachments

        if not attachments:
            return StringToolOutput(result=f"No attachments to add to {issue_key}")

        if os.getenv("DRY_RUN", "False").lower() == "true":
            filenames = ", ".join(a["filename"] for a in attachments)
            return StringToolOutput(
                result=f"Dry run, not adding attachments ({filenames}) to {issue_key} "
                f"(this is expected, not an error)"
            )
        if _skip_jira_writes():
            return StringToolOutput(
                result=f"JIRA_DRY_RUN is set, not adding attachments "
                f"to {issue_key} (this is expected, not an error)"
            )

        jira_url = urljoin(os.getenv("JIRA_URL"), f"rest/api/2/issue/{issue_key}/attachments")
        headers = dict(get_jira_auth_headers())
        # Remove Content-Type so aiohttp sets multipart correctly
        headers.pop("Content-Type", None)
        headers["X-Atlassian-Token"] = "no-check"

        logger.info("Adding %d attachment(s) to %s", len(attachments), issue_key)

        async with aiohttpClientSession(timeout=AIOHTTP_TIMEOUT) as session:
            with tool_error_context(
                f"Failed to add attachments to {issue_key}",
                filenames=[a["filename"] for a in attachments],
            ):
                data = aiohttp.FormData()
                for attachment in attachments:
                    content = attachment["content"].encode("utf-8")
                    data.add_field(
                        "file",
                        content,
                        filename=attachment["filename"],
                        content_type="text/plain",
                    )

                async with session.post(
                    jira_url,
                    data=data,
                    headers=headers,
                ) as response:
                    response.raise_for_status()

        filenames = ", ".join(a["filename"] for a in attachments)
        return StringToolOutput(result=f"Successfully added attachments ({filenames}) to {issue_key}")


class GetJiraAttachmentToolInput(BaseModel):
    issue_key: str = Field(description="Jira issue key (e.g. RHEL-12345)")
    filename: str = Field(description="Filename of the attachment to download")


class GetJiraAttachmentTool(Tool[GetJiraAttachmentToolInput, ToolRunOptions, StringToolOutput]):
    name = "get_jira_attachment"
    timeout = 120
    description = """
    Downloads an attachment from a Jira issue by filename and returns its text content.
    """
    input_schema = GetJiraAttachmentToolInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "jira", self.name],
            creator=self,
        )

    async def _run(
        self,
        tool_input: GetJiraAttachmentToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> StringToolOutput:
        issue_key = tool_input.issue_key
        filename = tool_input.filename
        headers = get_jira_auth_headers()
        jira_base = os.getenv("JIRA_URL")

        logger.info("Downloading attachment %s from %s", filename, issue_key)

        async with aiohttpClientSession(timeout=AIOHTTP_TIMEOUT) as session:
            # Get issue attachments
            issue_url = urljoin(jira_base, f"rest/api/2/issue/{issue_key}?fields=attachment")
            with tool_error_context(f"Failed to get issue {issue_key}", attachment=filename):
                async with aiohttp_get_with_retries(session, issue_url, headers=headers) as response:
                    response.raise_for_status()
                    issue_data = await response.json()

            attachments = issue_data.get("fields", {}).get("attachment", [])
            matching = [a for a in attachments if a.get("filename") == filename]

            if len(matching) == 0:
                raise ToolError(f"Issue {issue_key} has no attachment named {filename}")
            if len(matching) > 1:
                raise ToolError(f"Issue {issue_key} has multiple attachments named {filename}")

            content_url = matching[0]["content"]
            with tool_error_context(f"Failed to download attachment {filename} from {issue_key}"):
                async with aiohttp_get_with_retries(session, content_url, headers=headers) as response:
                    response.raise_for_status()
                    content = await response.read()

        try:
            text = content.decode("utf-8")
        except UnicodeDecodeError:
            return StringToolOutput(result=f"Failed to decode attachment {filename} as UTF-8")

        return StringToolOutput(result=text)


# -- Helpers for CreateJiraIssueTool --


async def _get_user_identifier(session: Any, headers: dict, email: str) -> tuple[str, str]:
    """Resolve a user email to a Jira (field_key, value) tuple.

    Returns ("name", username) for Jira Server or ("accountId", id) for Cloud.
    """
    jira_base = os.getenv("JIRA_URL")
    url = urljoin(jira_base, "rest/api/3/user/search")
    with tool_error_context(
        f"Failed to search for user {email}",
        email=email,
    ):
        async with session.get(url, params={"query": email}, headers=headers) as response:
            response.raise_for_status()
            users = await response.json()

    matches = [u for u in users if u.get("emailAddress") == email]
    if len(matches) == 0:
        raise ToolError(f"No JIRA user with email {email}")
    if len(matches) > 1:
        raise ToolError(f"Multiple JIRA users with email {email}")

    user = matches[0]
    if user.get("name"):
        return ("name", user["name"])
    if user.get("accountId"):
        return ("accountId", user["accountId"])
    raise ToolError(f"User {email} has neither name nor accountId")


class CreateJiraIssueToolInput(BaseModel):
    project: str = Field(description="Jira project key (e.g. 'RHELMISC')")
    summary: str = Field(description="Issue summary")
    description: str = Field(description="Issue description")
    components: list[str] | None = Field(default=None, description="List of component names")
    labels: list[str] | None = Field(default=None, description="List of labels")


class CreateJiraIssueTool(Tool[CreateJiraIssueToolInput, ToolRunOptions, JSONToolOutput[dict[str, Any]]]):
    name = "create_jira_issue"
    timeout = 120
    description = """
    Creates a new Jira issue. Respects DRY_RUN and JIRA_DRY_RUN.
    Returns a dict with 'key' (e.g. 'RHELMISC-12345').
    """
    input_schema = CreateJiraIssueToolInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "jira", self.name],
            creator=self,
        )

    async def _run(
        self,
        tool_input: CreateJiraIssueToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> JSONToolOutput[dict[str, Any]]:
        if os.getenv("DRY_RUN", "False").lower() == "true":
            return JSONToolOutput(
                result={"key": None, "dry_run": True, "message": "Dry run, not creating issue"}
            )
        if _skip_jira_writes():
            return JSONToolOutput(
                result={"key": None, "dry_run": True, "message": "JIRA_DRY_RUN is set, not creating issue"}
            )

        headers = get_jira_auth_headers()
        jira_base = os.getenv("JIRA_URL")

        fields: dict[str, Any] = {
            "project": {"key": tool_input.project},
            "summary": tool_input.summary,
            "description": tool_input.description,
            "issuetype": {"name": "Task"},
        }

        if tool_input.components:
            fields["components"] = [{"name": c} for c in tool_input.components]
        if tool_input.labels:
            fields["labels"] = tool_input.labels

        jira_email = os.getenv("JIRA_EMAIL")

        async with aiohttpClientSession(timeout=AIOHTTP_TIMEOUT) as session:
            if jira_email:
                id_type, id_val = await _get_user_identifier(session, headers, jira_email)
                fields["assignee"] = {id_type: id_val}
                fields["reporter"] = {id_type: id_val}

            url = urljoin(jira_base, "rest/api/2/issue")
            logger.info("Creating Jira issue in project %s", tool_input.project)
            with tool_error_context(
                f"Failed to create Jira issue in project {tool_input.project}",
                summary=tool_input.summary,
                components=tool_input.components,
                labels=tool_input.labels,
            ):
                async with session.post(
                    url,
                    json={"fields": fields},
                    headers=headers,
                ) as response:
                    response.raise_for_status()
                    data = await response.json()

        key = data["key"]
        logger.info("Created Jira issue %s", key)
        return JSONToolOutput(result={"key": key})
