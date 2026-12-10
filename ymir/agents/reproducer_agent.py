import asyncio
import json
import logging
import os
import re
import sys
import traceback
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import unquote, urlsplit

import sentry_sdk
from beeai_framework.errors import FrameworkError
from beeai_framework.memory import UnconstrainedMemory
from beeai_framework.middleware.trajectory import GlobalTrajectoryMiddleware
from beeai_framework.workflows import Workflow
from pydantic import BaseModel, ConfigDict, Field

import ymir.agents.tasks as tasks
from ymir.agents.constants import I_AM_YMIR, mr_description_footer
from ymir.agents.observability import setup_observability
from ymir.agents.reasoning_agent import ReasoningAgent
from ymir.agents.tasks import InvalidReproducerConfigError
from ymir.agents.tf_cleanup_middleware import TFReservationCleanupMiddleware
from ymir.agents.utils import (
    check_subprocess,
    get_agent_execution_config,
    get_chat_model,
    get_tool_call_checker_config,
    is_reasoning_enabled,
    mcp_tools,
    render_template,
    resolve_chat_model_override,
    run_subprocess,
    run_tool,
)
from ymir.common.base_utils import fix_await, redis_client, run_task_loop, verify_no_sa_token
from ymir.common.constants import (
    GITLAB_MR_PAGE_SIZE,
    REPRODUCER_TEST_REPOSITORY_HOST,
    JiraLabels,
    RedisQueues,
)
from ymir.common.delayed_queue import promote_due_tasks, schedule_task
from ymir.common.error_list import clear_resolved_errors
from ymir.common.logging_setup import configure_logging, current_jira_issue
from ymir.common.mock_repos import get_mock_local_tool_env
from ymir.common.models import (
    ErrorData,
    ErrorListEntry,
    MergeRequestDetails,
    PackageReproducerConfig,
    Task,
)
from ymir.common.models import (
    ReproducerInputSchema as InputSchema,
)
from ymir.common.models import (
    ReproducerOutputSchema as OutputSchema,
)
from ymir.common.reproducer_lock import (
    enqueue_blocked_reproducer_task,
    release_reproducer_lock,
    resolve_clone_root,
    resolve_reproducer_lock_id,
    sweep_stale_reproducer_locks,
    try_acquire_reproducer_lock,
)
from ymir.common.utils import init_sentry
from ymir.common.version_utils import construct_internal_branch_name, is_older_zstream, parse_rhel_version
from ymir.tools.privileged.jira import fetch_jira_issue_issuelinks
from ymir.tools.unprivileged.commands import RunShellCommandTool
from ymir.tools.unprivileged.text import CreateTool, SearchTextTool, ViewTool
from ymir.tools.unprivileged.version_mapper import VersionMapperTool

logger = logging.getLogger(__file__)
redis_logger = logging.getLogger("agent.redis")

_REPRODUCER_TERMINAL_LABELS = {
    JiraLabels.REPRODUCER_CREATED.value,
    JiraLabels.REPRODUCER_FAILED.value,
    JiraLabels.REPRODUCER_ERRORED.value,
    JiraLabels.REPRODUCER_NOT_REPRODUCIBLE.value,
    JiraLabels.REPRODUCER_ALREADY_EXISTS.value,
}

_PROMPT_TEMPLATE = "reproducer/prompt.j2"
_FIX_TMT_LINT_PROMPT_TEMPLATE = "reproducer/prompt_fix_tmt_lint.j2"
_DEFAULT_MAX_TMT_LINT_FIX_ATTEMPTS = 3
_REPRODUCER_PACKAGE_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9+._-]*\Z")

# Merged-MR discovery (PACKIT-5589): how far back to look for merged MRs that
# may already carry a reproducer test for this issue/CVE, and how many MR
# listing pages to read at most so a busy shared repository cannot stall
# bootstrap. The lookback is overridable via environment for tuning.
_DEFAULT_MERGED_MR_LOOKBACK_DAYS = 14
_MAX_MERGED_MR_PAGES = 10

# Reference-test discovery: how many recent repository tests to hand the agent
# as conventions examples, and how much git history to inspect for recency.
# One slot is typically taken by the maintainer-configured reference_test,
# the rest are auto-selected for within-category diversity. The agent can
# grep for more similar tests on demand (see the prompt).
_MAX_REFERENCE_TEST_DIRECTORIES = 3
_REFERENCE_GIT_HISTORY_LIMIT = 500

# MR titles of ymir-authored reproducer MRs start with "<package>:"; human
# titles usually carry no package prefix at all.
_PACKAGE_TITLE_PREFIX_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9+._-]*):")
# Commit SHAs from MR listings feed git revs; only plain 40-hex strings are
# accepted so a malformed value can never be parsed as a git option.
_COMMIT_SHA_RE = re.compile(r"[0-9a-fA-F]{40}")


class ReproducerPackageResolutionError(ValueError):
    """The Jira issue did not identify one valid reproducer package."""


class ReproducerState(BaseModel):
    jira_issue: str
    result: OutputSchema | None = Field(default=None)
    tmt_lint_error: str | None = Field(default=None)
    tmt_lint_attempts: int = Field(default=0)


class _FixTmtLintPromptContext(BaseModel):
    """Context for the post-lint fix prompt."""

    jira_issue: str
    package: str
    test_directory: str
    tests_clone_path: str
    tmt_lint_error: str
    testing_farm_request_id: str | None = None
    dry_run: bool = False


class TmtLintFixOutputSchema(BaseModel):
    """Only fields the post-lint fixer is allowed to update."""

    model_config = ConfigDict(extra="forbid")

    success: bool
    summary: str
    testing_farm_request_id: str | None = None
    retryable_error: bool = False


def _merge_tmt_lint_fix_result(
    original: OutputSchema,
    fixed: TmtLintFixOutputSchema,
) -> OutputSchema:
    """Apply only the lint-fix fields to the original reproducer result."""
    original_summary = original.summary.strip()
    fix_summary = fixed.summary.strip()
    lint_note = f"Lint fix: {fix_summary}"
    if not original_summary:
        summary = fix_summary
    elif not fix_summary or fix_summary == original_summary or lint_note in original_summary:
        summary = original_summary
    else:
        summary = f"{original_summary}\n\n{lint_note}"

    updates = {
        "success": fixed.success,
        "summary": summary,
        "retryable_error": fixed.retryable_error,
    }
    if fixed.testing_farm_request_id is not None:
        updates["testing_farm_request_id"] = fixed.testing_farm_request_id
    return original.model_copy(update=updates)


async def run_tmt_lint(tests_clone: Path, test_directory: str) -> tuple[bool, str]:
    """Run deterministic ``tmt lint`` on the test path that will be published.

    Returns ``(ok, combined_output)``. Creates a minimal ``.fmf/version`` at the
    tests-clone root when missing so lint can resolve the tree.
    """
    test_dir = _resolve_test_dir(tests_clone, test_directory)
    if test_dir is None:
        return False, f"Cannot lint: test directory not found ({test_directory!r})"

    has_fmf = (test_dir / "main.fmf").is_file() or any(test_dir.glob("*.fmf"))
    if not has_fmf:
        return False, f"Cannot lint: no FMF metadata under {test_directory}"

    fmf_version = tests_clone / ".fmf" / "version"
    if not fmf_version.is_file():
        fmf_version.parent.mkdir(parents=True, exist_ok=True)
        fmf_version.write_text("1\n")

    rel = test_dir.relative_to(tests_clone.resolve()).as_posix()
    lint_name = f"/{rel}"
    try:
        exit_code, stdout, stderr = await asyncio.wait_for(
            run_subprocess(["tmt", "lint", lint_name], cwd=tests_clone),
            timeout=60,
        )
    except TimeoutError:
        return False, f"tmt lint {lint_name} timed out after 60 seconds"
    output = "\n".join(part for part in (stdout, stderr) if part).strip()
    if exit_code == 0:
        if not output or "no tests found" in output.lower():
            return False, f"tmt lint {lint_name} passed but found no test to validate"
        return True, output
    if not output:
        output = f"tmt lint {lint_name} failed with exit code {exit_code}"
    return False, output


def _tests_clone_for_result(jira_issue: str, package: str) -> Path:
    issue_workspace = Path(os.environ.get("GIT_REPO_BASEPATH", "/git-repos")) / "Reproducer" / jira_issue
    return _tests_clone_path(issue_workspace, package)


def _validate_reproducer_package_name(package: Any) -> str:
    """Require a package name safe to use as one URL and filesystem path segment."""
    if not isinstance(package, str) or not _REPRODUCER_PACKAGE_NAME_RE.fullmatch(package):
        raise ReproducerPackageResolutionError(f"Invalid reproducer package name: {package!r}")
    return package


def _tests_clone_path(issue_workspace: Path, package: str) -> Path:
    """Build a package clone path and ensure it stays in the issue workspace."""
    package = _validate_reproducer_package_name(package)
    clone_path = issue_workspace / f"tests-{package}"
    try:
        clone_path.resolve().relative_to(issue_workspace.resolve())
    except ValueError as exc:
        raise ValueError(f"Tests clone destination escapes issue workspace: {clone_path}") from exc
    return clone_path


def _validate_reproducer_output_package(result: OutputSchema, expected_package: str) -> None:
    """Keep the agent result on the package resolved by orchestration."""
    expected = _validate_reproducer_package_name(expected_package)
    actual = _validate_reproducer_package_name(result.package)
    if actual != expected:
        raise ValueError(
            f"Reproducer agent returned package {actual!r}; expected resolved package {expected!r}"
        )
    result.package = expected


def _default_test_repository_url(package: str) -> str:
    package = _validate_reproducer_package_name(package)
    return f"https://gitlab.com/redhat/rhel/tests/{package}"


def _configured_test_repository_url(
    package: str,
    reproducer_config: PackageReproducerConfig | None,
) -> str:
    package = _validate_reproducer_package_name(package)
    test_repository = getattr(reproducer_config, "test_repository", None)
    if test_repository:
        return test_repository
    return _default_test_repository_url(package)


def _package_from_jira_details(issue_details: Any) -> str:
    """Resolve the package from the single Jira component used by reproducers."""
    fields = issue_details.get("fields") if isinstance(issue_details, dict) else None
    components = fields.get("components") if isinstance(fields, dict) else None
    component_count = len(components) if isinstance(components, list) else 0
    if component_count != 1:
        raise ReproducerPackageResolutionError(
            "Cannot resolve standalone reproducer package: expected exactly one Jira component, "
            f"found {component_count}"
        )

    component = components[0]
    package = component.get("name") if isinstance(component, dict) else None
    if not isinstance(package, str) or not package.strip():
        raise ReproducerPackageResolutionError(
            "Cannot resolve standalone reproducer package: Jira component has no name"
        )
    return _validate_reproducer_package_name(package.strip())


async def _resolve_reproducer_setup(
    input_data: InputSchema,
    reproducer_config: PackageReproducerConfig | None,
    available_tools: list[Any],
    *,
    load_config_if_missing: bool = True,
) -> tuple[InputSchema, PackageReproducerConfig | None, str]:
    """Resolve package and its config before selecting the tests repository."""
    if not input_data.package:
        issue_details = await run_tool(
            "get_jira_details",
            issue_key=input_data.jira_issue,
            available_tools=available_tools,
        )
        if isinstance(issue_details, str):
            issue_details = json.loads(issue_details)
        package = _package_from_jira_details(issue_details)
        input_data = input_data.model_copy(update={"package": package})

    package = _validate_reproducer_package_name(input_data.package)
    if package != input_data.package:
        input_data = input_data.model_copy(update={"package": package})

    if reproducer_config is None and load_config_if_missing:
        reproducer_config = await tasks.fetch_reproducer_config(package, available_tools)

    repository_url = _configured_test_repository_url(package, reproducer_config)
    return input_data, reproducer_config, repository_url


def _is_gitlab_repository(repository_url: str) -> bool:
    return (urlsplit(repository_url).hostname or "").lower() == REPRODUCER_TEST_REPOSITORY_HOST


_FMF_TEMPLATE_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


# MCP tool names the reproducer agent needs access to
_REPRODUCER_MCP_TOOLS = [
    "get_jira_details",
    "get_patch_from_url",
    "get_github_patch",
    "get_github_pull_request",
    "get_github_compare",
    "get_maintainer_rules",
    "get_shared_rules",
    "clone_repository",
    "list_project_merge_requests",
    "search_gitlab_project_mrs",
    "list_testing_farm_composes",
    "reserve_testing_farm_machine",
    "get_testing_farm_reservation_details",
    "run_remote_command",
    "copy_files_to_remote",
]


def create_reproducer_agent(gateway_tools, local_tool_options=None, extra_middlewares=None) -> ReasoningAgent:
    middlewares = [GlobalTrajectoryMiddleware(pretty=True)]
    if extra_middlewares:
        middlewares.extend(extra_middlewares)
    llm = get_chat_model()
    # manage_context must piggyback on the same turn as other tools
    llm.allow_parallel_tool_calls = True
    return ReasoningAgent(
        name="ReproducerAgent",
        llm=llm,
        unconstrained=is_reasoning_enabled(),
        tool_call_checker=get_tool_call_checker_config(),
        enable_context_management=True,
        tools=[
            RunShellCommandTool(options=local_tool_options) if local_tool_options else RunShellCommandTool(),
            VersionMapperTool(),
            CreateTool(options=local_tool_options) if local_tool_options else CreateTool(),
            ViewTool(options=local_tool_options) if local_tool_options else ViewTool(),
            SearchTextTool(options=local_tool_options) if local_tool_options else SearchTextTool(),
        ]
        + [t for t in gateway_tools if t.name in _REPRODUCER_MCP_TOOLS],
        memory=UnconstrainedMemory(),
        middlewares=middlewares,
        role="Red Hat Enterprise Linux developer",
        instructions=[
            "Do not perform root cause analysis or source code tracing — use the provided triage summary.",
            "Do not call cancel_testing_farm_request yourself — the workflow cancels "
            "Testing Farm reservations programmatically after you return your output.",
            "When constructing patch URLs for upstream commits, always use https://. "
            "Use get_github_patch for HTTPS GitHub URLs and get_patch_from_url for all other URLs. "
            "For non-GitHub URLs, retry with http:// if https:// fails when validating a patch; "
            "keep GitHub URLs on the authenticated GitHub tools.",
            "Prefer authenticated GitHub tools over shell commands for every supported "
            "GitHub operation: get_github_patch for patches, get_github_pull_request "
            "for pull-request metadata, and get_github_compare for comparisons. This "
            "preserves the shared unauthenticated rate limit. Never use curl, wget, "
            "or another unauthenticated shell request when one of these tools supports "
            "the operation. If an unauthenticated GitHub request gets rate-limited or "
            "times out, retry it through the corresponding authenticated GitHub tool.",
            "Never use shallow clones (--depth) when cloning upstream repositories.",
            "When conversation history contains failed approaches, large obsolete dumps, or "
            "noise you no longer need, call manage_context in the SAME turn as your next useful "
            "tool. Put all still-needed facts in durable_summary (paths, CVE/issue IDs, TF "
            "request id, what already failed and must not be retried, current hypothesis). "
            "Never call manage_context alone. Never restate the task or system instructions in "
            "the summary — those remain available outside compacted history.",
        ],
        notes=[
            "You may call manage_context together with another useful tool in the same turn; "
            "that is the required way to compact context without an extra inference round.",
        ],
    )


class _PromptContext(InputSchema):
    """Combined context for prompt template rendering.

    Extends the input schema with ``dry_run`` so the template can branch
    on it. Defined at module level to avoid re-creating the class on every
    ``_render_prompt`` call.
    """

    dry_run: bool = Field(default=False)
    reproducer_working_dir: str = Field(description="Per-issue working directory on the shared git volume")
    tests_clone_ready: bool = Field(
        default=False,
        description="True when orchestration already cloned the tests repo before the agent runs",
    )
    tests_clone_path: str | None = Field(
        default=None,
        description="Absolute path to the pre-provisioned tests clone",
    )
    test_repository_url: str = Field(description="Full clone URL for this package's tests repository")
    test_directory_prefix: str | None = Field(
        default=None,
        description="Optional repository-relative prefix for new reproducer test directories",
    )
    existing_mr_url: str | None = Field(
        default=None,
        description="Open reproducer MR URL when the tests clone was bootstrapped for adapt",
    )
    mr_source_branch: str | None = Field(
        default=None,
        description="MR source branch checked out in the pre-provisioned tests clone",
    )
    existing_test_directory: str | None = Field(
        default=None,
        description="Relative test directory path already on the MR branch",
    )
    merged_mr_url: str | None = Field(
        default=None,
        description="Recently merged MR whose test already covers this issue",
    )
    reference_test_directories: list[str] = Field(
        default_factory=list,
        description="Repository-relative example tests to follow for conventions",
    )
    reference_test: str | None = Field(
        default=None,
        description="Maintainer-configured canonical conventions example, when it resolved",
    )
    shared_test_libraries: list[str] = Field(
        default_factory=list,
        description="Repository-relative shared helper libraries to prefer over custom code",
    )
    merged_mr_lookback_days: int = Field(
        default=14,
        description="How many days back the merged-MR reuse window reaches",
    )
    fmf_config: dict[str, Any] = Field(
        default_factory=dict,
        description="Package-specific FMF metadata from the package rules",
    )


@dataclass
class PreparedTestsClone:
    """Tests-repo layout prepared before the reproducer agent runs."""

    tests_clone: Path
    existing_mr_url: str | None = None
    mr_source_branch: str | None = None
    existing_test_directory: str | None = None
    matched_mr: dict | None = None
    rejected_mr_url: str | None = None
    rejected_mr_source_branch: str | None = None
    # Recently merged MR that already carries a relevant test (no open MR to
    # update — adaptation publishes to a fresh branch).
    merged_mr_url: str | None = None
    # Repository-relative example tests the agent should read before writing a
    # new test; empty when an existing test is being reused or adapted.
    reference_test_directories: list[str] = field(default_factory=list)
    # Maintainer-configured canonical example from ymir.yaml, when it resolved
    # against the clone; it is also the first reference_test_directories entry.
    reference_test: str | None = None
    # Repository-relative shared helper libraries existing tests source/import;
    # new tests must prefer them over custom code (repository convention).
    shared_test_libraries: list[str] = field(default_factory=list)
    # Every test directory that existed on the default branch before the
    # agent ran (tracked main.fmf parents). Adaptations of these are
    # accepted even when bootstrap itself did not match them — the agent's
    # own merged-MR search may find a test bootstrap missed.
    pre_existing_test_directories: list[str] = field(default_factory=list)


TestsCloneBootstrap = PreparedTestsClone


def _normalize_test_directory(path: str | None) -> str:
    """Normalize the optional slash surrounding a repository-relative test path."""
    return (path or "").strip().strip("/")


def _is_bootstrapped_test_adaptation(
    result: OutputSchema,
    bootstrap: TestsCloneBootstrap | None,
) -> bool:
    """Return whether the result adapts a test directory bootstrap knows about.

    Two sources count: the directory bootstrap matched (open/merged/default
    branch) and any directory that already existed on the default branch
    before the agent ran. The pre-existing set lets the agent legitimately
    adapt a test it discovered itself (e.g. via the merged-MR search) while
    still rejecting adaptations of directories that did not exist before the
    run (prefix-bypass safety invariant).
    """
    if not result.adapted_existing or bootstrap is None:
        return False
    reported = _normalize_test_directory(result.test_directory)
    if not reported:
        return False
    if bootstrap.existing_test_directory and reported == _normalize_test_directory(
        bootstrap.existing_test_directory
    ):
        return True
    return reported in {
        _normalize_test_directory(directory) for directory in bootstrap.pre_existing_test_directories
    }


def _render_prompt(
    input_data: InputSchema,
    dry_run: bool = False,
    bootstrap: TestsCloneBootstrap | None = None,
    reproducer_config: PackageReproducerConfig | None = None,
    test_repository_url: str | None = None,
) -> str:
    """Render the reproducer prompt template with the input schema fields."""
    working_dir = (
        Path(os.environ.get("GIT_REPO_BASEPATH", "/git-repos")) / "Reproducer" / input_data.jira_issue
    )
    default_clone = working_dir / f"tests-{input_data.package}" if input_data.package else working_dir
    fmf_context = {
        name: value
        for name, value in {
            "package": input_data.package,
            "jira_issue": input_data.jira_issue,
            "cve_id": input_data.cve_id,
            "fix_version": input_data.fix_version,
            "target_branch": input_data.target_branch,
        }.items()
        if value is not None
    }
    if reproducer_config and input_data.fix_version:
        fmf_context.update(reproducer_config.context.by_fix_version.get(input_data.fix_version, {}))

    fmf_config = (
        reproducer_config.fmf.model_dump(mode="json", exclude_none=True, exclude_defaults=True)
        if reproducer_config
        else {}
    )
    fmf_config = _render_fmf_templates(fmf_config, fmf_context)
    context = _PromptContext(
        **input_data.model_dump(),
        dry_run=dry_run,
        reproducer_working_dir=str(working_dir),
        tests_clone_ready=bootstrap is not None,
        tests_clone_path=str(bootstrap.tests_clone if bootstrap else default_clone),
        test_repository_url=test_repository_url
        or _configured_test_repository_url(input_data.package, reproducer_config),
        test_directory_prefix=getattr(reproducer_config, "test_directory_prefix", None),
        existing_mr_url=bootstrap.existing_mr_url if bootstrap else None,
        mr_source_branch=bootstrap.mr_source_branch if bootstrap else None,
        existing_test_directory=bootstrap.existing_test_directory if bootstrap else None,
        merged_mr_url=bootstrap.merged_mr_url if bootstrap else None,
        reference_test_directories=(list(bootstrap.reference_test_directories) if bootstrap else []),
        reference_test=bootstrap.reference_test if bootstrap else None,
        shared_test_libraries=(list(bootstrap.shared_test_libraries) if bootstrap else []),
        merged_mr_lookback_days=_merged_mr_lookback_days(),
        fmf_config=fmf_config,
    )
    return render_template(_PROMPT_TEMPLATE, context)


def _render_fmf_templates(value: Any, context: dict[str, str]) -> Any:
    """Render safe ``${variable}`` placeholders in package FMF configuration."""
    if isinstance(value, str):

        def replace(match: re.Match[str]) -> str:
            variable = match.group(1)
            if variable not in context:
                raise ValueError(f"Unknown FMF context variable: {variable}")
            return context[variable]

        return _FMF_TEMPLATE_RE.sub(replace, value)
    if isinstance(value, list):
        return [_render_fmf_templates(item, context) for item in value]
    if isinstance(value, dict):
        return {key: _render_fmf_templates(item, context) for key, item in value.items()}
    return value


def _determine_result_label(result: OutputSchema) -> JiraLabels:
    """Map reproducer output to the appropriate Jira label."""
    if result.adapted_existing and result.success:
        return JiraLabels.REPRODUCER_CREATED
    if result.test_already_exists:
        return JiraLabels.REPRODUCER_ALREADY_EXISTS
    if result.success:
        return JiraLabels.REPRODUCER_CREATED
    if result.not_reproducible_reason:
        return JiraLabels.REPRODUCER_NOT_REPRODUCIBLE
    return JiraLabels.REPRODUCER_FAILED


def _determine_comment_resolution(result: OutputSchema) -> str:
    """Human-readable resolution string for the Jira comment."""
    if result.adapted_existing and result.success:
        return "adapted-existing"
    label = _determine_result_label(result)
    return {
        JiraLabels.REPRODUCER_CREATED: "reproduced",
        JiraLabels.REPRODUCER_NOT_REPRODUCIBLE: "not-reproducible",
        JiraLabels.REPRODUCER_ALREADY_EXISTS: "already-exists",
        JiraLabels.REPRODUCER_FAILED: "failed",
    }.get(label, "failed")


def _should_finalize_jira(result: OutputSchema) -> bool:
    """Whether handle_results should write terminal labels/comments.

    Retryable infra errors and lock contention keep
    ``ymir_reproducer_in_progress`` and are scheduled for a later attempt.
    """
    return not result.retryable_error and not result.lock_deferred


async def _clear_finalized_reproducer_errors(
    redis_conn, input_data: InputSchema, result: OutputSchema, *, dry_run: bool
) -> int:
    """Clear earlier failures only when the final Jira label resolves this work."""
    if not _should_finalize_jira(result):
        return 0
    # An adapted test still needs its MR update. If that step failed, the
    # original test's presence must not make this run count as resolved.
    if result.adapted_existing and not result.success:
        return 0
    if _determine_result_label(result) not in {
        JiraLabels.REPRODUCER_CREATED,
        JiraLabels.REPRODUCER_ALREADY_EXISTS,
        JiraLabels.REPRODUCER_NOT_REPRODUCIBLE,
    }:
        return 0
    return await clear_resolved_errors(
        redis_conn,
        input_data.jira_issue,
        RedisQueues.REPRODUCER_QUEUE.value,
        target_branch=input_data.target_branch,
        dry_run=dry_run,
    )


def _needs_merge_request(result: OutputSchema) -> bool:
    """Whether orchestration should commit/push an MR for this result."""
    if result.lock_deferred or result.retryable_error:
        return False
    if result.adapted_existing and result.success:
        return True
    if result.test_already_exists and not result.adapted_existing:
        return False
    return result.success


def _resolve_test_dir(tests_clone: Path, test_directory: str | None) -> Path | None:
    """Resolve the agent-reported relative test path under the tests clone.

    The agent owns naming (``Security/<CVE>``, ``Regression/<JIRA>``, or any
    other relative path it created). Orchestration never invents the location.
    Absolute paths and ``..`` segments are rejected.
    """
    if not test_directory or not test_directory.strip():
        return None

    relative = test_directory.strip().lstrip("/")
    if Path(relative).is_absolute() or ".." in Path(relative).parts:
        logger.warning("Rejecting unsafe test_directory from agent: %r", test_directory)
        return None

    resolved = (tests_clone / relative).resolve()
    try:
        resolved.relative_to(tests_clone.resolve())
    except ValueError:
        logger.warning(
            "test_directory %r resolves outside tests clone %s",
            test_directory,
            tests_clone,
        )
        return None

    if resolved.is_dir() and any(resolved.iterdir()):
        return resolved
    return None


def _test_directory_is_under_prefix(
    tests_clone: Path,
    test_directory: str | None,
    prefix: str,
) -> bool:
    """Return whether the resolved test path stays within its configured prefix."""
    if not test_directory or not test_directory.strip():
        return False

    relative = PurePosixPath(test_directory.strip().lstrip("/"))
    prefix_path = PurePosixPath(prefix)
    if (
        relative.is_absolute()
        or ".." in relative.parts
        or prefix_path.is_absolute()
        or ".." in prefix_path.parts
    ):
        return False

    root = tests_clone.resolve()
    prefix_candidate = root.joinpath(*prefix_path.parts)
    resolved_prefix = prefix_candidate.resolve()
    if resolved_prefix != prefix_candidate:
        return False

    resolved_test_dir = root.joinpath(*relative.parts).resolve()
    return resolved_test_dir.is_relative_to(resolved_prefix)


def _is_reproducer_test_dir(path: Path) -> bool:
    """Return whether *path* looks like a reproducer test directory."""
    return path.is_dir() and (
        (path / "main.fmf").is_file()
        or (path / "runtest.sh").is_file()
        or (path / "ai-test-description").is_file()
    )


def _test_directory_has_mr_changes(
    tests_clone: Path,
    test_directory: Path,
    mr_changed_paths: set[str] | None,
) -> bool:
    """Return whether the matching MR changed a file under this test directory."""
    if mr_changed_paths is None:
        return True
    relative_directory = test_directory.relative_to(tests_clone).as_posix()
    return any(
        path == relative_directory or path.startswith(f"{relative_directory}/") for path in mr_changed_paths
    )


def _discover_existing_reproducer_test_dir(
    tests_clone: Path,
    *,
    cve_id: str | None,
    jira_issue: str,
    reproducer_type: str,
    clone_root: str | None = None,
    test_directory_prefix: str | None = None,
    allow_unscoped_regression_fallback: bool = True,
    allow_single_regression_fallback: bool = True,
    mr_changed_paths: set[str] | None = None,
) -> Path | None:
    """Find the matching reproducer directory on the currently checked-out branch.

    When a sibling stream adapts an existing MR, prefer the test directory
    already present on that MR branch. When ``mr_changed_paths`` is provided,
    only reuse directories changed by that package-scoped MR. On the default
    branch, callers can disable the ambiguous single-regression fallback while
    retaining exact Jira/clone-root matches.
    """
    search_roots = [tests_clone]
    prefixed_root = None
    if test_directory_prefix:
        prefixed_root = tests_clone / test_directory_prefix
        if prefixed_root != tests_clone:
            search_roots.insert(0, prefixed_root)

    cves = _cve_only_needles(cve_id)
    if cves:
        for root in search_roots:
            for cve in cves:
                candidate = root / "Security" / cve
                if _is_reproducer_test_dir(candidate) and _test_directory_has_mr_changes(
                    tests_clone,
                    candidate,
                    mr_changed_paths,
                ):
                    return candidate

            security = root / "Security"
            if security.is_dir():
                by_name = {
                    child.name.upper(): child
                    for child in security.iterdir()
                    if child.is_dir()
                    and _is_reproducer_test_dir(child)
                    and _test_directory_has_mr_changes(tests_clone, child, mr_changed_paths)
                }
                for cve in cves:
                    if cve in by_name:
                        return by_name[cve]
        return None

    if reproducer_type == "bug":
        search_keys: list[str] = []
        root = (clone_root or "").upper()
        issue = jira_issue.upper()
        if root and root not in search_keys:
            search_keys.append(root)
        if issue not in search_keys:
            search_keys.append(issue)
        for root in search_roots:
            for key in search_keys:
                candidate = root / "Regression" / key
                if _is_reproducer_test_dir(candidate) and _test_directory_has_mr_changes(
                    tests_clone,
                    candidate,
                    mr_changed_paths,
                ):
                    return candidate

        if not allow_single_regression_fallback:
            return None

        fallback_roots = [prefixed_root] if prefixed_root is not None else []
        if mr_changed_paths is not None or (prefixed_root is None and allow_unscoped_regression_fallback):
            fallback_roots.append(tests_clone)
        for root in fallback_roots:
            regression = root / "Regression"
            if regression.is_dir():
                matches = [
                    child
                    for child in regression.iterdir()
                    if child.is_dir()
                    and _is_reproducer_test_dir(child)
                    and _test_directory_has_mr_changes(tests_clone, child, mr_changed_paths)
                ]
                if len(matches) == 1:
                    return matches[0]
    return None


async def _discover_default_branch_reproducer_test_dir(
    tests_clone: Path,
    input_data: InputSchema,
    *,
    test_directory_prefix: str | None,
    allow_unscoped_regression_fallback: bool,
    allow_single_regression_fallback: bool,
) -> Path | None:
    """Find a reusable test on the default branch without adopting an ambiguous regression test."""
    if not allow_unscoped_regression_fallback and not test_directory_prefix:
        return None

    search_root = tests_clone
    search_prefix = test_directory_prefix
    if not allow_unscoped_regression_fallback:
        search_root = tests_clone / test_directory_prefix
        search_prefix = None

    reproducer_type = "cve" if _cve_only_needles(input_data.cve_id) else "bug"
    clone_root = None
    if reproducer_type == "bug":
        clone_root = await _resolve_reproducer_clone_root(input_data.jira_issue)
    return _discover_existing_reproducer_test_dir(
        search_root,
        cve_id=input_data.cve_id,
        jira_issue=input_data.jira_issue,
        reproducer_type=reproducer_type,
        clone_root=clone_root,
        test_directory_prefix=search_prefix,
        allow_unscoped_regression_fallback=True,
        allow_single_regression_fallback=allow_single_regression_fallback,
    )


def _cve_only_needles(cve_id: str | None) -> list[str]:
    """CVE id strings used to match sibling-stream reproducer MRs."""
    if not cve_id or not cve_id.strip():
        return []
    return sorted({p.strip().upper() for p in cve_id.replace(";", ",").split(",") if p.strip()})


_REPRODUCER_MR_BRACKET_CVE = re.compile(r"\[(CVE-[0-9]{4}-[0-9]{4,})\]", re.IGNORECASE)
_REPRODUCER_MR_BRACKET_JIRA = re.compile(r"\[(RHEL-\d+)\]", re.IGNORECASE)


def _reproducer_mr_title_tags(title: str) -> tuple[set[str], set[str]]:
    """Parse canonical ``[CVE-…]`` / ``[RHEL-…]`` tags from an MR title."""
    cves = {match.upper() for match in _REPRODUCER_MR_BRACKET_CVE.findall(title)}
    jiras = {match.upper() for match in _REPRODUCER_MR_BRACKET_JIRA.findall(title)}
    return cves, jiras


def _reproducer_mr_matches_package(mr: dict, package: str) -> bool:
    """Return whether an MR title is scoped to the requested package."""
    title = mr.get("title") or ""
    title_package, separator, _ = title.partition(":")
    return bool(separator and title_package.strip() == package)


def _build_mr_title(
    result: OutputSchema,
    input_data: InputSchema,
    *,
    matched_mr: dict | None = None,
) -> str:
    """Build MR title keyed by bracket tags in the title (title-only matching).

    CVE reproducers use a single ``[CVE-…]`` tag (stable across streams).
    Regression reproducers accumulate ``[RHEL-…]`` keys when another stream's
    job updates the same open MR.
    """
    cves = _cve_only_needles(input_data.cve_id)
    if result.reproducer_type == "cve" and cves:
        tags = " ".join(f"[{cve}]" for cve in cves)
        return f"{result.package}: {tags} ymir reproducer test"

    jiras = {result.jira_issue.upper()}
    if matched_mr:
        _, existing_jiras = _reproducer_mr_title_tags(matched_mr.get("title") or "")
        jiras |= existing_jiras
    tag = "[" + ", ".join(sorted(jiras)) + "]"
    return f"{result.package}: {tag} ymir reproducer test"


def _is_reproducer_mr_title(title: str) -> bool:
    return "ymir reproducer test" in title.lower()


def _match_regression_sibling_mr(
    mrs: list[dict],
    jira_issue: str,
    *,
    package: str,
    clone_root: str | None = None,
) -> dict | None:
    """Find the canonical regression reproducer MR to extend for another stream.

    Clone-chain siblings share one MR keyed by the root issue's ``[RHEL-…]`` tag
    (same id as the create/adapt lock). When the current issue is not yet listed
    in the title, match an MR tagged with the clone root before falling back to a
    sole open regression reproducer MR.
    """
    wanted = jira_issue.upper()
    root = (clone_root or wanted).upper()
    root_match: dict | None = None
    candidates: list[dict] = []
    for mr in mrs:
        title = mr.get("title") or ""
        if not _reproducer_mr_matches_package(mr, package):
            continue
        title_cves, title_jiras = _reproducer_mr_title_tags(title)
        if title_cves or not title_jiras or not _is_reproducer_mr_title(title):
            continue
        if wanted in title_jiras:
            return mr
        if root in title_jiras:
            root_match = mr
        candidates.append(mr)
    if root_match is not None:
        return root_match
    if len(candidates) == 1:
        return candidates[0]
    return None


async def _resolve_reproducer_clone_root(jira_issue: str) -> str:
    """Return the Cloners-chain root issue key (uppercase) for MR/lock grouping."""
    try:
        return (await resolve_clone_root(jira_issue, fetch_jira_issue_issuelinks)).upper()
    except Exception:
        logger.warning(
            "Failed to resolve clone root for %s; using issue key for reproducer MR match",
            jira_issue,
            exc_info=True,
        )
        return jira_issue.upper()


class IncompleteReproducerMRListingError(RuntimeError):
    """Raised when the open-MR lookup could not retrieve every result page."""


def _match_open_reproducer_mr(
    mrs: list[dict],
    *,
    package: str,
    cve_ids: list[str] | None = None,
    jira_issue: str | None = None,
    clone_root: str | None = None,
    existing_mr_url: str | None = None,
) -> dict | None:
    """Return the open reproducer MR for this CVE or Jira issue.

    Matching uses **MR title only** via ``[CVE-…]`` or ``[RHEL-…]`` bracket
    tags (see ``_build_mr_title``). Descriptions are ignored.
    """
    if existing_mr_url:
        for mr in mrs:
            if mr.get("url") == existing_mr_url and _reproducer_mr_matches_package(mr, package):
                return mr

    wanted_cves = {cve.upper() for cve in cve_ids or [] if cve}
    wanted_jira = jira_issue.upper() if jira_issue else None
    root_jira = clone_root.upper() if clone_root else None

    for mr in mrs:
        if not _reproducer_mr_matches_package(mr, package):
            continue
        title = mr.get("title") or ""
        title_cves, title_jiras = _reproducer_mr_title_tags(title)

        if wanted_cves and wanted_cves & title_cves:
            return mr
        if wanted_jira and wanted_jira in title_jiras:
            return mr
        if root_jira and root_jira in title_jiras:
            return mr

    return None


def _gitlab_project_path(repository_url: str) -> str:
    """Extract the GitLab project path from a repository URL.

    Percent-encoding is decoded repeatedly so an encoded URL addresses the
    real project instead of a double-encoded one.
    """
    project_path = urlsplit(repository_url).path
    while True:
        decoded_path = unquote(project_path)
        if decoded_path == project_path:
            break
        project_path = decoded_path
    return project_path.strip("/").removesuffix(".git")


async def _list_open_reproducer_mrs(repository_url: str, available_tools: list[Any]) -> list[dict]:
    if not _is_gitlab_repository(repository_url):
        logger.info(
            "Skipping automatic open-MR lookup for unsupported repository host %s",
            repository_url,
        )
        return []
    project = _gitlab_project_path(repository_url)
    mrs: list[dict] = []
    page = 1
    previous_page_mrs: list[dict] | None = None
    try:
        while True:
            listed = await run_tool(
                "list_project_merge_requests",
                project=project,
                state="opened",
                labels=["ymir_reproducer"],
                page=page,
                available_tools=available_tools,
            )
            page_mrs = json.loads(listed) if isinstance(listed, str) else listed
            if not isinstance(page_mrs, list):
                raise ValueError(
                    f"Unexpected MR listing response type on page {page}: {type(page_mrs).__name__}"
                )

            if page_mrs == previous_page_mrs:
                raise ValueError(f"MR listing repeated page {page}; pagination did not advance")

            mrs.extend(page_mrs)
            if len(page_mrs) < GITLAB_MR_PAGE_SIZE:
                break
            previous_page_mrs = page_mrs
            page += 1
    except Exception as e:
        logger.warning(
            "Failed to complete open reproducer MR listing for %s on page %d: %s",
            repository_url,
            page,
            e,
        )
        raise IncompleteReproducerMRListingError(
            f"Could not retrieve complete open-MR listing for {repository_url}"
        ) from e

    logger.info("Found %d open reproducer MR(s) for %s", len(mrs), repository_url)
    return mrs


async def _match_open_reproducer_mr_for_input(
    input_data: InputSchema,
    mrs: list[dict],
) -> dict | None:
    """Match an open reproducer MR from queue input (before the agent runs)."""
    package = input_data.package
    if not package:
        return None

    cve_needles = _cve_only_needles(input_data.cve_id)
    if cve_needles:
        return _match_open_reproducer_mr(mrs, package=package, cve_ids=cve_needles)
    clone_root = await _resolve_reproducer_clone_root(input_data.jira_issue)
    matched = _match_open_reproducer_mr(
        mrs,
        package=package,
        jira_issue=input_data.jira_issue,
        clone_root=clone_root,
    )
    if matched is None:
        matched = _match_regression_sibling_mr(
            mrs,
            input_data.jira_issue,
            package=package,
            clone_root=clone_root,
        )
    return matched


def _merged_mr_lookback_days() -> int:
    """Bounded merged-MR lookback in days, overridable via environment."""
    raw = os.getenv("REPRODUCER_MERGED_MR_LOOKBACK_DAYS", str(_DEFAULT_MERGED_MR_LOOKBACK_DAYS))
    try:
        days = int(raw)
    except ValueError:
        logger.warning(
            "Invalid REPRODUCER_MERGED_MR_LOOKBACK_DAYS %r; using default %d days",
            raw,
            _DEFAULT_MERGED_MR_LOOKBACK_DAYS,
        )
        return _DEFAULT_MERGED_MR_LOOKBACK_DAYS
    return max(days, 0)


def _merged_within_lookback(mr: dict, cutoff: datetime) -> bool:
    """Whether an MR was merged at/after *cutoff*; unreadable data stays accepted.

    GitLab's ``updated_at`` also moves on comments and label changes, so an
    old MR can re-enter the ``updated_after`` listing; ``merged_at`` is the
    authoritative bound and is enforced whenever it is readable. MRs without
    it (e.g. an older gateway that does not return the field yet) are kept —
    their listing was already bounded by ``updated_after``.
    """
    merged_at = mr.get("merged_at")
    if not merged_at:
        return True
    try:
        merged = datetime.fromisoformat(str(merged_at).replace("Z", "+00:00"))
    except ValueError:
        logger.debug(
            "Unparseable merged_at %r for MR %s",
            merged_at,
            mr.get("url") or mr.get("iid"),
        )
        return True
    if merged.tzinfo is None:
        merged = merged.replace(tzinfo=UTC)
    return merged >= cutoff


async def _list_recent_merged_reproducer_mrs(
    repository_url: str,
    available_tools: list[Any],
) -> list[dict]:
    """List MRs merged within the lookback window, newest first.

    Unlike the open-MR lookup this lists MRs of all authors and without the
    ``ymir_reproducer`` label: human-written tests merged recently must be
    discovered too. The window is bounded server-side by ``merged_after``
    (plus ``updated_after`` to bound the query itself) and the pagination,
    and ``merged_at`` is enforced client-side so the window really means
    *merged* within it even on gateways that ignore ``merged_after``.
    Failures are non-fatal on purpose — when MR history is unavailable,
    discovery falls back to the clone-based search, so this returns an
    empty list instead of raising.
    """
    if not _is_gitlab_repository(repository_url):
        logger.info(
            "Skipping merged-MR lookup for unsupported repository host %s",
            repository_url,
        )
        return []

    cutoff = datetime.now(UTC) - timedelta(days=_merged_mr_lookback_days())
    project = _gitlab_project_path(repository_url)
    mrs: list[dict] = []
    page = 1
    previous_page_mrs: list[dict] | None = None
    try:
        while True:
            listed = await run_tool(
                "list_project_merge_requests",
                project=project,
                state="merged",
                order_by="updated_at",
                sort="desc",
                updated_after=cutoff.strftime("%Y-%m-%dT%H:%M:%SZ"),
                # Server-side merged_at bound: without it, results ordered by
                # updated_at could fill every scanned page with old merges
                # that merely received comments, crowding out a recently
                # merged test. Enforced again client-side below for gateways
                # that ignore the parameter.
                merged_after=cutoff.strftime("%Y-%m-%dT%H:%M:%SZ"),
                page=page,
                available_tools=available_tools,
            )
            page_mrs = json.loads(listed) if isinstance(listed, str) else listed
            if not isinstance(page_mrs, list):
                raise ValueError(
                    f"Unexpected MR listing response type on page {page}: {type(page_mrs).__name__}"
                )

            if page_mrs == previous_page_mrs:
                raise ValueError(f"MR listing repeated page {page}; pagination did not advance")

            mrs.extend(page_mrs)
            if len(page_mrs) < GITLAB_MR_PAGE_SIZE:
                break
            if page >= _MAX_MERGED_MR_PAGES:
                # A busy shared repository must not stall bootstrap: the
                # window already bounds the result, this caps the pages read.
                logger.warning(
                    "Merged-MR lookup for %s stopped at page cap %d",
                    repository_url,
                    _MAX_MERGED_MR_PAGES,
                )
                break
            previous_page_mrs = page_mrs
            page += 1
    except Exception as e:
        logger.warning(
            "Merged-MR lookup failed for %s: %s (falling back to clone-based discovery)",
            repository_url,
            e,
        )
        return []

    bounded_mrs = [mr for mr in mrs if _merged_within_lookback(mr, cutoff)]
    logger.info(
        "Found %d merged MR(s) within lookback for %s (%d dropped by merged_at)",
        len(bounded_mrs),
        repository_url,
        len(mrs) - len(bounded_mrs),
    )
    return bounded_mrs


def _merged_mr_references_needle(mr: dict, needles: list[str]) -> bool:
    """Whether a merged MR title or description mentions any correlation needle.

    Needles must match as delimited identifiers: ``RHEL-123`` must not match
    ``RHEL-1234`` and ``CVE-2025-123`` must not match ``CVE-2025-12345``,
    otherwise bootstrap could reuse an unrelated merged test. Alphanumeric
    boundaries provide the delimiting — separators like ``-`` or ``/`` still
    match (branch or directory names reference the issue legitimately).
    """
    haystack = f"{mr.get('title') or ''}\n{mr.get('description') or ''}".upper()
    return any(re.search(rf"(?<![A-Z0-9]){re.escape(needle)}(?![A-Z0-9])", haystack) for needle in needles)


def _merged_mr_title_prefix_matches(mr: dict, package: str) -> bool:
    """Whether an MR title's package prefix matches *package*.

    Only an explicit ``<package>:`` prefix counts as title-based package
    evidence — the same rule the open-MR path applies. Titles without a
    package-looking prefix carry no evidence either way: the CVE needle stays
    the primary correlation signal, but in scoped repositories such an MR is
    reused only when it also changed a directory under the configured prefix.
    """
    match = _PACKAGE_TITLE_PREFIX_RE.match(mr.get("title") or "")
    if match is None:
        return False
    return match.group(1) == package


async def _merged_mr_changed_paths(tests_clone: Path, mr: dict) -> tuple[set[str], set[str]] | None:
    """Changed file paths of a merged MR, computed from the local clone.

    Returns ``(all_paths, added_paths)``: every changed path plus the subset
    git reports as newly added (status ``A``). GitLab MR listings do not
    return per-MR diffs, but they do return commit SHAs, so the same
    information can be read from the clone we already have without extra
    API calls. For squash and merge commits the diff against the first
    parent is exactly what the MR delivered. When only the head ``sha`` is
    available (fast-forward merges), the diff covers just that final
    commit — a best-effort partial view of a multi-commit MR. The SHA is
    validated as a plain 40-hex string first — anything else could be
    parsed as a git option (same check as ``get_remote_branch_head``).
    """
    sha = mr.get("squash_commit_sha") or mr.get("merge_commit_sha") or mr.get("sha")
    if not sha:
        return None
    if _COMMIT_SHA_RE.fullmatch(sha) is None:
        logger.warning(
            "Merged MR %s carries a malformed commit SHA %r",
            mr.get("url") or mr.get("iid"),
            sha,
        )
        return None
    # A merged MR may target a non-default branch (e.g. a release branch);
    # only merges that actually landed on the checked-out default branch
    # count as delivered. Otherwise the default-branch directory the paths
    # would map onto never received the correlated change.
    exit_code, _, _ = await run_subprocess(
        ["git", "merge-base", "--is-ancestor", sha, "HEAD"],
        cwd=tests_clone,
    )
    if exit_code != 0:
        logger.info(
            "Skipping merged MR %s: commit %s is not reachable from the checked-out branch",
            mr.get("url") or mr.get("iid"),
            sha,
        )
        return None
    try:
        output, _ = await check_subprocess(
            ["git", "diff", "--name-status", "--no-renames", f"{sha}^", sha],
            cwd=tests_clone,
        )
    except Exception as exc:
        logger.warning(
            "Could not read changed paths for merged MR %s: %s",
            mr.get("url") or mr.get("iid"),
            exc,
        )
        return None
    all_paths: set[str] = set()
    added_paths: set[str] = set()
    for line in (output or "").splitlines():
        # --name-status rows are "<status>\t<path>"; statuses may carry a
        # score suffix (e.g. M100). R/C rows are excluded by --no-renames.
        parts = line.split("\t", 1)
        if len(parts) != 2:
            continue
        status, path = parts[0], parts[1]
        if not path:
            continue
        all_paths.add(path)
        if status.startswith("A"):
            added_paths.add(path)
    return all_paths, added_paths


def _test_dirs_from_changed_paths(
    tests_clone: Path,
    changed_paths: set[str],
    added_paths: set[str] | None = None,
) -> list[str]:
    """Map MR-changed files onto test directories present in the clone.

    Walks up from every changed path to the closest directory holding a
    ``main.fmf``; paths outside any test directory (repo metadata, docs) are
    ignored. The clone sits on the default branch, so a directory present
    there means the merged MR's test is on the default branch. Directories
    that received newly **added** files are listed first: an MR that adds a
    new test while also editing an older, alphabetically earlier test must
    surface its own test, not the unrelated edit.
    """
    directories: list[str] = []
    added_directories: list[str] = []
    for path in sorted(changed_paths):
        relative = PurePosixPath(path)
        if relative.is_absolute() or ".." in relative.parts:
            continue
        current = tests_clone.joinpath(*relative.parts)
        if current.is_file():
            current = current.parent
        # Stop at the clone root; the parent guard keeps the walk safe even
        # for unexpected inputs.
        while current != tests_clone and current.parent != current:
            if (current / "main.fmf").is_file():
                posix = current.relative_to(tests_clone).as_posix()
                if posix not in directories:
                    directories.append(posix)
                    if added_paths is not None and path in added_paths:
                        added_directories.append(posix)
                break
            current = current.parent
    return added_directories + [directory for directory in directories if directory not in added_directories]


async def _discover_merged_reproducer_test_dir(
    tests_clone: Path,
    input_data: InputSchema,
    repository_url: str,
    available_tools: list[Any],
    *,
    test_directory_prefix: str | None = None,
    scoped_repository: bool = False,
) -> tuple[str | None, dict | None]:
    """Find a test added by a recently merged MR correlated with this issue.

    Correlation uses MR metadata (title/description mentioning the Jira issue,
    its Cloners root, or the CVE id) plus the MR's changed test paths — this
    catches tests whose files never mention the id, which the clone-based
    search misses. Returns ``(relative_test_directory, merged_mr)``.

    In scoped repositories (custom ``test_repository`` or configured
    ``test_directory_prefix``) a match that relies on the **CVE id alone**
    additionally needs package evidence: a package-prefixed MR title or a
    changed test directory under the configured prefix. A match via the Jira
    issue (or its clone root) is globally unique and trusted on its own,
    even when the job also carries a CVE.
    """
    if not _is_gitlab_repository(repository_url):
        return None, None

    mrs = await _list_recent_merged_reproducer_mrs(repository_url, available_tools)
    if not mrs:
        return None, None

    cve_needles = _cve_only_needles(input_data.cve_id)
    # The clone root is a globally unique match key regardless of job type.
    # Resolve it for CVE jobs too: a merged MR citing only the original
    # issue of the Cloners chain must still match (and be trusted without
    # package evidence) even when the job carries a CVE.
    clone_root = await _resolve_reproducer_clone_root(input_data.jira_issue)
    jira_needles = [key for key in (input_data.jira_issue.upper(), clone_root) if key]

    for mr in mrs:
        # Jira and CVE matches are tracked separately: the package-evidence
        # gate below must only apply to matches that rely on the CVE alone.
        matched_jira = _merged_mr_references_needle(mr, jira_needles)
        matched_cve = bool(cve_needles) and _merged_mr_references_needle(mr, cve_needles)
        if not (matched_jira or matched_cve):
            continue
        changed_paths_result = await _merged_mr_changed_paths(tests_clone, mr)
        if not changed_paths_result:
            continue
        changed_paths, added_paths = changed_paths_result
        test_directories = _test_dirs_from_changed_paths(tests_clone, changed_paths, added_paths)
        if not test_directories:
            continue

        if scoped_repository and matched_cve and not matched_jira:
            # Same CVE, possibly several packages in one repository: accept the
            # MR only when it is visibly ours, and prefer our scoped directory
            # when the MR touched tests of several packages.
            title_prefix_matches = _merged_mr_title_prefix_matches(mr, input_data.package or "")
            prefixed_directories = [
                directory
                for directory in test_directories
                if test_directory_prefix and directory.startswith(f"{test_directory_prefix}/")
            ]
            if not title_prefix_matches and not prefixed_directories:
                logger.info(
                    "Skipping merged MR %s: CVE match without package evidence in scoped repository",
                    mr.get("url") or mr.get("iid"),
                )
                continue
            if prefixed_directories:
                test_directories = prefixed_directories

        return test_directories[0], mr

    return None, None


async def _last_commit_timestamps_by_path(
    tests_clone: Path,
    history_limit: int = _REFERENCE_GIT_HISTORY_LIMIT,
) -> dict[str, int]:
    """Map tracked paths to the newest commit timestamp (Unix epoch) that touched them.

    Epoch seconds are compared numerically — ``%cI`` strings with different
    UTC offsets do not sort chronologically, which would rank tests by the
    committer's timezone instead of recency. Reads bounded history, newest
    first; directories untouched within that window simply rank last.
    """
    try:
        log, _ = await check_subprocess(
            ["git", "log", "--format=@@%ct", "--name-only", f"-{history_limit}"],
            cwd=tests_clone,
        )
    except Exception as exc:
        logger.warning("Could not read commit history in %s: %s", tests_clone, exc)
        return {}

    # git log emits, per commit, the marked timestamp line and then the
    # changed paths; the @@ marker cannot be confused with a path. The log is
    # newest-first, so the first timestamp seen for a path is the newest one.
    timestamps: dict[str, int] = {}
    current_time: int | None = None
    for line in (log or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue  # separators between commit blocks carry no meaning
        if stripped.startswith("@@"):
            try:
                current_time = int(stripped[2:])
            except ValueError:
                current_time = None
            continue
        if current_time is not None:
            timestamps.setdefault(stripped, current_time)
    return timestamps


async def _discover_reference_test_directories(
    tests_clone: Path,
    *,
    cve_id: str | None,
    test_directory_prefix: str | None = None,
    exclude_directories: list[str] | None = None,
    limit: int = _MAX_REFERENCE_TEST_DIRECTORIES,
) -> list[str]:
    """Pick recent repository tests to use as conventions examples.

    Scans the whole clone for tracked ``main.fmf`` directories, prefers the
    category the new test will live in (``Security/`` for CVEs,
    ``Regression/`` for bugs) and the configured prefix, and returns the most
    recently touched candidates. The agent reads them before writing a new
    test and follows their framework, helpers, metadata, and layout.
    Candidates containing symlinks are skipped: the agent's reads must stay
    inside the clone.
    """
    excluded = {directory for directory in (exclude_directories or []) if directory}
    try:
        tracked, _ = await check_subprocess(
            ["git", "ls-files", "--", "*/main.fmf", "main.fmf"],
            cwd=tests_clone,
        )
    except Exception as exc:
        logger.warning("Could not list tracked test directories in %s: %s", tests_clone, exc)
        return []

    candidates: set[str] = set()
    for line in (tracked or "").splitlines():
        directory = PurePosixPath(line.strip()).parent.as_posix()
        if directory in ("", "."):
            continue  # a root main.fmf is repository metadata, not a test
        candidates.add(directory)
    candidates -= excluded
    # The agent will be told to read these directories; symlinked entries
    # must not steer those reads outside the clone.
    candidates = {
        directory for directory in candidates if _directory_is_symlink_free(tests_clone / directory)
    }
    if not candidates:
        return []

    # Recency per test directory: newest timestamp among its files.
    path_timestamps = await _last_commit_timestamps_by_path(tests_clone)
    directory_timestamps: dict[str, int] = {}
    for path, timestamp in path_timestamps.items():
        directory = PurePosixPath(path).parent.as_posix()
        if directory not in candidates:
            continue
        known = directory_timestamps.get(directory)
        if known is None or timestamp > known:
            directory_timestamps[directory] = timestamp

    preferred_category = "Security" if _cve_only_needles(cve_id) else "Regression"

    def _relative_to_prefix(directory: str) -> str:
        if test_directory_prefix and directory.startswith(f"{test_directory_prefix}/"):
            return directory[len(test_directory_prefix) + 1 :]
        return directory.lstrip("/")

    # Sort newest first, then (stably) prefer the target category and prefix.
    ordered = sorted(candidates, key=lambda d: directory_timestamps.get(d, 0), reverse=True)
    ordered.sort(
        key=lambda d: (
            0
            if _relative_to_prefix(d).startswith(f"{preferred_category}/")
            or _relative_to_prefix(d) == preferred_category
            else 1,
            0 if not test_directory_prefix or d.startswith(f"{test_directory_prefix}/") else 1,
        )
    )
    return ordered[:limit]


# Directory names that mark shared helper locations in tests repositories.
_SHARED_LIBRARY_DIR_NAMES = {"libraries", "common", "helpers"}


def _directory_is_symlink_free(directory: Path) -> bool:
    """Whether *directory* and everything under it is free of symlinks.

    Git tracks symlinks as symlinks: a contributor-planted link inside a
    test or library directory would make the agent's file reads resolve
    outside the clone (shared workspace data, mounted service keys).
    Anything bootstrap recommends for reading must therefore be symlink
    free — a convention example that needs a symlink is not worth the
    escape hatch.
    """
    if directory.is_symlink():
        return False
    for root, dirs, files in os.walk(directory, followlinks=False):
        for name in dirs:
            if (Path(root) / name).is_symlink():
                return False
        for name in files:
            if (Path(root) / name).is_symlink():
                return False
    return True


def _is_root_library(entry: str) -> bool:
    """Whether *entry* is a repository-root library (not nested in a subtree)."""
    parts = PurePosixPath(entry).parts
    if parts and parts[0] == "Library":
        return len(parts) <= 2
    return len(parts) == 1


def _is_inside_test_directory(entry: PurePosixPath, tracked: set[PurePosixPath]) -> bool:
    """Whether an ancestor directory of *entry* is a test directory.

    A helper whose ancestor holds a tracked ``main.fmf`` belongs to that
    test, not to the repository — reporting it as shared would tell the
    agent to prefer one test's private helpers.
    """
    for depth in range(1, len(entry.parts)):
        if PurePosixPath(*entry.parts[:depth], "main.fmf") in tracked:
            return True
    return False


async def _discover_shared_test_libraries(
    tests_clone: Path,
    test_directory_prefix: str | None = None,
    limit: int = 5,
) -> list[str]:
    """Find shared helper libraries shipped inside the tests repository.

    Repositories centralize helpers in a beakerlib ``Library/<name>/lib.sh``
    layout, a plain ``lib.sh``, or ``libraries/`` / ``common/`` /
    ``helpers/`` directories that existing tests source or import. New tests
    must prefer these over custom code (the repository convention this
    workflow follows), so bootstrap reports their locations and the agent
    reads them on demand. Detection is layout-based over tracked paths and
    costs no LLM tokens; nothing is read here.

    Helpers inside a test directory (an ancestor holds ``main.fmf``) are the
    test's own and are skipped, and a ``Library/<name>`` entry counts only
    when its ``lib.sh`` is tracked. Entries containing symlinks are skipped
    as well — the agent's reads must stay inside the clone. When a
    ``test_directory_prefix`` is configured, only repository-root libraries
    and libraries under the prefix are reported, prefix-local ones first — a
    shared repository must not steer the agent towards other packages'
    helpers.
    """
    try:
        tracked_output, _ = await check_subprocess(["git", "ls-files"], cwd=tests_clone)
    except Exception as exc:
        logger.warning("Could not list tracked files in %s: %s", tests_clone, exc)
        return []

    lines = [line.strip() for line in (tracked_output or "").splitlines() if line.strip()]
    tracked = {PurePosixPath(line) for line in lines}

    libraries: list[str] = []
    seen: set[str] = set()
    for line in lines:
        path = PurePosixPath(line)
        if not path.parts or path.is_absolute():
            continue
        parts = path.parts

        if parts[0] == "Library":
            # beakerlib library layout: group per Library/<name>, and only
            # complete libraries (their lib.sh is tracked) count.
            if len(parts) < 2 or PurePosixPath("Library", parts[1], "lib.sh") not in tracked:
                continue
            entry = PurePosixPath(parts[0], parts[1])
        elif path.name == "lib.sh":
            # Plain helper script: report the file path itself so the agent
            # sees exactly what to source.
            entry = path
        elif any(part in _SHARED_LIBRARY_DIR_NAMES for part in parts[:-1]):
            # Shared helper directory anywhere in the tree: report the
            # directory, files inside it are read on demand.
            index = next(i for i, part in enumerate(parts[:-1]) if part in _SHARED_LIBRARY_DIR_NAMES)
            entry = PurePosixPath(*parts[: index + 1])
        else:
            continue

        if _is_inside_test_directory(entry, tracked):
            continue
        # The agent will be told to read these helpers; symlinked entries
        # must not steer those reads outside the clone.
        entry_path = tests_clone.joinpath(*entry.parts)
        if entry_path.is_symlink() or (entry_path.is_dir() and not _directory_is_symlink_free(entry_path)):
            continue
        if entry.as_posix() not in seen:
            seen.add(entry.as_posix())
            libraries.append(entry.as_posix())

    if test_directory_prefix:
        prefix = f"{test_directory_prefix.strip('/')}/"
        libraries = [entry for entry in libraries if entry.startswith(prefix) or _is_root_library(entry)]
        # Stable ranking: prefix-local libraries first.
        libraries.sort(key=lambda entry: 0 if entry.startswith(prefix) else 1)
    return libraries[:limit]


async def _discover_default_branch_or_merged_test(
    tests_clone: Path,
    input_data: InputSchema,
    *,
    repository_url: str,
    available_tools: list[Any],
    test_directory_prefix: str | None,
    allow_unscoped_regression_fallback: bool,
    allow_single_regression_fallback: bool,
    scoped_repository: bool,
) -> tuple[Path | None, str | None]:
    """Find a reusable test on the default branch, then via recently merged MRs.

    The merged-MR pass runs only when the clone-based search found nothing;
    it correlates MR metadata with the issue/CVE and maps the MR's changed
    paths to test directories (PACKIT-5589). Returns the discovered test
    directory and the merged MR URL when that pass matched.
    """
    discovered = await _discover_default_branch_reproducer_test_dir(
        tests_clone,
        input_data,
        test_directory_prefix=test_directory_prefix,
        allow_unscoped_regression_fallback=allow_unscoped_regression_fallback,
        allow_single_regression_fallback=allow_single_regression_fallback,
    )
    if discovered is not None:
        return discovered, None

    merged_directory, merged_mr = await _discover_merged_reproducer_test_dir(
        tests_clone,
        input_data,
        repository_url,
        available_tools,
        test_directory_prefix=test_directory_prefix,
        scoped_repository=scoped_repository,
    )
    if merged_directory is None:
        return None, None

    merged_mr_url = (merged_mr or {}).get("url")
    logger.info(
        "Merged MR %s already carries a test for %s at %s",
        merged_mr_url,
        input_data.jira_issue,
        merged_directory,
    )
    return tests_clone / merged_directory, merged_mr_url


def _validated_reference_test(tests_clone: Path, configured: str | None) -> str | None:
    """Return the configured reference test when it exists in the clone.

    The path comes from package rules, so it can go stale when the test is
    renamed or removed. A missing or non-test path is logged and ignored
    rather than handed to the agent, which would waste a read on a dead path.
    The candidate is also resolved and must stay inside the clone — a symlink
    planted in the repository must not point the agent at files outside it.
    """
    if not configured:
        return None

    relative = PurePosixPath(configured.strip("/"))
    if relative.is_absolute() or ".." in relative.parts or not relative.parts:
        logger.warning("Ignoring unsafe configured reference_test %r", configured)
        return None

    candidate = tests_clone.joinpath(*relative.parts)
    resolved = candidate.resolve()
    if not resolved.is_relative_to(tests_clone.resolve()):
        logger.warning(
            "Configured reference_test %r resolves outside the tests clone; using discovery only",
            configured,
        )
        return None
    if not resolved.is_dir():
        logger.warning(
            "Configured reference_test %r does not exist in the tests clone; using discovery only",
            configured,
        )
        return None
    if not (resolved / "main.fmf").is_file():
        logger.warning(
            "Configured reference_test %r has no main.fmf; using discovery only",
            configured,
        )
        return None
    if not _directory_is_symlink_free(resolved):
        logger.warning(
            "Configured reference_test %r contains a symlink; using discovery only",
            configured,
        )
        return None
    return relative.as_posix()


async def _prepare_reference_context(
    tests_clone: Path,
    input_data: InputSchema,
    discovered: Path | None,
    test_directory_prefix: str | None,
    configured_reference_test: str | None = None,
) -> tuple[list[str], list[str], str | None]:
    """Reference tests and shared libraries for the prompt.

    A ``reference_test`` configured in the package rules is the maintainer's
    canonical conventions example and always comes first; automatically
    selected recent tests fill the remaining slots. Returns the reference
    directories, the shared libraries, and the configured example when it
    resolved. Everything is empty when an existing test is being reused or
    adapted — the agent then works with that test as-is.
    """
    if discovered is not None:
        return [], [], None

    # Never offer the directory the new test itself will occupy as an example.
    excluded: list[str] = []
    cve_needles = _cve_only_needles(input_data.cve_id)
    if cve_needles:
        excluded = [f"Security/{cve}" for cve in cve_needles]
    else:
        excluded = [f"Regression/{input_data.jira_issue.upper()}"]

    references: list[str] = []
    configured = _validated_reference_test(tests_clone, configured_reference_test)
    if configured:
        references.append(configured)
        excluded.append(configured)

    references.extend(
        await _discover_reference_test_directories(
            tests_clone,
            cve_id=input_data.cve_id,
            test_directory_prefix=test_directory_prefix,
            exclude_directories=excluded,
            limit=max(_MAX_REFERENCE_TEST_DIRECTORIES - len(references), 0),
        )
    )
    libraries = await _discover_shared_test_libraries(tests_clone, test_directory_prefix)
    return references, libraries, configured


async def _tracked_test_directories(tests_clone: Path) -> list[str]:
    """Every tracked ``main.fmf`` parent directory, repo-relative.

    Recorded before the agent runs so adaptations of any pre-existing test
    are accepted even when bootstrap itself did not match it. The root
    ``main.fmf`` (repository metadata) is not a test directory.
    """
    try:
        tracked, _ = await check_subprocess(
            ["git", "ls-files", "--", "*/main.fmf", "main.fmf"],
            cwd=tests_clone,
        )
    except Exception as exc:
        logger.warning("Could not list tracked test directories in %s: %s", tests_clone, exc)
        return []

    directories: list[str] = []
    for line in (tracked or "").splitlines():
        directory = PurePosixPath(line.strip()).parent.as_posix()
        if directory in ("", "."):
            continue
        directories.append(directory)
    return sorted(set(directories))


async def _bootstrap_tests_clone(
    working_dir: Path,
    input_data: InputSchema,
    available_tools: list[Any],
    repository_url: str | None = None,
    test_directory_prefix: str | None = None,
    allow_unscoped_regression_fallback: bool = True,
    require_mr_changed_paths: bool = False,
    reference_test: str | None = None,
) -> TestsCloneBootstrap:
    """Clone tests and bootstrap existing MR or default-branch tests."""
    package = _validate_reproducer_package_name(input_data.package)
    tests_clone = _tests_clone_path(working_dir, package)
    repository = repository_url or _default_test_repository_url(package)
    is_custom_repository = repository.rstrip("/") != _default_test_repository_url(package)
    allow_single_default_regression_fallback = not is_custom_repository or bool(test_directory_prefix)

    await run_tool(
        "clone_repository",
        repository=repository,
        clone_path=str(tests_clone),
        available_tools=available_tools,
    )

    mrs = await _list_open_reproducer_mrs(repository, available_tools)
    matched = await _match_open_reproducer_mr_for_input(input_data, mrs)
    if not matched:
        logger.info(
            "No open reproducer MR for %s — tests clone left on default branch",
            input_data.jira_issue,
        )
        discovered, merged_mr_url = await _discover_default_branch_or_merged_test(
            tests_clone,
            input_data,
            repository_url=repository,
            available_tools=available_tools,
            test_directory_prefix=test_directory_prefix,
            allow_unscoped_regression_fallback=allow_unscoped_regression_fallback,
            allow_single_regression_fallback=allow_single_default_regression_fallback,
            scoped_repository=is_custom_repository or bool(test_directory_prefix),
        )
        pre_existing_test_directories = await _tracked_test_directories(tests_clone)
        (
            reference_test_directories,
            shared_test_libraries,
            resolved_reference_test,
        ) = await _prepare_reference_context(
            tests_clone,
            input_data,
            discovered,
            test_directory_prefix,
            reference_test,
        )
        return TestsCloneBootstrap(
            tests_clone=tests_clone,
            existing_test_directory=(str(discovered.relative_to(tests_clone)) if discovered else None),
            merged_mr_url=merged_mr_url,
            reference_test_directories=reference_test_directories,
            shared_test_libraries=shared_test_libraries,
            reference_test=resolved_reference_test,
            pre_existing_test_directories=pre_existing_test_directories,
        )

    mr_url = matched.get("url")
    if not mr_url:
        logger.warning("Matched reproducer MR for %s has no URL", input_data.jira_issue)
        return TestsCloneBootstrap(
            tests_clone=tests_clone,
            rejected_mr_source_branch=matched.get("source_branch"),
        )

    default_branch, _ = await check_subprocess(["git", "branch", "--show-current"], cwd=tests_clone)
    default_branch = default_branch.strip()

    details_raw = await run_tool(
        "get_merge_request_details",
        merge_request_url=mr_url,
        available_tools=available_tools,
    )
    details = MergeRequestDetails.model_validate(details_raw)
    branch = details.source_branch or matched.get("source_branch")
    if not branch:
        raise RuntimeError(f"Open reproducer MR {mr_url} has no source branch")

    await run_tool(
        "fetch_branch",
        repository=details.source_repo,
        branch=branch,
        clone_path=str(tests_clone),
        available_tools=available_tools,
    )
    await check_subprocess(["git", "checkout", "-f", branch], cwd=tests_clone)

    mr_changed_paths = None
    if require_mr_changed_paths:
        try:
            changed_files, _ = await check_subprocess(
                ["git", "diff", "--name-only", f"origin/{details.target_branch}...HEAD"],
                cwd=tests_clone,
            )
            mr_changed_paths = {path for path in changed_files.splitlines() if path}
        except Exception as exc:
            logger.warning(
                "Could not verify changed test paths for shared-repository MR %s: %s",
                mr_url,
                exc,
            )
            raise IncompleteReproducerMRListingError(
                f"Could not verify changed paths for shared-repository MR {mr_url}"
            ) from exc

    reproducer_type = "cve" if _cve_only_needles(input_data.cve_id) else "bug"
    clone_root = None
    if reproducer_type == "bug":
        clone_root = await _resolve_reproducer_clone_root(input_data.jira_issue)
    discovered = _discover_existing_reproducer_test_dir(
        tests_clone,
        cve_id=input_data.cve_id,
        jira_issue=input_data.jira_issue,
        reproducer_type=reproducer_type,
        clone_root=clone_root,
        test_directory_prefix=test_directory_prefix,
        allow_unscoped_regression_fallback=allow_unscoped_regression_fallback,
        mr_changed_paths=mr_changed_paths,
    )
    existing_test_directory = None
    if discovered:
        existing_test_directory = str(discovered.relative_to(tests_clone))
    else:
        logger.warning(
            "Checked out reproducer MR %s on %s but found no matching test directory",
            mr_url,
            branch,
        )
        await check_subprocess(["git", "checkout", "-f", default_branch], cwd=tests_clone)
        default_branch_test, merged_mr_url = await _discover_default_branch_or_merged_test(
            tests_clone,
            input_data,
            repository_url=repository,
            available_tools=available_tools,
            test_directory_prefix=test_directory_prefix,
            allow_unscoped_regression_fallback=allow_unscoped_regression_fallback,
            allow_single_regression_fallback=allow_single_default_regression_fallback,
            scoped_repository=is_custom_repository or bool(test_directory_prefix),
        )
        pre_existing_test_directories = await _tracked_test_directories(tests_clone)
        (
            reference_test_directories,
            shared_test_libraries,
            resolved_reference_test,
        ) = await _prepare_reference_context(
            tests_clone,
            input_data,
            default_branch_test,
            test_directory_prefix,
            reference_test,
        )
        return TestsCloneBootstrap(
            tests_clone=tests_clone,
            existing_test_directory=(
                str(default_branch_test.relative_to(tests_clone)) if default_branch_test else None
            ),
            rejected_mr_url=mr_url,
            rejected_mr_source_branch=branch,
            merged_mr_url=merged_mr_url,
            reference_test_directories=reference_test_directories,
            shared_test_libraries=shared_test_libraries,
            reference_test=resolved_reference_test,
            pre_existing_test_directories=pre_existing_test_directories,
        )

    logger.info(
        "Bootstrapped tests clone for %s on MR branch %s (test dir: %s)",
        input_data.jira_issue,
        branch,
        existing_test_directory or "unknown",
    )
    return TestsCloneBootstrap(
        tests_clone=tests_clone,
        existing_mr_url=mr_url,
        mr_source_branch=branch,
        existing_test_directory=existing_test_directory,
        matched_mr=matched,
    )


async def _resolve_reproducer_mr_target(
    result: OutputSchema,
    agent_input: InputSchema,
    package: str,
    available_tools: list[Any],
    *,
    repository_url: str | None = None,
    bootstrap: TestsCloneBootstrap | None = None,
) -> tuple[str | None, str, dict | None]:
    """Resolve MR URL, git branch, and matched MR metadata for create/adapt push.

    When an open ``ymir_reproducer`` MR already exists for the same CVE, sibling
    stream jobs must update that MR's source branch — the MR does not need to be
    merged first. Regression (non-CVE) jobs accumulate ``[RHEL-…]`` keys in the
    MR title when another stream extends the same open MR.
    """
    default_repository = _default_test_repository_url(package)
    is_custom_repository = bool(repository_url and repository_url.rstrip("/") != default_repository)
    fallback_branch = (
        f"reproducer/{package}/{result.jira_issue}"
        if is_custom_repository
        else f"reproducer/{result.jira_issue}"
    )
    if bootstrap is not None:
        # Bootstrap is authoritative: it only carries an MR after finding its
        # matching test branch. Do not re-discover a rejected MR from agent output.
        matched = bootstrap.matched_mr
        if matched is None:
            result.existing_mr_url = None
            if bootstrap.rejected_mr_source_branch == fallback_branch:
                rejected_mr_path = urlsplit(bootstrap.rejected_mr_url or "").path
                rejected_mr_iid = re.search(r"/merge_requests/(\d+)(?:/|$)", rejected_mr_path)
                if bootstrap.existing_test_directory and rejected_mr_iid:
                    # The rejected MR did not change this test. Keep its branch
                    # untouched and publish any adaptation to a distinct branch.
                    fallback_branch = f"{fallback_branch}-recovered-{rejected_mr_iid.group(1)}"
                else:
                    raise RuntimeError(
                        "Refusing to overwrite rejected open reproducer MR "
                        f"{bootstrap.rejected_mr_url or '<unknown URL>'} on branch {fallback_branch}"
                    )
    else:
        repository = repository_url or _default_test_repository_url(package)
        mrs = await _list_open_reproducer_mrs(repository, available_tools)
        cve_needles = _cve_only_needles(agent_input.cve_id)
        if cve_needles:
            matched = _match_open_reproducer_mr(
                mrs,
                package=package,
                cve_ids=cve_needles,
                existing_mr_url=result.existing_mr_url,
            )
        else:
            clone_root = await _resolve_reproducer_clone_root(agent_input.jira_issue)
            matched = _match_open_reproducer_mr(
                mrs,
                package=package,
                jira_issue=result.jira_issue,
                clone_root=clone_root,
                existing_mr_url=result.existing_mr_url,
            )
            if matched is None and result.reproducer_type == "bug":
                matched = _match_regression_sibling_mr(
                    mrs,
                    result.jira_issue,
                    package=package,
                    clone_root=clone_root,
                )

    if matched:
        mr_url = matched.get("url")
        branch = matched.get("source_branch") or fallback_branch
        if mr_url:
            result.existing_mr_url = mr_url
        result.adapted_existing = True
        logger.info(
            "Updating existing reproducer MR %s on branch %s for %s",
            mr_url,
            branch,
            result.jira_issue,
        )
        return mr_url, branch, matched

    return result.existing_mr_url, fallback_branch, None


async def _prepare_reproducer_branch(
    tests_clone: Path,
    test_dir: Path,
    update_branch: str,
    *,
    existing_mr_url: str | None,
    available_tools: list[Any],
    bootstrap: TestsCloneBootstrap | None = None,
) -> tuple[str, Path]:
    """Ensure the local clone is on the branch that will be pushed.

    When orchestration bootstrapped an open MR before the agent ran, the agent
    already worked on the fork branch in place — do not re-checkout or overlay.
    """
    if bootstrap and bootstrap.mr_source_branch and bootstrap.existing_mr_url:
        branch = bootstrap.mr_source_branch
        head, _ = await check_subprocess(["git", "branch", "--show-current"], cwd=tests_clone)
        if head.strip() != branch:
            await check_subprocess(["git", "checkout", "-f", branch], cwd=tests_clone)
        return branch, test_dir

    if existing_mr_url:
        try:
            details_raw = await run_tool(
                "get_merge_request_details",
                merge_request_url=existing_mr_url,
                available_tools=available_tools,
            )
            details = MergeRequestDetails.model_validate(details_raw)
            branch = details.source_branch or update_branch
            await run_tool(
                "fetch_branch",
                repository=details.source_repo,
                branch=branch,
                clone_path=str(tests_clone),
                available_tools=available_tools,
            )
            await check_subprocess(["git", "checkout", "-f", branch], cwd=tests_clone)
            logger.info(
                "Checked out existing MR source branch %s for adapt (%s)",
                branch,
                existing_mr_url,
            )
            return branch, test_dir
        except Exception as e:
            logger.warning(
                "Failed to fetch/checkout existing MR branch for %s "
                "(wanted %s); falling back to checkout -B from local HEAD: %s",
                existing_mr_url,
                update_branch,
                e,
            )

    await check_subprocess(["git", "checkout", "-B", update_branch], cwd=tests_clone)
    return update_branch, test_dir


def _build_mr_description(result: OutputSchema, input_data: InputSchema) -> str:
    """Assemble the MR description from the reproducer output."""
    if result.reproducer_type == "cve":
        summary_line = f"Security test for {input_data.cve_id} in {result.package}."
    else:
        summary_line = f"Regression test for {result.jira_issue} in {result.package}."

    verification = f"Verified on Testing Farm (request ID: {result.testing_farm_request_id})."
    if result.compose and result.arch:
        verification += f"\nThe reproducer successfully detected the bug on {result.compose} ({result.arch})."

    return (
        f"## Summary\n\n"
        f"{summary_line}\n\n"
        f"{result.summary}\n\n"
        f"## Pass/Fail Criteria\n\n"
        f"{result.pass_fail_criteria}\n\n"
        f"## Verification\n\n"
        f"{verification}\n\n"
        f"## Test Structure\n\n"
        f"- `ai-test-description` — issue analysis and test specification\n"
        f"- `runtest.sh` — BeakerLib test harness\n"
        f"- `main.fmf` — FMF metadata\n"
        f"- `test_*` — standalone reproducer script(s)\n\n"
        f"Resolves: {result.jira_issue}\n\n"
        f"{mr_description_footer(result.package, input_data.jira_issue)}"
    )


def _build_commit_message(result: OutputSchema, input_data: InputSchema) -> str:
    """Build the commit message for the reproducer test."""
    if result.adapted_existing:
        if result.reproducer_type == "cve":
            title = f"{result.package}: adapt security reproducer for {result.jira_issue}"
            body = f"Adapt security test for {input_data.cve_id} in {result.package} for this stream."
        else:
            title = f"{result.package}: adapt regression reproducer for {result.jira_issue}"
            body = f"Adapt regression test for {result.jira_issue} in {result.package} for this stream."
    elif result.reproducer_type == "cve":
        title = f"{result.package}: add security reproducer for {result.jira_issue}"
        body = f"Add security test for {input_data.cve_id} in {result.package}."
    else:
        title = f"{result.package}: add regression reproducer for {result.jira_issue}"
        body = f"Add regression test for {result.jira_issue} in {result.package}."

    return (
        f"{title}\n\n"
        f"{body}\n\n"
        f"Resolves: {result.jira_issue}\n\n"
        f"This test was created {I_AM_YMIR}\n\n"
        f"Assisted-by: Ymir\n"
    )


def _reviewer_lookup_branch(input_data: InputSchema) -> str | None:
    """Map reproducer task metadata to a dist-git branch for reviewer lookup."""
    if input_data.target_branch:
        return input_data.target_branch
    if input_data.fix_version:
        parsed = parse_rhel_version(input_data.fix_version)
        if parsed:
            major, minor, _ = parsed
            return construct_internal_branch_name(major, minor)
    return None


async def _reproducer_enabled_for_package(
    package: str,
    jira_issue: str,
    gateway_tools: list,
    *,
    dry_run: bool,
    user_triggered: bool,
) -> PackageReproducerConfig | None:
    """Return the enabled package config, or None when it cannot run."""
    try:
        config = await tasks.fetch_reproducer_config(package, gateway_tools)
    except InvalidReproducerConfigError as e:
        logger.warning("Invalid reproducer config for %s: %s", package, e)
        if not dry_run:
            await tasks.comment_in_jira(
                jira_issue=jira_issue,
                agent_type="Reproducer",
                comment_text=(
                    f"ymir.yaml for {package} has a malformed reproducer "
                    f"section: {e}\n\nReproducer analysis was skipped. Please fix "
                    f"the config file in the rules repository."
                ),
                is_error=True,
                available_tools=gateway_tools,
                user_triggered=user_triggered,
            )
        return None

    if not config.enabled:
        logger.info("Reproducer not enabled for %s, skipping", package)
        return None

    return config


async def run_workflow(
    jira_issue: str,
    dry_run: bool,
    reproducer_agent_factory,
    input_data: InputSchema | None = None,
    user_triggered: bool = False,
    redis_conn=None,
    reproducer_config: PackageReproducerConfig | None = None,
):
    local_tool_options = None
    if mock_env := get_mock_local_tool_env(jira_issue):
        local_tool_options = {"env": mock_env}

    call_meta: dict[str, str] = {"jira_issue": jira_issue}
    if input_data and input_data.package:
        call_meta["package"] = input_data.package

    if not jira_issue or Path(jira_issue).is_absolute() or ".." in jira_issue:
        raise ValueError(f"Invalid jira_issue: {jira_issue}")
    working_dir = Path(os.environ["GIT_REPO_BASEPATH"]) / "Reproducer" / jira_issue
    if working_dir.is_dir():
        tasks._force_rmtree(working_dir)
    working_dir.mkdir(parents=True, exist_ok=True)

    async with mcp_tools(os.getenv("MCP_GATEWAY_URL"), call_meta=call_meta) as gateway_tools:
        agent_input = InputSchema(jira_issue=jira_issue) if input_data is None else input_data
        resolving_standalone_package = input_data is None or not input_data.package
        try:
            agent_input, reproducer_config, test_repository_url = await _resolve_reproducer_setup(
                agent_input,
                reproducer_config,
                gateway_tools,
                load_config_if_missing=resolving_standalone_package,
            )
        except (ReproducerPackageResolutionError, InvalidReproducerConfigError) as exc:
            if not resolving_standalone_package:
                raise

            if isinstance(exc, InvalidReproducerConfigError):
                comment = (
                    f"Cannot start the standalone reproducer: {exc}. "
                    "Please fix the reproducer configuration in the package rules repository, then retry."
                )
            else:
                comment = (
                    f"Cannot start the standalone reproducer: {exc}. "
                    "Please ensure the Jira issue has exactly one component containing the package name, "
                    "then retry."
                )
            logger.error("%s", comment)
            if not dry_run:
                try:
                    await tasks.post_terminal_error_comment(
                        jira_issue=jira_issue,
                        agent_type="Reproducer",
                        comment_text=comment,
                        available_tools=gateway_tools,
                    )
                except Exception as comment_error:
                    logger.warning(
                        "Failed to report package resolution error for %s: %s",
                        jira_issue,
                        comment_error,
                    )
            return ReproducerState(jira_issue=jira_issue)

        tf_cleanup = TFReservationCleanupMiddleware()
        reproducer_agent = reproducer_agent_factory(
            gateway_tools, local_tool_options, extra_middlewares=[tf_cleanup]
        )

        bootstrap: TestsCloneBootstrap | None = None
        if agent_input.package:
            has_repository_override = bool(reproducer_config and reproducer_config.test_repository)
            test_directory_prefix = reproducer_config.test_directory_prefix if reproducer_config else None
            bootstrap = await _bootstrap_tests_clone(
                working_dir,
                agent_input,
                gateway_tools,
                repository_url=test_repository_url,
                test_directory_prefix=test_directory_prefix,
                allow_unscoped_regression_fallback=not (has_repository_override and test_directory_prefix),
                require_mr_changed_paths=has_repository_override,
                reference_test=reproducer_config.reference_test if reproducer_config else None,
            )

        workflow = Workflow(ReproducerState, name="ReproducerWorkflow")
        max_tmt_lint_fix_attempts = int(
            os.getenv("MAX_TMT_LINT_FIX_ATTEMPTS", str(_DEFAULT_MAX_TMT_LINT_FIX_ATTEMPTS))
        )

        async def run_reproducer_analysis(state):
            """Run the reproducer agent."""
            logger.info(f"Running reproducer analysis for {state.jira_issue}")

            response = await reproducer_agent.run(
                _render_prompt(
                    agent_input,
                    dry_run=dry_run,
                    bootstrap=bootstrap,
                    reproducer_config=reproducer_config,
                    test_repository_url=test_repository_url,
                ),
                expected_output=render_template("reproducer/output_format.j2"),
                **get_agent_execution_config(),
            )
            state.result = OutputSchema.model_validate_json(response.last_message.text)
            _validate_reproducer_output_package(state.result, agent_input.package)

            # Normalize jira_issue to upper-case
            state.result.jira_issue = state.result.jira_issue.upper()

            if state.result.adapted_existing and not _is_bootstrapped_test_adaptation(
                state.result,
                bootstrap,
            ):
                logger.warning(
                    "Rejecting unverified existing-test adaptation for %s at %r",
                    state.jira_issue,
                    state.result.test_directory,
                )
                state.result.success = False
                state.result.test_already_exists = False
                state.result.adapted_existing = False
                state.result.existing_mr_url = None
                state.result.summary += (
                    " (existing-test adaptation rejected: bootstrap did not confirm this test directory)"
                )
                return "handle_results"

            if _needs_merge_request(state.result):
                return "validate_tmt_lint"
            return "create_merge_request"

        async def validate_tmt_lint(state):
            """Deterministic tmt lint gate before MR creation (PACKIT-5417)."""
            result = state.result
            if result is None:
                raise RuntimeError("tmt lint validation requires an existing reproducer result")

            tests_clone = _tests_clone_for_result(state.jira_issue, result.package)
            if not tests_clone.is_dir():
                logger.warning(
                    "Tests clone not found at %s — cannot run tmt lint",
                    tests_clone,
                )
                result.success = False
                result.summary += " (tmt lint skipped: tests clone directory not found)"
                return "handle_results"

            if not result.test_directory:
                result.success = False
                result.summary += " (tmt lint skipped: test_directory missing)"
                return "handle_results"

            test_directory_prefix = reproducer_config.test_directory_prefix if reproducer_config else None
            is_existing_test = _is_bootstrapped_test_adaptation(result, bootstrap)
            if (
                test_directory_prefix
                and not is_existing_test
                and not _test_directory_is_under_prefix(
                    tests_clone,
                    result.test_directory,
                    test_directory_prefix,
                )
            ):
                result.success = False
                result.summary += (
                    f" (tmt lint skipped: new test directory must be under "
                    f"configured prefix {test_directory_prefix!r})"
                )
                logger.error(
                    "New reproducer for %s used test_directory=%r outside configured prefix %r",
                    state.jira_issue,
                    result.test_directory,
                    test_directory_prefix,
                )
                return "handle_results"

            logger.info(
                "Running tmt lint for %s at %s/%s (attempt %s)",
                state.jira_issue,
                tests_clone,
                result.test_directory,
                state.tmt_lint_attempts + 1,
            )
            ok, output = await run_tmt_lint(tests_clone, result.test_directory)
            if ok:
                logger.info("tmt lint passed for %s", state.jira_issue)
                state.tmt_lint_error = None
                return "create_merge_request"

            state.tmt_lint_error = output
            logger.warning(
                "tmt lint failed for %s (after %s/%s fix attempts):\n%s",
                state.jira_issue,
                state.tmt_lint_attempts,
                max_tmt_lint_fix_attempts,
                output[:2000],
            )
            # Attempts count completed fix rounds; only re-enter the agent while
            # under the limit (MAX=3 means up to 3 fix_tmt_lint runs).
            if state.tmt_lint_attempts >= max_tmt_lint_fix_attempts:
                result.success = False
                result.summary += (
                    f" (tmt lint failed after {state.tmt_lint_attempts} fix attempts: {output[:500]})"
                )
                return "handle_results"
            state.tmt_lint_attempts += 1
            return "fix_tmt_lint"

        async def fix_tmt_lint(state):
            """Re-enter the agent with lint errors; keep TF reservation when possible."""
            result = state.result
            if result is None or not state.tmt_lint_error:
                raise RuntimeError("tmt lint fix requires an existing result and lint error output")

            tests_clone = _tests_clone_for_result(state.jira_issue, result.package)
            active = tf_cleanup.active_reservations
            tf_request_id = result.testing_farm_request_id
            if tf_request_id and tf_request_id in active:
                pass  # keep agent-reported id when still tracked
            elif active:
                # Missing/stale output id; prefer a still-active reservation.
                tf_request_id = next(iter(active))
            else:
                # Do not claim a reservation is live when middleware holds none.
                tf_request_id = None

            logger.info(
                "Running tmt lint fix agent for %s (attempt %s, tf=%s)",
                state.jira_issue,
                state.tmt_lint_attempts,
                tf_request_id,
            )

            # Fresh agent instance (like backport fix_build_error) but same TF middleware.
            fix_agent = reproducer_agent_factory(
                gateway_tools, local_tool_options, extra_middlewares=[tf_cleanup]
            )
            response = await fix_agent.run(
                render_template(
                    _FIX_TMT_LINT_PROMPT_TEMPLATE,
                    _FixTmtLintPromptContext(
                        jira_issue=state.jira_issue,
                        package=result.package,
                        test_directory=result.test_directory or "",
                        tests_clone_path=str(tests_clone),
                        tmt_lint_error=state.tmt_lint_error,
                        testing_farm_request_id=tf_request_id,
                        dry_run=dry_run,
                    ),
                ),
                expected_output=TmtLintFixOutputSchema,
                **get_agent_execution_config(),
            )
            fixed_result = TmtLintFixOutputSchema.model_validate_json(response.last_message.text)
            state.result = _merge_tmt_lint_fix_result(result, fixed_result)
            state.result.jira_issue = state.result.jira_issue.upper()

            if not state.result.success:
                return "handle_results"
            if not _needs_merge_request(state.result):
                return "create_merge_request"
            return "validate_tmt_lint"

        async def create_merge_request(state):
            """Fork, push, and open or update a merge request for verified reproducers."""
            result = state.result

            if not _needs_merge_request(result):
                logger.info(
                    "Skipping MR creation for %s "
                    "(success=%s, test_already_exists=%s, adapted=%s, lock_deferred=%s)",
                    state.jira_issue,
                    result.success,
                    result.test_already_exists,
                    result.adapted_existing,
                    result.lock_deferred,
                )
                return "handle_results"

            if dry_run:
                logger.info(f"Dry run — skipping MR creation for {state.jira_issue}")
                return "handle_results"

            package = result.package
            agent_input = InputSchema(jira_issue=state.jira_issue) if input_data is None else input_data

            try:
                tests_clone = _tests_clone_for_result(state.jira_issue, package)

                if not tests_clone.is_dir():
                    logger.warning(f"Tests clone not found at {tests_clone}, skipping MR creation")
                    result.success = False
                    result.summary += " (MR creation skipped: tests clone directory not found)"
                    return "handle_results"

                test_dir = _resolve_test_dir(tests_clone, result.test_directory)
                if test_dir is None:
                    logger.warning(
                        "Test dir not found for %s (test_directory=%r), skipping MR creation",
                        state.jira_issue,
                        result.test_directory,
                    )
                    result.success = False
                    result.summary += " (MR creation skipped: test directory not found)"
                    return "handle_results"
                logger.info("Using test directory %s for MR creation", test_dir)

                if bootstrap and bootstrap.existing_test_directory and result.adapted_existing:
                    expected = _normalize_test_directory(bootstrap.existing_test_directory)
                    actual = _normalize_test_directory(result.test_directory)
                    if actual != expected:
                        logger.error(
                            "Adapt for %s used test_directory=%r but open MR test is at %r",
                            state.jira_issue,
                            actual,
                            expected,
                        )
                        result.success = False
                        result.summary += (
                            f" (MR creation skipped: when adapting open MR, "
                            f"test_directory must be {expected})"
                        )
                        return "handle_results"

                existing_mr_url, update_branch, matched_mr = await _resolve_reproducer_mr_target(
                    result,
                    agent_input,
                    package,
                    gateway_tools,
                    repository_url=test_repository_url,
                    bootstrap=bootstrap,
                )
                update_branch, commit_dir = await _prepare_reproducer_branch(
                    tests_clone,
                    test_dir,
                    update_branch,
                    existing_mr_url=existing_mr_url,
                    available_tools=gateway_tools,
                    bootstrap=bootstrap,
                )

                # Make shell scripts executable before staging
                for script in commit_dir.glob("*.sh"):
                    script.chmod(0o755)
                for script in commit_dir.glob("*.ksh"):
                    script.chmod(0o755)

                await check_subprocess(
                    ["git", "add", str(commit_dir.relative_to(tests_clone))],
                    cwd=tests_clone,
                )

                # Determine target branch from the clone's default remote HEAD
                target_ref, _ = await check_subprocess(
                    ["git", "symbolic-ref", "refs/remotes/origin/HEAD", "--short"],
                    cwd=tests_clone,
                )
                target_branch = target_ref.strip().removeprefix("origin/") if target_ref else "main"

                fork_url = await run_tool(
                    "fork_repository",
                    repository=test_repository_url,
                    available_tools=gateway_tools,
                )

                mr_title = _build_mr_title(result, agent_input, matched_mr=matched_mr)
                mr_description = _build_mr_description(result, agent_input)
                commit_message = _build_commit_message(result, agent_input)

                mr_url, is_new_mr = await tasks.commit_push_and_open_mr(
                    local_clone=tests_clone,
                    commit_message=commit_message,
                    fork_url=fork_url,
                    dist_git_branch=target_branch,
                    update_branch=update_branch,
                    mr_title=mr_title,
                    mr_description=mr_description,
                    available_tools=gateway_tools,
                    labels=["ymir_reproducer"],
                )
                result.test_mr_url = mr_url
                if mr_url:
                    logger.info(f"Created/updated reproducer MR: {mr_url}")
                    if is_new_mr:
                        reviewer_branch = _reviewer_lookup_branch(agent_input)
                        if reviewer_branch and _is_gitlab_repository(test_repository_url):
                            await tasks.request_mr_qe_reviews(
                                package,
                                reviewer_branch,
                                mr_url,
                                gateway_tools,
                            )
                        else:
                            logger.info(
                                "Skipping QE reviewer assignment for %s — "
                                "no target_branch or fix_version in reproducer input",
                                state.jira_issue,
                            )
                    if result.adapted_existing:
                        result.existing_mr_url = result.existing_mr_url or mr_url
                else:
                    logger.warning(f"MR creation returned no URL for {state.jira_issue}")
                    result.success = False
                    result.summary += " (MR creation did not return a URL)"

            except IncompleteReproducerMRListingError as e:
                logger.warning(
                    "Skipping MR publication for %s because open-MR lookup was incomplete: %s",
                    state.jira_issue,
                    e,
                )
                result.test_mr_url = None
                result.success = False
                result.retryable_error = True
                result.summary += " (Open-MR lookup was incomplete; retry scheduled)"
            except Exception as e:
                logger.warning(f"Error creating reproducer MR for {state.jira_issue}: {e}")
                result.test_mr_url = None
                result.success = False
                result.summary += f" (MR creation failed: {e})"

            return "handle_results"

        async def handle_results(state):
            """Set Jira labels and post a comment based on the result."""
            result = state.result
            logger.info(
                f"Reproducer result for {state.jira_issue}: "
                f"success={result.success}, type={result.reproducer_type}, "
                f"retryable_error={result.retryable_error}, "
                f"lock_deferred={result.lock_deferred}"
            )

            if dry_run:
                logger.info(f"Dry run — skipping Jira updates for {state.jira_issue}")
                return Workflow.END

            if not _should_finalize_jira(result):
                logger.info(
                    f"Deferring Jira finalization for {state.jira_issue} — "
                    "leaving ymir_reproducer_in_progress for scheduled retry"
                )
                return Workflow.END

            # Build a human-readable comment
            comment_parts = [
                f"*Resolution*: {_determine_comment_resolution(result)}",
                f"*Reproducer Type*: {result.reproducer_type}",
            ]

            if result.testing_farm_request_id:
                comment_parts.append(f"*Testing Farm Request*: {result.testing_farm_request_id}")

            if result.test_mr_url:
                comment_parts.append(f"*Test MR*: {result.test_mr_url}")
            elif result.existing_mr_url:
                comment_parts.append(f"*Existing Test MR*: {result.existing_mr_url}")

            comment_parts.append(f"\n*Pass/Fail Criteria*:\n{result.pass_fail_criteria}")
            comment_parts.append(f"\n*Summary*:\n{result.summary}")

            if result.not_reproducible_reason:
                comment_parts.append(f"\n*Not Reproducible Reason*:\n{result.not_reproducible_reason}")

            comment_text = "\n".join(comment_parts)

            result_label = _determine_result_label(result)
            await tasks.set_jira_labels(
                jira_issue=state.jira_issue,
                labels_to_add=[result_label.value],
                labels_to_remove=[JiraLabels.REPRODUCER_IN_PROGRESS.value],
                dry_run=dry_run,
                user_triggered=user_triggered,
            )

            await tasks.comment_in_jira(
                jira_issue=state.jira_issue,
                agent_type="Reproducer",
                comment_text=comment_text,
                available_tools=gateway_tools,
                user_triggered=user_triggered,
            )
            return Workflow.END

        workflow.add_step("run_reproducer_analysis", run_reproducer_analysis)
        workflow.add_step("validate_tmt_lint", validate_tmt_lint)
        workflow.add_step("fix_tmt_lint", fix_tmt_lint)
        workflow.add_step("create_merge_request", create_merge_request)
        workflow.add_step("handle_results", handle_results)

        try:
            response = await workflow.run(ReproducerState(jira_issue=jira_issue))
            return response.state
        finally:
            await tf_cleanup.cleanup(gateway_tools)


async def _stage_reproducer_in_progress(
    *,
    jira_issue: str,
    dry_run: bool,
    user_triggered: bool,
    task: Task,
) -> None:
    """Stamp ``ymir_reproducer_in_progress`` before queue work or while blocked on lock."""
    await tasks.set_jira_labels(
        jira_issue=jira_issue,
        labels_to_add=[JiraLabels.REPRODUCER_IN_PROGRESS.value],
        labels_to_remove=list(_REPRODUCER_TERMINAL_LABELS),
        dry_run=dry_run,
        user_triggered=user_triggered,
        critical=True,
    )
    await tasks.post_user_ack_once(
        task=task,
        jira_issue=jira_issue,
        agent_type="Reproducer",
        comment_text=(
            "Ymir picked up your request and started processing. "
            "Results will be posted here when reproducer analysis completes."
        ),
        user_triggered=user_triggered,
        dry_run=dry_run,
    )


async def main() -> None:
    verify_no_sa_token()

    init_sentry()

    configure_logging(level=logging.INFO, buffer_size=int(os.getenv("LOG_BUFFER_SIZE", 0)))
    resolve_chat_model_override("reproducer")

    span_processor = setup_observability(os.environ["COLLECTOR_ENDPOINT"])

    dry_run = os.getenv("DRY_RUN", "False").lower() == "true"

    if jira_issue := os.getenv("JIRA_ISSUE", None):
        logger.info("Running in direct mode with environment variable")
        with span_processor.start_transaction(jira_issue, workflow="reproducer"):
            state = await run_workflow(
                jira_issue,
                dry_run,
                create_reproducer_agent,
            )
            if state.result is None:
                logger.error("Direct reproducer run for %s ended without a result", jira_issue)
            else:
                logger.info(f"Direct run completed: {state.result.model_dump_json(indent=4)}")
            return

    logger.info("Starting reproducer agent in queue mode")
    max_concurrent_tasks = int(os.getenv("MAX_CONCURRENT_TASKS", 1))
    retry_delay_seconds = float(os.getenv("REPRODUCER_RETRY_DELAY_SECONDS", "1800"))
    poll_timeout = int(os.getenv("REPRODUCER_POLL_TIMEOUT", "30"))
    async with redis_client(os.environ["REDIS_URL"]) as redis:
        max_retries = int(os.getenv("MAX_RETRIES", 3))
        redis_logger.info(
            "Connected to Redis, max retries set to %s, retry delay %.0fs",
            max_retries,
            retry_delay_seconds,
        )

        def _target_queue_for_delayed_payload(payload: str) -> str:
            try:
                delayed_task = Task.model_validate_json(payload)
            except Exception:
                return RedisQueues.REPRODUCER_QUEUE.value
            return (
                RedisQueues.REPRODUCER_QUEUE_TODO.value
                if delayed_task.user_triggered
                else RedisQueues.REPRODUCER_QUEUE.value
            )

        async def poll_reproducer():
            await sweep_stale_reproducer_locks(redis)
            await promote_due_tasks(
                redis,
                RedisQueues.REPRODUCER_DELAYED_QUEUE.value,
                _target_queue_for_delayed_payload,
            )
            return await fix_await(
                redis.brpop(
                    [RedisQueues.REPRODUCER_QUEUE_TODO.value, RedisQueues.REPRODUCER_QUEUE.value],
                    timeout=poll_timeout,
                )
            )

        async def process_task(payload):
            task = Task.model_validate_json(payload)
            input_data = InputSchema.model_validate(task.metadata)
            current_jira_issue.set(input_data.jira_issue)
            user_triggered = task.user_triggered
            logger.info(
                f"Processing reproducer for JIRA issue: {input_data.jira_issue}, "
                f"attempt: {task.attempts + 1}" + (" (user-triggered)" if user_triggered else "")
            )
            if task.attempts == 0:
                sentry_sdk.metrics.count("ymir.reproducer.processed", 1)

            # Duplicate-processing guard: skip if the issue already has a
            # reproducer-terminal label and is not currently in-progress or
            # user-triggered (which always gets a fresh run).
            current_labels, _ = await tasks.get_jira_issue_metadata(input_data.jira_issue)
            terminal_ymir_labels = [label for label in current_labels if label in _REPRODUCER_TERMINAL_LABELS]
            if (
                terminal_ymir_labels
                and JiraLabels.REPRODUCER_IN_PROGRESS.value not in current_labels
                and not user_triggered
            ):
                logger.info(
                    f"Skipping duplicate reproducer for {input_data.jira_issue} — "
                    f"already has labels: {terminal_ymir_labels}"
                )
                return

            for version_hint in (input_data.fix_version, input_data.target_branch):
                if version_hint and await is_older_zstream(version_hint):
                    logger.info(
                        "Skipping reproducer for %s — older z-stream (%s) not yet supported",
                        input_data.jira_issue,
                        version_hint,
                    )
                    return

            async def retry(
                task,
                error: ErrorData,
                input_data=input_data,
                user_triggered=user_triggered,
                delay_seconds: float | None = None,
            ):
                task.attempts += 1
                retry_queue = (
                    RedisQueues.REPRODUCER_QUEUE_TODO.value
                    if task.user_triggered
                    else RedisQueues.REPRODUCER_QUEUE.value
                )
                if task.attempts < max_retries:
                    logger.warning(
                        f"Task failed (attempt {task.attempts}/{max_retries}), "
                        f"re-queuing for retry: {input_data.jira_issue}"
                        + (f" (delay={delay_seconds:.0f}s)" if delay_seconds is not None else "")
                    )
                    payload_json = task.model_dump_json()
                    if delay_seconds is not None:
                        await schedule_task(
                            redis,
                            RedisQueues.REPRODUCER_DELAYED_QUEUE.value,
                            payload_json,
                            delay_seconds,
                        )
                    else:
                        await fix_await(redis.lpush(retry_queue, payload_json))
                else:
                    logger.error(
                        f"Task failed after {max_retries} attempts, "
                        f"moving to error list: {input_data.jira_issue}"
                    )
                    try:
                        await tasks.set_jira_labels(
                            jira_issue=input_data.jira_issue,
                            labels_to_add=[JiraLabels.REPRODUCER_ERRORED.value],
                            labels_to_remove=[JiraLabels.REPRODUCER_IN_PROGRESS.value],
                            dry_run=dry_run,
                            user_triggered=user_triggered,
                        )
                    except Exception as label_error:
                        logger.warning(
                            f"Failed to set error labels on {input_data.jira_issue}: {label_error}"
                        )
                    error_id = await fix_await(redis.incr(RedisQueues.ERROR_ID_COUNTER.value))
                    entry = ErrorListEntry(error_id=error_id, queue=retry_queue, task=task, error=error)
                    await fix_await(redis.lpush(RedisQueues.ERROR_LIST.value, entry.model_dump_json()))

            if not input_data.package:
                logger.error(
                    "Reproducer task for %s is missing package metadata; cannot acquire lock",
                    input_data.jira_issue,
                )
                await retry(
                    task,
                    ErrorData(
                        details="Missing package in reproducer task metadata",
                        jira_issue=input_data.jira_issue,
                    ),
                )
                return

            call_meta = {"jira_issue": input_data.jira_issue, "package": input_data.package}
            async with mcp_tools(os.getenv("MCP_GATEWAY_URL"), call_meta=call_meta) as gateway_tools:
                reproducer_config = await _reproducer_enabled_for_package(
                    input_data.package,
                    input_data.jira_issue,
                    gateway_tools,
                    dry_run=dry_run,
                    user_triggered=user_triggered,
                )
                if reproducer_config is None or not reproducer_config.enabled:
                    return

            lock_id = await resolve_reproducer_lock_id(
                input_data.cve_id,
                input_data.jira_issue,
                fetch_issuelinks=fetch_jira_issue_issuelinks,
            )
            lock_token = await try_acquire_reproducer_lock(
                redis,
                input_data.package,
                lock_id,
                jira_issue=input_data.jira_issue,
            )
            if lock_token is None:
                try:
                    await _stage_reproducer_in_progress(
                        jira_issue=input_data.jira_issue,
                        dry_run=dry_run,
                        user_triggered=user_triggered,
                        task=task,
                    )
                except Exception as e:
                    logger.error(
                        "Could not set %s on blocked reproducer %s: %s",
                        JiraLabels.REPRODUCER_IN_PROGRESS.value,
                        input_data.jira_issue,
                        e,
                    )
                    await retry(
                        task,
                        ErrorData(
                            details=f"Failed to set in-progress label while blocked: {e}",
                            jira_issue=input_data.jira_issue,
                        ),
                    )
                    await asyncio.sleep(60)
                    return

                await enqueue_blocked_reproducer_task(
                    redis,
                    input_data.package,
                    lock_id,
                    task.model_dump_json(),
                )
                logger.info(
                    "Reproducer lock busy for %s/%s — blocked %s until lock is released",
                    input_data.package,
                    lock_id,
                    input_data.jira_issue,
                )
                return

            try:
                try:
                    await _stage_reproducer_in_progress(
                        jira_issue=input_data.jira_issue,
                        dry_run=dry_run,
                        user_triggered=user_triggered,
                        task=task,
                    )
                    logger.info(f"Cleaned up existing labels for {input_data.jira_issue}")
                except Exception as e:
                    logger.error(
                        f"Could not set {JiraLabels.REPRODUCER_IN_PROGRESS.value} on "
                        f"{input_data.jira_issue} after retries: {e}; "
                        "re-queuing to avoid duplicate reproducer."
                    )
                    error_msg = f"Failed to set in-progress label: {e}"
                    error_data = ErrorData(details=error_msg, jira_issue=input_data.jira_issue)
                    await retry(task, error_data)
                    await asyncio.sleep(60)
                    return

                logger.info(f"Starting reproducer processing for {input_data.jira_issue}")
                with span_processor.start_transaction(input_data.jira_issue, workflow="reproducer"):
                    state = await run_workflow(
                        input_data.jira_issue,
                        dry_run,
                        create_reproducer_agent,
                        input_data=input_data,
                        user_triggered=user_triggered,
                        redis_conn=redis,
                        reproducer_config=reproducer_config,
                    )
                    output = state.result
                    logger.info(
                        f"Reproducer processing completed for {input_data.jira_issue}, "
                        f"success: {output.success}, retryable_error: {output.retryable_error}, "
                        f"lock_deferred: {output.lock_deferred}"
                    )

            except IncompleteReproducerMRListingError as e:
                logger.warning(
                    "Open-MR lookup failed for %s; scheduling retry in %.0fs: %s",
                    input_data.jira_issue,
                    retry_delay_seconds,
                    e,
                )
                await retry(
                    task,
                    ErrorData(details=str(e), jira_issue=input_data.jira_issue),
                    delay_seconds=retry_delay_seconds,
                )
            except Exception as e:
                error = "".join(traceback.format_exception(e))
                logger.error(f"Exception during reproducer processing for {input_data.jira_issue}: {error}")
                await retry(
                    task,
                    ErrorData(details=error, jira_issue=input_data.jira_issue),
                )
            else:
                if output.retryable_error:
                    logger.info(
                        f"Reproducer retryable infra error for {input_data.jira_issue}; "
                        f"scheduling retry in {retry_delay_seconds:.0f}s"
                    )
                    await retry(
                        task,
                        ErrorData(
                            details=output.summary or "Reproducer deferred: retryable infra error",
                            jira_issue=input_data.jira_issue,
                        ),
                        delay_seconds=retry_delay_seconds,
                    )
                else:
                    logger.info(
                        f"Reproducer resolved as success={output.success} for {input_data.jira_issue}"
                    )
                    await fix_await(
                        redis.lpush(
                            RedisQueues.COMPLETED_REPRODUCER_LIST.value,
                            output.model_dump_json(),
                        )
                    )
                    logger.info(
                        f"Pushed {input_data.jira_issue} to {RedisQueues.COMPLETED_REPRODUCER_LIST.value}"
                    )
                    await _clear_finalized_reproducer_errors(redis, input_data, output, dry_run=dry_run)
            finally:
                try:
                    await release_reproducer_lock(
                        redis,
                        input_data.package,
                        lock_id,
                        lock_token,
                    )
                except Exception as e:
                    logger.warning(
                        "Failed to release reproducer lock for %s/%s: %s",
                        input_data.package,
                        lock_id,
                        e,
                    )

        await run_task_loop(
            redis,
            [RedisQueues.REPRODUCER_QUEUE_TODO.value, RedisQueues.REPRODUCER_QUEUE.value],
            process_task,
            max_concurrent=max_concurrent_tasks,
            poll_timeout=poll_timeout,
            poll_fn=poll_reproducer,
        )


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except FrameworkError as e:
        traceback.print_exc()
        sys.exit(e.explain())
