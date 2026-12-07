"""PR-pending sweep strategy.

Checks whether the identified upstream pull/merge request has been merged.
Supports both GitLab MRs (via the GitLab REST API) and GitHub PRs (via the
GitHub REST API).

GitLab: uses ``ymir.common.gitlab_api.gitlab_api_get()`` with the ``gitlab_url``
parameter to support both ``gitlab.com`` and internal hosts such as
``gitlab.cee.redhat.com``.

GitHub: uses ``ymir.common.github_api.github_api_get()``. Authentication is
optional (set ``GITHUB_READONLY_TOKEN``); all upstream projects tracked by
Ymir are public. Authentication increases rate limits (5,000 req/hr vs 60
unauthenticated) but is not required for access.

Handles issues tagged ``ymir_postponed_pr_pending``.

State transitions:
  - PR/MR ``merged``  → unblock (remove label, push to triage queue)
  - PR/MR ``closed``  → transition to ``ymir_postponed_no_patch`` (the
                         fix is no longer coming via this PR/MR)
  - PR/MR ``opened``  → still blocked, no action
"""

import re
from urllib.parse import quote as urlquote

import sentry_sdk

from ymir.common.base_utils import fix_await
from ymir.common.constants import ALLOWED_GITLAB_HOSTS, JiraLabels
from ymir.common.github_api import github_api_get
from ymir.common.gitlab_api import gitlab_api_get
from ymir.common.models import FullIssue, GitlabMergeRequestState
from ymir.sweep.base import SweepResult, SweepStrategy
from ymir.sweep.comment_parser import CommentData

# Only match MR URLs on trusted GitLab hosts.  ``blocker_references`` values are
# LLM-authored and untrusted, and the extracted host is used to build an
# authenticated API call; restricting the host here (in addition to the guard
# in ``gitlab_api_get``) yields a clean "not recognisable" error rather than an
# exception for hostile URLs.  Longest host first so alternation is unambiguous.
_GITLAB_HOSTS_ALT = "|".join(re.escape(h) for h in sorted(ALLOWED_GITLAB_HOSTS, key=len, reverse=True))
_GITLAB_MR_RE = re.compile(rf"https://({_GITLAB_HOSTS_ALT})/(.+?)/-/merge_requests/(\d+)")
_GITHUB_PR_RE = re.compile(r"https://github\.com/([^/]+/[^/]+)/pull/(\d+)")


async def _fetch_gitlab_mr_state(mr_url: str, m: re.Match) -> tuple[str, str | None]:
    """Return ``(state, error_detail)`` for a GitLab MR. error_detail is None on success."""
    host, project_path, mr_iid = m.group(1), m.group(2), m.group(3)
    path = f"projects/{urlquote(project_path, safe='')}/merge_requests/{mr_iid}"
    try:
        data = await fix_await(gitlab_api_get(path, gitlab_url=f"https://{host}"))
    except Exception as exc:
        sentry_sdk.capture_exception(exc)
        return "", f"GitLab API call failed for {mr_url}: {exc}"
    return data.get("state", ""), None


async def _fetch_github_pr_state(pr_url: str, m: re.Match) -> tuple[str, str | None]:
    """Return ``(state, error_detail)`` for a GitHub PR. error_detail is None on success.

    GitHub PRs use ``state: open|closed`` plus ``merged_at`` to distinguish a
    merged close from an abandoned close.  The returned state is normalised to
    the same values ``GitlabMergeRequestState`` uses (``opened``, ``merged``,
    ``closed``) so downstream logic is identical for both platforms.
    """
    owner_repo, pr_number = m.group(1), m.group(2)
    try:
        data = await fix_await(github_api_get(f"repos/{owner_repo}/pulls/{pr_number}"))
    except Exception as exc:
        sentry_sdk.capture_exception(exc)
        return "", f"GitHub API call failed for {pr_url}: {exc}"

    gh_state = data.get("state", "")
    if gh_state == "open":
        return GitlabMergeRequestState.OPEN, None
    if gh_state == "closed":
        if data.get("merged_at"):
            return GitlabMergeRequestState.MERGED, None
        return GitlabMergeRequestState.CLOSED, None
    # Unknown state — pass through; the caller maps it to still_blocked.
    return gh_state, None


class PRPendingSweep(SweepStrategy):
    """Checks whether the upstream pull/merge request has been merged.

    For each issue the strategy:

    1. Reads the PR/MR URL from the comment's ``*Blockers*:`` line.
    2. Detects the platform from the URL (GitLab or GitHub).
    3. Fetches the PR/MR state via the appropriate REST API.
    4. Acts on the state:
       - ``merged`` → unblock
       - ``closed`` → transition to ``ymir_postponed_no_patch``
       - ``opened`` → still blocked
    """

    name = "pr_pending"
    label = JiraLabels.YMIR_POSTPONED_PR_PENDING

    async def is_unblocked(self, issue: FullIssue, comment_data: CommentData) -> SweepResult:
        issue_key = issue.key

        pr_url = comment_data.blocker_references[0] if comment_data.blocker_references else None
        if not pr_url:
            return SweepResult(
                issue_key=issue_key,
                action="error",
                detail=f"No *Blockers*: PR/MR URL found in comment for {issue_key}",
            )

        gl_match = _GITLAB_MR_RE.match(pr_url)
        gh_match = _GITHUB_PR_RE.match(pr_url)

        if gl_match:
            state, error = await _fetch_gitlab_mr_state(pr_url, gl_match)
        elif gh_match:
            state, error = await _fetch_github_pr_state(pr_url, gh_match)
        else:
            return SweepResult(
                issue_key=issue_key,
                action="error",
                detail=(
                    f"Blocker reference is not a recognisable GitLab MR or "
                    f"GitHub PR URL for {issue_key}: {pr_url!r}"
                ),
            )

        if error:
            return SweepResult(issue_key=issue_key, action="error", detail=error)

        if state == GitlabMergeRequestState.MERGED:
            return SweepResult(
                issue_key=issue_key,
                action="unblocked",
                detail=f"Upstream PR/MR {pr_url} has been merged. Re-triaging.",
            )

        if state == GitlabMergeRequestState.CLOSED:
            # PR/MR was abandoned — no fix is coming via this URL any more.
            # Transition to no_patch so the no-patch sweep re-evaluates.
            await fix_await(
                self.on_transition(
                    issue_key,
                    JiraLabels.YMIR_POSTPONED_NO_PATCH,
                    comment=(
                        f"Upstream PR/MR {pr_url} was closed without merging. "
                        "Transitioning to no-patch state for re-evaluation."
                    ),
                )
            )
            return SweepResult(
                issue_key=issue_key,
                action="transitioned",
                detail=f"PR/MR {pr_url} closed — transitioned to no_patch",
            )

        # PR/MR is still open (or in an unexpected state).
        return SweepResult(
            issue_key=issue_key,
            action="still_blocked",
            detail=f"PR/MR {pr_url} is still {state!r}",
        )
