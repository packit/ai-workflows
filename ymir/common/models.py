"""
Common Pydantic models shared across the BeeAI system.

This module contains common data models used across different agents
and components to ensure consistency and type safety.
"""

import re
from datetime import UTC, datetime
from enum import Enum, StrEnum
from pathlib import Path, PurePosixPath
from typing import Any, Literal
from urllib.parse import unquote, urlsplit
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, RootModel, field_validator, model_validator

from ymir.common.constants import REPRODUCER_TEST_REPOSITORY_HOST
from ymir.common.validators import UniqueSortedList


class TriageEligibility(StrEnum):
    """Three-state triage eligibility."""

    IMMEDIATELY = "immediately"
    PENDING_DEPENDENCIES = "pending-dependencies"
    NEVER = "never"


class ShippedZStreamCandidate(BaseModel):
    """Shipped Z-stream build that may provide a fix for a Y-stream CVE."""

    issue_key: str = Field(description="Jira key of the shipped Z-stream clone")
    fixed_in_build: str = Field(description="Brew NVR recorded in the clone's Fixed in Build field")
    fix_versions: list[str] = Field(
        default_factory=list,
        description="Fix Version names recorded on the shipped clone",
    )


class CVEEligibilityResult(BaseModel):
    """
    Result model for CVE triage eligibility analysis.

    This model represents the outcome of analyzing whether a Jira issue
    representing a CVE should be processed by the triage agent.
    """

    is_cve: bool = Field(description="Whether this is a CVE (identified by SecurityTracking label)")
    eligibility: TriageEligibility = Field(description="When triage agent should process this CVE")
    reason: str = Field(description="Explanation of the eligibility decision")
    needs_internal_fix: bool | None = Field(
        default=None,
        description="True for CVEs where internal fix is needed first (only applicable for CVEs)",
    )
    error: str | None = Field(default=None, description="Error message if the issue cannot be processed")
    pending_zstream_issues: list[str] | None = Field(
        default=None,
        description="Jira issue keys of unshipped Z-stream clones; at least one must ship before triage",
    )
    duplicate_of: str | None = Field(
        default=None,
        description="Jira key of an older tracker for the same CVE, component, and fix version",
    )
    shipped_zstream_candidates: list[ShippedZStreamCandidate] = Field(
        default_factory=list,
        description="Shipped Z-stream builds that may be inherited by an Important/Critical Y-stream CVE",
    )

    @property
    def is_eligible_for_triage(self) -> bool:
        return self.eligibility == TriageEligibility.IMMEDIATELY


class TriageInputSchema(BaseModel):
    """Input schema for the triage agent - metadata for a JIRA issue task."""

    issue: str = Field(description="JIRA issue key (e.g., RHEL-12345)")
    force_cve_triage: bool = Field(
        default=False,
        description=(
            "Force triage of CVE issues that would normally be deferred or rejected"
            " (eligibility=PENDING_DEPENDENCIES or NEVER)"
        ),
    )
    is_older_zstream: bool = Field(
        default=False,
        description="Whether the issue targets an older Z-stream",
    )
    needs_internal_fix: bool = Field(
        default=False,
        description="Whether the CVE needs an internal RHEL fix (SecurityTracking label, Z-stream)",
    )
    internal_target_branch: str | None = Field(
        default=None,
        description="Pre-computed internal RHEL branch to inspect (e.g. 'rhel-10.2') "
        "when needs_internal_fix is true",
    )
    inherited_dependency_fix_version: str | None = Field(
        default=None,
        description="Previous minor's Z-stream fixVersion (e.g. 'rhel-9.9.z' for a rhel-9.10 issue) "
        "also accepted on a dependency issue, because its fix is inherited through CentOS Stream",
    )


class Task(BaseModel):
    """A task to be processed by an agent."""

    metadata: dict[str, Any] = Field(description="Task metadata containing issue information")
    execution_id: UUID = Field(
        default_factory=uuid4,
        description="Stable identifier for this queued task across retries and requeues",
    )
    attempts: int = Field(
        default=0,
        description="Number of completed failed attempts before the next processing run",
    )
    user_triggered: bool = Field(
        default=False,
        description="True when a maintainer triggered this run via the ymir_todo label — "
        "causes agents to post acknowledgement/result comments and intermediate "
        "failure labels that are otherwise suppressed. Error comments are "
        "posted regardless of this flag.",
    )
    triage_only: bool = Field(
        default=False,
        description="True when a maintainer requested a triage-only run via the "
        "ymir_todo_triage label — overrides auto_processing.mode from the package's "
        "ymir.yaml so the fix pipeline is not queued.",
    )

    def to_json(self) -> str:
        """Convert to JSON string for Redis queue storage."""
        return self.model_dump_json()

    @classmethod
    def from_issue(
        cls, issue: str, attempts: int = 0, user_triggered: bool = False, triage_only: bool = False
    ) -> "Task":
        """Create a task from a JIRA issue key."""
        metadata = TriageInputSchema(issue=issue)
        return cls(
            metadata=metadata.model_dump(),
            attempts=attempts,
            user_triggered=user_triggered,
            triage_only=triage_only,
        )


# ============================================================================
# Rebase Agent Schemas
# ============================================================================


class RebaseInputSchema(BaseModel):
    """Input schema for the rebase agent."""

    local_clone: Path = Field(description="Path to the local clone of forked dist-git repository")
    fedora_clone: Path | None = Field(
        description="Path to the local clone of corresponding Fedora repository "
        "(rawhide branch), None if clone failed"
    )
    package: str = Field(description="Package to update")
    dist_git_branch: str = Field(description="dist-git branch to update")
    version: str = Field(description="Version to update to")
    jira_issue: str = Field(description="Jira issue to reference as resolved")
    build_error: str | None = Field(description="Error encountered during package build")
    triage_summary: str | None = Field(
        default=None,
        description="Triage context: what was investigated and guidance on how the rebase should be done",
    )
    leading_zstream_branch: str | None = Field(
        default=None,
        description="Leading z-stream branch in the same dist-git repo, if one exists",
    )


class RebaseOutputSchema(BaseModel):
    """Output schema for the rebase agent."""

    success: bool = Field(description="Whether the rebase was successfully completed")
    status: str = Field(description="Rebase status")
    srpm_path: Path | None = Field(description="Absolute path to generated SRPM")
    files_to_git_add: list[str] | None = Field(
        description="List of files that should be git added and committed"
    )
    error: str | None = Field(description="Specific details about an error")


# ============================================================================
# Backport Agent Schemas
# ============================================================================


class BackportInputSchema(BaseModel):
    """Input schema for the backport agent."""

    local_clone: Path = Field(description="Path to the local clone of forked dist-git repository")
    unpacked_sources: Path = Field(description="Path to the unpacked sources")
    package: str = Field(description="Package to update")
    dist_git_branch: str = Field(description="Git branch in dist-git to be updated")
    jira_issue: str = Field(description="Jira issue to reference as resolved")
    cve_id: str | None = Field(
        default=None,
        description="CVE ID(s) if the jira issue is a CVE; may contain multiple CVE IDs",
    )
    upstream_patches: list[str] = Field(
        description="List of URLs to upstream patches that were validated using the get_patch_from_url tool"
    )
    build_error: str | None = Field(description="Error encountered during package build")
    triage_summary: str | None = Field(
        default=None,
        description="Triage context: what was investigated and guidance on how the backport should be done",
    )
    has_extract_log_snippets: bool = Field(
        default=False,
        description="Whether the extract_log_snippets tool is available",
    )
    module_stream: str | None = Field(
        default=None,
        description=(
            "'module:stream' to pass to build_package for modular packages "
            "(e.g. 'postgresql:16'). None for non-modular packages."
        ),
    )


class BackportFixBuildInputSchema(BackportInputSchema):
    """Build-repair context with a diagnostics directory outside the Git worktrees."""

    build_logs_dir: Path = Field(description="Path to build logs and persistent repair notes")


class BackportOutputSchema(BaseModel):
    """Output schema for the backport agent."""

    success: bool = Field(description="Whether the backport was successfully completed")
    status: str = Field(
        description="Backport status with details of how the potential merge conflicts were resolved"
    )
    srpm_path: Path | None = Field(description="Absolute path to generated SRPM")
    error: str | None = Field(description="Specific details about an error")
    build_url: str | None = Field(
        default=None,
        description=(
            "URL of the last Copr build submitted via the build_package tool "
            "(e.g. during fix_build_error). Include so the caller can link "
            "to the correct build in Jira comments."
        ),
    )


class InheritAdaptationInputSchema(BaseModel):
    """Context for adapting one validated Z-stream change to a Y-stream spec."""

    local_clone: Path
    package: str
    target_spec: str
    source_issue_key: str
    target_issue_key: str
    source_commit: str
    source_commit_message: str
    source_spec_diff: str
    patch_files: list[str] = Field(default_factory=list)


class InheritAdaptationOutputSchema(BaseModel):
    """Result of the LLM-guided spec adaptation step."""

    success: bool = Field(description="Whether the source fix was safely mapped to the target spec")
    strategy: Literal["patch", "spec_only", "mixed", "unsupported"] = Field(
        description="Kind of source change that was adapted"
    )
    status: str = Field(description="Concise description of the spec adaptation")
    error: str | None = Field(default=None, description="Reason safe adaptation was not possible")


class RebuildOutputSchema(BaseModel):
    """Output schema for the rebuild agent."""

    success: bool = Field(description="Whether the rebuild was successfully completed")
    merge_request_url: str | None = Field(default=None, description="URL of the opened merge request")
    error: str | None = Field(default=None, description="Specific details about an error")


# ============================================================================
# Triage Agent Schemas
# ============================================================================


class DeliveryMode(StrEnum):
    """How a package consumes a dependency that carries vulnerable code."""

    RUNTIME_SHARED_LIBRARY = "runtime_shared_library"
    COMPILED_IN = "compiled_in"
    BUNDLED_PREBUILT = "bundled_prebuilt"
    UNKNOWN = "unknown"


class Resolution(Enum):
    """Triage resolution types."""

    REBASE = "rebase"
    BACKPORT = "backport"
    REBUILD = "rebuild"
    CLARIFICATION_NEEDED = "clarification-needed"
    OPEN_ENDED_ANALYSIS = "open-ended-analysis"
    NOT_AFFECTED = "not-affected"
    ALREADY_FIXED = "already-fixed"  # Build already contains fix, needs errata processing
    # Vulnerable code is in a dynamically linked dependency, not in this package.
    # Internal verified outcome set by the workflow (like already-fixed), never
    # emitted directly by the LLM.
    NOT_DIRECTLY_VULNERABLE = "not-directly-vulnerable"
    ERROR = "error"
    # Postponement resolutions, broken down by the reason for postponing.
    # The reason is carried by the resolution itself (there is no separate
    # category field); each maps to a distinct ymir_postponed_* Jira label.
    POSTPONED_DEPENDENCY = "postponed_dependency"
    POSTPONED_Y_STREAM = "postponed_y_stream"
    POSTPONED_NO_PATCH = "postponed_no_patch"
    POSTPONED_PR_PENDING = "postponed_pr_pending"


# The set of resolutions that postpone an issue. Use for membership checks
# (``resolution in POSTPONED_RESOLUTIONS``) instead of comparing against a
# single general POSTPONED value.
POSTPONED_RESOLUTIONS: frozenset[Resolution] = frozenset(
    {
        Resolution.POSTPONED_DEPENDENCY,
        Resolution.POSTPONED_Y_STREAM,
        Resolution.POSTPONED_NO_PATCH,
        Resolution.POSTPONED_PR_PENDING,
    }
)


class RebaseData(BaseModel):
    """Data for rebase resolution."""

    package: str = Field(description="Package name")
    version: str = Field(description="Target upstream package version to rebase to (e.g., '2.4.1')")
    justification: str | None = Field(
        default=None,
        description="Reviewer-facing rationale: why this version fixes the issue. "
        "Do NOT include investigation narrative here.",
    )
    triage_summary: str | None = Field(
        default=None,
        description="Investigation log and downstream-agent handoff: what was searched, "
        "what was ruled out, caveats, and operational guidance. "
        "Do NOT repeat the justification rationale here.",
    )
    jira_issue: str = Field(description="Jira issue identifier")
    cve_id: str | None = Field(
        description="CVE identifier(s); include ALL CVE IDs when the issue covers multiple CVEs",
        default=None,
    )
    fix_version: str | None = Field(description="Fix version in Jira (e.g., 'rhel-9.8')", default=None)
    existing_build_nvr: str | None = Field(
        default=None,
        description="Completed build already at the rebase target version, when found",
    )
    existing_build_issue_key: str | None = Field(
        default=None,
        description="Completed Jira issue whose Fixed in Build names existing_build_nvr",
    )
    consolidated_issues: list["ConsolidatedIssue"] = Field(
        default_factory=list,
        description="Sibling issues consolidated into this rebase task",
    )
    consolidation_summary: str | None = Field(
        default=None,
        description="Summary of sibling consolidation analysis",
    )

    @model_validator(mode="after")
    def validate_existing_build_evidence(self):
        if bool(self.existing_build_nvr) != bool(self.existing_build_issue_key):
            raise ValueError(
                "existing_build_nvr and existing_build_issue_key must either both be set or both be null"
            )
        return self

    @property
    def all_jira_issues(self) -> list[str]:
        """Return the primary issue plus all consolidated sibling issue keys."""
        return [self.jira_issue] + [ci.issue_key for ci in self.consolidated_issues]


class BackportData(BaseModel):
    """Data for backport resolution."""

    package: str = Field(description="Package name")
    patch_urls: list[str] = Field(
        description="A list of URLs to the sources of the fixes, each validated "
        "using the get_patch_from_url tool. Prefer a single GitHub PR / GitLab MR "
        "URL when all commits originate from one PR/MR (e.g. "
        "'https://github.com/org/repo/pull/42.patch'). Use individual commit URLs only "
        "when commits come from different PRs or are committed directly."
    )
    justification: str = Field(
        description=(
            "Reviewer-facing rationale: why this patch fixes the issue, linking it to the root cause. "
            "For CVE issues: explicitly state whether the patch mentions the CVE ID, and if not, "
            "explain how the patch addresses the specific vulnerability. "
            "Do NOT include investigation narrative here."
        )
    )
    triage_summary: str | None = Field(
        default=None,
        description="Investigation log and downstream-agent handoff: what was searched, "
        "what was ruled out, caveats, and operational guidance "
        "(e.g. which part of a broad patch is the actual fix). "
        "Do NOT repeat the justification rationale here.",
    )
    jira_issue: str = Field(description="Jira issue identifier")
    cve_id: str | None = Field(
        description="CVE identifier(s); include ALL CVE IDs when the issue covers multiple CVEs",
        default=None,
    )
    fix_version: str | None = Field(description="Fix version in Jira (e.g., 'rhel-9.8')", default=None)


class ConsolidatedIssue(BaseModel):
    """A sibling Jira issue consolidated into the same rebuild task."""

    issue_key: str = Field(description="Jira issue key (e.g. RHEL-67890)")
    cve_id: str | None = Field(
        default=None,
        description="CVE identifier(s) from the sibling triage or consolidation analysis",
    )
    dependency_issue: str | None = Field(
        description="Key of the dependency Jira issue (e.g. RHEL-12345)",
        default=None,
    )
    dependency_component: str | None = Field(
        description="Component name of the dependency (e.g. 'golang')",
        default=None,
    )


class RebuildData(BaseModel):
    """Data for rebuild resolution."""

    package: str = Field(description="Package name")
    jira_issue: str = Field(description="Jira issue identifier")
    cve_id: str | None = Field(
        description="CVE identifier(s); include ALL CVE IDs when the issue covers multiple CVEs",
        default=None,
    )
    justification: str | None = Field(
        default=None,
        description="Reviewer-facing rationale: why a rebuild is needed and how it addresses the issue. "
        "Do NOT include investigation narrative here.",
    )
    triage_summary: str | None = Field(
        default=None,
        description="Investigation log and downstream-agent handoff: what was searched, "
        "what was ruled out, caveats, and operational guidance. "
        "Do NOT repeat the justification rationale here.",
    )
    dependency_issue: str | None = Field(
        description="Key of the dependency Jira issue that triggered the rebuild",
        default=None,
    )
    dependency_component: str | None = Field(
        description="Name of the dependency component that triggered the rebuild (e.g., 'golang', 'openssl')",
        default=None,
    )
    rebuild_requested: bool = Field(
        default=False,
        description="True ONLY when the issue text (summary, description or comments) explicitly "
        "requests a rebuild of this package (e.g. 'please rebuild foo against the new bar'). "
        "Leave False when the rebuild was inferred from the CVE/dependency analysis alone.",
    )
    fix_version: str | None = Field(description="Fix version in Jira (e.g., 'rhel-9.8')", default=None)
    side_tag: str | None = Field(
        description="Koji build side-tag name from the Jira issue, if specified (older z-streams only)",
        default=None,
    )
    consolidated_issues: list[ConsolidatedIssue] = Field(
        default_factory=list,
        description="Sibling issues consolidated into this rebuild task",
    )
    consolidation_summary: str | None = Field(
        default=None,
        description="Summary of sibling consolidation analysis",
    )

    @property
    def all_jira_issues(self) -> list[str]:
        """Return the primary issue plus all consolidated sibling issue keys."""
        return [self.jira_issue] + [ci.issue_key for ci in self.consolidated_issues]


class ClarificationNeededData(BaseModel):
    """Data for clarification needed resolution."""

    findings: str = Field(
        description="Summarize your understanding of the bug and what you investigated, "
        'e.g., "The CVE-2025-XXXX describes a buffer overflow in the parse_input() function. '
        "I have scanned the upstream and Fedora git history for related "
        'commits but could not find a definitive fix."'
    )
    additional_info_needed: str = Field(
        description='State what information you are missing, e.g., "A link to the upstream commit '
        'that fixes this issue, or a patch file, is required to proceed."'
    )
    jira_issue: str = Field(description="Jira issue identifier")
    package: str | None = Field(
        default=None,
        description="Package name; set for dependency-rebuild CVEs so the applicability check can run",
    )
    cve_id: str | None = Field(
        default=None,
        description="CVE identifier(s); set for dependency-rebuild CVEs "
        "(include ALL CVE IDs when the issue covers multiple CVEs)",
    )
    fix_version: str | None = Field(
        default=None,
        description="Fix version in Jira (e.g., 'rhel-9.10'); set for dependency-rebuild CVEs",
    )
    dependency_component: str | None = Field(
        default=None,
        description="Dependency component name for a rebuild CVE (e.g. 'golang')",
    )
    rebuild_requested: bool = Field(
        default=False,
        description="True ONLY when the issue text (summary, description or comments) explicitly "
        "requests a rebuild of this package — set it the same way as for the rebuild resolution, "
        "so an explicitly requested rebuild is never closed without asking the requester.",
    )


class OpenEndedAnalysisData(BaseModel):
    """Data for open-ended analysis resolution."""

    summary: str = Field(
        description="Concise summary (2-3 sentences) of the issue analysis and findings. "
        "Focus on what the issue is and why it can't be resolved as a simple rebase, backport, or rebuild. "
        'e.g., "The issue requests updating BuildRequires for package-x to version >= 2.0 '
        'due to a new API used in the latest release."'
    )
    recommendation: str = Field(
        description="Concise recommended course of action (1-2 sentences). "
        'e.g., "This issue requires a specfile adjustment to update BuildRequires '
        'for package-x to version >= 2.0. No upstream source changes needed." '
        'or "No action needed — this is a duplicate of RHEL-12345."'
    )
    jira_issue: str = Field(description="Jira issue identifier")


class PostponedData(BaseModel):
    """Data for postponed resolution (waiting on dependencies to ship)."""

    summary: str = Field(description="Reason for postponement")
    pending_issues: list[str] = Field(description="Jira issue keys of dependencies not yet shipped")
    jira_issue: str = Field(description="Jira issue identifier")
    blocker_references: list[str] | None = Field(
        default=None,
        description="List of machine-readable blocker IDs: Jira issue keys, errata IDs, or MR URLs",
    )
    package: str | None = Field(default=None, description="Package name (for rebuild postponements)")
    fix_version: str | None = Field(
        default=None, description="Fix version in Jira (for rebuild postponements)"
    )
    cve_id: str | None = Field(
        description="CVE identifier(s); include ALL CVE IDs when the issue covers multiple CVEs",
        default=None,
    )
    dependency_issue: str | None = Field(
        default=None,
        description="Key of the dependency Jira issue that triggered the rebuild (for rebuild postponements)",
    )
    dependency_component: str | None = Field(
        default=None,
        description="Dependency component name (for rebuild postponements)",
    )
    rebuild_requested: bool = Field(
        default=False,
        description="True ONLY when the issue text (summary, description or comments) explicitly "
        "requests a rebuild of this package — set it the same way as for the rebuild resolution, "
        "so an explicitly requested rebuild is never closed without asking the requester.",
    )


class NotAffectedData(BaseModel):
    """Data for not-affected resolution (CVE does not apply to this package)."""

    justification_category: str | None = Field(
        description="Red Hat justification category, e.g. 'Vulnerable Code not Present'",
        default=None,
    )
    explanation: str = Field(description="Detailed explanation of why the CVE does not affect this package")
    jira_issue: str = Field(description="Jira issue identifier")
    package: str | None = Field(default=None, description="Package name (for reproducer handoff)")
    cve_id: str | None = Field(
        default=None,
        description="CVE identifier(s); include ALL CVE IDs when the issue covers multiple CVEs",
    )
    fix_version: str | None = Field(default=None, description="Fix version in Jira (e.g., 'rhel-9.8')")
    triage_summary: str | None = Field(
        default=None,
        description="Investigation log and downstream-agent handoff for the reproducer",
    )
    patch_urls: list[str] | None = Field(
        default=None,
        description="Upstream patch URLs when known (e.g. from a prior backport resolution)",
    )


# A single-line ELF soname or RPM shared-library capability: name characters
# only, optionally followed by symbol-version and bitness qualifiers whose
# content is also restricted to name characters, e.g. "libssl.so.3",
# "libdep.so.3(FOO_1.2)(64bit)", "libdep.so.3()(64bit)". Whitespace,
# newlines and Jira markup metacharacters are structurally excluded — inside
# the parenthesized qualifiers just as much as in the soname itself.
_SAFE_SONAME_RE = re.compile(r"[\w.+-]+(?:\([\w.+-]*\))*")


def _sanitize_sonames(value: list[str]) -> list[str]:
    """Drop entries that cannot render as literal text in a Jira comment.

    The linked-soname lists are republished inside the reviewer-facing
    recommendation. An entry carrying formatting characters, line breaks or
    Jira markup could reflow or redraw the comment instead of displaying a
    library name, so anything that is not a single-line soname/RPM
    shared-library capability (or is implausibly long) is discarded rather
    than trusted; discarding an entry never invalidates the verdict it
    arrived with.
    """
    return [
        entry
        for entry in value
        if isinstance(entry, str) and 0 < len(entry) <= 200 and _SAFE_SONAME_RE.fullmatch(entry)
    ]


class NotDirectlyVulnerableData(BaseModel):
    """Data for not-directly-vulnerable (vulnerable code is in a dynamically linked dependency)."""

    package: str = Field(description="Package name")
    jira_issue: str = Field(description="Jira issue identifier")
    dependency_component: str = Field(
        description="Dependency component that carries the vulnerable code (e.g. 'openssl')"
    )
    cve_id: str | None = Field(
        default=None,
        description="CVE identifier(s); include ALL CVE IDs when the issue covers multiple CVEs",
    )
    fix_version: str | None = Field(default=None, description="Fix version in Jira (e.g., 'rhel-9.8')")
    dependency_issue: str | None = Field(
        default=None, description="Jira issue of the dependency that carries the fix"
    )
    dependency_nevr: str | None = Field(
        default=None, description="Fixed build of the dependency, when known (e.g. 'openssl-3.2.2-1.el9')"
    )
    delivery: DeliveryMode = Field(
        default=DeliveryMode.RUNTIME_SHARED_LIBRARY,
        description="How the package consumes the dependency",
    )
    linked_sonames: list[str] = Field(
        default_factory=list,
        description="Shared-library sonames the package links (e.g. 'libssl.so.3()(64bit)')",
    )
    justification: str | None = Field(
        default=None,
        description="Reviewer-facing rationale: why this package is not directly vulnerable. "
        "Do NOT include investigation narrative here.",
    )
    evidence: str | None = Field(
        default=None,
        description="How the delivery mode was determined (spec/RPM/applicability evidence).",
    )

    @field_validator("linked_sonames")
    @classmethod
    def _keep_safe_sonames(cls, value: list[str]) -> list[str]:
        """Entries that cannot display as a literal library name are discarded."""
        return _sanitize_sonames(value)


class ConfidenceAssessment(BaseModel):
    """Applicability evidence strength, not severity or exploit probability."""

    level: Literal["high", "medium", "low"]
    reason: str = Field(min_length=1, pattern=r"\S", description="Evidence and remaining uncertainty")


class AlreadyFixedData(BaseModel):
    """Data for already-fixed resolution (build already contains fix, needs errata processing)."""

    explanation: str = Field(
        description="Detailed explanation of how the build was verified to contain the fix"
    )
    jira_issue: str = Field(description="Jira issue identifier")
    package: str = Field(description="Package name")
    package_nvr: str | None = Field(
        default=None, description="Package NVR that already contains the fix (if known)"
    )
    package_issue_key: str | None = Field(
        default=None, description="Jira issue key for the existing build with the fix (if found)"
    )
    target_version: str | None = Field(
        default=None,
        description=(
            "Target version of the rebase: the package/upstream version that contains "
            "the fix (e.g., '2.3.4'). The already-fixed build must be at this version or newer."
        ),
    )
    dependency_issue_key: str | None = Field(
        default=None, description="Jira issue key for the dependency fix (null for rebases)"
    )
    required_dependency_nvr: str | None = Field(
        default=None,
        description="First dependency NVR containing the required fix (null for rebases)",
    )
    used_dependency_nvr: str | None = Field(
        default=None,
        description="Dependency NVR observed in the package build logs (null for rebases)",
    )
    cve_id: str | None = Field(
        default=None,
        description="CVE identifier(s); include ALL CVE IDs when the issue covers multiple CVEs",
    )
    fix_version: str | None = Field(default=None, description="Fix version in Jira (e.g., 'rhel-9.8')")


class ApplicabilityResult(BaseModel):
    """Output schema for the CVE applicability check agent."""

    is_affected: bool = Field(description="True if affected or inconclusive, False if clearly not affected")
    justification_category: str | None = Field(
        description="Red Hat justification category when not affected, None if affected",
        default=None,
    )
    explanation: str = Field(description="Detailed reasoning for the determination")
    confidence: ConfidenceAssessment | None = Field(
        default=None, description="Applicability evidence strength"
    )
    delivery: DeliveryMode = Field(
        default=DeliveryMode.UNKNOWN,
        description="How the package consumes the dependency carrying the vulnerable code",
    )
    header_or_abi_exposure: bool | None = Field(
        default=None,
        description="True if the fix touches installed headers/inline code, generated code, "
        "or an ABI/soname change that requires rebuilding the consumer. "
        "False only when explicitly assessed as absent; None when not assessed.",
    )
    delivery_evidence: str | None = Field(
        default=None,
        description="Source-level evidence for the delivery classification",
    )
    linked_sonames: list[str] = Field(
        default_factory=list,
        description="Shared-library sonames the package directly links, as observed in "
        "ELF DT_NEEDED entries or RPM Requires (e.g. 'libdep.so.3()(64bit)'). "
        "Populated when the vulnerable code lives in a linked shared library; "
        "empty otherwise.",
    )

    @field_validator("linked_sonames")
    @classmethod
    def _keep_safe_sonames(cls, value: list[str]) -> list[str]:
        """Entries that cannot display as a literal library name are discarded.

        The list comes from free-form agent output and is republished in the
        Jira recommendation, so only single-line sonames/RPM capabilities
        survive; the rest is dropped without invalidating the verdict.
        """
        return _sanitize_sonames(value)


class AssessedApplicabilityResult(ApplicabilityResult):
    """New applicability-agent responses must include an evidence-based assessment."""

    confidence: ConfidenceAssessment


class ErrorData(BaseModel):
    """Data for error resolution."""

    details: str = Field(
        description="Provide specific details about the error, e.g.,"
        " \"Package 'invalid-package-name' not found "
        'in GitLab repository after examining issue details."'
    )
    jira_issue: str = Field(description="Jira issue identifier")


class ErrorListEntry(BaseModel):
    """Persisted error_list entry; carries enough context to requeue the original task.

    `queue`/`task` are None when no task was available at push time (e.g. a
    payload that failed to parse into a Task in the first place).
    """

    error_id: int = Field(description="Monotonically increasing id, unique within error_list")
    timestamp: datetime = Field(default_factory=lambda: datetime.now(UTC))
    queue: str | None = Field(
        default=None, description="Redis queue to LPUSH `task` back onto, if requeueable"
    )
    task: Task | None = Field(default=None, description="Original task payload, if one was available")
    error: ErrorData


TRIAGE_DISCLAIMER = (
    "\n\n_By following Ymir suggestions, you agree to comply with the "
    "[Guidelines on Use of AI Generated Content"
    "|https://source.redhat.com/departments/legal/legal_compliance_ethics/"
    "compliance_folder/appendix_1_to_policy_on_the_use_of_ai_technologypdf] "
    "and [Guidelines for Responsible Use of AI Code Assistants"
    "|https://source.redhat.com/projects_and_programs/ai/wiki/"
    "code_assistants_guidelines_for_responsible_use_of_ai_code_assistants]._"
)

AUTOMATED_RESOLUTION_NOT_SUPPORTED = (
    "\n\n_Note: Automated resolution for this resolution type "
    "is not yet supported by Ymir. Manual action is required._"
)

POSTPONEMENT_NOTE = "\n\n_This issue will be monitored by Ymir and processed once it is unblocked._"


_RESOLUTION_DATA_MAP: dict[Resolution, type[BaseModel]] = {
    Resolution.REBASE: RebaseData,
    Resolution.BACKPORT: BackportData,
    Resolution.REBUILD: RebuildData,
    Resolution.CLARIFICATION_NEEDED: ClarificationNeededData,
    Resolution.OPEN_ENDED_ANALYSIS: OpenEndedAnalysisData,
    Resolution.ALREADY_FIXED: AlreadyFixedData,
    Resolution.NOT_AFFECTED: NotAffectedData,
    Resolution.NOT_DIRECTLY_VULNERABLE: NotDirectlyVulnerableData,
    Resolution.ERROR: ErrorData,
    Resolution.POSTPONED_DEPENDENCY: PostponedData,
    Resolution.POSTPONED_Y_STREAM: PostponedData,
    Resolution.POSTPONED_NO_PATCH: PostponedData,
    Resolution.POSTPONED_PR_PENDING: PostponedData,
}


class TriageOutputSchema(BaseModel):
    """Output schema for the triage agent."""

    resolution: Resolution = Field(
        description="Triage resolution, one of rebase, backport, rebuild, "
        "clarification-needed, open-ended-analysis, not-affected, already-fixed, error, "
        "postponed_dependency, postponed_no_patch, postponed_pr_pending"
    )
    data: (
        RebaseData
        | BackportData
        | RebuildData
        | ClarificationNeededData
        | OpenEndedAnalysisData
        | PostponedData
        | AlreadyFixedData
        | NotAffectedData
        | NotDirectlyVulnerableData
        | ErrorData
    ) = Field(description="Associated data")
    confidence: ConfidenceAssessment | None = Field(
        default=None, description="Confidence in target-source applicability; None means unassessed"
    )

    @model_validator(mode="before")
    @classmethod
    def _select_data_model(cls, values: Any) -> Any:
        if not isinstance(values, dict):
            return values
        resolution_raw = values.get("resolution")
        data_raw = values.get("data")
        if resolution_raw is None or data_raw is None or not isinstance(data_raw, dict):
            return values
        resolution = Resolution(resolution_raw) if isinstance(resolution_raw, str) else resolution_raw
        expected_cls = _RESOLUTION_DATA_MAP.get(resolution)
        if expected_cls is not None:
            # Copy before replacing `data` so the caller's mapping keeps its
            # original (JSON-serializable) contents.
            values = {**values, "data": expected_cls.model_validate(data_raw)}
        return values

    def format_for_comment(self, auto_chain: bool = False, triage_only: bool = False) -> str:
        """Format the triage result in a human-readable format for Jira comments."""
        resolution = f"*Resolution*: {self.resolution.value}\n"
        confidence_text = (
            f"\n\n*Confidence*: {self.confidence.level}\n*Confidence Reason*: {self.confidence.reason}"
            if self.confidence is not None
            else ""
        )
        if triage_only:
            follow_up_note = (
                "\n\n_This run stopped after triage (triage-only mode). "
                "The fix pipeline was not started; add `ymir_todo` to run it._"
            )
        elif auto_chain:
            follow_up_note = ""
        else:
            follow_up_note = (
                "\n\n_Automated individual follow-up workflow for this "
                "resolution type is planned for Q2 2026. Stay tuned._"
            )

        match self.data:
            case BackportData():
                fix_version_text = (
                    f"\n*Fix Version*: {self.data.fix_version}" if self.data.fix_version else ""
                )

                patch_urls_text = "\n".join(
                    [f"*Patch URL {i + 1}*: {url}" for i, url in enumerate(self.data.patch_urls)]
                )
                triage_summary_text = (
                    f"\n*Triage Reasoning*: {self.data.triage_summary.strip()}"
                    if self.data.triage_summary and self.data.triage_summary.strip()
                    else ""
                )
                return (
                    f"{resolution}"
                    f"{patch_urls_text}\n"
                    f"*Justification*: {self.data.justification}"
                    f"{triage_summary_text}"
                    f"{fix_version_text}"
                    f"{follow_up_note}"
                    f"{confidence_text}{TRIAGE_DISCLAIMER}"
                )

            case RebaseData():
                fix_version_text = (
                    f"\n*Fix Version*: {self.data.fix_version}" if self.data.fix_version else ""
                )
                justification_text = (
                    f"\n*Justification*: {self.data.justification}" if self.data.justification else ""
                )
                triage_summary_text = (
                    f"\n*Triage Reasoning*: {self.data.triage_summary.strip()}"
                    if self.data.triage_summary and self.data.triage_summary.strip()
                    else ""
                )

                return (
                    f"{resolution}"
                    f"*Package*: {self.data.package}\n"
                    f"*Version*: {self.data.version}"
                    f"{justification_text}{triage_summary_text}{fix_version_text}"
                    f"{follow_up_note}"
                    f"{confidence_text}{TRIAGE_DISCLAIMER}"
                )

            case RebuildData():
                fix_version_text = (
                    f"\n*Fix Version*: {self.data.fix_version}" if self.data.fix_version else ""
                )
                justification_text = (
                    f"\n*Justification*: {self.data.justification}" if self.data.justification else ""
                )
                triage_summary_text = (
                    f"\n*Triage Reasoning*: {self.data.triage_summary.strip()}"
                    if self.data.triage_summary and self.data.triage_summary.strip()
                    else ""
                )
                dep_text = (
                    f"\n*Dependency Issue*: {self.data.dependency_issue}"
                    if self.data.dependency_issue
                    else ""
                )
                dep_comp_text = (
                    f"\n*Dependency Component*: {self.data.dependency_component}"
                    if self.data.dependency_component
                    else ""
                )

                consolidation_text = ""
                if self.data.consolidation_summary:
                    consolidation_text = (
                        f"\n\n*Sibling consolidation analysis:*\n{self.data.consolidation_summary}"
                    )

                return (
                    f"{resolution}"
                    f"*Package*: {self.data.package}"
                    f"{justification_text}"
                    f"{triage_summary_text}"
                    f"{dep_comp_text}"
                    f"{dep_text}"
                    f"{fix_version_text}"
                    f"{consolidation_text}"
                    f"{follow_up_note}"
                    f"{confidence_text}{TRIAGE_DISCLAIMER}"
                )

            case ClarificationNeededData():
                package_text = f"\n*Package*: {self.data.package}" if self.data.package else ""
                dep_comp_text = (
                    f"\n*Dependency Component*: {self.data.dependency_component}"
                    if self.data.dependency_component
                    else ""
                )
                return (
                    f"{resolution}"
                    f"*Findings*: {self.data.findings}\n"
                    f"*Additional info needed*: {self.data.additional_info_needed}"
                    f"{package_text}{dep_comp_text}"
                    f"{confidence_text}{TRIAGE_DISCLAIMER}"
                )

            case OpenEndedAnalysisData():
                return (
                    f"*Summary*: {self.data.summary}\n"
                    f"*Recommendation*: {self.data.recommendation}"
                    f"{AUTOMATED_RESOLUTION_NOT_SUPPORTED}"
                    f"{confidence_text}{TRIAGE_DISCLAIMER}"
                )

            case PostponedData():
                pending_text = "\n".join(f"* {key}" for key in self.data.pending_issues)
                if len(self.data.pending_issues) == 1:
                    heading = "*Waiting for*:"
                else:
                    heading = "*Waiting for at least one of*:"
                blocker_line = (
                    f"\n*Blockers*: {','.join(self.data.blocker_references)}"
                    if self.data.blocker_references
                    else ""
                )
                # Changes here must be reflected in the `ymir.sweep` regular expressions
                # otherwise the postponed issue processing will break
                return (
                    f"{resolution}"
                    f"*Summary*: {self.data.summary}\n"
                    f"{heading}\n{pending_text}\n"
                    f"{blocker_line}"
                    f"{POSTPONEMENT_NOTE}"
                    f"{confidence_text}{TRIAGE_DISCLAIMER}"
                )

            case NotAffectedData():
                category = self.data.justification_category or "Not Affected"
                vex_guide = (
                    "\n\n_See [VEX Not Affected Justifications|"
                    "https://redhat.atlassian.net/wiki/spaces/PRODSEC/pages/289223326]"
                    " for justification category definitions._"
                )
                return (
                    f"*Recommendation: Not a Bug / {category}*\n\n"
                    f"{self.data.explanation}{vex_guide}{confidence_text}{TRIAGE_DISCLAIMER}"
                )

            case NotDirectlyVulnerableData():
                dep = self.data.dependency_component
                ref = ""
                if self.data.dependency_issue or self.data.dependency_nevr:
                    ref_bits = [b for b in (self.data.dependency_nevr, self.data.dependency_issue) if b]
                    ref = f" ({', '.join(ref_bits)})"
                sonames = (
                    f"\n*Linked Library*: {', '.join(self.data.linked_sonames)}"
                    if self.data.linked_sonames
                    else ""
                )
                # The evidence (spec/RPM/applicability source reference) is what
                # backs the verdict; reviewers must see it, not just the summary.
                evidence = f"\n\n*Evidence*: {self.data.evidence}" if self.data.evidence else ""
                justification = f"\n\n{self.data.justification}" if self.data.justification else ""
                return (
                    f"*Recommendation: Won't Do / Not a {self.data.package} vulnerability*\n\n"
                    f"*Vulnerability Component*: {dep}{ref}"
                    f"{sonames}{justification}{evidence}\n\n"
                    f"No rebuild of {self.data.package} is required; the fix ships with {dep}."
                    f"{confidence_text}{TRIAGE_DISCLAIMER}"
                )

            case AlreadyFixedData():
                lines = [f"{resolution}*Package*: {self.data.package}\n"]
                if self.data.package_nvr and self.data.package_issue_key:
                    lines.append(
                        f"*Build with Fix*: {self.data.package_nvr} ({self.data.package_issue_key})\n"
                    )
                if self.data.required_dependency_nvr and self.data.dependency_issue_key:
                    lines.append(
                        f"*Required Dependency Fix*: {self.data.required_dependency_nvr} "
                        f"({self.data.dependency_issue_key})\n"
                    )
                if self.data.used_dependency_nvr:
                    lines.append(f"*Dependency Observed in Build*: {self.data.used_dependency_nvr}\n")
                lines.append(f"\n{self.data.explanation}\n\n")
                if self.data.package_nvr:
                    lines.append(
                        f"*Action Required*: Add build {self.data.package_nvr} to the errata for "
                        f"{self.data.fix_version or 'the appropriate release'}."
                    )
                else:
                    lines.append(
                        "*Action Required*: Search for the existing build and add this ticket to the "
                        "appropriate Errata."
                    )
                lines.append(f"{AUTOMATED_RESOLUTION_NOT_SUPPORTED}{confidence_text}{TRIAGE_DISCLAIMER}")
                return "".join(lines)

            case ErrorData():
                return f"{resolution}*Details*: {self.data.details}{confidence_text}{TRIAGE_DISCLAIMER}"

            case _:
                # Fallback to JSON format
                return self.model_dump_json(indent=4)


# ============================================================================
# Build Agent Schemas
# ============================================================================

# Konflux registers build_package itself. Modular packages and RHEL majors listed
# in COPR_RHEL_MAJORS stay on Copr, so the gateway also advertises Copr under
# these names when BUILD_BACKEND=konflux.
MODULAR_COPR_BUILD_TOOL = "build_package_copr"
MODULAR_COPR_DOWNLOAD_TOOL = "download_artifacts_copr"


class BuildInstructionsInput(BaseModel):
    """Input schema for the build agent instructions template."""

    has_extract_log_snippets: bool = Field(
        default=False,
        description="Whether both gateway log download and extraction tools are available",
    )
    download_tool_name: str = Field(
        default="download_artifacts",
        description="Gateway tool that downloads the failed build's logs",
    )


class BuildInputSchema(BaseModel):
    """Inputs for deterministic build execution (Copr or Konflux)."""

    srpm_path: Path = Field(description="Path to SRPM to build or inspect for architecture tags")
    dist_git_branch: str = Field(description="dist-git branch to update")
    jira_issue: str | None = Field(description="Jira issue to reference as resolved")
    module_stream: str | None = Field(
        default=None,
        description=(
            "'module:stream' to enable in the Copr chroot buildroot (e.g. 'postgresql:16') "
            "so BuildRequires from a modular package resolve. None for non-modular builds."
        ),
    )
    # Konflux-only fields (Copr ignores them). The Konflux backend builds from a
    # pushed git ref rather than a local SRPM, so the caller supplies these once
    # the fork branch has been pushed.
    git_url: str | None = Field(default=None, description="Clonable fork URL holding the pushed commit")
    revision: str | None = Field(default=None, description="Pushed commit SHA to build")
    package_name: str | None = Field(default=None, description="RPM package name")
    target_branch: str | None = Field(default=None, description="dist-git branch the build targets")
    specfile: str | None = Field(
        default=None, description="Discovered spec filename when it differs from <package>.spec"
    )


class BuildResult(BaseModel):
    """Structured result shared by the Copr tool and its workflow callers."""

    success: bool = Field(description="Whether the build succeeded")
    is_timeout: bool = Field(default=False, description="Whether the build failed due to a timeout")
    error_message: str | None = Field(description="Error message in case of failure", default=None)
    artifacts_urls: list[str] | None = Field(
        description="URLs to build artifacts (logs and RPM files)", default=None
    )
    build_url: str | None = Field(
        description="Link to the Copr build page (e.g. for linking from a Jira comment)", default=None
    )


class BuildFailureAnalysisInput(BuildInputSchema):
    """Give the analyst an existing failed build, never a request to submit one."""

    build_result: BuildResult


class BuildFailureAnalysisOutput(BaseModel):
    error: str = Field(
        min_length=1, description="Explanation of the existing build failure based on its logs"
    )


class BuildOutputSchema(BaseModel):
    """Build outcome for workflow routing, with optional LLM failure diagnosis."""

    success: bool = Field(description="Whether the build was successfully completed")
    error: str | None = Field(description="Specific details about an error")
    is_timeout: bool = Field(default=False, description="Whether the build failed due to a timeout")
    is_infra_error: bool = Field(
        default=False,
        description="Whether the failure was caused by a Copr API or infrastructure error, not a build error",
    )
    build_url: str | None = Field(
        description="Link to the Copr build page, when a build was actually submitted", default=None
    )


# ============================================================================
# Log Agent Schemas
# ============================================================================


class LogInputSchema(BaseModel):
    """Input schema for the log agent."""

    jira_issue: str | None = Field(description="Jira issue to reference as resolved")
    changes_summary: str = Field(description="Summary of performed changes")
    source_changelog: str | None = Field(
        default=None,
        description="Changelog message from the source commit to reuse, if available",
    )
    canonical_title: str | None = Field(
        default=None,
        description="Validated display data copied exactly into commit, MR, and changelog titles",
    )


class LogOutputSchema(BaseModel):
    """Output schema for the log agent."""

    title: str = Field(description="Title to use for commit message and MR")
    description: str = Field(description="Description of changes for commit message and MR")


class TitleInputSchema(BaseModel):
    """Input schema for the title-only agent's non-CVE canonical title generation."""

    jira_summary: str = Field(description="Jira summary for context; do not copy verbatim by default")
    changes_summary: str = Field(description="Summary of performed changes")
    source_changelog: str | None = Field(
        default=None,
        description="Changelog message from the source commit, if available",
    )


class TitleOutputSchema(BaseModel):
    """Output schema for the title-only agent's non-CVE canonical title generation."""

    title: str = Field(description="Generated commit, merge request, and changelog title")


# ============================================================================
# Merge Request Agent Schemas
# ============================================================================


class MergeRequestInputSchema(BaseModel):
    """Input schema for the merge request agent."""

    local_clone: Path = Field(description="Path to the local clone of forked dist-git repository")
    package: str = Field(description="Package to update")
    dist_git_branch: str = Field(description="dist-git branch to update")
    jira_issue: str = Field(description="Jira issue identifier")
    merge_request_url: str = Field(description="URL of the merge request")
    merge_request_title: str = Field(description="Title of the MR")
    merge_request_description: str = Field(description="Description of the MR")
    comments: str = Field(description="List of MR comments as a JSON string, including schema")
    fedora_clone: Path | None = Field(
        description=(
            "Path to the local clone of corresponding Fedora repository (rawhide branch), "
            "None if clone failed"
        ),
    )
    build_error: str | None = Field(description="Error encountered during package build")


class MergeRequestOutputSchema(BaseModel):
    success: bool = Field(description="Whether the MR update was successfully completed")
    status: str = Field(
        description="MR update status with details of changes performed, in a form of a commit message"
    )
    srpm_path: Path | None = Field(description="Absolute path to generated SRPM")
    files_to_git_add: list[str] | None = Field(
        description="List of files that should be git added and committed"
    )
    error: str | None = Field(description="Specific details about an error")


# ============================================================================
# Merge Request Metadata Cache Schema
# ============================================================================


class CachedMRMetadata(BaseModel):
    """Redis record for a canonical title shared by an issue family.

    The key identifies the package/family. The source Jira issue, digest, and
    timestamp decide whether a newer source summary may atomically replace it.
    """

    title: str = Field(description="Canonical commit, merge request, and changelog title")
    package: str = Field(description="Package name")
    issue_identity: str = Field(description="Normalized CVE set or non-CVE Jira clone-root key")
    summary_source_issue: str = Field(description="Jira issue that supplied the canonical title")
    summary_digest: str = Field(description="Digest used to invalidate the record after a summary update")
    summary_updated: str | None = Field(
        default=None,
        description="Jira updated timestamp for ordering invalidations",
    )


# ============================================================================
# MR Consolidation Schemas
# ============================================================================


class MergeConsolidationJob(BaseModel):
    """A job in the MR consolidation queue.

    Stored as a Redis hash field value under the ``merge_consolidation_queue``
    key, or ``merge_consolidation_queue_sustaining`` for the sustaining bucket.
    """

    package: str = Field(description="RPM package name")
    target_branch: str = Field(description="Dist-git branch the MRs target")
    active: bool = Field(default=False, description="Whether this job is currently being processed")
    submitted_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        description="When this job was submitted",
    )
    source_issues: UniqueSortedList | None = Field(
        default=None,
        description="When set, consolidate only the MRs for these specific Jira issue keys "
        "(label-triggered mode). When None, pick the two oldest open MRs (auto mode). "
        "Always stored sorted for deterministic logging and span correlation.",
    )
    activated_at: datetime | None = Field(
        default=None,
        description="When this job was promoted from :pending to :active by pick_next_job. "
        "Set by the caller immediately after Lua promotion; used by sweep_stale_active_jobs "
        "to measure genuine active-time rather than total queue-time.",
    )
    release_strategy: str | None = Field(
        default=None,
        description="Release strategy override from package config ('merged' or 'per_commit'). "
        "When None, the agent uses the RELEASE_STRATEGY environment variable or its default.",
    )


class ConsolidationReleaseStrategy(Enum):
    """Controls how the package release number is handled during consolidation."""

    MERGED = "merged"
    PER_COMMIT = "per_commit"


class PackageConsolidationConfig(BaseModel):
    """Machine-readable consolidation config from the per-package rules repo.

    Parsed from the ``consolidation`` section of
    ``gitlab.com/redhat/centos-stream/rules/<package>/ymir.yaml``.
    """

    merge_mrs: bool = Field(
        default=True,
        description="Whether to consolidate multiple backport MRs into one",
    )
    release_strategy: ConsolidationReleaseStrategy = Field(
        default=ConsolidationReleaseStrategy.PER_COMMIT,
        description="How to handle release numbers: 'merged' for a single bump, "
        "'per_commit' for one bump per original commit",
    )


class PackageBranchCreationConfig(BaseModel):
    """Machine-readable branch creation config from the per-package rules repo.

    Parsed from the ``branch_creation`` section of
    ``gitlab.com/redhat/centos-stream/rules/<package>/ymir.yaml``.
    """

    automatic: bool = Field(
        default=True,
        description="Whether Ymir may automatically create missing internal z-stream branches",
    )


class AutoProcessingMode(StrEnum):
    """How far Ymir drives an issue after triage."""

    FULL = "full"
    TRIAGE_ONLY = "triage_only"


class PackageAutoProcessingConfig(BaseModel):
    """Machine-readable auto-processing config from the per-package rules repo.

    Parsed from the ``auto_processing`` section of
    ``gitlab.com/redhat/centos-stream/rules/<package>/ymir.yaml``.

    ``triage_only`` stops after triage: the resolution is labeled with a
    ``ymir_triaged_deferred_*`` label and the fix pipeline is not queued.
    A maintainer can add ``ymir_todo`` later to run the full pipeline.
    """

    mode: AutoProcessingMode = Field(
        default=AutoProcessingMode.FULL,
        description="'full' runs the downstream fix pipeline; 'triage_only' stops after triage",
    )


class PackageReproducerFmfConfig(BaseModel):
    """Package-specific FMF metadata added to the default reproducer template."""

    model_config = ConfigDict(extra="forbid")

    require: list[str] = Field(
        default_factory=list,
        description="Additional packages required by the reproducer",
    )
    recommend: list[str] = Field(
        default_factory=list,
        description="Optional packages recommended by the reproducer",
    )
    environment: dict[str, str] = Field(
        default_factory=dict,
        description="Environment variables required by the reproducer",
    )
    duration: str | None = Field(default=None, description="FMF test duration override")
    tier: str | int | None = Field(default=None, description="FMF test tier override")
    tag: list[str] = Field(default_factory=list, description="Additional FMF test tags")


class PackageReproducerContextConfig(BaseModel):
    """Generic package context mappings used to render FMF values."""

    model_config = ConfigDict(extra="forbid")

    by_fix_version: dict[str, dict[str, str]] = Field(
        default_factory=dict,
        description="Context variables selected by the exact Jira fix version",
    )


class PackageReproducerConfig(BaseModel):
    """Machine-readable reproducer config from the per-package rules repo.

    Parsed from the ``reproducer`` section of
    ``gitlab.com/redhat/centos-stream/rules/<package>/ymir.yaml``.
    """

    enabled: bool = Field(
        default=False,
        description="Whether to run the Ymir reproducer workflow for this package",
    )
    test_repository: str | None = Field(
        default=None,
        description=(
            "GitLab.com repository URL under the redhat namespace used to clone, search, "
            "and publish reproducer tests. Defaults to "
            "https://gitlab.com/redhat/rhel/tests/<package>."
        ),
    )
    test_directory_prefix: str | None = Field(
        default=None,
        description=(
            "Optional repository-relative prefix prepended to new reproducer test directories. "
            "Existing tests keep their discovered path."
        ),
    )
    fmf: PackageReproducerFmfConfig = Field(
        default_factory=PackageReproducerFmfConfig,
        description="Package-specific FMF metadata merged into the default reproducer template",
    )
    context: PackageReproducerContextConfig = Field(
        default_factory=PackageReproducerContextConfig,
        description="Package-specific context used to render FMF metadata templates",
    )

    @field_validator("test_repository")
    @classmethod
    def validate_test_repository(cls, value: str | None) -> str | None:
        if value is None:
            return None

        parsed = urlsplit(value)
        try:
            port = parsed.port
        except ValueError as exc:
            raise ValueError("test_repository must use a valid HTTPS port") from exc
        if port not in (None, 443):
            raise ValueError("test_repository must use the default HTTPS port 443")

        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or parsed.path in {"", "/"}
        ):
            raise ValueError("test_repository must be a credential-free HTTPS repository URL")

        decoded_path = parsed.path
        while True:
            next_path = unquote(decoded_path)
            if next_path == decoded_path:
                break
            decoded_path = next_path

        path_parts = decoded_path.strip("/").split("/")
        if any(part in {".", ".."} for part in path_parts):
            raise ValueError("test_repository must not contain '.' or '..' path segments")

        if (
            parsed.hostname != REPRODUCER_TEST_REPOSITORY_HOST
            or len(path_parts) < 2
            or path_parts[0] != "redhat"
            or any(not part for part in path_parts)
        ):
            raise ValueError(
                f"test_repository must be a {REPRODUCER_TEST_REPOSITORY_HOST} repository "
                "under the redhat namespace"
            )

        return value.rstrip("/")

    @field_validator("test_directory_prefix")
    @classmethod
    def validate_test_directory_prefix(cls, value: str | None) -> str | None:
        if value is None:
            return None

        path = PurePosixPath(value)
        if not value.strip() or path.is_absolute() or ".." in path.parts or not path.parts:
            raise ValueError("test_directory_prefix must be a relative path without '..' segments")
        return path.as_posix()


class PackageReleaseBumpingConfig(BaseModel):
    """Machine-readable release bumping config from the per-package rules repo.

    Parsed from the ``release_bumping`` section of
    ``gitlab.com/redhat/centos-stream/rules/<package>/ymir.yaml``.
    """

    abandon_autorelease: bool = Field(
        default=False,
        description="If true, %autorelease is not used for Z-stream releases and a numeric "
        "release counter is used instead",
    )
    treat_maintenance_rhel_as_zstream: bool = Field(
        default=False,
        description="If true, CentOS Stream branches for a RHEL version in maintenance phase "
        "(e.g. c8s) get Z-Stream release bumping (checked against the internal RHEL branch) "
        "instead of a plain Y-Stream bump",
    )
    disregard_zstream_nvr_policy: bool = Field(
        default=False,
        description="If true, a plain Y-Stream bump is used even for Z-Stream branches and "
        "maintenance-phase RHEL CentOS Stream branches, instead of the strict Z-Stream NVR "
        "ordering policy",
    )


class MRConsolidationInputSchema(BaseModel):
    """Input schema for the MR consolidation agent."""

    local_clone: Path = Field(description="Path to the local clone of forked dist-git repository")
    package: str = Field(description="Package name")
    dist_git_branch: str = Field(description="Target dist-git branch")
    mr_branches: list[str] = Field(description="Source branches of the MRs being consolidated")
    mr_descriptions: list[str] = Field(description="Descriptions of the MRs being consolidated")
    mr_titles: list[str] = Field(description="Titles of the MRs being consolidated")
    jira_issues: list[str] = Field(description="Jira issues resolved by the source MRs")
    release_strategy: str = Field(description="Release strategy: 'merged' or 'per_commit'")
    build_error: str | None = Field(default=None, description="Error encountered during package build")


class MRConsolidationOutputSchema(BaseModel):
    """Output schema for the MR consolidation agent."""

    success: bool = Field(description="Whether the consolidation was successfully completed")
    status: str = Field(description="Consolidation status with details of how the merge was performed")
    srpm_path: Path | None = Field(default=None, description="Absolute path to generated SRPM")
    error: str | None = Field(default=None, description="Specific details about an error")
    files_to_git_add: list[str] | None = Field(
        default=None,
        description="List of files that should be git added and committed",
    )


# ============================================================================
# GitLab Tools Schemas
# ============================================================================


class OpenMergeRequestResult(BaseModel):
    """Result of opening a merge request."""

    url: str = Field(description="URL of the merge request")
    is_new_mr: bool = Field(description="True if newly created, False if an existing MR was reused")


class FailedPipelineJob(BaseModel):
    """Represents a failed job in a GitLab pipeline."""

    id: str = Field(description="Pipeline job ID as a string")
    name: str = Field(description="Name of the job")
    url: str = Field(description="Full URL to the job in GitLab")
    status: str = Field(description="Job status (e.g. failed, canceled)")
    stage: str = Field(description="Pipeline stage the job belongs to")
    artifacts_url: str = Field(description="URL to browse job artifacts, empty string if no artifacts")
    allow_failure: bool = Field(
        default=False,
        description="True if the job is allowed to fail (allow_failure: true in .gitlab-ci.yml). "
        "A job with allow_failure=true does not block the pipeline even when it fails.",
    )


class CommentReply(BaseModel):
    """Represents a reply comment in a discussion thread."""

    author: str | None = Field(description="Username of the reply author")
    message: str | None = Field(description="The reply message text")
    created_at: datetime | None = Field(description="Timestamp when reply was created")


class MergeRequestComment(BaseModel):
    """Represents a comment from a GitLab merge request by an authorized member."""

    author: str | None = Field(description="Username of the comment author")
    message: str | None = Field(description="The comment message text")
    created_at: datetime | None = Field(description="Timestamp when comment was created")
    file_path: str = Field(
        default="",
        description="File path if comment targets specific code, empty for general comments",
    )
    line_number: int | None = Field(
        default=None,
        description="Line number in the current state of the file. "
        "WARNING: If subsequent commits modified the file after this comment "
        "was made, this line number may differ from where the comment was "
        "originally placed. None for general comments.",
    )
    line_type: str = Field(
        default="",
        description="Type of line in the diff: 'new' (added line), "
        "'old' (removed line), 'unchanged' (context line), "
        "or empty for general comments",
    )
    discussion_id: str = Field(default="", description="Discussion/thread ID this comment belongs to")
    replies: list[CommentReply] = Field(
        default_factory=list,
        description="List of replies to this comment in the thread, ordered chronologically",
    )


MergeRequestComments = RootModel[list[MergeRequestComment]]


class MergeRequestDetails(BaseModel):
    source_repo: str = Field(description="Clonable git URL of source project of the MR (fork)")
    source_branch: str = Field(description="Source branch of the MR")
    target_repo_name: str = Field(description="Name of the target repository (package name)")
    target_branch: str = Field(description="Target branch of the MR")
    title: str = Field(description="Title of the MR")
    description: str = Field(description="Description of the MR")
    last_updated_at: datetime = Field(description="Timestamp of the last update (push)")
    comments: MergeRequestComments = Field(description="List of relevant MR comments")


# ============================================================================
# Issue Verification Types
# ============================================================================


class IssueStatus(StrEnum):
    NEW = "New"
    PLANNING = "Planning"  # RHEL only
    REFINEMENT = "Refinement"  # RHELMISC only
    IN_PROGRESS = "In Progress"
    INTEGRATION = "Integration"  # RHEL only
    RELEASE_PENDING = "Release Pending"  # RHEL only
    DONE = "Done"  # RHEL ONLY
    CLOSED = "Closed"


class TestCoverage(StrEnum):
    MANUAL = "Manual"
    AUTOMATED = "Automated"
    REGRESSION_ONLY = "RegressionOnly"
    NEW_TEST_COVERAGE = "New Test Coverage"


class PreliminaryTesting(StrEnum):
    REQUESTED = "Requested"
    FAIL = "Fail"
    PASS = "Pass"  # noqa: S105
    READY = "Ready"


class ErrataStatus(StrEnum):
    NEW_FILES = "NEW_FILES"
    QE = "QE"
    REL_PREP = "REL_PREP"
    PUSH_READY = "PUSH_READY"
    IN_PUSH = "IN_PUSH"
    DROPPED_NO_SHIP = "DROPPED_NO_SHIP"
    SHIPPED_LIVE = "SHIPPED_LIVE"


class ErrataComment(BaseModel):
    authorName: str
    authorEmail: str | None
    created: datetime
    body: str


class Erratum(BaseModel):
    id: int
    full_advisory: str
    url: str
    synopsis: str
    status: ErrataStatus
    jira_issues: list[str]
    release_id: int
    publish_date: datetime | None
    last_status_transition_timestamp: datetime
    assigned_to_email: str
    package_owner_email: str


class FullErratum(Erratum):
    comments: list[ErrataComment] | None = None


class GitlabMergeRequestState(StrEnum):
    OPEN = "opened"
    CLOSED = "closed"
    MERGED = "merged"


class GitlabMergeRequest(BaseModel):
    project: str
    iid: int
    url: str
    title: str
    description: str
    state: GitlabMergeRequestState
    merged_at: datetime | None


class Issue(BaseModel):
    """A representation of a JIRA issue, with fields that we care about for RHEL development.

    RHEL development occurs in two JIRA projects - RHELMISC and RHEL, while many fields
    are standard in JIRA or common to both, some fields will only be populated for RHEL issues.

    Defects and enhancements are covered in the RHEL project, the RHELMISC project is used for
    tracking related activities of various types; we'll use issues in RHELMISC to tag Errata for
    human attention.
    """

    key: str
    url: str
    assigned_team: str | None = None
    summary: str
    components: list[str]
    status: IssueStatus
    labels: list[str]
    fix_versions: list[str]
    errata_link: str | None  # RHEL only
    fixed_in_build: str | None = None  # RHEL only
    test_coverage: list[TestCoverage] | None = None  # RHEL only
    preliminary_testing: PreliminaryTesting | None = None  # RHEL only


class JiraComment(ErrataComment):
    id: str


class FullIssue(Issue):
    description: str
    comments: list[JiraComment]


class TestingFarmRequestState(StrEnum):
    NEW = "new"
    QUEUED = "queued"
    RUNNING = "running"
    ERROR = "error"
    CANCELED = "canceled"
    CANCEL_REQUESTED = "cancel-requested"
    COMPLETE = "complete"


class TestingFarmRequestResult(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    SKIPPED = "skipped"
    UNKNOWN = "unknown"
    ERROR = "error"


class TestingFarmRequest(BaseModel):
    id: str
    url: str
    state: TestingFarmRequestState
    result: TestingFarmRequestResult = TestingFarmRequestResult.UNKNOWN
    error_reason: str | None = None
    result_xunit_url: str | None = None
    created: datetime
    updated: datetime

    # We save the raw data to use during test reproduction
    test_data: dict[str, Any]
    environments_data: list[dict[str, Any]]

    @property
    def arches(self) -> list[str]:
        return [env["arch"] for env in self.environments_data]

    @property
    def build_nvr(self) -> str:
        versions = {
            variables["BUILDS"]
            for env in self.environments_data
            if (variables := env.get("variables")) and "BUILDS" in variables
        }
        if len(versions) == 1:
            return versions.pop()

        artifacts = {
            id
            for env in self.environments_data
            for artifact in env.get("artifacts", [])
            if artifact.get("type") == "redhat-brew-build" and (id := artifact.get("id"))
        }
        if len(artifacts) == 1:
            return artifacts.pop()

        raise ValueError("Can't determine package version for request")


class YmirTag(BaseModel):
    """A magic string appearing in the description of an issue that
    associates it with a particular resource - like an erratum.

    This method of labelling issues and the format is borrowed from NEWA.
    Using a custom field would be cleaner.
    """

    type: Literal["needs_attention"]
    resource: Literal["erratum"]
    id: str

    _LEGACY_PREFIXES = ("JOTNAR",)

    def __str__(self) -> str:
        return f"::: YMIR {self.type} E: {self.id.strip()} :::"

    def all_formats(self) -> list[str]:
        """Current and legacy tag strings for backwards-compatible search."""
        return [str(self)] + [f"::: {p} {self.type} E: {self.id.strip()} :::" for p in self._LEGACY_PREFIXES]


class TestingState(StrEnum):
    NOT_RUNNING = "tests-not-running"
    PENDING = "tests-pending"
    RUNNING = "tests-running"
    ERROR = "tests-error"
    FAILED = "tests-failed"
    PASSED = "tests-passed"
    WAIVED = "tests-waived"


# ============================================================================
# Errata Workflow Models
# ============================================================================


class ErratumPackageFileList(RootModel):
    """Map variant and architecture to a set of subpackage names shipped for that architecture.

    Example::

        {
            "AppStream": {
                "SRPMS": {"libtiff"},
                "aarch64": {"libtiff", "libtiff-devel", ...}
            }
        }
    """

    root: dict[str, dict[str, set[str]]]


class ErratumBuild(BaseModel):
    """A single erratum build: NVR + package file list."""

    nvr: str
    package_file_list: ErratumPackageFileList


class ErratumBuildMap(RootModel):
    """Map package name to ErratumBuild."""

    root: dict[str, ErratumBuild]


class TransitionRuleOutcome(StrEnum):
    BLOCK = "BLOCK"
    OK = "OK"
    UNKNOWN = "UNKNOWN"


class TransitionRule(BaseModel):
    name: str
    outcome: TransitionRuleOutcome
    details: str


class TransitionRuleSet(BaseModel):
    from_status: ErrataStatus
    to_status: ErrataStatus
    rules: list[TransitionRule]

    @property
    def all_ok(self) -> bool:
        return all(rule.outcome == TransitionRuleOutcome.OK for rule in self.rules)


class ErratumPushStatus(StrEnum):
    QUEUED = "QUEUED"
    READY = "READY"
    RUNNING = "RUNNING"
    WAITING_ON_PUB = "WAITING_ON_PUB"
    POST_PUSH_PROCESSING = "POST_PUSH_PROCESSING"
    COMPLETE = "COMPLETE"
    FAILED = "FAILED"


class ErratumPushDetails(BaseModel):
    status: ErratumPushStatus | None
    updated_at: datetime | None


class RHELVersion(BaseModel):
    major: int
    minor: int
    micro: int | None
    stream: str

    def __str__(self):
        if self.micro is not None:
            return f"RHEL-{self.major}.{self.minor}.{self.micro}.{self.stream}"
        return f"RHEL-{self.major}.{self.minor}.{self.stream}"

    @property
    def parent(self) -> "RHELVersion | None":
        """The release that the release inherits builds from."""
        if self.stream != "GA":
            return RHELVersion(
                major=self.major,
                minor=self.minor,
                micro=self.micro,
                stream="GA",
            )

        if self.minor > 0:
            one_minor_version_up = self.minor - 1
            match self.major:
                case 10:
                    return RHELVersion(
                        major=self.major,
                        minor=one_minor_version_up,
                        micro=self.micro,
                        stream="Z",
                    )
                case 9 | 8:
                    if one_minor_version_up % 2 == 1:
                        return RHELVersion(
                            major=self.major,
                            minor=one_minor_version_up,
                            micro=self.micro,
                            stream="Z.MAIN",
                        )
                    return RHELVersion(
                        major=self.major,
                        minor=one_minor_version_up,
                        micro=self.micro,
                        stream="Z.MAIN+EUS",
                    )

        return None

    @staticmethod
    def from_str(version_string: str) -> "RHELVersion | None":
        version_string = version_string.strip().upper()
        pattern = r"RHEL-(\d+)\.(\d+)(?:\.(\d+))?\.([^\d].*)$"
        match = re.match(pattern, version_string)
        if match is not None:
            version = RHELVersion(
                major=int(match.group(1)),
                minor=int(match.group(2)),
                micro=int(match.group(3)) if match.group(3) else None,
                stream=match.group(4),
            )
            if version_string != str(version):
                raise ValueError(f"round-trip mismatch: {version_string!r} != {str(version)!r}")
            return version
        return None


class RHELRelease(BaseModel):
    version: str
    ship_date: datetime | None  # None means already shipped

    @property
    def shipped(self):
        return self.ship_date is None or self.ship_date < datetime.now(tz=UTC)


class WorkflowResult(BaseModel):
    """Represents the result of running a workflow once."""

    status: str = Field(description="A message describing what happened during the workflow run and why")
    reschedule_in: float = Field(
        description="Delay in seconds to reschedule the work item. Negative value means don't reschedule"
    )


# ============================================================================
# Reproducer Agent Schemas
# ============================================================================


class ReproducerInputSchema(BaseModel):
    """Input schema for the reproducer agent."""

    jira_issue: str = Field(description="Jira issue identifier")
    package: str | None = Field(default=None, description="Package name")
    cve_id: str | None = Field(default=None, description="CVE identifier")
    patch_urls: list[str] | None = Field(default=None, description="List of URLs to upstream patches")
    triage_summary: str | None = Field(
        default=None,
        description="Triage context: what was investigated and guidance on how the reproducer should be done",
    )
    fix_version: str | None = Field(default=None, description="Fix version in Jira (e.g., 'rhel-9.8')")
    target_branch: str | None = Field(default=None, description="Target dist-git branch")


class ReproducerOutputSchema(BaseModel):
    """Output schema for the reproducer agent."""

    jira_issue: str = Field(description="Jira issue identifier")
    success: bool = Field(description="Whether the reproducer was successfully completed")
    reproducer_type: Literal["cve", "bug"] = Field(description="Type of reproducer: 'cve' or 'bug'")
    package: str = Field(description="Resolved package name")
    compose: str | None = Field(default=None, description="RHEL compose used for TF verification")
    arch: str | None = Field(default=None, description="Architecture used for TF verification")
    test_directory: str | None = Field(
        default=None,
        description=(
            "Path of the test directory relative to the tests repo clone root "
            "(e.g. 'Security/CVE-2025-12345' or 'Regression/RHEL-12345'). "
            "Required when success is true and files must be committed to an MR. "
            "Orchestration uses this path as-is; do not invent alternate locations."
        ),
    )
    test_mr_url: str | None = Field(default=None, description="URL of the test merge request")
    testing_farm_request_id: str | None = Field(
        default=None, description="Testing Farm request ID for the submitted test run"
    )
    pass_fail_criteria: str = Field(description="Criteria used to determine pass or fail")
    summary: str = Field(description="Summary of the reproducer result")
    not_reproducible_reason: str | None = Field(
        default=None, description="Reason the issue could not be reproduced, if applicable"
    )
    test_already_exists: bool = Field(
        default=False,
        description="Whether a test for this issue already exists in the tests repository",
    )
    existing_mr_url: str | None = Field(
        default=None,
        description="URL of an existing open reproducer MR that was reused or adapted",
    )
    adapted_existing: bool = Field(
        default=False,
        description="True when an existing test/MR was adapted to work on this stream",
    )
    lock_deferred: bool = Field(
        default=False,
        description=(
            "Legacy output flag; queue orchestration now blocks at workflow start "
            "instead of deferring MR creation with a long delayed retry"
        ),
    )
    retryable_error: bool = Field(
        default=False,
        description=(
            "True when the run failed due to transient infra (e.g. Testing Farm "
            "provisioning) and should be scheduled for retry like triage Resolution.ERROR"
        ),
    )
