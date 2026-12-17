import json
import re
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from beeai_framework.tools import ToolError
from flexmock import flexmock

from ymir.agents import (
    rebase_consolidation,
)
from ymir.agents import (
    tasks as agent_tasks,
)
from ymir.agents import (
    triage_agent as t_agent,
)
from ymir.agents.constants import JIRA_COMMENT_TEMPLATE
from ymir.agents.cve_applicability_agent import build_applicability_prompt
from ymir.agents.triage_agent import (
    TriageState,
    _build_reproducer_input,
    _defers_fix,
    _is_rebase_sibling,
    _map_version_to_module_branch,
    _postponed_comment_exists,
    _record_auto_processing_policy,
    _resolution_label,
    _should_defer_terminal_label,
    _should_update_jira,
    _terminal_ymir_labels,
    determine_target_branch,
    label_applicability_confidence,
    main,
    render_prompt,
    run_workflow,
    validate_triage_output,
)
from ymir.common.brew import (
    BrewBuild,
    PermanentValidationError,
    StreamBuildSet,
    TransientInfrastructureError,
)
from ymir.common.build_verification import (
    BuildReference,
    VerificationDetails,
    VerificationOutcome,
    VerificationReason,
    VerificationReport,
    VerificationVerdict,
)
from ymir.common.constants import FIXED_IN_BUILD_CUSTOM_FIELD, YMIR_COMMENT_MARKER, JiraLabels
from ymir.common.models import (
    POSTPONED_RESOLUTIONS,
    AlreadyFixedData,
    AssessedApplicabilityResult,
    AutoProcessingMode,
    BackportData,
    ClarificationNeededData,
    ConfidenceAssessment,
    ConsolidatedIssue,
    CVEEligibilityResult,
    DeliveryMode,
    NotAffectedData,
    NotDirectlyVulnerableData,
    PackageAutoProcessingConfig,
    PostponedData,
    RebaseData,
    RebuildData,
    Resolution,
    Task,
    TriageEligibility,
    TriageInputSchema,
    TriageOutputSchema,
)
from ymir.common.version_utils import extract_downstream_package, is_modular, parse_module_stream


@pytest.mark.asyncio
@pytest.mark.parametrize("level", [None, "low", "medium", "high"])
@pytest.mark.parametrize("dry_run", [False, True])
async def test_confidence_labels_replace_previous_rating(monkeypatch, level, dry_run):
    updates = []

    async def record_labels(**kwargs):
        updates.append(kwargs)

    monkeypatch.setattr(agent_tasks, "set_jira_labels", record_labels)
    assessment = ConfidenceAssessment(level=level, reason="Source evidence") if level else None
    await label_applicability_confidence("RHEL-1", assessment, dry_run=dry_run, user_triggered=False)
    if dry_run:
        assert updates == []
        return
    expected = f"ymir_applicability_confidence_{level}" if level else None
    assert len(updates) == 1
    assert updates[0]["jira_issue"] == "RHEL-1"
    assert updates[0]["labels_to_add"] == ([expected] if expected else [])
    assert set(updates[0]["labels_to_remove"]) == {
        JiraLabels.APPLICABILITY_CONFIDENCE_LOW.value,
        JiraLabels.APPLICABILITY_CONFIDENCE_MEDIUM.value,
        JiraLabels.APPLICABILITY_CONFIDENCE_HIGH.value,
    } - ({expected} if expected else set())
    assert updates[0]["critical"] is False


def test_confidence_labels_are_not_terminal():
    """A requeued sibling primary must still run with only a confidence label."""
    assert _terminal_ymir_labels([JiraLabels.APPLICABILITY_CONFIDENCE_HIGH.value]) == []
    assert _terminal_ymir_labels([JiraLabels.APPLICABILITY_CONFIDENCE_MEDIUM.value]) == []


def test_terminal_labels_still_block_duplicate_triage():
    labels = [
        JiraLabels.TRIAGED_REBASE.value,
        JiraLabels.APPLICABILITY_CONFIDENCE_HIGH.value,
    ]
    assert _terminal_ymir_labels(labels) == [JiraLabels.TRIAGED_REBASE.value]


def test_closed_mr_label_is_not_terminal():
    assert _terminal_ymir_labels([JiraLabels.MR_CLOSED.value]) == []


@pytest.mark.parametrize(
    "resolution",
    [
        Resolution.REBASE,
        Resolution.BACKPORT,
        Resolution.REBUILD,
        Resolution.NOT_AFFECTED,
        Resolution.POSTPONED_DEPENDENCY,
        Resolution.POSTPONED_Y_STREAM,
        Resolution.POSTPONED_NO_PATCH,
        Resolution.POSTPONED_PR_PENDING,
        Resolution.OPEN_ENDED_ANALYSIS,
        Resolution.CLARIFICATION_NEEDED,
    ],
)
def test_user_triggered_run_posts_normal_results(resolution):
    """A maintainer-triggered run gets a normal result comment."""
    assert _should_update_jira(resolution=resolution, user_triggered=True) is True


def test_triage_agent_exposes_authenticated_github_patch_tool(monkeypatch):
    captured = {}

    def reasoning_agent_factory(**kwargs):
        captured.update(kwargs)
        return flexmock()

    monkeypatch.setattr(t_agent, "ReasoningAgent", reasoning_agent_factory)
    monkeypatch.setattr(t_agent, "get_chat_model", lambda: None)
    monkeypatch.setattr(t_agent, "is_reasoning_enabled", lambda: False)
    monkeypatch.setattr(t_agent, "get_tool_call_checker_config", lambda: None)

    gateway_tools = [
        flexmock(name="get_patch_from_url"),
        flexmock(name="get_github_patch"),
        flexmock(name="get_github_pull_request"),
        flexmock(name="get_github_compare"),
    ]
    t_agent.create_triage_agent(gateway_tools)

    tool_names = {tool.name for tool in captured["tools"]}
    assert {
        "get_patch_from_url",
        "get_github_patch",
        "get_github_pull_request",
        "get_github_compare",
    } <= tool_names


@pytest.mark.parametrize(
    "resolution",
    [
        Resolution.REBASE,
        Resolution.BACKPORT,
        Resolution.REBUILD,
    ],
)
def test_non_user_triggered_skips_comment_when_mr_will_be_opened(resolution):
    """Without ymir_todo, runs do not comment when an MR will be opened —
    the MR itself is the user-visible artifact."""
    assert _should_update_jira(resolution=resolution, user_triggered=False) is False


def test_non_user_triggered_posts_manual_branch_creation_hold():
    """A manual branch hold must be visible even when the resolution would normally be silent."""
    assert (
        _should_update_jira(
            resolution=Resolution.REBASE,
            user_triggered=False,
            requires_manual_branch_creation=True,
        )
        is True
    )


@pytest.mark.parametrize(
    "resolution",
    [
        Resolution.NOT_AFFECTED,
        Resolution.POSTPONED_DEPENDENCY,
        Resolution.POSTPONED_Y_STREAM,
        Resolution.POSTPONED_NO_PATCH,
        Resolution.POSTPONED_PR_PENDING,
        Resolution.OPEN_ENDED_ANALYSIS,
        Resolution.CLARIFICATION_NEEDED,
    ],
)
def test_non_user_triggered_still_posts_when_no_mr_will_open(resolution):
    """Resolutions that do not produce an MR must still post a comment —
    otherwise the result is invisible to the requester."""
    assert _should_update_jira(resolution=resolution, user_triggered=False) is True


def test_error_deferred_to_terminal_retry_path():
    """ERROR is dispatched to retry() and commented once after retries are exhausted."""
    assert _should_update_jira(resolution=Resolution.ERROR, user_triggered=False) is False
    assert _should_update_jira(resolution=Resolution.ERROR, user_triggered=True) is False


def test_triage_only_run_posts_result_and_resume_instructions():
    """In triage-only mode no MR will be opened, so the result must be visible."""
    assert (
        _should_update_jira(
            resolution=Resolution.BACKPORT,
            user_triggered=False,
            triage_only=True,
        )
        is True
    )


@pytest.mark.parametrize(
    "resolution, expected_label",
    [
        (Resolution.BACKPORT, JiraLabels.TRIAGED_DEFERRED_BACKPORT),
        (Resolution.REBASE, JiraLabels.TRIAGED_DEFERRED_REBASE),
        (Resolution.REBUILD, JiraLabels.TRIAGED_DEFERRED_REBUILD),
        # Resolutions without a deferred variant keep their normal terminal label.
        (Resolution.NOT_AFFECTED, JiraLabels.TRIAGED_NOT_AFFECTED),
    ],
)
def test_resolution_label_uses_deferred_variant_in_triage_only_mode(resolution, expected_label):
    assert _resolution_label(resolution, triage_only=True) is expected_label


@pytest.mark.parametrize("resolution", [Resolution.BACKPORT, Resolution.REBASE, Resolution.REBUILD])
def test_resolution_label_unchanged_outside_triage_only_mode(resolution):
    assert _resolution_label(resolution, triage_only=False) is t_agent._RESOLUTION_TO_LABEL[resolution]


@pytest.mark.parametrize("resolution", [Resolution.BACKPORT, Resolution.REBASE, Resolution.REBUILD])
def test_defers_fix_for_fix_resolutions(resolution):
    assert _defers_fix(resolution, triage_only=True) is True


@pytest.mark.parametrize(
    "resolution", [Resolution.NOT_AFFECTED, Resolution.CLARIFICATION_NEEDED, Resolution.OPEN_ENDED_ANALYSIS]
)
def test_triage_only_does_not_advertise_ymir_todo_without_a_fix(resolution):
    """No fix was deferred, so telling the maintainer to add ymir_todo is wrong."""
    assert _defers_fix(resolution, triage_only=True) is False


def test_triage_only_never_holds_for_manual_branch_creation():
    """Triage-only runs stop after triage, so a missing branch must not hold them."""
    state = TriageState(
        jira_issue="RHEL-102",
        target_branch="rhel-9.6.0.z",
        target_branch_exists=False,
        automatic_branch_creation_disabled=True,
        triage_result=TriageOutputSchema(
            resolution=Resolution.REBASE,
            data=RebaseData(package="httpd", version="2.4.62", jira_issue="RHEL-102"),
        ),
    )

    assert state.hold_for_manual_branch_creation is True
    state.triage_only = True
    assert state.hold_for_manual_branch_creation is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "config_mode, user_triggered, triage_only_requested, expected",
    [
        # Automatic runs follow the package config.
        (AutoProcessingMode.TRIAGE_ONLY, False, False, True),
        (AutoProcessingMode.FULL, False, False, False),
        # ymir_todo forces the full pipeline, even for triage-only packages.
        (AutoProcessingMode.TRIAGE_ONLY, True, False, False),
        # ymir_todo_triage forces triage-only, even for full-mode packages.
        (AutoProcessingMode.FULL, True, True, True),
        (AutoProcessingMode.TRIAGE_ONLY, True, True, True),
    ],
)
async def test_auto_processing_precedence(
    monkeypatch, config_mode, user_triggered, triage_only_requested, expected
):
    """An explicit trigger overrides the package config; automatic runs follow it."""

    async def _fake_fetch(*_args, **_kwargs):
        return PackageAutoProcessingConfig(mode=config_mode)

    async def _fake_metadata(*_args, **_kwargs):
        return [], "New"

    monkeypatch.setattr(agent_tasks, "fetch_auto_processing_config", _fake_fetch)
    monkeypatch.setattr(agent_tasks, "get_jira_issue_metadata", _fake_metadata)

    state = TriageState(jira_issue="RHEL-99999")
    await _record_auto_processing_policy(state, "bash", [], user_triggered, triage_only_requested)

    assert state.triage_only is expected


@pytest.mark.asyncio
async def test_auto_processing_marker_forces_triage_only_on_automatic_run(monkeypatch):
    """The persisted per-issue marker keeps an automatic re-entry triage-only
    even when the package is configured for full processing."""

    async def _fake_fetch(*_args, **_kwargs):
        return PackageAutoProcessingConfig(mode=AutoProcessingMode.FULL)

    async def _fake_metadata(*_args, **_kwargs):
        return [JiraLabels.TRIAGE_ONLY.value], "New"

    monkeypatch.setattr(agent_tasks, "fetch_auto_processing_config", _fake_fetch)
    monkeypatch.setattr(agent_tasks, "get_jira_issue_metadata", _fake_metadata)

    state = TriageState(jira_issue="RHEL-99999")
    await _record_auto_processing_policy(state, "bash", [], user_triggered=False)

    assert state.triage_only is True


@pytest.mark.asyncio
async def test_auto_processing_marker_ignored_for_user_triggered_run(monkeypatch):
    """ymir_todo is the explicit full-pipeline request, so a leftover marker
    must not keep that run triage-only."""

    async def _fake_fetch(*_args, **_kwargs):
        return PackageAutoProcessingConfig(mode=AutoProcessingMode.TRIAGE_ONLY)

    async def _fake_metadata(*_args, **_kwargs):
        return [JiraLabels.TRIAGE_ONLY.value], "New"

    monkeypatch.setattr(agent_tasks, "fetch_auto_processing_config", _fake_fetch)
    monkeypatch.setattr(agent_tasks, "get_jira_issue_metadata", _fake_metadata)

    state = TriageState(jira_issue="RHEL-99999")
    await _record_auto_processing_policy(state, "bash", [], user_triggered=True)

    assert state.triage_only is False


@pytest.mark.asyncio
async def test_auto_processing_retries_when_marker_read_fails():
    """An unreadable marker must not fall back to the package config.

    The package may be configured for full processing, so guessing would start a
    fix for an issue whose triage-only marker could not be ruled out. The labels
    must be read strictly and the failure must reach the task retry path.
    """

    flexmock(agent_tasks).should_receive("fetch_auto_processing_config").never()
    flexmock(agent_tasks).should_receive("get_jira_issue_metadata").with_args(
        "RHEL-99999", raise_on_error=True
    ).and_raise(RuntimeError("Jira unavailable")).once()

    state = TriageState(jira_issue="RHEL-99999")
    with pytest.raises(RuntimeError, match="Jira unavailable"):
        await _record_auto_processing_policy(state, "bash", [], user_triggered=False)


@pytest.mark.asyncio
async def test_auto_processing_user_triggered_run_does_not_need_rules_repo(monkeypatch):
    """An explicit ymir_todo must still run while the rules repo is unavailable."""

    async def _failing_fetch(*_args, **_kwargs):
        raise RuntimeError("Failed to fetch maintainer rules (HTTP 500)")

    monkeypatch.setattr(agent_tasks, "fetch_auto_processing_config", _failing_fetch)

    state = TriageState(jira_issue="RHEL-99999")
    await _record_auto_processing_policy(state, "bash", [], user_triggered=True)

    assert state.triage_only is False


def _make_payload(issue: str = "RHEL-99999", user_triggered: bool = False) -> bytes:
    task = Task.from_issue(issue, user_triggered=user_triggered)
    return task.model_dump_json().encode()


@asynccontextmanager
async def _always_acquired_lock(*_args, **_kwargs):
    yield "test-lock-token"


@pytest.fixture
def _mock_env_vars_redis(monkeypatch):
    monkeypatch.setenv("COLLECTOR_ENDPOINT", "http://localhost:6006")
    monkeypatch.setenv("REDIS_URL", "redis://localhost")
    monkeypatch.setenv("MCP_GATEWAY_URL", "http://mcp-gateway:8000/sse")
    monkeypatch.setenv("DRY_RUN", "true")


@pytest.fixture
def _mock_env_vars(monkeypatch):
    monkeypatch.setenv("MCP_GATEWAY_URL", "http://localhost")
    monkeypatch.setenv("GIT_REPO_BASEPATH", "/tmp")


async def _async_noop(*_args, **_kwargs):
    pass


async def _capture_process_task(main_fn, redis_mock=None):
    """Run main() in queue mode, capture the process_task closure it registers."""
    captured = {}

    async def _mock_run_task_loop(_redis, _queues, process_fn, **_kw):
        captured["process_task"] = process_fn
        process_fn.poll_fn = _kw.get("poll_fn")

    @asynccontextmanager
    async def _mock_redis_client(*_args, **_kwargs):
        client = redis_mock or flexmock()
        if redis_mock is None:
            client.should_receive("lpush").replace_with(_async_noop)
            client.should_receive("incr").replace_with(_async_noop)
        yield client

    transaction = flexmock()
    transaction.should_receive("__enter__").and_return(None)
    transaction.should_receive("__exit__").and_return(False)

    span_processor = flexmock()
    span_processor.should_receive("start_transaction").and_return(transaction)

    flexmock(t_agent).should_receive("init_sentry")
    flexmock(t_agent).should_receive("configure_logging")
    flexmock(t_agent).should_receive("resolve_chat_model_override")
    flexmock(t_agent).should_receive("setup_observability").and_return(span_processor)
    flexmock(t_agent).should_receive("run_task_loop").replace_with(_mock_run_task_loop)
    flexmock(t_agent).should_receive("redis_client").replace_with(_mock_redis_client)

    await main_fn()

    return captured["process_task"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["Closed", "Done"])
async def test_process_task_skips_closed_issues(status, _mock_env_vars_redis):
    """Closed/Done issues are skipped without calling run_workflow."""

    async def _mock_jira_metadata(*_args, **_kwargs):
        return [], status

    flexmock(t_agent).should_receive("issue_lock").replace_with(_always_acquired_lock)
    flexmock(agent_tasks).should_receive("get_jira_issue_metadata").replace_with(_mock_jira_metadata)
    flexmock(t_agent).should_receive("run_workflow").never()

    process_task = await _capture_process_task(main)
    await process_task(_make_payload())


@pytest.mark.asyncio
async def test_process_task_skips_closed_user_triggered_with_cleanup(_mock_env_vars_redis):
    """User-triggered run on a closed issue removes both trigger labels and posts ack."""

    async def _mock_jira_metadata(*_args, **_kwargs):
        return ["ymir_todo"], "Closed"

    calls = []

    async def _mock_jira_labels(*_args, **_kwargs):
        calls.append((_args, _kwargs))

    flexmock(t_agent).should_receive("issue_lock").replace_with(_always_acquired_lock)
    flexmock(agent_tasks).should_receive("get_jira_issue_metadata").replace_with(_mock_jira_metadata)
    flexmock(t_agent).should_receive("run_workflow").never()
    flexmock(agent_tasks).should_receive("set_jira_labels").once().replace_with(_mock_jira_labels)
    flexmock(agent_tasks).should_receive("post_user_ack_once").once().replace_with(_async_noop)

    process_task = await _capture_process_task(main)
    await process_task(_make_payload(user_triggered=True))

    _, kwargs = calls[0]
    assert kwargs["labels_to_remove"] == [JiraLabels.TODO.value, JiraLabels.TODO_TRIAGE.value]
    assert kwargs["dry_run"] is True


@pytest.mark.asyncio
async def test_process_task_preserves_triage_only_marker_on_automatic_run(_mock_env_vars_redis):
    """The marker is persisted intent and must survive an automatic re-entry."""

    async def _mock_jira_metadata(*_args, **_kwargs):
        return [JiraLabels.TRIAGE_IN_PROGRESS.value, JiraLabels.TRIAGE_ONLY.value], "New"

    calls = []

    async def _mock_jira_labels(*_args, **kwargs):
        calls.append(kwargs)

    flexmock(t_agent).should_receive("issue_lock").replace_with(_always_acquired_lock)
    flexmock(agent_tasks).should_receive("get_jira_issue_metadata").replace_with(_mock_jira_metadata)
    flexmock(t_agent).should_receive("run_workflow").replace_with(_async_noop)
    flexmock(agent_tasks).should_receive("set_jira_labels").replace_with(_mock_jira_labels)
    flexmock(agent_tasks).should_receive("post_user_ack_once").replace_with(_async_noop)

    process_task = await _capture_process_task(main)
    await process_task(_make_payload())

    assert calls[0]["labels_to_add"] == [JiraLabels.TRIAGE_IN_PROGRESS.value]
    assert JiraLabels.TRIAGE_ONLY.value not in calls[0]["labels_to_remove"]


@pytest.mark.asyncio
async def test_process_task_drops_triage_only_marker_on_ymir_todo_run(_mock_env_vars_redis):
    """A user-triggered full run clears the persisted triage-only marker."""

    async def _mock_jira_metadata(*_args, **_kwargs):
        return [JiraLabels.TODO.value, JiraLabels.TRIAGE_ONLY.value], "New"

    calls = []

    async def _mock_jira_labels(*_args, **kwargs):
        calls.append(kwargs)

    flexmock(t_agent).should_receive("issue_lock").replace_with(_always_acquired_lock)
    flexmock(agent_tasks).should_receive("get_jira_issue_metadata").replace_with(_mock_jira_metadata)
    flexmock(t_agent).should_receive("run_workflow").replace_with(_async_noop)
    flexmock(agent_tasks).should_receive("set_jira_labels").replace_with(_mock_jira_labels)
    flexmock(agent_tasks).should_receive("post_user_ack_once").replace_with(_async_noop)

    process_task = await _capture_process_task(main)
    await process_task(_make_payload(user_triggered=True))

    assert JiraLabels.TRIAGE_ONLY.value in calls[0]["labels_to_remove"]


@pytest.mark.asyncio
async def test_process_task_proceeds_for_open_issues(_mock_env_vars_redis):
    """An open issue (e.g. New) is not blocked by the closed-issue check."""

    async def _mock_jira_metadata(*_args, **_kwargs):
        return [], "New"

    flexmock(t_agent).should_receive("issue_lock").replace_with(_always_acquired_lock)
    flexmock(agent_tasks).should_receive("get_jira_issue_metadata").replace_with(_mock_jira_metadata)
    flexmock(agent_tasks).should_receive("set_jira_labels").replace_with(_async_noop)
    flexmock(agent_tasks).should_receive("post_user_ack_once").replace_with(_async_noop)
    flexmock(t_agent).should_receive("run_workflow").once().replace_with(_async_noop)

    process_task = await _capture_process_task(main)
    await process_task(_make_payload())


# --- Modular detection tests ---


@pytest.mark.parametrize(
    "summary, downstream_component, expected",
    [
        ("postgresql:12/postgresql:PostgreSQL: Arbitrary code execution", "postgresql", True),
        ("postgresql:12.0/postgresql:PostgreSQL: some vulnerability", "postgresql", True),
        ("nodejs:18/nodejs:Node.js: buffer overflow", "nodejs", True),
        ("perl-DBD-MySQL:8.0/perl-DBD-MySQL:Fix for crash", "perl-DBD-MySQL", True),
        ("ruby:3.1-beta/ruby:Ruby: CVE fix", "ruby", True),
        ("python3.11:3.11/python3.11:Python: CVE fix", "python3.11", True),
        ("gcc-c++:10/gcc-c++:GCC: CVE fix", "gcc-c++", True),
        (
            "CVE-2026-32748 squid:4/squid: Squid: Denial of Service via crafted ICP traffic [rhel-8.10.z]",
            "squid",
            True,
        ),
        # Package after slash must match Downstream Component Name
        ("postgresql:12/postgresql:PostgreSQL: vuln", "nginx", False),
        ("postgresql:PostgreSQL: Arbitrary code execution", "postgresql", False),
        ("CVE-2025-9900 libtiff: Libtiff Write-What-Where [rhel-9.2.0.z]", "libtiff", False),
        ("some plain summary without colons", "nginx", False),
        ("postgresql:12/postgresql:vuln", None, False),
        ("", "postgresql", False),
        (None, "postgresql", False),
        ("postgresql:12/postgresql:vuln", "", False),
    ],
)
def test_is_modular(summary, downstream_component, expected):
    assert is_modular(summary, downstream_component) is expected


# --- Module summary parsing tests ---


@pytest.mark.parametrize(
    "summary, downstream_component, expected_module, expected_stream",
    [
        ("postgresql:12/postgresql:PostgreSQL: vuln", "postgresql", "postgresql", "12"),
        ("nodejs:18/nodejs:Node.js: issue", "nodejs", "nodejs", "18"),
        ("perl-DBD-MySQL:8.0/perl-DBD-MySQL:Fix", "perl-DBD-MySQL", "perl-DBD-MySQL", "8.0"),
        ("ruby:3.1-beta/ruby:Ruby: CVE", "ruby", "ruby", "3.1-beta"),
        ("python3.11:3.11/python3.11:Python: CVE", "python3.11", "python3.11", "3.11"),
        ("gcc-c++:10/gcc-c++:GCC: CVE", "gcc-c++", "gcc-c++", "10"),
        (
            "CVE-2026-32748 squid:4/squid: Squid: Denial of Service [rhel-8.10.z]",
            "squid",
            "squid",
            "4",
        ),
        # Component package differs from module name
        (
            "perl:5.32/perl-IO-Socket-SSL:Fix for crash",
            "perl-IO-Socket-SSL",
            "perl",
            "5.32",
        ),
    ],
)
def test_parse_module_summary(summary, downstream_component, expected_module, expected_stream):
    result = parse_module_stream(summary, downstream_component)
    assert result is not None
    module, stream = result
    assert module == expected_module
    assert stream == expected_stream


def test_parse_module_summary_non_modular():
    assert parse_module_stream("postgresql:PostgreSQL: vuln", "postgresql") is None


def test_parse_module_summary_package_mismatch():
    assert parse_module_stream("postgresql:12/postgresql:vuln", "nginx") is None


# --- Modular branch mapping tests ---


@pytest.mark.parametrize(
    "version, summary, downstream_component, expected_branch",
    [
        (
            "rhel-9.8",
            "postgresql:12/postgresql:PostgreSQL: vuln",
            "postgresql",
            "stream-postgresql-12-rhel-9.8.0",
        ),
        (
            "rhel-9.9",
            "postgresql:12/postgresql:PostgreSQL: vuln",
            "postgresql",
            "stream-postgresql-12-rhel-9.9.0",
        ),
        (
            "rhel-10.2",
            "nodejs:18/nodejs:Node.js: issue",
            "nodejs",
            "stream-nodejs-18-rhel-10.2.0",
        ),
        (
            "rhel-9.8.z",
            "postgresql:12/postgresql:PostgreSQL: vuln",
            "postgresql",
            "stream-postgresql-12-rhel-9.8.0",
        ),
        (
            "rhel-8.10.z",
            "CVE-2026-32748 squid:4/squid: Squid: Denial of Service [rhel-8.10.z]",
            "squid",
            "stream-squid-4-rhel-8.10.0",
        ),
    ],
)
def test_map_version_to_module_branch(version, summary, downstream_component, expected_branch):
    branch = _map_version_to_module_branch(version, summary, downstream_component)
    assert branch == expected_branch


def test_map_version_to_module_branch_invalid_version():
    branch = _map_version_to_module_branch("not-a-version", "postgresql:12/postgresql:vuln", "postgresql")
    assert branch is None


def test_map_version_to_module_branch_extracts_package_from_raw_field():
    """customfield_10669 stores module:stream/package; mapping needs the package."""
    raw = "postgresql:16/postgis"
    summary = "postgresql:16/postgis: PostGIS: vuln"
    assert _map_version_to_module_branch("rhel-9.8", summary, raw) is None
    package = extract_downstream_package(raw)
    assert _map_version_to_module_branch("rhel-9.8", summary, package) == "stream-postgresql-16-rhel-9.8.0"


# --- Modular target branch + namespace selection ---


def _modular_backport_data(
    fix_version: str = "rhel-8.10.z",
) -> BackportData:
    return BackportData(
        package="squid",
        patch_urls=["https://example.com/fix.patch"],
        justification="test",
        jira_issue="RHEL-160675",
        cve_id="CVE-2026-32748",
        fix_version=fix_version,
    )


_MODULAR_SUMMARY = "CVE-2026-32748 squid:4/squid: Squid: Denial of Service [rhel-8.10.z]"


def _cve_eligibility(*, needs_internal_fix: bool) -> CVEEligibilityResult:
    return CVEEligibilityResult(
        is_cve=True,
        eligibility=TriageEligibility.IMMEDIATELY,
        reason="test",
        needs_internal_fix=needs_internal_fix,
    )


async def _older_zstream_true(*_args, **_kwargs):
    return True


async def _older_zstream_false(*_args, **_kwargs):
    return False


@pytest.mark.asyncio
async def test_determine_target_branch_modular_internal_fix_no_ystream_uses_cs():
    """RHEL 8 has no Y-stream, so even CVEs needing internal fix go to centos-stream."""

    async def _mock_load_rhel_config(*_args, **_kwargs):
        return {
            "current_y_streams": {"9": "rhel-9.9", "10": "rhel-10.3"},
            "current_z_streams": {"8": "rhel-8.10.z", "9": "rhel-9.8.z", "10": "rhel-10.2.z"},
        }

    flexmock(t_agent).should_receive("is_older_zstream").replace_with(_older_zstream_false)
    flexmock(t_agent).should_receive("load_rhel_config").replace_with(_mock_load_rhel_config)

    branch, namespace = await determine_target_branch(
        _cve_eligibility(needs_internal_fix=True),
        _modular_backport_data(),
        jira_summary=_MODULAR_SUMMARY,
        downstream_component="squid",
    )
    assert branch == "stream-squid-4-rhel-8.10.0"
    assert namespace == "centos-stream"


@pytest.mark.asyncio
async def test_determine_target_branch_modular_internal_fix_with_ystream_uses_rhel():
    """RHEL 9 has a Y-stream, so CVEs needing internal fix go to rhel."""

    async def _mock_load_rhel_config(*_args, **_kwargs):
        return {"current_y_streams": {"9": "rhel-9.9", "10": "rhel-10.3"}}

    summary = "CVE-2026-32748 squid:4/squid: Squid: Denial of Service [rhel-9.8.z]"

    flexmock(t_agent).should_receive("is_older_zstream").replace_with(_older_zstream_false)
    flexmock(t_agent).should_receive("load_rhel_config").replace_with(_mock_load_rhel_config)

    branch, namespace = await determine_target_branch(
        _cve_eligibility(needs_internal_fix=True),
        _modular_backport_data(fix_version="rhel-9.8.z"),
        jira_summary=summary,
        downstream_component="squid",
    )
    assert branch == "stream-squid-4-rhel-9.8.0"
    assert namespace == "rhel"


@pytest.mark.asyncio
async def test_determine_target_branch_modular_cs_eligible_uses_centos_stream():
    flexmock(t_agent).should_receive("is_older_zstream").replace_with(_older_zstream_false)

    branch, namespace = await determine_target_branch(
        _cve_eligibility(needs_internal_fix=False),
        _modular_backport_data(),
        jira_summary=_MODULAR_SUMMARY,
        downstream_component="squid",
    )
    assert branch == "stream-squid-4-rhel-8.10.0"
    assert namespace == "centos-stream"


@pytest.mark.asyncio
async def test_determine_target_branch_modular_older_zstream_uses_rhel():
    flexmock(t_agent).should_receive("is_older_zstream").replace_with(_older_zstream_true)

    branch, namespace = await determine_target_branch(
        _cve_eligibility(needs_internal_fix=False),
        _modular_backport_data(fix_version="rhel-8.6.z"),
        jira_summary=_MODULAR_SUMMARY,
        downstream_component="squid",
    )
    assert branch == "stream-squid-4-rhel-8.6.0"
    assert namespace == "rhel"


@pytest.mark.asyncio
async def test_render_prompt_modular_rhel8_no_internal_fix():
    """RHEL 8 has no Y-stream, so render_prompt must NOT set needs_internal_fix
    for modular issues even when CVE eligibility says needs_internal_fix=True.
    Otherwise the prompt tells the LLM to clone from rhel namespace instead of
    centos-stream."""

    async def _mock_load_rhel_config(*_args, **_kwargs):
        return {
            "current_y_streams": {"9": "rhel-9.9", "10": "rhel-10.3"},
            "current_z_streams": {"8": "rhel-8.10.z", "9": "rhel-9.8.z", "10": "rhel-10.2.z"},
        }

    input_data = TriageInputSchema(issue="RHEL-999")
    summary = "CVE-2026-32748 squid:4/squid: Denial of Service [rhel-8.10.z]"

    flexmock(t_agent).should_receive("is_older_zstream").replace_with(_older_zstream_false)
    flexmock(t_agent).should_receive("load_rhel_config").replace_with(_mock_load_rhel_config)

    prompt = await render_prompt(
        input_data,
        fix_version="rhel-8.10.z",
        cve_eligibility_result=_cve_eligibility(needs_internal_fix=True),
        jira_summary=summary,
        downstream_component="squid",
    )
    assert "stream-squid-4-rhel-8.10.0" not in prompt
    assert "redhat/rhel/rpms" not in prompt


@pytest.mark.asyncio
async def test_render_prompt_modular_rhel9_has_internal_fix():
    """RHEL 9 has a Y-stream, so render_prompt SHOULD set needs_internal_fix
    for modular issues when CVE eligibility says needs_internal_fix=True."""

    async def _mock_load_rhel_config(*_args, **_kwargs):
        return {"current_y_streams": {"9": "rhel-9.9", "10": "rhel-10.3"}}

    input_data = TriageInputSchema(issue="RHEL-999")
    summary = "CVE-2026-32748 squid:4/squid: Denial of Service [rhel-9.8.z]"

    flexmock(t_agent).should_receive("is_older_zstream").replace_with(_older_zstream_false)
    flexmock(t_agent).should_receive("load_rhel_config").replace_with(_mock_load_rhel_config)

    prompt = await render_prompt(
        input_data,
        fix_version="rhel-9.8.z",
        cve_eligibility_result=_cve_eligibility(needs_internal_fix=True),
        jira_summary=summary,
        downstream_component="squid",
    )
    assert "stream-squid-4-rhel-9.8.0" in prompt


@pytest.mark.asyncio
async def test_render_prompt_includes_inherited_dependency_fix_version():
    """A Y-stream rebuild may accept a tracker for the previous minor's Z-stream."""

    async def _mock_load_rhel_config(*_args, **_kwargs):
        return {
            "current_y_streams": {"9": "rhel-9.10"},
            "current_z_streams": {"9": "rhel-9.9.z"},
        }

    flexmock(t_agent).should_receive("is_older_zstream").replace_with(_older_zstream_false)
    flexmock(t_agent).should_receive("load_rhel_config").replace_with(_mock_load_rhel_config)

    prompt = await render_prompt(TriageInputSchema(issue="RHEL-999"), fix_version="rhel-9.10")

    assert "a dependency issue with fixVersion rhel-9.9.z" in prompt


@pytest.mark.asyncio
async def test_determine_target_branch_non_modular_has_no_explicit_namespace():
    data = BackportData(
        package="nginx",
        patch_urls=["https://example.com/fix.patch"],
        justification="test",
        jira_issue="RHEL-1",
        cve_id="CVE-2026-1",
        fix_version="rhel-10.2.z",
    )

    async def _mock_version_to_branch(*_args, **_kwargs):
        return "rhel-10.2"

    flexmock(t_agent).should_receive("_map_version_to_branch").replace_with(_mock_version_to_branch)

    branch, namespace = await determine_target_branch(
        _cve_eligibility(needs_internal_fix=True),
        data,
        jira_summary="CVE-2026-1 nginx: something [rhel-10.2.z]",
        downstream_component="nginx",
    )
    assert branch == "rhel-10.2"
    assert namespace is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("branch", "available_branches", "expected"),
    [
        ("rhel-9.9.0", ["rhel-9.9.0"], True),
        ("rhel-10.3", [], False),
        ("c10s", ["rhel-10.3"], None),
    ],
)
async def test_record_target_branch_existence_only_checks_internal_zstreams(
    branch, available_branches, expected
):
    state = TriageState(jira_issue="RHEL-100", target_branch=branch)

    async def _mock_run_tool(*_args, **_kwargs):
        return available_branches

    flexmock(t_agent).should_receive("run_tool").replace_with(_mock_run_tool)

    await t_agent._record_target_branch_existence(state, "bash", [])

    assert state.target_branch_exists is expected


# --- Per-issue lock tests ---


@asynccontextmanager
async def _lock_already_held(*_args, **_kwargs):
    yield None


@pytest.mark.asyncio
async def test_process_task_drops_duplicate_when_locked(_mock_env_vars_redis):
    """When the per-issue lock is already held, process_task silently drops the task."""
    flexmock(t_agent).should_receive("issue_lock").replace_with(_lock_already_held)
    flexmock(agent_tasks).should_receive("get_jira_issue_metadata").never()
    flexmock(t_agent).should_receive("run_workflow").never()

    process_task = await _capture_process_task(main)
    await process_task(_make_payload())


@pytest.mark.asyncio
async def test_process_task_acquires_lock_and_proceeds(_mock_env_vars_redis):
    """When the lock is available, process_task proceeds to call run_workflow."""

    async def _mock_jira_metadata(*_args, **_kwargs):
        return [], "New"

    flexmock(t_agent).should_receive("issue_lock").replace_with(_always_acquired_lock)
    flexmock(agent_tasks).should_receive("get_jira_issue_metadata").replace_with(_mock_jira_metadata)
    flexmock(agent_tasks).should_receive("set_jira_labels").replace_with(_async_noop)
    flexmock(agent_tasks).should_receive("post_user_ack_once").replace_with(_async_noop)
    flexmock(t_agent).should_receive("run_workflow").once().replace_with(_async_noop)

    process_task = await _capture_process_task(main)
    await process_task(_make_payload())


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["ordinary", "transient", "wrapped_transient", "label_write"])
@pytest.mark.parametrize("attempts", [0, 1])
@pytest.mark.parametrize("priority", [False, True])
async def test_triage_retry_is_queued_after_issue_lock_release(
    _mock_env_vars_redis, monkeypatch, failure, attempts, priority
):
    monkeypatch.setenv("MAX_RETRIES", "3")
    events = []
    client = flexmock()

    async def _record_push(queue, payload):
        events.append(("push", queue, Task.model_validate_json(payload).attempts))

    @asynccontextmanager
    async def _record_lock(*_args, **_kwargs):
        events.append("lock_acquired")
        try:
            yield "test-lock-token"
        finally:
            events.append("lock_released")

    async def _mock_jira_metadata(*_args, **_kwargs):
        return [], "New"

    async def _failed_workflow(*_args, **_kwargs):
        if failure != "ordinary":
            error = TransientInfrastructureError("Brew unavailable")
            if failure == "wrapped_transient":
                raise t_agent.FrameworkError("workflow failed", cause=error)
            raise error
        raise RuntimeError("triage failed")

    async def _record_schedule(redis, delayed_key, payload, delay_seconds):
        delayed_task = Task.model_validate_json(payload)
        events.append(
            ("schedule", delayed_key, delayed_task.attempts, delayed_task.user_triggered, delay_seconds)
        )

    async def _set_labels(**kwargs):
        if failure == "label_write":
            raise ConnectionError("Jira unavailable")

    client.should_receive("lpush").replace_with(_record_push)
    flexmock(t_agent).should_receive("issue_lock").replace_with(_record_lock)
    flexmock(agent_tasks).should_receive("get_jira_issue_metadata").replace_with(_mock_jira_metadata)
    flexmock(agent_tasks).should_receive("set_jira_labels").replace_with(_set_labels)
    flexmock(agent_tasks).should_receive("post_user_ack_once").replace_with(_async_noop)
    flexmock(t_agent).should_receive("run_workflow").replace_with(_failed_workflow)
    flexmock(t_agent.asyncio).should_receive("sleep").never()
    flexmock(t_agent).should_receive("schedule_task").replace_with(_record_schedule)

    process_task = await _capture_process_task(main, client)
    task = Task.from_issue("RHEL-99999", user_triggered=priority)
    task.attempts = attempts
    await process_task(task.model_dump_json().encode())

    queue = "triage_queue_todo" if priority else "triage_queue"
    expected = ["lock_acquired", "lock_released"]
    if failure == "ordinary":
        expected.append(("push", queue, attempts + 1))
    else:
        delay = 60 if failure == "label_write" else 60 * (attempts + 1)
        expected.append(("schedule", "triage_queue_delayed", attempts + 1, priority, delay))
    assert events == expected


@pytest.mark.asyncio
async def test_triage_terminal_error_clears_manual_branch_hold(_mock_env_vars_redis, monkeypatch):
    monkeypatch.setenv("MAX_RETRIES", "1")
    labels = []
    client = flexmock()

    async def _mock_jira_metadata(*_args, **_kwargs):
        return [], "New"

    async def _record_labels(**kwargs):
        labels.append(kwargs)

    async def _failed_workflow(*_args, **_kwargs):
        raise RuntimeError("triage failed")

    async def _next_error_id(*_args, **_kwargs):
        return 1

    client.should_receive("incr").replace_with(_next_error_id)
    client.should_receive("lpush").replace_with(_async_noop)
    flexmock(t_agent).should_receive("issue_lock").replace_with(_always_acquired_lock)
    flexmock(agent_tasks).should_receive("get_jira_issue_metadata").replace_with(_mock_jira_metadata)
    flexmock(agent_tasks).should_receive("set_jira_labels").replace_with(_record_labels)
    flexmock(agent_tasks).should_receive("post_user_ack_once").replace_with(_async_noop)
    flexmock(t_agent).should_receive("run_workflow").replace_with(_failed_workflow)

    process_task = await _capture_process_task(main, client)
    await process_task(_make_payload())

    assert labels[-1]["labels_to_add"] == [JiraLabels.TRIAGE_ERRORED.value]
    assert JiraLabels.MANUAL_BRANCH_NEEDED.value in labels[-1]["labels_to_remove"]


@pytest.mark.asyncio
async def test_held_primary_is_not_labeled_twice(_mock_env_vars_redis, monkeypatch):
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setenv("TRIAGE_ENQUEUE_REPRODUCER", "false")
    state = TriageState(
        jira_issue="RHEL-99999",
        target_branch="rhel-10.3",
        target_branch_exists=False,
        automatic_branch_creation_disabled=True,
        triage_result=TriageOutputSchema(
            resolution=Resolution.BACKPORT,
            data=BackportData(
                package="bash", jira_issue="RHEL-99999", patch_urls=[], justification="Test hold"
            ),
        ),
    )
    labels = []

    async def _record_labels(**kwargs):
        labels.append(kwargs)

    async def _mock_jira_metadata(*_args, **_kwargs):
        return [], "New"

    async def _mock_workflow(*_args, **_kwargs):
        return state

    flexmock(t_agent).should_receive("issue_lock").replace_with(_always_acquired_lock)
    flexmock(agent_tasks).should_receive("get_jira_issue_metadata").replace_with(_mock_jira_metadata)
    flexmock(agent_tasks).should_receive("set_jira_labels").replace_with(_record_labels)
    flexmock(agent_tasks).should_receive("post_user_ack_once").replace_with(_async_noop)
    flexmock(t_agent).should_receive("run_workflow").replace_with(_mock_workflow)

    process_task = await _capture_process_task(main)
    await process_task(_make_payload())

    assert len(labels) == 1
    assert labels[0]["labels_to_add"] == [JiraLabels.TRIAGE_IN_PROGRESS.value]


def test_build_reproducer_input_from_backport():
    state = TriageState(
        jira_issue="RHEL-100",
        target_branch="c10s",
        triage_result=TriageOutputSchema(
            resolution=Resolution.BACKPORT,
            data=BackportData(
                package="bind",
                patch_urls=["https://example.com/a.patch"],
                justification="fixes overflow",
                triage_summary="Looked at upstream commit.",
                jira_issue="RHEL-100",
                cve_id="CVE-2025-1",
                fix_version="rhel-10.1",
            ),
        ),
    )
    payload = _build_reproducer_input(state)
    assert payload is not None
    assert payload.package == "bind"
    assert payload.cve_id == "CVE-2025-1"
    assert payload.patch_urls == ["https://example.com/a.patch"]
    assert payload.triage_summary == "Looked at upstream commit."
    assert payload.target_branch == "c10s"


def test_build_reproducer_input_from_rebase_and_rebuild():
    rebase_state = TriageState(
        jira_issue="RHEL-101",
        target_branch="c9s",
        triage_result=TriageOutputSchema(
            resolution=Resolution.REBASE,
            data=RebaseData(
                package="httpd",
                version="2.4.62",
                jira_issue="RHEL-101",
                cve_id="CVE-2025-2",
                fix_version="rhel-9.6",
            ),
        ),
    )
    rebuild_state = TriageState(
        jira_issue="RHEL-102",
        target_branch="c10s",
        triage_result=TriageOutputSchema(
            resolution=Resolution.REBUILD,
            data=RebuildData(
                package="podman",
                jira_issue="RHEL-102",
                cve_id="CVE-2025-3",
                fix_version="rhel-10.1",
            ),
        ),
    )
    assert _build_reproducer_input(rebase_state).package == "httpd"
    assert _build_reproducer_input(rebuild_state).package == "podman"


def test_build_reproducer_input_from_not_affected_includes_explanation():
    state = TriageState(
        jira_issue="RHEL-103",
        target_branch="c10s",
        triage_result=TriageOutputSchema(
            resolution=Resolution.NOT_AFFECTED,
            data=NotAffectedData(
                justification_category="Vulnerable Code not Present",
                explanation="Function parse_header is not in this build.",
                jira_issue="RHEL-103",
                package="libfoo",
                cve_id="CVE-2025-4",
                fix_version="rhel-10.1",
                triage_summary="Checked sources.",
            ),
        ),
    )
    payload = _build_reproducer_input(state)
    assert payload is not None
    assert payload.package == "libfoo"
    assert "not-affected" in payload.triage_summary
    assert "Vulnerable Code not Present" in payload.triage_summary
    assert "Function parse_header" in payload.triage_summary


def test_build_reproducer_input_skips_without_package():
    state = TriageState(
        jira_issue="RHEL-104",
        triage_result=TriageOutputSchema(
            resolution=Resolution.NOT_AFFECTED,
            data=NotAffectedData(
                explanation="no package",
                jira_issue="RHEL-104",
            ),
        ),
    )
    assert _build_reproducer_input(state) is None


def test_build_reproducer_input_skips_postponed():
    """Helper itself does not filter resolution; enqueue gate does. Still builds if package set."""
    state = TriageState(
        jira_issue="RHEL-105",
        triage_result=TriageOutputSchema(
            resolution=Resolution.POSTPONED_DEPENDENCY,
            data=PostponedData(
                summary="waiting",
                pending_issues=["RHEL-1"],
                jira_issue="RHEL-105",
                package="golang",
            ),
        ),
    )
    # Builder returns a payload when package exists; eligibility is checked by enqueue.
    assert _build_reproducer_input(state).package == "golang"


# --- Eligibility → resolution mapping regression tests ---


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario",
    [
        "ready",
        "direct",
        "sibling",
        "waiting",
        "consolidated",
        "comment_error",
        "lock_demotes",
        "lock_busy",
    ],
)
@pytest.mark.parametrize(
    ("initial_resolution", "is_affected", "in_buildroot", "expected_resolution", "expect_hold"),
    [
        (Resolution.BACKPORT, True, True, Resolution.BACKPORT, True),
        (Resolution.REBASE, True, True, Resolution.REBASE, True),
        (Resolution.REBUILD, True, True, Resolution.REBUILD, True),
        (Resolution.REBUILD, False, True, Resolution.NOT_AFFECTED, False),
        (Resolution.REBUILD, True, False, Resolution.POSTPONED_DEPENDENCY, False),
    ],
)
@pytest.mark.parametrize("prep_ok", [False, True])
@pytest.mark.parametrize("dry_run", [False, True])
async def test_branch_creation_notice_uses_final_resolution(
    scenario,
    initial_resolution,
    is_affected,
    in_buildroot,
    expected_resolution,
    expect_hold,
    _mock_env_vars,
    monkeypatch,
    tmp_path,
    prep_ok,
    dry_run,
):
    """Applicability and buildroot decisions can supersede the manual branch hold."""
    monkeypatch.setenv("GIT_REPO_BASEPATH", str(tmp_path))
    common_data = {
        "package": "bash",
        "jira_issue": "RHEL-99999",
        "cve_id": "CVE-2025-1234",
        "fix_version": "rhel-10.3.z",
    }
    if initial_resolution == Resolution.BACKPORT:
        data = BackportData(**common_data, patch_urls=[], justification="Apply upstream fix")
    elif initial_resolution == Resolution.REBASE:
        data = RebaseData(**common_data, version="5.3")
    else:
        data = RebuildData(**common_data, dependency_issue="RHEL-1", dependency_component="openssl")
    output = TriageOutputSchema(resolution=initial_resolution, data=data)
    eligibility = CVEEligibilityResult(
        is_cve=True, eligibility=TriageEligibility.IMMEDIATELY, reason="Eligible"
    )
    applicability = AssessedApplicabilityResult(
        is_affected=is_affected,
        explanation="Source analysis result",
        confidence=ConfidenceAssessment(
            level="high",
            reason=(
                "Inspected target source and build paths"
                if prep_ok
                else "Inspected Source0; downstream patches were not applied and remain a limitation"
            ),
        ),
    )

    @asynccontextmanager
    async def _mock_mcp_tools(*_args, **_kwargs):
        yield []

    async def _mock_run_tool(name, **kwargs):
        if name == "check_cve_triage_eligibility":
            return eligibility.model_dump()
        if name == "verify_issue_author":
            return True
        if name == "get_internal_rhel_branches":
            return []
        if name == "get_jira_details":
            fields = {FIXED_IN_BUILD_CUSTOM_FIELD: "openssl-3.0-1.el10"}
            if scenario == "sibling":
                fields["comment"] = {
                    "comments": [{"body": "Queued for triage as potential sibling of RHEL-100"}]
                }
            return {"fields": fields}
        if name == "search_jira_issues":
            # Mock Jira search for dependency build verification.
            # Return empty list to indicate no builds found (so package needs rebuild)
            return []
        raise AssertionError(f"Unexpected tool: {name}")

    async def _mock_rules(name, **kwargs):
        assert name == "get_maintainer_rules"
        assert kwargs["file_path"] == "ymir.yaml"
        return "branch_creation:\n  automatic: false\n"

    def _async_return(value):
        async def _return(*_args, **_kwargs):
            return value

        return _return

    triage_agent = flexmock()
    triage_agent.should_receive("run").replace_with(
        _async_return(flexmock(last_message=flexmock(text=output.model_dump_json())))
    )
    applicability_agent = flexmock()
    applicability_agent.should_receive("run").replace_with(
        _async_return(flexmock(last_message=flexmock(text=applicability.model_dump_json())))
    )
    flexmock(t_agent).should_receive("mcp_tools").replace_with(_mock_mcp_tools)
    monkeypatch.setattr(agent_tasks, "mcp_tools", _mock_mcp_tools)
    flexmock(t_agent).should_receive("run_tool").replace_with(_mock_run_tool)
    flexmock(agent_tasks).should_receive("run_tool").replace_with(_mock_rules)
    monkeypatch.setattr(
        t_agent,
        "resolve_brew_build",
        _async_return(BrewBuild({"name": "openssl", "epoch": 0, "version": "3.0", "release": "1.el10"})),
    )

    async def _verify_rebuild(request):
        return VerificationOutcome(VerificationVerdict.REBUILD_NEEDED, request.fixed_dependency)

    monkeypatch.setattr(t_agent, "verify_package_built_with_fixed_dependency", _verify_rebuild)
    monkeypatch.setattr(t_agent, "get_mock_local_tool_env", lambda *_: None)
    monkeypatch.setattr(t_agent, "get_agent_execution_config", dict)
    monkeypatch.setattr(t_agent, "render_template", lambda *_: "output format")
    monkeypatch.setattr(t_agent, "render_prompt", _async_return("triage prompt"))
    monkeypatch.setattr(t_agent, "load_rhel_config", _async_return({}))
    monkeypatch.setattr(t_agent, "determine_target_branch", _async_return(("rhel-10.3", None)))
    monkeypatch.setattr(t_agent, "is_older_zstream", _async_return(False))
    monkeypatch.setattr(
        agent_tasks, "clone_and_prep_sources", _async_return((tmp_path, tmp_path, prep_ok, None))
    )
    monkeypatch.setattr(t_agent, "create_applicability_agent", lambda *_: applicability_agent)
    monkeypatch.setattr(t_agent, "check_build_in_buildroot", _async_return(in_buildroot))
    siblings = [ConsolidatedIssue(issue_key="RHEL-200")] if scenario == "consolidated" else []
    monkeypatch.setattr(t_agent, "find_rebuild_siblings", _async_return((siblings, None)))
    monkeypatch.setattr(agent_tasks, "get_jira_issue_metadata", _async_return(([], "New")))
    monkeypatch.setattr(
        t_agent, "queue_siblings_for_triage", _async_return(2 if scenario == "waiting" else 0)
    )

    # The cluster lock serializes the primary decision; in tests it is always
    # acquired (or busy for the fail-open scenario) and never touches Redis.
    monkeypatch.setenv("REDIS_URL", "redis://localhost")

    @asynccontextmanager
    async def _fake_redis(*_args, **_kwargs):
        yield None

    @asynccontextmanager
    async def _fake_cluster_lock(*_args, **_kwargs):
        yield scenario != "lock_busy"

    monkeypatch.setattr(t_agent, "redis_client", _fake_redis)
    monkeypatch.setattr(t_agent, "waiting_issue_lock", _fake_cluster_lock)
    if scenario in ("lock_demotes", "lock_busy"):
        # First check: not a sibling. Re-check under the cluster lock: another
        # primary has marked this issue as its sibling in the meantime.
        sibling_checks = []

        async def _flip_sibling(*_args, **_kwargs):
            sibling_checks.append(1)
            return len(sibling_checks) > 1

        monkeypatch.setattr(t_agent, "_is_rebase_sibling", _flip_sibling)
    labels = []
    comments = []

    async def _record_labels(**kwargs):
        labels.append(kwargs)

    async def _record_comment(**kwargs):
        comments.append(kwargs)
        if scenario == "comment_error" and expect_hold:
            raise RuntimeError("Jira comments unavailable")

    monkeypatch.setattr(agent_tasks, "set_jira_labels", _record_labels)
    monkeypatch.setattr(agent_tasks, "comment_in_jira", _record_comment)

    state = await run_workflow(
        "RHEL-99999",
        dry_run=dry_run,
        triage_agent_factory=lambda *_: triage_agent,
        auto_chain=scenario != "direct",
    )

    assert state.automatic_branch_creation_disabled is True
    assert state.triage_result.resolution == expected_resolution
    assert state.triage_result.confidence == applicability.confidence
    if dry_run:
        assert not labels
        assert not comments
        return
    confidence_updates = [
        call
        for call in labels
        if JiraLabels.APPLICABILITY_CONFIDENCE_HIGH.value in call.get("labels_to_add", [])
    ]
    assert len(confidence_updates) == 1
    assert set(confidence_updates[0]["labels_to_remove"]) == {
        JiraLabels.APPLICABILITY_CONFIDENCE_LOW.value,
        JiraLabels.APPLICABILITY_CONFIDENCE_MEDIUM.value,
    }
    labels = [call for call in labels if call not in confidence_updates]
    if initial_resolution == Resolution.REBASE and scenario in ("sibling", "waiting", "lock_demotes"):
        assert not state.hold_for_manual_branch_creation
        assert not labels
        assert not comments
        return
    held_issues = {"RHEL-99999"} if expect_hold else set()
    if expect_hold and scenario == "consolidated" and initial_resolution == Resolution.REBUILD:
        held_issues.add("RHEL-200")
    assert {call["jira_issue"] for call in labels} == held_issues
    for call in labels:
        assert JiraLabels.MANUAL_BRANCH_NEEDED.value in call["labels_to_add"]
        assert call["critical"] is True
    assert len(comments) == (len(held_issues) or 1)
    text = comments[-1]["comment_text"]
    assert ("Automatic branch creation is disabled" in text) is expect_hold
    assert ("create the branch manually" in text) is expect_hold
    if expect_hold:
        assert all("label to RHEL-99999" in call["comment_text"] for call in comments)


@pytest.mark.asyncio
async def test_pending_dependencies_maps_to_postponed_y_stream(_mock_env_vars):
    """PENDING_DEPENDENCIES eligibility must produce POSTPONED_Y_STREAM, not
    POSTPONED_DEPENDENCY.  The former is swept by YStreamSweep; the latter by
    DependencySweep (rebuild waiting for a component's fixed build).  Mixing
    them up silently deadlocks one of the two sweep paths."""
    pending_issues = ["RHEL-99998"]
    eligibility_result = CVEEligibilityResult(
        is_cve=True,
        eligibility=TriageEligibility.PENDING_DEPENDENCIES,
        reason="Waiting for Z-stream clones to ship",
        pending_zstream_issues=pending_issues,
    )

    @asynccontextmanager
    async def _mock_mcp_tools(*_args, **_kwargs):
        yield []

    async def _mock_run_tool(*_args, **_kwargs):
        return eligibility_result.model_dump()

    flexmock(t_agent).should_receive("mcp_tools").replace_with(_mock_mcp_tools)
    flexmock(t_agent).should_receive("run_tool").replace_with(_mock_run_tool)
    flexmock(t_agent).should_receive("get_mock_local_tool_env").and_return(None)

    state = await run_workflow(
        "RHEL-99999",
        dry_run=True,
        triage_agent_factory=lambda *_args, **_kwargs: flexmock(),
    )

    assert state.triage_result.resolution == Resolution.POSTPONED_Y_STREAM
    assert state.triage_result.data.pending_issues == pending_issues


@pytest.mark.asyncio
async def test_pr_pending_without_blocker_reference_raises(_mock_env_vars):
    """A postponed_pr_pending resolution with no blocker_references URL is not
    sweepable (PRPendingSweep has no MR/PR to poll), so run_triage_analysis must
    raise rather than silently produce a permanently-stuck issue. The raise is
    caught by the workflow's outer handler and routed through retry()."""
    eligibility_result = CVEEligibilityResult(
        is_cve=True,
        eligibility=TriageEligibility.IMMEDIATELY,
        reason="Eligible for immediate triage",
    )

    # LLM output: postponed_pr_pending but blocker_references omitted.
    llm_json = (
        '{"resolution": "postponed_pr_pending", "data": {'
        '"summary": "Fix pending in upstream MR; waiting for merge", '
        '"pending_issues": ["RHEL-1"], "jira_issue": "RHEL-99999"}}'
    )

    async def _mock_agent_run(*_args, **_kwargs):
        return flexmock(last_message=flexmock(text=llm_json))

    def _mock_factory(*_args, **_kwargs):
        return agent

    @asynccontextmanager
    async def _mock_mcp_tools(*_args, **_kwargs):
        yield []

    async def _mock_run_tool(*_args, **_kwargs):
        return eligibility_result.model_dump()

    async def _mock_prompt(*_args, **_kwargs):
        return "prompt"

    agent = flexmock()
    agent.should_receive("run").replace_with(_mock_agent_run)
    flexmock(t_agent).should_receive("mcp_tools").replace_with(_mock_mcp_tools)
    flexmock(t_agent).should_receive("run_tool").replace_with(_mock_run_tool)
    flexmock(t_agent).should_receive("get_mock_local_tool_env").and_return(None)
    flexmock(t_agent).should_receive("render_template").and_return("output format")
    flexmock(t_agent).should_receive("get_agent_execution_config").and_return({})
    flexmock(t_agent).should_receive("render_prompt").replace_with(_mock_prompt)

    with pytest.raises(Exception) as excinfo:
        await run_workflow(
            "RHEL-99999",
            dry_run=True,
            triage_agent_factory=_mock_factory,
        )

    # The beeai Workflow wraps a node's exception in a FrameworkError, chaining
    # the original via __cause__. The outer handler in _process_triage_locked
    # catches it (except Exception) and routes to retry(); here we assert the
    # guard's ValueError is what propagated.
    chain = []
    err = excinfo.value
    while err is not None:
        chain.append(err)
        err = err.__cause__
    assert any(isinstance(e, ValueError) and "postponed_pr_pending" in str(e) for e in chain), (
        f"expected a chained ValueError about postponed_pr_pending, got: {chain!r}"
    )


def _adf_paragraph(*text_nodes: dict) -> dict:
    return {"type": "paragraph", "content": list(text_nodes)}


def _adf_ymir_postponed_body(resolution: Resolution, summary: str = "no upstream fix yet") -> dict:
    """Build an ADF comment body as Jira REST v3 (get_jira_details) returns it.

    Crucially this drops the ``*bold*`` wiki markup the agent posts: the
    ``*Resolution*`` label becomes a strong-marked text node ("Resolution",
    no asterisks) and the value lands in a separate text node. This is what
    ``extract_text_from_adf`` actually sees in production, so the guard must
    match on the marker + snake_case value token, not the rendered
    ``*Resolution*:`` string.
    """
    return {
        "type": "doc",
        "version": 1,
        "content": [
            _adf_paragraph({"type": "text", "text": "Output from Ymir Triage Agent: "}),
            _adf_paragraph(
                {"type": "text", "text": "Resolution", "marks": [{"type": "strong"}]},
                {"type": "text", "text": f": {resolution.value}"},
            ),
            _adf_paragraph(
                {"type": "text", "text": "Summary", "marks": [{"type": "strong"}]},
                {"type": "text", "text": f": {summary}"},
            ),
        ],
    }


def _details_with_comments(*bodies) -> dict:
    """Wrap comment bodies (ADF dicts or plain strings) in the get_jira_details shape."""
    return {"fields": {"comment": {"comments": [{"body": b} for b in bodies]}}}


@pytest.mark.asyncio
async def test_postponed_comment_exists_true_same_resolution():
    """Returns True when a prior Ymir ADF comment records the same resolution."""

    async def _mock_run_tool(*_args, **_kwargs):
        return _details_with_comments(
            "some unrelated human comment",
            _adf_ymir_postponed_body(Resolution.POSTPONED_NO_PATCH),
        )

    flexmock(t_agent).should_receive("run_tool").replace_with(_mock_run_tool)

    assert await _postponed_comment_exists("RHEL-99999", Resolution.POSTPONED_NO_PATCH, []) is True


@pytest.mark.asyncio
async def test_postponed_comment_exists_false_different_resolution():
    """A prior Ymir comment for a DIFFERENT resolution does not suppress."""

    async def _mock_run_tool(*_args, **_kwargs):
        return _details_with_comments(_adf_ymir_postponed_body(Resolution.POSTPONED_PR_PENDING))

    flexmock(t_agent).should_receive("run_tool").replace_with(_mock_run_tool)

    assert await _postponed_comment_exists("RHEL-99999", Resolution.POSTPONED_NO_PATCH, []) is False


@pytest.mark.asyncio
async def test_postponed_comment_exists_false_without_marker():
    """The resolution value without the Ymir marker (e.g. a human quote) is ignored."""

    async def _mock_run_tool(*_args, **_kwargs):
        return _details_with_comments(
            {
                "type": "doc",
                "version": 1,
                "content": [
                    _adf_paragraph(
                        {"type": "text", "text": "I think this should be postponed_no_patch, agreed?"}
                    )
                ],
            }
        )

    flexmock(t_agent).should_receive("run_tool").replace_with(_mock_run_tool)

    assert await _postponed_comment_exists("RHEL-99999", Resolution.POSTPONED_NO_PATCH, []) is False


@pytest.mark.asyncio
async def test_postponed_comment_exists_false_no_comments():
    """No comments at all -> nothing to deduplicate against."""

    async def _mock_run_tool(*_args, **_kwargs):
        return _details_with_comments()

    flexmock(t_agent).should_receive("run_tool").replace_with(_mock_run_tool)

    assert await _postponed_comment_exists("RHEL-99999", Resolution.POSTPONED_NO_PATCH, []) is False


def test_ymir_comment_marker_triage():
    """The shared marker template renders the exact string the sweep matches."""
    assert YMIR_COMMENT_MARKER.substitute(AGENT_TYPE="Triage") == "Output from Ymir Triage Agent"


def test_jira_comment_template_output_unchanged():
    """Rebuilding JIRA_COMMENT_TEMPLATE from the shared marker keeps output identical."""
    rendered = JIRA_COMMENT_TEMPLATE.substitute(AGENT_TYPE="Triage", JIRA_COMMENT="hello")
    assert rendered.startswith("Output from Ymir Triage Agent: \n\nhello\n\n")


_CVE_SUMMARY = "CVE-2026-115905 keylime-agent-rust: zip: parser differential [rhel-10.4]"


def _backport_answer(**data_overrides) -> dict:
    """Backport answer shaped like the one in trace aceb8197 (RHEL-300091)."""
    data = {
        "package": "keylime-agent-rust",
        "patch_urls": [
            "https://github.com/zip-rs/zip2/commit/8068ab480ccf8daa7411424e365fcdbe6d09443e.patch"
        ],
        "justification": "Adds LFH/CDFH header consistency validation.",
        "triage_summary": "Vendored zip 0.6.6 needs a patch.",
    }
    data.update(data_overrides)
    return {"resolution": "backport", "data": data}


def test_validate_triage_output_fills_fields_known_to_workflow():
    normalized = validate_triage_output(
        json.dumps(_backport_answer()),
        jira_issue="RHEL-300091",
        fix_version="rhel-10.4",
        jira_summary=_CVE_SUMMARY,
    )

    output = TriageOutputSchema.model_validate_json(normalized)
    assert output.resolution == Resolution.BACKPORT
    assert isinstance(output.data, BackportData)
    assert output.data.jira_issue == "RHEL-300091"
    assert output.data.fix_version == "rhel-10.4"
    assert output.data.cve_id == "CVE-2026-115905"


def test_validate_triage_output_keeps_values_from_model():
    answer = _backport_answer(jira_issue="RHEL-1", fix_version="rhel-10.3", cve_id="CVE-2026-1 CVE-2026-2")

    normalized = validate_triage_output(
        json.dumps(answer), jira_issue="RHEL-300091", fix_version="rhel-10.4", jira_summary=_CVE_SUMMARY
    )

    data = json.loads(normalized)["data"]
    assert data["jira_issue"] == "RHEL-1"
    assert data["fix_version"] == "rhel-10.3"
    assert data["cve_id"] == "CVE-2026-1 CVE-2026-2"


def test_validate_triage_output_only_fills_fields_the_resolution_has():
    answer = {"resolution": "error", "data": {"details": "Package not found."}}

    normalized = validate_triage_output(
        json.dumps(answer), jira_issue="RHEL-1", fix_version="rhel-10.4", jira_summary=_CVE_SUMMARY
    )

    assert json.loads(normalized)["data"] == {"details": "Package not found.", "jira_issue": "RHEL-1"}


def test_validate_triage_output_no_cve_in_summary():
    normalized = validate_triage_output(
        json.dumps(_backport_answer()), jira_issue="RHEL-1", jira_summary="Fix crash in foo"
    )

    data = json.loads(normalized)["data"]
    assert "cve_id" not in data
    assert "fix_version" not in data


def test_validate_triage_output_reports_missing_field_for_chosen_resolution():
    answer = _backport_answer()
    del answer["data"]["patch_urls"]

    with pytest.raises(ValueError) as excinfo:
        validate_triage_output(json.dumps(answer), jira_issue="RHEL-1")

    message = str(excinfo.value)
    assert "'backport'" in message
    assert "data.patch_urls: Field required" in message
    # Only the chosen resolution's schema is reported, not every union member.
    assert "RebaseData" not in message


@pytest.mark.parametrize(
    "text, expected",
    [
        ("not json", "not valid JSON"),
        ("[1, 2]", "must be a JSON object"),
        ('{"resolution": "fix-it", "data": {}}', "Unknown resolution 'fix-it'"),
        ('{"resolution": "backport", "data": "{\\"package\\": \\"x\\"}"}', "`data` must be a JSON object"),
    ],
)
def test_validate_triage_output_rejects_malformed_answers(text, expected):
    with pytest.raises(ValueError, match=expected):
        validate_triage_output(text, jira_issue="RHEL-1")


def test_validate_triage_output_rejects_model_selected_already_fixed():
    answer = {
        "resolution": "already-fixed",
        "data": {
            "explanation": "Build foo-1.0-2.el9 already contains the fix.",
            "package": "foo",
            "package_nvr": "foo-1.0-2.el9",
            "package_issue_key": "RHEL-2",
            "target_version": "1.0",
        },
    }

    with pytest.raises(ValueError, match="internal verified outcome"):
        validate_triage_output(json.dumps(answer), jira_issue="RHEL-1")


def test_rebase_existing_build_evidence_converts_to_internal_already_fixed():
    answer = {
        "resolution": "rebase",
        "data": {
            "package": "foo",
            "version": "1.0",
            "jira_issue": "RHEL-1",
            "existing_build_nvr": "foo-1.0-2.el9",
            "existing_build_issue_key": "RHEL-2",
        },
    }

    normalized = validate_triage_output(json.dumps(answer), jira_issue="RHEL-1")
    output = t_agent._convert_rebase_with_existing_build(TriageOutputSchema.model_validate_json(normalized))

    assert output.resolution == Resolution.ALREADY_FIXED
    assert isinstance(output.data, AlreadyFixedData)
    assert output.data.package_nvr == "foo-1.0-2.el9"
    assert output.data.package_issue_key == "RHEL-2"
    assert output.data.target_version == "1.0"


def test_validate_rebase_output_requires_complete_existing_build_evidence():
    answer = {
        "resolution": "rebase",
        "data": {
            "package": "foo",
            "version": "1.0",
            "existing_build_nvr": "foo-1.0-2.el9",
        },
    }

    with pytest.raises(ValueError, match="existing_build_nvr and existing_build_issue_key"):
        validate_triage_output(json.dumps(answer), jira_issue="RHEL-1")


def _brew_build(nvr: str):
    from specfile.utils import NEVR

    nevr = NEVR.from_string(nvr)
    return BrewBuild(
        {
            "name": nevr.name,
            "epoch": int(nevr.epoch),
            "version": nevr.version,
            "release": nevr.release,
            "build_id": 7,
        }
    )


def _stream_build_set(*, accepted=False, in_progress=False):
    return StreamBuildSet(
        branch="rhel-9.8.0",
        accepted_build_ids=frozenset({7} if accepted else set()),
        in_progress_build_ids=frozenset({7} if in_progress else set()),
        accepted_tags=("rhel-9.8.0-z-pending",) if accepted else (),
        in_progress_tags=("rhel-9.8.0-candidate", "rhel-9.8.0-gate") if in_progress else (),
    )


async def _accepted_stream(*_args, **_kwargs):
    return _stream_build_set(accepted=True)


@pytest.mark.asyncio
async def test_verify_already_fixed_build_rejects_missing_issue_reference():
    """A valid build without the completed issue reference cannot be substantiated."""

    async def _resolve(nvr):
        return _brew_build("foo-1.0-2.el9_8")

    flexmock(t_agent).should_receive("resolve_brew_build").replace_with(_resolve)

    flexmock(t_agent).should_receive("get_stream_builds").replace_with(_accepted_stream)
    # The Jira lookup must never run: there is no issue to check.
    flexmock(t_agent).should_receive("run_tool").never()

    result = await t_agent.verify_already_fixed_build(
        package="foo",
        package_nvr="foo-1.0-2.el9_8",
        package_issue_key=None,
        fix_version="rhel-9.8.z",
        target_version="1.0",
        available_tools=[],
    )

    assert result is not None
    findings, _additional = result
    assert "without the completed issue reference" in findings


@pytest.mark.asyncio
async def test_verify_already_fixed_build_prefers_accepted_over_candidate_membership():
    async def _resolve(_nvr):
        return _brew_build("foo-1.0-2.el9_8")

    async def _accepted_and_candidate(*_args, **_kwargs):
        return _stream_build_set(accepted=True, in_progress=True)

    flexmock(t_agent).should_receive("resolve_brew_build").replace_with(_resolve)
    flexmock(t_agent).should_receive("get_stream_builds").replace_with(_accepted_and_candidate)
    flexmock(t_agent).should_receive("run_tool").never()

    result = await t_agent.verify_already_fixed_build(
        package="foo",
        package_nvr="foo-1.0-2.el9_8",
        package_issue_key=None,
        fix_version="rhel-9.8.z",
        target_version="1.0",
        available_tools=[],
    )

    assert "without the completed issue reference" in result[0]


@pytest.mark.asyncio
async def test_verify_already_fixed_build_accepts_matching_build():
    """A build that resolves in Brew, matches the package and stream passes verification."""

    async def _resolve(nvr):
        assert nvr == "foo-1.0-2.el9_8"
        return _brew_build("foo-1.0-2.el9_8")

    flexmock(t_agent).should_receive("resolve_brew_build").replace_with(_resolve)

    flexmock(t_agent).should_receive("get_stream_builds").replace_with(_accepted_stream)

    async def _run_tool(name, **kwargs):
        assert name == "get_jira_details"
        return {
            "fields": {
                "status": {"name": "Closed"},
                "resolution": {"name": "Done-Errata"},
                FIXED_IN_BUILD_CUSTOM_FIELD: "foo-1.0-2.el9_8",
            }
        }

    flexmock(t_agent).should_receive("run_tool").replace_with(_run_tool)

    result = await t_agent.verify_already_fixed_build(
        package="foo",
        package_nvr="foo-1.0-2.el9_8",
        package_issue_key="RHEL-2",
        fix_version="rhel-9.8.z",
        target_version="1.0",
        available_tools=[],
    )
    assert result is None


@pytest.mark.asyncio
async def test_verify_already_fixed_build_rejects_missing_build():
    """A non-empty NVR that Brew cannot resolve must not publish already-fixed."""

    async def _resolve(_nvr):
        return None

    flexmock(t_agent).should_receive("resolve_brew_build").replace_with(_resolve)

    result = await t_agent.verify_already_fixed_build(
        package="foo",
        package_nvr="foo-1.0-2.el9_8",
        package_issue_key=None,
        fix_version="rhel-9.8.z",
        target_version="1.0",
        available_tools=[],
    )
    assert result is not None
    assert "could not be found in Brew" in result[0]


@pytest.mark.asyncio
async def test_verify_already_fixed_build_rejects_wrong_package():
    """A build for a different package cannot prove this package already ships the fix."""

    async def _resolve(_nvr):
        return _brew_build("bar-1.0-2.el9_8")

    flexmock(t_agent).should_receive("resolve_brew_build").replace_with(_resolve)

    result = await t_agent.verify_already_fixed_build(
        package="foo",
        package_nvr="bar-1.0-2.el9_8",
        package_issue_key=None,
        fix_version="rhel-9.8.z",
        target_version="1.0",
        available_tools=[],
    )
    assert result is not None
    assert "is for package" in result[0]


@pytest.mark.asyncio
async def test_verify_already_fixed_build_rejects_older_epoch_build():
    """An Epoch >= 1 build older than the target must not bypass the version floor."""

    async def _resolve(_nvr):
        return BrewBuild({"name": "foo", "epoch": 1, "version": "1.0", "release": "2.el9_8", "build_id": 7})

    flexmock(t_agent).should_receive("resolve_brew_build").replace_with(_resolve)

    flexmock(t_agent).should_receive("get_stream_builds").replace_with(_accepted_stream)

    result = await t_agent.verify_already_fixed_build(
        package="foo",
        package_nvr="1:foo-1.0-2.el9_8",
        package_issue_key=None,
        fix_version="rhel-9.8.z",
        target_version="2.0",
        available_tools=[],
    )
    assert result is not None
    assert "older than the rebase target" in result[0]


@pytest.mark.asyncio
async def test_verify_already_fixed_build_accepts_low_release_at_target_version():
    """A build at the target version with a release sorting below 1 is still at the target."""

    async def _resolve(_nvr):
        return _brew_build("foo-2.0-0.1.rc1.el9_8")

    flexmock(t_agent).should_receive("resolve_brew_build").replace_with(_resolve)

    flexmock(t_agent).should_receive("get_stream_builds").replace_with(_accepted_stream)

    result = await t_agent.verify_already_fixed_build(
        package="foo",
        package_nvr="foo-2.0-0.1.rc1.el9_8",
        package_issue_key=None,
        fix_version="rhel-9.8.z",
        target_version="2.0",
        available_tools=[],
    )
    # No "older than the rebase target" rejection: the version matches the target.
    assert result is None or "older than the rebase target" not in result[0]


@pytest.mark.asyncio
async def test_verify_already_fixed_build_rejects_older_build():
    """A completed build older than the rebase target cannot contain the fix."""

    async def _resolve(_nvr):
        return _brew_build("foo-1.0-2.el9_8")

    flexmock(t_agent).should_receive("resolve_brew_build").replace_with(_resolve)

    flexmock(t_agent).should_receive("get_stream_builds").replace_with(_accepted_stream)

    result = await t_agent.verify_already_fixed_build(
        package="foo",
        package_nvr="foo-1.0-2.el9_8",
        package_issue_key=None,
        fix_version="rhel-9.8.z",
        target_version="2.0",
        available_tools=[],
    )
    assert result is not None
    assert "older than the rebase target" in result[0]


@pytest.mark.asyncio
async def test_verify_already_fixed_build_accepts_newer_build():
    """A build at or above the rebase target passes the version floor (1.10 > 1.9)."""

    async def _resolve(_nvr):
        return _brew_build("foo-1.10-2.el9_8")

    flexmock(t_agent).should_receive("resolve_brew_build").replace_with(_resolve)

    flexmock(t_agent).should_receive("get_stream_builds").replace_with(_accepted_stream)

    async def _run_tool(name, **kwargs):
        return {
            "fields": {
                "status": {"name": "Closed"},
                "resolution": {"name": "Done-Errata"},
                FIXED_IN_BUILD_CUSTOM_FIELD: "foo-1.10-2.el9_8",
            }
        }

    flexmock(t_agent).should_receive("run_tool").replace_with(_run_tool)

    result = await t_agent.verify_already_fixed_build(
        package="foo",
        package_nvr="foo-1.10-2.el9_8",
        package_issue_key="RHEL-2",
        fix_version="rhel-9.8.z",
        target_version="1.9",
        available_tools=[],
    )
    assert result is None


@pytest.mark.asyncio
async def test_verify_already_fixed_build_rejects_missing_fix_version():
    """Without a fix version the release stream cannot be verified at all."""

    async def _resolve(_nvr):
        return _brew_build("foo-1.0-2.el9_8")

    flexmock(t_agent).should_receive("resolve_brew_build").replace_with(_resolve)

    result = await t_agent.verify_already_fixed_build(
        package="foo",
        package_nvr="foo-1.0-2.el9_8",
        package_issue_key=None,
        fix_version="",
        target_version="1.0",
        available_tools=[],
    )
    assert result is not None
    assert "without a fix version" in result[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        # Gateway-propagated error: the original exception string rides in the
        # error context.
        t_agent.ToolError(
            "Error executing tool get_jira_details: Failed to get details about issue RHEL-2",
            context={"additional_context": {"exception": "ClientResponseError: 404, message='Not Found'"}},
        ),
        # In-process tool: the original aiohttp exception is chained.
        t_agent.ToolError(
            "Failed to get details about issue RHEL-2",
            cause=type("ClientResponseError", (Exception,), {"status": 410})("gone"),
        ),
    ],
    ids=["gateway-context", "chained-cause"],
)
async def test_verify_already_fixed_build_rejects_inaccessible_issue(error):
    """A nonexistent or forbidden issue key clarifies instead of retrying."""

    async def _resolve(_nvr):
        return _brew_build("foo-1.0-2.el9_8")

    flexmock(t_agent).should_receive("resolve_brew_build").replace_with(_resolve)

    flexmock(t_agent).should_receive("get_stream_builds").replace_with(_accepted_stream)

    async def _run_tool(name, **kwargs):
        raise error

    flexmock(t_agent).should_receive("run_tool").replace_with(_run_tool)

    result = await t_agent.verify_already_fixed_build(
        package="foo",
        package_nvr="foo-1.0-2.el9_8",
        package_issue_key="RHEL-2",
        fix_version="rhel-9.8.z",
        target_version="1.0",
        available_tools=[],
    )
    assert result is not None
    assert "could not be found or accessed" in result[0]


@pytest.mark.asyncio
async def test_verify_already_fixed_build_translates_jira_outage():
    """A Jira outage during the issue lookup retries with backoff, not fast-fail."""

    async def _resolve(_nvr):
        return _brew_build("foo-1.0-2.el9_8")

    flexmock(t_agent).should_receive("resolve_brew_build").replace_with(_resolve)
    flexmock(t_agent).should_receive("get_stream_builds").replace_with(_accepted_stream)

    async def _run_tool(name, **kwargs):
        raise ConnectionError("jira gateway down")

    flexmock(t_agent).should_receive("run_tool").replace_with(_run_tool)

    with pytest.raises(t_agent.TransientInfrastructureError, match="jira gateway down"):
        await t_agent.verify_already_fixed_build(
            package="foo",
            package_nvr="foo-1.0-2.el9_8",
            package_issue_key="RHEL-2",
            fix_version="rhel-9.8.z",
            target_version="1.0",
            available_tools=[],
        )


def test_validate_triage_output_rejects_direct_already_fixed_without_target_version():
    answer = {
        "resolution": "already-fixed",
        "data": {
            "explanation": "Build foo-1.0-2.el9 already contains the fix.",
            "package": "foo",
            "package_nvr": "foo-1.0-2.el9",
            "package_issue_key": "RHEL-2",
        },
    }

    with pytest.raises(ValueError, match="internal verified outcome"):
        validate_triage_output(json.dumps(answer), jira_issue="RHEL-1")


@pytest.mark.asyncio
async def test_verify_already_fixed_retries_ticket_prefetch_outage(monkeypatch, tmp_path):
    """A Jira outage during the ticket re-fetch retries with backoff."""

    async def run_verification(workflow, state):
        state.ticket_fix_version = None
        state.downstream_component = None
        state.triage_result = t_agent.OutputSchema(
            resolution=t_agent.Resolution.ALREADY_FIXED,
            data=AlreadyFixedData(
                explanation="Build foo-1.0-2.el9_8 already contains the fix.",
                jira_issue=state.jira_issue,
                package="foo",
                package_nvr="foo-1.0-2.el9_8",
                package_issue_key="RHEL-2",
                target_version="1.0",
                fix_version="rhel-9.8.z",
            ),
        )
        with pytest.raises(t_agent.TransientInfrastructureError, match="jira gateway down"):
            await workflow.steps["verify_already_fixed"].handler(state)
        return flexmock(state=state)

    @asynccontextmanager
    async def tools(*args, **kwargs):
        yield []

    async def details(name, **kwargs):
        raise ConnectionError("jira gateway down")

    flexmock(t_agent).should_receive("mcp_tools").replace_with(tools)
    flexmock(t_agent).should_receive("get_mock_local_tool_env").and_return(None)
    flexmock(t_agent).should_receive("run_tool").replace_with(details)
    flexmock(t_agent).should_receive("verify_already_fixed_build").never()
    monkeypatch.setattr(t_agent.Workflow, "run", run_verification)
    monkeypatch.setenv("GIT_REPO_BASEPATH", str(tmp_path))

    await run_workflow("RHEL-ALREADY", True, lambda *_: flexmock())


@pytest.mark.asyncio
@pytest.mark.parametrize("model_fix_version", ["RHEL-9.8.Z", "rhel-9.8.0.z"])
async def test_verify_already_fixed_accepts_equivalent_fix_version(monkeypatch, tmp_path, model_fix_version):

    async def run_verification(workflow, state):
        state.ticket_fix_version = "rhel-9.8.z"
        state.downstream_component = "foo"
        state.triage_result = t_agent.OutputSchema(
            resolution=t_agent.Resolution.ALREADY_FIXED,
            data=AlreadyFixedData(
                explanation="Build foo-1.0-2.el9_8 already contains the fix.",
                jira_issue=state.jira_issue,
                package="foo",
                package_nvr="foo-1.0-2.el9_8",
                package_issue_key="RHEL-2",
                target_version="1.0",
                fix_version=model_fix_version,
            ),
        )
        next_step = await workflow.steps["verify_already_fixed"].handler(state)
        assert next_step == "comment_in_jira"
        return flexmock(state=state)

    @asynccontextmanager
    async def tools(*args, **kwargs):
        yield []

    flexmock(t_agent).should_receive("mcp_tools").replace_with(tools)
    flexmock(t_agent).should_receive("get_mock_local_tool_env").and_return(None)

    async def _config():
        return {}

    flexmock(t_agent).should_receive("load_rhel_config").replace_with(_config)
    flexmock(t_agent).should_receive("normalize_fix_version").replace_with(lambda version, _config: version)

    # The case-only difference must not block the verification.
    async def _verify(**kwargs):
        return None

    flexmock(t_agent).should_receive("verify_already_fixed_build").replace_with(_verify).once()
    monkeypatch.setattr(t_agent.Workflow, "run", run_verification)
    monkeypatch.setenv("GIT_REPO_BASEPATH", str(tmp_path))

    state = await run_workflow("RHEL-ALREADY", True, lambda *_: flexmock())

    assert state.triage_result.resolution == t_agent.Resolution.ALREADY_FIXED


@pytest.mark.asyncio
async def test_verify_already_fixed_rejects_model_ticket_fix_version_mismatch(monkeypatch, tmp_path):
    """A model fix version that disagrees with the ticket is clarified, not trusted."""

    async def run_verification(workflow, state):
        state.ticket_fix_version = "rhel-9.9.z"
        state.downstream_component = None
        state.triage_result = t_agent.OutputSchema(
            resolution=t_agent.Resolution.ALREADY_FIXED,
            data=AlreadyFixedData(
                explanation="Build foo-1.0-2.el9_8 already contains the fix.",
                jira_issue=state.jira_issue,
                package="foo",
                package_nvr="foo-1.0-2.el9_8",
                package_issue_key="RHEL-2",
                target_version="1.0",
                fix_version="rhel-9.8.z",
            ),
        )
        next_step = await workflow.steps["verify_already_fixed"].handler(state)
        assert next_step == "comment_in_jira"
        return flexmock(state=state)

    @asynccontextmanager
    async def tools(*args, **kwargs):
        yield []

    flexmock(t_agent).should_receive("mcp_tools").replace_with(tools)
    flexmock(t_agent).should_receive("get_mock_local_tool_env").and_return(None)

    async def details(name, **kwargs):
        # The re-fetch (downstream_component is unset on the state) returns the
        # ticket's own fields, consistent with the state's fix version.
        assert name == "get_jira_details"
        return {
            "fields": {
                "fixVersions": [{"name": "rhel-9.9.z"}],
                t_agent.DOWNSTREAM_COMPONENT_CUSTOM_FIELD: "foo",
            }
        }

    flexmock(t_agent).should_receive("run_tool").replace_with(details)

    async def _config():
        return {}

    flexmock(t_agent).should_receive("load_rhel_config").replace_with(_config)
    flexmock(t_agent).should_receive("normalize_fix_version").replace_with(lambda version, _config: version)
    # The build verification must never run on inconsistent input.
    flexmock(t_agent).should_receive("verify_already_fixed_build").never()
    monkeypatch.setattr(t_agent.Workflow, "run", run_verification)
    monkeypatch.setenv("GIT_REPO_BASEPATH", str(tmp_path))

    state = await run_workflow("RHEL-ALREADY", True, lambda *_: flexmock())

    assert state.triage_result.resolution == t_agent.Resolution.CLARIFICATION_NEEDED
    assert "but this ticket's fix version is rhel-9.9.z" in state.triage_result.data.findings


@pytest.mark.asyncio
async def test_verify_already_fixed_rejects_model_package_mismatch(monkeypatch, tmp_path):
    """A model package that disagrees with the ticket's component is clarified."""

    async def run_verification(workflow, state):
        state.ticket_fix_version = None
        state.downstream_component = "bar"
        state.triage_result = t_agent.OutputSchema(
            resolution=t_agent.Resolution.ALREADY_FIXED,
            data=AlreadyFixedData(
                explanation="Build foo-1.0-2.el9_8 already contains the fix.",
                jira_issue=state.jira_issue,
                package="foo",
                package_nvr="foo-1.0-2.el9_8",
                package_issue_key="RHEL-2",
                target_version="1.0",
                fix_version="rhel-9.8.z",
            ),
        )
        next_step = await workflow.steps["verify_already_fixed"].handler(state)
        assert next_step == "comment_in_jira"
        return flexmock(state=state)

    @asynccontextmanager
    async def tools(*args, **kwargs):
        yield []

    flexmock(t_agent).should_receive("mcp_tools").replace_with(tools)
    flexmock(t_agent).should_receive("get_mock_local_tool_env").and_return(None)

    async def details(name, **kwargs):
        # The re-fetch (ticket_fix_version is unset on the state) returns a fix
        # version matching the model's claim, so only the package mismatches.
        assert name == "get_jira_details"
        return {
            "fields": {
                "fixVersions": [{"name": "rhel-9.8.z"}],
                t_agent.DOWNSTREAM_COMPONENT_CUSTOM_FIELD: "bar",
            }
        }

    flexmock(t_agent).should_receive("run_tool").replace_with(details)

    async def _config():
        return {}

    flexmock(t_agent).should_receive("load_rhel_config").replace_with(_config)
    flexmock(t_agent).should_receive("normalize_fix_version").replace_with(lambda version, _config: version)
    flexmock(t_agent).should_receive("verify_already_fixed_build").never()
    monkeypatch.setattr(t_agent.Workflow, "run", run_verification)
    monkeypatch.setenv("GIT_REPO_BASEPATH", str(tmp_path))

    state = await run_workflow("RHEL-ALREADY", True, lambda *_: flexmock())

    assert state.triage_result.resolution == t_agent.Resolution.CLARIFICATION_NEEDED
    assert "Downstream Component" in state.triage_result.data.findings


@pytest.mark.asyncio
async def test_verify_already_fixed_build_rejects_build_not_tagged_in_stream():
    """Tag membership is authoritative: an untagged build is not in the stream."""

    async def _resolve(_nvr):
        return BrewBuild({"name": "foo", "epoch": 0, "version": "1.0", "release": "2.el9_8", "build_id": 7})

    flexmock(t_agent).should_receive("resolve_brew_build").replace_with(_resolve)

    async def _empty_stream(*_args, **_kwargs):
        return _stream_build_set()

    flexmock(t_agent).should_receive("get_stream_builds").replace_with(_empty_stream)

    result = await t_agent.verify_already_fixed_build(
        package="foo",
        package_nvr="foo-1.0-2.el9_8",
        package_issue_key=None,
        fix_version="rhel-9.8.z",
        target_version="1.0",
        available_tools=[],
    )
    assert result is not None
    assert "not visible through the accepted tags of the rhel-9.8.z stream" in result[0]


@pytest.mark.asyncio
async def test_verify_already_fixed_build_rejects_fix_in_progress():
    """A build only in candidate/gate tags is a fix in progress, not shipped."""

    async def _resolve(_nvr):
        return BrewBuild({"name": "foo", "epoch": 0, "version": "1.0", "release": "2.el9_8", "build_id": 7})

    flexmock(t_agent).should_receive("resolve_brew_build").replace_with(_resolve)

    async def _in_progress_stream(*_args, **_kwargs):
        return _stream_build_set(in_progress=True)

    flexmock(t_agent).should_receive("get_stream_builds").replace_with(_in_progress_stream)

    result = await t_agent.verify_already_fixed_build(
        package="foo",
        package_nvr="foo-1.0-2.el9_8",
        package_issue_key=None,
        fix_version="rhel-9.8.z",
        target_version="1.0",
        available_tools=[],
    )
    assert result is not None
    assert "fix is still in progress" in result[0]
    assert "rhel-9.8.0-candidate" in result[0]
    assert "wait for the build" in result[1]


@pytest.mark.asyncio
async def test_verify_already_fixed_build_rejects_unverifiable_stream():
    """A permanent stream metadata problem must reject the build."""

    async def _resolve(_nvr):
        return _brew_build("foo-1.0-2.el9_8")

    flexmock(t_agent).should_receive("resolve_brew_build").replace_with(_resolve)

    async def _unavailable_stream(*_args, **_kwargs):
        raise PermanentValidationError("stream tags are unavailable")

    flexmock(t_agent).should_receive("get_stream_builds").replace_with(_unavailable_stream)
    flexmock(t_agent).should_receive("run_tool").never()

    result = await t_agent.verify_already_fixed_build(
        package="foo",
        package_nvr="foo-1.0-2.el9_8",
        package_issue_key="RHEL-2",
        fix_version="rhel-9.8.z",
        target_version="1.0",
        available_tools=[],
    )
    assert result is not None
    assert "stream tags are unavailable" in result[0]


@pytest.mark.asyncio
async def test_verify_already_fixed_build_rejects_cross_stream_build():
    """A build carrying no tag of the ticket's stream does not prove it fixed.

    Stream membership is decided by Brew tags: a CentOS Stream / Y-stream
    build (``.el9``) is not tagged into the z-stream's branch, so it cannot
    prove a ``rhel-9.8.z`` ticket already fixed.
    """

    async def _resolve(_nvr):
        return _brew_build("foo-1.0-2.el9")

    flexmock(t_agent).should_receive("resolve_brew_build").replace_with(_resolve)

    async def _empty_stream(*_args, **_kwargs):
        return _stream_build_set()

    flexmock(t_agent).should_receive("get_stream_builds").replace_with(_empty_stream)

    result = await t_agent.verify_already_fixed_build(
        package="foo",
        package_nvr="foo-1.0-2.el9",
        package_issue_key=None,
        fix_version="rhel-9.8.z",
        target_version="1.0",
        available_tools=[],
    )
    assert result is not None
    assert "not visible through the accepted tags of the rhel-9.8.z stream" in result[0]


@pytest.mark.asyncio
async def test_verify_already_fixed_build_rejects_incomplete_issue():
    """A referenced issue that is not completed cannot anchor an already-fixed result."""

    async def _resolve(_nvr):
        return _brew_build("foo-1.0-2.el9_8")

    flexmock(t_agent).should_receive("resolve_brew_build").replace_with(_resolve)

    flexmock(t_agent).should_receive("get_stream_builds").replace_with(_accepted_stream)

    async def _run_tool(name, **kwargs):
        return {
            "fields": {
                "status": {"name": "In Progress"},
                "resolution": None,
                FIXED_IN_BUILD_CUSTOM_FIELD: "foo-1.0-2.el9_8",
            }
        }

    flexmock(t_agent).should_receive("run_tool").replace_with(_run_tool)

    result = await t_agent.verify_already_fixed_build(
        package="foo",
        package_nvr="foo-1.0-2.el9_8",
        package_issue_key="RHEL-2",
        fix_version="rhel-9.8.z",
        target_version="1.0",
        available_tools=[],
    )
    assert result is not None
    assert "not completed" in result[0]


@pytest.mark.asyncio
async def test_verify_already_fixed_build_rejects_issue_build_mismatch():
    """The referenced issue's Fixed in Build must match the already-fixed build."""

    async def _resolve(_nvr):
        return _brew_build("foo-1.0-2.el9_8")

    flexmock(t_agent).should_receive("resolve_brew_build").replace_with(_resolve)

    flexmock(t_agent).should_receive("get_stream_builds").replace_with(_accepted_stream)

    async def _run_tool(name, **kwargs):
        return {
            "fields": {
                "status": {"name": "Closed"},
                "resolution": {"name": "Done"},
                FIXED_IN_BUILD_CUSTOM_FIELD: "foo-0.9-1.el9_8",
            }
        }

    flexmock(t_agent).should_receive("run_tool").replace_with(_run_tool)

    result = await t_agent.verify_already_fixed_build(
        package="foo",
        package_nvr="foo-1.0-2.el9_8",
        package_issue_key="RHEL-2",
        fix_version="rhel-9.8.z",
        target_version="1.0",
        available_tools=[],
    )
    assert result is not None
    assert "does not match" in result[0]


@pytest.mark.asyncio
async def test_verify_already_fixed_build_rejects_non_string_fixed_in_build():
    """A non-string Fixed in Build value must clarify, not raise."""

    async def _resolve(_nvr):
        return _brew_build("foo-1.0-2.el9_8")

    flexmock(t_agent).should_receive("resolve_brew_build").replace_with(_resolve)

    flexmock(t_agent).should_receive("get_stream_builds").replace_with(_accepted_stream)

    async def _run_tool(name, **kwargs):
        return {
            "fields": {
                "status": {"name": "Closed"},
                "resolution": {"name": "Done"},
                FIXED_IN_BUILD_CUSTOM_FIELD: 12345,
            }
        }

    flexmock(t_agent).should_receive("run_tool").replace_with(_run_tool)

    result = await t_agent.verify_already_fixed_build(
        package="foo",
        package_nvr="foo-1.0-2.el9_8",
        package_issue_key="RHEL-2",
        fix_version="rhel-9.8.z",
        target_version="1.0",
        available_tools=[],
    )
    assert result is not None
    assert "does not match" in result[0]
    assert "12345" in result[0]


@pytest.mark.asyncio
async def test_verify_already_fixed_build_rejects_malformed_nvr():
    """A malformed NVR is a permanent data problem that requests clarification."""
    flexmock(t_agent).should_receive("resolve_brew_build").and_raise(PermanentValidationError("bad nvr"))

    result = await t_agent.verify_already_fixed_build(
        package="foo",
        package_nvr="not an nvr",
        package_issue_key=None,
        fix_version="rhel-9.8.z",
        target_version="1.0",
        available_tools=[],
    )
    assert result is not None
    assert "not a valid Brew NVR" in result[0]


@pytest.mark.asyncio
async def test_verify_already_fixed_build_reraises_transient():
    """A Brew outage must bubble up so the task retries instead of clarifying."""
    flexmock(t_agent).should_receive("resolve_brew_build").and_raise(
        TransientInfrastructureError("Brew down")
    )

    with pytest.raises(TransientInfrastructureError):
        await t_agent.verify_already_fixed_build(
            package="foo",
            package_nvr="foo-1.0-2.el9_8",
            package_issue_key=None,
            fix_version="rhel-9.8.z",
            target_version="1.0",
            available_tools=[],
        )


def test_triage_resolution_models_match_shared_schema():
    from ymir.common.models import _RESOLUTION_DATA_MAP

    assert {
        resolution: model
        for resolution, model in _RESOLUTION_DATA_MAP.items()
        if resolution != Resolution.POSTPONED_Y_STREAM
    } == t_agent._RESOLUTION_DATA_MODELS


def test_validate_triage_output_keeps_resolution_model_despite_extra_keys():
    """A stray `version` must not turn a rebuild answer into RebaseData."""
    answer = {
        "resolution": "rebuild",
        "data": {"package": "foo", "version": "1.0", "fix_version": "rhel-9.8"},
    }

    normalized = validate_triage_output(json.dumps(answer), jira_issue="RHEL-1")

    output = TriageOutputSchema.model_validate_json(normalized)
    assert isinstance(output.data, RebuildData)
    assert output.data.jira_issue == "RHEL-1"
    assert "version" not in json.loads(normalized)["data"]


def _output_format_examples() -> list[dict]:
    template = Path(t_agent.__file__).parent / "prompts" / "triage" / "output_format.j2"
    return [json.loads(block) for block in re.findall(r"```json\n(.*?)```", template.read_text(), re.DOTALL)]


@pytest.mark.parametrize("example", _output_format_examples(), ids=lambda example: example["resolution"])
def test_validate_triage_output_accepts_prompt_examples(example):
    expected_model = t_agent._RESOLUTION_DATA_MODELS[Resolution(example["resolution"])]

    normalized = validate_triage_output(json.dumps(example), jira_issue=example["data"]["jira_issue"])

    assert type(TriageOutputSchema.model_validate_json(normalized).data) is expected_model


def test_validate_triage_output_rejects_postponed_y_stream():
    answer = {
        "resolution": "postponed_y_stream",
        "data": {"summary": "Waiting for Z-stream", "pending_issues": ["RHEL-2"]},
    }

    with pytest.raises(ValueError, match=r"set by the eligibility check.*use open-ended-analysis"):
        validate_triage_output(json.dumps(answer), jira_issue="RHEL-1")


def test_validate_triage_output_pr_pending_requires_blocker_references():
    data = {"summary": "Fix pending in upstream PR", "pending_issues": ["RHEL-1"]}
    answer = {"resolution": "postponed_pr_pending", "data": data}

    with pytest.raises(ValueError, match=r"data\.blocker_references"):
        validate_triage_output(json.dumps(answer), jira_issue="RHEL-1")

    data["blocker_references"] = ["https://github.com/org/repo/pull/42"]
    normalized = validate_triage_output(json.dumps(answer), jira_issue="RHEL-1")
    assert (
        TriageOutputSchema.model_validate_json(normalized).data.blocker_references
        == data["blocker_references"]
    )


@pytest.mark.asyncio
async def test_run_workflow_validates_final_answer_with_issue_context(_mock_env_vars):
    """run_workflow passes a validator bound to the triaged issue to the agent, so an
    answer missing jira_issue (trace aceb8197) is completed instead of crashing."""
    eligibility_result = CVEEligibilityResult(
        is_cve=True,
        eligibility=TriageEligibility.IMMEDIATELY,
        reason="Eligible for immediate triage",
    )
    jira_fields = {"summary": _CVE_SUMMARY, "fixVersions": [{"name": "rhel-10.4"}]}

    async def _mock_agent_run(*_args, **kwargs):
        # Stand in for the runner: the validator's return value becomes the answer.
        text = kwargs["validate_output"](json.dumps(_backport_answer()))
        return flexmock(last_message=flexmock(text=text))

    agent = flexmock()
    agent.should_receive("run").replace_with(_mock_agent_run)

    @asynccontextmanager
    async def _mock_mcp_tools(*_args, **_kwargs):
        yield []

    async def _mock_run_tool(name, **_kwargs):
        if name == "get_jira_details":
            return {"fields": jira_fields}
        return eligibility_result.model_dump()

    async def _mock_prompt(*_args, **_kwargs):
        return "prompt"

    async def _mock_rhel_config(*_args, **_kwargs):
        return {}

    flexmock(t_agent).should_receive("mcp_tools").replace_with(_mock_mcp_tools)
    flexmock(t_agent).should_receive("run_tool").replace_with(_mock_run_tool)
    flexmock(t_agent).should_receive("get_mock_local_tool_env").and_return(None)
    flexmock(t_agent).should_receive("render_template").and_return("output format")
    flexmock(t_agent).should_receive("get_agent_execution_config").and_return({})
    flexmock(t_agent).should_receive("render_prompt").replace_with(_mock_prompt)
    flexmock(t_agent).should_receive("load_rhel_config").replace_with(_mock_rhel_config)

    triage_data = []

    async def _stop_at_target_branch(**kwargs):
        # The triage step is done once the workflow routes here; stop to keep the test focused.
        triage_data.append(kwargs["triage_data"])
        raise RuntimeError("stop")

    flexmock(t_agent).should_receive("determine_target_branch").replace_with(_stop_at_target_branch)
    flexmock(t_agent).should_receive("normalize_fix_version").replace_with(lambda version, _config: version)

    with pytest.raises(Exception) as excinfo:
        await run_workflow("RHEL-300091", dry_run=True, triage_agent_factory=lambda *_a, **_k: agent)

    chain = []
    err = excinfo.value
    while err is not None:
        chain.append(err)
        err = err.__cause__
    assert any(isinstance(e, RuntimeError) and str(e) == "stop" for e in chain), chain
    assert len(triage_data) == 1
    assert isinstance(triage_data[0], BackportData)
    assert triage_data[0].jira_issue == "RHEL-300091"
    assert triage_data[0].fix_version == "rhel-10.4"
    assert triage_data[0].cve_id == "CVE-2026-115905"


@pytest.mark.parametrize(
    ("triage_only", "expected"),
    [(False, True), (True, False)],
)
def test_terminal_label_wait_is_ended_by_triage_only(triage_only, expected):
    """A triage-only run is an explicit stop, so it must not leave the wait dangling."""
    assert _should_defer_terminal_label(Resolution.REBASE, triage_only, waiting_for_siblings=True) is expected


@pytest.mark.asyncio
async def test_is_rebase_sibling_follows_the_newest_primary_link(monkeypatch):
    """A re-queued sibling defers to its latest primary, not an older finished one.

    Following the older marker would declare the link stale and make this issue
    run as a primary, which then queues the current primary as its own sibling.
    """

    async def fake_run_tool(name, **kwargs):
        return {
            "fields": {
                "labels": [],
                "comment": {
                    "comments": [
                        {"body": "Queued for triage as potential sibling of RHEL-100"},
                        {"body": "Queued for triage as potential sibling of RHEL-300"},
                    ]
                },
            }
        }

    async def fake_stale(primary_issue, available_tools):
        assert primary_issue == "RHEL-300"
        return False

    monkeypatch.setattr(t_agent, "run_tool", fake_run_tool)
    monkeypatch.setattr(t_agent, "is_sibling_link_stale", fake_stale)

    state = TriageState(jira_issue="RHEL-200")
    assert await _is_rebase_sibling(state, [], user_triggered=True) is True


@pytest.mark.asyncio
@pytest.mark.parametrize(("primary_stale", "expected"), [(True, False), (False, True)])
async def test_is_rebase_sibling_follows_primary_state(monkeypatch, primary_stale, expected):
    """A permanent sibling marker defers only while its primary is still working."""

    async def fake_run_tool(name, **kwargs):
        assert name == "get_jira_details"
        return {
            "fields": {
                "labels": [],
                "comment": {"comments": [{"body": "Queued for triage as potential sibling of RHEL-100"}]},
            }
        }

    async def fake_stale(primary_issue, available_tools):
        assert primary_issue == "RHEL-100"
        return primary_stale

    monkeypatch.setattr(t_agent, "run_tool", fake_run_tool)
    monkeypatch.setattr(t_agent, "is_sibling_link_stale", fake_stale)

    state = TriageState(jira_issue="RHEL-200")
    assert await _is_rebase_sibling(state, [], user_triggered=False) is expected


@pytest.mark.asyncio
async def test_is_rebase_sibling_keeps_deferring_without_a_link(monkeypatch):
    """Labelled sibling whose marker cannot be read must still defer (fail safe)."""

    async def fake_run_tool(name, **kwargs):
        return {"fields": {"labels": [JiraLabels.REBASE_SIBLING.value]}}

    async def fake_stale(*_args):
        raise AssertionError("primary lookup must not be attempted without a link")

    monkeypatch.setattr(t_agent, "run_tool", fake_run_tool)
    monkeypatch.setattr(t_agent, "is_sibling_link_stale", fake_stale)

    state = TriageState(jira_issue="RHEL-200")
    assert await _is_rebase_sibling(state, [], user_triggered=False) is True


@pytest.mark.asyncio
async def test_is_rebase_sibling_runs_own_fix_after_primary_deferred(monkeypatch):
    """Sequence: primary stopped after triage, sibling then explicitly requested.

    The primary's deferred label means it will not pick the sibling up, so the
    sibling's ``ymir_todo`` must run its own rebase rather than follow the stale
    permanent comment link.
    """

    async def fake_run_tool(name, **kwargs):
        if kwargs["issue_key"] == "RHEL-200":
            return {
                "fields": {
                    "labels": [],
                    "comment": {"comments": [{"body": "Queued for triage as potential sibling of RHEL-100"}]},
                }
            }
        assert kwargs["issue_key"] == "RHEL-100"
        return {
            "fields": {
                "status": {"name": "In Progress"},
                "labels": [JiraLabels.TRIAGED_DEFERRED_REBASE.value],
            }
        }

    monkeypatch.setattr(t_agent, "run_tool", fake_run_tool)
    monkeypatch.setattr(rebase_consolidation, "run_tool", fake_run_tool)

    state = TriageState(jira_issue="RHEL-200")
    assert await _is_rebase_sibling(state, [], user_triggered=True) is False


@pytest.mark.asyncio
async def test_stale_link_clears_own_waiting_marker(monkeypatch):
    """A run released from a finished primary must not defer on its own stale marker.

    The issue's ymir_rebase_waiting_for_siblings cannot be released by its group
    anymore (the primary is finished), so it is cleared and recorded: the label
    captured at task start must not defer the terminal label or the rebase
    dispatch of the run that now acts as its own primary.
    """
    label_writes = []

    async def fake_run_tool(name, **kwargs):
        if kwargs["issue_key"] == "RHEL-200":
            return {
                "fields": {
                    "labels": [JiraLabels.WAITING_FOR_SIBLINGS.value],
                    "comment": {"comments": [{"body": "Queued for triage as potential sibling of RHEL-100"}]},
                }
            }
        assert kwargs["issue_key"] == "RHEL-100"
        return {"fields": {"status": {"name": "New"}, "labels": [JiraLabels.REBASED.value]}}

    async def fake_set_jira_labels(**kwargs):
        label_writes.append(kwargs)

    monkeypatch.setattr(t_agent, "run_tool", fake_run_tool)
    monkeypatch.setattr(rebase_consolidation, "run_tool", fake_run_tool)
    monkeypatch.setattr(agent_tasks, "set_jira_labels", fake_set_jira_labels)

    state = TriageState(jira_issue="RHEL-200")
    state.rebase_waiting_for_siblings = True
    assert await _is_rebase_sibling(state, [], user_triggered=False) is False
    assert state.waiting_marker_cleared is True
    assert state.rebase_waiting_for_siblings is False
    assert label_writes == [
        {
            "jira_issue": "RHEL-200",
            "labels_to_remove": [JiraLabels.WAITING_FOR_SIBLINGS.value],
            "dry_run": False,
            "user_triggered": False,
            "critical": True,
        }
    ]


@pytest.mark.asyncio
async def test_stale_link_keeps_deferral_when_cleanup_fails(monkeypatch):
    """If the stale marker cannot be removed, the run keeps the deferral behavior."""

    async def fake_run_tool(name, **kwargs):
        if kwargs["issue_key"] == "RHEL-200":
            return {
                "fields": {
                    "labels": [JiraLabels.WAITING_FOR_SIBLINGS.value],
                    "comment": {"comments": [{"body": "Queued for triage as potential sibling of RHEL-100"}]},
                }
            }
        assert kwargs["issue_key"] == "RHEL-100"
        return {"fields": {"status": {"name": "New"}, "labels": [JiraLabels.REBASED.value]}}

    async def failing_set_jira_labels(**_kwargs):
        raise RuntimeError("Jira unavailable")

    monkeypatch.setattr(t_agent, "run_tool", fake_run_tool)
    monkeypatch.setattr(rebase_consolidation, "run_tool", fake_run_tool)
    monkeypatch.setattr(agent_tasks, "set_jira_labels", failing_set_jira_labels)

    state = TriageState(jira_issue="RHEL-200")
    state.rebase_waiting_for_siblings = True
    assert await _is_rebase_sibling(state, [], user_triggered=False) is False
    assert state.waiting_marker_cleared is False
    # The in-memory wait stays untouched: the terminal label must keep deferring
    # on the marker that could not be removed.
    assert state.rebase_waiting_for_siblings is True


@pytest.mark.asyncio
@pytest.mark.parametrize(("user_triggered", "expects_raise"), [(True, True), (False, False)])
async def test_is_rebase_sibling_unknown_primary_state(monkeypatch, user_triggered, expects_raise):
    """An unreadable primary keeps an automatic run deferring but fails an explicit one.

    Deferring an explicit ``ymir_todo`` would write a triage label and silently
    drop the requested fix, so that run raises into the task retry path instead.
    """

    async def fake_run_tool(name, **kwargs):
        return {
            "fields": {
                "labels": [],
                "comment": {"comments": [{"body": "Queued for triage as potential sibling of RHEL-100"}]},
            }
        }

    async def failing_stale(*_args):
        raise RuntimeError("Jira unavailable")

    monkeypatch.setattr(t_agent, "run_tool", fake_run_tool)
    monkeypatch.setattr(t_agent, "is_sibling_link_stale", failing_stale)

    state = TriageState(jira_issue="RHEL-200")
    if expects_raise:
        with pytest.raises(RuntimeError, match="RHEL-200"):
            await _is_rebase_sibling(state, [], user_triggered=user_triggered)
    else:
        assert await _is_rebase_sibling(state, [], user_triggered=user_triggered) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("user_triggered", [True, False])
async def test_is_rebase_sibling_fails_when_own_details_unreadable(monkeypatch, user_triggered):
    """An unreadable marker must not make a real sibling act as a primary.

    The sibling state flag is only set from the marker read itself, so returning
    False here would start consolidation and queue the real primary as one of
    this issue's siblings, leaving both waiting on each other.
    """

    async def failing_run_tool(*_args, **_kwargs):
        raise RuntimeError("Jira unavailable")

    async def fake_stale(*_args):
        raise AssertionError("primary lookup must not be attempted")

    monkeypatch.setattr(t_agent, "run_tool", failing_run_tool)
    monkeypatch.setattr(t_agent, "is_sibling_link_stale", fake_stale)

    state = TriageState(jira_issue="RHEL-200")
    with pytest.raises(RuntimeError, match="RHEL-200"):
        await _is_rebase_sibling(state, [], user_triggered=user_triggered)


@pytest.mark.asyncio
async def test_unfetchable_fix_patch_skips_applicability_check(_mock_env_vars, monkeypatch, tmp_path):
    """Applicability must not be judged without a supplied fix patch."""
    monkeypatch.setenv("GIT_REPO_BASEPATH", str(tmp_path))
    patch_url = "https://gitlab.gnome.org/GNOME/json-glib/-/commit/abc123.patch"
    output = TriageOutputSchema(
        resolution=Resolution.BACKPORT,
        data=BackportData(
            package="json-glib",
            jira_issue="RHEL-99999",
            cve_id="CVE-2025-1234",
            fix_version="rhel-10.3.z",
            patch_urls=[patch_url],
            justification="Apply upstream fix",
        ),
    )
    eligibility = CVEEligibilityResult(
        is_cve=True, eligibility=TriageEligibility.IMMEDIATELY, reason="Eligible"
    )
    fetched_urls = []

    @asynccontextmanager
    async def _mock_mcp_tools(*_args, **_kwargs):
        yield []

    async def _mock_run_tool(name, **kwargs):
        if name == "check_cve_triage_eligibility":
            return eligibility.model_dump()
        if name == "verify_issue_author":
            return True
        if name == "get_internal_rhel_branches":
            return []
        if name == "get_jira_details":
            return {"fields": {}}
        if name == "get_patch_from_url_full":
            fetched_urls.append(kwargs["patch_url"])
            raise ToolError("Content fetched from the URL does not look like a patch")
        raise AssertionError(f"Unexpected tool: {name}")

    def _async_return(value):
        async def _return(*_args, **_kwargs):
            return value

        return _return

    @asynccontextmanager
    async def _fake_redis(*_args, **_kwargs):
        yield None

    @asynccontextmanager
    async def _fake_cluster_lock(*_args, **_kwargs):
        yield True

    triage_agent = flexmock()
    triage_agent.should_receive("run").replace_with(
        _async_return(flexmock(last_message=flexmock(text=output.model_dump_json())))
    )
    applicability_agent = flexmock()
    applicability_agent.should_receive("run").never()
    flexmock(t_agent).should_receive("mcp_tools").replace_with(_mock_mcp_tools)
    monkeypatch.setattr(agent_tasks, "mcp_tools", _mock_mcp_tools)
    flexmock(t_agent).should_receive("run_tool").replace_with(_mock_run_tool)
    flexmock(agent_tasks).should_receive("run_tool").replace_with(_async_return(""))
    monkeypatch.setattr(t_agent, "get_mock_local_tool_env", lambda *_: None)
    monkeypatch.setattr(t_agent, "get_agent_execution_config", dict)
    monkeypatch.setattr(t_agent, "render_template", lambda *_: "output format")
    monkeypatch.setattr(t_agent, "render_prompt", _async_return("triage prompt"))
    monkeypatch.setattr(t_agent, "load_rhel_config", _async_return({}))
    monkeypatch.setattr(t_agent, "determine_target_branch", _async_return(("rhel-10.3", None)))
    monkeypatch.setattr(t_agent, "is_older_zstream", _async_return(False))
    monkeypatch.setattr(
        agent_tasks, "clone_and_prep_sources", _async_return((tmp_path, tmp_path, True, None))
    )
    monkeypatch.setattr(t_agent, "create_applicability_agent", lambda *_: applicability_agent)
    monkeypatch.setattr(agent_tasks, "get_jira_issue_metadata", _async_return(([], "New")))
    monkeypatch.setattr(t_agent, "queue_siblings_for_triage", _async_return(0))
    monkeypatch.setenv("REDIS_URL", "redis://localhost")
    monkeypatch.setattr(t_agent, "redis_client", _fake_redis)
    monkeypatch.setattr(t_agent, "waiting_issue_lock", _fake_cluster_lock)

    state = await run_workflow(
        "RHEL-99999",
        dry_run=True,
        triage_agent_factory=lambda *_: triage_agent,
    )

    assert fetched_urls == [patch_url]
    assert state.applicability_check_skipped is True
    assert state.applicability_skip_reason == "upstream fix patch could not be fetched"
    assert state.triage_result.resolution == Resolution.BACKPORT


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "expected_resolution"),
    [
        ("not_affected", Resolution.NOT_AFFECTED),
        ("affected", Resolution.CLARIFICATION_NEEDED),
        ("clone_failure", Resolution.CLARIFICATION_NEEDED),
        ("no_branch", Resolution.CLARIFICATION_NEEDED),
        ("no_cve_fields", Resolution.CLARIFICATION_NEEDED),
        ("no_dependency_component", Resolution.CLARIFICATION_NEEDED),
    ],
)
async def test_rebuild_cve_clarification_runs_applicability_check(
    scenario, expected_resolution, _mock_env_vars, monkeypatch, tmp_path
):
    """A rebuild CVE with no usable dependency ticket still gets the applicability check."""
    monkeypatch.setenv("GIT_REPO_BASEPATH", str(tmp_path))

    data_fields = {
        "findings": "No usable dependency ticket found.",
        "additional_info_needed": "A golang tracker inherited into rhel-9.10.",
        "jira_issue": "RHEL-99999",
    }
    if scenario != "no_cve_fields":
        data_fields.update(
            package="some-package",
            cve_id="CVE-2025-1234",
            fix_version="rhel-9.10",
        )
    if scenario not in ("no_cve_fields", "no_dependency_component"):
        data_fields["dependency_component"] = "golang"
    output = TriageOutputSchema(
        resolution=Resolution.CLARIFICATION_NEEDED,
        data=ClarificationNeededData(**data_fields),
    )
    eligibility = CVEEligibilityResult(
        is_cve=True, eligibility=TriageEligibility.IMMEDIATELY, reason="Eligible"
    )

    is_affected = scenario != "not_affected"
    explanation = (
        "The package calls the vulnerable Go API."
        if is_affected
        else "The package does not call the vulnerable Go API."
    )
    applicability = AssessedApplicabilityResult(
        is_affected=is_affected,
        justification_category=None if is_affected else "Vulnerable Code not Present",
        explanation=explanation,
        confidence=ConfidenceAssessment(level="high", reason="Inspected the package imports."),
    )

    @asynccontextmanager
    async def _mock_mcp_tools(*_args, **_kwargs):
        yield []

    async def _mock_run_tool(name, **_kwargs):
        if name == "check_cve_triage_eligibility":
            return eligibility.model_dump()
        if name == "get_jira_details":
            return {
                "fields": {
                    "summary": "CVE-2025-1234 some-package: issue [rhel-9.10]",
                    "fixVersions": [{"name": "rhel-9.10"}],
                    "labels": [],
                }
            }
        if name == "get_internal_rhel_branches":
            return []
        raise AssertionError(f"Unexpected tool: {name}")

    async def _mock_rules(name, **_kwargs):
        assert name == "get_maintainer_rules"
        return ""

    async def _mock_clone_and_prep(**_kwargs):
        if scenario == "clone_failure":
            raise RuntimeError("clone failed")
        return tmp_path, tmp_path, True, None

    branch_calls = []

    async def _mock_determine_target_branch(**kwargs):
        branch_calls.append(kwargs)
        if scenario == "no_branch":
            return None, None
        return "c9s", None

    applicability_calls = []

    async def _mock_applicability_run(*args, **_kwargs):
        applicability_calls.append(args)
        return flexmock(last_message=flexmock(text=applicability.model_dump_json()))

    applicability_agent = flexmock()
    applicability_agent.should_receive("run").replace_with(_mock_applicability_run)

    async def _mock_triage_run(*_args, **_kwargs):
        return flexmock(last_message=flexmock(text=output.model_dump_json()))

    triage_agent = flexmock()
    triage_agent.should_receive("run").replace_with(_mock_triage_run)

    async def _mock_rhel_config(*_args, **_kwargs):
        return {"current_y_streams": {"9": "rhel-9.10"}}

    async def _mock_prompt(*_args, **_kwargs):
        return "triage prompt"

    async def _mock_metadata(*_args, raise_on_error=False, **_kwargs):
        # The triage-only lookup is the only caller that raises on error.
        assert not raise_on_error, "clarification-needed must not look up the triage-only policy"
        return [], "New"

    async def _unexpected_policy_lookup(*_args, **_kwargs):
        raise AssertionError("clarification-needed must not look up package policies")

    comments = []

    async def _record_comment(**kwargs):
        comments.append(kwargs["comment_text"])

    monkeypatch.setattr(t_agent, "mcp_tools", _mock_mcp_tools)
    monkeypatch.setattr(t_agent, "run_tool", _mock_run_tool)
    monkeypatch.setattr(t_agent, "get_mock_local_tool_env", lambda *_: None)
    monkeypatch.setattr(t_agent, "get_agent_execution_config", dict)
    monkeypatch.setattr(t_agent, "render_template", lambda *_: "output format")
    monkeypatch.setattr(t_agent, "render_prompt", _mock_prompt)
    monkeypatch.setattr(t_agent, "load_rhel_config", _mock_rhel_config)
    monkeypatch.setattr(t_agent, "determine_target_branch", _mock_determine_target_branch)
    monkeypatch.setattr(t_agent, "create_applicability_agent", lambda *_: applicability_agent)
    monkeypatch.setattr(t_agent, "label_applicability_confidence", _async_noop)
    monkeypatch.setattr(agent_tasks, "run_tool", _mock_rules)
    monkeypatch.setattr(agent_tasks, "clone_and_prep_sources", _mock_clone_and_prep)
    monkeypatch.setattr(agent_tasks, "get_jira_issue_metadata", _mock_metadata)
    monkeypatch.setattr(agent_tasks, "fetch_auto_processing_config", _unexpected_policy_lookup)
    monkeypatch.setattr(agent_tasks, "fetch_branch_creation_config", _unexpected_policy_lookup)
    monkeypatch.setattr(agent_tasks, "set_jira_labels", _async_noop)
    monkeypatch.setattr(agent_tasks, "comment_in_jira", _record_comment)

    state = await run_workflow(
        "RHEL-99999",
        dry_run=False,
        triage_agent_factory=lambda *_: triage_agent,
        auto_chain=False,
    )

    assert state.triage_result.resolution == expected_resolution
    assert comments

    if scenario in ("no_cve_fields", "no_dependency_component"):
        assert not branch_calls
        assert not applicability_calls
        assert "CVE applicability" not in comments[0]
        return

    assert branch_calls
    if scenario == "not_affected":
        assert applicability_calls
        assert state.triage_result.data.justification_category == "Vulnerable Code not Present"
        assert "Vulnerable Code not Present" in comments[0]
    elif scenario == "affected":
        assert applicability_calls
        assert state.applicability_findings == explanation
        assert f"*CVE applicability findings*: {explanation}" in comments[0]
        assert "manual applicability review is needed" not in comments[0]
    else:
        assert not applicability_calls
        assert state.applicability_check_skipped is True
        assert "manual applicability review is needed" in comments[0]


def test_applicability_prompt_includes_rebuild_context_for_clarification(tmp_path):
    prompt = build_applicability_prompt(
        jira_issue="RHEL-99999",
        package="some-package",
        target_branch="c9s",
        resolution=Resolution.CLARIFICATION_NEEDED,
        cve_id="CVE-2025-1234",
        dep_component="golang",
        dep_issue_key="RHEL-1234",
        patch_files=[],
        unpacked_sources=tmp_path,
        prep_ok=True,
    )

    assert "dependency rebuild against updated 'golang'" in prompt
    assert "Dependency Jira issue: RHEL-1234" in prompt


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["final", "transient_verification", "transient_buildroot"])
async def test_rebuild_verification_distinguishes_transient_and_final_errors(monkeypatch, tmp_path, outcome):
    """Only final errors produce a clarification; transient failures reach task retries."""
    fixed_dependency = _brew_build("dep-1-1.el9")
    report = VerificationReport(
        references=(
            BuildReference(
                "RHEL-1",
                "closed",
                "pkg-1-1.el9",
                detail="RHEL-1: Brew epoch missing",
            ),
            BuildReference(
                "RHEL-2",
                "active",
                "pkg-2-1.el9",
                detail="RHEL-2: Invalid Brew epoch",
            ),
        ),
        fixed_dependency=fixed_dependency,
    )

    @asynccontextmanager
    async def tools(*args, **kwargs):
        yield []

    async def details(*args, **kwargs):
        return {"fields": {FIXED_IN_BUILD_CUSTOM_FIELD: "dep-1-1.el9"}}

    async def check(request):
        assert request.downstream_component == "module:16/pkg"
        if outcome == "transient_verification":
            raise TransientInfrastructureError("Brew test outage")
        if outcome == "transient_buildroot":
            return VerificationOutcome(VerificationVerdict.REBUILD_NEEDED, fixed_dependency)
        return VerificationOutcome(
            VerificationVerdict.CLARIFICATION,
            fixed_dependency,
            report=report,
        )

    async def run_verification(workflow, state):
        state.raw_downstream_component = "module:16/pkg"
        state.target_branch = "rhel-9.8"
        state.triage_result = TriageOutputSchema(
            resolution=Resolution.REBUILD,
            data=RebuildData(
                jira_issue=state.jira_issue,
                package="pkg",
                fix_version="rhel-9.8.z",
                dependency_issue="RHEL-DEP",
                dependency_component="dep",
            ),
        )
        next_step = await workflow.steps["verify_rebuild_buildroot"].handler(state)
        assert next_step == "comment_in_jira"
        return flexmock(state=state)

    flexmock(t_agent).should_receive("mcp_tools").replace_with(tools)
    flexmock(t_agent).should_receive("get_mock_local_tool_env").and_return(None)
    flexmock(t_agent).should_receive("run_tool").replace_with(details)
    flexmock(t_agent).should_receive("verify_package_built_with_fixed_dependency").replace_with(check)

    async def resolve(_nvr):
        return fixed_dependency

    monkeypatch.setattr(t_agent, "resolve_brew_build", resolve)

    async def buildroot(*args, **kwargs):
        raise TransientInfrastructureError("Brew test outage")

    if outcome == "transient_buildroot":
        flexmock(t_agent).should_receive("check_build_in_buildroot").replace_with(buildroot).once()
    else:
        flexmock(t_agent).should_receive("check_build_in_buildroot").never()
    monkeypatch.setattr(t_agent.Workflow, "run", run_verification)
    monkeypatch.setenv("GIT_REPO_BASEPATH", str(tmp_path))

    if outcome != "final":
        with pytest.raises(TransientInfrastructureError, match="Brew test outage"):
            await run_workflow("RHEL-REBUILD", True, lambda *_: flexmock())
        return
    state = await run_workflow("RHEL-REBUILD", True, lambda *_: flexmock())

    assert state.triage_result.resolution == Resolution.CLARIFICATION_NEEDED
    findings = state.triage_result.data.findings
    for text in ("RHEL-1", "RHEL-2", "pkg-1-1.el9", "pkg-2-1.el9", "epoch missing", "Invalid Brew epoch"):
        assert text in findings
    assert "RHEL-DEP" in findings
    assert "dep-1-1.el9" in findings


@pytest.mark.asyncio
async def test_rebuild_verification_rejects_mismatched_dependency_component(monkeypatch, tmp_path):
    """The LLM-provided component is cross-validated against the Brew build name
    at the boundary, before any build verification runs."""

    @asynccontextmanager
    async def tools(*args, **kwargs):
        yield []

    async def details(*args, **kwargs):
        return {"fields": {FIXED_IN_BUILD_CUSTOM_FIELD: "actual-dep-1-1.el9"}}

    async def run_verification(workflow, state):
        state.raw_downstream_component = None
        state.target_branch = "rhel-9.8"
        state.triage_result = TriageOutputSchema(
            resolution=Resolution.REBUILD,
            data=RebuildData(
                jira_issue=state.jira_issue,
                package="pkg",
                fix_version="rhel-9.8.z",
                dependency_issue="RHEL-DEP",
                dependency_component="dep",
            ),
        )
        next_step = await workflow.steps["verify_rebuild_buildroot"].handler(state)
        assert next_step == "comment_in_jira"
        return flexmock(state=state)

    flexmock(t_agent).should_receive("mcp_tools").replace_with(tools)
    flexmock(t_agent).should_receive("get_mock_local_tool_env").and_return(None)
    flexmock(t_agent).should_receive("run_tool").replace_with(details)
    # The mismatch must be caught before any build verification fan-out.
    flexmock(t_agent).should_receive("verify_package_built_with_fixed_dependency").never()
    flexmock(t_agent).should_receive("check_build_in_buildroot").never()

    async def resolve(_nvr):
        # Resolves to a different package name than the LLM-reported component.
        return BrewBuild({"name": "actual-dep", "epoch": 0, "version": "1", "release": "1.el9"})

    monkeypatch.setattr(t_agent, "resolve_brew_build", resolve)
    monkeypatch.setattr(t_agent.Workflow, "run", run_verification)
    monkeypatch.setenv("GIT_REPO_BASEPATH", str(tmp_path))

    state = await run_workflow("RHEL-REBUILD", True, lambda *_: flexmock())

    assert state.triage_result.resolution == Resolution.CLARIFICATION_NEEDED
    findings = state.triage_result.data.findings
    for text in ("dep", "actual-dep", "RHEL-DEP", "actual-dep-1-1.el9"):
        assert text in findings


@pytest.mark.asyncio
async def test_rebuild_verification_fix_in_progress_requests_clarification(monkeypatch, tmp_path):
    """A fix in progress in the stream stops the rebuild and informs the user."""

    @asynccontextmanager
    async def tools(*args, **kwargs):
        yield []

    async def details(*args, **kwargs):
        return {"fields": {FIXED_IN_BUILD_CUSTOM_FIELD: "dep-1-1.el9"}}

    async def check(request):
        return VerificationOutcome(
            VerificationVerdict.CLARIFICATION,
            request.fixed_dependency,
            reason=VerificationReason.FIX_IN_PROGRESS_IN_STREAM,
            details=VerificationDetails(tags=("rhel-9.8.0-candidate",)),
        )

    async def run_verification(workflow, state):
        state.raw_downstream_component = None
        state.target_branch = "rhel-9.8"
        state.triage_result = TriageOutputSchema(
            resolution=Resolution.REBUILD,
            data=RebuildData(
                jira_issue=state.jira_issue,
                package="pkg",
                fix_version="rhel-9.8.z",
                dependency_issue="RHEL-DEP",
                dependency_component="dep",
            ),
        )
        next_step = await workflow.steps["verify_rebuild_buildroot"].handler(state)
        assert next_step == "comment_in_jira"
        return flexmock(state=state)

    flexmock(t_agent).should_receive("mcp_tools").replace_with(tools)
    flexmock(t_agent).should_receive("get_mock_local_tool_env").and_return(None)
    flexmock(t_agent).should_receive("run_tool").replace_with(details)
    flexmock(t_agent).should_receive("verify_package_built_with_fixed_dependency").replace_with(check)
    flexmock(t_agent).should_receive("check_build_in_buildroot").never()

    async def resolve(_nvr):
        return BrewBuild({"name": "dep", "epoch": 0, "version": "1", "release": "1.el9"})

    monkeypatch.setattr(t_agent, "resolve_brew_build", resolve)
    monkeypatch.setattr(t_agent.Workflow, "run", run_verification)
    monkeypatch.setenv("GIT_REPO_BASEPATH", str(tmp_path))

    state = await run_workflow("RHEL-REBUILD", True, lambda *_: flexmock())

    assert state.triage_result.resolution == Resolution.CLARIFICATION_NEEDED
    findings = state.triage_result.data.findings
    assert "rhel-9.8.0-candidate" in findings
    assert "fix appears to be in progress" in findings
    assert "may have to update the referencing issue" in state.triage_result.data.additional_info_needed


@pytest.mark.asyncio
async def test_rebuild_verification_builds_not_in_stream_request_clarification(monkeypatch, tmp_path):
    """Build references outside the fix version's stream clarify, never rebuild."""

    @asynccontextmanager
    async def tools(*args, **kwargs):
        yield []

    async def details(*args, **kwargs):
        return {"fields": {FIXED_IN_BUILD_CUSTOM_FIELD: "dep-1-1.el9"}}

    async def check(request):
        return VerificationOutcome(
            VerificationVerdict.CLARIFICATION,
            request.fixed_dependency,
            reason=VerificationReason.BUILDS_NOT_IN_STREAM,
            details=VerificationDetails(
                references=("RHEL-1 (pkg-1-1.el9)",),
                branch="rhel-9.8.0",
            ),
        )

    async def run_verification(workflow, state):
        state.raw_downstream_component = None
        state.target_branch = "rhel-9.8"
        state.triage_result = TriageOutputSchema(
            resolution=Resolution.REBUILD,
            data=RebuildData(
                jira_issue=state.jira_issue,
                package="pkg",
                fix_version="rhel-9.8.z",
                dependency_issue="RHEL-DEP",
                dependency_component="dep",
            ),
        )
        next_step = await workflow.steps["verify_rebuild_buildroot"].handler(state)
        assert next_step == "comment_in_jira"
        return flexmock(state=state)

    flexmock(t_agent).should_receive("mcp_tools").replace_with(tools)
    flexmock(t_agent).should_receive("get_mock_local_tool_env").and_return(None)
    flexmock(t_agent).should_receive("run_tool").replace_with(details)
    flexmock(t_agent).should_receive("verify_package_built_with_fixed_dependency").replace_with(check)
    flexmock(t_agent).should_receive("check_build_in_buildroot").never()

    async def resolve(_nvr):
        return BrewBuild({"name": "dep", "epoch": 0, "version": "1", "release": "1.el9"})

    monkeypatch.setattr(t_agent, "resolve_brew_build", resolve)
    monkeypatch.setattr(t_agent.Workflow, "run", run_verification)
    monkeypatch.setenv("GIT_REPO_BASEPATH", str(tmp_path))

    state = await run_workflow("RHEL-REBUILD", True, lambda *_: flexmock())

    assert state.triage_result.resolution == Resolution.CLARIFICATION_NEEDED
    findings = state.triage_result.data.findings
    assert "RHEL-1 (pkg-1-1.el9)" in findings
    assert "outside this ticket's release stream" in findings


@pytest.mark.asyncio
async def test_rebuild_verification_unhandled_reason_requests_clarification(monkeypatch, tmp_path):
    """A new clarification reason must never fall through to a rebuild."""

    @asynccontextmanager
    async def tools(*args, **kwargs):
        yield []

    async def details(*args, **kwargs):
        return {"fields": {FIXED_IN_BUILD_CUSTOM_FIELD: "dep-1-1.el9"}}

    async def check(request):
        return VerificationOutcome(
            VerificationVerdict.CLARIFICATION,
            request.fixed_dependency,
            reason=VerificationReason.STREAM_VERIFICATION_UNAVAILABLE,
        )

    async def run_verification(workflow, state):
        state.raw_downstream_component = None
        state.target_branch = "rhel-9.8"
        state.triage_result = TriageOutputSchema(
            resolution=Resolution.REBUILD,
            data=RebuildData(
                jira_issue=state.jira_issue,
                package="pkg",
                fix_version="rhel-9.8.z",
                dependency_issue="RHEL-DEP",
                dependency_component="dep",
            ),
        )
        next_step = await workflow.steps["verify_rebuild_buildroot"].handler(state)
        assert next_step == "comment_in_jira"
        return flexmock(state=state)

    flexmock(t_agent).should_receive("mcp_tools").replace_with(tools)
    flexmock(t_agent).should_receive("get_mock_local_tool_env").and_return(None)
    flexmock(t_agent).should_receive("run_tool").replace_with(details)
    flexmock(t_agent).should_receive("verify_package_built_with_fixed_dependency").replace_with(check)
    # The buildroot check must never run: no rebuild conclusion may be drawn.
    flexmock(t_agent).should_receive("check_build_in_buildroot").never()

    async def resolve(_nvr):
        return BrewBuild({"name": "dep", "epoch": 0, "version": "1", "release": "1.el9"})

    monkeypatch.setattr(t_agent, "resolve_brew_build", resolve)
    monkeypatch.setattr(t_agent.Workflow, "run", run_verification)
    monkeypatch.setenv("GIT_REPO_BASEPATH", str(tmp_path))

    state = await run_workflow("RHEL-REBUILD", True, lambda *_: flexmock())

    assert state.triage_result.resolution == Resolution.CLARIFICATION_NEEDED
    findings = state.triage_result.data.findings
    for text in ("dep", "unhandled outcome", "stream_verification_unavailable"):
        assert text in findings
    assert "RHEL-DEP" in findings
    assert "dep-1-1.el9" in findings


@pytest.mark.asyncio
@pytest.mark.parametrize("priority", [False, True])
async def test_triage_poller_promotes_due_retries_before_dequeue(_mock_env_vars_redis, priority):
    client = flexmock()
    events = []
    payload = Task.from_issue("RHEL-1", user_triggered=priority).model_dump_json()

    async def promote(redis, key, target):
        assert redis is client
        assert key == "triage_queue_delayed"
        expected = "triage_queue_todo" if priority else "triage_queue"
        assert target(payload) == expected
        events.append("promote")

    async def dequeue(queues, timeout):
        assert queues == ["triage_queue_todo", "triage_queue"]
        assert timeout == 5
        events.append("dequeue")
        return b"triage_queue", payload.encode()

    flexmock(t_agent).should_receive("promote_due_tasks").replace_with(promote).once()
    client.should_receive("brpop").replace_with(dequeue).once()
    process = await _capture_process_task(main, client)
    assert await process.poll_fn() == (b"triage_queue", payload.encode())
    assert events == ["promote", "dequeue"]


def test_validate_triage_output_rejects_dependency_flavored_already_fixed():
    answer = {
        "resolution": "already-fixed",
        "data": {
            "explanation": "A completed rebuild issue exists.",
            "package": "foo",
            "package_nvr": "foo-1.0-2.el9",
            "package_issue_key": "RHEL-3",
            "target_version": "1.0",
            "dependency_issue_key": "RHEL-2",
            "required_dependency_nvr": "golang-1.26.4-1.el9",
            "used_dependency_nvr": "golang-1.26.4-1.el9",
        },
    }

    with pytest.raises(ValueError, match="internal verified outcome"):
        validate_triage_output(json.dumps(answer), jira_issue="RHEL-1")


# --- not-directly-vulnerable (dynamic dependency) tests ---


def test_validate_triage_output_rejects_direct_not_directly_vulnerable():
    """The resolution is internal: the LLM must not emit it directly."""
    answer = {
        "resolution": "not-directly-vulnerable",
        "data": {
            "package": "foo",
            "jira_issue": "RHEL-1",
            "dependency_component": "openssl",
        },
    }

    with pytest.raises(ValueError, match="set by the workflow"):
        validate_triage_output(json.dumps(answer), jira_issue="RHEL-1")


def test_not_directly_vulnerable_maps_to_terminal_label():
    assert (
        t_agent._RESOLUTION_TO_LABEL[Resolution.NOT_DIRECTLY_VULNERABLE]
        == JiraLabels.TRIAGED_NOT_DIRECTLY_VULNERABLE
    )


def test_not_directly_vulnerable_label_is_terminal():
    """The terminal label must block duplicate re-triage like other outcomes."""
    assert _terminal_ymir_labels([JiraLabels.TRIAGED_NOT_DIRECTLY_VULNERABLE.value]) == [
        JiraLabels.TRIAGED_NOT_DIRECTLY_VULNERABLE.value
    ]


def test_not_directly_vulnerable_comment_is_always_posted():
    """Without a comment the invisible no-rebuild result would never be seen."""
    assert _should_update_jira(resolution=Resolution.NOT_DIRECTLY_VULNERABLE, user_triggered=False) is True


def test_not_directly_vulnerable_is_not_dispatched_or_reproduced():
    """No downstream queue and no reproducer exist for the resolution."""
    assert Resolution.NOT_DIRECTLY_VULNERABLE not in t_agent._REPRODUCER_ELIGIBLE_RESOLUTIONS
    assert Resolution.NOT_DIRECTLY_VULNERABLE not in POSTPONED_RESOLUTIONS
    # The main dispatch tuple (REBASE/BACKPORT/REBUILD/CLARIFICATION/OPEN_ENDED)
    # does not include the resolution, so no queue is selected for it.
    assert Resolution.NOT_DIRECTLY_VULNERABLE not in (
        Resolution.REBASE,
        Resolution.BACKPORT,
        Resolution.REBUILD,
        Resolution.CLARIFICATION_NEEDED,
        Resolution.OPEN_ENDED_ANALYSIS,
    )


def _applicability_response_json(**overrides):
    payload = {
        "is_affected": True,
        "explanation": "The vulnerable code is in libdep's shared object, loaded at runtime.",
        "confidence": {"level": "high", "reason": "DT_NEEDED evidence"},
        "delivery": "runtime_shared_library",
        "header_or_abi_exposure": False,
        "delivery_evidence": "readelf -d shows libdep.so.3 in DT_NEEDED",
        "linked_sonames": ["libdep.so.3()(64bit)"],
    }
    payload.update(overrides)
    return json.dumps(payload)


def _fake_applicability_agent(response_json):
    async def agent_run(*_args, **_kwargs):
        return flexmock(last_message=flexmock(text=response_json))

    agent = flexmock()
    agent.should_receive("run").replace_with(agent_run)
    return agent


def _failing_applicability_agent():
    async def agent_run(*_args, **_kwargs):
        raise RuntimeError("applicability agent failed")

    agent = flexmock()
    agent.should_receive("run").replace_with(agent_run)
    return agent


async def _run_applicability_step(
    monkeypatch,
    tmp_path,
    *,
    triage_result,
    agent,
    expected_step,
    dep_fixed_build="dep-2-1.el9",
    dep_lookup_error=None,
    dep_security=None,
):
    """Drive the nested check_cve_applicability handler through run_workflow."""

    @asynccontextmanager
    async def tools(*args, **kwargs):
        yield []

    async def clone(**_kwargs):
        return (tmp_path / "clone", tmp_path / "src", True, None)

    async def _mock_run_tool(name, **kwargs):
        assert name == "get_jira_details"
        assert kwargs["issue_key"] == "RHEL-DEP"
        if dep_lookup_error is not None:
            raise dep_lookup_error
        fields = {}
        if dep_security != "__absent__":
            fields["security"] = dep_security
        fields[FIXED_IN_BUILD_CUSTOM_FIELD] = dep_fixed_build
        return {"fields": fields}

    async def run_applicability(workflow, state):
        state.target_branch = "rhel-9.8"
        state.target_branch_exists = True
        state.triage_result = triage_result(jira_issue=state.jira_issue)
        next_step = await workflow.steps["check_cve_applicability"].handler(state)
        assert next_step == expected_step
        return flexmock(state=state)

    flexmock(t_agent).should_receive("mcp_tools").replace_with(tools)
    flexmock(t_agent).should_receive("get_mock_local_tool_env").and_return(None)
    flexmock(agent_tasks).should_receive("clone_and_prep_sources").replace_with(clone)
    flexmock(t_agent).should_receive("create_applicability_agent").and_return(agent)
    flexmock(t_agent).should_receive("run_tool").replace_with(_mock_run_tool)
    monkeypatch.setattr(t_agent.Workflow, "run", run_applicability)
    monkeypatch.setenv("GIT_REPO_BASEPATH", str(tmp_path))

    return await run_workflow("RHEL-DYNAMIC", True, lambda *_: flexmock())


@pytest.mark.asyncio
async def test_applicability_dynamic_dependency_converts_rebuild(monkeypatch, tmp_path):
    """A dynamic consumer resolves as not-directly-vulnerable, no rebuild queued."""
    agent = _fake_applicability_agent(_applicability_response_json())

    def triage_result(jira_issue):
        return TriageOutputSchema(
            resolution=Resolution.REBUILD,
            data=RebuildData(
                jira_issue=jira_issue,
                package="pkg",
                fix_version="rhel-9.8.z",
                cve_id="CVE-2026-12345",
                dependency_issue="RHEL-DEP",
                dependency_component="dep",
            ),
        )

    state = await _run_applicability_step(
        monkeypatch,
        tmp_path,
        triage_result=triage_result,
        agent=agent,
        expected_step="comment_in_jira",
    )

    assert state.triage_result.resolution == Resolution.NOT_DIRECTLY_VULNERABLE
    data = state.triage_result.data
    assert isinstance(data, NotDirectlyVulnerableData)
    assert data.package == "pkg"
    assert data.dependency_component == "dep"
    assert data.dependency_issue == "RHEL-DEP"
    assert data.cve_id == "CVE-2026-12345"
    assert data.fix_version == "rhel-9.8.z"
    assert data.delivery == DeliveryMode.RUNTIME_SHARED_LIBRARY
    assert "shared object" in data.justification
    assert data.evidence == "readelf -d shows libdep.so.3 in DT_NEEDED"
    # This path returns straight to comment_in_jira, so the fixed build and
    # the linked sonames must already be recorded: the published comment has
    # to name both.
    assert data.dependency_nevr == "dep-2-1.el9"
    assert data.linked_sonames == ["libdep.so.3()(64bit)"]
    comment = state.triage_result.format_for_comment()
    assert "dep-2-1.el9" in comment
    assert "*Linked Library*: libdep.so.3()(64bit)" in comment
    # The applicability verdict and sonames were recorded on the state.
    assert state.applicability_delivery == DeliveryMode.RUNTIME_SHARED_LIBRARY
    assert state.applicability_header_exposure is False
    assert state.applicability_linked_sonames == ["libdep.so.3()(64bit)"]


@pytest.mark.asyncio
async def test_applicability_shortcut_enrichment_is_best_effort(monkeypatch, tmp_path):
    """A failing fixed-build lookup or absent sonames never blocks resolution.

    The comment enrichment (fixed build, linked sonames) is informative only:
    a Jira outage during the lookup must still resolve the ticket, and the
    comment simply references the dependency issue without either detail.
    """
    from beeai_framework.tools import ToolError

    agent = _fake_applicability_agent(_applicability_response_json(linked_sonames=[]))

    def triage_result(jira_issue):
        return TriageOutputSchema(
            resolution=Resolution.REBUILD,
            data=RebuildData(
                jira_issue=jira_issue,
                package="pkg",
                fix_version="rhel-9.8.z",
                dependency_issue="RHEL-DEP",
                dependency_component="dep",
            ),
        )

    state = await _run_applicability_step(
        monkeypatch,
        tmp_path,
        triage_result=triage_result,
        agent=agent,
        expected_step="comment_in_jira",
        dep_lookup_error=ToolError("jira unavailable"),
    )

    assert state.triage_result.resolution == Resolution.NOT_DIRECTLY_VULNERABLE
    data = state.triage_result.data
    assert isinstance(data, NotDirectlyVulnerableData)
    assert data.dependency_nevr is None
    assert data.linked_sonames == []
    comment = state.triage_result.format_for_comment()
    assert "RHEL-DEP" in comment
    assert "*Linked Library*" not in comment


@pytest.mark.asyncio
async def test_applicability_shortcut_ignores_malformed_fixed_in_build(monkeypatch, tmp_path):
    """A malformed Fixed in Build value is treated as absent, never fatal.

    Jira returns numbers or nested objects for malformed data; the comment
    enrichment must degrade to an unnamed build rather than failing
    validation of the terminal result before it is posted.
    """
    agent = _fake_applicability_agent(_applicability_response_json())

    def triage_result(jira_issue):
        return TriageOutputSchema(
            resolution=Resolution.REBUILD,
            data=RebuildData(
                jira_issue=jira_issue,
                package="pkg",
                fix_version="rhel-9.8.z",
                dependency_issue="RHEL-DEP",
                dependency_component="dep",
            ),
        )

    for bad_value in (12345, ["dep-2-1.el9"], {"nvr": "dep-2-1.el9"}, "   "):
        state = await _run_applicability_step(
            monkeypatch,
            tmp_path,
            triage_result=triage_result,
            agent=agent,
            expected_step="comment_in_jira",
            dep_fixed_build=bad_value,
        )

        assert state.triage_result.resolution == Resolution.NOT_DIRECTLY_VULNERABLE, bad_value
        data = state.triage_result.data
        assert isinstance(data, NotDirectlyVulnerableData)
        assert data.dependency_nevr is None, bad_value
        assert "RHEL-DEP" in state.triage_result.format_for_comment()


@pytest.mark.asyncio
async def test_applicability_shortcut_omits_build_of_restricted_dependency(monkeypatch, tmp_path):
    """A build from a security-restricted dependency issue is not republished.

    The lookup runs with the service account, which can read restricted
    issues; the comment is visible to every Red Hat employee. The build is
    omitted (as is anything whose security metadata is missing entirely)
    without changing the resolution.
    """
    agent = _fake_applicability_agent(_applicability_response_json())

    def triage_result(jira_issue):
        return TriageOutputSchema(
            resolution=Resolution.REBUILD,
            data=RebuildData(
                jira_issue=jira_issue,
                package="pkg",
                fix_version="rhel-9.8.z",
                dependency_issue="RHEL-DEP",
                dependency_component="dep",
            ),
        )

    for dep_security in (
        {"id": "10000", "name": "Security Team Only", "description": "restricted"},
        "__absent__",  # security metadata missing from the response
    ):
        state = await _run_applicability_step(
            monkeypatch,
            tmp_path,
            triage_result=triage_result,
            agent=agent,
            expected_step="comment_in_jira",
            dep_security=dep_security,
        )

        assert state.triage_result.resolution == Resolution.NOT_DIRECTLY_VULNERABLE, dep_security
        data = state.triage_result.data
        assert isinstance(data, NotDirectlyVulnerableData)
        assert data.dependency_nevr is None, dep_security
        comment = state.triage_result.format_for_comment()
        assert "dep-2-1.el9" not in comment


@pytest.mark.asyncio
async def test_applicability_dynamic_dependency_with_requested_rebuild_clarifies(monkeypatch, tmp_path):
    """An explicitly requested rebuild is confirmed by a human, never silently closed."""
    agent = _fake_applicability_agent(_applicability_response_json())

    def triage_result(jira_issue):
        return TriageOutputSchema(
            resolution=Resolution.REBUILD,
            data=RebuildData(
                jira_issue=jira_issue,
                package="pkg",
                fix_version="rhel-9.8.z",
                cve_id="CVE-2026-12345",
                dependency_issue="RHEL-DEP",
                dependency_component="dep",
                rebuild_requested=True,
            ),
        )

    state = await _run_applicability_step(
        monkeypatch,
        tmp_path,
        triage_result=triage_result,
        agent=agent,
        expected_step="comment_in_jira",
    )

    assert state.triage_result.resolution == Resolution.CLARIFICATION_NEEDED
    assert isinstance(state.triage_result.data, ClarificationNeededData)
    assert "explicitly requests a rebuild" in state.triage_result.data.findings


@pytest.mark.asyncio
async def test_applicability_header_exposure_keeps_rebuild(monkeypatch, tmp_path):
    """Header/ABI exposure requires a rebuild even for a dynamically linked library."""
    agent = _fake_applicability_agent(_applicability_response_json(header_or_abi_exposure=True))

    def triage_result(jira_issue):
        return TriageOutputSchema(
            resolution=Resolution.REBUILD,
            data=RebuildData(
                jira_issue=jira_issue,
                package="pkg",
                fix_version="rhel-9.8.z",
                dependency_issue="RHEL-DEP",
                dependency_component="dep",
            ),
        )

    state = await _run_applicability_step(
        monkeypatch,
        tmp_path,
        triage_result=triage_result,
        agent=agent,
        expected_step="verify_rebuild_buildroot",
    )

    assert state.triage_result.resolution == Resolution.REBUILD
    assert state.applicability_header_exposure is True


@pytest.mark.asyncio
async def test_applicability_shortcut_requires_delivery_evidence(monkeypatch, tmp_path):
    """Without recorded delivery evidence the verdict falls through to the verifier."""
    agent = _fake_applicability_agent(_applicability_response_json(delivery_evidence=None))

    def triage_result(jira_issue):
        return TriageOutputSchema(
            resolution=Resolution.REBUILD,
            data=RebuildData(
                jira_issue=jira_issue,
                package="pkg",
                fix_version="rhel-9.8.z",
                dependency_issue="RHEL-DEP",
                dependency_component="dep",
            ),
        )

    state = await _run_applicability_step(
        monkeypatch,
        tmp_path,
        triage_result=triage_result,
        agent=agent,
        expected_step="verify_rebuild_buildroot",
    )

    assert state.triage_result.resolution == Resolution.REBUILD
    assert state.applicability_delivery == DeliveryMode.RUNTIME_SHARED_LIBRARY


@pytest.mark.asyncio
async def test_applicability_shortcut_requires_explicit_header_assessment(monkeypatch, tmp_path):
    """An omitted header/ABI exposure (None) must not read as "verified absent"."""
    agent = _fake_applicability_agent(_applicability_response_json(header_or_abi_exposure=None))

    def triage_result(jira_issue):
        return TriageOutputSchema(
            resolution=Resolution.REBUILD,
            data=RebuildData(
                jira_issue=jira_issue,
                package="pkg",
                fix_version="rhel-9.8.z",
                dependency_issue="RHEL-DEP",
                dependency_component="dep",
            ),
        )

    state = await _run_applicability_step(
        monkeypatch,
        tmp_path,
        triage_result=triage_result,
        agent=agent,
        expected_step="verify_rebuild_buildroot",
    )

    assert state.triage_result.resolution == Resolution.REBUILD
    assert state.applicability_header_exposure is None


@pytest.mark.asyncio
async def test_applicability_dynamic_postponed_dependency_resolves_immediately(monkeypatch, tmp_path):
    """A dynamic consumer does not wait for the dependency build to ship."""
    agent = _fake_applicability_agent(_applicability_response_json())

    def triage_result(jira_issue):
        return TriageOutputSchema(
            resolution=Resolution.POSTPONED_DEPENDENCY,
            data=PostponedData(
                summary="Rebuild of pkg waiting for dep to ship",
                pending_issues=["RHEL-DEP"],
                jira_issue=jira_issue,
                blocker_references=["RHEL-DEP"],
                package="pkg",
                fix_version="rhel-9.8.z",
                cve_id="CVE-2026-12345",
                dependency_issue="RHEL-DEP",
                dependency_component="dep",
            ),
        )

    state = await _run_applicability_step(
        monkeypatch,
        tmp_path,
        triage_result=triage_result,
        agent=agent,
        expected_step="comment_in_jira",
    )

    assert state.triage_result.resolution == Resolution.NOT_DIRECTLY_VULNERABLE
    assert isinstance(state.triage_result.data, NotDirectlyVulnerableData)
    assert state.triage_result.data.dependency_component == "dep"


@pytest.mark.asyncio
async def test_applicability_dynamic_postponed_with_requested_rebuild_clarifies(monkeypatch, tmp_path):
    """An explicit rebuild request carried by a postponement is confirmed, not closed."""
    agent = _fake_applicability_agent(_applicability_response_json())

    def triage_result(jira_issue):
        return TriageOutputSchema(
            resolution=Resolution.POSTPONED_DEPENDENCY,
            data=PostponedData(
                summary="Rebuild of pkg waiting for dep to ship",
                pending_issues=["RHEL-DEP"],
                jira_issue=jira_issue,
                blocker_references=["RHEL-DEP"],
                package="pkg",
                fix_version="rhel-9.8.z",
                cve_id="CVE-2026-12345",
                dependency_issue="RHEL-DEP",
                dependency_component="dep",
                rebuild_requested=True,
            ),
        )

    state = await _run_applicability_step(
        monkeypatch,
        tmp_path,
        triage_result=triage_result,
        agent=agent,
        expected_step="comment_in_jira",
    )

    assert state.triage_result.resolution == Resolution.CLARIFICATION_NEEDED
    assert isinstance(state.triage_result.data, ClarificationNeededData)
    assert "explicitly requests a rebuild" in state.triage_result.data.findings


@pytest.mark.asyncio
async def test_applicability_dynamic_clarification_with_requested_rebuild_clarifies(monkeypatch, tmp_path):
    """An explicit rebuild request carried by a clarification is confirmed, not closed."""
    agent = _fake_applicability_agent(_applicability_response_json())

    def triage_result(jira_issue):
        return TriageOutputSchema(
            resolution=Resolution.CLARIFICATION_NEEDED,
            data=ClarificationNeededData(
                findings="The dependency tracker could not be verified.",
                additional_info_needed="Confirm the dependency issue key.",
                jira_issue=jira_issue,
                package="pkg",
                fix_version="rhel-9.8.z",
                cve_id="CVE-2026-12345",
                dependency_component="dep",
                rebuild_requested=True,
            ),
        )

    state = await _run_applicability_step(
        monkeypatch,
        tmp_path,
        triage_result=triage_result,
        agent=agent,
        expected_step="comment_in_jira",
    )

    assert state.triage_result.resolution == Resolution.CLARIFICATION_NEEDED
    assert isinstance(state.triage_result.data, ClarificationNeededData)
    # The clarification was rewritten to ask about the rebuild request.
    assert "explicitly requests a rebuild" in state.triage_result.data.findings


@pytest.mark.asyncio
async def test_applicability_failure_keeps_rebuild_path(monkeypatch, tmp_path):
    """Without an applicability verdict the resolution is not converted."""
    agent = _failing_applicability_agent()

    def triage_result(jira_issue):
        return TriageOutputSchema(
            resolution=Resolution.REBUILD,
            data=RebuildData(
                jira_issue=jira_issue,
                package="pkg",
                fix_version="rhel-9.8.z",
                dependency_issue="RHEL-DEP",
                dependency_component="dep",
            ),
        )

    state = await _run_applicability_step(
        monkeypatch,
        tmp_path,
        triage_result=triage_result,
        agent=agent,
        expected_step="verify_rebuild_buildroot",
    )

    assert state.triage_result.resolution == Resolution.REBUILD
    assert state.applicability_check_skipped is True
    assert state.applicability_delivery is None


async def _run_rebuild_verification_step(
    monkeypatch,
    tmp_path,
    *,
    applicability_delivery=None,
    applicability_header_exposure=False,
    applicability_delivery_evidence=None,
    applicability_linked_sonames=(),
    fixed_in_build="dep-1-1.el9",
    dep_status="In Progress",
    verdict,
    buildroot_in_buildroot=True,
    rebuild_requested=False,
    clone_error=None,
    failed_clone_branches=None,
    target_branch="rhel-9.8",
    target_branch_exists=None,
):
    """Drive the nested verify_rebuild_buildroot handler through run_workflow."""

    @asynccontextmanager
    async def tools(*args, **kwargs):
        yield [flexmock(name="clone_repository")]

    async def details(*args, **kwargs):
        if args and args[0] == "clone_repository":
            captured.setdefault("clone_branches", []).append(kwargs.get("branch"))
            if clone_error is not None:
                raise clone_error
            if failed_clone_branches and kwargs.get("branch") in failed_clone_branches:
                raise ToolError(f"clone failed: branch {kwargs.get('branch')} not found")
            # Simulate the gateway-side clone: materialize a minimal spec into
            # the clone path and record the repository/branch asked for.
            clone_path = Path(kwargs["clone_path"])
            clone_path.mkdir(parents=True, exist_ok=True)
            (clone_path / "pkg.spec").write_text(
                "Name: pkg\nVersion: 1.0\nRelease: 1%{?dist}\nSummary: s\nLicense: MIT\n\n"
                "%description\ns\n\n%files\n"
            )
            captured["clone_repository"] = kwargs["repository"]
            return None
        return {
            "fields": {
                "security": None,
                "status": {"name": dep_status},
                FIXED_IN_BUILD_CUSTOM_FIELD: fixed_in_build,
            }
        }

    captured = {}

    async def check(request):
        captured["delivery"] = request.delivery
        captured["dependency_component"] = request.dependency_component
        captured["spec_path"] = request.spec_path
        captured["applicability_header_exposure"] = request.applicability_header_exposure
        return verdict(request)

    async def run_verification(workflow, state):
        state.raw_downstream_component = None
        state.target_branch = target_branch
        state.target_branch_exists = target_branch_exists
        state.applicability_delivery = applicability_delivery
        state.applicability_header_exposure = applicability_header_exposure
        state.applicability_delivery_evidence = applicability_delivery_evidence
        state.applicability_linked_sonames = list(applicability_linked_sonames)
        state.triage_result = TriageOutputSchema(
            resolution=Resolution.REBUILD,
            data=RebuildData(
                jira_issue=state.jira_issue,
                package="pkg",
                fix_version="rhel-9.8.z",
                cve_id="CVE-2026-12345",
                dependency_issue="RHEL-DEP",
                dependency_component="dep",
                rebuild_requested=rebuild_requested,
            ),
        )
        next_step = await workflow.steps["verify_rebuild_buildroot"].handler(state)
        captured["next_step"] = next_step
        return flexmock(state=state)

    flexmock(t_agent).should_receive("mcp_tools").replace_with(tools)
    flexmock(t_agent).should_receive("get_mock_local_tool_env").and_return(None)
    flexmock(t_agent).should_receive("run_tool").replace_with(details)
    flexmock(t_agent).should_receive("verify_package_built_with_fixed_dependency").replace_with(check)

    async def buildroot(*_args, **_kwargs):
        return buildroot_in_buildroot

    flexmock(t_agent).should_receive("check_build_in_buildroot").replace_with(buildroot)

    async def resolve(_nvr):
        return _brew_build("dep-1-1.el9")

    monkeypatch.setattr(t_agent, "resolve_brew_build", resolve)
    monkeypatch.setattr(t_agent.Workflow, "run", run_verification)
    monkeypatch.setenv("GIT_REPO_BASEPATH", str(tmp_path))

    state = await run_workflow("RHEL-REBUILD", True, lambda *_: flexmock())
    return state, captured


@pytest.mark.asyncio
async def test_rebuild_verification_dynamic_verdict_resolves_not_directly_vulnerable(monkeypatch, tmp_path):
    """The verifier's dynamic verdict converts the rebuild without queueing it."""

    def verdict(request):
        return VerificationOutcome(
            VerificationVerdict.NOT_DIRECTLY_VULNERABLE,
            request.fixed_dependency,
            reason=VerificationReason.VULNERABLE_CODE_IN_DYNAMIC_DEPENDENCY,
            details=VerificationDetails(linked_sonames=("libdep.so.3()(64bit)",)),
            report=VerificationReport(references=(), fixed_dependency=request.fixed_dependency),
        )

    state, captured = await _run_rebuild_verification_step(
        monkeypatch, tmp_path, verdict=verdict, buildroot_in_buildroot=False
    )

    assert captured["next_step"] == "comment_in_jira"
    # No applicability verdict: the request carries UNKNOWN and the verifier
    # computed the structural link mode itself.
    assert captured["delivery"] == DeliveryMode.UNKNOWN
    assert captured["dependency_component"] == "dep"
    # No applicability clone exists (non-CVE path), so the spec comes from the
    # dist-git clone performed for the link-mode classifier.
    assert captured["spec_path"] is not None
    assert captured["spec_path"].name == "pkg.spec"
    assert "rpms/pkg" in captured["clone_repository"]
    assert captured["clone_branches"] == ["rhel-9.8"]
    # The tri-state header exposure from the state reaches the verifier.
    assert captured["applicability_header_exposure"] is False
    assert state.triage_result.resolution == Resolution.NOT_DIRECTLY_VULNERABLE
    data = state.triage_result.data
    assert isinstance(data, NotDirectlyVulnerableData)
    assert data.package == "pkg"
    assert data.dependency_component == "dep"
    assert data.dependency_issue == "RHEL-DEP"
    assert data.dependency_nevr == "dep-1-1.el9"
    assert data.cve_id == "CVE-2026-12345"
    assert data.linked_sonames == ["libdep.so.3()(64bit)"]
    assert "dynamically linked" in data.justification


@pytest.mark.asyncio
async def test_spec_clone_pending_zstream_falls_back_to_centos_stream(monkeypatch, tmp_path):
    """A missing current-stream branch falls back to the CentOS Stream spec."""

    async def not_older(*_args):
        return False

    monkeypatch.setattr(t_agent, "is_older_zstream", not_older)

    def verdict(request):
        assert request.spec_path is not None
        return VerificationOutcome(VerificationVerdict.REBUILD_NEEDED, request.fixed_dependency)

    state, captured = await _run_rebuild_verification_step(
        monkeypatch,
        tmp_path,
        verdict=verdict,
        buildroot_in_buildroot=True,
        failed_clone_branches={"rhel-9.8"},
        target_branch_exists=False,
    )
    assert state.triage_result.resolution == Resolution.REBUILD
    # The pending z-stream branch falls back to current CentOS Stream packaging.
    assert captured["clone_branches"] == ["rhel-9.8", "c9s"]
    assert "rpms/pkg" in captured["clone_repository"]


@pytest.mark.asyncio
async def test_spec_clone_older_zstream_uses_historical_base_commit(monkeypatch, tmp_path):
    """An old z-stream never analyzes today's Stream spec.

    The historical base commit comes from the latest candidate build, the
    same rule the applicability path uses when the target branch is missing.
    """
    import os
    import subprocess

    async def older(*_args):
        return True

    async def fake_latest_candidate(package, branch):
        # Build the "repository" the clone mock will leave in place: a real
        # git repo whose HEAD is the historical base the helper must check out.
        repo_dir = Path(os.environ["GIT_REPO_BASEPATH"]) / "applicability" / "RHEL-REBUILD" / "pkg-spec-clone"
        repo_dir.mkdir(parents=True, exist_ok=True)
        (repo_dir / "pkg.spec").write_text(
            "Name: pkg\nVersion: 1.0\nRelease: 1%{?dist}\nSummary: s\nLicense: MIT\n\n"
            "%description\ns\n\n%files\n"
        )
        for cmd in (
            ["git", "init", "-q"],
            ["git", "config", "user.email", "test@example.com"],
            ["git", "config", "user.name", "Test"],
            ["git", "add", "pkg.spec"],
            ["git", "commit", "-q", "-m", "spec"],
        ):
            subprocess.run(cmd, cwd=repo_dir, check=True)
        sha = (
            subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo_dir, check=True, capture_output=True)
            .stdout.decode()
            .strip()
        )
        return None, sha

    monkeypatch.setattr(t_agent, "is_older_zstream", older)
    monkeypatch.setattr(t_agent, "get_latest_candidate_build", fake_latest_candidate)

    def verdict(request):
        return VerificationOutcome(VerificationVerdict.REBUILD_NEEDED, request.fixed_dependency)

    state, captured = await _run_rebuild_verification_step(
        monkeypatch,
        tmp_path,
        verdict=verdict,
        buildroot_in_buildroot=True,
        failed_clone_branches={"rhel-9.8"},
        target_branch_exists=False,
    )
    assert state.triage_result.resolution == Resolution.REBUILD
    # Target branch missing + older z-stream: all refs fetched (no branch),
    # never the current c9s packaging, and the base commit was checked out.
    assert captured["clone_branches"] == ["rhel-9.8", None]
    assert captured["spec_path"] is not None
    assert captured["spec_path"].name == "pkg.spec"


@pytest.mark.asyncio
async def test_spec_clone_older_zstream_without_base_commit_degrades(monkeypatch, tmp_path):
    """Without a resolvable historical base the linkage stays unverified."""

    async def older(*_args):
        return True

    async def fake_latest_candidate(_package, _branch):
        return None, None

    monkeypatch.setattr(t_agent, "is_older_zstream", older)
    monkeypatch.setattr(t_agent, "get_latest_candidate_build", fake_latest_candidate)

    def verdict(request):
        assert request.spec_path is None
        return VerificationOutcome(VerificationVerdict.REBUILD_NEEDED, request.fixed_dependency)

    state, captured = await _run_rebuild_verification_step(
        monkeypatch,
        tmp_path,
        verdict=verdict,
        buildroot_in_buildroot=True,
        failed_clone_branches={"rhel-9.8"},
        target_branch_exists=False,
    )
    assert state.triage_result.resolution == Resolution.REBUILD
    # The target branch failed and no Stream branch may be tried: only one
    # clone attempt for an older z-stream without a historical base.
    assert captured["clone_branches"] == ["rhel-9.8"]


@pytest.mark.asyncio
async def test_rebuild_verification_spec_clone_failure_degrades(monkeypatch, tmp_path):
    """A failed dist-git clone keeps the normal rebuild verification path."""
    from beeai_framework.tools import ToolError

    async def not_older(*_args):
        return False

    monkeypatch.setattr(t_agent, "is_older_zstream", not_older)

    def verdict(request):
        assert request.spec_path is None
        return VerificationOutcome(VerificationVerdict.REBUILD_NEEDED, request.fixed_dependency)

    state, captured = await _run_rebuild_verification_step(
        monkeypatch,
        tmp_path,
        verdict=verdict,
        buildroot_in_buildroot=True,
        clone_error=ToolError("clone failed: repository not found"),
    )
    assert state.triage_result.resolution == Resolution.REBUILD
    assert captured["next_step"] in ("consolidate_rebuild_siblings", "comment_in_jira")


@pytest.mark.asyncio
async def test_spec_clone_fetch_error_on_existing_branch_never_substitutes(monkeypatch, tmp_path):
    """A transient fetch failure must not substitute a different tree's spec.

    The clone tool can fail during fetch or checkout on an existing branch;
    treating that as absence would let a substitute spec's missing
    static/vendored markers drive a terminal no-rebuild decision for a tree
    that was never analyzed.
    """

    def verdict(request):
        assert request.spec_path is None
        return VerificationOutcome(VerificationVerdict.REBUILD_NEEDED, request.fixed_dependency)

    state, captured = await _run_rebuild_verification_step(
        monkeypatch,
        tmp_path,
        verdict=verdict,
        buildroot_in_buildroot=True,
        failed_clone_branches={"rhel-9.8"},
        target_branch_exists=True,
    )
    assert state.triage_result.resolution == Resolution.REBUILD
    # Exactly one attempt: neither the historical base nor the CentOS Stream
    # fallback may run while the branch is known to exist.
    assert captured["clone_branches"] == ["rhel-9.8"]


@pytest.mark.asyncio
async def test_spec_clone_unknown_branch_existence_does_not_substitute(monkeypatch, tmp_path):
    """Without a confirmed absence no substitute spec is used either."""

    async def failing_record(_state, _package, _tools):
        raise RuntimeError("branch lookup unavailable")

    monkeypatch.setattr(t_agent, "_record_target_branch_existence", failing_record)

    def verdict(request):
        assert request.spec_path is None
        return VerificationOutcome(VerificationVerdict.REBUILD_NEEDED, request.fixed_dependency)

    state, captured = await _run_rebuild_verification_step(
        monkeypatch,
        tmp_path,
        verdict=verdict,
        buildroot_in_buildroot=True,
        failed_clone_branches={"rhel-9.8"},
    )
    assert state.triage_result.resolution == Resolution.REBUILD
    assert captured["clone_branches"] == ["rhel-9.8"]


@pytest.mark.asyncio
async def test_requested_rebuild_dynamic_verdict_clarifies(monkeypatch, tmp_path):
    """An explicitly requested rebuild is confirmed by a human, never silently closed."""

    def verdict(request):
        return VerificationOutcome(
            VerificationVerdict.NOT_DIRECTLY_VULNERABLE,
            request.fixed_dependency,
            reason=VerificationReason.VULNERABLE_CODE_IN_DYNAMIC_DEPENDENCY,
            details=VerificationDetails(linked_sonames=("libdep.so.3()(64bit)",)),
            report=VerificationReport(references=(), fixed_dependency=request.fixed_dependency),
        )

    state, captured = await _run_rebuild_verification_step(
        monkeypatch,
        tmp_path,
        verdict=verdict,
        buildroot_in_buildroot=False,
        rebuild_requested=True,
    )

    assert captured["next_step"] == "comment_in_jira"
    assert state.triage_result.resolution == Resolution.CLARIFICATION_NEEDED
    data = state.triage_result.data
    assert isinstance(data, ClarificationNeededData)
    assert "explicitly requests a rebuild" in data.findings
    assert "libdep.so.3()(64bit)" in data.findings


@pytest.mark.asyncio
async def test_unassessed_header_exposure_clarification_asks_the_right_question(monkeypatch, tmp_path):
    """The unassessed-exposure outcome gets dedicated guidance, not the generic one."""

    def verdict(request):
        return VerificationOutcome(
            VerificationVerdict.CLARIFICATION,
            request.fixed_dependency,
            reason=VerificationReason.HEADER_EXPOSURE_NOT_ASSESSED,
            details=VerificationDetails(linked_sonames=("libdep.so.3()(64bit)",)),
            report=VerificationReport(references=(), fixed_dependency=request.fixed_dependency),
        )

    state, captured = await _run_rebuild_verification_step(
        monkeypatch, tmp_path, verdict=verdict, buildroot_in_buildroot=False
    )

    assert captured["next_step"] == "comment_in_jira"
    assert state.triage_result.resolution == Resolution.CLARIFICATION_NEEDED
    data = state.triage_result.data
    assert isinstance(data, ClarificationNeededData)
    # The linkage evidence is quoted...
    assert "libdep.so.3()(64bit)" in data.findings
    assert "headers" in data.findings
    # ...and the reviewer is asked the exposure question, not about builds.
    assert "unhandled outcome" not in data.findings
    assert "existing builds" not in data.additional_info_needed
    assert "Won't Do" in data.additional_info_needed


@pytest.mark.asyncio
async def test_requested_rebuild_without_fixed_build_clarifies(monkeypatch, tmp_path):
    """A dynamic consumer whose rebuild was explicitly requested confirms first."""

    def verdict(request):  # pragma: no cover - must not be reached
        raise AssertionError("verifier must not run without a fixed dependency build")

    state, captured = await _run_rebuild_verification_step(
        monkeypatch,
        tmp_path,
        applicability_delivery=DeliveryMode.RUNTIME_SHARED_LIBRARY,
        applicability_delivery_evidence="spec Requires: libdep.so.3",
        fixed_in_build=None,
        verdict=verdict,
        buildroot_in_buildroot=False,
        rebuild_requested=True,
    )

    assert captured["next_step"] == "comment_in_jira"
    assert state.triage_result.resolution == Resolution.CLARIFICATION_NEEDED
    assert isinstance(state.triage_result.data, ClarificationNeededData)


def _spec_clone_state():
    return flexmock(
        target_branch="rhel-9.8",
        jira_issue="RHEL-REBUILD",
        dist_git_namespace=None,
    )


@pytest.mark.asyncio
async def test_spec_clone_rejects_traversal_package_names(monkeypatch, tmp_path):
    """The model-supplied package name cannot steer the clone destination.

    The clone tool empties the target directory before fetching, so a
    traversal in the package name would delete another workflow's files
    while staying inside the shared volume the tool checks.
    """
    monkeypatch.setenv("GIT_REPO_BASEPATH", str(tmp_path))
    state = _spec_clone_state()
    tools = [flexmock(name="clone_repository")]
    flexmock(t_agent).should_receive("run_tool").never()

    for bad_package in ("../other/pkg", "pkg/../..", "/abs/pkg", ".", "..", "", "pkg\x00name"):
        assert await t_agent._clone_spec_for_link_mode(state, bad_package, tools) is None

    # Nothing may have been created outside the issue's own workspace.
    assert not (tmp_path / "applicability").exists()


@pytest.mark.asyncio
async def test_spec_clone_rejects_invalid_issue_directories(monkeypatch, tmp_path):
    """The clone destination is always derived from the issue key."""
    monkeypatch.setenv("GIT_REPO_BASEPATH", str(tmp_path))
    tools = [flexmock(name="clone_repository")]
    flexmock(t_agent).should_receive("run_tool").never()

    for bad_issue in ("", "..", "RHEL-1/../RHEL-2", "/abs/issue", None):
        state = flexmock(
            target_branch="rhel-9.8",
            jira_issue=bad_issue,
            dist_git_namespace=None,
        )
        assert await t_agent._clone_spec_for_link_mode(state, "pkg", tools) is None

    assert not (tmp_path / "applicability").exists()


@pytest.mark.asyncio
async def test_spec_clone_destination_stays_inside_issue_workspace(monkeypatch, tmp_path):
    """A valid package clones into the issue's applicability workspace only."""
    monkeypatch.setenv("GIT_REPO_BASEPATH", str(tmp_path))
    state = _spec_clone_state()
    captured = {}

    async def fake_run_tool(name, repository=None, branch=None, clone_path=None, available_tools=None):
        captured["repository"] = repository
        captured["clone_path"] = clone_path
        captured["branch"] = branch
        clone_dir = Path(clone_path)
        clone_dir.mkdir(parents=True, exist_ok=True)
        (clone_dir / "pkg.spec").write_text("Name: pkg\n")

    flexmock(t_agent).should_receive("run_tool").replace_with(fake_run_tool)

    spec_path = await t_agent._clone_spec_for_link_mode(state, "pkg", [flexmock(name="clone_repository")])

    assert spec_path == tmp_path / "applicability" / "RHEL-REBUILD" / "pkg-spec-clone" / "pkg.spec"
    assert (
        Path(captured["clone_path"]).resolve().parent
        == (tmp_path / "applicability" / "RHEL-REBUILD").resolve()
    )
    assert captured["repository"].endswith("/rpms/pkg")
    assert captured["branch"] == "rhel-9.8"


@pytest.mark.asyncio
async def test_rebuild_verification_passes_applicability_delivery(monkeypatch, tmp_path):
    """The applicability verdict is forwarded; header exposure forces compiled-in."""

    def verdict(request):
        assert request.delivery == DeliveryMode.RUNTIME_SHARED_LIBRARY
        return VerificationOutcome(
            VerificationVerdict.NOT_DIRECTLY_VULNERABLE,
            request.fixed_dependency,
            reason=VerificationReason.VULNERABLE_CODE_IN_DYNAMIC_DEPENDENCY,
        )

    state, captured = await _run_rebuild_verification_step(
        monkeypatch,
        tmp_path,
        applicability_delivery=DeliveryMode.RUNTIME_SHARED_LIBRARY,
        verdict=verdict,
        buildroot_in_buildroot=False,
    )

    assert captured["delivery"] == DeliveryMode.RUNTIME_SHARED_LIBRARY
    assert state.triage_result.resolution == Resolution.NOT_DIRECTLY_VULNERABLE


@pytest.mark.asyncio
async def test_rebuild_verification_header_exposure_forces_compiled_in(monkeypatch, tmp_path):
    """Header/ABI exposure overrides a dynamic applicability verdict."""

    def verdict(request):
        assert request.delivery == DeliveryMode.COMPILED_IN
        return VerificationOutcome(VerificationVerdict.REBUILD_NEEDED, request.fixed_dependency)

    state, captured = await _run_rebuild_verification_step(
        monkeypatch,
        tmp_path,
        applicability_delivery=DeliveryMode.RUNTIME_SHARED_LIBRARY,
        applicability_header_exposure=True,
        verdict=verdict,
        buildroot_in_buildroot=True,
    )

    assert captured["delivery"] == DeliveryMode.COMPILED_IN
    assert captured["next_step"] == "consolidate_rebuild_siblings"
    assert state.triage_result.resolution == Resolution.REBUILD


@pytest.mark.asyncio
async def test_rebuild_verification_static_dependency_keeps_rebuild(monkeypatch, tmp_path):
    """A compiled-in consumer keeps the rebuild resolution and queueing."""

    def verdict(request):
        return VerificationOutcome(VerificationVerdict.REBUILD_NEEDED, request.fixed_dependency)

    state, captured = await _run_rebuild_verification_step(
        monkeypatch,
        tmp_path,
        applicability_delivery=DeliveryMode.COMPILED_IN,
        verdict=verdict,
        buildroot_in_buildroot=True,
    )

    assert captured["delivery"] == DeliveryMode.COMPILED_IN
    assert captured["next_step"] == "consolidate_rebuild_siblings"
    assert state.triage_result.resolution == Resolution.REBUILD
    assert isinstance(state.triage_result.data, RebuildData)


@pytest.mark.asyncio
async def test_rebuild_postponed_when_dependency_has_no_fixed_build(monkeypatch, tmp_path):
    """An unshipped dependency fix postpones the rebuild instead of queueing it.

    A rebuild against an unfixed buildroot cannot pick up the fix, so the
    pre-dynamic-analysis behavior (postponed_dependency) is restored whenever
    the delivery mode was not confirmed as runtime_shared_library.
    """

    def verdict(request):  # pragma: no cover - must not be reached
        raise AssertionError("verifier must not run without a fixed dependency build")

    state, captured = await _run_rebuild_verification_step(
        monkeypatch,
        tmp_path,
        fixed_in_build=None,
        verdict=verdict,
        buildroot_in_buildroot=False,
    )

    assert captured["next_step"] == "comment_in_jira"
    assert state.triage_result.resolution == Resolution.POSTPONED_DEPENDENCY
    data = state.triage_result.data
    assert isinstance(data, PostponedData)
    assert data.pending_issues == ["RHEL-DEP"]
    assert data.dependency_issue == "RHEL-DEP"
    assert data.dependency_component == "dep"
    assert data.package == "pkg"
    # The dependency sweep parses the selected target branch out of the
    # summary ("to land in <branch> buildroot"); shipping the postponement
    # without it makes the sweep fall back to CentOS Stream.
    assert "to land in rhel-9.8 buildroot" in data.summary


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_status", ["Done", "Closed"])
async def test_finished_blocker_never_recreates_the_postponement(monkeypatch, tmp_path, terminal_status):
    """A rebuild against a finished, fix-less dependency asks a human, not waits.

    The dependency sweep re-triages consumers whose blocker finished without
    a Fixed in Build. If this re-triage re-validated the same rebuild against
    that dependency and postponed on it again, the sweep would requeue the
    ticket forever. The dropped fix can never lift the wait, so the verifier
    must break the loop and request a replacement.
    """

    def verdict(request):  # pragma: no cover - must not be reached
        raise AssertionError("verifier must not run without a fixed dependency build")

    state, captured = await _run_rebuild_verification_step(
        monkeypatch,
        tmp_path,
        fixed_in_build=None,
        dep_status=terminal_status,
        verdict=verdict,
        buildroot_in_buildroot=False,
    )

    assert captured["next_step"] == "comment_in_jira"
    assert state.triage_result.resolution == Resolution.CLARIFICATION_NEEDED
    data = state.triage_result.data
    assert isinstance(data, ClarificationNeededData)
    assert not isinstance(data, PostponedData)
    assert f"finished ({terminal_status}) without ever getting a Fixed in Build" in data.findings
    assert "replacement" in data.additional_info_needed


# Sentinel distinguishing an unmodified harness list from an explicit
# override (including an explicit None/empty list that must reach the
# PostponedData verbatim).
_UNSET_LIST = object()


async def _run_postponed_comment_step(
    monkeypatch,
    tmp_path,
    *,
    dep_status="In Progress",
    fixed_in_build=None,
    dep_lookup_error=None,
    dependency_drop_checked=False,
    blocker_key="RHEL-DEP",
    dependency_issue="RHEL-DEP",
    blocker_refs=_UNSET_LIST,
    pending_list=_UNSET_LIST,
):
    """Drive the nested comment_in_jira handler with a direct postponement.

    dry_run is on so the step stops right after the guard and the formatted
    comment, without performing Jira writes. ``dep_status`` /
    ``fixed_in_build`` describe the PUBLISHED blocker (``blocker_key``);
    a conflicting ``dependency_issue`` maps to a still-working tracker.
    ``blocker_refs``/``pending_list`` override the raw published lists
    (padding and garbage included) and default to ``[blocker_key]``.
    """
    captured = {"dep_fetches": 0, "fetched_issues": []}

    @asynccontextmanager
    async def tools(*args, **kwargs):
        yield []

    async def details(name, **kwargs):
        assert name == "get_jira_details"
        captured["dep_fetches"] += 1
        issue_key = kwargs["issue_key"]
        captured["fetched_issues"].append(issue_key)
        if dep_lookup_error is not None:
            raise dep_lookup_error
        if issue_key != blocker_key:
            # A conflicting dependency_issue: some other, still-working tracker.
            return {
                "fields": {
                    "status": {"name": "In Progress"},
                    FIXED_IN_BUILD_CUSTOM_FIELD: None,
                }
            }
        return {
            "fields": {
                "status": {"name": dep_status},
                FIXED_IN_BUILD_CUSTOM_FIELD: fixed_in_build,
            }
        }

    async def run_comment(workflow, state):
        state.dependency_drop_checked = dependency_drop_checked
        state.triage_result = TriageOutputSchema(
            resolution=Resolution.POSTPONED_DEPENDENCY,
            data=PostponedData(
                summary="Rebuild of pkg waiting for dep to land in rhel-9.8 buildroot",
                pending_issues=pending_list if pending_list is not _UNSET_LIST else [blocker_key],
                jira_issue=state.jira_issue,
                blocker_references=blocker_refs if blocker_refs is not _UNSET_LIST else [blocker_key],
                package="pkg",
                dependency_issue=dependency_issue,
                dependency_component="dep",
            ),
        )
        next_step = await workflow.steps["comment_in_jira"].handler(state)
        captured["next_step"] = next_step
        return flexmock(state=state)

    flexmock(t_agent).should_receive("mcp_tools").replace_with(tools)
    flexmock(t_agent).should_receive("get_mock_local_tool_env").and_return(None)
    flexmock(t_agent).should_receive("run_tool").replace_with(details)
    monkeypatch.setattr(t_agent.Workflow, "run", run_comment)
    monkeypatch.setenv("GIT_REPO_BASEPATH", str(tmp_path))

    state = await run_workflow("RHEL-REBUILD", True, lambda *_: flexmock())
    return state, captured


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_status", ["Done", "Closed"])
async def test_direct_postponement_on_dropped_fix_is_converted(monkeypatch, tmp_path, terminal_status):
    """A model-emitted postponement on a dropped fix never restores the wait.

    The rebuild verifier checks its own results, but the triage model can
    return postponed_dependency directly for the same finished blocker. The
    sweep would requeue the ticket on that blocker forever, so the comment
    step applies the same terminal check before publishing.
    """
    state, _captured = await _run_postponed_comment_step(monkeypatch, tmp_path, dep_status=terminal_status)

    assert state.triage_result.resolution == Resolution.CLARIFICATION_NEEDED
    data = state.triage_result.data
    assert isinstance(data, ClarificationNeededData)
    assert not isinstance(data, PostponedData)
    assert f"finished ({terminal_status}) without ever getting a Fixed in Build" in data.findings
    assert "replacement" in data.additional_info_needed
    assert state.dependency_drop_checked is True


@pytest.mark.asyncio
async def test_dropped_fix_checked_without_dependency_issue(monkeypatch, tmp_path):
    """The published blocker is checked even when dependency_issue is omitted.

    The sweep resolves the blocker from the published blocker reference (or
    the first pending issue), never from the optional dependency_issue — the
    guard must do the same or a model output omitting the field would
    re-postpone on a dropped fix and loop again.
    """
    state, _captured = await _run_postponed_comment_step(
        monkeypatch, tmp_path, dep_status="Done", dependency_issue=None
    )

    assert state.triage_result.resolution == Resolution.CLARIFICATION_NEEDED
    data = state.triage_result.data
    assert isinstance(data, ClarificationNeededData)
    assert "finished (Done) without ever getting a Fixed in Build" in data.findings
    assert "RHEL-DEP" in data.findings


@pytest.mark.asyncio
async def test_published_blocker_wins_over_conflicting_dependency_issue(monkeypatch, tmp_path):
    """A dependency_issue pointing elsewhere never redirects the check.

    The published blocker decides what the sweep waits on, so it — not a
    conflicting, unpublished dependency_issue — is the tracker that must not
    have been dropped.
    """
    state, captured = await _run_postponed_comment_step(
        monkeypatch,
        tmp_path,
        dep_status="Done",
        dependency_issue="RHEL-OTHER",
    )

    assert state.triage_result.resolution == Resolution.CLARIFICATION_NEEDED
    assert captured["fetched_issues"] == ["RHEL-DEP"]
    data = state.triage_result.data
    assert isinstance(data, ClarificationNeededData)
    assert "RHEL-DEP" in data.findings


@pytest.mark.asyncio
async def test_padded_blocker_key_is_checked_like_the_sweep_sees_it(monkeypatch, tmp_path):
    """A whitespace-padded blocker is resolved exactly as parsing would.

    The comment parser strips Blockers-line entries; the guard must check
    the same stripped key, not send the padded raw string to Jira (where it
    would miss a dropped fix and let the sweep loop the ticket).
    """
    state, captured = await _run_postponed_comment_step(
        monkeypatch,
        tmp_path,
        dep_status="Done",
        blocker_key="RHEL-DEP",
        blocker_refs=[" RHEL-DEP "],
        dependency_issue="RHEL-DEP",
    )

    assert state.triage_result.resolution == Resolution.CLARIFICATION_NEEDED
    assert captured["fetched_issues"] == ["RHEL-DEP"]
    assert "RHEL-DEP" in state.triage_result.data.findings


@pytest.mark.asyncio
async def test_guard_skips_invalid_pending_entries_like_the_comment_will(monkeypatch, tmp_path):
    """Pending entries that never survive the bullet regex never decide.

    The rendered comment drops a malformed pending entry, so the sweep acts
    on the first VALID key — the guard must select the same one or a
    garbage-first list would again miss a dropped fix.
    """
    state, captured = await _run_postponed_comment_step(
        monkeypatch,
        tmp_path,
        dep_status="Done",
        # A digit-form key: only exact Jira keys survive the pending bullet
        # regex that the sweep parses from the rendered comment.
        blocker_key="RHEL-67890",
        pending_list=["garbage", "RHEL-67890"],
        blocker_refs=None,
    )

    assert state.triage_result.resolution == Resolution.CLARIFICATION_NEEDED
    assert captured["fetched_issues"] == ["RHEL-67890"]


@pytest.mark.asyncio
async def test_padded_pending_only_postponement_is_kept_unchecked(monkeypatch, tmp_path):
    """Pending-only padding cannot survive rendering, so no check runs.

    The sweep would fail to resolve a blocker from that comment (an error
    asking for data cleanup), so the guard publishing the postponement is
    safe: there is no valid tracker to have been dropped.
    """
    state, captured = await _run_postponed_comment_step(
        monkeypatch,
        tmp_path,
        dep_status="Done",
        pending_list=[" RHEL-DEP "],
        blocker_refs=None,
    )

    assert state.triage_result.resolution == Resolution.POSTPONED_DEPENDENCY
    assert captured["fetched_issues"] == []


@pytest.mark.asyncio
async def test_blank_blocker_entries_never_decide_the_guard(monkeypatch, tmp_path):
    """Blank first blockers are skipped, matching the sweep's parse.

    A model list like ["", "RHEL-DEP"] renders as ``*Blockers*: ,RHEL-DEP``,
    which the sweep parses back with the blank dropped from consideration;
    the guard must check the same surviving entry or a dropped fix behind
    it would loop the ticket.
    """
    state, captured = await _run_postponed_comment_step(
        monkeypatch,
        tmp_path,
        dep_status="Done",
        blocker_key="RHEL-DEP",
        blocker_refs=["", "RHEL-DEP"],
    )

    assert state.triage_result.resolution == Resolution.CLARIFICATION_NEEDED
    assert captured["fetched_issues"] == ["RHEL-DEP"]
    assert "RHEL-DEP" in state.triage_result.data.findings


@pytest.mark.asyncio
async def test_comma_glued_blocker_entry_is_split_like_the_comment(monkeypatch, tmp_path):
    """A comma inside a raw entry is split exactly as rendering will make it.

    The Blockers line is comma-joined from the raw list and comma-split
    again during parsing, so [",RHEL-DEP"] publishes ['', 'RHEL-DEP']
    downstream. The guard must select the same surviving token as the
    sweep, or the glued-up string would be checked instead of the real
    tracker, and a dropped fix behind it would loop the ticket.
    """
    state, captured = await _run_postponed_comment_step(
        monkeypatch,
        tmp_path,
        dep_status="Done",
        blocker_key="RHEL-DEP",
        blocker_refs=[",RHEL-DEP"],
    )

    assert state.triage_result.resolution == Resolution.CLARIFICATION_NEEDED
    assert captured["fetched_issues"] == ["RHEL-DEP"]
    assert "RHEL-DEP" in state.triage_result.data.findings


@pytest.mark.asyncio
async def test_all_blank_blockers_fall_back_to_pending_in_the_guard(monkeypatch, tmp_path):
    """Wholly blank blockers resolve like absent ones — pending decides.

    The rendered ``*Blockers*`` line carries nothing usable, so the sweep
    would wait on the first valid pending key; the guard must check that
    same key, not skip the check entirely.
    """
    state, captured = await _run_postponed_comment_step(
        monkeypatch,
        tmp_path,
        dep_status="Done",
        blocker_key="RHEL-67890",
        blocker_refs=[" "],
        pending_list=["RHEL-67890"],
    )

    assert state.triage_result.resolution == Resolution.CLARIFICATION_NEEDED
    assert captured["fetched_issues"] == ["RHEL-67890"]
    assert "RHEL-67890" in state.triage_result.data.findings


@pytest.mark.asyncio
async def test_direct_postponement_on_pending_dependency_is_published(monkeypatch, tmp_path):
    """A dependency still working on the fix keeps its postponement."""
    state, _captured = await _run_postponed_comment_step(monkeypatch, tmp_path, dep_status="In Progress")

    assert state.triage_result.resolution == Resolution.POSTPONED_DEPENDENCY
    assert isinstance(state.triage_result.data, PostponedData)


@pytest.mark.asyncio
async def test_direct_postponement_with_failing_status_lookup_is_kept(monkeypatch, tmp_path):
    """A Jira outage does not block the postponement; the sweep retries."""
    from beeai_framework.tools import ToolError

    state, _captured = await _run_postponed_comment_step(
        monkeypatch, tmp_path, dep_lookup_error=ToolError("jira unavailable")
    )

    assert state.triage_result.resolution == Resolution.POSTPONED_DEPENDENCY


@pytest.mark.asyncio
async def test_verifier_checked_postponements_skip_the_second_lookup(monkeypatch, tmp_path):
    """The verifier already fetched and checked these blockers."""
    state, captured = await _run_postponed_comment_step(monkeypatch, tmp_path, dependency_drop_checked=True)

    assert state.triage_result.resolution == Resolution.POSTPONED_DEPENDENCY
    assert captured["dep_fetches"] == 0


@pytest.mark.asyncio
async def test_dynamic_consumer_resolves_without_fixed_build(monkeypatch, tmp_path):
    """A confirmed runtime-shared-library consumer needs no dependency build."""

    def verdict(request):  # pragma: no cover - must not be reached
        raise AssertionError("verifier must not run without a fixed dependency build")

    state, captured = await _run_rebuild_verification_step(
        monkeypatch,
        tmp_path,
        applicability_delivery=DeliveryMode.RUNTIME_SHARED_LIBRARY,
        applicability_delivery_evidence="spec Requires: libdep.so.3",
        applicability_linked_sonames=("libdep.so.3()(64bit)",),
        fixed_in_build=None,
        verdict=verdict,
        buildroot_in_buildroot=False,
    )

    assert captured["next_step"] == "comment_in_jira"
    assert state.triage_result.resolution == Resolution.NOT_DIRECTLY_VULNERABLE
    data = state.triage_result.data
    assert isinstance(data, NotDirectlyVulnerableData)
    assert data.dependency_issue == "RHEL-DEP"
    assert data.dependency_nevr is None  # no fixed build exists yet
    # The sonames the applicability agent observed still name the linkage,
    # even though no build exists to reference.
    assert data.linked_sonames == ["libdep.so.3()(64bit)"]
    assert "*Linked Library*: libdep.so.3()(64bit)" in state.triage_result.format_for_comment()
    assert data.evidence == "spec Requires: libdep.so.3"


@pytest.mark.asyncio
async def test_dynamic_consumer_resolution_survives_a_finished_blocker(monkeypatch, tmp_path):
    """The verified runtime-only decision stands even when the fix is dropped.

    A confirmed runtime-shared-library consumer resolves without needing the
    dependency build regardless of the dependency's fate: the ticket's own
    conclusion (not a vulnerability of this package) does not hinge on the
    dependency ever shipping, so a finished blocker must not turn it into a
    clarification.
    """

    def verdict(request):  # pragma: no cover - must not be reached
        raise AssertionError("verifier must not run for a runtime-only consumer")

    state, captured = await _run_rebuild_verification_step(
        monkeypatch,
        tmp_path,
        applicability_delivery=DeliveryMode.RUNTIME_SHARED_LIBRARY,
        applicability_delivery_evidence="spec Requires: libdep.so.3",
        fixed_in_build=None,
        dep_status="Closed",
        verdict=verdict,
        buildroot_in_buildroot=False,
    )

    assert captured["next_step"] == "comment_in_jira"
    assert state.triage_result.resolution == Resolution.NOT_DIRECTLY_VULNERABLE
    assert isinstance(state.triage_result.data, NotDirectlyVulnerableData)


@pytest.mark.asyncio
async def test_rebuild_bundled_prebuilt_requests_clarification(monkeypatch, tmp_path):
    """A re-shipped pre-built artifact cannot be fixed by a rebuild."""

    def verdict(request):  # pragma: no cover - must not be reached
        raise AssertionError("verifier must not run for a bundled pre-built artifact")

    state, captured = await _run_rebuild_verification_step(
        monkeypatch,
        tmp_path,
        applicability_delivery=DeliveryMode.BUNDLED_PREBUILT,
        verdict=verdict,
        buildroot_in_buildroot=False,
    )

    assert captured["next_step"] == "comment_in_jira"
    assert state.triage_result.resolution == Resolution.CLARIFICATION_NEEDED
