"""Unit tests for ymir.sweep.dependency.DependencySweep."""

import aiohttp
import pytest
import sentry_sdk
from flexmock import flexmock

from ymir.common.brew import BrewBuild, PermanentValidationError, TransientInfrastructureError
from ymir.common.models import IssueStatus
from ymir.sweep.dependency import DependencySweep, _resolve_target_branch, branch_from_fix_versions
from ymir.sweep.tests.unit.conftest import make_issue, make_ymir_comment

# ---------------------------------------------------------------------------
# _branch_from_fix_versions
# ---------------------------------------------------------------------------


def test_branch_from_fix_versions_rhel9():
    assert branch_from_fix_versions(["rhel-9.6.0"]) == "c9s"


def test_branch_from_fix_versions_rhel10():
    assert branch_from_fix_versions(["rhel-10.1"]) == "c10s"


def test_branch_from_fix_versions_rhel8():
    assert branch_from_fix_versions(["rhel-8.10"]) == "c8s"


def test_branch_from_fix_versions_z_stream():
    assert branch_from_fix_versions(["rhel-9.7.z"]) == "c9s"


def test_branch_from_fix_versions_empty():
    assert branch_from_fix_versions([]) is None


def test_branch_from_fix_versions_unparseable():
    assert branch_from_fix_versions(["VHEL-9.6"]) is None


# ---------------------------------------------------------------------------
# _resolve_target_branch
# ---------------------------------------------------------------------------


def test_resolve_target_branch_prefers_summary(monkeypatch):
    from ymir.sweep.comment_parser import CommentData

    cd = CommentData(
        blocker_references=["RHEL-99"],
        pending_issues=["RHEL-99"],
        summary="Rebuild of pkg waiting for dep (nvr) to land in c9s buildroot",
        comment_id="1",
    )
    assert _resolve_target_branch(cd, ["rhel-10.0"]) == "c9s"


def test_resolve_target_branch_falls_back_to_fix_versions(monkeypatch):
    from ymir.sweep.comment_parser import CommentData

    cd = CommentData(
        blocker_references=["RHEL-99"],
        pending_issues=["RHEL-99"],
        summary="No branch indicator here",
        comment_id="1",
    )
    assert _resolve_target_branch(cd, ["rhel-10.2"]) == "c10s"


def test_resolve_target_branch_returns_none_when_undetermined(monkeypatch):
    from ymir.sweep.comment_parser import CommentData

    cd = CommentData(
        blocker_references=None,
        pending_issues=[],
        summary=None,
        comment_id="1",
    )
    assert _resolve_target_branch(cd, []) is None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_blocker(fixed_in_build=None, components=None, status=IssueStatus.IN_PROGRESS):
    """Build a minimal Issue representing the blocker."""
    from ymir.common.models import Issue

    return Issue(
        key="RHEL-67890",
        url="https://jira.example.com/browse/RHEL-67890",
        summary="Blocker issue",
        components=components if components is not None else ["golang"],
        status=status,
        labels=[],
        fix_versions=["rhel-9.7.z"],
        errata_link=None,
        fixed_in_build=fixed_in_build,
    )


def _make_comment(blocker_ref="RHEL-67890", pending=None, summary=None):
    return make_ymir_comment(
        summary=summary or "Rebuild of pkg waiting for dep to land in c9s buildroot",
        pending_issues=pending or ["RHEL-67890"],
        blocker_reference=blocker_ref,
    )


def _make_issue_with_comment(**kw):
    return make_issue(comments=[_make_comment(**kw)])


async def _resolve_fixed_build(_nvr):
    return BrewBuild({"name": "golang", "version": "1.21.0", "release": "1.el9", "epoch": 0})


# ---------------------------------------------------------------------------
# DependencySweep.is_unblocked
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unblocked_when_build_in_buildroot(monkeypatch):
    blocker = _make_blocker(fixed_in_build="golang-1.21.0-1.el9")
    monkeypatch.setattr("ymir.sweep.dependency.get_issue", lambda key, full=False: blocker)
    monkeypatch.setattr("ymir.sweep.dependency.resolve_brew_build", _resolve_fixed_build)
    monkeypatch.setattr(
        "ymir.sweep.dependency.check_build_in_buildroot",
        lambda *a, **kw: _async_true(),
    )

    issue = _make_issue_with_comment()
    comment_data = _parse_comment(issue)
    result = await DependencySweep().is_unblocked(issue, comment_data)

    assert result.action == "unblocked"
    assert "RHEL-67890" in result.detail
    assert "golang-1.21.0-1.el9" in result.detail


@pytest.mark.asyncio
async def test_whitespace_only_blockers_fall_back_to_pending_issue(monkeypatch):
    """A single whitespace-only blocker renders an empty Blockers field.

    The field is followed by the postponement note on the next line; the
    block regex must not cross the line break, or the sweep would reject
    the note instead of checking the valid pending tracker.
    """
    blocker = _make_blocker(fixed_in_build="golang-1.21.0-1.el9")
    monkeypatch.setattr("ymir.sweep.dependency.get_issue", lambda key, full=False: blocker)
    monkeypatch.setattr("ymir.sweep.dependency.resolve_brew_build", _resolve_fixed_build)
    monkeypatch.setattr(
        "ymir.sweep.dependency.check_build_in_buildroot",
        lambda *a, **kw: _async_true(),
    )

    issue = _make_issue_with_comment(blocker_ref=" ", pending=["RHEL-67890"])
    result = await DependencySweep().is_unblocked(issue, _parse_comment(issue))

    assert result.action == "unblocked"
    assert "RHEL-67890" in result.detail


@pytest.mark.asyncio
async def test_unblocked_with_blank_first_blocker_entry(monkeypatch):
    """A Blockers line starting with an empty entry still resolves a key.

    ``*Blockers*: ,RHEL-67890`` parses to a blank first entry (the line is
    comma-split with blanks preserved). The blank was treated as absent by
    the pre-resolver fallback, so the next entry — not an error, and not
    the pending issue — must decide, or the ticket stays postponed even
    after the fix ships.
    """
    blocker = _make_blocker(fixed_in_build="golang-1.21.0-1.el9")
    monkeypatch.setattr("ymir.sweep.dependency.get_issue", lambda key, full=False: blocker)
    monkeypatch.setattr("ymir.sweep.dependency.resolve_brew_build", _resolve_fixed_build)
    monkeypatch.setattr(
        "ymir.sweep.dependency.check_build_in_buildroot",
        lambda *a, **kw: _async_true(),
    )

    issue = _make_issue_with_comment(blocker_ref=",RHEL-67890", pending=["RHEL-123"])
    result = await DependencySweep().is_unblocked(issue, _parse_comment(issue))

    assert result.action == "unblocked"
    assert "RHEL-67890" in result.detail


@pytest.mark.asyncio
async def test_all_blank_blockers_fall_back_to_pending_issue(monkeypatch):
    """Blockers with nothing but blanks resolve like a missing line.

    A ``*Blockers*: ,`` line parses to blank entries only; the sweep must
    then check the first valid pending key, as it did before the shared
    resolver — not error out and strand the postponed ticket.
    """
    blocker = _make_blocker(fixed_in_build="golang-1.21.0-1.el9")
    monkeypatch.setattr("ymir.sweep.dependency.get_issue", lambda key, full=False: blocker)
    monkeypatch.setattr("ymir.sweep.dependency.resolve_brew_build", _resolve_fixed_build)
    monkeypatch.setattr(
        "ymir.sweep.dependency.check_build_in_buildroot",
        lambda *a, **kw: _async_true(),
    )

    issue = _make_issue_with_comment(blocker_ref=",", pending=["RHEL-67890"])
    result = await DependencySweep().is_unblocked(issue, _parse_comment(issue))

    assert result.action == "unblocked"
    assert "RHEL-67890" in result.detail


@pytest.mark.asyncio
async def test_dep_component_preferred_from_summary(monkeypatch):
    """The component triage selected drives the buildroot check.

    The blocker's first Jira component is a project-management label: it can
    name something other than the package the rebuild depends on ("Security
    Response"), so the sweep must prefer the component recorded in the
    postponement summary over guessing from the blocker's components.
    """
    blocker = _make_blocker(fixed_in_build="golang-1.21.0-1.el9", components=["Security Response"])
    monkeypatch.setattr("ymir.sweep.dependency.get_issue", lambda key, full=False: blocker)
    monkeypatch.setattr("ymir.sweep.dependency.resolve_brew_build", _resolve_fixed_build)

    captured = {}

    async def _check_build(branch, dep_component, nevr, **kw):
        captured["branch"] = branch
        captured["dep_component"] = dep_component
        return True

    monkeypatch.setattr("ymir.sweep.dependency.check_build_in_buildroot", _check_build)

    issue = _make_issue_with_comment(
        summary="Rebuild of pkg is waiting for golang (tracked in RHEL-67890) to land in c9s buildroot",
    )
    result = await DependencySweep().is_unblocked(issue, _parse_comment(issue))

    assert result.action == "unblocked"
    # The summary's component and branch, not the blocker's Jira components.
    assert captured["dep_component"] == "golang"
    assert captured["branch"] == "c9s"


@pytest.mark.asyncio
async def test_dep_component_falls_back_to_blocker_components(monkeypatch):
    """Older summaries without the component keep using the blocker's first."""
    blocker = _make_blocker(fixed_in_build="golang-1.21.0-1.el9", components=["golang"])
    monkeypatch.setattr("ymir.sweep.dependency.get_issue", lambda key, full=False: blocker)
    monkeypatch.setattr("ymir.sweep.dependency.resolve_brew_build", _resolve_fixed_build)

    captured = {}

    async def _check_build(branch, dep_component, nevr, **kw):
        captured["dep_component"] = dep_component
        return True

    monkeypatch.setattr("ymir.sweep.dependency.check_build_in_buildroot", _check_build)

    # No parenthesised reference after the component: written before the
    # summary format carried it.
    issue = _make_issue_with_comment(
        summary="Rebuild of pkg waiting for dep to land in c9s buildroot",
    )
    result = await DependencySweep().is_unblocked(issue, _parse_comment(issue))

    assert result.action == "unblocked"
    assert captured["dep_component"] == "golang"


@pytest.mark.asyncio
async def test_error_when_component_nowhere_to_be_found(monkeypatch):
    """Neither summary nor blocker components → error, not a wrong check."""
    blocker = _make_blocker(fixed_in_build="golang-1.21.0-1.el9", components=[])
    monkeypatch.setattr("ymir.sweep.dependency.get_issue", lambda key, full=False: blocker)

    issue = _make_issue_with_comment(
        summary="Rebuild of pkg waiting for dep to land in c9s buildroot",
    )
    result = await DependencySweep().is_unblocked(issue, _parse_comment(issue))

    assert result.action == "error"
    assert "Cannot determine the dependency component" in result.detail


@pytest.mark.asyncio
async def test_still_blocked_when_no_fixed_in_build(monkeypatch):
    blocker = _make_blocker(fixed_in_build=None)
    monkeypatch.setattr("ymir.sweep.dependency.get_issue", lambda key, full=False: blocker)

    issue = _make_issue_with_comment()
    result = await DependencySweep().is_unblocked(issue, _parse_comment(issue))

    assert result.action == "still_blocked"


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_status", [IssueStatus.CLOSED, IssueStatus.DONE])
async def test_finished_blocker_without_fix_unblocks_for_retriage(monkeypatch, terminal_status):
    """A blocker finished without a fix hands the ticket back, not stuck forever.

    A dropped dependency fix (rejected, won't do, obsolete) never produces a
    Fixed in Build, and RHEL trackers finish in either Done or Closed — both
    are terminal, so waiting can no longer be lifted by the dependency: re-
    triage for a human decision instead of sweeping it every cycle.
    """
    blocker = _make_blocker(fixed_in_build=None, status=terminal_status)
    monkeypatch.setattr("ymir.sweep.dependency.get_issue", lambda key, full=False: blocker)

    issue = _make_issue_with_comment()
    result = await DependencySweep().is_unblocked(issue, _parse_comment(issue))

    assert result.action == "unblocked"
    assert "was closed without a fix" in result.detail
    assert terminal_status.value in result.detail
    assert "RHEL-67890" in result.detail


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "open_status", [IssueStatus.NEW, IssueStatus.IN_PROGRESS, IssueStatus.RELEASE_PENDING]
)
async def test_unfinished_blocker_without_fix_stays_blocked(monkeypatch, open_status):
    """Only the terminal statuses end the wait; work in progress still waits."""
    blocker = _make_blocker(fixed_in_build=None, status=open_status)
    monkeypatch.setattr("ymir.sweep.dependency.get_issue", lambda key, full=False: blocker)

    issue = _make_issue_with_comment()
    result = await DependencySweep().is_unblocked(issue, _parse_comment(issue))

    assert result.action == "still_blocked"


@pytest.mark.asyncio
async def test_still_blocked_when_build_not_in_buildroot(monkeypatch):
    blocker = _make_blocker(fixed_in_build="golang-1.21.0-1.el9")
    monkeypatch.setattr("ymir.sweep.dependency.get_issue", lambda key, full=False: blocker)
    monkeypatch.setattr("ymir.sweep.dependency.resolve_brew_build", _resolve_fixed_build)
    monkeypatch.setattr(
        "ymir.sweep.dependency.check_build_in_buildroot",
        lambda *a, **kw: _async_false(),
    )

    issue = _make_issue_with_comment()
    result = await DependencySweep().is_unblocked(issue, _parse_comment(issue))

    assert result.action == "still_blocked"


@pytest.mark.asyncio
async def test_error_when_blocker_key_missing(monkeypatch):
    comment = make_ymir_comment(
        summary="No blocker here",
        pending_issues=[],
        blocker_reference=None,
    )
    issue = make_issue(comments=[comment])
    from ymir.sweep.comment_parser import CommentData

    comment_data = CommentData(
        blocker_references=None,
        pending_issues=[],
        summary="No blocker here",
        comment_id="1",
    )

    result = await DependencySweep().is_unblocked(issue, comment_data)

    assert result.action == "error"


@pytest.mark.asyncio
async def test_error_when_blocker_not_jira_key(monkeypatch):
    from ymir.sweep.comment_parser import CommentData

    issue = make_issue()
    comment_data = CommentData(
        blocker_references=["not-a-jira-key"],
        pending_issues=[],
        summary="test",
        comment_id="1",
    )

    result = await DependencySweep().is_unblocked(issue, comment_data)

    assert result.action == "error"


@pytest.mark.asyncio
async def test_error_when_get_issue_raises_aiohttp_error(monkeypatch):
    def raise_http(*a, **kw):
        raise aiohttp.ClientConnectionError("Jira unreachable")

    monkeypatch.setattr("ymir.sweep.dependency.get_issue", raise_http)

    issue = _make_issue_with_comment()
    captured = []
    flexmock(sentry_sdk).should_receive("capture_exception").replace_with(captured.append).once()

    result = await DependencySweep().is_unblocked(issue, _parse_comment(issue))

    assert result.action == "error"
    assert isinstance(captured[0], aiohttp.ClientConnectionError)


@pytest.mark.asyncio
async def test_error_when_blocker_has_no_components(monkeypatch):
    blocker = _make_blocker(fixed_in_build="golang-1.21.0-1.el9", components=[])
    monkeypatch.setattr("ymir.sweep.dependency.get_issue", lambda key, full=False: blocker)

    issue = _make_issue_with_comment()
    result = await DependencySweep().is_unblocked(issue, _parse_comment(issue))

    assert result.action == "error"


@pytest.mark.asyncio
async def test_error_when_check_build_raises(monkeypatch):
    blocker = _make_blocker(fixed_in_build="golang-1.21.0-1.el9")
    monkeypatch.setattr("ymir.sweep.dependency.get_issue", lambda key, full=False: blocker)
    monkeypatch.setattr("ymir.sweep.dependency.resolve_brew_build", _resolve_fixed_build)
    monkeypatch.setattr(
        "ymir.sweep.dependency.check_build_in_buildroot",
        lambda *a, **kw: _async_raise(TransientInfrastructureError("Koji unreachable")),
    )

    issue = _make_issue_with_comment()
    captured = []
    flexmock(sentry_sdk).should_receive("capture_exception").replace_with(captured.append).once()

    result = await DependencySweep().is_unblocked(issue, _parse_comment(issue))

    assert result.action == "error"
    assert "Koji unreachable" in result.detail
    assert isinstance(captured[0], TransientInfrastructureError)


@pytest.mark.asyncio
async def test_permanent_validation_error_is_not_sent_to_sentry(monkeypatch):
    blocker = _make_blocker(fixed_in_build="golang-1.21.0-1.el9")
    monkeypatch.setattr("ymir.sweep.dependency.get_issue", lambda key, full=False: blocker)
    monkeypatch.setattr("ymir.sweep.dependency.resolve_brew_build", _resolve_fixed_build)
    monkeypatch.setattr(
        "ymir.sweep.dependency.check_build_in_buildroot",
        lambda *a, **kw: _async_raise(PermanentValidationError("bad Brew metadata")),
    )

    flexmock(sentry_sdk).should_receive("capture_exception").never()

    issue = _make_issue_with_comment()
    result = await DependencySweep().is_unblocked(issue, _parse_comment(issue))

    assert result.action == "error"
    assert "bad Brew metadata" in result.detail


@pytest.mark.asyncio
async def test_falls_back_to_pending_issues_when_no_blocker_reference(monkeypatch):
    """Blocker key resolved from pending_issues when blocker_reference is None."""
    blocker = _make_blocker(fixed_in_build="golang-1.21.0-1.el9")
    monkeypatch.setattr("ymir.sweep.dependency.get_issue", lambda key, full=False: blocker)
    monkeypatch.setattr("ymir.sweep.dependency.resolve_brew_build", _resolve_fixed_build)
    monkeypatch.setattr(
        "ymir.sweep.dependency.check_build_in_buildroot",
        lambda *a, **kw: _async_true(),
    )

    from ymir.sweep.comment_parser import CommentData

    issue = make_issue()
    comment_data = CommentData(
        blocker_references=None,
        pending_issues=["RHEL-67890"],
        summary="Rebuild of pkg waiting for dep to land in c9s buildroot",
        comment_id="1",
    )

    result = await DependencySweep().is_unblocked(issue, comment_data)

    assert result.action == "unblocked"


# ---------------------------------------------------------------------------
# fix_version normalization
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stale_fix_version_normalised_before_buildroot_check(monkeypatch):
    """A stale Y-stream fixVersion (rhel-9.8) must be normalised to rhel-9.8.z.

    Without normalisation ``_resolve_buildroot_checks`` treats it as a Y-stream
    version and only checks the CS Koji buildroot, missing the Brew Z-stream
    check that triage performs after normalising.
    """
    rhel_config = {"current_y_streams": {"9": "rhel-9.9"}, "current_z_streams": {"9": "rhel-9.8.z"}}

    async def fake_load_rhel_config():
        return rhel_config

    captured: dict = {}

    async def capture_buildroot_check(*a, fix_version="", **kw):
        captured["fix_version"] = fix_version
        return True

    monkeypatch.setattr("ymir.sweep.dependency.load_rhel_config", fake_load_rhel_config)
    monkeypatch.setattr(
        "ymir.sweep.dependency.get_issue",
        lambda key, full=False: _make_blocker(fixed_in_build="golang-1.21.0-1.el9"),
    )
    monkeypatch.setattr("ymir.sweep.dependency.resolve_brew_build", _resolve_fixed_build)
    monkeypatch.setattr("ymir.sweep.dependency.check_build_in_buildroot", capture_buildroot_check)

    issue = _make_issue_with_comment()
    issue = make_issue(fix_versions=["rhel-9.8"], comments=[_make_comment()])
    result = await DependencySweep().is_unblocked(issue, _parse_comment(issue))

    assert result.action == "unblocked"
    assert captured.get("fix_version") == "rhel-9.8.z", (
        f"Expected normalised fix_version 'rhel-9.8.z', got {captured.get('fix_version')!r}"
    )


@pytest.mark.asyncio
async def test_current_y_stream_fix_version_not_normalised(monkeypatch):
    """A current Y-stream fixVersion must be passed through unchanged."""
    rhel_config = {"current_y_streams": {"9": "rhel-9.9"}, "current_z_streams": {"9": "rhel-9.8.z"}}

    async def fake_load_rhel_config():
        return rhel_config

    captured: dict = {}

    async def capture_buildroot_check(*a, fix_version="", **kw):
        captured["fix_version"] = fix_version
        return True

    monkeypatch.setattr("ymir.sweep.dependency.load_rhel_config", fake_load_rhel_config)
    monkeypatch.setattr(
        "ymir.sweep.dependency.get_issue",
        lambda key, full=False: _make_blocker(fixed_in_build="golang-1.21.0-1.el9"),
    )
    monkeypatch.setattr("ymir.sweep.dependency.resolve_brew_build", _resolve_fixed_build)
    monkeypatch.setattr("ymir.sweep.dependency.check_build_in_buildroot", capture_buildroot_check)

    issue = make_issue(fix_versions=["rhel-9.9"], comments=[_make_comment()])
    result = await DependencySweep().is_unblocked(issue, _parse_comment(issue))

    assert result.action == "unblocked"
    assert captured.get("fix_version") == "rhel-9.9", (
        f"Expected unchanged fix_version 'rhel-9.9', got {captured.get('fix_version')!r}"
    )


@pytest.mark.asyncio
async def test_error_when_fix_version_missing_but_branch_from_summary(monkeypatch):
    """Branch resolvable from the comment summary while fix_versions is empty.

    This can only happen if the Fix Version was cleared after triage. Without
    it the Z-stream signal is lost and only one buildroot would be checked, so
    the sweep fails loud with an error instead of silently degrading.
    """
    monkeypatch.setattr(
        "ymir.sweep.dependency.get_issue",
        lambda key, full=False: _make_blocker(fixed_in_build="golang-1.21.0-1.el9"),
    )
    # Summary supplies the branch (c9s); fix_versions is empty.
    issue = make_issue(fix_versions=[], comments=[_make_comment()])

    result = await DependencySweep().is_unblocked(issue, _parse_comment(issue))

    assert result.action == "error"
    assert "Fix Version" in result.detail
    assert _resolve_target_branch(_parse_comment(issue), issue.fix_versions) == "c9s"


# ---------------------------------------------------------------------------
# Async helpers
# ---------------------------------------------------------------------------


async def _async_true(*a, **kw):
    return True


async def _async_false(*a, **kw):
    return False


async def _async_raise(exc):
    raise exc


def _parse_comment(issue):
    from ymir.sweep.comment_parser import parse_ymir_comment

    return parse_ymir_comment(issue)
