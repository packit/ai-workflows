"""
Shared version parsing utilities for RHEL version strings.

This module provides functions for parsing and comparing RHEL version
strings in various formats (e.g., rhel-9.8, rhel-9.7.z, rhel-9.0.0.z).

This module must stay importable without ``specfile`` installed: the API
image ships ``ymir/common`` with a minimal dependency set, and importing
``ymir.common`` (which loads this module) must not require it.
"""

from __future__ import annotations

import asyncio
import re
import subprocess
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from specfile.utils import NEVR

_DIST_TAG_RE = re.compile(r"\.el(\d+)(_\d+)?")


def compare_versions(version1: str, version2: str) -> int:
    """
    Compare two upstream package versions using rpmdev-vercmp.

    DEPRECATED: Use compare_versions_async() in async contexts to avoid blocking the event loop.

    Args:
        version1: First version string (e.g., "1.2.3", "2.4.1-rc1")
        version2: Second version string (e.g., "1.2.3", "1.2")

    Returns:
        -1 if version1 < version2
         0 if version1 == version2
         1 if version1 > version2

    Raises:
        RuntimeError: If rpmdev-vercmp command fails or times out
    """
    try:
        result = subprocess.run(  # noqa: S603
            ["rpmdev-vercmp", version1, version2],  # noqa: S607
            capture_output=True,
            text=True,
            check=False,
            timeout=5.0,  # 5 second timeout to prevent hanging
        )
        # rpmdev-vercmp returns:
        # exit code 0: versions are equal
        # exit code 11: first version is greater
        # exit code 12: second version is greater
        if result.returncode == 0:
            return 0
        if result.returncode == 11:
            return 1
        if result.returncode == 12:
            return -1
        raise RuntimeError(f"rpmdev-vercmp failed with exit code {result.returncode}: {result.stderr}")
    except subprocess.TimeoutExpired as e:
        raise RuntimeError(
            f"rpmdev-vercmp timed out after 5 seconds comparing {version1} and {version2}"
        ) from e
    except FileNotFoundError as e:
        raise RuntimeError("rpmdev-vercmp command not found. Install rpmdevtools package.") from e


async def compare_versions_async(version1: str, version2: str) -> int:
    """
    Compare two upstream package versions using rpmdev-vercmp (async version).

    This is the preferred version for async contexts as it doesn't block the event loop.

    Args:
        version1: First version string (e.g., "1.2.3", "2.4.1-rc1")
        version2: Second version string (e.g., "1.2.3", "1.2")

    Returns:
        -1 if version1 < version2
         0 if version1 == version2
         1 if version1 > version2

    Raises:
        RuntimeError: If rpmdev-vercmp command fails or times out
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            "rpmdev-vercmp",
            version1,
            version2,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=5.0)
        except TimeoutError as e:
            proc.kill()
            await proc.wait()
            raise RuntimeError(
                f"rpmdev-vercmp timed out after 5 seconds comparing {version1} and {version2}"
            ) from e

        # rpmdev-vercmp returns:
        # exit code 0: versions are equal
        # exit code 11: first version is greater
        # exit code 12: second version is greater
        if proc.returncode == 0:
            return 0
        if proc.returncode == 11:
            return 1
        if proc.returncode == 12:
            return -1
        raise RuntimeError(f"rpmdev-vercmp failed with exit code {proc.returncode}: {stderr.decode()}")
    except FileNotFoundError as e:
        raise RuntimeError("rpmdev-vercmp command not found. Install rpmdevtools package.") from e


def parse_rhel_version(version: str) -> tuple[str, str, bool] | None:
    """
    Parse RHEL version string into (major, minor, is_zstream).

    Handles formats:
      - rhel-9.8        -> ("9", "8", False)
      - rhel-9.7.z      -> ("9", "7", True)
      - rhel-9.0.0.z    -> ("9", "0", True)
      - rhel-8.8.0.z    -> ("8", "8", True)
      - rhel-8.10.z     -> ("8", "10", True)

    Args:
        version: Version string like 'rhel-9.8' or 'rhel-9.7.z'

    Returns:
        Tuple of (major_version, minor_version, is_zstream) or None if parsing fails
    """
    match = re.match(r"^rhel-(\d+)\.(\d+)(?:\.0)?(\.z)?$", version.lower())
    if not match:
        return None
    return match.group(1), match.group(2), match.group(3) is not None


def parse_zstream_branch_name(branch: str) -> tuple[str, str] | None:
    """
    Parse a Z-stream dist-git branch name into (major, minor).

    Handles formats:
      - rhel-9.7.0     -> ("9", "7")
      - rhel-10.1      -> ("10", "1")

    Args:
        branch: Branch name like 'rhel-9.7.0' or 'rhel-10.1'

    Returns:
        Tuple of (major_version, minor_version) or None if parsing fails
    """
    match = re.match(r"^rhel-(\d+)\.(\d+)(?:\.0)?$", branch.lower())
    if not match:
        return None
    return match.group(1), match.group(2)


def parse_branch_name(branch: str) -> tuple[str, str | None] | None:
    """
    Parse any dist-git branch name into (major, minor).

    Handles formats:
      - rhel-9.7.0     -> ("9", "7")
      - rhel-10.1      -> ("10", "1")
      - rhel-10-main   -> ("10", None)
      - c9s, c10s      -> ("9", None), ("10", None)
      - stream-nginx-1.26-rhel-9.9.0 -> ("9", "9")
      - stream-squid-4-rhel-8.10.0   -> ("8", "10")

    Args:
        branch: Branch name like 'rhel-9.7.0', 'c9s', or 'rhel-10-main'

    Returns:
        Tuple of (major_version, minor_version) or None if parsing fails.
        minor_version is None for CentOS Stream and RHEL main branches.
    """
    zstream = parse_zstream_branch_name(branch)
    if zstream:
        return zstream

    # Modular stream branches embed the RHEL version as a suffix:
    # stream-<module>-<stream>-rhel-<major>.<minor>[.0]
    modular = re.match(r"^stream-.+-rhel-(\d+)\.(\d+)(?:\.0)?$", branch.lower())
    if modular:
        return modular.group(1), modular.group(2)

    m = re.match(r"^(?:c(\d+)s|rhel-(\d+)-main)$", branch.lower())
    if not m:
        return None
    major = m.group(1) or m.group(2)
    return major, None


_MODULAR_BRANCH_RE = re.compile(r"^stream-(.+)-rhel-\d+\.\d+(?:\.0)?$", re.IGNORECASE)


def module_stream_matches_branch(module_stream: str, branch: str) -> bool:
    """Whether ``module:stream`` is the one encoded in a modular dist-git branch."""
    module, sep, stream = module_stream.partition(":")
    if not (sep and module and stream) or not (match := _MODULAR_BRANCH_RE.match(branch)):
        return False
    return match.group(1).lower() == f"{module}-{stream}".lower()


def parse_module_stream_from_branch(branch: str) -> str | None:
    """
    Best-effort guess of the ``module:stream`` encoded in a modular branch name.

    Branches are named ``stream-<module>-<stream>-rhel-<major>.<minor>[.0]``.
    Both module names and streams may contain hyphens, so the split is
    ambiguous; this assumes the stream is the last hyphen-separated segment:
      - stream-squid-4-rhel-8.10.0          -> "squid:4"
      - stream-go-toolset-rhel8-rhel-8.10.0 -> "go-toolset:rhel8"
      - stream-rust-toolset-rhel-next-rhel-8.10.0 -> "rust-toolset-rhel:next"
        (wrong: the real stream is "rust-toolset:rhel-next")

    Prefer an exact ``module:stream`` from another source when available.
    Returns None for non-modular branches.
    """
    match = _MODULAR_BRANCH_RE.match(branch)
    if not match:
        return None
    module, sep, stream = match.group(1).rpartition("-")
    if not (sep and module and stream):
        return None
    return f"{module}:{stream}"


def construct_internal_branch_name(major_version: str, minor_version: str) -> str:
    """Construct internal RHEL branch name (e.g. rhel-9.8.0 or rhel-10.3)."""
    branch = f"rhel-{major_version}.{minor_version}"
    if int(major_version) < 10:
        branch += ".0"
    return branch


def normalize_fix_version(fix_version: str, rhel_config: dict) -> str:
    """
    Normalize a stale Y-stream fixVersion to its Z-stream equivalent.

    After a Y-stream GA (e.g. 9.8 GA → 9.9 becomes Y-stream, 9.8.z
    becomes Z-stream), some Jira issues still carry the old Y-stream
    fixVersion (rhel-9.8). This function detects that and returns
    the Z-stream form (rhel-9.8.z).

    Returns the input unchanged if it's already Z-stream, is the
    current Y-stream, or can't be parsed.
    """
    parsed = parse_rhel_version(fix_version)
    if not parsed:
        return fix_version

    major, minor, is_zstream = parsed
    if is_zstream:
        return fix_version

    y_streams = rhel_config.get("current_y_streams", {})
    if y_streams.get(major, "").lower() == fix_version.lower():
        return fix_version

    return f"rhel-{major}.{minor}.z"


def get_inherited_dependency_fix_version(fix_version: str, rhel_config: dict) -> str | None:
    """Return the previous minor's Z-stream whose fixes this Y-stream inherits.

    A Y-stream dependency fix is often tracked only against the previous
    minor's Z-stream (e.g. rhel-9.9.z for rhel-9.10) and reaches the Y-stream
    through CentOS Stream. Returns None for Z-streams (including stale
    Y-stream fixVersions after GA), minor 0, and unparseable input.
    """
    parsed = parse_rhel_version(normalize_fix_version(fix_version, rhel_config))
    if not parsed:
        return None

    major, minor, is_zstream = parsed
    if is_zstream or int(minor) == 0:
        return None
    return f"rhel-{major}.{int(minor) - 1}.z"


def get_maintenance_majors(rhel_config: dict) -> set[str]:
    """Major versions with a Z-stream but no Y-stream (maintenance phase)."""
    current_z_streams = rhel_config.get("current_z_streams", {})
    current_y_streams = rhel_config.get("current_y_streams", {})
    return set(current_z_streams.keys()) - set(current_y_streams.keys())


async def get_maintenance_rhel_branch(branch: str) -> str | None:
    """Get internal maintenance phase RHEL branch corresponding to the given CentOS Stream branch, if any."""
    from ymir.common.base_utils import is_cs_branch
    from ymir.common.config import load_rhel_config

    if not is_cs_branch(branch):
        return None
    if not (parsed := parse_branch_name(branch)):
        return None
    major, _ = parsed

    config = await load_rhel_config()
    if major not in get_maintenance_majors(config):
        return None
    z_stream = config.get("current_z_streams", {}).get(major)
    if not z_stream or not (z_parsed := parse_rhel_version(z_stream)):
        return None
    z_major, z_minor, _ = z_parsed
    return construct_internal_branch_name(z_major, z_minor)


def nvr_to_cs_nvr(nvr: str) -> str | None:
    """Strip an optional ``_<minor>`` suffix from the first ``.el<major>`` tag.

    For example, ``.el9_8`` becomes ``.el9``. Returns ``None`` if the NVR
    has no matching dist tag; an existing ``.el9`` tag is returned unchanged.
    """
    match = _DIST_TAG_RE.search(nvr)
    if not match:
        return None
    return nvr[: match.start()] + f".el{match.group(1)}" + nvr[match.end() :]


def get_fix_version_variants(fix_version: str) -> list[str]:
    """
    Return both Y-stream and Z-stream forms for a given fixVersion.

    During GA transitions, the same release may appear as either
    rhel-X.Y or rhel-X.Y.z. Returns both so JQL queries can match either.

    Returns [fix_version] unchanged if parsing fails.
    """
    parsed = parse_rhel_version(fix_version)
    if not parsed:
        return [fix_version]

    major, minor, _is_zstream = parsed
    return [f"rhel-{major}.{minor}", f"rhel-{major}.{minor}.z"]


def nevr_matches_fix_version_stream(nevr: NEVR, fix_version: str) -> bool:
    """Return whether a build's dist tag belongs to the fix_version's release stream.

    Jira ``fixVersion`` queries intentionally match both the Y-stream (``rhel-9.8``)
    and Z-stream (``rhel-9.8.z``) forms of a release (see ``get_fix_version_variants``).

    For a **Z-stream** fix version (``rhel-9.8.z``) only builds whose dist tag carries
    the minor (``.el9_8``) match: a z-stream fix ships exclusively through the
    ``rhel-9.8.0`` maintenance branch, and a plain ``.el9`` (CentOS Stream / Y-stream)
    build cannot contain it. Accepting a higher-EVR cross-stream build could mask a
    missing z-stream build and skip a needed rebuild.

    For a **Y-stream** fix version (``rhel-9.8``) any build of the same major matches,
    with or without the minor in the dist tag: fixes developed in CentOS Stream produce
    ``.el9`` builds, while fixes that shipped as part of the 9.8 GA itself are built on
    the ``rhel-9.8.0`` branch and carry ``.el9_8``. Both legitimately back a Y-stream
    ticket, so neither may be discarded.

    The dist tag is read from the parsed ``NEVR.release`` so it cannot be confused with
    look-alike text elsewhere in the NVR. Returns True when the stream cannot be
    determined from either input, so callers do not drop builds they can't classify.
    """
    parsed = parse_rhel_version(fix_version)
    if not parsed:
        return True
    major, minor, is_zstream = parsed
    match = _DIST_TAG_RE.search(nevr.release)
    if not match:
        return True
    build_major, build_minor = match.group(1), match.group(2)  # build_minor is "_8" or None
    if build_major != major:
        return False
    if is_zstream:
        return build_minor == f"_{minor}"
    # Y-stream: accept both .elX (CentOS Stream) and .elX_Y (RHEL branch) builds.
    return True


async def is_older_zstream(
    version_or_branch: str,
    current_z_streams: dict[str, str] | None = None,
) -> bool:
    """
    Determine if a version string or branch name targets an older z-stream.

    An older z-stream is one whose minor version is less than the current
    z-stream minor version for the same RHEL major version.

    Accepts:
      - Fix version strings: rhel-9.6.z, rhel-9.7.z
      - Branch names: rhel-9.6.0, rhel-10.0

    Args:
        version_or_branch: Fix version string or dist-git branch name
        current_z_streams: Dict mapping major version to current z-stream
            (e.g., {"9": "rhel-9.7.z"}). If None, loaded from rhel-config.json.

    Returns:
        True if the version targets an older z-stream, False otherwise.
    """
    if current_z_streams is None:
        from ymir.common.config import load_rhel_config

        config = await load_rhel_config()
        current_z_streams = config.get("current_z_streams", {})

    # Try parsing as a z-stream version string first (rhel-9.7.z)
    parsed = parse_rhel_version(version_or_branch)
    if parsed:
        major, minor_str, is_zstream = parsed
        if not is_zstream:
            # Could be a y-stream version (rhel-9.8) or a branch name
            # that also matches the version regex (rhel-9.6.0).
            # Try branch name parsing as fallback.
            branch_parsed = parse_zstream_branch_name(version_or_branch)
            if not branch_parsed:
                # Genuine y-stream version, not an older z-stream
                return False
            major, minor_str = branch_parsed
    else:
        # Try parsing as a branch name (rhel-9.7.0)
        branch_parsed = parse_zstream_branch_name(version_or_branch)
        if not branch_parsed:
            return False
        major, minor_str = branch_parsed

    current_zstream = current_z_streams.get(major)
    if not current_zstream:
        return False

    current_parsed = parse_rhel_version(current_zstream)
    if not current_parsed:
        return False

    current_minor = int(current_parsed[1])
    target_minor = int(minor_str)
    return target_minor < current_minor


MODULAR_SUMMARY_PREFIX = r"^(?:\S+\s+)*([\w.+-]+):([^/\s]+)/"

# Matches the ``module:stream/package`` format used in Jira customfield_10669.
# Equivalent to the fetcher's ``MODULAR_COMPONENT_PATTERN``.
_MODULAR_COMPONENT_RE = re.compile(r".+:.+/.+")


def extract_downstream_package(raw: str | None) -> str | None:
    """Return the package name from Jira Downstream Component Name (customfield_10669).

    Modular issues store ``module:stream/package`` (e.g. ``postgresql:16/postgis``);
    non-modular issues store just the package name. ``is_modular`` and
    ``parse_module_stream`` match the summary against the package part only.
    """
    if not raw:
        return None
    return raw.rsplit("/", 1)[-1]


def is_modular(summary: str | None, component: str | None) -> bool:
    """Check whether a Jira summary has a module/stream prefix for the package.

    ``component`` must be the package segment after ``/``; missing input
    returns ``False``.
    """
    if not summary or not component:
        return False
    return bool(re.match(MODULAR_SUMMARY_PREFIX + re.escape(component) + r":", summary))


def detect_modular_issue(
    jira_summary: str | None,
    raw_downstream_component: str | None,
    downstream_component: str | None = None,
) -> bool:
    """Detect whether a Jira issue is modular.

    Checks two signals (either is sufficient):
    1. **Structural**: *raw_downstream_component* matches ``module:stream/package``
       (same regex the fetcher uses).
    2. **Summary**: the Jira summary contains a modular prefix matching the
       (extracted) *downstream_component*.

    Args:
        jira_summary: Jira issue summary text.
        raw_downstream_component: Original ``customfield_10669`` value
            (e.g. ``"postgresql:16/postgis"``).  Stored as
            ``triage_state["raw_downstream_component"]``.
        downstream_component: Extracted package name (e.g. ``"postgis"``).
            Falls back to ``extract_downstream_package(raw_downstream_component)``
            when ``None``.

    Returns:
        ``True`` when the issue is modular.
    """
    raw = raw_downstream_component or downstream_component
    if raw and _MODULAR_COMPONENT_RE.fullmatch(raw):
        return True
    package = extract_downstream_package(downstream_component or raw)
    return is_modular(jira_summary, package)


def parse_module_stream(summary: str | None, component: str | None) -> tuple[str, str] | None:
    """Extract module name and stream from a modular Jira summary.

    Requires the component segment after ``/`` to match *component*.
    E.g. summary ``"postgresql:16/postgis: …"`` + component ``"postgis"``
    → ``("postgresql", "16")``.

    Returns ``None`` when the summary is not modular or does not match.
    """
    if not summary or not component:
        return None
    m = re.match(MODULAR_SUMMARY_PREFIX + re.escape(component) + r":", summary)
    if not m:
        return None
    return m.group(1), m.group(2)
