"""Classify how a package consumes a dependency: dynamic vs static/vendored.

The classifier combines spec-file signals (parsed with `specfile`) with Brew
RPM dependency metadata: a consumer that requires a soname the fixed
dependency provides is a dynamic (runtime shared library) consumer, so the
fix reaches it through the rebuilt shared object and no rebuild is needed.

Everything here is conservative: bundled/vendored markers are checked before
soname matching, and missing evidence yields `UNKNOWN` (→ clarify), never a
silent "not directly vulnerable".
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

import koji
from specfile import Specfile
from specfile.exceptions import SpecfileException
from specfile.tags import Tags

from ymir.common.brew import BrewBuild
from ymir.common.constants import BREWHUB_URL
from ymir.common.models import DeliveryMode

_SONAME_RE = re.compile(r"^lib[\w.+-]+\.so(\.\d+)*(?:\(\)\(64bit\))?$")
_VENDOR_TARBALL_RE = re.compile(r"vendor.*\.(tar|tgz|tar\.(gz|xz|bz2))$", re.IGNORECASE)

_BREW_LOOKUP_TIMEOUT_SECONDS = 10


class LinkMode(StrEnum):
    DYNAMIC = "dynamic"
    STATIC = "static"
    VENDORED = "vendored"
    BUNDLED_PREBUILT = "bundled_prebuilt"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class LinkModeEvidence:
    mode: LinkMode
    dynamic_sonames: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()

    @property
    def delivery(self) -> DeliveryMode:
        return {
            LinkMode.DYNAMIC: DeliveryMode.RUNTIME_SHARED_LIBRARY,
            LinkMode.STATIC: DeliveryMode.COMPILED_IN,
            LinkMode.VENDORED: DeliveryMode.COMPILED_IN,
            LinkMode.BUNDLED_PREBUILT: DeliveryMode.BUNDLED_PREBUILT,
            LinkMode.UNKNOWN: DeliveryMode.UNKNOWN,
        }[self.mode]


@dataclass(frozen=True, slots=True)
class SpecSignals:
    bundled: bool
    vendored_tarball: bool
    static_buildreq: bool
    devel_buildreq: bool
    declared_sonames: frozenset[str]


def parse_spec_signals(spec_path: Path, dependency_component: str) -> SpecSignals | None:
    """Read delivery-relevant signals from a spec file.

    Returns None when the spec cannot be parsed, so the caller can fall back to
    UNKNOWN instead of silently rebuilding or silently closing.
    """
    dep = dependency_component.lower()
    bundled = vendored = static_br = devel_br = False
    sonames: set[str] = set()

    try:
        # Path-based is the codebase convention for specs on disk; the clone is
        # disposable, so the context manager's save-on-exit is a harmless no-op
        # rewrite. force_parse tolerates missing sources; we only read tags here.
        with Specfile(spec_path, force_parse=True) as spec:
            with spec.sources() as sources:
                for source in sources:
                    location = source.expanded_location or source.location or ""
                    if _VENDOR_TARBALL_RE.search(location):
                        vendored = True

            with spec.sections() as sections:
                for section in sections:
                    if section.normalized_name != "package":
                        continue  # preamble and every %package subpackage
                    for tag in Tags.parse(section, context=spec):
                        name = tag.name.capitalize()  # Requires, Provides, Buildrequires
                        raw = tag.value or ""
                        try:
                            value = (tag.expanded_value or raw).strip()
                        except Exception:
                            value = raw.strip()
                        if name == "Provides" and re.match(
                            rf"bundled\({re.escape(dep)}(?:[/)\s=]|$)", value, re.IGNORECASE
                        ):
                            bundled = True
                        elif name == "Buildrequires":
                            if value == f"{dependency_component}-static":
                                static_br = True
                            elif value == f"{dependency_component}-devel":
                                devel_br = True
                        elif name == "Requires" and _SONAME_RE.match(value):
                            sonames.add(value)
    except (SpecfileException, OSError, ValueError):
        return None

    return SpecSignals(
        bundled=bundled,
        vendored_tarball=vendored,
        static_buildreq=static_br,
        devel_buildreq=devel_br,
        declared_sonames=frozenset(sonames),
    )


def _koji_session() -> koji.ClientSession:
    return koji.ClientSession(BREWHUB_URL, opts={"timeout": _BREW_LOOKUP_TIMEOUT_SECONDS})


def _build_dep_names(build: BrewBuild | None, dep_type: int) -> frozenset[str]:
    """Return dependency names of one type from a build's binary RPMs.

    ``getRPM`` does not expose dependencies; ``getRPMDeps`` does. Use
    ``dep_type=koji.DEP_REQUIRE`` for requires and ``koji.DEP_PROVIDE`` for
    provides.
    """
    if build is None or build.build_id is None:
        return frozenset()
    session = _koji_session()
    names: set[str] = set()
    for rpm in session.listRPMs(buildID=build.build_id) or []:
        rpm_id = rpm.get("id")
        if rpm_id is None:
            continue
        for dep in session.getRPMDeps(rpm_id, depType=dep_type) or []:
            # Each dep: {'name': ..., 'version': ..., 'flags': ..., 'type': ...}
            name = dep.get("name") if isinstance(dep, dict) else None
            if isinstance(name, str):
                names.add(name)
    return frozenset(names)


def get_build_required_sonames(build: BrewBuild | None) -> frozenset[str]:
    """Auto-generated shared-library Requires of a build's binary RPMs."""
    return frozenset(name for name in _build_dep_names(build, koji.DEP_REQUIRE) if _SONAME_RE.match(name))


def get_build_provided_sonames(build: BrewBuild) -> frozenset[str]:
    """Shared-library sonames provided by a build's binary RPMs."""
    return frozenset(name for name in _build_dep_names(build, koji.DEP_PROVIDE) if _SONAME_RE.match(name))


def classify_dependency_consumption(
    *,
    spec_path: Path | None,
    dependency_component: str,
    dependency_build: BrewBuild,
    consumer_build: BrewBuild | None = None,
) -> LinkModeEvidence:
    """Classify how a package consumes a dependency (see module docstring)."""
    reasons: list[str] = []
    signals = parse_spec_signals(spec_path, dependency_component) if spec_path else None

    if signals:
        if signals.bundled:
            return LinkModeEvidence(LinkMode.VENDORED, reasons=("spec declares Provides: bundled(...)",))
        if signals.vendored_tarball:
            return LinkModeEvidence(LinkMode.VENDORED, reasons=("spec ships a vendor tarball",))

    provided = get_build_provided_sonames(dependency_build)

    # Preferred: the built consumer's auto-generated Requires sonames.
    required = get_build_required_sonames(consumer_build)
    # Fallback when there is no consumer build yet: spec-declared Requires sonames.
    if not required and signals:
        required = signals.declared_sonames

    linked = tuple(sorted(provided & required))
    if linked:
        reasons.append(f"consumer requires sonames provided by the fixed dependency: {', '.join(linked)}")
        return LinkModeEvidence(LinkMode.DYNAMIC, dynamic_sonames=linked, reasons=tuple(reasons))

    if signals:
        if signals.static_buildreq:
            return LinkModeEvidence(LinkMode.STATIC, reasons=("spec BuildRequires the -static subpackage",))
        if signals.devel_buildreq and not provided:
            # devel-only dependency with no runtime shared library: likely compiled in
            return LinkModeEvidence(
                LinkMode.UNKNOWN, reasons=("devel-only dependency; shared library not identified",)
            )

    return LinkModeEvidence(
        LinkMode.UNKNOWN, reasons=("no dynamic soname match and no static/vendored markers",)
    )
