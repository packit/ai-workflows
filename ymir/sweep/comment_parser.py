"""Parse blocker references from Ymir triage comments on Jira issues.

Extracts structured postponement data (blocker reference, pending issues)
from the machine-readable fields that the triage agent writes into Jira
comments via ``format_for_comment()``.

The postponement *reason* is not read from the comment: sweeps select
issues by their ``ymir_postponed_*`` label (see ``SweepStrategy``), so the
label — not a comment field — is the authoritative category signal.
"""

import os
import re
from dataclasses import dataclass

from ymir.common.constants import YMIR_COMMENT_MARKER
from ymir.common.models import FullIssue

# Derived from the shared marker template
_YMIR_TRIAGE_AGENT_COMMENT_MARKER = YMIR_COMMENT_MARKER.substitute(AGENT_TYPE="Triage")

_BLOCKER_RE = re.compile(r"^\*Blockers?\*:\s*(.+)$", re.MULTILINE)
_PENDING_ISSUE_RE = re.compile(r"^\* ([A-Z]+-\d+)$", re.MULTILINE)
_SUMMARY_RE = re.compile(r"^\*Summary\*:\s*(.+)$", re.MULTILINE)


@dataclass
class CommentData:
    """Structured data extracted from a Ymir triage comment."""

    blocker_references: list[str] | None
    pending_issues: list[str]
    summary: str | None
    comment_id: str


def resolved_blocker_key(
    blocker_references: list[str] | None, pending_issues: list[str] | None
) -> str | None:
    """Return the blocker key a sweep resolves from freshly-published fields.

    Faithful to the round-trip the published comment goes through (see
    ``parse_ymir_comment``): blocker references are rendered on one
    ``*Blockers*`` line and re-split with surrounding whitespace stripped,
    and the FIRST one is what the sweep acts on — even malformed (it then
    reports an error instead of looking further). Pending issues are
    rendered as bullet lines, and only entries that form an exact Jira key
    survive the bullet regex — padded or malformed entries never reach a
    sweep, so they must never decide the guard here either.

    Blank blocker entries parse out of comma-split Blockers lines that start
    with (or contain only) separators, e.g. ``*Blockers*: ,RHEL-123``. The
    pre-sweep fallback treated them as absent (a falsy key fell through to
    the pending issues), so they must never decide here either: the first
    NONEMPTY stripped entry wins; a nonempty malformed one still does (the
    sweep then reports an error instead of looking further).

    Used by the sweeps (whose inputs come from ``parse_ymir_comment``) and
    by the triage agent's dropped-dependency-fix guard (whose inputs are the
    raw model fields), so both sides always resolve the same tracker.
    """
    for entry in blocker_references or []:
        if entry.strip():
            return entry.strip()
    for entry in pending_issues or []:
        if _PENDING_ISSUE_RE.fullmatch(f"* {entry}"):
            return entry
    return None


def parse_ymir_comment(issue: FullIssue) -> CommentData | None:
    """Extract blocker reference from the latest Ymir comment on an issue.

    Searches the issue's comments (``JiraComment`` objects with ``.body``,
    ``.id``, ``.authorName``, ``.created`` fields) in reverse chronological
    order for the latest one containing the Ymir triage marker and authored
    by ``JIRA_EMAIL`` or one of the comma-separated
    ``JIRA_TRUSTED_COMMENTER_EMAILS`` (other Ymir bot accounts).  Extracts
    structured fields via regex from the ``*Blocker*:``, ``*Waiting for*:``
    / ``*Waiting for at least one of*:``, and ``*Summary*:`` lines.

    Args:
        issue: Decoded Jira ``FullIssue`` from
            ``jira_utils.get_issue(key, full=True)``.

    Returns:
        ``CommentData`` with blocker_references, pending_issues, summary, and
        comment_id.  Returns ``None`` if no Ymir comment is found.  Fields
        that are absent from the comment are ``None``/empty; each sweep
        strategy validates the fields it needs.
    """
    jira_email = os.environ.get("JIRA_EMAIL")
    if not jira_email:
        raise OSError("JIRA_EMAIL environment variable is not set")
    trusted_emails = {
        jira_email,
        *filter(None, os.environ.get("JIRA_TRUSTED_COMMENTER_EMAILS", "").split(",")),
    }

    ymir_comment = None
    for comment in reversed(issue.comments):
        if _YMIR_TRIAGE_AGENT_COMMENT_MARKER in comment.body and comment.authorEmail in trusted_emails:
            ymir_comment = comment
            break

    if ymir_comment is None:
        return None

    body = ymir_comment.body

    blocker_match = _BLOCKER_RE.search(body)
    blocker_references = [b.strip() for b in blocker_match.group(1).split(",")] if blocker_match else None

    pending_issues = _PENDING_ISSUE_RE.findall(body)

    summary_match = _SUMMARY_RE.search(body)
    summary = summary_match.group(1).strip() if summary_match else None

    return CommentData(
        blocker_references=blocker_references,
        pending_issues=pending_issues,
        summary=summary,
        comment_id=ymir_comment.id,
    )
