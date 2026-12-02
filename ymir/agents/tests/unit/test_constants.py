import pytest

from ymir.agents import constants
from ymir.agents.constants import MrDescription, mr_description_footer, trace_viewer_issue_url


def test_trace_viewer_issue_url_uses_configured_viewer(monkeypatch):
    monkeypatch.setenv("TRACE_VIEWER_URL", "https://trace.example/")

    assert trace_viewer_issue_url("RHEL/1") == ("https://trace.example/#/issues/RHEL%2F1")


def test_trace_viewer_issue_url_returns_none_without_configuration(monkeypatch):
    monkeypatch.delenv("TRACE_VIEWER_URL", raising=False)

    assert trace_viewer_issue_url("RHEL-1") is None


def test_trace_viewer_issue_url_returns_none_for_empty_configuration(monkeypatch):
    monkeypatch.setenv("TRACE_VIEWER_URL", "")

    assert trace_viewer_issue_url("RHEL-1") is None


def test_mr_footer_links_to_all_issue_traces(monkeypatch):
    monkeypatch.setenv("TRACE_VIEWER_URL", "https://trace.example/")

    footer = mr_description_footer("bash", "RHEL/1")

    assert footer == (
        "## Execution traces\n\n"
        "- [View all traces for RHEL/1](https://trace.example/#/issues/RHEL%2F1)\n\n"
        + mr_description_footer("bash")
    )


def test_mr_footer_deduplicates_issues_in_order(monkeypatch):
    monkeypatch.setenv("TRACE_VIEWER_URL", "https://trace.example")

    footer = mr_description_footer("bash", ["RHEL-2", "", "RHEL-1", "RHEL-2"])

    assert footer.startswith(
        "## Execution traces\n\n"
        "- [View all traces for RHEL-2](https://trace.example/#/issues/RHEL-2)\n"
        "- [View all traces for RHEL-1](https://trace.example/#/issues/RHEL-1)\n\n---\n"
    )
    assert footer.count("View all traces for RHEL-2") == 1


@pytest.mark.parametrize("issues", [None, "", [], [""]])
def test_mr_footer_omits_traces_without_issues(monkeypatch, issues):
    monkeypatch.setenv("TRACE_VIEWER_URL", "https://trace.example")

    assert mr_description_footer("bash", issues) == mr_description_footer("bash")
    assert "Execution traces" not in mr_description_footer("bash", issues)


@pytest.mark.parametrize("viewer_url", [None, ""])
def test_mr_footer_omits_traces_without_viewer(monkeypatch, viewer_url):
    if viewer_url is None:
        monkeypatch.delenv("TRACE_VIEWER_URL", raising=False)
    else:
        monkeypatch.setenv("TRACE_VIEWER_URL", viewer_url)

    assert mr_description_footer("bash", "RHEL-1") == mr_description_footer("bash")
    assert "Execution traces" not in mr_description_footer("bash", "RHEL-1")


@pytest.mark.parametrize("viewer_url", ["https://trace.example", "https://trace.example/"])
def test_trace_viewer_run_url_needs_no_issue(monkeypatch, viewer_url):
    monkeypatch.setenv("TRACE_VIEWER_URL", viewer_url)
    trace_id = "a" * 32

    assert constants.trace_viewer_run_url(trace_id) == f"https://trace.example/#/trace/_/{trace_id}"


@pytest.mark.parametrize("viewer_url", [None, ""])
def test_trace_viewer_run_url_without_configuration(monkeypatch, viewer_url):
    if viewer_url is None:
        monkeypatch.delenv("TRACE_VIEWER_URL", raising=False)
    else:
        monkeypatch.setenv("TRACE_VIEWER_URL", viewer_url)

    assert constants.trace_viewer_run_url("a" * 32) is None


def test_mr_footer_places_run_trace_before_standard_footer(monkeypatch):
    monkeypatch.setenv("TRACE_VIEWER_URL", "https://trace.example")
    url = "https://trace.example/#/trace/_/" + "a" * 32

    assert mr_description_footer("bash", trace_url=url) == (
        f"## Execution traces\n\n- [View this run's trace]({url})\n\n" + mr_description_footer("bash")
    )


def test_mr_description_parse_strips_footer_and_extracts_resolved_issues():
    body = (
        "Rebuild for RHEL-1 mentions RHEL-2 in prose.\n"
        "Dependency issue: RHEL-9\n"
        "### Resolved Jira Issues\n\n"
        "- [RHEL-2](https://redhat.atlassian.net/browse/RHEL-2)\n"
        "- [RHEL-1](https://redhat.atlassian.net/browse/RHEL-1)"
    )
    raw = body + "\n\n" + mr_description_footer("bash", "RHEL-1")

    description = MrDescription.parse(raw)

    assert description.body == body
    # Only linked keys count as resolved; prose mentions and the plain
    # dependency-issue line are ignored.
    assert description.issues == ["RHEL-2", "RHEL-1"]


def test_mr_description_parse_handles_empty_and_footerless_text():
    assert MrDescription.parse("").body == ""
    assert MrDescription.parse("").issues == []
    assert MrDescription.parse(None).body == ""  # type: ignore[arg-type]
    assert MrDescription.parse("just a body").body == "just a body"


def test_mr_description_extend_appends_sections_and_unions_issues():
    description = MrDescription.parse(
        "First rebuild for RHEL-1.\n\n"
        "Jira: [RHEL-1](https://redhat.atlassian.net/browse/RHEL-1)\n\n"
        + mr_description_footer("bash", "RHEL-1")
    )

    description.extend("Second rebuild for RHEL-2.", ["RHEL-2", "RHEL-1"])

    assert description.body == (
        "First rebuild for RHEL-1.\n\n"
        "Jira: [RHEL-1](https://redhat.atlassian.net/browse/RHEL-1)\n\n"
        "---\n\nSecond rebuild for RHEL-2."
    )
    assert description.issues == ["RHEL-1", "RHEL-2"]


def test_mr_description_extend_skips_blank_additions():
    description = MrDescription(body="body", issues=["RHEL-1"])

    description.extend("   \n", ["RHEL-2"])

    assert description.body == "body"
    assert description.issues == ["RHEL-1", "RHEL-2"]


def test_mr_description_render_round_trips_through_parse(monkeypatch):
    monkeypatch.delenv("TRACE_VIEWER_URL", raising=False)
    description = MrDescription.parse(
        "First rebuild for RHEL-1.\n\n"
        "Jira: [RHEL-1](https://redhat.atlassian.net/browse/RHEL-1)\n\n"
        + mr_description_footer("bash", "RHEL-1")
    )
    description.extend(
        "Second rebuild for RHEL-2.\n\n"
        "### Resolved Jira Issues\n\n- [RHEL-2](https://redhat.atlassian.net/browse/RHEL-2)",
        ["RHEL-2"],
    )

    rendered = description.render("bash")

    expected = (
        "First rebuild for RHEL-1.\n\n"
        "Jira: [RHEL-1](https://redhat.atlassian.net/browse/RHEL-1)\n\n"
        "---\n\nSecond rebuild for RHEL-2.\n\n"
        "### Resolved Jira Issues\n\n- [RHEL-2](https://redhat.atlassian.net/browse/RHEL-2)\n\n"
        + mr_description_footer("bash", ["RHEL-1", "RHEL-2"])
    )
    assert rendered == expected
    # The rendered description parses back to the same state.
    reparsed = MrDescription.parse(rendered)
    assert reparsed.body == description.body
    assert reparsed.issues == description.issues


@pytest.mark.parametrize(
    "issues",
    [["RHEL-1"], ["RHEL-1", "RHEL-2", "RHEL-1"]],
    ids=["single-issue-form", "resolved-list-form"],
)
def test_mr_description_parse_reads_what_format_jira_links_emits(issues):
    """Contract test: the parser must read exactly what the emitter writes.

    If format_jira_links_for_mr or JIRA_BROWSE_URL changes shape, this fails
    instead of MrDescription.parse silently returning no issues.
    """
    from ymir.agents.constants import MrDescription, format_jira_links_for_mr

    section = format_jira_links_for_mr(list(dict.fromkeys(issues)))

    assert MrDescription.parse(section).issues == list(dict.fromkeys(issues))


def test_mr_description_parse_ignores_foreign_and_mismatched_links():
    """Links to other trackers, or text/URL key mismatches, are not resolved issues."""
    from ymir.agents.constants import MrDescription

    description = (
        "[RHEL-1](https://evil.example/other/RHEL-1)\n"
        "[RHEL-2](https://issues.redhat.com/browse/RHEL-9)\n"
        "### Resolved Jira Issues\n\n"
        "- [RHEL-3](https://issues.redhat.com/browse/RHEL-3)\n"
        "- [RHEL-1](https://issues.redhat.com/browse/RHEL-9)\n"
    )

    # RHEL-1 appears in the section but its link points elsewhere (path
    # mismatch) so only the well-formed RHEL-3 entry counts.
    assert MrDescription.parse(description).issues == ["RHEL-3"]
