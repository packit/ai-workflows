"""Dependency sweep strategy.

Checks whether the dependency's fixed build is present in the Y-stream
buildroot. Uses the shared Jira client for blocker lookup and
``check_build_in_buildroot()`` for buildroot verification.

Handles issues tagged ``ymir_postponed_dependency``, which are set when
the rebuild triage agent finds that a dependency's fixed build has not
yet landed in the target buildroot.
"""

import re

import aiohttp
import sentry_sdk

from ymir.common.base_utils import fix_await
from ymir.common.brew import (
    PermanentValidationError,
    check_build_in_buildroot,
    resolve_brew_build,
)
from ymir.common.config import load_rhel_config
from ymir.common.constants import JiraLabels
from ymir.common.jira_api import get_issue
from ymir.common.models import FullIssue, Issue, IssueStatus
from ymir.common.version_utils import normalize_fix_version, parse_rhel_version
from ymir.sweep.base import SweepResult, SweepStrategy
from ymir.sweep.comment_parser import CommentData

JIRA_KEY_RE = re.compile(r"^[A-Z]+-\d+$")
# Matches "to land in c9s buildroot" or "to land in rhel-9.8.0 buildroot"
_BRANCH_FROM_SUMMARY_RE = re.compile(r"to land in (\S+) buildroot")
# Matches the dependency component triage recorded in the postponement
# summary: "waiting for golang (tracked in RHEL-1)" or
# "waiting for golang (golang-1.21.0-1.el9)".
_COMPONENT_FROM_SUMMARY_RE = re.compile(r"waiting for ([^\s(]+) \(")


def branch_from_fix_versions(fix_versions: list[str]) -> str | None:
    """Derive a CentOS Stream dist-git branch from an issue's fix_versions.

    Parses the first recognisable RHEL version string (e.g. ``rhel-9.6.0``)
    and maps it to the corresponding CS branch (e.g. ``c9s``).
    """
    for fv in fix_versions:
        parsed = parse_rhel_version(fv)
        if parsed:
            major, _, _ = parsed
            return f"c{major}s"
    return None


def _resolve_target_branch(comment_data: CommentData, fix_versions: list[str]) -> str | None:
    """Return the target branch for the buildroot check.

    Tries to extract the branch from the ``*Summary*:`` line of the Ymir
    comment (format: ``"...to land in <branch> buildroot"``), then falls
    back to deriving it from the issue's fix_versions.
    """
    if comment_data.summary:
        m = _BRANCH_FROM_SUMMARY_RE.search(comment_data.summary)
        if m:
            return m.group(1)
    return branch_from_fix_versions(fix_versions)


def _resolve_dep_component(comment_data: CommentData, blocker: Issue) -> str | None:
    """Return the dependency component for the buildroot check.

    Triage records the component it actually selected in the postponement
    summary ("waiting for <component> (..."), which is authoritative: the
    blocker's first Jira component can be missing (components are optional)
    or name something other than the package the rebuild depends on, and
    the sweep would then check the wrong buildroot forever. Comments written
    before the summary carried the component fall back to the blocker's
    first component, the only source they ever had.
    """
    if comment_data.summary:
        m = _COMPONENT_FROM_SUMMARY_RE.search(comment_data.summary)
        if m:
            return m.group(1)
    return blocker.components[0] if blocker.components else None


class DependencySweep(SweepStrategy):
    """Checks whether the dependency's fixed build is present in the buildroot.

    For each issue the strategy:

    1. Reads the blocker Jira issue key from the comment's ``*Blockers*:``
       line (or the first ``*Waiting for*:`` entry).
    2. Fetches the blocker issue via the shared Jira client and reads
       its ``fixed_in_build`` field.
    3. If ``fixed_in_build`` is absent → still blocked, unless the blocker
       finished in either terminal status (``Done`` or ``Closed``) without a
       fix, which re-triages the issue (the wait can never be lifted by the
       dependency).
    4. Derives ``target_branch`` from the comment summary or issue's
       ``fix_versions`` field.
    5. Reads ``dep_component`` from the postponement summary (the component
       triage selected), falling back to the blocker's ``components`` list.
    6. Calls ``check_build_in_buildroot()`` to verify availability.
    7. If the build is present → unblocks the issue.
    """

    name = "dependency"
    label = JiraLabels.YMIR_POSTPONED_DEPENDENCY

    async def is_unblocked(self, issue: FullIssue, comment_data: CommentData) -> SweepResult:

        # Resolve blocker key from comment (prefer explicit Blockers line;
        # fall back to first pending issue entry).
        blocker_key = comment_data.blocker_references[0] if comment_data.blocker_references else None
        if not blocker_key and comment_data.pending_issues:
            blocker_key = comment_data.pending_issues[0]

        if not blocker_key or not JIRA_KEY_RE.match(blocker_key):
            return SweepResult(
                issue_key=issue.key,
                action="error",
                detail=f"No valid Jira blocker key found in comment for {issue.key}",
            )

        try:
            blocker = await fix_await(get_issue(blocker_key))
        except (aiohttp.ClientError, TimeoutError) as exc:
            sentry_sdk.capture_exception(exc)
            return SweepResult(
                issue_key=issue.key,
                action="error",
                detail=f"Failed to fetch blocker {blocker_key}: {exc}",
            )

        if not blocker.fixed_in_build:
            if blocker.status in (IssueStatus.CLOSED, IssueStatus.DONE):
                # The blocker finished without ever getting a fix — the
                # dependency fix was dropped (rejected, won't do or
                # obsolete) in either terminal status. The wait can no
                # longer end by itself, so hand the ticket back for a
                # fresh decision instead of sweeping it forever.
                return SweepResult(
                    issue_key=issue.key,
                    action="unblocked",
                    detail=(
                        f"Blocker {blocker_key} was closed without a fix "
                        f"({blocker.status.value}, no Fixed in Build); the postponement can "
                        "no longer be lifted by the dependency. Re-triaging."
                    ),
                )
            return SweepResult(
                issue_key=issue.key,
                action="still_blocked",
                detail=f"{blocker_key} has no Fixed in Build yet",
            )

        dep_component = _resolve_dep_component(comment_data, blocker)
        if not dep_component:
            return SweepResult(
                issue_key=issue.key,
                action="error",
                detail=(
                    f"Cannot determine the dependency component for {issue.key}: not in the "
                    f"postponement summary and blocker {blocker_key} has no components"
                ),
            )

        target_branch = _resolve_target_branch(comment_data, issue.fix_versions)
        if not target_branch:
            return SweepResult(
                issue_key=issue.key,
                action="error",
                detail=f"Cannot determine target branch for {issue.key} (fix_versions={issue.fix_versions})",
            )

        # An issue can only carry ymir_postponed_dependency if it had a
        # non-empty Fix Version at triage time (that field is the source of
        # the branch mapping; an empty one aborts postponement upstream).
        # However, if the field was cleared after triage: the Z-stream
        # determination (fix_version.endswith(".z")) is lost, so the buildroot
        # check would silently query only one buildroot.
        if not issue.fix_versions:
            return SweepResult(
                issue_key=issue.key,
                action="error",
                detail=(
                    f"Cannot determine stream for {issue.key}: Fix Version is missing "
                    f"(required to select the Z-stream buildroot)"
                ),
            )

        raw_fix_version = issue.fix_versions[0]
        rhel_config = await load_rhel_config()
        fix_version = normalize_fix_version(raw_fix_version, rhel_config)

        try:
            fixed_build = await resolve_brew_build(blocker.fixed_in_build)
            if fixed_build is None:
                return SweepResult(
                    issue_key=issue.key,
                    action="error",
                    detail=(
                        f"Buildroot check failed for {dep_component} "
                        f"({blocker.fixed_in_build}): build was not found in Brew"
                    ),
                )
            in_buildroot = await check_build_in_buildroot(
                target_branch,
                dep_component,
                fixed_build.nevr,
                fix_version=fix_version,
            )
        except Exception as exc:
            # Permanent validation/data errors (bad NVR, bad Brew metadata,
            # component mismatch) recur every sweep until the Jira data is
            # fixed, so they are data bugs rather than infrastructure alerts.
            if not isinstance(exc, PermanentValidationError):
                sentry_sdk.capture_exception(exc)
            return SweepResult(
                issue_key=issue.key,
                action="error",
                detail=(f"Buildroot check failed for {dep_component} ({blocker.fixed_in_build}): {exc}"),
            )

        if in_buildroot:
            return SweepResult(
                issue_key=issue.key,
                action="unblocked",
                detail=(
                    f"Dependency {blocker_key} now has Fixed in Build "
                    f"({blocker.fixed_in_build}), confirmed present in "
                    f"{target_branch} buildroot. Re-triaging."
                ),
            )

        return SweepResult(
            issue_key=issue.key,
            action="still_blocked",
            detail=(f"{blocker.fixed_in_build} not yet in {target_branch} buildroot"),
        )
