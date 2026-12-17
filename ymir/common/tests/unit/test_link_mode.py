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
    link_mode._cached_build_dep_names_by_arch.cache_clear()
    yield
    link_mode._cached_build_dep_names_by_arch.cache_clear()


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


def _mock_brew_sonames(
    provided=frozenset(), required=frozenset(), provided_by_arch=None, required_by_arch=None
):
    """Mock Brew soname lookups for the classifier.

    ``provided``/``required`` are distributed onto the x86_64 architecture;
    pass the ``*_by_arch`` dicts explicitly for multi-arch scenarios.
    """
    provided_map = provided_by_arch if provided_by_arch is not None else {"x86_64": frozenset(provided)}
    required_map = required_by_arch if required_by_arch is not None else {"x86_64": frozenset(required)}
    flexmock(link_mode).should_receive("get_build_provided_sonames_by_arch").and_return(
        {arch: frozenset(names) for arch, names in provided_map.items()}
    )
    flexmock(link_mode).should_receive("get_build_required_sonames_by_arch").and_return(
        {arch: frozenset(names) for arch, names in required_map.items()}
    )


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


def test_partial_arch_coverage_is_unknown(tmp_path):
    """One architecture's soname match must not mask another's missing provider.

    If the dependency build does not ship RPMs for an architecture on which
    the consumer requires its soname, the dynamic verdict would leave that
    architecture unfixed — the package-wide verdict must be UNKNOWN so a
    human decides.
    """
    spec = _write_spec(tmp_path, BASE_SPEC)
    _mock_brew_sonames(
        provided_by_arch={"x86_64": {"libssl.so.3()(64bit)"}},
        required_by_arch={
            "x86_64": {"libssl.so.3()(64bit)"},
            "s390x": {"libssl.so.3()(64bit)"},
        },
    )

    evidence = classify_dependency_consumption(
        spec_path=spec,
        dependency_component="openssl",
        dependency_build=_build("openssl-3.2.2-1.el9", 1),
        consumer_build=_build("consumer-1.0-1.el9", 2),
    )

    assert evidence.mode == LinkMode.UNKNOWN
    assert any("s390x" in reason for reason in evidence.reasons)


def test_full_arch_coverage_is_dynamic(tmp_path):
    """A soname match for every consumer architecture yields a package-wide dynamic verdict."""
    spec = _write_spec(tmp_path, BASE_SPEC)
    _mock_brew_sonames(
        provided_by_arch={
            "x86_64": {"libssl.so.3()(64bit)"},
            "s390x": {"libssl.so.3()(64bit)"},
        },
        required_by_arch={
            "x86_64": {"libssl.so.3()(64bit)"},
            "s390x": {"libssl.so.3()(64bit)"},
        },
    )

    evidence = classify_dependency_consumption(
        spec_path=spec,
        dependency_component="openssl",
        dependency_build=_build("openssl-3.2.2-1.el9", 1),
        consumer_build=_build("consumer-1.0-1.el9", 2),
    )

    assert evidence.mode == LinkMode.DYNAMIC
    assert evidence.dynamic_sonames == ("libssl.so.3()(64bit)",)
    assert any("all architectures" in reason for reason in evidence.reasons)


def test_versioned_capability_requirement_is_matched_exactly(tmp_path):
    """A symbol-versioned soname requirement matches only while the capability exists."""
    spec = _write_spec(tmp_path, BASE_SPEC)
    _mock_brew_sonames(
        provided_by_arch={"x86_64": {"libdep.so.3(DEP_V2)(64bit)"}},
        required_by_arch={"x86_64": {"libdep.so.3(DEP_V2)(64bit)"}},
    )

    evidence = classify_dependency_consumption(
        spec_path=spec,
        dependency_component="dep",
        dependency_build=_build("dep-2-1.el9", 1),
        consumer_build=_build("consumer-1.0-1.el9", 2),
    )
    assert evidence.mode == LinkMode.DYNAMIC
    assert evidence.dynamic_sonames == ("libdep.so.3(DEP_V2)(64bit)",)

    # The fixed build keeps the soname but no longer provides the symbol
    # version the consumer requires: the capability no longer matches, so no
    # dynamic verdict may be returned.
    _mock_brew_sonames(
        provided_by_arch={"x86_64": {"libdep.so.3()(64bit)"}},
        required_by_arch={"x86_64": {"libdep.so.3(DEP_V2)(64bit)"}},
    )

    evidence = classify_dependency_consumption(
        spec_path=spec,
        dependency_component="dep",
        dependency_build=_build("dep-2-1.el9", 3),
        consumer_build=_build("consumer-1.0-1.el9", 2),
    )
    assert evidence.mode == LinkMode.UNKNOWN


def test_executing_macro_spec_is_never_parsed(tmp_path):
    """A spec whose macro expansion would execute code is not parsed in-process.

    The classifier runs in the agent worker (shared clone volume, credentials
    mounted): RPM expands ``%(...)`` through a shell, ``%{lua:...}`` through
    its Lua interpreter, and ``%{load:...}``/``%{expand:...}`` re-evaluate
    macro bodies — all before %prep is ever considered. Such specs yield
    UNKNOWN with an explanation instead of being handed to specfile.
    """
    unsafe_specs = {
        "shell expansion": BASE_SPEC.replace("Summary:", "Summary: %(echo Consumer package)\n# shell", 1),
        "lua": BASE_SPEC.replace("Summary:", "Summary: %{lua:print('x')}", 1),
        "load": BASE_SPEC.replace("Summary:", "Summary: %{load:/etc/macros}", 1),
        "expand": BASE_SPEC.replace("Summary:", "Summary: %{expand:%%{?x}}", 1),
    }
    _mock_brew_sonames(
        provided={"libssl.so.3()(64bit)"},
        required={"libssl.so.3()(64bit)"},
    )
    for label, content in unsafe_specs.items():
        spec = _write_spec(tmp_path, content)
        evidence = classify_dependency_consumption(
            spec_path=spec,
            dependency_component="openssl",
            dependency_build=_build("openssl-3.2.2-1.el9", 1),
            consumer_build=_build("consumer-1.0-1.el9", 2),
        )
        assert evidence.mode == LinkMode.UNKNOWN, label
        assert "refusing in-process analysis" in evidence.reasons[0], label
        # The refusal must happen before specfile is ever invoked: an attempt
        # would fail on the released Summary anyway, assert via the reason.
        assert "unparseable" not in evidence.reasons[0], label


def test_safe_parametrized_macros_are_parsed(tmp_path):
    """``%{?dist}`` and friends are safe to expand and must not trigger the guard."""
    spec = _write_spec(tmp_path, BASE_SPEC)  # Release: 1%{?dist}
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

    assert evidence.mode == LinkMode.DYNAMIC


def test_bare_match_cannot_mask_dropped_capability(tmp_path):
    """A surviving bare soname must not hide a dropped versioned capability.

    The consumer requires both the bare soname and a symbol-version
    capability of it; the fixed build keeps the soname but drops the symbol
    version. A nonempty intersection is not enough — the verdict must be
    UNKNOWN so a human decides.
    """
    spec = _write_spec(tmp_path, BASE_SPEC)
    _mock_brew_sonames(
        provided_by_arch={"x86_64": {"libssl.so.3()(64bit)"}},
        required_by_arch={"x86_64": {"libssl.so.3()(64bit)", "libssl.so.3(FOO_1.2)(64bit)"}},
    )

    evidence = classify_dependency_consumption(
        spec_path=spec,
        dependency_component="dep",
        dependency_build=_build("dep-2-1.el9", 1),
        consumer_build=_build("consumer-1.0-1.el9", 2),
    )
    assert evidence.mode == LinkMode.UNKNOWN
    assert any("libssl.so.3(FOO_1.2)(64bit)" in reason for reason in evidence.reasons)


def test_other_libraries_requirements_do_not_veto_a_match(tmp_path):
    """A missing capability of an unrelated library must not block the verdict."""
    spec = _write_spec(tmp_path, BASE_SPEC)
    _mock_brew_sonames(
        provided_by_arch={"x86_64": {"libssl.so.3()(64bit)"}},
        required_by_arch={
            "x86_64": {
                "libssl.so.3()(64bit)",
                # Required from libraries the fixed dependency does not provide
                # and whose names bear no relation to the "dep" component.
                "libother.so.1(OTHER_2)(64bit)",
            }
        },
    )

    evidence = classify_dependency_consumption(
        spec_path=spec,
        dependency_component="dep",
        dependency_build=_build("dep-2-1.el9", 1),
        consumer_build=_build("consumer-1.0-1.el9", 2),
    )
    assert evidence.mode == LinkMode.DYNAMIC


def test_removed_sibling_library_cannot_ride_along_a_match(tmp_path):
    """An update dropping one of the component's libraries is not compatible.

    The consumer requires two libraries of the dependency component; the
    fixed build keeps one (the surviving match) but removed the other
    entirely. The capability check alone cannot see the removed library —
    its base is gone from the provides too — so naming-pattern attribution
    must reject the update instead of recommending it.
    """
    spec = _write_spec(tmp_path, BASE_SPEC)
    _mock_brew_sonames(
        provided_by_arch={"x86_64": {"libdep.so.3()(64bit)"}},
        required_by_arch={"x86_64": {"libdep.so.3()(64bit)", "libdep-extra.so.1()(64bit)"}},
    )

    evidence = classify_dependency_consumption(
        spec_path=spec,
        dependency_component="dep",
        dependency_build=_build("dep-2-2.el9", 3),
        consumer_build=_build("consumer-1.0-1.el9", 2),
    )
    assert evidence.mode == LinkMode.UNKNOWN
    assert any("libdep-extra.so.1()(64bit)" in reason for reason in evidence.reasons)


def test_spec_declared_removed_library_is_unknown(tmp_path):
    """The spec-only path applies the same attribution without a consumer build."""
    spec = _write_spec(
        tmp_path,
        """
        Name:           consumer
        Version:        1.0
        Release:        1%{?dist}
        Summary:        Consumer package
        License:        MIT
        Source0:        consumer-1.0.tar.gz

        Requires:       libdep.so.3()(64bit)
        Requires:       libdep-extra.so.1()(64bit)

        %description
        Consumer package.

        %files
        """,
    )
    _mock_brew_sonames(provided={"libdep.so.3()(64bit)"}, required=frozenset())

    evidence = classify_dependency_consumption(
        spec_path=spec,
        dependency_component="dep",
        dependency_build=_build("dep-2-2.el9", 3),
        consumer_build=None,
    )
    assert evidence.mode == LinkMode.UNKNOWN
    assert any("libdep-extra.so.1()(64bit)" in reason for reason in evidence.reasons)


def test_attributed_soname_only_needs_no_base_in_provides(tmp_path):
    """A version-suffixed stem (nss-style naming) is attributed too.

    libnss3.so keeps no libnss-so-anything base in the provides of a build
    that removed it; the prefix rule still attributes it to the nss
    component.
    """
    spec = _write_spec(tmp_path, BASE_SPEC)
    _mock_brew_sonames(
        provided_by_arch={"x86_64": {"libnssutil3.so.0()(64bit)"}},
        required_by_arch={"x86_64": {"libnssutil3.so.0()(64bit)", "libnss3.so()(64bit)"}},
    )

    evidence = classify_dependency_consumption(
        spec_path=spec,
        dependency_component="nss",
        dependency_build=_build("nss-3.90-2.el9", 5),
        consumer_build=_build("consumer-1.0-1.el9", 2),
    )
    assert evidence.mode == LinkMode.UNKNOWN
    assert any("libnss3.so()(64bit)" in reason for reason in evidence.reasons)


def test_spec_cannot_override_shipped_build_without_soname_requires(tmp_path):
    """A selected build's RPMs are authoritative over spec declarations.

    The consumer build requires no sonames of the dependency at all, while
    the spec still declares a matching Requires: what shipped is a
    (potentially stale) spec's claim to the contrary.
    """
    spec = _write_spec(tmp_path, BASE_SPEC)  # declares Requires: libssl.so.3()(64bit)
    _mock_brew_sonames(
        provided={"libssl.so.3()(64bit)"},
        required_by_arch={},
    )

    evidence = classify_dependency_consumption(
        spec_path=spec,
        dependency_component="openssl",
        dependency_build=_build("openssl-3.2.2-1.el9", 1),
        consumer_build=_build("consumer-1.0-1.el9", 2),
    )
    assert evidence.mode == LinkMode.UNKNOWN
    assert any("selected build's RPMs require no sonames" in reason for reason in evidence.reasons)


def test_spec_declared_dropped_capability_is_unknown(tmp_path):
    """Spec-declared capability completeness applies without a consumer build too."""
    spec = _write_spec(
        tmp_path,
        """
        Name:           consumer
        Version:        1.0
        Release:        1%{?dist}
        Summary:        Consumer package
        License:        MIT
        Source0:        consumer-1.0.tar.gz

        Requires:       libssl.so.3()(64bit)
        Requires:       libssl.so.3(FOO_1.2)(64bit)

        %description
        Consumer package.

        %files
        """,
    )
    _mock_brew_sonames(provided={"libssl.so.3()(64bit)"}, required=frozenset())

    evidence = classify_dependency_consumption(
        spec_path=spec,
        dependency_component="openssl",
        dependency_build=_build("openssl-3.2.2-1.el9", 1),
        consumer_build=None,
    )
    assert evidence.mode == LinkMode.UNKNOWN
    assert any("no longer provides" in reason for reason in evidence.reasons)


def test_spec_declared_soname_fallback_without_consumer_build(tmp_path):
    """Without a consumer build, the spec's explicit Requires sonames are used."""
    spec = _write_spec(tmp_path, BASE_SPEC)
    _mock_brew_sonames(provided={"libssl.so.3()(64bit)"}, required=frozenset())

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
    session.should_receive("listRPMs").and_return(
        [
            {"id": 11, "arch": "x86_64"},
            {"id": 12, "arch": "x86_64"},
            {"id": 13, "arch": "s390x"},
            {"id": 14, "arch": "noarch"},
            {},
        ]
    )

    def get_rpms_deps(rpm_id, depType=None):
        if rpm_id == 14:
            raise AssertionError("noarch RPMs must not be scanned")
        assert rpm_id in (11, 12, 13), f"unexpected RPM id: {rpm_id}"
        return (
            [
                {
                    "name": "libssl.so.3()(64bit)",
                    "version": "",
                    "flags": 0,
                    "type": 0,
                },
                {"name": "rtld(GNU_HASH)", "version": "", "flags": 0, "type": 0},
                {"name": "openssl-libs", "version": "3.2.2", "flags": 8, "type": 0},
            ]
            if depType == link_mode.koji.DEP_REQUIRE
            else [
                {"name": "libconsumer.so.1()(64bit)", "version": "", "flags": 0, "type": 1},
                {"name": "consumer", "version": "1.0", "flags": 8, "type": 1},
            ]
        )

    session.should_receive("getRPMDeps").replace_with(get_rpms_deps)
    flexmock(link_mode.koji).should_receive("ClientSession").and_return(session)

    assert link_mode.get_build_required_sonames_by_arch(build) == {
        "x86_64": frozenset({"libssl.so.3()(64bit)"}),
        "s390x": frozenset({"libssl.so.3()(64bit)"}),
    }
    assert link_mode.get_build_provided_sonames_by_arch(build) == {
        "x86_64": frozenset({"libconsumer.so.1()(64bit)"}),
        "s390x": frozenset({"libconsumer.so.1()(64bit)"}),
    }
    # Package-level helpers aggregate every architecture.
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
    # src and noarch RPMs are skipped: they carry no linkage evidence.
    session.should_receive("listRPMs").and_return(
        [
            {"id": 21, "arch": "x86_64"},
            {"id": 22, "arch": "src"},
            {"id": 23, "arch": "noarch"},
        ]
    ).once()

    def get_rpms_deps(rpm_id, depType=None):
        if rpm_id == 21:
            return [{"name": "libssl.so.3()(64bit)", "version": "", "flags": 0, "type": 0}]
        raise AssertionError("src/noarch RPMs must not be scanned")

    session.should_receive("getRPMDeps").replace_with(get_rpms_deps).once()
    flexmock(link_mode.koji).should_receive("ClientSession").and_return(session)

    assert link_mode.get_build_required_sonames_by_arch(build) == {
        "x86_64": frozenset({"libssl.so.3()(64bit)"})
    }
    # The second lookup is served from the memoized per-arch result.
    assert link_mode.get_build_required_sonames_by_arch(build) == {
        "x86_64": frozenset({"libssl.so.3()(64bit)"})
    }


def test_link_mode_delivery_mapping():
    for mode, delivery in (
        (LinkMode.DYNAMIC, DeliveryMode.RUNTIME_SHARED_LIBRARY),
        (LinkMode.STATIC, DeliveryMode.COMPILED_IN),
        (LinkMode.VENDORED, DeliveryMode.COMPILED_IN),
        (LinkMode.BUNDLED_PREBUILT, DeliveryMode.BUNDLED_PREBUILT),
        (LinkMode.UNKNOWN, DeliveryMode.UNKNOWN),
    ):
        assert LinkModeEvidence(mode).delivery == delivery
