import asyncio
import contextlib
import hashlib
import html
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import traceback
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse
from xml.etree.ElementTree import ParseError

import aiohttp
from beeai_framework.errors import FrameworkError
from beeai_framework.memory import UnconstrainedMemory
from beeai_framework.middleware.trajectory import GlobalTrajectoryMiddleware
from beeai_framework.workflows import Workflow
from pydantic import BaseModel, Field

from ymir.agents.observability import setup_observability
from ymir.agents.reasoning_agent import ReasoningAgent
from ymir.agents.utils import (
    get_agent_execution_config,
    get_chat_model,
    get_tool_call_checker_config,
    is_reasoning_enabled,
    mcp_tools,
    render_template,
    run_tool,
)
from ymir.common.base_utils import fix_await, install_shutdown_handler, redis_client, run_task_loop
from ymir.common.constants import YMIR_USER_AGENT, RedisQueues
from ymir.common.cve import extract_cve_ids
from ymir.common.junit import JunitStreamParser, JunitSuite, parse_junit_file, parse_junit_text
from ymir.common.logging_setup import configure_logging, get_trajectory_writeable
from ymir.common.models import ErrorData, ErrorListEntry, Task
from ymir.common.utils import extract_text_from_adf, init_sentry
from ymir.common.utils import run_tool as run_local_tool
from ymir.tools.unprivileged.greenwave import FetchTestingFarmResultsTool
from ymir.tools.unprivileged.mr_testing import (
    OSCI_RESULT_STAGES,
    FormatMrTestingCommentTool,
    ParseMrTestResultsTool,
    ParseNewaMrCommentTool,
    ParseOsciResultsCommentTool,
    count_suites,
    count_testsuite_results,
    enrich_anewa_table_body,
    fold_comment_body,
    is_newa_source_note,
)
from ymir.tools.unprivileged.testing_farm_results import (
    RESULTS_FILE_TIMEOUT,
    ResultsFileCache,
    SearchTestingFarmResultsTool,
    artifact_get,
    is_artifact_url,
)
from ymir.tools.unprivileged.text import RunFileRegistry, SearchRunFileTool, ViewRunFileTool

logger = logging.getLogger(__file__)
redis_logger = logging.getLogger("agent.redis")

TEST_COVERAGE_CUSTOM_FIELD = "customfield_10638"
MR_TESTING_ANALYZED_LABEL = "mr_testing_analyzed"
MR_TESTING_COMPLETED_LABEL = "mr_testing_completed"

# Matches whole `Resolves: RHEL-1, RHEL-2` lines, in commit messages or an MR
# description; the keys are then picked out of the captured remainder.
RESOLVES_LINE_RE = re.compile(r"^\s*Resolves:(.*)$", re.IGNORECASE | re.MULTILINE)
JIRA_KEY_RE = re.compile(r"RHEL-\d+", re.IGNORECASE)

# Matches a GitLab MR URL into (project_path, iid), same pattern gitlab.py's
# own (private) _get_merge_request_from_url uses -- needed here because
# fetch_gitlab_mr_notes takes project/mr_iid separately, unlike every other
# MR-related gateway tool used in this agent, which all take merge_request_url.
_MR_URL_RE = re.compile(r"gitlab\.com/([^/]+(?:/[^/]+){1,3})/-/merge_requests/(\d+)")

# The ReasoningAgent only ever reads data with these -- it never calls a tool
# that writes to GitLab/Jira itself, and it never writes comment text. It
# returns typed analysis facts (MrTestingAnalystResult); act_on_result()
# validates them against this run's data and renders every comment in Python
# with the formatter, then posts. This keeps dry_run/poc/no_jira_comments out
# of the agent's prompt entirely -- those are posting-time concerns Python
# handles, not analysis-time ones.
# Only the tools the prompt tells the model to use. Everything else the workflow needs is fetched by Python
# in its own steps, so the model does not see those tool schemas.
_GATEWAY_TOOL_NAMES = [
    # Read-only history lookup for failure analysis (earlier analyses of this component)
    "search_gitlab_project_mrs",
    "get_merge_request_discussions",
]


# Every comment this agent posts as new ends with a hidden marker derived from its body. A retried run
# (queue retry after a partial failure, or a rerun) finds the marker on the MR and does not post again.
COMMENT_MARKER_PREFIX = "mr_testing_analyst"


def _with_marker(body: str) -> str:
    digest = hashlib.sha256(body.encode()).hexdigest()[:16]
    return f"{body}\n\n<!-- {COMMENT_MARKER_PREFIX}:{digest} -->"


async def _existing_comment_bodies(mr_url: str, mr_tools: list) -> list[str]:
    """Bodies of the MR's existing discussions and notes. If they can't be read, post anyway (as before
    the marker existed) rather than block the results."""
    try:
        discussions = await run_tool(
            "get_merge_request_discussions",
            available_tools=mr_tools,
            merge_request_url=mr_url,
        )
    except Exception:
        logger.warning(
            "Could not read existing comments on %s; not checking for duplicates", mr_url, exc_info=True
        )
        return []
    return [d.get("body") or "" for d in discussions if isinstance(d, dict)]


def _local_mr_tools() -> list:
    """The pure parsing tools, instantiated in-process."""
    return [
        ParseMrTestResultsTool(),
        ParseNewaMrCommentTool(),
        ParseOsciResultsCommentTool(),
    ]


async def _format(**kwargs: Any) -> str:
    """Render one comment with the formatter tool, in-process. Only Python calls this: the model never
    formats or supplies comment text."""
    return await run_local_tool(FormatMrTestingCommentTool(), **kwargs)


class MrTestingTaskData(BaseModel):
    """Metadata of a Task on the MR testing queue."""

    mr_url: str = Field(description="URL of the GitLab merge request to analyze")
    gating: bool = Field(default=False, description="Analyze the OSCI gating pipeline instead of anewa/NEWA")


class JiraIssueContext(BaseModel):
    issue_key: str
    cve_id: str | None = None
    test_coverage: list[str] = Field(default_factory=list)
    # Bounded excerpts of the issue's comments that mention testing (untrusted text), and whether the
    # comments could be read at all: without them, coverage can only be "unknown", never "untested".
    test_evidence_comments: list[str] = Field(default_factory=list)
    comments_available: bool = False


class InputSchema(BaseModel):
    mr_url: str = Field(description="URL of the GitLab merge request to analyze")
    mr_description: str = Field(description="Description of the merge request")
    linked_issues: list[JiraIssueContext] = Field(
        description="Jira issues resolved by this MR, with CVE id, Test Coverage and test-related comment "
        "excerpts already gathered"
    )
    gating: bool = Field(
        default=False,
        description=(
            "Gating mode: source results from the MR's latest OSCI bot pipeline comment (the "
            "required gating pipeline every MR runs) instead of an anewa/NEWA comment. This agent "
            "may propose resolving OSCI bot's own results discussion thread (via "
            "resolve_osci_discussion below) only when a failure is judged to be bad infrastructure "
            "or a broken test, not a real regression."
        ),
    )
    parsed_results_json: str = Field(
        description="JSON-encoded output of the parse tool Python already ran on the MR's comments"
    )


ArchOutcome = Literal["pass", "fail", "error", "not_run"]


class IssueAnalysis(BaseModel):
    jira_key: str = Field(description="Key of one of LINKED_JIRA_ISSUES")
    coverage: Literal["tested", "untested", "unknown", "regression_only"] = Field(
        description=(
            "'tested': a test for this issue's fix was identified in this run's results. "
            "'untested': the results and the issue's Jira comments were checked and no test exists. "
            "'unknown': the evidence needed to decide is not available (for example the Jira comments "
            "could not be read, or results are missing). "
            "'regression_only': the issue's Test Coverage contains RegressionOnly."
        )
    )
    reason: str = Field(
        default="",
        description="One plain-text sentence: what evidence was found, or what is missing. No markdown.",
    )
    plan_name: str | None = Field(
        default=None, description="tested only: tmt plan (gating: job name) that ran the test"
    )
    test_path: str | None = Field(default=None, description="tested only: path of the test, e.g. /Security/x")
    fixed_results: dict[str, ArchOutcome] = Field(
        default_factory=dict,
        description="tested only: architecture (gating: job name) -> outcome of this issue's test on the "
        "fixed build. Use 'not_run' when the test did not run there.",
    )
    unfixed_results: dict[str, ArchOutcome] = Field(
        default_factory=dict,
        description="tested only: architecture -> recorded outcome on the unfixed build "
        "(unfixed_results_by_arch); 'not_run' when there is no recorded result",
    )
    journal_urls: dict[str, str] = Field(
        default_factory=dict,
        description="tested only: architecture -> Testing Farm artifacts URL of the test's log",
    )


class FailureAnalysis(BaseModel):
    test_name: str
    architectures: list[str] = Field(default_factory=list)
    result: Literal["FAILED", "ERROR"]
    phase: str = ""
    what_happened: str = ""
    key_error: str = Field(default="", description="A few lines of the key error output, verbatim")
    likely_cause: str = ""
    assessment: Literal["Real failure", "Infrastructure issue", "Flaky test", "Test bug"]
    history: str = Field(default="", description="One or two lines of history from earlier analyses, if any")
    journal_urls: dict[str, str] = Field(
        default_factory=dict, description="architecture -> Testing Farm artifacts URL of the test's log"
    )


class MrTestingAnalystResult(BaseModel):
    analyzed: bool = Field(
        description="Whether this run's results were analyzed. Nothing is posted, labeled or resolved "
        "unless this is true."
    )
    summary: str = Field(description="Concise description of the analysis")
    issues: list[IssueAnalysis] = Field(
        default_factory=list, description="Exactly one entry per linked Jira issue"
    )
    failures: list[FailureAnalysis] = Field(
        default_factory=list, description="One entry per failed or errored test"
    )
    resolve_osci_discussion: bool = Field(
        default=False,
        description="Gating mode only: true if every failed/errored gating job's assessment is "
        "exactly 'Infrastructure issue' or 'Test bug' per Step 5 of the prompt.",
    )


class RenderedMrComment(BaseModel):
    """A GitLab comment Python rendered from the validated analysis."""

    kind: Literal["new", "update", "blocking"]
    body: str
    # kind="update" only: the standalone comment, with the detailed per-plan tables, posted instead when
    # anewa's note can not be edited in place (it belongs to another account)
    standalone_body: str | None = None


class RenderedJiraComment(BaseModel):
    jira_key: str
    body: str


def render_prompt(input: InputSchema) -> str:
    return render_template("mr_testing_analyst/prompt.j2", input)


def create_mr_testing_analyst_agent(
    mr_tools: list,
    gating: bool = False,
    results_cache: ResultsFileCache | None = None,
    run_files: RunFileRegistry | None = None,
) -> ReasoningAgent:
    # Gating mode reads the test logs Python already downloaded (see fetch_test_logs), by file ID only:
    # the readers can open nothing but the files this run registered. Non-gating mode fetches and
    # searches full results files through the per-run cache.
    log_tools = (
        [ViewRunFileTool(registry=run_files), SearchRunFileTool(registry=run_files)]
        if gating
        else [
            FetchTestingFarmResultsTool(results_cache=results_cache),
            SearchTestingFarmResultsTool(results_cache=results_cache),
        ]
    )
    return ReasoningAgent(
        name="MrTestingAnalyst",
        description=(
            "Agent that analyzes Testing Farm results posted as MR comments and returns typed test "
            "coverage and failure facts, from which Python renders and posts the comments"
        ),
        llm=get_chat_model(),
        unconstrained=is_reasoning_enabled(),
        tool_call_checker=get_tool_call_checker_config(),
        tools=[
            *log_tools,
        ]
        + [t for t in mr_tools if t.name in _GATEWAY_TOOL_NAMES],
        memory=UnconstrainedMemory(),
        # Testing Farm output is large and the agent rarely needs it again; stubs keep it re-fetchable
        elided_tool_names=["fetch_testing_farm_results"],
        middlewares=[GlobalTrajectoryMiddleware(pretty=True, target=get_trajectory_writeable())],
    )


class MrTestingAnalystWorkflowState(BaseModel):
    mr_url: str
    dry_run: bool = False
    poc: bool = False
    no_jira_comments: bool = False
    gating: bool = False
    run_dir: str | None = None

    mr_description: str | None = Field(default=None)
    linked_issue_keys: list[str] = Field(default_factory=list)
    linked_issues: list[JiraIssueContext] = Field(default_factory=list)
    # Full comment bodies stay in memory for the fetch and parse steps but are kept out of the workflow
    # trace: the openinference workflow processor records every step's state on the root span.
    mr_comments: list[dict[str, Any]] = Field(default_factory=list, exclude=True)

    parsed_results: dict[str, Any] = Field(default_factory=dict)
    # Which results comment this run analyzes, decided in parse_mr_results: "anewa", "newa" or "gating"
    results_source: str | None = None
    # Whether those results are final. Separate from pass/fail: unfinished results end the run before
    # analysis, with nothing posted.
    results_ready: bool = False
    note_id: Any = None
    note_body: str | None = Field(default=None, exclude=True)
    osci_pipeline_id: str | None = None
    # Per architecture, per plan testcase counts, kept for the standalone results comment
    counts_by_arch: dict[str, dict[str, dict[str, int]]] = Field(default_factory=dict)
    unfixed_counts_by_arch: dict[str, dict[str, dict[str, int]]] = Field(default_factory=dict)

    result: MrTestingAnalystResult | None = Field(default=None)


def _resolves_keys(texts: list[str]) -> list[str]:
    keys: set[str] = set()
    for text in texts:
        for remainder in RESOLVES_LINE_RE.findall(text or ""):
            keys.update(key.upper() for key in JIRA_KEY_RE.findall(remainder))
    return sorted(keys)


def _extract_linked_issues(mr_description: str, commit_messages: list[str] | None = None) -> list[str]:
    """Extract Jira keys from ``Resolves: RHEL-XXXXX`` lines. The commit footers
    are authoritative: Ymir's own MRs carry the keys only there, and after a
    respin the description can still list an older issue. The description is
    read only when no commit names any issue (MRs opened by hand)."""
    return _resolves_keys(commit_messages or []) or _resolves_keys([mr_description or ""])


def _parse_mr_url(mr_url: str) -> tuple[str, int]:
    """Parse a GitLab MR URL into (project_path, iid), for fetch_gitlab_mr_notes'
    project/mr_iid input -- the one gateway tool in this agent that doesn't
    take merge_request_url directly."""
    match = _MR_URL_RE.search(mr_url)
    if not match:
        raise ValueError(f"Could not parse merge request URL: {mr_url}")
    return match.group(1), int(match.group(2))


def _comment_text(comment: dict[str, Any]) -> str:
    """Return a comment's text body, whatever the gateway tool called it --
    mirrors mr_testing.py's own private helper of the same name, duplicated
    here (rather than imported) since it's a one-line local text extraction,
    not something worth coupling this module to that one's internals for."""
    return comment.get("body") or comment.get("message") or ""


def _comments_contain_expected_marker(comments: list[dict[str, Any]], gating: bool) -> bool:
    """Whether `comments` actually contains the results-bot marker this mode
    expects to find. Used to detect get_authorized_comments_from_merge_request
    silently filtering out the results bot's own note (it only returns notes
    from Developer-role-or-higher MR members) on an otherwise *successful*
    call -- unlike an outright exception, that case wouldn't otherwise trigger
    the fetch_gitlab_mr_notes fallback at all. See fetch_test_results."""
    if gating:
        return any("<!--RESULTS_COMMENT-->" in _comment_text(c) for c in comments)
    return any("**ANEWA:**" in _comment_text(c) or is_newa_source_note(_comment_text(c)) for c in comments)


async def _fetch_mr_notes_fallback(mr_url: str, mr_tools: list) -> list[dict[str, Any]]:
    """Fetch every note on the MR via fetch_gitlab_mr_notes -- unlike
    get_authorized_comments_from_merge_request, this doesn't filter by
    author role, so it still sees a results bot that isn't a Developer-role-
    or-higher MR member. Unlike every other MR-related gateway tool used in
    this agent, fetch_gitlab_mr_notes takes project/mr_iid rather than
    merge_request_url, and returns its result as a JSON string body
    (StringToolOutput), not structured JSON -- both quirks are handled here."""
    project, mr_iid = _parse_mr_url(mr_url)
    comments_result = await run_tool(
        "fetch_gitlab_mr_notes",
        available_tools=mr_tools,
        project=project,
        mr_iid=mr_iid,
    )
    if isinstance(comments_result, str):
        comments_result = json.loads(comments_result)

    if isinstance(comments_result, dict):
        return comments_result.get("comments", [])
    if isinstance(comments_result, list):
        return comments_result
    return []


async def _find_osci_discussion_to_resolve(
    mr_url: str, mr_tools: list, osci_pipeline_id: str | None
) -> str | None:
    """Find OSCI bot's own ``<!--RESULTS_COMMENT-->`` discussion thread to
    resolve -- computed here in Python, never supplied directly by the model
    (see MrTestingAnalystResult.resolve_osci_discussion), so a compromised or
    confused model response can't make this agent resolve an arbitrary
    discussion thread.

    A match must have the results-comment marker, be resolvable, not already
    resolved, and (if ``osci_pipeline_id`` is known) embed that pipeline ID in
    its body -- there can be more than one OSCI results thread in the MR's
    history if the pipeline was re-run. If more than one still matches, the
    most recently created one is used. Returns None (after logging a warning)
    if nothing matches -- this never resolves blind.
    """
    discussions = await run_tool(
        "get_merge_request_discussions",
        available_tools=mr_tools,
        merge_request_url=mr_url,
    )

    candidates = []
    for discussion in discussions:
        body = discussion.get("body") or ""
        if "<!--RESULTS_COMMENT-->" not in body:
            continue
        if not discussion.get("resolvable") or discussion.get("resolved"):
            continue
        if osci_pipeline_id and osci_pipeline_id not in body:
            continue
        candidates.append(discussion)

    if not candidates:
        logger.warning(
            "resolve_osci_discussion was set for %s but no matching unresolved OSCI results "
            "discussion was found (osci_pipeline_id=%s) -- skipping, never resolving blind.",
            mr_url,
            osci_pipeline_id,
        )
        return None

    candidates.sort(key=lambda d: d.get("created_at") or "")
    return candidates[-1].get("discussion_id")


# Testing Farm artifacts only ever live on the artifacts host, over HTTPS. Log links come from the
# (untrusted) results.xml, so anything pointing elsewhere is never fetched.
TEST_LOG_MAX_BYTES = 10 * 1024 * 1024
TEST_LOG_MAX_PER_JOB = 50
TEST_LOG_CONCURRENCY = 8
# A gating job's own directory under the run directory is named from its numeric GitLab job ID only;
# the job's display name never becomes a path component.
_JOB_DIR_PREFIX = "job-"
# Job statuses (GitLab's, as OSCI bot's RESULTS_DATA reports them) of a job that has not finished yet
_UNFINISHED_JOB_STATUSES = frozenset(
    {
        "created",
        "pending",
        "running",
        "preparing",
        "scheduled",
        "waiting_for_resource",
        "waiting_for_callback",
    }
)


def _artifact_url(url: Any) -> str | None:
    """url on the Testing Farm artifacts host, as HTTPS (old links use plaintext HTTP, which the host also
    serves over HTTPS), or None for anything else."""
    if not isinstance(url, str):
        return None
    parsed = urlparse(url.strip())
    if parsed.scheme == "http":
        parsed = parsed._replace(scheme="https")
    normalized = parsed.geturl()
    return normalized if is_artifact_url(normalized) else None


def _is_test_artifacts_url(url: str) -> bool:
    return _artifact_url(url) is not None


def _inside(path: Path, root: Path) -> Path:
    """path, after checking it stays inside root once resolved. Every write of the run goes through this."""
    resolved = path.resolve()
    if not resolved.is_relative_to(root.resolve()):
        raise ValueError(f"{path} is outside the run directory {root}")
    return resolved


async def _download_bytes(
    session: aiohttp.ClientSession, url: str, max_bytes: int | None = TEST_LOG_MAX_BYTES
) -> bytes | None:
    """GET url and return its body (capped at max_bytes, None for no cap), or None on any failure.
    Only HTTPS artifact URLs are fetched, and redirects are not followed (see artifact_get)."""
    artifact_url = _artifact_url(url)
    if artifact_url is None:
        logger.warning("Not fetching %s: not a Testing Farm artifacts URL", url)
        return None
    try:
        async with artifact_get(session, artifact_url) as response:
            if response.status != 200:
                logger.warning("Got HTTP %d for %s", response.status, artifact_url)
                return None
            # StreamReader.read(n) returns only the first buffered chunk, so read chunks up to the cap.
            body = bytearray()
            async for chunk in response.content.iter_chunked(64 * 1024):
                body.extend(chunk)
                if max_bytes is not None and len(body) >= max_bytes:
                    break
            return bytes(body[:max_bytes])
    except (aiohttp.ClientError, TimeoutError) as e:
        logger.warning("Failed to download %s: %s", artifact_url, e)
        return None


async def _fetch_plan_counts(
    session: aiohttp.ClientSession,
    results_by_arch: dict[str, dict[str, Any]],
    results_cache: ResultsFileCache | None = None,
) -> dict[str, dict[str, dict[str, int]]]:
    """Per architecture, the testcase counts for each plan, read from that architecture's results.xml.
    With a results_cache the file is the one the fetch and search tools already downloaded for this run."""
    counts_by_arch: dict[str, dict[str, dict[str, int]]] = {}
    for arch, arch_data in results_by_arch.items():
        urls = {arch_data.get("artifacts_url"), *(arch_data.get("plan_urls") or {}).values()} - {None}
        plan_counts: dict[str, dict[str, int]] = {}
        for url in sorted(urls):
            if not _is_test_artifacts_url(url):
                continue
            if results_cache is not None:
                path = await results_cache.file_for(session, url)
                if path is not None:
                    try:
                        plan_counts.update(count_suites(parse_junit_file(path)))
                    except ParseError:
                        logger.warning("Could not parse %s to count per-plan results", url)
                continue
            results_xml = await _download_results_xml(session, url)
            if results_xml is not None:
                plan_counts.update(count_testsuite_results(results_xml))
        counts_by_arch[arch] = plan_counts
    return counts_by_arch


async def _download_results_xml(session: aiohttp.ClientSession, artifacts_url: str) -> str | None:
    """Testing Farm names the JUnit results file differently depending on the run, so try both.
    Uncapped: a truncated file would lose the testcases after the cut."""
    for name in ("results-junit.xml", "results.xml"):
        body = await _download_bytes(session, f"{artifacts_url.rstrip('/')}/{name}", max_bytes=None)
        if body is not None:
            return body.decode("utf-8", errors="replace")
    return None


# A failed testcase's log entry: (testcase name, log name as Testing Farm labels it, log URL)
LogEntry = tuple[str, str, str]


def _failed_log_entries_of(suites: list[JunitSuite]) -> list[LogEntry]:
    """Every log of each failed or errored testcase, de-duplicated by (testcase, URL) in file order."""
    entries: list[LogEntry] = []
    seen: set[tuple[str, str]] = set()
    for suite in suites:
        for case in suite.testcases:
            if case.status not in ("failed", "error"):
                continue
            for log_name, href in case.logs:
                if (case.name, href) not in seen:
                    seen.add((case.name, href))
                    entries.append((case.name, log_name, href))
    return entries


def _bounded_label(value: str, limit: int = 200) -> str:
    """A Testing Farm label for the agent to read: control characters removed, length bounded.
    Not markdown-escaped, since nothing renders it."""
    return _CONTROL_CHARS_RE.sub("", value)[:limit]


def _log_priority(log_name: str) -> int:
    """Structured reports first (rpminspect's result.json says what was found), then text logs, then the rest;
    HTML pages and directories last. Only the order matters: it decides which logs survive the per-job cap."""
    name = log_name.lower()
    basename = name.rsplit("/", 1)[-1]
    if name.endswith((".json", ".yaml", ".yml", ".xml")):
        return 0
    if name.endswith((".log", ".txt", ".out")) or basename.startswith("testout"):
        return 1
    if name.endswith(".html") or basename.endswith("dir"):
        return 3
    return 2


def _failed_test_log_urls(results_xml: str) -> list[LogEntry]:
    """(testcase name, log name, log URL) for every log of each failed or errored testcase in a JUnit file."""
    try:
        suites = parse_junit_text(results_xml)
    except ParseError as e:
        logger.warning("Failed to parse results.xml: %s", e)
        return []
    return _failed_log_entries_of(suites)


_COUNT_LABELS = (("failed", "fail"), ("error", "error"), ("passed", "pass"), ("skipped", "skip"))


def _count_label(counts: dict[str, int]) -> str | None:
    """Label such as ``1 fail, 4 pass`` for per-status testcase counts, or None when there are none."""
    parts = [f"{counts[status]} {label}" for status, label in _COUNT_LABELS if counts.get(status)]
    return ", ".join(parts) or None


async def _download_test_logs(
    session: aiohttp.ClientSession,
    log_entries: list[LogEntry],
    logs_dir: Path,
    run_files: RunFileRegistry,
) -> list[dict[str, str]]:
    """Save each log under logs_dir and register it with the run's file registry.
    Returns {test, name, file_id} for every log saved. name is the Testing Farm label of the log,
    bounded and as plain text."""
    logs_dir.mkdir(parents=True, exist_ok=True)
    semaphore = asyncio.Semaphore(TEST_LOG_CONCURRENCY)

    async def save(index: int, test_name: str, log_name: str, url: str) -> dict[str, str] | None:
        async with semaphore:
            body = await _download_bytes(session, url)
        if body is None:
            return None
        # The generated file name takes nothing from the URL or label, so it cannot escape or collide.
        path = _inside(logs_dir / f"log-{index:03d}.txt", run_files.root)
        path.write_bytes(body)
        return {
            "test": _bounded_label(test_name),
            "name": _bounded_label(log_name),
            "file_id": run_files.register(path),
        }

    saved = await asyncio.gather(
        *(save(i, test, name, url) for i, (test, name, url) in enumerate(log_entries))
    )
    return [entry for entry in saved if entry is not None]


def _job_id(value: Any) -> int | None:
    """A gating job's numeric GitLab job ID, or None if it is not one."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.isdigit():
        return int(value) or None
    return None


def _authoritative_job_id(job: dict[str, Any]) -> int | None:
    """The job's ID, unless its URL names another job. Jobs of child pipelines (the OSCI bot's test jobs
    run in one) are accepted here: get_pipeline_job_trace checks on the GitLab side that each job belongs
    to the OSCI pipeline tree of the MR."""
    job_id = _job_id(job.get("id"))
    if job_id is None:
        return None
    url_match = re.search(r"/-/jobs/(\d+)", str(job.get("url") or ""))
    if url_match and int(url_match.group(1)) != job_id:
        return None
    return job_id


def _failed_suites(path: Path) -> list[JunitSuite]:
    """The failed and errored testcases of a results file on disk, streamed (their messages are not kept)."""
    parser = JunitStreamParser(statuses=frozenset({"failed", "error"}), max_message_chars=0)
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(64 * 1024), b""):
            parser.feed(chunk)
    return parser.close()


def _merge_log_entries(first: list[LogEntry], second: list[LogEntry]) -> list[LogEntry]:
    """Both lists in order, without repeating a (testcase, URL) pair."""
    seen: set[tuple[str, str]] = set()
    merged: list[LogEntry] = []
    for test, name, url in [*first, *second]:
        if (test, url) not in seen:
            seen.add((test, url))
            merged.append((test, name, url))
    return merged


async def _fetch_gating_job_test_files(
    session: aiohttp.ClientSession,
    mr_tools: list,
    mr_url: str,
    job_id: int | None,
    run_files: RunFileRegistry,
    results_cache: ResultsFileCache,
    root_pipeline_id: str | None = None,
) -> dict[str, Any]:
    """Find one gating test job's Testing Farm run, then get its results file (through the run's results
    cache) and download the logs of every failed or errored testcase into <run dir>/job-<id>/. Every file
    is registered with run_files; only file IDs and counts are returned, so the log text never enters the
    agent's context unless the agent reads a registered file."""
    empty: dict[str, Any] = {
        "artifacts_url": None,
        "results_file_id": None,
        "result_summary": None,
        "logs": [],
        "logs_skipped": 0,
    }
    if job_id is None:
        return empty

    # The privileged tool checks the job belongs to the MR's pipelines and returns only the Testing Farm
    # request it printed, never the raw trace.
    trace_args: dict[str, Any] = {"merge_request_url": mr_url, "job_id": str(job_id)}
    if root_pipeline_id is not None:
        trace_args["root_pipeline_id"] = str(root_pipeline_id)
    extracted = await run_tool("get_pipeline_job_trace", available_tools=mr_tools, **trace_args)
    if isinstance(extracted, str):
        extracted = json.loads(extracted)
    artifacts_url = _artifact_url((extracted or {}).get("artifacts_url"))
    if artifacts_url is None:
        return empty

    result: dict[str, Any] = {**empty, "artifacts_url": artifacts_url}
    results_path = await results_cache.file_for(session, artifacts_url)
    if results_path is None:
        logger.warning("No usable results file for job %s at %s", job_id, artifacts_url)
        return result
    try:
        # Only failed and errored testcases are kept (without their messages); counts cover every testcase
        parser = JunitStreamParser(statuses=frozenset({"failed", "error"}), max_message_chars=0)
        with results_path.open("rb") as file:
            for chunk in iter(lambda: file.read(64 * 1024), b""):
                parser.feed(chunk)
        suites = parser.close()
    except ParseError as e:
        logger.warning("Could not parse the results file of job %s: %s", job_id, e)
        return result

    totals: dict[str, int] = {}
    for suite in suites:
        for status, count in suite.counts.items():
            totals[status] = totals.get(status, 0) + count
    result["result_summary"] = _count_label(totals)
    result["results_file_id"] = run_files.register(results_path)

    # results-junit.xml can name a failed testcase without the links that explain it (rpminspect's report is
    # linked only from results.xml), so the full file is read too when a failure has no link in the first one.
    log_entries = _failed_log_entries_of(suites)
    if any(
        not case.logs for suite in suites for case in suite.testcases if case.status in ("failed", "error")
    ):
        full_path = await results_cache.results_xml_for(session, artifacts_url)
        if full_path is not None and full_path != results_path:
            try:
                log_entries = _merge_log_entries(
                    log_entries, _failed_log_entries_of(_failed_suites(full_path))
                )
            except ParseError as e:
                logger.warning("Could not parse the full results file of job %s: %s", job_id, e)

    log_entries = [entry for entry in log_entries if _is_test_artifacts_url(entry[2])]
    log_entries.sort(key=lambda entry: _log_priority(entry[1]))  # stable: file order within each priority
    job_dir = _inside(run_files.root / f"{_JOB_DIR_PREFIX}{job_id}", run_files.root)
    result["logs"] = await _download_test_logs(
        session, log_entries[:TEST_LOG_MAX_PER_JOB], job_dir / "logs", run_files
    )
    result["logs_skipped"] = max(0, len(log_entries) - TEST_LOG_MAX_PER_JOB)
    if result["logs_skipped"]:
        logger.warning("Skipped %d failed-test logs for job %s (per-job cap)", result["logs_skipped"], job_id)
    return result


# ---------------------------------------------------------------------------
# Jira test evidence: bounded comment excerpts for the linked issues
# ---------------------------------------------------------------------------

JIRA_EVIDENCE_MAX_COMMENTS = 5
JIRA_EVIDENCE_MAX_CHARS = 1500
_TEST_EVIDENCE_RE = re.compile(
    r"\b(tests?|tested|testing|tmt|testcase|reproduc\w*|verif\w*|unfixed|fixed build|plans?/)", re.IGNORECASE
)


def _jira_test_evidence(fields: dict[str, Any]) -> tuple[list[str], bool]:
    """(excerpts, available): the newest comments of an issue that mention testing, each cut to a bound,
    and whether the issue's comments were readable at all. This agent's own summaries are left out."""
    comment_field = fields.get("comment")
    comments = comment_field.get("comments") if isinstance(comment_field, dict) else None
    if not isinstance(comments, list):
        return [], False
    excerpts: list[str] = []
    for comment in reversed(comments):
        if not isinstance(comment, dict):
            continue
        text = extract_text_from_adf(comment.get("body")).strip()
        if not text or text.startswith("## Testing Results") or not _TEST_EVIDENCE_RE.search(text):
            continue
        excerpts.append(text[:JIRA_EVIDENCE_MAX_CHARS])
        if len(excerpts) == JIRA_EVIDENCE_MAX_COMMENTS:
            break
    return excerpts, True


# ---------------------------------------------------------------------------
# Rendering: validated analysis facts -> comment bodies, in Python only
# ---------------------------------------------------------------------------

_TEXT_LIMIT = 500
_LONG_TEXT_LIMIT = 2000
_KEY_ERROR_MAX_LINES = 40
_MAX_FAILURES = 50
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
# Markdown/Jira characters that could build links, tables, emphasis or user mentions out of model text
_MARKUP_CHARS_RE = re.compile(r"([\\`*_\[\]|~#])")
# Plan names, test paths and job names as they appear in tmt/OSCI; anything else is not used
_SAFE_NAME_RE = re.compile(r"^/?[A-Za-z0-9._+-]+(?:/[A-Za-z0-9._+-]+)*$")
_OUTCOME_STATUS = {"pass": "✅ pass", "fail": "❌ fail (failed)", "error": "❌ fail (error)"}
_RESOLVABLE_ASSESSMENTS = frozenset({"Infrastructure issue", "Test bug"})


def _safe_text(value: Any, limit: int = _TEXT_LIMIT, single_line: bool = True) -> str:
    """Untrusted text, bounded and escaped so it renders as plain text in GitLab and Jira: no HTML, links,
    table cells, emphasis or @mentions."""
    text = _CONTROL_CHARS_RE.sub("", str(value or ""))
    text = " ".join(text.split()) if single_line else text.strip()
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    text = _MARKUP_CHARS_RE.sub(r"\\\1", html.escape(text, quote=False))
    return text.replace("@", "@\u200b")


def _safe_code(value: Any) -> str:
    """Untrusted text for a fenced code block: bounded, and unable to close the fence."""
    lines = _CONTROL_CHARS_RE.sub("", str(value or "")).strip().splitlines()[:_KEY_ERROR_MAX_LINES]
    text = "\n".join(line[:_TEXT_LIMIT] for line in lines)[:_LONG_TEXT_LIMIT]
    return re.sub(r"`{3,}", lambda m: "'" * len(m.group(0)), text)


def _safe_name(value: Any) -> str | None:
    text = str(value or "").strip()
    return text if len(text) <= 200 and _SAFE_NAME_RE.match(text) and ".." not in text else None


def _status_passed(status: Any) -> bool:
    s = str(status or "")
    if "❌" in s or ":x:" in s or "⚠️" in s or ":warning:" in s:
        return False
    return "✅" in s or "pass" in s.lower()


def _anewa_all_passed(results_by_arch: dict[str, dict[str, Any]]) -> bool | None:
    """Whether every plan on every architecture passed; None without any results."""
    statuses = [
        status
        for arch_data in results_by_arch.values()
        for status in ((arch_data.get("plans") or {}).values() or [arch_data.get("overall_status")])
    ]
    return all(_status_passed(s) for s in statuses) if statuses else None


def _ordered_plans(results_by_arch: dict[str, dict[str, Any]]) -> list[str]:
    return list(
        dict.fromkeys(plan for data in results_by_arch.values() for plan in (data.get("plans") or {}))
    )


def _with_plan_counts(
    results_by_arch: dict[str, dict[str, Any]], counts_by_arch: dict[str, dict[str, dict[str, int]]]
) -> dict[str, dict[str, Any]]:
    """A copy of results_by_arch with each plan's testcase counts appended to its status, the same counts
    that would otherwise be added to anewa's own table."""
    labels = {"fail": "failed", "error": "error", "pass": "passed", "skip": "skipped"}
    counted = {}
    for arch, data in results_by_arch.items():
        plans = dict(data.get("plans") or {})
        for plan, status in plans.items():
            counts = (counts_by_arch.get(arch) or {}).get(plan)
            label = _count_label({labels.get(k, k): v for k, v in counts.items()}) if counts else None
            if label:
                plans[plan] = f"{status} ({label})"
        counted[arch] = {**data, "plans": plans}
    return counted


def _component_from_mr_url(mr_url: str) -> str:
    match = _MR_URL_RE.search(mr_url)
    component = match.group(1).rsplit("/", 1)[-1] if match else ""
    return component if _safe_name(component) else "unknown"


def _summary_line(markdown: str, after: str) -> str:
    """The first non-empty line after the heading `after` in a rendered comment."""
    lines = markdown.splitlines()
    for index, line in enumerate(lines):
        if line.strip() == after:
            return next((rest for rest in lines[index + 1 :] if rest.strip()), "")
    return ""


def _validated_issues(
    result: MrTestingAnalystResult,
    linked_issues: list[JiraIssueContext],
    fixed_archs: list[str],
    unfixed_archs: list[str],
) -> list[IssueAnalysis]:
    """One analysis per linked issue, checked against this run: only linked keys, known architectures/jobs,
    usable test names and artifacts links count. Anything the facts do not support becomes "unknown"."""
    by_key: dict[str, IssueAnalysis] = {}
    for issue in result.issues:
        by_key.setdefault(issue.jira_key.upper(), issue)
    validated = []
    for ctx in linked_issues:
        issue = by_key.get(ctx.issue_key)
        if issue is None:
            validated.append(
                IssueAnalysis(
                    jira_key=ctx.issue_key,
                    coverage="unknown",
                    reason="The analysis did not assess this issue.",
                )
            )
            continue
        coverage, reason = issue.coverage, issue.reason
        update: dict[str, Any] = {"jira_key": ctx.issue_key}
        if coverage == "regression_only" and not any(
            "regressiononly" in value.replace(" ", "").lower() for value in ctx.test_coverage
        ):
            coverage = "untested"
        if coverage == "tested":
            plan_name, test_path = _safe_name(issue.plan_name), _safe_name(issue.test_path)
            fixed = {arch: issue.fixed_results[arch] for arch in fixed_archs if arch in issue.fixed_results}
            unfixed = {
                arch: issue.unfixed_results[arch] for arch in unfixed_archs if arch in issue.unfixed_results
            }
            if not (plan_name and test_path and any(o != "not_run" for o in fixed.values())):
                coverage, reason = (
                    "unknown",
                    "No recorded result of an identified test was given for this issue.",
                )
            else:
                update.update(
                    plan_name=plan_name,
                    test_path=test_path,
                    fixed_results=fixed,
                    unfixed_results=unfixed,
                    journal_urls={
                        arch: url
                        for arch, raw in issue.journal_urls.items()
                        if arch in fixed and (url := _artifact_url(raw))
                    },
                )
        if coverage == "untested" and not ctx.comments_available:
            # Without the Jira comments, "no test" can not be told apart from "test named only in Jira"
            coverage = "unknown"
            reason = f"The issue's Jira comments could not be read. {reason}".strip()
        if coverage != "tested":
            update.update(
                plan_name=None, test_path=None, fixed_results={}, unfixed_results={}, journal_urls={}
            )
        update.update(coverage=coverage, reason=reason)
        validated.append(issue.model_copy(update=update))
    return validated


def _status_map(outcomes: dict[str, str], status_key: str) -> dict[str, dict[str, str]]:
    """Formatter-shaped results for one test: a missing key means the test did not run there."""
    return {
        arch: ({status_key: _OUTCOME_STATUS[o]} if o in _OUTCOME_STATUS else {})
        for arch, o in outcomes.items()
    }


def _failure_dicts(failures: list[FailureAnalysis], archs: list[str]) -> list[dict[str, Any]]:
    return [
        {
            "test_name": _safe_text(f.test_name, 200),
            "architectures": [a for a in f.architectures if a in archs],
            "result": f.result,
            "phase": _safe_text(f.phase, 100),
            "what_happened": _safe_text(f.what_happened, _LONG_TEXT_LIMIT, single_line=False),
            "key_error": _safe_code(f.key_error),
            "likely_cause": _safe_text(f.likely_cause, _LONG_TEXT_LIMIT, single_line=False),
            "assessment": f.assessment,
            "history": _safe_text(f.history, _TEXT_LIMIT, single_line=False),
            "journal_urls": {
                a: url for a, raw in f.journal_urls.items() if a in archs and (url := _artifact_url(raw))
            },
        }
        for f in failures[:_MAX_FAILURES]
    ]


def _all_passed(state: "MrTestingAnalystWorkflowState") -> bool | None:
    if state.results_source == "anewa":
        return _anewa_all_passed(state.parsed_results.get("results_by_arch") or {})
    return state.parsed_results.get("all_passed")


def _may_resolve_osci_discussion(
    state: "MrTestingAnalystWorkflowState", result: MrTestingAnalystResult
) -> bool:
    """Python's own check of the model's resolve_osci_discussion: only in gating mode, only for a failed
    pipeline, and only when every failure was assessed as an infrastructure issue or a test bug."""
    return (
        state.results_source == "gating"
        and result.resolve_osci_discussion
        and _all_passed(state) is False
        and bool(result.failures)
        and all(f.assessment in _RESOLVABLE_ASSESSMENTS for f in result.failures)
    )


async def _render_comments(
    state: "MrTestingAnalystWorkflowState", result: MrTestingAnalystResult
) -> tuple[list[RenderedMrComment], list[RenderedJiraComment]]:
    """Render every comment of this run from the parsed results and the validated analysis. All text comes
    from the formatter or from fixed strings here; model-supplied fields are escaped and bounded."""
    parsed = state.parsed_results
    source = state.results_source
    all_passed = _all_passed(state)
    contexts = {ctx.issue_key: ctx for ctx in state.linked_issues}
    mr_comments: list[RenderedMrComment] = []
    report_portal_url = parsed.get("report_portal_url") if source != "gating" else None

    if source == "newa":
        newa_args = {
            "all_passed": all_passed,
            "report_portal_url": parsed.get("report_portal_url"),
            "jenkins_url": parsed.get("jenkins_url"),
        }
        mr_comments.append(
            RenderedMrComment(kind="new", body=await _format(action="newa_results_markdown", **newa_args))
        )
        jira_markdown = await _format(action="newa_results_markdown", target="jira", **newa_args)
        test_section = _summary_line(jira_markdown, "## Testing Results (NEWA)")
        newa_coverage = await _format(
            action="jira_issue_coverage",
            test_found=False,
            reason="Tested via NEWA; this agent cannot yet verify per-issue test coverage from a NEWA-only "
            "run -- see the Report Portal link on the merge request.",
        )
        jira_comments = [
            RenderedJiraComment(
                jira_key=ctx.issue_key,
                body=await _format(
                    action="jira_summary_comment",
                    jira_key=ctx.issue_key,
                    mr_url=state.mr_url,
                    test_section=test_section,
                    issue_coverage=newa_coverage,
                    report_portal_url=report_portal_url,
                ),
            )
            for ctx in state.linked_issues
        ]
        return mr_comments, jira_comments

    if source == "gating":
        test_jobs = parsed.get("test_jobs") or {}
        fixed_archs, unfixed_archs = sorted(test_jobs), []
    else:
        results_by_arch = parsed.get("results_by_arch") or {}
        unfixed_by_arch = parsed.get("unfixed_results_by_arch") or {}
        fixed_archs, unfixed_archs = list(results_by_arch), list(unfixed_by_arch)

    issues = _validated_issues(result, state.linked_issues, fixed_archs, unfixed_archs)

    def coverage_row(issue: IssueAnalysis, test_status: str) -> dict[str, Any]:
        ctx = contexts[issue.jira_key]
        return {
            "jira_key": issue.jira_key,
            "cve_id": ctx.cve_id,
            "test_coverage": _safe_text(", ".join(ctx.test_coverage), 200),
            "reason": _safe_text(issue.reason),
            "test_status": test_status,
        }

    untested = [coverage_row(i, "⚠️ NO TEST FOUND") for i in issues if i.coverage == "untested"]
    unknown = [coverage_row(i, "❓ COVERAGE UNKNOWN") for i in issues if i.coverage == "unknown"]

    # Testing Farm / gating results comment, and its Jira-safe one-line summary
    if source == "gating":
        gating_args = {
            "pipeline_id": parsed.get("pipeline_id"),
            "pipeline_url": parsed.get("pipeline_url"),
            "all_passed": all_passed,
            "test_jobs": {
                name: {
                    "status": job.get("status"),
                    "artifacts_url": job.get("artifacts_url"),
                    "result_summary": job.get("result_summary"),
                }
                for name, job in test_jobs.items()
            },
        }
        body = await _format(action="gating_results_markdown", **gating_args)
        banner = parsed.get("banner_all_passed")
        if banner is not None and all_passed is not None and banner != all_passed:
            body += (
                "\n**Note:** OSCI bot's own banner on its results comment is stale; the per-job results "
                "above are authoritative.\n"
            )
        mr_comments.append(RenderedMrComment(kind="new", body=body))
        jira_markdown = await _format(action="gating_results_markdown", target="jira", **gating_args)
    else:
        tf_args: dict[str, Any] = {
            "all_passed": all_passed,
            "architectures": fixed_archs,
            "results_by_arch": results_by_arch,
            "plans": _ordered_plans(results_by_arch),
            "untested_issues": untested + unknown,
        }
        if unfixed_by_arch:
            tf_args.update(
                unfixed_architectures=unfixed_archs,
                unfixed_results_by_arch=unfixed_by_arch,
                unfixed_plans=_ordered_plans(unfixed_by_arch),
            )
        # The standalone comment carries the per-plan counts in its own tables
        standalone_args = {
            **tf_args,
            "results_by_arch": _with_plan_counts(results_by_arch, state.counts_by_arch),
        }
        if unfixed_by_arch:
            standalone_args["unfixed_results_by_arch"] = _with_plan_counts(
                unfixed_by_arch, state.unfixed_counts_by_arch
            )
        standalone = await _format(action="testing_farm_markdown", **standalone_args)
        if state.note_id is not None and state.note_body:
            folded = await _format(action="testing_farm_markdown", include_results_table=False, **tf_args)
            mr_comments.append(RenderedMrComment(kind="update", body=folded, standalone_body=standalone))
        else:
            mr_comments.append(RenderedMrComment(kind="new", body=standalone))
        jira_markdown = await _format(
            action="testing_farm_markdown", target="jira", include_results_table=False, **tf_args
        )
    test_section = _summary_line(jira_markdown, "### Summary")

    # One verification comment per issue with an identified test
    component = _component_from_mr_url(state.mr_url)
    coverage_blocks: dict[str, str] = {}
    # Gating: each job's own result, for the Plan / job column and the list of jobs without an outcome
    gating_jobs: dict[str, dict[str, Any]] | None = None
    if source == "gating":
        gating_jobs = {
            name: {
                "status": job.get("status"),
                "artifacts_url": job.get("artifacts_url"),
                "result_summary": job.get("result_summary"),
                "results_available": job.get("results_file_id") is not None,
            }
            for name, job in (parsed.get("test_jobs") or {}).items()
        }
    for issue in issues:
        ctx = contexts[issue.jira_key]
        if issue.coverage == "tested":
            status_key = f"cve_{ctx.cve_id or issue.jira_key}_status"
            # Gating: a job whose testcase did not run has no row; anewa keeps its own table as before
            outcomes = (
                {arch: o for arch, o in issue.fixed_results.items() if o != "not_run"}
                if source == "gating"
                else issue.fixed_results
            )
            archs = list(outcomes)
            fixed_map = _status_map(outcomes, status_key)
            unfixed_map = _status_map(issue.unfixed_results, status_key) if issue.unfixed_results else None
            if unfixed_map is not None:
                unfixed_map = {arch: unfixed_map.get(arch, {}) for arch in archs}
            mr_comments.append(
                RenderedMrComment(
                    kind="new",
                    body=await _format(
                        action="cve_verification_markdown",
                        cve_id=ctx.cve_id,
                        jira_key=issue.jira_key,
                        architectures=archs,
                        results_by_arch=fixed_map,
                        component=component,
                        plan_name=issue.plan_name,
                        test_path=issue.test_path,
                        nvr=parsed.get("nvr"),
                        journal_urls=issue.journal_urls or None,
                        unfixed_results_by_arch=unfixed_map,
                        test_jobs=gating_jobs,
                    ),
                )
            )
            coverage_blocks[issue.jira_key] = await _format(
                action="jira_issue_coverage",
                test_found=True,
                jira_key=issue.jira_key,
                cve_id=ctx.cve_id,
                architectures=archs,
                results_by_arch=fixed_map,
                unfixed_results_by_arch=unfixed_map,
                test_jobs=gating_jobs,
            )
        elif issue.coverage == "untested":
            coverage_blocks[issue.jira_key] = await _format(
                action="jira_issue_coverage", test_found=False, reason=_safe_text(issue.reason)
            )
        elif issue.coverage == "regression_only":
            coverage_blocks[issue.jira_key] = (
                "This issue's Test Coverage is `RegressionOnly`: no dedicated test is expected, and the "
                "regression test results above apply."
            )
        else:
            coverage_blocks[issue.jira_key] = (
                f"❓ **Test coverage for this issue could not be determined.** {_safe_text(issue.reason)}"
            )

    # Blocking threads that need human sign-off
    if untested:
        mr_comments.append(
            RenderedMrComment(
                kind="blocking",
                body=await _format(action="untested_issues_markdown", untested_issues=untested),
            )
        )
    if all_passed is False and result.failures:
        mr_comments.append(
            RenderedMrComment(
                kind="blocking",
                body=await _format(
                    action="test_failures_markdown", failures=_failure_dicts(result.failures, fixed_archs)
                ),
            )
        )

    jira_comments = [
        RenderedJiraComment(
            jira_key=ctx.issue_key,
            body=await _format(
                action="jira_summary_comment",
                jira_key=ctx.issue_key,
                mr_url=state.mr_url,
                test_section=test_section,
                issue_coverage=coverage_blocks[ctx.issue_key],
                report_portal_url=report_portal_url,
            ),
        )
        for ctx in state.linked_issues
    ]
    return mr_comments, jira_comments


def _gating_not_ready_reason(parsed: dict[str, Any]) -> str | None:
    """Why a gating results comment can not be analyzed yet, or None when its jobs have all finished."""
    if not parsed.get("found"):
        return "No OSCI bot results comment was found on this MR."
    # Only the result stages gate the analysis: the bot's own summary job (report_results) keeps running
    # until after it has written this comment, so counting it would make the MR wait forever.
    unfinished = sorted(
        name
        for name, job in (parsed.get("jobs") or {}).items()
        if job.get("stage") in OSCI_RESULT_STAGES
        and str(job.get("status") or "").strip().lower() in _UNFINISHED_JOB_STATUSES
    )
    if unfinished:
        return f"The gating pipeline is still running ({', '.join(unfinished)} not finished)."
    if parsed.get("all_passed") is None:
        return "The OSCI bot results comment has no finished check, build or test job results."
    return None


async def _mark_mr_analyzed(mr_url: str, mr_tools: list, dry_run: bool) -> None:
    """Apply the mr_testing_completed -> mr_testing_analyzed label transition.
    Never called in gating mode (gating never labels the MR -- that lifecycle
    belongs to anewa alone)."""
    if dry_run:
        logger.info(
            "[DRY RUN] Would label %s as %s and remove %s",
            mr_url,
            MR_TESTING_ANALYZED_LABEL,
            MR_TESTING_COMPLETED_LABEL,
        )
        return
    await run_tool(
        "add_merge_request_labels",
        available_tools=mr_tools,
        merge_request_url=mr_url,
        labels=[MR_TESTING_ANALYZED_LABEL],
    )
    await run_tool(
        "remove_merge_request_labels",
        available_tools=mr_tools,
        merge_request_url=mr_url,
        labels=[MR_TESTING_COMPLETED_LABEL],
    )


async def run_mr_testing_analyst(
    mr_url: str,
    dry_run: bool = False,
    poc: bool = False,
    no_jira_comments: bool = False,
    gating: bool = False,
    span_processor=None,
) -> MrTestingAnalystResult:
    async with mcp_tools(os.getenv("MCP_GATEWAY_URL")) as gateway_tools:
        # Pure parsing and formatting run in-process from the unprivileged package: they need no credentials
        mr_tools = [*gateway_tools, *_local_mr_tools()]
        workflow = Workflow(MrTestingAnalystWorkflowState, name="MrTestingAnalystWorkflow")

        async def fetch_and_validate_mr(state: MrTestingAnalystWorkflowState):
            """Fetch MR details and extract linked Jira issues from its commits and description."""
            logger.info("Fetching merge request details for %s", state.mr_url)
            mr_details = await run_tool(
                "get_merge_request_details",
                available_tools=mr_tools,
                merge_request_url=state.mr_url,
                # Testing only reads the target project and comments, so a private fork must not block it
                allow_inaccessible_source=True,
            )
            state.mr_description = mr_details.get("description") or ""

            try:
                commit_messages = await run_tool(
                    "get_merge_request_commit_messages",
                    available_tools=mr_tools,
                    merge_request_url=state.mr_url,
                )
            except Exception as e:
                # Proceeding on the description alone could wrongly conclude
                # there's nothing to analyze and label the MR as analyzed on
                # what might just be a transient GitLab failure.
                logger.warning("Failed to fetch commits for %s, aborting run: %s", state.mr_url, e)
                state.result = MrTestingAnalystResult(
                    analyzed=False,
                    summary=f"Failed to fetch commits of {state.mr_url}: {e}. Aborting without "
                    "posting or labeling so this can be retried once GitLab is reachable again.",
                )
                return Workflow.END

            state.linked_issue_keys = _extract_linked_issues(state.mr_description, commit_messages)
            if not state.linked_issue_keys:
                # The results are still analyzed and reported. Only the per-issue steps (CVE verification,
                # untested issues, Jira comments) need linked issues, and the agent skips them. Labels change
                # only once a run reports analyzed=true, so this never claims an analysis that was not done.
                logger.info(
                    "No linked Jira issues found on %s; skipping the per-issue verification", state.mr_url
                )
            else:
                logger.info("Linked issues for %s: %s", state.mr_url, state.linked_issue_keys)
                # Trace under the Jira keys this MR resolves, not the MR URL. The trace server indexes
                # spans by this key and splits it on commas, so several keys fit in one value.
                if span_processor is not None:
                    span_processor.set_jira_issue(",".join(state.linked_issue_keys))
            return "fetch_test_results"

        async def fetch_test_results(state: MrTestingAnalystWorkflowState):
            """Fetch raw MR comments. get_authorized_comments_from_merge_request
            only returns notes from Developer-role-or-higher MR members -- if the
            results bot isn't one, its note is silently absent even from a
            *successful* call, not just a failed one. So a successful response is
            also checked for the marker this mode expects before being trusted,
            falling back to fetch_gitlab_mr_notes (which isn't role-filtered) the
            same way an outright exception already does."""
            try:
                comments_result = await run_tool(
                    "get_authorized_comments_from_merge_request",
                    available_tools=mr_tools,
                    merge_request_url=state.mr_url,
                )
            except Exception as e:
                logger.warning(
                    "get_authorized_comments_from_merge_request failed for %s, falling back to "
                    "fetch_gitlab_mr_notes: %s",
                    state.mr_url,
                    e,
                )
                state.mr_comments = await _fetch_mr_notes_fallback(state.mr_url, mr_tools)
                return "parse_mr_results"

            if isinstance(comments_result, dict):
                comments = comments_result.get("comments", [])
            elif isinstance(comments_result, list):
                comments = comments_result
            else:
                comments = []

            if not _comments_contain_expected_marker(comments, state.gating):
                logger.warning(
                    "get_authorized_comments_from_merge_request returned no results-bot marker "
                    "for %s in %s mode -- falling back to fetch_gitlab_mr_notes in case the bot's "
                    "note was filtered out by author role.",
                    state.mr_url,
                    "gating" if state.gating else "anewa/NEWA",
                )
                fallback_comments = await _fetch_mr_notes_fallback(state.mr_url, mr_tools)
                if _comments_contain_expected_marker(fallback_comments, state.gating):
                    comments = fallback_comments
                # Else keep the original (possibly genuinely empty) result --
                # no results posted yet is a legitimate state, not an error.

            state.mr_comments = comments

            return "parse_mr_results"

        async def parse_mr_results(state: MrTestingAnalystWorkflowState):
            """Deterministically parse the raw MR comments fetched above, in
            Python, rather than handing the model the raw MR_COMMENTS JSON to
            parse itself via tool calls -- a paraphrase/truncation by the model
            while copying anewa's note_body for the later fold step
            (act_on_result) would otherwise corrupt or permanently lose anewa's
            original comment.

            Also decides readiness, separately from pass/fail: results that are
            absent or not finished end the run here, before any analysis, with
            nothing posted or labeled."""
            if state.gating:
                parsed = await run_tool(
                    "parse_osci_results_comment",
                    available_tools=mr_tools,
                    comments=state.mr_comments,
                )
                state.parsed_results = parsed
                state.results_source = "gating"
                state.osci_pipeline_id = parsed.get("pipeline_id")
                not_ready = _gating_not_ready_reason(parsed)
            else:
                parsed = await run_tool(
                    "parse_mr_test_results",
                    available_tools=mr_tools,
                    comments=state.mr_comments,
                )
                if parsed.get("note_id") is not None or parsed.get("results_by_arch"):
                    state.parsed_results = {k: v for k, v in parsed.items() if k != "note_body"}
                    state.results_source = "anewa"
                    state.note_id = parsed.get("note_id")
                    state.note_body = parsed.get("note_body")
                    not_ready = (
                        None
                        if parsed.get("results_by_arch")
                        else "anewa's completed comment has no results table to analyze."
                    )
                else:
                    # No anewa comment (or anewa hasn't finished yet) -- fall back
                    # to NEWA's own, much sparser comment. NEWA's comment is never
                    # folded into, so note_id/note_body stay unset.
                    state.parsed_results = await run_tool(
                        "parse_newa_mr_comment",
                        available_tools=mr_tools,
                        comments=state.mr_comments,
                    )
                    state.results_source = "newa"
                    if not state.parsed_results.get("found"):
                        not_ready = "No anewa or NEWA results found on this MR."
                    elif not state.parsed_results.get("completed"):
                        not_ready = "NEWA testing has started but not finished yet."
                    else:
                        not_ready = None

            if not_ready is not None:
                logger.info("Results for %s are not ready, nothing to analyze: %s", state.mr_url, not_ready)
                state.result = MrTestingAnalystResult(analyzed=False, summary=not_ready)
                return Workflow.END
            state.results_ready = True
            return "fetch_test_logs" if state.gating else "enrich_anewa_counts"

        async def enrich_anewa_counts(state: MrTestingAnalystWorkflowState):
            """Non-gating only: add each plan's pass/fail counts (from its architecture's results.xml)
            to anewa's own table in note_body, before act_on_result folds the formatted summary into it.
            The counts are also kept on the state for the standalone comment posted when anewa's note can
            not be edited. A NEWA-sourced run has no note_body, so this is a no-op for it."""
            if state.note_body:
                results_by_arch = state.parsed_results.get("results_by_arch") or {}
                unfixed_by_arch = state.parsed_results.get("unfixed_results_by_arch") or {}
                async with aiohttp.ClientSession(
                    timeout=RESULTS_FILE_TIMEOUT, headers={"User-Agent": YMIR_USER_AGENT}
                ) as session:
                    counts_by_arch = await _fetch_plan_counts(session, results_by_arch, results_cache)
                    unfixed_counts_by_arch = (
                        await _fetch_plan_counts(session, unfixed_by_arch, results_cache)
                        if unfixed_by_arch
                        else None
                    )
                state.counts_by_arch = counts_by_arch
                state.unfixed_counts_by_arch = unfixed_counts_by_arch or {}
                state.note_body = enrich_anewa_table_body(
                    state.note_body, counts_by_arch, unfixed_counts_by_arch
                )
            return "gather_jira_context"

        async def fetch_test_logs(state: MrTestingAnalystWorkflowState):
            """Gating mode only: get each gating test job's Testing Farm results and failed-test logs into
            the run's directory. Each job's PARSED_RESULTS entry gets file IDs (plus its artifacts_url and
            testcase counts), so the agent reads registered local copies by ID instead of fetching traces
            or log text through tools. Only job IDs from the analyzed pipeline are used. A failure for one
            job is logged and leaves that job without local files."""
            async with aiohttp.ClientSession(
                timeout=RESULTS_FILE_TIMEOUT, headers={"User-Agent": YMIR_USER_AGENT}
            ) as session:
                for job_name, job in sorted(state.parsed_results.get("test_jobs", {}).items()):
                    job_id = _authoritative_job_id(job)
                    if job_id is None and job.get("id") is not None:
                        logger.warning(
                            "Not fetching job %r of %s: its id is not valid", job_name, state.mr_url
                        )
                    try:
                        job.update(
                            await _fetch_gating_job_test_files(
                                session,
                                mr_tools,
                                state.mr_url,
                                job_id,
                                run_files,
                                results_cache,
                                root_pipeline_id=state.osci_pipeline_id,
                            )
                        )
                    except Exception as e:
                        logger.warning(
                            "Failed to fetch test logs for %s in %s: %s", job_name, state.mr_url, e
                        )
            return "gather_jira_context"

        async def gather_jira_context(state: MrTestingAnalystWorkflowState):
            """Fetch Jira details for each linked issue: CVE id, Test Coverage field, and a bounded set of
            comment excerpts that mention testing (the model has no Jira reader of its own).

            A fetch failure here aborts the whole run (analyzed: false, nothing
            posted or labeled) rather than silently substituting an empty
            CVE/Test Coverage context and continuing -- proceeding on missing
            data could misclassify an issue as untested, or wrongly flag the
            MR as analyzed, on what might just be a transient Jira outage.
            """
            linked_issues = []
            for issue_key in state.linked_issue_keys:
                try:
                    issue_data = await run_tool(
                        "get_jira_details",
                        available_tools=mr_tools,
                        issue_key=issue_key,
                    )
                except Exception as e:
                    logger.warning("Failed to fetch Jira details for %s, aborting run: %s", issue_key, e)
                    state.result = MrTestingAnalystResult(
                        analyzed=False,
                        summary=f"Failed to fetch Jira details for {issue_key}: {e}. Aborting without "
                        "posting or labeling so this can be retried once Jira is reachable again.",
                    )
                    return Workflow.END

                fields = issue_data.get("fields", {})
                summary = fields.get("summary", "")
                labels = fields.get("labels", []) or []
                cve_id = extract_cve_ids(summary) or extract_cve_ids(" ".join(labels))

                test_coverage_raw = fields.get(TEST_COVERAGE_CUSTOM_FIELD)
                test_coverage: list[str] = []
                with contextlib.suppress(TypeError, AttributeError):
                    test_coverage = [v.get("value") for v in test_coverage_raw if v.get("value")]

                evidence, comments_available = _jira_test_evidence(fields)
                linked_issues.append(
                    JiraIssueContext(
                        issue_key=issue_key,
                        cve_id=cve_id,
                        test_coverage=test_coverage,
                        test_evidence_comments=evidence,
                        comments_available=comments_available,
                    )
                )

            state.linked_issues = linked_issues
            logger.info(
                "Gathered Jira context for %d issue(s): %s",
                len(linked_issues),
                [i.model_dump(exclude={"test_evidence_comments"}) for i in linked_issues],
            )

            return "run_analysis"

        async def run_analysis(state: MrTestingAnalystWorkflowState):
            """Hand everything gathered so far to the ReasoningAgent, which returns
            typed analysis facts (never comment text, and it never posts
            anything itself -- see act_on_result)."""
            agent = create_mr_testing_analyst_agent(
                mr_tools, gating=state.gating, results_cache=results_cache, run_files=run_files
            )

            input_data = InputSchema(
                mr_url=state.mr_url,
                mr_description=state.mr_description or "",
                linked_issues=state.linked_issues,
                gating=state.gating,
                parsed_results_json=json.dumps(state.parsed_results),
            )

            prompt = render_prompt(input_data)

            response = await agent.run(
                prompt,
                expected_output=MrTestingAnalystResult,
                **get_agent_execution_config(),  # type: ignore
            )

            state.result = MrTestingAnalystResult.model_validate_json(response.last_message.text)
            logger.info(
                "MR testing analysis completed for %s: %s",
                state.mr_url,
                state.result.model_dump_json(indent=4),
            )

            return "act_on_result"

        async def act_on_result(state: MrTestingAnalystWorkflowState):
            """Validate the agent's facts against this run, render every comment
            in Python, and post deterministically. dry_run/poc/no_jira_comments
            are handled entirely here -- the agent's own prompt never has to
            reason about them. Nothing is written unless results were ready and
            the agent reports analyzed: true."""
            result = state.result
            if result is None:
                raise RuntimeError("act_on_result reached with no result set on state")
            if not (state.results_ready and result.analyzed):
                logger.info(
                    "Not posting, labeling or resolving anything for %s: results were not analyzed (%s)",
                    state.mr_url,
                    result.summary,
                )
                return Workflow.END

            mr_comments, jira_comments = await _render_comments(state, result)
            resolve_osci = _may_resolve_osci_discussion(state, result)
            if result.resolve_osci_discussion and not resolve_osci:
                logger.warning(
                    "Not resolving the OSCI results discussion of %s: the failures do not support it",
                    state.mr_url,
                )

            if state.dry_run:
                logger.info(
                    "[DRY RUN] Would post %d MR comment(s) and %d Jira comment(s) for %s%s",
                    len(mr_comments),
                    0 if state.no_jira_comments else len(jira_comments),
                    state.mr_url,
                    ", and consider resolving the OSCI results discussion" if resolve_osci else "",
                )
                return Workflow.END

            # Posting mr_comments is left unguarded -- if it fails partway
            # through, let the exception propagate and skip labeling (below),
            # so the whole run can be safely retried without risking
            # duplicate CVE/blocking comments from a partial success.
            existing_bodies = await _existing_comment_bodies(state.mr_url, mr_tools) if mr_comments else []

            async def post_once(tool_name: str, body: str) -> None:
                """Post body unless the MR already has this exact body (same marker)."""
                marked = _with_marker(body)
                marker = marked.rsplit("\n", 1)[-1]
                if any(marker in text for text in existing_bodies):
                    logger.info("Not posting to %s again: the same comment is already there", state.mr_url)
                    return
                await run_tool(
                    tool_name,
                    available_tools=mr_tools,
                    merge_request_url=state.mr_url,
                    comment=marked,
                )
                existing_bodies.append(marked)

            for comment in mr_comments:
                if comment.kind == "update":
                    # Only the anewa note Python parsed is ever edited, and Python folds the rendered
                    # summary into anewa's own note_body, so anewa's original comment is never lost.
                    try:
                        await run_tool(
                            "update_merge_request_comment",
                            available_tools=mr_tools,
                            merge_request_url=state.mr_url,
                            note_id=state.note_id,
                            comment=fold_comment_body(state.note_body, comment.body),
                        )
                    except Exception:
                        # The note belongs to another account (the OSCI bot runs anewa), and GitLab only
                        # lets its author edit it. Nothing was posted, so post the standalone comment, with
                        # the detailed per-plan tables the fold would have added to anewa's table.
                        logger.warning(
                            "Could not update note %s on %s, posting the results as a new comment",
                            state.note_id,
                            state.mr_url,
                            exc_info=True,
                        )
                        await post_once("add_merge_request_comment", comment.standalone_body or comment.body)
                elif comment.kind == "blocking":
                    tool_name = (
                        "add_merge_request_comment" if state.poc else "add_blocking_merge_request_comment"
                    )
                    await post_once(tool_name, comment.body)
                else:
                    await post_once("add_merge_request_comment", comment.body)

            # Labeling happens right after mr_comments succeeds, and no longer
            # depends on the Jira-comments loop or discussion resolution below
            # -- a failure in either of those must never block the MR from
            # being marked analyzed once its own comments are up.
            if not state.gating:
                await _mark_mr_analyzed(state.mr_url, mr_tools, state.dry_run)

            if not state.no_jira_comments:
                try:
                    # Rendered only for the Jira issues this MR's commits resolve
                    for jira_comment in jira_comments:
                        await run_tool(
                            "add_jira_comment",
                            available_tools=mr_tools,
                            issue_key=jira_comment.jira_key,
                            comment=jira_comment.body,
                            private=True,
                        )
                except Exception as e:
                    logger.warning(
                        "Failed to post one or more Jira comments for %s, continuing: %s",
                        state.mr_url,
                        e,
                    )

            if resolve_osci:
                try:
                    discussion_id = await _find_osci_discussion_to_resolve(
                        state.mr_url, mr_tools, state.osci_pipeline_id
                    )
                    if discussion_id is not None:
                        await run_tool(
                            "resolve_merge_request_discussion",
                            available_tools=mr_tools,
                            merge_request_url=state.mr_url,
                            discussion_id=discussion_id,
                        )
                except Exception as e:
                    logger.warning(
                        "Failed to resolve OSCI results discussion for %s, continuing: %s",
                        state.mr_url,
                        e,
                    )

            logger.info("MR testing analyst workflow completed for %s", state.mr_url)
            return Workflow.END

        workflow.add_step("fetch_and_validate_mr", fetch_and_validate_mr)
        workflow.add_step("fetch_test_results", fetch_test_results)
        workflow.add_step("parse_mr_results", parse_mr_results)
        workflow.add_step("enrich_anewa_counts", enrich_anewa_counts)
        workflow.add_step("fetch_test_logs", fetch_test_logs)
        workflow.add_step("gather_jira_context", gather_jira_context)
        workflow.add_step("run_analysis", run_analysis)
        workflow.add_step("act_on_result", act_on_result)

        # Everything this run downloads (results files, gating test logs) lives in one directory that only
        # needs to outlive the workflow run. The agent's readers can open only files registered in it.
        run_dir = Path(tempfile.mkdtemp(prefix="mr-testing-analyst-"))
        try:
            results_dir = run_dir / "results"
            results_dir.mkdir()
            results_cache = ResultsFileCache(results_dir)
            run_files = RunFileRegistry(run_dir)
            response = await workflow.run(
                MrTestingAnalystWorkflowState(
                    mr_url=mr_url,
                    dry_run=dry_run,
                    poc=poc,
                    no_jira_comments=no_jira_comments,
                    gating=gating,
                    run_dir=str(run_dir),
                )
            )
        finally:
            shutil.rmtree(run_dir, ignore_errors=True)

        return response.state.result


def _print_result(result: MrTestingAnalystResult) -> None:
    state_icon = "✅" if result.analyzed else "⚠️"

    separator = "=" * 60
    print(f"\n{separator}")
    print(f"  RESULT: {state_icon}  {'ANALYZED' if result.analyzed else 'SKIPPED'}")
    print(separator)
    if result.summary:
        print(result.summary)
    print(f"{separator}\n")


async def main() -> None:
    init_sentry()

    configure_logging(level=logging.INFO)

    span_processor = setup_observability(os.environ["COLLECTOR_ENDPOINT"])

    dry_run = os.getenv("DRY_RUN", "False").lower() == "true"
    poc = os.getenv("POC", "false").lower() == "true"
    no_jira_comments = os.getenv("NO_JIRA_COMMENTS", "false").lower() == "true"

    # Direct mode: run with environment variables
    if mr_url := os.getenv("MR_URL"):
        gating = os.getenv("GATING", "false").lower() == "true"
        logger.info(
            "Running MR testing analysis for %s in direct mode (dry_run=%s, poc=%s, "
            "no_jira_comments=%s, gating=%s)",
            mr_url,
            dry_run,
            poc,
            no_jira_comments,
            gating,
        )
        with span_processor.start_transaction(None, workflow="MrTestingAnalystWorkflow"):
            result = await run_mr_testing_analyst(
                mr_url,
                dry_run=dry_run,
                poc=poc,
                no_jira_comments=no_jira_comments,
                gating=gating,
                span_processor=span_processor,
            )
            _print_result(result)
        return

    # Queue mode
    logger.info("Starting MR testing analyst agent in queue mode")
    max_concurrent_tasks = int(os.getenv("MAX_CONCURRENT_TASKS", 1))
    max_retries = int(os.getenv("MAX_RETRIES", 3))
    queue = RedisQueues.MR_TESTING_QUEUE.value
    async with redis_client(os.environ["REDIS_URL"]) as redis:
        redis_logger.info(
            f"Connected to Redis, max retries set to {max_retries}, listening to queue: {queue}"
        )

        async def push_error(details: str, task: Task | None = None) -> None:
            error_id = await fix_await(redis.incr(RedisQueues.ERROR_ID_COUNTER.value))
            entry = ErrorListEntry(
                error_id=error_id,
                queue=queue if task is not None else None,
                task=task,
                error=ErrorData(details=details, jira_issue="unknown"),
            )
            await fix_await(redis.lpush(RedisQueues.ERROR_LIST.value, entry.model_dump_json()))

        async def process_task(payload):
            try:
                task = Task.model_validate_json(payload)
            except Exception as e:
                logger.error(f"Failed to parse task payload, skipping: {e}")
                await push_error(f"Malformed task payload: {e}")
                return

            try:
                task_data = MrTestingTaskData.model_validate(task.metadata)
            except Exception as e:
                # Task itself parsed fine -- keep it on the error entry so it can
                # be requeued once the metadata/schema issue is fixed.
                logger.error(f"Failed to parse task metadata, skipping: {e}")
                await push_error(f"Malformed task metadata: {e}", task)
                return

            logger.info(
                "Processing MR testing analysis for %s (gating=%s, attempt: %d)",
                task_data.mr_url,
                task_data.gating,
                task.attempts + 1,
            )
            try:
                with span_processor.start_transaction(None, workflow="MrTestingAnalystWorkflow"):
                    result = await run_mr_testing_analyst(
                        task_data.mr_url,
                        dry_run=dry_run,
                        poc=poc,
                        no_jira_comments=no_jira_comments,
                        gating=task_data.gating,
                        span_processor=span_processor,
                    )
            except Exception as e:
                task.attempts += 1
                if task.attempts < max_retries:
                    logger.warning(
                        f"Task failed (attempt {task.attempts}/{max_retries}), "
                        f"re-queuing for retry: {task_data.mr_url}: {e}"
                    )
                    await fix_await(redis.lpush(queue, task.model_dump_json()))
                    return
                logger.error(
                    f"Task failed after {max_retries} attempts, moving to error list: {task_data.mr_url}"
                )
                await push_error(f"MR testing analysis of {task_data.mr_url} failed: {e}", task)
                return

            # analyzed=False is a clean outcome (testing not finished yet, nothing to
            # analyze, or a transient fetch failure that left the MR unlabeled), not a
            # task failure -- whatever enqueues tasks decides when to queue the MR again.
            _print_result(result)

        shutdown_event = asyncio.Event()
        install_shutdown_handler(asyncio.get_running_loop(), shutdown_event)
        await run_task_loop(
            redis,
            [queue],
            process_task,
            max_concurrent=max_concurrent_tasks,
            shutdown_event=shutdown_event,
        )


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except FrameworkError as e:
        traceback.print_exc()
        sys.exit(e.explain())
