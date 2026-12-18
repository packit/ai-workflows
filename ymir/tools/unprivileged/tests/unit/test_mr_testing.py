import json

import pytest
from beeai_framework.tools import ToolError

from ymir.tools.unprivileged.mr_testing import (
    ExtractTfRequestFromJobTraceTool,
    FoldMrCommentBodyTool,
    FormatMrTestingCommentTool,
    ParseMrTestResultsTool,
    ParseNewaMrCommentTool,
    ParseOsciResultsCommentTool,
    _cve_verdict,
    count_testsuite_results,
    enrich_anewa_table_body,
    is_newa_source_note,
    parse_anewa_mr_comments,
    parse_newa_mr_comment,
    parse_osci_results_comment,
)

# ---------------------------------------------------------------------------
# ParseMrTestResultsTool
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_parse_modern_per_plan_artifact_links():
    """Modern anewa comments link each plan cell to its own artifacts URL."""
    body = (
        "**ANEWA:** Testing for `perl-IO-Compress` completed.\n"
        "**Build:** `perl-IO-Compress-2.102-4.el9_8.1`\n\n"
        "| Architecture | /plans/general | /plans/upstream-tests |\n"
        "|---|---|---|\n"
        "| x86_64 | [✅ pass](https://artifacts.osci.redhat.com/testing-farm/aaa) | "
        "[✅ pass](https://artifacts.osci.redhat.com/testing-farm/bbb) |\n"
        "| aarch64 | [❌ fail](https://artifacts.osci.redhat.com/testing-farm/ccc) | "
        "[✅ pass](https://artifacts.osci.redhat.com/testing-farm/ddd) |\n"
    )
    comments = [
        {"id": 42, "author": "anewa", "created_at": "2026-01-01T00:00:00Z", "body": body},
    ]

    out = await ParseMrTestResultsTool().run(input={"comments": comments})
    result = out.result

    assert result.nvr == "perl-IO-Compress-2.102-4.el9_8.1"
    assert result.note_id == 42
    assert result.note_body == body
    assert result.unfixed_results_by_arch == {}
    assert result.report_portal_url is None

    # Dict keyed by architecture, directly usable as format_mr_testing_comment's
    # results_by_arch -- no reshaping needed.
    by_arch = result.results_by_arch
    assert by_arch["x86_64"]["plans"]["/plans/general"] == "✅ pass"
    assert by_arch["x86_64"]["artifacts_url"] == "https://artifacts.osci.redhat.com/testing-farm/aaa"
    assert by_arch["x86_64"]["request_id"] == "aaa"
    assert by_arch["x86_64"]["plans"]["/plans/upstream-tests"] == "✅ pass"
    assert by_arch["aarch64"]["plans"]["/plans/general"] == "❌ fail"
    assert by_arch["aarch64"]["artifacts_url"] == "https://artifacts.osci.redhat.com/testing-farm/ccc"


@pytest.mark.asyncio
async def test_parse_older_shared_artifact_link_format():
    """Older anewa comments have a single shared Artifacts column per row."""
    body = (
        "**ANEWA:** Testing for `foo-1.0-1.el9` completed.\n"
        "**Build:** `foo-1.0-1.el9`\n\n"
        "| Architecture | Result | Artifacts |\n"
        "|---|---|---|\n"
        "| x86_64 | ✅ passed | [artifacts](https://artifacts.osci.redhat.com/testing-farm/xyz) |\n"
    )
    comments = [
        {"id": "note-1", "author": "anewa", "created_at": "2026-01-01T00:00:00Z", "message": body},
    ]

    out = await ParseMrTestResultsTool().run(input={"comments": comments})
    result = out.result

    assert result.nvr == "foo-1.0-1.el9"
    assert result.note_id == "note-1"
    by_arch = result.results_by_arch
    assert by_arch["x86_64"]["overall_status"] == "✅ passed"
    assert by_arch["x86_64"]["artifacts_url"] == "https://artifacts.osci.redhat.com/testing-farm/xyz"
    assert by_arch["x86_64"]["request_id"] == "xyz"


@pytest.mark.asyncio
async def test_parse_modern_per_plan_keeps_each_plans_own_url():
    """Each plan's own Testing Farm URL must be retrievable individually via
    plan_urls, not just the architecture-level artifacts_url fallback (which
    only ever reflects the first plan's URL for backward compatibility)."""
    body = (
        "**ANEWA:** Testing for `perl-IO-Compress` completed.\n"
        "**Build:** `perl-IO-Compress-2.102-4.el9_8.1`\n\n"
        "| Architecture | /plans/general | /plans/upstream-tests |\n"
        "|---|---|---|\n"
        "| x86_64 | [✅ pass](https://artifacts.osci.redhat.com/testing-farm/aaa) | "
        "[✅ pass](https://artifacts.osci.redhat.com/testing-farm/bbb) |\n"
    )
    comments = [{"id": 1, "created_at": "2026-01-01T00:00:00Z", "body": body}]

    out = await ParseMrTestResultsTool().run(input={"comments": comments})
    by_arch = out.result.results_by_arch

    assert by_arch["x86_64"]["plan_urls"]["/plans/general"] == (
        "https://artifacts.osci.redhat.com/testing-farm/aaa"
    )
    assert by_arch["x86_64"]["plan_urls"]["/plans/upstream-tests"] == (
        "https://artifacts.osci.redhat.com/testing-farm/bbb"
    )
    # Architecture-level fallback still reflects only the first plan's URL,
    # for backward compatibility.
    assert by_arch["x86_64"]["artifacts_url"] == "https://artifacts.osci.redhat.com/testing-farm/aaa"


@pytest.mark.asyncio
async def test_parse_modern_per_plan_all_passing_derives_overall_status():
    """Modern per-plan-only tables (no dedicated Result column) must still
    get an overall_status derived from the per-plan statuses, instead of
    always falling back to the formatter's generic unknown placeholder."""
    body = (
        "**ANEWA:** Testing for `foo-1.0-1.el9` completed.\n"
        "**Build:** `foo-1.0-1.el9`\n\n"
        "| Architecture | /plans/general | /plans/upstream-tests |\n"
        "|---|---|---|\n"
        "| x86_64 | ✅ pass | ✅ pass |\n"
    )
    comments = [{"id": 1, "created_at": "2026-01-01T00:00:00Z", "body": body}]

    out = await ParseMrTestResultsTool().run(input={"comments": comments})
    by_arch = out.result.results_by_arch

    assert by_arch["x86_64"]["overall_status"] == "✅ pass"


@pytest.mark.asyncio
async def test_parse_modern_per_plan_mixed_derives_failing_plan_status():
    """A mixed row (one plan failing) must surface that plan's own status
    string as the overall one, not a generic unknown/pass placeholder."""
    body = (
        "**ANEWA:** Testing for `foo-1.0-1.el9` completed.\n"
        "**Build:** `foo-1.0-1.el9`\n\n"
        "| Architecture | /plans/general | /plans/upstream-tests |\n"
        "|---|---|---|\n"
        "| x86_64 | ✅ pass | ❌ fail (1 fail, 2 pass) |\n"
    )
    comments = [{"id": 1, "created_at": "2026-01-01T00:00:00Z", "body": body}]

    out = await ParseMrTestResultsTool().run(input={"comments": comments})
    by_arch = out.result.results_by_arch

    assert by_arch["x86_64"]["overall_status"] == "❌ fail (1 fail, 2 pass)"


@pytest.mark.asyncio
async def test_parse_no_anewa_comment_found():
    comments = [
        {"id": 1, "author": "someone", "created_at": "2026-01-01T00:00:00Z", "body": "unrelated comment"},
    ]

    out = await ParseMrTestResultsTool().run(input={"comments": comments})
    result = out.result

    assert result.nvr is None
    assert result.results_by_arch == {}
    assert result.unfixed_results_by_arch == {}
    assert result.note_id is None
    assert result.note_body is None
    assert result.report_portal_url is None


@pytest.mark.asyncio
async def test_parse_report_portal_url():
    body = (
        "**ANEWA:** Testing for `foo-1.0-1.el9` completed.\n"
        "**Build:** `foo-1.0-1.el9`\n"
        "**Report Portal:** https://reportportal.example.com/run/123\n\n"
        "| Architecture | Result |\n|---|---|\n| x86_64 | ✅ passed |\n"
    )
    comments = [{"id": 1, "created_at": "2026-01-01T00:00:00Z", "body": body}]

    out = await ParseMrTestResultsTool().run(input={"comments": comments})
    result = out.result

    assert result.report_portal_url == "https://reportportal.example.com/run/123"


@pytest.mark.asyncio
async def test_parse_note_id_never_falls_back_to_discussion_id():
    """update_merge_request_comment requires a numeric note ID; a GitLab
    discussion_id (a long hex string) is a different identifier it can't
    accept. A comment with only a discussion_id (as returned by
    get_authorized_comments_from_merge_request before note_id was added)
    must not produce a bogus note_id -- the caller should instead treat this
    as "no fold target" and post a new comment."""
    body = "**ANEWA:** Testing for `foo-1.0-1.el9` completed.\n**Build:** `foo-1.0-1.el9`\n"
    comments = [
        {
            "created_at": "2026-01-01T00:00:00Z",
            "body": body,
            "discussion_id": "a7913831544adb740d747ffc7a5650a147236d70",
        }
    ]

    out = await ParseMrTestResultsTool().run(input={"comments": comments})
    result = out.result

    assert result.note_id is None


@pytest.mark.asyncio
async def test_parse_note_id_prefers_real_note_id_over_discussion_id():
    body = "**ANEWA:** Testing for `foo-1.0-1.el9` completed.\n**Build:** `foo-1.0-1.el9`\n"
    comments = [
        {
            "created_at": "2026-01-01T00:00:00Z",
            "body": body,
            "discussion_id": "a7913831544adb740d747ffc7a5650a147236d70",
            "note_id": 999,
        }
    ]

    out = await ParseMrTestResultsTool().run(input={"comments": comments})
    result = out.result

    assert result.note_id == 999


@pytest.mark.asyncio
async def test_parse_rerun_ignores_previously_folded_analysis():
    """On a rerun, anewa's completed comment already contains this
    workflow's own prior fold (after FOLDED_RESULTS_MARKER) -- a formatted
    Testing Farm Results comment with its own "Results by Architecture"
    table and possibly an Untested Issues coverage table. Table parsing must
    stop at the marker so those tables aren't picked up as more anewa
    architecture rows."""
    body = (
        "**ANEWA:** Testing for `foo-1.0-1.el9` completed.\n"
        "**Build:** `foo-1.0-1.el9`\n\n"
        "| Architecture | /plans/general |\n"
        "|---|---|\n"
        "| x86_64 | [✅ pass](https://artifacts.osci.redhat.com/testing-farm/aaa) |\n"
        "\n---\n\n"
        "<!-- mr_testing:results -->\n"
        "## Testing Farm Results\n\n"
        "| Jira Issue | CVE | Test Status | Coverage |\n"
        "|---|---|---|---|\n"
        "| RHEL-12345 | CVE-2026-1 | PASSED | something |\n"
    )
    comments = [{"id": 1, "created_at": "2026-01-01T00:00:00Z", "body": body}]

    out = await ParseMrTestResultsTool().run(input={"comments": comments})
    result = out.result

    assert set(result.results_by_arch.keys()) == {"x86_64"}
    assert "RHEL-12345" not in result.results_by_arch


# ---------------------------------------------------------------------------
# FormatMrTestingCommentTool
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_format_testing_farm_markdown_gitlab_shortcodes():
    out = await FormatMrTestingCommentTool().run(
        input={
            "action": "testing_farm_markdown",
            "all_passed": True,
            "architectures": ["x86_64", "aarch64"],
            "results_by_arch": {
                "x86_64": {
                    "overall_status": "✅ passed (3 pass)",
                    "plans": {"/plans/general": "✅ pass (3 pass)"},
                    "artifacts_url": "https://artifacts.osci.redhat.com/testing-farm/aaa",
                },
                "aarch64": {
                    "overall_status": "✅ passed (3 pass)",
                    "plans": {"/plans/general": "✅ pass (3 pass)"},
                    "artifacts_url": "https://artifacts.osci.redhat.com/testing-farm/bbb",
                },
            },
            "plans": ["/plans/general"],
        }
    )
    comment = out.result

    assert "## Testing Farm Results" in comment
    # GitLab target (default) renders shortcode emoji, not unicode
    assert ":white_check_mark:" in comment
    assert "✅" not in comment
    assert "passed on all 2 architectures (x86_64, aarch64)" in comment
    assert "Results by Architecture" in comment


@pytest.mark.asyncio
async def test_format_testing_farm_markdown_jira_target_uses_unicode():
    out = await FormatMrTestingCommentTool().run(
        input={
            "action": "testing_farm_markdown",
            "all_passed": False,
            "architectures": ["x86_64"],
            "results_by_arch": {
                "x86_64": {
                    "overall_status": "❌ failed (1 fail, 2 pass)",
                    "plans": {"/plans/general": "❌ fail"},
                },
            },
            "plans": ["/plans/general"],
            "target": "jira",
        }
    )
    comment = out.result

    assert "Some tests failed or errored" in comment
    assert "⚠️" in comment
    assert ":warning:" not in comment


@pytest.mark.asyncio
async def test_format_cve_verification_markdown():
    out = await FormatMrTestingCommentTool().run(
        input={
            "action": "cve_verification_markdown",
            "cve_id": "CVE-2026-1234",
            "jira_key": "RHEL-12345",
            "architectures": ["x86_64", "aarch64"],
            "results_by_arch": {
                "x86_64": {"cve_CVE-2026-1234_status": "✅ PASSED"},
                "aarch64": {"cve_CVE-2026-1234_status": "✅ PASSED"},
            },
            "component": "ldns",
            "plan_name": "/plans/errata",
            "test_path": "/Security/CVE-2026-1234",
        }
    )
    comment = out.result

    assert "## CVE-2026-1234 Test Verification" in comment
    assert "RHEL-12345" in comment
    assert "/Security/CVE-2026-1234" in comment
    assert "verified by automated testing across all supported architectures" in comment


@pytest.mark.asyncio
async def test_format_verification_markdown_uses_the_jira_key_when_there_is_no_cve():
    """An issue without a CVE is verified by a test that fails unfixed and passes fixed."""
    out = await FormatMrTestingCommentTool().run(
        input={
            "action": "cve_verification_markdown",
            "jira_key": "RHEL-315830",
            "architectures": ["x86_64"],
            "results_by_arch": {"x86_64": {"cve_RHEL-315830_status": "✅ pass"}},
            "unfixed_results_by_arch": {"x86_64": {"cve_RHEL-315830_status": "❌ fail"}},
            "component": "mod_security",
            "plan_name": "/plans/mod_security",
            "test_path": "/Regression/rhel186929-secauditlog-in-virtualhost",
        }
    )
    comment = out.result

    assert "## RHEL-315830 Test Verification" in comment
    assert "The test linked to issue [RHEL-315830]" in comment
    assert "CVE" not in comment
    assert "This confirms **RHEL-315830** is fixed: the test fails on the unfixed build" in comment


@pytest.mark.asyncio
async def test_format_cve_verification_markdown_unfixed_fixed():
    out = await FormatMrTestingCommentTool().run(
        input={
            "action": "cve_verification_markdown",
            "cve_id": "CVE-2026-1234",
            "jira_key": "RHEL-12345",
            "architectures": ["x86_64"],
            "results_by_arch": {"x86_64": {"cve_CVE-2026-1234_status": "✅ pass"}},
            "unfixed_results_by_arch": {"x86_64": {"cve_CVE-2026-1234_status": "❌ fail"}},
            "component": "ldns",
            "plan_name": "/plans/errata",
            "test_path": "/Security/CVE-2026-1234",
        }
    )
    comment = out.result

    assert "Unfixed Build" in comment
    assert "Fixed Build" in comment
    assert "Fix Verification" in comment
    assert "fails on the unfixed build and passes on the fixed build" in comment


@pytest.mark.asyncio
async def test_format_jira_issue_coverage_found():
    out = await FormatMrTestingCommentTool().run(
        input={
            "action": "jira_issue_coverage",
            "test_found": True,
            "architectures": ["x86_64"],
            "results_by_arch": {"x86_64": {"cve_CVE-2026-1234_status": "✅ PASSED"}},
            "cve_id": "CVE-2026-1234",
        }
    )
    comment = out.result

    assert "The test covering this issue was executed:" in comment
    assert "✅ PASSED" in comment


@pytest.mark.asyncio
async def test_format_jira_issue_coverage_not_found():
    out = await FormatMrTestingCommentTool().run(
        input={
            "action": "jira_issue_coverage",
            "test_found": False,
            "reason": "No test link on the issue",
        }
    )
    comment = out.result

    assert "No test was found covering this issue" in comment
    assert "No test link on the issue" in comment


@pytest.mark.asyncio
async def test_format_jira_summary_comment():
    out = await FormatMrTestingCommentTool().run(
        input={
            "action": "jira_summary_comment",
            "jira_key": "RHEL-12345",
            "mr_url": "https://gitlab.com/redhat/rhel/rpms/foo/-/merge_requests/1",
            "test_section": "✅ **All tests passed** across all architectures",
            "issue_coverage": "The test covering this issue was executed:\n\n| Architecture | Test Result |",
            "report_portal_url": "https://reportportal.example.com/run/123",
        }
    )
    comment = out.result

    assert "## Testing Results" in comment
    assert "All tests passed" in comment
    assert "**Report Portal:** [https://reportportal.example.com/run/123]" in comment
    assert "[merge request](https://gitlab.com/redhat/rhel/rpms/foo/-/merge_requests/1)" in comment


@pytest.mark.asyncio
async def test_format_untested_issues_markdown():
    out = await FormatMrTestingCommentTool().run(
        input={
            "action": "untested_issues_markdown",
            "untested_issues": [
                {
                    "jira_key": "RHEL-12345",
                    "cve_id": "CVE-2026-1234",
                    "test_coverage": "Manual",
                    "reason": "No test link on the issue",
                },
                {
                    "jira_key": "RHEL-12346",
                    "test_coverage": None,
                    "reason": "Test link exists but no matching testcase found",
                },
            ],
        }
    )
    comment = out.result

    assert "## Untested Issues" in comment
    assert "RHEL-12345" in comment
    assert "CVE-2026-1234" in comment
    assert "RHEL-12346" in comment
    assert "(not set)" in comment
    assert "—" in comment  # dash placeholder for missing CVE


@pytest.mark.asyncio
async def test_format_test_failures_markdown():
    out = await FormatMrTestingCommentTool().run(
        input={
            "action": "test_failures_markdown",
            "failures": [
                {
                    "test_name": "/Sanity/smoke",
                    "architectures": ["x86_64", "aarch64"],
                    "result": "FAILED",
                    "phase": "Test",
                    "what_happened": "Smoke test failed during execution",
                    "key_error": "AssertionError: expected 0, got 1",
                    "likely_cause": "Actual regression",
                    "assessment": "Real failure",
                    "journal_urls": {
                        "x86_64": "https://artifacts.osci.redhat.com/testing-farm/aaa/journal.txt"
                    },
                },
            ],
        }
    )
    comment = out.result

    assert "## Test Failure Analysis" in comment
    assert "/Sanity/smoke" in comment
    assert "x86_64, aarch64" in comment
    assert "AssertionError: expected 0, got 1" in comment
    assert "Real failure" in comment
    assert "[x86_64 test log]" in comment
    assert "This is AI analysis of the test failure" in comment


@pytest.mark.asyncio
async def test_format_test_failures_markdown_history():
    out = await FormatMrTestingCommentTool().run(
        input={
            "action": "test_failures_markdown",
            "failures": [
                {"test_name": "/Sanity/smoke", "history": "Also failed in !12 (waived) and !9"},
                {"test_name": "/Sanity/other"},
            ],
        }
    )
    comment = out.result

    assert comment.count("**History:**") == 1
    assert "Also failed in !12 (waived) and !9" in comment


@pytest.mark.asyncio
async def test_format_missing_required_field_raises():
    with pytest.raises(ToolError):
        await FormatMrTestingCommentTool().run(input={"action": "jira_summary_comment"})


@pytest.mark.asyncio
async def test_format_gating_results_markdown():
    out = await FormatMrTestingCommentTool().run(
        input={
            "action": "gating_results_markdown",
            "pipeline_id": "2860386105",
            "pipeline_url": "https://gitlab.com/redhat/rhel/rpms/resource-agents/-/pipelines/2860386105",
            "all_passed": False,
            "test_jobs": {
                "osci.tier0": {
                    "status": "✅",
                    "artifacts_url": "https://artifacts.osci.redhat.com/testing-farm/aaa",
                    "result_summary": "1 pass",
                },
                "osci.rpminspect": {
                    "status": "❌",
                    "artifacts_url": "https://artifacts.osci.redhat.com/testing-farm/bbb",
                    "result_summary": "1 fail",
                },
            },
        }
    )
    comment = out.result

    assert "## Gating Pipeline Results" in comment
    assert (
        "[2860386105](https://gitlab.com/redhat/rhel/rpms/resource-agents/-/pipelines/2860386105)" in comment
    )
    assert "One or more gating tests failed or errored" in comment
    assert "`osci.tier0`" in comment
    assert "`osci.rpminspect`" in comment
    assert ":x: (1 fail)" in comment


@pytest.mark.asyncio
async def test_format_newa_results_markdown_all_passed_with_links():
    out = await FormatMrTestingCommentTool().run(
        input={
            "action": "newa_results_markdown",
            "all_passed": True,
            "report_portal_url": "https://reportportal.example.com/run/123",
            "jenkins_url": "https://jenkins.example.com/job/x/5/console",
        }
    )
    comment = out.result

    assert "## Testing Results (NEWA)" in comment
    assert "NEWA reports all tests passed" in comment
    assert "[Report Portal](https://reportportal.example.com/run/123)" in comment
    assert "[Jenkins build](https://jenkins.example.com/job/x/5/console)" in comment
    assert "has not been independently re-verified" in comment


@pytest.mark.asyncio
async def test_format_newa_results_markdown_failed_without_links():
    out = await FormatMrTestingCommentTool().run(
        input={
            "action": "newa_results_markdown",
            "all_passed": False,
            "report_portal_url": None,
            "jenkins_url": None,
        }
    )
    comment = out.result

    assert "NEWA reports one or more tests failed or errored" in comment
    assert "—" in comment


# ---------------------------------------------------------------------------
# ParseNewaMrCommentTool
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_parse_newa_comment_completed_all_passed():
    body = (
        "✅ NEWA testing completed!\n\n"
        "**ReportPortal:** https://reportportal-rhel.apps.cluster/ui/#project/launches/all/123\n"
        "**Jenkins build:** https://jenkins.host/job/job-name/5/console\n"
    )
    comments = [{"id": 1, "created_at": "2026-01-01T00:00:00Z", "body": body}]

    out = await ParseNewaMrCommentTool().run(input={"comments": comments})
    result = out.result

    assert result.found is True
    assert result.completed is True
    assert result.all_passed is True
    assert result.report_portal_url == "https://reportportal-rhel.apps.cluster/ui/#project/launches/all/123"
    assert result.jenkins_url == "https://jenkins.host/job/job-name/5/console"


@pytest.mark.asyncio
async def test_parse_newa_comment_started_not_completed():
    comments = [
        {
            "id": 1,
            "created_at": "2026-01-01T00:00:00Z",
            "body": "NEWA testing started for this merge request.",
        }
    ]

    out = await ParseNewaMrCommentTool().run(input={"comments": comments})
    result = out.result

    assert result.found is True
    assert result.completed is False


@pytest.mark.asyncio
async def test_parse_newa_comment_not_found():
    comments = [{"id": 1, "created_at": "2026-01-01T00:00:00Z", "body": "unrelated comment"}]

    out = await ParseNewaMrCommentTool().run(input={"comments": comments})
    result = out.result

    assert result.found is False
    assert result.completed is False
    assert result.all_passed is None


# ---------------------------------------------------------------------------
# ParseOsciResultsCommentTool
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_parse_osci_results_comment_results_data_present():
    """centos-stream/rpms bot emits a <!--RESULTS_DATA--> JSON blob."""
    body = (
        "<!--RESULTS_COMMENT-->\n"
        "**Results for pipeline [123](https://gitlab.com/x/-/pipelines/123)**\n\n"
        "**All checks and builds passed! 🥳**\n"
        "<!--RESULTS_DATA\n"
        '{"jobs": {'
        '"osci.tier0": {"id": 1, "status": "success", "url": "https://gitlab.com/x/-/jobs/1", '
        '"stage": "test", "allow_failure": false, "pipeline_id": 123}, '
        '"generate_test_jobs": {"id": 2, "status": "success", "url": "https://gitlab.com/x/-/jobs/2", '
        '"stage": "test", "allow_failure": false, "pipeline_id": 123}, '
        '"report_results": {"id": 3, "status": "running", "url": "https://gitlab.com/x/-/jobs/3", '
        '"stage": "summary", "allow_failure": true, "pipeline_id": 123}'
        "}}\n-->"
    )
    comments = [{"id": 1, "created_at": "2026-01-01T00:00:00Z", "body": body}]

    out = await ParseOsciResultsCommentTool().run(input={"comments": comments})
    result = out.result

    assert result.found is True
    assert result.pipeline_id == "123"
    assert result.banner_all_passed is True
    # "report_results" (stage=summary, still running) must not affect all_passed
    assert result.all_passed is True
    # "generate_test_jobs" (no dot in name) is scaffolding, not a real test job
    assert list(result.test_jobs.keys()) == ["osci.tier0"]


@pytest.mark.asyncio
async def test_parse_osci_results_comment_html_fallback_and_stale_banner():
    """rhel/rpms bot never emits RESULTS_DATA; parse the Check(s)/Build(s)/Test(s)
    <li> lists instead, and never trust the (possibly stale) banner."""
    body = (
        "<!--RESULTS_COMMENT-->\n"
        "**Results for pipeline [456](https://gitlab.com/x/-/pipelines/456)**\n\n"
        "**All checks and builds passed! 🥳**\n"
        "**Check(s)**\n<ul><li>✅ Tickets are approved? "
        "([logs](https://gitlab.com/x/-/jobs/10))</li></ul>\n"
        "**Build(s)**\n<ul><li>✅ build_rpm ([logs](https://gitlab.com/x/-/jobs/11))</li></ul>\n"
        "**Test(s)**\n<ul>"
        "<li>✅ osci.tier0 ([logs](https://gitlab.com/x/-/jobs/12))</li>"
        "<li>❌ osci.rpminspect ([logs](https://gitlab.com/x/-/jobs/13))</li>"
        "</ul>\n"
        "This merge request is **not ready to merge** because one or more jobs did not succeed."
    )
    comments = [{"id": 1, "created_at": "2026-01-01T00:00:00Z", "body": body}]

    out = await ParseOsciResultsCommentTool().run(input={"comments": comments})
    result = out.result

    assert result.found is True
    assert result.pipeline_id == "456"
    assert result.banner_all_passed is True  # stale banner says passed
    assert result.all_passed is False  # osci.rpminspect actually failed
    assert set(result.test_jobs.keys()) == {"osci.tier0", "osci.rpminspect"}
    assert result.test_jobs["osci.rpminspect"]["status"] == "❌"
    assert result.test_jobs["osci.rpminspect"]["id"] == 13


@pytest.mark.asyncio
async def test_parse_osci_results_comment_not_found():
    comments = [{"id": 1, "created_at": "2026-01-01T00:00:00Z", "body": "unrelated comment"}]

    out = await ParseOsciResultsCommentTool().run(input={"comments": comments})
    result = out.result

    assert result.found is False
    assert result.all_passed is None
    assert result.jobs == {}


# ---------------------------------------------------------------------------
# ExtractTfRequestFromJobTraceTool
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_extract_tf_request_centos_stream_wording():
    trace = "log lines\nTesting Farm Result: https://artifacts.osci.redhat.com/testing-farm/abc-123\nmore log"

    out = await ExtractTfRequestFromJobTraceTool().run(input={"trace": trace})
    result = out.result

    assert result.request_id == "abc-123"
    assert result.artifacts_url == "https://artifacts.osci.redhat.com/testing-farm/abc-123"


@pytest.mark.asyncio
async def test_extract_tf_request_rhel_rpms_wording_and_http_scheme():
    trace = (
        'INFO: Status: success, message: "Test finished successfully", '
        "url: http://artifacts.osci.redhat.com/testing-farm/def-456\n"
        "TEST_RESULT_URL=http://artifacts.osci.redhat.com/testing-farm/def-456\n"
    )

    out = await ExtractTfRequestFromJobTraceTool().run(input={"trace": trace})
    result = out.result

    assert result.request_id == "def-456"
    # Always normalized to https regardless of the trace's own scheme
    assert result.artifacts_url == "https://artifacts.osci.redhat.com/testing-farm/def-456"


@pytest.mark.asyncio
async def test_extract_tf_request_not_found():
    out = await ExtractTfRequestFromJobTraceTool().run(input={"trace": "no testing farm link here"})
    result = out.result

    assert result.request_id is None
    assert result.artifacts_url is None


@pytest.mark.asyncio
async def test_extract_tf_request_no_trace():
    out = await ExtractTfRequestFromJobTraceTool().run(input={"trace": None})
    result = out.result

    assert result.request_id is None
    assert result.artifacts_url is None


# ---------------------------------------------------------------------------
# FoldMrCommentBodyTool
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fold_mr_comment_body_first_run():
    out = await FoldMrCommentBodyTool().run(
        input={
            "note_body": "**ANEWA:** done\n**Build:** `foo-1.0`",
            "formatted_markdown": "## Testing Farm Results",
        }
    )
    body = out.result

    assert body.startswith("**ANEWA:** done\n**Build:** `foo-1.0`\n\n---\n\n<!-- mr_testing:results -->\n")
    assert body.endswith("## Testing Farm Results")


@pytest.mark.asyncio
async def test_fold_mr_comment_body_rerun_replaces_prior_fold_idempotently():
    first = (
        await FoldMrCommentBodyTool().run(
            input={"note_body": "**ANEWA:** done", "formatted_markdown": "## Testing Farm Results\nold"}
        )
    ).result

    second = (
        await FoldMrCommentBodyTool().run(
            input={"note_body": first, "formatted_markdown": "## Testing Farm Results\nnew"}
        )
    ).result

    # Rerunning on the already-folded body produces exactly the same shape
    # as a first run -- no duplicated "---" separators or stacked folds.
    expected = (
        await FoldMrCommentBodyTool().run(
            input={"note_body": "**ANEWA:** done", "formatted_markdown": "## Testing Farm Results\nnew"}
        )
    ).result
    assert second == expected
    assert second.count("<!-- mr_testing:results -->") == 1
    assert "old" not in second


# ---------------------------------------------------------------------------
# Per-plan counts in anewa's table
# ---------------------------------------------------------------------------

_RESULTS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<testsuites>
 <testsuite name="/plans/all" result="passed" tests="3">
  <testcase name="/a" result="passed"/>
  <testcase name="/b" result="passed"/>
  <testcase name="/c" result="passed"/>
 </testsuite>
 <testsuite name="/plans/tier1/public" result="failed" tests="3">
  <testcase name="/d" result="failed"><failure>boom</failure></testcase>
  <testcase name="/e" result="error"/>
  <testcase name="/f" result="passed"/>
 </testsuite>
 <testsuite name="/plans/others/public" result="skipped" tests="0"/>
</testsuites>
"""

_ANEWA_BODY = (
    "**ANEWA:** Testing for `ghostscript` on `RHEL-9.8.0` completed.\n"
    "**Build:** `ghostscript-9.54.0-19.el9_8.4`\n\n"
    "| Architecture | `/plans/all` | `/plans/tier1/public` | `/plans/others/public` |\n"
    "|---|---|---|---|\n"
    "| x86_64 | [✅ pass](https://a/x) | [❌ fail](https://a/x) | [⏭️ skip](https://a/x) |\n"
    "| aarch64 | [✅ pass](https://a/y) | [✅ pass](https://a/y) | [⏭️ skip](https://a/y) |\n"
)


def test_count_testsuite_results_counts_outcomes_per_plan():
    counts = count_testsuite_results(_RESULTS_XML)

    assert counts["/plans/all"] == {"fail": 0, "error": 0, "pass": 3, "skip": 0}
    assert counts["/plans/tier1/public"] == {"fail": 1, "error": 1, "pass": 1, "skip": 0}
    assert counts["/plans/others/public"] == {"fail": 0, "error": 0, "pass": 0, "skip": 0}


def test_count_testsuite_results_returns_empty_for_unparseable_xml():
    assert count_testsuite_results("<testsuites><testsuite") == {}


def test_enrich_anewa_table_body_adds_counts_and_keeps_links_and_layout():
    counts = count_testsuite_results(_RESULTS_XML)
    enriched = enrich_anewa_table_body(_ANEWA_BODY, {"x86_64": counts, "aarch64": counts})

    assert "[✅ pass (3 pass)](https://a/x)" in enriched
    assert "[❌ fail (1 fail, 1 error, 1 pass)](https://a/x)" in enriched
    # A plan with no testcases keeps its cell as it was.
    assert "[⏭️ skip](https://a/x)" in enriched
    assert enriched.startswith("**ANEWA:** Testing for `ghostscript`")
    assert "| Architecture | `/plans/all` | `/plans/tier1/public` | `/plans/others/public` |" in enriched


def test_enrich_anewa_table_body_is_idempotent():
    counts = count_testsuite_results(_RESULTS_XML)
    once = enrich_anewa_table_body(_ANEWA_BODY, {"x86_64": counts})
    twice = enrich_anewa_table_body(once, {"x86_64": counts})

    assert twice == once
    assert "pass (3 pass) (3 pass)" not in twice


def test_enrich_anewa_table_body_handles_fixed_and_unfixed_sections():
    counts = count_testsuite_results(_RESULTS_XML)
    body = (
        "### Fixed build\n" + _ANEWA_BODY + "\n### Unfixed build\n" + _ANEWA_BODY.replace("RHEL-9.8.0", "x")
    )

    enriched = enrich_anewa_table_body(body, {"x86_64": counts}, {"aarch64": counts})

    fixed, unfixed = enriched.split("### Unfixed build")
    assert "[✅ pass (3 pass)](https://a/x)" in fixed
    assert "| aarch64 | [✅ pass (3 pass)]" in unfixed
    assert "| x86_64 | [✅ pass](https://a/x)" in unfixed


def test_count_testsuite_results_reads_junit_child_elements_without_result_attribute():
    """Testing Farm's results-junit.xml marks failures with child elements and has no result attribute."""
    junit = (
        '<testsuites><testsuite name="/plans/all">'
        '<testcase name="/a"><system-out>ok</system-out></testcase>'
        '<testcase name="/b"><failure message="boom">trace</failure></testcase>'
        '<testcase name="/c"><skipped/></testcase>'
        "</testsuite></testsuites>"
    )

    counts = count_testsuite_results(junit)

    assert counts["/plans/all"] == {"fail": 1, "error": 0, "pass": 1, "skip": 1}


@pytest.mark.asyncio
async def test_verification_does_not_treat_an_unrecorded_unfixed_result_as_a_failure():
    """Testing Farm reported no result for the unfixed build: only the fixed build counts."""
    out = await FormatMrTestingCommentTool().run(
        input={
            "action": "cve_verification_markdown",
            "cve_id": "CVE-2026-120650",
            "jira_key": "RHEL-300000",
            "architectures": ["x86_64"],
            "results_by_arch": {"x86_64": {"cve_CVE-2026-120650_status": "✅ pass"}},
            "unfixed_results_by_arch": {"x86_64": {"cve_CVE-2026-120650_status": "❓ unknown"}},
            "component": "perl-CGI",
            "plan_name": "/plans/general",
            "test_path": "/Security/CVE-2026-120650",
        }
    )
    comment = out.result

    assert "not recorded" in comment
    assert "fixed only" in comment
    assert "reproduction is not confirmed" in comment
    assert "This confirms" not in comment


def test_cve_verdict_only_reads_recorded_results():
    assert _cve_verdict("❌ fail", "✅ pass") == "verified"
    assert _cve_verdict("✅ pass", "✅ pass") == "inconclusive"
    assert _cve_verdict("❓ unknown", "✅ pass") == "fixed only"
    assert _cve_verdict("", "✅ pass") == "fixed only"
    assert _cve_verdict("❌ fail", "❌ fail") == "not fixed"


@pytest.mark.asyncio
async def test_jira_issue_coverage_reads_the_jira_key_status_when_there_is_no_cve():
    out = await FormatMrTestingCommentTool().run(
        input={
            "action": "jira_issue_coverage",
            "test_found": True,
            "jira_key": "RHEL-315830",
            "architectures": ["x86_64"],
            "results_by_arch": {"x86_64": {"cve_RHEL-315830_status": "✅ pass"}},
            "unfixed_results_by_arch": {"x86_64": {"cve_RHEL-315830_status": "❌ fail"}},
        }
    )

    assert "✅ pass" in out.result
    assert "❌ fail" in out.result


@pytest.mark.asyncio
async def test_untested_issues_table_shows_the_test_coverage_the_analyst_sent():
    out = await FormatMrTestingCommentTool().run(
        input={
            "action": "testing_farm_markdown",
            "all_passed": True,
            "architectures": ["x86_64"],
            "results_by_arch": {"x86_64": {"overall_status": "✅ pass"}},
            "plans": ["/plans/mod_security"],
            "untested_issues": [
                {"jira_key": "RHEL-315830", "test_coverage": "Regression", "reason": "no test named"}
            ],
        }
    )

    assert "Regression" in out.result
    assert "NO TEST FOUND" in out.result


def test_parse_anewa_ignores_an_older_completed_run_when_a_newer_one_started():
    """A respin's newer 'started' comment means the older completed results are stale."""
    comments = [
        {
            "body": "**ANEWA:** Testing for `foo` on `RHEL-9` completed.\n**Build:** `foo-1.0-1`",
            "created_at": "2026-11-01T10:00:00Z",
            "note_id": 1,
        },
        {
            "body": "**ANEWA:** Testing for `foo` on `RHEL-9` started.\n**Build:** `foo-1.0-2`",
            "created_at": "2026-11-02T10:00:00Z",
            "note_id": 2,
        },
    ]

    nvr, results_by_arch, _, _, note_body, _ = parse_anewa_mr_comments(comments)

    assert note_body is None
    assert results_by_arch == {}
    assert nvr == "foo-1.0-2"


# ---------------------------------------------------------------------------
# Review fixes: unknown outcomes, optional jobs, NEWA source notes, CVE verdicts
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_newa_and_gating_formatters_render_an_explicit_unknown_outcome():
    newa = await FormatMrTestingCommentTool().run(
        input={"action": "newa_results_markdown", "all_passed": None, "report_portal_url": None}
    )
    assert "unknown" in newa.result
    assert "all tests passed" not in newa.result
    assert "failed or errored" not in newa.result.split("\n\n")[1]

    gating = await FormatMrTestingCommentTool().run(
        input={"action": "gating_results_markdown", "all_passed": None, "test_jobs": {}}
    )
    assert "Gating outcome unknown" in gating.result
    assert "All gating tests passed" not in gating.result


@pytest.mark.asyncio
async def test_parser_unknown_outcomes_are_accepted_by_the_formatters():
    newa = parse_newa_mr_comment(
        [{"id": 1, "created_at": "2026-01-01T00:00:00Z", "body": "NEWA testing completed!\n"}]
    )
    assert newa["completed"] is True and newa["all_passed"] is None
    out = await FormatMrTestingCommentTool().run(
        input={"action": "newa_results_markdown", "all_passed": newa["all_passed"]}
    )
    assert "unknown" in out.result

    osci = parse_osci_results_comment([{"id": 1, "body": "<!--RESULTS_COMMENT-->\nno jobs listed"}])
    assert osci["all_passed"] is None
    out = await FormatMrTestingCommentTool().run(
        input={"action": "gating_results_markdown", "all_passed": osci["all_passed"], "test_jobs": {}}
    )
    assert "unknown" in out.result


def test_osci_optional_failure_does_not_fail_the_required_gate_results_data():
    body = (
        "<!--RESULTS_COMMENT-->\n"
        "<!--RESULTS_DATA\n"
        '{"jobs": {'
        '"osci.tier0": {"id": 1, "status": "success", "url": "https://gitlab.com/x/-/jobs/1", '
        '"stage": "test", "allow_failure": false}, '
        '"osci.extra": {"id": 2, "status": "failed", "url": "https://gitlab.com/x/-/jobs/2", '
        '"stage": "test", "allow_failure": true}'
        "}}\n-->"
    )
    result = parse_osci_results_comment([{"id": 1, "body": body}])

    assert result["all_passed"] is True
    assert result["jobs"]["osci.extra"]["status"] == "failed"
    assert result["jobs"]["osci.extra"]["allow_failure"] is True


def test_osci_optional_failure_does_not_fail_the_required_gate_html_fallback():
    body = (
        "<!--RESULTS_COMMENT-->\n"
        "**Test(s)**\n<ul>"
        "<li>✅ osci.tier0 ([logs](https://gitlab.com/x/-/jobs/12))</li>"
        "<li>❌ <b>(Optional)</b> osci.extra ([logs](https://gitlab.com/x/-/jobs/13))</li>"
        "</ul>\n"
    )
    result = parse_osci_results_comment([{"id": 1, "body": body}])

    assert result["jobs"]["osci.extra"]["allow_failure"] is True
    assert result["jobs"]["osci.extra"]["status"] == "❌"
    assert result["jobs"]["osci.tier0"]["allow_failure"] is False
    assert result["all_passed"] is True


def test_parse_newa_comment_selects_the_source_note_over_a_later_generated_summary():
    source = {
        "id": 1,
        "created_at": "2026-01-01T00:00:00Z",
        "body": "✅ NEWA testing completed!\n\n**Jenkins build:** https://jenkins.host/job/x/5/console\n",
    }
    summary = {
        "id": 2,
        "created_at": "2026-01-02T00:00:00Z",
        "body": (
            "## Testing Results (NEWA)\n\n⚠️ **NEWA reports one or more tests failed or errored**\n\n"
            "<!-- mr_testing_analyst:abc123 -->"
        ),
    }

    result = parse_newa_mr_comment([source, summary])

    assert result["comment_id"] == 1
    assert result["all_passed"] is True
    assert is_newa_source_note(source["body"]) is True
    assert is_newa_source_note(summary["body"]) is False
    assert is_newa_source_note("Rerun the NEWA pipeline, it failed earlier\n") is False


@pytest.mark.parametrize(
    "unfixed,fixed,verdict",
    [
        ("❌ fail", "❓ unknown", "unknown"),  # missing fixed result
        ("⏭️ skipped", "✅ pass", "fixed only"),  # skipped unfixed is not a reproduction
        ("✅ pass", "✅ pass", "inconclusive"),
        ("❌ fail", "✅ pass", "verified"),
        ("❌ fail", "❌ fail", "not fixed"),
        ("✅ pass", "", "unknown"),
    ],
)
def test_cve_verdict_requires_recorded_results(unfixed, fixed, verdict):
    assert _cve_verdict(unfixed, fixed) == verdict


@pytest.mark.asyncio
async def test_gitlab_and_jira_formatters_agree_on_unrun_fixed_test():
    common = {
        "architectures": ["x86_64"],
        "results_by_arch": {"x86_64": {"cve_RHEL-1_status": "❓ unknown"}},
        "unfixed_results_by_arch": {"x86_64": {"cve_RHEL-1_status": "❌ fail"}},
    }
    gitlab = await FormatMrTestingCommentTool().run(
        input={
            "action": "cve_verification_markdown",
            "jira_key": "RHEL-1",
            "component": "c",
            "plan_name": "/p",
            "test_path": "/t",
            **common,
        }
    )
    jira = await FormatMrTestingCommentTool().run(
        input={"action": "jira_issue_coverage", "test_found": True, "jira_key": "RHEL-1", **common}
    )

    for text in (gitlab.result, jira.result):
        assert "could not be verified" in text
        assert "still fails on the fixed build" not in text


def _osci_body(jobs: dict) -> str:
    return "<!--RESULTS_COMMENT-->\n<!--RESULTS_DATA\n" + json.dumps({"jobs": jobs}) + "\n-->"


def test_osci_plan_jobs_without_a_dot_in_their_name_are_test_jobs():
    """Testing Farm's tmt plans are named /plans/<name>; they are gating test jobs too."""
    body = _osci_body(
        {
            "/plans/tier1-public": {"id": 1, "status": "failed", "stage": "test", "allow_failure": False},
            "/plans/others-internal": {"id": 2, "status": "success", "stage": "test", "allow_failure": True},
            "generate_test_jobs": {"id": 3, "status": "success", "stage": "test", "allow_failure": False},
        }
    )

    result = parse_osci_results_comment([{"id": 1, "body": body}])

    assert set(result["test_jobs"]) == {"/plans/tier1-public", "/plans/others-internal"}
    assert result["all_passed"] is False


def test_osci_running_summary_job_does_not_count_against_the_result():
    body = _osci_body(
        {
            "osci.tier0": {"id": 1, "status": "success", "stage": "test", "allow_failure": False},
            "report_results": {"id": 2, "status": "running", "stage": "summary", "allow_failure": True},
        }
    )

    result = parse_osci_results_comment([{"id": 1, "body": body}])

    assert result["all_passed"] is True


def _gating_jobs_frr():
    """The frr MR 43 case: six plans, one of which has the issue's testcase; the others have other testcases,
    and one has no testcases at all."""
    return {
        "/plans/others-internal": {
            "status": "success",
            "result_summary": "1 pass",
            "results_available": True,
        },
        "/plans/others-public": {"status": "failed", "result_summary": "1 fail", "results_available": True},
        "/plans/tier1-internal": {
            "status": "failed",
            "result_summary": "1 fail, 2 pass",
            "results_available": True,
        },
        "/plans/tier2-tier3-internal": {
            "status": "success",
            "result_summary": "6 pass",
            "results_available": True,
        },
        "/plans/tier2-tier3-public": {"status": "success", "result_summary": None, "results_available": True},
        "/plans/tier1-public": {"status": "failed", "result_summary": None, "results_available": False},
    }


@pytest.mark.asyncio
async def test_gating_verification_shows_only_the_job_that_ran_the_testcase():
    out = await FormatMrTestingCommentTool().run(
        input={
            "action": "cve_verification_markdown",
            "jira_key": "RHEL-174669",
            "cve_id": "CVE-2026-37457",
            "architectures": ["/plans/tier2-tier3-internal"],
            "results_by_arch": {"/plans/tier2-tier3-internal": {"cve_CVE-2026-37457_status": "✅ pass"}},
            "component": "frr",
            "plan_name": "/plans/tier2-tier3-internal",
            "test_path": "/Security/CVE-2026-37457",
            "test_jobs": _gating_jobs_frr(),
        }
    )
    comment = out.result

    assert "| Plan / job | Plan / job result | Test Result | Test Path |" in comment
    assert "success (6 pass)" in comment
    assert "passed where it ran" in comment
    assert "UNKNOWN" not in comment
    assert "Package tested: `frr`" in comment
    assert "`/plans/others-internal`: Not recorded" in comment
    assert "`/plans/tier2-tier3-public`: No testcase results" in comment
    assert "`/plans/tier1-public`: Results unavailable" in comment


@pytest.mark.asyncio
async def test_gating_verification_reports_a_failure_where_the_testcase_ran():
    out = await FormatMrTestingCommentTool().run(
        input={
            "action": "cve_verification_markdown",
            "jira_key": "RHEL-1",
            "cve_id": "CVE-2026-1",
            "architectures": ["/plans/tier1-internal"],
            "results_by_arch": {"/plans/tier1-internal": {"cve_CVE-2026-1_status": "❌ fail (failed)"}},
            "component": "frr",
            "plan_name": "/plans/tier1-internal",
            "test_path": "/Security/CVE-2026-1",
            "test_jobs": _gating_jobs_frr(),
        }
    )

    assert "was executed and **❌ failed**" in out.result or "was executed and **:x: failed**" in out.result
    assert "failed where it ran" in out.result


@pytest.mark.asyncio
async def test_gating_verification_is_not_verified_when_no_job_recorded_the_testcase():
    out = await FormatMrTestingCommentTool().run(
        input={
            "action": "cve_verification_markdown",
            "jira_key": "RHEL-1",
            "cve_id": "CVE-2026-1",
            "architectures": [],
            "results_by_arch": {},
            "component": "frr",
            "plan_name": "/plans/tier1-internal",
            "test_path": "/Security/CVE-2026-1",
            "test_jobs": _gating_jobs_frr(),
        }
    )

    assert "not verified" in out.result
    assert "No gating job has a recorded result" in out.result
