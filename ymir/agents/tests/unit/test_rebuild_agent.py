"""Tests for rebuild MR reuse: extending an open rebuild MR instead of duplicating it."""

import subprocess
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

GIT_EMPTY_COMMIT = ("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty")


def _mr(
    url="https://gitlab.com/redhat/rhel/rpms/opentelemetry-collector/-/merge_requests/20",
    source_branch="ymir-rebuild-RHEL-251800",
    title="Rebuild against updated golang",
    description="Rebuild for RHEL-251800.\n\nJira: [RHEL-251800](https://issues.redhat.com/browse/RHEL-251800)\n",
    labels=("ymir_rebuild",),
    sha="a" * 40,
):
    return {
        "url": url,
        "source_branch": source_branch,
        "title": title,
        "description": description,
        "labels": list(labels),
        "sha": sha,
        "source_project_id": 12345,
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
    keys = ("url", "source_branch", "title", "description", "sha")
    assert result == [{k: mr[k] for k in keys} for mr in (oldest, newest)]


@pytest.mark.asyncio
async def test_find_open_rebuild_mrs_walks_all_pages():
    """MRs beyond the first page are included in the discovery."""
    pages = {
        1: [_mr(source_branch=f"ymir-rebuild-RHEL-{i}") for i in range(100)],
        2: [_mr(source_branch="ymir-rebuild-RHEL-200")],
    }
    requested = []

    async def _mock_run_tool(name, **kwargs):
        requested.append(kwargs["page"])
        return pages[kwargs["page"]]

    flexmock(agent_tasks).should_receive("run_tool").replace_with(_mock_run_tool)

    result = await find_open_rebuild_mrs("pkg", "rhel-10.2", available_tools=[])

    assert requested == [1, 2]
    assert len(result) == 101


@pytest.mark.asyncio
async def test_find_open_rebuild_mrs_honors_explicit_namespace():
    """An explicit dist_git_namespace overrides the branch-name heuristic."""

    async def _mock_run_tool(name, **kwargs):
        assert kwargs["project"] == "redhat/centos-stream/rpms/pkg"
        return []

    flexmock(agent_tasks).should_receive("run_tool").replace_with(_mock_run_tool)

    await find_open_rebuild_mrs("pkg", "rhel-10.2", available_tools=[], dist_git_namespace="centos-stream")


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
async def test_checkout_existing_mr_branch_detaches_fetches_and_checks_out(tmp_path: Path):
    """The clone detaches first, then the MR branch is fetched and checked out."""
    calls = []

    async def _mock_run_tool(name, **kwargs):
        calls.append((name, kwargs))
        return "ok"

    async def _mock_check_subprocess(cmd, cwd=None):
        calls.append(("check", cmd))

    async def _mock_run_subprocess(cmd, cwd=None):
        calls.append(("run", cmd))
        # git show-ref --verify --quiet: exit 1 = the branch does not exist
        return (1, "", "")

    flexmock(agent_tasks).should_receive("run_tool").replace_with(_mock_run_tool)
    flexmock(agent_tasks).should_receive("check_subprocess").replace_with(_mock_check_subprocess)
    flexmock(agent_tasks).should_receive("run_subprocess").replace_with(_mock_run_subprocess)

    await checkout_existing_mr_branch(
        local_clone=tmp_path,
        fork_url="https://gitlab.com/ymir-fork/rpms/pkg.git",
        source_branch="ymir-rebuild-RHEL-251800",
        available_tools=[],
    )

    # Detach comes first: git refuses to fetch into or delete the checked-out
    # branch (a rerun of the MR's owning issue has it checked out).
    assert calls[0] == ("check", ["git", "checkout", "--detach"])
    assert calls[1] == (
        "run",
        ["git", "show-ref", "--verify", "--quiet", "refs/heads/ymir-rebuild-RHEL-251800"],
    )
    assert calls[2][0] == "fetch_branch"
    assert calls[2][1]["repository"] == "https://gitlab.com/ymir-fork/rpms/pkg.git"
    assert calls[2][1]["branch"] == "ymir-rebuild-RHEL-251800"
    assert calls[3] == ("check", ["git", "checkout", "ymir-rebuild-RHEL-251800"])


@pytest.mark.asyncio
async def test_checkout_existing_mr_branch_fetches_the_checked_out_branch(tmp_path: Path):
    """A rerun's branch is checked out at fetch time; the fetch must still work.

    Reproduces the real git behavior: fetching into the currently checked-out
    branch is refused, so the helper detaches first.
    """

    def _git(cwd, *args):
        return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout

    fork = tmp_path / "fork"
    clone = tmp_path / "clone"
    _git(tmp_path, "init", "-q", "-b", "main", str(fork))
    _git(fork, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "init")
    branch = "automated-package-update-RHEL-1"
    _git(fork, "checkout", "-q", "-b", branch)
    _git(fork, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "update")
    _git(tmp_path, "clone", "-q", str(fork), str(clone))
    # The rerun scenario: the update branch (== the MR's source branch) is
    # checked out in the fresh clone.
    _git(clone, "checkout", "-q", "-B", branch)

    async def _real_fetch(name, **kwargs):
        assert name == "fetch_branch"
        refspec = f"refs/heads/{kwargs['branch']}:refs/heads/{kwargs['branch']}"
        subprocess.run(
            ["git", "fetch", kwargs["repository"], refspec],
            cwd=kwargs["clone_path"],
            check=True,
            capture_output=True,
            text=True,
        )

    flexmock(agent_tasks).should_receive("run_tool").replace_with(_real_fetch)

    await checkout_existing_mr_branch(
        local_clone=clone,
        fork_url=str(fork),
        source_branch=branch,
        available_tools=[],
    )

    # The checked-out branch is at the fetched remote head, not the clone-time
    # base.
    assert "update" in _git(clone, "log", "-1", "--format=%s")


@pytest.mark.asyncio
async def test_checkout_existing_mr_branch_replaces_stale_local_branch(tmp_path: Path):
    """A local branch ahead of the fork's MR branch must not block the fetch.

    A rerun's update branch is created at the current dist-git tip; when
    dist-git has advanced past the MR's merge-base, fetching into the local
    branch is a non-fast-forward update that git rejects. The helper deletes
    the stale local branch first, so the fetch creates it fresh.
    """

    def _git(cwd, *args):
        return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout

    fork = tmp_path / "fork"
    clone = tmp_path / "clone"
    _git(tmp_path, "init", "-q", "-b", "main", str(fork))
    _git(fork, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "base")
    branch = "automated-package-update-RHEL-1"
    _git(fork, "checkout", "-q", "-b", branch)
    _git(fork, *GIT_EMPTY_COMMIT, "-m", "mr commit")
    _git(tmp_path, "clone", "-q", str(fork), str(clone))
    # Dist-git advanced past the MR's base; the rerun's update branch is
    # created at the newer tip.
    _git(clone, *GIT_EMPTY_COMMIT, "-m", "dist-git advanced")
    _git(clone, "checkout", "-q", "-B", branch)

    async def _real_fetch(name, **kwargs):
        assert name == "fetch_branch"
        refspec = f"refs/heads/{kwargs['branch']}:refs/heads/{kwargs['branch']}"
        subprocess.run(
            ["git", "fetch", kwargs["repository"], refspec],
            cwd=kwargs["clone_path"],
            check=True,
            capture_output=True,
            text=True,
        )

    flexmock(agent_tasks).should_receive("run_tool").replace_with(_real_fetch)

    await checkout_existing_mr_branch(
        local_clone=clone,
        fork_url=str(fork),
        source_branch=branch,
        available_tools=[],
    )

    # HEAD equals the fetched remote head, not the stale local tip.
    assert "mr commit" in _git(clone, "log", "-1", "--format=%s")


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
    error = ExistingRebuildMrNotReusableError("boom", mr_url="http://mr", source_branch="branch-x")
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
        dependency_issue="RHEL-4",
        consolidated_issues=[SimpleNamespace(issue_key="RHEL-3")],
    )

    existing = _mr(
        description=(
            "Rebuild for RHEL-1 and RHEL-2.\n\n"
            "Dependency issue: RHEL-4\n\n"
            "### Resolved Jira Issues\n\n"
            "- [RHEL-1](https://issues.redhat.com/browse/RHEL-1)\n"
            "- [RHEL-2](https://issues.redhat.com/browse/RHEL-2)\n"
        )
    )

    folded = _fold_mr_issues_into_rebuild(existing, state)

    # RHEL-2 is the current issue, RHEL-3 already consolidated, RHEL-4 is the
    # dependency: only RHEL-1 folds in, and nothing is duplicated
    assert folded == ["RHEL-1", "RHEL-2"]
    assert [item.issue_key for item in state.consolidated_issues] == ["RHEL-3", "RHEL-1"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "retryable"),
    [
        (ExistingRebuildMrNotReusableError, True),
        (RebuildMrLookupError, True),
        (AmbiguousRebuildMrsError, False),
        (RebuildMrRewriteBlockedError, False),
    ],
)
async def test_reuse_errors_pass_through_the_workflow_unchanged(error, retryable):
    """BeeAI wraps plain exceptions in FrameworkError; ours must pass through.

    Without this, the specific except clauses in the queue handler never
    match and every failure is retried with the generic comment.
    """
    from beeai_framework.workflows import Workflow
    from pydantic import BaseModel

    class _State(BaseModel):
        pass

    def make():
        if error is AmbiguousRebuildMrsError:
            return error("boom", mrs=[])
        if error in (ExistingRebuildMrNotReusableError, RebuildMrRewriteBlockedError):
            return error("boom", mr_url="http://mr/1", source_branch="b")
        return error("boom")

    workflow = Workflow(_State, name="t")
    raised = make()

    async def _step(state):
        raise raised

    workflow.add_step("reuse_existing_mr", _step)
    with pytest.raises(error) as caught:
        await workflow.run(_State())

    assert caught.value is raised
    assert caught.value.retryable is retryable


@pytest.mark.asyncio
async def test_push_changes_uses_force_with_lease_when_given_a_sha():
    """A recorded remote head turns the force push into a leased push."""
    pushes = []

    async def _mock_run_tool(name, **kwargs):
        pushes.append((name, kwargs))

    flexmock(agent_tasks).should_receive("run_tool").replace_with(_mock_run_tool)

    await agent_tasks.push_changes(
        Path("/clone"), "https://gitlab.com/fork/pkg.git", "ymir-rebuild-RHEL-1", [], lease_sha="abc"
    )

    assert pushes[0][0] == "push_to_remote_repository"
    assert pushes[0][1]["lease_sha"] == "abc"
    assert pushes[0][1]["force"] is True


@pytest.mark.asyncio
async def test_missing_mr_sha_fails_safe():
    """A listing without a head SHA must not lead to an unverified rewrite."""
    from types import SimpleNamespace

    from ymir.agents.rebuild_agent import _checkout_mr_branch_for_rewrite

    state = SimpleNamespace(
        local_clone=Path("/clone"),
        fork_url="https://gitlab.com/fork/pkg.git",
        dist_git_branch="rhel-10.2",
        package="pkg",
    )
    existing = _mr(sha=None)

    async def _noop(*_args, **_kwargs):
        return None

    async def _head_sha(_clone):
        return "b" * 40

    flexmock(agent_tasks).should_receive("checkout_existing_mr_branch").replace_with(_noop)
    flexmock(agent_tasks).should_receive("head_sha").replace_with(_head_sha)

    with pytest.raises(ExistingRebuildMrNotReusableError, match="did not report a head SHA"):
        await _checkout_mr_branch_for_rewrite(existing, state, [])


@pytest.mark.asyncio
async def test_find_open_rebuild_mrs_skips_foreign_fork_mrs():
    """Only MRs whose source project is the shared fork are reusable."""
    ours = _mr()
    foreign = _mr(
        url=".../merge_requests/9",
        source_branch="ymir-rebuild-RHEL-777",
    )
    foreign["source_project_id"] = 99999

    async def _mock_run_tool(name, **kwargs):
        return [foreign, ours]

    flexmock(agent_tasks).should_receive("run_tool").replace_with(_mock_run_tool)

    result = await find_open_rebuild_mrs(
        "opentelemetry-collector",
        "rhel-10.2",
        available_tools=[],
        fork_project_id=12345,
    )

    assert [mr["source_branch"] for mr in result] == [ours["source_branch"]]


@pytest.mark.asyncio
async def test_find_open_rebuild_mrs_raises_when_source_project_cannot_be_verified():
    """A listing without a source project path must not be silently selected or skipped."""
    unverifiable = _mr()
    unverifiable["source_project_id"] = None

    async def _mock_run_tool(name, **kwargs):
        return [unverifiable]

    flexmock(agent_tasks).should_receive("run_tool").replace_with(_mock_run_tool)

    with pytest.raises(ValueError, match="did not report its source project"):
        await find_open_rebuild_mrs(
            "opentelemetry-collector",
            "rhel-10.2",
            available_tools=[],
            fork_project_id=12345,
        )


@pytest.mark.asyncio
async def test_checkout_existing_mr_branch_raises_on_show_ref_failure(tmp_path: Path):
    """A show-ref hard failure must not be mistaken for an absent branch."""
    from ymir.agents.tasks import checkout_existing_mr_branch as _checkout

    async def _mock_check_subprocess(cmd, cwd=None):
        return ("", "")

    async def _mock_run_subprocess(cmd, cwd=None):
        return (128, "", "fatal: not a git repository")

    async def _fail_run_tool(*_args, **_kwargs):
        raise AssertionError("the fetch must not run after a show-ref failure")

    flexmock(agent_tasks).should_receive("check_subprocess").replace_with(_mock_check_subprocess)
    flexmock(agent_tasks).should_receive("run_subprocess").replace_with(_mock_run_subprocess)
    flexmock(agent_tasks).should_receive("run_tool").replace_with(_fail_run_tool)

    with pytest.raises(RuntimeError, match="exit code 128"):
        await _checkout(
            local_clone=tmp_path,
            fork_url="https://gitlab.com/ymir-fork/rpms/pkg.git",
            source_branch="ymir-rebuild-RHEL-1",
            available_tools=[],
        )
