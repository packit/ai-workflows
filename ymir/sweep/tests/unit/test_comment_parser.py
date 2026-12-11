"""Unit tests for ymir.sweep.comment_parser."""

from datetime import datetime

import pytest

from ymir.common.constants import resolved_blocker_key
from ymir.common.models import JiraComment
from ymir.sweep.comment_parser import (
    _YMIR_TRIAGE_AGENT_COMMENT_MARKER,
    parse_ymir_comment,
)
from ymir.sweep.tests.unit.conftest import make_issue, make_ymir_comment


def test_triage_marker_matches_producer_prefix():
    """Pin the marker derived from the shared YMIR_COMMENT_MARKER template so it
    cannot drift from the prefix the triage agent writes."""
    assert _YMIR_TRIAGE_AGENT_COMMENT_MARKER == "Output from Ymir Triage Agent"


def test_parse_dependency_comment_with_blocker():
    comment = make_ymir_comment(
        resolution="postponed_dependency",
        summary="Rebuild of pkg waiting for dep (nvr) to land in c9s buildroot",
        pending_issues=["RHEL-67890"],
        blocker_reference="RHEL-67890",
    )
    issue = make_issue(comments=[comment])

    result = parse_ymir_comment(issue)

    assert result is not None
    assert result.blocker_references == ["RHEL-67890"]
    assert result.pending_issues == ["RHEL-67890"]
    assert "c9s buildroot" in result.summary
    assert result.comment_id == "100001"


def test_parse_y_stream_comment_multiple_pending():
    comment = make_ymir_comment(
        resolution="postponed_y_stream",
        summary="Y-stream CVE waiting for Z-stream clones to ship",
        pending_issues=["RHEL-11111", "RHEL-22222"],
    )
    issue = make_issue(comments=[comment])

    result = parse_ymir_comment(issue)

    assert result is not None
    assert result.blocker_references is None
    assert result.pending_issues == ["RHEL-11111", "RHEL-22222"]


def test_parse_pr_pending_comment_with_mr_url():
    mr_url = "https://gitlab.com/redhat/centos-stream/rpms/pkg/-/merge_requests/42"
    comment = make_ymir_comment(
        resolution="postponed_pr_pending",
        summary="Upstream patch not yet merged",
        pending_issues=["RHEL-55555"],
        blocker_reference=mr_url,
    )
    issue = make_issue(comments=[comment])

    result = parse_ymir_comment(issue)

    assert result is not None
    assert result.blocker_references == [mr_url]


def test_parse_no_patch_comment():
    comment = make_ymir_comment(
        resolution="postponed_no_patch",
        summary="No upstream patch is available for this CVE",
    )
    issue = make_issue(comments=[comment])

    result = parse_ymir_comment(issue)

    assert result is not None
    assert result.pending_issues == []
    assert result.blocker_references is None


def test_returns_none_for_issue_with_no_ymir_comment():
    human_comment = JiraComment(
        id="1",
        authorName="human",
        authorEmail="human@example.com",
        created=datetime(2025, 1, 1),
        body="This is just a human comment, no Ymir marker.",
    )
    issue = make_issue(comments=[human_comment])

    assert parse_ymir_comment(issue) is None


def test_returns_none_for_issue_with_no_comments():
    issue = make_issue(comments=[])

    assert parse_ymir_comment(issue) is None


def test_parses_ymir_comment_without_optional_fields():
    """A Ymir comment is parseable even when blocker/pending fields are absent.

    The postponement reason lives in the issue's label, not the comment, so
    the parser no longer requires any reason field to be present.
    """
    comment = JiraComment(
        id="1",
        authorName="ymir-bot",
        authorEmail="ymir@redhat.com",
        created=datetime(2025, 6, 15),
        body=(
            "Output from Ymir Triage Agent: \n\n"
            "*Resolution*: postponed_no_patch\n"
            "*Summary*: Something\n"
            "Warning: AI-generated content."
        ),
    )
    issue = make_issue(comments=[comment])

    result = parse_ymir_comment(issue)

    assert result is not None
    assert result.summary == "Something"
    assert result.blocker_references is None
    assert result.pending_issues == []


def test_returns_latest_ymir_comment_when_multiple_exist():
    older = make_ymir_comment(
        resolution="postponed_dependency",
        summary="Old reason",
        comment_id="10001",
        pending_issues=["RHEL-1"],
    )
    newer = make_ymir_comment(
        resolution="postponed_y_stream",
        summary="Newer reason",
        comment_id="10002",
        pending_issues=["RHEL-2"],
    )
    # Give newer a later created timestamp
    newer_comment = JiraComment(
        id="10002",
        authorName="ymir-bot",
        authorEmail="ymir@redhat.com",
        created=datetime(2025, 12, 1),
        body=newer.body,
    )
    older_comment = JiraComment(
        id="10001",
        authorName="ymir-bot",
        authorEmail="ymir@redhat.com",
        created=datetime(2025, 6, 1),
        body=older.body,
    )
    issue = make_issue(comments=[older_comment, newer_comment])

    result = parse_ymir_comment(issue)

    assert result is not None
    assert result.comment_id == "10002"
    assert result.summary == "Newer reason"


def test_ignores_non_ymir_comments_between_ymir_comments():
    ymir_comment = make_ymir_comment(
        resolution="postponed_dependency",
        summary="Rebuild waiting",
        comment_id="1",
        pending_issues=["RHEL-99"],
        blocker_reference="RHEL-99",
    )
    human_comment = JiraComment(
        id="2",
        authorName="maintainer",
        authorEmail=None,
        created=datetime(2025, 8, 1),
        body="I've looked at this, still waiting.",
    )
    issue = make_issue(comments=[ymir_comment, human_comment])

    result = parse_ymir_comment(issue)

    assert result is not None
    assert result.comment_id == "1"
    assert result.summary == "Rebuild waiting"


_OTHER_BOT_EMAIL = "other-bot@redhat.com"


def test_parses_comment_from_trusted_commenter(monkeypatch):
    monkeypatch.setenv("JIRA_TRUSTED_COMMENTER_EMAILS", f"unrelated@redhat.com,{_OTHER_BOT_EMAIL}")
    issue = make_issue(comments=[make_ymir_comment(author_email=_OTHER_BOT_EMAIL)])

    result = parse_ymir_comment(issue)

    assert result is not None
    assert result.comment_id == "100001"


def test_ignores_comment_from_untrusted_author_with_allowlist_set(monkeypatch):
    monkeypatch.setenv("JIRA_TRUSTED_COMMENTER_EMAILS", _OTHER_BOT_EMAIL)
    issue = make_issue(comments=[make_ymir_comment(author_email="human@redhat.com")])

    assert parse_ymir_comment(issue) is None


@pytest.mark.parametrize("trusted_env", ["", f"{_OTHER_BOT_EMAIL},"])
def test_hidden_author_email_is_never_trusted(monkeypatch, trusted_env):
    """Jira returns an empty email for accounts that hide it; empty entries must not match."""
    monkeypatch.setenv("JIRA_TRUSTED_COMMENTER_EMAILS", trusted_env)
    issue = make_issue(comments=[make_ymir_comment(author_email="")])

    assert parse_ymir_comment(issue) is None


def test_only_jira_email_is_trusted_when_allowlist_unset(monkeypatch):
    monkeypatch.delenv("JIRA_TRUSTED_COMMENTER_EMAILS", raising=False)
    own = make_ymir_comment(comment_id="1")
    other = make_ymir_comment(comment_id="2", author_email=_OTHER_BOT_EMAIL)
    issue = make_issue(comments=[own, other])

    result = parse_ymir_comment(issue)

    assert result is not None
    assert result.comment_id == "1"


def test_latest_trusted_comment_wins_across_bot_accounts(monkeypatch):
    monkeypatch.setenv("JIRA_TRUSTED_COMMENTER_EMAILS", _OTHER_BOT_EMAIL)
    older = make_ymir_comment(comment_id="1", summary="Old reason")
    newer = make_ymir_comment(comment_id="2", summary="Newer reason", author_email=_OTHER_BOT_EMAIL)
    issue = make_issue(comments=[older, newer])

    result = parse_ymir_comment(issue)

    assert result is not None
    assert result.comment_id == "2"
    assert result.summary == "Newer reason"


# ---------------------------------------------------------------------------
# resolved_blocker_key — what a sweep resolves from freshly-published fields
# ---------------------------------------------------------------------------


def test_resolved_blocker_key_strips_padded_blocker():
    """The Blockers line is re-split with surrounding whitespace stripped."""
    assert resolved_blocker_key([" RHEL-67890 "], None) == "RHEL-67890"


def test_resolved_blocker_key_takes_first_blocker_verbatim():
    """A malformed first blocker is reported by the sweep, not skipped."""
    assert resolved_blocker_key(["garbage", "RHEL-67890"], ["RHEL-123"]) == "garbage"


def test_resolved_blocker_key_skips_invalid_pending_entries():
    """Only pending entries that survive the bullet regex may be selected."""
    assert resolved_blocker_key(None, ["garbage", "RHEL-67890"]) == "RHEL-67890"


def test_resolved_blocker_key_rejects_padded_pending_entries():
    """Padded pending entries never survive rendering, so never resolve."""
    assert resolved_blocker_key(None, [" RHEL-67890 "]) is None
    assert resolved_blocker_key(None, ["RHEL-67890 "]) is None


def test_resolved_blocker_key_skips_blank_blocker_entries():
    """A comma-split Blockers line may yield blank entries (`,RHEL-123`).

    Blanks were treated as absent by the pre-resolver fallback (a falsy key
    fell through to pending issues), so they must never decide here.
    """
    assert resolved_blocker_key(["", "RHEL-67890"], ["RHEL-123"]) == "RHEL-67890"
    assert resolved_blocker_key(["  "], ["RHEL-67890"]) == "RHEL-67890"


def test_resolved_blocker_key_splits_commas_inside_entries():
    """A comma glued into a raw entry splits exactly like the rendered line.

    The producer comma-joins blocker entries onto one line and the sweep
    parser comma-splits it again, so raw [",RHEL-67890"] is published and
    re-parsed as two tokens; the resolver must split raw entries too, or
    the guard would check the glued-up string while the sweep waits on
    the real tracker. A malformed first token still decides, exactly as
    for entries without commas — the sweep then reports an error instead
    of looking further, so deferring to a later token would make the two
    sides act on different trackers again.
    """
    assert resolved_blocker_key([",RHEL-67890"], None) == "RHEL-67890"
    assert resolved_blocker_key(["RHEL-1, RHEL-2"], None) == "RHEL-1"
    assert resolved_blocker_key(["garbage,RHEL-67890"], None) == "garbage"


def test_resolved_blocker_key_comma_split_matches_parsed_tokens():
    """The token order of raw entries equals the parsed Blockers line."""
    raw = [" ,RHEL-1 ", "RHEL-2, garbage"]
    # Rendered line: "*Blockers*:  ,RHEL-1 ,RHEL-2, garbage"
    parsed = ["", "RHEL-1", "RHEL-2", "garbage"]
    assert resolved_blocker_key(raw, None) == resolved_blocker_key(parsed, None) == "RHEL-1"


def test_resolved_blocker_key_blank_blockers_fall_back_to_pending():
    """All-blank blocker entries resolve like a missing Blockers line."""
    assert resolved_blocker_key(["", "  "], ["RHEL-67890"]) == "RHEL-67890"


def test_resolved_blocker_key_round_trips_blank_first_blocker():
    """Render → parse must turn `,RHEL-123` into a usable blocker key.

    The Blockers line starts with an empty comma-separated entry, followed
    by a valid key, and the comment also carries a valid pending issue: the
    resolver must pick the valid blocker entry, not the blank one and not
    the pending key. Rendering goes through the production formatter, so
    this pins the full model → comment → parse → sweep chain.
    """
    from ymir.sweep.tests.unit.conftest import make_issue, make_ymir_comment

    comment = make_ymir_comment(
        resolution="postponed_dependency",
        summary="Rebuild of pkg waiting for dep to land in c9s buildroot",
        pending_issues=["RHEL-123"],
        blocker_reference=",RHEL-67890",
    )
    issue = make_issue(comments=[comment])
    parsed = parse_ymir_comment(issue)

    assert parsed.blocker_references == ["", "RHEL-67890"]
    assert resolved_blocker_key(parsed.blocker_references, parsed.pending_issues) == "RHEL-67890"


def test_blank_blockers_field_does_not_swallow_the_note():
    """A whitespace-only blocker must parse as NO blockers, not as the note.

    The formatter emits an empty ``*Blockers*:`` field for a nonempty list
    of blank entries; the following line is the postponement note. The
    old `\\s*` prefix crossed the line break and captured that note as
    the blocker, so the sweep rejected it instead of checking the valid
    pending issue — stranding the postponed ticket even after the fix
    shipped.
    """
    from ymir.sweep.tests.unit.conftest import make_issue, make_ymir_comment

    comment = make_ymir_comment(
        resolution="postponed_dependency",
        summary="Rebuild of pkg waiting for dep to land in c9s buildroot",
        pending_issues=["RHEL-67890"],
        blocker_reference=" ",
    )
    issue = make_issue(comments=[comment])
    parsed = parse_ymir_comment(issue)

    assert parsed.blocker_references is None
    assert parsed.pending_issues == ["RHEL-67890"]
    # The note is not mistaken for a summary either.
    assert "monitored by Ymir" not in (parsed.summary or "")
    # And the resolver falls back to the pending key, as for a missing line.
    assert resolved_blocker_key(parsed.blocker_references, parsed.pending_issues) == "RHEL-67890"


def test_unicode_whitespace_before_the_blocker_still_parses():
    """Whitespace that is not ASCII still separates the colon from the value.

    Blocker references are published untrimmed, and a non-breaking space
    an entry starts with matches neither ``[ \\t]`` nor ``\\S``: with an
    ASCII-only prefix the whole ``*Blockers*`` line was unmatchable, so
    every sweep errored instead of acting on the PR/MR URL or key it
    carried — a postponed ticket could never be swept again once its fix
    merged.
    """
    from ymir.sweep.tests.unit.conftest import make_issue, make_ymir_comment

    mr_url = "https://gitlab.com/redhat/centos-stream/rpms/pkg/-/merge_requests/42"
    comment = make_ymir_comment(
        resolution="postponed_pr_pending",
        summary="Waiting for the fix MR to be merged",
        pending_issues=["RHEL-67890"],
        blocker_reference=f"\N{NO-BREAK SPACE}{mr_url}",
    )
    parsed = parse_ymir_comment(make_issue(comments=[comment]))
    assert parsed.blocker_references == [mr_url]

    comment = make_ymir_comment(
        resolution="postponed_dependency",
        summary="Rebuild of pkg waiting for dep to land in c9s buildroot",
        pending_issues=["RHEL-67890"],
        blocker_reference="\N{NO-BREAK SPACE}RHEL-67890",
    )
    parsed = parse_ymir_comment(make_issue(comments=[comment]))
    # The parsed key equals what the guard resolves from the raw entry:
    # str.strip() understands Unicode whitespace on both sides.
    assert parsed.blocker_references == ["RHEL-67890"]
    assert (
        resolved_blocker_key(parsed.blocker_references, parsed.pending_issues)
        == resolved_blocker_key(["\N{NO-BREAK SPACE}RHEL-67890"], parsed.pending_issues)
        == "RHEL-67890"
    )

    # A no-break-space-only Blockers value is still no blockers at all —
    # the capture must not swallow the postponement note on the next line.
    comment = make_ymir_comment(
        resolution="postponed_dependency",
        summary="Rebuild of pkg waiting for dep to land in c9s buildroot",
        pending_issues=["RHEL-67890"],
        blocker_reference="\N{NO-BREAK SPACE}",
    )
    parsed = parse_ymir_comment(make_issue(comments=[comment]))
    assert parsed.blocker_references is None
    assert parsed.pending_issues == ["RHEL-67890"]
    assert "monitored by Ymir" not in (parsed.summary or "")
    assert resolved_blocker_key(parsed.blocker_references, parsed.pending_issues) == "RHEL-67890"


def test_resolved_blocker_key_prefers_blockers_over_pending():
    assert resolved_blocker_key(["RHEL-1"], ["RHEL-2"]) == "RHEL-1"


def test_resolved_blocker_key_matches_the_parsed_comment():
    """Round-trip: resolving raw fields equals what parsing the rendered
    comment yields, for blocker and pending-only forms alike."""
    from ymir.sweep.tests.unit.conftest import make_issue, make_ymir_comment

    raw_cases = [
        ([" RHEL-67890 "], [" RHEL-3 "]),
        (None, ["garbage", "RHEL-67890"]),
    ]
    for blockers, pending in raw_cases:
        comment = make_ymir_comment(
            resolution="postponed_dependency",
            summary="Rebuild of pkg waiting for dep to land in c9s buildroot",
            pending_issues=pending,
            blocker_reference=blockers[0] if blockers else None,
        )
        issue = make_issue(comments=[comment])
        parsed = parse_ymir_comment(issue)
        expected_key = resolved_blocker_key(blockers, pending)
        swept_key = (
            parsed.blocker_references[0]
            if parsed.blocker_references
            else (parsed.pending_issues[0] if parsed.pending_issues else None)
        )
        # The padded pending entry is dropped by parsing, so the sweep would
        # error (None) — the resolver must agree rather than invent a key.
        if expected_key is None or swept_key is None:
            assert expected_key == swept_key
        else:
            assert expected_key == swept_key
