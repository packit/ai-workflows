"""Verify whether an existing package build used a fixed dependency.

For consumers whose only exposure to the vulnerable code is a dynamically
linked shared library (delivery mode ``runtime_shared_library``), the verdict
is ``not_directly_vulnerable``: the fix reaches the consumer at runtime
through the dependency's rebuilt shared object, so ``installed_pkgs.log``
(buildroot evidence) is deliberately bypassed — it says nothing about runtime
linkage.
"""

import asyncio
import logging
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from typing import Literal

import httpx
import koji
from beeai_framework.tools import Tool
from specfile.exceptions import SpecfileException
from specfile.utils import NEVR

from ymir.common.brew import (
    BrewBuild,
    PermanentValidationError,
    StreamBuildSet,
    TransientInfrastructureError,
    get_stream_builds,
    resolve_brew_build,
)
from ymir.common.constants import (
    BREWHUB_URL,
    FIXED_IN_BUILD_CUSTOM_FIELD,
    FIXED_IN_BUILD_JQL_FIELD,
)
from ymir.common.installed_packages import (
    DependencyEvidence,
    fetch_installed_package_logs,
    get_installable_rpm_names,
    inspect_dependency_use,
)
from ymir.common.link_mode import LinkMode, classify_dependency_consumption
from ymir.common.models import DeliveryMode
from ymir.common.utils import run_tool
from ymir.common.version_utils import get_fix_version_variants

logger = logging.getLogger(__name__)


class ReferenceProblem(StrEnum):
    MALFORMED = "malformed"
    UNPARSEABLE = "unparseable"
    NOT_FOUND = "not_found"
    INVALID_METADATA = "invalid_metadata"
    WRONG_PACKAGE = "wrong_package"


class StreamStatus(StrEnum):
    ACCEPTED = "accepted"
    IN_PROGRESS = "in_progress"
    NOT_IN_STREAM = "not_in_stream"


class VerificationVerdict(StrEnum):
    ALREADY_FIXED = "already_fixed"
    REBUILD_NEEDED = "rebuild_needed"
    NOT_DIRECTLY_VULNERABLE = "not_directly_vulnerable"
    CLARIFICATION = "clarification"


class VerificationReason(StrEnum):
    NO_BUILDS_FOUND = "no_builds_found"
    ACTIVE_BUILDS_NOT_CLOSED = "active_builds_not_closed"
    INVALID_BUILD_RECORDS = "invalid_build_records"
    INVALID_DEPENDENCY_EVIDENCE = "invalid_dependency_evidence"
    DEPENDENCY_DISCOVERY_INCOMPLETE = "dependency_discovery_incomplete"
    STREAM_VERIFICATION_UNAVAILABLE = "stream_verification_unavailable"
    BUILDS_NOT_IN_STREAM = "builds_not_in_stream"
    FIX_IN_PROGRESS_IN_STREAM = "fix_in_progress_in_stream"
    PARTIAL_ARCHITECTURE_COVERAGE = "partial_architecture_coverage"
    BUILT_AFTER_FIX_NO_INSTALLED_PKGS_LOG = "built_after_fix_no_installed_pkgs_log"
    TIMESTAMP_COMPARISON_FAILED = "timestamp_comparison_failed"
    UNRESOLVED_SUBPACKAGE_NEEDS_VERIFICATION = "unresolved_subpackage_needs_verification"
    SUBPACKAGE_MATCH_NEEDS_VERIFICATION = "subpackage_match_needs_verification"
    ARCHITECTURE_DEPENDENCY_CONFLICT = "architecture_dependency_conflict"
    VULNERABLE_CODE_IN_DYNAMIC_DEPENDENCY = "vulnerable_code_in_dynamic_dependency"
    HEADER_EXPOSURE_NOT_ASSESSED = "header_exposure_not_assessed"


@dataclass(frozen=True, slots=True)
class BuildReference:
    issue_key: str
    state: Literal["closed", "active"]
    raw_nvr: str | None
    requested_nevr: NEVR | None = None
    build: BrewBuild | None = None
    problem: ReferenceProblem | None = None
    detail: str | None = None
    stream_status: StreamStatus | None = None


@dataclass(frozen=True, slots=True)
class VerificationDetails:
    issues: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    rpm_names: tuple[str, ...] = ()
    references: tuple[str, ...] = ()
    linked_sonames: tuple[str, ...] = ()
    branch: str | None = None


@dataclass(frozen=True, slots=True)
class VerificationReport:
    references: tuple[BuildReference, ...]
    fixed_dependency: BrewBuild
    selected: BuildReference | None = None
    dependency_evidence: DependencyEvidence | None = None
    reason: VerificationReason | None = None
    linked_sonames: tuple[str, ...] = ()

    def describe(self, max_chars: int | None = None) -> str:
        """Render immutable evidence while retaining key facts under a size cap."""
        selected = (
            f"Selected build: {self.selected.issue_key}, {self.selected.build.nevr}"
            if self.selected and self.selected.build
            else "Selected build: none"
        )
        required = f"Required dependency: {self.fixed_dependency.nevr}"
        used = sorted(self.dependency_evidence.used_nevrs) if self.dependency_evidence else []
        observed = "Observed dependency: " + (", ".join(str(nevr) for nevr in used) or "not established")
        problems = [ref.detail for ref in self.references if ref.detail]
        fixed_lines = [selected, required, observed]
        if self.linked_sonames:
            fixed_lines.append("Linked libraries: " + ", ".join(self.linked_sonames))
        if self.reason:
            fixed_lines.append(f"Reason: {self.reason.value}")
        if problems:
            fixed_lines.append("Verification problems:")
            fixed_lines.extend(f"- {problem}" for problem in problems)
        candidate_lines = []
        for ref in self.references:
            resolved = (
                f"Brew NEVR {ref.build.nevr}, build ID {ref.build.build_id}" if ref.build else "not resolved"
            )
            stream = f", stream={ref.stream_status.value}" if ref.stream_status else ""
            candidate_lines.append(
                f"- {ref.issue_key} ({ref.state}), Fixed in Build: {ref.raw_nvr}; {resolved}{stream}"
            )

        def render(lines: list[str], omitted: int = 0) -> str:
            result = [*fixed_lines, "Referenced builds:", *lines]
            if omitted:
                result.append(f"({omitted} more build reference(s) omitted)")
            return "\n".join(result)

        text = render(candidate_lines)
        if max_chars is None or len(text) <= max_chars:
            return text
        kept: list[str] = []
        for line in candidate_lines:
            omitted = len(candidate_lines) - len(kept) - 1
            if len(render([*kept, line], omitted)) > max_chars:
                break
            kept.append(line)
        text = render(kept, len(candidate_lines) - len(kept))
        if len(text) <= max_chars:
            return text
        # The caller already omits reports below a minimum budget. Preserve the
        # leading decision evidence if unusually long service errors fill it.
        return text[:max_chars]


@dataclass(frozen=True, slots=True)
class VerificationOutcome:
    verdict: VerificationVerdict
    fixed_dependency: BrewBuild
    selected_reference: BuildReference | None = None
    used_dependency_nevr: NEVR | None = None
    reason: VerificationReason | None = None
    details: VerificationDetails = field(default_factory=VerificationDetails)
    report: VerificationReport | None = None

    @property
    def selected_issue_key(self) -> str | None:
        return self.selected_reference.issue_key if self.selected_reference else None

    @property
    def selected_nevr(self) -> NEVR | None:
        if self.selected_reference and self.selected_reference.build:
            return self.selected_reference.build.nevr
        return None


@dataclass(frozen=True, slots=True)
class VerificationRequest:
    package: str
    fix_version: str
    fixed_dependency: BrewBuild
    available_tools: tuple[Tool, ...]
    jira_issue: str | None = None
    downstream_component: str | None = None
    # Source-aware delivery verdict from the applicability agent (if available).
    delivery: DeliveryMode = DeliveryMode.UNKNOWN
    # Header/ABI exposure assessment from the applicability agent: True/False
    # when the agent assessed it, None when it was not assessed at all (agent
    # failure, skipped check, non-CVE request). The spec-only fallback must not
    # terminate a ticket without it.
    applicability_header_exposure: bool | None = None
    # Needed for the deterministic fallback classification inside the verifier.
    dependency_component: str | None = None
    spec_path: Path | None = None


def _parse_reference(issue: object, state: Literal["closed", "active"]) -> BuildReference:
    if not isinstance(issue, dict):
        return BuildReference(
            "<missing-key>",
            state,
            None,
            problem=ReferenceProblem.MALFORMED,
            detail=f"Jira returned a non-object issue row: {type(issue)}",
        )
    issue_key = issue.get("key")
    if not isinstance(issue_key, str) or not issue_key:
        return BuildReference(
            "<missing-key>",
            state,
            None,
            problem=ReferenceProblem.MALFORMED,
            detail="Jira returned an issue row without a valid key",
        )
    fields = issue.get("fields")
    if not isinstance(fields, dict):
        return BuildReference(
            issue_key,
            state,
            None,
            problem=ReferenceProblem.MALFORMED,
            detail=f"{issue_key}: Jira fields are missing or invalid",
        )
    value = fields.get(FIXED_IN_BUILD_CUSTOM_FIELD)
    if not isinstance(value, str) or not value.strip():
        return BuildReference(
            issue_key,
            state,
            None,
            problem=ReferenceProblem.MALFORMED,
            detail=f"{issue_key}: Fixed in Build is missing or not a string",
        )
    raw_nvr = value.strip()
    try:
        requested_nevr = NEVR.from_string(raw_nvr)
    except (SpecfileException, ValueError) as error:
        return BuildReference(
            issue_key,
            state,
            raw_nvr,
            problem=ReferenceProblem.UNPARSEABLE,
            detail=f"{issue_key} ({raw_nvr}): invalid Brew NVR: {error}",
        )
    return BuildReference(issue_key, state, raw_nvr, requested_nevr=requested_nevr)


async def _resolve_reference(reference: BuildReference, package: str) -> BuildReference:
    if reference.problem or reference.requested_nevr is None:
        return reference
    try:
        build = await resolve_brew_build(reference.requested_nevr)
    except PermanentValidationError as error:
        return replace(
            reference,
            problem=ReferenceProblem.INVALID_METADATA,
            detail=f"{reference.issue_key} ({reference.raw_nvr}): {error}",
        )
    if build is None:
        return replace(
            reference,
            problem=ReferenceProblem.NOT_FOUND,
            detail=f"{reference.issue_key} ({reference.raw_nvr}): build not found in Brew",
        )
    if build.build_id is None:
        return replace(
            reference,
            build=build,
            problem=ReferenceProblem.INVALID_METADATA,
            detail=f"{reference.issue_key} ({reference.raw_nvr}): Brew build has no build ID",
        )
    if build.nevr.name != package:
        return replace(
            reference,
            build=build,
            problem=ReferenceProblem.WRONG_PACKAGE,
            detail=(
                f"{reference.issue_key} ({reference.raw_nvr}): Brew package "
                f"{build.nevr.name!r} does not match {package!r}"
            ),
        )
    return replace(reference, build=build)


async def _discover_references(request: VerificationRequest) -> tuple[BuildReference, ...]:
    escaped_versions = [value.replace('"', '\\"') for value in get_fix_version_variants(request.fix_version)]
    versions = ", ".join(f'"{value}"' for value in escaped_versions)
    package = request.package.replace("\\", "\\\\").replace('"', '\\"')
    stream_clause = ""
    if request.downstream_component and "/" in request.downstream_component:
        component = request.downstream_component.replace("\\", "\\\\").replace('"', '\\"')
        stream_clause = f' AND cf[10669] = "{component}"'
    base = f'project = RHEL AND component = "{package}" AND fixVersion in ({versions})'
    closed_jql = (
        base
        + ' AND status in (Closed, Done, Resolved) AND resolution in ("Done", "Done-Errata")'
        + f" AND {FIXED_IN_BUILD_JQL_FIELD} IS NOT EMPTY{stream_clause}"
    )
    active_jql = (
        base
        + " AND status not in (Closed, Done, Resolved)"
        + f" AND {FIXED_IN_BUILD_JQL_FIELD} IS NOT EMPTY{stream_clause}"
    )

    async def search(jql: str) -> list[dict]:
        try:
            result = await run_tool(
                "search_jira_issues",
                available_tools=list(request.available_tools),
                jql=jql,
                fields=["key", FIXED_IN_BUILD_CUSTOM_FIELD],
                max_results=50,
                fetch_all=True,
            )
        except Exception as error:
            raise TransientInfrastructureError(f"Jira build query failed: {error}") from error
        if not isinstance(result, list):
            raise TransientInfrastructureError(f"Invalid Jira build-query response: {type(result)}")
        return result

    closed_rows, active_rows = await asyncio.gather(search(closed_jql), search(active_jql))
    references = tuple(
        ref
        for state, rows in (("closed", closed_rows), ("active", active_rows))
        for issue in rows
        for ref in (_parse_reference(issue, state),)
    )
    resolved = await asyncio.gather(*(_resolve_reference(ref, request.package) for ref in references))
    return tuple(resolved)


def _classify_stream(reference: BuildReference, stream: StreamBuildSet) -> BuildReference:
    if reference.build is None or reference.build.build_id is None:
        return reference
    build_id = reference.build.build_id
    if build_id in stream.accepted_build_ids:
        status = StreamStatus.ACCEPTED
    elif build_id in stream.in_progress_build_ids:
        status = StreamStatus.IN_PROGRESS
    else:
        status = StreamStatus.NOT_IN_STREAM
    return replace(reference, stream_status=status)


def _outcome(
    request: VerificationRequest,
    references: tuple[BuildReference, ...],
    verdict: VerificationVerdict,
    *,
    selected: BuildReference | None = None,
    used_dependency_nevr: NEVR | None = None,
    reason: VerificationReason | None = None,
    details: VerificationDetails | None = None,
    dependency_evidence: DependencyEvidence | None = None,
) -> VerificationOutcome:
    report = VerificationReport(
        references=references,
        fixed_dependency=request.fixed_dependency,
        selected=selected,
        dependency_evidence=dependency_evidence,
        reason=reason,
        linked_sonames=details.linked_sonames if details is not None else (),
    )
    return VerificationOutcome(
        verdict=verdict,
        fixed_dependency=request.fixed_dependency,
        selected_reference=selected,
        used_dependency_nevr=used_dependency_nevr,
        reason=reason,
        details=details if details is not None else VerificationDetails(),
        report=report,
    )


def _select_build(
    request: VerificationRequest,
    references: tuple[BuildReference, ...],
    stream: StreamBuildSet,
) -> VerificationOutcome | BuildReference:
    closed = tuple(
        ref for ref in references if ref.state == "closed" and ref.problem != ReferenceProblem.WRONG_PACKAGE
    )
    active = tuple(
        ref for ref in references if ref.state == "active" and ref.problem != ReferenceProblem.WRONG_PACKAGE
    )
    closed_problems = tuple(ref for ref in closed if ref.problem)
    has_valid_closed_build = any(ref.build is not None and ref.problem is None for ref in closed)
    wrong_package_refs = tuple(
        ref for ref in references if ref.state == "closed" and ref.problem == ReferenceProblem.WRONG_PACKAGE
    )
    if wrong_package_refs and not has_valid_closed_build and not closed_problems:
        return _outcome(
            request,
            references,
            VerificationVerdict.CLARIFICATION,
            reason=VerificationReason.INVALID_BUILD_RECORDS,
            details=VerificationDetails(issues=tuple(ref.issue_key for ref in wrong_package_refs)),
        )
    if closed_problems:
        return _outcome(
            request,
            references,
            VerificationVerdict.CLARIFICATION,
            reason=VerificationReason.INVALID_BUILD_RECORDS,
            details=VerificationDetails(issues=tuple(ref.issue_key for ref in closed_problems)),
        )
    accepted = [ref for ref in closed if ref.stream_status == StreamStatus.ACCEPTED and ref.build]
    if accepted:
        selected = max(accepted, key=lambda ref: ref.build.nevr)
        newer_in_progress = [
            ref
            for ref in closed
            if ref.stream_status == StreamStatus.IN_PROGRESS
            and ref.build
            and ref.build.nevr > selected.build.nevr
        ]
        if newer_in_progress:
            candidate = max(newer_in_progress, key=lambda ref: ref.build.nevr)
            return _outcome(
                request,
                references,
                VerificationVerdict.CLARIFICATION,
                selected=candidate,
                reason=VerificationReason.FIX_IN_PROGRESS_IN_STREAM,
                details=VerificationDetails(tags=stream.in_progress_tags, branch=stream.branch),
            )
        return selected
    in_progress = [ref for ref in closed if ref.stream_status == StreamStatus.IN_PROGRESS and ref.build]
    if in_progress:
        selected = max(in_progress, key=lambda ref: ref.build.nevr)
        return _outcome(
            request,
            references,
            VerificationVerdict.CLARIFICATION,
            selected=selected,
            reason=VerificationReason.FIX_IN_PROGRESS_IN_STREAM,
            details=VerificationDetails(tags=stream.in_progress_tags, branch=stream.branch),
        )
    relevant_active = [
        ref
        for ref in active
        if ref.stream_status in (StreamStatus.ACCEPTED, StreamStatus.IN_PROGRESS) or ref.problem
    ]
    if relevant_active:
        return _outcome(
            request,
            references,
            VerificationVerdict.CLARIFICATION,
            reason=VerificationReason.ACTIVE_BUILDS_NOT_CLOSED,
            details=VerificationDetails(issues=tuple(ref.issue_key for ref in relevant_active)),
        )
    out_of_stream = [ref for ref in closed if ref.stream_status == StreamStatus.NOT_IN_STREAM]
    if out_of_stream:
        return _outcome(
            request,
            references,
            VerificationVerdict.CLARIFICATION,
            reason=VerificationReason.BUILDS_NOT_IN_STREAM,
            details=VerificationDetails(
                references=tuple(f"{ref.issue_key} ({ref.raw_nvr})" for ref in out_of_stream),
                branch=stream.branch,
            ),
        )
    return _outcome(request, references, VerificationVerdict.REBUILD_NEEDED)


async def _build_architectures(build: BrewBuild) -> frozenset[str]:
    if build.build_id is None:
        raise PermanentValidationError(f"Brew build {build.nevr} has no build ID")
    try:
        rpms = await asyncio.to_thread(
            koji.ClientSession(BREWHUB_URL, opts={"timeout": 10}).listRPMs,
            buildID=build.build_id,
        )
    except (koji.GenericError, httpx.HTTPError, ConnectionError, OSError, TimeoutError) as error:
        raise TransientInfrastructureError(
            f"Failed to list architectures for {build.nevr}: {error}"
        ) from error
    if not isinstance(rpms, list):
        raise PermanentValidationError(f"Invalid RPM list response for {build.nevr}")
    if not rpms:
        raise PermanentValidationError(f"Build {build.nevr} produced no RPM records")
    architectures: set[str] = set()
    has_noarch = False
    for rpm in rpms:
        if not isinstance(rpm, dict) or not isinstance(rpm.get("arch"), str):
            raise PermanentValidationError(f"Invalid RPM architecture record for {build.nevr}: {rpm!r}")
        arch = rpm["arch"]
        if arch in ("src", "nosrc"):
            continue
        if arch == "noarch":
            has_noarch = True
        else:
            architectures.add(arch)
    if architectures:
        return frozenset(architectures)
    if has_noarch:
        return frozenset({"noarch"})
    raise PermanentValidationError(f"Build {build.nevr} produced no binary RPM architectures")


def _newer_active_references(
    references: tuple[BuildReference, ...], selected: BuildReference
) -> tuple[BuildReference, ...]:
    return tuple(
        ref
        for ref in references
        if ref.state == "active"
        and ref.build
        and ref.stream_status in (StreamStatus.ACCEPTED, StreamStatus.IN_PROGRESS)
        and ref.build.nevr > selected.build.nevr
    )


async def verify_package_built_with_fixed_dependency(
    request: VerificationRequest,
) -> VerificationOutcome:
    """Verify a package build and preserve retry semantics for unexpected failures."""
    try:
        return await _verify_package_built_with_fixed_dependency(request)
    except TransientInfrastructureError:
        raise
    except Exception as error:
        raise TransientInfrastructureError(
            f"Build verification failed for {request.package} in {request.fix_version}: {error}"
        ) from error


async def _verify_package_built_with_fixed_dependency(
    request: VerificationRequest,
) -> VerificationOutcome:
    """Return a typed verdict based on Jira, Brew stream membership and build logs."""
    references = await _discover_references(request)

    # 1a. Applicability already established a dynamic consumer: the fix
    # reaches the package through the dependency's shared object, so no
    # rebuild is needed regardless of build references.
    if request.delivery == DeliveryMode.RUNTIME_SHARED_LIBRARY:
        return _outcome(
            request,
            references,
            VerificationVerdict.NOT_DIRECTLY_VULNERABLE,
            reason=VerificationReason.VULNERABLE_CODE_IN_DYNAMIC_DEPENDENCY,
        )

    selected: BuildReference | None = None
    selection_outcome: VerificationOutcome | None = None
    if references:
        try:
            candidate_build_ids = tuple(
                ref.build.build_id
                for ref in references
                if ref.build is not None and ref.build.build_id is not None
            )
            stream = await get_stream_builds(request.package, request.fix_version, candidate_build_ids)
        except PermanentValidationError as error:
            invalid = BuildReference(
                issue_key=request.jira_issue or "verification",
                state="closed",
                raw_nvr=None,
                problem=ReferenceProblem.INVALID_METADATA,
                detail=str(error),
            )
            return _outcome(
                request,
                (*references, invalid),
                VerificationVerdict.CLARIFICATION,
                reason=VerificationReason.STREAM_VERIFICATION_UNAVAILABLE,
            )
        references = tuple(_classify_stream(ref, stream) for ref in references)
        selected_or_outcome = _select_build(request, references, stream)
        if isinstance(selected_or_outcome, VerificationOutcome):
            # Spec declarations must not override a clarification: invalid Jira
            # build references are a data problem a human needs to fix, and the
            # spec may also be stale relative to the shipped build.
            if selected_or_outcome.verdict != VerificationVerdict.REBUILD_NEEDED:
                return selected_or_outcome
            selection_outcome = selected_or_outcome
        else:
            selected = selected_or_outcome

            # 2. Run the deterministic classifier with the selected consumer
            # build so its auto-generated RPM Requires sonames are included
            # (the spec may not declare them explicitly). LinkMode.STATIC /
            # VENDORED / UNKNOWN fall through to the normal path below.
            # Unlike the spec-only fallback below, this path may terminate the
            # ticket without a header-exposure assessment: the selected build's
            # own auto-generated Requires are evidence about what actually
            # shipped, and the residual inline-code risk is documented as a
            # limitation of the deterministic layer.
            if (
                request.delivery == DeliveryMode.UNKNOWN
                and request.dependency_component
                and request.spec_path
                and selected.build
            ):
                evidence = await asyncio.to_thread(
                    classify_dependency_consumption,
                    spec_path=request.spec_path,
                    dependency_component=request.dependency_component,
                    dependency_build=request.fixed_dependency,
                    consumer_build=selected.build,
                )
                if evidence.mode == LinkMode.DYNAMIC:
                    return _outcome(
                        request,
                        references,
                        VerificationVerdict.NOT_DIRECTLY_VULNERABLE,
                        selected=selected,
                        reason=VerificationReason.VULNERABLE_CODE_IN_DYNAMIC_DEPENDENCY,
                        details=VerificationDetails(linked_sonames=evidence.dynamic_sonames),
                    )

    # 1b. No consumer build could be inspected (no references at all, or none
    # selectable): the spec's explicit Requires sonames carry the signal.
    # ``selected is None`` is what makes this true: once a build was selected,
    # its RPM evidence (matched, absent or incompatible) is authoritative and
    # the spec is never allowed to override what actually shipped. This runs
    # last so that a real build's RPM Requires always take precedence over
    # possibly stale spec declarations.
    if (
        selected is None
        and request.delivery == DeliveryMode.UNKNOWN
        and request.dependency_component
        and request.spec_path
    ):
        evidence = await asyncio.to_thread(
            classify_dependency_consumption,
            spec_path=request.spec_path,
            dependency_component=request.dependency_component,
            dependency_build=request.fixed_dependency,
            consumer_build=None,
        )
        if evidence.mode == LinkMode.DYNAMIC:
            # Spec declarations alone cannot rule out header or inline-code
            # exposure — only a source-level assessment that explicitly found
            # it absent may terminate the ticket. Without one, hand the
            # linkage evidence to a human instead of closing.
            if request.applicability_header_exposure is False:
                return _outcome(
                    request,
                    references,
                    VerificationVerdict.NOT_DIRECTLY_VULNERABLE,
                    reason=VerificationReason.VULNERABLE_CODE_IN_DYNAMIC_DEPENDENCY,
                    details=VerificationDetails(linked_sonames=evidence.dynamic_sonames),
                )
            return _outcome(
                request,
                references,
                VerificationVerdict.CLARIFICATION,
                reason=VerificationReason.HEADER_EXPOSURE_NOT_ASSESSED,
                details=VerificationDetails(linked_sonames=evidence.dynamic_sonames),
            )

    if selection_outcome is not None:
        return selection_outcome
    if not references:
        return _outcome(request, references, VerificationVerdict.REBUILD_NEEDED)
    active_problems = tuple(
        ref
        for ref in references
        if ref.state == "active" and ref.problem and ref.problem != ReferenceProblem.WRONG_PACKAGE
    )
    active = _newer_active_references(references, selected)
    blocking_active_issues = tuple(dict.fromkeys(ref.issue_key for ref in (*active, *active_problems)))

    def active_clarification(
        dependency_evidence: DependencyEvidence | None = None,
        used_dependency_nevr: NEVR | None = None,
    ) -> VerificationOutcome:
        return _outcome(
            request,
            references,
            VerificationVerdict.CLARIFICATION,
            selected=selected,
            used_dependency_nevr=used_dependency_nevr,
            reason=VerificationReason.ACTIVE_BUILDS_NOT_CLOSED,
            details=VerificationDetails(issues=blocking_active_issues),
            dependency_evidence=dependency_evidence,
        )

    try:
        architectures = await _build_architectures(selected.build)
        logs = await fetch_installed_package_logs(selected.build.nevr, architectures)
        if not logs.logs:
            if selected.build.completion_time is None or request.fixed_dependency.completion_time is None:
                return _outcome(
                    request,
                    references,
                    VerificationVerdict.CLARIFICATION,
                    selected=selected,
                    reason=VerificationReason.TIMESTAMP_COMPARISON_FAILED,
                )
            try:
                built_after_fix = selected.build.completion_time >= request.fixed_dependency.completion_time
            except TypeError:
                return _outcome(
                    request,
                    references,
                    VerificationVerdict.CLARIFICATION,
                    selected=selected,
                    reason=VerificationReason.TIMESTAMP_COMPARISON_FAILED,
                )
            if built_after_fix:
                return _outcome(
                    request,
                    references,
                    VerificationVerdict.CLARIFICATION,
                    selected=selected,
                    reason=VerificationReason.BUILT_AFTER_FIX_NO_INSTALLED_PKGS_LOG,
                )
            if blocking_active_issues:
                return active_clarification()
            return _outcome(
                request,
                references,
                VerificationVerdict.REBUILD_NEEDED,
                selected=selected,
            )
        installable_rpms = await get_installable_rpm_names(request.fixed_dependency)
        evidence = await inspect_dependency_use(
            logs,
            request.fixed_dependency.nevr.name,
            installable_rpms,
            request.fixed_dependency.nevr,
        )
    except PermanentValidationError as error:
        invalid = replace(selected, problem=ReferenceProblem.INVALID_METADATA, detail=str(error))
        references = tuple(invalid if ref is selected else ref for ref in references)
        return _outcome(
            request,
            references,
            VerificationVerdict.CLARIFICATION,
            selected=invalid,
            reason=VerificationReason.INVALID_DEPENDENCY_EVIDENCE,
            details=VerificationDetails(references=(str(error),)),
        )

    if not evidence.discovery_complete:
        return _outcome(
            request,
            references,
            VerificationVerdict.CLARIFICATION,
            selected=selected,
            reason=VerificationReason.DEPENDENCY_DISCOVERY_INCOMPLETE,
            dependency_evidence=evidence,
        )
    if evidence.missing_architectures:
        return _outcome(
            request,
            references,
            VerificationVerdict.CLARIFICATION,
            selected=selected,
            reason=VerificationReason.PARTIAL_ARCHITECTURE_COVERAGE,
            dependency_evidence=evidence,
        )
    matched_architectures = [item for item in evidence.architectures if item.matched_rpm_names]
    if matched_architectures and len(matched_architectures) != len(evidence.architectures):
        return _outcome(
            request,
            references,
            VerificationVerdict.CLARIFICATION,
            selected=selected,
            reason=VerificationReason.PARTIAL_ARCHITECTURE_COVERAGE,
            dependency_evidence=evidence,
        )
    if any(item.unresolved_rpm_names for item in evidence.architectures):
        names = tuple(sorted({name for item in evidence.architectures for name in item.unresolved_rpm_names}))
        return _outcome(
            request,
            references,
            VerificationVerdict.CLARIFICATION,
            selected=selected,
            reason=VerificationReason.UNRESOLVED_SUBPACKAGE_NEEDS_VERIFICATION,
            details=VerificationDetails(rpm_names=names),
            dependency_evidence=evidence,
        )
    if any(item.conflicting_nevrs for item in evidence.architectures) or len(evidence.used_nevrs) > 1:
        return _outcome(
            request,
            references,
            VerificationVerdict.CLARIFICATION,
            selected=selected,
            reason=VerificationReason.ARCHITECTURE_DEPENDENCY_CONFLICT,
            dependency_evidence=evidence,
        )
    if not evidence.used_nevrs:
        if blocking_active_issues:
            return active_clarification(evidence)
        return _outcome(
            request,
            references,
            VerificationVerdict.REBUILD_NEEDED,
            selected=selected,
            dependency_evidence=evidence,
        )
    used_nevr = next(iter(evidence.used_nevrs))
    if used_nevr >= request.fixed_dependency.nevr:
        if evidence.installable_rpm_count > 1:
            return _outcome(
                request,
                references,
                VerificationVerdict.CLARIFICATION,
                selected=selected,
                used_dependency_nevr=used_nevr,
                reason=VerificationReason.SUBPACKAGE_MATCH_NEEDS_VERIFICATION,
                details=VerificationDetails(rpm_names=tuple(sorted(evidence.matched_rpm_names))),
                dependency_evidence=evidence,
            )
        return _outcome(
            request,
            references,
            VerificationVerdict.ALREADY_FIXED,
            selected=selected,
            used_dependency_nevr=used_nevr,
            dependency_evidence=evidence,
        )
    if blocking_active_issues:
        return active_clarification(evidence, used_nevr)
    return _outcome(
        request,
        references,
        VerificationVerdict.REBUILD_NEEDED,
        selected=selected,
        used_dependency_nevr=used_nevr,
        dependency_evidence=evidence,
    )
