"""Classify how a package consumes a dependency: dynamic vs static/vendored.

The classifier combines spec-file signals (parsed with `specfile`) with Brew
RPM dependency metadata: a consumer that requires a soname the fixed
dependency provides is a dynamic (runtime shared library) consumer, so the
fix reaches it through the rebuilt shared object and no rebuild is needed.

Everything here is conservative: bundled/vendored/static markers are checked
before soname matching, and missing evidence (including an unparseable spec)
yields `UNKNOWN` (→ clarify), never a silent "not directly vulnerable".
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from functools import lru_cache
from pathlib import Path

import koji
from specfile import Specfile
from specfile.exceptions import SpecfileException
from specfile.tags import Tags

from ymir.common.brew import BrewBuild
from ymir.common.constants import BREWHUB_URL
from ymir.common.models import DeliveryMode

# A shared-library soname dependency, optionally carrying a symbol-version
# capability ("libfoo.so.1(FOO_1.2)(64bit)") and/or the 64bit qualifier.
# Versioned capabilities are retained and matched against the dependency's
# provides exactly: if the fixed library drops a symbol version the consumer
# requires, the capability no longer matches and no dynamic verdict is
# returned. ``base`` is the soname without capability or bitness qualifier,
# used to tell whether a requirement targets a library the dependency
# provides at all (only then may a missing capability veto a match — the
# consumer's other requirements are none of this dependency's business).
_SONAME_RE = re.compile(
    r"^(?P<base>lib[\w.+-]+\.so(\.\d+)*)"
    r"(\((?P<capability>[\w.+-]*)\))?"
    r"(\(64bit\))?$"
)
_VENDOR_TARBALL_RE = re.compile(r"vendor.*\.(tar|tgz|tar\.(gz|xz|bz2))$", re.IGNORECASE)

# Macro constructs RPM expands by EXECUTING code: ``%(... )`` runs a shell,
# ``%{lua:...}`` evaluates Lua, ``%{expand:...}`` re-expands its argument at
# use time (and can chain into the others), ``%{load:...}`` loads and
# evaluates an arbitrary macro file, and ``%include`` pulls in another file
# whose contents this raw-text scan would not see. Specs are read in-process
# in the agent worker — where the shared clone volume and credentials are
# mounted — so repository-controlled specs are scanned for these constructs
# before any macro expansion happens. A spec using them is never parsed
# (skipping %prep is not a security boundary): the classifier returns
# UNKNOWN and the ticket goes to a human.
_UNSAFE_SPEC_MACRO_RE = re.compile(r"%\(|%\{lua[:}]|%\{expand[:}]|%\{load[:}]|%include\s")

_BREW_LOOKUP_TIMEOUT_SECONDS = 10


class UnsafeSpecMacrosError(Exception):
    """A spec uses macro constructs whose expansion would execute code."""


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
    UNKNOWN instead of silently rebuilding or silently closing. Raises
    UnsafeSpecMacrosError when the spec uses macro constructs the classifier
    refuses to expand in-process (see _UNSAFE_SPEC_MACRO_RE).
    """
    dep = dependency_component.lower()
    bundled = vendored = static_br = devel_br = False
    sonames: set[str] = set()

    try:
        raw_text = spec_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    unsafe = _UNSAFE_SPEC_MACRO_RE.search(raw_text)
    if unsafe:
        raise UnsafeSpecMacrosError(
            f"{spec_path.name} uses {unsafe.group(0).strip()!r}, a macro construct RPM expands "
            "by executing code; refusing in-process analysis of this spec"
        )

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
                        # A tag inside a false conditional branch (e.g. %if 0)
                        # is not part of the package as built: its sonames and
                        # markers must not drive the verdict.
                        if not tag.valid:
                            continue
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


@lru_cache(maxsize=128)
def _cached_build_dep_names_by_arch(build_id: int, dep_type: int) -> dict[str, frozenset[str]]:
    """Fetch dependency names per RPM architecture for one build.

    Brew builds are immutable, so caching by build ID is safe forever; a
    verification run may inspect the same fixed dependency build more than
    once (spec-only pass and selected-build pass), and large builds issue
    one ``getRPMDeps`` call per RPM. Failed lookups raise and are not
    cached, so transient errors are retried on the next attempt.

    The architecture is kept with each set of names: a soname required on
    one architecture is only satisfied by the dependency's RPMs for the
    same architecture, so the classifier must not intersect them
    package-wide.
    """
    session = _koji_session()
    names_by_arch: dict[str, set[str]] = {}
    for rpm in session.listRPMs(buildID=build_id) or []:
        rpm_id = rpm.get("id")
        arch = rpm.get("arch")
        if rpm_id is None or not isinstance(arch, str) or arch in ("src", "noarch"):
            continue  # sources and architecture-independent RPMs carry no linkage
        for dep in session.getRPMDeps(rpm_id, depType=dep_type) or []:
            # Each dep: {'name': ..., 'version': ..., 'flags': ..., 'type': ...}
            name = dep.get("name") if isinstance(dep, dict) else None
            if isinstance(name, str):
                names_by_arch.setdefault(arch, set()).add(name)
    return {arch: frozenset(names) for arch, names in names_by_arch.items()}


def _build_dep_names_by_arch(build: BrewBuild | None, dep_type: int) -> dict[str, frozenset[str]]:
    """Return per-architecture dependency names from a build's binary RPMs.

    ``getRPM`` does not expose dependencies; ``getRPMDeps`` does. Use
    ``dep_type=koji.DEP_REQUIRE`` for requires and ``koji.DEP_PROVIDE`` for
    provides.
    """
    if build is None or build.build_id is None:
        return {}
    return _cached_build_dep_names_by_arch(build.build_id, dep_type)


def _keep_sonames(names: frozenset[str]) -> frozenset[str]:
    return frozenset(name for name in names if _SONAME_RE.match(name))


def _soname_base(name: str) -> str | None:
    """Strip the capability and bitness qualifier from a soname dependency."""
    match = _SONAME_RE.match(name)
    return match.group("base") if match else None


def _owned_by_component(soname: str, component: str | None) -> bool:
    """Best-effort attribution of a soname requirement to a component.

    A component Foo conventionally ships libraries whose soname stems start
    with libfoo (libfoo.so.1, libfoo-bar.so.2, libnss3.so for nss). When an
    update removes one such library entirely, it disappears from the fixed
    build's provides — including its base — so the capability check alone
    cannot reject it: this attribution closes that hole for the naming
    pattern. Ports where the library name bears no relation to the component
    (openssl → libssl/libcrypto) cannot be attributed this way and stay
    outside the check — documented in docs/not-directly-vulnerable.md. A
    false attribution rejects a verdict, never fabricates one, so the
    heuristic errs toward a human decision.
    """
    if not component:
        return False
    match = _SONAME_RE.match(soname)
    if not match:
        return False
    stem = match.group("base").split(".so", 1)[0]
    prefix = f"lib{component.lower()}"
    return stem == component.lower() or stem == prefix or stem.startswith(prefix)


def _sonames_by_arch(build: BrewBuild | None, dep_type: int) -> dict[str, frozenset[str]]:
    names_by_arch = _build_dep_names_by_arch(build, dep_type)
    result: dict[str, frozenset[str]] = {}
    for arch, names in names_by_arch.items():
        kept = _keep_sonames(names)
        if kept:
            result[arch] = kept
    return result


def get_build_required_sonames_by_arch(build: BrewBuild | None) -> dict[str, frozenset[str]]:
    """Auto-generated shared-library Requires of a build's RPMs, per architecture."""
    return _sonames_by_arch(build, koji.DEP_REQUIRE)


def get_build_provided_sonames_by_arch(build: BrewBuild) -> dict[str, frozenset[str]]:
    """Shared-library sonames provided by a build's RPMs, per architecture."""
    return _sonames_by_arch(build, koji.DEP_PROVIDE)


def get_build_required_sonames(build: BrewBuild | None) -> frozenset[str]:
    """Auto-generated shared-library Requires of a build's binary RPMs (all architectures)."""
    per_arch = get_build_required_sonames_by_arch(build)
    return frozenset().union(*per_arch.values()) if per_arch else frozenset()


def get_build_provided_sonames(build: BrewBuild) -> frozenset[str]:
    """Shared-library sonames provided by a build's binary RPMs (all architectures)."""
    per_arch = get_build_provided_sonames_by_arch(build)
    return frozenset().union(*per_arch.values()) if per_arch else frozenset()


def _unknown_after_devel_check(
    signals: SpecSignals, provided: frozenset[str], reasons: list[str]
) -> LinkModeEvidence:
    """Finish classification after soname matching found nothing conclusive."""
    if signals.devel_buildreq and not provided:
        # devel-only dependency with no runtime shared library: likely compiled in
        return LinkModeEvidence(
            LinkMode.UNKNOWN,
            reasons=(*reasons, "devel-only dependency; shared library not identified"),
        )
    return LinkModeEvidence(
        LinkMode.UNKNOWN,
        reasons=(*reasons, "no dynamic soname match and no static/vendored markers"),
    )


def classify_dependency_consumption(
    *,
    spec_path: Path | None,
    dependency_component: str,
    dependency_build: BrewBuild,
    consumer_build: BrewBuild | None = None,
) -> LinkModeEvidence:
    """Classify how a package consumes a dependency (see module docstring)."""
    reasons: list[str] = []
    try:
        signals = parse_spec_signals(spec_path, dependency_component) if spec_path else None
    except UnsafeSpecMacrosError as error:
        # Repository-controlled macro expansion must not run in the worker:
        # treat the consumption as unverified rather than parsing the spec.
        return LinkModeEvidence(LinkMode.UNKNOWN, reasons=(str(error),))

    if signals:
        if signals.bundled:
            return LinkModeEvidence(LinkMode.VENDORED, reasons=("spec declares Provides: bundled(...)",))
        if signals.vendored_tarball:
            return LinkModeEvidence(LinkMode.VENDORED, reasons=("spec ships a vendor tarball",))
        # A -static BuildRequires must win over any soname match: a package
        # can build one artifact against <dep>-static and another against the
        # shared library, and a dynamic verdict would skip the rebuild needed
        # to refresh the compiled-in copy.
        if signals.static_buildreq:
            return LinkModeEvidence(LinkMode.STATIC, reasons=("spec BuildRequires the -static subpackage",))

    # Without a parseable spec the static/vendored markers cannot be checked,
    # so a soname match alone must not yield a dynamic verdict.
    if signals is None:
        return LinkModeEvidence(
            LinkMode.UNKNOWN,
            reasons=("spec unavailable or unparseable; compiled-in use cannot be ruled out",),
        )

    provided_by_arch = get_build_provided_sonames_by_arch(dependency_build)
    provided = frozenset().union(*provided_by_arch.values()) if provided_by_arch else frozenset()

    # Preferred: the built consumer's auto-generated Requires sonames,
    # matched per architecture. A package-wide intersection would let one
    # architecture's match mask an architecture whose dependency RPMs do
    # not ship (or that compiles the dependency in): a dynamic verdict
    # requires a match on EVERY architecture with soname Requires.
    required_by_arch = get_build_required_sonames_by_arch(consumer_build) if consumer_build else {}
    if required_by_arch:
        linked: set[str] = set()
        for arch in sorted(required_by_arch):
            provided_here = provided_by_arch.get(arch, frozenset())
            match = provided_here & required_by_arch[arch]
            if not match:
                reasons.append(
                    f"consumer requires sonames on {arch} that the fixed dependency does not provide there"
                )
                return LinkModeEvidence(LinkMode.UNKNOWN, reasons=tuple(reasons))
            # A surviving match must not mask a dropped capability: every
            # consumer requirement that targets a soname the dependency
            # provides there must be satisfied in full. Without this, a
            # library keeping the bare soname but dropping a symbol version
            # would still look dynamically linked to a consumer requiring
            # both. A requirement completely REMOVED by the update vanishes
            # from the fixed build's provides — including its base — so it is
            # attributed by naming pattern (_owned_by_component) instead: a
            # dropped sibling library cannot ride along a surviving match.
            # Requirements of OTHER libraries are not this
            # dependency's business and never veto the verdict.
            provided_bases = {_soname_base(name) for name in provided_here}
            for required_name in sorted(required_by_arch[arch]):
                if (
                    _soname_base(required_name) in provided_bases
                    or _owned_by_component(required_name, dependency_component)
                ) and required_name not in provided_here:
                    reasons.append(
                        f"consumer requires {required_name} on {arch} but the fixed "
                        "dependency no longer provides it"
                    )
                    return LinkModeEvidence(LinkMode.UNKNOWN, reasons=tuple(reasons))
            linked |= match
        reasons.append(
            f"consumer requires sonames provided by the fixed dependency on all "
            f"architectures ({', '.join(sorted(required_by_arch))}): {', '.join(sorted(linked))}"
        )
        return LinkModeEvidence(
            LinkMode.DYNAMIC, dynamic_sonames=tuple(sorted(linked)), reasons=tuple(reasons)
        )

    if consumer_build is not None:
        # The selected build's RPMs require no sonames of the dependency on
        # any architecture: what shipped is authoritative. Even a spec that
        # still declares the Requires cannot claim a runtime link the
        # binaries do not have, so no spec fallback may run here.
        reasons.append("selected build's RPMs require no sonames of the fixed dependency")
        return _unknown_after_devel_check(signals, provided, reasons)

    # Fallback when there is no consumer build yet: spec-declared Requires
    # sonames, matched package-wide — spec declarations carry no
    # architecture information. The same capability-completeness rule as
    # above applies.
    required = signals.declared_sonames
    provided_bases = {_soname_base(name) for name in provided}
    dropped = sorted(
        name
        for name in required
        if (_soname_base(name) in provided_bases or _owned_by_component(name, dependency_component))
        and name not in provided
    )
    if dropped:
        reasons.append(
            f"spec requires capabilities the fixed dependency no longer provides: {', '.join(dropped)}"
        )
        return LinkModeEvidence(LinkMode.UNKNOWN, reasons=tuple(reasons))

    linked_package_wide = tuple(sorted(provided & required))
    if linked_package_wide:
        reasons.append(
            f"consumer requires sonames provided by the fixed dependency: {', '.join(linked_package_wide)}"
        )
        return LinkModeEvidence(LinkMode.DYNAMIC, dynamic_sonames=linked_package_wide, reasons=tuple(reasons))

    return _unknown_after_devel_check(signals, provided, reasons)
