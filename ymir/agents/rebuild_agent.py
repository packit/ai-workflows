import asyncio
import json
import logging
import os
import sys
import traceback
from uuid import UUID, uuid4

from beeai_framework.errors import FrameworkError
from beeai_framework.workflows import Workflow
from pydantic import Field

import ymir.agents.tasks as tasks
from ymir.agents.constants import (
    I_AM_YMIR,
    ZSTREAM_TARGET_LABEL,
    MrDescription,
    format_jira_links_for_mr,
    format_zstream_branch_note,
    mr_description_footer,
)
from ymir.agents.log_agent import create_log_agent
from ymir.agents.log_agent import get_prompt as get_log_prompt
from ymir.agents.observability import setup_observability
from ymir.agents.package_update_steps import PackageUpdateState
from ymir.agents.tasks import InvalidConsolidationConfigError
from ymir.agents.title_agent import create_title_agent
from ymir.agents.title_agent import get_prompt as get_title_prompt
from ymir.agents.utils import (
    format_mr_triage_details,
    get_agent_execution_config,
    mcp_tools,
    render_template,
    resolve_chat_model_override,
    run_subprocess,
)
from ymir.common.base_utils import (
    fix_await,
    install_shutdown_handler,
    redis_client,
    run_task_loop,
    verify_no_sa_token,
)
from ymir.common.constants import JiraLabels, RedisQueues
from ymir.common.error_list import clear_resolved_errors
from ymir.common.issue_lock import (
    REBUILD_LOCK_KEY_PREFIX,
    issue_lock,
    waiting_issue_lock,
)
from ymir.common.logging_setup import configure_logging, current_jira_issue
from ymir.common.mock_repos import get_mock_local_tool_env
from ymir.common.models import (
    ConsolidatedIssue,
    ErrorData,
    ErrorListEntry,
    LogInputSchema,
    LogOutputSchema,
    RebuildData,
    RebuildOutputSchema,
    Task,
    TitleInputSchema,
    TitleOutputSchema,
)
from ymir.common.utils import init_sentry
from ymir.common.version_utils import detect_modular_issue

logger = logging.getLogger(__file__)
redis_logger = logging.getLogger("agent.redis")


class ExistingRebuildMrNotReusableError(FrameworkError):
    """An open rebuild MR exists for the package/branch but could not be reused.

    Raised when the MR's source branch cannot be fetched/checked out from the
    fork. Retriable: transient fetch failures are re-queued; once retries are
    exhausted, a clarification-needed warning is posted to Jira instead of
    silently opening a duplicate MR.
    """

    def __init__(self, message: str, *, mr_url: str, source_branch: str):
        self.mr_url = mr_url
        self.source_branch = source_branch
        super().__init__(message, is_retryable=True)


def existing_mr_not_reusable_comment(error: ExistingRebuildMrNotReusableError) -> str:
    """Clarification-needed warning posted when an existing MR cannot be reused."""
    return (
        "Ymir found an already-open rebuild MR for this package and branch "
        f"({error.mr_url}, branch `{error.source_branch}`), but could not reuse it: {error}. "
        "All retry attempts failed. Manual clarification is needed: please check the MR "
        "and its branch, then either extend the MR manually or retrigger the rebuild "
        "once the problem is resolved."
    )


class AmbiguousRebuildMrsError(FrameworkError):
    """Multiple open rebuild MRs exist for the same package and branch.

    Picking one silently could push rebuild commits to the wrong branch or
    MR — possibly one a human created and is curating. Not retriable: a
    clarification-needed warning is posted to Jira so a human can close the
    extra MRs (or explain which one to extend) before retriggering.
    """

    def __init__(self, message: str, *, mrs: list[dict[str, str]]):
        self.mrs = mrs
        super().__init__(message, is_retryable=False)


class RebuildMrLookupError(FrameworkError):
    """The lookup for existing open rebuild MRs failed.

    Retriable: the task is re-queued and the lookup re-run (transient
    GitLab/gateway failures usually clear up); once the queue retry budget
    is exhausted, a clarification-needed warning is posted to Jira instead
    of proceeding without the duplicate-MR check (which could open a
    duplicate MR or push to a branch that cannot be checked out later).
    """

    def __init__(self, message: str):
        super().__init__(message, is_retryable=True)


def rebuild_mr_lookup_failed_comment(error: RebuildMrLookupError) -> str:
    """Clarification-needed warning posted when the MR lookup keeps failing."""
    return (
        "Ymir could not look up already-open rebuild MRs for this package and "
        f"branch: {error}. All retry attempts failed. Manual clarification is "
        "needed: please check for already-open rebuild MRs for this package and "
        "branch, then either extend one of them manually or retrigger the rebuild "
        "once the problem is resolved."
    )


def ambiguous_rebuild_mrs_comment(error: AmbiguousRebuildMrsError) -> str:
    """Clarification-needed warning posted when multiple rebuild MRs are open."""
    listing = "\n".join(f"- {mr['url']} (branch `{mr['source_branch']}`)" for mr in error.mrs)
    return (
        "Ymir found multiple already-open rebuild MRs for this package and "
        "branch, so it cannot tell which one to extend:\n"
        f"{listing}\n\n"
        "Manual clarification is needed: please close the obsolete MRs (or "
        "otherwise reduce them to a single one), then retrigger the rebuild. "
        "Ymir will then extend the remaining MR instead of opening a duplicate."
    )


class RebuildMrRewriteBlockedError(FrameworkError):
    """The open rebuild MR cannot be rewritten into one consolidated commit.

    Raised when the MR branch carries commits not created by Ymir (a
    history rewrite would discard that work). Not retriable: a
    clarification-needed warning is posted to Jira so a
    human can decide what to do with the MR before
    retriggering.
    """

    def __init__(self, message: str, *, mr_url: str, source_branch: str):
        self.mr_url = mr_url
        self.source_branch = source_branch
        super().__init__(message, is_retryable=False)


def rebuild_mr_rewrite_blocked_comment(error: RebuildMrRewriteBlockedError) -> str:
    """Clarification-needed warning posted when the MR cannot be rewritten."""
    return (
        "Ymir found an already-open rebuild MR for this package and branch "
        f"({error.mr_url}, branch `{error.source_branch}`) that cannot be "
        f"extended with this issue: {error}\n\n"
        "Manual clarification is needed: please review the MR and decide how to "
        "include this issue (e.g. let the MR finish and retrigger this rebuild "
        "afterwards, or rework the MR manually), then retrigger the rebuild."
    )


async def _find_existing_rebuild_mr(state, gateway_tools) -> dict[str, str] | None:
    """Return the single open rebuild MR to reuse, or None when there is none.

    Raises RebuildMrLookupError when the lookup itself fails (do not proceed
    without the duplicate-MR check) and AmbiguousRebuildMrsError when more
    than one open rebuild MR exists (picking one silently could push commits
    to the wrong branch).
    """
    try:
        fork_project_id = await tasks.resolve_gitlab_project_id(state.fork_url, gateway_tools)
        existing_mrs = await tasks.find_open_rebuild_mrs(
            package=state.package,
            dist_git_branch=state.dist_git_branch,
            available_tools=gateway_tools,
            dist_git_namespace=state.dist_git_namespace,
            fork_project_id=fork_project_id,
        )
    except Exception as e:
        raise RebuildMrLookupError(
            f"Could not look up existing rebuild MRs for {state.package} on {state.dist_git_branch}: {e}"
        ) from e

    if not existing_mrs:
        return None

    if len(existing_mrs) > 1:
        raise AmbiguousRebuildMrsError(
            f"Found {len(existing_mrs)} open rebuild MRs for "
            f"{state.package} on {state.dist_git_branch}: " + ", ".join(mr["url"] for mr in existing_mrs),
            mrs=existing_mrs,
        )

    return existing_mrs[0]


async def _checkout_mr_branch_for_rewrite(existing: dict[str, str], state, gateway_tools) -> str:
    """Check out the MR branch, verify it can be safely rewritten, and reset it.

    The branch is fetched from the shared fork and its head compared with
    the MR's recorded head SHA (a mismatch means the MR originates in a
    different fork, or the branch changed since the listing). Its commits
    are inspected (every one must carry the Ymir marker — the MR footer
    invites maintainers to push to the branch, and a history rewrite would
    discard their work), then the branch is reset to the current dist-git
    branch tip so the normal flow regenerates a single consolidated rebuild
    commit on top of the latest target state.

    Returns the fetched remote head SHA, for the push lease. Raises
    ExistingRebuildMrNotReusableError when the branch cannot be fetched,
    does not match the MR, or cannot be inspected, and
    RebuildMrRewriteBlockedError when it carries commits not created by
    Ymir.
    """
    try:
        await tasks.checkout_existing_mr_branch(
            local_clone=state.local_clone,
            fork_url=state.fork_url,
            source_branch=existing["source_branch"],
            available_tools=gateway_tools,
        )
        fetched_head = await tasks.head_sha(state.local_clone)
    except Exception as e:
        # A duplicate MR must not be opened just because the existing one
        # could not be checked out — fail retriable and fall back to a
        # clarification warning, never to a silent duplicate.
        raise ExistingRebuildMrNotReusableError(
            f"Could not check out existing MR branch {existing['source_branch']}: {e}",
            mr_url=existing["url"],
            source_branch=existing["source_branch"],
        ) from e

    mr_sha = existing.get("sha")
    if not mr_sha:
        # Without the MR's head SHA the branch cannot be verified against
        # the MR (e.g. a gateway listing that does not report it) — fail
        # safe instead of rewriting an unverified branch.
        raise ExistingRebuildMrNotReusableError(
            f"The listing for existing MR {existing['url']} did not report "
            "a head SHA; its branch cannot be verified",
            mr_url=existing["url"],
            source_branch=existing["source_branch"],
        )

    if fetched_head != mr_sha:
        # The branch fetched from the shared fork is not the MR's branch:
        # either the MR comes from a different fork (a name collision), or
        # the branch was updated between listing and fetch. Retriable — a
        # retry re-lists the MR and re-fetches the matching head.
        raise ExistingRebuildMrNotReusableError(
            f"The branch fetched from the shared fork for existing MR "
            f"{existing['url']} (head {fetched_head[:12]}) does not match "
            f"the MR head ({mr_sha[:12]})",
            mr_url=existing["url"],
            source_branch=existing["source_branch"],
        )

    try:
        _base, mr_commits = await tasks.rebuild_mr_branch_commits(
            local_clone=state.local_clone,
            dist_git_branch=state.dist_git_branch,
        )
    except Exception as e:
        raise ExistingRebuildMrNotReusableError(
            f"Could not inspect the commits of existing MR branch {existing['source_branch']}: {e}",
            mr_url=existing["url"],
            source_branch=existing["source_branch"],
        ) from e

    for sha, message in mr_commits:
        if I_AM_YMIR not in message:
            raise RebuildMrRewriteBlockedError(
                f"branch {existing['source_branch']} carries commit "
                f"{sha[:12]} that was not created by Ymir — "
                "rewriting the branch would discard that work",
                mr_url=existing["url"],
                source_branch=existing["source_branch"],
            )

    # Reset to the current dist-git branch tip (not the historical
    # merge-base): the regenerated commit must sit on the latest target
    # state, exactly like the non-reuse flow.
    await tasks.reset_branch_to(state.local_clone, state.dist_git_branch)
    return fetched_head


def _fold_mr_issues_into_rebuild(existing: dict[str, str], state) -> list[str]:
    """Carry the issues the existing MR already resolves as consolidated siblings.

    The regenerated commit, changelog entry, and MR description then cover
    them together with the new issue. Returns the folded issue keys.
    """
    old_issues = MrDescription.parse(existing["description"]).issues
    known = {
        state.jira_issue,
        state.dependency_issue,
        *(item.issue_key for item in state.consolidated_issues),
    }
    state.consolidated_issues.extend(
        ConsolidatedIssue(issue_key=issue) for issue in old_issues if issue not in known
    )
    return old_issues


async def _clear_rebuild_resolved_errors(
    redis_conn,
    rebuild_data: RebuildData,
    queue: str,
    *,
    target_branch: str,
    dry_run: bool,
) -> None:
    """Clear prior rebuild errors for the primary issue and each resolved sibling."""
    await clear_resolved_errors(
        redis_conn,
        rebuild_data.all_jira_issues,
        queue,
        target_branch=target_branch,
        dry_run=dry_run,
    )


async def main() -> None:
    verify_no_sa_token()

    init_sentry()

    configure_logging(level=logging.INFO, buffer_size=int(os.getenv("LOG_BUFFER_SIZE", 0)))
    resolve_chat_model_override("rebuild")

    span_processor = setup_observability(os.environ["COLLECTOR_ENDPOINT"])

    dry_run = os.getenv("DRY_RUN", "False").lower() == "true"

    class State(PackageUpdateState):
        rebuild_success: bool = Field(default=False)
        rebuild_error: str | None = Field(default=None)
        cve_id: str | None = Field(default=None)
        fix_version: str | None = Field(default=None)
        justification: str | None = Field(default=None)
        triage_summary: str | None = Field(default=None)
        dependency_issue: str | None = Field(default=None)
        dependency_component: str | None = Field(default=None)
        consolidated_issues: list[ConsolidatedIssue] = Field(default_factory=list)
        consolidation_summary: str | None = Field(default=None)
        side_tag: str | None = Field(default=None)
        existing_mr: dict[str, str] | None = Field(default=None)
        existing_mr_head_sha: str | None = Field(
            default=None,
            description="Remote head of the reused MR branch, recorded for the push lease",
        )

    async def run_workflow(
        package,
        dist_git_branch,
        jira_issue,
        cve_id=None,
        fix_version=None,
        justification=None,
        triage_summary=None,
        dependency_issue=None,
        dependency_component=None,
        consolidated_issues=None,
        consolidation_summary=None,
        side_tag=None,
        user_triggered=False,
        redis_conn=None,
        dist_git_namespace=None,
        workspace_id: UUID | None = None,
        is_modular_issue=False,
        defer_failure_comment=False,
    ):
        workspace_id = workspace_id or uuid4()
        local_tool_options = {"working_directory": None}
        if mock_env := get_mock_local_tool_env(jira_issue):
            local_tool_options["env"] = mock_env

        async with mcp_tools(
            os.environ["MCP_GATEWAY_URL"],
            call_meta={"jira_issue": jira_issue, "workspace_id": str(workspace_id)},
        ) as gateway_tools:
            log_agent = create_log_agent(gateway_tools, local_tool_options)

            workflow = Workflow(State, name="RebuildWorkflow")

            async def change_jira_status(state):
                if dry_run:
                    logger.info(f"Dry run: skipping Jira status change of {state.jira_issue} to In Progress")
                    return "fork_and_prepare_dist_git"
                # tasks.change_jira_status further gates the write on
                # JIRA_ALLOW_STATUS_CHANGES; nothing else to check here.
                try:
                    await tasks.change_jira_status(
                        jira_issue=state.jira_issue,
                        status="In Progress",
                        available_tools=gateway_tools,
                    )
                except Exception as status_error:
                    logger.warning(f"Failed to change status for {state.jira_issue}: {status_error}")
                return "fork_and_prepare_dist_git"

            async def fork_and_prepare_dist_git(state):
                (
                    state.local_clone,
                    state.update_branch,
                    state.fork_url,
                    _,
                    state.zstream_branch_created,
                    state.zstream_branch_warning,
                ) = await tasks.fork_and_prepare_dist_git(
                    jira_issue=state.jira_issue,
                    package=state.package,
                    dist_git_branch=state.dist_git_branch,
                    available_tools=gateway_tools,
                    agent_type="Rebuild",
                    workspace_id=state.workspace_id,
                    dist_git_namespace=state.dist_git_namespace,
                )
                local_tool_options["working_directory"] = state.local_clone
                state.spec_name = tasks.find_spec(state.local_clone, state.package)
                return "reuse_existing_mr"

            async def reuse_existing_mr(state):
                """Extend an already-open rebuild MR instead of opening a duplicate.

                A Jira issue filed after the first rebuild MR was opened would
                otherwise get its own branch and MR for the same package and
                target branch. The MR is rewritten into a single consolidated
                rebuild commit (one release bump, one changelog entry, one
                build covering the old and new issues), matching what
                triage-level consolidation produces.
                """
                existing = await _find_existing_rebuild_mr(state, gateway_tools)
                if existing is None:
                    return "update_release"

                # Both a fresh reuse and a rerun of the issue that owns the
                # MR go through the same verification and rewrite: the
                # branch is fetched from the shared fork, its head is
                # checked against the MR's recorded head SHA, its commits
                # are verified to be Ymir's, and it is reset to the dist-git
                # tip. The previously folded issues are folded again so
                # they survive the regenerated commit and description.
                fetched_head = await _checkout_mr_branch_for_rewrite(existing, state, gateway_tools)

                state.existing_mr = existing
                state.existing_mr_head_sha = fetched_head
                state.update_branch = existing["source_branch"]
                old_issues = _fold_mr_issues_into_rebuild(existing, state)

                logger.info(
                    f"Reusing existing rebuild MR {existing['url']} "
                    f"(branch {existing['source_branch']}) for {state.jira_issue}: "
                    f"rewriting it as a single commit covering {old_issues}"
                )
                return "update_release"

            async def update_release(state):
                try:
                    await tasks.update_release(
                        local_clone=state.local_clone,
                        package=state.package,
                        dist_git_branch=state.dist_git_branch,
                        rebase=False,
                        available_tools=gateway_tools,
                    )
                except Exception as e:
                    logger.warning(f"Error updating release: {e}")
                    state.rebuild_success = False
                    state.rebuild_error = f"Could not update release: {e}"
                    return "comment_in_jira"
                return "stage_changes"

            def _all_dependency_components(state):
                components = set()
                if state.dependency_component:
                    components.add(state.dependency_component)
                for item in state.consolidated_issues:
                    if item.dependency_component:
                        components.add(item.dependency_component)
                return sorted(components)

            def _all_dependency_issues(state):
                issues = set()
                if state.dependency_issue:
                    issues.add(state.dependency_issue)
                for item in state.consolidated_issues:
                    if item.dependency_issue:
                        issues.add(item.dependency_issue)
                return sorted(issues)

            async def run_log_agent(state):
                all_issues = [state.jira_issue] + [item.issue_key for item in state.consolidated_issues]
                issues_str = ", ".join(all_issues)
                dep_components = _all_dependency_components(state)

                if dep_components:
                    deps_str = ", ".join(dep_components)
                    summary = (
                        f"Rebuild of {state.package} for {issues_str} "
                        f"against updated {deps_str}. "
                        "The changelog entry and commit title MUST mention "
                        f"{deps_str}."
                    )
                else:
                    summary = f"Rebuild of {state.package} against updated dependencies for {issues_str}."

                if redis_conn is not None and not dry_run:

                    async def generate_title(jira_summary):
                        response = await create_title_agent().run(
                            render_template(
                                get_title_prompt(),
                                TitleInputSchema(
                                    jira_summary=jira_summary,
                                    changes_summary=summary,
                                ),
                            ),
                            expected_output=TitleOutputSchema,
                            **get_agent_execution_config(),
                        )
                        return TitleOutputSchema.model_validate_json(response.last_message.text).title

                    state.canonical_title = await tasks.resolve_current_canonical_mr_title(
                        redis_conn,
                        available_tools=gateway_tools,
                        package=state.package,
                        jira_issue=state.jira_issue,
                        cve_id=state.cve_id,
                        jira_issues=[item.issue_key for item in state.consolidated_issues],
                        consolidated_cve_ids={
                            item.issue_key: item.cve_id for item in state.consolidated_issues
                        },
                        generate_title=generate_title,
                    )
                if state.canonical_title and not tasks.canonical_title_mentions_components(
                    state.canonical_title, dep_components
                ):
                    logger.warning(
                        "Canonical rebuild title for %s omits dependency components %s; "
                        "using normal title generation",
                        state.jira_issue,
                        dep_components,
                    )
                    state.canonical_title = None
                if state.canonical_title:
                    state.changelog_entry_count = tasks.changelog_entry_count(
                        state.local_clone, state.package
                    )

                response = await log_agent.run(
                    render_template(
                        get_log_prompt(),
                        LogInputSchema(
                            jira_issue=issues_str,
                            changes_summary=summary,
                            canonical_title=(
                                tasks.escape_rpm_changelog_text(state.canonical_title)
                                if state.canonical_title
                                else None
                            ),
                        ),
                    ),
                    expected_output=LogOutputSchema,
                    **get_agent_execution_config(),
                )
                state.log_result = LogOutputSchema.model_validate_json(response.last_message.text)
                if state.canonical_title:
                    state.log_result.title = state.canonical_title
                    tasks.ensure_canonical_changelog_title(
                        state.local_clone,
                        state.package,
                        state.canonical_title,
                        state.changelog_entry_count,
                        all_issues,
                    )
                return "stage_changes"

            async def stage_changes(state):
                try:
                    await tasks.stage_changes(
                        local_clone=state.local_clone,
                        files_to_commit=[state.spec_name],
                    )
                except Exception as e:
                    logger.warning(f"Error staging changes: {e}")
                    state.rebuild_success = False
                    state.rebuild_error = f"Could not stage changes: {e}"
                    return "comment_in_jira"
                if state.log_result:
                    return "commit_push_and_open_mr"
                return "run_log_agent"

            async def commit_push_and_open_mr(state):
                try:
                    # Check if anything is actually staged
                    exit_code, _, _ = await run_subprocess(
                        ["git", "diff", "--cached", "--quiet"],
                        cwd=state.local_clone,
                    )
                    is_empty_commit = (
                        exit_code == 0
                    )  # exit code 0 means no staged changes, so commit would be empty

                    dep_components = _all_dependency_components(state)
                    if dep_components:
                        header = "Dependencies" if len(dep_components) > 1 else "Dependency"
                        dep_text = f"{header}: {', '.join(dep_components)}\n"
                    else:
                        dep_text = ""

                    dep_issues = _all_dependency_issues(state)
                    if dep_issues:
                        dep_issues_header = "Dependency issues" if len(dep_issues) > 1 else "Dependency issue"
                        dep_issues_text = f"{dep_issues_header}: {', '.join(dep_issues)}\n"
                    else:
                        dep_issues_text = ""

                    all_issues = [state.jira_issue] + [ci.issue_key for ci in state.consolidated_issues]
                    resolves_text = "Resolves: " + ", ".join(all_issues)
                    jira_links_text = format_jira_links_for_mr(all_issues)

                    side_tag_text = f"\nside-tag: {state.side_tag}\n" if state.side_tag else ""

                    consolidation_text = ""
                    if state.consolidation_summary:
                        consolidation_text = (
                            f"\nSibling consolidation analysis:\n{state.consolidation_summary}\n"
                        )

                    triage_details_text = format_mr_triage_details(state.justification, state.triage_summary)
                    branch_note = format_zstream_branch_note(
                        state.zstream_branch_created, state.zstream_branch_warning
                    )

                    mr_body = (
                        f"{state.log_result.description}\n\n"
                        f"{dep_text}"
                        f"{dep_issues_text}"
                        f"{jira_links_text}"
                        f"{side_tag_text}\n"
                        f"{triage_details_text}"
                        f"{consolidation_text}"
                        f"\n\n{branch_note}"
                    )
                    # The reused MR keeps its title; the description is
                    # regenerated because the single consolidated commit
                    # (all_issues covers the old MR's issues too) replaces the
                    # old content entirely.
                    mr_title = (
                        state.existing_mr["title"] if state.existing_mr else None
                    ) or state.log_result.title
                    mr_description = mr_body + mr_description_footer(state.package, all_issues)

                    (
                        state.merge_request_url,
                        state.merge_request_newly_created,
                    ) = await tasks.commit_push_and_open_mr(
                        local_clone=state.local_clone,
                        commit_message=(
                            f"{state.log_result.title}\n\n"
                            f"{state.log_result.description}\n\n"
                            f"{dep_text}"
                            f"{resolves_text}\n\n"
                            f"This commit was created {I_AM_YMIR}\n\n"
                            "Assisted-by: Ymir\n"
                        ),
                        fork_url=state.fork_url,
                        dist_git_branch=state.dist_git_branch,
                        update_branch=state.update_branch,
                        mr_title=mr_title,
                        mr_description=mr_description,
                        available_tools=gateway_tools,
                        commit_only=dry_run,
                        allow_empty=is_empty_commit,
                        lease_sha=state.existing_mr_head_sha,
                        labels=["ymir_rebuild"]
                        + (
                            [ZSTREAM_TARGET_LABEL]
                            if await tasks.needs_zstream_target_label(
                                state.dist_git_branch, state.fix_version
                            )
                            else []
                        ),
                        package=state.package,
                    )
                    state.rebuild_success = True
                except Exception as e:
                    logger.warning(f"Error committing and opening MR: {e}")
                    state.merge_request_url = None
                    state.rebuild_success = False
                    state.rebuild_error = f"Could not commit and open MR: {e}"
                return "submit_consolidation_job"

            async def submit_consolidation_job(state):
                if (
                    not state.merge_request_url
                    or not state.rebuild_success
                    or not state.merge_request_newly_created
                ):
                    return "comment_in_jira"

                if is_modular_issue:
                    logger.info(
                        "Modular issue %s — skipping consolidation job",
                        state.jira_issue,
                    )
                    return "comment_in_jira"

                try:
                    await tasks.try_submit_consolidation_job(
                        state.package,
                        state.dist_git_branch,
                        gateway_tools,
                        redis_conn,
                    )
                except InvalidConsolidationConfigError as e:
                    logger.warning("Invalid consolidation config for %s: %s", state.package, e)
                except Exception as e:
                    logger.warning("Failed to submit consolidation job: %s", e)

                return "comment_in_jira"

            async def comment_in_jira(state):
                if dry_run:
                    return Workflow.END
                if not state.rebuild_success and defer_failure_comment:
                    return Workflow.END
                if state.rebuild_success:
                    comment_text = (
                        state.merge_request_url
                        if state.merge_request_url
                        else "Rebuild completed successfully"
                    )
                    is_error = False
                else:
                    comment_text = f"Agent failed to perform a rebuild: {state.rebuild_error}"
                    is_error = True
                logger.info(f"Result to be put in Jira comment: {comment_text}")

                all_issues = [state.jira_issue] + [item.issue_key for item in state.consolidated_issues]
                for issue_key in dict.fromkeys(all_issues):
                    try:
                        await tasks.comment_in_jira(
                            jira_issue=issue_key,
                            agent_type="Rebuild",
                            comment_text=comment_text,
                            is_error=is_error,
                            available_tools=gateway_tools,
                            user_triggered=user_triggered,
                        )
                    except Exception as e:
                        logger.warning(f"Failed to comment on issue {issue_key}: {e}")
                return Workflow.END

            workflow.add_step("change_jira_status", change_jira_status)
            workflow.add_step("fork_and_prepare_dist_git", fork_and_prepare_dist_git)
            workflow.add_step("reuse_existing_mr", reuse_existing_mr)
            workflow.add_step("update_release", update_release)
            workflow.add_step("stage_changes", stage_changes)
            workflow.add_step("run_log_agent", run_log_agent)
            workflow.add_step("commit_push_and_open_mr", commit_push_and_open_mr)
            workflow.add_step("submit_consolidation_job", submit_consolidation_job)
            workflow.add_step("comment_in_jira", comment_in_jira)

            response = await workflow.run(
                State(
                    package=package,
                    dist_git_branch=dist_git_branch,
                    dist_git_namespace=dist_git_namespace,
                    jira_issue=jira_issue,
                    workspace_id=workspace_id,
                    cve_id=cve_id,
                    fix_version=fix_version,
                    justification=justification,
                    triage_summary=triage_summary,
                    dependency_issue=dependency_issue,
                    dependency_component=dependency_component,
                    consolidated_issues=consolidated_issues or [],
                    consolidation_summary=consolidation_summary,
                    side_tag=side_tag,
                ),
            )
            return response.state

    # Direct mode: run with environment variables
    if (
        (package := os.getenv("PACKAGE", None))
        and (branch := os.getenv("BRANCH", None))
        and (jira_issue := os.getenv("JIRA_ISSUE", None))
    ):
        dependency_issue = os.getenv("DEPENDENCY_ISSUE", None)
        dependency_component = os.getenv("DEPENDENCY_COMPONENT", None)
        consolidated_raw = os.getenv("CONSOLIDATED_ISSUES", None)
        consolidated_issues = json.loads(consolidated_raw) if consolidated_raw else None
        logger.info("Running in direct mode with environment variables")
        with span_processor.start_transaction(jira_issue, workflow="RebuildWorkflow"):
            state = await run_workflow(
                package=package,
                dist_git_branch=branch,
                jira_issue=jira_issue,
                cve_id=os.getenv("CVE_ID"),
                fix_version=os.getenv("FIX_VERSION"),
                justification=os.getenv("JUSTIFICATION", None),
                triage_summary=os.getenv("TRIAGE_SUMMARY", None),
                dependency_issue=dependency_issue,
                dependency_component=dependency_component,
                consolidated_issues=consolidated_issues,
            )
            logger.info(f"Direct run completed: success={state.rebuild_success}")
        return

    # Queue mode
    logger.info("Starting rebuild agent in queue mode")
    max_concurrent_tasks = int(os.getenv("MAX_CONCURRENT_TASKS", 1))
    async with redis_client(os.environ["REDIS_URL"]) as redis:
        max_retries = int(os.getenv("MAX_RETRIES", 3))
        container_version = os.getenv("CONTAINER_VERSION", "c10s")
        rebuild_queue = RedisQueues.get_rebuild_queue_for_container(container_version)
        # Priority twin: ymir_todo-triggered tasks are served before normal ones.
        rebuild_queue_todo = RedisQueues.priority_twin(rebuild_queue)
        redis_logger.info(
            f"Connected to Redis, max retries set to {max_retries}, "
            f"listening to queues: [{rebuild_queue_todo}, {rebuild_queue}]"
        )

        async def process_task(payload):
            try:
                task = Task.model_validate_json(payload)
            except Exception as e:
                logger.error(f"Failed to parse task payload, skipping: {e}")
                error_id = await fix_await(redis.incr(RedisQueues.ERROR_ID_COUNTER.value))
                entry = ErrorListEntry(
                    error_id=error_id,
                    error=ErrorData(details=f"Malformed task payload: {e}", jira_issue="unknown"),
                )
                await fix_await(redis.lpush(RedisQueues.ERROR_LIST.value, entry.model_dump_json()))
                return

            try:
                triage_state = task.metadata
                rebuild_data = RebuildData.model_validate(triage_state["triage_result"]["data"])
                current_jira_issue.set(rebuild_data.jira_issue)
            except Exception as e:
                # Task itself parsed fine — keep it (and its queue) on the error
                # entry so it can be requeued once the metadata/schema issue is fixed.
                logger.error(f"Failed to parse task metadata, skipping: {e}")
                error_id = await fix_await(redis.incr(RedisQueues.ERROR_ID_COUNTER.value))
                entry = ErrorListEntry(
                    error_id=error_id,
                    queue=rebuild_queue_todo if task.user_triggered else rebuild_queue,
                    task=task,
                    error=ErrorData(
                        details=f"Malformed task metadata: {e}",
                        jira_issue=task.metadata.get("jira_issue", "unknown"),
                    ),
                )
                await fix_await(redis.lpush(RedisQueues.ERROR_LIST.value, entry.model_dump_json()))
                return

            requeue = None
            async with issue_lock(
                redis, rebuild_data.jira_issue, prefix=REBUILD_LOCK_KEY_PREFIX
            ) as lock_token:
                if lock_token is None:
                    logger.info(
                        "Issue %s is already locked by another worker; dropping duplicate",
                        rebuild_data.jira_issue,
                    )
                    return
                requeue = await _process_rebuild_locked(task, triage_state, rebuild_data)
            if requeue is not None:
                await fix_await(redis.lpush(requeue[0], requeue[1]))

        async def _process_rebuild_locked(task, triage_state, rebuild_data) -> tuple[str, str] | None:
            dist_git_branch = triage_state["target_branch"]
            dist_git_namespace = triage_state.get("dist_git_namespace")
            user_triggered = task.user_triggered
            _modular = detect_modular_issue(
                jira_summary=triage_state.get("jira_summary"),
                raw_downstream_component=triage_state.get("raw_downstream_component"),
                downstream_component=triage_state.get("downstream_component"),
            )
            if _modular:
                logger.info(
                    "Modular check for %s: jira_summary=%r, downstream_component=%r, result=%s — "
                    "MR consolidation will be skipped for this rebuild",
                    rebuild_data.jira_issue,
                    triage_state.get("jira_summary"),
                    triage_state.get("downstream_component"),
                    _modular,
                )

            logger.info(
                f"Processing rebuild for package: {rebuild_data.package}, "
                f"JIRA: {rebuild_data.jira_issue}, branch: {dist_git_branch}, "
                f"attempt: {task.attempts + 1}"
                + (" (user-triggered via ymir_todo)" if user_triggered else "")
            )

            async def retry(
                task,
                error: ErrorData,
                comment_text=None,
                rebuild_data=rebuild_data,
                user_triggered=user_triggered,
                retryable: bool = True,
            ) -> tuple[str, str] | None:
                """Handle a failed task by re-queuing or finalizing.

                ``comment_text`` is consumed only after the outer queue retry
                budget is exhausted.

                Returns ``(queue, payload)`` when the task should be
                re-queued.  The caller must push the payload **after**
                releasing the issue lock to avoid a race where another
                worker picks up the task while the lock is still held.
                """
                task.attempts += 1
                retry_queue = rebuild_queue_todo if task.user_triggered else rebuild_queue
                if retryable and task.attempts < max_retries:
                    logger.warning(
                        f"Task failed (attempt {task.attempts}/{max_retries}), "
                        f"re-queuing for retry: {rebuild_data.jira_issue}"
                    )
                    return (retry_queue, task.model_dump_json())
                # Final attempt exhausted — mark errored and stop retrying.
                logger.error(
                    f"Task failed after {task.attempts} attempt(s), "
                    f"moving to error list: {rebuild_data.jira_issue}"
                )
                for issue_key in dict.fromkeys(rebuild_data.all_jira_issues):
                    try:
                        await tasks.set_jira_labels(
                            jira_issue=issue_key,
                            labels_to_add=[JiraLabels.REBUILD_ERRORED.value],
                            labels_to_remove=[JiraLabels.TRIAGED_REBUILD.value],
                            dry_run=dry_run,
                            user_triggered=user_triggered,
                        )
                    except Exception as e:
                        logger.warning(f"Failed to set labels on {issue_key}: {e}")
                # Post failure feedback to Jira once, here on the final attempt
                # only — never for intermediate retries.
                if comment_text and not dry_run:
                    try:
                        async with mcp_tools(
                            os.environ["MCP_GATEWAY_URL"],
                            call_meta={"jira_issue": rebuild_data.jira_issue},
                        ) as gateway_tools:
                            for issue_key in dict.fromkeys(rebuild_data.all_jira_issues):
                                try:
                                    await tasks.post_terminal_error_comment(
                                        jira_issue=issue_key,
                                        agent_type="Rebuild",
                                        comment_text=comment_text,
                                        available_tools=gateway_tools,
                                    )
                                except Exception as comment_error:
                                    logger.warning(
                                        f"Failed to post final rebuild failure comment for "
                                        f"{issue_key}: {comment_error}"
                                    )
                    except Exception as gateway_error:
                        logger.warning(
                            f"Failed to connect to MCP gateway for final rebuild failure comment: "
                            f"{gateway_error}"
                        )
                error_id = await fix_await(redis.incr(RedisQueues.ERROR_ID_COUNTER.value))
                entry = ErrorListEntry(error_id=error_id, queue=retry_queue, task=task, error=error)
                await fix_await(redis.lpush(RedisQueues.ERROR_LIST.value, entry.model_dump_json()))
                return None

            try:
                with span_processor.start_transaction(rebuild_data.jira_issue, workflow="RebuildWorkflow"):
                    # Serialize rebuilds per package/branch: two rebuild agents
                    # running in parallel for the same package would race past
                    # the existing-MR lookup and open duplicate MRs. The second
                    # run waits here, then finds and extends the first run's MR.
                    async with waiting_issue_lock(
                        redis,
                        f"{rebuild_data.package}:{dist_git_branch}",
                        prefix="lock:rebuild-package:",
                    ) as lock_acquired:
                        if not lock_acquired:
                            # Without ownership of the package/branch lock,
                            # proceeding could open a duplicate MR — requeue
                            # instead (the lock is held or Redis is down).
                            raise RuntimeError(
                                "Could not acquire the rebuild lock for "
                                f"{rebuild_data.package}:{dist_git_branch} "
                                "(busy or Redis unreachable); requeueing"
                            )
                        state = await run_workflow(
                            package=rebuild_data.package,
                            dist_git_branch=dist_git_branch,
                            jira_issue=rebuild_data.jira_issue,
                            cve_id=rebuild_data.cve_id,
                            fix_version=rebuild_data.fix_version,
                            justification=rebuild_data.justification,
                            triage_summary=rebuild_data.triage_summary,
                            dependency_issue=rebuild_data.dependency_issue,
                            dependency_component=rebuild_data.dependency_component,
                            consolidated_issues=rebuild_data.consolidated_issues,
                            consolidation_summary=rebuild_data.consolidation_summary,
                            side_tag=rebuild_data.side_tag,
                            user_triggered=user_triggered,
                            redis_conn=redis,
                            dist_git_namespace=dist_git_namespace,
                            workspace_id=task.execution_id,
                            is_modular_issue=_modular,
                            defer_failure_comment=True,
                        )
                    logger.info(
                        f"Rebuild processing completed for {rebuild_data.jira_issue}, "
                        f"success: {state.rebuild_success}"
                    )

            except tasks.ZstreamBranchPolicyRejected as e:
                logger.warning(f"Z-stream branch creation blocked for {rebuild_data.jira_issue}: {e.message}")
                return await retry(
                    task,
                    ErrorData(details=e.triage_details, jira_issue=rebuild_data.jira_issue),
                    comment_text=e.message,
                    retryable=False,
                )
            except RebuildMrLookupError as e:
                logger.warning(f"Existing rebuild MR lookup failed for {rebuild_data.jira_issue}: {e}")
                return await retry(
                    task,
                    ErrorData(details=str(e), jira_issue=rebuild_data.jira_issue),
                    comment_text=rebuild_mr_lookup_failed_comment(e),
                    retryable=True,
                )
            except AmbiguousRebuildMrsError as e:
                logger.warning(f"Multiple open rebuild MRs for {rebuild_data.jira_issue}: {e}")
                return await retry(
                    task,
                    ErrorData(details=str(e), jira_issue=rebuild_data.jira_issue),
                    comment_text=ambiguous_rebuild_mrs_comment(e),
                    retryable=False,
                )
            except RebuildMrRewriteBlockedError as e:
                logger.warning(f"Existing rebuild MR cannot be rewritten for {rebuild_data.jira_issue}: {e}")
                return await retry(
                    task,
                    ErrorData(details=str(e), jira_issue=rebuild_data.jira_issue),
                    comment_text=rebuild_mr_rewrite_blocked_comment(e),
                    retryable=False,
                )
            except ExistingRebuildMrNotReusableError as e:
                logger.warning(f"Existing rebuild MR not reusable for {rebuild_data.jira_issue}: {e}")
                return await retry(
                    task,
                    ErrorData(details=str(e), jira_issue=rebuild_data.jira_issue),
                    comment_text=existing_mr_not_reusable_comment(e),
                    retryable=True,
                )
            except Exception as e:
                error = "".join(traceback.format_exception(e))
                logger.error(f"Exception during rebuild processing for {rebuild_data.jira_issue}: {error}")
                reason = e.explain() if isinstance(e, FrameworkError) else e
                return await retry(
                    task,
                    ErrorData(details=error, jira_issue=rebuild_data.jira_issue),
                    comment_text=f"Agent failed to perform a rebuild: {reason}",
                )
            else:
                if state.rebuild_success:
                    logger.info(f"Rebuild successful for {rebuild_data.jira_issue}, adding to completed list")
                    for issue_key in dict.fromkeys(rebuild_data.all_jira_issues):
                        try:
                            await tasks.set_jira_labels(
                                jira_issue=issue_key,
                                labels_to_add=[JiraLabels.REBUILT.value],
                                labels_to_remove=[
                                    JiraLabels.TRIAGED_REBUILD.value,
                                    JiraLabels.REBUILD_ERRORED.value,
                                    JiraLabels.REBUILD_FAILED.value,
                                ],
                                dry_run=dry_run,
                                user_triggered=user_triggered,
                            )
                        except Exception as e:
                            logger.warning(f"Failed to set labels on {issue_key}: {e}")
                    await fix_await(
                        redis.lpush(
                            RedisQueues.COMPLETED_REBUILD_LIST.value,
                            RebuildOutputSchema(
                                success=True,
                                merge_request_url=state.merge_request_url,
                            ).model_dump_json(),
                        )
                    )
                    await _clear_rebuild_resolved_errors(
                        redis,
                        rebuild_data,
                        rebuild_queue,
                        target_branch=dist_git_branch,
                        dry_run=dry_run,
                    )
                else:
                    logger.warning(f"Rebuild failed for {rebuild_data.jira_issue}: {state.rebuild_error}")
                    for issue_key in dict.fromkeys(rebuild_data.all_jira_issues):
                        try:
                            await tasks.set_jira_labels(
                                jira_issue=issue_key,
                                labels_to_add=[JiraLabels.REBUILD_FAILED.value],
                                labels_to_remove=[JiraLabels.TRIAGED_REBUILD.value],
                                dry_run=dry_run,
                                user_triggered=user_triggered,
                            )
                        except Exception as e:
                            logger.warning(f"Failed to set labels on {issue_key}: {e}")
                    comment_text = (
                        f"Agent failed to perform a rebuild: {state.rebuild_error or 'Unknown rebuild error'}"
                    )
                    return await retry(
                        task,
                        ErrorData(
                            details=state.rebuild_error or "Unknown rebuild error",
                            jira_issue=rebuild_data.jira_issue,
                        ),
                        comment_text=comment_text,
                    )

        shutdown_event = asyncio.Event()
        install_shutdown_handler(asyncio.get_running_loop(), shutdown_event)
        await run_task_loop(
            redis,
            [rebuild_queue_todo, rebuild_queue],
            process_task,
            max_concurrent=max_concurrent_tasks,
            shutdown_event=shutdown_event,
        )


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except FrameworkError as e:
        traceback.print_exception(e)
        sys.exit(1)
