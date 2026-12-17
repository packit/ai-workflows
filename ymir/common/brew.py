"""Typed Brew build identities and queries."""

import asyncio
import copy
import logging
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from types import MappingProxyType

import httpx
import koji
from beeai_framework.tools import ToolError
from specfile.exceptions import SpecfileException
from specfile.utils import NEVR

from ymir.common.base_utils import is_cs_branch
from ymir.common.constants import BREWHUB_URL, CENTOS_STREAM_KOJIHUB_URL
from ymir.common.version_utils import (
    construct_internal_branch_name,
    get_maintenance_majors,
    parse_rhel_version,
)

logger = logging.getLogger(__name__)

KOJI_TIMEOUT_SECONDS = 10
_YSTREAM_RELEASE_RE = re.compile(r"^(?P<base>.+)\.el(?P<major>\d+)$")
_ZSTREAM_RELEASE_RE = re.compile(r"^(?P<base>.+)\.el(?P<major>\d+)_\d+$")


def _is_inherited_ystream_build(latest: NEVR, fixed: NEVR) -> bool:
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


class NoBuildFoundError(Exception):
    """No queried tag contains a build of the requested package."""


class TransientInfrastructureError(Exception):
    """An infrastructure operation failed and should be retried."""


class PermanentValidationError(Exception):
    """Input or returned metadata is permanently invalid."""


class InvalidDependencyDataError(PermanentValidationError):
    """The resolved dependency build does not match its expected component."""

    def __init__(self, dep_component: str, actual_component: str, fixed_dep_nevr: NEVR):
        self.dep_component = dep_component
        self.actual_component = actual_component
        self.fixed_dep_nevr = fixed_dep_nevr
        super().__init__(
            f"Fixed dependency NVR {to_brew_nvr(fixed_dep_nevr)} resolves to package "
            f"{actual_component!r}, not expected component {dep_component!r}."
        )


def nevr_from_brew(metadata: Mapping[str, object]) -> NEVR:
    """Extract an authoritative NEVR from Brew metadata."""
    try:
        values = {}
        for field_name in ("name", "version", "release"):
            value = metadata[field_name]
            if not isinstance(value, str) or not value:
                raise ValueError(f"Invalid Brew {field_name}: {value!r}")
            values[field_name] = value
        raw_epoch = metadata.get("epoch")
        if raw_epoch is None:
            epoch = 0
        elif isinstance(raw_epoch, bool) or not isinstance(raw_epoch, int):
            raise ValueError(f"Invalid Brew epoch: {raw_epoch!r}")
        else:
            epoch = raw_epoch
        return NEVR(epoch=epoch, **values)
    except (KeyError, TypeError, ValueError):
        logger.warning("Incomplete or invalid Brew build metadata: %r", metadata, exc_info=True)
        raise


def to_brew_nvr(nevr: NEVR) -> str:
    """Serialize a NEVR for Brew APIs that require an epochless NVR."""
    return f"{nevr.name}-{nevr.version}-{nevr.release}"


@dataclass(frozen=True, slots=True, init=False)
class BrewBuild:
    """Validated immutable fields from a Brew build record."""

    nevr: NEVR
    build_id: int | None
    package_id: int | None
    completion_time: datetime | str | None
    source: str | None
    _metadata: Mapping[str, object]

    def __init__(self, metadata: Mapping[str, object]):
        object.__setattr__(self, "nevr", nevr_from_brew(metadata))
        object.__setattr__(
            self,
            "build_id",
            metadata.get("build_id") if isinstance(metadata.get("build_id"), int) else None,
        )
        object.__setattr__(
            self,
            "package_id",
            metadata.get("package_id") if isinstance(metadata.get("package_id"), int) else None,
        )
        completion_time = metadata.get("completion_time")
        if isinstance(completion_time, str):
            if not completion_time.strip():
                completion_time = None
            else:
                try:
                    completion_time = datetime.fromisoformat(completion_time.strip().replace("Z", "+00:00"))
                except ValueError as error:
                    raise ValueError(f"Invalid Brew completion_time: {completion_time!r}") from error
                if completion_time.tzinfo is None:
                    # Koji commonly serializes UTC without an explicit offset.
                    completion_time = completion_time.replace(tzinfo=UTC)
        if completion_time is not None and (
            not isinstance(completion_time, datetime) or completion_time.tzinfo is None
        ):
            raise ValueError(f"Invalid Brew completion_time: {completion_time!r}")
        object.__setattr__(self, "completion_time", completion_time)
        source = metadata.get("source")
        object.__setattr__(self, "source", source if isinstance(source, str) else None)
        object.__setattr__(self, "_metadata", MappingProxyType(copy.deepcopy(dict(metadata))))

    @property
    def metadata(self) -> Mapping[str, object]:
        """Read-only original metadata for callers not yet using typed fields."""
        return self._metadata


@dataclass(frozen=True, slots=True)
class StreamBuildSet:
    """Build IDs visible through the accepted and in-progress stream tags."""

    branch: str
    accepted_build_ids: frozenset[int]
    in_progress_build_ids: frozenset[int]
    accepted_tags: tuple[str, ...]
    in_progress_tags: tuple[str, ...]


def _get_koji_build(koji_url: str, nvr: str) -> dict | None:
    return koji.ClientSession(koji_url, opts={"timeout": KOJI_TIMEOUT_SECONDS}).getBuild(nvr)


def _get_latest_koji_build(koji_url: str, tag: str, package: str) -> dict | None:
    builds = koji.ClientSession(koji_url, opts={"timeout": KOJI_TIMEOUT_SECONDS}).listTagged(
        package=package,
        tag=tag,
        latest=True,
        inherit=True,
        strict=False,
    )
    return builds[0] if builds else None


async def resolve_brew_build(reference: str | NEVR) -> BrewBuild | None:
    """Resolve an NVR reference to authoritative Brew metadata."""
    try:
        requested = reference if isinstance(reference, NEVR) else NEVR.from_string(reference)
    except (SpecfileException, ValueError) as error:
        raise PermanentValidationError(f"Not a valid Brew NVR: {reference!r} ({error})") from error
    try:
        metadata = await asyncio.to_thread(_get_koji_build, BREWHUB_URL, to_brew_nvr(requested))
    except (koji.GenericError, httpx.HTTPError, ConnectionError, OSError, TimeoutError) as error:
        raise TransientInfrastructureError(f"Brew build lookup failed for {reference}: {error}") from error
    if metadata is None:
        return None
    try:
        return BrewBuild(metadata)
    except (KeyError, TypeError, ValueError) as error:
        raise PermanentValidationError(f"Invalid Brew metadata for {reference}: {error}") from error


def _stream_tag_names(fix_version: str) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    parsed = parse_rhel_version(fix_version)
    if not parsed:
        raise PermanentValidationError(f"Invalid RHEL fix version: {fix_version!r}")
    major, minor, is_zstream = parsed
    branch = construct_internal_branch_name(major, minor)
    stream_suffix = "-z" if is_zstream else ""
    accepted_names = [branch, f"{branch}{stream_suffix}-pending"]
    if stream_suffix:
        accepted_names.append(f"{branch}{stream_suffix}")
    return (
        branch,
        tuple(accepted_names),
        (f"{branch}{stream_suffix}-candidate",),
    )


async def get_stream_builds(
    package: str, fix_version: str, candidate_build_ids: Iterable[int] = ()
) -> StreamBuildSet:
    """Return package build IDs visible in the fix version's tags, including inheritance."""
    branch, accepted_names, in_progress_names = _stream_tag_names(fix_version)
    parsed_fix_version = parse_rhel_version(fix_version)
    is_zstream = bool(parsed_fix_version and parsed_fix_version[2])

    def query() -> tuple[set[int], set[int], list[str], list[str]]:
        session = koji.ClientSession(BREWHUB_URL, opts={"timeout": KOJI_TIMEOUT_SECONDS})
        accepted_ids: set[int] = set()
        in_progress_ids: set[int] = set()
        tagged_build_ids: set[int] = set(candidate_build_ids)
        discovered_accepted_ids: set[int] = set()
        discovered_in_progress_ids: set[int] = set()
        existing_accepted: list[str] = []
        existing_in_progress: list[str] = []
        for tag, _target, existing in (
            *((tag, accepted_ids, existing_accepted) for tag in accepted_names),
            *((tag, in_progress_ids, existing_in_progress) for tag in in_progress_names),
        ):
            if session.getTag(tag, strict=False) is None:
                continue
            existing.append(tag)
            builds = session.listTagged(
                tag=tag,
                package=package,
                inherit=True,
                latest=False,
                strict=True,
            )
            if not isinstance(builds, list):
                raise TypeError(f"Invalid Brew listTagged response for {tag}: {type(builds)}")
            for build in builds:
                build_id = build.get("build_id") if isinstance(build, dict) else None
                if not isinstance(build_id, int):
                    raise ValueError(f"Invalid build ID in Brew tag {tag}: {build!r}")
                tagged_build_ids.add(build_id)
                if tag in accepted_names:
                    discovered_accepted_ids.add(build_id)
                else:
                    discovered_in_progress_ids.add(build_id)

        accepted_tag_names = set(accepted_names)
        for build_id in tagged_build_ids:
            tags = session.listTags(build=build_id)
            if not isinstance(tags, list):
                raise TypeError(f"Invalid tag list response for build {build_id}")
            has_relevant_tag = False
            for tag in tags:
                name = tag.get("name") if isinstance(tag, dict) else None
                if not isinstance(name, str):
                    continue
                if name == branch or name in accepted_tag_names:
                    accepted_ids.add(build_id)
                    has_relevant_tag = True
                elif name.startswith(f"{branch}-"):
                    is_zstream_tag = name == f"{branch}-z" or name.startswith(f"{branch}-z-")
                    if (is_zstream and not is_zstream_tag) or (not is_zstream and is_zstream_tag):
                        # Tags from the opposite stream share the branch
                        # prefix but do not establish membership here.
                        continue
                    # Unknown branch-prefixed tags (gate, override, future
                    # workflow tags, etc.) are conservatively in progress.
                    in_progress_ids.add(build_id)
                    has_relevant_tag = True
            if not has_relevant_tag:
                # listTagged(inherit=True) reports inherited visibility, while
                # listTags(build=...) reports only direct tag associations.
                # Preserve the authoritative status of the query that found
                # an inherited build instead of downgrading it to NOT_IN_STREAM.
                if build_id in discovered_accepted_ids:
                    accepted_ids.add(build_id)
                elif build_id in discovered_in_progress_ids:
                    in_progress_ids.add(build_id)
        return accepted_ids, in_progress_ids, existing_accepted, existing_in_progress

    try:
        accepted_ids, in_progress_ids, accepted_tags, in_progress_tags = await asyncio.to_thread(query)
    except (koji.GenericError, httpx.HTTPError, ConnectionError, OSError, TimeoutError) as error:
        raise TransientInfrastructureError(
            f"Brew stream lookup failed for {package} in {fix_version}: {error}"
        ) from error
    except (TypeError, ValueError) as error:
        raise PermanentValidationError(str(error)) from error
    if not accepted_tags and not in_progress_tags:
        raise PermanentValidationError(f"No Brew tags exist for stream branch {branch}")
    return StreamBuildSet(
        branch=branch,
        accepted_build_ids=frozenset(accepted_ids),
        in_progress_build_ids=frozenset(in_progress_ids),
        accepted_tags=tuple(accepted_tags),
        in_progress_tags=tuple(in_progress_tags),
    )


def parse_koji_build_source(build: Mapping[str, object]) -> tuple[str, str]:
    source = build.get("source")
    if not isinstance(source, str):
        raise ValueError("Koji build has no source")
    repository, separator, source_ref = source.rpartition("#")
    if not separator or not repository or not source_ref:
        raise ValueError(f"Koji build has an invalid source: {source!r}")
    return repository, source_ref


async def _get_latest_build_from_tags(package: str, *tags: str) -> tuple[NEVR, str]:
    results = await asyncio.gather(
        *(asyncio.to_thread(_get_latest_koji_build, BREWHUB_URL, tag, package) for tag in tags)
    )
    latest: tuple[NEVR, int] | None = None
    for build in results:
        if build is None:
            continue
        nevr = nevr_from_brew(build)
        build_id = build.get("build_id")
        if not isinstance(build_id, int):
            raise ValueError(f"Build {nevr} has no valid build ID")
        if latest is None or latest[0] < nevr:
            latest = nevr, build_id
    if latest is None:
        raise NoBuildFoundError(f"There are no builds of {package} in {' or '.join(tags)}")
    nevr, build_id = latest
    metadata = await asyncio.to_thread(
        koji.ClientSession(BREWHUB_URL, opts={"timeout": KOJI_TIMEOUT_SECONDS}).getBuild,
        build_id,
        strict=True,
    )
    _, source_ref = parse_koji_build_source(metadata)
    return nevr, source_ref


async def get_latest_candidate_build(package: str, dist_git_branch: str) -> tuple[NEVR, str]:
    return await _get_latest_build_from_tags(
        package,
        f"{dist_git_branch}-candidate",
        f"{dist_git_branch}-z-candidate",
    )


async def get_latest_z_pending_build(package: str, dist_git_branch: str) -> tuple[NEVR, str]:
    return await _get_latest_build_from_tags(package, f"{dist_git_branch}-z-pending")


async def get_latest_buildroot_build(package: str, dist_git_branch: str) -> tuple[NEVR, str]:
    return await _get_latest_build_from_tags(package, f"{dist_git_branch}-buildrequires")


def _resolve_buildroot_checks(
    target_branch: str, fix_version: str, rhel_config: dict | None = None
) -> list[tuple[str, str]]:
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
    fixed_nevr: NEVR,
    fix_version: str = "",
) -> bool:
    from ymir.common.config import load_rhel_config

    try:
        rhel_config = await load_rhel_config()
    except (koji.GenericError, httpx.HTTPError, ConnectionError, OSError, TimeoutError, ToolError) as error:
        raise TransientInfrastructureError(f"Buildroot configuration lookup failed: {error}") from error
    checks = _resolve_buildroot_checks(target_branch, fix_version, rhel_config)
    try:
        results = await asyncio.gather(
            *(
                asyncio.to_thread(_get_latest_koji_build, hub_url, build_tag, dep_component)
                for hub_url, build_tag in checks
            )
        )
    except (koji.GenericError, httpx.HTTPError, ConnectionError, OSError, TimeoutError, ToolError) as error:
        raise TransientInfrastructureError(
            f"Brew buildroot lookup failed for {dep_component}: {error}"
        ) from error
    if fixed_nevr.name != dep_component:
        raise InvalidDependencyDataError(dep_component, fixed_nevr.name, fixed_nevr)
    for (_, build_tag), latest in zip(checks, results, strict=True):
        if latest is None:
            return False
        latest_nevr = nevr_from_brew(latest)
        if latest_nevr.name != dep_component:
            raise InvalidDependencyDataError(dep_component, latest_nevr.name, fixed_nevr)
        if latest_nevr < fixed_nevr and not (
            not build_tag.endswith("-z-build") and _is_inherited_ystream_build(latest_nevr, fixed_nevr)
        ):
            logger.info("%s in %s: %s < %s", dep_component, build_tag, latest_nevr, fixed_nevr)
            return False
    return True
