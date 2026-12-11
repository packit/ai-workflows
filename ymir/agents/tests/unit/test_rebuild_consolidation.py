import pytest
from beeai_framework.tools import ToolError
from flexmock import flexmock

from ymir.agents import rebuild_consolidation
from ymir.agents.rebuild_agent import _clear_rebuild_resolved_errors
from ymir.agents.rebuild_consolidation import SiblingRebuildAnalysis, build_rebuild_siblings_jql
from ymir.common.brew import BrewBuild, TransientInfrastructureError
from ymir.common.constants import FIXED_IN_BUILD_CUSTOM_FIELD
from ymir.common.models import (
    ConsolidatedIssue,
    CVEEligibilityResult,
    RebuildData,
    TriageEligibility,
)


def _stub_sibling_candidate(monkeypatch, fixed_in_build):
    async def run_tool(name, **kwargs):
        if name == "search_jira_issues":
            return [{"key": "RHEL-200", "fields": {"summary": "CVE-2026-1234 sibling"}}]
        if name == "check_cve_triage_eligibility":
            return CVEEligibilityResult(
                is_cve=True,
                eligibility=TriageEligibility.IMMEDIATELY,
                reason="eligible",
            ).model_dump()
        if name == "get_jira_details":
            return {"fields": {FIXED_IN_BUILD_CUSTOM_FIELD: fixed_in_build}}
        raise AssertionError(f"Unexpected tool: {name}")

    class SiblingAgent:
        async def run(self, *_args, **_kwargs):
            analysis = SiblingRebuildAnalysis(
                include_in_rebuild=True,
                dependency_issue="RHEL-DEP",
                dependency_component="golang",
                cve_id="CVE-2026-1234",
            )
            return flexmock(last_message=flexmock(text=analysis.model_dump_json()))

    monkeypatch.setattr(rebuild_consolidation, "run_tool", run_tool)
    monkeypatch.setattr(rebuild_consolidation, "ReasoningAgent", lambda **_kwargs: SiblingAgent())
    monkeypatch.setattr(rebuild_consolidation, "get_chat_model", lambda: object())

    return RebuildData(
        package="git-lfs",
        jira_issue="RHEL-100",
        fix_version="rhel-9.8.z",
        dependency_component="golang",
    )


def test_build_rebuild_siblings_jql():
    jql = build_rebuild_siblings_jql("RHEL-100", "git-lfs", "rhel-9.8")
    assert 'component = "git-lfs"' in jql
    assert 'fixVersion in ("rhel-9.8", "rhel-9.8.z", "rhel-9.8.0.z")' in jql
    assert 'key != "RHEL-100"' in jql
    assert 'labels = "SecurityTracking"' in jql
    assert "labels not in" in jql
    assert '"ymir_triaged_rebuild"' not in jql
    assert '"ymir_rebuilt"' not in jql
    assert '"ymir_triaged_not_affected"' in jql
    assert '"ymir_triaged_already_fixed"' in jql
    assert '"ymir_triaged_deferred_rebuild"' in jql
    assert '"ymir_triaged_deferred_rebase"' in jql
    assert '"ymir_triaged_deferred_backport"' in jql
    assert '"ymir_triage_only"' in jql
    assert '"ymir_triaged_backport"' in jql
    assert '"ymir_triaged_rebase"' in jql
    assert 'status in ("New", "Planning")' in jql


def test_build_rebuild_siblings_jql_filters_modular_stream():
    jql = build_rebuild_siblings_jql(
        "RHEL-100", "postgis", "rhel-9.8", downstream_component="postgresql:16/postgis"
    )
    assert 'cf[10669] = "postgresql:16/postgis"' in jql
    assert 'component = "postgis"' in jql


def test_build_rebuild_siblings_jql_no_filter_for_nonmodular():
    jql = build_rebuild_siblings_jql("RHEL-100", "curl", "rhel-9.8", downstream_component="curl")
    assert "cf[10669]" not in jql


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [False, True])
async def test_successful_consolidated_rebuild_clears_primary_and_distinct_siblings(dry_run):
    calls = []

    async def mock_clear(redis_conn, issue, queue, *, target_branch, dry_run):
        calls.append((redis_conn, issue, queue, target_branch, dry_run))

    from ymir.agents import rebuild_agent

    flexmock(rebuild_agent).should_receive("clear_resolved_errors").replace_with(mock_clear).once()
    redis = object()
    data = RebuildData(
        package="git-lfs",
        jira_issue="RHEL-100",
        consolidated_issues=[
            ConsolidatedIssue(issue_key="RHEL-200"),
            ConsolidatedIssue(issue_key="RHEL-100"),
            ConsolidatedIssue(issue_key="RHEL-200"),
            ConsolidatedIssue(issue_key="RHEL-300"),
        ],
    )

    await _clear_rebuild_resolved_errors(
        redis, data, "rebuild_queue_c10s", target_branch="rhel-10.3", dry_run=dry_run
    )

    assert calls == [(redis, data.all_jira_issues, "rebuild_queue_c10s", "rhel-10.3", dry_run)]


def test_build_rebuild_siblings_jql_escapes_component_quotes():
    jql = build_rebuild_siblings_jql("RHEL-100", 'comp"name', "rhel-9.8.z")
    assert r'component = "comp\"name"' in jql
    assert 'fixVersion in ("rhel-9.8", "rhel-9.8.z", "rhel-9.8.0.z")' in jql


@pytest.mark.asyncio
async def test_rebuild_sibling_missing_fixed_in_build_is_excluded(monkeypatch):
    data = _stub_sibling_candidate(monkeypatch, fixed_in_build=None)
    monkeypatch.setattr(
        rebuild_consolidation,
        "resolve_brew_build",
        lambda *_args: pytest.fail("missing Fixed in Build must not be resolved"),
    )

    siblings, summary = await rebuild_consolidation.find_rebuild_siblings(
        "RHEL-100", data, [], target_branch="rhel-9.8"
    )

    assert siblings == []
    assert "dependency has no valid Fixed in Build" in summary


def _stub_sibling_applicability_agent(monkeypatch, result):
    class ApplicabilityAgent:
        async def run(self, *_args, **_kwargs):
            return flexmock(last_message=flexmock(text=result.model_dump_json()))

    monkeypatch.setattr(
        rebuild_consolidation, "create_applicability_agent", lambda *_args, **_kwargs: ApplicabilityAgent()
    )
    monkeypatch.setattr(rebuild_consolidation, "get_agent_execution_config", dict)


@pytest.mark.asyncio
async def test_sibling_applicability_excludes_runtime_shared_library(monkeypatch, tmp_path):
    """A runtime-only sibling keeps its own triage instead of being rebuilt."""
    from ymir.common.models import ApplicabilityResult, DeliveryMode

    _stub_sibling_applicability_agent(
        monkeypatch,
        ApplicabilityResult(
            is_affected=True,
            explanation="Affected via the shared library only.",
            delivery=DeliveryMode.RUNTIME_SHARED_LIBRARY,
            header_or_abi_exposure=False,
        ),
    )

    exclusion = await rebuild_consolidation._check_sibling_applicability(
        candidate_key="RHEL-200",
        cve_id="CVE-2026-1234",
        package="git-lfs",
        target_branch="rhel-9.8",
        dep_component="golang",
        dep_issue_key="RHEL-DEP",
        local_clone=tmp_path,
        unpacked_sources=tmp_path,
        available_tools=[],
    )

    assert exclusion is not None
    assert "runtime shared library" in exclusion


@pytest.mark.asyncio
async def test_sibling_applicability_includes_compiled_in_consumer(monkeypatch, tmp_path):
    """A compiled-in (or unclassified) affected sibling joins the rebuild."""
    from ymir.common.models import ApplicabilityResult, DeliveryMode

    _stub_sibling_applicability_agent(
        monkeypatch,
        ApplicabilityResult(
            is_affected=True,
            explanation="Affected: the dependency is compiled in.",
            delivery=DeliveryMode.COMPILED_IN,
            header_or_abi_exposure=False,
        ),
    )

    exclusion = await rebuild_consolidation._check_sibling_applicability(
        candidate_key="RHEL-200",
        cve_id="CVE-2026-1234",
        package="git-lfs",
        target_branch="rhel-9.8",
        dep_component="golang",
        dep_issue_key="RHEL-DEP",
        local_clone=tmp_path,
        unpacked_sources=tmp_path,
        available_tools=[],
    )

    assert exclusion is None


@pytest.mark.asyncio
async def test_rebuild_sibling_transient_dependency_verification_propagates(monkeypatch):
    data = _stub_sibling_candidate(monkeypatch, fixed_in_build="golang-1.22-1.el9")

    async def resolve(_nvr):
        return BrewBuild({"name": "golang", "version": "1.22", "release": "1.el9"})

    async def check_buildroot(*_args, **_kwargs):
        raise TransientInfrastructureError("Brew unavailable")

    monkeypatch.setattr(rebuild_consolidation, "resolve_brew_build", resolve)
    monkeypatch.setattr(rebuild_consolidation, "check_build_in_buildroot", check_buildroot)

    with pytest.raises(TransientInfrastructureError, match="Brew unavailable"):
        await rebuild_consolidation.find_rebuild_siblings("RHEL-100", data, [], target_branch="rhel-9.8")


@pytest.mark.asyncio
async def test_rebuild_sibling_transient_jira_lookup_propagates(monkeypatch):
    data = _stub_sibling_candidate(monkeypatch, fixed_in_build="golang-1.22-1.el9")
    base_run_tool = rebuild_consolidation.run_tool

    async def run_tool(name, **kwargs):
        if name == "get_jira_details":
            raise ConnectionError("Jira unavailable")
        return await base_run_tool(name, **kwargs)

    monkeypatch.setattr(rebuild_consolidation, "run_tool", run_tool)

    with pytest.raises(TransientInfrastructureError, match="Jira unavailable"):
        await rebuild_consolidation.find_rebuild_siblings("RHEL-100", data, [], target_branch="rhel-9.8")


@pytest.mark.asyncio
async def test_rebuild_sibling_unexpected_dependency_verification_never_includes(monkeypatch):
    data = _stub_sibling_candidate(monkeypatch, fixed_in_build="golang-1.22-1.el9")

    async def resolve(_nvr):
        return BrewBuild({"name": "golang", "version": "1.22", "release": "1.el9"})

    async def check_buildroot(*_args, **_kwargs):
        raise RuntimeError("unexpected verifier failure")

    monkeypatch.setattr(rebuild_consolidation, "resolve_brew_build", resolve)
    monkeypatch.setattr(rebuild_consolidation, "check_build_in_buildroot", check_buildroot)

    siblings, summary = await rebuild_consolidation.find_rebuild_siblings(
        "RHEL-100", data, [], target_branch="rhel-9.8"
    )

    assert siblings == []
    assert "dependency verification failed" in summary


@pytest.mark.asyncio
async def test_rebuild_sibling_inaccessible_dependency_issue_is_excluded(monkeypatch):
    data = _stub_sibling_candidate(monkeypatch, fixed_in_build="golang-1.22-1.el9")
    inaccessible = ToolError("dependency issue not found")
    inaccessible.context = {"additional_context": {"exception": "ClientResponseError: 404"}}
    base_run_tool = rebuild_consolidation.run_tool

    async def run_tool(name, **kwargs):
        if name == "get_jira_details" and kwargs.get("issue_key") == "RHEL-DEP":
            raise inaccessible
        return await base_run_tool(name, **kwargs)

    monkeypatch.setattr(rebuild_consolidation, "run_tool", run_tool)

    siblings, summary = await rebuild_consolidation.find_rebuild_siblings(
        "RHEL-100", data, [], target_branch="rhel-9.8"
    )

    assert siblings == []
    assert "dependency issue not accessible" in summary
