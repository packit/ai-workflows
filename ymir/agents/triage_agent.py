import asyncio
import functools
import json
import logging
import os
import re
import shutil
import sys
import traceback
from pathlib import Path
from typing import Literal

import sentry_sdk
from beeai_framework.agents.requirement.requirements.conditional import (
    ConditionalRequirement,
)
from beeai_framework.errors import FrameworkError
from beeai_framework.memory import UnconstrainedMemory
from beeai_framework.middleware.trajectory import GlobalTrajectoryMiddleware
from beeai_framework.tools import ToolError
from beeai_framework.workflows import Workflow
from pydantic import BaseModel, Field, ValidationError
from specfile.exceptions import SpecfileException
from specfile.utils import EVR, NEVR

import ymir.agents.tasks as tasks
from ymir.agents.cve_applicability_agent import build_applicability_prompt, create_applicability_agent
from ymir.agents.observability import setup_observability
from ymir.agents.reasoning_agent import ReasoningAgent
from ymir.agents.rebase_consolidation import (
    CLUSTER_LOCK_PREFIX,
    check_and_queue_primary_if_ready,
    get_rebase_primary_issue,
    is_sibling_link_stale,
    queue_siblings_for_triage,
    rebase_cluster_lock_key,
)
from ymir.agents.rebuild_consolidation import find_rebuild_siblings
from ymir.agents.tasks import InvalidReproducerConfigError
from ymir.agents.utils import (
    get_agent_execution_config,
    get_chat_model,
    get_tool_call_checker_config,
    is_reasoning_enabled,
    mcp_tools,
    patch_fetch_tool_name,
    render_template,
    resolve_chat_model_override,
    run_tool,
)
from ymir.common.base_utils import (
    check_subprocess,
    find_spec,
    fix_await,
    install_shutdown_handler,
    redis_client,
    run_task_loop,
    verify_no_sa_token,
)
from ymir.common.brew import (
    InvalidDependencyDataError,
    PermanentValidationError,
    TransientInfrastructureError,
    check_build_in_buildroot,
    get_latest_candidate_build,
    get_stream_builds,
    resolve_brew_build,
    to_brew_nvr,
)
from ymir.common.build_verification import (
    VerificationReason,
    VerificationRequest,
    VerificationVerdict,
    verify_package_built_with_fixed_dependency,
)
from ymir.common.config import load_rhel_config
from ymir.common.constants import (
    DOWNSTREAM_COMPONENT_CUSTOM_FIELD,
    FIXED_IN_BUILD_CUSTOM_FIELD,
    YMIR_COMMENT_MARKER,
    JiraLabels,
    RedisQueues,
)
from ymir.common.cve import extract_cve_ids
from ymir.common.delayed_queue import promote_due_tasks, schedule_task
from ymir.common.error_list import clear_resolved_errors
from ymir.common.issue_lock import issue_lock, waiting_issue_lock
from ymir.common.logging_setup import configure_logging, current_jira_issue, get_trajectory_writeable
from ymir.common.mock_repos import get_mock_local_tool_env
from ymir.common.models import (
    POSTPONED_RESOLUTIONS,
    AlreadyFixedData,
    AssessedApplicabilityResult,
    AutoProcessingMode,
    BackportData,
    ClarificationNeededData,
    ConfidenceAssessment,
    CVEEligibilityResult,
    DeliveryMode,
    ErrorData,
    ErrorListEntry,
    IssueStatus,
    NotAffectedData,
    NotDirectlyVulnerableData,
    OpenEndedAnalysisData,
    PostponedData,
    RebaseData,
    RebuildData,
    ReproducerInputSchema,
    Resolution,
    Task,
    TriageEligibility,
)
from ymir.common.models import (
    TriageInputSchema as InputSchema,
)
from ymir.common.models import (
    TriageOutputSchema as OutputSchema,
)
from ymir.common.utils import (
    extract_text_from_adf,
    init_sentry,
)
from ymir.common.version_utils import (
    construct_internal_branch_name,
    detect_modular_issue,
    extract_downstream_package,
    get_inherited_dependency_fix_version,
    get_maintenance_majors,
    is_modular,
    is_older_zstream,
    normalize_fix_version,
    parse_module_stream,
    parse_rhel_version,
    parse_zstream_branch_name,
)
from ymir.tools.privileged.utils import APPLICABILITY_DIR
from ymir.tools.unprivileged.commands import RunShellCommandTool

## UpstreamSearchTool is currently unmaintained and disabled.
# from ymir.tools.unprivileged.upstream_search import UpstreamSearchTool
from ymir.tools.unprivileged.version_mapper import VersionMapperTool

logger = logging.getLogger(__file__)
redis_logger = logging.getLogger("agent.redis")


def _should_update_jira(
    resolution: Resolution = None,
    user_triggered: bool = False,
    requires_manual_branch_creation: bool = False,
    triage_only: bool = False,
) -> bool:
    """Whether to post a user-facing Jira comment for this run.

    Used only for comments — labels are dedup anchors and are written
    unconditionally. Default is silent: comments are suppressed unless the
    run was explicitly requested by a maintainer (via ymir_todo) or the
    resolution carries information the requester needs even unbidden.
    A manual branch creation hold is also always commented because it is an
    actionable state that blocks downstream processing. Other unbidden cases
    are the resolutions that do NOT produce an MR — without a comment the
    result would be invisible to the requester:
    not-affected, postponed, open-ended-analysis, clarification-needed.
    ERROR resolutions are dispatched to retry() and commented once via
    post_terminal_error_comment() after retries are exhausted.
    """
    if resolution == Resolution.ERROR:
        return False
    if triage_only:
        # Triage is the deliverable and no MR will be opened, so the result and
        # the ymir_todo instructions must be visible.
        return True
    if requires_manual_branch_creation:
        return True
    if user_triggered:
        return True
    return resolution in (
        Resolution.NOT_AFFECTED,
        Resolution.NOT_DIRECTLY_VULNERABLE,
        Resolution.ALREADY_FIXED,
        Resolution.OPEN_ENDED_ANALYSIS,
        Resolution.CLARIFICATION_NEEDED,
        *POSTPONED_RESOLUTIONS,
    )


async def _postponed_comment_exists(jira_issue: str, resolution: Resolution, available_tools) -> bool:
    """Inspect the issue's existing comments for a Ymir Triage comment that already records ``resolution``.

    Matching is on the marker plus the resolution's ``value`` (e.g.
    ``postponed_no_patch``) rather than the rendered ``*Resolution*:`` line:
    ``get_jira_details`` returns comment bodies as ADF, so the ``*bold*``
    wiki markup is dropped and text nodes are space-joined by ``extract_text_from_adf`,
    but the snake_case value carries no markup and survives intact.
    A genuine resolution change (e.g. ``postponed_pr_pending`` -> ``postponed_no_patch``)
    finds no match and is not suppressed.
    """
    details = await run_tool(
        "get_jira_details",
        issue_key=jira_issue,
        available_tools=available_tools,
    )
    comments = details.get("fields", {}).get("comment", {}).get("comments", [])
    marker = YMIR_COMMENT_MARKER.substitute(AGENT_TYPE="Triage")
    for comment in comments:
        body = extract_text_from_adf(comment.get("body", ""))
        if marker in body and resolution.value in body:
            return True
    return False


# Jira rejects comment bodies longer than ~32k characters; leave headroom for
# the clarification findings the report is appended to.
_JIRA_COMMENT_MAX_CHARS = 30_000
_JIRA_COMMENT_MIN_REPORT_CHARS = 500

_RESOLUTION_TO_LABEL: dict[Resolution, JiraLabels] = {
    Resolution.REBASE: JiraLabels.TRIAGED_REBASE,
    Resolution.BACKPORT: JiraLabels.TRIAGED_BACKPORT,
    Resolution.REBUILD: JiraLabels.TRIAGED_REBUILD,
    Resolution.CLARIFICATION_NEEDED: JiraLabels.NEEDS_ATTENTION,
    Resolution.OPEN_ENDED_ANALYSIS: JiraLabels.TRIAGED,
    Resolution.NOT_AFFECTED: JiraLabels.TRIAGED_NOT_AFFECTED,
    Resolution.ALREADY_FIXED: JiraLabels.TRIAGED_ALREADY_FIXED,
    Resolution.NOT_DIRECTLY_VULNERABLE: JiraLabels.TRIAGED_NOT_DIRECTLY_VULNERABLE,
    Resolution.ERROR: JiraLabels.TRIAGE_ERRORED,
    Resolution.POSTPONED_DEPENDENCY: JiraLabels.YMIR_POSTPONED_DEPENDENCY,
    Resolution.POSTPONED_NO_PATCH: JiraLabels.YMIR_POSTPONED_NO_PATCH,
    Resolution.POSTPONED_PR_PENDING: JiraLabels.YMIR_POSTPONED_PR_PENDING,
    Resolution.POSTPONED_Y_STREAM: JiraLabels.YMIR_POSTPONED_Y_STREAM,
}

_CONFIDENCE_TO_LABEL: dict[str, JiraLabels] = {
    "low": JiraLabels.APPLICABILITY_CONFIDENCE_LOW,
    "medium": JiraLabels.APPLICABILITY_CONFIDENCE_MEDIUM,
    "high": JiraLabels.APPLICABILITY_CONFIDENCE_HIGH,
}


def _terminal_ymir_labels(labels: list[str]) -> list[str]:
    """Return Ymir labels that mark this issue as already triaged.

    Trigger, coordination and assessment labels do not indicate completion: a
    rebase primary requeued after its siblings finish must still run, and a
    confidence assessment must not look like a terminal outcome.
    """
    non_terminal = {
        JiraLabels.TRIAGE_IN_PROGRESS.value,
        JiraLabels.REBASE_SIBLING.value,
        JiraLabels.WAITING_FOR_SIBLINGS.value,
        JiraLabels.TODO.value,
        JiraLabels.TODO_TRIAGE.value,
        JiraLabels.TRIAGE_ONLY.value,
        JiraLabels.MR_CLOSED.value,
        JiraLabels.APPLICABILITY_CONFIDENCE_LOW.value,
        JiraLabels.APPLICABILITY_CONFIDENCE_MEDIUM.value,
        JiraLabels.APPLICABILITY_CONFIDENCE_HIGH.value,
    }
    known = JiraLabels.all_labels()
    return [label for label in labels if label in known and label not in non_terminal]


# Terminal labels used instead of _RESOLUTION_TO_LABEL when the package is in
# triage-only mode. They record the decision without implying a queued task.
_DEFERRED_LABEL_BY_RESOLUTION: dict[Resolution, JiraLabels] = {
    Resolution.BACKPORT: JiraLabels.TRIAGED_DEFERRED_BACKPORT,
    Resolution.REBASE: JiraLabels.TRIAGED_DEFERRED_REBASE,
    Resolution.REBUILD: JiraLabels.TRIAGED_DEFERRED_REBUILD,
}


def _resolution_label(resolution: Resolution, triage_only: bool) -> JiraLabels | None:
    """Pick the terminal label, using the deferred variant in triage-only mode."""
    if triage_only and (deferred := _DEFERRED_LABEL_BY_RESOLUTION.get(resolution)):
        return deferred
    return _RESOLUTION_TO_LABEL.get(resolution)


def _defers_fix(resolution: Resolution, triage_only: bool) -> bool:
    """Whether triage-only mode left a fix for a maintainer to request later.

    Resolutions without a fix (not affected, clarification needed, ...) must not
    advertise ``ymir_todo``, so the comment note is only shown when a fix was
    actually deferred.
    """
    return triage_only and resolution in _DEFERRED_LABEL_BY_RESOLUTION


def _should_defer_terminal_label(
    resolution: Resolution, triage_only: bool, waiting_for_siblings: bool
) -> bool:
    """Whether the terminal label must wait for pending rebase siblings.

    A triage-only run is an explicit stop, so it writes the deferred label and
    ends the sibling wait instead of leaving the issue waiting for a re-triage
    that would inherit the triage-only intent anyway.
    """
    return resolution == Resolution.REBASE and waiting_for_siblings and not triage_only


async def _is_rebase_sibling(state, available_tools, user_triggered: bool, dry_run: bool = False) -> bool:
    """Whether this issue is a sibling whose primary still awaits it.

    The sibling marker is a permanent Jira comment (plus a label), so a link to a
    primary that already finished is stale: an explicit ``ymir_todo`` must run
    this issue's own fix instead of deferring forever.

    An unreadable marker fails the run so the task retries: treating the issue
    as a primary would queue the real primary as one of its siblings, leaving
    both waiting on each other. An unreadable primary (unlike the marker) keeps the
    deferral on automatic runs but fails an explicit one, which must not
    silently consume the requested fix.
    """
    try:
        details = await run_tool(
            "get_jira_details",
            issue_key=state.jira_issue,
            available_tools=available_tools,
        )
    except Exception as e:
        raise RuntimeError(f"Cannot verify the sibling link of {state.jira_issue}: {e}") from e

    labels = details.get("fields", {}).get("labels", [])
    primary_issue = get_rebase_primary_issue(details)
    if not (
        state.is_rebase_sibling or JiraLabels.REBASE_SIBLING.value in labels or primary_issue is not None
    ):
        return False
    if primary_issue is None:
        # Sibling without a readable link: keep deferring.
        return True
    try:
        stale = await is_sibling_link_stale(primary_issue, available_tools)
    except Exception as e:
        if user_triggered:
            raise RuntimeError(
                f"Cannot verify the sibling link of {state.jira_issue} to {primary_issue}: {e}"
            ) from e
        logger.warning(f"Failed to read primary {primary_issue} while checking sibling link: {e}")
        return True
    if stale:
        logger.info(
            f"Ignoring stale sibling link on {state.jira_issue}: primary {primary_issue} already finished"
        )
        # The primary is finished, so this issue's own waiting marker (captured
        # in the labels above) cannot be released by anyone anymore. Clear it
        # now and record that, so the terminal label is written and the rebase
        # is dispatched instead of the run deferring on a permanently stale
        # marker and leaving the issue parked non-terminal.
        if JiraLabels.WAITING_FOR_SIBLINGS.value in labels and not dry_run:
            try:
                await tasks.set_jira_labels(
                    jira_issue=state.jira_issue,
                    labels_to_remove=[JiraLabels.WAITING_FOR_SIBLINGS.value],
                    dry_run=False,
                    user_triggered=user_triggered,
                    critical=True,
                )
                state.waiting_marker_cleared = True
                state.rebase_waiting_for_siblings = False
            except Exception as e:
                logger.warning(
                    f"Failed to clear stale waiting marker on {state.jira_issue}: {e}; "
                    "the terminal label may be deferred"
                )
        return False
    return True


def cluster_serialized(discover):
    """Run sibling discovery as the cluster's single primary.

    Acquires the cluster's Redis lock, re-checks the sibling link while
    holding it (the lock winner may have marked this issue as its sibling
    while we waited for the lock — in that case the issue demotes itself
    instead of forming a second cluster), and only then runs the discovery.
    Concurrently triaged issues of the same cluster cannot both act as
    primaries and mark each other.

    A dry run performs no cluster mutations and skips the lock. When the lock
    cannot be acquired (slow holder, Redis outage) the discovery still runs,
    unlocked — failing open falls back to the rare pre-lock race instead of
    blocking triage.
    """

    @functools.wraps(discover)
    async def wrapper(state, gateway_tools, user_triggered, dry_run):
        if dry_run:
            return await discover(state, gateway_tools, user_triggered, dry_run)
        rebase_data = state.triage_result.data
        cluster_key = rebase_cluster_lock_key(
            rebase_data.package, rebase_data.fix_version, state.raw_downstream_component
        )
        async with (
            redis_client(os.environ["REDIS_URL"]) as redis,
            waiting_issue_lock(redis, cluster_key, prefix=CLUSTER_LOCK_PREFIX) as acquired,
        ):
            if acquired:
                # The lock winner may have marked this issue as its sibling
                # while we waited for the lock.
                state.is_rebase_sibling = await _is_rebase_sibling(state, gateway_tools, user_triggered)
                if state.is_rebase_sibling:
                    return 0
            else:
                logger.warning(
                    "Cluster lock %s not acquired for %s; running sibling discovery unlocked",
                    cluster_key,
                    state.jira_issue,
                )
            return await discover(state, gateway_tools, user_triggered, dry_run)

    return wrapper


@cluster_serialized
async def run_sibling_discovery(state, gateway_tools, user_triggered: bool, dry_run: bool) -> int:
    """Queue this issue's rebase siblings for triage (as the cluster primary)."""
    return await queue_siblings_for_triage(
        primary_issue=state.jira_issue,
        rebase_data=state.triage_result.data,
        available_tools=gateway_tools,
        dry_run=dry_run,
        user_triggered=user_triggered,
        downstream_component=state.raw_downstream_component,
    )


def _find_distgit_spec(local_clone: Path | None, package: str | None) -> Path | None:
    """Return the clone's spec path for the link-mode classifier, or None."""
    if local_clone is None or not package:
        return None
    try:
        return local_clone / find_spec(local_clone, package)
    except (FileNotFoundError, OSError):
        return None


async def _clone_spec_for_link_mode(state: "TriageState", package: str, available_tools) -> Path | None:
    """Clone the package's dist-git branch and return its spec path.

    Rebuild requests that skipped the CVE applicability path (non-CVE
    tickets) have no source clone, and with it the deterministic link-mode
    classifier has no spec to check static/vendored markers against. This
    clones just the dist-git branch — no lookaside sources, no %prep, strictly
    read-only — into the workflow-owned applicability workspace that
    run_triage_workflow's cleanup removes. When the target branch does not
    exist (yet), the closest spec is chosen the same way the applicability
    path chooses its source: an older z-stream gets the historical base
    commit of the latest candidate build, a pending current z-stream gets
    the CentOS Stream branch.

    Any failure returns None so the rebuild proceeds exactly as before —
    a spec-enriched verification must never fail the task.
    """
    if not state.target_branch:
        return None
    # Only possible when the workflow actually has the clone tool: without it
    # (e.g. a reduced tool set) the rebuild simply proceeds as before.
    if not any(getattr(t, "name", None) == "clone_repository" for t in available_tools or []):
        return None
    # The destination must stay inside this issue's workspace: the package
    # name is model-supplied and the clone tool empties the target directory
    # before fetching, so a traversal there would delete another workflow's
    # files. Validate both path components and check the resolved containment.
    jira_issue = state.jira_issue
    if not jira_issue or Path(jira_issue).is_absolute() or ".." in jira_issue:
        return None
    package = (package or "").strip()
    if (
        not package
        or package in {".", ".."}
        or "/" in package
        or "\x00" in package
        or Path(package).is_absolute()
    ):
        logger.warning(f"Refusing spec clone for invalid package name {package!r}")
        return None
    working_dir = Path(os.environ.get("GIT_REPO_BASEPATH", "/git-repos")) / APPLICABILITY_DIR / jira_issue
    clone_dir = working_dir / f"{package}-spec-clone"
    if clone_dir.resolve().parent != working_dir.resolve():
        logger.warning(f"Refusing spec clone outside the workspace of {jira_issue}: {clone_dir}")
        return None

    async def _clone_branch(branch: str) -> Path:
        namespace = tasks.resolve_dist_git_namespace(branch, state.dist_git_namespace)
        repository = f"https://gitlab.com/redhat/{namespace}/rpms/{package}"
        await run_tool(
            "clone_repository",
            repository=repository,
            branch=branch,
            clone_path=str(clone_dir),
            available_tools=available_tools,
        )
        return clone_dir / find_spec(clone_dir, package)

    try:
        return await _clone_branch(state.target_branch)
    except FileNotFoundError:
        # The branch exists but the package ships no spec there: no point
        # trying a fallback, it would differ only in packaging, not in
        # the spec's existence.
        logger.warning(f"{package} has no spec file in dist-git branch {state.target_branch}")
        return None
    except (ToolError, OSError, ValueError) as e:
        logger.warning(
            f"Could not clone dist-git branch {state.target_branch} of {package} "
            f"for spec analysis: {e}; no substitute spec is used unless the "
            "branch is confirmed missing"
        )

    # The failed clone is NOT evidence the branch is missing: the tool can fail
    # during initialization, fetch or checkout on a perfectly existing
    # branch. Only a CONFIRMED absence — the same branch-existence lookup the
    # applicability flow uses — justifies substituting another tree's spec;
    # a transient fetch error must never drive terminal decisions from a
    # different tree's packaging. When existence cannot be confirmed (or the
    # lookup itself fails), keep the linkage unverified.
    if state.target_branch_exists is None:
        try:
            await _record_target_branch_existence(state, package, available_tools)
        except Exception as e:
            logger.warning(f"Could not check whether branch {state.target_branch} exists: {e}")
    if state.target_branch_exists is not False:
        return None

    # The branch is confirmed missing. Choose the closest spec the same way
    # the applicability path chooses its source: a pending current z-stream
    # branch uses CentOS Stream packaging, but an OLDER z-stream must not —
    # today's Stream spec can differ enough from the historical base to
    # wrongly rule out static or vendored use in the old target. Resolve that
    # historical base from the latest candidate build and keep the linkage
    # unverified when it cannot be read.
    parsed = parse_rhel_version(state.target_branch)
    if not parsed:
        return None
    try:
        older_zstream = await is_older_zstream(state.target_branch)
    except Exception as e:
        logger.warning(f"Could not determine the era of {state.target_branch} for spec analysis: {e}")
        older_zstream = None
    if older_zstream is True:
        try:
            _, base_ref = await get_latest_candidate_build(package, state.target_branch)
        except Exception as e:
            logger.warning(f"Could not resolve a historical base commit of {package}: {e}")
            return None
        if not base_ref:
            logger.warning(f"No candidate build to derive a historical base commit of {package} from")
            return None
        try:
            # All refs: the base commit predates the branch layout of the
            # current fork view, so it is checked out explicitly after the
            # clone instead of cloning a branch.
            namespace = tasks.resolve_dist_git_namespace(state.target_branch, state.dist_git_namespace)
            repository = f"https://gitlab.com/redhat/{namespace}/rpms/{package}"
            await run_tool(
                "clone_repository",
                repository=repository,
                clone_path=str(clone_dir),
                available_tools=available_tools,
            )
            await check_subprocess(["git", "checkout", base_ref], cwd=clone_dir)
            return clone_dir / find_spec(clone_dir, package)
        except FileNotFoundError:
            logger.warning(f"{package} has no spec file at its historical base commit")
            return None
        except Exception as e:
            logger.warning(
                f"Could not clone {package} at its historical base commit {base_ref} for spec analysis: {e}"
            )
            return None
    if older_zstream is False:
        fallback_branch = f"c{parsed[0]}s"
        if fallback_branch == state.target_branch:
            return None
        try:
            logger.info(
                f"Branch {state.target_branch} not found for {package}, "
                f"using {fallback_branch} for spec analysis"
            )
            return await _clone_branch(fallback_branch)
        except FileNotFoundError:
            logger.warning(f"{package} has no spec file in dist-git branch {fallback_branch}")
            return None
        except (ToolError, OSError, ValueError) as e:
            logger.warning(
                f"Could not clone dist-git branch {fallback_branch} of {package} for spec analysis: {e}"
            )
    return None


_REPRODUCER_ELIGIBLE_RESOLUTIONS = frozenset(
    {
        Resolution.REBASE,
        Resolution.BACKPORT,
        Resolution.REBUILD,
        Resolution.NOT_AFFECTED,
    }
)


def _build_reproducer_input(state) -> ReproducerInputSchema | None:
    """Build a flat reproducer task payload from triage state.

    Returns None when package cannot be resolved — the reproducer needs a
    package to clone ``redhat/rhel/tests/<package>``.
    """
    if state.triage_result is None:
        return None
    data = state.triage_result.data
    package = getattr(data, "package", None)
    if not package:
        return None

    triage_summary = getattr(data, "triage_summary", None)
    if state.triage_result.resolution == Resolution.NOT_AFFECTED:
        explanation = getattr(data, "explanation", None) or ""
        category = getattr(data, "justification_category", None)
        na_parts = []
        if category:
            na_parts.append(f"Triage resolved not-affected ({category}).")
        else:
            na_parts.append("Triage resolved not-affected.")
        if explanation:
            na_parts.append(explanation)
        if triage_summary:
            na_parts.append(triage_summary)
        triage_summary = "\n\n".join(na_parts)

    return ReproducerInputSchema(
        jira_issue=state.jira_issue,
        package=package,
        cve_id=getattr(data, "cve_id", None),
        patch_urls=getattr(data, "patch_urls", None),
        triage_summary=triage_summary,
        fix_version=getattr(data, "fix_version", None),
        target_branch=state.target_branch,
    )


async def _enqueue_reproducer(redis, state, user_triggered: bool, gateway_tools) -> None:
    """Push a reproducer job when triage resolution is eligible."""
    if state.triage_result is None:
        return
    if state.triage_result.resolution not in _REPRODUCER_ELIGIBLE_RESOLUTIONS:
        return
    reproducer_input = _build_reproducer_input(state)
    if reproducer_input is None:
        logger.info(
            "Skipping reproducer enqueue for %s — package not available on resolution data",
            state.jira_issue,
        )
        return
    for version_hint in (reproducer_input.fix_version, reproducer_input.target_branch):
        if version_hint and await is_older_zstream(version_hint):
            logger.info(
                "Skipping reproducer enqueue for %s — older z-stream (%s) not yet supported",
                state.jira_issue,
                version_hint,
            )
            return
    if reproducer_input.package:
        try:
            config = await tasks.fetch_reproducer_config(reproducer_input.package, gateway_tools)
        except InvalidReproducerConfigError as e:
            logger.warning(
                "Invalid reproducer config for %s: %s; skipping enqueue",
                reproducer_input.package,
                e,
            )
            return
        if not config.enabled:
            logger.info(
                "Reproducer not enabled for %s, skipping enqueue for %s",
                reproducer_input.package,
                state.jira_issue,
            )
            return
    queue = RedisQueues.get_reproducer_queue(user_triggered)
    task = Task(metadata=reproducer_input.model_dump(), user_triggered=user_triggered)
    await fix_await(redis.lpush(queue, task.model_dump_json()))
    logger.info("Pushed %s to %s", state.jira_issue, queue)


def _map_version_to_module_branch(version: str, summary: str, downstream_component: str) -> str | None:
    """Map version string to a modular target branch.

    Branch format: ``stream-{module}-{stream}-rhel-{major}.{minor}.0``
    E.g. version ``rhel-9.8`` + summary ``postgresql:12/postgresql:…``
    + package ``postgresql`` → ``stream-postgresql-12-rhel-9.8.0``

    The same branch name exists under both ``redhat/rhel/rpms`` and
    ``redhat/centos-stream/rpms``; callers must also resolve the GitLab
    namespace (see ``determine_target_branch``).
    """
    parsed_version = parse_rhel_version(version)
    if not parsed_version:
        logger.warning(f"Failed to parse version for modular branch: {version}")
        return None

    parsed_module = parse_module_stream(summary, downstream_component)
    if not parsed_module:
        logger.warning(
            f"Failed to parse module/stream from summary={summary!r} "
            f"with downstream_component={downstream_component!r}"
        )
        return None

    major, minor, _ = parsed_version
    module, stream = parsed_module
    branch = f"stream-{module}-{stream}-rhel-{major}.{minor}.0"
    logger.info(f"Mapped {version} -> {branch} (modular)")
    return branch


async def determine_target_branch(
    cve_eligibility_result: CVEEligibilityResult | None,
    triage_data: BaseModel,
    jira_summary: str | None = None,
    downstream_component: str | None = None,
) -> tuple[str | None, str | None]:
    """
    Determine target branch and optional GitLab namespace from fix_version
    and CVE eligibility.

    Returns:
        ``(branch, dist_git_namespace)``. *dist_git_namespace* is set for
        modular packages (``"rhel"`` or ``"centos-stream"``) where the branch
        name alone cannot select the forge project; otherwise ``None`` and
        callers fall back to ``is_cs_branch`` heuristics.
    """
    if not (hasattr(triage_data, "fix_version") and triage_data.fix_version):
        logger.warning("No fix_version available for branch mapping")
        return None, None

    # Check if CVE needs internal fix first
    cve_needs_internal_fix = bool(
        cve_eligibility_result and cve_eligibility_result.is_cve and cve_eligibility_result.needs_internal_fix
    )

    package = triage_data.package if hasattr(triage_data, "package") else None

    if is_modular(jira_summary, downstream_component):
        branch = _map_version_to_module_branch(triage_data.fix_version, jira_summary, downstream_component)
        if not branch:
            return None, None

        older_zstream = await is_older_zstream(triage_data.fix_version)
        if cve_needs_internal_fix and not older_zstream:
            config = await load_rhel_config()
            parsed_version = parse_rhel_version(triage_data.fix_version)
            has_y_stream = bool(parsed_version and parsed_version[0] not in get_maintenance_majors(config))
        else:
            has_y_stream = False
        namespace: Literal["rhel", "centos-stream"] = (
            "rhel" if older_zstream or (cve_needs_internal_fix and has_y_stream) else "centos-stream"
        )
        jira_issue = getattr(triage_data, "jira_issue", "unknown")
        logger.info(
            f"Modular package detected for {jira_issue} "
            f"(summary={jira_summary!r}, downstream_component={downstream_component!r}) -> "
            f"branch={branch}, namespace={namespace}"
        )
        return branch, namespace

    branch = await _map_version_to_branch(triage_data.fix_version, cve_needs_internal_fix, package)
    return branch, None


async def _map_version_to_branch(
    version: str, cve_needs_internal_fix: bool, package: str | None = None
) -> str | None:
    """
    Map version string to target branch.

    Args:
        version: Version string like 'rhel-9.8' or 'rhel-10.2.z'
        cve_needs_internal_fix: True if CVE fix in internal RHEL is needed first
        package: Package name for checking internal branches (required for Z-stream)

    Returns:
        - RHEL internal fix: rhel-{major}.{minor}.0 (for RHEL 10, without .0 suffix)
        - CentOS Stream: c{major}s
    """
    parsed = parse_rhel_version(version)
    if not parsed:
        logger.warning(f"Failed to parse version: {version}")
        return None

    major_version, minor_version, is_zstream = parsed

    # Load rhel-config to check which major versions have Y-stream mappings
    config = await load_rhel_config()
    y_streams = config.get("current_y_streams", {})

    # Check if this is an older z-stream than the current one
    older_zstream = await is_older_zstream(version, config.get("current_z_streams"))
    if older_zstream:
        logger.info(f"Detected older z-stream: {version}")

    # Only apply special CVE handling if NOT targeting an older z-stream
    # For older z-streams, we want to check if the branch exists like regular bugs
    if cve_needs_internal_fix and not older_zstream:
        if major_version in y_streams:
            branch = construct_internal_branch_name(major_version, minor_version)
            logger.info(f"Mapped {version} -> {branch} (CVE internal fix)")
            return branch
        # Default to CentOS Stream for CVEs when no Y-stream
        branch = f"c{major_version}s"
        logger.info(f"Mapped {version} -> {branch} (CentOS Stream)")
        return branch

    # For older Z-Streams, always use internal RHEL branch (it will be created if needed)
    if older_zstream:
        expected_branch = construct_internal_branch_name(major_version, minor_version)
        logger.info(f"Mapped {version} -> {expected_branch} (older Z-Stream RHEL internal branch)")
        return expected_branch

    # For latest/upcoming Z-Stream, use internal RHEL branch only if it already exists
    if is_zstream and package:
        expected_branch = construct_internal_branch_name(major_version, minor_version)

        async with mcp_tools(os.getenv("MCP_GATEWAY_URL")) as gateway_tools:
            available_branches = await run_tool(
                "get_internal_rhel_branches",
                available_tools=gateway_tools,
                package=package,
            )

        if expected_branch in available_branches:
            logger.info(f"Mapped {version} -> {expected_branch} (Z-stream with internal branch)")
            return expected_branch
        logger.info(
            f"Internal branch {expected_branch} not found for package {package}, "
            "falling back to CentOS Stream"
        )

    # Default to CentOS Stream
    branch = f"c{major_version}s"
    logger.info(f"Mapped {version} -> {branch} (CentOS Stream)")
    return branch


# All schemas are now imported from ymir.common.models


async def render_prompt(
    input: InputSchema,
    fix_version: str | None = None,
    cve_eligibility_result: CVEEligibilityResult | None = None,
    jira_summary: str | None = None,
    downstream_component: str | None = None,
) -> str:
    older_zstream = bool(fix_version and await is_older_zstream(fix_version))

    updates: dict = {"is_older_zstream": older_zstream}

    if fix_version:
        updates["inherited_dependency_fix_version"] = get_inherited_dependency_fix_version(
            fix_version, await load_rhel_config()
        )

    cve_needs_internal_fix = bool(
        cve_eligibility_result and cve_eligibility_result.is_cve and cve_eligibility_result.needs_internal_fix
    )
    if cve_needs_internal_fix and fix_version:
        if is_modular(jira_summary, downstream_component):
            internal_branch = _map_version_to_module_branch(fix_version, jira_summary, downstream_component)
            if internal_branch and not older_zstream:
                # Same Y-stream gate as determine_target_branch: only RHEL
                # versions with a Y-stream use the internal rhel namespace;
                # others (e.g. RHEL 8) go to centos-stream where the
                # internal_target_branch hint would be misleading.
                config = await load_rhel_config()
                parsed_version = parse_rhel_version(fix_version)
                has_y_stream = bool(
                    parsed_version and parsed_version[0] not in get_maintenance_majors(config)
                )
            else:
                has_y_stream = older_zstream  # older Z-streams always use rhel
            if internal_branch and (older_zstream or has_y_stream):
                updates["needs_internal_fix"] = True
                updates["internal_target_branch"] = internal_branch
        else:
            internal_branch = await _map_version_to_branch(fix_version, cve_needs_internal_fix=True)
            # Skip CS fallbacks (c8s/c9s/…) — those are not internal RHEL branches.
            if internal_branch and not internal_branch.startswith("c"):
                updates["needs_internal_fix"] = True
                updates["internal_target_branch"] = internal_branch

    input_with_flag = input.model_copy(update=updates)
    return render_template("triage/prompt.j2", input_with_flag)


class TriageState(BaseModel):
    jira_issue: str
    cve_eligibility_result: CVEEligibilityResult | None = Field(default=None)
    triage_result: OutputSchema | None = Field(default=None)
    target_branch: str | None = Field(default=None)
    target_branch_exists: bool | None = Field(
        default=None,
        description=(
            "Whether an internal z-stream target branch already exists. "
            "None means the target is not an internal z-stream branch or the check was unavailable."
        ),
    )
    dist_git_namespace: Literal["rhel", "centos-stream"] | None = Field(
        default=None,
        description=(
            "Explicit GitLab rpms namespace when the target branch name is ambiguous "
            "(modular stream-* branches exist under both rhel and centos-stream)."
        ),
    )
    downstream_component: str | None = Field(
        default=None,
        description=(
            "Package name from Jira Downstream Component Name (customfield_10669). "
            "Modular values are reduced from 'module:stream/package' to the package."
        ),
    )
    raw_downstream_component: str | None = Field(
        default=None,
        description=(
            "Original Downstream Component Name value (customfield_10669) before "
            "extraction, e.g. 'postgresql:16/postgis'. Used by sibling JQL to "
            "filter by module stream."
        ),
    )
    jira_summary: str | None = Field(
        default=None,
        description="Jira issue summary (title), used for modular detection.",
    )
    ticket_fix_version: str | None = Field(
        default=None,
        description=(
            "Fix version from the ticket's Jira fixVersions field (authoritative, "
            "independent of the LLM's answer)."
        ),
    )
    applicability_local_clone: Path | None = Field(default=None)
    applicability_unpacked_sources: Path | None = Field(default=None)
    applicability_used_fallback: bool = Field(default=False)
    applicability_check_skipped: bool = Field(default=False)
    applicability_skip_reason: str = Field(default="source preparation failed")
    applicability_findings: str | None = Field(
        default=None,
        description=(
            "Applicability agent explanation when a clarification-needed CVE was "
            "confirmed affected; surfaced in the Jira comment."
        ),
    )
    applicability_delivery: DeliveryMode | None = Field(
        default=None,
        description=(
            "Delivery mode the applicability agent classified for a dependency fix "
            "(how the package consumes the vulnerable dependency). None means the "
            "applicability agent did not run or returned no verdict."
        ),
    )
    applicability_header_exposure: bool | None = Field(
        default=None,
        description="True when the applicability agent found header/inline/ABI exposure "
        "that requires rebuilding the consumer despite dynamic linkage. "
        "False only when explicitly assessed as absent; None when not assessed.",
    )
    applicability_delivery_evidence: str | None = Field(
        default=None,
        description="Source-level evidence behind the applicability delivery classification.",
    )
    applicability_linked_sonames: list[str] = Field(
        default_factory=list,
        description=(
            "Sonames the applicability agent observed the package directly linking "
            "(ELF DT_NEEDED / RPM Requires); carried into the Jira comment so the "
            "reviewer sees which shared libraries were assessed."
        ),
    )
    dependency_drop_checked: bool = Field(
        default=False,
        description=(
            "True once the current result was already checked against the "
            "dropped-dependency-fix rule (the rebuild verifier does it inline). "
            "Prevents the comment step from fetching the same blocker again."
        ),
    )
    rebase_waiting_for_siblings: bool = Field(
        default=False,
        description=(
            "Set to True when siblings are queued and this issue should wait for them to finish triaging."
        ),
    )
    waiting_marker_cleared: bool = Field(
        default=False,
        description=(
            "Set to True when a stale sibling link was ignored and this issue's own "
            "ymir_rebase_waiting_for_siblings was removed: the marker captured at task "
            "start must no longer defer the terminal label or the rebase dispatch."
        ),
    )
    is_rebase_sibling: bool = False
    automatic_branch_creation_disabled: bool | None = Field(
        default=None,
        description=(
            "Whether the package's ymir.yaml disables automatic branch creation. "
            "The policy is checked only for a missing internal z-stream target branch. "
            "None means it has not been determined."
        ),
    )
    triage_only: bool = Field(
        default=False,
        description=(
            "Whether this run stops after triage. Set by auto_processing.mode: triage_only "
            "in ymir.yaml, or forced on by the ymir_todo_triage label; a ymir_todo run "
            "always clears it so the full pipeline runs."
        ),
    )

    @property
    def hold_for_manual_branch_creation(self) -> bool:
        """Whether this task must wait for a maintainer to create the target branch."""
        return (
            self.automatic_branch_creation_disabled is True
            and not self.triage_only
            and self.target_branch_exists is False
            and self.triage_result is not None
            and self.triage_result.resolution in (Resolution.REBASE, Resolution.BACKPORT, Resolution.REBUILD)
            and not (
                self.triage_result.resolution == Resolution.REBASE
                and (self.is_rebase_sibling or self.rebase_waiting_for_siblings)
            )
        )


async def _record_target_branch_existence(state: TriageState, package: str, available_tools) -> None:
    """Record whether an internal z-stream target branch exists for ``package``.

    CentOS Stream and other non-z-stream targets intentionally leave the field
    as ``None``.
    """
    if not state.target_branch or parse_zstream_branch_name(state.target_branch) is None:
        return

    available_branches = await run_tool(
        "get_internal_rhel_branches",
        available_tools=available_tools,
        package=package,
    )
    if isinstance(available_branches, list):
        state.target_branch_exists = state.target_branch in available_branches


def _publishable_fixed_build(fields: object) -> str | None:
    """Return the Fixed in Build only when it is safe to republish as enrichment.

    Triage comments are visible to every Red Hat employee, but a value read
    from the dependency issue with the service account may come from an issue
    under a narrower security level. Where the build is the operational
    subject of a step — the verifier's report or a postponement waiting on
    it — the comment is that step's transcript and names it; but gratuitous
    enrichment (the not-directly-vulnerable shortcut, which closes the
    ticket regardless of the dependency build) republishes the build only
    when the source issue is confirmed free of any security restriction: an
    explicitly empty ``security`` field. A restricted issue — or security
    metadata missing from the response, whose audience cannot be established
    — yields None, without changing any decision.
    """
    if not isinstance(fields, dict) or "security" not in fields or fields["security"] is not None:
        return None
    value = fields.get(FIXED_IN_BUILD_CUSTOM_FIELD)
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()


def _blocker_finished_without_fix(dep_details: object) -> str | None:
    """Return the blocker's terminal status when it has no Fixed in Build.

    A dependency fix dropped in either terminal status (Done or Closed)
    never produces a build, so nothing the consumer does can ever lift a
    wait on it. Also guards against malformed payloads.
    """
    fields = dep_details.get("fields") if isinstance(dep_details, dict) else None
    if not isinstance(fields, dict) or fields.get(FIXED_IN_BUILD_CUSTOM_FIELD):
        return None
    status_name = (fields.get("status") or {}).get("name")
    if isinstance(status_name, str) and status_name in (IssueStatus.DONE.value, IssueStatus.CLOSED.value):
        return status_name
    return None


def _clarify_dropped_dependency_fix(
    state: TriageState,
    package: str | None,
    dep_component: str | None,
    dep_issue_key: str,
    finished_status: str,
) -> None:
    """Replace the current result with a question about a replacement fix.

    Shared by the rebuild verifier and the comment step, so the wording of
    the clarification is identical wherever the dropped fix is discovered.
    """
    _request_clarification(
        state,
        (
            f"The dependency {dep_component} (issue {dep_issue_key}) finished "
            f"({finished_status}) without ever getting a Fixed in Build — the fix "
            f"was dropped, so a rebuild of {package} can no longer pick it up and "
            "a postponement on this dependency would never be lifted."
        ),
        (
            "Please provide a replacement to build against (another issue "
            "carrying the fix, or a direct fix for this package), or close this "
            "issue as Won't Do if the rebuild is no longer wanted."
        ),
    )


async def _check_dropped_dependency_fix(dep_issue_key: str, available_tools) -> str | None:
    """Best-effort terminal-status check for a dependency with no build.

    A Jira lookup failure yields None — the result under review is kept and
    the sweep (which also needs Jira) deals with the next round.
    """
    try:
        dep_details = await run_tool(
            "get_jira_details",
            available_tools=available_tools,
            issue_key=dep_issue_key,
        )
    except Exception as e:
        logger.warning(f"Could not check the status of dependency issue {dep_issue_key}: {e}")
        return None
    return _blocker_finished_without_fix(dep_details)


async def _lookup_dependency_fixed_build(
    state: TriageState, dep_issue_key: str | None, available_tools
) -> str | None:
    """Read the dependency issue's Fixed in Build, purely to enrich the comment.

    The not-directly-vulnerable resolution is independent of whether the
    dependency build has shipped — the fix reaches the consumer whenever it
    does — so this lookup never gates anything: every failure (missing key,
    tool error, unexpected payload) just leaves the field unset and the
    comment references the dependency issue alone. Decisions that actually
    depend on the build's existence stay in verify_rebuild_buildroot.
    """
    if not dep_issue_key:
        return None
    try:
        dep_details = await run_tool(
            "get_jira_details",
            available_tools=available_tools,
            issue_key=dep_issue_key,
        )
    except Exception as e:
        logger.warning(
            f"Could not read the Fixed in Build of dependency issue {dep_issue_key} "
            f"to include it in {state.jira_issue}'s comment: {e}"
        )
        return None
    if not isinstance(dep_details, dict):
        return None
    # Jira returns numbers or nested objects for malformed data; the
    # visibility gate and shape check are shared with every other place
    # that republishes this value in a comment.
    return _publishable_fixed_build(dep_details.get("fields"))


async def _record_auto_processing_policy(
    state: TriageState,
    package: str,
    available_tools,
    user_triggered: bool,
    triage_only_requested: bool = False,
) -> None:
    """Record whether this run should stop after triage.

    Precedence: an explicit ymir_todo_triage request (or the persisted
    ymir_triage_only marker on an automatic re-entry) forces triage-only mode,
    a ymir_todo request forces the full pipeline, and only otherwise does the
    package config (auto_processing.mode) apply.

    The marker is what keeps a per-issue request effective across a
    postponement sweep or a crash retry, which only carry the issue key. It is
    read from Jira here rather than taken from the task so that direct CLI runs
    and consolidation re-queues honour it too.
    """
    if not triage_only_requested and not user_triggered:
        # The persisted marker is the only record of a per-issue triage-only
        # request. If the labels cannot be read we cannot know whether it is
        # there, so let the failure reach the task retry path instead of
        # falling back to the package config, which may select full processing.
        current_labels, _ = await tasks.get_jira_issue_metadata(state.jira_issue, raise_on_error=True)
        if JiraLabels.TRIAGE_ONLY.value in current_labels:
            logger.info(
                "Issue %s carries %s - keeping this run triage-only",
                state.jira_issue,
                JiraLabels.TRIAGE_ONLY.value,
            )
            triage_only_requested = True
    config = None
    if triage_only_requested:
        state.triage_only = True
    elif user_triggered:
        state.triage_only = False
    else:
        # Only automatic runs consult the package config. Explicit triggers are
        # decided already, so they must not fail because the rules repo is down.
        config = await tasks.fetch_auto_processing_config(package, available_tools)
        state.triage_only = config.mode is AutoProcessingMode.TRIAGE_ONLY
    logger.info(
        "Auto-processing mode for %s: %s (effective triage_only=%s, user_triggered=%s, "
        "triage_only_requested=%s)",
        package,
        config.mode.value if config else "not consulted",
        state.triage_only,
        user_triggered,
        triage_only_requested,
    )


async def _record_branch_creation_policy(state: TriageState, package: str, available_tools) -> None:
    """Record the branch-creation policy after confirming a target branch is missing."""
    if (
        state.automatic_branch_creation_disabled is not None
        or state.target_branch_exists is not False
        or not state.target_branch
        or parse_zstream_branch_name(state.target_branch) is None
    ):
        return

    branch_config = await tasks.fetch_branch_creation_config(package, available_tools)
    state.automatic_branch_creation_disabled = not branch_config.automatic
    logger.info("Branch creation policy for %s: automatic=%s", package, branch_config.automatic)


def create_triage_agent(gateway_tools, local_tool_options=None) -> ReasoningAgent:
    return ReasoningAgent(
        name="TriageAgent",
        llm=get_chat_model(),
        unconstrained=is_reasoning_enabled(),
        tool_call_checker=get_tool_call_checker_config(),
        tools=[
            RunShellCommandTool(options=local_tool_options) if local_tool_options else RunShellCommandTool(),
            VersionMapperTool(),
        ]
        + [
            t
            for t in gateway_tools
            if t.name
            in [
                "get_jira_details",
                "set_jira_fields",
                "get_patch_from_url",
                "get_github_patch",
                "get_github_pull_request",
                "get_github_compare",
                "search_jira_issues",
                "zstream_search",
                "get_maintainer_rules",
                "get_shared_rules",
                "clone_repository",
            ]
        ],
        memory=UnconstrainedMemory(),
        requirements=[
            ConditionalRequirement("get_jira_details", min_invocations=1),
            ConditionalRequirement("get_maintainer_rules", only_after=["get_jira_details"]),
            ConditionalRequirement("get_shared_rules", only_after=["get_jira_details"]),
            ConditionalRequirement(RunShellCommandTool, only_after=["get_jira_details"]),
            ConditionalRequirement("get_patch_from_url", only_after=["get_jira_details"]),
            ConditionalRequirement("get_github_patch", only_after=["get_jira_details"]),
            ConditionalRequirement("set_jira_fields", only_after=["get_jira_details"]),
            ConditionalRequirement("search_jira_issues", only_after=["get_jira_details"]),
            ConditionalRequirement("zstream_search", only_after=["get_jira_details"]),
            ConditionalRequirement("clone_repository", only_after=["get_jira_details"]),
        ],
        middlewares=[GlobalTrajectoryMiddleware(pretty=True, target=get_trajectory_writeable())],
        role="Red Hat Enterprise Linux developer",
        instructions=[
            "Be proactive in your search for fixes and do not give up easily.",
            "For any patch URL that you are proposing for backport, you need "
            "to fetch and validate it: use get_github_patch for HTTPS GitHub URLs "
            "and get_patch_from_url for all other URLs.",
            "Prefer authenticated GitHub tools over shell commands for every supported "
            "GitHub operation: get_github_patch for patches, get_github_pull_request "
            "for pull-request metadata, and get_github_compare for comparisons. This "
            "preserves the shared unauthenticated rate limit. Never use curl, wget, "
            "or another unauthenticated shell request when one of these tools supports "
            "the operation. If an unauthenticated GitHub request gets rate-limited or "
            "times out, retry it through the corresponding authenticated GitHub tool.",
            "Do not modify the patch URL in your final answer after it has been validated.",
            "When constructing non-GitHub patch URLs for upstream commits, always use "
            "https://. If https:// fails when validating one, retry with http:// instead. "
            "Keep HTTPS GitHub URLs on the authenticated GitHub tools.",
            "For gitweb-hosted projects (URLs containing 'gitweb'), always use "
            "the 'a=patch' action (not 'a=commitdiff_plain') when constructing "
            "patch URLs. Example: ?p=project.git;a=patch;h=<commit_hash>",
            "After completing your triage analysis, if your decision is backport "
            "or rebase, always set appropriate JIRA fields per the instructions "
            "using set_jira_fields tool.",
            "Never use shallow clones (--depth) when cloning upstream repositories. "
            "Shallow clones hide merge-request branches and make follow-up commits "
            "invisible to git log searches.",
            "There is a firewall in place that may block some outgoing network requests "
            "(e.g. curl, wget, git clone to external hosts). If a shell command fails "
            "due to a blocked connection and the data it would provide is essential "
            "for your task, stop and report an error. Never guess or fabricate "
            "content that you were unable to retrieve.",
        ],
    )


_RESOLUTION_DATA_MODELS: dict[Resolution, type[BaseModel]] = {
    Resolution.REBASE: RebaseData,
    Resolution.BACKPORT: BackportData,
    Resolution.REBUILD: RebuildData,
    Resolution.CLARIFICATION_NEEDED: ClarificationNeededData,
    Resolution.OPEN_ENDED_ANALYSIS: OpenEndedAnalysisData,
    Resolution.ALREADY_FIXED: AlreadyFixedData,
    Resolution.NOT_AFFECTED: NotAffectedData,
    Resolution.NOT_DIRECTLY_VULNERABLE: NotDirectlyVulnerableData,
    Resolution.ERROR: ErrorData,
    Resolution.POSTPONED_DEPENDENCY: PostponedData,
    Resolution.POSTPONED_NO_PATCH: PostponedData,
    Resolution.POSTPONED_PR_PENDING: PostponedData,
}


def _format_validation_error(error: ValidationError) -> str:
    return "\n".join(
        f"- data.{'.'.join(str(part) for part in err['loc'])}: {err['msg']}" for err in error.errors()
    )


def validate_triage_output(
    final_answer: str,
    *,
    jira_issue: str,
    fix_version: str | None = None,
    jira_summary: str | None = None,
) -> str:
    """Validate the triage agent's final answer and fill in fields known to the workflow.

    ``final_answer`` is the JSON text the agent passed to the final_answer tool.
    Missing ``jira_issue``, ``fix_version`` and ``cve_id`` are taken from the Jira
    issue being triaged, and keys that the chosen resolution does not define are
    dropped. Returns the normalized JSON text. Any remaining problem raises
    ``ValueError`` with a message meant for the model, so it can correct the answer
    and call final_answer again.
    """
    try:
        payload = json.loads(final_answer)
    except json.JSONDecodeError as e:
        raise ValueError(f"The answer is not valid JSON: {e}") from e
    if not isinstance(payload, dict):
        raise ValueError("The answer must be a JSON object with `resolution` and `data` keys.")

    try:
        resolution = Resolution(payload.get("resolution"))
    except ValueError:
        allowed = ", ".join(r.value for r in _RESOLUTION_DATA_MODELS)
        raise ValueError(
            f"Unknown resolution {payload.get('resolution')!r}. Use one of: {allowed}."
        ) from None
    if resolution == Resolution.POSTPONED_Y_STREAM:
        raise ValueError(
            "postponed_y_stream is set by the eligibility check, not by triage. If you believe "
            "this issue is waiting on a Z-stream clone, use open-ended-analysis and explain why."
        )
    if resolution == Resolution.ALREADY_FIXED:
        raise ValueError(
            "already-fixed is an internal verified outcome. Return the underlying required "
            "action: rebase with existing_build_nvr/existing_build_issue_key only when the "
            "issue satisfies the rebase criteria; rebuild for dependency fixes; or backport/"
            "clarification-needed for targeted patches."
        )
    if resolution == Resolution.NOT_DIRECTLY_VULNERABLE:
        raise ValueError(
            "not-directly-vulnerable is set by the workflow after verifying how the "
            "dependency is consumed, not by triage. For a dependency fix, return rebuild "
            "(the workflow verifies dynamic linkage) or clarification-needed."
        )

    data = payload.get("data")
    if not isinstance(data, dict):
        raise ValueError("`data` must be a JSON object, not a string or any other type.")

    data_model = _RESOLUTION_DATA_MODELS[resolution]
    known_values = {
        "jira_issue": jira_issue,
        "fix_version": fix_version,
        "cve_id": extract_cve_ids(jira_summary),
    }
    for key, value in known_values.items():
        if value and key in data_model.model_fields and not data.get(key):
            data[key] = value

    try:
        validated_data = data_model.model_validate(data)
    except ValidationError as e:
        raise ValueError(
            f"`data` does not match the schema for the {resolution.value!r} resolution:\n"
            f"{_format_validation_error(e)}"
        ) from e

    # PRPendingSweep needs a PR/MR URL to poll, otherwise the issue would never be re-triaged.
    if resolution == Resolution.POSTPONED_PR_PENDING and not data.get("blocker_references"):
        raise ValueError(
            "postponed_pr_pending requires the upstream PR/MR URL(s) in `data.blocker_references`."
        )

    # `data` is an untagged union, so stray keys (e.g. `version` in a rebuild answer)
    # could make the final parse pick another resolution's model. Keep only the
    # fields of the model chosen by `resolution`.
    payload["data"] = validated_data.model_dump(mode="json", exclude_unset=True)
    normalized = json.dumps(payload)
    try:
        output = OutputSchema.model_validate_json(normalized)
    except ValidationError as e:
        raise ValueError(f"The answer does not match the expected format:\n{e}") from e
    if not isinstance(output.data, data_model):
        raise ValueError(
            f"`data` was parsed as {type(output.data).__name__}, which does not match the "
            f"{resolution.value!r} resolution."
        )
    return normalized


def _convert_rebase_with_existing_build(output: OutputSchema) -> OutputSchema:
    """Convert model-supplied existing-build evidence only after a REBASE decision."""
    if output.resolution != Resolution.REBASE or not isinstance(output.data, RebaseData):
        return output
    if not output.data.existing_build_nvr:
        return output
    data = output.data
    explanation = (
        f"The requested rebase of {data.package} to {data.version} already has a "
        f"completed build ({data.existing_build_nvr}, tracked by "
        f"{data.existing_build_issue_key})."
    )
    if data.triage_summary:
        explanation += f"\n\nTriage summary: {data.triage_summary}"
    return OutputSchema(
        confidence=output.confidence,
        resolution=Resolution.ALREADY_FIXED,
        data=AlreadyFixedData(
            explanation=explanation,
            jira_issue=data.jira_issue,
            package=data.package,
            package_nvr=data.existing_build_nvr,
            package_issue_key=data.existing_build_issue_key,
            target_version=data.version,
            cve_id=data.cve_id,
            fix_version=data.fix_version,
        ),
    )


def _fix_versions_equivalent(left: str, right: str) -> bool:
    """Compare canonical release identity while accepting equivalent Z-stream spellings."""
    left_parsed = parse_rhel_version(left)
    right_parsed = parse_rhel_version(right)
    if left_parsed is not None and right_parsed is not None:
        return left_parsed == right_parsed
    return left.casefold() == right.casefold()


def _request_clarification(state, findings: str, additional_info_needed: str) -> None:
    """Replace the triage result with a clarification, preserving confidence.

    Every verification dead-end in the workflow routes through here so the
    OutputSchema construction stays in one place.
    """
    state.triage_result = OutputSchema(
        confidence=state.triage_result.confidence,
        resolution=Resolution.CLARIFICATION_NEEDED,
        data=ClarificationNeededData(
            findings=findings,
            additional_info_needed=additional_info_needed,
            jira_issue=state.jira_issue,
        ),
    )


def _clarify_existing_rebase_if_applicability_unavailable(state: TriageState) -> bool:
    """Prevent an existing-build rebase from bypassing an unavailable CVE check."""
    data = state.triage_result.data
    if state.triage_result.resolution != Resolution.REBASE or not getattr(data, "existing_build_nvr", None):
        return False
    _request_clarification(
        state,
        "The rebase already has existing-build evidence, but CVE applicability could not be verified.",
        "Please verify applicability manually before using the existing build for errata processing.",
    )
    return True


def _jira_issue_not_accessible(error: Exception) -> bool:
    """Whether a Jira lookup failed because the issue is gone or forbidden.

    A nonexistent, deleted, or inaccessible issue key is a permanent data
    problem that must clarify, not an outage that retries. The original
    HTTP status is found on the chained exception for in-process tools, or in
    the gateway-propagated error context (``additional_context.exception``)
    for remote tools.
    """
    # In-process tools chain the original aiohttp exception.
    for exc in (error, getattr(error, "cause", None), error.__cause__):
        if getattr(exc, "status", None) in (403, 404, 410):
            return True
    # Gateway tools carry the original exception string in the error context.
    context = getattr(error, "context", None)
    additional = context.get("additional_context") if isinstance(context, dict) else None
    exception_text = str(additional.get("exception", "")) if isinstance(additional, dict) else ""
    return bool(re.search(r"ClientResponseError: (403|404|410)\b", exception_text))


async def verify_already_fixed_build(
    *,
    package: str | None,
    package_nvr: str | None,
    package_issue_key: str | None,
    fix_version: str,
    target_version: str | None,
    available_tools,
) -> tuple[str, str] | None:
    """Cross-check an LLM-produced already-fixed build against Brew (and Jira).

    The rebase path lets the model return ``already-fixed`` pointing at the build
    that already carries the fix. A non-empty ``package_nvr`` alone is not
    evidence: the named build must actually exist in Brew, belong to this
    package, be at the rebase target version or newer, and ship in the ticket's
    own release stream, and the referenced issue must be completed and carry
    that same build.

    Returns ``None`` when the evidence holds up, or a
    ``(findings, additional_info_needed)`` tuple describing why a clarification is
    needed instead. Raises ``TransientInfrastructureError`` (or the underlying
    exception) when Brew/Jira cannot be reached, so the caller can retry.
    """
    if not package_nvr:
        return (
            "An already-fixed result was produced but no build NVR was provided, so the "
            "fix cannot be confirmed.",
            "Please identify the completed build that already contains the fix, or confirm "
            "a rebase/backport is required.",
        )

    # Resolve the named build against Brew. A malformed NVR is a permanent data
    # problem (clarify); a Brew outage is transient (retry).
    try:
        brew_build = await resolve_brew_build(package_nvr)
    except PermanentValidationError:
        return (
            f"The already-fixed build {package_nvr!r} is not a valid Brew NVR, so it cannot be verified.",
            "Please provide the correct Fixed in Build NVR of the completed build, or "
            "confirm a rebase/backport is required.",
        )
    except TransientInfrastructureError:
        logger.warning(
            "Transient Brew lookup for already-fixed build %s; retrying", package_nvr, exc_info=True
        )
        raise
    if brew_build is None:
        return (
            f"The already-fixed build {package_nvr} could not be found in Brew, so it cannot "
            f"be confirmed to contain the fix.",
            "Please provide the NVR of a completed build that exists in Brew, or confirm a "
            "rebase/backport is required.",
        )

    # The build must be for this package.
    if package and brew_build.nevr.name != package:
        return (
            f"The already-fixed build {brew_build.nevr} is for package "
            f"{brew_build.nevr.name!r}, not {package!r}.",
            "Please provide the completed build for the correct package, or confirm a "
            "rebase/backport is required.",
        )

    # The release stream cannot be verified without a fix version; an
    # already-fixed claim must not pass on a Brew-existence check alone.
    if not fix_version:
        return (
            "An already-fixed result was produced without a fix version, so the release "
            "stream of the named build cannot be confirmed.",
            "Please provide the fix version of this ticket, or confirm a rebase/backport is required.",
        )

    try:
        stream_builds = await get_stream_builds(brew_build.nevr.name, fix_version)
    except PermanentValidationError as error:
        return (
            f"The release stream of already-fixed build {brew_build.nevr} could not be verified: {error}.",
            "Please correct the release metadata or confirm a rebase/backport is required.",
        )
    if brew_build.build_id is None:
        return (
            f"The already-fixed build {brew_build.nevr} has no Brew build ID, so its release stream "
            "cannot be verified.",
            "Please provide a complete Brew build or confirm a rebase/backport is required.",
        )
    if brew_build.build_id not in stream_builds.accepted_build_ids and (
        brew_build.build_id in stream_builds.in_progress_build_ids
    ):
        return (
            f"The already-fixed build {brew_build.nevr} is only available through "
            f"{', '.join(stream_builds.in_progress_tags)}: the fix is still in progress.",
            "Please wait for the build to reach a pending/release tag or confirm a "
            "rebase/backport is required.",
        )
    if brew_build.build_id not in stream_builds.accepted_build_ids:
        return (
            f"The already-fixed build {brew_build.nevr} is not visible through the accepted "
            f"tags of the {fix_version} stream.",
            "Please provide a completed build available in this ticket's stream, or confirm a "
            "rebase/backport is required.",
        )

    # The named build must not predate the rebase target: a completed build of an
    # older version cannot contain the fix the rebase is meant to introduce.
    # Only the upstream versions are compared: the epochs are matched (an
    # Epoch >= 1 build must not bypass the floor) and the release is ignored
    # (a build at the target version with a low release, e.g. 0.1.rc1, is
    # still at the target version).
    if target_version:
        try:
            build_version = EVR(epoch=brew_build.nevr.epoch, version=brew_build.nevr.version, release="")
            target_floor = EVR(epoch=brew_build.nevr.epoch, version=target_version, release="")
        except ValueError:
            return (
                f"The rebase target version {target_version!r} cannot be compared with RPM "
                f"version ordering, so the already-fixed build {brew_build.nevr} cannot be "
                f"verified against it.",
                "Please provide a valid target version, or confirm a rebase/backport is required.",
            )
        if build_version < target_floor:
            return (
                f"The already-fixed build {brew_build.nevr} is older than the rebase target "
                f"version {target_version}, so it cannot contain the fix.",
                "Please provide the completed build at the target version or newer, or "
                "confirm a rebase/backport is required.",
            )

    # The completed Jira issue must substantiate the claim: its status,
    # resolution, and Fixed in Build are cross-checked before the result is
    # accepted. A missing issue reference cannot be verified at all.
    if not package_issue_key:
        return (
            "An already-fixed result was produced without the completed issue reference, "
            "so the fix cannot be confirmed.",
            "Please reference the completed Jira issue whose Fixed in Build carries the "
            "fix, or confirm a rebase/backport is required.",
        )
    try:
        details = await run_tool(
            "get_jira_details",
            available_tools=available_tools,
            issue_key=package_issue_key,
        )
    except (ConnectionError, OSError, TimeoutError) as error:
        # A Jira/gateway outage is transient: surface it as such so the task
        # retries with infrastructure backoff instead of failing fast.
        logger.warning("Jira lookup for %s failed; retrying: %s", package_issue_key, error)
        raise TransientInfrastructureError(
            f"Jira lookup for already-fixed verification of {package_issue_key} failed: {error}"
        ) from error
    except ToolError as error:
        if _jira_issue_not_accessible(error):
            # A nonexistent or inaccessible issue key is a data problem: the
            # model's claim cannot be verified, so clarify instead of retrying
            # until the task errors out.
            logger.warning("Referenced issue %s is not accessible: %s", package_issue_key, error)
            return (
                f"The referenced issue {package_issue_key} could not be found or accessed, "
                f"so the already-fixed claim cannot be verified.",
                "Please provide the correct completed issue key, or confirm a rebase/backport is required.",
            )
        logger.warning("Jira lookup for %s failed; retrying: %s", package_issue_key, error)
        raise TransientInfrastructureError(
            f"Jira lookup for already-fixed verification of {package_issue_key} failed: {error}"
        ) from error
    fields = details.get("fields", {}) if isinstance(details, dict) else {}
    status = (fields.get("status") or {}).get("name")
    resolution_name = (fields.get("resolution") or {}).get("name")
    if status not in ("Closed", "Done", "Resolved") or resolution_name not in (
        "Done",
        "Done-Errata",
    ):
        return (
            f"The referenced issue {package_issue_key} is not completed "
            f"(status={status!r}, resolution={resolution_name!r}), so build {package_nvr} "
            f"cannot be treated as an already-shipped fix.",
            "Please reference a completed issue whose build already contains the fix, or "
            "confirm a rebase/backport is required.",
        )
    fixed_in_build = fields.get(FIXED_IN_BUILD_CUSTOM_FIELD)

    def _same_build(a: object, b: object) -> bool:
        # A non-string Jira field value (e.g. a number) must fail the comparison
        # and produce the mismatch clarification below, not escape as an
        # exception from NEVR parsing.
        if not isinstance(a, str) or not isinstance(b, str) or not a.strip() or not b.strip():
            return False
        try:
            return to_brew_nvr(NEVR.from_string(a)) == to_brew_nvr(NEVR.from_string(b))
        except (SpecfileException, ValueError):
            return a.strip() == b.strip()

    if not _same_build(fixed_in_build, package_nvr):
        return (
            f"The referenced issue {package_issue_key} has Fixed in Build "
            f"{fixed_in_build!r}, which does not match the already-fixed build "
            f"{package_nvr}.",
            "Please reference the completed issue whose Fixed in Build matches the build "
            "that contains the fix, or confirm a rebase/backport is required.",
        )

    return None


async def run_workflow(
    jira_issue,
    dry_run,
    triage_agent_factory,
    auto_chain=False,
    force_cve_triage=False,
    user_triggered=False,
    triage_only_requested=False,
):
    local_tool_options = None
    if mock_env := get_mock_local_tool_env(jira_issue):
        local_tool_options = {"env": mock_env}

    cleanup = {"builddir": None}

    async with mcp_tools(os.getenv("MCP_GATEWAY_URL"), call_meta={"jira_issue": jira_issue}) as gateway_tools:
        triage_agent = triage_agent_factory(gateway_tools, local_tool_options)

        workflow = Workflow(TriageState, name="TriageWorkflow")

        async def check_cve_eligibility(state):
            """Check CVE eligibility for the issue"""
            logger.info(f"Checking CVE eligibility for {state.jira_issue}")
            result = await run_tool(
                "check_cve_triage_eligibility",
                available_tools=gateway_tools,
                issue_key=state.jira_issue,
            )
            state.cve_eligibility_result = CVEEligibilityResult.model_validate(result)

            eligibility = state.cve_eligibility_result.eligibility
            logger.info(
                f"CVE eligibility for {state.jira_issue}: "
                f"eligibility={eligibility.value}, "
                f"reason={state.cve_eligibility_result.reason!r}, "
                f"needs_internal_fix={state.cve_eligibility_result.needs_internal_fix}, "
                f"pending_zstream_issues={state.cve_eligibility_result.pending_zstream_issues}"
            )

            dup_key = state.cve_eligibility_result.duplicate_of

            if eligibility == TriageEligibility.IMMEDIATELY:
                if dup_key and not dry_run:
                    logger.info(
                        f"Issue {state.jira_issue} has a closed/rejected duplicate "
                        f"{dup_key} — posting informational comment and proceeding"
                    )
                    try:
                        await tasks.comment_in_jira(
                            jira_issue=state.jira_issue,
                            agent_type="Triage",
                            comment_text=(
                                f"An older tracker {dup_key} exists for the same CVE, "
                                f"component, and fix version, but it was closed/rejected. "
                                f"Proceeding with triage for this tracker."
                            ),
                            available_tools=gateway_tools,
                            user_triggered=user_triggered,
                        )
                    except Exception as e:
                        logger.warning(f"Failed to post duplicate info comment: {e}")
                return "run_triage_analysis"

            if force_cve_triage and not state.cve_eligibility_result.error:
                logger.info(
                    f"Issue {state.jira_issue} not eligible for immediate triage "
                    f"(eligibility={eligibility.value}, reason={state.cve_eligibility_result.reason!r}), "
                    "but force_cve_triage is set — proceeding"
                )
                return "run_triage_analysis"

            if eligibility == TriageEligibility.PENDING_DEPENDENCIES:
                pending = state.cve_eligibility_result.pending_zstream_issues or []
                if not pending:
                    logger.warning(
                        f"Issue {state.jira_issue}: eligibility is PENDING_DEPENDENCIES "
                        f"but no pending Z-stream issues were returned — this is unexpected"
                    )
                    state.triage_result = OutputSchema(
                        resolution=Resolution.OPEN_ENDED_ANALYSIS,
                        data=OpenEndedAnalysisData(
                            summary=(
                                "Eligibility blocked on PENDING_DEPENDENCIES but "
                                "no Z-stream issues were returned."
                            ),
                            jira_issue=state.jira_issue,
                            recommendation="Check the eligibility tool output manually.",
                        ),
                    )
                    return "comment_in_jira"
                logger.info(
                    f"Issue {state.jira_issue} postponed — waiting for "
                    f"{len(pending)} Z-stream issue(s): {pending}. "
                    f"Reason: {state.cve_eligibility_result.reason}"
                )
                # A Y-stream CVE waiting for its Z-stream clones to ship is the
                # "y_stream" postponement category (waiting for Z-stream errata),
                # NOT "dependency" (a rebuild waiting for another component's
                # fixed build). PENDING_DEPENDENCIES is only ever returned by the
                # Y-stream eligibility path, so this always maps to y_stream and
                # is swept by YStreamSweep.
                state.triage_result = OutputSchema(
                    resolution=Resolution.POSTPONED_Y_STREAM,
                    data=PostponedData(
                        summary=state.cve_eligibility_result.reason,
                        pending_issues=pending,
                        jira_issue=state.jira_issue,
                        blocker_references=pending,
                    ),
                )
                return "comment_in_jira"

            logger.info(
                f"Issue {state.jira_issue} not eligible for triage: {state.cve_eligibility_result.reason}"
            )
            if state.cve_eligibility_result.error:
                # Distinguish human-correctable errors from transient/operational failures:
                # - Missing Fix Versions field → CLARIFICATION_NEEDED (non-retriable,
                #   maps to ymir_needs_attention)
                # - Clone/dependency check failures → ERROR (retriable,
                #   maps to ymir_triage_errored)
                error_msg = state.cve_eligibility_result.error
                is_missing_fix_version = "Fix Versions field is empty" in error_msg

                if is_missing_fix_version:
                    # Non-retriable: requires human intervention (e.g., setting Fix Versions field)
                    # Use CLARIFICATION_NEEDED to skip retry loop and post comment only once
                    # Maps to ymir_needs_attention label (issue data incomplete, needs human attention)
                    state.triage_result = OutputSchema(
                        resolution=Resolution.CLARIFICATION_NEEDED,
                        data=ClarificationNeededData(
                            findings=f"CVE eligibility check error: {error_msg}",
                            additional_info_needed=(
                                "Please fix the issue and retry manually (e.g., via ymir_todo label)."
                            ),
                            jira_issue=state.jira_issue,
                        ),
                    )
                else:
                    # Retriable: operational/transient errors (network, API failures, etc.)
                    # Use ERROR resolution to trigger retry logic
                    # Maps to ymir_triage_errored label after max retries exhausted
                    state.triage_result = OutputSchema(
                        resolution=Resolution.ERROR,
                        data=ErrorData(
                            details=f"CVE eligibility check error: {error_msg}",
                            jira_issue=state.jira_issue,
                        ),
                    )
            elif dup_key:
                state.triage_result = OutputSchema(
                    resolution=Resolution.OPEN_ENDED_ANALYSIS,
                    data=OpenEndedAnalysisData(
                        summary=(
                            f"Duplicate tracker detected. {state.jira_issue} appears to be "
                            f"a duplicate of {dup_key} (same CVE, component, and fix version)."
                        ),
                        recommendation=(f"Consider closing this issue as a duplicate of {dup_key}."),
                        jira_issue=state.jira_issue,
                    ),
                )
            else:
                state.triage_result = OutputSchema(
                    resolution=Resolution.OPEN_ENDED_ANALYSIS,
                    data=OpenEndedAnalysisData(
                        summary="CVE eligibility check decided to skip "
                        f"triaging: {state.cve_eligibility_result.reason}",
                        recommendation="No action needed — this issue is not eligible for triage processing.",
                        jira_issue=state.jira_issue,
                    ),
                )
            return "comment_in_jira"

        async def run_triage_analysis(state):
            """Run the main triage analysis"""
            logger.info(f"Running triage analysis for {state.jira_issue}")

            # Pre-fetch JIRA details for z-stream prompt variant and summary propagation
            fix_version_name = None
            jira_details = {}
            try:
                jira_details = await run_tool(
                    "get_jira_details",
                    available_tools=gateway_tools,
                    issue_key=state.jira_issue,
                )
                fix_versions = jira_details.get("fields", {}).get("fixVersions", [])
                if fix_versions:
                    fix_version_name = fix_versions[0].get("name", "")
            except Exception as e:
                logger.warning(f"Failed to pre-fetch Jira details for prompt selection: {e}")
            # The ticket's fix version is authoritative over the LLM's answer;
            # keep it on the state for the already-fixed verification.
            state.ticket_fix_version = fix_version_name or None

            input_data = InputSchema(issue=state.jira_issue)
            state.is_rebase_sibling = (
                state.is_rebase_sibling or get_rebase_primary_issue(jira_details) is not None
            )
            state.rebase_waiting_for_siblings = state.rebase_waiting_for_siblings or (
                JiraLabels.WAITING_FOR_SIBLINGS.value in jira_details.get("fields", {}).get("labels", [])
            )
            state.jira_summary = jira_details.get("fields", {}).get("summary")
            raw_component = jira_details.get("fields", {}).get(DOWNSTREAM_COMPONENT_CUSTOM_FIELD)
            state.raw_downstream_component = raw_component or None
            # Modular issues store "module:stream/package" (e.g. "postgresql:16/postgis");
            # extract the package so is_modular() / parse_module_stream() match the summary.
            state.downstream_component = extract_downstream_package(raw_component)
            response = await triage_agent.run(
                await render_prompt(
                    input_data,
                    fix_version=fix_version_name,
                    cve_eligibility_result=state.cve_eligibility_result,
                    jira_summary=state.jira_summary,
                    downstream_component=state.downstream_component,
                ),
                expected_output=render_template("triage/output_format.j2"),
                validate_output=functools.partial(
                    validate_triage_output,
                    jira_issue=state.jira_issue,
                    fix_version=fix_version_name,
                    jira_summary=state.jira_summary,
                ),
                **get_agent_execution_config(),
            )
            state.triage_result = OutputSchema.model_validate_json(response.last_message.text)

            # postponed_y_stream is owned by the eligibility system (PENDING_DEPENDENCIES
            # verdict). The LLM analysis node is only reached when eligibility returned
            # IMMEDIATELY or force_cve_triage bypassed it — in both cases the eligibility
            # tool has already decided the issue is not waiting on Z-stream clones.
            # An LLM-asserted postponed_y_stream would be swept away immediately anyway,
            # so coerce it to open-ended-analysis to surface the mismatch for review.
            if state.triage_result.resolution == Resolution.POSTPONED_Y_STREAM:
                logger.warning(
                    "LLM emitted postponed_y_stream for %s, which is reserved for the "
                    "eligibility system. Coercing to open-ended-analysis.",
                    state.jira_issue,
                )
                state.triage_result = OutputSchema(
                    resolution=Resolution.OPEN_ENDED_ANALYSIS,
                    data=OpenEndedAnalysisData(
                        summary=(
                            "Triage agent identified a Y-stream/Z-stream dependency, "
                            "but the eligibility system did not return PENDING_DEPENDENCIES. "
                            "Manual review required."
                        ),
                        recommendation=(
                            "Check whether Z-stream clones exist and their shipping status. "
                            "If the dependency is genuine, the eligibility tool may need updating."
                        ),
                        jira_issue=state.jira_issue,
                    ),
                )

            # postponed_pr_pending is only sweepable if the comment carries the
            # PR/MR URL in blocker_references (PRPendingSweep polls that URL).
            if (
                state.triage_result.resolution == Resolution.POSTPONED_PR_PENDING
                and not state.triage_result.data.blocker_references
            ):
                raise ValueError(
                    f"LLM emitted postponed_pr_pending for {state.jira_issue} without a "
                    "blocker MR/PR URL in blocker_references; retrying."
                )

            # Jira issue key in resolution data has been generated by LLM, make sure it's upper-case
            state.triage_result.data.jira_issue = state.triage_result.data.jira_issue.upper()

            # Normalize stale Y-stream fixVersion (e.g. rhel-9.8 → rhel-9.8.z after GA)
            if hasattr(state.triage_result.data, "fix_version") and state.triage_result.data.fix_version:
                rhel_config = await load_rhel_config()
                state.triage_result.data.fix_version = normalize_fix_version(
                    state.triage_result.data.fix_version, rhel_config
                )
            if state.triage_result.resolution == Resolution.REBASE:
                return "verify_rebase_author"
            if state.triage_result.resolution in [
                Resolution.BACKPORT,
                Resolution.REBUILD,
            ]:
                return "determine_target_branch"
            # Existing-build evidence from a REBASE decision names a build the
            # workflow has not verified. Resolve and cross-check it against Brew
            # before publishing, so a stray non-empty NVR cannot route a ticket to
            # ALREADY_FIXED. (Rebuild already-fixed results are set directly by
            # verify_rebuild_buildroot, which returns comment_result() and never
            # reaches this router.)
            if state.triage_result.resolution == Resolution.ALREADY_FIXED:
                return "verify_already_fixed"
            if state.triage_result.resolution == Resolution.CLARIFICATION_NEEDED:
                # A dependency-rebuild CVE with no usable dependency ticket still
                # needs the applicability check: the CVE may not affect the package
                # at all. Other clarifications (eligibility errors, author
                # verification, backports without a patch) go straight to the
                # comment. cve_id is filled from the summary for every CVE, so
                # dependency_component is what marks a dependency rebuild.
                clarification_data = state.triage_result.data
                if (
                    state.cve_eligibility_result
                    and state.cve_eligibility_result.is_cve
                    and getattr(clarification_data, "package", None)
                    and getattr(clarification_data, "cve_id", None)
                    and getattr(clarification_data, "dependency_component", None)
                ):
                    return "determine_target_branch"
                return "comment_in_jira"
            if state.triage_result.resolution in [
                Resolution.OPEN_ENDED_ANALYSIS,
                Resolution.NOT_AFFECTED,
                Resolution.NOT_DIRECTLY_VULNERABLE,
            ]:
                return "comment_in_jira"
            if state.triage_result.resolution in POSTPONED_RESOLUTIONS:
                # Route postponed-rebuild CVEs through applicability to check
                # if the CVE actually affects the package — if not, resolve as
                # NOT_AFFECTED instead of waiting for the dependency to ship.
                if (
                    state.triage_result.data.package
                    and state.cve_eligibility_result
                    and state.cve_eligibility_result.is_cve
                ):
                    return "determine_target_branch"
                return "comment_in_jira"
            return Workflow.END

        async def determine_target_branch_step(state):
            """Determine target branch for rebase/backport decisions"""
            logger.info(f"Determining target branch for {state.jira_issue}")

            state.target_branch, state.dist_git_namespace = await determine_target_branch(
                cve_eligibility_result=state.cve_eligibility_result,
                triage_data=state.triage_result.data,
                jira_summary=state.jira_summary,
                downstream_component=state.downstream_component,
            )

            if state.target_branch:
                logger.info(
                    f"Target branch determined: {state.target_branch}"
                    + (f" (namespace={state.dist_git_namespace})" if state.dist_git_namespace else "")
                )
            else:
                logger.warning(f"Could not determine target branch for {state.jira_issue}")

            package = getattr(state.triage_result.data, "package", None)
            if package:
                try:
                    await _record_target_branch_existence(state, package, gateway_tools)
                except Exception as e:
                    logger.warning(f"Failed to check branches for {package}: {e}")
                # Clarification-needed only passes through here for the applicability
                # check; it never creates branches or starts the fix pipeline, so the
                # policy lookups would only add ways for the run to fail.
                if state.triage_result.resolution != Resolution.CLARIFICATION_NEEDED:
                    await _record_branch_creation_policy(state, package, gateway_tools)
                    await _record_auto_processing_policy(
                        state, package, gateway_tools, user_triggered, triage_only_requested
                    )

            if (
                state.cve_eligibility_result
                and state.cve_eligibility_result.is_cve
                and state.triage_result.resolution
                in (
                    Resolution.BACKPORT,
                    Resolution.REBUILD,
                    Resolution.REBASE,
                    Resolution.CLARIFICATION_NEEDED,
                    *POSTPONED_RESOLUTIONS,
                )
            ):
                return "check_cve_applicability"

            if state.triage_result.resolution == Resolution.REBUILD:
                return "consolidate_rebuild_siblings"
            if state.triage_result.resolution == Resolution.REBASE:
                state.triage_result = _convert_rebase_with_existing_build(state.triage_result)
                if state.triage_result.resolution == Resolution.ALREADY_FIXED:
                    return "verify_already_fixed"
                return "consolidate_rebase_siblings"
            return "comment_in_jira"

        async def verify_already_fixed(state):
            """Verify an LLM-produced already-fixed answer before publishing it.

            The rebase path lets the model return ``already-fixed`` pointing at the
            build that already carries the fix. Cross-check it against Brew (and the
            referenced Jira issue) and downgrade to clarification-needed when the
            evidence does not hold up, instead of asking a human to add the wrong
            build to the errata.
            """
            data = state.triage_result.data
            package = getattr(data, "package", None)
            package_nvr = getattr(data, "package_nvr", None)
            package_issue_key = getattr(data, "package_issue_key", None)
            target_version = getattr(data, "target_version", None)
            fix_version = getattr(data, "fix_version", None) or ""

            # Ticket fields are authoritative over the model's claims. The
            # ticket's fix version (already normalized for the answer below)
            # replaces the model's value when available, and a model value that
            # disagrees with the ticket is a data inconsistency to clarify,
            # not to trust. When the initial prefetch left the ticket fields
            # unset, re-fetch the ticket first instead of silently falling
            # back to the model's values.
            ticket_fix_version = state.ticket_fix_version
            ticket_downstream_component = state.downstream_component
            if ticket_fix_version is None or ticket_downstream_component is None:
                try:
                    details = await run_tool(
                        "get_jira_details",
                        available_tools=gateway_tools,
                        issue_key=state.jira_issue,
                    )
                except (ConnectionError, OSError, TimeoutError, ToolError) as error:
                    logger.warning("Jira re-fetch for %s failed; retrying: %s", state.jira_issue, error)
                    raise TransientInfrastructureError(
                        f"Jira lookup for already-fixed verification of {state.jira_issue} failed: {error}"
                    ) from error
                fields = details.get("fields", {}) if isinstance(details, dict) else {}
                if ticket_fix_version is None:
                    fix_versions = fields.get("fixVersions", []) or []
                    ticket_fix_version = fix_versions[0].get("name") if fix_versions else None
                if ticket_downstream_component is None:
                    ticket_downstream_component = extract_downstream_package(
                        fields.get(DOWNSTREAM_COMPONENT_CUSTOM_FIELD)
                    )
            if ticket_fix_version:
                rhel_config = await load_rhel_config()
                ticket_fix_version = normalize_fix_version(ticket_fix_version, rhel_config)
                # The model value is normalized in run_triage_analysis; compare
                # case-insensitively so a differently-cased but equal release
                # (e.g. RHEL-9.8 vs rhel-9.8) is not a data inconsistency.
                if fix_version and not _fix_versions_equivalent(fix_version, ticket_fix_version):
                    logger.warning(
                        f"Model fix version {fix_version!r} disagrees with ticket fix "
                        f"version {ticket_fix_version!r} for {state.jira_issue}"
                    )
                    _request_clarification(
                        state,
                        (
                            f"The already-fixed answer names fix version {fix_version}, "
                            f"but this ticket's fix version is {ticket_fix_version}. "
                            f"This inconsistency prevents automated verification."
                        ),
                        (
                            "Please verify the fix version of this ticket and whether "
                            "the named build belongs to it, or confirm a "
                            "rebase/backport is required."
                        ),
                    )
                    return "comment_in_jira"
                fix_version = ticket_fix_version
                if hasattr(data, "fix_version"):
                    data.fix_version = ticket_fix_version
            else:
                # No authoritative fix version even after the re-fetch: do not
                # silently trust the model's value. An empty fix version makes
                # verify_already_fixed_build request clarification (the release
                # stream cannot be verified without it).
                fix_version = ""

            # The ticket's Downstream Component is authoritative for the package
            # name; a disagreement with the model's claim is an inconsistency.
            if ticket_downstream_component and package and ticket_downstream_component != package:
                logger.warning(
                    f"Model package {package!r} disagrees with ticket component "
                    f"{ticket_downstream_component!r} for {state.jira_issue}"
                )
                _request_clarification(
                    state,
                    (
                        f"The already-fixed answer names package {package}, but this "
                        f"ticket's Downstream Component is {ticket_downstream_component}. "
                        f"This inconsistency prevents automated verification."
                    ),
                    (
                        "Please verify which package this ticket tracks and whether the "
                        "named build belongs to it, or confirm a rebase/backport "
                        "is required."
                    ),
                )
                return "comment_in_jira"
            # The Downstream Component field is optional on tickets: when it is
            # genuinely absent, the model's package stands, still guarded by the
            # Brew build-name check in verify_already_fixed_build.
            package = ticket_downstream_component or package

            logger.info(
                f"Verifying already-fixed build {package_nvr!r} for {state.jira_issue} "
                f"(package={package}, issue={package_issue_key})"
            )

            clarification = await verify_already_fixed_build(
                package=package,
                package_nvr=package_nvr,
                package_issue_key=package_issue_key,
                fix_version=fix_version,
                target_version=target_version,
                available_tools=gateway_tools,
            )
            if clarification is not None:
                findings, additional_info_needed = clarification
                logger.info(
                    f"already-fixed build {package_nvr!r} for {state.jira_issue} not verified: {findings}"
                )
                _request_clarification(
                    state,
                    findings,
                    additional_info_needed,
                )
                return "comment_in_jira"

            logger.info(f"already-fixed build {package_nvr} verified for {state.jira_issue}")
            return "comment_in_jira"

        async def verify_rebase_author(state):
            """Verify that the issue author is a Red Hat employee"""
            logger.info(f"Verifying issue author for {state.jira_issue}")

            is_rh_employee = await run_tool(
                "verify_issue_author",
                available_tools=gateway_tools,
                issue_key=state.jira_issue,
            )

            issue_status = await run_tool(
                "get_jira_details",
                available_tools=gateway_tools,
                issue_key=state.jira_issue,
            )
            issue_status = issue_status.get("fields", {}).get("status", {}).get("name")

            if not is_rh_employee and issue_status == "New":
                logger.warning(
                    f"Issue author for {state.jira_issue} is not verified as "
                    "RH employee - ending triage with clarification needed"
                )

                # override triage result with clarification needed so that it gets reviewed by us
                state.triage_result = OutputSchema(
                    resolution=Resolution.CLARIFICATION_NEEDED,
                    data=ClarificationNeededData(
                        findings="The rebase resolution was determined, but author verification failed.",
                        additional_info_needed="Needs human review, as the issue "
                        "author is not verified as a Red Hat employee.",
                        jira_issue=state.jira_issue,
                    ),
                )

                return "comment_in_jira"

            logger.info(
                f"Issue author for {state.jira_issue} verified as RH employee "
                "or issue is not in new status - proceeding with rebase"
            )

            return "determine_target_branch"

        async def check_cve_applicability(state):
            """Check if a CVE actually affects the package by analyzing source code."""
            resolution = state.triage_result.resolution
            package = state.triage_result.data.package
            logger.info(
                f"Checking CVE applicability for {state.jira_issue} ({resolution.value} of {package})"
            )

            if not state.target_branch:
                logger.warning("No target branch — skipping applicability check")
                if _clarify_existing_rebase_if_applicability_unavailable(state):
                    return "comment_in_jira"
                if resolution == Resolution.CLARIFICATION_NEEDED:
                    state.applicability_check_skipped = True
                return "comment_in_jira"

            data = state.triage_result.data
            cve_id = data.cve_id
            dep_component = getattr(data, "dependency_component", None)
            dep_issue_key = getattr(data, "dependency_issue", None)

            patch_urls = getattr(data, "patch_urls", None) or []

            # For z-stream branches, check if the branch actually exists.
            # For older z-streams whose branch doesn't exist yet, resolve
            # the base commit from Koji so we analyze the right source
            # (not CentOS Stream, which may already contain the fix).
            clone_branch = state.target_branch
            base_ref = None
            parsed = parse_rhel_version(state.target_branch)

            # The initial branch-existence check runs while determining the
            # target branch.  Retry it here when it was unavailable so a
            # transient MCP failure does not suppress the fallback that the
            # original applicability flow performed at this point.
            if parsed and state.target_branch_exists is None:
                try:
                    await _record_target_branch_existence(state, package, gateway_tools)
                except Exception as e:
                    logger.warning(f"Failed to recheck branches for {package}: {e}")

            if (
                state.target_branch_exists is False
                and state.automatic_branch_creation_disabled is None
                and resolution != Resolution.CLARIFICATION_NEEDED
            ):
                await _record_branch_creation_policy(state, package, gateway_tools)

            if parsed and state.target_branch_exists is False:
                major_version = parsed[0]
                try:
                    older_zstream = await is_older_zstream(state.target_branch)
                except Exception as e:
                    logger.warning(f"Could not determine fallback branch for {state.target_branch}: {e}")
                    older_zstream = None

                if older_zstream is True:
                    try:
                        _, base_ref = await get_latest_candidate_build(package, state.target_branch)
                        logger.info(
                            f"Branch {state.target_branch} not found for {package}, "
                            f"using base ref {base_ref} for applicability analysis"
                        )
                    except Exception as e:
                        logger.warning(
                            f"Could not resolve base ref for {state.target_branch}: {e} — "
                            f"skipping applicability check"
                        )
                        state.applicability_check_skipped = True
                        if _clarify_existing_rebase_if_applicability_unavailable(state):
                            return "comment_in_jira"
                        if state.triage_result.resolution == Resolution.REBUILD:
                            return "consolidate_rebuild_siblings"
                        if state.triage_result.resolution == Resolution.REBASE:
                            return "consolidate_rebase_siblings"
                        return "comment_in_jira"
                elif older_zstream is False:
                    clone_branch = f"c{major_version}s"
                    logger.info(
                        f"Branch {state.target_branch} not found for {package}, "
                        f"using {clone_branch} for applicability analysis"
                    )

            try:
                local_clone, unpacked_sources, prep_ok, builddir = await tasks.clone_and_prep_sources(
                    package=package,
                    dist_git_branch=clone_branch,
                    available_tools=gateway_tools,
                    jira_issue=state.jira_issue,
                    ref=base_ref,
                    dist_git_namespace=state.dist_git_namespace,
                )
            except Exception as e:
                logger.warning(f"Could not prep sources for applicability check: {e}")
                state.applicability_check_skipped = True
                if _clarify_existing_rebase_if_applicability_unavailable(state):
                    return "comment_in_jira"
                if state.triage_result.resolution == Resolution.REBUILD:
                    return "verify_rebuild_buildroot"
                if state.triage_result.resolution == Resolution.REBASE:
                    return "consolidate_rebase_siblings"
                return "comment_in_jira"

            if not prep_ok:
                logger.warning(f"Source prep failed for {package} — analyzing unpatched upstream source")

            cleanup["builddir"] = builddir
            state.applicability_local_clone = local_clone
            state.applicability_unpacked_sources = unpacked_sources
            state.applicability_used_fallback = not prep_ok

            try:
                patch_files = []
                failed_urls = []
                for idx, url in enumerate(patch_urls):
                    try:
                        content = await run_tool(
                            patch_fetch_tool_name(url),
                            patch_url=url,
                            available_tools=gateway_tools,
                        )
                        patch_name = f"{state.jira_issue}-{idx}.patch"
                        (local_clone / patch_name).write_text(content)
                        patch_files.append(str(local_clone / patch_name))
                    except Exception as e:
                        logger.warning(f"Could not fetch patch from {url}: {e}")
                        failed_urls.append(url)
                if failed_urls:
                    # Judging applicability without a supplied fix could wrongly
                    # conclude the CVE does not apply.
                    state.applicability_skip_reason = "upstream fix patch could not be fetched"
                    raise RuntimeError(f"Could not fetch complete patches: {', '.join(failed_urls)}")

                applicability_tool_options: dict = {"working_directory": local_clone}
                if mock_env:
                    applicability_tool_options["env"] = mock_env
                applicability_agent = create_applicability_agent(gateway_tools, applicability_tool_options)
                prompt = build_applicability_prompt(
                    jira_issue=state.jira_issue,
                    package=package,
                    target_branch=state.target_branch,
                    resolution=resolution,
                    cve_id=cve_id,
                    dep_component=dep_component,
                    dep_issue_key=dep_issue_key,
                    patch_files=patch_files,
                    unpacked_sources=unpacked_sources,
                    prep_ok=prep_ok,
                )

                response = await applicability_agent.run(
                    prompt,
                    expected_output=AssessedApplicabilityResult,
                    **get_agent_execution_config(),
                )
                applicability = AssessedApplicabilityResult.model_validate_json(response.last_message.text)
                state.triage_result.confidence = applicability.confidence
                state.applicability_delivery = applicability.delivery
                state.applicability_header_exposure = applicability.header_or_abi_exposure
                state.applicability_delivery_evidence = applicability.delivery_evidence
                state.applicability_linked_sonames = list(applicability.linked_sonames or [])

                if not applicability.is_affected:
                    logger.info(
                        f"CVE not applicable for {state.jira_issue}: {applicability.justification_category}"
                    )
                    explanation = applicability.explanation
                    if state.applicability_used_fallback:
                        explanation += (
                            "\n\n_Note: RPM prep failed — analysis was performed on "
                            "unpatched upstream source (Source0 only). Downstream "
                            "patches were not applied._"
                        )
                    else:
                        explanation += (
                            "\n\n_Note: Analysis was performed on fully prepared "
                            "sources (with downstream patches applied)._"
                        )
                    prior = state.triage_result.data
                    state.triage_result = OutputSchema(
                        resolution=Resolution.NOT_AFFECTED,
                        confidence=applicability.confidence,
                        data=NotAffectedData(
                            justification_category=applicability.justification_category,
                            explanation=explanation,
                            jira_issue=state.jira_issue,
                            package=getattr(prior, "package", None),
                            cve_id=getattr(prior, "cve_id", None),
                            fix_version=getattr(prior, "fix_version", None),
                            triage_summary=getattr(prior, "triage_summary", None),
                            patch_urls=getattr(prior, "patch_urls", None),
                        ),
                    )
                    return "comment_in_jira"

                logger.info(
                    f"CVE confirmed applicable for {state.jira_issue}: {applicability.explanation[:100]}"
                )
                if resolution == Resolution.CLARIFICATION_NEEDED:
                    state.applicability_findings = applicability.explanation
            except Exception as e:
                logger.warning(f"Applicability check failed: {e}")
                state.applicability_check_skipped = True
                if _clarify_existing_rebase_if_applicability_unavailable(state):
                    return "comment_in_jira"

            # A consumer whose only exposure is a dynamically linked dependency
            # is not directly vulnerable: the fix reaches it at runtime through
            # the dependency's rebuilt shared object, so resolve immediately
            # (independent of the dependency's build availability) instead of
            # queueing a rebuild or postponing. The state fields are only set
            # when the applicability agent actually returned a verdict.
            prior = state.triage_result.data
            is_dependency_fix = bool(dep_component) and state.triage_result.resolution in (
                Resolution.REBUILD,
                *POSTPONED_RESOLUTIONS,
                Resolution.CLARIFICATION_NEEDED,
            )
            if (
                is_dependency_fix
                and getattr(prior, "package", None)
                and state.applicability_delivery == DeliveryMode.RUNTIME_SHARED_LIBRARY
                # Only an explicitly assessed absence of header/ABI exposure
                # (False, not the None default of an omitted field) and a
                # recorded delivery evidence line justify closing the ticket
                # without the deterministic verifier.
                and state.applicability_header_exposure is False
                and state.applicability_delivery_evidence
            ):
                if getattr(prior, "rebuild_requested", False):
                    # A human explicitly asked for this rebuild — never convert
                    # their request into a terminal Won't Do without asking.
                    logger.info(
                        f"{state.jira_issue}: rebuild was explicitly requested — asking for "
                        "confirmation instead of resolving as not-directly-vulnerable"
                    )
                    _request_clarification(
                        state,
                        (
                            f"The issue explicitly requests a rebuild of {getattr(prior, 'package', None)}, "
                            f"but the applicability analysis found that {dep_component} is consumed "
                            f"as a runtime shared library only ({state.applicability_delivery_evidence}). "
                            f"The fix reaches {getattr(prior, 'package', None)} at runtime when "
                            f"{dep_component} is updated, so a rebuild would not change the outcome "
                            "of this CVE."
                        ),
                        (
                            "Confirm whether the rebuild should still proceed (e.g. it is needed for "
                            "other reasons), or resolve this issue as Won't Do / not a vulnerability "
                            "of this package."
                        ),
                    )
                    return "comment_in_jira"
                logger.info(
                    f"{state.jira_issue}: {package} consumes {dep_component} as a runtime "
                    "shared library — resolving as not-directly-vulnerable"
                )
                state.triage_result = OutputSchema(
                    resolution=Resolution.NOT_DIRECTLY_VULNERABLE,
                    confidence=state.triage_result.confidence,
                    data=NotDirectlyVulnerableData(
                        package=getattr(prior, "package", None),
                        jira_issue=state.jira_issue,
                        dependency_component=dep_component,
                        cve_id=getattr(prior, "cve_id", None),
                        fix_version=getattr(prior, "fix_version", None),
                        dependency_issue=dep_issue_key,
                        # Best-effort enrichment: this path returns straight to
                        # comment_in_jira, so verify_rebuild_buildroot never
                        # fills the fixed build in — look it up here, with any
                        # failure simply leaving it unnamed.
                        dependency_nevr=await _lookup_dependency_fixed_build(
                            state, dep_issue_key, gateway_tools
                        ),
                        linked_sonames=list(state.applicability_linked_sonames),
                        justification=applicability.explanation,
                        evidence=state.applicability_delivery_evidence,
                    ),
                )
                return "comment_in_jira"

            if state.triage_result.resolution == Resolution.REBUILD:
                return "verify_rebuild_buildroot"
            if state.triage_result.resolution == Resolution.REBASE:
                state.triage_result = _convert_rebase_with_existing_build(state.triage_result)
                if state.triage_result.resolution == Resolution.ALREADY_FIXED:
                    return "verify_already_fixed"
                return "consolidate_rebase_siblings"
            return "comment_in_jira"

        async def verify_rebuild_buildroot(state):
            """Verify the dependency's fixed build is available in the target buildroot.

            Also checks if the package was already built with the fixed dependency,
            in which case it recommends adding to errata instead of rebuilding.
            """
            verification_report = None

            def comment_result():
                data = state.triage_result.data
                if isinstance(data, ClarificationNeededData) and verification_report is not None:
                    # Jira rejects comment bodies beyond its size limit. Budget the
                    # appended report against the complete formatted comment (all
                    # fields and formatting included, not just findings), and omit
                    # the report entirely when not even the minimum fits — the
                    # report must never make the clarification unpublishable.
                    base_length = len(state.triage_result.format_for_comment(auto_chain=auto_chain))
                    remaining = _JIRA_COMMENT_MAX_CHARS - base_length - 2
                    if remaining >= _JIRA_COMMENT_MIN_REPORT_CHARS:
                        data.findings += "\n\n" + verification_report.describe(max_chars=remaining)
                    else:
                        logger.warning(
                            "Build verification report omitted from the clarification for %s: "
                            "only %d characters remain in the Jira comment budget",
                            state.jira_issue,
                            remaining,
                        )
                return "comment_in_jira"

            data = state.triage_result.data
            dep_issue_key = getattr(data, "dependency_issue", None)
            dep_component = getattr(data, "dependency_component", None)
            package = getattr(data, "package", None)

            if not dep_issue_key or not dep_component or not state.target_branch:
                logger.info("Missing dependency info or target branch — skipping buildroot check")
                return "consolidate_rebuild_siblings"

            try:
                dep_details = await run_tool(
                    "get_jira_details",
                    available_tools=gateway_tools,
                    issue_key=dep_issue_key,
                )
            except (ConnectionError, OSError, TimeoutError, ToolError) as error:
                if _jira_issue_not_accessible(error):
                    # A wrong dependency issue key is a data problem: clarify
                    # instead of retrying until the task errors out.
                    logger.warning("Dependency issue %s is not accessible: %s", dep_issue_key, error)
                    _request_clarification(
                        state,
                        (
                            f"The dependency issue {dep_issue_key} could not be found or "
                            f"accessed in Jira, so its Fixed in Build cannot be verified."
                        ),
                        (
                            "Please verify the dependency issue key for this ticket and "
                            "correct it, then re-run triage."
                        ),
                    )
                    return comment_result()
                # A Jira/gateway outage is transient: retry with backoff.
                logger.warning("Jira lookup for %s failed; retrying: %s", dep_issue_key, error)
                raise TransientInfrastructureError(
                    f"Jira lookup for dependency {dep_issue_key} failed: {error}"
                ) from error
            fixed_in_build = dep_details.get("fields", {}).get(FIXED_IN_BUILD_CUSTOM_FIELD)
            if not fixed_in_build:
                # A confirmed runtime-shared-library consumer does not depend
                # on the dependency's fixed build: the fix reaches it whenever
                # the dependency ships, so resolve immediately.
                if (
                    state.applicability_delivery == DeliveryMode.RUNTIME_SHARED_LIBRARY
                    and state.applicability_header_exposure is False
                ):
                    if getattr(data, "rebuild_requested", False):
                        # A human asked for this rebuild — confirm before
                        # converting their request into a terminal Won't Do.
                        logger.info(
                            f"{state.jira_issue}: rebuild was explicitly requested — asking for "
                            "confirmation instead of resolving as not-directly-vulnerable"
                        )
                        _request_clarification(
                            state,
                            (
                                f"The issue explicitly requests a rebuild of {package}, but the "
                                f"applicability analysis found that {dep_component} is consumed "
                                "as a runtime shared library only. The fix reaches "
                                f"{package} at runtime when {dep_component} is updated, so a "
                                "rebuild would not change the outcome of this issue. The "
                                f"dependency's fixed build is still pending ({dep_issue_key})."
                            ),
                            (
                                "Confirm whether the rebuild should still proceed (e.g. it is "
                                "needed for other reasons), or resolve this issue as Won't Do / "
                                "not a vulnerability of this package."
                            ),
                        )
                        return comment_result()
                    logger.info(
                        f"{state.jira_issue}: {package} consumes {dep_component} as a runtime "
                        "shared library — resolving as not-directly-vulnerable"
                    )
                    state.triage_result = OutputSchema(
                        resolution=Resolution.NOT_DIRECTLY_VULNERABLE,
                        confidence=state.triage_result.confidence,
                        data=NotDirectlyVulnerableData(
                            package=getattr(data, "package", None),
                            jira_issue=state.jira_issue,
                            dependency_component=dep_component,
                            cve_id=getattr(data, "cve_id", None),
                            fix_version=getattr(data, "fix_version", None),
                            dependency_issue=dep_issue_key,
                            linked_sonames=list(state.applicability_linked_sonames),
                            justification=(
                                f"The vulnerable code is in {dep_component}, which "
                                f"{getattr(data, 'package', None)} consumes as a dynamically "
                                "linked shared library. Updating the dependency fixes this "
                                "package at runtime; no rebuild is required."
                            ),
                            evidence=state.applicability_delivery_evidence,
                        ),
                    )
                    return comment_result()
                # A blocker that FINISHED without ever getting a Fixed in
                # Build can never lift this wait: restoring the postponement
                # would send this ticket around the loop forever (sweep
                # re-triage → same rebuild → same postponement). Ask a human
                # for a replacement fix instead. The flag tells the comment
                # step this result was already checked, so model-direct
                # postponements get the (Jira-fetching) check there while
                # verifier-produced ones do not fetch twice.
                state.dependency_drop_checked = True
                finished_status = _blocker_finished_without_fix(dep_details)
                if finished_status:
                    logger.info(
                        f"{state.jira_issue}: dependency {dep_issue_key} finished without a "
                        "Fixed in Build — asking for a replacement instead of postponing"
                    )
                    _clarify_dropped_dependency_fix(
                        state,
                        package,
                        dep_component,
                        dep_issue_key,
                        finished_status,
                    )
                    return comment_result()
                # Otherwise the rebuild cannot pick up the fix yet: postpone
                # (the pre-dynamic-analysis behavior) instead of queueing a
                # rebuild against an unfixed buildroot.
                logger.info(
                    f"Dependency {dep_issue_key} has no Fixed in Build — postponing rebuild "
                    "until the dependency ships"
                )
                state.triage_result = OutputSchema(
                    resolution=Resolution.POSTPONED_DEPENDENCY,
                    confidence=state.triage_result.confidence,
                    data=PostponedData(
                        # The dependency sweep recovers the selected target
                        # branch from this summary ("to land in <branch>
                        # buildroot"); without it, it falls back to CentOS
                        # Stream and can wait on a buildroot the rebuild does
                        # not need.
                        summary=(
                            f"Rebuild of {package} is waiting for {dep_component} "
                            f"(tracked in {dep_issue_key}) to land in {state.target_branch} buildroot"
                        ),
                        pending_issues=[dep_issue_key],
                        jira_issue=state.jira_issue,
                        blocker_references=[dep_issue_key],
                        package=package,
                        fix_version=getattr(data, "fix_version", None),
                        cve_id=getattr(data, "cve_id", None),
                        dependency_issue=dep_issue_key,
                        dependency_component=dep_component,
                    ),
                )
                return comment_result()

            try:
                fixed_dep_build = await resolve_brew_build(fixed_in_build)
            except TransientInfrastructureError:
                logger.warning("Transient Brew lookup for %s; retrying", dep_issue_key, exc_info=True)
                raise
            except Exception as e:
                logger.warning(
                    f"Failed to resolve 'Fixed in Build' field for dependency {dep_issue_key}: "
                    f"{fixed_in_build!r} — {e}"
                )
                _request_clarification(
                    state,
                    (
                        f"The dependency issue {dep_issue_key} has a malformed value in the "
                        f"'Fixed in Build' field: {fixed_in_build!r}. This value cannot be parsed "
                        f"as a valid Brew build identifier."
                    ),
                    (
                        f"Please correct the 'Fixed in Build' field on {dep_issue_key} to contain "
                        f"a valid Brew NVR (e.g., 'package-1.2.3-4.el9'). "
                        f"Once corrected, re-run the triage to verify whether rebuild is "
                        f"still needed."
                    ),
                )
                return comment_result()
            if fixed_dep_build is None:
                logger.warning("Dependency %s Fixed in Build was not found in Brew", dep_issue_key)
                _request_clarification(
                    state,
                    (
                        f"The dependency issue {dep_issue_key} references Fixed in Build "
                        f"{fixed_in_build}, but Brew could not resolve that build."
                    ),
                    (
                        "Please correct the Fixed in Build field or confirm the dependency build "
                        "exists in Brew, then re-run triage."
                    ),
                )
                return comment_result()
            # Cross-validate the LLM-provided dependency component against the
            # authoritative Brew build name right where both are first available:
            # a mismatch means a hallucinated or corrupted dependency record, and
            # no further verification should run on it.
            if fixed_dep_build.nevr.name != dep_component:
                logger.warning(
                    f"Invalid dependency data: {dep_component} resolves to "
                    f"{fixed_dep_build.nevr.name}. Requesting clarification."
                )
                _request_clarification(
                    state,
                    (
                        f"The dependency component {dep_component} (from issue "
                        f"{dep_issue_key}, Fixed in Build: {fixed_in_build}) resolves "
                        f"to a different package name in Brew "
                        f"({fixed_dep_build.nevr.name}). This inconsistency between the Jira "
                        f"dependency information and the actual Brew package data prevents "
                        f"automated verification of whether the package was rebuilt with "
                        f"the fixed dependency."
                    ),
                    (
                        f"Please verify the dependency information for {dep_component}. "
                        f"If the dependency component name in Jira is incorrect, update the "
                        f"dependency link. If the Brew package name mapping is correct but "
                        f"unexpected, please manually verify whether the package needs to be "
                        f"rebuilt with the fixed dependency."
                    ),
                )
                return comment_result()
            # fix_version is already normalized by run_triage_analysis (e.g. rhel-9.8 → rhel-9.8.z)
            fix_version = getattr(data, "fix_version", None) or ""

            # The applicability agent's delivery verdict wins when available;
            # header/ABI exposure forces the compiled-in path regardless of how
            # the library is linked. Without a verdict the verifier computes the
            # structural link mode itself from the spec and the selected
            # consumer build's RPM Requires.
            delivery = DeliveryMode.UNKNOWN
            if state.applicability_delivery is not None:
                delivery = state.applicability_delivery
                if state.applicability_header_exposure:
                    delivery = DeliveryMode.COMPILED_IN

            if delivery == DeliveryMode.BUNDLED_PREBUILT:
                # A re-shipped pre-built artifact is not refreshed by a rebuild
                # against the system dependency: the shipped artifact itself
                # must be updated, which a rebuild cannot do.
                logger.info(
                    f"{state.jira_issue}: {package} re-ships a pre-built {dep_component} "
                    "artifact — requesting clarification instead of rebuilding"
                )
                _request_clarification(
                    state,
                    (
                        f"The applicability analysis found that {package} re-ships a pre-built "
                        f"{dep_component} artifact. A rebuild would not update the bundled "
                        "artifact, so the rebuild resolution cannot fix the vulnerability."
                    ),
                    (
                        "Please re-triage with the appropriate resolution: either a backport "
                        "that updates the bundled artifact, or not-affected if the vulnerable "
                        "code is not reachable in the shipped artifact."
                    ),
                )
                return comment_result()
            spec_path = _find_distgit_spec(state.applicability_local_clone, package)
            if spec_path is None and package and dep_component:
                # Non-CVE rebuild requests skip the applicability path, so
                # there is no source clone to read the spec from. Clone just
                # the dist-git branch so the deterministic link-mode
                # classifier can check static/vendored markers; on any
                # failure the rebuild proceeds unchanged.
                spec_path = await _clone_spec_for_link_mode(state, package, gateway_tools)

            # Check if package was already built with the fixed dependency by inspecting installed_pkgs.log
            if package and fix_version:
                try:
                    outcome = await verify_package_built_with_fixed_dependency(
                        VerificationRequest(
                            package=package,
                            fix_version=fix_version,
                            fixed_dependency=fixed_dep_build,
                            available_tools=tuple(gateway_tools),
                            jira_issue=state.jira_issue,
                            downstream_component=state.raw_downstream_component,
                            delivery=delivery,
                            applicability_header_exposure=state.applicability_header_exposure,
                            dependency_component=dep_component,
                            spec_path=spec_path,
                        )
                    )
                    if outcome.verdict == VerificationVerdict.NOT_DIRECTLY_VULNERABLE:
                        if getattr(data, "rebuild_requested", False):
                            # A human asked for this rebuild — confirm before
                            # converting their request into a terminal Won't Do.
                            logger.info(
                                f"{state.jira_issue}: rebuild of {package} was explicitly "
                                "requested — asking for confirmation instead of resolving "
                                "as not-directly-vulnerable"
                            )
                            _request_clarification(
                                state,
                                (
                                    f"The issue explicitly requests a rebuild of {package}, but "
                                    f"build verification found that {package} only links "
                                    f"{dep_component} as a runtime shared library"
                                    + (
                                        f" ({', '.join(outcome.details.linked_sonames)})"
                                        if outcome.details.linked_sonames
                                        else ""
                                    )
                                    + f". Updating {dep_component} fixes {package} at runtime, "
                                    "so a rebuild would not change the outcome of this issue."
                                ),
                                (
                                    "Confirm whether the rebuild should still proceed (e.g. it is "
                                    "needed for other reasons), or resolve this issue as Won't Do / "
                                    "not a vulnerability of this package."
                                ),
                            )
                            if outcome.report:
                                # Jira rejects oversized comments: budget the
                                # appended report against the complete comment.
                                findings_data = state.triage_result.data
                                base_length = len(state.triage_result.format_for_comment())
                                remaining = _JIRA_COMMENT_MAX_CHARS - base_length - 2
                                if remaining >= _JIRA_COMMENT_MIN_REPORT_CHARS:
                                    findings_data.findings = (
                                        (getattr(findings_data, "findings", "") or "")
                                        + "\n\n"
                                        + outcome.report.describe(max_chars=remaining)
                                    )
                            return comment_result()
                        # The consumer only links the dependency's shared object:
                        # the fix reaches it at runtime, so no rebuild is needed.
                        logger.info(
                            f"{package} only dynamically links {dep_component} "
                            f"({fixed_in_build}) — resolving as NOT_DIRECTLY_VULNERABLE"
                        )
                        sonames_text = ", ".join(outcome.details.linked_sonames)
                        state.triage_result = OutputSchema(
                            resolution=Resolution.NOT_DIRECTLY_VULNERABLE,
                            confidence=state.triage_result.confidence,
                            data=NotDirectlyVulnerableData(
                                package=package,
                                jira_issue=state.jira_issue,
                                dependency_component=dep_component,
                                cve_id=getattr(data, "cve_id", None),
                                fix_version=fix_version or None,
                                dependency_issue=dep_issue_key,
                                dependency_nevr=fixed_in_build,
                                linked_sonames=list(outcome.details.linked_sonames),
                                justification=(
                                    f"The vulnerable code is in {dep_component}, which {package} "
                                    f"consumes as a dynamically linked shared library"
                                    + (f" ({sonames_text})" if sonames_text else "")
                                    + f". Updating {dep_component} fixes {package} at runtime "
                                    "through the shared object; no rebuild or change of the "
                                    "package is required."
                                ),
                                evidence="; ".join(
                                    bit
                                    for bit in (
                                        state.applicability_delivery_evidence,
                                        outcome.report.describe() if outcome.report else None,
                                    )
                                    if bit
                                )
                                or None,
                            ),
                        )
                        return comment_result()
                    already_fixed = outcome.verdict == VerificationVerdict.ALREADY_FIXED
                    needs_clarification = outcome.verdict == VerificationVerdict.CLARIFICATION
                    pkg_issue_key = outcome.selected_issue_key
                    pkg_nevr = outcome.selected_nevr
                    verification_report = outcome.report
                    pkg_nvr = to_brew_nvr(pkg_nevr) if pkg_nevr is not None else None
                    reason = outcome.reason
                    if already_fixed:
                        # Confirmed via installed_pkgs.log that package has the fix
                        logger.info(
                            f"{package} already built with fixed dependency {dep_component} "
                            f"({fixed_in_build}) — resolving as ALREADY_FIXED"
                        )
                        cve_id = getattr(data, "cve_id", None) or ""
                        cve_list = [c.strip() for c in cve_id.split(",") if c.strip()]
                        cve_text = " and ".join(cve_list) if cve_list else "the vulnerability"

                        state.triage_result = OutputSchema(
                            confidence=state.triage_result.confidence,
                            resolution=Resolution.ALREADY_FIXED,
                            data=AlreadyFixedData(
                                explanation=(
                                    f"The latest build of {package} was verified to contain "
                                    f"{cve_text} fix. Build logs confirm it was created with the "
                                    f"fixed {dep_component} dependency."
                                ),
                                jira_issue=state.jira_issue,
                                package=package,
                                package_nvr=pkg_nvr,
                                package_issue_key=pkg_issue_key,
                                dependency_issue_key=dep_issue_key,
                                required_dependency_nvr=fixed_in_build,
                                used_dependency_nvr=(
                                    to_brew_nvr(outcome.used_dependency_nevr)
                                    if outcome.used_dependency_nevr
                                    else None
                                ),
                                cve_id=cve_id,
                                fix_version=fix_version,
                            ),
                        )
                        return comment_result()
                    if needs_clarification:
                        cve_id = getattr(data, "cve_id", None) or ""

                        if reason == VerificationReason.TIMESTAMP_COMPARISON_FAILED:
                            # Completion metadata is missing on an otherwise
                            # resolved build — a permanent data gap, not an
                            # outage: request manual verification instead of
                            # retrying forever.
                            logger.warning(
                                f"Completion timestamps unavailable for {package} ({pkg_nvr}) "
                                f"vs {dep_component}; requesting manual verification"
                            )
                            _request_clarification(
                                state,
                                (
                                    f"The completion timestamps of the latest build of {package} "
                                    f"(Fixed in Build: {pkg_nvr} from {pkg_issue_key}) or of the "
                                    f"fixed {dep_component} build (Fixed in Build: "
                                    f"{fixed_in_build}) are missing in Brew, and the "
                                    f"installed_pkgs.log is unavailable, so the build order "
                                    f"cannot be determined automatically."
                                ),
                                (
                                    f"Please verify manually whether build {pkg_nvr} was created "
                                    f"with {dep_component} {fixed_in_build} or newer. If it was, "
                                    f"use that build for errata processing; otherwise confirm a "
                                    f"rebuild is required."
                                ),
                            )
                            return comment_result()
                        if reason == VerificationReason.BUILT_AFTER_FIX_NO_INSTALLED_PKGS_LOG:
                            # Package built after fix but no installed_pkgs.log - needs manual verification
                            logger.info(
                                f"{package} build {pkg_nvr} completed after {dep_component} fix "
                                "but installed_pkgs.log is unavailable. Requesting manual verification."
                            )
                            _request_clarification(
                                state,
                                (
                                    f"The latest build of {package} (Fixed in Build: {pkg_nvr} from "
                                    f"{pkg_issue_key}) was completed after the {dep_component} fix "
                                    f"(dependency issue {dep_issue_key}, Fixed in Build: "
                                    f"{fixed_in_build}). The build order alone does not prove that "
                                    f"the fixed dependency was available in the buildroot, and build "
                                    f"logs are unavailable to confirm which "
                                    f"dependency version was actually used. Overlapping builds or "
                                    f"buildroot tagging delays could mean an older version was used "
                                    f"despite the later build time."
                                ),
                                (
                                    f"Please verify whether build {pkg_nvr} was created with "
                                    f"{dep_component} {fixed_in_build} or newer. If confirmed, "
                                    f"mark as "
                                    f"Already Fixed and add build {pkg_nvr} to the errata. If the "
                                    f"old "
                                    f"version was used, proceed with rebuild."
                                ),
                            )
                            return comment_result()
                        if reason == VerificationReason.ACTIVE_BUILDS_NOT_CLOSED:
                            # Active builds exist but not yet closed - can't trust them yet
                            active_issues = ", ".join(outcome.details.issues)
                            logger.warning(
                                f"Active builds found for {package} ({active_issues}) but not closed. "
                                f"Requesting clarification."
                            )
                            _request_clarification(
                                state,
                                (
                                    f"Found active (not yet closed) builds for {package} with "
                                    f"'Fixed in Build' set: {active_issues}. These builds exist "
                                    f"in Jira but have not been closed/resolved yet, so they may "
                                    f"still be rejected or abandoned."
                                ),
                                (
                                    f"Please verify whether any of these builds ({active_issues}) "
                                    f"actually shipped with {dep_component} {fixed_in_build} or "
                                    f"newer. "
                                    f"If yes and the build is valid, close the issue and mark as "
                                    f"Already Fixed. If the builds are invalid or won't ship, "
                                    f"proceed with rebuild."
                                ),
                            )
                            return comment_result()
                        if reason == VerificationReason.UNRESOLVED_SUBPACKAGE_NEEDS_VERIFICATION:
                            subpkg_list = ", ".join(outcome.details.rpm_names)
                            _request_clarification(
                                state,
                                (
                                    f"The latest build of {package} (Fixed in Build: {pkg_nvr} from "
                                    f"{pkg_issue_key}) contains installed packages from "
                                    f"{dep_component} "
                                    f"that Brew could not resolve: {subpkg_list}. The installed "
                                    "dependency version could not be determined automatically."
                                ),
                                (
                                    f"Please verify the installed version of {dep_component} in "
                                    f"{subpkg_list} for build {pkg_nvr}. If it is {fixed_in_build} "
                                    "or newer, mark as Already Fixed; otherwise proceed with rebuild."
                                ),
                            )
                            return comment_result()
                        if reason == VerificationReason.SUBPACKAGE_MATCH_NEEDS_VERIFICATION:
                            subpkg_list = ", ".join(outcome.details.rpm_names)
                            logger.info(
                                f"{package} build {pkg_nvr} has fixed dependency version "
                                f"but matched via subpackage(s): {subpkg_list}. "
                                f"Requesting manual verification."
                            )
                            _request_clarification(
                                state,
                                (
                                    f"The latest build of {package} (Fixed in Build: {pkg_nvr} from "
                                    f"{pkg_issue_key}) was built with {dep_component} at the "
                                    f"required "
                                    f"version or newer ({fixed_in_build}). The {dep_component} "
                                    f"component produces multiple binary packages. The following "
                                    f"installed packages from this source RPM were found: "
                                    f"{subpkg_list}. We cannot automatically determine which of "
                                    f"these packages carry the fixed code."
                                ),
                                (
                                    f"Please verify whether the installed packages ({subpkg_list}) "
                                    f"from {dep_component} {fixed_in_build} contain the fix "
                                    f"for this issue. If confirmed, mark as Already Fixed and add "
                                    f"build {pkg_nvr} to the errata. If the fix is in a different "
                                    f"binary package from {dep_component} that was not installed, "
                                    f"proceed with rebuild."
                                ),
                            )
                            return comment_result()
                        if reason == VerificationReason.PARTIAL_ARCHITECTURE_COVERAGE:
                            # Dependency found in some architectures but not others
                            logger.warning(
                                f"Partial architecture coverage for {package} build {pkg_nvr}. "
                                f"Dependency missing from some arch logs."
                            )
                            _request_clarification(
                                state,
                                (
                                    f"The latest build of {package} (Fixed in Build: {pkg_nvr} from "
                                    f"{pkg_issue_key}) has incomplete architecture evidence for "
                                    f"the {dep_component} dependency. One or more architecture logs "
                                    f"are missing, or the dependency could only be identified in a "
                                    f"subset of the available logs."
                                ),
                                (
                                    "Please manually inspect installed_pkgs.log for all "
                                    f"architectures of "
                                    f"{pkg_nvr} to verify which {dep_component} version was actually "
                                    f"used across all architectures. If all archs used "
                                    f"{fixed_in_build} "
                                    f"or newer, mark as Already Fixed. Otherwise, rebuild."
                                ),
                            )
                            return comment_result()
                        if reason == VerificationReason.ARCHITECTURE_DEPENDENCY_CONFLICT:
                            # Different architectures have different dependency versions
                            logger.warning(
                                f"Architecture dependency conflict for {package} build {pkg_nvr}. "
                                f"Different buildroots used."
                            )
                            _request_clarification(
                                state,
                                (
                                    f"The latest build of {package} (Fixed in Build: {pkg_nvr} from "
                                    f"{pkg_issue_key}) shows different {dep_component} versions "
                                    f"across architectures. This indicates different buildroots were "
                                    f"used, which can happen with long builds or buildroot updates."
                                ),
                                (
                                    f"Please inspect installed_pkgs.log for {pkg_nvr} across "
                                    f"architectures to determine which {dep_component} version was "
                                    f"used. Mark as Already Fixed only if ALL architectures used "
                                    f"{fixed_in_build} or newer. If any architecture used an older "
                                    f"version, rebuild the affected architectures."
                                ),
                            )
                            return comment_result()
                        if reason == VerificationReason.NO_BUILDS_FOUND:
                            logger.info(
                                f"No builds found for {package} in {fix_version}. "
                                f"All builds belonged to other packages after filtering."
                            )
                            _request_clarification(
                                state,
                                (
                                    f"No valid builds found for {package} in {fix_version}. "
                                    f"All builds referenced in Jira belonged to other packages "
                                    f"when verified in Brew, suggesting a data inconsistency or "
                                    f"incorrect component naming."
                                ),
                                (
                                    f"Please verify if {package} has a valid completed build "
                                    f"in {fix_version}. If no build exists, proceed with rebuild. "
                                    f"If builds exist but are misattributed in Jira, correct the "
                                    f"Jira records and re-run triage."
                                ),
                            )
                            return comment_result()
                        if reason == VerificationReason.INVALID_BUILD_RECORDS:
                            rejected_issues = ", ".join(outcome.details.issues)
                            logger.warning(
                                f"Closed build records for {package} could not be verified: {rejected_issues}"
                            )
                            _request_clarification(
                                state,
                                (
                                    f"One or more closed build references for {package} in Jira "
                                    f"could not be validated ({rejected_issues}). Missing, malformed, "
                                    f"or mismatched Brew metadata prevents automated verification."
                                ),
                                (
                                    f"Please verify the builds referenced in {rejected_issues} "
                                    f"and confirm whether {package} has a valid completed build "
                                    f"with {dep_component} {fixed_in_build} or newer. If the "
                                    f"build records are incorrect, proceed with rebuild."
                                ),
                            )
                            return comment_result()
                        if reason == VerificationReason.INVALID_DEPENDENCY_EVIDENCE:
                            evidence_problems = ", ".join(outcome.details.references)
                            _request_clarification(
                                state,
                                (
                                    f"The build or installed-package evidence for {package} in "
                                    f"{fix_version} is invalid or incomplete: {evidence_problems}."
                                ),
                                (
                                    f"Please inspect the Brew metadata and installed_pkgs.log for "
                                    f"{pkg_nvr or package}, then confirm whether it used "
                                    f"{dep_component} {fixed_in_build} or newer."
                                ),
                            )
                            return comment_result()
                        if reason == VerificationReason.DEPENDENCY_DISCOVERY_INCOMPLETE:
                            _request_clarification(
                                state,
                                (
                                    f"Dependency RPM discovery for {package} reached its safety "
                                    f"limit before all installed packages could be resolved to "
                                    f"the {dep_component} source component."
                                ),
                                (
                                    f"Please inspect installed_pkgs.log for {pkg_nvr or package} "
                                    f"and confirm whether it used {dep_component} "
                                    f"{fixed_in_build} or newer."
                                ),
                            )
                            return comment_result()
                        if reason == VerificationReason.BUILDS_NOT_IN_STREAM:
                            # Every completed-build reference on the ticket
                            # points at another stream: the fix version and
                            # the references contradict each other.
                            references = ", ".join(outcome.details.references)
                            logger.warning(
                                f"All completed-build references of {package} in {fix_version} "
                                f"point at another stream: {references}; requesting clarification"
                            )
                            _request_clarification(
                                state,
                                (
                                    f"The completed-build references of {package} in {fix_version} "
                                    f"({references}) all point at builds outside this ticket's "
                                    f"release stream, so none of them can verify whether the fix "
                                    f"shipped here."
                                ),
                                (
                                    f"Please correct the Fixed in Build references on the issues "
                                    f"listed above to builds of the {fix_version} stream, or "
                                    f"confirm a rebuild is required."
                                ),
                            )
                            return comment_result()
                        if reason == VerificationReason.FIX_IN_PROGRESS_IN_STREAM:
                            # The referenced build is only in candidate/gate-stage
                            # tags: a fix is being worked on in this stream — stop
                            # and tell the user instead of verifying it as shipped.
                            tags = ", ".join(outcome.details.tags)
                            logger.info(
                                f"Fix for {package} appears in progress in {fix_version} "
                                f"({tags}); requesting clarification"
                            )
                            _request_clarification(
                                state,
                                (
                                    f"The latest completed build of {package} in {fix_version} "
                                    f"is only tagged into {tags}: the fix appears to be "
                                    f"in progress in that stream, not shipped."
                                ),
                                (
                                    f"Please verify whether {package} should wait for that "
                                    f"build to reach a pending/release tag; you may have "
                                    f"to update the referencing issue or its errata once "
                                    f"the fix ships."
                                ),
                            )
                            return comment_result()
                        if reason == VerificationReason.HEADER_EXPOSURE_NOT_ASSESSED:
                            # The spec's sonames show a runtime link, but no
                            # source-level assessment ruled out header, inline
                            # or ABI-bar exposure: hand the linkage evidence
                            # to a human with the question they actually need
                            # to answer, not the generic build-history one.
                            sonames_text = ", ".join(outcome.details.linked_sonames)
                            logger.info(
                                f"{package} links {dep_component} dynamically "
                                f"({sonames_text or 'unspecified sonames'}) but header/ABI "
                                "exposure was not assessed; requesting clarification"
                            )
                            _request_clarification(
                                state,
                                (
                                    f"The spec of {package} declares runtime Requires on "
                                    f"{dep_component}'s shared libraries"
                                    + (f" ({sonames_text})" if sonames_text else "")
                                    + f", so the fix shipped in {dep_component} "
                                    f"(Fixed in Build: {fixed_in_build}) would reach "
                                    f"{package} at runtime without a rebuild. However, no "
                                    "source-level analysis assessed whether the "
                                    "vulnerability is also exposed through installed "
                                    "headers or inline code used at build time, or "
                                    "through an ABI/soname change in "
                                    f"{dep_component}."
                                ),
                                (
                                    f"Please check whether {package} uses the vulnerable "
                                    f"code out of {dep_component}'s headers (directly, "
                                    "inline, or through templates/macros), or depends "
                                    "on the changed ABI. If it does not, resolve this "
                                    f"issue as Won't Do / not a vulnerability of "
                                    f"{package}. If it does, proceed with the rebuild."
                                ),
                            )
                            return comment_result()
                        # Any other None result carries a reason we do not
                        # specifically handle. Never default to a rebuild
                        # verdict from an unhandled outcome.
                        logger.error(f"Unexpected None result with reason={reason} for {package}")
                        _request_clarification(
                            state,
                            (
                                f"Verification of whether {package} in {fix_version} was "
                                f"already rebuilt with the fixed {dep_component} dependency "
                                f"(issue {dep_issue_key}, Fixed in Build: {fixed_in_build}) "
                                f"returned an unhandled outcome: {reason}."
                            ),
                            (
                                f"Please verify the existing builds of {package} in "
                                f"{fix_version} and whether any already contains "
                                f"{dep_component} {fixed_in_build} or newer before "
                                f"proceeding with another rebuild."
                            ),
                        )
                        return comment_result()
                except TransientInfrastructureError:
                    logger.warning("Transient rebuild verification failure for %s; retrying", package)
                    raise
                except Exception as e:
                    logger.exception("Cannot verify whether %s has already been rebuilt", package)
                    _request_clarification(
                        state,
                        (
                            f"Verification of {package} in {fix_version} failed: {e}. "
                            f"Dependency: {dep_component}, issue {dep_issue_key}, "
                            f"Fixed in Build: {fixed_in_build}."
                        ),
                        (
                            "Please verify the existing builds and whether any already contains "
                            "the fixed dependency before proceeding with another rebuild."
                        ),
                    )
                    return comment_result()

            try:
                in_buildroot = await check_build_in_buildroot(
                    state.target_branch,
                    dep_component,
                    fixed_dep_build.nevr,
                    fix_version=fix_version,
                )
            except InvalidDependencyDataError as e:
                logger.warning(f"Mismatched dependency metadata for {dep_component}: {e}")
                _request_clarification(
                    state,
                    (f"Buildroot check for {dep_component} found mismatched metadata: {e}"),
                    (
                        f"Brew returned build metadata naming a different package than "
                        f"expected ({dep_component}). Manual verification required."
                    ),
                )
                return comment_result()
            except TransientInfrastructureError:
                logger.warning("Transient Brew buildroot failure for %s; retrying", dep_component)
                raise
            except Exception as e:
                logger.exception("Brew buildroot check failed for %s (%s)", dep_component, fixed_in_build)
                _request_clarification(
                    state,
                    (
                        f"Could not check the {state.target_branch} buildroot for dependency "
                        f"{dep_component} (issue {dep_issue_key}, Fixed in Build: "
                        f"{fixed_in_build}): {e}"
                    ),
                    (
                        "Please verify the dependency build metadata and its buildroot availability "
                        "before proceeding with a rebuild."
                    ),
                )
                return comment_result()

            if in_buildroot:
                return "consolidate_rebuild_siblings"

            logger.info(
                f"Dependency {dep_component} ({fixed_in_build}) not in "
                f"{state.target_branch} buildroot — postponing {state.jira_issue}"
            )
            state.triage_result = OutputSchema(
                resolution=Resolution.POSTPONED_DEPENDENCY,
                confidence=state.triage_result.confidence,
                data=PostponedData(
                    summary=(
                        f"Rebuild of {data.package} waiting for {dep_component} "
                        f"({fixed_in_build}) to land in {state.target_branch} buildroot"
                    ),
                    pending_issues=[dep_issue_key],
                    jira_issue=state.jira_issue,
                    blocker_references=[dep_issue_key],
                    package=data.package,
                    fix_version=data.fix_version,
                    cve_id=data.cve_id,
                    dependency_issue=dep_issue_key,
                    dependency_component=dep_component,
                ),
            )
            return comment_result()

        async def consolidate_rebuild_siblings(state):
            """Find and analyze sibling issues that can share a single rebuild MR."""
            if state.triage_only:
                logger.info(
                    "Triage-only mode for %s — skipping rebuild sibling consolidation",
                    state.jira_issue,
                )
                return "comment_in_jira"
            rebuild_data = state.triage_result.data
            included, summary = await find_rebuild_siblings(
                jira_issue=state.jira_issue,
                rebuild_data=rebuild_data,
                available_tools=gateway_tools,
                local_clone=state.applicability_local_clone,
                unpacked_sources=state.applicability_unpacked_sources,
                target_branch=state.target_branch,
                downstream_component=state.raw_downstream_component,
            )
            rebuild_data.consolidated_issues = included
            rebuild_data.consolidation_summary = summary or None
            return "comment_in_jira"

        async def consolidate_rebase_siblings(state):
            """Queue sibling issues for triage and decide whether to queue primary for rebase."""

            async def finish_as_sibling() -> str:
                logger.info(f"Issue {state.jira_issue} is a sibling, skipping consolidation")
                state.rebase_waiting_for_siblings = False
                rebase_data.consolidated_issues = []
                rebase_data.consolidation_summary = None
                return "comment_in_jira"

            if state.triage_only:
                logger.info(
                    "Triage-only mode for %s — skipping rebase sibling consolidation",
                    state.jira_issue,
                )
                return "comment_in_jira"
            rebase_data = state.triage_result.data

            # Siblings must not search for their own siblings (prevents circular
            # dependencies). The marker is permanent, so re-check it every run: once
            # the primary has finished, this issue must run its own fix.
            state.is_rebase_sibling = await _is_rebase_sibling(
                state, gateway_tools, user_triggered, dry_run=dry_run
            )
            if state.is_rebase_sibling:
                return await finish_as_sibling()

            # A concurrently triaged cluster mate may be marking this issue as
            # its sibling right now: the decision below is serialized per
            # cluster and re-checks the link under the lock, so two primaries
            # cannot mark each other and form two clusters.
            sibling_count = await run_sibling_discovery(state, gateway_tools, user_triggered, dry_run)
            if state.is_rebase_sibling:
                return await finish_as_sibling()

            # If siblings were queued, don't queue primary yet (wait for siblings)
            if sibling_count > 0:
                logger.info(
                    f"Queued {sibling_count} siblings for {state.jira_issue}, "
                    "primary will be queued after siblings finish triaging"
                )
                # Mark that this issue is waiting for siblings
                state.rebase_waiting_for_siblings = True
                # Clear consolidated issues - found during rebase via find_triaged_rebase_siblings()
                rebase_data.consolidated_issues = []
                rebase_data.consolidation_summary = None
            else:
                logger.info(
                    "No new siblings queued for %s; waiting for previously queued siblings: %s",
                    state.jira_issue,
                    state.rebase_waiting_for_siblings,
                )
                rebase_data.consolidated_issues = []
                rebase_data.consolidation_summary = None

            return "comment_in_jira"

        async def comment_in_jira(state):
            # A dropped dependency fix can never lift the wait it would be
            # posted under: the sweep re-triages consumers whose blocker
            # finished without a build, so publishing this postponement —
            # including one emitted directly by the triage model, which
            # bypasses the rebuild verifier — would loop the ticket through
            # triage forever. Convert it to a replacement-fix question
            # instead. The verifier already ran this check for its own
            # results (dependency_drop_checked), so only model-direct
            # postponements fetch the blocker here. A failed or
            # non-conclusive check keeps the postponement as published.
            if (
                state.triage_result.resolution == Resolution.POSTPONED_DEPENDENCY
                and not state.dependency_drop_checked
            ):
                postponement_data = state.triage_result.data
                state.dependency_drop_checked = True
                # The sweep resolves the blocker it acts on from the PUBLISHED
                # fields — the first blocker reference, else the first pending
                # issue. The optional dependency_issue is not published and
                # may be absent or point at a different tracker, so it must
                # never override the blocker the sweep will actually wait on:
                # check the same key with the same precedence, or the guard
                # could skip the true blocker (or check the wrong one) and
                # let a dropped fix loop the ticket through triage again.
                published_blockers = list(getattr(postponement_data, "blocker_references", None) or [])
                published_pending = list(getattr(postponement_data, "pending_issues", None) or [])
                dep_issue_key = (
                    published_blockers[0]
                    if published_blockers
                    else (published_pending[0] if published_pending else None)
                )
                if dep_issue_key:
                    finished_status = await _check_dropped_dependency_fix(dep_issue_key, gateway_tools)
                    if finished_status:
                        logger.info(
                            f"{state.jira_issue}: dependency {dep_issue_key} finished "
                            f"({finished_status}) without a Fixed in Build — asking for a "
                            "replacement instead of publishing the postponement"
                        )
                        _clarify_dropped_dependency_fix(
                            state,
                            getattr(postponement_data, "package", None),
                            getattr(postponement_data, "dependency_component", None),
                            dep_issue_key,
                            finished_status,
                        )
            comment_text = state.triage_result.format_for_comment(
                auto_chain=auto_chain,
                triage_only=_defers_fix(state.triage_result.resolution, state.triage_only),
            )
            suffix = ""
            if state.triage_result.resolution == Resolution.CLARIFICATION_NEEDED:
                if state.applicability_findings:
                    suffix += f"\n\n*CVE applicability findings*: {state.applicability_findings}"
                if state.applicability_check_skipped:
                    suffix += (
                        "\n\n_Note: CVE applicability check could not be performed; "
                        "manual applicability review is needed._"
                    )
            elif state.applicability_check_skipped:
                suffix += (
                    "\n\n_Note: CVE applicability check could not be performed "
                    f"({state.applicability_skip_reason})._"
                )
            if state.hold_for_manual_branch_creation:
                suffix += "\n\n---\n" + tasks.manual_branch_creation_comment(
                    state.triage_result.data.package, state.target_branch, state.jira_issue
                )
            comment_text += suffix
            if len(comment_text) > _JIRA_COMMENT_MAX_CHARS:
                logger.warning(
                    "Truncating oversized Jira comment body for %s by %d characters",
                    state.jira_issue,
                    len(comment_text) - _JIRA_COMMENT_MAX_CHARS,
                )
                available_body = max(0, _JIRA_COMMENT_MAX_CHARS - len(suffix))
                comment_text = comment_text[:available_body] + suffix
                if len(comment_text) > _JIRA_COMMENT_MAX_CHARS:
                    # A pathological suffix must still respect Jira's hard limit.
                    comment_text = comment_text[:_JIRA_COMMENT_MAX_CHARS]
            logger.info(f"Result to be put in Jira comment: {comment_text}")
            if dry_run:
                return Workflow.END
            await label_applicability_confidence(
                state.jira_issue,
                state.triage_result.confidence,
                dry_run=dry_run,
                user_triggered=user_triggered,
            )
            if not _should_update_jira(
                resolution=state.triage_result.resolution,
                user_triggered=user_triggered,
                requires_manual_branch_creation=state.hold_for_manual_branch_creation,
                triage_only=state.triage_only,
            ):
                logger.info(
                    f"Skipping Jira comment for {state.jira_issue} "
                    f"(resolution={state.triage_result.resolution.value}, not user-triggered)"
                )
                return Workflow.END
            # skip re-posting a comment when this issue already carries
            # a Ymir comment for the same postponement resolution.
            # User-triggered runs always get fresh confirmation, so they bypass this guard.
            if (
                not user_triggered
                and state.triage_result.resolution in POSTPONED_RESOLUTIONS
                and await _postponed_comment_exists(
                    state.jira_issue, state.triage_result.resolution, gateway_tools
                )
            ):
                logger.info(
                    "Skipping duplicate postponed comment for %s "
                    "(resolution=%s already recorded by a prior Ymir comment)",
                    state.jira_issue,
                    state.triage_result.resolution.value,
                )
                return Workflow.END
            if state.hold_for_manual_branch_creation:
                siblings = getattr(state.triage_result.data, "consolidated_issues", [])
                await tasks.handle_manual_branch_creation_required(
                    tasks.ManualBranchCreationRequired(
                        state.triage_result.data.package,
                        state.target_branch,
                        [state.jira_issue, *[issue.issue_key for issue in siblings]],
                    ),
                    agent_type="Triage",
                    triaged_label=_resolution_label(state.triage_result.resolution, state.triage_only).value,
                    dry_run=dry_run,
                    user_triggered=user_triggered,
                    primary_comment=comment_text,
                )
            else:
                await tasks.comment_in_jira(
                    jira_issue=state.jira_issue,
                    agent_type="Triage",
                    comment_text=comment_text,
                    available_tools=gateway_tools,
                    user_triggered=user_triggered,
                )
            return Workflow.END

        workflow.add_step("check_cve_eligibility", check_cve_eligibility)
        workflow.add_step("run_triage_analysis", run_triage_analysis)
        workflow.add_step("verify_already_fixed", verify_already_fixed)
        workflow.add_step("verify_rebase_author", verify_rebase_author)
        workflow.add_step("determine_target_branch", determine_target_branch_step)
        workflow.add_step("check_cve_applicability", check_cve_applicability)
        workflow.add_step("verify_rebuild_buildroot", verify_rebuild_buildroot)
        workflow.add_step("consolidate_rebuild_siblings", consolidate_rebuild_siblings)
        workflow.add_step("consolidate_rebase_siblings", consolidate_rebase_siblings)
        workflow.add_step("comment_in_jira", comment_in_jira)

        response = None
        try:
            response = await workflow.run(TriageState(jira_issue=jira_issue))
            return response.state
        finally:
            applicability_dir = (
                Path(os.environ.get("GIT_REPO_BASEPATH", "/git-repos")) / APPLICABILITY_DIR / jira_issue
            )
            if applicability_dir.exists():
                shutil.rmtree(applicability_dir, ignore_errors=True)
            if cleanup["builddir"]:
                shutil.rmtree(cleanup["builddir"], ignore_errors=True)
            if response is not None:
                response.state.applicability_local_clone = None
                response.state.applicability_unpacked_sources = None


async def label_applicability_confidence(
    jira_issue: str,
    confidence: ConfidenceAssessment | None,
    dry_run: bool,
    user_triggered: bool,
) -> None:
    """Replace the current confidence label without affecting triage routing."""
    if dry_run:
        return
    selected = _CONFIDENCE_TO_LABEL[confidence.level].value if confidence else None
    await tasks.set_jira_labels(
        jira_issue=jira_issue,
        labels_to_add=[selected] if selected else [],
        labels_to_remove=[label.value for label in _CONFIDENCE_TO_LABEL.values() if label.value != selected],
        dry_run=dry_run,
        user_triggered=user_triggered,
        critical=False,
    )


async def label_postponed_issues(jira_issue: str, output: OutputSchema, dry_run: bool, user_triggered: bool):
    """Remove existing postponement and triage in progress labels, place label with reason on the issue.
    Log and reraise exceptions."""
    if not (reason_label := _RESOLUTION_TO_LABEL.get(output.resolution)):
        raise ValueError(f"No label mapping for postponed resolution {output.resolution!r};")

    postponement_labels = [lbl for lbl in JiraLabels.postponement_labels() if lbl != reason_label.value] + [
        JiraLabels.TRIAGED_POSTPONED.value
    ]
    try:
        await tasks.set_jira_labels(
            jira_issue=jira_issue,
            labels_to_add=[reason_label.value],
            labels_to_remove=[
                JiraLabels.TRIAGE_IN_PROGRESS.value,
                JiraLabels.MANUAL_BRANCH_NEEDED.value,
                JiraLabels.WAITING_FOR_SIBLINGS.value,
                *postponement_labels,
            ],
            dry_run=dry_run,
            user_triggered=user_triggered,
            critical=True,
        )
    except Exception as e:
        logger.warning(
            "Failed to set postponement label on %s: %s",
            jira_issue,
            e,
        )
        raise


async def main() -> None:
    verify_no_sa_token()

    init_sentry()

    configure_logging(level=logging.INFO, buffer_size=int(os.getenv("LOG_BUFFER_SIZE", 0)))
    resolve_chat_model_override("triage")

    span_processor = setup_observability(os.environ["COLLECTOR_ENDPOINT"])

    dry_run = os.getenv("DRY_RUN", "False").lower() == "true"
    auto_chain = os.getenv("AUTO_CHAIN", "true").lower() == "true"
    enqueue_reproducer = os.getenv("TRIAGE_ENQUEUE_REPRODUCER", "true").lower() == "true"
    force_cve_triage = os.getenv("FORCE_CVE_TRIAGE", "false").lower() == "true"

    if jira_issue := os.getenv("JIRA_ISSUE", None):
        user_triggered = os.getenv("USER_TRIGGERED", "false").lower() == "true"
        logger.info("Running in direct mode with environment variable")
        # Direct-mode label lifecycle (user_triggered only):
        #   Start:   add ymir_cli_triage to prevent concurrent service runs.
        #   Crash:   remove ymir_cli_triage so the fetcher can re-process.
        #   Success: keep ymir_cli_triage — it doubles as a usage-tracking
        #            marker for CLI-triggered triage runs.
        if user_triggered and not dry_run:
            try:
                await tasks.set_jira_labels(
                    jira_issue=jira_issue,
                    labels_to_add=[JiraLabels.CLI_TRIAGE.value],
                    user_triggered=True,
                    dry_run=dry_run,
                )
            except Exception:
                logger.error(
                    "Failed to set manual-trigger label on %s — aborting to avoid unprotected run", jira_issue
                )
                raise
        with span_processor.start_transaction(jira_issue, workflow="TriageWorkflow"):
            try:
                state = await run_workflow(
                    jira_issue,
                    dry_run,
                    create_triage_agent,
                    auto_chain=auto_chain,
                    force_cve_triage=force_cve_triage,
                    user_triggered=user_triggered,
                )
            except Exception:
                if user_triggered and not dry_run:
                    try:
                        await tasks.set_jira_labels(
                            jira_issue=jira_issue,
                            labels_to_remove=[JiraLabels.CLI_TRIAGE.value],
                            user_triggered=True,
                            dry_run=dry_run,
                        )
                    except Exception as label_err:
                        logger.warning(
                            "Failed to remove manual-trigger label from %s on error: %s",
                            jira_issue,
                            label_err,
                        )
                raise
            output = state.triage_result
            logger.info(f"Direct run completed: {output.model_dump_json(indent=4)}")
            if state.cve_eligibility_result:
                logger.info(f"CVE eligibility result: {state.cve_eligibility_result}")
            if state.target_branch:
                logger.info(f"Target branch: {state.target_branch}")

            result_dir = Path(os.environ.get("GIT_REPO_BASEPATH", "/git-repos")) / jira_issue
            result_dir.mkdir(parents=True, exist_ok=True)
            (result_dir / "triage_result.json").write_text(output.model_dump_json(indent=2), encoding="utf-8")

            if user_triggered and not dry_run:
                if output.resolution in POSTPONED_RESOLUTIONS:
                    await label_postponed_issues(
                        jira_issue=jira_issue, output=output, dry_run=dry_run, user_triggered=user_triggered
                    )
                else:
                    resolution_label = _resolution_label(output.resolution, state.triage_only)
                    if (
                        resolution_label
                        and output.resolution != Resolution.ERROR
                        and not state.hold_for_manual_branch_creation
                    ):
                        try:
                            await tasks.set_jira_labels(
                                jira_issue=jira_issue,
                                labels_to_add=[resolution_label.value],
                                labels_to_remove=[JiraLabels.MANUAL_BRANCH_NEEDED.value],
                                user_triggered=True,
                                dry_run=dry_run,
                            )
                        except Exception as e:
                            logger.warning(
                                "Failed to set resolution label on %s: %s",
                                jira_issue,
                                e,
                            )
                    if output.resolution == Resolution.REBUILD and not state.hold_for_manual_branch_creation:
                        for consolidated in output.data.consolidated_issues:
                            try:
                                await tasks.set_jira_labels(
                                    jira_issue=consolidated.issue_key,
                                    labels_to_add=[JiraLabels.TRIAGED_REBUILD.value],
                                    labels_to_remove=[
                                        JiraLabels.TRIAGE_IN_PROGRESS.value,
                                        JiraLabels.REBUILT.value,
                                        JiraLabels.MANUAL_BRANCH_NEEDED.value,
                                    ],
                                    dry_run=dry_run,
                                    user_triggered=True,
                                )
                            except Exception as e:
                                logger.warning(
                                    "Failed to set labels on consolidated issue %s: %s",
                                    consolidated.issue_key,
                                    e,
                                )

            return

    logger.info(
        "Starting triage agent in queue mode (AUTO_CHAIN=%s, TRIAGE_ENQUEUE_REPRODUCER=%s)",
        "enabled" if auto_chain else "disabled",
        "enabled" if enqueue_reproducer else "disabled",
    )
    max_concurrent_tasks = int(os.getenv("MAX_CONCURRENT_TASKS", 1))
    async with redis_client(os.environ["REDIS_URL"]) as redis:
        max_retries = int(os.getenv("MAX_RETRIES", 3))
        redis_logger.info(f"Connected to Redis, max retries set to {max_retries}")

        async def process_task(payload):
            task = Task.model_validate_json(payload)
            input = InputSchema.model_validate(task.metadata)
            current_jira_issue.set(input.issue)
            requeue = None
            async with issue_lock(redis, input.issue) as lock_token:
                if lock_token is None:
                    logger.info(
                        "Issue %s is already locked by another worker; dropping duplicate",
                        input.issue,
                    )
                    return
                requeue = await _process_triage_locked(task, input)
            if requeue is not None:
                if len(requeue) > 2:
                    try:
                        await schedule_task(
                            redis,
                            RedisQueues.triage_delayed_queue(),
                            requeue[1],
                            requeue[2],
                        )
                    except Exception:
                        logger.exception("Failed to schedule delayed triage retry; preserving task in queue")
                        await fix_await(redis.lpush(requeue[0], requeue[1]))
                else:
                    await fix_await(redis.lpush(requeue[0], requeue[1]))

        async def _process_triage_locked(task, input) -> tuple[str, str] | tuple[str, str, int] | None:
            user_triggered = task.user_triggered
            triage_only_requested = task.triage_only
            trigger_note = ""
            if user_triggered:
                trigger_note = (
                    " (user-triggered via ymir_todo_triage)"
                    if triage_only_requested
                    else " (user-triggered via ymir_todo)"
                )
            logger.info(
                f"Processing triage for JIRA issue: {input.issue}, attempt: {task.attempts + 1}{trigger_note}"
            )
            if task.attempts == 0:
                if user_triggered:
                    sentry_sdk.metrics.count(
                        "ymir_todo.processed",
                        1,
                        attributes={"issue": input.issue, "triage_only": triage_only_requested},
                    )
                else:
                    sentry_sdk.metrics.count("ymir.autoprocessed", 1)

            # User-triggered runs will receive an acknowledgement comment,
            # but only after we successfully write the in-progress label to
            # avoid duplicate comments if the label write later fails.
            # post_user_ack_once persists ack_posted in task.metadata so that
            # retries do not re-post the ack after it has already been
            # delivered.

            current_labels, current_status = await tasks.get_jira_issue_metadata(input.issue)
            terminal_ymir_labels = _terminal_ymir_labels(current_labels)
            if (
                terminal_ymir_labels
                and JiraLabels.RETRY_NEEDED.value not in current_labels
                and JiraLabels.TRIAGE_IN_PROGRESS.value not in current_labels
                and not user_triggered
            ):
                logger.info(
                    f"Skipping duplicate triage for {input.issue} — "
                    f"already has labels: {terminal_ymir_labels}"
                )
                return None

            if current_status in (IssueStatus.CLOSED.value, IssueStatus.DONE.value):
                logger.info(f"Skipping triage for {input.issue} — issue is already {current_status}")
                if user_triggered:
                    await tasks.set_jira_labels(
                        jira_issue=input.issue,
                        labels_to_remove=[JiraLabels.TODO.value, JiraLabels.TODO_TRIAGE.value],
                        dry_run=dry_run,
                        user_triggered=True,
                    )
                    await tasks.post_user_ack_once(
                        task,
                        input.issue,
                        "triage",
                        f"Issue is already **{current_status}** — skipping processing.",
                        user_triggered=True,
                        dry_run=dry_run,
                    )
                return None

            async def retry(
                task,
                error: ErrorData,
                comment_text=None,
                input=input,
                user_triggered=user_triggered,
            ) -> tuple[str, str] | None:
                """Handle a failed task by re-queuing or finalizing.

                Returns ``(queue, payload)`` when the task should be
                re-queued.  The caller must push the payload **after**
                releasing the issue lock to avoid a race where another
                worker picks up the task while the lock is still held.
                """
                task.attempts += 1
                # Preserve priority on retries: ymir_todo tasks go back to
                # the priority queue, normal tasks to the standard one.
                # Read from `task.user_triggered` (not the closure-captured
                # variable) so we're robust to anything that might rebind
                # the local in a future refactor.
                retry_queue = RedisQueues.triage_queue(user_triggered=task.user_triggered)
                if task.attempts < max_retries:
                    logger.warning(
                        f"Task failed (attempt {task.attempts}/{max_retries}), "
                        f"re-queuing for retry: {input.issue}"
                    )
                    return (retry_queue, task.model_dump_json())
                logger.error(f"Task failed after {max_retries} attempts, moving to error list: {input.issue}")
                try:
                    await tasks.set_jira_labels(
                        jira_issue=input.issue,
                        labels_to_add=[JiraLabels.TRIAGE_ERRORED.value],
                        labels_to_remove=[
                            JiraLabels.TRIAGE_IN_PROGRESS.value,
                            JiraLabels.MANUAL_BRANCH_NEEDED.value,
                        ],
                        dry_run=dry_run,
                        user_triggered=user_triggered,
                    )
                except Exception as label_error:
                    logger.warning(f"Failed to set error labels on {input.issue}: {label_error}")
                if comment_text and not dry_run:
                    try:
                        async with mcp_tools(
                            os.environ["MCP_GATEWAY_URL"],
                            call_meta={"jira_issue": input.issue},
                        ) as gateway_tools:
                            await tasks.post_terminal_error_comment(
                                jira_issue=input.issue,
                                agent_type="Triage",
                                comment_text=comment_text,
                                available_tools=gateway_tools,
                            )
                    except Exception as comment_error:
                        logger.warning(
                            "Failed to post final triage failure comment for %s: %s",
                            input.issue,
                            comment_error,
                        )
                error_id = await fix_await(redis.incr(RedisQueues.ERROR_ID_COUNTER.value))
                entry = ErrorListEntry(error_id=error_id, queue=retry_queue, task=task, error=error)
                await fix_await(redis.lpush(RedisQueues.ERROR_LIST.value, entry.model_dump_json()))
                return None

            # ymir_triage_in_progress is the dedup anchor for the next fetcher
            # sweep. If we cannot write it, we must not proceed — otherwise the
            # fetcher will re-enqueue this issue and a second triage will run in
            # parallel. Re-queue the task as-is (task.attempts tracks triage
            # retries, not Jira-write retries — set_jira_labels already retries
            # the write internally) and skip processing this iteration.
            try:
                # Keep the waiting marker so sibling completion can release
                # this primary while it is being re-triaged. Clean other old
                # ymir_* labels and establish the in-progress anchor.
                # The triage-only marker is persisted intent: keep it for
                # triage-only runs and automatic re-entries. An explicit
                # ymir_todo run (user-triggered, not triage-only) drops it,
                # both here and in the fetcher's label flip.
                preserve_triage_only = not user_triggered or triage_only_requested
                labels_to_remove = [
                    label
                    for label in current_labels
                    if label.startswith("ymir_")
                    and label
                    not in (JiraLabels.TRIAGE_IN_PROGRESS.value, JiraLabels.WAITING_FOR_SIBLINGS.value)
                    and not (preserve_triage_only and label == JiraLabels.TRIAGE_ONLY.value)
                ]
                await tasks.set_jira_labels(
                    jira_issue=input.issue,
                    labels_to_add=[JiraLabels.TRIAGE_IN_PROGRESS.value],
                    labels_to_remove=labels_to_remove,
                    dry_run=dry_run,
                    user_triggered=user_triggered,
                    critical=True,
                )
                logger.info(f"Cleaned up existing labels for {input.issue}")
                # Post acknowledgement comment for user-triggered runs now that
                # the in-progress label write succeeded. This prevents duplicate
                # comments if the critical label write were to fail.
                await tasks.post_user_ack_once(
                    task=task,
                    jira_issue=input.issue,
                    agent_type="Triage",
                    comment_text=(
                        "Ymir picked up your request and started processing. "
                        "Results will be posted here when triage completes."
                    ),
                    user_triggered=user_triggered,
                    dry_run=dry_run,
                )
            except Exception as e:
                # Route through retry() so a permanently failing issue (deleted
                # ticket, per-issue permission error) is bounded by max_retries
                # instead of looping forever and blocking the queue. On
                # exhaustion the task lands in ERROR_LIST; the best-effort
                # ymir_triage_errored label write may also fail if Jira itself
                # is down — that's accepted (ERROR_LIST is the durable record).
                logger.error(
                    f"Could not set {JiraLabels.TRIAGE_IN_PROGRESS.value} on "
                    f"{input.issue} after retries: {e}; re-queuing to avoid duplicate triage."
                )
                error_msg = f"Failed to set in-progress label: {e}"
                requeue = await retry(task, ErrorData(details=error_msg, jira_issue=input.issue))
                if requeue is None:
                    return None
                # Critical-write retries already burned ~7s. Delay the next
                # attempt in Redis after releasing the issue lock, leaving the
                # worker free to process unrelated tickets during the outage.
                return (requeue[0], requeue[1], 60)

            try:
                logger.info(f"Starting triage processing for {input.issue}")
                with span_processor.start_transaction(input.issue, workflow="TriageWorkflow"):
                    state = await run_workflow(
                        input.issue,
                        dry_run,
                        create_triage_agent,
                        auto_chain=auto_chain,
                        force_cve_triage=input.force_cve_triage,
                        user_triggered=user_triggered,
                        triage_only_requested=triage_only_requested,
                    )
                    output = state.triage_result
                    logger.info(
                        f"Triage processing completed for {input.issue}, "
                        f"resolution: {output.resolution.value}"
                    )
                    if state.cve_eligibility_result:
                        logger.info(f"CVE eligibility result: {state.cve_eligibility_result}")
                    if state.target_branch:
                        logger.info(f"Target branch: {state.target_branch}")

            except Exception as e:
                error = "".join(traceback.format_exception(e))
                logger.error(f"Exception during triage processing for {input.issue}: {error}")
                reason = e.explain() if isinstance(e, FrameworkError) else e
                requeue = await retry(
                    task,
                    ErrorData(details=error, jira_issue=input.issue),
                    comment_text=f"Agent failed to perform triage: {reason}",
                )
                cause = e
                seen = set()
                while cause is not None and id(cause) not in seen:
                    seen.add(id(cause))
                    if isinstance(cause, TransientInfrastructureError):
                        if requeue is not None:
                            return requeue[0], requeue[1], 60 * task.attempts
                        break
                    cause = cause.__cause__
                return requeue
            else:
                logger.info(f"Triage resolved as {output.resolution.value} for {input.issue}")

                is_sibling = state.is_rebase_sibling
                hold_for_manual_branch_creation = state.hold_for_manual_branch_creation

                if output.resolution in POSTPONED_RESOLUTIONS:
                    await label_postponed_issues(
                        jira_issue=input.issue, output=output, dry_run=dry_run, user_triggered=user_triggered
                    )
                else:
                    resolution_label = _resolution_label(output.resolution, state.triage_only)
                    if (
                        resolution_label
                        and output.resolution != Resolution.ERROR
                        and not hold_for_manual_branch_creation
                    ):
                        # Terminal resolution label is the dedup anchor that replaces
                        # ymir_triage_in_progress — must be written unconditionally so
                        # the next fetcher sweep skips this issue.
                        # Exception: skip terminal label if waiting for siblings (will be set on re-triage)
                        # Also remove ymir_rebase_sibling if present (sibling finished triaging)
                        labels_to_remove = [JiraLabels.TRIAGE_IN_PROGRESS.value]
                        labels_to_add = []

                        if is_sibling:
                            labels_to_remove.append(JiraLabels.REBASE_SIBLING.value)
                            logger.info(
                                f"{input.issue} is a sibling, will check if primary is ready to queue"
                            )

                        # A full run waiting for siblings is re-triaged when they
                        # finish, so its terminal label is added then. A triage-only
                        # run ends the wait here instead of leaving it dangling.
                        waiting_for_siblings = state.rebase_waiting_for_siblings or (
                            JiraLabels.WAITING_FOR_SIBLINGS.value in current_labels
                            and not state.waiting_marker_cleared
                        )
                        if _should_defer_terminal_label(
                            output.resolution, state.triage_only, waiting_for_siblings
                        ):
                            logger.info(
                                f"{input.issue} is waiting for siblings, skipping terminal label "
                                "(will be added on re-triage after siblings finish)"
                            )
                        else:
                            labels_to_add.append(resolution_label.value)
                            labels_to_remove.append(JiraLabels.WAITING_FOR_SIBLINGS.value)

                        await tasks.set_jira_labels(
                            jira_issue=input.issue,
                            labels_to_add=labels_to_add,
                            labels_to_remove=labels_to_remove,
                            dry_run=dry_run,
                            user_triggered=user_triggered,
                            critical=True,  # Terminal label is dedup anchor; must succeed
                        )

                        # Update current_labels to reflect the changes we just made
                        if is_sibling and JiraLabels.REBASE_SIBLING.value in current_labels:
                            current_labels.remove(JiraLabels.REBASE_SIBLING.value)
                    if output.resolution == Resolution.REBUILD and not hold_for_manual_branch_creation:
                        for consolidated in output.data.consolidated_issues:
                            try:
                                await tasks.set_jira_labels(
                                    jira_issue=consolidated.issue_key,
                                    labels_to_add=[JiraLabels.TRIAGED_REBUILD.value],
                                    labels_to_remove=[
                                        JiraLabels.TRIAGE_IN_PROGRESS.value,
                                        JiraLabels.REBUILT.value,
                                        JiraLabels.MANUAL_BRANCH_NEEDED.value,
                                    ],
                                    dry_run=dry_run,
                                    user_triggered=user_triggered,
                                )
                            except Exception as e:
                                logger.warning(
                                    f"Failed to set labels on consolidated issue "
                                    f"{consolidated.issue_key}: {e}"
                                )
                    elif output.resolution == Resolution.REBASE and not hold_for_manual_branch_creation:
                        # Label and link consolidated siblings so they skip re-triage
                        for consolidated in output.data.consolidated_issues:
                            try:
                                await tasks.set_jira_labels(
                                    jira_issue=consolidated.issue_key,
                                    labels_to_add=[JiraLabels.TRIAGED_REBASE.value],
                                    labels_to_remove=[
                                        JiraLabels.TRIAGE_IN_PROGRESS.value,
                                        JiraLabels.REBASED.value,
                                        JiraLabels.MANUAL_BRANCH_NEEDED.value,
                                    ],
                                    dry_run=dry_run,
                                    user_triggered=user_triggered,
                                )
                                logger.info(
                                    f"Labeled consolidated sibling {consolidated.issue_key} "
                                    f"for group rebase with {input.issue}"
                                )
                            except Exception as e:
                                logger.warning(
                                    f"Failed to set labels on consolidated issue "
                                    f"{consolidated.issue_key}: {e}"
                                )
                        # Post consolidation link comments after all labels are set
                        if not dry_run and output.data.consolidated_issues:
                            try:
                                async with mcp_tools(os.environ["MCP_GATEWAY_URL"]) as gateway_tools:
                                    for consolidated in output.data.consolidated_issues:
                                        await tasks.comment_in_jira(
                                            jira_issue=consolidated.issue_key,
                                            agent_type="Triage",
                                            comment_text=(
                                                f"Consolidated for rebase with {input.issue}. "
                                                f"See {input.issue} for rebase status and results."
                                            ),
                                            available_tools=gateway_tools,
                                            user_triggered=user_triggered,
                                        )
                                    logger.info(
                                        f"Linked {len(output.data.consolidated_issues)} "
                                        f"consolidated siblings to primary issue {input.issue}"
                                    )
                            except Exception as e:
                                logger.warning(f"Failed to post consolidation link comments: {e}")

                # If this was a sibling issue, check if primary is ready to be queued
                if is_sibling:
                    logger.info(f"Sibling {input.issue} finished triaging, checking if primary is ready")
                    try:
                        async with mcp_tools(os.environ["MCP_GATEWAY_URL"]) as gateway_tools:
                            await check_and_queue_primary_if_ready(
                                sibling_issue=input.issue,
                                available_tools=gateway_tools,
                                dry_run=dry_run,
                                user_triggered=user_triggered,
                            )
                    except Exception as e:
                        logger.warning(f"Failed to check/queue primary for sibling {input.issue}: {e}")

                # Dispatch to downstream queues
                if output.resolution == Resolution.ERROR:
                    # `data` is a plain union independent of `resolution` — nothing
                    # guarantees the model actually returned ErrorData here. Fall
                    # back to a synthesized ErrorData rather than let a mismatched
                    # type blow up ErrorListEntry validation inside retry() and
                    # lose the task without persisting it to error_list.
                    error_data = (
                        output.data
                        if isinstance(output.data, ErrorData)
                        else ErrorData(
                            details=(
                                f"Triage returned resolution=error with unexpected data type "
                                f"{type(output.data).__name__}: {output.data!r}"
                            ),
                            jira_issue=input.issue,
                        )
                    )
                    return await retry(
                        task,
                        error_data,
                        comment_text=f"Agent failed to perform triage: {error_data.details}",
                    )
                if output.resolution in POSTPONED_RESOLUTIONS:
                    await fix_await(
                        redis.lpush(
                            RedisQueues.POSTPONED_LIST.value,
                            output.data.model_dump_json(),
                        )
                    )
                    logger.info(f"Pushed {input.issue} to {RedisQueues.POSTPONED_LIST.value}")
                elif output.resolution in (
                    Resolution.REBASE,
                    Resolution.BACKPORT,
                    Resolution.REBUILD,
                    Resolution.CLARIFICATION_NEEDED,
                    Resolution.OPEN_ENDED_ANALYSIS,
                ):
                    if auto_chain and not state.triage_only:
                        if output.resolution == Resolution.OPEN_ENDED_ANALYSIS:
                            queue = RedisQueues.OPEN_ENDED_ANALYSIS_LIST.value
                            downstream_payload = output.data.model_dump_json()
                        elif output.resolution == Resolution.CLARIFICATION_NEEDED:
                            # Clarification does not require a target branch.
                            task = Task(metadata=state.model_dump(), user_triggered=user_triggered)
                            queue = RedisQueues.CLARIFICATION_NEEDED_QUEUE.value
                            downstream_payload = task.model_dump_json()
                        elif not state.target_branch:
                            logger.info(f"No target branch for {input.issue} — skipping downstream dispatch")
                            queue = None
                        else:
                            task = Task(metadata=state.model_dump(), user_triggered=user_triggered)
                            downstream_payload = task.model_dump_json()
                            if hold_for_manual_branch_creation:
                                logger.info(
                                    "Skipping downstream dispatch for %s until branch %s is created manually",
                                    input.issue,
                                    state.target_branch,
                                )
                                queue = None
                            elif output.resolution == Resolution.REBASE:
                                # Skip queueing if this is a sibling (will be consolidated with primary)
                                if is_sibling:
                                    logger.info(
                                        f"Issue {input.issue} is a sibling, skipping rebase queue "
                                        "(will be consolidated with primary)"
                                    )
                                    queue = None
                                # Skip queueing if issue is waiting for siblings to finish triaging.
                                # Check both state flag (set mid-workflow) and
                                # Jira label (persisted across restarts).
                                elif state.rebase_waiting_for_siblings or (
                                    JiraLabels.WAITING_FOR_SIBLINGS.value in current_labels
                                    and not state.waiting_marker_cleared
                                ):
                                    logger.info(
                                        f"Issue {input.issue} is waiting for siblings to finish triaging, "
                                        "skipping rebase queue (will be queued when siblings are done)"
                                    )
                                    queue = None
                                else:
                                    queue = RedisQueues.get_rebase_queue_for_branch(
                                        state.target_branch, task.user_triggered
                                    )
                            elif output.resolution == Resolution.BACKPORT:
                                queue = RedisQueues.get_backport_queue_for_branch(
                                    state.target_branch, task.user_triggered
                                )
                            else:
                                queue = RedisQueues.get_rebuild_queue_for_branch(
                                    state.target_branch, task.user_triggered
                                )
                        if queue is not None:
                            await fix_await(redis.lpush(queue, downstream_payload))
                            logger.info(f"Pushed {input.issue} to {queue}")
                    else:
                        if state.triage_only:
                            logger.info(
                                "Triage-only mode for %s — skipping downstream queue "
                                "(add ymir_todo to run the fix pipeline)",
                                input.issue,
                            )
                        else:
                            logger.info(f"AUTO_CHAIN disabled, skipping downstream queue for {input.issue}")

                if output.resolution in _REPRODUCER_ELIGIBLE_RESOLUTIONS:
                    _modular_component = detect_modular_issue(
                        jira_summary=state.jira_summary,
                        raw_downstream_component=state.raw_downstream_component,
                        downstream_component=state.downstream_component,
                    )
                    if _modular_component:
                        logger.info("Modular issue %s — skipping reproducer queue", input.issue)
                    elif enqueue_reproducer:
                        async with mcp_tools(os.environ["MCP_GATEWAY_URL"]) as gateway_tools:
                            await _enqueue_reproducer(redis, state, user_triggered, gateway_tools)
                    else:
                        logger.info(
                            "TRIAGE_ENQUEUE_REPRODUCER disabled, skipping reproducer queue for %s",
                            input.issue,
                        )

                if output.resolution != Resolution.ERROR:
                    await clear_resolved_errors(
                        redis, input.issue, RedisQueues.triage_queue(), dry_run=dry_run
                    )

        def target_queue_for_delayed_payload(payload: str) -> str:
            try:
                task = Task.model_validate_json(payload)
            except (ValidationError, ValueError):
                logger.warning("Invalid delayed triage payload; sending it to the normal queue")
                return RedisQueues.triage_queue()
            return RedisQueues.triage_queue(user_triggered=task.user_triggered)

        async def poll_triage():
            await promote_due_tasks(
                redis, RedisQueues.triage_delayed_queue(), target_queue_for_delayed_payload
            )
            return await fix_await(
                redis.brpop(
                    [RedisQueues.triage_queue(user_triggered=True), RedisQueues.triage_queue()], timeout=5
                )
            )

        shutdown_event = asyncio.Event()
        install_shutdown_handler(asyncio.get_running_loop(), shutdown_event)
        await run_task_loop(
            redis,
            [RedisQueues.triage_queue(user_triggered=True), RedisQueues.triage_queue()],
            process_task,
            max_concurrent=max_concurrent_tasks,
            shutdown_event=shutdown_event,
            poll_fn=poll_triage,
            # poll_triage already blocks for up to 5s in BRPOP; sleeping again
            # would delay newly pushed tasks (including ymir_todo priority
            # tasks) by up to another poll timeout while idle.
            idle_sleep=0,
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
