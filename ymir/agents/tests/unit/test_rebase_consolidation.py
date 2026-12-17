import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest
from flexmock import flexmock

from ymir.agents import rebase_consolidation
from ymir.agents.rebase_agent import _clear_rebase_resolved_errors, _consolidated_issue_keys
from ymir.agents.rebase_consolidation import (
    add_jira_tickets_to_latest_changelog_entry,
    build_rebase_siblings_jql,
    changelog_entry_headers,
    check_and_queue_primary_if_ready,
    find_triaged_rebase_siblings,
    has_new_latest_changelog_entry,
    is_sibling_link_stale,
    queue_siblings_for_triage,
    uses_autochangelog,
)
from ymir.common.constants import JiraLabels, RedisQueues
from ymir.common.models import ConsolidatedIssue, RebaseData
from ymir.common.utils import extract_text_from_adf


def _spec(changelog: str = "", changelog_directive: str = "%changelog") -> str:
    return (
        "Name: package\n"
        "Version: 1\n"
        "Release: 1\n"
        "Summary: Test package\n"
        "License: MIT\n"
        "%description\n"
        "Test package\n"
        f"{changelog_directive}\n"
        f"{changelog}"
    )


def test_add_jira_tickets_to_latest_changelog_entry(tmp_path):
    spec = tmp_path / "package.spec"
    spec.write_text(
        _spec(
            "* Mon Sep 14 2026 Ymir <ymir@example.com> - 1-1\n"
            "- Update package\n"
            "- Resolves: RHEL-100\n"
            "* Sun Sep 13 2026 Maintainer <maintainer@example.com> - 0-1\n"
            "- Previous update\n"
        )
    )

    assert add_jira_tickets_to_latest_changelog_entry(spec, ["RHEL-100", "RHEL-200", "RHEL-300"])
    assert spec.read_text() == _spec(
        "* Mon Sep 14 2026 Ymir <ymir@example.com> - 1-1\n"
        "- Update package\n"
        "- Resolves: RHEL-100\n"
        "- Resolves: RHEL-200\n"
        "- Resolves: RHEL-300\n"
        "* Sun Sep 13 2026 Maintainer <maintainer@example.com> - 0-1\n"
        "- Previous update\n"
    )


def test_add_jira_tickets_recognizes_unusual_separator_in_resolves_footer(tmp_path):
    spec = tmp_path / "package.spec"
    spec.write_text(
        _spec("* Mon Sep 14 2026 Ymir <ymir@example.com> - 1-1\n- Resolves: RHEL-100 and RHEL-200\n")
    )
    original = spec.read_text()

    assert not add_jira_tickets_to_latest_changelog_entry(spec, ["RHEL-100", "RHEL-200"])
    assert spec.read_text() == original


def test_add_jira_tickets_preserves_space_separated_resolves_keys(tmp_path):
    spec = tmp_path / "package.spec"
    spec.write_text(_spec("* Mon Sep 14 2026 Ymir <ymir@example.com> - 1-1\n- Resolves: RHEL-100 RHEL-200\n"))

    assert add_jira_tickets_to_latest_changelog_entry(spec, ["RHEL-100", "RHEL-200", "RHEL-300"])
    assert spec.read_text().endswith("- Resolves: RHEL-100 RHEL-200\n- Resolves: RHEL-300\n")


def test_add_jira_tickets_recognizes_and_extends_suffix_references(tmp_path):
    spec = tmp_path / "package.spec"
    spec.write_text(
        _spec("* Mon Sep 14 2026 Ymir <ymir@example.com> - 1-1\n- Update package (RHEL-100/RHEL-200)\n")
    )

    assert add_jira_tickets_to_latest_changelog_entry(spec, ["RHEL-100", "RHEL-200", "RHEL-300"])
    assert spec.read_text().endswith("- Update package (RHEL-100/RHEL-200/RHEL-300)\n")


def test_add_jira_tickets_recognizes_and_extends_inline_resolves_reference(tmp_path):
    spec = tmp_path / "package.spec"
    spec.write_text(
        _spec("* Mon Sep 14 2026 Ymir <ymir@example.com> - 1-1\n- Resolves: RHEL-100 - Update package\n")
    )

    assert add_jira_tickets_to_latest_changelog_entry(spec, ["RHEL-100", "RHEL-200"])
    assert spec.read_text().endswith("- Resolves: RHEL-100, RHEL-200 - Update package\n")


def test_add_jira_tickets_preserves_suffix_trailing_whitespace(tmp_path):
    spec = tmp_path / "package.spec"
    spec.write_text(
        _spec("* Mon Sep 14 2026 Ymir <ymir@example.com> - 1-1\n- Update package (RHEL-100/RHEL-200)   \n")
    )

    assert add_jira_tickets_to_latest_changelog_entry(spec, ["RHEL-100", "RHEL-200", "RHEL-300"])
    assert spec.read_text().endswith("- Update package (RHEL-100/RHEL-200/RHEL-300)   \n")


def test_add_jira_tickets_skips_empty_changelog(tmp_path):
    spec = tmp_path / "package.spec"
    spec.write_text(_spec())

    assert not add_jira_tickets_to_latest_changelog_entry(spec, ["RHEL-100", "RHEL-200"])
    assert spec.read_text() == _spec()


def test_uses_autochangelog(tmp_path):
    spec = tmp_path / "package.spec"
    spec.write_text(_spec("%autochangelog\n"))

    assert uses_autochangelog(spec)


def test_does_not_treat_commented_autochangelog_as_a_directive(tmp_path):
    spec = tmp_path / "package.spec"
    spec.write_text(_spec("# %autochangelog\n"))

    assert not uses_autochangelog(spec)


def test_new_changelog_entry_is_required_before_updating_consolidation_metadata(tmp_path):
    spec = tmp_path / "package.spec"
    original = _spec("* Mon Sep 14 2026 Ymir <ymir@example.com> - 1-1\n- Historical release metadata\n")
    spec.write_text(original)

    headers_before = changelog_entry_headers(spec)

    assert not has_new_latest_changelog_entry(spec, headers_before)
    with pytest.raises(ValueError, match="new changelog entry"):
        add_jira_tickets_to_latest_changelog_entry(spec, ["RHEL-100", "RHEL-200"], headers_before)
    assert spec.read_text() == original


def test_add_jira_ticket_preserves_canonical_changelog_title(tmp_path):
    spec = tmp_path / "package.spec"
    old_entry = "* Sun Sep 13 2026 Maintainer <maintainer@example.com> - 0-1\n- Previous update\n"
    spec.write_text(_spec(old_entry))
    headers_before = changelog_entry_headers(spec)
    canonical_title = "CVE-2026-1234 package: Fix issue"
    spec.write_text(
        _spec(f"* Mon Sep 14 2026 Ymir <ymir@example.com> - 1-1\n- {canonical_title}\n" + old_entry)
    )

    assert add_jira_tickets_to_latest_changelog_entry(spec, ["RHEL-100"], headers_before)
    assert f"- {canonical_title}\n- Resolves: RHEL-100\n" in spec.read_text()


def test_add_jira_tickets_does_not_treat_prose_as_a_reference(tmp_path):
    spec = tmp_path / "package.spec"
    spec.write_text(
        _spec(
            "* Mon Sep 14 2026 Ymir <ymir@example.com> - 1-1\n"
            "- Fix the issue reported in RHEL-100\n"
            "- Related: RHEL-200\n"
        )
    )

    assert add_jira_tickets_to_latest_changelog_entry(spec, ["RHEL-100", "RHEL-200"])
    assert spec.read_text().endswith(
        "- Fix the issue reported in RHEL-100\n"
        "- Related: RHEL-200\n"
        "- Resolves: RHEL-100\n"
        "- Resolves: RHEL-200\n"
    )


def test_add_jira_tickets_does_not_rewrite_related_prose_suffix(tmp_path):
    spec = tmp_path / "package.spec"
    spec.write_text(
        _spec("* Mon Sep 14 2026 Ymir <ymir@example.com> - 1-1\n- Related: issue context (RHEL-200)\n")
    )

    assert add_jira_tickets_to_latest_changelog_entry(spec, ["RHEL-100"])
    assert spec.read_text().endswith("- Related: issue context (RHEL-200)\n- Resolves: RHEL-100\n")


def test_add_jira_tickets_preserves_star_bulleted_resolves_reference(tmp_path):
    spec = tmp_path / "package.spec"
    spec.write_text(
        _spec(
            "* Mon Sep 14 2026 Ymir <ymir@example.com> - 1-1\n"
            "  * Resolves: RHEL-200\n"
            "* Sun Sep 13 2026 Maintainer <maintainer@example.com> - 0-1\n"
            "- Previous update\n"
        )
    )

    assert add_jira_tickets_to_latest_changelog_entry(spec, ["RHEL-100", "RHEL-200"])
    assert spec.read_text() == _spec(
        "* Mon Sep 14 2026 Ymir <ymir@example.com> - 1-1\n"
        "  * Resolves: RHEL-200\n"
        "  * Resolves: RHEL-100\n"
        "* Sun Sep 13 2026 Maintainer <maintainer@example.com> - 0-1\n"
        "- Previous update\n"
    )


def test_consolidated_issue_keys_deduplicates_siblings_and_primary():
    assert _consolidated_issue_keys(
        "RHEL-100",
        [
            ConsolidatedIssue(issue_key="RHEL-200"),
            ConsolidatedIssue(issue_key="RHEL-100"),
            ConsolidatedIssue(issue_key="RHEL-200"),
        ],
    ) == ["RHEL-100", "RHEL-200"]


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [False, True])
async def test_successful_consolidated_rebase_clears_primary_and_distinct_siblings(dry_run):
    calls = []

    async def mock_clear(redis_conn, issue, queue, *, target_branch, dry_run):
        calls.append((redis_conn, issue, queue, target_branch, dry_run))

    from ymir.agents import rebase_agent

    flexmock(rebase_agent).should_receive("clear_resolved_errors").replace_with(mock_clear).once()
    redis = object()
    data = RebaseData(
        package="expat",
        version="2.7.0",
        jira_issue="RHEL-100",
        consolidated_issues=[
            ConsolidatedIssue(issue_key="RHEL-200"),
            ConsolidatedIssue(issue_key="RHEL-100"),
            ConsolidatedIssue(issue_key="RHEL-200"),
            ConsolidatedIssue(issue_key="RHEL-300"),
        ],
    )

    await _clear_rebase_resolved_errors(
        redis, data, "rebase_queue_c10s", target_branch="rhel-10.3", dry_run=dry_run
    )

    assert calls == [(redis, ["RHEL-100", "RHEL-200", "RHEL-300"], "rebase_queue_c10s", "rhel-10.3", dry_run)]


def test_build_rebase_siblings_jql():
    jql = build_rebase_siblings_jql("RHEL-100", "dotnet10.0", "rhel-10.2")
    assert 'component = "dotnet10.0"' in jql
    assert 'fixVersion in ("rhel-10.2", "rhel-10.2.z", "rhel-10.2.0.z")' in jql
    assert 'key != "RHEL-100"' in jql
    assert 'labels = "SecurityTracking"' in jql
    assert "labels not in" in jql
    assert '"ymir_triaged_rebase"' in jql  # Exclude to prevent circular consolidation
    assert '"ymir_triaged_not_affected"' in jql
    assert '"ymir_triaged_backport"' in jql
    assert '"ymir_triaged_rebuild"' in jql
    assert '"ymir_triaged_deferred_rebase"' in jql
    assert '"ymir_triaged_deferred_backport"' in jql
    assert '"ymir_triaged_deferred_rebuild"' in jql
    assert '"ymir_triaged_postponed"' in jql
    assert 'status in ("New", "Planning")' in jql


def test_build_rebase_siblings_jql_escapes_component_quotes():
    jql = build_rebase_siblings_jql("RHEL-100", 'comp"name', "rhel-9.8.z")
    assert r'component = "comp\"name"' in jql
    assert 'fixVersion in ("rhel-9.8", "rhel-9.8.z", "rhel-9.8.0.z")' in jql


def test_build_rebase_siblings_jql_filters_modular_stream():
    """Modular issues must filter on Downstream Component Name to avoid mixing streams."""
    jql = build_rebase_siblings_jql(
        "RHEL-100", "postgis", "rhel-9.8", downstream_component="postgresql:16/postgis"
    )
    assert 'cf[10669] = "postgresql:16/postgis"' in jql
    assert 'component = "postgis"' in jql


def test_build_rebase_siblings_jql_no_filter_for_nonmodular():
    """Non-modular issues should not add a Downstream Component Name filter."""
    jql = build_rebase_siblings_jql("RHEL-100", "curl", "rhel-9.8", downstream_component="curl")
    assert "cf[10669]" not in jql


def test_build_rebase_siblings_jql_no_filter_when_none():
    """When downstream_component is None, no extra filter is added."""
    jql = build_rebase_siblings_jql("RHEL-100", "curl", "rhel-9.8", downstream_component=None)
    assert "cf[10669]" not in jql


def test_build_rebase_siblings_jql_excludes_correct_labels():
    """Verify that JQL excludes non-retriable states but includes retriable FAILED labels.

    Per jira_label_workflow_routing.md:
    - ERRORED labels (triage/backport/rebase_errored) block retry → exclude
    - FAILED labels (backport/rebase_failed) may auto-retry → include (don't exclude)

    This prevents missing pending siblings when there are >50 total candidates.
    """
    jql = build_rebase_siblings_jql("RHEL-100", "python3.12", "rhel-9.8")

    # Triage decisions (non-retriable)
    assert '"ymir_triaged_not_affected"' in jql
    assert '"ymir_triaged_already_fixed"' in jql
    assert '"ymir_triaged_backport"' in jql
    assert '"ymir_triaged_rebuild"' in jql
    assert '"ymir_triaged_rebase"' in jql
    assert '"ymir_triaged_deferred_rebase"' in jql
    assert '"ymir_triaged_deferred_backport"' in jql
    assert '"ymir_triaged_deferred_rebuild"' in jql
    assert '"ymir_triaged_postponed"' in jql

    # Completion labels (non-retriable)
    assert '"ymir_backported"' in jql
    assert '"ymir_rebased"' in jql
    assert '"ymir_rebuilt"' in jql

    # ERRORED labels (block retry, must exclude)
    assert '"ymir_triage_errored"' in jql
    assert '"ymir_backport_errored"' in jql
    assert '"ymir_rebase_errored"' in jql
    assert '"ymir_rebuild_errored"' in jql

    # FAILED labels (may auto-retry, must NOT exclude)
    assert '"ymir_backport_failed"' not in jql
    assert '"ymir_rebase_failed"' not in jql
    assert '"ymir_rebuild_failed"' not in jql

    # ymir_rebase_sibling must NOT be excluded - it's a queueing state, not a terminal state
    # Excluding it would break check_and_queue_primary_if_ready() which needs to find
    # queued-but-not-started siblings
    assert '"ymir_rebase_sibling"' not in jql


@pytest.mark.asyncio
async def test_queue_siblings_skips_already_fixed_issue_after_jira_search(monkeypatch):
    """The label check must protect against stale Jira search results."""

    async def fake_run_tool(name, **kwargs):
        if name == "search_jira_issues":
            return [{"key": "RHEL-200", "fields": {"summary": "Already fixed"}}]
        if name == "check_cve_triage_eligibility":
            return {"is_cve": True, "eligibility": "immediately", "reason": "Ready"}
        raise AssertionError(f"Unexpected tool: {name}")

    monkeypatch.setattr("ymir.agents.rebase_consolidation.run_tool", fake_run_tool)
    get_metadata = AsyncMock(return_value=([JiraLabels.TRIAGED_ALREADY_FIXED.value], None))
    monkeypatch.setattr("ymir.agents.rebase_consolidation.tasks.get_jira_issue_metadata", get_metadata)

    count = await queue_siblings_for_triage(
        primary_issue="RHEL-100",
        rebase_data=RebaseData(
            package="libtiff", version="4.0.9", jira_issue="RHEL-100", fix_version="rhel-8.10"
        ),
        available_tools=[],
        dry_run=True,
    )

    assert count == 0
    get_metadata.assert_awaited_once_with("RHEL-200", raise_on_error=True)


class TestSiblingCommentExtraction:
    """Tests for extracting and matching sibling references from Jira comments."""

    def test_extract_from_adf_inline_card(self):
        """Test extraction from ADF JSON with inlineCard (MCP gateway format)."""
        adf_body = {
            "type": "doc",
            "version": 1,
            "content": [
                {
                    "type": "paragraph",
                    "content": [
                        {"type": "text", "text": "Queued for triage as potential sibling of "},
                        {
                            "type": "inlineCard",
                            "attrs": {
                                "url": "https://redhat.atlassian.net/browse/RHEL-234905#icft=RHEL-234905"
                            },
                        },
                    ],
                }
            ],
        }

        result = extract_text_from_adf(adf_body)

        # Should extract URL from inlineCard
        assert "https://redhat.atlassian.net/browse/RHEL-234905" in result
        # Should contain the issue key
        assert "RHEL-234905" in result
        # Should contain the phrase
        assert "Queued for triage as potential sibling of" in result

    def test_extract_from_html_smartlink(self):
        """Test extraction from HTML with smartlink tags (alternative MCP format)."""
        html_body = (
            "Queued for triage as potential sibling of "
            '<custom data-type="smartlink" data-id="id-0">'
            "https://redhat.atlassian.net/browse/RHEL-234905#icft=RHEL-234905"
            "</custom>"
        )

        result = extract_text_from_adf(html_body)

        # Should extract issue key from smartlink URL
        assert "RHEL-234905" in result
        # Should contain the phrase
        assert "Queued for triage as potential sibling of" in result

    def test_sibling_comment_matching_with_inline_card(self):
        """Test that sibling comment check works with ADF inlineCard format."""
        primary_issue = "RHEL-234905"
        comment_body = {
            "type": "doc",
            "version": 1,
            "content": [
                {
                    "type": "paragraph",
                    "content": [
                        {"type": "text", "text": "Queued for triage as potential sibling of "},
                        {
                            "type": "inlineCard",
                            "attrs": {"url": f"https://redhat.atlassian.net/browse/{primary_issue}"},
                        },
                    ],
                }
            ],
        }

        extracted = extract_text_from_adf(comment_body)

        # This is the check pattern used in find_triaged_rebase_siblings
        has_phrase = "Queued for triage as potential sibling of" in extracted
        has_issue_key = primary_issue in extracted

        assert has_phrase, "Should find sibling phrase in extracted text"
        assert has_issue_key, "Should find primary issue key in extracted text"
        assert has_phrase and has_issue_key, "Both conditions should be true for valid sibling reference"

    def test_sibling_comment_matching_with_wrong_primary(self):
        """Test that sibling comment check fails when issue key doesn't match."""
        primary_issue = "RHEL-234905"
        wrong_issue = "RHEL-999999"
        comment_body = {
            "type": "doc",
            "version": 1,
            "content": [
                {
                    "type": "paragraph",
                    "content": [
                        {"type": "text", "text": "Queued for triage as potential sibling of "},
                        {
                            "type": "inlineCard",
                            "attrs": {"url": f"https://redhat.atlassian.net/browse/{wrong_issue}"},
                        },
                    ],
                }
            ],
        }

        extracted = extract_text_from_adf(comment_body)

        has_phrase = "Queued for triage as potential sibling of" in extracted
        has_issue_key = primary_issue in extracted

        assert has_phrase, "Should find sibling phrase"
        assert not has_issue_key, "Should NOT find wrong issue key"
        assert not (has_phrase and has_issue_key), "Should fail the combined check"

    def test_sibling_comment_matching_with_plain_text(self):
        """Test that sibling comment check works with plain text (fallback)."""
        primary_issue = "RHEL-234905"
        plain_text = f"Queued for triage as potential sibling of {primary_issue}"

        extracted = extract_text_from_adf(plain_text)

        has_phrase = "Queued for triage as potential sibling of" in extracted
        has_issue_key = primary_issue in extracted

        assert has_phrase and has_issue_key, "Should work with plain text format"

    def test_extract_multiple_inline_cards(self):
        """Test extraction handles multiple inlineCard nodes correctly."""
        adf_body = {
            "type": "doc",
            "version": 1,
            "content": [
                {
                    "type": "paragraph",
                    "content": [
                        {"type": "text", "text": "See "},
                        {"type": "inlineCard", "attrs": {"url": "https://example.com/browse/RHEL-100"}},
                        {"type": "text", "text": " and "},
                        {"type": "inlineCard", "attrs": {"url": "https://example.com/browse/RHEL-200"}},
                    ],
                }
            ],
        }

        result = extract_text_from_adf(adf_body)

        # Should extract both URLs
        assert "RHEL-100" in result
        assert "RHEL-200" in result
        assert "See" in result
        assert "and" in result


class TestTerminalLabels:
    """Behavioral tests for terminal label handling in sibling consolidation.

    These tests verify that the production code actually excludes all terminal states,
    preventing bugs like RHEL-248139 where primaries got stuck waiting for siblings
    that had already finished with ymir_backported or ymir_backport_errored.
    """

    def test_jql_excludes_all_triage_decision_labels(self):
        """JQL must exclude all triage decision labels to avoid re-queueing decided siblings."""
        jql = build_rebase_siblings_jql("RHEL-100", "postgresql", "rhel-9.8")

        # Verify each triage decision label appears in the JQL exclusion
        for label in [
            JiraLabels.TRIAGED_REBASE.value,
            JiraLabels.TRIAGED_BACKPORT.value,
            JiraLabels.TRIAGED_REBUILD.value,
            JiraLabels.TRIAGED_NOT_AFFECTED.value,
            JiraLabels.TRIAGED_POSTPONED.value,
            JiraLabels.TRIAGED.value,  # Open-ended-analysis
            JiraLabels.NEEDS_ATTENTION.value,  # Clarification-needed
        ]:
            assert f'"{label}"' in jql, f"JQL must exclude {label} but it's missing from: {jql}"

    def test_jql_excludes_all_completion_labels(self):
        """JQL must exclude completion labels or primaries wait forever for completed siblings.

        Regression test for RHEL-248139 where ymir_backported was not excluded.
        """
        jql = build_rebase_siblings_jql("RHEL-100", "postgresql", "rhel-9.8")

        # These were the missing labels that caused RHEL-248139
        for label in [
            JiraLabels.BACKPORTED.value,
            JiraLabels.REBASED.value,
            JiraLabels.REBUILT.value,
        ]:
            assert f'"{label}"' in jql, f"JQL must exclude {label} but it's missing from: {jql}"

    def test_jql_excludes_errored_labels(self):
        """JQL must exclude ERRORED labels which block retry.

        Per jira_label_workflow_routing.md: ERRORED labels (triage/backport/rebase_errored)
        block retry and need human attention, so they're terminal for sibling queueing.
        """
        jql = build_rebase_siblings_jql("RHEL-100", "postgresql", "rhel-9.8")

        # ERRORED labels block retry → must exclude
        for label in [
            JiraLabels.TRIAGE_ERRORED.value,
            JiraLabels.BACKPORT_ERRORED.value,
            JiraLabels.REBASE_ERRORED.value,
            JiraLabels.REBUILD_ERRORED.value,
        ]:
            assert f'"{label}"' in jql, (
                f"JQL must exclude {label} (blocks retry) but it's missing from: {jql}"
            )

    def test_jql_includes_failed_labels(self):
        """JQL must NOT exclude FAILED labels which may auto-retry.

        Per jira_label_workflow_routing.md: FAILED labels (backport/rebase_failed)
        "May auto-retry", so excluding them breaks the retry mechanism where a new
        sibling triggers re-queueing of failed issues.
        """
        jql = build_rebase_siblings_jql("RHEL-100", "postgresql", "rhel-9.8")

        # FAILED labels may auto-retry → must NOT exclude
        for label in [
            JiraLabels.BACKPORT_FAILED.value,
            JiraLabels.REBASE_FAILED.value,
            JiraLabels.REBUILD_FAILED.value,
        ]:
            assert f'"{label}"' not in jql, (
                f"JQL must NOT exclude {label} (may auto-retry) but it's excluded in: {jql}"
            )

    def test_jql_does_not_exclude_sibling_marker(self):
        """JQL must NOT exclude ymir_rebase_sibling - it's a queueing state, not terminal.

        Regression test: check_and_queue_primary_if_ready() needs to find queued siblings
        that haven't started triage yet (have ymir_rebase_sibling label). If we excluded
        this label, the primary would be released early while siblings are still pending.

        queue_siblings_for_triage() handles the re-queueing check in its defensive filter.
        """
        jql = build_rebase_siblings_jql("RHEL-100", "postgresql", "rhel-9.8")

        assert f'"{JiraLabels.REBASE_SIBLING.value}"' not in jql, (
            f"JQL must NOT exclude {JiraLabels.REBASE_SIBLING.value} (queueing state, not terminal)"
        )

    def test_jql_exclusion_applies_before_50_result_limit(self):
        """Terminal labels must be excluded in JQL, not post-query, to avoid missing pending siblings.

        If there are 60 siblings where 40 have terminal labels and 20 are pending:
        - Correct: JQL excludes 40 terminal, returns 20 pending
        - Bug: JQL returns first 50 (35 terminal + 15 pending), post-filter → miss 5 pending

        This test verifies the exclusion is in the JQL string (server-side filtering).
        """
        jql = build_rebase_siblings_jql("RHEL-100", "postgresql", "rhel-9.8")

        # Critical: the exclusion MUST be in the JQL query string itself
        assert "labels not in" in jql, "JQL must have 'labels not in' clause for server-side filtering"

        # Spot-check a few terminal labels to ensure they're in the JQL, not filtered post-query
        critical_labels = [
            JiraLabels.BACKPORTED.value,  # Caused RHEL-248139
            JiraLabels.BACKPORT_ERRORED.value,  # ERRORED blocks retry, must exclude
            JiraLabels.TRIAGE_ERRORED.value,  # ERRORED blocks retry, must exclude
        ]
        for label in critical_labels:
            assert f'"{label}"' in jql, (
                f"Critical terminal label {label} must be in JQL for server-side filtering"
            )

        # FAILED labels must NOT be in JQL (they're retriable)
        retriable_labels = [
            JiraLabels.BACKPORT_FAILED.value,
            JiraLabels.REBASE_FAILED.value,
        ]
        for label in retriable_labels:
            assert f'"{label}"' not in jql, f"Retriable label {label} must NOT be excluded in JQL"

    def test_jql_excludes_triaged_already_fixed_label(self):
        """Verify that TRIAGED_ALREADY_FIXED label is excluded in pending sibling JQL.

        Regression test: TRIAGED_ALREADY_FIXED must be in the terminal labels list
        that gets excluded when querying for pending siblings. This prevents re-queuing
        siblings that have already been triaged as already-fixed.
        """
        # Verify the label constant exists and has expected value
        assert JiraLabels.TRIAGED_ALREADY_FIXED.value == "ymir_triaged_already_fixed"

        # Verify JQL excludes this label
        jql = build_rebase_siblings_jql("RHEL-100", "python3.12", "rhel-9.8")
        assert f'"{JiraLabels.TRIAGED_ALREADY_FIXED.value}"' in jql, (
            "JQL must exclude TRIAGED_ALREADY_FIXED in the labels not in clause"
        )

    def test_queued_sibling_blocks_primary(self):
        """Regression: Queued siblings with ymir_rebase_sibling must be found as pending.

        Before fix: build_rebase_siblings_jql() excluded ymir_rebase_sibling, then
        check_and_queue_primary_if_ready() added AND labels = "ymir_rebase_sibling",
        resulting in zero matches. Primary was released while queued siblings were pending.

        After fix: ymir_rebase_sibling is NOT excluded in JQL, so the pending query
        correctly finds queued-but-not-started siblings.
        """

        # Simulate the pending-sibling query in check_and_queue_primary_if_ready()
        jql = build_rebase_siblings_jql("RHEL-100", "postgresql", "rhel-9.8")

        # The query should be able to find siblings with ymir_rebase_sibling
        # This is the key fix: if ymir_rebase_sibling were excluded from JQL,
        # then check_and_queue_primary_if_ready() adding:
        #   AND (labels = "ymir_rebase_sibling" OR labels = "ymir_triage_in_progress")
        # would return zero results (contradictory query: exclude X AND require X)

        # The key assertion: ymir_rebase_sibling must NOT appear in the exclusion list
        assert '"ymir_rebase_sibling"' not in jql, (
            "ymir_rebase_sibling in exclusion list would make pending query contradictory"
        )


@pytest.mark.asyncio
async def test_find_triaged_rebase_siblings_no_unbound_error_on_jira_failure():
    """Regression: primary_details must be initialised before try/except.

    When get_jira_details fails, the except block logs 'proceeding anyway'.
    The code then checks ``if downstream_component is None and primary_details:``.
    Without ``primary_details = None`` before try, this raises UnboundLocalError.
    """
    rebase_data = RebaseData(
        package="postgis",
        version="3.5.2",
        jira_issue="RHEL-250764",
        fix_version="rhel-9.8.z",
    )

    # Simulate get_jira_details failure (MCP gateway down, network error, etc.)
    flexmock(rebase_consolidation).should_receive("run_tool").and_raise(Exception("MCP Gateway unreachable"))

    # Should NOT raise UnboundLocalError — should return empty results
    result, summary = await find_triaged_rebase_siblings(
        jira_issue="RHEL-250764",
        rebase_data=rebase_data,
        available_tools=[],
        downstream_component=None,
    )
    assert result == []
    assert summary == ""


@pytest.mark.asyncio
async def test_find_triaged_rebase_siblings_requires_exact_primary_key(monkeypatch):
    from ymir.agents import rebase_consolidation
    from ymir.common.models import RebaseData

    async def run_tool(name, **kwargs):
        if name == "search_jira_issues":
            return [{"key": "RHEL-300"}]
        if kwargs["issue_key"] == "RHEL-300":
            return {
                "fields": {
                    "comment": {"comments": [{"body": "Queued for triage as potential sibling of RHEL-2001"}]}
                }
            }
        return {"fields": {}}

    monkeypatch.setattr(rebase_consolidation, "run_tool", run_tool)
    siblings, _ = await find_triaged_rebase_siblings(
        jira_issue="RHEL-200",
        rebase_data=RebaseData(
            jira_issue="RHEL-200", package="bash", version="5.3", fix_version="rhel-10.3.z"
        ),
        available_tools=[],
    )
    assert siblings == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "labels", "expected"),
    [
        ("Closed", [], True),
        ("New", [JiraLabels.REBASED.value], True),
        ("New", [JiraLabels.TRIAGED_DEFERRED_REBASE.value], True),
        # A primary that stopped without producing a rebase will never collect
        # its siblings either.
        ("New", [JiraLabels.TRIAGE_ERRORED.value], True),
        ("New", [JiraLabels.TRIAGED.value], True),
        ("New", [JiraLabels.TRIAGED_BACKPORT.value], True),
        ("New", [JiraLabels.TRIAGED_REBUILD.value], True),
        # A primary triaged as already-fixed is finished: it will not pick the
        # sibling up, so the link to it is stale.
        ("New", [JiraLabels.TRIAGED_ALREADY_FIXED.value], True),
        ("New", [JiraLabels.WAITING_FOR_SIBLINGS.value], False),
    ],
)
async def test_sibling_link_is_stale_follows_primary_state(monkeypatch, status, labels, expected):
    async def run_tool(name, **kwargs):
        assert name == "get_jira_details"
        assert kwargs["issue_key"] == "RHEL-100"
        return {"fields": {"status": {"name": status}, "labels": labels}}

    monkeypatch.setattr(rebase_consolidation, "run_tool", run_tool)
    assert await is_sibling_link_stale("RHEL-100", []) is expected


@pytest.mark.asyncio
async def test_sibling_link_is_stale_propagates_lookup_errors(monkeypatch):
    """The caller decides whether an unreadable primary defers or fails the run."""

    async def run_tool(*_args, **_kwargs):
        raise Exception("MCP Gateway unreachable")

    monkeypatch.setattr(rebase_consolidation, "run_tool", run_tool)
    with pytest.raises(Exception, match="MCP Gateway unreachable"):
        await is_sibling_link_stale("RHEL-100", [])


@pytest.mark.asyncio
async def test_primary_requeue_preserves_triage_only_intent(monkeypatch):
    """A waiting primary re-queued by its last sibling must keep its own intent.

    Siblings inherit ``user_triggered`` from the run that queued them, so without
    reading the primary's labels the re-triage would silently drop a
    per-issue triage-only request and start the fix.
    """
    pushed = []

    async def run_tool(name, **kwargs):
        if name == "search_jira_issues":
            # An unrelated in-progress issue must neither block nor shadow the
            # primary's labels (the pending-sibling scan reuses local names).
            return [
                {
                    "key": "RHEL-300",
                    "fields": {
                        "labels": [JiraLabels.TRIAGE_IN_PROGRESS.value],
                        "comment": {"comments": []},
                    },
                }
            ]
        if kwargs["issue_key"] == "RHEL-200":
            return {
                "fields": {
                    "comment": {"comments": [{"body": "Queued for triage as potential sibling of RHEL-100"}]}
                }
            }
        return {
            "fields": {
                "labels": [
                    JiraLabels.WAITING_FOR_SIBLINGS.value,
                    JiraLabels.TRIAGE_ONLY.value,
                ],
                "components": [{"name": "bash"}],
                "fixVersions": [{"name": "rhel-10.3.z"}],
            }
        }

    async def record(*_args, **_kwargs):
        return None

    class FakeRedis:
        async def lpush(self, queue, payload):
            pushed.append((queue, payload))

    @asynccontextmanager
    async def fake_redis_client(_url):
        yield FakeRedis()

    async def fake_fix_await(value):
        return await value

    monkeypatch.setenv("REDIS_URL", "redis://localhost")
    monkeypatch.setattr(rebase_consolidation, "run_tool", run_tool)
    monkeypatch.setattr(rebase_consolidation.tasks, "set_jira_labels", record)
    monkeypatch.setattr(rebase_consolidation.tasks, "comment_in_jira", record)
    monkeypatch.setattr(rebase_consolidation, "redis_client", fake_redis_client)
    monkeypatch.setattr(rebase_consolidation, "fix_await", fake_fix_await)

    await check_and_queue_primary_if_ready(
        sibling_issue="RHEL-200", available_tools=[], dry_run=False, user_triggered=True
    )

    assert len(pushed) == 1
    queue, payload = pushed[0]
    assert queue == RedisQueues.TRIAGE_QUEUE.value
    assert json.loads(payload)["triage_only"] is True


@pytest.mark.asyncio
async def test_queued_sibling_keeps_its_triage_only_marker(monkeypatch):
    """A sibling queued by a user-triggered primary keeps its own triage-only intent.

    The queued task inherits ``user_triggered`` from the primary, which on its own
    selects full processing and deletes the persisted marker.
    """
    pushed = []

    async def run_tool(name, **kwargs):
        if name == "search_jira_issues":
            return [{"key": "RHEL-400", "fields": {"labels": []}}]
        if name == "check_cve_triage_eligibility":
            return {"is_cve": True, "eligibility": "immediately", "reason": "tracked"}
        raise AssertionError(f"unexpected tool {name}")

    async def get_metadata(_issue_key, *, raise_on_error=False):
        return [JiraLabels.TRIAGE_ONLY.value], None

    async def record(*_args, **_kwargs):
        return None

    class FakeRedis:
        async def lpush(self, queue, payload):
            pushed.append((queue, payload))

    @asynccontextmanager
    async def fake_redis_client(_url):
        yield FakeRedis()

    async def fake_fix_await(value):
        return await value

    monkeypatch.setenv("REDIS_URL", "redis://localhost")
    monkeypatch.setattr(rebase_consolidation, "run_tool", run_tool)
    monkeypatch.setattr(rebase_consolidation.tasks, "get_jira_issue_metadata", get_metadata)
    monkeypatch.setattr(rebase_consolidation.tasks, "set_jira_labels", record)
    monkeypatch.setattr(rebase_consolidation.tasks, "comment_in_jira", record)
    monkeypatch.setattr(rebase_consolidation, "redis_client", fake_redis_client)
    monkeypatch.setattr(rebase_consolidation, "fix_await", fake_fix_await)

    queued = await rebase_consolidation.queue_siblings_for_triage(
        primary_issue="RHEL-100",
        rebase_data=RebaseData(
            package="bash", version="5.2", jira_issue="RHEL-100", fix_version="rhel-10.3.z"
        ),
        available_tools=[],
        user_triggered=True,
    )

    assert queued == 1
    queue, payload = pushed[0]
    assert queue == RedisQueues.TRIAGE_QUEUE_TODO.value
    task = json.loads(payload)
    assert task["triage_only"] is True
    assert task["user_triggered"] is True


@pytest.mark.asyncio
async def test_queued_sibling_loses_stale_waiting_label(monkeypatch):
    """A candidate marked as a sibling must drop its own waiting marker.

    A leftover ``ymir_rebase_waiting_for_siblings`` on the candidate (e.g. from a
    run where it briefly acted as a primary) otherwise defers its terminal label
    forever: the sibling finishes triage, strips its in-progress/sibling labels,
    writes nothing terminal, and the primary re-queues it in an endless loop.
    """
    pushed = []
    label_writes = []

    async def run_tool(name, **kwargs):
        if name == "search_jira_issues":
            return [{"key": "RHEL-400", "fields": {"labels": []}}]
        if name == "check_cve_triage_eligibility":
            return {"is_cve": True, "eligibility": "immediately", "reason": "tracked"}
        raise AssertionError(f"unexpected tool {name}")

    async def get_metadata(_issue_key, *, raise_on_error=False):
        return [JiraLabels.WAITING_FOR_SIBLINGS.value], None

    async def record(*args, **kwargs):
        if kwargs.get("jira_issue"):
            label_writes.append(kwargs)
        return

    class FakeRedis:
        async def lpush(self, queue, payload):
            pushed.append((queue, payload))

    @asynccontextmanager
    async def fake_redis_client(_url):
        yield FakeRedis()

    async def fake_fix_await(value):
        return await value

    monkeypatch.setenv("REDIS_URL", "redis://localhost")
    monkeypatch.setattr(rebase_consolidation, "run_tool", run_tool)
    monkeypatch.setattr(rebase_consolidation.tasks, "get_jira_issue_metadata", get_metadata)
    monkeypatch.setattr(rebase_consolidation.tasks, "set_jira_labels", record)
    monkeypatch.setattr(rebase_consolidation.tasks, "comment_in_jira", record)
    monkeypatch.setattr(rebase_consolidation, "redis_client", fake_redis_client)
    monkeypatch.setattr(rebase_consolidation, "fix_await", fake_fix_await)

    queued = await rebase_consolidation.queue_siblings_for_triage(
        primary_issue="RHEL-100",
        rebase_data=RebaseData(
            package="bash", version="5.2", jira_issue="RHEL-100", fix_version="rhel-10.3.z"
        ),
        available_tools=[],
        user_triggered=False,
    )

    assert queued == 1
    sibling_marks = [
        write for write in label_writes if JiraLabels.REBASE_SIBLING.value in write.get("labels_to_add", [])
    ]
    assert sibling_marks, "sibling marker label was never written"
    # The stale waiting marker was removed by the shared clear_stale_waiting_marker.
    removals = [
        write
        for write in label_writes
        if write.get("labels_to_remove") == [JiraLabels.WAITING_FOR_SIBLINGS.value]
        and not write.get("labels_to_add")
    ]
    assert removals, "stale waiting marker was never removed"


@pytest.mark.asyncio
async def test_active_waiting_group_is_not_queued_as_sibling(monkeypatch):
    """A candidate whose own sibling group is active keeps its waiting marker.

    Clearing the marker or queueing the candidate under a new primary would
    strand its original group, so the candidate is left to its own
    consolidation.
    """
    pushed = []
    label_writes = []

    async def run_tool(name, **kwargs):
        if name == "search_jira_issues":
            if 'labels = "ymir_rebase_sibling"' in kwargs["jql"]:
                # The candidate's own group still has a queued sibling.
                return [{"key": "RHEL-500", "fields": {"labels": [JiraLabels.REBASE_SIBLING.value]}}]
            return [{"key": "RHEL-400", "fields": {"labels": []}}]
        if name == "check_cve_triage_eligibility":
            return {"is_cve": True, "eligibility": "immediately", "reason": "tracked"}
        raise AssertionError(f"unexpected tool {name}")

    async def get_metadata(_issue_key, *, raise_on_error=False):
        return [JiraLabels.WAITING_FOR_SIBLINGS.value], None

    async def record(*args, **kwargs):
        if kwargs.get("jira_issue"):
            label_writes.append(kwargs)
        return

    class FakeRedis:
        async def lpush(self, queue, payload):
            pushed.append((queue, payload))

    @asynccontextmanager
    async def fake_redis_client(_url):
        yield FakeRedis()

    async def fake_fix_await(value):
        return await value

    monkeypatch.setenv("REDIS_URL", "redis://localhost")
    monkeypatch.setattr(rebase_consolidation, "run_tool", run_tool)
    monkeypatch.setattr(rebase_consolidation.tasks, "get_jira_issue_metadata", get_metadata)
    monkeypatch.setattr(rebase_consolidation.tasks, "set_jira_labels", record)
    monkeypatch.setattr(rebase_consolidation.tasks, "comment_in_jira", record)
    monkeypatch.setattr(rebase_consolidation, "redis_client", fake_redis_client)
    monkeypatch.setattr(rebase_consolidation, "fix_await", fake_fix_await)

    queued = await rebase_consolidation.queue_siblings_for_triage(
        primary_issue="RHEL-100",
        rebase_data=RebaseData(
            package="bash", version="5.2", jira_issue="RHEL-100", fix_version="rhel-10.3.z"
        ),
        available_tools=[],
        user_triggered=False,
    )

    assert queued == 0
    assert pushed == []
    assert not [
        write for write in label_writes if JiraLabels.REBASE_SIBLING.value in write.get("labels_to_add", [])
    ]


@pytest.mark.asyncio
async def test_reappeared_active_marker_rolls_back_sibling_queueing(monkeypatch):
    """A waiting marker added after the metadata read must not nest the candidate.

    Queueing the candidate as another primary's sibling while its own group is
    active would defer its terminal label forever, so the sibling marker is
    rolled back, no marker comment is posted, and nothing is enqueued.
    """
    pushed = []
    label_writes = []
    comments = []
    metadata_reads = []

    async def run_tool(name, **kwargs):
        if name == "search_jira_issues":
            if 'labels = "ymir_rebase_sibling"' in kwargs["jql"]:
                return [{"key": "RHEL-500", "fields": {"labels": [JiraLabels.REBASE_SIBLING.value]}}]
            return [{"key": "RHEL-400", "fields": {"labels": []}}]
        if name == "check_cve_triage_eligibility":
            return {"is_cve": True, "eligibility": "immediately", "reason": "tracked"}
        raise AssertionError(f"unexpected tool {name}")

    async def get_metadata(_issue_key, *, raise_on_error=False):
        metadata_reads.append(raise_on_error)
        if len(metadata_reads) == 1:
            return [], None  # no waiting marker in the pre-write snapshot
        # A concurrent run added an active marker between the read and the write.
        return [JiraLabels.WAITING_FOR_SIBLINGS.value], None

    async def record(*args, **kwargs):
        if kwargs.get("jira_issue"):
            if "comment_text" in kwargs:
                comments.append(kwargs)
            else:
                label_writes.append(kwargs)
        return

    class FakeRedis:
        async def lpush(self, queue, payload):
            pushed.append((queue, payload))

    @asynccontextmanager
    async def fake_redis_client(_url):
        yield FakeRedis()

    async def fake_fix_await(value):
        return await value

    monkeypatch.setenv("REDIS_URL", "redis://localhost")
    monkeypatch.setattr(rebase_consolidation, "run_tool", run_tool)
    monkeypatch.setattr(rebase_consolidation.tasks, "get_jira_issue_metadata", get_metadata)
    monkeypatch.setattr(rebase_consolidation.tasks, "set_jira_labels", record)
    monkeypatch.setattr(rebase_consolidation.tasks, "comment_in_jira", record)
    monkeypatch.setattr(rebase_consolidation, "redis_client", fake_redis_client)
    monkeypatch.setattr(rebase_consolidation, "fix_await", fake_fix_await)

    queued = await rebase_consolidation.queue_siblings_for_triage(
        primary_issue="RHEL-100",
        rebase_data=RebaseData(
            package="bash", version="5.2", jira_issue="RHEL-100", fix_version="rhel-10.3.z"
        ),
        available_tools=[],
        user_triggered=False,
    )

    assert queued == 0
    assert pushed == []
    # No sibling relationship comment was posted on the candidate.
    assert not [comment for comment in comments if comment.get("jira_issue") == "RHEL-400"]
    # The sibling marker was rolled back.
    rollbacks = [
        write
        for write in label_writes
        if write.get("jira_issue") == "RHEL-400"
        and JiraLabels.REBASE_SIBLING.value in write.get("labels_to_remove", [])
    ]
    assert rollbacks


@pytest.mark.asyncio
async def test_sibling_marker_write_failure_fails_the_run(monkeypatch):
    """A failing sibling-marker write must retry the triage, not skip silently.

    Skipping would let the primary rebase without the sibling and split a
    shared rebase.
    """
    pushed = []

    async def run_tool(name, **kwargs):
        if name == "search_jira_issues":
            return [{"key": "RHEL-400", "fields": {"labels": []}}]
        if name == "check_cve_triage_eligibility":
            return {"is_cve": True, "eligibility": "immediately", "reason": "tracked"}
        raise AssertionError(f"unexpected tool {name}")

    async def get_metadata(_issue_key, *, raise_on_error=False):
        return [], None

    async def failing_set_jira_labels(*_args, **_kwargs):
        raise RuntimeError("Jira unavailable")

    class FakeRedis:
        async def lpush(self, queue, payload):
            pushed.append((queue, payload))

    @asynccontextmanager
    async def fake_redis_client(_url):
        yield FakeRedis()

    async def fake_fix_await(value):
        return await value

    monkeypatch.setenv("REDIS_URL", "redis://localhost")
    monkeypatch.setattr(rebase_consolidation, "run_tool", run_tool)
    monkeypatch.setattr(rebase_consolidation.tasks, "get_jira_issue_metadata", get_metadata)
    monkeypatch.setattr(rebase_consolidation.tasks, "set_jira_labels", failing_set_jira_labels)
    monkeypatch.setattr(rebase_consolidation, "redis_client", fake_redis_client)
    monkeypatch.setattr(rebase_consolidation, "fix_await", fake_fix_await)

    with pytest.raises(rebase_consolidation.SiblingLabelsUnreadableError):
        await rebase_consolidation.queue_siblings_for_triage(
            primary_issue="RHEL-100",
            rebase_data=RebaseData(
                package="bash", version="5.2", jira_issue="RHEL-100", fix_version="rhel-10.3.z"
            ),
            available_tools=[],
            user_triggered=False,
        )

    assert pushed == []


@pytest.mark.asyncio
async def test_waiting_marker_readded_after_write_is_cleaned_up(monkeypatch):
    """A waiting marker added after the metadata read is removed post-write.

    The combined sibling-marker write only clears markers visible in the
    earlier snapshot, so the resulting labels are verified and a marker that
    reappeared (and is still stale) is cleaned up separately.
    """
    pushed = []
    label_writes = []
    metadata_reads = []

    async def run_tool(name, **kwargs):
        if name == "search_jira_issues":
            return [{"key": "RHEL-400", "fields": {"labels": []}}]
        if name == "check_cve_triage_eligibility":
            return {"is_cve": True, "eligibility": "immediately", "reason": "tracked"}
        raise AssertionError(f"unexpected tool {name}")

    async def get_metadata(_issue_key, *, raise_on_error=False):
        metadata_reads.append(raise_on_error)
        if len(metadata_reads) == 1:
            return [], None  # no waiting marker in the pre-write snapshot
        # A concurrent run added the marker between the read and the write.
        return [JiraLabels.WAITING_FOR_SIBLINGS.value], None

    async def record(*args, **kwargs):
        if kwargs.get("jira_issue"):
            label_writes.append(kwargs)
        return

    class FakeRedis:
        async def lpush(self, queue, payload):
            pushed.append((queue, payload))

    @asynccontextmanager
    async def fake_redis_client(_url):
        yield FakeRedis()

    async def fake_fix_await(value):
        return await value

    monkeypatch.setenv("REDIS_URL", "redis://localhost")
    monkeypatch.setattr(rebase_consolidation, "run_tool", run_tool)
    monkeypatch.setattr(rebase_consolidation.tasks, "get_jira_issue_metadata", get_metadata)
    monkeypatch.setattr(rebase_consolidation.tasks, "set_jira_labels", record)
    monkeypatch.setattr(rebase_consolidation.tasks, "comment_in_jira", record)
    monkeypatch.setattr(rebase_consolidation, "redis_client", fake_redis_client)
    monkeypatch.setattr(rebase_consolidation, "fix_await", fake_fix_await)

    queued = await rebase_consolidation.queue_siblings_for_triage(
        primary_issue="RHEL-100",
        rebase_data=RebaseData(
            package="bash", version="5.2", jira_issue="RHEL-100", fix_version="rhel-10.3.z"
        ),
        available_tools=[],
        user_triggered=False,
    )

    assert queued == 1
    marker_writes = [
        write for write in label_writes if JiraLabels.REBASE_SIBLING.value in write.get("labels_to_add", [])
    ]
    assert marker_writes
    # The marker was not in the snapshot, so the sibling-marker write did not clear it.
    assert all(not write.get("labels_to_remove") for write in marker_writes)
    # The post-write verification removed the reappeared stale marker.
    cleanup_writes = [
        write
        for write in label_writes
        if write.get("labels_to_remove") == [JiraLabels.WAITING_FOR_SIBLINGS.value]
        and not write.get("labels_to_add")
    ]
    assert cleanup_writes


@pytest.mark.asyncio
async def test_unreadable_sibling_labels_retry_instead_of_splitting_the_rebase(monkeypatch):
    """A sibling whose labels cannot be read must fail the discovery.

    Skipping it would let the primary rebase alone and split a shared rebase, so
    the run retries and discovers the sibling on the next attempt.
    """
    pushed = []
    read_kwargs = []

    async def run_tool(name, **kwargs):
        if name == "search_jira_issues":
            return [{"key": "RHEL-500", "fields": {"labels": []}}]
        if name == "check_cve_triage_eligibility":
            return {"is_cve": True, "eligibility": "immediately", "reason": "tracked"}
        raise AssertionError(f"unexpected tool {name}")

    async def get_metadata(_issue_key, **kwargs):
        read_kwargs.append(kwargs)
        raise RuntimeError("Jira unavailable")

    class FakeRedis:
        async def lpush(self, queue, payload):
            pushed.append((queue, payload))

    @asynccontextmanager
    async def fake_redis_client(_url):
        yield FakeRedis()

    async def fake_fix_await(value):
        return await value

    monkeypatch.setenv("REDIS_URL", "redis://localhost")
    monkeypatch.setattr(rebase_consolidation, "run_tool", run_tool)
    monkeypatch.setattr(rebase_consolidation.tasks, "get_jira_issue_metadata", get_metadata)
    monkeypatch.setattr(rebase_consolidation, "redis_client", fake_redis_client)
    monkeypatch.setattr(rebase_consolidation, "fix_await", fake_fix_await)

    with pytest.raises(rebase_consolidation.SiblingLabelsUnreadableError):
        await rebase_consolidation.queue_siblings_for_triage(
            primary_issue="RHEL-100",
            rebase_data=RebaseData(
                package="bash", version="5.2", jira_issue="RHEL-100", fix_version="rhel-10.3.z"
            ),
            available_tools=[],
            user_triggered=True,
        )

    assert pushed == []
    assert read_kwargs == [{"raise_on_error": True}]


def test_rebase_cluster_lock_key_mirrors_sibling_cluster_identity():
    """The lock key must separate clusters exactly like the sibling JQL does."""
    # Y-stream and Z-stream spellings of one release lock the same cluster,
    # because the sibling discovery JQL matches both variants.
    assert rebase_consolidation.rebase_cluster_lock_key("bash", "rhel-10.3") == "bash:rhel-10.3"
    assert rebase_consolidation.rebase_cluster_lock_key("bash", "rhel-10.3.z") == "bash:rhel-10.3"
    # Unparsable versions fall back to the raw spelling on both sides.
    assert rebase_consolidation.rebase_cluster_lock_key("bash", "future") == "bash:future"
    # Modular streams lock independently of each other.
    assert (
        rebase_consolidation.rebase_cluster_lock_key("postgis", "rhel-10.3.z", "postgresql:16/postgis")
        == "postgresql:16/postgis/postgis:rhel-10.3"
    )
    assert (
        rebase_consolidation.rebase_cluster_lock_key("postgis", "rhel-10.3", "postgresql:12/postgis")
        == "postgresql:12/postgis/postgis:rhel-10.3"
    )
