"""
Common utility functions shared across the BeeAI system.
"""

import asyncio
import gzip
import logging
import os
import re
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any, TypeVar, overload

import httpx
import koji
from beeai_framework.middleware.trajectory import GlobalTrajectoryMiddleware
from beeai_framework.tools import Tool, ToolError
from beeai_framework.tools.mcp import MCPTool
from beeai_framework.tools.types import JSONToolOutput, StringToolOutput
from mcp import ClientSession
from mcp.client.sse import sse_client
from mcp.types import CallToolResult, TextContent
from pydantic import BaseModel
from specfile import Specfile
from specfile.exceptions import SpecfileException
from specfile.sourcelist import Sourcelist
from specfile.sources import Patches, Sources
from specfile.utils import EVR, NEVR, NEVRA

from ymir.common.base_utils import is_cs_branch
from ymir.common.config import current_rhel_config_override
from ymir.common.constants import BREWHUB_URL, CENTOS_STREAM_KOJIHUB_URL
from ymir.common.logging_setup import get_trajectory_writeable
from ymir.common.version_utils import (
    construct_internal_branch_name,
    get_fix_version_variants,
    get_maintenance_majors,
    parse_rhel_version,
)

logger = logging.getLogger(__name__)

FIXED_IN_BUILD_CUSTOM_FIELD = "customfield_10578"
DOWNSTREAM_COMPONENT_CUSTOM_FIELD = "customfield_10669"  # Downstream Component Name

ToolResultT = TypeVar("ToolResultT", bound=BaseModel)


class _MetaInjectingSession:
    """Transparent wrapper around ``ClientSession`` that injects ``meta``
    into every ``call_tool`` invocation.

    All other attribute accesses are forwarded to the underlying session so
    that ``MCPTool.from_session`` (which calls ``list_tools``, ``initialize``,
    etc.) keeps working unchanged.
    """

    def __init__(self, session: ClientSession, meta: dict[str, Any]) -> None:
        self._session = session
        self._meta = meta

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        read_timeout_seconds: timedelta | None = None,
        progress_callback: Any = None,
        *,
        meta: dict[str, Any] | None = None,
    ) -> CallToolResult:
        merged = {**self._meta, **(meta or {})}
        return await self._session.call_tool(
            name,
            arguments,
            read_timeout_seconds=read_timeout_seconds,
            progress_callback=progress_callback,
            meta=merged,
        )

    def __getattr__(self, name: str) -> Any:
        return getattr(self._session, name)


def get_absolute_path(path: Path, tool: Tool) -> Path:
    """Anchor a relative path to the tool's working directory, or the process cwd.

    An already absolute path is returned unchanged; this does not resolve
    symlinks or normalize the resulting path.
    """
    if path.is_absolute():
        return path
    cwd = (tool.options or {}).get("working_directory") or Path.cwd()
    return Path(cwd) / path


@overload
async def run_tool(
    tool: str | Tool,
    available_tools: list[Tool] | None = None,
    *,
    expected_output: type[ToolResultT],
    **kwargs: Any,
) -> ToolResultT: ...


@overload
async def run_tool(
    tool: str | Tool,
    available_tools: list[Tool] | None = None,
    *,
    expected_output: None = None,
    **kwargs: Any,
) -> str | dict | list: ...


async def run_tool(
    tool: str | Tool,
    available_tools: list[Tool] | None = None,
    *,
    expected_output: type[ToolResultT] | None = None,
    **kwargs: Any,
) -> ToolResultT | str | dict | list:
    """Run a tool once, optionally decoding and validating its result as a model.

    Without ``expected_output``, preserve the unwrapped result, including plain
    text. With a schema, accept either JSON text or structured data and let
    validation errors propagate to the caller.

    Args:
        tool: Tool instance or name to find in ``available_tools``.
        available_tools: Tools to search when ``tool`` is a name.
        expected_output: Optional Pydantic model used to validate the result.
        **kwargs: Input fields passed to the selected tool.

    Returns:
        The validated model when requested, otherwise the unwrapped tool
        output as text or structured data.

    Raises:
        ToolError: The named tool is missing from ``available_tools``.
        pydantic.ValidationError: The result does not match ``expected_output``.
    """
    if isinstance(tool, str):
        selected_tool = next((t for t in available_tools or [] if t.name == tool), None)
        if selected_tool is None:
            raise ToolError(f"Required tool '{tool}' is unavailable")
        tool = selected_tool
    output = await tool.run(input=kwargs).middleware(
        GlobalTrajectoryMiddleware(pretty=True, target=get_trajectory_writeable())
    )
    match output:
        case StringToolOutput():
            result = output.get_text_content()
        case JSONToolOutput():
            result = output.to_json_safe()
        case _:
            result = str(output)
    if isinstance(result, list):
        result = [_unpack_tool_result(item) for item in result]
    else:
        result = _unpack_tool_result(result)
    if expected_output is not None:
        if isinstance(result, str):
            return expected_output.model_validate_json(result)
        return expected_output.model_validate(result)
    return result


def _unpack_tool_result(result: Any) -> Any:
    """Extract text blocks and unwrap dictionaries containing only ``result``."""
    if isinstance(result, TextContent):
        result = result.text
    if isinstance(result, dict) and len(result) == 1 and "result" in result:
        result = result["result"]
    return result


def _is_connection_error(exc: Exception) -> bool:
    """Recognize connection errors, including those nested in exception groups."""
    if isinstance(exc, ExceptionGroup):
        return any(_is_connection_error(e) for e in exc.exceptions)
    return isinstance(exc, (httpx.ConnectError, httpx.ReadError, ConnectionError, OSError))


@asynccontextmanager
async def mcp_tools(
    sse_url: str,
    filter: Callable[[str], bool] | None = None,
    max_retries: int = 10,
    retry_delay: float = 3.0,
    call_meta: dict[str, Any] | None = None,
) -> AsyncGenerator[list[MCPTool]]:
    """Connect to an MCP gateway and yield the available tools.

    Only connection errors before the first yield are retried. Caller errors
    from inside the context manager propagate after the session closes.

    Args:
        sse_url: SSE endpoint of the MCP gateway.
        filter: Optional predicate to keep only matching tool names.
        max_retries: How many connection attempts before giving up.
        retry_delay: Seconds between retries.
        call_meta: Optional dict injected as MCP ``_meta`` on every
            ``call_tool`` invocation.  Use this to propagate context
            such as ``{"jira_issue": "RHEL-12345"}`` so that the
            gateway can scope operations per-caller.

    Yields:
        The gateway's tools, optionally filtered by name. The session stays
        open until the context manager exits.
    """
    if (override := current_rhel_config_override.get()) is not None:
        call_meta = call_meta.copy() if call_meta else {}
        call_meta["rhel_config_override"] = override

    connected = False
    for attempt in range(max_retries):
        try:
            caller_error = None
            async with sse_client(sse_url) as (read, write), ClientSession(read, write) as session:
                await session.initialize()
                effective_session: Any = session
                if call_meta:
                    effective_session = _MetaInjectingSession(session, call_meta)
                tools = await MCPTool.from_session(effective_session)
                if filter:
                    tools = [t for t in tools if filter(t.name)]
                connected = True
                try:
                    yield tools
                except Exception as error:
                    # Let the SSE task group exit normally so it cannot wrap an
                    # exception raised by the caller in an ExceptionGroup.
                    caller_error = error
            if caller_error is not None:
                raise caller_error
            return
        except Exception as e:
            if not connected and _is_connection_error(e) and attempt < max_retries - 1:
                logger.warning(
                    "MCP gateway not ready, retrying in %.0fs (attempt %d/%d)...",
                    retry_delay,
                    attempt + 1,
                    max_retries,
                )
                await asyncio.sleep(retry_delay)
                continue
            raise


def _epoch_from_build(build: dict) -> int:
    """Read an authoritative Brew epoch without treating missing or invalid data as zero."""
    epoch = build["epoch"]
    if epoch is None:
        return 0
    if isinstance(epoch, str) and epoch.isdecimal():
        epoch = int(epoch)
    if type(epoch) is not int or epoch < 0:
        logger.warning("Invalid epoch in Brew build %r: %r", build.get("name"), epoch)
        raise ValueError(f"Invalid Brew epoch: {epoch!r}")
    return epoch


def _evr_from_build(build: dict) -> EVR:
    """Extract an EVR from complete Brew build metadata."""
    try:
        for field_name in ("version", "release"):
            if not isinstance(build[field_name], str) or not build[field_name]:
                raise ValueError(f"Invalid Brew {field_name}: {build[field_name]!r}")
        return EVR(
            epoch=_epoch_from_build(build),
            version=build["version"],
            release=build["release"],
        )
    except (KeyError, TypeError, ValueError):
        logger.warning("Incomplete or invalid Brew build metadata for %r", build.get("name"), exc_info=True)
        raise


_YSTREAM_RELEASE_RE = re.compile(r"^(?P<base>.+)\.el(?P<major>\d+)$")
_ZSTREAM_RELEASE_RE = re.compile(r"^(?P<base>.+)\.el(?P<major>\d+)_\d+$")


def _is_inherited_ystream_build(latest: EVR, fixed: EVR) -> bool:
    """Whether a Y-stream build is the same build as a Z-stream fixed build.

    True only when *latest* carries a plain Y-stream dist tag (``.el9``, used by
    CentOS Stream and the Brew Y-stream), *fixed* carries a Z-stream dist tag
    (``.el9_9``) for the same major, and epoch, version and the release base
    (``1`` in ``1.el9``) are identical.
    """
    latest_match = _YSTREAM_RELEASE_RE.match(latest.release)
    fixed_match = _ZSTREAM_RELEASE_RE.match(fixed.release)
    return bool(
        latest_match
        and fixed_match
        and latest.epoch == fixed.epoch
        and latest.version == fixed.version
        and latest_match["major"] == fixed_match["major"]
        and latest_match["base"] == fixed_match["base"]
    )


def _nevr_from_build(build: dict) -> NEVR:
    """Extract a NEVR from complete Brew metadata; an explicit null epoch means zero."""
    try:
        for field_name in ("name", "version", "release"):
            if not isinstance(build[field_name], str) or not build[field_name]:
                raise ValueError(f"Invalid Brew {field_name}: {build[field_name]!r}")
        return NEVR(
            name=build["name"],
            epoch=_epoch_from_build(build),
            version=build["version"],
            release=build["release"],
        )
    except (KeyError, TypeError, ValueError):
        logger.warning("Incomplete or invalid Brew build metadata for %r", build.get("name"), exc_info=True)
        raise


def nvr_from_nevr(nevr: NEVR) -> str:
    """Serialize a resolved NEVR for external APIs that require an epochless NVR."""
    return f"{nevr.name}-{nevr.version}-{nevr.release}"


@dataclass(frozen=True)
class ResolvedBrewBuild:
    """A build identity and the authoritative metadata returned by Brew."""

    metadata: dict
    nevr: NEVR = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "nevr", _nevr_from_build(self.metadata))


@dataclass
class BuildVerificationReport:
    """All discovered Jira build references and the evidence needed for clarification."""

    candidates: list[tuple[str, str, str]] = field(default_factory=list)
    resolved_builds: dict[str, ResolvedBrewBuild] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)
    active_problems: list[str] = field(default_factory=list)
    selected_issue_key: str | None = None
    selected_nevr: NEVR | None = None
    reason: str | None = None

    def describe(self) -> str:
        lines = ["Referenced builds:"]
        if not self.candidates:
            lines.append("No build references could be retrieved from Jira.")
        for issue_key, nvr, status in self.candidates:
            build = self.resolved_builds.get(nvr)
            details = "Brew metadata could not be resolved"
            if build is not None:
                details = f"Brew NEVR {build.nevr}"
                if (build_id := build.metadata.get("build_id")) is not None:
                    details += f", build ID {build_id}"
                if (completed := build.metadata.get("completion_time")) is not None:
                    details += f", completed {completed}"
            lines.append(f"- {issue_key} ({status}), Fixed in Build: {nvr}; {details}")
        if self.problems or self.active_problems:
            lines.append("Verification problems:")
            lines.extend(f"- {problem}" for problem in self.problems + self.active_problems)
        return "\n".join(lines)


async def resolve_brew_build(nvr: str) -> ResolvedBrewBuild | None:
    """Resolve an epochless NVR against Brew before comparing build versions."""
    metadata = await asyncio.to_thread(_get_koji_build, BREWHUB_URL, nvr)
    if metadata is None:
        logger.warning("Build %s was not found in Brew", nvr)
        return None
    return ResolvedBrewBuild(metadata)


def get_all_sources(spec: Specfile) -> Sources:
    """Collect source tags and entries from every ``%sourcelist`` section."""
    parsed_sections = spec.parsed_sections
    sourcelists = [Sourcelist.parse(s, context=spec) for s in parsed_sections if s.id == "sourcelist"]
    return Sources(spec.tags(parsed_sections.package).content, sourcelists, context=spec)


def get_all_patches(spec: Specfile) -> Patches:
    """Collect patch tags and entries from every ``%patchlist`` section."""
    parsed_sections = spec.parsed_sections
    patchlists = [Sourcelist.parse(s, context=spec) for s in parsed_sections if s.id == "patchlist"]
    return Patches(spec.tags(parsed_sections.package).content, patchlists, context=spec)


def _get_latest_koji_build(koji_url: str, tag: str, package: str) -> dict | None:
    """Query a build tag for the latest build of the given package."""
    builds = koji.ClientSession(koji_url).listTagged(
        package=package,
        tag=tag,
        latest=True,
        inherit=True,
        strict=False,
    )
    return builds[0] if builds else None


def _get_koji_build(koji_url: str, nvr: str) -> dict | None:
    """Look up a build by NVR on the given Koji instance."""
    return koji.ClientSession(koji_url).getBuild(nvr)


def parse_koji_build_source(build: dict) -> tuple[str, str]:
    """Return the repository and ref recorded in Koji build metadata."""
    source = build.get("source")
    if not isinstance(source, str):
        logger.warning("Koji build %s has no source", build.get("build_id"))
        raise ValueError("Koji build has no source")

    repository, separator, source_ref = source.rpartition("#")
    if not separator or not repository or not source_ref:
        logger.warning("Koji build %s has an invalid source: %r", build.get("build_id"), source)
        raise ValueError(f"Koji build has an invalid source: {source!r}")
    return repository, source_ref


class NoBuildFoundError(Exception):
    """Raised when no build exists in any of the queried tags (as opposed to a lookup failure)."""


class TransientInfrastructureError(Exception):
    """Raised when infrastructure services are temporarily unavailable (Koji, Jira, etc).

    The task should be retried later rather than requesting user clarification.
    """


class BuildLogMissingError(TransientInfrastructureError):
    """Brew confirmed a requested build log is absent (HTTP 404 or 410).

    Attributes:
        partial_logs: List of (url, content) tuples for logs that were successfully fetched,
                     even when some required logs are missing.
        missing_architectures: Set of architecture names that failed to fetch (404/410).
    """

    def __init__(
        self,
        message: str,
        partial_logs: list[tuple[str, str]] | None = None,
        missing_architectures: set[str] | None = None,
    ):
        super().__init__(message)
        self.partial_logs = partial_logs or []
        self.missing_architectures = missing_architectures or set()


class PermanentValidationError(Exception):
    """Raised when data validation fails due to permanent issues (name mismatches, missing data).

    These are not transient infrastructure failures. Examples:
    - Dependency NVR resolves to wrong package name
    - Jira component metadata is missing or invalid
    - Data consistency checks reveal permanent problems

    Should be handled gracefully (logged + fallback) rather than retried.
    """


class InvalidDependencyDataError(PermanentValidationError):
    """Raised when dependency metadata contains invalid or inconsistent data.

    Examples:
    - Fixed dependency NVR resolves to a different component name than expected
    - Data corruption or injection attack in dependency records

    Should be routed to user clarification, not retried.

    Attributes:
        dep_component: Expected dependency component name
        actual_component: Actual component name from the resolved build
        fixed_dep_nevr: The authoritative NEVR that was resolved
    """

    def __init__(self, dep_component: str, actual_component: str, fixed_dep_nevr: NEVR):
        self.dep_component = dep_component
        self.actual_component = actual_component
        self.fixed_dep_nevr = fixed_dep_nevr
        super().__init__(
            f"Fixed dependency NVR {nvr_from_nevr(fixed_dep_nevr)} "
            f"resolves to package '{actual_component}', not expected component '{dep_component}'. "
            f"Possible data corruption or injection."
        )


async def _get_latest_build_from_tags(
    package: str,
    *tags: str,
) -> tuple[EVR, str]:
    """Return the highest-EVR tagged build and its source ref.

    Query all tags concurrently on Brew, then fetch the selected build's
    metadata to read its source ref.

    Args:
        package: Package name to look up in each tag.
        *tags: Brew tags to query in order; the first wins an EVR tie.

    Returns:
        The selected build's epoch-version-release and source ref.

    Raises:
        NoBuildFoundError: No queried tag contains a build of ``package``.
        ValueError: The selected build has no valid source ref.
    """
    results = await asyncio.gather(
        *(asyncio.to_thread(_get_latest_koji_build, BREWHUB_URL, tag, package) for tag in tags),
    )
    latest = None
    for build in results:
        if build is None:
            continue
        evr = _evr_from_build(build)
        if latest is None or latest[0] < evr:
            latest = (evr, build["build_id"])
    if latest is None:
        logger.info("No Brew builds of %s found in %s", package, tags)
        raise NoBuildFoundError(f"There are no builds of {package} in {' or '.join(tags)}")
    evr, build_id = latest
    session = koji.ClientSession(BREWHUB_URL)
    metadata = await asyncio.to_thread(session.getBuild, build_id, strict=True)
    _, source_ref = parse_koji_build_source(metadata)
    return evr, source_ref


async def get_latest_candidate_build(package: str, dist_git_branch: str) -> tuple[EVR, str]:
    """Find the highest-EVR build in the branch's candidate or z-candidate tag."""
    return await _get_latest_build_from_tags(
        package,
        f"{dist_git_branch}-candidate",
        f"{dist_git_branch}-z-candidate",
    )


async def get_latest_z_pending_build(package: str, dist_git_branch: str) -> tuple[EVR, str]:
    """Find the highest-EVR build in the branch's z-pending tag."""
    return await _get_latest_build_from_tags(
        package,
        f"{dist_git_branch}-z-pending",
    )


async def get_latest_buildroot_build(package: str, dist_git_branch: str) -> tuple[EVR, str]:
    """Find the highest-EVR build in the branch's buildrequires tag."""
    return await _get_latest_build_from_tags(
        package,
        f"{dist_git_branch}-buildrequires",
    )


def _resolve_buildroot_checks(
    target_branch: str, fix_version: str, rhel_config: dict | None = None
) -> list[tuple[str, str]]:
    """Return a list of (hub_url, build_tag) pairs to verify.

    For CS branches with a Z-stream fix_version, both the CentOS Stream
    buildroot and the Brew Z-stream buildroot are checked (CS-first
    approach produces two builds).  CS branches in maintenance phase
    (z-stream only, no y-stream) are an exception: only the Brew
    Z-stream buildroot is checked since the CentOS Stream buildroot is stale.
    For internal RHEL branches with a Z-stream fix_version, only the
    Brew Z-stream buildroot is checked.

    Args:
        target_branch: Dist-git branch receiving the dependency update.
        fix_version: Jira fix version used to detect a Z-stream target.
        rhel_config: Optional release configuration used to detect
            maintenance-only RHEL majors.

    Returns:
        Koji hub URL and build tag pairs to check, in lookup order.
    """
    is_zstream = fix_version.lower().endswith(".z")

    if is_cs_branch(target_branch):
        if is_zstream and (parsed := parse_rhel_version(fix_version)):
            major, minor, _ = parsed
            rhel_branch = construct_internal_branch_name(major, minor)
            if rhel_config and major in get_maintenance_majors(rhel_config):
                return [(BREWHUB_URL, f"{rhel_branch}-z-build")]
            return [
                (CENTOS_STREAM_KOJIHUB_URL, f"{target_branch}-build"),
                (BREWHUB_URL, f"{rhel_branch}-z-build"),
            ]
        return [(CENTOS_STREAM_KOJIHUB_URL, f"{target_branch}-build")]

    suffix = "-z-build" if is_zstream else "-build"
    return [(BREWHUB_URL, f"{target_branch}{suffix}")]


async def check_build_in_buildroot(
    target_branch: str,
    dep_component: str,
    fixed_in_build_nvr: str | ResolvedBrewBuild,
    fix_version: str = "",
) -> bool:
    """Check if the dependency's fixed build (or newer) is in all relevant buildroots.

    Queries the selected build-service hubs based on ``target_branch`` and
    ``fix_version``.  For CS Z-stream fixes, both the CentOS Stream and Brew
    Z-stream buildroots are checked (unless the major version is in
    maintenance, in which case only Brew is checked).

    Args:
        target_branch: Dist-git branch whose buildroot is checked.
        dep_component: Dependency package to find in the buildroot.
        fixed_in_build_nvr: Brew NVR that first contains the required fix.
        fix_version: Jira fix version used to select Y- or Z-stream tags.

    Returns:
        ``True`` when every selected buildroot has a build with EVR at least
        that of ``fixed_in_build_nvr``. Returns ``False`` if the fixed build
        or any required buildroot build is missing.
    """
    from ymir.common.config import load_rhel_config

    try:
        rhel_config = await load_rhel_config()
    except (koji.GenericError, httpx.HTTPError, ConnectionError, OSError, TimeoutError, ToolError) as error:
        logger.warning("Buildroot configuration lookup failed; retrying: %s", error)
        raise TransientInfrastructureError(f"Buildroot configuration lookup failed: {error}") from error
    checks = _resolve_buildroot_checks(target_branch, fix_version, rhel_config)

    # Always resolve the fixed build's epoch from Brew — the NVR in
    # Jira's "Fixed in Build" is a Brew NVR (e.g. .el9_8) and may
    # not exist in CentOS Stream builds (which uses .el9).
    async def resolve_fixed_build():
        if isinstance(fixed_in_build_nvr, ResolvedBrewBuild):
            return fixed_in_build_nvr
        return await resolve_brew_build(fixed_in_build_nvr)

    fixed_build_future = resolve_fixed_build()
    tag_futures = [
        asyncio.to_thread(_get_latest_koji_build, koji_url, build_tag, dep_component)
        for koji_url, build_tag in checks
    ]
    try:
        results = await asyncio.gather(fixed_build_future, *tag_futures)
    except (koji.GenericError, httpx.HTTPError, ConnectionError, OSError, TimeoutError, ToolError) as error:
        logger.warning("Brew buildroot lookup failed for %s; retrying: %s", dep_component, error)
        raise TransientInfrastructureError(
            f"Brew buildroot lookup failed for {dep_component}: {error}"
        ) from error
    fixed_build = results[0]
    tag_results = list(zip([tag for _, tag in checks], results[1:], strict=True))

    if not fixed_build:
        logger.warning(f"Build {fixed_in_build_nvr} not found in Brew")
        return False

    fixed_nevr = fixed_build.nevr
    if fixed_nevr.name != dep_component:
        logger.warning("Brew fixed build %s does not match expected component %s", fixed_nevr, dep_component)
        raise InvalidDependencyDataError(dep_component, fixed_nevr.name, fixed_nevr)

    for build_tag, latest in tag_results:
        if not latest:
            logger.info(f"No builds of {dep_component} found in {build_tag}")
            return False

        latest_nevr = _nevr_from_build(latest)
        if latest_nevr.name != dep_component:
            logger.warning(
                "Brew buildroot %s contains %s, expected %s", build_tag, latest_nevr, dep_component
            )
            raise InvalidDependencyDataError(dep_component, latest_nevr.name, fixed_nevr)

        latest_evr = EVR(epoch=latest_nevr.epoch, version=latest_nevr.version, release=latest_nevr.release)
        fixed_evr = EVR(epoch=fixed_nevr.epoch, version=fixed_nevr.version, release=fixed_nevr.release)
        if latest_nevr >= fixed_nevr:
            logger.info(f"{dep_component} in {build_tag}: {latest_nevr} >= {fixed_nevr}")
        elif not build_tag.endswith("-z-build") and _is_inherited_ystream_build(latest_evr, fixed_evr):
            # The Y-stream build (e.g. .el9) is the same build the Z-stream fix
            # (e.g. .el9_9) was made from. Z-stream buildroots keep the strict
            # comparison.
            logger.info(
                f"{dep_component} in {build_tag}: {latest['nvr']} is the same "
                f"version-release as {fixed_in_build_nvr} (inherited build)"
            )
        else:
            logger.info(
                f"{dep_component} in {build_tag}: {latest_nevr} < {fixed_nevr} — not yet in buildroot"
            )
            return False

    return True


async def _find_completed_builds_jira(
    package: str,
    fix_version: str,
    available_tools: list[Tool],
    jira_issue: str | None = None,
    report: BuildVerificationReport | None = None,
    downstream_component: str | None = None,
) -> tuple[list[tuple[str, str]], list[tuple[str, str]] | None]:
    """Search Jira for completed builds with Fixed in Build set.

    Args:
        package: Package name
        fix_version: RHEL fix version (e.g., "rhel-10.2.z")
        available_tools: List of available tools for Jira queries
        jira_issue: Jira issue key to exclude from search (the ticket being triaged)
        downstream_component: Raw modular Downstream Component Name, when present.

    Returns:
        Tuple of (closed_builds, active_builds) where:
        - closed_builds: List of (issue_key, nvr) tuples for closed builds
        - active_builds: List of (issue_key, nvr) tuples for active builds, or None if query failed
    """
    fix_version_variants = get_fix_version_variants(fix_version)
    escaped_versions = [v.replace('"', '\\"') for v in fix_version_variants]
    fix_version_clause = ", ".join(f'"{v}"' for v in escaped_versions)

    # Escape package name to prevent JQL injection
    escaped_package = package.replace("\\", "\\\\").replace('"', '\\"')

    stream_clause = ""
    if downstream_component and "/" in downstream_component:
        escaped_component = downstream_component.replace("\\", "\\\\").replace('"', '\\"')
        stream_clause = f' AND cf[10669] = "{escaped_component}"'

    exclude_clause = f' AND key != "{jira_issue}"' if jira_issue else ""

    closed_jql = (
        f'project = RHEL AND component = "{escaped_package}" AND '
        f"fixVersion in ({fix_version_clause}) AND "
        f"status in (Closed, Done, Resolved) AND "
        f'resolution in ("Done", "Done-Errata") AND '
        f"customfield_10578 IS NOT EMPTY"
        f"{stream_clause}{exclude_clause}"
    )

    async def search_all(jql: str, fields: list[str], kind: str) -> list[dict]:
        results = await run_tool(
            "search_jira_issues",
            available_tools=available_tools,
            jql=jql,
            fields=fields,
            max_results=50,
            fetch_all=True,
        )
        if not isinstance(results, list):
            logger.error("Invalid %s-build Jira response for %s: %s", kind, package, type(results))
            raise TransientInfrastructureError(
                f"Invalid response from {kind}-build Jira query for {package}: {type(results)}"
            )
        return results

    # Also search for active builds (not yet closed but have Fixed in Build set)
    # These need validation since they might be rejected/abandoned
    active_jql = (
        f'project = RHEL AND component = "{escaped_package}" AND '
        f"fixVersion in ({fix_version_clause}) AND "
        f"status not in (Closed, Done, Resolved) AND "
        f"customfield_10578 IS NOT EMPTY"
        f"{stream_clause}{exclude_clause}"
    )
    closed_results, active_results = await asyncio.gather(
        search_all(closed_jql, ["key", "customfield_10578"], "closed"),
        search_all(active_jql, ["key", "customfield_10578", "status"], "active"),
        return_exceptions=True,
    )
    if report is not None:
        for status, results in (("closed", closed_results), ("active", active_results)):
            if isinstance(results, Exception):
                report.problems.append(f"{status.capitalize()}-build Jira query failed: {results}")
                continue
            for issue in results:
                key = issue.get("key")
                nvr = issue.get("fields", {}).get(FIXED_IN_BUILD_CUSTOM_FIELD)
                if key and isinstance(nvr, str) and nvr.strip():
                    report.candidates.append((key, nvr.strip(), status))
    if isinstance(active_results, Exception):
        logger.error("Failed to query active builds for %s in %s: %s", package, fix_version, active_results)
        active_results = None
    if isinstance(closed_results, Exception):
        logger.error("Failed to query closed builds for %s in %s: %s", package, fix_version, closed_results)
        if isinstance(closed_results, TransientInfrastructureError):
            raise closed_results
        raise TransientInfrastructureError(
            f"Closed-build Jira query failed for {package} in {fix_version}: {closed_results}"
        ) from closed_results

    if not closed_results and not active_results:
        # If active query failed (None), we can't determine if there are active builds
        if active_results is None:
            logger.warning(
                f"No closed builds found for {package} and active builds query failed. "
                f"Cannot determine build status."
            )
            return [], None
        # Both queries succeeded but found nothing
        return [], []

    # Process closed results
    closed_candidates = []
    for issue in closed_results:
        issue_key = issue.get("key")
        nvr_raw = issue.get("fields", {}).get("customfield_10578")

        if not issue_key:
            continue
        if not isinstance(nvr_raw, str):
            logger.warning(f"Issue {issue_key} has non-string Fixed in Build: {type(nvr_raw).__name__}")
            continue

        nvr = nvr_raw.strip()
        if not nvr:
            logger.warning(f"Issue {issue_key} has empty Fixed in Build")
            continue

        closed_candidates.append((issue_key, nvr))

    # Process active results (if query succeeded)
    if active_results is None:
        # Active query failed - signal this to caller
        active_candidates = None
    else:
        active_candidates = []
        for issue in active_results:
            issue_key = issue.get("key")
            nvr_raw = issue.get("fields", {}).get("customfield_10578")
            status = issue.get("fields", {}).get("status", {}).get("name", "Unknown")

            if not issue_key:
                continue
            if not isinstance(nvr_raw, str):
                logger.warning(f"Active issue {issue_key} (status: {status}) has non-string Fixed in Build")
                continue

            nvr = nvr_raw.strip()
            if not nvr:
                logger.warning(f"Active issue {issue_key} (status: {status}) has empty Fixed in Build")
                continue

            active_candidates.append((issue_key, nvr))

    if active_candidates:
        logger.info(
            f"Found {len(active_candidates)} active (not closed) builds for {package} in "
            f"{fix_version}: {', '.join(f'{key} ({nvr})' for key, nvr in active_candidates)}"
        )

    return closed_candidates, active_candidates


async def _select_highest_evr_build(
    candidates: list[tuple[str, str]],
    expected_package: str,
    report: BuildVerificationReport | None = None,
) -> tuple[ResolvedBrewBuild, str] | BuildVerificationReport | None:
    """Resolve all candidate NVRs in Brew, then select the highest comparable NEVR.

    Transport and service failures raise TransientInfrastructureError for retry.
    Missing builds and rejected NVRs produce clarification problems.
    Invalid metadata produces a clarification report after all candidates are checked.
    A missing epoch is never inferred to be zero.
    """
    if not candidates:
        return report if report is not None and report.problems else None
    if report is None:
        report = BuildVerificationReport(candidates=[(key, nvr, "closed") for key, nvr in candidates])
    builds = await asyncio.gather(
        *(asyncio.to_thread(_get_koji_build, BREWHUB_URL, nvr) for _, nvr in candidates),
        return_exceptions=True,
    )
    comparable_builds = []
    lookup_failures = []
    for (issue_key, nvr), metadata in zip(candidates, builds, strict=True):
        rejected_nvr = isinstance(metadata, koji.GenericError) and (
            isinstance(metadata, (koji.ParameterError, koji.NameValidationError))
            or any(
                marker in str(metadata).lower()
                for marker in ("invalid format:", "invalid nvr", "invalid build", "no such build")
            )
        )
        if metadata is None or rejected_nvr:
            report.problems.append(f"{issue_key} ({nvr}): build not found in Brew")
            continue
        if isinstance(metadata, (koji.GenericError, ConnectionError, OSError, TimeoutError)):
            problem = f"{issue_key} ({nvr}): {metadata}"
            logger.warning("Brew lookup failed: %s", problem)
            lookup_failures.append(problem)
            continue
        if isinstance(metadata, Exception):
            report.problems.append(f"{issue_key} ({nvr}): invalid Brew metadata: {metadata}")
            continue
        try:
            build = ResolvedBrewBuild(metadata)
            report.resolved_builds[nvr] = build
            if build.nevr.name != expected_package:
                logger.warning(
                    "Ignoring %s (%s): Brew package %r does not match %r",
                    issue_key,
                    nvr,
                    metadata.get("name"),
                    expected_package,
                )
                continue
            comparable_builds.append((build, issue_key))
        except Exception as error:
            problem = f"{issue_key} ({nvr}): Brew metadata cannot be compared: {error}"
            logger.warning(problem, exc_info=True)
            report.problems.append(problem)
    if comparable_builds:
        selected = max(comparable_builds, key=lambda item: item[0].nevr)
        report.selected_issue_key = selected[1]
        report.selected_nevr = selected[0].nevr
    else:
        selected = None
    if lookup_failures:
        message = f"Brew lookup failed for {len(lookup_failures)} candidate(s): " + "; ".join(lookup_failures)
        logger.warning("%s; retrying verification", message)
        raise TransientInfrastructureError(message)
    return report if report.problems else selected


async def _fetch_installed_pkgs_log(
    package_nevr: NEVR, built_architectures: set[str], require_all: bool = True
) -> list[tuple[str, str]]:
    """Fetch installed_pkgs.log from Brew for the given package for specific architectures.

    Args:
        package_nevr: Package NEVR
        built_architectures: Set of architectures to try
        require_all: If True, raise if any architecture's log is missing.
            If False, return whatever logs are found (for noarch builds).

    Returns:
        List of (architecture_url, log_content) tuples

    Raises:
        TransientInfrastructureError: If require_all and logs missing, or no logs at all
    """
    package_nvr = nvr_from_nevr(package_nevr)

    from ymir.common.config import load_rhel_config

    rhel_config = await load_rhel_config()
    repos_host = rhel_config.get("internal_repos_host")
    if not isinstance(repos_host, str) or not repos_host:
        raise PermanentValidationError("internal_repos_host is required to fetch Brew build logs")
    topurl = repos_host.rstrip("/") + "/brewroot"

    # Fetch logs only for architectures that were actually built
    installed_pkgs_log_urls = [
        (
            f"{topurl}/packages/"
            f"{package_nevr.name}/{package_nevr.version}/{package_nevr.release}/"
            f"data/logs/{arch}/installed_pkgs.log"
        )
        for arch in built_architectures
    ]

    class _LogAbsent(Exception):
        """Log confirmed absent (404/410) — not an infrastructure error."""

    class _LogFetchError(Exception):
        """Infrastructure error fetching log (5xx, auth, transport)."""

    async def check_and_fetch_log(client: httpx.AsyncClient, url: str) -> tuple[str, bytes | None]:
        """Check if installed_pkgs.log exists with HEAD, then fetch if available."""
        try:
            head_response = await client.head(url)
            if head_response.status_code in (404, 410):
                raise _LogAbsent(f"HTTP {head_response.status_code}")
            if head_response.status_code != 200:
                raise _LogFetchError(f"HTTP {head_response.status_code} from {url}")

            response = await client.get(url)
            if response.status_code == 200:
                return url, response.content
            if response.status_code in (404, 410):
                raise _LogAbsent(f"GET HTTP {response.status_code}")
            raise _LogFetchError(f"GET HTTP {response.status_code} from {url}")
        except (_LogAbsent, _LogFetchError):
            raise
        except Exception as e:
            raise _LogFetchError(f"Transport error fetching {url}: {e}") from e

    fetch_tasks = []
    try:
        # Overall 30-second timeout for entire operation
        async with asyncio.timeout(30.0):
            # Per-request timeout of 10s as secondary safeguard
            async with httpx.AsyncClient(follow_redirects=True, timeout=10.0) as client:
                # Fetch all architecture logs to verify consistency across architectures
                fetch_tasks = [
                    asyncio.create_task(check_and_fetch_log(client, url)) for url in installed_pkgs_log_urls
                ]
                results = await asyncio.gather(*fetch_tasks, return_exceptions=True)

                # Process results — separate absent logs from infra errors
                decoded_logs = []
                infra_errors = []
                for result in results:
                    if isinstance(result, _LogAbsent):
                        continue
                    if isinstance(result, _LogFetchError):
                        infra_errors.append(str(result))
                        continue
                    if isinstance(result, Exception):
                        infra_errors.append(str(result))
                        continue
                    url, content = result
                    try:
                        if content[:2] == b"\x1f\x8b":
                            content = gzip.decompress(content)
                        # Let the parser classify an empty body as invalid evidence.
                        decoded_logs.append((url, content.decode("utf-8")))
                    except Exception as e:
                        infra_errors.append(f"Failed to decode {url}: {e}")

                if infra_errors:
                    logger.warning("Brew log retrieval failed for %s: %s", package_nvr, infra_errors)
                    raise TransientInfrastructureError(
                        f"Infrastructure error fetching installed_pkgs.log for {package_nvr}: {infra_errors}"
                    )

                if not decoded_logs:
                    logger.warning("No Brew installed_pkgs.log available for %s", package_nvr)
                    raise BuildLogMissingError(
                        f"No installed_pkgs.log available for {package_nvr} from any architecture "
                        f"(all returned 404/410, expected: {list(built_architectures)})",
                        partial_logs=[],
                        missing_architectures=built_architectures,
                    )

                fetched_archs = {url.split("/")[-2] for url, _ in decoded_logs}
                missing_archs = built_architectures - fetched_archs

                if missing_archs and require_all:
                    logger.warning(
                        "Missing Brew architecture logs for %s: %s", package_nvr, sorted(missing_archs)
                    )
                    raise BuildLogMissingError(
                        f"Missing installed_pkgs.log for {package_nvr} from {len(missing_archs)} "
                        f"architecture(s): {list(missing_archs)} (fetched: {list(fetched_archs)})",
                        partial_logs=decoded_logs,  # Include partial logs for analysis
                        missing_architectures=missing_archs,
                    )

                logger.debug(
                    f"Found installed_pkgs.log for {package_nvr} from {len(decoded_logs)} "
                    f"architecture(s): {list(fetched_archs)}"
                )
                return decoded_logs

    except TimeoutError:
        logger.warning("Timed out retrieving Brew installed_pkgs.log for %s", package_nvr)
        # Cancel any outstanding tasks
        for task in fetch_tasks:
            if not task.done():
                task.cancel()
        # Await them to clean up
        if fetch_tasks:
            await asyncio.gather(*fetch_tasks, return_exceptions=True)
        raise TransientInfrastructureError(
            f"Timeout (30s) fetching installed_pkgs.log for {package_nvr} "
            f"from architectures: {list(built_architectures)}"
        ) from None


async def _get_known_package_names(
    fixed_dep_nevr: NEVR,
    fixed_dep_build: ResolvedBrewBuild | None = None,
) -> tuple[list[str], int, NEVR, str] | None:
    """Get binary package names and validated NEVR for the fixed dependency build.

    Args:
        fixed_dep_nevr: Fixed dependency NEVR object
        fixed_dep_build: Optional authoritative metadata from an earlier Brew lookup.

    Returns:
        Tuple of (known_names, real_binary_rpm_count, fixed_dep_nevr, build_name) or None if
        metadata unavailable.
        known_names: search terms for _parse_dependency_from_installed_pkgs_log.
            Always includes the dependency component name (e.g., "python-foobar") even
            when the build only produces differently-named binary RPMs (e.g., "python3-foobar").
        real_binary_rpm_count: distinct installable binary RPMs from the build (excluding
            debuginfo, debugsource, src). Used to decide ambiguity: 1 means the fix
            is unambiguously in that binary RPM (already_fixed); >1 means we can't tell
            which binary RPMs carry the fix (clarification needed). Computed before the
            synthetic component-name insertion so it reflects actual build output.
        fixed_dep_nevr: validated NEVR with authoritative epoch from Brew.
        build_name: the actual component name from the resolved build.
    """
    fixed_dep_nevr_str = nvr_from_nevr(fixed_dep_nevr)
    fixed_build = (
        fixed_dep_build.metadata
        if fixed_dep_build is not None
        else await asyncio.to_thread(_get_koji_build, BREWHUB_URL, fixed_dep_nevr_str)
    )
    if not fixed_build:
        logger.error(f"Could not find build info for fixed dependency: {fixed_dep_nevr_str}")
        return None

    build_name = fixed_build.get("name")
    build_id = fixed_build.get("build_id")
    if not build_id:
        logger.error(f"No build_id for {fixed_dep_nevr_str}")
        return None

    fixed_dep_nevr = fixed_dep_build.nevr if fixed_dep_build is not None else _nevr_from_build(fixed_build)

    # Get list of binary package names produced by this source RPM
    try:
        session = koji.ClientSession(BREWHUB_URL)
        rpms = await asyncio.to_thread(session.listRPMs, buildID=build_id)
        if not isinstance(rpms, list):
            logger.error(f"Invalid RPM list response from Brew for build {build_id}")
            return None
        # Filter out debuginfo and debugsource packages
        non_debug_rpms = [
            rpm
            for rpm in rpms
            if rpm.get("name")
            and not rpm.get("name", "").endswith("-debuginfo")
            and not rpm.get("name", "").endswith("-debugsource")
        ]
        real_binary_rpm_count = len({rpm.get("name") for rpm in non_debug_rpms if rpm.get("arch") != "src"})
        known_names = [rpm.get("name") for rpm in non_debug_rpms]
    except Exception as e:
        logger.error(f"Failed to fetch RPM list for {fixed_dep_nevr_str}: {e}")
        return None

    # The component name should already be in the list from the src RPM,
    # but include this as a safety measure for edge cases
    if build_name and build_name not in known_names:
        known_names.insert(0, build_name)

    logger.debug(f"Known package names for {build_name}: {known_names[:5]}...")
    return known_names, real_binary_rpm_count, fixed_dep_nevr, build_name


async def _resolve_binary_rpm_to_source_rpm(
    brew_url: str, binary_nevra: NEVRA, dep_component: str
) -> NEVR | None:
    """Resolve a binary RPM NEVRA to its source RPM NEVR.

    This handles independently versioned subpackages (e.g., perl-Errno with its own version)
    by using the Brew API to query the actual source RPM that produced the binary RPM.

    Args:
        brew_url: Brew hub URL
        binary_nevra: Parsed binary lookup key from installed_pkgs.log. Its epoch is
            not used as the source epoch; that comes from the resolved build.
        dep_component: Source component name (e.g., "perl")

    Returns:
        Source RPM NEVR if successfully resolved, None if not found in Brew.

    Raises:
        TransientInfrastructureError: If Brew API calls fail (network, service issues)
    """

    def _do_brew_lookup():
        """Synchronous Brew lookup wrapped for asyncio.to_thread."""
        try:
            session = koji.ClientSession(brew_url)
            nevra = binary_nevra

            rpm_records = session.getRPM(
                {"name": nevra.name, "version": nevra.version, "release": nevra.release, "arch": nevra.arch},
                multi=True,
            )
            matching_rpms = [
                record for record in rpm_records or [] if _epoch_from_build(record) == nevra.epoch
            ]
            if len(matching_rpms) != 1:
                logger.warning(
                    f"Brew getRPM returned {len(matching_rpms)} matching epochs for {binary_nevra} "
                    f"(binary_pkg: {binary_nevra.name}, source: {dep_component})"
                )
                return None

            rpm_info = matching_rpms[0]

            build_id = rpm_info.get("build_id")
            if not build_id:
                logger.warning(f"No build_id found for RPM {binary_nevra} ({binary_nevra.name})")
                return None

            build = session.getBuild(build_id)
            if not build:
                logger.warning(f"Could not fetch Brew build info for build_id {build_id}")
                return None

            if build["name"] != dep_component:
                logger.warning(
                    f"Binary RPM {binary_nevra} ({binary_nevra.name}) resolves to source "
                    f"'{build['name']}', not expected '{dep_component}'"
                )
                return None

            # Get source RPM NEVR
            source_nevr = _nevr_from_build(build)
            logger.info(
                f"Resolved binary RPM {binary_nevra} ({binary_nevra.name}) to source RPM: {source_nevr}"
            )
            return source_nevr

        except (KeyError, TypeError, ValueError) as e:
            logger.warning("Invalid Brew source metadata for %s: %s", binary_nevra, e)
            raise PermanentValidationError(f"Invalid Brew source metadata for {binary_nevra}: {e}") from e
        except koji.GenericError as e:
            # Brew API failures are transient - should retry
            logger.error(f"Transient Brew failure resolving {binary_nevra} ({binary_nevra.name}): {e}")
            raise TransientInfrastructureError(
                f"Failed to query Brew for binary RPM {binary_nevra}: {e}"
            ) from e
        except Exception as e:
            # Unexpected errors - also treat as transient to avoid wrong rebuild decisions
            logger.error(
                f"Unexpected error resolving {binary_nevra} ({binary_nevra.name}) to source RPM: {e}"
            )
            raise TransientInfrastructureError(
                f"Unexpected error querying Brew for {binary_nevra}: {e}"
            ) from e

    try:
        return await asyncio.to_thread(_do_brew_lookup)
    except TransientInfrastructureError:
        raise


async def _parse_dependency_from_installed_pkgs_log(
    installed_pkgs_log: str, dep_component: str, known_names: list[str], brew_url: str
) -> tuple[NEVR | None, list[str] | None]:
    """Parse installed_pkgs.log to find which version of dependency was installed.

    For independently versioned subpackages (e.g., perl-Errno), uses Brew API to resolve
    the binary RPM to its source package instead of string manipulation.

    Args:
        installed_pkgs_log: Content of installed_pkgs.log
        dep_component: Source component name
        known_names: List of known binary RPM names to search for
        brew_url: Brew hub URL for resolving binary RPMs to source packages.
            Binary fields alone cannot establish the source version or epoch.

    Returns:
        Tuple of (used_dep_nevr, matched_pkg_names) where:
        - used_dep_nevr is the source NEVR of the installed dependency (None if no match)
        - matched_pkg_names is a list of all matched binary RPM names from this log.
          When used_dep_nevr is None and matched_pkg_names is not None, it contains
          unresolved subpackage names (Brew resolution to source RPM failed).

    Raises:
        TransientInfrastructureError: If a Brew query fails
    """

    known_names_set = set(known_names)
    unresolved_subpackages = []
    resolution_errors = []
    transient_resolution_failure = False
    matched_nevrs: set[NEVR] = set()
    matched_names = []
    valid_records = 0

    for line in installed_pkgs_log.splitlines():
        fields = line.split()
        if len(fields) != 5 or fields[-1] != "installed":
            continue

        try:
            nevra = NEVRA.from_string(fields[0])
        except (SpecfileException, ValueError):
            continue

        valid_records += 1
        if nevra.name not in known_names_set:
            continue

        pkg_name = nevra.name

        try:
            used_nevr = await _resolve_binary_rpm_to_source_rpm(brew_url, nevra, dep_component)
        except Exception as error:
            problem = f"{nevra}: {error}"
            logger.warning("Brew resolution failed for %s", problem, exc_info=True)
            resolution_errors.append(problem)
            if not isinstance(error, (PermanentValidationError, KeyError, TypeError, ValueError)):
                transient_resolution_failure = True
            unresolved_subpackages.append(pkg_name)
            continue
        if used_nevr is None:
            unresolved_subpackages.append(pkg_name)
            continue

        logger.info(f"Found {dep_component} package {pkg_name} in installed_pkgs.log: {used_nevr}")
        matched_nevrs.add(used_nevr)
        if pkg_name not in matched_names:
            matched_names.append(pkg_name)

    if not valid_records:
        raise PermanentValidationError("installed_pkgs.log contains no valid installed RPM records")
    if resolution_errors:
        message = "Brew could not resolve installed binary RPMs: " + "; ".join(resolution_errors)
        logger.warning(message)
        if transient_resolution_failure:
            raise TransientInfrastructureError(message)
        raise PermanentValidationError(message)
    if unresolved_subpackages:
        names = sorted(set(matched_names + unresolved_subpackages))
        logger.warning("Incomplete Brew source metadata for %s binary RPMs: %s", dep_component, names)
        return None, names

    if matched_names:
        if len(matched_nevrs) > 1:
            logger.warning(
                f"Conflicting {dep_component} versions within single architecture log: "
                f"{', '.join(str(n) for n in matched_nevrs)}. "
                f"Cannot determine installed version — needs manual verification."
            )
            return None, matched_names
        return next(iter(matched_nevrs)), matched_names

    logger.warning(f"Could not find {dep_component} or its subpackages in installed_pkgs.log")
    return None, None


async def _compare_build_timestamps(
    package: str,
    package_nevr: NEVR,
    dep_component: str,
    fixed_dep_nevr: NEVR,
    package_build: dict | None = None,
    fixed_build: dict | None = None,
) -> bool | None:
    """Compare build timestamps as fallback when installed_pkgs.log is unavailable.

    Args:
        package: Package name (e.g., "go-fdo-client")
        package_nevr: Package NEVR to check
        dep_component: Dependency component name (e.g., "golang")
        fixed_dep_nevr: Fixed dependency NEVR object

    Returns:
        True if package was built after dependency fix,
        False if built before fix,
        None if metadata unavailable or validation failed
    """
    if package_build is None:
        package_build = await asyncio.to_thread(_get_koji_build, BREWHUB_URL, nvr_from_nevr(package_nevr))
    if fixed_build is None:
        fixed_build = await asyncio.to_thread(_get_koji_build, BREWHUB_URL, nvr_from_nevr(fixed_dep_nevr))

    if not package_build or not fixed_build:
        logger.warning("Could not fetch build metadata for timestamp comparison")
        return None

    # Validate package build is for expected package
    if package_build.get("name") != package:
        logger.error(
            f"Package build {package_nevr} has name '{package_build.get('name')}', "
            f"expected '{package}'. Possible data error."
        )
        return None

    if fixed_build.get("name") != dep_component:
        logger.error(
            f"Fixed dependency {fixed_dep_nevr} has name '{fixed_build.get('name')}', "
            f"expected '{dep_component}'. Possible data error."
        )
        return None

    package_completion = package_build.get("completion_time")
    fixed_completion = fixed_build.get("completion_time")

    if not package_completion or not fixed_completion:
        logger.warning("Missing completion_time for timestamp comparison")
        return None

    # If package was built after dependency fix, it likely has the fix
    if package_completion >= fixed_completion:
        logger.info(
            f"{package} ({package_nevr}) completed at {package_completion}, "
            f"which is >= {dep_component} fix completion at {fixed_completion}. "
            f"Assuming fixed dependency was used."
        )
        return True

    logger.info(
        f"{package} ({package_nevr}) completed at {package_completion}, "
        f"which is < {dep_component} fix completion at {fixed_completion}. "
        f"Package was built before fix."
    )
    return False


async def check_package_built_with_fixed_dependency(
    package: str,
    fix_version: str,
    dep_component: str,
    fixed_dep_nevr: NEVR,
    available_tools: list[Tool],
    jira_issue: str | None = None,
    fixed_dep_build: ResolvedBrewBuild | None = None,
    downstream_component: str | None = None,
) -> tuple[bool | None, str | None, NEVR | None, BuildVerificationReport | None]:
    """Verify the latest rebuild using Brew, retrying transient service failures.

    Modular searches use the raw downstream_component to match the exact stream.
    Final metadata problems and ambiguous results preserve all discovered build
    references in a clarification report. Transient Brew, Jira, and log retrieval
    failures propagate to the existing task retry handler.
    """
    report = BuildVerificationReport()
    try:
        result = await _check_package_built_with_fixed_dependency(
            package,
            fix_version,
            dep_component,
            fixed_dep_nevr,
            available_tools,
            report,
            jira_issue,
            fixed_dep_build,
            downstream_component,
        )
    except TransientInfrastructureError:
        logger.warning(
            "Transient build verification failure for %s in %s; retrying", package, fix_version, exc_info=True
        )
        raise
    except (PermanentValidationError, KeyError, TypeError, ValueError) as error:
        logger.exception(
            "Invalid build metadata for %s in %s; requesting clarification", package, fix_version
        )
        report.problems.append(str(error))
        return None, report.selected_issue_key, report.selected_nevr, report
    except Exception as error:
        logger.exception("Build verification failed for %s in %s; retrying", package, fix_version)
        raise TransientInfrastructureError(
            f"Build verification failed for {package} in {fix_version}: {error}"
        ) from error
    already_fixed, issue_key, package_nevr, reason = result
    if already_fixed is None:
        if not isinstance(reason, BuildVerificationReport):
            report.reason = reason
        logger.warning("Build verification needs clarification for %s: %s", package, report.describe())
        return already_fixed, issue_key, package_nevr, report
    return already_fixed, issue_key, package_nevr, None


async def _check_package_built_with_fixed_dependency(
    package: str,
    fix_version: str,
    dep_component: str,
    fixed_dep_nevr: NEVR,
    available_tools: list[Tool],
    report: BuildVerificationReport,
    jira_issue: str | None = None,
    fixed_dep_build: ResolvedBrewBuild | None = None,
    downstream_component: str | None = None,
) -> tuple[bool | None, str | None, NEVR | None, str | BuildVerificationReport | None]:
    """Check if the package's latest build already used the fixed dependency.

    Searches for the most recent completed build of the package in the given
    fix_version, fetches its installed_pkgs.log from Brew, and checks which version of
    the dependency was used during that build.

    Args:
        package: Package name (e.g., "go-fdo-client")
        fix_version: RHEL fix version (e.g., "rhel-10.2.z")
        dep_component: Dependency component name (e.g., "golang"). This is a cross-validation
            input from the triage LLM, independent of fixed_dep_nevr.name, used to detect data
            corruption or LLM hallucination.
        fixed_dep_nevr: Parsed dependency identity; its epoch is re-resolved from Brew
            before version comparisons unless authoritative fixed_dep_build is supplied.
        available_tools: List of available tools for Jira queries
        jira_issue: Jira issue key to exclude from search (the ticket being triaged)
        fixed_dep_build: Optional resolved Brew build to reuse across dependency checks.

    Returns:
        Tuple of (already_fixed, package_issue_key, package_nevr, reason):
        - already_fixed: True if confirmed fixed (installed_pkgs.log proves it),
                        False if needs rebuild (installed_pkgs.log shows old version or built before fix),
                        None if needs manual action
        - package_issue_key: Jira issue key for the existing build (if found)
        - package_nevr: Resolved NEVR of the existing build (if found)
        - reason: When already_fixed is None, explains why. Possible reasons:
                 "built_after_fix_no_installed_pkgs_log" - installed_pkgs.log unavailable (Brew retention)
                 "architecture_dependency_conflict" - different dependency versions per arch
                 "partial_architecture_coverage" - dependency missing from some arch logs
                 "active_builds_not_closed" - builds in progress (might be rejected)
                 "no_builds_found" - no builds found after filtering (all belonged to other packages)
                 "subpackage_match_needs_verification" - dependency matched via subpackage(s),
                      not the component name directly; cannot confirm which subpackage carries
                      the fix. Format: "subpackage_match_needs_verification:<subpkg1>, <subpkg2>"

    Raises:
        TransientInfrastructureError: If Brew or Jira metadata cannot be retrieved;
            propagated to the existing task retry handler.
    """
    try:
        # Step 1: Find builds in Jira
        closed_candidates, active_candidates = await _find_completed_builds_jira(
            package, fix_version, available_tools, jira_issue, report, downstream_component
        )

        report.candidates = [(key, nvr, "closed") for key, nvr in closed_candidates]
        report.candidates.extend((key, nvr, "active") for key, nvr in active_candidates or [])

        # Handle case where active query failed
        if active_candidates is None:
            logger.warning("Active-build Jira query failed for %s in %s", package, fix_version)
            raise TransientInfrastructureError(
                f"Active-build Jira query failed for {package} in {fix_version}"
            )

        if not closed_candidates and not active_candidates:
            if report.problems:
                return None, None, None, report
            logger.info(f"No builds found for {package} in {fix_version}")
            return False, None, None, None

        # Validate active candidates to filter out builds for different packages
        # This prevents unrelated active builds from blocking rebuild decisions
        active_builds = {}
        active_lookup_failures = []
        if active_candidates:
            filtered_active = []
            for active_key, active_nvr in active_candidates:
                lookup_complete = False
                try:
                    active_build = await asyncio.to_thread(_get_koji_build, BREWHUB_URL, active_nvr)
                    lookup_complete = True
                    if not active_build:
                        # Active build not in Brew yet (might still be building)
                        # Keep it so we can request clarification
                        logger.info(
                            f"Active build {active_nvr} (issue {active_key}) "
                            f"not yet in Brew — keeping for clarification"
                        )
                        report.active_problems.append(f"{active_key} ({active_nvr}): build not found in Brew")
                        filtered_active.append((active_key, active_nvr))
                        continue
                    # Check if the active build is for the expected package
                    resolved_active_build = ResolvedBrewBuild(active_build)
                    report.resolved_builds[active_nvr] = resolved_active_build
                    active_build_name = resolved_active_build.nevr.name
                    if active_build_name != package:
                        logger.warning(
                            f"Active build {active_nvr} (issue {active_key}) "
                            f"resolves to '{active_build_name}', "
                            f"not expected package '{package}' — ignoring"
                        )
                        continue
                    # Retain the validated identity and metadata for the later comparison.
                    active_builds[active_nvr] = resolved_active_build
                    filtered_active.append((active_key, active_nvr))
                except Exception as e:
                    logger.warning("Cannot validate active issue %s (%s): %s", active_key, active_nvr, e)
                    problem = f"{active_key} ({active_nvr}): Brew metadata cannot be compared: {e}"
                    if lookup_complete:
                        report.active_problems.append(problem)
                    else:
                        active_lookup_failures.append(problem)
                    # Keep it anyway to request clarification
                    filtered_active.append((active_key, active_nvr))
            active_candidates = filtered_active

        # If only active (not closed) builds exist, request clarification
        # These might be rejected/abandoned, so we can't trust them yet
        if not closed_candidates and active_candidates:
            if active_lookup_failures:
                raise TransientInfrastructureError(
                    "Active Brew lookup failed: " + "; ".join(active_lookup_failures)
                )
            if report.problems:
                return None, None, None, report
            logger.warning(
                f"Found {len(active_candidates)} active builds for {package} in {fix_version}, "
                f"but none are closed/resolved. Cannot determine if rebuild already done."
            )
            active_issues = ", ".join(key for key, _ in active_candidates)
            return None, None, None, f"active_builds_not_closed:{active_issues}"

        # Step 2: Select build with highest EVR from closed builds
        result = await _select_highest_evr_build(closed_candidates, package, report)
        if active_lookup_failures:
            raise TransientInfrastructureError(
                "Active Brew lookup failed: " + "; ".join(active_lookup_failures)
            )
        if isinstance(result, BuildVerificationReport):
            return None, report.selected_issue_key, report.selected_nevr, report
        if not result:
            logger.warning(f"No valid closed builds found in Brew for {package} in {fix_version}")
            # If active builds exist, request clarification on those instead of rebuilding
            if active_candidates:
                logger.info(
                    f"Closed builds invalid, but {len(active_candidates)} active builds exist. "
                    f"Requesting clarification on active builds."
                )
                active_issues = ", ".join(key for key, _ in active_candidates)
                return None, None, None, f"active_builds_not_closed:{active_issues}"
            # If no closed candidates exist (all filtered out), return no_builds_found
            if not closed_candidates:
                logger.info(
                    f"No builds found for {package} in {fix_version} after filtering. "
                    f"All builds belonged to other packages."
                )
                return None, None, None, "no_builds_found"
            # Closed builds exist in Jira but all NVRs resolve to a different
            # package name in Brew — flag the data inconsistency for human review.
            rejected_issues = ", ".join(key for key, _ in closed_candidates)
            return None, None, None, f"invalid_build_records:{rejected_issues}"

        selected_build, package_issue_key = result
        latest_nevr = selected_build.nevr
        report.selected_issue_key = package_issue_key
        report.selected_nevr = latest_nevr
        package_nvr = nvr_from_nevr(latest_nevr)
        logger.info(f"Found latest build for {package}: {latest_nevr} (issue: {package_issue_key})")

        # Only resolved active builds can be ordered. Unresolved builds still require clarification.
        active_candidates = [
            (key, nvr)
            for key, nvr in active_candidates
            if nvr not in active_builds or active_builds[nvr].nevr > latest_nevr
        ]

        package_build = selected_build.metadata
        if fixed_dep_build is None:
            fixed_dep_build = await resolve_brew_build(nvr_from_nevr(fixed_dep_nevr))
        if fixed_dep_build is None:
            logger.warning("Brew fixed dependency metadata unavailable for %s", fixed_dep_nevr)
            raise TransientInfrastructureError(f"Brew metadata unavailable for {fixed_dep_nevr}")
        fixed_dep_nevr = fixed_dep_build.nevr
        if fixed_dep_nevr.name != dep_component:
            return (
                None,
                package_issue_key,
                latest_nevr,
                f"invalid_dependency_record:{dep_component}_resolves_to_{fixed_dep_nevr.name}",
            )

        # Get list of architectures from RPMs
        build_id = package_build.get("build_id")
        if not build_id:
            logger.warning("No Brew build ID for %s", latest_nevr)
            raise TransientInfrastructureError(f"No build_id for {latest_nevr}")

        try:
            session = koji.ClientSession(BREWHUB_URL)
            rpms = await asyncio.to_thread(session.listRPMs, buildID=build_id)
            if not isinstance(rpms, list):
                logger.warning("Invalid Brew architecture list for %s: %r", package_nvr, rpms)
                raise TransientInfrastructureError(f"Invalid RPM list response for {package_nvr}")

            # Extract unique architectures (exclude 'src' and 'noarch')
            built_archs = {
                rpm["arch"]
                for rpm in rpms
                if isinstance(rpm, dict) and rpm.get("arch") not in ("src", "noarch")
            }

            if not built_archs:
                # Noarch builds have installed_pkgs.log under noarch/ directory
                logger.info(f"Noarch-only build {package_nvr}, fetching from noarch directory")
                built_archs = {"noarch"}
                noarch_build = True
            else:
                noarch_build = False

        except TransientInfrastructureError:
            raise
        except (koji.GenericError, ConnectionError, OSError) as e:
            logger.warning("Failed to fetch Brew architecture list for %s: %s", package_nvr, e)
            raise TransientInfrastructureError(
                f"Failed to fetch architecture list for {package_nvr}: {e}"
            ) from e

        if built_archs:
            logger.debug(f"Build {package_nvr} produced architectures: {list(built_archs)}")

        # Step 3b: Fetch installed_pkgs.log from Brew
        # For arch builds: require ALL arches. For noarch: accept any log found.
        installed_pkgs_logs = []
        missing_archs_from_error = set()  # Track architectures missing from BuildLogMissingError
        partial_logs_error = False
        if built_archs:
            try:
                installed_pkgs_logs = await _fetch_installed_pkgs_log(
                    latest_nevr, built_archs, require_all=not noarch_build
                )
            except BuildLogMissingError as e:
                # installed_pkgs.log is absent (404/410). This indicates the log is genuinely
                # unavailable (e.g., retention policy, very old build), not a transient error.
                # Distinguish between: (1) no logs at all → timestamp fallback
                # (2) some logs retrieved but not all → use partial logs if they exist
                if "from any architecture" in str(e):
                    # Case 1: No logs at all — fall back to timestamp comparison
                    logger.info(
                        f"installed_pkgs.log unavailable for {package_nvr}, "
                        f"falling back to timestamp comparison"
                    )
                elif e.partial_logs:
                    # Case 2: Partial logs retrieved — use them for verification
                    # Preserve missing architectures so we can check them later
                    installed_pkgs_logs = e.partial_logs
                    missing_archs_from_error = e.missing_architectures
                    logger.warning(f"Using partial installed_pkgs.log for {package_nvr}: {e}")
                else:
                    # Case 3: Error says partial but no logs attached — request clarification
                    partial_logs_error = True
                    missing_archs_from_error = e.missing_architectures
                    logger.warning(f"Partial installed_pkgs.log availability for {package_nvr}: {e}")

        if not installed_pkgs_logs:
            # If partial logs were available but not all architectures, request manual verification
            if partial_logs_error:
                logger.warning(
                    f"Some but not all architecture logs available for {package_nvr}. "
                    f"Requesting manual verification."
                )
                return None, package_issue_key, latest_nevr, "partial_architecture_coverage"

            # Fallback: compare build timestamps
            logger.info(
                f"installed_pkgs.log unavailable for {package_nvr}; "
                "checking timestamps to determine next action"
            )
            built_after_fix = await _compare_build_timestamps(
                package,
                latest_nevr,
                dep_component,
                fixed_dep_nevr,
                package_build=package_build,
                fixed_build=fixed_dep_build.metadata,
            )

            if built_after_fix is True:
                # Package built after fix - likely has it, but need manual verification
                logger.info(
                    f"{package} ({package_nvr}) was built after {dep_component} fix. "
                    f"Returning None to request manual verification."
                )
                return None, package_issue_key, latest_nevr, "built_after_fix_no_installed_pkgs_log"
            if built_after_fix is False:
                # Package built before fix - but check if active builds exist
                logger.info(f"{package} ({package_nvr}) was built before {dep_component} fix")
                if active_candidates:
                    logger.warning(
                        f"Closed build {package_nvr} built before fix, but {len(active_candidates)} "
                        f"active builds exist. Requesting clarification on active builds."
                    )
                    active_issues = ", ".join(key for key, _ in active_candidates)
                    return None, package_issue_key, latest_nevr, f"active_builds_not_closed:{active_issues}"
                return False, package_issue_key, latest_nevr, None
            fixed_dep_nevr_str = nvr_from_nevr(fixed_dep_nevr)
            raise TransientInfrastructureError(
                f"Brew metadata unavailable for timestamp comparison: {package} ({package_nvr}) "
                f"vs {dep_component} ({fixed_dep_nevr_str})"
            )

        # Step 4: Get known package names and validated NEVR for the fixed dependency
        known_names_result = await _get_known_package_names(fixed_dep_nevr, fixed_dep_build=fixed_dep_build)
        if known_names_result is None:
            fixed_dep_nevr_str = nvr_from_nevr(fixed_dep_nevr)
            raise TransientInfrastructureError(
                f"Brew metadata unavailable: could not fetch subpackage list for "
                f"{dep_component} ({fixed_dep_nevr_str})"
            )
        known_names, real_binary_rpm_count, fixed_dep_nevr, build_name = known_names_result

        # Cross-validate: the build's actual component name must match what the
        # triage LLM reported.  A mismatch indicates data corruption or hallucination.
        if build_name != dep_component:
            logger.warning(
                f"Invalid dependency data: {dep_component} resolves to {build_name}. "
                f"Requesting clarification."
            )
            return (
                None,
                package_issue_key,
                latest_nevr,
                f"invalid_dependency_record:{dep_component}_resolves_to_{build_name}",
            )

        # Step 5: Parse dependency from all architecture installed_pkgs.logs and verify consistency
        # Parse all architectures concurrently
        async def _parse_arch(arch_url, log_content):
            arch_name = arch_url.split("/")[-2]
            return arch_name, await _parse_dependency_from_installed_pkgs_log(
                log_content, dep_component, known_names, BREWHUB_URL
            )

        parse_tasks = [_parse_arch(arch_url, log_content) for arch_url, log_content in installed_pkgs_logs]
        parse_results = await asyncio.gather(*parse_tasks, return_exceptions=True)

        dep_nevrs = {}  # arch -> NEVR
        matched_pkg_names = {}  # arch -> list of pkg names
        missing_archs = list(
            missing_archs_from_error
        )  # Start with architectures missing from BuildLogMissingError
        unresolved_subpackage_match = False  # Track if we found subpackage but couldn't resolve
        unresolved_subpkg_names = set()  # Collect all unresolved subpackage names

        transient_parse_failures = []
        for (arch_url, _), result in zip(installed_pkgs_logs, parse_results, strict=True):
            if isinstance(result, Exception):
                arch = arch_url.split("/")[-2]
                problem = f"{package_issue_key} ({package_nvr}), {arch}: {result}"
                logger.warning("Dependency verification failed: %s", problem)
                if isinstance(result, (PermanentValidationError, KeyError, TypeError, ValueError)):
                    report.problems.append(problem)
                else:
                    transient_parse_failures.append(problem)
                continue

            arch_name, (used_dep_nevr, matched_pkg_names_list) = result
            if used_dep_nevr is not None:
                dep_nevrs[arch_name] = used_dep_nevr
                matched_pkg_names[arch_name] = matched_pkg_names_list
            elif matched_pkg_names_list:
                # Package found in log but couldn't be resolved via Brew (unresolved subpackage)
                unresolved_subpackage_match = True
                unresolved_subpkg_names.update(matched_pkg_names_list)
                missing_archs.append(arch_name)
            else:
                missing_archs.append(arch_name)

        if transient_parse_failures:
            raise TransientInfrastructureError(
                "Dependency verification failed: " + "; ".join(transient_parse_failures)
            )
        if report.problems:
            return None, package_issue_key, latest_nevr, report

        if not dep_nevrs:
            # No dependency found in any architecture log
            # But check if we found evidence of an unresolved subpackage match
            if unresolved_subpackage_match:
                logger.warning(
                    f"Found evidence of {dep_component} subpackage(s) in {package_nvr} installed_pkgs.log "
                    f"but could not resolve via Brew: {unresolved_subpkg_names}. "
                    f"Cannot determine whether rebuilt with fixed dependency."
                )
                subpkg_list = ", ".join(sorted(unresolved_subpkg_names))
                return (
                    None,
                    package_issue_key,
                    latest_nevr,
                    f"subpackage_match_needs_verification:{subpkg_list}",
                )

            logger.warning(
                f"Could not find {dep_component} dependency in installed_pkgs.log for {package_nvr} "
                f"(checked {len(installed_pkgs_logs)} architecture(s))"
            )
            # Check if active builds exist before returning False
            if active_candidates:
                logger.warning(
                    f"Dependency not found in {package_nvr} installed_pkgs.log, but {len(active_candidates)} "
                    f"active builds exist. Requesting clarification on active builds."
                )
                active_issues = ", ".join(key for key, _ in active_candidates)
                return None, package_issue_key, latest_nevr, f"active_builds_not_closed:{active_issues}"
            # Check if we have incomplete architecture coverage
            if missing_archs:
                logger.warning(
                    f"Dependency {dep_component} not found in any retrieved log for {package_nvr}, "
                    f"but {len(missing_archs)} architecture(s) missing: {', '.join(missing_archs)}. "
                    f"Cannot confirm absence — needs manual verification."
                )
                return None, package_issue_key, latest_nevr, "partial_architecture_coverage"
            return False, package_issue_key, latest_nevr, None

        # If some architectures are missing the dependency, cannot trust the result
        if missing_archs:
            logger.warning(
                f"Dependency {dep_component} missing from {len(missing_archs)} architecture(s) "
                f"for {package_nvr}: {', '.join(missing_archs)}. Found in: "
                f"{', '.join(dep_nevrs.keys())}. Needs manual verification."
            )
            return None, package_issue_key, latest_nevr, "partial_architecture_coverage"

        # Verify all architectures agree on the dependency version
        unique_nevrs = set(dep_nevrs.values())
        if len(unique_nevrs) > 1:
            logger.warning(
                f"Dependency version conflict across architectures for {package_nvr}: "
                f"{', '.join(f'{arch}={nevr}' for arch, nevr in dep_nevrs.items())}. "
                f"Different buildroots used. Needs manual verification."
            )
            return None, package_issue_key, latest_nevr, "architecture_dependency_conflict"

        # All architectures agree — use the common NEVR
        used_dep_nevr = next(iter(dep_nevrs.values()))
        used_dep_nvr = nvr_from_nevr(used_dep_nevr)
        logger.info(
            f"All {len(dep_nevrs)} architecture(s) agree: {package_nvr} used {dep_component} {used_dep_nvr}"
        )

        # Step 5b: Check if dependency component produces multiple binary packages
        # When the component produces more than one installable binary (after filtering
        # debuginfo/debugsource), we can't be sure which binary carries the fixed code.

        # Collect all matched package names from all architectures for the clarification message
        all_matched_names = set()
        for pkg_list in matched_pkg_names.values():
            all_matched_names.update(pkg_list)

        matched_via_subpackage = real_binary_rpm_count > 1

        # Step 6: Compare NEVRs directly
        is_fixed = used_dep_nevr >= fixed_dep_nevr
        fixed_dep_nevr_str = nvr_from_nevr(fixed_dep_nevr)

        if is_fixed:
            if matched_via_subpackage:
                subpkg_list = ", ".join(sorted(all_matched_names))
                logger.info(
                    f"{package} ({package_nvr}) was built with {used_dep_nvr} >= {fixed_dep_nevr_str}, "
                    f"but {dep_component} produces multiple binary RPMs. "
                    f"Matched package(s): {subpkg_list}. "
                    f"Cannot confirm which binary RPM contains the fix — requesting verification."
                )
                return (
                    None,
                    package_issue_key,
                    latest_nevr,
                    f"subpackage_match_needs_verification:{subpkg_list}",
                )
            logger.info(
                f"{package} ({package_nvr}) was built with {used_dep_nvr}, "
                f"which is >= fixed dependency {fixed_dep_nevr_str}"
            )
            return True, package_issue_key, latest_nevr, None
        logger.info(
            f"{package} ({package_nvr}) was built with {used_dep_nvr}, "
            f"which is < fixed dependency {fixed_dep_nevr_str}"
        )
        # Check if there are active builds that might be newer
        if active_candidates:
            logger.warning(
                f"Closed build {package_nvr} does not have fix, but {len(active_candidates)} "
                f"active builds exist. Requesting clarification on active builds."
            )
            active_issues = ", ".join(key for key, _ in active_candidates)
            return None, package_issue_key, latest_nevr, f"active_builds_not_closed:{active_issues}"
        return False, package_issue_key, latest_nevr, None

    except TransientInfrastructureError:
        # Preserve the existing task retry behavior for infrastructure failures.
        raise
    except (PermanentValidationError, KeyError, TypeError, ValueError) as error:
        logger.warning("Invalid build metadata for %s in %s: %s", package, fix_version, error)
        report.problems.append(str(error))
        return None, report.selected_issue_key, report.selected_nevr, report
    except Exception as e:
        logger.warning("Build verification failed for %s in %s: %s", package, fix_version, e)
        raise TransientInfrastructureError(
            f"Build verification failed for {package} in {fix_version}: {e}"
        ) from e


def extract_text_from_adf(adf_body) -> str:
    """Flatten a Jira ADF body into text, joining child nodes with spaces.

    Text nodes contribute their ``text`` field and inline cards contribute
    their URL. Other nodes are traversed through ``content`` or ignored.
    String input is returned as-is, except recognized HTML smartlink tags
    with Jira browse URLs are replaced by their issue keys.

    Args:
        adf_body: ADF node, list of nodes, HTML string, or other value.

    Returns:
        Extracted text, or an empty string for unsupported values and
        nodes without text-bearing content.
    """
    if isinstance(adf_body, str):
        # Handle HTML smartlink tags: extract issue keys from URLs
        # Pattern: <custom data-type="smartlink"...>URL</custom>
        import re

        result = adf_body
        # Find all smartlink tags and extract issue keys from their URLs
        smartlink_pattern = r'<custom[^>]*data-type="smartlink"[^>]*>([^<]+)</custom>'
        for match in re.finditer(smartlink_pattern, result):
            url = match.group(1)
            # Extract issue key from URL (e.g., RHEL-234905 from https://.../browse/RHEL-234905)
            issue_match = re.search(r"browse/([A-Z]+-\d+)", url)
            if issue_match:
                issue_key = issue_match.group(1)
                # Replace the entire smartlink tag with just the issue key
                result = result.replace(match.group(0), issue_key)
        return result
    if isinstance(adf_body, dict):
        node_type = adf_body.get("type")
        # If this is a text node, return its text
        if node_type == "text" and "text" in adf_body:
            return adf_body["text"]
        # If this is an inlineCard, extract the URL (contains issue key)
        if node_type == "inlineCard" and "attrs" in adf_body and "url" in adf_body["attrs"]:
            return adf_body["attrs"]["url"]
        # Recursively extract from content array
        if "content" in adf_body:
            return " ".join(extract_text_from_adf(item) for item in adf_body["content"])
        return ""
    if isinstance(adf_body, list):
        return " ".join(extract_text_from_adf(item) for item in adf_body)
    return ""


def __traces_sampler(sampling_context: dict) -> float:
    """Return the configured Sentry trace rate, or 0.5 when unset.

    ``sampling_context`` is currently unused. Invalid environment values
    raise ``ValueError`` when converted to float.
    """
    if rate := os.getenv("SENTRY_TRACES_SAMPLE_RATE"):
        return float(rate)
    # TODO: Take sampling_context into account
    return 0.5


def init_sentry() -> None:
    """Initialize Sentry, if the DSN is set."""
    if not (dsn := os.getenv("SENTRY_DSN")):
        # no DSN, no reporting
        return

    import sentry_sdk
    from sentry_sdk.integrations.asyncio import AsyncioIntegration
    from sentry_sdk.integrations.litellm import LiteLLMIntegration
    from sentry_sdk.integrations.logging import (
        ignore_logger,
        ignore_logger_for_sentry_logs,
    )

    sentry_sdk.init(
        dsn=dsn,
        environment=os.getenv("SENTRY_ENVIRONMENT"),
        enable_logs=True,
        traces_sampler=__traces_sampler,
        # Add data like inputs and responses;
        # see https://docs.sentry.io/platforms/python/data-management/data-collected/ for more info
        stream_gen_ai_spans=True,
        send_default_pii=True,
        integrations=[
            AsyncioIntegration(),
            LiteLLMIntegration(),
        ],
    )

    for ignored_logger in ("agent.redis", "agent.task_loop", "agent.trajectory"):
        ignore_logger(ignored_logger)
        ignore_logger_for_sentry_logs(ignored_logger)
