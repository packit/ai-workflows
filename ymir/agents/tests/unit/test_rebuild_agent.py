"""Tests for rebuild MR reuse: extending an open rebuild MR instead of duplicating it."""

from pathlib import Path

import pytest
from flexmock import flexmock

import ymir.agents.tasks as agent_tasks
from ymir.agents.constants import mr_description_footer, strip_mr_footer
from ymir.agents.rebuild_agent import (
    AmbiguousRebuildMrsError,
    ExistingRebuildMrNotReusableError,
    RebuildMrLookupError,
    RebuildMrRewriteBlockedError,
    _fold_mr_issues_into_rebuild,
    ambiguous_rebuild_mrs_comment,
    existing_mr_not_reusable_comment,
    rebuild_mr_lookup_failed_comment,
    rebuild_mr_rewrite_blocked_comment,
)
from ymir.agents.tasks import (
    checkout_existing_mr_branch,
    find_open_rebuild_mrs,
    rebuild_mr_branch_commits,
    reset_branch_to,
)
from ymir.common.constants import JiraLabels


def _mr(
    url="https://gitlab.com/redhat/rhel/rpms/opentelemetry-collector/-/merge_requests/20",
    source_branch="ymir-rebuild-RHEL-251800",
    title="Rebuild against updated golang",
    description="Rebuild for RHEL-251800.\n\nJira: [RHEL-251800](https://issues.redhat.com/browse/RHEL-251800)\n",
    labels=("ymir_rebuild",),
):
    return {
        "url": url,
        "source_branch": source_branch,
        "title": title,
        "description": description,
        "labels": list(labels),
    }


@pytest.mark.asyncio
async def test_find_open_rebuild_mrs_returns_all_open_rebuild_mrs_oldest_first():
    """All open ymir_rebuild MRs for the package/branch are returned, oldest first."""
    oldest = _mr()
    newest = _mr(
        url=".../merge_requests/24",
        source_branch="ymir-rebuild-RHEL-251881",
    )

    async def _mock_run_tool(name, **kwargs):
        assert name == "list_project_merge_requests"
        assert kwargs["project"] == "redhat/rhel/rpms/opentelemetry-collector"
        assert kwargs["state"] == "opened"
        assert kwargs["target_branch"] == "rhel-10.2"
        assert kwargs["labels"] == ["ymir_rebuild"]
        assert kwargs["sort"] == "asc"
        return [oldest, newest]

    flexmock(agent_tasks).should_receive("run_tool").replace_with(_mock_run_tool)

    result = await find_open_rebuild_mrs("opentelemetry-collector", "rhel-10.2", available_tools=[])
    assert result == [
        {
            "url": oldest["url"],
            "source_branch": oldest["source_branch"],
            "title": oldest["title"],
            "description": oldest["description"],
        },
        {
            "url": newest["url"],
            "source_branch": newest["source_branch"],
            "title": newest["title"],
            "description": newest["description"],
        },
    ]


@pytest.mark.asyncio
async def test_find_open_rebuild_mrs_honors_explicit_namespace():
    """An explicit dist_git_namespace overrides the branch-name heuristic."""

    async def _mock_run_tool(name, **kwargs):
        assert kwargs["project"] == "redhat/centos-stream/rpms/pkg"
        return []

    flexmock(agent_tasks).should_receive("run_tool").replace_with(_mock_run_tool)

    await find_open_rebuild_mrs(
        "pkg", "rhel-10.2", available_tools=[], dist_git_namespace="centos-stream"
    )


@pytest.mark.asyncio
async def test_find_open_rebuild_mrs_skips_consolidated_mrs():
    """MRs already claimed by the MR consolidation agent must not be reused."""
    consolidated = _mr(labels=("ymir_rebuild", JiraLabels.MR_CONSOLIDATED.value))

    async def _mock_run_tool(*_args, **_kwargs):
        return [consolidated]

    flexmock(agent_tasks).should_receive("run_tool").replace_with(_mock_run_tool)

    assert await find_open_rebuild_mrs("pkg", "rhel-10.2", available_tools=[]) == []


@pytest.mark.asyncio
async def test_find_open_rebuild_mrs_raises_on_lookup_error():
    """A lookup error raises; retries happen at the queue level."""

    async def _mock_run_tool(*_args, **_kwargs):
        raise RuntimeError("GitLab unavailable")

    flexmock(agent_tasks).should_receive("run_tool").replace_with(_mock_run_tool).times(1)

    with pytest.raises(RuntimeError, match="GitLab unavailable"):
        await find_open_rebuild_mrs("pkg", "rhel-10.2", available_tools=[])


@pytest.mark.asyncio
async def test_checkout_existing_mr_branch_fetches_and_checks_out(tmp_path: Path):
    """The MR branch is fetched from the fork into the clone, then checked out."""
    calls = []

    async def _mock_run_tool(name, **kwargs):
        calls.append((name, kwargs))
        return "ok"

    async def _mock_check_subprocess(cmd, cwd=None):
        calls.append(("checkout", cmd))

    flexmock(agent_tasks).should_receive("run_tool").replace_with(_mock_run_tool)
    flexmock(agent_tasks).should_receive("check_subprocess").replace_with(_mock_check_subprocess)

    await checkout_existing_mr_branch(
        local_clone=tmp_path,
        fork_url="https://gitlab.com/ymir-fork/rpms/pkg.git",
        source_branch="ymir-rebuild-RHEL-251800",
        available_tools=[],
    )

    assert calls[0][0] == "fetch_branch"
    assert calls[0][1]["repository"] == "https://gitlab.com/ymir-fork/rpms/pkg.git"
    assert calls[0][1]["branch"] == "ymir-rebuild-RHEL-251800"
    assert calls[1] == ("checkout", ["git", "checkout", "ymir-rebuild-RHEL-251800"])


@pytest.mark.asyncio
async def test_rebuild_mr_branch_commits_returns_base_and_commits(tmp_path: Path):
    """The merge-base and every commit after it are returned oldest first."""
    outputs = [
        ("abc123\n", ""),
        (
            "1111111111111111111111111111111111111111\x1f"
            "Rebuild for RHEL-1\n\nThis commit was created by Ymir.\n\x1e"
            "2222222222222222222222222222222222222222\x1f"
            "Manual fixup\n\x1e",
            "",
        ),
    ]

    async def _mock_check_subprocess(cmd, cwd=None):
        return outputs.pop(0)

    flexmock(agent_tasks).should_receive("check_subprocess").replace_with(_mock_check_subprocess)

    base, commits = await rebuild_mr_branch_commits(tmp_path, "rhel-10.2")

    assert base == "abc123"
    assert [sha for sha, _ in commits] == ["1" * 40, "2" * 40]
    assert commits[0][1].startswith("Rebuild for RHEL-1")
    assert commits[1][1] == "Manual fixup"


@pytest.mark.asyncio
async def test_rebuild_mr_branch_commits_handles_empty_log(tmp_path: Path):
    outputs = [("abc123\n", ""), ("", "")]

    async def _mock_check_subprocess(cmd, cwd=None):
        return outputs.pop(0)

    flexmock(agent_tasks).should_receive("check_subprocess").replace_with(_mock_check_subprocess)

    assert await rebuild_mr_branch_commits(tmp_path, "rhel-10.2") == ("abc123", [])


@pytest.mark.asyncio
async def test_reset_branch_to_resets_to_the_merge_base(tmp_path: Path):
    calls = []

    async def _mock_check_subprocess(cmd, cwd=None):
        calls.append((cmd, cwd))

    flexmock(agent_tasks).should_receive("check_subprocess").replace_with(_mock_check_subprocess)

    await reset_branch_to(tmp_path, "abc123")

    assert calls == [((["git", "reset", "--hard", "abc123"], tmp_path))]


def test_rebuild_mr_rewrite_blocked_comment_is_a_clarification_warning():
    error = RebuildMrRewriteBlockedError(
        "branch ymr-rebuild-RHEL-1 carries commit abcdef123456 that was not created by Ymir",
        mr_url="http://mr/20",
        source_branch="ymir-rebuild-RHEL-1",
    )
    text = rebuild_mr_rewrite_blocked_comment(error)
    assert "http://mr/20" in text
    assert "ymir-rebuild-RHEL-1" in text
    assert "commit abcdef123456" in text
    assert "Manual clarification is needed" in text


def test_rebuild_mr_rewrite_blocked_error_carries_mr_context():
    error = RebuildMrRewriteBlockedError("boom", mr_url="http://mr/20", source_branch="branch-x")
    assert error.mr_url == "http://mr/20"
    assert error.source_branch == "branch-x"
    assert str(error) == "boom"


def test_existing_mr_not_reusable_comment_is_a_clarification_warning():
    error = ExistingRebuildMrNotReusableError(
        "Could not check out existing MR branch ymir-rebuild-RHEL-1: fetch failed",
        mr_url="https://gitlab.com/redhat/rhel/rpms/pkg/-/merge_requests/20",
        source_branch="ymir-rebuild-RHEL-1",
    )
    text = existing_mr_not_reusable_comment(error)
    assert "could not reuse it" in text
    assert "merge_requests/20" in text
    assert "ymir-rebuild-RHEL-1" in text
    assert "Manual clarification is needed" in text


def test_existing_mr_not_reusable_error_carries_mr_context():
    error = ExistingRebuildMrNotReusableError(
        "boom", mr_url="http://mr", source_branch="branch-x"
    )
    assert error.mr_url == "http://mr"
    assert error.source_branch == "branch-x"
    assert str(error) == "boom"


def test_ambiguous_rebuild_mrs_comment_is_a_clarification_warning():
    error = AmbiguousRebuildMrsError(
        "Found 2 open rebuild MRs",
        mrs=[
            {"url": "http://mr/20", "source_branch": "ymir-rebuild-RHEL-1"},
            {"url": "http://mr/24", "source_branch": "ymir-rebuild-RHEL-2"},
        ],
    )
    text = ambiguous_rebuild_mrs_comment(error)
    assert "multiple already-open rebuild MRs" in text
    assert "http://mr/20" in text
    assert "http://mr/24" in text
    assert "ymir-rebuild-RHEL-1" in text
    assert "ymir-rebuild-RHEL-2" in text
    assert "Manual clarification is needed" in text


def test_ambiguous_rebuild_mrs_error_carries_mr_context():
    mrs = [{"url": "http://mr/20", "source_branch": "branch-x"}]
    error = AmbiguousRebuildMrsError("boom", mrs=mrs)
    assert error.mrs == mrs
    assert str(error) == "boom"


def test_rebuild_mr_lookup_failed_comment_is_a_clarification_warning():
    error = RebuildMrLookupError("lookup failed after all retries")
    text = rebuild_mr_lookup_failed_comment(error)
    assert "could not look up already-open rebuild MRs" in text
    assert "lookup failed after all retries" in text
    assert "All retry attempts failed" in text
    assert "Manual clarification is needed" in text


def test_strip_mr_footer_matches_generated_footer():
    """strip_mr_footer must strip exactly what mr_description_footer emits."""
    footer = mr_description_footer("pkg", ["RHEL-1"])
    body = "Some body.\n\n" + footer + "trailing junk after split marker"
    assert strip_mr_footer(body) == "Some body."


def test_strip_mr_footer_handles_empty_text():
    assert strip_mr_footer("") == ""


def test_fold_mr_issues_into_rebuild_deduplicates_known_issues():
    """Issues already covered by this rebuild are not folded in twice."""
    from types import SimpleNamespace

    state = SimpleNamespace(
        jira_issue="RHEL-2",
        consolidated_issues=[SimpleNamespace(issue_key="RHEL-3")],
    )

    existing = _mr(description="Rebuild for RHEL-1 and RHEL-2.\n")

    folded = _fold_mr_issues_into_rebuild(existing, state)

    # RHEL-2 is the current issue, RHEL-3 already consolidated: only RHEL-1 folds in
    assert folded == ["RHEL-1", "RHEL-2"]
