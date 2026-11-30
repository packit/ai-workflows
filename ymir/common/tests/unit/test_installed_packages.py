import pytest
from flexmock import flexmock
from specfile.utils import NEVR, NEVRA

import ymir.common.installed_packages as installed
from ymir.common.brew import BrewBuild, PermanentValidationError
from ymir.common.installed_packages import (
    InstallableRpmSet,
    InstalledLog,
    InstalledLogSet,
    inspect_dependency_use,
    parse_installed_packages,
)


def test_parse_installed_packages_rejects_invalid_rows():
    with pytest.raises(PermanentValidationError, match="invalid installed RPM record"):
        parse_installed_packages(
            "dep-libs-2:1.4-3.el9.x86_64 1 2 abc installed\nnot-an-rpm 1 2 abc installed\n"
        )


def test_parse_installed_packages_rejects_truncated_installed_rows():
    with pytest.raises(PermanentValidationError, match="malformed installed RPM row"):
        parse_installed_packages("other-1-1.el9.x86_64 1 2 abc installed\ndep-1-1.el9.x86_64 1 installed\n")


def test_parse_installed_packages_accepts_mock_four_field_rows():
    records = parse_installed_packages("dep-1-1.el9.x86_64 1 2 installed\n")

    assert records == (NEVRA.from_string("dep-1-1.el9.x86_64"),)


@pytest.mark.asyncio
async def test_dependency_inspection_deduplicates_source_lookup_across_architectures():
    binary = "dep-libs-2:1.4-3.el9.noarch"
    used = NEVR.from_string("dep-2:1.4-3.el9")
    logs = InstalledLogSet(
        logs=(
            InstalledLog("x86_64", "https://logs.test/x86_64", f"{binary} 1 2 abc installed\n"),
            InstalledLog("aarch64", "https://logs.test/aarch64", f"{binary} 1 2 abc installed\n"),
        ),
        missing_architectures=frozenset(),
    )

    async def resolve(binary_rpm, component):
        assert binary_rpm == NEVRA.from_string(binary)
        assert component == "dep"
        return used

    flexmock(installed).should_receive("resolve_source_nevr").once().replace_with(resolve)

    evidence = await inspect_dependency_use(logs, "dep", InstallableRpmSet(frozenset({"dep-libs"})))

    assert evidence.used_nevrs == frozenset({used})
    assert [item.used_nevr for item in evidence.architectures] == [used, used]
    assert evidence.matched_rpm_names == frozenset({"dep-libs"})


@pytest.mark.asyncio
async def test_dependency_inspection_discovers_renamed_binary_rpm_from_source_build():
    used = NEVR.from_string("dep-2-1.el9")
    logs = InstalledLogSet(
        logs=(
            InstalledLog(
                "x86_64",
                "https://logs.test/x86_64",
                "renamed-dep-2-1.el9.x86_64 1 2 abc installed\nunrelated-1-1.el9.x86_64 1 2 abc installed\n",
            ),
        ),
        missing_architectures=frozenset(),
    )

    async def resolve(binary_rpm, component):
        assert component == "dep"
        return used if binary_rpm.name == "renamed-dep" else None

    flexmock(installed).should_receive("resolve_source_nevr").twice().replace_with(resolve)

    evidence = await inspect_dependency_use(
        logs,
        "dep",
        InstallableRpmSet(frozenset({"old-dep"})),
        used,
    )

    assert evidence.used_nevrs == frozenset({used})
    assert evidence.matched_rpm_names == frozenset({"renamed-dep"})


@pytest.mark.asyncio
async def test_dependency_inspection_discovers_partial_binary_rename():
    old = NEVR.from_string("dep-1-1.el9")
    fixed = NEVR.from_string("dep-2-1.el9")
    logs = InstalledLogSet(
        logs=(
            InstalledLog(
                "x86_64",
                "https://logs.test/x86_64",
                "stable-dep-1-1.el9.x86_64 1 2 abc installed\nrenamed-dep-2-1.el9.x86_64 1 2 abc installed\n",
            ),
        ),
        missing_architectures=frozenset(),
    )

    async def resolve(binary_rpm, _component):
        return fixed if binary_rpm.name == "renamed-dep" else old

    flexmock(installed).should_receive("resolve_source_nevr").twice().replace_with(resolve)

    evidence = await inspect_dependency_use(
        logs,
        "dep",
        InstallableRpmSet(frozenset({"stable-dep"})),
        fixed,
    )

    assert evidence.used_nevrs == frozenset()
    assert set(evidence.architectures[0].conflicting_nevrs) == {old, fixed}
    assert evidence.matched_rpm_names == frozenset({"stable-dep", "renamed-dep"})
    assert evidence.discovery_complete is True


@pytest.mark.asyncio
async def test_fixed_known_rpm_skips_unrelated_buildroot_packages():
    fixed = NEVR.from_string("dep-2-1.el9")
    unrelated = "".join(f"unrelated-{index}-1-1.el9.x86_64 1 2 abc installed\n" for index in range(100))
    logs = InstalledLogSet(
        logs=(
            InstalledLog(
                "x86_64",
                "https://logs.test/x86_64",
                "stable-dep-2-1.el9.x86_64 1 2 abc installed\n" + unrelated,
            ),
        ),
        missing_architectures=frozenset(),
    )

    async def resolve(binary_rpm, _component):
        assert binary_rpm.name == "stable-dep"
        return fixed

    flexmock(installed).should_receive("resolve_source_nevr").once().replace_with(resolve)

    evidence = await inspect_dependency_use(
        logs,
        "dep",
        InstallableRpmSet(frozenset({"stable-dep"})),
        fixed,
    )

    assert evidence.used_nevrs == frozenset({fixed})
    assert evidence.matched_rpm_names == frozenset({"stable-dep"})
    assert evidence.discovery_complete is True


@pytest.mark.asyncio
async def test_old_known_rpm_requests_complete_rename_evidence():
    old = NEVR.from_string("dep-1-1.el9")
    fixed = NEVR.from_string("dep-2-1.el9")
    unrelated = "".join(f"unrelated-{index}-1-1.el9.x86_64 1 2 abc installed\n" for index in range(100))
    logs = InstalledLogSet(
        logs=(
            InstalledLog(
                "x86_64",
                "https://logs.test/x86_64",
                "stable-dep-1-1.el9.x86_64 1 2 abc installed\n" + unrelated,
            ),
        ),
        missing_architectures=frozenset(),
    )

    async def resolve(binary_rpm, _component):
        assert binary_rpm.name == "stable-dep"
        return old

    flexmock(installed).should_receive("resolve_source_nevr").once().replace_with(resolve)

    evidence = await inspect_dependency_use(
        logs,
        "dep",
        InstallableRpmSet(frozenset({"stable-dep"})),
        fixed,
    )

    assert evidence.used_nevrs == frozenset({old})
    assert evidence.discovery_complete is False


@pytest.mark.asyncio
async def test_rename_discovery_caps_total_brew_lookups(monkeypatch):
    fixed = NEVR.from_string("dep-2-1.el9")
    log_lines = "".join(f"candidate-{index}-1-1.el9.x86_64 1 2 abc installed\n" for index in range(3))
    logs = InstalledLogSet(
        logs=(InstalledLog("x86_64", "https://logs.test/x86_64", log_lines),),
        missing_architectures=frozenset(),
    )
    monkeypatch.setattr(installed, "_MAX_DEPENDENCY_RESOLUTION_RPMS", 2)

    async def unresolved(*_args):
        return None

    flexmock(installed).should_receive("resolve_source_nevr").never()

    evidence = await inspect_dependency_use(
        logs,
        "dep",
        InstallableRpmSet(frozenset({"old-dep"})),
        fixed,
    )

    assert evidence.discovery_complete is False
    assert evidence.used_nevrs == frozenset()


@pytest.mark.asyncio
async def test_rename_discovery_ignores_debug_only_dependency_rpms():
    logs = InstalledLogSet(
        logs=(
            InstalledLog(
                "x86_64",
                "https://logs.test/x86_64",
                "renamed-dep-debuginfo-2-1.el9.x86_64 1 2 abc installed\n",
            ),
        ),
        missing_architectures=frozenset(),
    )
    flexmock(installed).should_receive("resolve_source_nevr").never()

    evidence = await inspect_dependency_use(logs, "dep", InstallableRpmSet(frozenset({"old-dep"})))

    assert evidence.used_nevrs == frozenset()
    assert evidence.matched_rpm_names == frozenset()


@pytest.mark.asyncio
async def test_installable_rpm_names_rejects_lossy_brew_rows():
    build = BrewBuild({"name": "dep", "epoch": 0, "version": "1", "release": "1.el9", "build_id": 1})
    session = flexmock()
    session.should_receive("listRPMs").and_return([{"name": "dep", "arch": "x86_64"}, {}])
    flexmock(installed.koji).should_receive("ClientSession").with_args(
        installed.BREWHUB_URL,
        opts={"timeout": installed._BREW_LOOKUP_TIMEOUT_SECONDS},
    ).and_return(session)

    with pytest.raises(PermanentValidationError, match="Invalid RPM record"):
        await installed.get_installable_rpm_names(build)


@pytest.mark.asyncio
async def test_installable_rpm_names_excludes_nosrc_and_debug_variants():
    build = BrewBuild({"name": "dep", "epoch": 0, "version": "1", "release": "1.el9", "build_id": 1})
    session = flexmock()
    session.should_receive("listRPMs").and_return(
        [
            {"name": "dep", "arch": "x86_64"},
            {"name": "dep", "arch": "nosrc"},
            {"name": "kernel-debuginfo-common-x86_64", "arch": "x86_64"},
        ]
    )
    flexmock(installed.koji).should_receive("ClientSession").with_args(
        installed.BREWHUB_URL,
        opts={"timeout": installed._BREW_LOOKUP_TIMEOUT_SECONDS},
    ).and_return(session)

    result = await installed.get_installable_rpm_names(build)

    assert result.names == frozenset({"dep"})


@pytest.mark.asyncio
async def test_source_resolution_rejects_malformed_brew_response():
    session = flexmock()
    session.should_receive("getRPM").and_return({"not": "a list"})
    flexmock(installed.koji).should_receive("ClientSession").and_return(session)

    with pytest.raises(PermanentValidationError, match="Invalid Brew RPM response"):
        await installed.resolve_source_nevr(NEVRA.from_string("dep-1-1.el9.x86_64"), "dep")


@pytest.mark.asyncio
async def test_source_resolution_validates_full_matching_build_metadata():
    session = flexmock()
    session.should_receive("getRPM").and_return([{"epoch": 0, "build_id": 1}])
    session.should_receive("getBuild").and_return({"name": "dep"})
    flexmock(installed.koji).should_receive("ClientSession").and_return(session)

    with pytest.raises(PermanentValidationError, match="Invalid Brew source build"):
        await installed.resolve_source_nevr(NEVRA.from_string("dep-1-1.el9.x86_64"), "dep")
