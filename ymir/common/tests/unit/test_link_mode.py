"""Tests for the deterministic dependency link-mode classifier."""

from textwrap import dedent

import pytest
from flexmock import flexmock
from specfile.utils import NEVR

import ymir.common.link_mode as link_mode
from ymir.common.brew import BrewBuild
from ymir.common.link_mode import (
    LinkMode,
    LinkModeEvidence,
    classify_dependency_consumption,
    get_build_provided_sonames,
    get_build_required_sonames,
    parse_spec_signals,
)
from ymir.common.models import DeliveryMode


@pytest.fixture(autouse=True)
def _clear_dep_name_cache():
    """Brew dependency lookups are memoized by build ID; keep tests isolated."""
    link_mode._cached_build_dep_names.cache_clear()
    yield
    link_mode._cached_build_dep_names.cache_clear()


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


def _write_spec(tmp_path, content: str):
    spec = tmp_path / "consumer.spec"
    spec.write_text(dedent(content).lstrip())
    return spec


def _mock_brew_sonames(provided=frozenset(), required=frozenset()):
    flexmock(link_mode).should_receive("get_build_provided_sonames").and_return(frozenset(provided))
    flexmock(link_mode).should_receive("get_build_required_sonames").and_return(frozenset(required))


BASE_SPEC = """
    Name:           consumer
    Version:        1.0
    Release:        1%{?dist}
    Summary:        Consumer package
    License:        MIT

    Source0:        consumer-1.0.tar.gz

    BuildRequires:  openssl-devel
    Requires:       libssl.so.3()(64bit)

    %description
    Consumer package.

    %files
"""

BASE_SPEC_STATIC_AND_SHARED = """
    Name:           consumer
    Version:        1.0
    Release:        1%{?dist}
    Summary:        Consumer package
    License:        MIT

    Source0:        consumer-1.0.tar.gz

    BuildRequires:  openssl-devel
    BuildRequires:  openssl-static
    Requires:       libssl.so.3()(64bit)

    %description
    Consumer package.

    %files
"""


def test_bundled_provides_is_vendored(tmp_path):
    spec = _write_spec(
        tmp_path,
        """
        Name:           consumer
        Version:        1.0
        Release:        1%{?dist}
        Summary:        Consumer package
        License:        MIT
        Source0:        consumer-1.0.tar.gz

        Provides:       bundled(openssl)

        %description
        Consumer package.

        %files
        """,
    )

    signals = parse_spec_signals(spec, "openssl")

    assert signals is not None
    assert signals.bundled is True

    _mock_brew_sonames(provided={"libssl.so.3()(64bit)"}, required={"libssl.so.3()(64bit)"})
    evidence = classify_dependency_consumption(
        spec_path=spec,
        dependency_component="openssl",
        dependency_build=_build("openssl-3.2.2-1.el9", 1),
        consumer_build=_build("consumer-1.0-1.el9", 2),
    )
    # The bundled marker must win over a dynamic soname match.
    assert evidence.mode == LinkMode.VENDORED
    assert evidence.delivery == DeliveryMode.COMPILED_IN


def test_vendor_tarball_is_vendored(tmp_path):
    spec = _write_spec(
        tmp_path,
        """
        Name:           consumer
        Version:        1.0
        Release:        1%{?dist}
        Summary:        Consumer package
        License:        MIT
        Source0:        consumer-1.0.tar.gz
        Source1:        consumer-vendor-1.0.tar.xz

        %description
        Consumer package.

        %files
        """,
    )

    signals = parse_spec_signals(spec, "openssl")

    assert signals is not None
    assert signals.vendored_tarball is True

    _mock_brew_sonames()
    evidence = classify_dependency_consumption(
        spec_path=spec,
        dependency_component="openssl",
        dependency_build=_build("openssl-3.2.2-1.el9", 1),
    )
    assert evidence.mode == LinkMode.VENDORED


def test_static_buildrequires_is_static(tmp_path):
    spec = _write_spec(
        tmp_path,
        """
        Name:           consumer
        Version:        1.0
        Release:        1%{?dist}
        Summary:        Consumer package
        License:        MIT
        Source0:        consumer-1.0.tar.gz

        BuildRequires:  openssl-static

        %description
        Consumer package.

        %files
        """,
    )

    _mock_brew_sonames()
    evidence = classify_dependency_consumption(
        spec_path=spec,
        dependency_component="openssl",
        dependency_build=_build("openssl-3.2.2-1.el9", 1),
    )
    assert evidence.mode == LinkMode.STATIC
    assert evidence.delivery == DeliveryMode.COMPILED_IN


def test_static_buildrequires_wins_over_soname_match(tmp_path):
    """A mixed-link package (one artifact static, another dynamic) must rebuild.

    A dynamic verdict would skip the rebuild needed to refresh the
    compiled-in copy, so the -static marker takes precedence.
    """
    spec = _write_spec(tmp_path, BASE_SPEC_STATIC_AND_SHARED)

    _mock_brew_sonames(
        provided={"libssl.so.3()(64bit)"},
        required={"libssl.so.3()(64bit)"},
    )
    evidence = classify_dependency_consumption(
        spec_path=spec,
        dependency_component="openssl",
        dependency_build=_build("openssl-3.2.2-1.el9", 1),
        consumer_build=_build("consumer-1.0-1.el9", 2),
    )
    assert evidence.mode == LinkMode.STATIC


def test_soname_match_without_parseable_spec_is_unknown(tmp_path):
    """Without a spec the static/vendored markers cannot be checked.

    Even a consumer build whose RPM Requires match the dependency's sonames
    must not yield a dynamic verdict: the package may also compile the
    dependency in, and there is no spec to rule that out.
    """
    _mock_brew_sonames(
        provided={"libssl.so.3()(64bit)"},
        required={"libssl.so.3()(64bit)"},
    )
    evidence = classify_dependency_consumption(
        spec_path=None,
        dependency_component="openssl",
        dependency_build=_build("openssl-3.2.2-1.el9", 1),
        consumer_build=_build("consumer-1.0-1.el9", 2),
    )
    assert evidence.mode == LinkMode.UNKNOWN


def test_inactive_conditional_tags_are_ignored(tmp_path):
    """Sonames inside a false %if branch are not part of the built package."""
    spec = _write_spec(
        tmp_path,
        """
        Name:           consumer
        Version:        1.0
        Release:        1%{?dist}
        Summary:        Consumer package
        License:        MIT
        Source0:        consumer-1.0.tar.gz

        BuildRequires:  openssl-devel

        %ifarch i686
        Requires:       libssl.so.3()(64bit)
        %endif

        %if 0
        Requires:       libcrypto.so.3()(64bit)
        %endif

        %description
        Consumer package.

        %files
        """,
    )

    signals = parse_spec_signals(spec, "openssl")

    assert signals is not None
    assert signals.declared_sonames == frozenset()


def test_dynamic_soname_intersection(tmp_path):
    spec = _write_spec(tmp_path, BASE_SPEC)
    _mock_brew_sonames(
        provided={"libssl.so.3()(64bit)", "libcrypto.so.3()(64bit)"},
        required={"libssl.so.3()(64bit)", "libz.so.1()(64bit)"},
    )

    evidence = classify_dependency_consumption(
        spec_path=spec,
        dependency_component="openssl",
        dependency_build=_build("openssl-3.2.2-1.el9", 1),
        consumer_build=_build("consumer-1.0-1.el9", 2),
    )

    assert evidence.mode == LinkMode.DYNAMIC
    assert evidence.dynamic_sonames == ("libssl.so.3()(64bit)",)
    assert evidence.delivery == DeliveryMode.RUNTIME_SHARED_LIBRARY
    assert any("libssl.so.3" in reason for reason in evidence.reasons)


def test_spec_declared_soname_fallback_without_consumer_build(tmp_path):
    """Without a consumer build, the spec's explicit Requires sonames are used."""
    spec = _write_spec(tmp_path, BASE_SPEC)
    flexmock(link_mode).should_receive("get_build_provided_sonames").and_return(
        frozenset({"libssl.so.3()(64bit)"})
    )
    flexmock(link_mode).should_receive("get_build_required_sonames").and_return(frozenset())

    evidence = classify_dependency_consumption(
        spec_path=spec,
        dependency_component="openssl",
        dependency_build=_build("openssl-3.2.2-1.el9", 1),
        consumer_build=None,
    )

    assert evidence.mode == LinkMode.DYNAMIC
    assert evidence.dynamic_sonames == ("libssl.so.3()(64bit)",)


def test_devel_only_without_soname_is_unknown(tmp_path):
    spec = _write_spec(
        tmp_path,
        """
        Name:           consumer
        Version:        1.0
        Release:        1%{?dist}
        Summary:        Consumer package
        License:        MIT
        Source0:        consumer-1.0.tar.gz

        BuildRequires:  openssl-devel

        %description
        Consumer package.

        %files
        """,
    )
    # The dependency provides no shared-library sonames (e.g. a headers-only
    # or toolchain-only component), so the devel BuildRequires cannot be
    # resolved to a runtime library.
    _mock_brew_sonames()

    evidence = classify_dependency_consumption(
        spec_path=spec,
        dependency_component="openssl",
        dependency_build=_build("openssl-3.2.2-1.el9", 1),
    )

    assert evidence.mode == LinkMode.UNKNOWN
    assert evidence.delivery == DeliveryMode.UNKNOWN


def test_no_evidence_is_unknown(tmp_path):
    spec = _write_spec(
        tmp_path,
        """
        Name:           consumer
        Version:        1.0
        Release:        1%{?dist}
        Summary:        Consumer package
        License:        MIT
        Source0:        consumer-1.0.tar.gz

        %description
        Consumer package.

        %files
        """,
    )
    _mock_brew_sonames()

    evidence = classify_dependency_consumption(
        spec_path=spec,
        dependency_component="openssl",
        dependency_build=_build("openssl-3.2.2-1.el9", 1),
    )

    assert evidence.mode == LinkMode.UNKNOWN
    assert evidence.dynamic_sonames == ()


def test_unparseable_spec_is_unknown(tmp_path):
    spec = _write_spec(
        tmp_path,
        """
        Name:           consumer
        Version:        1.0
        Release:        1%{?dist}
        Summary:        Consumer package
        License:        MIT

        %description
        Consumer package.

        %if 0%{?fedora}
        Requires:       libssl.so.3()(64bit)
        """,
    )

    assert parse_spec_signals(spec, "openssl") is None

    _mock_brew_sonames()
    evidence = classify_dependency_consumption(
        spec_path=spec,
        dependency_component="openssl",
        dependency_build=_build("openssl-3.2.2-1.el9", 1),
    )
    assert evidence.mode == LinkMode.UNKNOWN


def test_missing_spec_file_is_unknown(tmp_path):
    assert parse_spec_signals(tmp_path / "does-not-exist.spec", "openssl") is None


def test_subpackage_provides_and_buildrequires_are_seen(tmp_path):
    spec = _write_spec(
        tmp_path,
        """
        Name:           consumer
        Version:        1.0
        Release:        1%{?dist}
        Summary:        Consumer package
        License:        MIT
        Source0:        consumer-1.0.tar.gz

        %package libs
        Summary:        Libraries
        Requires:       libfoo.so.1()(64bit)

        %package tools
        Summary:        Tools
        BuildRequires:  openssl-static
        Provides:       bundled(openssl)

        %description
        Consumer package.

        %description libs
        Libraries.

        %description tools
        Tools.

        %files libs
        %files tools
        """,
    )

    signals = parse_spec_signals(spec, "openssl")

    assert signals is not None
    assert signals.bundled is True
    assert signals.static_buildreq is True
    assert signals.declared_sonames == frozenset({"libfoo.so.1()(64bit)"})


def test_bundled_marker_for_other_component_is_ignored(tmp_path):
    """bundled(otherdep) must not count as bundling the target dependency."""
    spec = _write_spec(
        tmp_path,
        """
        Name:           consumer
        Version:        1.0
        Release:        1%{?dist}
        Summary:        Consumer package
        License:        MIT
        Source0:        consumer-1.0.tar.gz

        Provides:       bundled(otherdep)

        %description
        Consumer package.

        %files
        """,
    )

    signals = parse_spec_signals(spec, "openssl")

    assert signals is not None
    assert signals.bundled is False


def test_brew_soname_helpers_filter_and_map_rpm_deps():
    build = _build("consumer-1.0-1.el9", 7)
    session = flexmock()
    session.should_receive("listRPMs").and_return([{"id": 11}, {"id": 12}, {}])

    def get_rpms_deps(rpm_id, depType=None):
        if depType == link_mode.koji.DEP_REQUIRE:
            return [
                {"name": "libssl.so.3()(64bit)", "version": "", "flags": 0, "type": 0},
                {"name": "rtld(GNU_HASH)", "version": "", "flags": 0, "type": 0},
                {"name": "openssl-libs", "version": "3.2.2", "flags": 8, "type": 0},
            ]
        return [
            {"name": "libconsumer.so.1()(64bit)", "version": "", "flags": 0, "type": 1},
            {"name": "consumer", "version": "1.0", "flags": 8, "type": 1},
        ]

    session.should_receive("getRPMDeps").replace_with(get_rpms_deps)
    flexmock(link_mode.koji).should_receive("ClientSession").and_return(session)

    assert get_build_required_sonames(build) == frozenset({"libssl.so.3()(64bit)"})
    assert get_build_provided_sonames(build) == frozenset({"libconsumer.so.1()(64bit)"})


def test_brew_soname_helpers_tolerate_build_without_id():
    assert get_build_required_sonames(None) == frozenset()
    build = BrewBuild({"name": "dep", "epoch": 0, "version": "1", "release": "1.el9"})
    assert build.build_id is None
    assert get_build_provided_sonames(build) == frozenset()


def test_brew_dep_names_are_memoized_per_build():
    """The same build is not scanned twice (builds are immutable in Brew)."""
    build = _build("consumer-1.0-1.el9", 8)
    session = flexmock()
    session.should_receive("listRPMs").and_return([{"id": 21}]).once()

    def get_rpms_deps(rpm_id, depType=None):
        return [{"name": "libssl.so.3()(64bit)", "version": "", "flags": 0, "type": 0}]

    session.should_receive("getRPMDeps").replace_with(get_rpms_deps).once()
    flexmock(link_mode.koji).should_receive("ClientSession").and_return(session)

    assert get_build_required_sonames(build) == frozenset({"libssl.so.3()(64bit)"})
    assert get_build_required_sonames(build) == frozenset({"libssl.so.3()(64bit)"})


def test_link_mode_delivery_mapping():
    for mode, delivery in (
        (LinkMode.DYNAMIC, DeliveryMode.RUNTIME_SHARED_LIBRARY),
        (LinkMode.STATIC, DeliveryMode.COMPILED_IN),
        (LinkMode.VENDORED, DeliveryMode.COMPILED_IN),
        (LinkMode.BUNDLED_PREBUILT, DeliveryMode.BUNDLED_PREBUILT),
        (LinkMode.UNKNOWN, DeliveryMode.UNKNOWN),
    ):
        assert LinkModeEvidence(mode).delivery == delivery
