import asyncio
import logging
import os
import shutil
import sys
import traceback
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from beeai_framework.errors import FrameworkError
from beeai_framework.memory import UnconstrainedMemory
from beeai_framework.middleware.trajectory import GlobalTrajectoryMiddleware
from beeai_framework.tools import Tool
from beeai_framework.workflows import Workflow
from pydantic import Field

import ymir.agents.tasks as tasks
from ymir.agents.build_agent import build_tool_name, run_build, use_konflux_backend
from ymir.agents.constants import (
    I_AM_YMIR,
    ZSTREAM_TARGET_LABEL,
    format_jira_links_for_mr,
    format_zstream_branch_note,
    mr_description_footer,
)
from ymir.agents.log_agent import create_log_agent
from ymir.agents.log_agent import get_prompt as get_log_prompt
from ymir.agents.observability import setup_observability
from ymir.agents.package_update_steps import PackageUpdateState, build_mr_note
from ymir.agents.reasoning_agent import ReasoningAgent
from ymir.agents.rebase_consolidation import (
    add_jira_tickets_to_latest_changelog_entry,
    changelog_entry_headers,
    find_triaged_rebase_siblings,
    get_rebase_primary_issue,
    has_new_latest_changelog_entry,
    is_sibling_link_stale,
    uses_autochangelog,
)
from ymir.agents.title_agent import create_title_agent
from ymir.agents.title_agent import get_prompt as get_title_prompt
from ymir.agents.utils import (
    check_subprocess,
    format_mr_triage_details,
    get_agent_execution_config,
    get_chat_model,
    get_tool_call_checker_config,
    is_reasoning_enabled,
    mcp_tools,
    render_template,
    resolve_chat_model_override,
    run_tool,
    wrap_details,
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
from ymir.common.issue_lock import REBASE_LOCK_KEY_PREFIX, issue_lock
from ymir.common.logging_setup import configure_logging, current_jira_issue, get_trajectory_writeable
from ymir.common.mock_repos import get_mock_local_tool_env
from ymir.common.models import (
    BuildInputSchema,
    ConsolidatedIssue,
    ErrorData,
    ErrorListEntry,
    LogInputSchema,
    LogOutputSchema,
    RebaseData,
    RebaseInputSchema,
    RebaseOutputSchema,
    Task,
    TitleInputSchema,
    TitleOutputSchema,
)
from ymir.common.utils import init_sentry
from ymir.common.version_utils import detect_modular_issue, parse_module_stream
from ymir.tools.unprivileged.commands import RunShellCommandTool
from ymir.tools.unprivileged.filesystem import GetCWDTool, RemoveTool
from ymir.tools.unprivileged.text import (
    CreateTool,
    InsertAfterSubstringTool,
    InsertTool,
    SearchTextTool,
    StrReplaceTool,
    ViewTool,
)
from ymir.tools.unprivileged.wicked_git import BuildSrpmTool, RunPackagePrepTool

logger = logging.getLogger(__file__)
redis_logger = logging.getLogger("agent.redis")


def _consolidated_issue_keys(
    primary_issue: str,
    consolidated_issues: list[ConsolidatedIssue],
) -> list[str]:
    """Return the primary Jira key followed by unique consolidated sibling keys."""
    return list(dict.fromkeys([primary_issue] + [item.issue_key for item in consolidated_issues]))


async def _clear_rebase_resolved_errors(
    redis_conn,
    rebase_data: RebaseData,
    queue: str,
    *,
    target_branch: str,
    dry_run: bool,
) -> None:
    """Clear prior rebase errors for the primary issue and each resolved sibling."""
    await clear_resolved_errors(
        redis_conn,
        _consolidated_issue_keys(rebase_data.jira_issue, rebase_data.consolidated_issues),
        queue,
        target_branch=target_branch,
        dry_run=dry_run,
    )


def get_instructions() -> str:
    return render_template("rebase/instructions.j2")


def get_prompt() -> str:
    return "rebase/prompt.j2"


def create_rebase_agent(mcp_tools: list[Tool], local_tool_options: dict[str, Any]) -> ReasoningAgent:
    return ReasoningAgent(
        name="RebaseAgent",
        llm=get_chat_model(),
        unconstrained=is_reasoning_enabled(),
        tool_call_checker=get_tool_call_checker_config(),
        tools=[
            RunShellCommandTool(options=local_tool_options),
            CreateTool(options=local_tool_options),
            ViewTool(options=local_tool_options),
            InsertTool(options=local_tool_options),
            InsertAfterSubstringTool(options=local_tool_options),
            StrReplaceTool(options=local_tool_options),
            SearchTextTool(options=local_tool_options),
            GetCWDTool(options=local_tool_options),
            RemoveTool(options=local_tool_options),
            RunPackagePrepTool(options=local_tool_options),
            BuildSrpmTool(options=local_tool_options),
        ]
        + [t for t in mcp_tools if t.name in ["upload_sources", "get_maintainer_rules", "get_shared_rules"]],
        memory=UnconstrainedMemory(),
        middlewares=[GlobalTrajectoryMiddleware(pretty=True, target=get_trajectory_writeable())],
        role="Red Hat Enterprise Linux developer",
        instructions=get_instructions(),
    )


class State(PackageUpdateState):
    version: str
    cve_id: str | None = Field(default=None)
    fix_version: str | None = Field(default=None)
    justification: str | None = Field(default=None)
    triage_summary: str | None = Field(default=None)
    consolidated_issues: list[ConsolidatedIssue] = Field(default_factory=list)
    consolidation_summary: str | None = Field(default=None)
    fedora_clone: Path | None = Field(default=None)
    leading_zstream_branch: str | None = Field(default=None)
    rebase_log: list[str] = Field(default_factory=list)
    rebase_result: RebaseOutputSchema | None = Field(default=None)
    # Pristine HEAD captured before any commit; the Konflux build path
    # soft-resets to it so the MR still lands as a single commit.
    rebase_base_head: str | None = Field(default=None)
    attempts_remaining: int = Field(default=10)
    all_files_git_to_add: set[str] = Field(default_factory=set)


async def update_labels_for_all_issues(
    primary_issue: str,
    consolidated_issues: list[ConsolidatedIssue],
    labels_to_add: list[str],
    labels_to_remove: list[str],
    dry_run: bool,
    user_triggered: bool,
) -> None:
    """Update Jira labels for primary issue and all consolidated siblings in parallel.

    Uses return_exceptions=True to ensure partial Jira failures don't disrupt
    the entire workflow or leave inconsistent labels across issues.
    """
    # Deduplicate in case consolidated_issues contains duplicates or the primary issue
    all_issues = list(dict.fromkeys([primary_issue] + [item.issue_key for item in consolidated_issues]))
    results = await asyncio.gather(
        *[
            tasks.set_jira_labels(
                jira_issue=issue,
                labels_to_add=labels_to_add,
                labels_to_remove=labels_to_remove,
                dry_run=dry_run,
                user_triggered=user_triggered,
            )
            for issue in all_issues
        ],
        return_exceptions=True,
    )
    # Log any failures but continue (label updates are best-effort)
    for issue, result in zip(all_issues, results, strict=True):
        if isinstance(result, Exception):
            logger.warning(f"Failed to update labels for {issue}: {result}")


async def post_comments_to_all_issues(
    primary_issue: str,
    consolidated_issues: list[ConsolidatedIssue],
    comment_text: str,
    available_tools: list[Tool],
    is_error: bool,
    user_triggered: bool,
) -> None:
    """
    Post comment to primary issue and all consolidated siblings in parallel.

    Isolates errors per-issue so a single Jira failure doesn't abort the entire step.
    Deduplicates issue list to prevent multiple identical comments.
    """
    # Deduplicate in case consolidated_issues contains duplicates or the primary issue
    all_issues = list(dict.fromkeys([primary_issue] + [item.issue_key for item in consolidated_issues]))

    async def post_with_error_handling(issue: str) -> None:
        try:
            await tasks.comment_in_jira(
                jira_issue=issue,
                agent_type="Rebase",
                comment_text=comment_text,
                is_error=is_error,
                available_tools=available_tools,
                user_triggered=user_triggered,
            )
        except Exception as e:
            logger.warning(f"Failed to post comment to {issue}: {e}")

    await asyncio.gather(*[post_with_error_handling(issue) for issue in all_issues])


async def post_failure_comments_to_consolidated_siblings(
    primary_issue: str,
    consolidated_issues: list[ConsolidatedIssue],
    available_tools: list[Tool],
    user_triggered: bool,
) -> None:
    """
    Post link comments to consolidated siblings pointing to primary issue with error details.

    Uses is_error=False so these informational links are always posted, even on automatic runs.
    The primary terminal error is posted separately by the final retry path.

    Isolates errors per-sibling so a single Jira failure doesn't abort posting to other siblings.
    Deduplicates issue keys to prevent multiple identical comments.
    """
    # Deduplicate by issue_key in case consolidated_issues contains duplicates
    unique_siblings = {c.issue_key: c for c in consolidated_issues}.values()

    async def post_with_error_handling(consolidated: ConsolidatedIssue) -> None:
        try:
            await tasks.comment_in_jira(
                jira_issue=consolidated.issue_key,
                agent_type="Rebase",
                comment_text=f"Consolidated rebase failed. See {primary_issue} for error details.",
                available_tools=available_tools,
                is_error=False,  # Informational link, not a noisy error notification
                user_triggered=user_triggered,
            )
        except Exception as e:
            logger.warning(f"Failed to post failure comment to {consolidated.issue_key}: {e}")

    await asyncio.gather(*[post_with_error_handling(c) for c in unique_siblings])


class SiblingCheckUnavailable(RuntimeError):
    """The sibling marker names a primary that cannot be read right now.

    Raised from the sibling check on automatic runs so the task reaches the
    regular retry path instead of completing as a skip: triage dispatched
    this rebase deliberately, and a transient Jira outage must not
    permanently park it.
    """


async def run_workflow(
    package,
    dist_git_branch,
    version,
    jira_issue,
    cve_id=None,
    fix_version=None,
    justification=None,
    triage_summary=None,
    consolidated_issues=None,
    consolidation_summary=None,
    redis_conn=None,
    user_triggered=False,
    dist_git_namespace=None,
    workspace_id: UUID | None = None,
    is_modular_issue=False,
    module_stream=None,
    dry_run: bool = False,
    max_build_attempts: int = 10,
    defer_failure_comment: bool = False,
):
    workspace_id = workspace_id or uuid4()
    local_tool_options: dict[str, Any] = {"working_directory": None}
    if mock_env := get_mock_local_tool_env(jira_issue):
        local_tool_options["env"] = mock_env

    async with mcp_tools(
        os.environ["MCP_GATEWAY_URL"],
        call_meta={"jira_issue": jira_issue, "workspace_id": str(workspace_id)},
    ) as gateway_tools:
        rebase_agent = create_rebase_agent(gateway_tools, local_tool_options)
        log_agent = create_log_agent(gateway_tools, local_tool_options)

        workflow = Workflow(State, name="RebaseWorkflow")

        async def check_if_sibling(state):
            """Check if this issue is a sibling - siblings should not create their own MR."""
            # Check comments for "Queued for triage as potential sibling" marker
            # (ymir_rebase_sibling label was already removed by triage cleanup)
            try:
                details = await run_tool(
                    "get_jira_details",
                    issue_key=state.jira_issue,
                    available_tools=gateway_tools,
                )
                if (primary_issue := get_rebase_primary_issue(details)) is not None:
                    # Align with triage (is_sibling_link_stale): the marker is a
                    # permanent comment, so a link to a primary that already
                    # finished is stale. Triage deliberately ignored it and
                    # queued this issue as a primary of its own run, so the
                    # rebase must proceed instead of deferring forever.
                    try:
                        stale = await is_sibling_link_stale(primary_issue, gateway_tools)
                    except Exception as stale_error:
                        if user_triggered:
                            # An explicit request must not silently defer on an
                            # unreadable primary; proceed with the requested fix.
                            logger.error(
                                f"Cannot verify the sibling link of {state.jira_issue} to "
                                f"{primary_issue}: {stale_error}; proceeding with the rebase"
                            )
                            return "change_jira_status"
                        # An automatic rebase was dispatched by triage on purpose;
                        # a temporarily unreadable primary must not complete the
                        # task as a sibling skip (that would park the rebase
                        # forever). Fail the run so the task retries.
                        raise SiblingCheckUnavailable(
                            f"Cannot verify the sibling link of {state.jira_issue} to "
                            f"{primary_issue}: {stale_error}"
                        ) from stale_error
                    if stale:
                        logger.info(
                            f"Ignoring stale sibling link on {state.jira_issue}: primary "
                            f"{primary_issue} already finished; proceeding with its own rebase"
                        )
                        return "change_jira_status"
                    logger.info(
                        f"Issue {state.jira_issue} is a sibling (found sibling comment). "
                        "Siblings do not create their own MR - the primary will consolidate them. "
                        "Exiting without processing."
                    )
                    # No Jira comment here: the sibling marker comment (posted at
                    # triage time) already tells the user this issue is deferred
                    # to the primary. Comments are reserved for errors and
                    # situations that need the user's attention.
                    return Workflow.END
            except SiblingCheckUnavailable:
                # Retryable: must not be swallowed by the broad handler below.
                raise
            except Exception as e:
                logger.warning(f"Failed to check if {state.jira_issue} is a sibling: {e}, proceeding")
            return "change_jira_status"

        async def change_jira_status(state):
            if dry_run:
                logger.info(f"Dry run: skipping Jira status change of {state.jira_issue} to In Progress")
                return "find_consolidated_siblings"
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
            return "find_consolidated_siblings"

        async def find_consolidated_siblings(state):
            """Find siblings that have been triaged as REBASE to the same version."""
            if not state.consolidated_issues:
                # consolidated_issues is empty when using wait-for-siblings approach
                # Find siblings that triaged as REBASE
                rebase_data = RebaseData(
                    jira_issue=state.jira_issue,
                    package=state.package,
                    version=state.version,
                    fix_version=state.fix_version,
                )
                logger.info(f"Finding triaged siblings for {state.jira_issue}")
                try:
                    included, summary = await find_triaged_rebase_siblings(
                        jira_issue=state.jira_issue,
                        rebase_data=rebase_data,
                        available_tools=gateway_tools,
                    )
                    state.consolidated_issues = included
                    state.consolidation_summary = summary or None
                    if included:
                        logger.info(
                            f"Found {len(included)} triaged siblings for consolidation "
                            f"with {state.jira_issue}"
                        )
                except Exception as e:
                    logger.warning(f"Failed to find triaged siblings for {state.jira_issue}: {e}")
            else:
                logger.info(
                    f"Using {len(state.consolidated_issues)} consolidated siblings from triage result"
                )
            return "fork_and_prepare_dist_git"

        async def fork_and_prepare_dist_git(state):
            (
                state.local_clone,
                state.update_branch,
                state.fork_url,
                state.fedora_clone,
                state.zstream_branch_created,
                state.zstream_branch_warning,
            ) = await tasks.fork_and_prepare_dist_git(
                jira_issue=state.jira_issue,
                package=state.package,
                dist_git_branch=state.dist_git_branch,
                available_tools=gateway_tools,
                agent_type="Rebase",
                workspace_id=state.workspace_id,
                with_fedora=True,
                dist_git_namespace=state.dist_git_namespace,
            )
            local_tool_options["working_directory"] = state.local_clone
            state.spec_name = tasks.find_spec(state.local_clone, state.package)
            base_sha, _ = await check_subprocess(["git", "rev-parse", "HEAD"], cwd=state.local_clone)
            state.rebase_base_head = base_sha.strip() if base_sha else None
            state.leading_zstream_branch = await tasks.find_leading_zstream_branch(
                state.dist_git_branch, local_clone=state.local_clone
            )
            return "run_rebase_agent"

        async def run_rebase_agent(state):
            response = await rebase_agent.run(
                render_template(
                    get_prompt(),
                    RebaseInputSchema(
                        local_clone=state.local_clone,
                        fedora_clone=state.fedora_clone,
                        package=state.package,
                        dist_git_branch=state.dist_git_branch,
                        version=state.version,
                        jira_issue=state.jira_issue,
                        build_error=state.build_error,
                        triage_summary=state.triage_summary,
                        leading_zstream_branch=state.leading_zstream_branch,
                    ),
                ),
                expected_output=RebaseOutputSchema,
                **get_agent_execution_config(),
            )
            state.rebase_result = RebaseOutputSchema.model_validate_json(response.last_message.text)
            if state.rebase_result.success:
                state.rebase_log.append(state.rebase_result.status)
                # Accumulate files from this rebase iteration
                if state.rebase_result.files_to_git_add:
                    state.all_files_git_to_add.update(state.rebase_result.files_to_git_add)
                return "run_build_agent"
            return "comment_in_jira"

        async def _prepare_konflux_rebase_ref(state) -> str:
            """Commit the rebase tree so Konflux can build a scratch ref.

            Konflux builds a pushed git ref rather than the local SRPM, and
            the rebase agent leaves its work uncommitted until after the
            build. Make a provisional commit here. On a retry the previous
            attempt's provisional commit is collapsed via a soft reset to the
            pristine base; final publication resets to the same base, so the MR
            still lands as a single commit. The live branch is pushed only
            after validation and only outside dry-run.
            """
            if state.rebase_base_head:
                await check_subprocess(
                    ["git", "reset", "--soft", state.rebase_base_head],
                    cwd=state.local_clone,
                )
            files_to_git_add = list(state.all_files_git_to_add | {state.spec_name})
            await tasks.stage_changes(
                local_clone=state.local_clone,
                files_to_commit=files_to_git_add,
            )
            return await tasks.commit_changes(
                state.local_clone,
                f"Rebase build candidate for {state.package} on {state.dist_git_branch}",
            )

        async def run_build_agent(state):
            # Modular packages stay on Copr (Konflux cannot enable a module
            # stream), as do RHEL majors listed in COPR_RHEL_MAJORS.
            konflux_build = use_konflux_backend(
                modular=is_modular_issue, dist_git_branch=state.dist_git_branch
            )
            if konflux_build:
                revision = await _prepare_konflux_rebase_ref(state)
                build_input = BuildInputSchema(
                    srpm_path=state.rebase_result.srpm_path,
                    dist_git_branch=state.dist_git_branch,
                    jira_issue=state.jira_issue,
                    module_stream=module_stream if is_modular_issue else None,
                    git_url=state.fork_url,
                    revision=revision,
                    package_name=state.package,
                    target_branch=state.dist_git_branch,
                    specfile=state.spec_name,
                )
            else:
                build_input = BuildInputSchema(
                    srpm_path=state.rebase_result.srpm_path,
                    dist_git_branch=state.dist_git_branch,
                    jira_issue=state.jira_issue,
                    module_stream=module_stream if is_modular_issue else None,
                )

            async def _submit_build():
                return await run_build(
                    build_input=build_input,
                    available_tools=gateway_tools,
                    local_tool_options=local_tool_options,
                    tool_name=build_tool_name(
                        modular=is_modular_issue, dist_git_branch=state.dist_git_branch
                    ),
                )

            if konflux_build:
                async with tasks.scratch_build_branch(
                    state.local_clone, state.fork_url, state.update_branch, revision, gateway_tools
                ):
                    build_result = await _submit_build()
            else:
                build_result = await _submit_build()
            if build_result.build_url:
                state.build_url = build_result.build_url
            if build_result.success:
                return "update_release"
            if build_result.is_timeout:
                logger.info(f"Build timed out for {state.jira_issue}, proceeding")
                return "update_release"
            if build_result.is_infra_error:
                logger.error(f"Build infrastructure error for {state.jira_issue}: {build_result.error}")
                state.rebase_result.success = False
                state.rebase_result.error = build_result.error or "Build infrastructure error"
                return "comment_in_jira"
            state.attempts_remaining -= 1
            if state.attempts_remaining <= 0:
                state.rebase_result.success = False
                state.rebase_result.error = (
                    f"Unable to successfully build the package in {max_build_attempts} attempts"
                )
                return "comment_in_jira"
            state.build_error = build_result.error
            return "fork_and_prepare_dist_git"

        async def update_release(state):
            try:
                await tasks.update_release(
                    local_clone=state.local_clone,
                    package=state.package,
                    dist_git_branch=state.dist_git_branch,
                    rebase=True,
                    available_tools=gateway_tools,
                )
            except Exception as e:
                logger.warning(f"Error updating release: {e}")
                state.rebase_result.success = False
                state.rebase_result.error = f"Could not update release: {e}"
                return "comment_in_jira"
            return "stage_changes"

        async def stage_changes(state):
            # Use accumulated files from all rebase iterations, fallback to *.spec if none specified
            # The log agent and consolidation metadata update the spec after a
            # rebase iteration, so always stage it along with agent-reported files.
            files_to_git_add = list(state.all_files_git_to_add | {state.spec_name})

            try:
                await tasks.stage_changes(
                    local_clone=state.local_clone,
                    files_to_commit=files_to_git_add,
                )
            except Exception as e:
                logger.warning(f"Error staging changes: {e}")
                state.rebase_result.success = False
                state.rebase_result.error = f"Could not stage changes: {e}"
                return "comment_in_jira"
            if state.log_result:
                return "commit_push_and_open_mr"
            return "run_log_agent"

        async def run_log_agent(state):
            all_issues = _consolidated_issue_keys(state.jira_issue, state.consolidated_issues)
            spec_path = state.local_clone / state.spec_name
            changelog_headers_before = changelog_entry_headers(spec_path)
            if redis_conn is not None and not dry_run:

                async def generate_title(jira_summary):
                    response = await create_title_agent().run(
                        render_template(
                            get_title_prompt(),
                            TitleInputSchema(
                                jira_summary=jira_summary,
                                changes_summary=state.rebase_log[-1],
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
                    consolidated_cve_ids={item.issue_key: item.cve_id for item in state.consolidated_issues},
                    generate_title=generate_title,
                )
            if state.canonical_title:
                state.changelog_entry_count = tasks.changelog_entry_count(state.local_clone, state.package)
            response = await log_agent.run(
                render_template(
                    get_log_prompt(),
                    LogInputSchema(
                        jira_issue=", ".join(all_issues),
                        changes_summary=state.rebase_log[-1],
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
            log_output = LogOutputSchema.model_validate_json(response.last_message.text)
            if state.canonical_title:
                log_output.title = state.canonical_title
                tasks.ensure_canonical_changelog_title(
                    state.local_clone,
                    state.package,
                    state.canonical_title,
                    state.changelog_entry_count,
                    all_issues,
                )
            state.log_result = log_output

            if len(all_issues) > 1:
                if uses_autochangelog(spec_path):
                    logger.info("Skipping manual changelog metadata for %autochangelog spec")
                else:
                    if not has_new_latest_changelog_entry(spec_path, changelog_headers_before):
                        raise RuntimeError("Log agent did not create a new changelog entry for consolidation")
                    if add_jira_tickets_to_latest_changelog_entry(
                        spec_path, all_issues, changelog_headers_before
                    ):
                        logger.info("Added consolidated Jira references to the changelog entry")

            # The log agent (and the metadata update above) modify the spec
            # after the initial staging step.
            return "stage_changes"

        async def commit_push_and_open_mr(state):
            try:
                if (
                    use_konflux_backend(modular=is_modular_issue, dist_git_branch=state.dist_git_branch)
                    and state.rebase_base_head
                ):
                    # Collapse the Konflux build-candidate commit into the
                    # final MR commit: soft-reset to the pristine base so the
                    # already-staged tree commits as a single commit.
                    await check_subprocess(
                        ["git", "reset", "--soft", state.rebase_base_head],
                        cwd=state.local_clone,
                    )
                all_issues = _consolidated_issue_keys(state.jira_issue, state.consolidated_issues)
                resolves_lines = "\n".join(f"Resolves: {issue}" for issue in all_issues)
                triage_details_text = format_mr_triage_details(state.justification, state.triage_summary)
                branch_note = format_zstream_branch_note(
                    state.zstream_branch_created, state.zstream_branch_warning
                )
                consolidation_text = (
                    f"\n\n{wrap_details('Consolidated issues', state.consolidation_summary)}"
                    if state.consolidation_summary
                    else ""
                )
                build_section = build_mr_note(
                    build_url=state.build_url,
                    is_modular_issue=is_modular_issue,
                    module_stream=module_stream,
                )
                build_section_block = f"{build_section}\n\n" if build_section else ""
                (
                    state.merge_request_url,
                    state.merge_request_newly_created,
                ) = await tasks.commit_push_and_open_mr(
                    local_clone=state.local_clone,
                    commit_message=(
                        f"{state.log_result.title}\n\n"
                        f"{state.log_result.description}\n\n"
                        f"{resolves_lines}\n\n"
                        f"This commit was created {I_AM_YMIR}\n\n"
                        f"Assisted-by: Ymir\n"
                    ),
                    fork_url=state.fork_url,
                    dist_git_branch=state.dist_git_branch,
                    update_branch=state.update_branch,
                    mr_title=state.log_result.title,
                    mr_description=(
                        f"{state.log_result.description}\n\n"
                        f"{triage_details_text}"
                        f"{format_jira_links_for_mr(all_issues)}\n"
                        f"{wrap_details('Rebase status', state.rebase_log[-1])}"
                        f"{consolidation_text}"
                        f"\n\n{branch_note}"
                        f"{build_section_block}"
                        f"{mr_description_footer(state.package, all_issues)}"
                    ),
                    available_tools=gateway_tools,
                    commit_only=dry_run,
                    labels=["ymir_rebase"]
                    + (
                        [ZSTREAM_TARGET_LABEL]
                        if await tasks.needs_zstream_target_label(state.dist_git_branch, state.fix_version)
                        else []
                    ),
                    package=state.package,
                )
            except Exception as e:
                logger.warning(f"Error committing and opening MR: {e}")
                state.merge_request_url = None
                state.rebase_result.success = False
                state.rebase_result.error = f"Could not commit and open MR: {e}"
            return "comment_in_jira"

        async def comment_in_jira(state):
            if dry_run:
                return Workflow.END
            if not state.rebase_result.success and defer_failure_comment:
                return Workflow.END
            if state.rebase_result.success:
                comment_text = (
                    state.merge_request_url if state.merge_request_url else state.rebase_result.status
                )
                # Post same success message to all issues in parallel with per-issue error handling
                await post_comments_to_all_issues(
                    primary_issue=state.jira_issue,
                    consolidated_issues=state.consolidated_issues,
                    comment_text=comment_text,
                    available_tools=gateway_tools,
                    is_error=False,
                    user_triggered=user_triggered,
                )
            else:
                # Post detailed error to primary issue (with error handling)
                try:
                    await tasks.comment_in_jira(
                        jira_issue=state.jira_issue,
                        agent_type="Rebase",
                        comment_text=f"Agent failed to perform a rebase: {state.rebase_result.error}",
                        is_error=True,
                        available_tools=gateway_tools,
                        user_triggered=user_triggered,
                    )
                except Exception as e:
                    logger.warning(f"Failed to post error comment to primary issue {state.jira_issue}: {e}")
                # Link consolidated siblings to primary issue (with per-sibling error handling)
                await post_failure_comments_to_consolidated_siblings(
                    primary_issue=state.jira_issue,
                    consolidated_issues=state.consolidated_issues,
                    available_tools=gateway_tools,
                    user_triggered=user_triggered,
                )
            return Workflow.END

        workflow.add_step("check_if_sibling", check_if_sibling)
        workflow.add_step("change_jira_status", change_jira_status)
        workflow.add_step("find_consolidated_siblings", find_consolidated_siblings)
        workflow.add_step("fork_and_prepare_dist_git", fork_and_prepare_dist_git)
        workflow.add_step("run_rebase_agent", run_rebase_agent)
        workflow.add_step("run_build_agent", run_build_agent)
        workflow.add_step("update_release", update_release)
        workflow.add_step("stage_changes", stage_changes)
        workflow.add_step("run_log_agent", run_log_agent)
        workflow.add_step("commit_push_and_open_mr", commit_push_and_open_mr)
        workflow.add_step("comment_in_jira", comment_in_jira)

        try:
            response = await workflow.run(
                State(
                    package=package,
                    dist_git_branch=dist_git_branch,
                    dist_git_namespace=dist_git_namespace,
                    version=version,
                    jira_issue=jira_issue,
                    workspace_id=workspace_id,
                    cve_id=cve_id,
                    fix_version=fix_version,
                    justification=justification,
                    triage_summary=triage_summary,
                    consolidated_issues=consolidated_issues or [],
                    consolidation_summary=consolidation_summary,
                    attempts_remaining=max_build_attempts,
                ),
            )
            return response.state
        finally:
            if builddir := local_tool_options.get("builddir"):
                shutil.rmtree(builddir, ignore_errors=True)


async def main() -> None:
    verify_no_sa_token()

    init_sentry()

    configure_logging(level=logging.INFO, buffer_size=int(os.getenv("LOG_BUFFER_SIZE", 0)))
    resolve_chat_model_override("rebase")

    span_processor = setup_observability(os.environ["COLLECTOR_ENDPOINT"])

    dry_run = os.getenv("DRY_RUN", "False").lower() == "true"
    max_build_attempts = int(os.getenv("MAX_BUILD_ATTEMPTS", "10"))

    if (
        (package := os.getenv("PACKAGE", None))
        and (version := os.getenv("VERSION", None))
        and (jira_issue := os.getenv("JIRA_ISSUE", None))
        and (branch := os.getenv("BRANCH", None))
    ):
        logger.info("Running in direct mode with environment variables")
        with span_processor.start_transaction(jira_issue, workflow="RebaseWorkflow"):
            state = await run_workflow(
                package=package,
                dist_git_branch=branch,
                version=version,
                jira_issue=jira_issue,
                cve_id=os.getenv("CVE_ID"),
                fix_version=os.getenv("FIX_VERSION"),
                justification=os.getenv("JUSTIFICATION", None),
                triage_summary=os.getenv("TRIAGE_SUMMARY", None),
                redis_conn=None,
                dry_run=dry_run,
                max_build_attempts=max_build_attempts,
            )
            if state.rebase_result is None:
                logger.info("Direct run exited early (sibling skip), nothing to report")
            else:
                logger.info(f"Direct run completed: {state.rebase_result.model_dump_json(indent=4)}")
            return

    logger.info("Starting rebase agent in queue mode")
    max_concurrent_tasks = int(os.getenv("MAX_CONCURRENT_TASKS", 1))
    async with redis_client(os.environ["REDIS_URL"]) as redis:
        max_retries = int(os.getenv("MAX_RETRIES", 3))
        # Determine which rebase queue to listen to based on container version
        container_version = os.getenv("CONTAINER_VERSION", "c10s")
        rebase_queue = RedisQueues.get_rebase_queue_for_container(container_version)
        # Priority twin: ymir_todo-triggered tasks are served before normal ones.
        rebase_queue_todo = RedisQueues.priority_twin(rebase_queue)
        redis_logger.info(
            f"Connected to Redis, max retries set to {max_retries}, "
            f"listening to queues: [{rebase_queue_todo}, {rebase_queue}]"
        )

        async def process_task(payload):
            task = Task.model_validate_json(payload)
            triage_state = task.metadata
            rebase_data = RebaseData.model_validate(triage_state["triage_result"]["data"])
            current_jira_issue.set(rebase_data.jira_issue)
            requeue = None
            async with issue_lock(redis, rebase_data.jira_issue, prefix=REBASE_LOCK_KEY_PREFIX) as lock_token:
                if lock_token is None:
                    logger.info(
                        "Issue %s is already locked by another worker; dropping duplicate",
                        rebase_data.jira_issue,
                    )
                    return
                requeue = await _process_rebase_locked(task, triage_state, rebase_data)
            if requeue is not None:
                await fix_await(redis.lpush(requeue[0], requeue[1]))

        async def _process_rebase_locked(task, triage_state, rebase_data) -> tuple[str, str] | None:
            dist_git_branch = triage_state["target_branch"]
            dist_git_namespace = triage_state.get("dist_git_namespace")
            user_triggered = task.user_triggered
            _modular = detect_modular_issue(
                jira_summary=triage_state.get("jira_summary"),
                raw_downstream_component=triage_state.get("raw_downstream_component"),
                downstream_component=triage_state.get("downstream_component"),
            )
            _module_stream = None
            if _modular:
                parsed_module = parse_module_stream(
                    triage_state.get("jira_summary"),
                    triage_state.get("downstream_component"),
                )
                if parsed_module:
                    _module_stream = f"{parsed_module[0]}:{parsed_module[1]}"
                else:
                    logger.warning(
                        "Issue %s detected as modular but module:stream could not be parsed "
                        "from summary=%r, downstream_component=%r — build will proceed "
                        "without enabling a module in the buildroot",
                        rebase_data.jira_issue,
                        triage_state.get("jira_summary"),
                        triage_state.get("downstream_component"),
                    )
            logger.info(
                f"Processing rebase for package: {rebase_data.package}, "
                f"version: {rebase_data.version}, JIRA: {rebase_data.jira_issue}, "
                f"branch: {dist_git_branch}, attempt: {task.attempts + 1}"
                + (" (user-triggered via ymir_todo)" if user_triggered else "")
            )

            async def retry(
                task,
                error: ErrorData,
                comment_text=None,
                rebase_data=rebase_data,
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
                retry_queue = rebase_queue_todo if task.user_triggered else rebase_queue
                if retryable and task.attempts < max_retries:
                    logger.warning(
                        f"Task failed (attempt {task.attempts}/{max_retries}), "
                        f"re-queuing for retry: {rebase_data.jira_issue}"
                    )
                    return (retry_queue, task.model_dump_json())
                # Final attempt exhausted — mark errored and stop retrying.
                logger.error(
                    f"Task failed after {task.attempts} attempt(s), "
                    f"moving to error list: {rebase_data.jira_issue}"
                )
                # Label all consolidated issues with error status
                await update_labels_for_all_issues(
                    primary_issue=rebase_data.jira_issue,
                    consolidated_issues=rebase_data.consolidated_issues,
                    labels_to_add=[JiraLabels.REBASE_ERRORED.value],
                    labels_to_remove=[JiraLabels.TRIAGED_REBASE.value],
                    dry_run=dry_run,
                    user_triggered=user_triggered,
                )
                # Post failure feedback to Jira once, here on the final attempt
                # only — never for intermediate retries.
                if comment_text and not dry_run:
                    try:
                        async with mcp_tools(
                            os.environ["MCP_GATEWAY_URL"],
                            call_meta={"jira_issue": rebase_data.jira_issue},
                        ) as gateway_tools:
                            # Post detailed error to primary issue (with error handling)
                            try:
                                await tasks.post_terminal_error_comment(
                                    jira_issue=rebase_data.jira_issue,
                                    agent_type="Rebase",
                                    comment_text=comment_text,
                                    available_tools=gateway_tools,
                                )
                            except Exception as e:
                                logger.warning(
                                    f"Failed to post error comment to primary issue "
                                    f"{rebase_data.jira_issue}: {e}"
                                )
                            # Link consolidated siblings to primary issue
                            # (with per-sibling error handling)
                            await post_failure_comments_to_consolidated_siblings(
                                primary_issue=rebase_data.jira_issue,
                                consolidated_issues=rebase_data.consolidated_issues,
                                available_tools=gateway_tools,
                                user_triggered=user_triggered,
                            )
                    except Exception as comment_error:
                        logger.warning(
                            f"Failed to post final rebase failure comment for "
                            f"{rebase_data.jira_issue}: {comment_error}"
                        )
                error_id = await fix_await(redis.incr(RedisQueues.ERROR_ID_COUNTER.value))
                entry = ErrorListEntry(error_id=error_id, queue=retry_queue, task=task, error=error)
                await fix_await(redis.lpush(RedisQueues.ERROR_LIST.value, entry.model_dump_json()))
                return None

            try:
                logger.info(f"Starting rebase processing for {rebase_data.jira_issue}")
                with span_processor.start_transaction(rebase_data.jira_issue, workflow="RebaseWorkflow"):
                    state = await run_workflow(
                        package=rebase_data.package,
                        dist_git_branch=dist_git_branch,
                        version=rebase_data.version,
                        jira_issue=rebase_data.jira_issue,
                        cve_id=rebase_data.cve_id,
                        fix_version=rebase_data.fix_version,
                        justification=rebase_data.justification,
                        triage_summary=rebase_data.triage_summary,
                        consolidated_issues=rebase_data.consolidated_issues,
                        consolidation_summary=rebase_data.consolidation_summary,
                        redis_conn=redis,
                        user_triggered=user_triggered,
                        dist_git_namespace=dist_git_namespace,
                        workspace_id=task.execution_id,
                        is_modular_issue=_modular,
                        module_stream=_module_stream,
                        defer_failure_comment=True,
                        dry_run=dry_run,
                        max_build_attempts=max_build_attempts,
                    )
                    if state.rebase_result is None:
                        # Early workflow exit (e.g. sibling skip): nothing was
                        # processed here, so complete the task without error.
                        logger.info(
                            f"Rebase workflow exited early for {rebase_data.jira_issue} "
                            "(sibling skip); treating task as completed"
                        )
                        return None
                    logger.info(
                        f"Rebase processing completed for {rebase_data.jira_issue}, "
                        f"success: {state.rebase_result.success}"
                    )

            except tasks.ZstreamBranchPolicyRejected as e:
                logger.warning(f"Z-stream branch creation blocked for {rebase_data.jira_issue}: {e.message}")
                return await retry(
                    task,
                    ErrorData(details=e.triage_details, jira_issue=rebase_data.jira_issue),
                    comment_text=e.message,
                    retryable=False,
                )
            except Exception as e:
                error = "".join(traceback.format_exception(e))
                logger.error(f"Exception during rebase processing for {rebase_data.jira_issue}: {error}")
                reason = e.explain() if isinstance(e, FrameworkError) else e
                return await retry(
                    task,
                    ErrorData(details=error, jira_issue=rebase_data.jira_issue),
                    comment_text=f"Agent failed to perform a rebase: {reason}",
                )
            else:
                if state.rebase_result.success:
                    logger.info(f"Rebase successful for {rebase_data.jira_issue}, adding to completed list")
                    await update_labels_for_all_issues(
                        primary_issue=rebase_data.jira_issue,
                        consolidated_issues=rebase_data.consolidated_issues,
                        labels_to_add=[JiraLabels.REBASED.value],
                        labels_to_remove=[
                            JiraLabels.TRIAGED_REBASE.value,
                            JiraLabels.REBASE_ERRORED.value,
                            JiraLabels.REBASE_FAILED.value,
                        ],
                        dry_run=dry_run,
                        user_triggered=user_triggered,
                    )
                    if _modular:
                        logger.info(
                            "Modular issue %s — MR created, skipping build dispatch",
                            rebase_data.jira_issue,
                        )
                    else:
                        await fix_await(
                            redis.lpush(
                                RedisQueues.COMPLETED_REBASE_LIST.value,
                                state.rebase_result.model_dump_json(),
                            )
                        )
                    await _clear_rebase_resolved_errors(
                        redis,
                        rebase_data,
                        rebase_queue,
                        target_branch=dist_git_branch,
                        dry_run=dry_run,
                    )
                else:
                    logger.warning(f"Rebase failed for {rebase_data.jira_issue}: {state.rebase_result.error}")
                    # Label all consolidated issues with failure status
                    await update_labels_for_all_issues(
                        primary_issue=rebase_data.jira_issue,
                        consolidated_issues=rebase_data.consolidated_issues,
                        labels_to_add=[JiraLabels.REBASE_FAILED.value],
                        labels_to_remove=[JiraLabels.TRIAGED_REBASE.value],
                        dry_run=dry_run,
                        user_triggered=user_triggered,
                    )
                    comment_text = (
                        f"Agent failed to perform a rebase: "
                        f"{getattr(state.rebase_result, 'error', None) or 'Unknown rebase error'}"
                    )
                    return await retry(
                        task,
                        ErrorData(
                            details=getattr(state.rebase_result, "error", None) or "Unknown rebase error",
                            jira_issue=rebase_data.jira_issue,
                        ),
                        comment_text=comment_text,
                    )

        shutdown_event = asyncio.Event()
        install_shutdown_handler(asyncio.get_running_loop(), shutdown_event)
        await run_task_loop(
            redis,
            [rebase_queue_todo, rebase_queue],
            process_task,
            max_concurrent=max_concurrent_tasks,
            shutdown_event=shutdown_event,
        )


if __name__ == "__main__":
    try:
        # uncomment for debugging
        # from utils import set_litellm_debug
        # set_litellm_debug()
        asyncio.run(main())
    except FrameworkError as e:
        traceback.print_exc()
        sys.exit(e.explain())
