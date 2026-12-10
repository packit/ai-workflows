import json

import pytest
from pydantic import ValidationError

from ymir.common.models import (
    AUTOMATED_RESOLUTION_NOT_SUPPORTED,
    POSTPONEMENT_NOTE,
    TRIAGE_DISCLAIMER,
    AlreadyFixedData,
    ApplicabilityResult,
    AssessedApplicabilityResult,
    BackportData,
    ClarificationNeededData,
    ConfidenceAssessment,
    ConsolidatedIssue,
    DeliveryMode,
    ErrorData,
    ErrorListEntry,
    NotAffectedData,
    NotDirectlyVulnerableData,
    OpenEndedAnalysisData,
    PackageReproducerConfig,
    PostponedData,
    RebaseData,
    RebuildData,
    ReproducerInputSchema,
    ReproducerOutputSchema,
    Resolution,
    Task,
    TriageOutputSchema,
)


def test_package_reproducer_config_defaults_test_repository():
    assert PackageReproducerConfig().test_repository is None


def test_package_reproducer_config_accepts_https_test_repository():
    config = PackageReproducerConfig(test_repository="https://gitlab.com/redhat/rhel/tests/shared.git/")

    assert config.test_repository == "https://gitlab.com/redhat/rhel/tests/shared.git"


def test_package_reproducer_config_accepts_default_https_port():
    config = PackageReproducerConfig(test_repository="https://gitlab.com:443/redhat/rhel/tests/shared.git")

    assert config.test_repository == "https://gitlab.com:443/redhat/rhel/tests/shared.git"


@pytest.mark.parametrize(
    "repository_url",
    [
        "http://gitlab.com/redhat/rhel/tests/bash",
        "https://user:password@example.com/tests.git",  # pragma: allowlist secret
        "https://example.com/",
        "https://example.com/tests.git?token=secret",
        "https://github.com/redhat/rhel/tests/shared",
        "https://gitlab.cee.redhat.com/redhat/rhel/tests/shared",
        "https://gitlab.com/another-group/rhel/tests/shared",
        "https://gitlab.com/redhat",
        "https://gitlab.com/redhat/../other-group/tests/shared",
        "https://gitlab.com/redhat/%2e%2e/other-group/tests/shared",
        "https://gitlab.com/redhat/%252e%252e/other-group/tests/shared",
        "https://gitlab.com:not-a-port/redhat/rhel/tests/shared",
        "https://gitlab.com:8443/redhat/rhel/tests/shared",
    ],
)
def test_package_reproducer_config_rejects_invalid_test_repository(repository_url):
    with pytest.raises(ValidationError):
        PackageReproducerConfig(test_repository=repository_url)


def test_package_reproducer_config_accepts_test_directory_prefix():
    config = PackageReproducerConfig(test_directory_prefix="packages/ruby/")

    assert config.test_directory_prefix == "packages/ruby"


@pytest.mark.parametrize("prefix", ["", "/packages/ruby", "../ruby", "packages/../ruby"])
def test_package_reproducer_config_rejects_unsafe_test_directory_prefix(prefix):
    with pytest.raises(ValidationError, match="test_directory_prefix"):
        PackageReproducerConfig(test_directory_prefix=prefix)


def test_backport_formatting():
    data = BackportData(
        package="readline",
        patch_urls=["https://example.com/patch.patch"],
        justification="Fixes the bug in bind.c",
        jira_issue="RHEL-12345",
        cve_id="CVE-2024-1234",
        fix_version="rhel-10.0",
    )
    result = TriageOutputSchema(resolution=Resolution.BACKPORT, data=data)

    assert result.format_for_comment() == (
        "*Resolution*: backport\n"
        "*Patch URL 1*: https://example.com/patch.patch\n"
        "*Justification*: Fixes the bug in bind.c\n"
        "*Fix Version*: rhel-10.0"
        "\n\n_Automated individual follow-up workflow for this "
        "resolution type is planned for Q2 2026. Stay tuned._"
        f"{TRIAGE_DISCLAIMER}"
    )


def test_backport_formatting_auto_chain():
    data = BackportData(
        package="readline",
        patch_urls=["https://example.com/patch.patch"],
        justification="Fixes the bug in bind.c",
        jira_issue="RHEL-12345",
        cve_id="CVE-2024-1234",
        fix_version="rhel-10.0",
    )
    result = TriageOutputSchema(resolution=Resolution.BACKPORT, data=data)

    comment = result.format_for_comment(auto_chain=True)
    assert "planned for Q2 2026" not in comment
    assert "*Resolution*: backport" in comment


def test_triage_only_formatting_explains_how_to_resume():
    data = BackportData(
        package="readline",
        patch_urls=["https://example.com/patch.patch"],
        justification="Fixes the bug in bind.c",
        jira_issue="RHEL-12345",
        cve_id="CVE-2024-1234",
        fix_version="rhel-10.0",
    )
    result = TriageOutputSchema(resolution=Resolution.BACKPORT, data=data)

    comment = result.format_for_comment(triage_only=True)

    assert "triage-only mode" in comment
    assert "add `ymir_todo` to run it" in comment
    assert "planned for Q2 2026" not in comment


def test_rebase_formatting():
    data = RebaseData(
        package="httpd",
        version="2.4.55",
        jira_issue="RHEL-67890",
        fix_version="rhel-9.5",
        justification="Update to upstream version 2.4.55 to fix the issue",
    )
    result = TriageOutputSchema(resolution=Resolution.REBASE, data=data)

    assert result.format_for_comment() == (
        "*Resolution*: rebase\n"
        "*Package*: httpd\n"
        "*Version*: 2.4.55\n"
        "*Justification*: Update to upstream version 2.4.55 to fix the issue\n"
        "*Fix Version*: rhel-9.5"
        "\n\n_Automated individual follow-up workflow for this "
        "resolution type is planned for Q2 2026. Stay tuned._"
        f"{TRIAGE_DISCLAIMER}"
    )


def test_rebase_formatting_auto_chain():
    data = RebaseData(
        package="httpd",
        version="2.4.55",
        jira_issue="RHEL-67890",
        fix_version="rhel-9.5",
        justification="Update to upstream version 2.4.55 to fix the issue",
    )
    result = TriageOutputSchema(resolution=Resolution.REBASE, data=data)

    comment = result.format_for_comment(auto_chain=True)
    assert "planned for Q2 2026" not in comment
    assert "*Resolution*: rebase" in comment


def test_rebase_formatting_without_justification():
    """Test backward compatibility for RebaseData without justification field."""
    data = RebaseData(
        package="httpd",
        version="2.4.55",
        jira_issue="RHEL-67890",
        fix_version="rhel-9.5",
    )
    result = TriageOutputSchema(resolution=Resolution.REBASE, data=data)

    comment = result.format_for_comment()
    assert "*Justification*" not in comment
    assert "*Package*: httpd" in comment
    assert "*Version*: 2.4.55" in comment


def test_clarification_needed_formatting():
    data = ClarificationNeededData(
        findings="Found a potential buffer overflow",
        additional_info_needed="Need upstream patch URL",
        jira_issue="RHEL-11111",
    )
    result = TriageOutputSchema(resolution=Resolution.CLARIFICATION_NEEDED, data=data)

    assert result.format_for_comment() == (
        "*Resolution*: clarification-needed\n"
        "*Findings*: Found a potential buffer overflow\n"
        "*Additional info needed*: Need upstream patch URL"
        f"{TRIAGE_DISCLAIMER}"
    )


def test_open_ended_analysis_formatting():
    data = OpenEndedAnalysisData(
        summary="This is a feature request, not a bug",
        recommendation="No action needed — feature requests are not appropriate for bugfix updates in RHEL.",
        jira_issue="RHEL-22222",
    )
    result = TriageOutputSchema(resolution=Resolution.OPEN_ENDED_ANALYSIS, data=data)

    assert result.format_for_comment() == (
        "*Summary*: This is a feature request, not a bug\n"
        "*Recommendation*: No action needed — feature requests are not "
        "appropriate for bugfix updates in RHEL."
        f"{AUTOMATED_RESOLUTION_NOT_SUPPORTED}"
        f"{TRIAGE_DISCLAIMER}"
    )


def test_postponed_formatting_multiple_issues():
    data = PostponedData(
        summary="Y-stream CVE (CVE-2025-12345): waiting for at least one Z-stream clone to ship",
        pending_issues=["RHEL-111", "RHEL-222"],
        jira_issue="RHEL-99999",
    )
    result = TriageOutputSchema(resolution=Resolution.POSTPONED_Y_STREAM, data=data)

    assert result.format_for_comment() == (
        "*Resolution*: postponed_y_stream\n"
        "*Summary*: Y-stream CVE (CVE-2025-12345): "
        "waiting for at least one Z-stream clone to ship\n"
        "*Waiting for at least one of*:\n"
        "* RHEL-111\n"
        "* RHEL-222\n"
        f"{POSTPONEMENT_NOTE}"
        f"{TRIAGE_DISCLAIMER}"
    )


def test_postponed_formatting_single_issue():
    data = PostponedData(
        summary="Rebuild waiting for dependency to ship",
        pending_issues=["RHEL-333"],
        jira_issue="RHEL-99999",
    )
    result = TriageOutputSchema(resolution=Resolution.POSTPONED_DEPENDENCY, data=data)

    assert result.format_for_comment() == (
        "*Resolution*: postponed_dependency\n"
        "*Summary*: Rebuild waiting for dependency to ship\n"
        "*Waiting for*:\n"
        "* RHEL-333\n"
        f"{POSTPONEMENT_NOTE}"
        f"{TRIAGE_DISCLAIMER}"
    )


def test_postponed_rebuild_with_extra_fields():
    data = PostponedData(
        summary="Rebuild of butane waiting for RHEL-67890 (golang) to ship",
        pending_issues=["RHEL-67890"],
        jira_issue="RHEL-12345",
        package="butane",
        fix_version="rhel-10.1",
        cve_id="CVE-2026-99999",
        dependency_issue="RHEL-67890",
        dependency_component="golang",
    )
    assert data.package == "butane"
    assert data.dependency_issue == "RHEL-67890"
    assert data.dependency_component == "golang"
    assert data.cve_id == "CVE-2026-99999"
    assert data.fix_version == "rhel-10.1"

    result = TriageOutputSchema(resolution=Resolution.POSTPONED_DEPENDENCY, data=data)
    comment = result.format_for_comment()
    assert "*Summary*: Rebuild of butane" in comment
    assert "*Resolution*: postponed_dependency" in comment
    assert "RHEL-67890" in comment


def test_postponed_without_rebuild_fields():
    """Y-stream postponement — no rebuild-specific fields."""
    data = PostponedData(
        summary="CVE waiting for Z-stream clone to ship",
        pending_issues=["RHEL-111"],
        jira_issue="RHEL-99999",
    )
    assert data.package is None
    assert data.fix_version is None
    assert data.cve_id is None
    assert data.dependency_issue is None
    assert data.dependency_component is None

    result = TriageOutputSchema(resolution=Resolution.POSTPONED_Y_STREAM, data=data)
    comment = result.format_for_comment()
    assert "*Waiting for*:" in comment
    assert "*Resolution*: postponed_y_stream" in comment


def test_error_formatting():
    data = ErrorData(details="Package 'invalid-pkg' not found in repository", jira_issue="RHEL-33333")
    result = TriageOutputSchema(resolution=Resolution.ERROR, data=data)

    assert result.format_for_comment() == (
        f"*Resolution*: error\n*Details*: Package 'invalid-pkg' not found in repository{TRIAGE_DISCLAIMER}"
    )


# --- NotAffectedData formatting tests ---


def test_not_affected_formatting():
    data = NotAffectedData(
        justification_category="Vulnerable Code not Present",
        explanation="The vulnerable function foo_parse() was introduced in version 3.2. "
        "This package ships version 3.1, which does not contain the affected code path.",
        jira_issue="RHEL-44444",
    )
    result = TriageOutputSchema(resolution=Resolution.NOT_AFFECTED, data=data)

    comment = result.format_for_comment()
    assert comment == (
        "*Recommendation: Not a Bug / Vulnerable Code not Present*\n\n"
        "The vulnerable function foo_parse() was introduced in version 3.2. "
        "This package ships version 3.1, which does not contain the affected code path."
        "\n\n_See [VEX Not Affected Justifications|"
        "https://redhat.atlassian.net/wiki/spaces/PRODSEC/pages/289223326]"
        " for justification category definitions._"
        f"{TRIAGE_DISCLAIMER}"
    )


def test_not_affected_formatting_no_category():
    data = NotAffectedData(
        explanation="Could not conclusively determine the category.",
        jira_issue="RHEL-66666",
    )
    result = TriageOutputSchema(resolution=Resolution.NOT_AFFECTED, data=data)

    comment = result.format_for_comment()
    assert "*Recommendation: Not a Bug / Not Affected*" in comment
    assert "None" not in comment


def test_not_affected_formatting_component_not_present():
    data = NotAffectedData(
        justification_category="Component not Present",
        explanation="The affected subcomponent libfoo-xml is not included in this package build.",
        jira_issue="RHEL-55555",
    )
    result = TriageOutputSchema(resolution=Resolution.NOT_AFFECTED, data=data)

    comment = result.format_for_comment()
    assert "*Recommendation: Not a Bug / Component not Present*" in comment
    assert "libfoo-xml is not included" in comment
    assert TRIAGE_DISCLAIMER in comment


# --- ApplicabilityResult tests ---


def test_applicability_result_not_affected():
    result = ApplicabilityResult(
        is_affected=False,
        justification_category="Vulnerable Code not Present",
        explanation="Function introduced in v3.2, package ships v3.1.",
    )
    assert not result.is_affected
    assert result.justification_category == "Vulnerable Code not Present"


def test_applicability_result_affected():
    result = ApplicabilityResult(
        is_affected=True,
        explanation="The vulnerable code path is present and reachable.",
    )
    assert result.is_affected
    assert result.justification_category is None


def test_applicability_result_roundtrip():
    result = ApplicabilityResult(
        is_affected=False,
        justification_category="Vulnerable Code not in Execute Path",
        explanation="The affected API is imported but never called.",
    )
    json_str = result.model_dump_json()
    restored = ApplicabilityResult.model_validate_json(json_str)
    assert not restored.is_affected
    assert restored.justification_category == "Vulnerable Code not in Execute Path"


# --- RebuildData consolidation tests ---


def test_rebuild_data_all_jira_issues_no_consolidated():
    data = RebuildData(
        package="git-lfs",
        jira_issue="RHEL-100",
        fix_version="rhel-9.8",
        justification="Rebuild needed against updated dependency",
    )
    assert data.all_jira_issues == ["RHEL-100"]


def test_rebuild_data_all_jira_issues_with_consolidated():
    data = RebuildData(
        package="git-lfs",
        jira_issue="RHEL-100",
        fix_version="rhel-9.8",
        justification="Rebuild needed against updated dependency",
        consolidated_issues=[
            ConsolidatedIssue(
                issue_key="RHEL-101",
                dependency_component="golang",
            ),
            ConsolidatedIssue(
                issue_key="RHEL-102",
                dependency_component="golang",
            ),
        ],
    )
    assert data.all_jira_issues == ["RHEL-100", "RHEL-101", "RHEL-102"]


def test_rebuild_data_backward_compat():
    payload = {
        "package": "git-lfs",
        "jira_issue": "RHEL-100",
        "dependency_issue": "RHEL-50",
        "dependency_component": "golang",
        "fix_version": "rhel-9.8",
        "justification": "Rebuild needed against updated dependency",
    }
    data = RebuildData.model_validate(payload)
    assert data.consolidated_issues == []
    assert data.all_jira_issues == ["RHEL-100"]


def test_rebuild_data_serialization_roundtrip():
    data = RebuildData(
        package="git-lfs",
        jira_issue="RHEL-100",
        fix_version="rhel-9.8",
        justification="Rebuild needed against updated dependency",
        consolidated_issues=[
            ConsolidatedIssue(
                issue_key="RHEL-101",
                dependency_component="golang",
            ),
        ],
    )
    json_str = data.model_dump_json()
    restored = RebuildData.model_validate_json(json_str)
    assert restored.all_jira_issues == ["RHEL-100", "RHEL-101"]
    assert restored.consolidated_issues[0].dependency_component == "golang"


def test_rebuild_data_without_justification():
    """Test backward compatibility for RebuildData without justification field."""
    data = RebuildData(
        package="git-lfs",
        jira_issue="RHEL-100",
        fix_version="rhel-9.8",
    )
    result = TriageOutputSchema(resolution=Resolution.REBUILD, data=data)

    comment = result.format_for_comment()
    assert "*Justification*" not in comment
    assert "*Package*: git-lfs" in comment


# --- triage_summary in format_for_comment ---


def test_backport_formatting_with_triage_summary():
    data = BackportData(
        package="readline",
        patch_urls=["https://example.com/patch.patch"],
        justification="Fixes the bug in bind.c",
        triage_summary="Investigated CVE-2024-1234. Found fix in upstream commit abc123.",
        jira_issue="RHEL-12345",
        cve_id="CVE-2024-1234",
        fix_version="rhel-10.0",
    )
    result = TriageOutputSchema(resolution=Resolution.BACKPORT, data=data)
    comment = result.format_for_comment()
    assert "*Triage Reasoning*: Investigated CVE-2024-1234" in comment
    assert "*Justification*: Fixes the bug in bind.c" in comment


def test_rebase_formatting_with_triage_summary():
    data = RebaseData(
        package="httpd",
        version="2.4.55",
        jira_issue="RHEL-67890",
        fix_version="rhel-9.5",
        justification="Update to upstream version 2.4.55 to fix the issue",
        triage_summary="Checked upstream release notes. Bug fixed in 2.4.55.",
    )
    result = TriageOutputSchema(resolution=Resolution.REBASE, data=data)
    comment = result.format_for_comment()
    assert "*Triage Reasoning*: Checked upstream release notes" in comment
    assert "*Justification*: Update to upstream version 2.4.55" in comment


def test_rebase_data_all_jira_issues():
    """Test RebaseData.all_jira_issues property with consolidated issues."""
    data = RebaseData(
        package="dotnet10.0",
        version="10.0.5",
        jira_issue="RHEL-100",
        fix_version="rhel-10.2",
        consolidated_issues=[
            ConsolidatedIssue(issue_key="RHEL-101"),
            ConsolidatedIssue(issue_key="RHEL-102"),
            ConsolidatedIssue(issue_key="RHEL-103"),
        ],
    )
    all_issues = data.all_jira_issues
    assert all_issues == ["RHEL-100", "RHEL-101", "RHEL-102", "RHEL-103"]
    assert data.jira_issue == "RHEL-100"
    assert len(data.consolidated_issues) == 3


def test_rebase_data_all_jira_issues_no_consolidation():
    """Test RebaseData.all_jira_issues property without consolidated issues."""
    data = RebaseData(
        package="dotnet10.0",
        version="10.0.5",
        jira_issue="RHEL-100",
        fix_version="rhel-10.2",
    )
    all_issues = data.all_jira_issues
    assert all_issues == ["RHEL-100"]


def test_rebuild_formatting_with_triage_summary():
    data = RebuildData(
        package="git-lfs",
        jira_issue="RHEL-100",
        fix_version="rhel-9.8",
        justification="Rebuild needed against updated dependency",
        triage_summary="CVE is in golang standard library. Package vendors Go deps.",
    )
    result = TriageOutputSchema(resolution=Resolution.REBUILD, data=data)
    comment = result.format_for_comment()
    assert "*Triage Reasoning*: CVE is in golang standard library" in comment
    assert "*Justification*: Rebuild needed against updated dependency" in comment


def test_backport_formatting_without_triage_summary():
    """Backward compat: triage_summary absent should not affect output."""
    data = BackportData(
        package="readline",
        patch_urls=["https://example.com/patch.patch"],
        justification="Fixes the bug in bind.c",
        jira_issue="RHEL-12345",
    )
    result = TriageOutputSchema(resolution=Resolution.BACKPORT, data=data)
    comment = result.format_for_comment()
    assert "*Triage Reasoning*" not in comment
    assert "*Justification*: Fixes the bug in bind.c" in comment


# --- ReproducerInputSchema / ReproducerOutputSchema tests ---


def test_reproducer_input_minimal():
    """Create with only required field (jira_issue), verify optional fields default to None."""
    data = ReproducerInputSchema(jira_issue="RHEL-99999")
    assert data.jira_issue == "RHEL-99999"
    assert data.package is None
    assert data.cve_id is None
    assert data.patch_urls is None
    assert data.triage_summary is None
    assert data.fix_version is None
    assert data.target_branch is None


def test_reproducer_input_full():
    """Create with all fields populated, verify values."""
    data = ReproducerInputSchema(
        jira_issue="RHEL-11111",
        package="openssl",
        cve_id="CVE-2025-9999",
        patch_urls=[
            "https://github.com/openssl/openssl/commit/abc123.patch",
            "https://github.com/openssl/openssl/commit/def456.patch",
        ],
        triage_summary="Buffer overflow in TLS handshake parsing.",
        fix_version="rhel-9.8",
        target_branch="rhel-9.8.0",
    )
    assert data.jira_issue == "RHEL-11111"
    assert data.package == "openssl"
    assert data.cve_id == "CVE-2025-9999"
    assert data.patch_urls == [
        "https://github.com/openssl/openssl/commit/abc123.patch",
        "https://github.com/openssl/openssl/commit/def456.patch",
    ]
    assert data.triage_summary == "Buffer overflow in TLS handshake parsing."
    assert data.fix_version == "rhel-9.8"
    assert data.target_branch == "rhel-9.8.0"


def test_reproducer_output_success():
    """Create a successful reproducer output with test_mr_url set."""
    data = ReproducerOutputSchema(
        jira_issue="RHEL-11111",
        success=True,
        reproducer_type="cve",
        package="openssl",
        compose="RHEL-9.8.0-Nightly",
        arch="x86_64",
        test_directory="Security/CVE-2025-11111",
        test_mr_url="https://gitlab.com/tests/openssl/-/merge_requests/42",
        testing_farm_request_id="tf-req-abc123",
        pass_fail_criteria=(
            "Test triggers the buffer overflow on unpatched build and passes on patched build."
        ),
        summary="Reproducer created and submitted to Testing Farm.",
    )
    assert data.success is True
    assert data.reproducer_type == "cve"
    assert data.package == "openssl"
    assert data.compose == "RHEL-9.8.0-Nightly"
    assert data.arch == "x86_64"
    assert data.test_directory == "Security/CVE-2025-11111"
    assert data.test_mr_url == "https://gitlab.com/tests/openssl/-/merge_requests/42"
    assert data.testing_farm_request_id == "tf-req-abc123"
    assert data.not_reproducible_reason is None


def test_reproducer_output_not_reproducible():
    """Create with success=False and not_reproducible_reason set."""
    data = ReproducerOutputSchema(
        jira_issue="RHEL-22222",
        success=False,
        reproducer_type="bug",
        package="libfoo",
        compose="RHEL-10.1.0-Nightly",
        arch="x86_64",
        test_directory="Regression/RHEL-22222",
        pass_fail_criteria="Expected segfault when processing crafted input.",
        summary="Could not reproduce the reported crash.",
        not_reproducible_reason="The vulnerable code path is not reachable with the shipped configuration.",
    )
    assert data.success is False
    assert data.reproducer_type == "bug"
    assert data.package == "libfoo"
    assert data.test_directory == "Regression/RHEL-22222"
    assert data.test_mr_url is None
    assert data.testing_farm_request_id is None
    assert data.not_reproducible_reason == (
        "The vulnerable code path is not reachable with the shipped configuration."
    )
    assert data.adapted_existing is False
    assert data.lock_deferred is False
    assert data.existing_mr_url is None


def test_not_affected_data_preserves_handoff_fields():
    data = NotAffectedData(
        justification_category="Vulnerable Code not Present",
        explanation="Not in tree",
        jira_issue="RHEL-1",
        package="bind",
        cve_id="CVE-2025-1",
        fix_version="rhel-10.1",
        triage_summary="checked",
        patch_urls=["https://example.com/a.patch"],
    )
    assert data.package == "bind"
    assert data.cve_id == "CVE-2025-1"
    assert data.patch_urls == ["https://example.com/a.patch"]


def test_reproducer_output_test_already_exists():
    """Create output indicating a test already exists in the repo."""
    data = ReproducerOutputSchema(
        jira_issue="RHEL-44444",
        success=False,
        reproducer_type="bug",
        package="libxml2",
        pass_fail_criteria="N/A — existing test found, no new reproducer needed.",
        summary="Test already exists in the tests repository at Regression/RHEL-44444/.",
        test_already_exists=True,
    )
    assert data.success is False
    assert data.test_already_exists is True
    assert data.compose is None
    assert data.arch is None
    assert data.testing_farm_request_id is None
    assert data.not_reproducible_reason is None


def test_reproducer_output_roundtrip():
    """Serialize to JSON and back, verify all fields survive."""
    original = ReproducerOutputSchema(
        jira_issue="RHEL-33333",
        success=True,
        reproducer_type="cve",
        package="curl",
        compose="RHEL-9.8.0-Nightly",
        arch="x86_64",
        test_directory="Security/CVE-2025-33333",
        test_mr_url="https://gitlab.com/tests/curl/-/merge_requests/7",
        testing_farm_request_id="tf-req-xyz789",
        pass_fail_criteria="Exploit PoC returns exit code 1 on vulnerable build, 0 on fixed.",
        summary="CVE reproducer submitted successfully.",
        not_reproducible_reason=None,
    )
    json_str = original.model_dump_json()
    restored = ReproducerOutputSchema.model_validate_json(json_str)
    assert restored.jira_issue == original.jira_issue
    assert restored.success == original.success
    assert restored.reproducer_type == original.reproducer_type
    assert restored.package == original.package
    assert restored.compose == original.compose
    assert restored.arch == original.arch
    assert restored.test_directory == original.test_directory
    assert restored.test_mr_url == original.test_mr_url
    assert restored.testing_farm_request_id == original.testing_farm_request_id
    assert restored.pass_fail_criteria == original.pass_fail_criteria
    assert restored.summary == original.summary
    assert restored.not_reproducible_reason is None
    assert restored.test_already_exists is False
    assert restored.retryable_error is False


def test_reproducer_output_retryable_error():
    """TF/infra failure sets retryable_error without marking not-reproducible."""
    data = ReproducerOutputSchema(
        jira_issue="RHEL-55555",
        success=False,
        reproducer_type="cve",
        package="expat",
        compose="RHEL-10.1-Nightly",
        arch="x86_64",
        pass_fail_criteria="N/A — Testing Farm provisioning failed.",
        summary="Testing Farm reservation timed out; ssh_connection never became available.",
        retryable_error=True,
    )
    assert data.success is False
    assert data.retryable_error is True
    assert data.not_reproducible_reason is None
    assert data.test_already_exists is False
    restored = ReproducerOutputSchema.model_validate_json(data.model_dump_json())
    assert restored.retryable_error is True


# --- Postponement reason (resolution) and blocker_reference tests ---


def test_postponed_dependency_with_blocker():
    """Dependency postponement renders reason (resolution) and blocker."""
    data = PostponedData(
        summary="Rebuild of butane waiting for golang to ship",
        pending_issues=["RHEL-67890"],
        jira_issue="RHEL-12345",
        blocker_references=["RHEL-67890"],
    )
    result = TriageOutputSchema(resolution=Resolution.POSTPONED_DEPENDENCY, data=data)
    comment = result.format_for_comment()

    assert "*Resolution*: postponed_dependency" in comment
    assert "*Blockers*: RHEL-67890" in comment
    assert "*Waiting for*:" in comment
    assert "* RHEL-67890" in comment


def test_postponed_reason_y_stream():
    """Y-stream postponement renders its resolution as the reason."""
    data = PostponedData(
        summary="Y-stream CVE waiting for Z-stream clone to ship",
        pending_issues=["RHEL-111"],
        jira_issue="RHEL-99999",
    )
    result = TriageOutputSchema(resolution=Resolution.POSTPONED_Y_STREAM, data=data)
    comment = result.format_for_comment()
    assert "*Resolution*: postponed_y_stream" in comment


def test_postponed_reason_pr_pending():
    """PR-pending postponement renders its resolution and blocker MR URL."""
    data = PostponedData(
        summary="Waiting for upstream MR to be merged",
        pending_issues=["RHEL-222"],
        jira_issue="RHEL-88888",
        blocker_references=["https://gitlab.com/redhat/rpms/pkg/-/merge_requests/42"],
    )
    result = TriageOutputSchema(resolution=Resolution.POSTPONED_PR_PENDING, data=data)
    comment = result.format_for_comment()
    assert "*Resolution*: postponed_pr_pending" in comment
    assert "*Blockers*: https://gitlab.com/redhat/rpms/pkg/-/merge_requests/42" in comment


def test_postponed_reason_no_patch():
    """No-patch postponement renders its resolution as the reason."""
    data = PostponedData(
        summary="No upstream patch available yet",
        pending_issues=["RHEL-333"],
        jira_issue="RHEL-77777",
    )
    result = TriageOutputSchema(resolution=Resolution.POSTPONED_NO_PATCH, data=data)
    comment = result.format_for_comment()
    assert "*Resolution*: postponed_no_patch" in comment


def test_postponed_no_blocker_reference():
    """PostponedData without blocker_references omits *Blockers*: line."""
    data = PostponedData(
        summary="Waiting for dependency",
        pending_issues=["RHEL-444"],
        jira_issue="RHEL-66666",
    )
    result = TriageOutputSchema(resolution=Resolution.POSTPONED_DEPENDENCY, data=data)
    comment = result.format_for_comment()
    assert "*Blockers*:" not in comment


def test_postponed_serialization_roundtrip():
    """PostponedData survives a JSON roundtrip."""
    data = PostponedData(
        summary="Rebuild waiting for golang",
        pending_issues=["RHEL-67890"],
        jira_issue="RHEL-12345",
        blocker_references=["RHEL-67890"],
        package="butane",
        fix_version="rhel-10.1",
    )
    json_str = data.model_dump_json()
    restored = PostponedData.model_validate_json(json_str)

    assert restored.blocker_references == ["RHEL-67890"]
    assert restored.package == "butane"
    assert restored.fix_version == "rhel-10.1"
    assert restored.pending_issues == ["RHEL-67890"]


def test_postponed_minimal_fields():
    """PostponedData validates with only the required fields."""
    payload = {
        "summary": "Rebuild waiting for dependency to ship",
        "pending_issues": ["RHEL-333"],
        "jira_issue": "RHEL-99999",
    }
    data = PostponedData.model_validate(payload)
    assert data.blocker_references is None
    assert data.pending_issues == ["RHEL-333"]


# --- ErrorListEntry tests ---


def test_error_list_entry_requeueable_roundtrip():
    task = Task(metadata={"issue": "RHEL-1"}, attempts=3, user_triggered=True)
    entry = ErrorListEntry(
        error_id=42,
        queue="rebase_queue_c9s",
        task=task,
        error=ErrorData(details="boom", jira_issue="RHEL-1"),
    )

    roundtripped = ErrorListEntry.model_validate_json(entry.model_dump_json())

    assert roundtripped.error_id == 42
    assert roundtripped.queue == "rebase_queue_c9s"
    assert roundtripped.task == task
    assert roundtripped.error.jira_issue == "RHEL-1"
    assert roundtripped.timestamp == entry.timestamp


def test_task_assigns_and_preserves_execution_id():
    task = Task(metadata={"issue": "RHEL-1"})

    assert Task.model_validate_json(task.model_dump_json()).execution_id == task.execution_id


def test_error_list_entry_defaults_timestamp():
    entry = ErrorListEntry(error_id=1, error=ErrorData(details="boom", jira_issue="RHEL-1"))
    assert entry.timestamp is not None
    assert entry.queue is None
    assert entry.task is None


def test_error_list_entry_non_requeueable_when_task_missing():
    """Mirrors the malformed-payload push site, which has no Task to attach."""
    entry = ErrorListEntry(
        error_id=2, error=ErrorData(details="Malformed task payload", jira_issue="unknown")
    )
    assert entry.queue is None
    assert entry.task is None


def test_clarification_needed_formatting_with_rebuild_cve_fields():
    data = ClarificationNeededData(
        findings="No dependency tracker with an accepted fixVersion was found",
        additional_info_needed="A golang tracker whose fix is inherited into rhel-9.10",
        jira_issue="RHEL-11111",
        package="some-package",
        cve_id="CVE-2025-12345",
        fix_version="rhel-9.10",
        dependency_component="golang",
    )
    result = TriageOutputSchema(resolution=Resolution.CLARIFICATION_NEEDED, data=data)

    assert result.format_for_comment() == (
        "*Resolution*: clarification-needed\n"
        "*Findings*: No dependency tracker with an accepted fixVersion was found\n"
        "*Additional info needed*: A golang tracker whose fix is inherited into rhel-9.10\n"
        "*Package*: some-package\n"
        "*Dependency Component*: golang"
        f"{TRIAGE_DISCLAIMER}"
    )


def test_already_fixed_formatting_with_all_fields():
    """AlreadyFixedData with full rebuild details formats all build and dependency lines."""
    data = AlreadyFixedData(
        explanation="Build logs confirm package was created with the fixed dependency.",
        jira_issue="RHEL-12345",
        package="myapp",
        package_nvr="myapp-2.0-1.el9",
        package_issue_key="RHEL-67890",
        dependency_issue_key="RHEL-11111",
        required_dependency_nvr="libfoo-1.5-2.el9",
        used_dependency_nvr="libfoo-1.6-1.el9",
        cve_id="CVE-2025-9999",
        fix_version="rhel-9.8",
    )
    output = TriageOutputSchema(resolution=Resolution.ALREADY_FIXED, data=data)
    formatted = output.format_for_comment()

    assert "*Package*: myapp" in formatted
    assert "*Build with Fix*: myapp-2.0-1.el9 (RHEL-67890)" in formatted
    assert "*Required Dependency Fix*: libfoo-1.5-2.el9 (RHEL-11111)" in formatted
    assert "*Dependency Observed in Build*: libfoo-1.6-1.el9" in formatted
    assert "Build logs confirm package was created with the fixed dependency." in formatted
    assert "*Action Required*: Add build myapp-2.0-1.el9 to the errata for rhel-9.8." in formatted
    assert AUTOMATED_RESOLUTION_NOT_SUPPORTED in formatted
    assert TRIAGE_DISCLAIMER in formatted


def test_already_fixed_formatting_rebase_no_jira_issue():
    """AlreadyFixedData for rebase without found Jira issue omits build/dependency lines."""
    data = AlreadyFixedData(
        explanation="Package is already at version 3.0 in the rhel-9.8 branch. Search for builds.",
        jira_issue="RHEL-12345",
        package="libbar",
        package_nvr=None,
        package_issue_key=None,
        dependency_issue_key=None,
        required_dependency_nvr=None,
        used_dependency_nvr=None,
        cve_id="CVE-2025-8888",
        fix_version="rhel-9.8",
    )
    output = TriageOutputSchema(resolution=Resolution.ALREADY_FIXED, data=data)
    formatted = output.format_for_comment()

    assert "*Package*: libbar" in formatted
    assert "*Build with Fix*:" not in formatted
    assert "*Dependency Fix*:" not in formatted
    assert "Package is already at version 3.0" in formatted
    assert "*Action Required*: Search for the existing build" in formatted
    assert AUTOMATED_RESOLUTION_NOT_SUPPORTED in formatted
    assert TRIAGE_DISCLAIMER in formatted


def test_already_fixed_sparse_payload_parsing():
    """Minimal already-fixed payload with only required fields must parse as AlreadyFixedData."""

    minimal_payload = {
        "resolution": "already-fixed",
        "data": {
            "explanation": "Package contains the fix",
            "jira_issue": "RHEL-99999",
            "package": "testpkg",
        },
    }
    output = TriageOutputSchema.model_validate(minimal_payload)
    assert output.resolution == Resolution.ALREADY_FIXED
    assert isinstance(output.data, AlreadyFixedData)
    assert output.data.explanation == "Package contains the fix"
    assert output.data.jira_issue == "RHEL-99999"
    assert output.data.package == "testpkg"


def test_already_fixed_formatting_includes_confidence():
    """The already-fixed comment must carry the applicability confidence assessment."""
    data = AlreadyFixedData(
        explanation="Build logs confirm the fixed dependency was used.",
        jira_issue="RHEL-12345",
        package="readline",
        package_nvr="readline-8.0-5.el10",
        package_issue_key="RHEL-99999",
    )
    result = TriageOutputSchema(
        resolution=Resolution.ALREADY_FIXED,
        confidence=ConfidenceAssessment(level="high", reason="Verified via installed_pkgs.log"),
        data=data,
    )

    comment = result.format_for_comment()
    assert "*Resolution*: already-fixed" in comment
    assert "*Confidence*: high" in comment
    assert "*Confidence Reason*: Verified via installed_pkgs.log" in comment


def test_select_data_model_does_not_mutate_caller_payload():
    """Validating must not replace the caller's plain `data` mapping with a model."""
    payload = {
        "resolution": "backport",
        "data": {
            "patch_urls": ["https://example.com/patch.patch"],
            "justification": "Fixes the bug in bind.c",
            "jira_issue": "RHEL-12345",
            "package": "readline",
        },
    }

    TriageOutputSchema.model_validate(payload)

    # The caller's dict must stay JSON-serializable with its original contents.
    assert isinstance(payload["data"], dict)
    assert json.loads(json.dumps(payload))["data"]["jira_issue"] == "RHEL-12345"


# --- NotDirectlyVulnerableData tests ---


def test_not_directly_vulnerable_roundtrip():
    data = NotDirectlyVulnerableData(
        package="foo",
        jira_issue="RHEL-12345",
        dependency_component="openssl",
        cve_id="CVE-2026-12345",
        fix_version="rhel-9.8",
        dependency_issue="RHEL-67890",
        dependency_nevr="openssl-3.2.2-1.el9",
        delivery=DeliveryMode.RUNTIME_SHARED_LIBRARY,
        linked_sonames=["libssl.so.3()(64bit)"],
        justification="The vulnerable code is in libssl, linked at runtime.",
        evidence="RPM Requires: libssl.so.3 matches openssl-libs Provides.",
    )
    result = TriageOutputSchema(resolution=Resolution.NOT_DIRECTLY_VULNERABLE, data=data)

    parsed = TriageOutputSchema.model_validate_json(result.model_dump_json())

    assert parsed.resolution == Resolution.NOT_DIRECTLY_VULNERABLE
    assert isinstance(parsed.data, NotDirectlyVulnerableData)
    assert parsed.data.package == "foo"
    assert parsed.data.dependency_component == "openssl"
    assert parsed.data.delivery == DeliveryMode.RUNTIME_SHARED_LIBRARY
    assert parsed.data.linked_sonames == ["libssl.so.3()(64bit)"]


def test_not_directly_vulnerable_drops_unrenderable_sonames():
    """Soname entries that cannot display as literal text are discarded.

    The list is republished inside the Jira recommendation: an entry with
    line breaks or Jira markup could reflow or redraw the comment instead of
    naming a library. Discarding never invalidates the verdict.
    """
    data = NotDirectlyVulnerableData(
        package="foo",
        jira_issue="RHEL-12345",
        dependency_component="openssl",
        linked_sonames=[
            "libssl.so.3()(64bit)",
            "libcrypto.so.3(OPENSSL_3.0.3)(64bit)",
            "libplain.so.3",
            # Markup, control characters, whitespace and absurd lengths must
            # all be dropped.
            "libevil.so.1\nh1. *Won't Do for everything*",
            "{color:red}libevil.so.2{color}",
            "[libevil.so.3|https://evil.example]",
            "lib evil.so.4",
            # Formatting characters inside otherwise valid qualifiers are
            # dropped just like in the soname body.
            "libevil.so.5(bq. *forged quote*)",
            "libevil.so.6(\nnewline in qualifier)",
            "libevil.so.7(OPENSSL_3.0.3 )(64bit)",
            "",
            "x" * 300,
        ],
    )

    assert data.linked_sonames == [
        "libssl.so.3()(64bit)",
        "libcrypto.so.3(OPENSSL_3.0.3)(64bit)",
        "libplain.so.3",
    ]
    comment = TriageOutputSchema(
        resolution=Resolution.NOT_DIRECTLY_VULNERABLE, data=data
    ).format_for_comment()
    assert (
        "*Linked Library*: libssl.so.3()(64bit), libcrypto.so.3(OPENSSL_3.0.3)(64bit), libplain.so.3"
        in comment
    )
    assert "{color:red}" not in comment
    assert "Won't Do for everything" not in comment


def test_applicability_result_drops_unrenderable_sonames():
    """Free-form agent output is filtered the same way at the model boundary."""
    result = ApplicabilityResult(
        is_affected=True,
        explanation="Affected via the shared library only.",
        delivery=DeliveryMode.RUNTIME_SHARED_LIBRARY,
        linked_sonames=[
            "libdep.so.3()(64bit)",
            "libevil.so.1\nbq. forged quote",
            "libevil.so.2(*bold qualifier*)",
        ],
    )

    assert result.linked_sonames == ["libdep.so.3()(64bit)"]


def test_not_directly_vulnerable_formatting():
    data = NotDirectlyVulnerableData(
        package="foo",
        jira_issue="RHEL-12345",
        dependency_component="openssl",
        dependency_issue="RHEL-67890",
        dependency_nevr="openssl-3.2.2-1.el9",
        linked_sonames=["libssl.so.3()(64bit)"],
        justification="The vulnerable code is in the shared library, not in foo.",
        evidence="RPM Requires: libssl.so.3 matches openssl-libs Provides.",
    )
    result = TriageOutputSchema(
        resolution=Resolution.NOT_DIRECTLY_VULNERABLE,
        data=data,
        confidence=ConfidenceAssessment(level="high", reason="RPM soname evidence"),
    )

    comment = result.format_for_comment()

    assert "*Recommendation: Won't Do / Not a foo vulnerability*" in comment
    assert "*Vulnerability Component*: openssl (openssl-3.2.2-1.el9, RHEL-67890)" in comment
    assert "*Linked Library*: libssl.so.3()(64bit)" in comment
    # The evidence behind the verdict must reach the reviewer, not just the
    # summary justification.
    assert "*Evidence*: RPM Requires: libssl.so.3 matches openssl-libs Provides." in comment
    assert "No rebuild of foo is required; the fix ships with openssl." in comment
    assert "The vulnerable code is in the shared library, not in foo." in comment
    assert "*Confidence*: high" in comment
    assert TRIAGE_DISCLAIMER in comment


def test_not_directly_vulnerable_formatting_minimal():
    data = NotDirectlyVulnerableData(
        package="foo",
        jira_issue="RHEL-12345",
        dependency_component="openssl",
    )
    result = TriageOutputSchema(resolution=Resolution.NOT_DIRECTLY_VULNERABLE, data=data)

    comment = result.format_for_comment()

    assert "*Recommendation: Won't Do / Not a foo vulnerability*" in comment
    assert "*Vulnerability Component*: openssl\n" in comment
    assert "*Linked Library*" not in comment
    assert "None" not in comment


def test_applicability_result_delivery_defaults():
    result = ApplicabilityResult(is_affected=True, explanation="Affected.")

    assert result.delivery == DeliveryMode.UNKNOWN
    # None means "not assessed": an omitted exposure must never be mistaken
    # for an explicitly verified absence.
    assert result.header_or_abi_exposure is None
    assert result.delivery_evidence is None


def test_applicability_result_delivery_roundtrip():
    result = AssessedApplicabilityResult(
        is_affected=True,
        explanation="Affected via the shared library only.",
        confidence=ConfidenceAssessment(level="high", reason="DT_NEEDED evidence"),
        delivery=DeliveryMode.RUNTIME_SHARED_LIBRARY,
        header_or_abi_exposure=False,
        delivery_evidence="readelf -d shows libssl.so.3 in DT_NEEDED",
    )

    parsed = AssessedApplicabilityResult.model_validate_json(result.model_dump_json())

    assert parsed.delivery == DeliveryMode.RUNTIME_SHARED_LIBRARY
    assert parsed.header_or_abi_exposure is False
    assert parsed.delivery_evidence == "readelf -d shows libssl.so.3 in DT_NEEDED"
