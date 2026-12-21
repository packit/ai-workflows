import pytest
from flexmock import flexmock

from ymir.common import jira_comments
from ymir.common.jira_comments import is_ymir_comment, same_question_already_answered


YMIR_BOT_EMAIL = "ymir-bot@redhat.com"


@pytest.fixture(autouse=True)
def _ymir_bot_email(monkeypatch):
    monkeypatch.setenv("JIRA_EMAIL", YMIR_BOT_EMAIL)


async def _rh_employee(_account_id):
    return True


def _ymir_clarification(
    reason: str | None = None, extra_text: str | None = None, author_email: str = YMIR_BOT_EMAIL
) -> dict:
    body = "Output from Ymir Triage Agent: Resolution: clarification-needed"
    if reason:
        body += f" Reason: {reason}"
    if extra_text:
        body += f" {extra_text}"
    return {"id": "10000", "body": body, "author": {"emailAddress": author_email}}


def _human_reply(comment_id: str = "10001", account_id: str = "aorto") -> dict:
    return {"id": comment_id, "body": "a human answer", "author": {"accountId": account_id}}


@pytest.mark.asyncio
async def test_same_question_answered_true_for_reply_between_repeated_clarifications():
    """Replicates the RHEL go-fdo-server thread: the maintainer answered
    between two identical clarification comments (a previous buggy re-run
    re-asked after the answer). The answer must follow a matching
    clarification, but a later duplicate of the question does not matter."""

    async def _rh_employee(_account_id):
        return True

    flexmock(jira_comments).should_receive("is_rh_employee").replace_with(_rh_employee)

    comments = [
        _ymir_clarification("dependency_discovery_incomplete"),
        # "Ymir picked up your request" pickup notice: a Ymir comment that
        # is not a clarification.
        {"id": "10002", "body": "Output from Ymir Triage Agent: Ymir picked up your request."},
        # The maintainer's answer, posted BEFORE the latest clarification.
        _human_reply(
            comment_id="10001",
        ),
        {"id": "10003", "body": "Output from Ymir Triage Agent: Ymir picked up your request."},
        # The repeated clarification posted by the buggy re-run.
        _ymir_clarification("dependency_discovery_incomplete"),
    ]
    assert (
        await same_question_already_answered(
            comments, "10001", reason="dependency_discovery_incomplete"
        )
        is True
    )


@pytest.mark.asyncio
async def test_same_question_answered_true_for_matching_reason():
    async def _rh_employee(_account_id):
        return True

    flexmock(jira_comments).should_receive("is_rh_employee").replace_with(_rh_employee)

    comments = [_ymir_clarification("dependency_discovery_incomplete"), _human_reply()]
    assert (
        await same_question_already_answered(
            comments, "10001", reason="dependency_discovery_incomplete"
        )
        is True
    )


@pytest.mark.asyncio
async def test_same_question_answered_true_for_matching_findings():
    async def _rh_employee(_account_id):
        return True

    flexmock(jira_comments).should_receive("is_rh_employee").replace_with(_rh_employee)

    findings = "The already-fixed build foo-1.0-2.el9 is for package bar, not foo."
    comments = [_ymir_clarification(extra_text=findings), _human_reply()]
    assert await same_question_already_answered(comments, "10001", findings=findings) is True


@pytest.mark.asyncio
async def test_same_question_answered_false_without_reference():
    assert await same_question_already_answered([_ymir_clarification()], None) is False


@pytest.mark.asyncio
async def test_same_question_answered_false_for_new_question():
    """A verified answer to one question does not suppress a different one."""
    async def _rh_employee(_account_id):
        return True

    flexmock(jira_comments).should_receive("is_rh_employee").replace_with(_rh_employee)

    comments = [_ymir_clarification("active_builds_not_closed"), _human_reply()]
    assert (
        await same_question_already_answered(
            comments, "10001", reason="dependency_discovery_incomplete"
        )
        is False
    )


@pytest.mark.asyncio
async def test_same_question_answered_fails_closed_on_unverified_author():
    async def _rh_employee(_account_id):
        return False

    flexmock(jira_comments).should_receive("is_rh_employee").replace_with(_rh_employee)

    comments = [_ymir_clarification("dependency_discovery_incomplete"), _human_reply()]
    assert (
        await same_question_already_answered(
            comments, "10001", reason="dependency_discovery_incomplete"
        )
        is False
    )


@pytest.mark.asyncio
async def test_same_question_answered_false_when_answer_comment_missing():
    comments = [_ymir_clarification("dependency_discovery_incomplete")]
    assert (
        await same_question_already_answered(
            comments, "99999", reason="dependency_discovery_incomplete"
        )
        is False
    )


@pytest.mark.asyncio
async def test_same_question_answered_false_for_marker_copied_by_non_bot():
    """A comment copying the Ymir marker but not posted by a Ymir bot is not a prior question."""
    flexmock(jira_comments).should_receive("is_rh_employee").replace_with(_rh_employee)

    comments = [
        _ymir_clarification("dependency_discovery_incomplete", author_email="mallory@example.com"),
        _human_reply(),
    ]
    assert (
        await same_question_already_answered(comments, "10001", reason="dependency_discovery_incomplete")
        is False
    )


@pytest.mark.asyncio
async def test_same_question_answered_false_when_answer_predates_question():
    """A human comment posted before the question cannot be its answer."""
    flexmock(jira_comments).should_receive("is_rh_employee").replace_with(_rh_employee)

    comments = [_human_reply(), _ymir_clarification("dependency_discovery_incomplete")]
    assert (
        await same_question_already_answered(comments, "10001", reason="dependency_discovery_incomplete")
        is False
    )


def test_is_ymir_comment_matches_marker():
    assert is_ymir_comment({"body": "Output from Ymir Triage Agent: ..."}) is True
    assert is_ymir_comment({"body": "a human comment"}) is False


def test_is_ymir_comment_matches_bot_author_email(monkeypatch):
    monkeypatch.setenv("JIRA_EMAIL", "ymir-bot@redhat.com")
    assert (
        is_ymir_comment(
            {"body": "bot notice without marker", "author": {"emailAddress": "ymir-bot@redhat.com"}}
        )
        is True
    )
    assert (
        is_ymir_comment(
            {"body": "bot notice without marker", "author": {"emailAddress": "aorto@redhat.com"}}
        )
        is False
    )
