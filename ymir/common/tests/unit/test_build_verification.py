import pytest
from flexmock import flexmock
from specfile.utils import NEVR

import ymir.common.build_verification as verification
from ymir.common.brew import BrewBuild, StreamBuildSet, TransientInfrastructureError
from ymir.common.build_verification import (
    BuildReference,
    ReferenceProblem,
    StreamStatus,
    VerificationRequest,
    VerificationVerdict,
    _build_architectures,
    _discover_references,
    _parse_reference,
    _select_build,
    verify_package_built_with_fixed_dependency,
)
from ymir.common.installed_packages import (
    ArchitectureDependencyEvidence,
    DependencyEvidence,
    InstallableRpmSet,
    InstalledLog,
    InstalledLogSet,
)
from ymir.common.link_mode import LinkMode, LinkModeEvidence
from ymir.common.models import DeliveryMode


def _build(nvr: str, build_id: int) -> BrewBuild:
    nevr = NEVR.from_string(nvr)
    return BrewBuild(
        {
            "name": nevr.name,
            "epoch": nevr.epoch,
            "version": nevr.version,
            "release": nevr.release,
            "build_id": build_id,
        }
    )


def _request(fixed_dependency: BrewBuild) -> VerificationRequest:
    return VerificationRequest(
        package="pkg",
        fix_version="rhel-9.4.z",
        fixed_dependency=fixed_dependency,
        available_tools=(),
    )


def _stream(*accepted_ids: int) -> StreamBuildSet:
    return StreamBuildSet(
        branch="rhel-9.4.0",
        accepted_build_ids=frozenset(accepted_ids),
        in_progress_build_ids=frozenset({30}),
        accepted_tags=("rhel-9.4.0-z-pending",),
        in_progress_tags=("rhel-9.4.0-z-candidate",),
    )


def test_candidate_selection_uses_highest_accepted_closed_build():
    fixed = _build("dep-2-1.el9", 100)
    older = BuildReference(
        "RHEL-1",
        "closed",
        "pkg-1-1.el9",
        build=_build("pkg-1-1.el9", 10),
        stream_status=StreamStatus.ACCEPTED,
    )
    newer = BuildReference(
        "RHEL-2",
        "closed",
        "pkg-2-1.el8",
        build=_build("pkg-2-1.el8", 20),
        stream_status=StreamStatus.ACCEPTED,
    )
    in_progress = BuildReference(
        "RHEL-3",
        "closed",
        "pkg-1.5-1.el9",
        build=_build("pkg-1.5-1.el9", 30),
        stream_status=StreamStatus.IN_PROGRESS,
    )

    selected = _select_build(_request(fixed), (older, in_progress, newer), _stream(10, 20))

    assert isinstance(selected, BuildReference)
    assert selected.issue_key == "RHEL-2"
    # Brew membership is authoritative even when the dist tag looks unusual.
    assert selected.build.nevr == NEVR.from_string("pkg-2-1.el8")


def test_out_of_stream_higher_build_does_not_hide_accepted_build():
    fixed = _build("dep-2-1.el9", 100)
    accepted = BuildReference(
        "RHEL-1",
        "closed",
        "pkg-1-1.el9",
        build=_build("pkg-1-1.el9", 10),
        stream_status=StreamStatus.ACCEPTED,
    )
    out_of_stream = BuildReference(
        "RHEL-2",
        "closed",
        "pkg-9-1.el9",
        build=_build("pkg-9-1.el9", 20),
        stream_status=StreamStatus.NOT_IN_STREAM,
    )

    selected = _select_build(_request(fixed), (accepted, out_of_stream), _stream(10))

    assert isinstance(selected, BuildReference)
    assert selected.issue_key == "RHEL-1"


def test_accepted_stream_status_wins_over_stale_in_progress_tag():
    reference = BuildReference(
        "RHEL-1",
        "closed",
        "pkg-1-1.el9",
        build=_build("pkg-1-1.el9", 10),
    )
    stream = StreamBuildSet(
        branch="rhel-9.4.0",
        accepted_build_ids=frozenset({10}),
        in_progress_build_ids=frozenset({10}),
        accepted_tags=("rhel-9.4.0-z-pending",),
        in_progress_tags=("rhel-9.4.0-z-candidate",),
    )

    classified = verification._classify_stream(reference, stream)

    assert classified.stream_status == StreamStatus.ACCEPTED


def test_wrong_package_reference_does_not_block_valid_closed_build():
    fixed = _build("dep-2-1.el9", 100)
    valid = BuildReference(
        "RHEL-1",
        "closed",
        "pkg-1-1.el9",
        build=_build("pkg-1-1.el9", 10),
        stream_status=StreamStatus.ACCEPTED,
    )
    wrong_package = BuildReference(
        "RHEL-2",
        "closed",
        "pkg-9-1.el9",
        build=_build("other-pkg-9-1.el9", 20),
        problem=verification.ReferenceProblem.WRONG_PACKAGE,
        stream_status=StreamStatus.ACCEPTED,
    )

    selected = _select_build(_request(fixed), (valid, wrong_package), _stream(10, 20))

    assert isinstance(selected, BuildReference)
    assert selected.issue_key == "RHEL-1"


def test_malformed_closed_reference_forces_clarification_even_with_valid_build():
    fixed = _build("dep-2-1.el9", 100)
    valid = BuildReference(
        "RHEL-1",
        "closed",
        "pkg-1-1.el9",
        build=_build("pkg-1-1.el9", 10),
        stream_status=StreamStatus.ACCEPTED,
    )
    malformed = BuildReference(
        "RHEL-2",
        "closed",
        "pkg-bad",
        problem=ReferenceProblem.MALFORMED,
    )

    outcome = _select_build(_request(fixed), (valid, malformed), _stream(10))

    assert outcome.verdict == VerificationVerdict.CLARIFICATION
    assert outcome.reason == verification.VerificationReason.INVALID_BUILD_RECORDS


def test_newer_in_progress_closed_build_blocks_older_accepted_build():
    fixed = _build("dep-2-1.el9", 100)
    accepted = BuildReference(
        "RHEL-1",
        "closed",
        "pkg-1-1.el9",
        build=_build("pkg-1-1.el9", 10),
        stream_status=StreamStatus.ACCEPTED,
    )
    candidate = BuildReference(
        "RHEL-2",
        "closed",
        "pkg-2-1.el9",
        build=_build("pkg-2-1.el9", 20),
        stream_status=StreamStatus.IN_PROGRESS,
    )

    outcome = _select_build(_request(fixed), (accepted, candidate), _stream(10))

    assert outcome.verdict == VerificationVerdict.CLARIFICATION
    assert outcome.reason == verification.VerificationReason.FIX_IN_PROGRESS_IN_STREAM
    assert outcome.selected_reference == candidate


@pytest.mark.parametrize(
    "reference, expected_reason",
    [
        (
            BuildReference(
                "RHEL-3",
                "closed",
                "pkg-3-1.el9",
                build=_build("pkg-3-1.el9", 30),
                stream_status=StreamStatus.IN_PROGRESS,
            ),
            verification.VerificationReason.FIX_IN_PROGRESS_IN_STREAM,
        ),
        (
            BuildReference(
                "RHEL-4",
                "active",
                "pkg-4-1.el9",
                build=_build("pkg-4-1.el9", 40),
                stream_status=StreamStatus.ACCEPTED,
            ),
            verification.VerificationReason.ACTIVE_BUILDS_NOT_CLOSED,
        ),
        (
            BuildReference(
                "RHEL-5",
                "closed",
                "pkg-5-1.el9",
                build=_build("pkg-5-1.el9", 50),
                stream_status=StreamStatus.NOT_IN_STREAM,
            ),
            verification.VerificationReason.BUILDS_NOT_IN_STREAM,
        ),
    ],
)
def test_candidate_selection_clarifies_nonaccepted_references(reference, expected_reason):
    fixed = _build("dep-2-1.el9", 100)

    outcome = _select_build(_request(fixed), (reference,), _stream())

    assert outcome.verdict == VerificationVerdict.CLARIFICATION
    assert outcome.reason == expected_reason


@pytest.mark.asyncio
async def test_outcome_reports_actual_used_dependency_nevr():
    fixed = _build("dep-2-1.el9", 100)
    package_build = _build("pkg-3-1.el9", 20)
    reference = BuildReference("RHEL-2", "closed", "pkg-3-1.el9", build=package_build)
    used = NEVR.from_string("dep-1-1.el9")
    logs = InstalledLogSet(
        (InstalledLog("x86_64", "https://logs.test/x86_64", "dep-1-1.el9.x86_64 1 2 abc installed\n"),),
        frozenset(),
    )
    evidence = DependencyEvidence(
        architectures=(ArchitectureDependencyEvidence("x86_64", used, ("dep",)),),
        missing_architectures=frozenset(),
        installable_rpm_count=1,
    )

    async def discover(_request):
        return (reference,)

    async def stream(_package, _fix_version, _candidate_build_ids=()):
        return _stream(20)

    async def architectures(_build):
        return frozenset({"x86_64"})

    async def fetch_logs(_nevr, _architectures):
        return logs

    async def rpm_names(_build):
        return InstallableRpmSet(frozenset({"dep"}))

    async def inspect(_logs, _component, _rpms, _required_nevr):
        return evidence

    flexmock(verification).should_receive("_discover_references").once().replace_with(discover)
    flexmock(verification).should_receive("get_stream_builds").once().replace_with(stream)
    flexmock(verification).should_receive("_build_architectures").once().replace_with(architectures)
    flexmock(verification).should_receive("fetch_installed_package_logs").once().replace_with(fetch_logs)
    flexmock(verification).should_receive("get_installable_rpm_names").once().replace_with(rpm_names)
    flexmock(verification).should_receive("inspect_dependency_use").once().replace_with(inspect)

    outcome = await verify_package_built_with_fixed_dependency(_request(fixed))

    assert outcome.verdict == VerificationVerdict.REBUILD_NEEDED
    assert outcome.selected_issue_key == "RHEL-2"
    assert outcome.used_dependency_nevr == used
    assert outcome.report.dependency_evidence.used_nevrs == frozenset({used})


@pytest.mark.asyncio
async def test_stream_outage_does_not_fail_open_to_build_inspection():
    fixed = _build("dep-2-1.el9", 100)
    reference = BuildReference("RHEL-2", "closed", "pkg-3-1.el9", build=_build("pkg-3-1.el9", 20))

    async def discover(_request):
        return (reference,)

    async def outage(_package, _fix_version, _candidate_build_ids=()):
        raise TransientInfrastructureError("Brew stream unavailable")

    flexmock(verification).should_receive("_discover_references").once().replace_with(discover)
    flexmock(verification).should_receive("get_stream_builds").once().replace_with(outage)
    flexmock(verification).should_receive("_build_architectures").never()

    with pytest.raises(TransientInfrastructureError, match="stream unavailable"):
        await verify_package_built_with_fixed_dependency(_request(fixed))


def test_malformed_jira_row_is_preserved_as_a_problem():
    reference = _parse_reference({"fields": {}}, "closed")

    assert reference.issue_key == "<missing-key>"
    assert reference.problem is not None
    assert "without a valid key" in reference.detail


@pytest.mark.asyncio
async def test_empty_brew_rpm_list_is_not_treated_as_noarch():
    build = _build("pkg-1-1.el9", 1)
    session = flexmock()
    session.should_receive("listRPMs").and_return([])
    flexmock(verification.koji).should_receive("ClientSession").with_args(
        verification.BREWHUB_URL,
        opts={"timeout": 10},
    ).and_return(session)

    with pytest.raises(verification.PermanentValidationError, match="no RPM records"):
        await _build_architectures(build)


@pytest.mark.asyncio
async def test_nosrc_rpm_is_not_treated_as_a_log_architecture():
    build = _build("pkg-1-1.el9", 1)
    session = flexmock()
    session.should_receive("listRPMs").and_return(
        [
            {"name": "pkg", "arch": "src"},
            {"name": "pkg", "arch": "nosrc"},
            {"name": "pkg", "arch": "noarch"},
        ]
    )
    flexmock(verification.koji).should_receive("ClientSession").with_args(
        verification.BREWHUB_URL,
        opts={"timeout": 10},
    ).and_return(session)

    assert await _build_architectures(build) == frozenset({"noarch"})


@pytest.mark.asyncio
async def test_discovery_includes_current_issue_build_evidence():
    fixed = _build("dep-2-1.el9", 100)
    request = VerificationRequest(
        package="pkg",
        fix_version="rhel-9.2.z",
        fixed_dependency=fixed,
        available_tools=(),
        jira_issue="RHEL-SELF",
    )
    queries = []

    async def search(_tool, **kwargs):
        queries.append(kwargs["jql"])
        if "status in (Closed, Done, Resolved)" in kwargs["jql"]:
            return [
                {
                    "key": "RHEL-SELF",
                    "fields": {"customfield_10578": "pkg-1-1.el9"},
                }
            ]
        return []

    async def resolve(_reference):
        return _build("pkg-1-1.el9", 1)

    flexmock(verification).should_receive("run_tool").replace_with(search)
    flexmock(verification).should_receive("resolve_brew_build").replace_with(resolve)

    references = await _discover_references(request)

    assert [reference.issue_key for reference in references] == ["RHEL-SELF"]
    assert all('key != "RHEL-SELF"' not in query for query in queries)
    assert all('"rhel-9.2.0.z"' in query for query in queries)
    assert all("cf[10578] IS NOT EMPTY" in query for query in queries)
    assert all("customfield_10578 IS NOT EMPTY" not in query for query in queries)


@pytest.mark.asyncio
async def test_fixed_verdict_exposes_actual_newer_dependency_nevr():
    fixed = _build("dep-2-1.el9", 100)
    package_build = _build("pkg-3-1.el9", 20)
    reference = BuildReference("RHEL-2", "closed", "pkg-3-1.el9", build=package_build)
    used = NEVR.from_string("dep-3-1.el9")
    evidence = DependencyEvidence(
        architectures=(ArchitectureDependencyEvidence("x86_64", used, ("dep",)),),
        missing_architectures=frozenset(),
        installable_rpm_count=1,
    )

    async def discover(_request):
        return (reference,)

    async def stream(_package, _fix_version, _candidate_build_ids=()):
        return _stream(20)

    async def architectures(_build):
        return frozenset({"x86_64"})

    async def logs(_nevr, _architectures):
        return InstalledLogSet((InstalledLog("x86_64", "url", "log"),), frozenset())

    async def rpm_names(_build):
        return InstallableRpmSet(frozenset({"dep"}))

    async def inspect(_logs, _component, _rpms, _required_nevr):
        return evidence

    flexmock(verification).should_receive("_discover_references").replace_with(discover)
    flexmock(verification).should_receive("get_stream_builds").replace_with(stream)
    flexmock(verification).should_receive("_build_architectures").replace_with(architectures)
    flexmock(verification).should_receive("fetch_installed_package_logs").replace_with(logs)
    flexmock(verification).should_receive("get_installable_rpm_names").replace_with(rpm_names)
    flexmock(verification).should_receive("inspect_dependency_use").replace_with(inspect)

    outcome = await verify_package_built_with_fixed_dependency(_request(fixed))

    assert outcome.verdict == VerificationVerdict.ALREADY_FIXED
    assert outcome.used_dependency_nevr == used


@pytest.mark.asyncio
async def test_malformed_active_reference_does_not_override_fixed_evidence():
    fixed = _build("dep-2-1.el9", 100)
    selected = BuildReference("RHEL-2", "closed", "pkg-3-1.el9", build=_build("pkg-3-1.el9", 20))
    malformed_active = BuildReference(
        "RHEL-3",
        "active",
        None,
        problem=ReferenceProblem.MALFORMED,
        detail="invalid active Fixed in Build",
    )
    evidence = DependencyEvidence(
        architectures=(ArchitectureDependencyEvidence("x86_64", NEVR.from_string("dep-2-1.el9"), ("dep",)),),
        missing_architectures=frozenset(),
        installable_rpm_count=1,
    )

    async def discover(_request):
        return selected, malformed_active

    async def stream(_package, _fix_version, _candidate_build_ids=()):
        return _stream(20)

    async def architectures(_build):
        return frozenset({"x86_64"})

    async def logs(_nevr, _architectures):
        return InstalledLogSet((InstalledLog("x86_64", "url", "log"),), frozenset())

    async def rpm_names(_build):
        return InstallableRpmSet(frozenset({"dep"}))

    async def inspect(_logs, _component, _rpms, _required_nevr):
        return evidence

    flexmock(verification).should_receive("_discover_references").replace_with(discover)
    flexmock(verification).should_receive("get_stream_builds").replace_with(stream)
    flexmock(verification).should_receive("_build_architectures").replace_with(architectures)
    flexmock(verification).should_receive("fetch_installed_package_logs").replace_with(logs)
    flexmock(verification).should_receive("get_installable_rpm_names").replace_with(rpm_names)
    flexmock(verification).should_receive("inspect_dependency_use").replace_with(inspect)

    outcome = await verify_package_built_with_fixed_dependency(_request(fixed))

    assert outcome.verdict == VerificationVerdict.ALREADY_FIXED


@pytest.mark.asyncio
async def test_incomplete_rename_discovery_never_returns_rebuild_needed():
    fixed = _build("dep-2-1.el9", 100)
    selected = BuildReference("RHEL-2", "closed", "pkg-3-1.el9", build=_build("pkg-3-1.el9", 20))
    evidence = DependencyEvidence(
        architectures=(ArchitectureDependencyEvidence("x86_64", NEVR.from_string("dep-1-1.el9"), ("dep",)),),
        missing_architectures=frozenset(),
        installable_rpm_count=1,
        discovery_complete=False,
    )

    async def discover(_request):
        return (selected,)

    async def stream(_package, _fix_version, _candidate_build_ids=()):
        return _stream(20)

    async def architectures(_build):
        return frozenset({"x86_64"})

    async def logs(_nevr, _architectures):
        return InstalledLogSet((InstalledLog("x86_64", "url", "log"),), frozenset())

    async def rpm_names(_build):
        return InstallableRpmSet(frozenset({"dep"}))

    async def inspect(_logs, _component, _rpms, _required_nevr):
        return evidence

    flexmock(verification).should_receive("_discover_references").replace_with(discover)
    flexmock(verification).should_receive("get_stream_builds").replace_with(stream)
    flexmock(verification).should_receive("_build_architectures").replace_with(architectures)
    flexmock(verification).should_receive("fetch_installed_package_logs").replace_with(logs)
    flexmock(verification).should_receive("get_installable_rpm_names").replace_with(rpm_names)
    flexmock(verification).should_receive("inspect_dependency_use").replace_with(inspect)

    outcome = await verify_package_built_with_fixed_dependency(_request(fixed))

    assert outcome.verdict == VerificationVerdict.CLARIFICATION
    assert outcome.reason == verification.VerificationReason.DEPENDENCY_DISCOVERY_INCOMPLETE


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "evidence, expected_verdict, expected_reason",
    [
        (
            DependencyEvidence(
                (ArchitectureDependencyEvidence("x86_64", None, ()),),
                frozenset(),
                1,
            ),
            VerificationVerdict.REBUILD_NEEDED,
            None,
        ),
        (
            DependencyEvidence(
                (ArchitectureDependencyEvidence("x86_64", NEVR.from_string("dep-2-1.el9"), ("dep",)),),
                frozenset({"aarch64"}),
                1,
            ),
            VerificationVerdict.CLARIFICATION,
            verification.VerificationReason.PARTIAL_ARCHITECTURE_COVERAGE,
        ),
        (
            DependencyEvidence(
                (
                    ArchitectureDependencyEvidence("x86_64", NEVR.from_string("dep-2-1.el9"), ("dep",)),
                    ArchitectureDependencyEvidence("aarch64", NEVR.from_string("dep-3-1.el9"), ("dep",)),
                ),
                frozenset(),
                1,
            ),
            VerificationVerdict.CLARIFICATION,
            verification.VerificationReason.ARCHITECTURE_DEPENDENCY_CONFLICT,
        ),
        (
            DependencyEvidence(
                (ArchitectureDependencyEvidence("x86_64", NEVR.from_string("dep-2-1.el9"), ("dep",)),),
                frozenset(),
                2,
            ),
            VerificationVerdict.CLARIFICATION,
            verification.VerificationReason.SUBPACKAGE_MATCH_NEEDS_VERIFICATION,
        ),
    ],
)
async def test_dependency_evidence_decision_matrix(evidence, expected_verdict, expected_reason):
    fixed = _build("dep-2-1.el9", 100)
    reference = BuildReference("RHEL-2", "closed", "pkg-3-1.el9", build=_build("pkg-3-1.el9", 20))

    async def discover(_request):
        return (reference,)

    async def stream(_package, _fix_version, _candidate_build_ids=()):
        return _stream(20)

    async def architectures(_build):
        return frozenset({"x86_64"})

    async def logs(_nevr, _architectures):
        return InstalledLogSet((InstalledLog("x86_64", "url", "log"),), evidence.missing_architectures)

    async def rpm_names(_build):
        return InstallableRpmSet(frozenset({"dep"}))

    async def inspect(_logs, _component, _rpms, _required_nevr):
        return evidence

    flexmock(verification).should_receive("_discover_references").replace_with(discover)
    flexmock(verification).should_receive("get_stream_builds").replace_with(stream)
    flexmock(verification).should_receive("_build_architectures").replace_with(architectures)
    flexmock(verification).should_receive("fetch_installed_package_logs").replace_with(logs)
    flexmock(verification).should_receive("get_installable_rpm_names").replace_with(rpm_names)
    flexmock(verification).should_receive("inspect_dependency_use").replace_with(inspect)

    outcome = await verify_package_built_with_fixed_dependency(_request(fixed))

    assert outcome.verdict == expected_verdict
    assert outcome.reason == expected_reason


@pytest.mark.asyncio
async def test_dynamic_delivery_returns_not_directly_vulnerable():
    """An applicability-established dynamic consumer needs no buildroot evidence."""
    fixed = _build("dep-2-1.el9", 100)
    reference = BuildReference("RHEL-2", "closed", "pkg-3-1.el9", build=_build("pkg-3-1.el9", 20))

    async def discover(_request):
        return (reference,)

    flexmock(verification).should_receive("_discover_references").once().replace_with(discover)
    flexmock(verification).should_receive("get_stream_builds").never()
    flexmock(verification).should_receive("classify_dependency_consumption").never()
    flexmock(verification).should_receive("_build_architectures").never()
    flexmock(verification).should_receive("fetch_installed_package_logs").never()

    request = VerificationRequest(
        package="pkg",
        fix_version="rhel-9.4.z",
        fixed_dependency=fixed,
        available_tools=(),
        delivery=DeliveryMode.RUNTIME_SHARED_LIBRARY,
        dependency_component="dep",
    )
    outcome = await verify_package_built_with_fixed_dependency(request)

    assert outcome.verdict == VerificationVerdict.NOT_DIRECTLY_VULNERABLE
    assert outcome.reason == verification.VerificationReason.VULNERABLE_CODE_IN_DYNAMIC_DEPENDENCY
    assert outcome.report.references == (reference,)


@pytest.mark.asyncio
async def test_dynamic_delivery_bypasses_installed_pkgs_log_without_references():
    """Even with no build references at all, a dynamic consumer is not rebuilt."""
    fixed = _build("dep-2-1.el9", 100)

    async def discover(_request):
        return ()

    flexmock(verification).should_receive("_discover_references").once().replace_with(discover)
    flexmock(verification).should_receive("get_stream_builds").never()
    flexmock(verification).should_receive("_build_architectures").never()
    flexmock(verification).should_receive("fetch_installed_package_logs").never()

    request = VerificationRequest(
        package="pkg",
        fix_version="rhel-9.4.z",
        fixed_dependency=fixed,
        available_tools=(),
        delivery=DeliveryMode.RUNTIME_SHARED_LIBRARY,
        dependency_component="dep",
    )
    outcome = await verify_package_built_with_fixed_dependency(request)

    assert outcome.verdict == VerificationVerdict.NOT_DIRECTLY_VULNERABLE


@pytest.mark.asyncio
async def test_unknown_delivery_with_dynamic_spec_returns_not_directly_vulnerable(tmp_path):
    """Spec-only fallback: a dynamic soname match resolves without a consumer build.

    Only when the applicability agent explicitly assessed the header/ABI
    exposure as absent; the spec alone cannot rule it out."""
    fixed = _build("dep-2-1.el9", 100)

    async def discover(_request):
        return ()

    flexmock(verification).should_receive("_discover_references").once().replace_with(discover)
    flexmock(verification).should_receive("classify_dependency_consumption").once().replace_with(
        lambda **kwargs: LinkModeEvidence(LinkMode.DYNAMIC, dynamic_sonames=("libdep.so.3()(64bit)",))
    )
    flexmock(verification).should_receive("get_stream_builds").never()

    request = VerificationRequest(
        package="pkg",
        fix_version="rhel-9.4.z",
        fixed_dependency=fixed,
        available_tools=(),
        delivery=DeliveryMode.UNKNOWN,
        applicability_header_exposure=False,
        dependency_component="dep",
        spec_path=tmp_path / "pkg.spec",
    )
    outcome = await verify_package_built_with_fixed_dependency(request)

    assert outcome.verdict == VerificationVerdict.NOT_DIRECTLY_VULNERABLE
    assert outcome.reason == verification.VerificationReason.VULNERABLE_CODE_IN_DYNAMIC_DEPENDENCY
    assert outcome.details.linked_sonames == ("libdep.so.3()(64bit)",)
    assert "libdep.so.3()(64bit)" in outcome.report.describe()


@pytest.mark.asyncio
async def test_dynamic_spec_fallback_clarifies_without_header_assessment(tmp_path):
    """Without a header/ABI exposure assessment the fallback cannot close.

    The applicability agent may have failed or been skipped (or the request
    is not CVE-driven): the spec's sonames alone cannot rule out header or
    inline-code exposure, so the linkage evidence goes to a human."""
    fixed = _build("dep-2-1.el9", 100)

    async def discover(_request):
        return ()

    flexmock(verification).should_receive("_discover_references").once().replace_with(discover)
    flexmock(verification).should_receive("classify_dependency_consumption").once().replace_with(
        lambda **kwargs: LinkModeEvidence(LinkMode.DYNAMIC, dynamic_sonames=("libdep.so.3()(64bit)",))
    )
    flexmock(verification).should_receive("get_stream_builds").never()

    request = VerificationRequest(
        package="pkg",
        fix_version="rhel-9.4.z",
        fixed_dependency=fixed,
        available_tools=(),
        delivery=DeliveryMode.UNKNOWN,
        applicability_header_exposure=None,
        dependency_component="dep",
        spec_path=tmp_path / "pkg.spec",
    )
    outcome = await verify_package_built_with_fixed_dependency(request)

    assert outcome.verdict == VerificationVerdict.CLARIFICATION
    assert outcome.reason == verification.VerificationReason.HEADER_EXPOSURE_NOT_ASSESSED
    assert outcome.details.linked_sonames == ("libdep.so.3()(64bit)",)
    assert "libdep.so.3()(64bit)" in outcome.report.describe()


@pytest.mark.asyncio
async def test_spec_fallback_does_not_override_clarification(tmp_path):
    """Invalid/in-progress build references clarify; the spec cannot bypass that.

    The spec may be stale relative to the shipped build, so a clarification
    from build selection must be returned before the spec-only fallback runs.
    """
    fixed = _build("dep-2-1.el9", 100)
    # An accepted build plus a newer in-progress one → selection clarifies
    # (FIX_IN_PROGRESS_IN_STREAM).
    reference = BuildReference("RHEL-2", "closed", "pkg-3-1.el9", build=_build("pkg-3-1.el9", 20))

    async def discover(_request):
        return (
            reference,
            BuildReference("RHEL-3", "closed", "pkg-4-1.el9", build=_build("pkg-4-1.el9", 30)),
        )

    async def stream(_package, _fix_version, _candidate_build_ids=()):
        return _stream(20)

    flexmock(verification).should_receive("_discover_references").once().replace_with(discover)
    flexmock(verification).should_receive("get_stream_builds").once().replace_with(stream)
    flexmock(verification).should_receive("classify_dependency_consumption").never()

    request = VerificationRequest(
        package="pkg",
        fix_version="rhel-9.4.z",
        fixed_dependency=fixed,
        available_tools=(),
        delivery=DeliveryMode.UNKNOWN,
        dependency_component="dep",
        spec_path=tmp_path / "pkg.spec",
    )
    outcome = await verify_package_built_with_fixed_dependency(request)

    assert outcome.verdict == VerificationVerdict.CLARIFICATION
    assert outcome.reason == verification.VerificationReason.FIX_IN_PROGRESS_IN_STREAM


@pytest.mark.asyncio
async def test_unknown_delivery_dynamic_match_with_selected_consumer_build(tmp_path):
    """The classifier re-runs with the selected build's auto-generated Requires."""
    fixed = _build("dep-2-1.el9", 100)
    reference = BuildReference("RHEL-2", "closed", "pkg-3-1.el9", build=_build("pkg-3-1.el9", 20))

    async def discover(_request):
        return (reference,)

    async def stream(_package, _fix_version, _candidate_build_ids=()):
        return _stream(20)

    def classify(**kwargs):
        if kwargs.get("consumer_build") is None:
            return LinkModeEvidence(LinkMode.UNKNOWN)
        return LinkModeEvidence(LinkMode.DYNAMIC, dynamic_sonames=("libdep.so.3()(64bit)",))

    flexmock(verification).should_receive("_discover_references").once().replace_with(discover)
    flexmock(verification).should_receive("get_stream_builds").once().replace_with(stream)
    # Exactly one classification: with a selected consumer build the spec-only
    # pass is skipped — the build's RPM Requires take precedence.
    flexmock(verification).should_receive("classify_dependency_consumption").once().replace_with(classify)
    flexmock(verification).should_receive("_build_architectures").never()
    flexmock(verification).should_receive("fetch_installed_package_logs").never()

    request = VerificationRequest(
        package="pkg",
        fix_version="rhel-9.4.z",
        fixed_dependency=fixed,
        available_tools=(),
        delivery=DeliveryMode.UNKNOWN,
        dependency_component="dep",
        spec_path=tmp_path / "pkg.spec",
    )
    outcome = await verify_package_built_with_fixed_dependency(request)

    assert outcome.verdict == VerificationVerdict.NOT_DIRECTLY_VULNERABLE
    assert outcome.selected_issue_key == "RHEL-2"
    assert outcome.details.linked_sonames == ("libdep.so.3()(64bit)",)


@pytest.mark.asyncio
async def test_selected_build_evidence_is_not_overridden_by_spec(tmp_path):
    """The spec-only fallback never reruns once a consumer build was selected.

    A selected build whose RPMs show no (or an incompatible) link is
    authoritative: even with the header exposure assessed as absent, a
    possibly stale spec must not turn that into not-directly-vulnerable.
    """
    fixed = _build("dep-2-1.el9", 100)
    reference = BuildReference("RHEL-2", "closed", "pkg-3-1.el9", build=_build("pkg-3-1.el9", 20))
    evidence = DependencyEvidence(
        architectures=(ArchitectureDependencyEvidence("x86_64", None, ()),),
        missing_architectures=frozenset(),
        installable_rpm_count=1,
    )

    async def discover(_request):
        return (reference,)

    async def stream(_package, _fix_version, _candidate_build_ids=()):
        return _stream(20)

    def classify(**kwargs):
        assert kwargs.get("consumer_build") is not None, "spec-only pass must not run"
        return LinkModeEvidence(LinkMode.UNKNOWN)

    async def architectures(_build):
        return frozenset({"x86_64"})

    async def logs(_nevr, _architectures):
        return InstalledLogSet((InstalledLog("x86_64", "url", "log"),), frozenset())

    async def rpm_names(_build):
        return InstallableRpmSet(frozenset({"dep"}))

    async def inspect(_logs, _component, _rpms, _required_nevr):
        return evidence

    flexmock(verification).should_receive("_discover_references").once().replace_with(discover)
    flexmock(verification).should_receive("get_stream_builds").once().replace_with(stream)
    # Exactly one classification: with the selected consumer build. A second,
    # spec-only pass (consumer_build=None) must never run.
    flexmock(verification).should_receive("classify_dependency_consumption").once().replace_with(classify)
    flexmock(verification).should_receive("_build_architectures").once().replace_with(architectures)
    flexmock(verification).should_receive("fetch_installed_package_logs").once().replace_with(logs)
    flexmock(verification).should_receive("get_installable_rpm_names").once().replace_with(rpm_names)
    flexmock(verification).should_receive("inspect_dependency_use").once().replace_with(inspect)

    request = VerificationRequest(
        package="pkg",
        fix_version="rhel-9.4.z",
        fixed_dependency=fixed,
        available_tools=(),
        delivery=DeliveryMode.UNKNOWN,
        applicability_header_exposure=False,
        dependency_component="dep",
        spec_path=tmp_path / "pkg.spec",
    )
    outcome = await verify_package_built_with_fixed_dependency(request)

    assert outcome.verdict == VerificationVerdict.REBUILD_NEEDED


@pytest.mark.asyncio
async def test_compiled_in_delivery_keeps_existing_verdicts(tmp_path):
    """A compiled-in consumer goes through the normal buildroot verification."""
    fixed = _build("dep-2-1.el9", 100)
    reference = BuildReference("RHEL-2", "closed", "pkg-3-1.el9", build=_build("pkg-3-1.el9", 20))
    evidence = DependencyEvidence(
        architectures=(ArchitectureDependencyEvidence("x86_64", None, ()),),
        missing_architectures=frozenset(),
        installable_rpm_count=1,
    )

    async def discover(_request):
        return (reference,)

    async def stream(_package, _fix_version, _candidate_build_ids=()):
        return _stream(20)

    async def architectures(_build):
        return frozenset({"x86_64"})

    async def logs(_nevr, _architectures):
        return InstalledLogSet((InstalledLog("x86_64", "url", "log"),), frozenset())

    async def rpm_names(_build):
        return InstallableRpmSet(frozenset({"dep"}))

    async def inspect(_logs, _component, _rpms, _required_nevr):
        return evidence

    flexmock(verification).should_receive("_discover_references").once().replace_with(discover)
    flexmock(verification).should_receive("get_stream_builds").once().replace_with(stream)
    flexmock(verification).should_receive("classify_dependency_consumption").never()
    flexmock(verification).should_receive("_build_architectures").once().replace_with(architectures)
    flexmock(verification).should_receive("fetch_installed_package_logs").once().replace_with(logs)
    flexmock(verification).should_receive("get_installable_rpm_names").once().replace_with(rpm_names)
    flexmock(verification).should_receive("inspect_dependency_use").once().replace_with(inspect)

    request = VerificationRequest(
        package="pkg",
        fix_version="rhel-9.4.z",
        fixed_dependency=fixed,
        available_tools=(),
        delivery=DeliveryMode.COMPILED_IN,
        dependency_component="dep",
        spec_path=tmp_path / "pkg.spec",
    )
    outcome = await verify_package_built_with_fixed_dependency(request)

    assert outcome.verdict == VerificationVerdict.REBUILD_NEEDED


@pytest.mark.asyncio
async def test_unknown_delivery_without_spec_keeps_existing_verdicts():
    """Without a spec there is no deterministic fallback: the normal flow runs."""
    fixed = _build("dep-2-1.el9", 100)
    reference = BuildReference("RHEL-2", "closed", "pkg-3-1.el9", build=_build("pkg-3-1.el9", 20))
    evidence = DependencyEvidence(
        architectures=(ArchitectureDependencyEvidence("x86_64", None, ()),),
        missing_architectures=frozenset(),
        installable_rpm_count=1,
    )

    async def discover(_request):
        return (reference,)

    async def stream(_package, _fix_version, _candidate_build_ids=()):
        return _stream(20)

    async def architectures(_build):
        return frozenset({"x86_64"})

    async def logs(_nevr, _architectures):
        return InstalledLogSet((InstalledLog("x86_64", "url", "log"),), frozenset())

    async def rpm_names(_build):
        return InstallableRpmSet(frozenset({"dep"}))

    async def inspect(_logs, _component, _rpms, _required_nevr):
        return evidence

    flexmock(verification).should_receive("_discover_references").once().replace_with(discover)
    flexmock(verification).should_receive("get_stream_builds").once().replace_with(stream)
    flexmock(verification).should_receive("classify_dependency_consumption").never()
    flexmock(verification).should_receive("_build_architectures").once().replace_with(architectures)
    flexmock(verification).should_receive("fetch_installed_package_logs").once().replace_with(logs)
    flexmock(verification).should_receive("get_installable_rpm_names").once().replace_with(rpm_names)
    flexmock(verification).should_receive("inspect_dependency_use").once().replace_with(inspect)

    request = VerificationRequest(
        package="pkg",
        fix_version="rhel-9.4.z",
        fixed_dependency=fixed,
        available_tools=(),
        delivery=DeliveryMode.UNKNOWN,
        dependency_component="dep",
    )
    outcome = await verify_package_built_with_fixed_dependency(request)

    assert outcome.verdict == VerificationVerdict.REBUILD_NEEDED
