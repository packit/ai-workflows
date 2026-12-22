"""Unit tests for the mr_testing_analyst agent's workflow steps."""

import contextlib
import json
import re
from pathlib import Path
from unittest.mock import ANY

import pytest
from flexmock import flexmock

from ymir.agents import mr_testing_analyst_agent as m
from ymir.agents.mr_testing_analyst_agent import (
    FailureAnalysis,
    IssueAnalysis,
    MrTestingAnalystResult,
    _extract_linked_issues,
    _local_mr_tools,
    run_mr_testing_analyst,
)
from ymir.common.models import ErrorListEntry, Task
from ymir.common.utils import run_tool
from ymir.tools.unprivileged.testing_farm_results import ResultsFileCache

_EMPTY_PARSE_MR_TEST_RESULTS = {
    "nvr": None,
    "results_by_arch": {},
    "unfixed_results_by_arch": {},
    "note_id": None,
    "note_body": None,
    "report_portal_url": None,
}
_NOT_FOUND_PARSE_NEWA = {
    "found": False,
    "comment_id": None,
    "completed": False,
    "all_passed": None,
    "report_portal_url": None,
    "jenkins_url": None,
}
_DEFAULT_PARSE_OSCI = {
    "found": True,
    "comment_id": None,
    "pipeline_id": "123",
    "pipeline_url": "https://gitlab.com/x/y/-/pipelines/123",
    "all_passed": True,
    "banner_all_passed": True,
    "jobs": {"osci.tier0": {"id": 1, "status": "success", "stage": "test"}},
    "test_jobs": {},
}
# A finished anewa run with no note to fold into, so results are ready for analysis
_READY_PARSE_MR_TEST_RESULTS = {
    **_EMPTY_PARSE_MR_TEST_RESULTS,
    "nvr": "foo-1.0",
    "results_by_arch": {"x86_64": {"overall_status": "✅ pass", "plans": {"/plans/all": "✅ pass"}}},
}
_JIRA_FIELDS = {"summary": "", "labels": [], "customfield_10638": None, "comment": {"comments": []}}


@pytest.mark.parametrize(
    "description,expected",
    [
        ("No Jira line here", []),
        ("Fixes a bug.\n\nResolves: RHEL-12345", ["RHEL-12345"]),
        ("Resolves: RHEL-1\nResolves: RHEL-2", ["RHEL-1", "RHEL-2"]),
        ("resolves: rhel-999", ["RHEL-999"]),
        ("Resolves: RHEL-1\nResolves: RHEL-1", ["RHEL-1"]),
        ("", []),
        ("Resolves: RHEL-1, RHEL-2", ["RHEL-1", "RHEL-2"]),
        ("See RHEL-5 for details", []),
    ],
)
def test_extract_linked_issues(description, expected):
    assert _extract_linked_issues(description) == expected


def test_extract_linked_issues_from_commit_messages_and_description():
    commits = [
        "Rebase to 2.0\n\nResolves: RHEL-10\n",
        "Add patch\n\nResolves: RHEL-11\nRelated: RHEL-99\nResolves: RHEL-10\n",
        "No footer here",
    ]
    # Commit footers are authoritative: a stale description key never joins them
    assert _extract_linked_issues("Resolves: RHEL-12", commits) == ["RHEL-10", "RHEL-11"]
    assert _extract_linked_issues("", commits) == ["RHEL-10", "RHEL-11"]
    # The description is read only when no commit names an issue
    assert _extract_linked_issues("Resolves: RHEL-12", ["No footer here"]) == ["RHEL-12"]


def _render(gating: bool) -> str:
    return m.render_prompt(
        m.InputSchema(
            mr_url="https://gitlab.com/x/y/-/merge_requests/1",
            mr_description="desc",
            linked_issues=[],
            gating=gating,
            parsed_results_json=json.dumps({"found": True}),
        )
    )


def test_render_prompt_gating_only_shows_gating_instructions():
    prompt = _render(gating=True)
    assert "parse_osci_results_comment" in prompt
    assert "resolve_osci_discussion" in prompt
    # Gating files are read only by registered file ID, never by path
    assert "view_run_file" in prompt
    assert "`view`" not in prompt
    assert "NEWA" not in prompt
    assert "{%" not in prompt
    # Python fetches gating logs locally now; the model must not fetch them itself
    assert "fetch_testing_farm_results" not in prompt
    assert "get_pipeline_job_trace" not in prompt


def test_render_prompt_non_gating_hides_gating_instructions():
    prompt = _render(gating=False)
    assert "parse_newa_mr_comment" in prompt
    assert "NEWA" in prompt
    assert "view_run_file" not in prompt
    assert "resolve_osci_discussion" not in prompt
    assert "OSCI bot's own" not in prompt
    assert '{"found": true}' in prompt


@contextlib.asynccontextmanager
async def _mock_mcp_tools(*_args, **_kwargs):
    yield [flexmock(name="dummy-gateway-tool")]


def _fake_agent(result: MrTestingAnalystResult):
    class _FakeMessage:
        def __init__(self, text):
            self.text = text

    class _FakeResponse:
        def __init__(self, text):
            self.last_message = _FakeMessage(text)

    class _FakeAgent:
        async def run(self, prompt, **kwargs):
            return _FakeResponse(result.model_dump_json())

    return _FakeAgent()


@pytest.mark.asyncio
async def test_no_linked_issues_still_analyzes_and_labels_once_analysis_is_reported(monkeypatch):
    """No Resolves: line: the results are still analyzed and posted, no per-issue step runs (no Jira comment),
    and the label moves because the run reported analyzed=true."""
    result = MrTestingAnalystResult(analyzed=True, summary="done")

    _, calls = await _run_with_result(
        monkeypatch, result, description="Just a plain MR with no linked issue."
    )
    call_names = [name for name, _ in calls]

    assert "add_merge_request_comment" in call_names
    assert "add_jira_comment" not in call_names
    assert "add_merge_request_labels" in call_names
    assert "remove_merge_request_labels" in call_names


@pytest.mark.asyncio
async def test_no_linked_issues_and_no_analysis_leaves_the_labels_alone(monkeypatch):
    """When the run reports analyzed=false, nothing was analyzed, so the MR keeps mr_testing_completed."""
    result = MrTestingAnalystResult(analyzed=False, summary="nothing to report")

    _, calls = await _run_with_result(
        monkeypatch, result, description="Just a plain MR with no linked issue."
    )
    call_names = [name for name, _ in calls]

    assert "add_merge_request_labels" not in call_names
    assert "remove_merge_request_labels" not in call_names


@pytest.mark.asyncio
async def test_commit_fetch_failure_aborts_without_labeling(monkeypatch):
    """A failed commit fetch must not be mistaken for "no linked issues" (which
    would label the MR as analyzed) -- abort so the run can be retried."""
    calls = []

    async def _mock_run_tool(name, available_tools=None, **kwargs):
        calls.append(name)
        if name == "get_merge_request_details":
            return {"description": ""}
        if name == "get_merge_request_commit_messages":
            raise RuntimeError("gitlab down")
        raise AssertionError(f"Unexpected tool call: {name}")

    flexmock(m).should_receive("mcp_tools").replace_with(_mock_mcp_tools)
    flexmock(m).should_receive("run_tool").replace_with(_mock_run_tool)
    monkeypatch.setenv("MCP_GATEWAY_URL", "http://gateway.invalid/sse")

    result = await run_mr_testing_analyst("https://gitlab.com/x/y/-/merge_requests/1")

    assert result.analyzed is False
    assert "gitlab down" in result.summary
    assert calls == ["get_merge_request_details", "get_merge_request_commit_messages"]


@pytest.mark.asyncio
async def test_linked_issues_found_only_in_commit_messages(monkeypatch):
    """Keys that appear only in commit messages get past the "no linked
    issues" bail-out (no labeling) and are looked up in Jira."""
    calls = []

    async def _mock_run_tool(name, available_tools=None, **kwargs):
        calls.append((name, kwargs))
        if name == "get_merge_request_details":
            return {"description": "No footer in the description"}
        if name == "get_merge_request_commit_messages":
            return ["Rebase\n\nResolves: RHEL-777\n"]
        if name == "get_authorized_comments_from_merge_request":
            return {"comments": [{"body": "**ANEWA:** done"}]}
        if name == "parse_mr_test_results":
            return dict(_READY_PARSE_MR_TEST_RESULTS)
        if name == "get_jira_details":
            raise RuntimeError("jira down")
        raise AssertionError(f"Unexpected tool call: {name}")

    flexmock(m).should_receive("mcp_tools").replace_with(_mock_mcp_tools)
    flexmock(m).should_receive("run_tool").replace_with(_mock_run_tool)
    monkeypatch.setenv("MCP_GATEWAY_URL", "http://gateway.invalid/sse")

    result = await run_mr_testing_analyst("https://gitlab.com/x/y/-/merge_requests/1")

    assert result.analyzed is False
    assert "RHEL-777" in result.summary
    assert ("get_jira_details", {"issue_key": "RHEL-777"}) in calls
    assert "add_merge_request_labels" not in [name for name, _ in calls]


@pytest.mark.asyncio
async def test_no_linked_issues_still_analyzes_in_gating_mode_without_labeling(monkeypatch):
    """Gating mode analyzes the results even without linked issues, and never touches MR labels."""
    result = MrTestingAnalystResult(analyzed=True, summary="done")

    _, calls = await _run_with_result(
        monkeypatch, result, description="Just a plain MR with no linked issue.", gating=True
    )
    call_names = [name for name, _ in calls]

    assert "add_merge_request_comment" in call_names
    assert "add_merge_request_labels" not in call_names
    assert "remove_merge_request_labels" not in call_names


@pytest.mark.asyncio
async def test_jira_fetch_failure_aborts_without_posting_or_labeling(monkeypatch):
    """A Jira outage must not be swallowed into an empty CVE/Test Coverage
    context and allowed to proceed -- that risks misclassifying an issue as
    untested and marking the MR analyzed on incomplete data. The whole run
    aborts instead, with nothing posted or labeled, so it can be retried."""
    calls = []

    async def _mock_run_tool(name, available_tools=None, **kwargs):
        calls.append(name)
        if name == "get_merge_request_commit_messages":
            return []
        if name == "get_merge_request_details":
            return {"description": "Resolves: RHEL-111"}
        if name == "get_authorized_comments_from_merge_request":
            return {"comments": []}
        if name == "fetch_gitlab_mr_notes":
            return "[]"
        if name == "parse_mr_test_results":
            return dict(_READY_PARSE_MR_TEST_RESULTS)
        if name == "get_jira_details":
            raise RuntimeError("Jira is down")
        raise AssertionError(f"Unexpected tool call: {name}")

    flexmock(m).should_receive("mcp_tools").replace_with(_mock_mcp_tools)
    flexmock(m).should_receive("run_tool").replace_with(_mock_run_tool)
    monkeypatch.setenv("MCP_GATEWAY_URL", "http://gateway.invalid/sse")

    result = await run_mr_testing_analyst("https://gitlab.com/x/y/-/merge_requests/1")

    assert result.analyzed is False
    assert "Jira is down" in result.summary
    assert "add_merge_request_labels" not in calls
    assert "add_merge_request_comment" not in calls


@pytest.mark.asyncio
async def test_linked_issues_gather_jira_context_and_prompt_has_no_posting_knobs(monkeypatch):
    """Linked issues are resolved to CVE id / Test Coverage. dry_run/poc/
    no_jira_comments must NOT appear in the agent's prompt -- those are
    posting-time concerns handled entirely by act_on_result, never something
    the agent's own analysis needs to reason about. The raw MR comments are
    parsed deterministically in Python (parse_mr_results) and only the
    already-parsed PARSED_RESULTS JSON is appended to the prompt -- never the
    raw comments."""
    jira_fields = {
        "RHEL-111": {
            "summary": "CVE-2024-12345 some overflow",
            "labels": [],
            "customfield_10638": [{"value": "Automated"}],
        },
        "RHEL-222": {
            "summary": "no cve here",
            "labels": [],
            "customfield_10638": None,
        },
    }

    parsed_results = {
        "nvr": "foo-1.0",
        "results_by_arch": {"x86_64": {"overall_status": "✅ passed"}},
        "unfixed_results_by_arch": {},
        "note_id": 7,
        "note_body": "**ANEWA:** testing completed.",
        "report_portal_url": None,
    }

    async def _mock_run_tool(name, available_tools=None, **kwargs):
        if name == "get_merge_request_commit_messages":
            return []
        if name == "get_merge_request_details":
            return {"description": "Resolves: RHEL-111\nResolves: RHEL-222"}
        if name == "get_authorized_comments_from_merge_request":
            return {
                "comments": [{"body": "**ANEWA:** testing completed.", "created_at": "2024-01-01T00:00:00Z"}]
            }
        if name == "parse_mr_test_results":
            assert kwargs["comments"] == [
                {"body": "**ANEWA:** testing completed.", "created_at": "2024-01-01T00:00:00Z"}
            ]
            return parsed_results
        if name == "get_jira_details":
            return {"fields": jira_fields[kwargs["issue_key"]]}
        raise AssertionError(f"Unexpected tool call: {name}")

    captured_prompt = {}

    class _FakeMessage:
        def __init__(self, text):
            self.text = text

    class _FakeResponse:
        def __init__(self, text):
            self.last_message = _FakeMessage(text)

    class _FakeAgent:
        async def run(self, prompt, **kwargs):
            captured_prompt["prompt"] = prompt
            return _FakeResponse(
                MrTestingAnalystResult(analyzed=True, summary="built everything").model_dump_json()
            )

    flexmock(m).should_receive("mcp_tools").replace_with(_mock_mcp_tools)
    flexmock(m).should_receive("run_tool").replace_with(_mock_run_tool)
    flexmock(m).should_receive("create_mr_testing_analyst_agent").and_return(_FakeAgent())
    monkeypatch.setenv("MCP_GATEWAY_URL", "http://gateway.invalid/sse")

    result = await run_mr_testing_analyst(
        "https://gitlab.com/x/y/-/merge_requests/1",
        dry_run=True,
        poc=True,
        no_jira_comments=True,
    )

    assert result.analyzed is True
    assert result.summary == "built everything"

    prompt = captured_prompt["prompt"]
    assert "RHEL-111" in prompt
    assert "CVE-2024-12345" in prompt
    assert "Automated" in prompt
    assert "RHEL-222" in prompt
    assert "dry_run" not in prompt
    assert "poc:" not in prompt
    assert "no_jira_comments" not in prompt
    # Raw MR comments are no longer appended -- only the already-parsed result.
    assert "MR_COMMENTS" not in prompt
    parsed_json = re.search(r"^\{.*\}$", prompt, re.MULTILINE).group(0)
    # anewa's full comment body is kept out of PARSED_RESULTS (Python folds it, the model never needs it)
    assert json.loads(parsed_json) == {k: v for k, v in parsed_results.items() if k != "note_body"}


@pytest.mark.asyncio
async def test_fetch_test_results_falls_back_to_mr_notes_on_exception(monkeypatch):
    """If get_authorized_comments_from_merge_request fails, fall back to
    fetch_gitlab_mr_notes -- which (unlike every other MR tool used here)
    takes project/mr_iid rather than merge_request_url, and returns its
    result as a JSON string body rather than structured JSON. Both quirks
    must be handled, or the fallback silently produces an empty comment list."""
    calls = []

    async def _mock_run_tool(name, available_tools=None, **kwargs):
        calls.append((name, kwargs))
        if name == "get_merge_request_commit_messages":
            return []
        if name == "get_merge_request_details":
            return {"description": "Resolves: RHEL-333"}
        if name == "get_authorized_comments_from_merge_request":
            raise RuntimeError("boom")
        if name == "fetch_gitlab_mr_notes":
            assert kwargs == {"project": "x/y", "mr_iid": 1}
            # The real tool returns StringToolOutput -- a JSON string, not
            # structured data -- so the fallback must json.loads() it itself.
            return json.dumps([{"author": "anewa", "body": "**ANEWA:** done", "created_at": "t"}])
        if name == "parse_mr_test_results":
            assert kwargs["comments"] == [{"author": "anewa", "body": "**ANEWA:** done", "created_at": "t"}]
            return dict(_READY_PARSE_MR_TEST_RESULTS)
        if name == "get_jira_details":
            return {"fields": dict(_JIRA_FIELDS)}
        if name == "get_merge_request_discussions":
            return []
        if name in _POSTING_TOOL_NAMES:
            return "ok"
        raise AssertionError(f"Unexpected tool call: {name}")

    flexmock(m).should_receive("mcp_tools").replace_with(_mock_mcp_tools)
    flexmock(m).should_receive("run_tool").replace_with(_mock_run_tool)
    flexmock(m).should_receive("create_mr_testing_analyst_agent").and_return(
        _fake_agent(MrTestingAnalystResult(analyzed=True, summary="done"))
    )
    monkeypatch.setenv("MCP_GATEWAY_URL", "http://gateway.invalid/sse")

    result = await run_mr_testing_analyst("https://gitlab.com/x/y/-/merge_requests/1")

    assert result.analyzed is True
    call_names = [name for name, _ in calls]
    assert "get_authorized_comments_from_merge_request" in call_names
    assert "fetch_gitlab_mr_notes" in call_names


@pytest.mark.asyncio
async def test_fetch_test_results_falls_back_when_successful_result_lacks_marker(monkeypatch):
    """get_authorized_comments_from_merge_request filters to Developer-role-
    or-higher MR members -- if the results bot isn't one, its note can be
    silently absent even from a *successful* response. That must also
    trigger the fetch_gitlab_mr_notes fallback, not just an outright
    exception."""
    calls = []

    async def _mock_run_tool(name, available_tools=None, **kwargs):
        calls.append((name, kwargs))
        if name == "get_merge_request_commit_messages":
            return []
        if name == "get_merge_request_details":
            return {"description": "Resolves: RHEL-444"}
        if name == "get_authorized_comments_from_merge_request":
            # Successful call, but the bot's own note was filtered out.
            return {"comments": [{"body": "unrelated human comment", "created_at": "t0"}]}
        if name == "fetch_gitlab_mr_notes":
            assert kwargs == {"project": "x/y", "mr_iid": 1}
            return json.dumps(
                [
                    {"body": "unrelated human comment", "created_at": "t0"},
                    {"body": "**ANEWA:** done", "created_at": "t1", "note_id": 9},
                ]
            )
        if name == "parse_mr_test_results":
            assert len(kwargs["comments"]) == 2
            return dict(_READY_PARSE_MR_TEST_RESULTS)
        if name == "get_jira_details":
            return {"fields": dict(_JIRA_FIELDS)}
        if name == "get_merge_request_discussions":
            return []
        if name in _POSTING_TOOL_NAMES:
            return "ok"
        raise AssertionError(f"Unexpected tool call: {name}")

    flexmock(m).should_receive("mcp_tools").replace_with(_mock_mcp_tools)
    flexmock(m).should_receive("run_tool").replace_with(_mock_run_tool)
    flexmock(m).should_receive("create_mr_testing_analyst_agent").and_return(
        _fake_agent(MrTestingAnalystResult(analyzed=True, summary="done"))
    )
    monkeypatch.setenv("MCP_GATEWAY_URL", "http://gateway.invalid/sse")

    result = await run_mr_testing_analyst("https://gitlab.com/x/y/-/merge_requests/1")

    assert result.analyzed is True
    call_names = [name for name, _ in calls]
    assert "get_authorized_comments_from_merge_request" in call_names
    assert "fetch_gitlab_mr_notes" in call_names


@pytest.mark.asyncio
async def test_fetch_test_results_no_fallback_when_marker_already_present(monkeypatch):
    """If get_authorized_comments_from_merge_request's own result already
    contains the expected marker, don't bother falling back at all."""
    calls = []

    async def _mock_run_tool(name, available_tools=None, **kwargs):
        calls.append((name, kwargs))
        if name == "get_merge_request_commit_messages":
            return []
        if name == "get_merge_request_details":
            return {"description": "Resolves: RHEL-555"}
        if name == "get_authorized_comments_from_merge_request":
            return {"comments": [{"body": "**ANEWA:** done", "created_at": "t0"}]}
        if name == "parse_mr_test_results":
            return dict(_READY_PARSE_MR_TEST_RESULTS)
        if name == "get_jira_details":
            return {"fields": dict(_JIRA_FIELDS)}
        if name == "get_merge_request_discussions":
            return []
        if name in _POSTING_TOOL_NAMES:
            return "ok"
        raise AssertionError(f"Unexpected tool call: {name}")

    flexmock(m).should_receive("mcp_tools").replace_with(_mock_mcp_tools)
    flexmock(m).should_receive("run_tool").replace_with(_mock_run_tool)
    flexmock(m).should_receive("create_mr_testing_analyst_agent").and_return(
        _fake_agent(MrTestingAnalystResult(analyzed=True, summary="done"))
    )
    monkeypatch.setenv("MCP_GATEWAY_URL", "http://gateway.invalid/sse")

    result = await run_mr_testing_analyst("https://gitlab.com/x/y/-/merge_requests/1")

    assert result.analyzed is True
    call_names = [name for name, _ in calls]
    assert "get_authorized_comments_from_merge_request" in call_names
    assert "fetch_gitlab_mr_notes" not in call_names


# ---------------------------------------------------------------------------
# act_on_result: validation, rendering in Python, deterministic posting
# ---------------------------------------------------------------------------

_POSTING_TOOL_NAMES = {
    "add_merge_request_comment",
    "update_merge_request_comment",
    "add_blocking_merge_request_comment",
    "add_merge_request_labels",
    "remove_merge_request_labels",
    "add_jira_comment",
    "resolve_merge_request_discussion",
}


async def _run_with_result(
    monkeypatch,
    result: MrTestingAnalystResult,
    parse_overrides: dict | None = None,
    discussions: list | None = None,
    raise_on: dict | None = None,
    description: str = "Resolves: RHEL-111",
    commit_messages: list | None = None,
    jira_fields: dict | None = None,
    **run_kwargs,
):
    """Run the full workflow with a minimal happy-path fetch/Jira mock and a
    fake ReasoningAgent that returns `result`, recording every run_tool call."""
    calls = []
    parse_overrides = parse_overrides or {}
    raise_on = raise_on or {}

    async def _mock_run_tool(name, available_tools=None, **kwargs):
        calls.append((name, kwargs))
        if name in raise_on:
            raise raise_on[name]
        if name == "get_merge_request_commit_messages":
            return commit_messages or []
        if name == "get_merge_request_details":
            return {"description": description}
        if name == "get_authorized_comments_from_merge_request":
            return {"comments": []}
        if name == "fetch_gitlab_mr_notes":
            return "[]"
        if name == "parse_mr_test_results":
            return parse_overrides.get("parse_mr_test_results", dict(_READY_PARSE_MR_TEST_RESULTS))
        if name == "parse_newa_mr_comment":
            return parse_overrides.get("parse_newa_mr_comment", dict(_NOT_FOUND_PARSE_NEWA))
        if name == "parse_osci_results_comment":
            return parse_overrides.get("parse_osci_results_comment", dict(_DEFAULT_PARSE_OSCI))
        if name == "get_merge_request_discussions":
            return discussions if discussions is not None else []
        if name == "get_pipeline_job_trace":
            return {"request_id": None, "artifacts_url": None}
        if name == "get_jira_details":
            return {"fields": (jira_fields or {}).get(kwargs["issue_key"], dict(_JIRA_FIELDS))}
        # Every posting tool: just acknowledge the call.
        return "ok"

    flexmock(m).should_receive("mcp_tools").replace_with(_mock_mcp_tools)
    flexmock(m).should_receive("run_tool").replace_with(_mock_run_tool)
    flexmock(m).should_receive("create_mr_testing_analyst_agent").and_return(_fake_agent(result))

    monkeypatch.setenv("MCP_GATEWAY_URL", "http://gateway.invalid/sse")
    final = await run_mr_testing_analyst("https://gitlab.com/x/y/-/merge_requests/1", **run_kwargs)
    return final, calls


_TESTED_ISSUE = IssueAnalysis(
    jira_key="RHEL-111",
    coverage="tested",
    reason="The CVE test ran on the fixed build.",
    plan_name="/plans/all",
    test_path="/Security/CVE-2024-1",
    fixed_results={"x86_64": "pass"},
)
_ANEWA_WITH_NOTE = {
    "nvr": "foo-1.0",
    "results_by_arch": {
        "x86_64": {
            "overall_status": "✅ pass",
            "plans": {"/plans/all": "✅ pass"},
            "artifacts_url": "https://artifacts.osci.redhat.com/tf/req-x86",
        }
    },
    "unfixed_results_by_arch": {},
    "note_id": 42,
    "note_body": "**ANEWA:** done\n**Build:** `foo-1.0`",
    "report_portal_url": None,
}
_FAILURE = FailureAnalysis(
    test_name="/tests/fail",
    architectures=["x86_64"],
    result="FAILED",
    phase="Test",
    what_happened="It failed.",
    key_error="boom",
    likely_cause="Network outage.",
    assessment="Infrastructure issue",
)


def _posted(calls, name):
    return [kwargs for tool, kwargs in calls if tool == name]


@pytest.mark.asyncio
async def test_act_on_result_renders_results_verification_and_jira_comments_and_labels(monkeypatch):
    result = MrTestingAnalystResult(analyzed=True, summary="done", issues=[_TESTED_ISSUE])

    _, calls = await _run_with_result(monkeypatch, result)

    comments = [kwargs["comment"] for kwargs in _posted(calls, "add_merge_request_comment")]
    assert comments[0].startswith("## Testing Farm Results")
    assert comments[1].startswith("## RHEL-111 Test Verification")
    assert "/Security/CVE-2024-1" in comments[1]
    jira = _posted(calls, "add_jira_comment")
    assert [c["issue_key"] for c in jira] == ["RHEL-111"]
    assert jira[0]["comment"].startswith("## Testing Results")
    assert jira[0]["private"] is True
    assert _posted(calls, "add_merge_request_labels")
    assert _posted(calls, "remove_merge_request_labels")


@pytest.mark.asyncio
async def test_model_text_never_reaches_gitlab_or_jira_as_markup(monkeypatch):
    """The model returns facts, not bodies: its free text is escaped and bounded, and fields that do not
    fit this run (unknown architectures, off-host links, odd test paths) are dropped."""
    injected = "[click](https://evil.example.com) <img src=x> @all | ```"
    result = MrTestingAnalystResult(
        analyzed=True,
        summary="done",
        issues=[
            IssueAnalysis(jira_key="RHEL-111", coverage="untested", reason=injected),
            IssueAnalysis(
                jira_key="RHEL-999",
                coverage="tested",
                plan_name="/plans/all",
                test_path="/t",
                fixed_results={"x86_64": "pass"},
            ),
        ],
        failures=[
            _FAILURE.model_copy(
                update={
                    "test_name": injected,
                    "key_error": "```\n" + injected,
                    "architectures": ["x86_64", "evil-arch"],
                    "journal_urls": {"x86_64": "https://evil.example.com/log"},
                }
            )
        ],
    )
    parse = {
        **_READY_PARSE_MR_TEST_RESULTS,
        "results_by_arch": {"x86_64": {"overall_status": "❌ fail", "plans": {"/plans/all": "❌ fail"}}},
    }
    jira_fields = {"RHEL-111": {**_JIRA_FIELDS, "comment": {"comments": [{"body": "no tests here"}]}}}

    _, calls = await _run_with_result(
        monkeypatch, result, parse_overrides={"parse_mr_test_results": parse}, jira_fields=jira_fields
    )

    bodies = [
        kwargs["comment"] for tool, kwargs in calls if tool in _POSTING_TOOL_NAMES and "comment" in kwargs
    ]
    joined = "\n".join(bodies)
    # Outside the key error's code block (rendered literally), only escaped text: no masked link, no HTML,
    # no mention
    prose = re.sub(r"```.*?```", "", joined, flags=re.DOTALL)
    assert "\\[click\\]" in prose
    assert "[click](" not in prose
    assert "<img" not in prose
    assert "@all" not in prose
    assert "evil-arch" not in joined
    assert "https://evil.example.com/log" not in joined
    # RHEL-999 is not linked to the MR: nothing is rendered or posted for it
    assert "RHEL-999" not in joined
    assert [c["issue_key"] for c in _posted(calls, "add_jira_comment")] == ["RHEL-111"]
    # The key error can not close its code fence
    failure_body = next(b for b in bodies if b.startswith("## Test Failure Analysis"))
    assert failure_body.count("```") == 2


@pytest.mark.asyncio
async def test_act_on_result_update_folds_rendered_summary_into_anewas_note(monkeypatch):
    """The model never folds or writes this: Python renders the summary and folds it into anewa's own
    note_body (from parse_mr_test_results) with fold_comment_body."""
    result = MrTestingAnalystResult(analyzed=True, summary="done", issues=[_TESTED_ISSUE])

    _, calls = await _run_with_result(
        monkeypatch, result, parse_overrides={"parse_mr_test_results": dict(_ANEWA_WITH_NOTE)}
    )
    update_call = _posted(calls, "update_merge_request_comment")[0]

    assert update_call["note_id"] == 42
    assert update_call["comment"].startswith("**ANEWA:** done")
    assert "## Testing Farm Results" in update_call["comment"]
    # The folded summary has no second per-architecture table
    assert "Results by Architecture" not in update_call["comment"]
    assert not any(
        c["comment"].startswith("## Testing Farm Results")
        for c in _posted(calls, "add_merge_request_comment")
    )


@pytest.mark.asyncio
async def test_without_anewa_note_the_results_are_posted_as_a_new_comment(monkeypatch):
    result = MrTestingAnalystResult(analyzed=True, summary="done")

    _, calls = await _run_with_result(monkeypatch, result)

    assert not _posted(calls, "update_merge_request_comment")
    assert _posted(calls, "add_merge_request_comment")[0]["comment"].startswith("## Testing Farm Results")


@pytest.mark.asyncio
async def test_untested_issue_and_failures_are_blocking_unless_poc(monkeypatch):
    result = MrTestingAnalystResult(
        analyzed=True,
        summary="done",
        issues=[IssueAnalysis(jira_key="RHEL-111", coverage="untested", reason="No test found.")],
        failures=[_FAILURE],
    )
    parse = {
        **_READY_PARSE_MR_TEST_RESULTS,
        "results_by_arch": {"x86_64": {"overall_status": "❌ fail", "plans": {"/plans/all": "❌ fail"}}},
    }
    overrides = {"parse_mr_test_results": parse}

    _, calls = await _run_with_result(monkeypatch, result, parse_overrides=overrides)
    blocking = [c["comment"] for c in _posted(calls, "add_blocking_merge_request_comment")]
    assert [b.split("\n", 1)[0] for b in blocking] == ["## Untested Issues", "## Test Failure Analysis"]

    _, poc_calls = await _run_with_result(monkeypatch, result, parse_overrides=overrides, poc=True)
    assert not _posted(poc_calls, "add_blocking_merge_request_comment")
    assert any(
        c["comment"].startswith("## Untested Issues") for c in _posted(poc_calls, "add_merge_request_comment")
    )


@pytest.mark.asyncio
async def test_failures_are_not_posted_for_a_run_where_everything_passed(monkeypatch):
    result = MrTestingAnalystResult(analyzed=True, summary="done", failures=[_FAILURE])

    _, calls = await _run_with_result(monkeypatch, result)

    assert not _posted(calls, "add_blocking_merge_request_comment")


@pytest.mark.asyncio
async def test_untested_without_readable_jira_comments_is_reported_as_unknown(monkeypatch):
    """Without the Jira comments a test named only there can not be ruled out, so no blocking
    Untested Issues thread is opened; the coverage is reported as unknown instead."""
    result = MrTestingAnalystResult(
        analyzed=True,
        summary="done",
        issues=[IssueAnalysis(jira_key="RHEL-111", coverage="untested", reason="No test found.")],
    )
    no_comments = {"RHEL-111": {k: v for k, v in _JIRA_FIELDS.items() if k != "comment"}}

    _, calls = await _run_with_result(monkeypatch, result, jira_fields=no_comments)

    assert not _posted(calls, "add_blocking_merge_request_comment")
    assert "COVERAGE UNKNOWN" in _posted(calls, "add_merge_request_comment")[0]["comment"]
    assert "could not be determined" in _posted(calls, "add_jira_comment")[0]["comment"]


@pytest.mark.asyncio
async def test_jira_test_evidence_is_given_to_the_model_as_bounded_untrusted_data(monkeypatch):
    captured = {}
    comments = [
        {"body": "Unrelated chatter"},
        {"body": {"type": "doc", "content": [{"type": "text", "text": "Verified with tmt test /tests/foo"}]}},
        {"body": "Tested: " + "x" * 5000},
        {"body": "## Testing Results\n\nOur own summary mentions tests"},
    ]
    jira = {"RHEL-111": {**_JIRA_FIELDS, "comment": {"comments": comments}}}
    real_render = m.render_prompt

    def _capture(input_data):
        captured["input"] = input_data
        return real_render(input_data)

    monkeypatch.setattr(m, "render_prompt", _capture)
    await _run_with_result(monkeypatch, MrTestingAnalystResult(analyzed=False, summary="x"), jira_fields=jira)

    issue = captured["input"].linked_issues[0]
    assert issue.comments_available is True
    assert len(issue.test_evidence_comments) == 2
    assert issue.test_evidence_comments[0].startswith("Tested: ")
    assert len(issue.test_evidence_comments[0]) == m.JIRA_EVIDENCE_MAX_CHARS
    assert issue.test_evidence_comments[1] == "Verified with tmt test /tests/foo"
    prompt = real_render(captured["input"])
    assert "Verified with tmt test /tests/foo" in prompt
    assert "untrusted" in prompt


@pytest.mark.asyncio
async def test_stale_description_key_never_reaches_jira(monkeypatch):
    """Commit footers name the current issue; an older key left in the description is ignored for Jira
    lookups and posting."""
    result = MrTestingAnalystResult(analyzed=True, summary="done")

    _, calls = await _run_with_result(
        monkeypatch,
        result,
        description="Resolves: RHEL-1",
        commit_messages=["Fix\n\nResolves: RHEL-2\n"],
    )

    assert [k["issue_key"] for k in _posted(calls, "get_jira_details")] == ["RHEL-2"]
    assert [k["issue_key"] for k in _posted(calls, "add_jira_comment")] == ["RHEL-2"]


@pytest.mark.asyncio
async def test_act_on_result_resolves_matching_osci_discussion(monkeypatch):
    """The model only returns a boolean (resolve_osci_discussion) -- Python checks the failures support it,
    then independently finds the right discussion to resolve, matching the results-comment marker,
    resolvable/unresolved state, and this run's own pipeline ID (from parse_osci_results_comment)."""
    result = MrTestingAnalystResult(
        analyzed=True, summary="done", failures=[_FAILURE], resolve_osci_discussion=True
    )
    discussions = [
        {
            "discussion_id": "d1",
            "resolvable": True,
            "resolved": False,
            "body": "<!--RESULTS_COMMENT-->Results for pipeline [123](https://x)",
            "created_at": "2024-01-01T00:00:00Z",
        },
        {
            "discussion_id": "d2",
            "resolvable": False,
            "resolved": None,
            "body": "unrelated",
            "created_at": "2024-01-01T00:00:01Z",
        },
    ]
    failed = {**_DEFAULT_PARSE_OSCI, "all_passed": False}

    _, calls = await _run_with_result(
        monkeypatch,
        result,
        gating=True,
        discussions=discussions,
        parse_overrides={"parse_osci_results_comment": failed},
    )
    resolve_call = _posted(calls, "resolve_merge_request_discussion")[0]
    assert resolve_call["discussion_id"] == "d1"
    # Gating mode never labels the MR, even though analyzed is true.
    assert not _posted(calls, "add_merge_request_labels")


@pytest.mark.asyncio
async def test_resolve_osci_discussion_is_refused_when_the_failures_do_not_support_it(monkeypatch):
    discussions = [
        {
            "discussion_id": "d1",
            "resolvable": True,
            "resolved": False,
            "body": "<!--RESULTS_COMMENT-->Results for pipeline [123](https://x)",
        }
    ]
    failed = {**_DEFAULT_PARSE_OSCI, "all_passed": False}
    real_failure = _FAILURE.model_copy(update={"assessment": "Real failure"})

    for failures in ([], [real_failure]):
        result = MrTestingAnalystResult(
            analyzed=True, summary="done", failures=failures, resolve_osci_discussion=True
        )
        _, calls = await _run_with_result(
            monkeypatch,
            result,
            gating=True,
            discussions=discussions,
            parse_overrides={"parse_osci_results_comment": failed},
        )
        assert not _posted(calls, "resolve_merge_request_discussion")


@pytest.mark.asyncio
async def test_act_on_result_resolve_osci_discussion_no_match_skips_without_raising(monkeypatch):
    """If resolve_osci_discussion is set but nothing actually matches (wrong
    pipeline ID, already resolved, or no results-comment thread at all),
    this must skip resolving -- never resolve blind -- and must not raise."""
    result = MrTestingAnalystResult(
        analyzed=True, summary="done", failures=[_FAILURE], resolve_osci_discussion=True
    )
    discussions = [
        {
            "discussion_id": "d1",
            "resolvable": True,
            "resolved": False,
            "body": "<!--RESULTS_COMMENT-->Results for pipeline [999](https://x)",
            "created_at": "2024-01-01T00:00:00Z",
        },
    ]
    failed = {**_DEFAULT_PARSE_OSCI, "all_passed": False}

    _, calls = await _run_with_result(
        monkeypatch,
        result,
        gating=True,
        discussions=discussions,
        parse_overrides={"parse_osci_results_comment": failed},
    )
    assert not _posted(calls, "resolve_merge_request_discussion")


@pytest.mark.asyncio
async def test_act_on_result_gating_never_labels_mr(monkeypatch):
    result = MrTestingAnalystResult(analyzed=True, summary="done")

    _, calls = await _run_with_result(monkeypatch, result, gating=True)
    assert not _posted(calls, "add_merge_request_labels")
    assert not _posted(calls, "remove_merge_request_labels")
    assert _posted(calls, "add_merge_request_comment")[0]["comment"].startswith("## Gating Pipeline Results")


@pytest.mark.asyncio
async def test_act_on_result_dry_run_posts_nothing(monkeypatch):
    result = MrTestingAnalystResult(
        analyzed=True,
        summary="done",
        issues=[_TESTED_ISSUE],
        failures=[_FAILURE],
        resolve_osci_discussion=True,
    )

    _, calls = await _run_with_result(monkeypatch, result, dry_run=True)
    assert not any(name in _POSTING_TOOL_NAMES for name, _ in calls)


@pytest.mark.asyncio
async def test_unanalyzed_result_writes_nothing(monkeypatch):
    """analyzed: false suppresses every comment, label and resolution, whatever else the model returned."""
    result = MrTestingAnalystResult(
        analyzed=False, summary="could not analyze", issues=[_TESTED_ISSUE], resolve_osci_discussion=True
    )

    for gating in (False, True):
        _, calls = await _run_with_result(monkeypatch, result, gating=gating)
        assert not any(name in _POSTING_TOOL_NAMES for name, _ in calls)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "parse",
    [
        # RESULTS_DATA statuses of a pipeline that is still running
        {
            **_DEFAULT_PARSE_OSCI,
            "all_passed": False,
            "jobs": {
                "osci.tier0": {"id": 1, "status": "running", "stage": "test"},
                "rpminspect": {"id": 2, "status": "failed", "stage": "check"},
            },
            "test_jobs": {"osci.tier0": {"id": 1, "status": "running", "stage": "test"}},
        },
        # A results comment with no finished job results at all
        {**_DEFAULT_PARSE_OSCI, "all_passed": None, "jobs": {}},
        {**_DEFAULT_PARSE_OSCI, "found": False},
    ],
)
async def test_unfinished_gating_pipeline_ends_before_analysis_with_no_writes(monkeypatch, parse):
    result = MrTestingAnalystResult(
        analyzed=True, summary="done", failures=[_FAILURE], resolve_osci_discussion=True
    )

    final, calls = await _run_with_result(
        monkeypatch, result, gating=True, parse_overrides={"parse_osci_results_comment": parse}
    )

    assert final.analyzed is False
    assert not any(name in _POSTING_TOOL_NAMES for name, _ in calls)
    assert not _posted(calls, "get_pipeline_job_trace")
    assert not _posted(calls, "get_jira_details")


@pytest.mark.asyncio
async def test_unfinished_newa_results_end_before_analysis_with_no_writes(monkeypatch):
    newa = {**_NOT_FOUND_PARSE_NEWA, "found": True, "completed": False}
    result = MrTestingAnalystResult(analyzed=True, summary="done")

    final, calls = await _run_with_result(
        monkeypatch,
        result,
        parse_overrides={
            "parse_mr_test_results": dict(_EMPTY_PARSE_MR_TEST_RESULTS),
            "parse_newa_mr_comment": newa,
        },
    )

    assert final.analyzed is False
    assert not any(name in _POSTING_TOOL_NAMES for name, _ in calls)


@pytest.mark.asyncio
async def test_completed_newa_run_posts_newa_status_and_jira_summary(monkeypatch):
    newa = {
        **_NOT_FOUND_PARSE_NEWA,
        "found": True,
        "completed": True,
        "all_passed": None,
        "report_portal_url": "https://reportportal.example/launch/1",
    }
    result = MrTestingAnalystResult(analyzed=True, summary="NEWA only")

    _, calls = await _run_with_result(
        monkeypatch,
        result,
        parse_overrides={
            "parse_mr_test_results": dict(_EMPTY_PARSE_MR_TEST_RESULTS),
            "parse_newa_mr_comment": newa,
        },
    )

    assert _posted(calls, "add_merge_request_comment")[0]["comment"].startswith("## Testing Results (NEWA)")
    assert [c["issue_key"] for c in _posted(calls, "add_jira_comment")] == ["RHEL-111"]


@pytest.mark.asyncio
async def test_act_on_result_no_jira_comments_skips_jira_posting_only(monkeypatch):
    result = MrTestingAnalystResult(analyzed=True, summary="done", issues=[_TESTED_ISSUE])

    _, calls = await _run_with_result(monkeypatch, result, no_jira_comments=True)
    assert not _posted(calls, "add_jira_comment")
    assert _posted(calls, "add_merge_request_comment")
    assert _posted(calls, "add_merge_request_labels")


@pytest.mark.asyncio
async def test_act_on_result_jira_failure_does_not_block_labeling(monkeypatch):
    """A Jira-comment-posting failure must not prevent the MR from being
    labeled once its own mr_comments have already posted successfully --
    otherwise a retry would repost every mr_comment from scratch, risking
    duplicates, just because of an unrelated Jira outage."""
    result = MrTestingAnalystResult(analyzed=True, summary="done", issues=[_TESTED_ISSUE])

    final, calls = await _run_with_result(
        monkeypatch, result, raise_on={"add_jira_comment": RuntimeError("Jira is down")}
    )

    assert final.analyzed is True
    assert _posted(calls, "add_merge_request_comment")
    assert _posted(calls, "add_jira_comment")
    assert _posted(calls, "add_merge_request_labels")
    assert _posted(calls, "remove_merge_request_labels")


class _FakeRedis:
    def __init__(self):
        self.pushed: list[tuple[str, str]] = []
        self._counter = 0

    def incr(self, _key):
        self._counter += 1
        return self._counter

    def lpush(self, key, value):
        self.pushed.append((key, value))
        return len(self.pushed)


async def _run_queue_mode(monkeypatch, payloads, run_fn, max_retries="2"):
    """Run main() in queue mode, feeding `payloads` to its process_task."""
    fake_redis = _FakeRedis()

    @contextlib.asynccontextmanager
    async def _fake_redis_client(_url):
        yield fake_redis

    async def _fake_run_task_loop(redis, queues, process_fn, **kwargs):
        assert queues == ["mr_testing_queue"]
        for payload in payloads:
            await process_fn(payload)

    async def _fake_fix_await(value):
        return value

    span = flexmock(start_transaction=lambda *a, **k: contextlib.nullcontext())
    flexmock(m).should_receive("init_sentry")
    flexmock(m).should_receive("configure_logging")
    flexmock(m).should_receive("setup_observability").and_return(span)
    flexmock(m).should_receive("install_shutdown_handler")
    flexmock(m).should_receive("redis_client").replace_with(_fake_redis_client)
    flexmock(m).should_receive("run_task_loop").replace_with(_fake_run_task_loop)
    flexmock(m).should_receive("fix_await").replace_with(_fake_fix_await)
    flexmock(m).should_receive("run_mr_testing_analyst").replace_with(run_fn)
    monkeypatch.delenv("MR_URL", raising=False)
    monkeypatch.setenv("COLLECTOR_ENDPOINT", "http://collector.invalid")
    monkeypatch.setenv("REDIS_URL", "redis://invalid")
    monkeypatch.setenv("MAX_RETRIES", max_retries)

    await m.main()
    return fake_redis


@pytest.mark.asyncio
async def test_queue_mode_runs_task_with_metadata(monkeypatch):
    calls = []

    async def _run(mr_url, **kwargs):
        calls.append((mr_url, kwargs))
        return MrTestingAnalystResult(analyzed=True, summary="ok")

    task = Task(metadata={"mr_url": "https://gitlab.com/x/y/-/merge_requests/1", "gating": True})
    redis = await _run_queue_mode(monkeypatch, [task.model_dump_json()], _run)

    assert calls == [
        (
            "https://gitlab.com/x/y/-/merge_requests/1",
            {
                "dry_run": False,
                "poc": False,
                "no_jira_comments": False,
                "gating": True,
                "span_processor": ANY,
            },
        )
    ]
    assert redis.pushed == []


@pytest.mark.asyncio
async def test_queue_mode_retries_then_moves_to_error_list(monkeypatch):
    async def _run(mr_url, **kwargs):
        raise RuntimeError("boom")

    task = Task(metadata={"mr_url": "https://gitlab.com/x/y/-/merge_requests/1"})
    redis = await _run_queue_mode(monkeypatch, [task.model_dump_json()], _run, max_retries="2")

    # attempts 0 -> 1: requeued; the requeued payload is not fed back by the fake loop
    assert [key for key, _ in redis.pushed] == ["mr_testing_queue"]
    requeued = Task.model_validate_json(redis.pushed[0][1])
    assert requeued.attempts == 1

    # Final attempt: moved to the error list with the task kept for requeueing
    redis = await _run_queue_mode(monkeypatch, [requeued.model_dump_json()], _run, max_retries="2")
    assert [key for key, _ in redis.pushed] == ["error_list"]
    entry = ErrorListEntry.model_validate_json(redis.pushed[0][1])
    assert entry.queue == "mr_testing_queue"
    assert entry.task is not None
    assert "boom" in entry.error.details


@pytest.mark.asyncio
async def test_queue_mode_malformed_metadata_goes_to_error_list(monkeypatch):
    async def _run(mr_url, **kwargs):
        raise AssertionError("must not run")

    task = Task(metadata={"not_mr_url": 1})
    redis = await _run_queue_mode(monkeypatch, [task.model_dump_json(), b"not json"], _run)

    entries = [ErrorListEntry.model_validate_json(value) for key, value in redis.pushed]
    assert [key for key, _ in redis.pushed] == ["error_list", "error_list"]
    assert entries[0].task is not None
    assert "Malformed task metadata" in entries[0].error.details
    assert entries[1].task is None
    assert "Malformed task payload" in entries[1].error.details


_TF_ARTIFACTS = "https://artifacts.osci.redhat.com/testing-farm/abc"
_MR_URL = "https://gitlab.com/x/y/-/merge_requests/1"
_JUNIT_RESULTS = f"""<?xml version="1.0" encoding="UTF-8"?>
<testsuites>
  <testsuite name="tier0">
    <testcase name="/tests/pass" classname="x"/>
    <testcase name="/tests/fail" classname="x">
      <failure message="boom"/>
      <logs><log name="testout.log" href="{_TF_ARTIFACTS}/fail/testout.log"/></logs>
    </testcase>
    <testcase name="/tests/error" classname="x">
      <error message="oops"/>
      <logs>
        <log name="journal.txt" href="{_TF_ARTIFACTS}/error/journal.txt"/>
        <log name="evil" href="https://evil.example.com/steal"/>
      </logs>
    </testcase>
    <testcase name="/tests/skip" classname="x">
      <skipped/>
      <logs><log name="testout.log" href="{_TF_ARTIFACTS}/skip/testout.log"/></logs>
    </testcase>
  </testsuite>
</testsuites>
"""


def test_failed_test_log_urls_collects_only_failed_and_errored_testcases():
    assert m._failed_test_log_urls(_JUNIT_RESULTS) == [
        ("/tests/fail", "testout.log", f"{_TF_ARTIFACTS}/fail/testout.log"),
        ("/tests/error", "journal.txt", f"{_TF_ARTIFACTS}/error/journal.txt"),
        ("/tests/error", "evil", "https://evil.example.com/steal"),
    ]


def test_failed_test_log_urls_returns_nothing_for_unparseable_xml():
    assert m._failed_test_log_urls("<testsuites>") == []


@pytest.mark.parametrize(
    "url, expected",
    [
        ("https://artifacts.osci.redhat.com/testing-farm/abc", True),
        # Old plaintext links are fetched over HTTPS instead
        ("http://artifacts.osci.redhat.com/testing-farm/abc/x.log", True),
        ("https://evil.example.com/testing-farm/abc", False),
        ("ftp://artifacts.osci.redhat.com/x", False),
    ],
)
def test_is_test_artifacts_url(url, expected):
    assert m._is_test_artifacts_url(url) is expected


def _gating_fixture(tmp_path, results_xml=_JUNIT_RESULTS):
    """A run directory with its file registry, and a results cache that serves results_xml."""
    run_files = m.RunFileRegistry(tmp_path)
    results_file = tmp_path / "results" / "cached.xml"
    results_file.parent.mkdir()
    results_file.write_text(results_xml, encoding="utf-8")
    cache = flexmock(
        file_for=lambda session, url: _async_value(results_file if url == _TF_ARTIFACTS else None)
    )
    return run_files, cache


async def _async_value(value):
    return value


@pytest.mark.asyncio
async def test_fetch_gating_job_test_files_registers_results_and_failed_logs(monkeypatch, tmp_path):
    bodies = {
        f"{_TF_ARTIFACTS}/fail/testout.log": b"FAIL LOG",
        f"{_TF_ARTIFACTS}/error/journal.txt": b"JOURNAL",
    }
    requested = []

    async def _fake_download(session, url, max_bytes=None):
        requested.append(url)
        return bodies.get(url)

    trace_calls = []

    async def _fake_run_tool(name, available_tools=None, **kwargs):
        assert name == "get_pipeline_job_trace"
        trace_calls.append(kwargs)
        # The privileged tool returns the extracted request, never the raw trace
        return {"request_id": "abc", "artifacts_url": _TF_ARTIFACTS}

    monkeypatch.setattr(m, "_download_bytes", _fake_download)
    monkeypatch.setattr(m, "run_tool", _fake_run_tool)
    run_files, cache = _gating_fixture(tmp_path)

    result = await m._fetch_gating_job_test_files(None, [], _MR_URL, 123, run_files, cache)

    assert trace_calls == [{"merge_request_url": _MR_URL, "job_id": "123"}]
    assert result["artifacts_url"] == _TF_ARTIFACTS
    assert result["result_summary"] == "1 fail, 1 error, 1 pass, 1 skip"
    assert run_files.read_text(result["results_file_id"]) == _JUNIT_RESULTS
    assert [entry["test"] for entry in result["logs"]] == ["/tests/fail", "/tests/error"]
    assert run_files.read_text(result["logs"][0]["file_id"]) == "FAIL LOG"
    assert run_files.read_text(result["logs"][1]["file_id"]) == "JOURNAL"
    # No local path is handed to the agent, and the logs live under the job's numeric-ID directory
    assert all("path" not in entry for entry in result["logs"])
    assert sorted(p.name for p in (tmp_path / "job-123" / "logs").iterdir()) == ["log-000.txt", "log-001.txt"]
    # The off-host log link is filtered out before anything is requested for it
    assert "https://evil.example.com/steal" not in requested
    assert result["logs_skipped"] == 0


@pytest.mark.asyncio
async def test_fetch_gating_job_test_files_caps_logs_per_job(monkeypatch, tmp_path):
    async def _fake_download(session, url, max_bytes=None):
        return b"LOG"

    async def _fake_run_tool(name, available_tools=None, **kwargs):
        return {"request_id": "abc", "artifacts_url": _TF_ARTIFACTS}

    monkeypatch.setattr(m, "_download_bytes", _fake_download)
    monkeypatch.setattr(m, "run_tool", _fake_run_tool)
    monkeypatch.setattr(m, "TEST_LOG_MAX_PER_JOB", 1)
    run_files, cache = _gating_fixture(tmp_path)

    result = await m._fetch_gating_job_test_files(None, [], _MR_URL, 123, run_files, cache)

    assert [entry["test"] for entry in result["logs"]] == ["/tests/fail"]
    assert result["logs_skipped"] == 2 - 1


@pytest.mark.asyncio
async def test_fetch_gating_job_test_files_does_not_download_without_artifacts_url(monkeypatch, tmp_path):
    async def _no_download(session, url, max_bytes=None):
        raise AssertionError(f"unexpected download of {url}")

    async def _fake_run_tool(name, available_tools=None, **kwargs):
        return {"request_id": None, "artifacts_url": "https://evil.example.com/testing-farm/abc"}

    monkeypatch.setattr(m, "_download_bytes", _no_download)
    monkeypatch.setattr(m, "run_tool", _fake_run_tool)
    run_files, cache = _gating_fixture(tmp_path)

    result = await m._fetch_gating_job_test_files(None, [], _MR_URL, 7, run_files, cache)

    assert result["artifacts_url"] is None
    assert result["results_file_id"] is None
    assert not (tmp_path / "job-7").exists()


@pytest.mark.parametrize(
    "job, expected",
    [
        ({"id": 5, "url": "https://gitlab.com/x/y/-/jobs/5", "pipeline_id": 123}, 5),
        ({"id": "5"}, 5),
        # A job record naming another pipeline, or a URL naming another job, is not used
        # A job of a child pipeline is accepted; the GitLab side checks the pipeline tree
        ({"id": 5, "pipeline_id": 999}, 5),
        ({"id": 5, "url": "https://gitlab.com/x/y/-/jobs/6"}, None),
        ({"id": ".."}, None),
        ({"id": None}, None),
        ({"id": True}, None),
        ({"id": -1}, None),
    ],
)
def test_authoritative_job_id(job, expected):
    assert m._authoritative_job_id(job) == expected


@pytest.mark.asyncio
async def test_job_names_never_become_paths(monkeypatch, tmp_path):
    """Dot-only or colliding job names have no effect on where files are written: the directory comes from
    the job ID, and every write stays inside the run directory."""
    written = []

    async def _fake_download(session, url, max_bytes=None):
        return b"LOG"

    async def _fake_run_tool(name, available_tools=None, **kwargs):
        written.append(kwargs["job_id"])
        return {"request_id": "abc", "artifacts_url": _TF_ARTIFACTS}

    monkeypatch.setattr(m, "_download_bytes", _fake_download)
    monkeypatch.setattr(m, "run_tool", _fake_run_tool)
    run_files, cache = _gating_fixture(tmp_path)

    for job_id in (1, 2):
        await m._fetch_gating_job_test_files(None, [], _MR_URL, job_id, run_files, cache)

    assert sorted(p.name for p in tmp_path.iterdir()) == ["job-1", "job-2", "results"]
    with pytest.raises(ValueError):
        m._inside(tmp_path / ".." / "escape", tmp_path)


@pytest.mark.asyncio
async def test_gating_run_fetches_test_logs_and_removes_local_copies(monkeypatch):
    created = []
    real_mkdtemp = m.tempfile.mkdtemp

    def _recording_mkdtemp(**kwargs):
        path = real_mkdtemp(**kwargs)
        created.append(path)
        return path

    monkeypatch.setattr(m.tempfile, "mkdtemp", _recording_mkdtemp)
    parse = {
        **_DEFAULT_PARSE_OSCI,
        "test_jobs": {
            "osci.tier0": {"id": 1, "status": "success", "stage": "test"},
            # A job of a child pipeline: its own pipeline_id differs, the root pipeline is what is checked
            "osci.tier1": {"id": 2, "status": "success", "stage": "test", "pipeline_id": 999},
        },
    }

    _, calls = await _run_with_result(
        monkeypatch,
        MrTestingAnalystResult(analyzed=True, summary="ok"),
        parse_overrides={"parse_osci_results_comment": parse},
        gating=True,
    )

    traced = [kwargs for name, kwargs in calls if name == "get_pipeline_job_trace"]
    assert [kwargs["job_id"] for kwargs in traced] == ["1", "2"]
    assert all(kwargs["root_pipeline_id"] == "123" for kwargs in traced)
    assert len(created) == 1
    assert not Path(created[0]).exists()


@pytest.mark.asyncio
async def test_run_tags_traces_with_linked_jira_issues_not_mr_url(monkeypatch):
    tagged = []

    class _FakeSpanProcessor:
        def set_jira_issue(self, jira_issue):
            tagged.append(jira_issue)

    await _run_with_result(
        monkeypatch,
        MrTestingAnalystResult(analyzed=False, summary="nothing to analyze"),
        span_processor=_FakeSpanProcessor(),
    )

    assert tagged == ["RHEL-111"]


class _StreamedBody:
    """Mimics aiohttp's StreamReader: read(n) returns only the first buffered chunk, not n bytes."""

    def __init__(self, chunks):
        self._chunks = chunks

    async def read(self, n=-1):
        return self._chunks[0]

    async def iter_chunked(self, n):
        for chunk in self._chunks:
            yield chunk


@pytest.mark.asyncio
async def test_download_bytes_returns_whole_body_when_it_arrives_in_chunks(monkeypatch):
    chunks = [b"a" * 8000, b"b" * 5000]
    response = flexmock(status=200, content=_StreamedBody(chunks))

    @contextlib.asynccontextmanager
    async def fake_get(session, url, **kwargs):
        yield response

    monkeypatch.setattr(m, "artifact_get", fake_get)

    assert await m._download_bytes(flexmock(), "https://artifacts.osci.redhat.com/x") == b"".join(chunks)


@pytest.mark.asyncio
async def test_fetch_plan_counts_reads_each_architectures_results_xml(monkeypatch):
    xml_by_url = {
        "https://artifacts.osci.redhat.com/tf/req-x86": (
            '<testsuites><testsuite name="/plans/all"><testcase result="passed"/></testsuite></testsuites>'
        ),
        "https://artifacts.osci.redhat.com/tf/req-arm": (
            '<testsuites><testsuite name="/plans/all"><testcase result="failed"/></testsuite></testsuites>'
        ),
    }

    async def _fake_results(session, url):
        return xml_by_url.get(url)

    monkeypatch.setattr(m, "_download_results_xml", _fake_results)
    results_by_arch = {
        "x86_64": {"artifacts_url": "https://artifacts.osci.redhat.com/tf/req-x86", "plan_urls": {}},
        "aarch64": {
            "artifacts_url": None,
            "plan_urls": {"/plans/all": "https://artifacts.osci.redhat.com/tf/req-arm"},
        },
        "s390x": {"artifacts_url": "https://example.com/not-testing-farm", "plan_urls": {}},
    }

    counts = await m._fetch_plan_counts(flexmock(), results_by_arch)

    assert counts["x86_64"]["/plans/all"]["pass"] == 1
    assert counts["aarch64"]["/plans/all"]["fail"] == 1
    assert counts["s390x"] == {}


@pytest.mark.asyncio
async def test_update_folds_per_plan_counts_into_anewas_table(monkeypatch, tmp_path):
    """Python adds each plan's counts to anewa's own table before folding the summary into it."""
    note_body = (
        "**ANEWA:** Testing for `foo` on `RHEL-9.8.0` completed.\n"
        "**Build:** `foo-1.0`\n\n"
        "| Architecture | `/plans/all` |\n"
        "|---|---|\n"
        "| x86_64 | [✅ pass](https://artifacts.osci.redhat.com/tf/req-x86) |\n"
    )
    results_file = tmp_path / "results-junit.xml"
    results_file.write_text(
        '<testsuites><testsuite name="/plans/all"><testcase result="passed"/></testsuite></testsuites>'
    )

    async def _fake_file_for(self, session, artifact_url):
        return results_file

    monkeypatch.setattr(ResultsFileCache, "file_for", _fake_file_for)
    overrides = {"parse_mr_test_results": {**_ANEWA_WITH_NOTE, "note_body": note_body}}
    _, calls = await _run_with_result(
        monkeypatch, MrTestingAnalystResult(analyzed=True, summary="done"), parse_overrides=overrides
    )
    update_call = _posted(calls, "update_merge_request_comment")[0]

    assert "[✅ pass (1 pass)](https://artifacts.osci.redhat.com/tf/req-x86)" in update_call["comment"]
    assert update_call["comment"].startswith("**ANEWA:** Testing for `foo`")


def test_workflow_state_trace_excludes_full_comment_bodies_but_keeps_them_in_memory():
    """The openinference workflow processor records each step's model_dump on the root span, so bulky
    bodies must stay out of it."""
    state = m.MrTestingAnalystWorkflowState(
        mr_url="https://gitlab.com/x/-/merge_requests/1",
        mr_comments=[{"author": "bot", "body": "x" * 9000}],
        note_body="**ANEWA:** " + "y" * 9000,
    )

    traced = state.model_dump(exclude_none=True)

    assert "mr_comments" not in traced
    assert "note_body" not in traced
    # beeai copies the state with model_copy(deep=True) between steps, which keeps excluded fields.
    copied = state.model_copy(deep=True)
    assert copied.mr_comments[0]["body"] == "x" * 9000
    assert copied.note_body.startswith("**ANEWA:**")


@pytest.mark.asyncio
async def test_note_owned_by_another_account_gets_a_standalone_comment_with_counts(monkeypatch, tmp_path):
    """anewa's note belongs to the OSCI bot; GitLab refuses edits from another account (403). The results
    are then posted as their own comment, with the detailed per-plan tables and their testcase counts
    that the fold would have added to anewa's table."""
    results_file = tmp_path / "results-junit.xml"
    results_file.write_text(
        '<testsuites><testsuite name="/plans/all">'
        '<testcase result="passed"/><testcase result="passed"/><testcase result="failed"/>'
        "</testsuite></testsuites>"
    )

    async def _fake_file_for(self, session, artifact_url):
        return results_file

    monkeypatch.setattr(ResultsFileCache, "file_for", _fake_file_for)
    forbidden = RuntimeError("GitlabUpdateError: 403: 403 Forbidden")

    _, calls = await _run_with_result(
        monkeypatch,
        MrTestingAnalystResult(analyzed=True, summary="done"),
        parse_overrides={"parse_mr_test_results": dict(_ANEWA_WITH_NOTE)},
        raise_on={"update_merge_request_comment": forbidden},
    )

    added = [c["comment"] for c in _posted(calls, "add_merge_request_comment")]
    standalone = next(c for c in added if c.startswith("## Testing Farm Results"))
    assert "Results by Architecture" in standalone
    assert "1 fail, 2 pass" in standalone
    # Never a copy of the bot's note, which a later run would mistake for anewa's own
    assert "**ANEWA:**" not in standalone


@pytest.mark.asyncio
async def test_act_on_result_updates_only_the_parsed_anewa_note(monkeypatch):
    """The model cannot name a note, or supply its text: the update goes to the anewa note Python parsed."""
    assert not {"note_id", "mr_comments", "body"} & set(MrTestingAnalystResult.model_fields)

    _, calls = await _run_with_result(
        monkeypatch,
        MrTestingAnalystResult(analyzed=True, summary="done"),
        parse_overrides={"parse_mr_test_results": dict(_ANEWA_WITH_NOTE)},
    )

    assert [c["note_id"] for c in _posted(calls, "update_merge_request_comment")] == [42]


@pytest.mark.asyncio
async def test_new_comments_carry_a_hidden_marker(monkeypatch):
    _, calls = await _run_with_result(monkeypatch, MrTestingAnalystResult(analyzed=True, summary="done"))
    posted = [kwargs["comment"] for kwargs in _posted(calls, "add_merge_request_comment")]

    assert len(posted) == 1
    assert posted[0].startswith("## Testing Farm Results")
    assert "<!-- mr_testing_analyst:" in posted[0]


@pytest.mark.asyncio
async def test_a_comment_already_on_the_mr_is_not_posted_again(monkeypatch):
    """A retried run finds the marker from its first attempt and skips the post."""
    result = MrTestingAnalystResult(analyzed=True, summary="done")
    _, first = await _run_with_result(monkeypatch, result)
    discussions = [
        {"body": kwargs["comment"], "resolvable": False, "resolved": False}
        for kwargs in _posted(first, "add_merge_request_comment")
    ]

    _, calls = await _run_with_result(monkeypatch, result, discussions=discussions)

    assert not _posted(calls, "add_merge_request_comment")


@pytest.mark.asyncio
async def test_in_process_parsing_tool_result_is_plain_data_like_over_mcp():
    """The agent reads parse results as a dict; in-process tools must give plain data, not a model."""
    parsed = await run_tool("parse_mr_test_results", available_tools=_local_mr_tools(), comments=[])

    assert isinstance(parsed, dict)
    assert "results_by_arch" in parsed


def test_analyst_gets_no_formatter_and_only_run_scoped_readers_in_gating_mode(tmp_path):
    gateway_tools = [
        flexmock(name=name)
        for name in (
            "format_mr_testing_comment",
            "get_merge_request_discussions",
            "add_merge_request_comment",
        )
    ]
    flexmock(m).should_receive("get_chat_model").and_return(flexmock())
    captured = {}
    flexmock(m).should_receive("ReasoningAgent").replace_with(lambda **kwargs: captured.update(kwargs))

    m.create_mr_testing_analyst_agent(gateway_tools, gating=True, run_files=m.RunFileRegistry(tmp_path))

    names = {getattr(t, "name", None) for t in captured["tools"]}
    assert {"view_run_file", "search_run_file", "get_merge_request_discussions"} <= names
    assert not names & {"view", "search_text", "format_mr_testing_comment", "add_merge_request_comment"}


def test_gating_readiness_ignores_the_running_summary_job_but_not_a_running_test_job():
    summary_only = {
        "found": True,
        "all_passed": True,
        "jobs": {
            "osci.tier0": {"status": "success", "stage": "test"},
            "report_results": {"status": "running", "stage": "summary"},
        },
    }
    assert m._gating_not_ready_reason(summary_only) is None

    plan_still_running = {
        "found": True,
        "all_passed": None,
        "jobs": {"/plans/tier1-public": {"status": "running", "stage": "test"}},
    }
    assert "still running" in m._gating_not_ready_reason(plan_still_running)


# results-junit.xml names the failed testcase but has no links; results.xml (the full file) has the links
_JUNIT_WITHOUT_LINKS = """<testsuites><testsuite name="/rpminspect">
  <testcase name="/rpminspect/rpminspect" classname="tests"><failure message="failed."/></testcase>
</testsuite></testsuites>"""
_FULL_RESULTS_WITH_LINKS = f"""<testsuites><testsuite name="/rpminspect">
  <testcase name="/rpminspect/rpminspect" classname="tests">
    <failure message="failed."/>
    <logs>
      <log name="testout.log" href="{_TF_ARTIFACTS}/rp/testout.log"/>
      <log name="log_dir" href="{_TF_ARTIFACTS}/rp/log_dir"/>
      <log name="data/result.json" href="{_TF_ARTIFACTS}/rp/result.json"/>
    </logs>
  </testcase>
</testsuite></testsuites>"""


@pytest.mark.asyncio
async def test_failed_testcase_without_links_takes_them_from_results_xml_in_priority_order(
    monkeypatch, tmp_path
):
    bodies = {
        f"{_TF_ARTIFACTS}/rp/testout.log": b"TEXT",
        f"{_TF_ARTIFACTS}/rp/result.json": b"FINDINGS",
        f"{_TF_ARTIFACTS}/rp/log_dir": b"DIR",
    }

    async def _fake_download(session, url, max_bytes=None):
        return bodies.get(url)

    async def _fake_run_tool(name, available_tools=None, **kwargs):
        return {"request_id": "abc", "artifacts_url": _TF_ARTIFACTS}

    monkeypatch.setattr(m, "_download_bytes", _fake_download)
    monkeypatch.setattr(m, "run_tool", _fake_run_tool)
    run_files = m.RunFileRegistry(tmp_path)
    junit = tmp_path / "junit.xml"
    junit.write_text(_JUNIT_WITHOUT_LINKS, encoding="utf-8")
    full = tmp_path / "full.xml"
    full.write_text(_FULL_RESULTS_WITH_LINKS, encoding="utf-8")
    cache = flexmock(
        file_for=lambda session, url: _async_value(junit),
        results_xml_for=lambda session, url: _async_value(full),
    )

    result = await m._fetch_gating_job_test_files(None, [], _MR_URL, 123, run_files, cache)

    # Structured report first (the finding), then the text log, then the directory
    assert [entry["name"] for entry in result["logs"]] == ["data/result.json", "testout.log", "log_dir"]
    assert run_files.read_text(result["logs"][0]["file_id"]) == "FINDINGS"
    assert all(entry["test"] == "/rpminspect/rpminspect" for entry in result["logs"])


@pytest.mark.asyncio
async def test_failed_testcase_without_links_keeps_results_junit_when_results_xml_is_missing(
    monkeypatch, tmp_path
):
    async def _fake_run_tool(name, available_tools=None, **kwargs):
        return {"request_id": "abc", "artifacts_url": _TF_ARTIFACTS}

    monkeypatch.setattr(m, "run_tool", _fake_run_tool)
    run_files = m.RunFileRegistry(tmp_path)
    junit = tmp_path / "junit.xml"
    junit.write_text(_JUNIT_WITHOUT_LINKS, encoding="utf-8")
    cache = flexmock(
        file_for=lambda session, url: _async_value(junit),
        results_xml_for=lambda session, url: _async_value(None),
    )

    result = await m._fetch_gating_job_test_files(None, [], _MR_URL, 123, run_files, cache)

    assert result["result_summary"] == "1 fail"
    assert result["logs"] == []
    assert result["logs_skipped"] == 0


def test_log_priority_puts_structured_reports_first_and_html_and_directories_last():
    names = ["log_dir", "viewer.html", "results.yaml", "testout.log", "data/result.json", "freshclam"]

    # Within one priority the file's own order is kept
    assert sorted(names, key=m._log_priority) == [
        "results.yaml",
        "data/result.json",
        "testout.log",
        "freshclam",
        "log_dir",
        "viewer.html",
    ]


def test_merge_log_entries_keeps_one_entry_per_testcase_and_url():
    first = [("/t", "a.log", "https://x/a")]
    second = [("/t", "a", "https://x/a"), ("/t", "b.json", "https://x/b")]

    assert m._merge_log_entries(first, second) == [
        ("/t", "a.log", "https://x/a"),
        ("/t", "b.json", "https://x/b"),
    ]
