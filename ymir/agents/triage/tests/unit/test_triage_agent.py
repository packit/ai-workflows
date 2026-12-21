import json
import re
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from beeai_framework.tools import ToolError
from flexmock import flexmock
from pydantic import BaseModel
from pydantic_ai.messages import ModelResponse, RetryPromptPart, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel
from specfile.utils import NEVR

from ymir.agents import (
    tasks as agent_tasks,
)
from ymir.agents.constants import JIRA_COMMENT_TEMPLATE
from ymir.agents.triage import agent as t_agent
from ymir.agents.triage import analysis, pydantic_agent
from ymir.agents.triage.agent import (
    TriageState,
    _build_reproducer_input,
    _defers_fix,
    _map_version_to_module_branch,
    _record_auto_processing_policy,
    _resolution_label,
    determine_target_branch,
    render_prompt,
    validate_triage_output,
)
from ymir.common import jira_comments
from ymir.common.build_verification import (
    VerificationOutcome,
    VerificationReason,
    VerificationVerdict,
)
from ymir.common.constants import YMIR_COMMENT_MARKER, JiraLabels
from ymir.common.models import (
    AlreadyFixedData,
    AssessedApplicabilityResult,
    AutoProcessingMode,
    BackportData,
    ClarificationNeededData,
    ConfidenceAssessment,
    CVEEligibilityResult,
    NotAffectedData,
    PackageAutoProcessingConfig,
    PackageBranchCreationConfig,
    PostponedData,
    RebaseData,
    RebuildData,
    Resolution,
    TriageEligibility,
    TriageInputSchema,
    TriageOutputSchema,
)
from ymir.common.utils import extract_text_from_adf
from ymir.common.version_utils import extract_downstream_package, is_modular, parse_module_stream


@pytest.mark.asyncio
async def test_pydantic_triage_preserves_tools_and_validates_output():
    class IssueInput(BaseModel):
        issue_key: str

    gateway_tools = [
        flexmock(name=name, description=name, input_schema=IssueInput)
        for name in (
            "get_jira_details",
            "set_jira_fields",
            "get_patch_from_url",
            "get_github_patch",
            "get_github_pull_request",
            "get_github_compare",
            "comment_in_jira",
        )
    ]
    jira_calls = []

    async def run_jira_tool(tool, *, trace_trajectory, **arguments):
        assert trace_trajectory is False
        jira_calls.append((tool.name, arguments["issue_key"]))
        if tool.name == "set_jira_fields":
            return "Gateway response"
        return {"fields": {"summary": _CVE_SUMMARY}}

    flexmock(pydantic_agent).should_receive("run_tool").times(3).replace_with(run_jira_tool)
    requests = 0

    async def model(messages, info):
        nonlocal requests
        requests += 1
        names = {tool.name for tool in info.function_tools}
        assert {
            "get_patch_from_url",
            "get_github_patch",
            "get_github_pull_request",
            "get_github_compare",
        } <= names
        assert "comment_in_jira" not in names
        assert "get_jira_details" in names
        if requests == 1:
            return ModelResponse(parts=[ToolCallPart("get_jira_details", {"issue_key": "RHEL-300091"})])
        if requests == 2:
            return ModelResponse(parts=[ToolCallPart("get_jira_details", {"issue_key": "RHEL-2"})])
        if requests == 3:
            return ModelResponse(parts=[ToolCallPart("set_jira_fields", {"issue_key": "RHEL-2"})])
        if requests == 4:
            assert messages[-1].parts[0].content == "Gateway response"
            return ModelResponse(parts=[TextPart(json.dumps(_backport_answer(jira_issue="RHEL-1")))])
        assert requests == 5
        assert any(isinstance(part, RetryPromptPart) for part in messages[-1].parts)
        return ModelResponse(parts=[TextPart(json.dumps(_backport_answer()))])

    agent = t_agent.create_triage_agent(gateway_tools)
    result = await agent.run(
        "Triage RHEL-300091",
        model=FunctionModel(model),
        deps=t_agent.TriageRunContext("RHEL-300091", "rhel-10.4", _CVE_SUMMARY),
    )

    assert jira_calls == [
        ("get_jira_details", "RHEL-300091"),
        ("get_jira_details", "RHEL-2"),
        ("set_jira_fields", "RHEL-2"),
    ]
    assert result.output.resolution == Resolution.BACKPORT
    assert isinstance(result.output.data, BackportData)
    assert result.output.data.jira_issue == "RHEL-300091"
    assert result.output.data.fix_version == "rhel-10.4"
    assert result.output.data.cve_id == "CVE-2026-115905"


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


def test_pending_dependencies_maps_to_postponed_y_stream():
    pending_issues = ["RHEL-99998"]
    state = TriageState(
        jira_issue="RHEL-99999",
        cve_eligibility_result=CVEEligibilityResult(
            is_cve=True,
            eligibility=TriageEligibility.PENDING_DEPENDENCIES,
            reason="Waiting for Z-stream clones to ship",
            pending_zstream_issues=pending_issues,
        ),
    )

    t_agent.apply_cve_eligibility(state, force_cve_triage=False)

    assert state.triage_result.resolution == Resolution.POSTPONED_Y_STREAM
    assert state.triage_result.data.pending_issues == pending_issues


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("initial_resolution", "is_affected", "in_buildroot", "final_resolution"),
    [
        (Resolution.BACKPORT, True, True, Resolution.BACKPORT),
        (Resolution.REBASE, True, True, Resolution.REBASE),
        (Resolution.REBUILD, True, True, Resolution.REBUILD),
        (Resolution.REBUILD, False, True, Resolution.NOT_AFFECTED),
        (Resolution.REBUILD, True, False, Resolution.POSTPONED_DEPENDENCY),
    ],
)
async def test_manual_branch_hold_uses_final_resolution(
    initial_resolution, is_affected, in_buildroot, final_resolution
):
    common = {"package": "bash", "jira_issue": "RHEL-99999", "fix_version": "rhel-10.3.z"}
    if initial_resolution == Resolution.BACKPORT:
        data = BackportData(**common, patch_urls=[], justification="Apply upstream fix")
    elif initial_resolution == Resolution.REBASE:
        data = RebaseData(**common, version="5.3")
    else:
        data = RebuildData(**common, dependency_issue="RHEL-1", dependency_component="openssl")
    state = TriageState(
        jira_issue=common["jira_issue"],
        triage_result=TriageOutputSchema(resolution=initial_resolution, data=data),
    )
    confidence = ConfidenceAssessment(level="high", reason="Inspected target source and build paths")

    async def determine_branch(**_kwargs):
        return "rhel-10.3", "rhel"

    async def run_tool(name, *, available_tools, **kwargs):
        if name == "get_internal_rhel_branches":
            assert kwargs["package"] == "bash"
            return []
        assert name == "get_jira_details" and kwargs["issue_key"] == "RHEL-1"
        return {"fields": {t_agent.FIXED_IN_BUILD_CUSTOM_FIELD: "openssl-3.0-1.el10"}}

    async def branch_policy(package, available_tools):
        assert package == "bash"
        return PackageBranchCreationConfig(automatic=False)

    flexmock(t_agent).should_receive("determine_target_branch").replace_with(determine_branch)
    flexmock(t_agent).should_receive("run_tool").replace_with(run_tool)
    flexmock(agent_tasks).should_receive("fetch_branch_creation_config").replace_with(branch_policy)
    await t_agent.resolve_triage_target(state, [], user_triggered=True, triage_only_requested=False)
    assert state.hold_for_manual_branch_creation

    next_step = t_agent.apply_cve_applicability(
        state,
        AssessedApplicabilityResult(
            is_affected=is_affected, explanation="Source analysis result", confidence=confidence
        ),
    )
    if next_step == "verify_rebuild_buildroot":
        fixed_build = SimpleNamespace(nevr=NEVR.from_string("openssl-3.0-1.el10"))

        async def resolve(value):
            assert value == "openssl-3.0-1.el10"
            return fixed_build

        async def verify(request):
            assert request.fixed_dependency is fixed_build
            return VerificationOutcome(VerificationVerdict.REBUILD_NEEDED, fixed_build)

        async def check_buildroot(branch, component, build, *, fix_version):
            assert (branch, component, build, fix_version) == (
                "rhel-10.3",
                "openssl",
                fixed_build.nevr,
                "rhel-10.3.z",
            )
            return in_buildroot

        flexmock(t_agent).should_receive("resolve_brew_build").replace_with(resolve).once()
        flexmock(t_agent).should_receive("verify_package_built_with_fixed_dependency").replace_with(
            verify
        ).once()
        flexmock(t_agent).should_receive("check_build_in_buildroot").replace_with(check_buildroot).once()
        await t_agent.verify_rebuild_buildroot(state, [])

    assert state.triage_result.resolution == final_resolution
    assert state.triage_result.confidence == confidence
    assert state.hold_for_manual_branch_creation is (final_resolution == initial_resolution)


def test_apply_triage_output_rejects_pr_pending_without_blocker_reference():
    state = TriageState(jira_issue="RHEL-99999")
    output = TriageOutputSchema(
        resolution=Resolution.POSTPONED_PR_PENDING,
        data=PostponedData(
            summary="Waiting for upstream PR", pending_issues=["RHEL-1"], jira_issue=state.jira_issue
        ),
    )

    with pytest.raises(ValueError, match=r"postponed_pr_pending.*blocker MR/PR URL"):
        t_agent.apply_triage_output(state, output)


def test_rebase_triage_ignores_model_proposed_siblings():
    normalized = validate_triage_output(
        json.dumps(
            {
                "resolution": "rebase",
                "data": {
                    "package": "bash",
                    "version": "5.3",
                    "consolidated_issues": [{"issue_key": "RHEL-2"}],
                },
            }
        ),
        jira_issue="RHEL-1",
    )

    data = TriageOutputSchema.model_validate_json(normalized).data
    assert isinstance(data, RebaseData)
    assert data.all_jira_issues == ["RHEL-1"]


def test_ymir_comment_marker_triage():
    """The shared marker template renders the exact string the sweep matches."""
    assert YMIR_COMMENT_MARKER.substitute(AGENT_TYPE="Triage") == "Output from Ymir Triage Agent"


def test_jira_comment_template_output_unchanged():
    """Rebuilding JIRA_COMMENT_TEMPLATE from the shared marker keeps output identical."""
    rendered = JIRA_COMMENT_TEMPLATE.substitute(AGENT_TYPE="Triage", JIRA_COMMENT="hello")
    assert rendered.startswith("Output from Ymir Triage Agent: \n\nhello\n\n")


_CVE_SUMMARY = "CVE-2026-115905 keylime-agent-rust: zip: parser differential [rhel-10.4]"


@pytest.mark.asyncio
@pytest.mark.parametrize("prefetch", ["success", "malformed", "error"])
async def test_prepare_triage_analysis_includes_jira_context_when_available(prefetch):
    state = TriageState(jira_issue="RHEL-300091")
    details = {
        "key": state.jira_issue,
        "fields": {
            "summary": _CVE_SUMMARY,
            "fixVersions": [{"name": "rhel-10.4"}],
            "comment": {"comments": [{"body": "Maintainer supplied patch details"}]},
        },
        "remote_links": [{"object": {"url": "https://example.com/change"}}],
    }

    async def read_issue(name, *, available_tools, issue_key):
        assert name == "get_jira_details"
        assert issue_key == state.jira_issue
        if prefetch == "error":
            raise TimeoutError("Jira request timed out")
        return details if prefetch == "success" else {"error": "Jira returned no issue"}

    async def is_older_zstream(_version):
        return False

    async def load_config():
        return {}

    flexmock(t_agent).should_receive("load_rhel_config").replace_with(load_config)
    flexmock(t_agent).should_receive("run_tool").replace_with(read_issue).once()
    flexmock(t_agent).should_receive("is_older_zstream").replace_with(is_older_zstream)

    prompt, deps = await t_agent.prepare_triage_analysis(state, [])

    assert deps.jira_issue == state.jira_issue
    if prefetch == "success":
        assert json.loads(prompt.split("Jira issue data (JSON):\n", 1)[1]) == details
        assert deps.fix_version == "rhel-10.4"
        assert deps.jira_summary == state.jira_summary == _CVE_SUMMARY
    else:
        assert "Jira issue data (JSON):" not in prompt
        assert "If it is missing, fetch the issue using get_jira_details." in prompt
        assert deps.fix_version is None
        assert deps.jira_summary is None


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
    template = t_agent.PROMPTS_DIR / "output_format.j2"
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


def test_dependency_cve_clarification_routes_to_applicability():
    state = TriageState(jira_issue="RHEL-1")
    state.cve_eligibility_result = _cve_eligibility(needs_internal_fix=False)
    state.triage_result = TriageOutputSchema(
        resolution=Resolution.CLARIFICATION_NEEDED,
        data=ClarificationNeededData(
            jira_issue="RHEL-1",
            findings="Unknown",
            additional_info_needed="Dependency ticket",
            package="example",
            cve_id="CVE-2026-1",
            dependency_component="golang",
        ),
    )
    assert t_agent.next_after_triage_output(state) == "determine_target_branch"
    assert t_agent.next_after_triage_target(state) == "check_cve_applicability"
    state.triage_result.data.dependency_component = None
    assert t_agent.next_after_triage_output(state) == "comment_in_jira"


@pytest.mark.asyncio
async def test_applicability_skips_when_any_patch_fetch_fails(tmp_path):
    state = TriageState(jira_issue="RHEL-1", target_branch="c9s")
    state.triage_result = TriageOutputSchema(
        resolution=Resolution.BACKPORT,
        data=BackportData(
            package="example",
            jira_issue="RHEL-1",
            cve_id="CVE-2026-1",
            patch_urls=["https://example.com/fix.patch"],
            justification="test",
        ),
    )

    async def clone(**kwargs):
        return tmp_path, tmp_path, True, None

    async def fail(*args, **kwargs):
        raise RuntimeError("unavailable")

    flexmock(agent_tasks).should_receive("clone_and_prep_sources").replace_with(clone)
    flexmock(t_agent).should_receive("run_tool").replace_with(fail)
    prepared, step = await t_agent.prepare_cve_applicability(state, [])
    assert prepared is None
    assert step == "comment_in_jira"
    assert state.applicability_check_skipped
    assert state.applicability_skip_reason == "upstream fix patch could not be fetched"


@pytest.mark.asyncio
async def test_render_prompt_includes_inherited_dependency_version():
    async def load_config():
        return {"current_y_streams": {"9": "rhel-9.10"}, "current_z_streams": {"9": "rhel-9.9.z"}}

    flexmock(t_agent).should_receive("is_older_zstream").replace_with(_older_zstream_false)
    flexmock(t_agent).should_receive("load_rhel_config").replace_with(load_config)
    prompt = await render_prompt(TriageInputSchema(issue="RHEL-1"), fix_version="rhel-9.10")
    assert "a dependency issue with fixVersion rhel-9.9.z" in prompt


def test_existing_rebase_build_requires_verification_after_applicability():
    state = TriageState(
        jira_issue="RHEL-1",
        triage_result=TriageOutputSchema(
            resolution=Resolution.REBASE,
            data=RebaseData(
                package="bash",
                version="5.3",
                jira_issue="RHEL-1",
                fix_version="rhel-10.3",
                existing_build_nvr="bash-5.3-1.el10",
                existing_build_issue_key="RHEL-2",
            ),
        ),
    )
    assert t_agent.next_after_cve_applicability(state) == "verify_already_fixed"
    assert state.triage_result.resolution == Resolution.ALREADY_FIXED
    assert state.triage_result.data.package_nvr == "bash-5.3-1.el10"


def test_existing_rebase_build_requires_applicability_evidence():
    state = TriageState(
        jira_issue="RHEL-1",
        applicability_check_skipped=True,
        triage_result=TriageOutputSchema(
            resolution=Resolution.REBASE,
            data=RebaseData(
                package="bash",
                version="5.3",
                jira_issue="RHEL-1",
                existing_build_nvr="bash-5.3-1.el10",
                existing_build_issue_key="RHEL-2",
            ),
        ),
    )
    assert t_agent.next_after_cve_applicability(state) == "comment_in_jira"
    assert state.triage_result.resolution == Resolution.CLARIFICATION_NEEDED


def test_already_fixed_is_not_accepted_from_model():
    with pytest.raises(ValueError, match="internal verified outcome"):
        validate_triage_output(json.dumps({"resolution": "already-fixed", "data": {}}), jira_issue="RHEL-1")


@pytest.mark.asyncio
async def test_rebuild_bad_fixed_build_requires_clarification():
    state = TriageState(
        jira_issue="RHEL-1",
        target_branch="rhel-10.3",
        triage_result=TriageOutputSchema(
            resolution=Resolution.REBUILD,
            data=RebuildData(
                package="bash",
                jira_issue="RHEL-1",
                fix_version="rhel-10.3",
                dependency_component="openssl",
                dependency_issue="RHEL-2",
            ),
        ),
    )

    async def details(*args, **kwargs):
        return {"fields": {t_agent.FIXED_IN_BUILD_CUSTOM_FIELD: "invalid"}}

    async def resolve(value):
        raise t_agent.PermanentValidationError("invalid NVR")

    flexmock(t_agent).should_receive("run_tool").replace_with(details)
    flexmock(t_agent).should_receive("resolve_brew_build").replace_with(resolve)
    await t_agent.verify_rebuild_buildroot(state, [])
    assert state.triage_result.resolution == Resolution.CLARIFICATION_NEEDED


@pytest.mark.asyncio
async def test_coordinator_buildroot_resolves_jira_build_to_nevr():
    fixed_nevr = NEVR.from_string("openssl-3.0-1.el10")
    state = TriageState(
        jira_issue="RHEL-1",
        target_branch="rhel-10.3",
        triage_result=TriageOutputSchema(
            resolution=Resolution.REBUILD,
            data=RebuildData(
                package="bash",
                jira_issue="RHEL-1",
                fix_version="rhel-10.3",
                dependency_component="openssl",
                dependency_issue="RHEL-2",
            ),
        ),
    )

    async def details(*args, **kwargs):
        return {"fields": {t_agent.FIXED_IN_BUILD_CUSTOM_FIELD: "openssl-3.0-1.el10"}}

    async def resolve(value):
        return SimpleNamespace(nevr=fixed_nevr)

    async def buildroot(branch, component, build, *, fix_version):
        assert build == fixed_nevr
        return True

    flexmock(t_agent).should_receive("run_tool").replace_with(details)
    flexmock(t_agent).should_receive("resolve_brew_build").replace_with(resolve)
    flexmock(t_agent).should_receive("check_build_in_buildroot").replace_with(buildroot)
    assert await t_agent.read_rebuild_buildroot(state, []) == (True, "openssl-3.0-1.el10")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "defer, expected", [(True, Resolution.REBUILD), (False, Resolution.POSTPONED_DEPENDENCY)]
)
async def test_verified_rebuild_preserves_coordinator_barrier(defer, expected):
    state = TriageState(
        jira_issue="RHEL-1",
        triage_result=TriageOutputSchema(
            resolution=Resolution.REBUILD,
            data=RebuildData(package="bash", jira_issue="RHEL-1"),
        ),
    )

    @asynccontextmanager
    async def gateway(*args):
        yield []

    async def verify(state, tools):
        state.triage_result = TriageOutputSchema(
            resolution=Resolution.POSTPONED_DEPENDENCY,
            data=PostponedData(
                summary="Waiting for buildroot", jira_issue="RHEL-1", pending_issues=["RHEL-2"]
            ),
        )

    flexmock(analysis).should_receive("_gateway").replace_with(gateway)
    flexmock(t_agent).should_receive("verify_rebuild_buildroot").replace_with(verify)
    result = await analysis.verify_rebuild(state, None, defer)
    assert result.triage_result.resolution == expected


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


def _adf_ymir_clarification_body(reason: str | None = None, extra_text: str | None = None) -> dict:
    """Build an ADF body for a Ymir clarification comment, as Jira REST v3
    (get_jira_details) returns it: marker + clarification-needed resolution,
    optionally the typed verification reason and extra findings text."""
    content = [
        _adf_paragraph({"type": "text", "text": "Output from Ymir Triage Agent: "}),
        _adf_paragraph(
            {"type": "text", "text": "Resolution", "marks": [{"type": "strong"}]},
            {"type": "text", "text": f": {Resolution.CLARIFICATION_NEEDED.value}"},
        ),
    ]
    if reason:
        content.append(
            _adf_paragraph(
                {"type": "text", "text": "Reason", "marks": [{"type": "strong"}]},
                {"type": "text", "text": f": {reason}"},
            )
        )
    if extra_text:
        content.append(_adf_paragraph({"type": "text", "text": extra_text}))
    return {"type": "doc", "version": 1, "content": content}


YMIR_BOT_EMAIL = "ymir-bot@redhat.com"


@pytest.fixture(autouse=True)
def _ymir_bot_email(monkeypatch):
    monkeypatch.setenv("JIRA_EMAIL", YMIR_BOT_EMAIL)


def _details_with_comments(*bodies) -> dict:
    """Wrap comment bodies (ADF dicts or plain strings) in the get_jira_details shape.

    Bodies carrying the Ymir marker are authored by the Ymir bot account.
    """
    comments = []
    for body in bodies:
        comment = {"body": body}
        if "Output from Ymir " in extract_text_from_adf(body):
            comment["author"] = {"emailAddress": YMIR_BOT_EMAIL}
        comments.append(comment)
    return {"fields": {"comment": {"comments": comments}}}


@pytest.mark.asyncio
@pytest.mark.asyncio
async def test_same_question_answered_true_for_matching_reason():
    """A verified employee answer plus a prior clarification with the same
    reason means the question was already asked and answered."""

    async def _rh_employee(account_id):
        assert account_id == "aorto"
        return True

    details = _details_with_comments(
        _adf_ymir_clarification_body(reason="dependency_discovery_incomplete"),
        "a human reply",
    )
    comments = details["fields"]["comment"]["comments"]
    comments[0]["id"] = "10000"
    comments[1]["id"] = "10001"
    comments[1]["author"] = {"accountId": "aorto"}

    async def _mock_run_tool(*_args, **_kwargs):
        return details

    flexmock(t_agent).should_receive("run_tool").replace_with(_mock_run_tool)
    flexmock(jira_comments).should_receive("is_rh_employee").replace_with(_rh_employee)

    assert (
        await t_agent._same_question_already_answered(
            "RHEL-99999", "10001", reason="dependency_discovery_incomplete", available_tools=[]
        )
        is True
    )


@pytest.mark.asyncio
async def test_same_question_answered_true_for_matching_findings():
    """Without a typed reason, a prior clarification containing the same
    findings prefix counts as the same question."""

    async def _rh_employee(_account_id):
        return True

    findings = "The already-fixed build foo-1.0-2.el9 is for package bar, not foo."
    details = _details_with_comments(
        _adf_ymir_clarification_body(extra_text=findings),
        "a human reply",
    )
    comments = details["fields"]["comment"]["comments"]
    comments[0]["id"] = "10000"
    comments[1]["id"] = "10001"
    comments[1]["author"] = {"accountId": "aorto"}

    async def _mock_run_tool(*_args, **_kwargs):
        return details

    flexmock(t_agent).should_receive("run_tool").replace_with(_mock_run_tool)
    flexmock(jira_comments).should_receive("is_rh_employee").replace_with(_rh_employee)

    assert (
        await t_agent._same_question_already_answered(
            "RHEL-99999", "10001", findings=findings, available_tools=[]
        )
        is True
    )


@pytest.mark.asyncio
async def test_same_question_answered_false_without_comment_reference():
    """Without a referenced answer there is nothing to verify: ask the question."""

    flexmock(t_agent).should_receive("run_tool").never()
    flexmock(jira_comments).should_receive("is_rh_employee").never()

    assert (
        await t_agent._same_question_already_answered(
            "RHEL-99999", None, reason="dependency_discovery_incomplete", available_tools=[]
        )
        is False
    )


@pytest.mark.asyncio
async def test_same_question_answered_false_comment_not_found():
    """A reference that matches no comment in the thread fails closed."""

    details = _details_with_comments(
        _adf_ymir_clarification_body(reason="dependency_discovery_incomplete"),
        "a human reply",
    )
    comments = details["fields"]["comment"]["comments"]
    comments[0]["id"] = "10000"
    comments[1]["id"] = "10001"
    comments[1]["author"] = {"accountId": "aorto"}

    async def _mock_run_tool(*_args, **_kwargs):
        return details

    flexmock(t_agent).should_receive("run_tool").replace_with(_mock_run_tool)
    flexmock(jira_comments).should_receive("is_rh_employee").never()

    assert (
        await t_agent._same_question_already_answered(
            "RHEL-99999", "99999", reason="dependency_discovery_incomplete", available_tools=[]
        )
        is False
    )


@pytest.mark.asyncio
async def test_same_question_answered_false_ymir_comment_reference():
    """Referencing one of Ymir's own comments never suppresses the question."""

    details = _details_with_comments(
        _adf_ymir_clarification_body(reason="dependency_discovery_incomplete"),
        _adf_ymir_postponed_body(Resolution.REBUILD, summary="rebuild queued"),
    )
    comments = details["fields"]["comment"]["comments"]
    comments[1]["id"] = "10001"
    comments[1]["author"] = {"accountId": "aorto"}

    async def _mock_run_tool(*_args, **_kwargs):
        return details

    flexmock(t_agent).should_receive("run_tool").replace_with(_mock_run_tool)
    flexmock(jira_comments).should_receive("is_rh_employee").never()

    assert (
        await t_agent._same_question_already_answered(
            "RHEL-99999", "10001", reason="dependency_discovery_incomplete", available_tools=[]
        )
        is False
    )


@pytest.mark.asyncio
async def test_same_question_answered_false_bot_author_without_marker(monkeypatch):
    """A Ymir bot comment is excluded by its author email even without the marker."""
    monkeypatch.setenv("JIRA_EMAIL", "ymir-bot@redhat.com")

    details = _details_with_comments(
        _adf_ymir_clarification_body(reason="dependency_discovery_incomplete"),
        "bot notice without marker",
    )
    comments = details["fields"]["comment"]["comments"]
    comments[1]["id"] = "10001"
    comments[1]["author"] = {"emailAddress": "ymir-bot@redhat.com"}

    async def _mock_run_tool(*_args, **_kwargs):
        return details

    flexmock(t_agent).should_receive("run_tool").replace_with(_mock_run_tool)
    flexmock(jira_comments).should_receive("is_rh_employee").never()

    assert (
        await t_agent._same_question_already_answered(
            "RHEL-99999", "10001", reason="dependency_discovery_incomplete", available_tools=[]
        )
        is False
    )


@pytest.mark.asyncio
async def test_same_question_answered_false_non_rh_employee():
    """An answer from an account outside the Red Hat Employee group does not count."""

    async def _rh_employee(_account_id):
        return False

    details = _details_with_comments(
        _adf_ymir_clarification_body(reason="dependency_discovery_incomplete"),
        "an external collaborator's reply",
    )
    comments = details["fields"]["comment"]["comments"]
    comments[1]["id"] = "10001"
    comments[1]["author"] = {"accountId": "external"}

    async def _mock_run_tool(*_args, **_kwargs):
        return details

    flexmock(t_agent).should_receive("run_tool").replace_with(_mock_run_tool)
    flexmock(jira_comments).should_receive("is_rh_employee").replace_with(_rh_employee).once()

    assert (
        await t_agent._same_question_already_answered(
            "RHEL-99999", "10001", reason="dependency_discovery_incomplete", available_tools=[]
        )
        is False
    )


@pytest.mark.asyncio
async def test_same_question_answered_false_without_author_account():
    """An answer without an author account id cannot be verified: fail closed."""

    details = _details_with_comments(
        _adf_ymir_clarification_body(reason="dependency_discovery_incomplete"),
        "a reply without author metadata",
    )
    comments = details["fields"]["comment"]["comments"]
    comments[1]["id"] = "10001"

    async def _mock_run_tool(*_args, **_kwargs):
        return details

    flexmock(t_agent).should_receive("run_tool").replace_with(_mock_run_tool)
    flexmock(jira_comments).should_receive("is_rh_employee").never()

    assert (
        await t_agent._same_question_already_answered(
            "RHEL-99999", "10001", reason="dependency_discovery_incomplete", available_tools=[]
        )
        is False
    )


@pytest.mark.asyncio
async def test_same_question_answered_false_for_new_question():
    """A verified answer to one question does not suppress a different question:
    the prior clarification must record the same reason."""

    async def _rh_employee(_account_id):
        return True

    details = _details_with_comments(
        _adf_ymir_clarification_body(reason="active_builds_not_closed"),
        "a human reply",
    )
    comments = details["fields"]["comment"]["comments"]
    comments[0]["id"] = "10000"
    comments[1]["id"] = "10001"
    comments[1]["author"] = {"accountId": "aorto"}

    async def _mock_run_tool(*_args, **_kwargs):
        return details

    flexmock(t_agent).should_receive("run_tool").replace_with(_mock_run_tool)
    flexmock(jira_comments).should_receive("is_rh_employee").replace_with(_rh_employee)

    assert (
        await t_agent._same_question_already_answered(
            "RHEL-99999", "10001", reason="dependency_discovery_incomplete", available_tools=[]
        )
        is False
    )


@pytest.mark.asyncio
async def test_same_question_answered_false_without_prior_clarification():
    """A verified answer with no prior clarification on the issue means the
    question was never asked: nothing was answered yet."""

    async def _rh_employee(_account_id):
        return True

    details = _details_with_comments(
        _adf_ymir_postponed_body(Resolution.REBUILD, summary="rebuild queued"),
        "a human reply",
    )
    comments = details["fields"]["comment"]["comments"]
    comments[1]["id"] = "10001"
    comments[1]["author"] = {"accountId": "aorto"}

    async def _mock_run_tool(*_args, **_kwargs):
        return details

    flexmock(t_agent).should_receive("run_tool").replace_with(_mock_run_tool)
    flexmock(jira_comments).should_receive("is_rh_employee").replace_with(_rh_employee)

    assert (
        await t_agent._same_question_already_answered(
            "RHEL-99999", "10001", reason="dependency_discovery_incomplete", available_tools=[]
        )
        is False
    )


@pytest.mark.asyncio
async def test_same_question_answered_false_jira_lookup_failure():
    """A failed comment lookup falls back to asking the question."""

    async def _mock_run_tool(*_args, **_kwargs):
        raise ToolError("Jira is down")

    flexmock(t_agent).should_receive("run_tool").replace_with(_mock_run_tool)

    assert (
        await t_agent._same_question_already_answered(
            "RHEL-99999", "10001", reason="dependency_discovery_incomplete", available_tools=[]
        )
        is False
    )


def test_rebase_existing_build_conversion_preserves_maintainer_answer_reference():
    """The maintainer answer comment reference survives validation and the
    internal rebase-to-already-fixed conversion."""
    answer = {
        "resolution": "rebase",
        "maintainer_answer_comment_id": "10001",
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
    assert output.maintainer_answer_comment_id == "10001"


def test_triage_output_defaults_maintainer_answer_reference_to_none():
    """Without the optional key the reference defaults to None (deterministic
    verifications keep running)."""
    answer = {
        "resolution": "error",
        "data": {"details": "boom", "jira_issue": "RHEL-1"},
    }

    normalized = validate_triage_output(json.dumps(answer), jira_issue="RHEL-1")
    output = TriageOutputSchema.model_validate_json(normalized)

    assert output.maintainer_answer_comment_id is None


# --- verify_already_fixed: answered clarifications are not re-asked -------


def _already_fixed_state(jira_issue: str = "RHEL-ALREADY") -> TriageState:
    return TriageState(
        jira_issue=jira_issue,
        ticket_fix_version="rhel-9.8.z",
        downstream_component="foo",
        triage_result=TriageOutputSchema(
            resolution=Resolution.ALREADY_FIXED,
            maintainer_answer_comment_id="10001",
            data=AlreadyFixedData(
                explanation="Build foo-1.0-2.el9_8 already contains the fix.",
                jira_issue=jira_issue,
                package="foo",
                package_nvr="foo-1.0-2.el9_8",
                package_issue_key="RHEL-2",
                target_version="1.0",
                fix_version="rhel-9.8.z",
            ),
        ),
    )


def _mock_rhel_config():
    flexmock(t_agent).should_receive("load_rhel_config").replace_with(_async_config)
    flexmock(t_agent).should_receive("normalize_fix_version").replace_with(lambda version, _config: version)


async def _async_config():
    return {}


@pytest.mark.asyncio
async def test_verify_already_fixed_repeated_question_not_reasked_when_answered():
    """The cross-check always runs. When it falls back to the same
    clarification question a verified maintainer already answered, the
    model's answer-informed result stands instead of re-asking."""

    state = _already_fixed_state()

    findings = "The already-fixed build foo-1.0-2.el9_8 could not be found in Brew."
    # The same findings were posted as a clarification before, and a verified
    # Red Hat employee answered afterwards.
    details = _details_with_comments(
        _adf_ymir_clarification_body(extra_text=findings),
        "the completed build is foo-1.0-2.el9_8 as you asked",
    )
    comments = details["fields"]["comment"]["comments"]
    comments[0]["id"] = "10000"
    comments[1]["id"] = "10001"
    comments[1]["author"] = {"accountId": "aorto"}

    async def _mock_details(*_args, **kwargs):
        assert kwargs.get("issue_key") == "RHEL-ALREADY"
        return details

    async def _rh_employee(_account_id):
        return True

    async def _verify(**kwargs):
        return (findings, "Please provide a build that exists in Brew.")

    _mock_rhel_config()
    flexmock(t_agent).should_receive("run_tool").replace_with(_mock_details)
    flexmock(jira_comments).should_receive("is_rh_employee").replace_with(_rh_employee)
    # The cross-check MUST run: only the repeated question is suppressed.
    flexmock(t_agent).should_receive("verify_already_fixed_build").replace_with(_verify).once()

    await t_agent.verify_already_fixed(state, [])

    assert state.triage_result.resolution == Resolution.ALREADY_FIXED
    assert state.triage_result.maintainer_answer_comment_id == "10001"


@pytest.mark.asyncio
async def test_verify_already_fixed_runs_without_verified_answer_despite_reference():
    """The model reference alone is not proof: when the referenced comment
    does not exist in the thread the cross-check still runs."""

    state = _already_fixed_state()

    findings = "The already-fixed build foo-1.0-2.el9_8 could not be found in Brew."

    # The referenced comment id matches nothing in the thread.
    async def details(*_args, **kwargs):
        return {
            "fields": {
                "comment": {
                    "comments": [
                        {
                            "id": "10000",
                            "body": _adf_ymir_clarification_body(extra_text=findings),
                        }
                    ]
                }
            }
        }

    async def _verify(**kwargs):
        return (findings, "Please provide a build.")

    _mock_rhel_config()
    flexmock(t_agent).should_receive("run_tool").replace_with(details)
    flexmock(t_agent).should_receive("verify_already_fixed_build").replace_with(_verify).once()

    await t_agent.verify_already_fixed(state, [])

    # The unverified reference cannot suppress the question: it is asked.
    assert state.triage_result.resolution == Resolution.CLARIFICATION_NEEDED


@pytest.mark.asyncio
async def test_verify_already_fixed_new_question_asked_despite_verified_answer():
    """A verified answer to one question does not suppress a different,
    never-asked question from the cross-check."""

    state = _already_fixed_state()

    # A prior clarification asked a different question; the verified answer
    # addressed that one, not the cross-check's new findings.
    findings = "The already-fixed build foo-1.0-2.el9_8 could not be found in Brew."
    details = _details_with_comments(
        _adf_ymir_clarification_body(extra_text="A different, earlier question was asked here."),
        "an answer to that different question",
    )
    comments = details["fields"]["comment"]["comments"]
    comments[0]["id"] = "10000"
    comments[1]["id"] = "10001"
    comments[1]["author"] = {"accountId": "aorto"}

    async def _mock_details(*_args, **kwargs):
        assert kwargs.get("issue_key") == "RHEL-ALREADY"
        return details

    async def _rh_employee(_account_id):
        return True

    async def _verify(**kwargs):
        return (findings, "Please provide a build that exists in Brew.")

    _mock_rhel_config()
    flexmock(t_agent).should_receive("run_tool").replace_with(_mock_details)
    flexmock(jira_comments).should_receive("is_rh_employee").replace_with(_rh_employee)
    flexmock(t_agent).should_receive("verify_already_fixed_build").replace_with(_verify).once()

    await t_agent.verify_already_fixed(state, [])

    assert state.triage_result.resolution == Resolution.CLARIFICATION_NEEDED
    assert findings[:80] in state.triage_result.data.findings


@pytest.mark.asyncio
async def test_verify_already_fixed_skip_still_validates_ticket_fields():
    """An answered clarification does not bypass the ticket-field validation:
    a model fix version that disagrees with the ticket is still clarified."""

    state = _already_fixed_state()
    state.ticket_fix_version = "rhel-9.9.z"

    async def details(*_args, **kwargs):
        return {
            "fields": {
                "comment": {
                    "comments": [
                        {"body": _adf_ymir_postponed_body(Resolution.CLARIFICATION_NEEDED)},
                        {"body": "here is the build you asked for"},
                    ]
                }
            }
        }

    _mock_rhel_config()
    flexmock(t_agent).should_receive("run_tool").replace_with(details)
    # The Brew cross-check must never run: the ticket mismatch clarifies first.
    flexmock(t_agent).should_receive("verify_already_fixed_build").never()

    await t_agent.verify_already_fixed(state, [])

    assert state.triage_result.resolution == Resolution.CLARIFICATION_NEEDED


# --- verify_rebuild_buildroot: answered clarifications are not re-asked ----


def _rebuild_state(jira_issue: str = "RHEL-REBUILD") -> TriageState:
    return TriageState(
        jira_issue=jira_issue,
        target_branch="rhel-9.8",
        triage_result=TriageOutputSchema(
            resolution=Resolution.REBUILD,
            maintainer_answer_comment_id="10001",
            data=RebuildData(
                jira_issue=jira_issue,
                package="pkg",
                fix_version="rhel-9.8.z",
                dependency_issue="RHEL-DEP",
                dependency_component="dep",
            ),
        ),
    )


@pytest.mark.asyncio
async def test_rebuild_repeated_question_not_reasked_when_answered():
    """The already-built verification always runs. When it falls back to the
    same clarification question a verified maintainer already answered, the
    model's answer-informed rebuild stands instead of re-asking; the
    buildroot check still runs."""

    state = _rebuild_state()

    # The same clarification was posted before — with the actual findings text
    # the workflow generates (no typed "Reason:" line exists in real comments)
    # — and a verified Red Hat employee answered afterwards.
    findings = (
        "Dependency RPM discovery for pkg reached its safety limit before all "
        "installed packages could be resolved to the dep source component."
    )
    details = _details_with_comments(
        _adf_ymir_clarification_body(extra_text=findings),
        "installed_pkgs.log shows dep-1.0, older than required",
    )
    comments = details["fields"]["comment"]["comments"]
    comments[0]["id"] = "10000"
    comments[1]["id"] = "10001"
    comments[1]["author"] = {"accountId": "aorto"}

    async def _mock_details(*_args, issue_key=None, **kwargs):
        if issue_key == "RHEL-REBUILD":
            return details
        return {"fields": {t_agent.FIXED_IN_BUILD_CUSTOM_FIELD: "dep-1-1.el9"}}

    async def _rh_employee(_account_id):
        return True

    async def check(request):
        return VerificationOutcome(
            VerificationVerdict.CLARIFICATION,
            request.fixed_dependency,
            reason=VerificationReason.DEPENDENCY_DISCOVERY_INCOMPLETE,
        )

    async def buildroot(*args, **kwargs):
        return True

    async def resolve(_nvr):
        return SimpleNamespace(nevr=NEVR.from_string("dep-1-1.el9"))

    flexmock(t_agent).should_receive("run_tool").replace_with(_mock_details)
    flexmock(jira_comments).should_receive("is_rh_employee").replace_with(_rh_employee)
    # The verification MUST run: only the repeated question is suppressed.
    flexmock(t_agent).should_receive("verify_package_built_with_fixed_dependency").replace_with(check).once()
    flexmock(t_agent).should_receive("check_build_in_buildroot").replace_with(buildroot).once()
    flexmock(t_agent).should_receive("resolve_brew_build").replace_with(resolve)

    await t_agent.verify_rebuild_buildroot(state, [])

    # The rebuild resolution stands: the maintainer's answer is not overridden.
    assert state.triage_result.resolution == Resolution.REBUILD


@pytest.mark.asyncio
async def test_rebuild_verification_runs_without_verified_answer_despite_reference():
    """The model reference alone is not proof: when the referenced comment
    does not exist in the thread the already-built verification still runs."""

    state = _rebuild_state()

    # The referenced comment id matches nothing in the thread.
    async def details(*_args, issue_key=None, **kwargs):
        if issue_key == "RHEL-REBUILD":
            return {
                "fields": {
                    "comment": {
                        "comments": [
                            {
                                "id": "10000",
                                "body": _adf_ymir_postponed_body(Resolution.CLARIFICATION_NEEDED),
                            }
                        ]
                    }
                }
            }
        return {"fields": {t_agent.FIXED_IN_BUILD_CUSTOM_FIELD: "dep-1-1.el9"}}

    async def check(request):
        return VerificationOutcome(
            VerificationVerdict.CLARIFICATION,
            request.fixed_dependency,
            reason=VerificationReason.DEPENDENCY_DISCOVERY_INCOMPLETE,
        )

    async def resolve(_nvr):
        return SimpleNamespace(nevr=NEVR.from_string("dep-1-1.el9"))

    flexmock(t_agent).should_receive("run_tool").replace_with(details)
    flexmock(t_agent).should_receive("verify_package_built_with_fixed_dependency").replace_with(check).once()
    flexmock(t_agent).should_receive("resolve_brew_build").replace_with(resolve)

    await t_agent.verify_rebuild_buildroot(state, [])

    # The unverified reference cannot suppress the question: it is asked.
    assert state.triage_result.resolution == Resolution.CLARIFICATION_NEEDED
