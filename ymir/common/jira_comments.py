"""Verify maintainer answers to Ymir clarification comments.

Shared deterministic helpers used by the agents' workflows: given the Jira
comment thread of an issue, decide whether a clarification question was
already asked by Ymir and answered by a verified Red Hat employee.

The comment fetching itself stays with the caller (e.g. the gateway's
``get_jira_details`` tool, which honors ``MOCK_JIRA``) so mock/dry-run
workflows keep working; these helpers only interpret the comment list.
"""

import logging
import os

from ymir.common.constants import YMIR_COMMENT_MARKER
from ymir.common.jira_api import is_rh_employee
from ymir.common.models import Resolution
from ymir.common.utils import extract_text_from_adf

logger = logging.getLogger(__name__)

# The invariant prefix shared by every agent's Jira comment marker
# ("Output from Ymir $AGENT_TYPE Agent" -> "Output from Ymir "), used to
# tell Ymir comments apart from human comments without relying on author
# metadata alone (which Jira may hide depending on permissions).
YMIR_COMMENT_MARKER_PREFIX = YMIR_COMMENT_MARKER.template.split("$", 1)[0]


def ymir_bot_emails() -> frozenset[str]:
    """Emails of the Ymir bot accounts that post comments on our behalf."""
    return frozenset(
        email.strip().lower()
        for email in (os.getenv("JIRA_EMAIL"), *os.getenv("JIRA_TRUSTED_COMMENTER_EMAILS", "").split(","))
        if email and email.strip()
    )


def _is_ymir_bot_author(comment: dict) -> bool:
    author_email = (comment.get("author") or {}).get("emailAddress")
    return bool(author_email and author_email.strip().lower() in ymir_bot_emails())


def is_ymir_comment(comment: dict) -> bool:
    """Whether a Jira comment (REST v3 shape) looks like a Ymir comment.

    Detected by the shared comment marker in the body, or — when Jira exposes
    it — by the author email matching a configured bot account. Anyone can
    copy the marker, so use :func:`is_trusted_ymir_comment` when the comment
    must really come from Ymir.
    """
    body = extract_text_from_adf(comment.get("body", ""))
    return YMIR_COMMENT_MARKER_PREFIX in body or _is_ymir_bot_author(comment)


def is_trusted_ymir_comment(comment: dict) -> bool:
    """Whether a Jira comment carries the Ymir marker and was posted by a Ymir bot account.

    Fails closed when Jira hides the author email.
    """
    body = extract_text_from_adf(comment.get("body", ""))
    return YMIR_COMMENT_MARKER_PREFIX in body and _is_ymir_bot_author(comment)


async def _is_verified_maintainer_answer(answer: dict) -> bool:
    """Whether a comment was written by a human verified as a Red Hat employee."""
    answer_id = answer.get("id")
    if is_ymir_comment(answer):
        logger.warning("Comment %s referenced as a maintainer answer is a Ymir comment", answer_id)
        return False
    account_id = (answer.get("author") or {}).get("accountId")
    if not account_id:
        logger.warning(
            "Comment %s referenced as a maintainer answer has no author account id; "
            "cannot verify Red Hat Employee status",
            answer_id,
        )
        return False
    if not await is_rh_employee(account_id):
        logger.warning(
            "Author of comment %s referenced as a maintainer answer is not verified as a Red Hat employee",
            answer_id,
        )
        return False
    return True


def _is_same_clarification(comment: dict, reason: str | None, findings: str | None) -> bool:
    """Whether a comment is a Ymir clarification asking the same question.

    The question is matched by the typed verification ``reason`` or by a
    distinctive prefix of the ``findings`` text.
    """
    if not is_trusted_ymir_comment(comment):
        return False
    body = extract_text_from_adf(comment.get("body", ""))
    if Resolution.CLARIFICATION_NEEDED.value not in body:
        return False
    if reason is not None and reason in body:
        return True
    findings_prefix = findings.strip()[:80] if findings else ""
    return bool(findings_prefix) and findings_prefix in body


async def same_question_already_answered(
    comments: list[dict],
    answer_comment_id: str | None,
    *,
    reason: str | None = None,
    findings: str | None = None,
) -> bool:
    """Whether the verification's clarification question was already asked and answered.

    The deterministic verifications re-run on every triage, with the Jira
    data the maintainer may have corrected. When a verification falls back
    to the same clarification question a verified maintainer already
    answered, re-asking it would loop forever: the model read the answer and
    based its resolution on it, so the model's result stands.

    Which answer belongs to which question is left to the model that
    references it. Here we only check, deterministically, that:

    - the referenced answer exists and was written by a verified Red Hat
      employee (not by Ymir);
    - the same question was asked by Ymir *before* that answer. ``comments``
      is in Jira's order, oldest first, so only the comments preceding the
      answer are searched. Later duplicates of the question do not matter.

    Fail closed: nothing is suppressed unless both hold.
    """
    if not answer_comment_id:
        return False

    # Locate the answer: its position splits the thread into before/after.
    answer_index = next(
        (index for index, comment in enumerate(comments) if str(comment.get("id")) == str(answer_comment_id)),
        None,
    )
    if answer_index is None:
        logger.warning("Comment %s referenced as a maintainer answer was not found", answer_comment_id)
        return False

    if not await _is_verified_maintainer_answer(comments[answer_index]):
        return False

    comments_before_answer = comments[:answer_index]
    if any(_is_same_clarification(comment, reason, findings) for comment in comments_before_answer):
        return True

    logger.info("No matching clarification precedes comment %s; asking the question", answer_comment_id)
    return False
