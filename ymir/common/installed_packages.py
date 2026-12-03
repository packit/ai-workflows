"""Evidence about packages installed in Brew buildroots."""

import asyncio
import gzip
import logging
import zlib
from dataclasses import dataclass

import httpx
import koji
from specfile.exceptions import SpecfileException
from specfile.utils import NEVR, NEVRA

from ymir.common.brew import (
    BrewBuild,
    PermanentValidationError,
    TransientInfrastructureError,
    nevr_from_brew,
    to_brew_nvr,
)
from ymir.common.constants import BREWHUB_URL

logger = logging.getLogger(__name__)

_MAX_DEPENDENCY_RESOLUTION_RPMS = 64
_DEPENDENCY_RESOLUTION_TIMEOUT_SECONDS = 180.0
_BREW_LOOKUP_TIMEOUT_SECONDS = 10


@dataclass(frozen=True, slots=True)
class InstalledLog:
    architecture: str
    url: str
    content: str


@dataclass(frozen=True, slots=True)
class InstalledLogSet:
    logs: tuple[InstalledLog, ...]
    missing_architectures: frozenset[str]


@dataclass(frozen=True, slots=True)
class InstallableRpmSet:
    names: frozenset[str]

    @property
    def count(self) -> int:
        return len(self.names)


@dataclass(frozen=True, slots=True)
class ArchitectureDependencyEvidence:
    architecture: str
    used_nevr: NEVR | None
    matched_rpm_names: tuple[str, ...]
    unresolved_rpm_names: tuple[str, ...] = ()
    conflicting_nevrs: tuple[NEVR, ...] = ()


@dataclass(frozen=True, slots=True)
class DependencyEvidence:
    architectures: tuple[ArchitectureDependencyEvidence, ...]
    missing_architectures: frozenset[str]
    installable_rpm_count: int
    discovery_complete: bool = True

    @property
    def used_nevrs(self) -> frozenset[NEVR]:
        return frozenset(item.used_nevr for item in self.architectures if item.used_nevr is not None)

    @property
    def matched_rpm_names(self) -> frozenset[str]:
        return frozenset(name for item in self.architectures for name in item.matched_rpm_names)


async def fetch_installed_package_logs(
    package_nevr: NEVR,
    built_architectures: frozenset[str],
) -> InstalledLogSet:
    """Fetch all available architecture logs and report confirmed absences."""
    from ymir.common.config import load_rhel_config

    try:
        config = await load_rhel_config()
    except PermanentValidationError:
        raise
    except Exception as error:
        raise TransientInfrastructureError(
            f"Failed to load Brew repository configuration: {error}"
        ) from error
    repos_host = config.get("internal_repos_host")
    if not isinstance(repos_host, str) or not repos_host:
        raise PermanentValidationError("internal_repos_host is required to fetch Brew build logs")
    topurl = repos_host.rstrip("/") + "/brewroot"

    class LogAbsent(Exception):
        pass

    class LogFetchError(Exception):
        pass

    class LogDataError(Exception):
        pass

    async def fetch(client: httpx.AsyncClient, architecture: str) -> InstalledLog:
        url = (
            f"{topurl}/packages/{package_nevr.name}/{package_nevr.version}/"
            f"{package_nevr.release}/data/logs/{architecture}/installed_pkgs.log"
        )
        try:
            head = await client.head(url)
            if head.status_code in (404, 410):
                raise LogAbsent
            if head.status_code != 200:
                raise LogFetchError(f"HTTP {head.status_code} from {url}")
            response = await client.get(url)
            if response.status_code in (404, 410):
                raise LogAbsent
            if response.status_code != 200:
                raise LogFetchError(f"HTTP {response.status_code} from {url}")
            try:
                content = response.content
                if content[:2] == b"\x1f\x8b":
                    content = gzip.decompress(content)
                return InstalledLog(architecture, url, content.decode("utf-8"))
            except (gzip.BadGzipFile, UnicodeDecodeError, EOFError, OSError, zlib.error) as error:
                raise LogDataError(f"Invalid installed_pkgs.log content from {url}: {error}") from error
        except (LogAbsent, LogFetchError, LogDataError):
            raise
        except Exception as error:
            raise LogFetchError(f"Transport error fetching {url}: {error}") from error

    tasks: list[asyncio.Task] = []
    try:
        async with asyncio.timeout(30.0):
            async with httpx.AsyncClient(follow_redirects=True, timeout=10.0) as client:
                architectures = sorted(built_architectures)
                tasks = [asyncio.create_task(fetch(client, architecture)) for architecture in architectures]
                results = await asyncio.gather(*tasks, return_exceptions=True)
    except TimeoutError:
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        raise TransientInfrastructureError(
            f"Timeout fetching installed_pkgs.log for {to_brew_nvr(package_nevr)}"
        ) from None

    logs: list[InstalledLog] = []
    missing: set[str] = set()
    errors: list[str] = []
    data_errors: list[str] = []
    for architecture, result in zip(architectures, results, strict=True):
        if isinstance(result, LogAbsent):
            missing.add(architecture)
        elif isinstance(result, LogDataError):
            data_errors.append(str(result))
        elif isinstance(result, BaseException):
            errors.append(str(result))
        else:
            logs.append(result)
    if errors:
        raise TransientInfrastructureError(
            f"Infrastructure error fetching installed_pkgs.log for {to_brew_nvr(package_nevr)}: {errors}"
        )
    if data_errors:
        raise PermanentValidationError(
            f"Invalid installed_pkgs.log data for {to_brew_nvr(package_nevr)}: {data_errors}"
        )
    return InstalledLogSet(tuple(logs), frozenset(missing))


async def get_installable_rpm_names(build: BrewBuild) -> InstallableRpmSet:
    """Return distinct non-debug binary RPM names produced by a build."""
    if build.build_id is None:
        raise PermanentValidationError(f"Brew build {build.nevr} has no build ID")
    try:
        rpms = await asyncio.to_thread(
            koji.ClientSession(BREWHUB_URL, opts={"timeout": _BREW_LOOKUP_TIMEOUT_SECONDS}).listRPMs,
            buildID=build.build_id,
        )
    except (koji.GenericError, ConnectionError, OSError, TimeoutError) as error:
        raise TransientInfrastructureError(f"Failed to list RPMs for {build.nevr}: {error}") from error
    if not isinstance(rpms, list):
        raise PermanentValidationError(f"Invalid RPM list response for {build.nevr}")
    names: set[str] = set()
    for rpm in rpms:
        if not isinstance(rpm, dict):
            raise PermanentValidationError(f"Invalid RPM record for {build.nevr}: {rpm!r}")
        name = rpm.get("name")
        arch = rpm.get("arch")
        if not isinstance(name, str) or not name or not isinstance(arch, str) or not arch:
            raise PermanentValidationError(f"Invalid RPM record for {build.nevr}: {rpm!r}")
        if arch in ("src", "nosrc") or "-debuginfo" in name or name.endswith("-debugsource"):
            continue
        names.add(name)
    if not names:
        raise PermanentValidationError(f"Build {build.nevr} produced no installable binary RPMs")
    return InstallableRpmSet(frozenset(names))


def parse_installed_packages(content: str) -> tuple[NEVRA, ...]:
    """Parse valid installed RPM records from an installed_pkgs.log body."""
    records: list[NEVRA] = []
    for line in content.splitlines():
        fields = line.split()
        if not fields:
            continue
        if len(fields) not in (4, 5) or fields[-1] != "installed":
            raise PermanentValidationError(
                f"installed_pkgs.log contains a malformed installed RPM row: {line!r}"
            )
        try:
            records.append(NEVRA.from_string(fields[0]))
        except (SpecfileException, ValueError) as error:
            raise PermanentValidationError(
                f"installed_pkgs.log contains an invalid installed RPM record: {fields[0]!r}"
            ) from error
    if not records:
        raise PermanentValidationError("installed_pkgs.log contains no valid installed RPM records")
    return tuple(records)


async def resolve_source_nevr(binary_rpm: NEVRA, component: str) -> NEVR | None:
    """Resolve an installed binary RPM to its source-package NEVR."""

    def lookup() -> NEVR | None:
        session = koji.ClientSession(
            BREWHUB_URL,
            opts={"timeout": _BREW_LOOKUP_TIMEOUT_SECONDS},
        )
        records = session.getRPM(
            {
                "name": binary_rpm.name,
                "version": binary_rpm.version,
                "release": binary_rpm.release,
                "arch": binary_rpm.arch,
            },
            multi=True,
        )
        records = records or []
        if not isinstance(records, list):
            raise PermanentValidationError(f"Invalid Brew RPM response for {binary_rpm}: {type(records)}")
        for record in records:
            if not isinstance(record, dict):
                raise PermanentValidationError(f"Invalid Brew RPM record for {binary_rpm}: {record!r}")
            epoch = record.get("epoch", "<missing>")
            if isinstance(epoch, bool) or not isinstance(epoch, (int, type(None))):
                raise PermanentValidationError(f"Invalid epoch {epoch!r} in Brew RPM record for {binary_rpm}")
        matches = [record for record in records if int(record.get("epoch") or 0) == binary_rpm.epoch]
        if len(matches) != 1:
            raise PermanentValidationError(
                f"Brew returned {len(matches)} matching RPM records for {binary_rpm}"
            )
        build_id = matches[0].get("build_id")
        if not isinstance(build_id, int):
            raise PermanentValidationError(f"Brew RPM record for {binary_rpm} has no build ID")
        metadata = session.getBuild(build_id)
        if metadata is None:
            raise PermanentValidationError(f"Brew build {build_id} for {binary_rpm} was not found")
        if not isinstance(metadata, dict):
            raise PermanentValidationError(
                f"Invalid Brew build response for binary RPM {binary_rpm}: {type(metadata)}"
            )
        try:
            source_nevr = nevr_from_brew(metadata)
        except (KeyError, TypeError, ValueError) as error:
            raise PermanentValidationError(
                f"Invalid Brew source build metadata for binary RPM {binary_rpm}"
            ) from error
        if source_nevr.name != component:
            return None
        return source_nevr

    try:
        return await asyncio.to_thread(lookup)
    except PermanentValidationError:
        raise
    except (koji.GenericError, ConnectionError, OSError, TimeoutError) as error:
        raise TransientInfrastructureError(f"Failed to resolve binary RPM {binary_rpm}: {error}") from error


async def inspect_dependency_use(
    logs: InstalledLogSet,
    component: str,
    installable_rpms: InstallableRpmSet,
    required_nevr: NEVR | None = None,
) -> DependencyEvidence:
    """Resolve dependency RPMs with bounded discovery for renamed binaries."""
    parsed: dict[str, tuple[NEVRA, ...]] = {
        log.architecture: parse_installed_packages(log.content) for log in logs.logs
    }
    known_matches = {
        nevra for records in parsed.values() for nevra in records if nevra.name in installable_rpms.names
    }
    possible_renames = {
        nevra
        for records in parsed.values()
        for nevra in records
        if nevra not in known_matches
        if nevra.arch not in ("src", "nosrc")
        and "-debuginfo" not in nevra.name
        and not nevra.name.endswith("-debugsource")
    }
    semaphore = asyncio.Semaphore(8)

    async def resolve(nevra: NEVRA) -> NEVR | None:
        async with semaphore:
            return await resolve_source_nevr(nevra, component)

    resolved: dict[NEVRA, NEVR | None] = {}

    async def resolve_all(candidates: tuple[NEVRA, ...]) -> None:
        if not candidates:
            return
        results = await asyncio.gather(*(resolve(nevra) for nevra in candidates), return_exceptions=True)
        for nevra, result in zip(candidates, results, strict=True):
            if isinstance(result, BaseException):
                if isinstance(result, PermanentValidationError):
                    raise result
                if isinstance(result, TransientInfrastructureError):
                    raise result
                raise TransientInfrastructureError(f"Failed to resolve binary RPM {nevra}: {result}")
            resolved[nevra] = result

    ordered_known = tuple(sorted(known_matches, key=str))
    known_candidates = ordered_known[:_MAX_DEPENDENCY_RESOLUTION_RPMS]
    discovery_complete = len(ordered_known) <= _MAX_DEPENDENCY_RESOLUTION_RPMS
    try:
        async with asyncio.timeout(_DEPENDENCY_RESOLUTION_TIMEOUT_SECONDS):
            await resolve_all(known_candidates)
            known_source_nevrs = {nevr for nevr in resolved.values() if nevr is not None}
            discover_renamed_rpms = not known_source_nevrs or (
                required_nevr is not None and all(nevr < required_nevr for nevr in known_source_nevrs)
            )
            if discover_renamed_rpms and possible_renames:
                remaining_budget = max(
                    0,
                    _MAX_DEPENDENCY_RESOLUTION_RPMS - len(known_candidates),
                )
                ordered_candidates = tuple(sorted(possible_renames, key=str))
                if known_source_nevrs and len(ordered_candidates) > remaining_budget:
                    logger.info(
                        "Skipping renamed RPM discovery for %s: %d candidates exceed budget %d",
                        component,
                        len(ordered_candidates),
                        remaining_budget,
                    )
                    discovery_complete = False
                elif not known_source_nevrs and len(ordered_candidates) > remaining_budget:
                    logger.info(
                        "Skipping renamed RPM discovery for %s: no known dependency match and %d candidates "
                        "exceed budget %d; treating dependency as absent",
                        component,
                        len(ordered_candidates),
                        remaining_budget,
                    )
                    discovery_complete = False
                else:
                    discovery_complete = discovery_complete and len(ordered_candidates) <= remaining_budget
                    await resolve_all(ordered_candidates[:remaining_budget])
    except TimeoutError:
        raise TransientInfrastructureError(
            f"Timed out resolving installed dependency RPMs for {component}"
        ) from None

    evidence: list[ArchitectureDependencyEvidence] = []
    for architecture, records in parsed.items():
        matches = [
            record for record in records if record in known_matches or resolved.get(record) is not None
        ]
        source_nevrs = {resolved[record] for record in matches if resolved.get(record) is not None}
        unresolved = sorted(
            {record.name for record in matches if record in known_matches and resolved.get(record) is None}
        )
        names = tuple(sorted({record.name for record in matches}))
        evidence.append(
            ArchitectureDependencyEvidence(
                architecture=architecture,
                used_nevr=next(iter(source_nevrs)) if len(source_nevrs) == 1 and not unresolved else None,
                matched_rpm_names=names,
                unresolved_rpm_names=tuple(unresolved),
                conflicting_nevrs=tuple(sorted(source_nevrs)) if len(source_nevrs) > 1 else (),
            )
        )
    return DependencyEvidence(
        architectures=tuple(sorted(evidence, key=lambda item: item.architecture)),
        missing_architectures=logs.missing_architectures,
        installable_rpm_count=installable_rpms.count,
        discovery_complete=discovery_complete,
    )
