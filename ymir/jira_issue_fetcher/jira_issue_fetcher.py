#!/usr/bin/env python3
"""
Jira Issue Fetcher Script

This script fetches issues from Jira using a custom JQL query (QUERY)
and pushes each found issue to the Redis triage_queue for processing.

Follows Jira API best practices:
https://spaces.redhat.com/spaces/JiraAid/pages/553618479/Optimizing+scripts+that+make+API+calls

- Pagination for large datasets
- Rate limiting (5 calls per second)
- Exponential backoff for retries
- Proper error handling and logging
- Optimized API calls with field filtering
- Timeouts
"""

import asyncio
import json
import logging
import os
import re
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urljoin

import backoff
import redis.asyncio as redis
import requests

from ymir.common.base_utils import fix_await, get_jira_auth_headers, redis_client
from ymir.common.constants import (
    JIRA_SEARCH_PATH,
    YMIR_COMMENT_MARKER,
    JiraLabels,
    RedisQueues,
    is_sustaining_deployment,
    is_sustaining_issue,
)
from ymir.common.cve import extract_cve_ids
from ymir.common.issue_lock import WORKFLOW_LOCK_PREFIXES, acquire_issue_lock, release_issue_lock
from ymir.common.logging_setup import configure_logging
from ymir.common.merge_queue import SubmitResult, submit_merge_job
from ymir.common.models import (
    BackportOutputSchema,
    ErrorData,
    ErrorListEntry,
    OpenEndedAnalysisData,
    RebaseOutputSchema,
    ReproducerInputSchema,
    Task,
    TriageInputSchema,
)
from ymir.common.version_utils import (
    construct_internal_branch_name,
    detect_modular_issue,
    extract_downstream_package,
    parse_rhel_version,
)

configure_logging(level=logging.INFO)
logger = logging.getLogger(__name__)

# Name of the Jira group that membership in identifies a Red Hat Employee.
# Matches the value used by ymir/tools/privileged/jira.py.
_RH_EMPLOYEE_GROUP = "Red Hat Employee"

# A ymir_todo_reproducer re-run hands Ymir's newest triage result comment
# (TriageOutputSchema.format_for_comment) to the reproducer as it is; these only
# tell which result it is.
_TRIAGE_COMMENT_MARKER = YMIR_COMMENT_MARKER.substitute(AGENT_TYPE="Triage")
_TRIAGE_RESOLUTION_RE = re.compile(r"^\*Resolution\*: (\S+)$", re.MULTILINE)
# Not-affected and open-ended results have no *Resolution* line.
_TRIAGE_NOT_AFFECTED_RE = re.compile(r"^\*Recommendation: Not a Bug / ", re.MULTILINE)
_TRIAGE_OPEN_ENDED_RE = re.compile(r"^\*Recommendation\*: ", re.MULTILINE)
_FIX_RESOLUTIONS = ("backport", "rebase", "rebuild")


def _issue_key_from_metadata(value: object) -> str | None:
    """Normalize an unvalidated task-metadata issue key; ``None`` if unusable.

    Task metadata comes straight from Redis and may hold arbitrary JSON
    values, so a non-string must be treated as a per-item parse failure
    instead of raising ``AttributeError`` and aborting the scan of the
    remaining queue items (which would allow duplicate enqueues).
    """
    if isinstance(value, str) and value:
        return value.upper()
    return None


class JiraIssueFetcher:
    DEFAULT_QUERY = "project=RHEL and assignee = jotnar-project"
    MAX_RESULTS_PER_PAGE = 500  # Optimize for fewer, more expensive calls
    RATE_LIMIT_CALLS_PER_SECOND = 5
    RATE_LIMIT_DELAY = 1.0 / RATE_LIMIT_CALLS_PER_SECOND  # 0.2 seconds between calls
    API_TIMEOUT = 90  # 90 seconds timeout
    MODULAR_COMPONENT_PATTERN = re.compile(r".+:.+/.+")

    # "In-flight" labels: each marks an issue as currently being worked on by
    # an agent. If an agent crashes (SIGKILL/OOM) after setting one of these
    # but before reaching the label write that replaces it with an outcome,
    # the label is stuck forever and the fetcher skips the issue on every
    # subsequent sweep — this is the bug the staleness check below guards
    # against. (Planned redeployments are instead handled instantly by the
    # SIGTERM handler in run_task_loop; this is the safety net for everything
    # else.)
    IN_FLIGHT_LABELS = (
        JiraLabels.TRIAGE_IN_PROGRESS.value,
        JiraLabels.TRIAGED_BACKPORT.value,
        JiraLabels.TRIAGED_REBASE.value,
        JiraLabels.TRIAGED_REBUILD.value,
        JiraLabels.CLI_TRIAGE.value,
        JiraLabels.REPRODUCER_IN_PROGRESS.value,
    )

    # Both fetcher CronJobs can see the same ymir_todo_reproducer issue; the claim
    # outlasts a fetcher cycle so only one of them pushes it.
    REPRODUCER_TRIGGER_LOCK_TTL_MS = 20 * 60 * 1000
    REPRODUCER_TRIGGER_LOCK_PREFIX = "lock:reproducer_trigger:"

    def __init__(self):
        self.jira_url = os.environ["JIRA_URL"]
        # Ymir triage comments from these accounts count, like in the sweeps.
        self.trusted_commenter_emails = {
            os.environ["JIRA_EMAIL"],
            *filter(None, os.getenv("JIRA_TRUSTED_COMMENTER_EMAILS", "").split(",")),
        }
        self.redis_url = os.environ["REDIS_URL"]

        # Allow query override from environment. Component exclusions live in the
        # Jira filter the QUERY points at (maintained in the cve-scope repo:
        # https://gitlab.cee.redhat.com/jotnar-project/cve-scope),
        # not here. ymir_todo bypasses the filter and processes any component.
        self.query = os.getenv("QUERY", self.DEFAULT_QUERY)

        # Optional: maximum number of issues to fetch
        max_issues_str = os.getenv("MAX_ISSUES", "")
        self.max_issues: int | None = int(max_issues_str) if max_issues_str else None

        # Optional: target combined triage-queue depth to top up towards.
        # Unset/empty disables the depth-based throttle entirely.
        self.queue_depth_threshold: int | None = (
            int(v) if (v := os.getenv("QUEUE_DEPTH_THRESHOLD", "")) else None
        )

        # Use constant page size
        self.max_results_per_page = self.MAX_RESULTS_PER_PAGE

        # Staleness threshold for the in-flight-label safety net (see
        # IN_FLIGHT_LABELS above). Conservative default pending real task
        # duration data from Phoenix traces (http://localhost:6006/) — the
        # longest documented single phase today is the 3h post-push testing
        # window (POST_PUSH_TESTING_TIMEOUT), and a full task can involve
        # several such phases plus retries, so 24h leaves comfortable margin
        # while still being far short of "stuck forever". Too aggressive a
        # value risks a false-positive re-enqueue of a still-running task —
        # two agents processing the same issue concurrently.
        self.stale_label_threshold_hours = float(os.getenv("STALE_LABEL_THRESHOLD_HOURS", "24"))

        self.headers = get_jira_auth_headers()

        # Rate limiting
        self.last_request_time = 0.0

        # DRY_RUN: skip Jira writes (atomic label flips for ymir_todo /
        # ymir_retry_needed) but still push tasks to Redis. The agent (also
        # presumably in DRY_RUN) handles the rest of the dry-mode flow.
        self.dry_run = os.getenv("DRY_RUN", "false").lower() == "true"
        if self.dry_run:
            logger.info(
                "DRY_RUN=true — Jira label writes (atomic flips) will be "
                "skipped; Redis pushes will proceed normally"
            )

        # Rollout flag: code defaults to "true" (safe for local runs without the
        # ConfigMap); the cluster ConfigMap sets "false" to enable modular triage.
        self.skip_modular = os.getenv("SKIP_MODULAR", "true").lower() == "true"
        logger.info(
            "SKIP_MODULAR=%s — modular issues will be %s",
            self.skip_modular,
            "skipped" if self.skip_modular else "enqueued for triage",
        )

    async def _rate_limit(self):
        """Enforce rate limiting of RATE_LIMIT_CALLS_PER_SECOND calls per second"""
        current_time = time.time()
        time_since_last_request = current_time - self.last_request_time

        if time_since_last_request < self.RATE_LIMIT_DELAY:
            sleep_time = self.RATE_LIMIT_DELAY - time_since_last_request
            logger.debug(f"Rate limiting: sleeping for {sleep_time:.3f} seconds")
            await asyncio.sleep(sleep_time)

        self.last_request_time = time.time()

    @backoff.on_exception(
        backoff.expo,
        (requests.RequestException, requests.HTTPError),
        max_tries=4,  # 1 initial + 3 retries
        base=2,
        logger=logger,
    )
    def _make_request_with_retries(self, url: str, json_data: dict[str, Any]) -> dict[str, Any]:
        """
        Make HTTP request with exponential backoff retries
        """
        response = requests.post(url, json=json_data, headers=self.headers, timeout=self.API_TIMEOUT)

        # Handle rate limiting specifically
        if response.status_code == 429:
            logger.warning("Rate limited (429), will retry with backoff")
            raise requests.HTTPError("Rate limited", response=response)

        response.raise_for_status()
        return response.json()

    @backoff.on_exception(
        backoff.expo,
        (requests.RequestException, requests.HTTPError),
        max_tries=4,
        base=2,
        logger=logger,
    )
    def _edit_jira_labels(self, issue_key: str, add: list[str], remove: list[str]) -> None:
        """
        Atomically add/remove labels on a Jira issue via PUT /rest/api/3/issue/{key}.

        Raises on permanent failure after retries. Callers must skip side effects
        (e.g. Redis enqueue) when this raises — otherwise the next sweep would
        re-pick-up the same issue without the in-progress marker.
        """
        url = urljoin(self.jira_url, f"rest/api/3/issue/{issue_key}")
        update_ops: list[dict[str, str]] = [{"add": label} for label in add]
        update_ops.extend({"remove": label} for label in remove)
        payload = {"update": {"labels": update_ops}}

        response = requests.put(url, json=payload, headers=self.headers, timeout=self.API_TIMEOUT)
        if response.status_code == 429:
            logger.warning(f"Rate limited (429) editing labels on {issue_key}, will retry")
            raise requests.HTTPError("Rate limited", response=response)
        response.raise_for_status()

    @backoff.on_exception(
        backoff.expo,
        (requests.RequestException, requests.HTTPError),
        max_tries=4,
        base=2,
        logger=logger,
    )
    def _post_jira_comment(self, issue_key: str, comment: str) -> None:
        """Post a private comment to a Jira issue."""
        url = urljoin(self.jira_url, f"rest/api/3/issue/{issue_key}/comment")
        payload = {
            "body": {
                "type": "doc",
                "version": 1,
                "content": [{"type": "paragraph", "content": [{"type": "text", "text": comment}]}],
            },
            "visibility": {"type": "group", "value": "Red Hat Employee"},
        }
        response = requests.post(url, json=payload, headers=self.headers, timeout=self.API_TIMEOUT)
        if response.status_code == 429:
            logger.warning(f"Rate limited (429) posting comment on {issue_key}, will retry")
            raise requests.HTTPError("Rate limited", response=response)
        response.raise_for_status()

    @backoff.on_exception(
        backoff.expo,
        (requests.RequestException, requests.HTTPError),
        max_tries=4,
        base=2,
        logger=logger,
    )
    def _make_get_request_with_retries(
        self, url: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Make a GET request with exponential backoff retries."""
        response = requests.get(url, params=params, headers=self.headers, timeout=self.API_TIMEOUT)
        if response.status_code == 429:
            logger.warning("Rate limited (429), will retry with backoff")
            raise requests.HTTPError("Rate limited", response=response)
        response.raise_for_status()
        return response.json()

    def _label_added_by_rh_employee(self, issue_key: str, label: str | None = None) -> bool:
        """Verify that the latest add of a label was performed by a Red Hat Employee.

        Checks per-issue that the label was added by a Red Hat Employee rather
        than (e.g.) an external collaborator. Fetches the full changelog via
        the dedicated /rest/api/3/issue/{issueKey}/changelog endpoint with
        pagination to handle issues with long histories (which may exceed the
        100-entry limit when expanded inline). Picks the most-recent add event
        for the specified label and looks up that author's Jira group memberships.

        Args:
            issue_key: Jira issue key (e.g., RHEL-12345)
            label: Label to check. Defaults to ymir_todo for backwards compatibility.

        Returns False on any lookup or parsing failure — that path skips the
        issue with a warning rather than treating an unverifiable label as a
        legitimate trigger.
        """
        if label is None:
            label = JiraLabels.TODO.value

        try:
            # Fetch full changelog with pagination to handle long histories
            changelog_url = urljoin(self.jira_url, f"rest/api/3/issue/{issue_key}/changelog")
            latest_add_author: str | None = None
            latest_add_time = ""
            start_at = 0
            max_results = 100  # Jira default and max per request

            while True:
                data = self._make_get_request_with_retries(
                    changelog_url,
                    params={"startAt": start_at, "maxResults": max_results},
                )
                histories = data.get("values", [])

                if not histories:
                    break

                # Find the most-recent entry that adds the specified label. Track by
                # `created` timestamp so the result is order-independent (ISO 8601
                # strings are lexically comparable).
                for history in histories:
                    created = history.get("created") or ""
                    for item in history.get("items", []):
                        if item.get("field") != "labels":
                            continue
                        from_labels = set((item.get("fromString") or "").split())
                        to_labels = set((item.get("toString") or "").split())
                        if label in (to_labels - from_labels) and created > latest_add_time:
                            latest_add_time = created
                            latest_add_author = (history.get("author") or {}).get("accountId")
                        break  # one labels item per history

                # Check if there are more pages
                is_last_page = data.get("isLastPage", True)
                if is_last_page:
                    break

                start_at += max_results

            if not latest_add_author:
                logger.warning(
                    f"No changelog entry adds {label} to {issue_key}; "
                    f"cannot verify author, treating as non-RH-employee"
                )
                return False

            user_data = self._make_get_request_with_retries(
                urljoin(self.jira_url, "rest/api/3/user"),
                params={"accountId": latest_add_author, "expand": "groups"},
            )
            groups = user_data.get("groups") or {}
            items = groups.get("items") or []
            group_names = [g.get("name") for g in items if g]
            return _RH_EMPLOYEE_GROUP in group_names
        except requests.HTTPError as e:
            if e.response is not None:
                status_code = e.response.status_code
                # 401/403: auth/permission errors - re-raise as transient to avoid deleting valid labels
                if status_code in (401, 403):
                    logger.warning(
                        f"Auth/permission error verifying {label} author on {issue_key}: {e}; "
                        f"will retry next sweep (not removing label)"
                    )
                    raise
                # 400/404: bad request or not found - treat as verification failure
                if status_code in (400, 404):
                    logger.warning(
                        f"Permanent API error verifying {label} author on {issue_key}: {e}; "
                        f"treating as non-RH-employee"
                    )
                    return False
            raise
        except (ValueError, KeyError, AttributeError) as e:
            logger.warning(f"Failed to parse {label} author on {issue_key}: {e}; treating as non-RH-employee")
            return False

    @staticmethod
    def _is_label_stale(issue: dict[str, Any], threshold_hours: float) -> bool:
        """Check whether `issue`'s bulk-fetched `fields.updated` timestamp is
        older than `threshold_hours`.

        Uses data already in hand from the bulk search — no extra per-issue
        Jira API calls, so this scales to the full sweep with zero added
        load. This is intentionally coarser than "when was this specific
        label added": any field update (e.g. an unrelated human comment)
        resets `updated` too. Acceptable for a best-effort safety net —
        false negatives (staleness masked by an unrelated update) just wait
        for the next sweep, which is safe.

        Returns False (not stale) if `updated` is missing or unparseable,
        since we can't tell without it — fails closed to the current
        "always skip" behavior rather than risking a false-positive
        re-enqueue of still-running work.
        """
        updated_str = (issue.get("fields") or {}).get("updated")
        if not updated_str:
            return False
        try:
            updated = datetime.fromisoformat(updated_str)
        except ValueError:
            return False
        if updated.tzinfo is None:
            updated = updated.replace(tzinfo=UTC)
        return datetime.now(UTC) - updated > timedelta(hours=threshold_hours)

    def _find_stale_in_flight_label(self, issue: dict[str, Any], ymir_labels: list[str]) -> str | None:
        """Return the in-flight label on `issue` if it looks abandoned, else None.

        "Abandoned" means: one of IN_FLIGHT_LABELS is present, no blocking
        coexisting Ymir label, and the issue hasn't been updated in over
        ``stale_label_threshold_hours``.

        For most in-flight labels, any other Ymir label blocks recovery (the
        same signal triage_agent's dedup check uses — outcome written but
        in-flight not cleaned up, or an orthogonal workflow label such as
        ``ymir_consolidate_base``). Applicability-confidence labels are
        assessment metadata, not workflow state, so they never block recovery
        even though they coexist with both triage and downstream stages.

        ``ymir_reproducer_in_progress`` is special: reproducer runs in parallel
        with triage/fix agents and deliberately leaves their outcome labels
        in place. Only another ``ymir_reproducer_*`` label means that stage
        already finished (or was partially cleaned up).
        """
        ignorable = {
            JiraLabels.RETRY_NEEDED.value,
            JiraLabels.TODO.value,
            JiraLabels.TODO_TRIAGE.value,
            JiraLabels.TRIAGE_ONLY.value,
            JiraLabels.TODO_REPRODUCER.value,
            JiraLabels.APPLICABILITY_CONFIDENCE_LOW.value,
            JiraLabels.APPLICABILITY_CONFIDENCE_MEDIUM.value,
            JiraLabels.APPLICABILITY_CONFIDENCE_HIGH.value,
        }
        reproducer_in_progress = JiraLabels.REPRODUCER_IN_PROGRESS.value
        for label in self.IN_FLIGHT_LABELS:
            if label not in ymir_labels:
                continue
            if label == reproducer_in_progress:
                blocking = [ol for ol in ymir_labels if ol != label and ol.startswith("ymir_reproducer_")]
            else:
                blocking = [ol for ol in ymir_labels if ol != label and ol not in ignorable]
            if blocking:
                continue
            if self._is_label_stale(issue, self.stale_label_threshold_hours):
                return label
        return None

    async def search_issues(self) -> list[dict[str, Any]]:
        """
        Search for issues using the configured query with cursor-based pagination.
        The /rest/api/3/search/jql endpoint uses nextPageToken instead of startAt.
        """
        logger.info(f"Starting issue search with query: {self.query}")

        all_issues = []
        next_page_token = None

        fields = [
            "key",  # Issue key (e.g., RHEL-12345)
            "summary",  # CVE IDs for ymir_todo_reproducer tasks
            "labels",  # Issue labels
            "components",  # Issue components
            "customfield_10669",  # Downstream Component Name
            "fixVersions",  # Fix Version/s (e.g., rhel-9.8)
            "updated",  # Last-modified timestamp — used for stale in-flight-label detection
        ]

        while True:
            await self._rate_limit()

            json_payload = {
                "jql": self.query,
                "maxResults": self.max_results_per_page,
                "fields": fields,
            }

            if next_page_token:
                json_payload["nextPageToken"] = next_page_token

            logger.info(
                f"Fetching issues: maxResults={self.max_results_per_page}, nextPageToken={next_page_token}"
            )

            try:
                url = urljoin(self.jira_url, JIRA_SEARCH_PATH)
                response_data = self._make_request_with_retries(url, json_data=json_payload)

                issues = response_data.get("issues", [])
                all_issues.extend(issues)

                total_issues = response_data.get("total", len(all_issues))
                logger.info(
                    f"Retrieved {len(issues)} issues (total so far: {len(all_issues)}/{total_issues})"
                )

                next_page_token = response_data.get("nextPageToken")
                if not next_page_token or len(issues) == 0:
                    break

            except Exception as e:
                logger.error(f"Error fetching issues: {e}")
                raise

        # It seems that Jira issue keys are not case-sensitive, convert them
        # all to upper-case here so that we can use them in sets and direct comparisons
        for issue in all_issues:
            issue["key"] = issue["key"].upper()

        logger.info(f"Successfully retrieved {len(all_issues)} issues")
        return all_issues

    async def _get_existing_issue_keys(self, redis_conn: redis.Redis) -> set[str]:
        """
        Get all existing issue keys from all Redis queues to avoid duplicates
        """
        try:
            queued_triage_keys = await self._get_queued_triage_issue_keys(redis_conn)
            queued_reproducer_keys = await self._get_queued_reproducer_issue_keys(redis_conn)
            # All Redis queues and lists to check
            queue_names = [
                queue_name
                for queue_name in RedisQueues.all_queues()
                if queue_name
                not in (
                    RedisQueues.TRIAGE_QUEUE.value,
                    RedisQueues.TRIAGE_QUEUE_TODO.value,
                    RedisQueues.TRIAGE_QUEUE_SUSTAINING.value,
                    RedisQueues.TRIAGE_QUEUE_SUSTAINING_TODO.value,
                    RedisQueues.REPRODUCER_QUEUE.value,
                    RedisQueues.REPRODUCER_QUEUE_TODO.value,
                )
            ]

            existing_keys = set(queued_triage_keys) | queued_reproducer_keys

            for queue_name in queue_names:
                try:
                    # Get all items from the current queue
                    queue_items = await fix_await(redis_conn.lrange(queue_name, 0, -1))
                    queue_count = 0

                    for item in queue_items:
                        try:
                            issue_key = None

                            # For input queues, parse as Task and extract from metadata
                            if queue_name in RedisQueues.input_queues():
                                task = Task.model_validate_json(item)
                                if task.metadata:
                                    match queue_name:
                                        case (
                                            RedisQueues.TRIAGE_QUEUE.value
                                            | RedisQueues.TRIAGE_QUEUE_TODO.value
                                            | RedisQueues.TRIAGE_QUEUE_SUSTAINING.value
                                            | RedisQueues.TRIAGE_QUEUE_SUSTAINING_TODO.value
                                        ):
                                            schema = TriageInputSchema.model_validate(task.metadata)
                                            issue_key = schema.issue.upper()
                                        case (
                                            RedisQueues.REBASE_QUEUE_C9S.value
                                            | RedisQueues.REBASE_QUEUE_C10S.value
                                            | RedisQueues.BACKPORT_QUEUE_C9S.value
                                            | RedisQueues.BACKPORT_QUEUE_C10S.value
                                            | RedisQueues.REBUILD_QUEUE_C9S.value
                                            | RedisQueues.REBUILD_QUEUE_C10S.value
                                            | RedisQueues.REBASE_QUEUE_C9S_TODO.value
                                            | RedisQueues.REBASE_QUEUE_C10S_TODO.value
                                            | RedisQueues.BACKPORT_QUEUE_C9S_TODO.value
                                            | RedisQueues.BACKPORT_QUEUE_C10S_TODO.value
                                            | RedisQueues.REBUILD_QUEUE_C9S_TODO.value
                                            | RedisQueues.REBUILD_QUEUE_C10S_TODO.value
                                            | RedisQueues.REBASE_QUEUE_C9S_SUSTAINING.value
                                            | RedisQueues.REBASE_QUEUE_C10S_SUSTAINING.value
                                            | RedisQueues.BACKPORT_QUEUE_C9S_SUSTAINING.value
                                            | RedisQueues.BACKPORT_QUEUE_C10S_SUSTAINING.value
                                            | RedisQueues.REBUILD_QUEUE_C9S_SUSTAINING.value
                                            | RedisQueues.REBUILD_QUEUE_C10S_SUSTAINING.value
                                            | RedisQueues.REBASE_QUEUE_C9S_SUSTAINING_TODO.value
                                            | RedisQueues.REBASE_QUEUE_C10S_SUSTAINING_TODO.value
                                            | RedisQueues.BACKPORT_QUEUE_C9S_SUSTAINING_TODO.value
                                            | RedisQueues.BACKPORT_QUEUE_C10S_SUSTAINING_TODO.value
                                            | RedisQueues.REBUILD_QUEUE_C9S_SUSTAINING_TODO.value
                                            | RedisQueues.REBUILD_QUEUE_C10S_SUSTAINING_TODO.value
                                            | RedisQueues.CLARIFICATION_NEEDED_QUEUE.value
                                            | RedisQueues.BACKPORT_QUEUE.value
                                            | RedisQueues.REBASE_QUEUE.value
                                            | RedisQueues.REPRODUCER_QUEUE.value
                                            | RedisQueues.REPRODUCER_QUEUE_TODO.value
                                        ):
                                            issue_key = _issue_key_from_metadata(
                                                task.metadata.get("jira_issue")
                                            )
                                        case _:
                                            continue

                            # For result/data queues, parse the data directly
                            else:
                                try:
                                    match queue_name:
                                        case RedisQueues.COMPLETED_REBASE_LIST.value:
                                            schema = RebaseOutputSchema.model_validate_json(item)
                                            # Schema doesn't have issue keys, skip these
                                            continue
                                        case RedisQueues.COMPLETED_BACKPORT_LIST.value:
                                            schema = BackportOutputSchema.model_validate_json(item)
                                            # Schema doesn't have issue keys, skip these
                                            continue
                                        case RedisQueues.OPEN_ENDED_ANALYSIS_LIST.value:
                                            schema = OpenEndedAnalysisData.model_validate_json(item)
                                            issue_key = schema.jira_issue.upper()
                                        case RedisQueues.ERROR_LIST.value:
                                            try:
                                                entry = ErrorListEntry.model_validate_json(item)
                                                issue_key = entry.error.jira_issue.upper()
                                            except ValueError:
                                                # Legacy entry pushed before ErrorListEntry existed.
                                                schema = ErrorData.model_validate_json(item)
                                                issue_key = schema.jira_issue.upper()
                                        case _:
                                            continue
                                except ValueError:
                                    # Fallback to task parsing for these queues if direct parsing fails
                                    task = Task.model_validate_json(item)
                                    if task.metadata and "issue" in task.metadata:
                                        issue_key = _issue_key_from_metadata(task.metadata["issue"])

                            if issue_key:
                                existing_keys.add(issue_key)
                                queue_count += 1

                        except (json.JSONDecodeError, ValueError) as e:
                            logger.warning(f"Failed to parse item from {queue_name}: {e}")
                            continue

                    if queue_count > 0:
                        logger.info(f"Found {queue_count} existing issues in {queue_name}")

                except Exception as e:
                    logger.warning(f"Error checking {queue_name}: {e}")
                    continue

            logger.info(f"Found {len(existing_keys)} total existing issues across all queues")
            return existing_keys

        except Exception as e:
            logger.error(f"Error checking existing queue items: {e}")
            raise

    async def _get_active_workflow_issue_keys(self, redis_conn: redis.Redis) -> set[str] | None:
        """Return active issue workflow locks, or ``None`` if Redis scan fails."""
        locked_keys: set[str] = set()
        try:
            for prefix in WORKFLOW_LOCK_PREFIXES:
                async for key in redis_conn.scan_iter(match=f"{prefix}*", count=100):
                    if isinstance(key, bytes):
                        key = key.decode(errors="replace")
                    if key.startswith(prefix):
                        locked_keys.add(key[len(prefix) :].upper())
            return locked_keys
        except Exception:
            logger.warning(
                "Failed to inspect active workflow locks; skipping this enqueue sweep", exc_info=True
            )
            return None

    async def _get_queued_triage_issue_keys(self, redis_conn: redis.Redis) -> set[str]:
        """Return issue keys with an actual queued or delayed triage task."""
        issue_keys: set[str] = set()
        items = await fix_await(
            redis_conn.eval(
                "local result = redis.call('LRANGE', KEYS[1], 0, -1); "
                "for _, item in ipairs(redis.call('LRANGE', KEYS[2], 0, -1)) do "
                "table.insert(result, item); end; "
                "for _, item in ipairs(redis.call('ZRANGE', KEYS[3], 0, -1)) do "
                "table.insert(result, item); end; return result",
                3,
                RedisQueues.triage_queue(),
                RedisQueues.triage_queue(user_triggered=True),
                RedisQueues.triage_delayed_queue(),
            )
        )
        for item in items:
            try:
                task = Task.model_validate_json(item)
                try:
                    issue_key = TriageInputSchema.model_validate(task.metadata).issue
                except ValueError:
                    issue_key = _issue_key_from_metadata(task.metadata.get("jira_issue"))
                if issue_key:
                    issue_keys.add(issue_key.upper())
            except ValueError as error:
                logger.warning("Failed to parse queued triage task: %s", error)
        return issue_keys

    async def _get_queued_reproducer_issue_keys(self, redis_conn: redis.Redis) -> set[str]:
        """Return reproducer issue keys from one atomic list/ZSET snapshot."""
        items = await fix_await(
            redis_conn.eval(
                "local result = redis.call('LRANGE', KEYS[1], 0, -1); "
                "for _, item in ipairs(redis.call('LRANGE', KEYS[2], 0, -1)) do "
                "table.insert(result, item); end; "
                "for _, item in ipairs(redis.call('ZRANGE', KEYS[3], 0, -1)) do "
                "table.insert(result, item); end; return result",
                3,
                RedisQueues.REPRODUCER_QUEUE.value,
                RedisQueues.REPRODUCER_QUEUE_TODO.value,
                RedisQueues.REPRODUCER_DELAYED_QUEUE.value,
            )
        )
        issue_keys: set[str] = set()
        for item in items:
            try:
                task = Task.model_validate_json(item)
                issue_key = _issue_key_from_metadata(task.metadata.get("jira_issue"))
                if issue_key:
                    issue_keys.add(issue_key)
            except ValueError as error:
                logger.warning("Failed to parse queued reproducer task: %s", error)
        return issue_keys

    async def _get_pending_issue_keys(self, redis_conn: redis.Redis) -> set[str]:
        """Return issue keys with a task still waiting in an input queue.

        Unlike ``_get_existing_issue_keys`` this leaves out the error, open-ended
        and completed lists: they record past runs, not work about to happen.
        """
        issue_keys = await self._get_queued_triage_issue_keys(redis_conn)
        issue_keys |= await self._get_queued_reproducer_issue_keys(redis_conn)
        queue_names = RedisQueues.input_queues() - {
            RedisQueues.TRIAGE_QUEUE.value,
            RedisQueues.TRIAGE_QUEUE_TODO.value,
            RedisQueues.TRIAGE_QUEUE_SUSTAINING.value,
            RedisQueues.TRIAGE_QUEUE_SUSTAINING_TODO.value,
            RedisQueues.REPRODUCER_QUEUE.value,
            RedisQueues.REPRODUCER_QUEUE_TODO.value,
        }
        for queue_name in sorted(queue_names):
            for item in await fix_await(redis_conn.lrange(queue_name, 0, -1)):
                try:
                    task = Task.model_validate_json(item)
                except ValueError as error:
                    logger.warning("Failed to parse item from %s: %s", queue_name, error)
                    continue
                issue_key = _issue_key_from_metadata((task.metadata or {}).get("jira_issue"))
                if issue_key:
                    issue_keys.add(issue_key)
        return issue_keys

    async def _get_queue_depth(self, redis_conn: redis.Redis) -> int:
        """Return queued and delayed triage work counted by backlog throttling."""
        depth = await fix_await(
            redis_conn.eval(
                "return redis.call('LLEN', KEYS[1]) + redis.call('LLEN', KEYS[2]) "
                "+ redis.call('ZCARD', KEYS[3])",
                3,
                RedisQueues.triage_queue(),
                RedisQueues.triage_queue(user_triggered=True),
                RedisQueues.triage_delayed_queue(),
            )
        )
        return int(depth)

    async def push_issues_to_queue(
        self, issues: list[dict[str, Any]], max_issues_override: int | None = None
    ) -> int | None:
        """
        Push each issue to the Redis triage_queue, but only if it doesn't already exist.

        Returns None when active workflow locks could not be inspected. This lets
        the caller fail the fetcher after other work in the sweep is complete.
        """
        if not issues:
            logger.info("No issues to push to queue")
            return 0

        async with redis_client(self.redis_url) as redis_conn:
            # Get existing issue keys to avoid duplicates
            existing_keys = await self._get_existing_issue_keys(redis_conn)
            locked_keys = await self._get_active_workflow_issue_keys(redis_conn)
            if locked_keys is None:
                return None
            if locked_keys:
                logger.info("Found %d active workflow locks, will skip enqueue for them", len(locked_keys))

            remove_issues_for_retry = set()
            user_triggered_keys = set()
            retry_needed_keys = set()
            triage_only_keys = set()
            queued_triage_keys: set[str] | None = None
            pending_keys: set[str] | None = None
            reproducer_triggered: dict[str, ReproducerInputSchema] = {}
            # Extend existing_keys with issues that have Ymir labels (except ymir_retry_needed,
            # ymir_todo, ymir_todo_triage and ymir_todo_reproducer, which all signal a re-run
            # is wanted).
            for issue in issues:
                issue_key = issue.get("key")
                if not issue_key:
                    continue

                fields = issue.get("fields", {})
                labels = fields.get("labels", [])
                ymir_labels = [label for label in labels if label.startswith("ymir_")]
                has_in_progress = any(label.endswith("_in_progress") for label in ymir_labels)
                normalized_issue_key = issue_key.upper()

                # Check this before author verification or any Jira mutation so
                # the maintainer trigger remains available for the next sweep.
                if normalized_issue_key in locked_keys:
                    existing_keys.add(issue_key)
                    logger.info("Issue %s has an active workflow lock - skipping", issue_key)
                    continue

                # ymir_todo is the maintainer-facing trigger; ymir_todo_triage asks
                # for the same run but stops after triage. A run already in progress
                # must not be re-enqueued — let it finish and the maintainer can
                # re-add the label later if needed. When both labels are present the
                # explicit full-pipeline request wins.
                trigger_labels_present = [
                    label
                    for label in (JiraLabels.TODO.value, JiraLabels.TODO_TRIAGE.value)
                    if label in ymir_labels
                ]
                if trigger_labels_present and not has_in_progress:
                    if len(trigger_labels_present) > 1:
                        logger.warning(
                            f"Issue {issue_key} has both {JiraLabels.TODO.value} and "
                            f"{JiraLabels.TODO_TRIAGE.value} - the full-pipeline trigger "
                            f"wins when it is authorized"
                        )
                    # The JQL no longer restricts these triggers by assignee, so we
                    # verify per-issue that each label was added by a Red Hat Employee.
                    # Verify them independently: an unauthorized ymir_todo must not
                    # discard a separate, authorized ymir_todo_triage request. If an
                    # author can't be verified, skip the issue — the label may have
                    # been added by an external collaborator.
                    authorized_labels: list[str] = []
                    unauthorized_labels: list[str] = []
                    try:
                        for label in trigger_labels_present:
                            if self._label_added_by_rh_employee(issue_key, label=label):
                                authorized_labels.append(label)
                            else:
                                unauthorized_labels.append(label)
                    except requests.RequestException as e:
                        logger.warning(
                            f"Transient error verifying trigger label author on {issue_key}: {e}; "
                            f"skipping this issue for this sweep"
                        )
                        existing_keys.add(issue_key)
                        continue

                    if unauthorized_labels:
                        logger.warning(
                            f"Issue {issue_key} has {unauthorized_labels} not added by a "
                            f"Red Hat Employee - removing them"
                        )
                        # Remove the bogus labels so we don't repeat the verification
                        # (two HTTP calls) on every subsequent sweep.
                        if self.dry_run:
                            logger.info(f"DRY_RUN: would remove {unauthorized_labels} from {issue_key}")
                        else:
                            try:
                                self._edit_jira_labels(issue_key, add=[], remove=unauthorized_labels)
                            except Exception as e:
                                logger.warning(
                                    f"Failed to remove {unauthorized_labels} from {issue_key}: {e}"
                                )

                    if not authorized_labels:
                        existing_keys.add(issue_key)
                        continue

                    # ymir_todo comes first in trigger_labels_present, so an
                    # authorized full-pipeline request wins over an authorized
                    # triage-only one.
                    trigger_label = authorized_labels[0]
                    logger.info(
                        f"Issue {issue_key} has {trigger_label} added by an "
                        f"RH employee - marking for user-triggered run"
                    )
                    remove_issues_for_retry.add(issue_key)
                    user_triggered_keys.add(issue_key)
                    if trigger_label == JiraLabels.TODO_TRIAGE.value:
                        triage_only_keys.add(issue_key)
                    continue

                # In-progress issues fall through so stale-label recovery still runs.
                reproducer_label = JiraLabels.TODO_REPRODUCER.value
                if reproducer_label in ymir_labels and not has_in_progress:
                    # Only a task still waiting in a queue blocks the trigger; error and
                    # open-ended entries are past runs, which it is there to redo.
                    if pending_keys is None:
                        pending_keys = await self._get_pending_issue_keys(redis_conn)
                    if normalized_issue_key in pending_keys or issue_key in reproducer_triggered:
                        logger.info(f"Issue {issue_key} is already queued - leaving its {reproducer_label}")
                        continue
                    existing_keys.add(issue_key)
                    # The other deployment's fetcher owns it; leave the label for that one.
                    if is_sustaining_deployment() != is_sustaining_issue(labels):
                        logger.info(
                            f"Skipping issue {issue_key} - bucket mismatch, leaving its {reproducer_label}"
                        )
                        continue
                    try:
                        reproducer_input = self._reproducer_trigger_input(issue)
                    except Exception as e:
                        logger.error(
                            f"Error preparing the reproducer run for {issue_key}: {e}; "
                            f"leaving its {reproducer_label}"
                        )
                        continue
                    if reproducer_input is not None:
                        reproducer_triggered[issue_key] = reproducer_input
                    continue

                # Safety net for tasks lost to a hard crash/OOM/SIGKILL (planned
                # redeployments are instead recovered instantly by the SIGTERM
                # handler in run_task_loop, which re-pushes the original Redis
                # payload — unavailable here). Flip the stuck in-flight label to
                # ymir_retry_needed so the existing retry_needed handling below
                # re-triages the issue from scratch — the only generically
                # correct recovery path, since the original downstream Task
                # payload (package, patch_urls, target_branch, etc.) only ever
                # existed in the now-unrecoverable Redis message.
                stale_label = self._find_stale_in_flight_label(issue, ymir_labels)
                task_still_queued = False
                if stale_label and issue_key in existing_keys:
                    if queued_triage_keys is None:
                        queued_triage_keys = await self._get_queued_triage_issue_keys(redis_conn)
                    task_still_queued = issue_key in queued_triage_keys
                if stale_label and task_still_queued:
                    # The label looks abandoned, but its payload is still sitting in a
                    # live Redis queue (e.g. the SIGTERM handler already re-pushed it,
                    # or a downstream queue is simply backed up — ymir_triaged_backport
                    # et al. legitimately persist for as long as the task waits to be
                    # picked up). Flipping to ymir_retry_needed here would bypass the
                    # existing_keys guard below and LPUSH a second, duplicate task on
                    # top of the one already queued. Leave it - it'll drain naturally,
                    # and if it's genuinely stuck the next sweep will re-check.
                    logger.info(
                        f"Issue {issue_key} has stale {stale_label} but its task is "
                        f"still queued in Redis - not treating as abandoned"
                    )
                elif stale_label:
                    logger.warning(
                        f"Issue {issue_key} has stale {stale_label} (no update in "
                        f"{self.stale_label_threshold_hours}h, no blocking coexisting "
                        f"Ymir label) - treating as abandoned and flipping to "
                        f"{JiraLabels.RETRY_NEEDED.value}"
                    )
                    if self.dry_run:
                        logger.info(
                            f"DRY_RUN: would flip {stale_label} -> "
                            f"{JiraLabels.RETRY_NEEDED.value} on {issue_key}"
                        )
                    else:
                        try:
                            self._edit_jira_labels(
                                issue_key,
                                add=[JiraLabels.RETRY_NEEDED.value],
                                remove=[stale_label],
                            )
                        except Exception as e:
                            logger.warning(f"Failed to flip stale {stale_label} on {issue_key}: {e}")
                            existing_keys.add(issue_key)
                            continue
                    remove_issues_for_retry.add(issue_key)
                    retry_needed_keys.add(issue_key)
                    if JiraLabels.TRIAGE_ONLY.value in ymir_labels:
                        triage_only_keys.add(issue_key)
                    continue

                # If issue has Ymir labels and there is no ymir_retry_needed label, mark as existing
                if ymir_labels and JiraLabels.RETRY_NEEDED.value not in ymir_labels:
                    existing_keys.add(issue_key)
                    logger.info(f"Issue {issue_key} has Ymir labels {ymir_labels} - marking as existing")
                elif JiraLabels.RETRY_NEEDED.value in ymir_labels:
                    if has_in_progress:
                        # Don't re-enqueue a retry-needed issue that's already running.
                        existing_keys.add(issue_key)
                        logger.info(
                            f"Issue {issue_key} has {JiraLabels.RETRY_NEEDED.value} "
                            "but is already in progress - skipping"
                        )
                    else:
                        logger.info(
                            f"Issue {issue_key} has {JiraLabels.RETRY_NEEDED.value} - marking for retry"
                        )
                        remove_issues_for_retry.add(issue_key)
                        retry_needed_keys.add(issue_key)
                        if JiraLabels.TRIAGE_ONLY.value in ymir_labels:
                            triage_only_keys.add(issue_key)

            effective_max_issues = max_issues_override if max_issues_override is not None else self.max_issues
            pushed_count = 0
            skipped_count = 0
            modular_count = 0

            deployment_sustaining = is_sustaining_deployment()
            for issue in issues:
                try:
                    if effective_max_issues is not None and pushed_count >= effective_max_issues:
                        logger.info(f"Reached per-cycle push limit ({effective_max_issues})")
                        break

                    issue_key = issue["key"]
                    fields = issue.get("fields") or {}

                    issue_labels = fields.get("labels", [])
                    if deployment_sustaining != is_sustaining_issue(issue_labels):
                        logger.info(
                            "Skipping issue %s - bucket mismatch (deployment sustaining=%s, "
                            "issue sustaining=%s)",
                            issue_key,
                            deployment_sustaining,
                            is_sustaining_issue(issue_labels),
                        )
                        skipped_count += 1
                        continue

                    downstream_component = fields.get("customfield_10669") or ""
                    if (
                        self.skip_modular
                        and self.MODULAR_COMPONENT_PATTERN.match(downstream_component)
                        and issue_key not in user_triggered_keys
                    ):
                        logger.info(f"Skipping issue {issue_key} - modular issue: {downstream_component}")
                        modular_count += 1
                        continue

                    if issue_key in existing_keys and issue_key not in remove_issues_for_retry:
                        logger.debug(f"Skipping issue {issue_key} - already exists in triage_queue")
                        skipped_count += 1
                        continue

                    user_triggered = issue_key in user_triggered_keys
                    retry_needed = issue_key in retry_needed_keys
                    triage_only = issue_key in triage_only_keys

                    # For ymir_todo, ymir_todo_triage and ymir_retry_needed issues,
                    # atomically swap the trigger label for ymir_triage_in_progress
                    # before enqueueing. This dedupes against the very next sweep
                    # (which will see the in-progress marker and skip), and consumes
                    # the trigger so a stuck run doesn't loop. If this write fails
                    # after retries, do NOT push to the queue — otherwise the issue
                    # would be picked up again on the next sweep without the
                    # in-progress marker.
                    labels_to_consume: list[str] = []
                    labels_to_add = [JiraLabels.TRIAGE_IN_PROGRESS.value]
                    if user_triggered:
                        # When both labels are present, consume both: ymir_todo won
                        # this run, and the leftover trigger would re-fire later.
                        labels_to_consume = [
                            label
                            for label in (JiraLabels.TODO.value, JiraLabels.TODO_TRIAGE.value)
                            if label in fields.get("labels", [])
                        ]
                        # ymir_todo is the explicit request for the full pipeline,
                        # so clear a persisted triage-only marker along with it.
                        if not triage_only and JiraLabels.TRIAGE_ONLY.value in fields.get("labels", []):
                            labels_to_consume.append(JiraLabels.TRIAGE_ONLY.value)
                        # ymir_todo_reproducer stays: triage removes it when it queues the
                        # reproducer itself, otherwise it fires once this run has finished.
                    elif retry_needed:
                        labels_to_consume = [JiraLabels.RETRY_NEEDED.value]

                    # Persist a per-issue triage-only request so it survives an
                    # automatic re-entry (postponement sweep, crash retry). The
                    # add is idempotent when the marker is already present.
                    if triage_only:
                        labels_to_add.append(JiraLabels.TRIAGE_ONLY.value)

                    if labels_to_consume:
                        if self.dry_run:
                            logger.info(
                                f"DRY_RUN: would flip {labels_to_consume} → "
                                f"{', '.join(labels_to_add)} on {issue_key}; "
                                f"skipping Jira write but proceeding with Redis push"
                            )
                        else:
                            try:
                                self._edit_jira_labels(
                                    issue_key,
                                    add=labels_to_add,
                                    remove=labels_to_consume,
                                )
                            except Exception as e:
                                logger.error(
                                    f"Failed to flip {labels_to_consume} → "
                                    f"{', '.join(labels_to_add)} on {issue_key} "
                                    f"after retries; skipping enqueue to avoid duplicate processing: {e}"
                                )
                                continue

                    # Create task using shared Pydantic model
                    task = Task.from_issue(issue_key, user_triggered=user_triggered, triage_only=triage_only)

                    # ymir_todo-triggered tasks go to the priority queue so the
                    # triage agent pops them before normal-flow tasks.
                    target_queue = RedisQueues.triage_queue(user_triggered=user_triggered)
                    await fix_await(redis_conn.lpush(target_queue, task.to_json()))
                    pushed_count += 1

                    # Add to existing_keys to avoid duplicates within this batch
                    existing_keys.add(issue_key)

                    logger.debug(f"Pushed issue {issue_key} to {target_queue}")

                except Exception as e:
                    logger.error(f"Error pushing issue {issue.get('key', 'unknown')} to queue: {e}")
                    continue

            for issue_key, reproducer_input in reproducer_triggered.items():
                if effective_max_issues is not None and pushed_count >= effective_max_issues:
                    logger.info(f"Reached per-cycle push limit ({effective_max_issues})")
                    break
                try:
                    if await self._push_reproducer_trigger(redis_conn, issue_key, reproducer_input):
                        pushed_count += 1
                except Exception as e:
                    logger.error(f"Error pushing reproducer task for {issue_key}: {e}")

            logger.info(
                f"Successfully pushed {pushed_count}/{len(issues)} issues to triage/reproducer queues"
            )
            if skipped_count > 0:
                logger.info(f"Skipped {skipped_count} issues that already exist in queue")
            if modular_count > 0:
                logger.info(f"Skipped {modular_count} modular issues")
            return pushed_count

    def _reproducer_trigger_input(self, issue: dict[str, Any]) -> ReproducerInputSchema | None:
        """Build the task for a trusted ymir_todo_reproducer, or remove the label and return None."""
        issue_key = issue["key"]
        fields = issue.get("fields") or {}
        label = JiraLabels.TODO_REPRODUCER.value

        try:
            is_rh_employee = self._label_added_by_rh_employee(issue_key, label=label)
        except requests.RequestException as e:
            logger.warning(
                f"Transient error verifying {label} author on {issue_key}: {e}; skipping this sweep"
            )
            return None

        downstream_component = fields.get("customfield_10669")
        package = extract_downstream_package(downstream_component)
        if not is_rh_employee:
            skip_reason = "the label was not added by a Red Hat Employee"
        elif not package:
            skip_reason = "it has no Downstream Component Name"
        elif detect_modular_issue(fields.get("summary"), downstream_component, package):
            # Triage never queues the reproducer for modular issues either.
            skip_reason = f"it is a modular issue ({downstream_component})"
        else:
            skip_reason = None
        if skip_reason:
            logger.warning(f"Issue {issue_key} has {label} but {skip_reason} - removing the label")
            self._remove_reproducer_label(issue_key)
            return None

        try:
            triage_context, triage_result_created = self._latest_triage_context(issue_key)
        except requests.RequestException as e:
            logger.warning(
                f"Transient error reading triage comments on {issue_key}: {e}; skipping this sweep"
            )
            return None
        if triage_context is None:
            source = "no usable triage result in Jira, the reproducer reads the fix MR"
        else:
            source = "triage context from the latest triage result, unless the fix MR is newer"
        logger.info(
            f"Issue {issue_key} has {label} added by an RH employee - marking for reproducer run ({source})"
        )
        fix_versions = fields.get("fixVersions") or []
        return ReproducerInputSchema(
            jira_issue=issue_key,
            package=package,
            cve_id=extract_cve_ids(fields.get("summary")),
            fix_version=next((fv.get("name") for fv in fix_versions if fv.get("name")), None),
            target_branch=self._resolve_branch_from_fix_versions(fix_versions),
            triage_summary=triage_context,
            read_triage_from_fix_mr=True,
            triage_result_created=triage_result_created,
            # The label is the maintainer's request, so ymir.yaml's opt-in doesn't apply.
            run_when_disabled=True,
        )

    def _latest_triage_context(self, issue_key: str) -> tuple[str | None, str | None]:
        """Return Ymir's newest triage result comment as the reproducer's triage context.

        The newest result decides: a fix or not-affected result is handed over
        whole, the reproducer reads its reasoning and patch URLs. None means
        Jira has nothing usable: no result at all, or a newer postponed,
        clarification-needed or open-ended one, which an automated fix triage
        may have followed silently with an MR. Error results and acks are
        skipped. Only comments posted by a trusted Ymir account count
        (``JIRA_EMAIL`` or ``JIRA_TRUSTED_COMMENTER_EMAILS``): the reproducer
        fetches the patch URLs and follows the reasoning.

        Also returns when that newest result was posted, usable or not: the
        reproducer only takes a fix MR opened after it.
        """
        url = urljoin(self.jira_url, f"rest/api/2/issue/{issue_key}/comment")
        data = self._make_get_request_with_retries(url, params={"orderBy": "-created", "maxResults": 100})
        for comment in data.get("comments", []):
            body = comment.get("body") or ""
            if _TRIAGE_COMMENT_MARKER not in body:
                continue
            if (comment.get("author") or {}).get("emailAddress") not in self.trusted_commenter_emails:
                continue
            context = f"Ymir's latest triage result comment on {issue_key}:\n\n{body.strip()}"
            created = comment.get("created")
            if _TRIAGE_NOT_AFFECTED_RE.search(body):
                return context, created
            resolution = _TRIAGE_RESOLUTION_RE.search(body)
            if resolution is None:
                if _TRIAGE_OPEN_ENDED_RE.search(body):
                    return None, created
                continue
            if resolution.group(1) == "error":
                continue
            if resolution.group(1) not in _FIX_RESOLUTIONS:
                return None, created
            return context, created
        return None, None

    async def _push_reproducer_trigger(
        self, redis_conn: redis.Redis, issue_key: str, reproducer_input: ReproducerInputSchema
    ) -> bool:
        """Claim, remove the label, then push; False when the claim or the label removal fails."""
        token = str(uuid.uuid4())
        prefix = self.REPRODUCER_TRIGGER_LOCK_PREFIX
        if not await acquire_issue_lock(
            redis_conn, issue_key, token, ttl_ms=self.REPRODUCER_TRIGGER_LOCK_TTL_MS, prefix=prefix
        ):
            logger.info(f"Issue {issue_key} was pushed by another fetcher run - skipping")
            return False
        # Like the ymir_todo flip: a label that can't be removed must not queue a
        # new run on every sweep.
        if not self._remove_reproducer_label(issue_key):
            await release_issue_lock(redis_conn, issue_key, token, prefix=prefix)
            return False

        task = Task(metadata=reproducer_input.model_dump(), user_triggered=True)
        queue = RedisQueues.get_reproducer_queue(user_triggered=True)
        try:
            await fix_await(redis_conn.lpush(queue, task.to_json()))
        except Exception:
            await release_issue_lock(redis_conn, issue_key, token, prefix=prefix)
            raise
        logger.info(f"Pushed {issue_key} to {queue}")
        return True

    def _remove_reproducer_label(self, issue_key: str) -> bool:
        label = JiraLabels.TODO_REPRODUCER.value
        if self.dry_run:
            logger.info(f"DRY_RUN: would remove {label} from {issue_key}")
            return True
        try:
            self._edit_jira_labels(issue_key, add=[], remove=[label])
        except Exception as e:
            logger.warning(f"Failed to remove {label} from {issue_key}: {e}; will retry next sweep")
            return False
        return True

    @staticmethod
    def _resolve_branch_from_fix_versions(fix_versions: list[dict]) -> str | None:
        """Derive dist-git branch name from Jira fixVersions.

        Returns the internal branch (e.g. ``rhel-9.8.0``) or None.
        """
        for fv in fix_versions:
            name = fv.get("name", "")
            parsed = parse_rhel_version(name)
            if parsed:
                major, minor, _is_zstream = parsed
                return construct_internal_branch_name(major, minor)
        return None

    async def _process_consolidation_labels(
        self,
        issues: list[dict[str, Any]],
    ) -> int:
        """Scan for ymir_consolidate_base / _next label pairs and submit targeted jobs.

        Verifies that both consolidation labels were added by Red Hat Employees
        to prevent untrusted external collaborators from submitting consolidation
        jobs. Removes labels that fail verification.

        Returns the number of consolidation jobs submitted.
        """
        base_bucket: dict[str, dict] = {}
        next_bucket: dict[str, dict] = {}

        for issue in issues:
            issue_key = issue.get("key")
            if not issue_key:
                continue
            fields = issue.get("fields", {})
            labels = fields.get("labels", [])

            is_base = JiraLabels.CONSOLIDATE_BASE.value in labels
            is_next = JiraLabels.CONSOLIDATE_NEXT.value in labels
            if not is_base and not is_next:
                continue

            # Verify that consolidation labels were added by Red Hat Employees
            # to prevent untrusted external collaborators from triggering jobs
            labels_to_remove = []
            if is_base:
                try:
                    is_rh_employee = self._label_added_by_rh_employee(
                        issue_key, JiraLabels.CONSOLIDATE_BASE.value
                    )
                except requests.RequestException as e:
                    logger.warning(
                        f"Transient error verifying {JiraLabels.CONSOLIDATE_BASE.value} author on "
                        f"{issue_key}: {e}; skipping for this sweep"
                    )
                    continue

                if not is_rh_employee:
                    logger.warning(
                        f"Issue {issue_key} has {JiraLabels.CONSOLIDATE_BASE.value} but the label "
                        f"was not added by a Red Hat Employee - skipping and removing the label"
                    )
                    labels_to_remove.append(JiraLabels.CONSOLIDATE_BASE.value)
                    is_base = False

            if is_next:
                try:
                    is_rh_employee = self._label_added_by_rh_employee(
                        issue_key, JiraLabels.CONSOLIDATE_NEXT.value
                    )
                except requests.RequestException as e:
                    logger.warning(
                        f"Transient error verifying {JiraLabels.CONSOLIDATE_NEXT.value} author on "
                        f"{issue_key}: {e}; skipping for this sweep"
                    )
                    continue

                if not is_rh_employee:
                    logger.warning(
                        f"Issue {issue_key} has {JiraLabels.CONSOLIDATE_NEXT.value} but the label "
                        f"was not added by a Red Hat Employee - skipping and removing the label"
                    )
                    labels_to_remove.append(JiraLabels.CONSOLIDATE_NEXT.value)
                    is_next = False

            # Remove any labels that failed verification
            if labels_to_remove:
                if self.dry_run:
                    logger.info(f"DRY_RUN: would remove {labels_to_remove} from {issue_key}")
                else:
                    try:
                        self._edit_jira_labels(issue_key, add=[], remove=labels_to_remove)
                    except Exception as e:
                        logger.warning(f"Failed to remove {labels_to_remove} from {issue_key}: {e}")
                continue

            # MR consolidation doesn't support modular packages yet (the consolidation
            # build never enables a module stream in the Copr buildroot) — skip rather
            # than risk a broken consolidated build. Labels are left untouched so a
            # maintainer can see why nothing happened.
            downstream_component = fields.get("customfield_10669") or ""
            if self.MODULAR_COMPONENT_PATTERN.match(downstream_component):
                logger.warning(
                    "Issue %s has a consolidation label but is a modular issue (%s) — "
                    "skipping, MR consolidation for modular packages is not yet supported",
                    issue_key,
                    downstream_component,
                )
                continue

            components = [c.get("name") for c in (fields.get("components") or []) if c.get("name")]
            if not components:
                logger.warning(
                    "Issue %s has consolidation label but no component, skipping",
                    issue_key,
                )
                continue
            component = components[0]

            fix_versions = fields.get("fixVersions", [])
            branch = self._resolve_branch_from_fix_versions(fix_versions)
            if not branch:
                logger.warning(
                    "Issue %s has consolidation label but no resolvable fixVersion (%s), skipping",
                    issue_key,
                    fix_versions,
                )
                continue

            bucket_key = f"{component}:{branch}"
            entry = {"key": issue_key, "component": component, "branch": branch}
            if is_base:
                base_bucket[bucket_key] = entry
            if is_next:
                next_bucket[bucket_key] = entry

        submitted = 0
        async with redis_client(self.redis_url) as redis_conn:
            for bucket_key, base_entry in base_bucket.items():
                next_entry = next_bucket.pop(bucket_key, None)
                if not next_entry:
                    logger.warning(
                        "Issue %s has %s but no matching %s for %s",
                        base_entry["key"],
                        JiraLabels.CONSOLIDATE_BASE.value,
                        JiraLabels.CONSOLIDATE_NEXT.value,
                        bucket_key,
                    )
                    continue

                package = base_entry["component"]
                branch = base_entry["branch"]
                base_key = base_entry["key"]
                next_key = next_entry["key"]

                try:
                    result = await submit_merge_job(
                        redis_conn,
                        package,
                        branch,
                        source_issues=[base_key, next_key],
                    )
                except Exception as e:
                    logger.error(
                        "Failed to submit consolidation job for %s/%s (%s, %s): %s",
                        package,
                        branch,
                        base_key,
                        next_key,
                        e,
                    )
                    continue

                if result is not SubmitResult.SUBMITTED:
                    logger.info(
                        "Consolidation job already queued for %s/%s, removing labels",
                        package,
                        branch,
                    )

                # Remove labels from both issues
                for issue_key, label in [
                    (base_key, JiraLabels.CONSOLIDATE_BASE.value),
                    (next_key, JiraLabels.CONSOLIDATE_NEXT.value),
                ]:
                    if self.dry_run:
                        logger.info("DRY_RUN: would remove %s from %s", label, issue_key)
                    else:
                        try:
                            self._edit_jira_labels(issue_key, add=[], remove=[label])
                        except Exception as e:
                            logger.warning("Failed to remove %s from %s: %s", label, issue_key, e)

                if result is SubmitResult.SUBMITTED:
                    comment = (
                        f"MR consolidation job submitted for {package}/{branch}. "
                        f"The backport MRs for {base_key} and {next_key} will be "
                        f"consolidated into a single MR."
                    )
                elif result is SubmitResult.CONFLICT:
                    comment = (
                        f"A consolidation job is already pending or running for "
                        f"{package}/{branch}. Consolidation labels have been "
                        f"removed from {base_key} and {next_key}. Please "
                        f"re-apply them after the current job finishes."
                    )
                else:
                    comment = None

                if comment is not None:
                    for issue_key in [base_key, next_key]:
                        if self.dry_run:
                            logger.info("DRY_RUN: would post comment on %s", issue_key)
                        else:
                            try:
                                self._post_jira_comment(issue_key, comment)
                            except Exception as e:
                                logger.warning("Failed to post comment on %s: %s", issue_key, e)

                if result is SubmitResult.SUBMITTED:
                    submitted += 1
                    logger.info(
                        "Submitted consolidation job for %s/%s (issues: %s, %s)",
                        package,
                        branch,
                        base_key,
                        next_key,
                    )

        for bucket_key, next_entry in next_bucket.items():
            logger.warning(
                "Issue %s has %s but no matching %s for %s",
                next_entry["key"],
                JiraLabels.CONSOLIDATE_NEXT.value,
                JiraLabels.CONSOLIDATE_BASE.value,
                bucket_key,
            )

        return submitted

    async def run(self) -> None:
        try:
            logger.info("Starting Jira issue fetcher")

            issues = await self.search_issues()

            if not issues:
                logger.info("No issues found matching the query")
                return

            # Depth is read here, immediately before it's consumed, rather
            # than before search_issues() — the search can take a while
            # (pagination, rate limiting) during which ymir_todo can push
            # concurrently, so checking right before push keeps the reading
            # as fresh as possible. This doesn't gate search/consolidation
            # below: those must always run regardless of triage-queue depth.
            push_cap = None
            if self.queue_depth_threshold is not None:
                async with redis_client(self.redis_url) as redis_conn:
                    depth = await self._get_queue_depth(redis_conn)
                logger.info(f"Triage queue depth: {depth} (threshold: {self.queue_depth_threshold})")
                push_cap = max(0, self.queue_depth_threshold - depth)

            lock_scan_failed = False
            if push_cap != 0:
                pushed_count = await self.push_issues_to_queue(issues, max_issues_override=push_cap)
                if pushed_count is None:
                    lock_scan_failed = True
                    logger.warning("Workflow lock inspection failed; no triage issues were enqueued")
                else:
                    logger.info(f"Completed: {pushed_count} issues added to triage/reproducer queues")
            else:
                logger.info("Queue depth at/above threshold - skipping triage push this cycle")

            consolidation_count = await self._process_consolidation_labels(issues)
            if consolidation_count:
                logger.info(f"Submitted {consolidation_count} MR consolidation job(s)")

            if lock_scan_failed:
                raise RuntimeError("Workflow lock inspection failed; fetcher sweep must be retried")

        except Exception as e:
            logger.error(f"Fatal error in issue fetcher: {e}")
            raise


async def main():
    try:
        fetcher = JiraIssueFetcher()
        await fetcher.run()
    except ValueError as e:
        logger.error(f"Configuration error: {e}")
        sys.exit(1)
    except Exception as e:
        logger.error(f"Application failed: {e}")
        sys.exit(1)


if __name__ == "__main__":
    required_vars = ["JIRA_URL", "JIRA_EMAIL", "JIRA_TOKEN", "REDIS_URL"]
    missing_vars = [var for var in required_vars if not os.getenv(var)]

    if missing_vars:
        logger.error(f"Missing required environment variables: {', '.join(missing_vars)}")
        logger.info("Required environment variables:")
        logger.info("  JIRA_URL - Jira instance URL (e.g., https://redhat.atlassian.net)")
        logger.info("  JIRA_EMAIL - Jira account email for authentication")
        logger.info("  JIRA_TOKEN - Jira API token")
        logger.info("  REDIS_URL - Redis connection URL (e.g., redis://localhost:6379)")
        sys.exit(1)

    if os.getenv("QUERY"):
        logger.info("Using QUERY from environment variable")

    asyncio.run(main())
