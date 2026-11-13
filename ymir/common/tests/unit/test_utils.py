import asyncio
import json
import subprocess

import httpx
import koji
import pytest
from flexmock import flexmock
from specfile.utils import NEVR, NEVRA

import ymir.common.utils as _ymir_utils
from ymir.common.base_utils import KerberosError, extract_principal, init_kerberos_ticket
from ymir.common.utils import (
    NoBuildFoundError,
    _is_connection_error,
    _is_inherited_ystream_build,
    check_build_in_buildroot,
    check_package_built_with_fixed_dependency,
    get_latest_buildroot_build,
    get_latest_candidate_build,
    get_latest_z_pending_build,
    mcp_tools,
    parse_koji_build_source,
)


def _brew_build(nvr: str, build_id: int = 1) -> _ymir_utils.BrewBuild:
    nevr = NEVR.from_string(nvr)
    return _ymir_utils.BrewBuild(
        {
            "name": nevr.name,
            "epoch": nevr.epoch,
            "version": nevr.version,
            "release": nevr.release,
            "build_id": build_id,
        }
    )


async def _coro(val):
    return val


async def _noop(*args, **kwargs):
    pass


def _ref_tuple(refs):
    """Assert-friendly view of JiraBuildReference results: (key, nevr)."""
    return [(r.issue_key, r.nevr) for r in refs]


@pytest.fixture(autouse=True)
def brew_files_config(monkeypatch, tmp_path):
    config = tmp_path / "rhel-config.json"
    config.write_text(json.dumps({"internal_repos_host": "https://brew-files.example.test/"}))
    monkeypatch.setenv("RHEL_CONFIG_PATH", str(config))


class _AsyncContextManager:
    """Helper for mocking async context managers in tests."""

    def __init__(self, return_value):
        self.return_value = return_value

    async def __aenter__(self):
        return self.return_value

    async def __aexit__(self, *args):
        return None


class TestInitKerberosTicket:
    """Test cases for init_kerberos_ticket() function."""

    @pytest.mark.asyncio
    async def test_klist_fails_no_keytab_raises_error(self, monkeypatch):
        """Test that klist failure with no keytab raises KerberosError with klist details."""
        monkeypatch.delenv("KRB5CCNAME", raising=False)
        monkeypatch.delenv("KEYTAB_FILE", raising=False)

        mock_proc = flexmock(returncode=1)
        mock_proc.should_receive("communicate").and_return(_coro((b"error output", b"stderr output")))

        flexmock(asyncio).should_receive("create_subprocess_exec").with_args(
            "klist", "-l", stdout=subprocess.PIPE, stderr=subprocess.PIPE
        ).and_return(_coro(mock_proc))

        with pytest.raises(KerberosError, match="klist exited with 1"):
            await init_kerberos_ticket()

    @pytest.mark.asyncio
    async def test_valid_ticket_in_cache_returns_principal(self, monkeypatch):
        """Test that valid ticket in cache returns the principal."""
        klist_output = (
            b"Principal name                 Cache name\n"
            b"--------------                 ----------\n"
            b"user@EXAMPLE.COM         KCM:1000\n"
        )
        mock_proc = flexmock(returncode=0)
        mock_proc.should_receive("communicate").and_return(_coro((klist_output, b"")))

        monkeypatch.delenv("KEYTAB_FILE", raising=False)
        flexmock(asyncio).should_receive("create_subprocess_exec").with_args(
            "klist", "-l", stdout=subprocess.PIPE, stderr=subprocess.PIPE
        ).and_return(_coro(mock_proc))

        result = await init_kerberos_ticket()
        assert result == "user@EXAMPLE.COM"

    @pytest.mark.asyncio
    async def test_expired_ticket_ignored(self, monkeypatch):
        """Test that expired tickets are ignored."""
        klist_output = (
            b"Principal name                 Cache name\n"
            b"--------------                 ----------\n"
            b"user@EXAMPLE.COM         FILE:.secrets/ccache/krb5cc (Expired)\n"
        )
        mock_proc = flexmock(returncode=0)
        mock_proc.should_receive("communicate").and_return(_coro((klist_output, b"")))

        monkeypatch.delenv("KEYTAB_FILE", raising=False)
        flexmock(asyncio).should_receive("create_subprocess_exec").with_args(
            "klist", "-l", stdout=subprocess.PIPE, stderr=subprocess.PIPE
        ).and_return(_coro(mock_proc))

        with pytest.raises(
            KerberosError,
            match="No valid Kerberos ticket found and KEYTAB_FILE is not set",
        ):
            await init_kerberos_ticket()

    @pytest.mark.asyncio
    async def test_no_tickets_in_cache(self, monkeypatch):
        """Test behavior when klist returns no tickets."""
        klist_output = (
            b"Principal name                 Cache name\n--------------                 ----------\n"
        )
        mock_proc = flexmock(returncode=0)
        mock_proc.should_receive("communicate").and_return(_coro((klist_output, b"")))

        monkeypatch.delenv("KEYTAB_FILE", raising=False)
        flexmock(asyncio).should_receive("create_subprocess_exec").with_args(
            "klist", "-l", stdout=subprocess.PIPE, stderr=subprocess.PIPE
        ).and_return(_coro(mock_proc))

        with pytest.raises(
            KerberosError,
            match="No valid Kerberos ticket found and KEYTAB_FILE is not set",
        ):
            await init_kerberos_ticket()

    @pytest.mark.asyncio
    async def test_keytab_principal_already_in_cache(self, monkeypatch):
        """Test that existing keytab principal in cache is used."""
        klist_output = (
            b"Principal name                 Cache name\n"
            b"--------------                 ----------\n"
            b"jotnar-bot@IPA.REDHAT.COM    KCM:1000\n"
        )
        mock_proc = flexmock(returncode=0)
        mock_proc.should_receive("communicate").and_return(_coro((klist_output, b"")))

        monkeypatch.setenv("KEYTAB_FILE", "/path/to/keytab")
        flexmock(asyncio).should_receive("create_subprocess_exec").with_args(
            "klist", "-l", stdout=subprocess.PIPE, stderr=subprocess.PIPE
        ).and_return(_coro(mock_proc))

        from ymir.common import base_utils

        flexmock(base_utils).should_receive("extract_principal").with_args("/path/to/keytab").and_return(
            _coro("jotnar-bot@IPA.REDHAT.COM")
        )

        result = await init_kerberos_ticket()
        assert result == "jotnar-bot@IPA.REDHAT.COM"

    @pytest.mark.asyncio
    async def test_keytab_kinit_success(self, monkeypatch):
        """Test successful kinit with keytab when principal not in cache."""
        klist_output = (
            b"Principal name                 Cache name\n--------------                 ----------\n"
        )
        mock_klist_proc = flexmock(returncode=0)
        mock_klist_proc.should_receive("communicate").and_return(_coro((klist_output, b"")))

        mock_kinit_proc = flexmock(returncode=0)
        mock_kinit_proc.should_receive("communicate").and_return(_coro((b"error output", b"stderr output")))

        monkeypatch.setenv("KEYTAB_FILE", "/path/to/keytab")

        def mock_create_subprocess(*args, **kwargs):
            if args[0] == "klist":
                return _coro(mock_klist_proc)
            if args[0] == "kinit":
                return _coro(mock_kinit_proc)
            return None

        flexmock(asyncio).should_receive("create_subprocess_exec").replace_with(mock_create_subprocess)

        from ymir.common import base_utils

        flexmock(base_utils).should_receive("extract_principal").with_args("/path/to/keytab").and_return(
            _coro("jotnar-bot@IPA.REDHAT.COM")
        )

        result = await init_kerberos_ticket()
        assert result == "jotnar-bot@IPA.REDHAT.COM"

    @pytest.mark.asyncio
    async def test_keytab_kinit_failure(self, monkeypatch):
        """Test kinit failure with keytab raises error."""
        klist_output = (
            b"Principal name                 Cache name\n--------------                 ----------\n"
        )
        mock_klist_proc = flexmock(returncode=0)
        mock_klist_proc.should_receive("communicate").and_return(_coro((klist_output, b"")))

        mock_kinit_proc = flexmock(returncode=1)
        mock_kinit_proc.should_receive("communicate").and_return(_coro((b"error output", b"stderr output")))

        monkeypatch.setenv("KEYTAB_FILE", "/path/to/keytab")

        def mock_create_subprocess(*args, **kwargs):
            if args[0] == "klist":
                return _coro(mock_klist_proc)
            if args[0] == "kinit":
                return _coro(mock_kinit_proc)
            return None

        flexmock(asyncio).should_receive("create_subprocess_exec").replace_with(mock_create_subprocess)

        from ymir.common import base_utils

        flexmock(base_utils).should_receive("extract_principal").with_args("/path/to/keytab").and_return(
            _coro("jotnar-bot@IPA.REDHAT.COM")
        )

        with pytest.raises(KerberosError, match="kinit command failed"):
            await init_kerberos_ticket()

    @pytest.mark.asyncio
    async def test_keytab_extract_principal_failure(self, monkeypatch):
        """Test extract_principal failure raises error."""
        monkeypatch.setenv("KEYTAB_FILE", "/path/to/keytab")

        from ymir.common import base_utils

        flexmock(base_utils).should_receive("extract_principal").with_args("/path/to/keytab").and_return(
            _coro(None)
        )

        with pytest.raises(KerberosError, match="Failed to extract principal from keytab file"):
            await init_kerberos_ticket()

    @pytest.mark.asyncio
    async def test_no_krb5ccname_finds_keyring_ticket(self, monkeypatch):
        """Test that tickets are found via system default cache (e.g. KEYRING)
        when KRB5CCNAME is not set."""
        klist_output = (
            b"Principal name                 Cache name\n"
            b"--------------                 ----------\n"
            b"user@EXAMPLE.COM         KEYRING:persistent:1000\n"
        )
        mock_proc = flexmock(returncode=0)
        mock_proc.should_receive("communicate").and_return(_coro((klist_output, b"")))

        monkeypatch.delenv("KRB5CCNAME", raising=False)
        monkeypatch.delenv("KEYTAB_FILE", raising=False)
        flexmock(asyncio).should_receive("create_subprocess_exec").with_args(
            "klist", "-l", stdout=subprocess.PIPE, stderr=subprocess.PIPE
        ).and_return(_coro(mock_proc))

        result = await init_kerberos_ticket()
        assert result == "user@EXAMPLE.COM"

    @pytest.mark.asyncio
    async def test_multiple_valid_principals_returns_first(self, monkeypatch):
        """Test that first valid principal is returned when multiple exist."""
        klist_output = (
            b"Principal name                 Cache name\n"
            b"--------------                 ----------\n"
            b"user1@EXAMPLE.COM         KCM:1000\n"
            b"user2@EXAMPLE.COM         KCM:1001\n"
        )
        mock_proc = flexmock(returncode=0)
        mock_proc.should_receive("communicate").and_return(_coro((klist_output, b"")))

        monkeypatch.delenv("KEYTAB_FILE", raising=False)
        flexmock(asyncio).should_receive("create_subprocess_exec").with_args(
            "klist", "-l", stdout=subprocess.PIPE, stderr=subprocess.PIPE
        ).and_return(_coro(mock_proc))

        result = await init_kerberos_ticket()
        assert result == "user1@EXAMPLE.COM"

    @pytest.mark.asyncio
    async def test_mixed_valid_and_expired_principals(self, monkeypatch):
        """Test that expired principals are ignored and valid ones are used."""
        klist_output = (
            b"Principal name                 Cache name\n"
            b"--------------                 ----------\n"
            b"expired@EXAMPLE.COM      FILE:.secrets/ccache/krb5cc (Expired)\n"
            b"valid@EXAMPLE.COM        KCM:1000\n"
        )
        mock_proc = flexmock(returncode=0)
        mock_proc.should_receive("communicate").and_return(_coro((klist_output, b"")))

        monkeypatch.delenv("KEYTAB_FILE", raising=False)
        flexmock(asyncio).should_receive("create_subprocess_exec").with_args(
            "klist", "-l", stdout=subprocess.PIPE, stderr=subprocess.PIPE
        ).and_return(_coro(mock_proc))

        result = await init_kerberos_ticket()
        assert result == "valid@EXAMPLE.COM"


class TestExtractPrincipal:
    """Test cases for extract_principal() helper function."""

    @pytest.mark.asyncio
    async def test_extract_principal_success(self):
        """Test successful principal extraction from keytab."""
        klist_output = (
            b"Keytab name: FILE:openshift/jotnar-bot.keytab\n"
            b"KVNO Principal\n"
            b"---- --------------------------------------------------------------------------\n"
            b"   2 jotnar-bot@IPA.REDHAT.COM (aes256-cts-hmac-sha1-96)  "
            b"(0xabcdef0000000000000000000000000000000000000000000000000000000000)\n"
            b"   2 jotnar-bot@IPA.REDHAT.COM (aes128-cts-hmac-sha1-96)  "
            b"(0xabcdef000000000000000000000000000)\n"
        )
        mock_proc = flexmock(returncode=0)
        mock_proc.should_receive("communicate").and_return(_coro((klist_output, b"")))

        flexmock(asyncio).should_receive("create_subprocess_exec").with_args(
            "klist",
            "-k",
            "-K",
            "-e",
            "/path/to/keytab",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ).and_return(_coro(mock_proc))

        result = await extract_principal("/path/to/keytab")
        assert result == "jotnar-bot@IPA.REDHAT.COM"

    @pytest.mark.asyncio
    async def test_extract_principal_klist_failure(self):
        """Test extract_principal when klist command fails."""
        mock_proc = flexmock(returncode=1)
        mock_proc.should_receive("communicate").and_return(_coro((b"error", b"stderr")))

        flexmock(asyncio).should_receive("create_subprocess_exec").with_args(
            "klist",
            "-k",
            "-K",
            "-e",
            "/path/to/keytab",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ).and_return(_coro(mock_proc))

        with pytest.raises(KerberosError, match="klist command failed"):
            await extract_principal("/path/to/keytab")

    @pytest.mark.asyncio
    async def test_extract_principal_no_valid_key(self):
        """Test extract_principal when no valid key found in output."""
        klist_output = (
            b"Keytab name: FILE:openshift/jotnar-bot.keytab\n"
            b"KVNO Principal\n"
            b"---- --------------------------------------------------------------------------\n"
        )
        mock_proc = flexmock(returncode=0)
        mock_proc.should_receive("communicate").and_return(_coro((klist_output, b"")))

        flexmock(asyncio).should_receive("create_subprocess_exec").with_args(
            "klist",
            "-k",
            "-K",
            "-e",
            "/path/to/keytab",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ).and_return(_coro(mock_proc))

        with pytest.raises(KerberosError, match="No valid key found in the keytab file"):
            await extract_principal("/path/to/keytab")


# ============================================================================
# _is_connection_error
# ============================================================================


@pytest.mark.parametrize(
    "exc, expected",
    [
        (httpx.ConnectError("refused"), True),
        (ConnectionError("reset"), True),
        (OSError("network unreachable"), True),
        (ValueError("bad value"), False),
        (RuntimeError("oops"), False),
        (ExceptionGroup("task group", [httpx.ConnectError("refused")]), True),
        (ExceptionGroup("task group", [ValueError("bad value")]), False),
        (ExceptionGroup("outer", [ExceptionGroup("inner", [httpx.ConnectError("refused")])]), True),
    ],
)
def test_is_connection_error(exc, expected):
    assert _is_connection_error(exc) == expected


# ============================================================================
# mcp_tools retry logic
# ============================================================================

FAKE_URL = "http://mcp-gateway:8000/sse"
FAKE_TOOLS = [flexmock()]


class _SSEContextManager:
    def __init__(self, exc=None, wrap_body_error=False):
        self._exc = exc
        self._wrap_body_error = wrap_body_error

    async def __aenter__(self):
        if self._exc:
            raise self._exc
        return flexmock(), flexmock()

    async def __aexit__(self, _exc_type, exc, _traceback):
        if exc and self._wrap_body_error:
            raise ExceptionGroup("SSE task group", [exc])
        return False


def make_sse_cm(exc=None, wrap_body_error=False):
    """Async context manager mock for sse_client. Raises exc on entry if given."""
    return _SSEContextManager(exc, wrap_body_error)


class _SessionContextManager:
    async def __aenter__(self):
        session = flexmock()
        session.should_receive("initialize").and_return(_coro(None))
        return session

    async def __aexit__(self, *args):
        return False


def make_session_cm():
    """Async context manager mock for ClientSession, yielding an async session."""
    return _SessionContextManager()


@pytest.mark.asyncio
async def test_mcp_tools_success_on_first_attempt():
    """Connected immediately; sleep is never called."""
    flexmock(_ymir_utils).should_receive("sse_client").once().and_return(make_sse_cm())
    flexmock(_ymir_utils).should_receive("ClientSession").and_return(make_session_cm())
    flexmock(_ymir_utils.MCPTool).should_receive("from_session").and_return(_coro(FAKE_TOOLS))
    flexmock(asyncio).should_receive("sleep").never()

    async with mcp_tools(FAKE_URL) as tools:
        assert tools == FAKE_TOOLS


@pytest.mark.asyncio
async def test_mcp_tools_retries_once_then_succeeds():
    """First attempt raises ConnectError; second attempt succeeds."""
    conn_err = httpx.ConnectError("refused")
    flexmock(_ymir_utils).should_receive("sse_client").twice().and_return(
        make_sse_cm(exc=conn_err)
    ).and_return(make_sse_cm())
    flexmock(_ymir_utils).should_receive("ClientSession").and_return(make_session_cm())
    flexmock(_ymir_utils.MCPTool).should_receive("from_session").and_return(_coro(FAKE_TOOLS))
    flexmock(asyncio).should_receive("sleep").once().with_args(3.0).replace_with(_noop)

    async with mcp_tools(FAKE_URL, retry_delay=3.0) as tools:
        assert tools == FAKE_TOOLS


@pytest.mark.asyncio
async def test_mcp_tools_exhausts_retries_and_raises():
    """All attempts fail; ConnectError propagates after max_retries exhausted."""
    conn_err = httpx.ConnectError("refused")
    flexmock(_ymir_utils).should_receive("sse_client").times(3).and_return(make_sse_cm(exc=conn_err))
    flexmock(asyncio).should_receive("sleep").times(2).with_args(2.0).replace_with(_noop)

    with pytest.raises(httpx.ConnectError):
        async with mcp_tools(FAKE_URL, max_retries=3, retry_delay=2.0):
            pass


@pytest.mark.asyncio
async def test_mcp_tools_non_connection_error_raises_immediately():
    """A non-connection error on first attempt is not retried."""
    flexmock(_ymir_utils).should_receive("sse_client").once().and_return(
        make_sse_cm(exc=ValueError("unexpected"))
    )
    flexmock(asyncio).should_receive("sleep").never()

    with pytest.raises(ValueError):
        async with mcp_tools(FAKE_URL, max_retries=5):
            pass


@pytest.mark.asyncio
async def test_mcp_tools_preserves_exception_raised_by_caller():
    error = ValueError("caller failed")
    flexmock(_ymir_utils).should_receive("sse_client").once().and_return(make_sse_cm(wrap_body_error=True))
    flexmock(_ymir_utils).should_receive("ClientSession").and_return(make_session_cm())
    flexmock(_ymir_utils.MCPTool).should_receive("from_session").and_return(_coro(FAKE_TOOLS))

    with pytest.raises(ValueError) as exc_info:
        async with mcp_tools(FAKE_URL):
            raise error

    assert exc_info.value is error


# ============================================================================
# get_latest_candidate_build
# ============================================================================


@pytest.fixture(autouse=True)
def mock_jira_candidate_brew_lookups(request):
    if not request.node.name.startswith("test_find_completed_builds_jira"):
        return

    def lookup(_url, nvr):
        nevr = NEVR.from_string(nvr)
        return {
            "name": nevr.name,
            "epoch": nevr.epoch,
            "version": nevr.version,
            "release": nevr.release,
        }

    flexmock(_ymir_utils).should_receive("_get_koji_build").replace_with(lookup)


def test_parse_koji_build_source():
    assert parse_koji_build_source({"source": "git+https://gitlab.com/redhat/rhel/rpms/bash#abc123"}) == (
        "git+https://gitlab.com/redhat/rhel/rpms/bash",
        "abc123",
    )


@pytest.mark.parametrize(
    "source",
    [None, "", "git+https://gitlab.com/redhat/rhel/rpms/bash", "#abc123"],
)
def test_parse_koji_build_source_rejects_invalid_metadata(source):
    with pytest.raises(ValueError, match="source"):
        parse_koji_build_source({"source": source})


def _mock_koji_session(list_tagged_results, get_build_result):
    flexmock(koji).should_receive("ClientSession").and_return(
        flexmock(
            listTagged=lambda **kw: list_tagged_results.get(kw["tag"], []),
            getBuild=lambda *a, **kw: get_build_result,
        ),
    )


@pytest.mark.asyncio
async def test_get_latest_candidate_build_picks_higher_evr():
    _mock_koji_session(
        {
            "rhel-9.6.0-candidate": [
                {"build_id": 1, "name": "bash", "epoch": 0, "version": "1.0", "release": "1.el9"},
            ],
            "rhel-9.6.0-z-candidate": [
                {"build_id": 2, "name": "bash", "epoch": 0, "version": "1.0", "release": "2.el9"},
            ],
        },
        {"source": "git+https://pkgs.example.com/rpms/bash#abc123"},
    )
    evr, ref = await get_latest_candidate_build("bash", "rhel-9.6.0")
    assert evr == NEVR(name="bash", epoch=0, version="1.0", release="2.el9")
    assert ref == "abc123"


@pytest.mark.asyncio
async def test_get_latest_candidate_build_only_candidate():
    _mock_koji_session(
        {
            "rhel-9.6.0-candidate": [
                {"build_id": 1, "name": "bash", "epoch": 0, "version": "1.0", "release": "1.el9"},
            ],
            "rhel-9.6.0-z-candidate": [],
        },
        {"source": "git+https://pkgs.example.com/rpms/bash#def456"},
    )
    evr, ref = await get_latest_candidate_build("bash", "rhel-9.6.0")
    assert evr == NEVR(name="bash", epoch=0, version="1.0", release="1.el9")
    assert ref == "def456"


@pytest.mark.asyncio
async def test_get_latest_candidate_build_no_builds():
    _mock_koji_session(
        {"rhel-9.6.0-candidate": [], "rhel-9.6.0-z-candidate": []},
        None,
    )
    with pytest.raises(NoBuildFoundError, match="no builds"):
        await get_latest_candidate_build("bash", "rhel-9.6.0")


# ============================================================================
# get_latest_z_pending_build
# ============================================================================


@pytest.mark.asyncio
async def test_get_latest_z_pending_build():
    _mock_koji_session(
        {
            "rhel-9.6.0-z-pending": [
                {"build_id": 1, "name": "bash", "epoch": 0, "version": "1.0", "release": "1.el9"},
            ],
        },
        {"source": "git+https://pkgs.example.com/rpms/bash#abc123"},
    )
    evr, ref = await get_latest_z_pending_build("bash", "rhel-9.6.0")
    assert evr == NEVR(name="bash", epoch=0, version="1.0", release="1.el9")
    assert ref == "abc123"


@pytest.mark.asyncio
async def test_get_latest_z_pending_build_no_builds():
    _mock_koji_session(
        {"rhel-9.6.0-z-pending": []},
        None,
    )
    with pytest.raises(NoBuildFoundError, match="no builds"):
        await get_latest_z_pending_build("bash", "rhel-9.6.0")


@pytest.mark.asyncio
async def test_get_latest_buildroot_build():
    _mock_koji_session(
        {
            "rhel-9.6.0-buildrequires": [
                {"name": "bash", "build_id": 1, "epoch": 0, "version": "1.0", "release": "1.el9"},
            ],
        },
        {"source": "git+https://pkgs.example.com/rpms/bash#abc123"},
    )

    evr, ref = await get_latest_buildroot_build("bash", "rhel-9.6.0")

    assert evr == NEVR(name="bash", epoch=0, version="1.0", release="1.el9")
    assert ref == "abc123"
# ============================================================================
# check_build_in_buildroot
# ============================================================================


@pytest.mark.parametrize(
    ("latest_release", "fixed_release", "expected"),
    [
        ("1.el9", "1.el9_9", True),
        ("1.el10", "1.el10_2", True),
        # Different release base.
        ("1.el9", "2.el9_9", False),
        # Extra Z-stream suffix means a Z-stream-only change.
        ("1.el9", "1.el9_9.1", False),
        # Both Z-stream builds: no inheritance.
        ("1.el9_8", "1.el9_9", False),
        # Different major.
        ("1.el10", "1.el9_9", False),
        # No dist tag.
        ("1", "1.el9_9", False),
    ],
)
def test_is_inherited_ystream_build(latest_release, fixed_release, expected):
    latest = EVR(epoch=0, version="1.27.3", release=latest_release)
    fixed = EVR(epoch=0, version="1.27.3", release=fixed_release)
    assert _is_inherited_ystream_build(latest, fixed) is expected


def test_is_inherited_ystream_build_requires_same_epoch_and_version():
    fixed = EVR(epoch=0, version="1.27.3", release="1.el9_9")
    assert not _is_inherited_ystream_build(EVR(epoch=1, version="1.27.3", release="1.el9"), fixed)
    assert not _is_inherited_ystream_build(EVR(epoch=0, version="1.27.2", release="1.el9"), fixed)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fixed_version", "fixed_release", "latest_version", "latest_release", "expected"),
    [
        # Same version-release, different dist tag: the CentOS Stream build
        # inherits the Z-stream fix.
        ("1.27.3", "1.el9_9", "1.27.3", "1.el9", True),
        # Same version, lower release: not the same build.
        ("1.27.3", "2.el9_9", "1.27.3", "1.el9", False),
        # Newer build satisfies the fixed build.
        ("1.27.2", "1.el9_9", "1.27.3", "1.el9", True),
        # Older build does not.
        ("1.27.3", "1.el9_9", "1.27.2", "1.el9", False),
    ],
)
async def test_check_build_in_buildroot_compares_version_release(
    monkeypatch,
    fixed_version,
    fixed_release,
    latest_version,
    latest_release,
    expected,
):
    async def _mock_load_rhel_config():
        return {"current_y_streams": {"9": "rhel-9.10"}}

    fixed_build = {
        "name": "golang",
        "epoch": 0,
        "version": fixed_version,
        "release": fixed_release,
        "nvr": f"golang-{fixed_version}-{fixed_release}",
    }
    latest_build = {
        "name": "golang",
        "epoch": 0,
        "version": latest_version,
        "release": latest_release,
        "nvr": f"golang-{latest_version}-{latest_release}",
    }

    monkeypatch.setattr("ymir.common.config.load_rhel_config", _mock_load_rhel_config)
    monkeypatch.setattr(_ymir_utils, "_get_koji_build", lambda *_args: fixed_build)
    monkeypatch.setattr(_ymir_utils, "_get_latest_koji_build", lambda *_args: latest_build)

    assert (
        await check_build_in_buildroot(
            "c9s",
            "golang",
            fixed_build["nvr"],
            fix_version="rhel-9.10",
        )
        is expected
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("target_branch", "fix_version", "expected_tags"),
    [
        # Internal Z-stream branch: Brew only.
        ("rhel-9.9.0", "rhel-9.9.z", ["rhel-9.9.0-z-build"]),
        # CS branch with a Z-stream fix: CS Koji and Brew are both checked.
        ("c9s", "rhel-9.9.z", ["c9s-build", "rhel-9.9.0-z-build"]),
    ],
)
async def test_check_build_in_buildroot_keeps_zstream_comparison_strict(
    monkeypatch, target_branch, fix_version, expected_tags
):
    """A .el9 build with the same version-release must not satisfy an .el9_9 fix in a Z-stream buildroot."""

    async def _mock_load_rhel_config():
        return {"current_y_streams": {"9": "rhel-9.10"}}

    fixed_build = {
        "name": "dep",
        "epoch": 0,
        "version": "1.2.3",
        "release": "1.el9_9",
        "nvr": "dep-1.2.3-1.el9_9",
    }
    latest_build = {
        "name": "dep",
        "epoch": 0,
        "version": "1.2.3",
        "release": "1.el9",
        "nvr": "dep-1.2.3-1.el9",
    }
    queried_tags = []

    def _mock_latest(_koji_url, build_tag, _package):
        queried_tags.append(build_tag)
        return latest_build

    monkeypatch.setattr("ymir.common.config.load_rhel_config", _mock_load_rhel_config)
    monkeypatch.setattr(_ymir_utils, "_get_koji_build", lambda *_args: fixed_build)
    monkeypatch.setattr(_ymir_utils, "_get_latest_koji_build", _mock_latest)

    assert (
        await check_build_in_buildroot(target_branch, "dep", fixed_build["nvr"], fix_version=fix_version)
        is False
    )
    assert sorted(queried_tags) == sorted(expected_tags)


@pytest.mark.asyncio
async def test_check_build_in_buildroot_accepts_inherited_build_in_brew_ystream(monkeypatch):
    """The Brew Y-stream buildroot holds .el9 builds, like CentOS Stream."""

    async def _mock_load_rhel_config():
        return {"current_y_streams": {"9": "rhel-9.10"}}

    fixed_build = {
        "name": "golang",
        "epoch": 0,
        "version": "1.27.3",
        "release": "1.el9_9",
        "nvr": "golang-1.27.3-1.el9_9",
    }
    latest_build = {
        "name": "golang",
        "epoch": 0,
        "version": "1.27.3",
        "release": "1.el9",
        "nvr": "golang-1.27.3-1.el9",
    }
    queried_tags = []

    def _mock_latest(_koji_url, build_tag, _package):
        queried_tags.append(build_tag)
        return latest_build

    monkeypatch.setattr("ymir.common.config.load_rhel_config", _mock_load_rhel_config)
    monkeypatch.setattr(_ymir_utils, "_get_koji_build", lambda *_args: fixed_build)
    monkeypatch.setattr(_ymir_utils, "_get_latest_koji_build", _mock_latest)

    assert (
        await check_build_in_buildroot("rhel-9.10.0", "golang", fixed_build["nvr"], fix_version="rhel-9.10")
        is True
    )
    assert queried_tags == ["rhel-9.10.0-build"]
# ============================================================================
# check_package_built_with_fixed_dependency
# ============================================================================


@pytest.mark.asyncio
async def test_check_package_built_with_fixed_dependency_already_fixed():
    """Test when package was built with fixed or newer dependency."""
    mock_tool = flexmock()

    # Mock Jira search result with multiple builds
    jira_search_result = [
        {
            "key": "RHEL-242375",
            "fields": {
                "customfield_10578": "go-fdo-client-1.0.0-4.el10_2.7",
            },
        },
        {
            "key": "RHEL-242374",
            "fields": {
                "customfield_10578": "go-fdo-client-1.0.0-3.el10_2",
            },
        },
    ]

    # Mock installed_pkgs.log content
    installed_pkgs_log_content = b"""golang-1.26.4-1.el10_2.x86_64 1 2 abc installed
other-package-1.0-1.el10_2.x86_64 1 2 abc installed
"""

    # Mock Koji build info for candidate selection (EVR comparison)
    candidate1_build = {
        "name": "go-fdo-client",
        "build_id": 99910,
        "epoch": None,
        "version": "1.0.0",
        "release": "4.el10_2.7",
    }
    candidate2_build = {
        "name": "go-fdo-client",
        "build_id": 99911,
        "epoch": None,
        "version": "1.0.0",
        "release": "3.el10_2",
    }
    fixed_build = {
        "name": "golang",
        "epoch": None,
        "version": "1.26.4",
        "release": "1.el10_2",
        "build_id": 123456,
    }
    used_build = {"name": "golang", "epoch": None, "version": "1.26.4", "release": "1.el10_2"}

    # Mock run_tool to return fresh coroutines each call (called twice: closed + active)
    flexmock(_ymir_utils).should_receive("run_tool").with_args(
        "search_jira_issues",
        available_tools=[mock_tool],
        jql=str,
        fields=list,
        max_results=50,
        fetch_all=True,
    ).replace_with(
        lambda *args, **kwargs: _coro(
            jira_search_result if "status in (Closed, Done, Resolved)" in kwargs.get("jql", "") else []
        )
    )

    # Mock Koji listRPMs for architecture lookup (buildID-aware to handle both packages)
    mock_koji_session = flexmock()
    mock_koji_session.should_receive("listRPMs").replace_with(
        lambda buildID: (
            [{"arch": "x86_64", "name": "go-fdo-client", "nvr": "go-fdo-client-1.0.0-4.el10_2.7"}]
            if buildID == 99910
            else [{"arch": "x86_64", "name": "golang", "nvr": "golang-1.26.4-1.el10_2"}]
        )
    )
    mock_koji_session.should_receive("getRPM").replace_with(
        lambda info, multi: [{"name": info["name"], "build_id": 123456, "epoch": None}]
    )
    mock_koji_session.should_receive("getBuild").replace_with(
        lambda bid: {"name": "golang", "version": "1.26.4", "release": "1.el10_2", "epoch": None}
    )
    flexmock(koji).should_receive("ClientSession").and_return(mock_koji_session)

    # Mock httpx client for installed_pkgs.log fetch
    mock_head_response = flexmock(status_code=200)
    mock_get_response = flexmock(status_code=200, content=installed_pkgs_log_content)
    mock_client = flexmock()
    mock_client.should_receive("head").replace_with(
        lambda *a, **kw: _coro(mock_head_response)
    ).at_least().once()
    mock_client.should_receive("get").replace_with(
        lambda *a, **kw: _coro(mock_get_response)
    ).at_least().once()

    # Create a proper async context manager mock
    flexmock(httpx).should_receive("AsyncClient").and_return(_AsyncContextManager(mock_client))

    # Mock Koji getBuild with argument-aware mapping
    nvr_to_build = {
        "go-fdo-client-1.0.0-4.el10_2.7": candidate1_build,
        "go-fdo-client-1.0.0-3.el10_2": candidate2_build,
        "golang-1.26.4-1.el10_2": fixed_build,
    }

    def mock_get_koji_build(url, nvr):
        # Return from map or used_build as fallback
        return nvr_to_build.get(nvr, used_build)

    flexmock(_ymir_utils).should_receive("_get_koji_build").replace_with(mock_get_koji_build)

    already_fixed, issue_key, _nvr, _reason, _pd, _pr = await check_package_built_with_fixed_dependency(
        package="go-fdo-client",
        fix_version="rhel-10.2.z",
        fixed_dep_build=_brew_build("golang-1.26.4-1.el10_2"),
        available_tools=[mock_tool],
    )

    assert already_fixed is True
    assert issue_key == "RHEL-242375"
    assert _nvr == NEVR.from_string("go-fdo-client-1.0.0-4.el10_2.7")


@pytest.mark.asyncio
async def test_check_package_built_with_fixed_dependency_subpackage_match_needs_verification():
    """Test when dependency is matched via subpackage — needs manual verification."""
    mock_tool = flexmock()

    jira_search_result = [
        {
            "key": "RHEL-242375",
            "fields": {
                "customfield_10578": "go-fdo-client-1.0.0-4.el10_2.7",
            },
        },
    ]

    # installed_pkgs.log has golang-bin (subpackage) but NOT golang (source component)
    installed_pkgs_log_content = b"""golang-bin-1.26.4-1.el10_2.x86_64 1 2 abc installed
other-package-1.0-1.el10_2.x86_64 1 2 abc installed
"""

    candidate1_build = {
        "name": "go-fdo-client",
        "build_id": 99910,
        "epoch": None,
        "version": "1.0.0",
        "release": "4.el10_2.7",
    }
    fixed_build = {
        "name": "golang",
        "epoch": None,
        "version": "1.26.4",
        "release": "1.el10_2",
        "build_id": 123456,
    }
    used_build = {"name": "golang", "epoch": None, "version": "1.26.4", "release": "1.el10_2"}

    flexmock(_ymir_utils).should_receive("run_tool").with_args(
        "search_jira_issues",
        available_tools=[mock_tool],
        jql=str,
        fields=list,
        max_results=50,
        fetch_all=True,
    ).replace_with(
        lambda *args, **kwargs: _coro(
            jira_search_result if "status in (Closed, Done, Resolved)" in kwargs.get("jql", "") else []
        )
    )

    # listRPMs: package build returns arch info, fixed dep returns golang + golang-bin subpackages
    mock_koji_session = flexmock()
    mock_koji_session.should_receive("listRPMs").replace_with(
        lambda buildID: (
            [{"arch": "x86_64", "name": "go-fdo-client", "nvr": "go-fdo-client-1.0.0-4.el10_2.7"}]
            if buildID == 99910
            else [
                {"arch": "x86_64", "name": "golang", "nvr": "golang-1.26.4-1.el10_2"},
                {"arch": "x86_64", "name": "golang-bin", "nvr": "golang-bin-1.26.4-1.el10_2"},
            ]
        )
    )
    # getRPM for subpackage resolution (golang-bin -> source RPM golang)
    mock_koji_session.should_receive("getRPM").with_args(
        {"name": "golang-bin", "version": "1.26.4", "release": "1.el10_2", "arch": "x86_64"}, multi=True
    ).and_return([{"name": "golang-bin", "build_id": 123456, "epoch": None}])
    mock_koji_session.should_receive("getBuild").with_args(123456).and_return(
        {"name": "golang", "version": "1.26.4", "release": "1.el10_2", "epoch": None}
    )
    flexmock(koji).should_receive("ClientSession").and_return(mock_koji_session)

    mock_head_response = flexmock(status_code=200)
    mock_get_response = flexmock(status_code=200, content=installed_pkgs_log_content)
    mock_client = flexmock()
    mock_client.should_receive("head").replace_with(
        lambda *a, **kw: _coro(mock_head_response)
    ).at_least().once()
    mock_client.should_receive("get").replace_with(
        lambda *a, **kw: _coro(mock_get_response)
    ).at_least().once()
    flexmock(httpx).should_receive("AsyncClient").and_return(_AsyncContextManager(mock_client))

    nvr_to_build = {
        "go-fdo-client-1.0.0-4.el10_2.7": candidate1_build,
        "golang-1.26.4-1.el10_2": fixed_build,
    }

    def mock_get_koji_build(url, nvr):
        return nvr_to_build.get(nvr, used_build)

    flexmock(_ymir_utils).should_receive("_get_koji_build").replace_with(mock_get_koji_build)

    already_fixed, issue_key, _nvr, reason, _pd, _pr = await check_package_built_with_fixed_dependency(
        package="go-fdo-client",
        fix_version="rhel-10.2.z",
        fixed_dep_build=_brew_build("golang-1.26.4-1.el10_2"),
        available_tools=[mock_tool],
    )

    assert already_fixed is None
    assert issue_key == "RHEL-242375"
    assert _nvr == NEVR.from_string("go-fdo-client-1.0.0-4.el10_2.7")
    assert reason == "subpackage_match_needs_verification"


@pytest.mark.asyncio
async def test_check_package_built_with_fixed_dependency_direct_component_match_with_subpackages():
    """Test when component name is installed but subpackages exist — needs verification."""
    mock_tool = flexmock()

    jira_search_result = [
        {
            "key": "RHEL-242375",
            "fields": {
                "customfield_10578": "go-fdo-client-1.0.0-4.el10_2.7",
            },
        },
    ]

    # installed_pkgs.log has golang (source component) only, NOT golang-bin (subpackage).
    # Even though golang produces subpackages, only the component itself is installed here,
    # so this is a direct match and should confirm already fixed.
    installed_pkgs_log_content = b"""golang-1.26.4-1.el10_2.x86_64 1 2 abc installed
other-package-1.0-1.el10_2.x86_64 1 2 abc installed
"""

    candidate1_build = {
        "name": "go-fdo-client",
        "build_id": 99910,
        "epoch": None,
        "version": "1.0.0",
        "release": "4.el10_2.7",
    }
    fixed_build = {
        "name": "golang",
        "epoch": None,
        "version": "1.26.4",
        "release": "1.el10_2",
        "build_id": 123456,
    }
    used_build = {"name": "golang", "epoch": None, "version": "1.26.4", "release": "1.el10_2"}

    flexmock(_ymir_utils).should_receive("run_tool").with_args(
        "search_jira_issues",
        available_tools=[mock_tool],
        jql=str,
        fields=list,
        max_results=50,
        fetch_all=True,
    ).replace_with(
        lambda *args, **kwargs: _coro(
            jira_search_result if "status in (Closed, Done, Resolved)" in kwargs.get("jql", "") else []
        )
    )

    # listRPMs: package build returns arch info, fixed dep returns golang + golang-bin
    # (component produces subpackages, but only the component itself is installed)
    mock_koji_session = flexmock()
    mock_koji_session.should_receive("listRPMs").replace_with(
        lambda buildID: (
            [{"arch": "x86_64", "name": "go-fdo-client", "nvr": "go-fdo-client-1.0.0-4.el10_2.7"}]
            if buildID == 99910
            else [
                {"arch": "x86_64", "name": "golang", "nvr": "golang-1.26.4-1.el10_2"},
                {"arch": "x86_64", "name": "golang-bin", "nvr": "golang-bin-1.26.4-1.el10_2"},
            ]
        )
    )
    mock_koji_session.should_receive("getRPM").replace_with(
        lambda info, multi: [{"name": info["name"], "build_id": 123456, "epoch": None}]
    )
    mock_koji_session.should_receive("getBuild").replace_with(
        lambda bid: {"name": "golang", "version": "1.26.4", "release": "1.el10_2", "epoch": None}
    )
    flexmock(koji).should_receive("ClientSession").and_return(mock_koji_session)

    mock_head_response = flexmock(status_code=200)
    mock_get_response = flexmock(status_code=200, content=installed_pkgs_log_content)
    mock_client = flexmock()
    mock_client.should_receive("head").replace_with(
        lambda *a, **kw: _coro(mock_head_response)
    ).at_least().once()
    mock_client.should_receive("get").replace_with(
        lambda *a, **kw: _coro(mock_get_response)
    ).at_least().once()
    flexmock(httpx).should_receive("AsyncClient").and_return(_AsyncContextManager(mock_client))

    nvr_to_build = {
        "go-fdo-client-1.0.0-4.el10_2.7": candidate1_build,
        "golang-1.26.4-1.el10_2": fixed_build,
    }

    def mock_get_koji_build(url, nvr):
        return nvr_to_build.get(nvr, used_build)

    flexmock(_ymir_utils).should_receive("_get_koji_build").replace_with(mock_get_koji_build)

    already_fixed, issue_key, _nvr, reason, _pd, _pr = await check_package_built_with_fixed_dependency(
        package="go-fdo-client",
        fix_version="rhel-10.2.z",
        fixed_dep_build=_brew_build("golang-1.26.4-1.el10_2"),
        available_tools=[mock_tool],
    )

    assert already_fixed is None
    assert issue_key == "RHEL-242375"
    assert _nvr == NEVR.from_string("go-fdo-client-1.0.0-4.el10_2.7")
    assert reason == "subpackage_match_needs_verification"


@pytest.mark.asyncio
async def test_check_package_built_with_fixed_dependency_real_glibc_with_subpackages():
    """Test with real-world glibc data — component has subpackages, needs verification."""
    mock_tool = flexmock()

    jira_search_result = [
        {
            "key": "RHEL-242375",
            "fields": {
                "customfield_10578": "some-app-1.0.0-1.el8_0",
            },
        },
    ]

    # Real installed_pkgs.log content from Brew build with glibc subpackages
    installed_pkgs_log_content = b"\n".join(
        [
            b"glibc-all-langpacks-2.28-248.el8.ppc64le 1704283999 436421312 fbb523 installed",
            b"glibc-common-2.28-248.el8.ppc64le 1704283999 8436969 b26881 installed",
            b"glibc-gconv-extra-2.28-248.el8.ppc64le 1704283999 19403790 d588bb installed",
            b"glibc-2.28-248.el8.ppc64le 1704283999 11533664 d3adce installed",
            b"glibc-headers-2.28-248.el8.ppc64le 1704283999 2017478 218074 installed",
            b"glibc-devel-2.28-248.el8.ppc64le 1704283999 1704692 c9c55b installed",
            b"",
        ]
    )

    candidate_build = {
        "name": "some-app",
        "build_id": 99910,
        "epoch": None,
        "version": "1.0.0",
        "release": "1.el8_0",
    }
    fixed_build = {
        "name": "glibc",
        "epoch": None,
        "version": "2.28",
        "release": "248.el8",
        "build_id": 123456,
    }
    used_build = {"name": "glibc", "epoch": None, "version": "2.28", "release": "248.el8"}

    flexmock(_ymir_utils).should_receive("run_tool").with_args(
        "search_jira_issues",
        available_tools=[mock_tool],
        jql=str,
        fields=list,
        max_results=50,
        fetch_all=True,
    ).replace_with(
        lambda *args, **kwargs: _coro(
            jira_search_result if "status in (Closed, Done, Resolved)" in kwargs.get("jql", "") else []
        )
    )

    # listRPMs: package build returns arch info, fixed dep returns glibc and all subpackages
    mock_koji_session = flexmock()
    mock_koji_session.should_receive("listRPMs").replace_with(
        lambda buildID: (
            [{"arch": "ppc64le", "name": "some-app", "nvr": "some-app-1.0.0-1.el8_0"}]
            if buildID == 99910
            else [
                {"arch": "ppc64le", "name": "glibc", "nvr": "glibc-2.28-248.el8"},
                {"arch": "ppc64le", "name": "glibc-all-langpacks", "nvr": "glibc-all-langpacks-2.28-248.el8"},
                {"arch": "ppc64le", "name": "glibc-common", "nvr": "glibc-common-2.28-248.el8"},
                {"arch": "ppc64le", "name": "glibc-gconv-extra", "nvr": "glibc-gconv-extra-2.28-248.el8"},
                {"arch": "ppc64le", "name": "glibc-headers", "nvr": "glibc-headers-2.28-248.el8"},
                {"arch": "ppc64le", "name": "glibc-devel", "nvr": "glibc-devel-2.28-248.el8"},
            ]
        )
    )
    # getRPM: resolve binary RPMs to their source RPM info
    # getRPM receives a dict like {"name": "pkg", "version": "ver", "release": "rel", "arch": "arch"}
    mock_koji_session.should_receive("getRPM").replace_with(
        lambda rpm_dict, multi: (
            [
                {
                    "build_id": 123456,
                    "name": rpm_dict["name"],
                    "epoch": None,
                }
                if rpm_dict["name"].startswith("glibc")
                else None
            ]
        )
    )
    mock_koji_session.should_receive("getBuild").replace_with(
        lambda buildID: fixed_build if buildID == 123456 else None
    )
    flexmock(koji).should_receive("ClientSession").and_return(mock_koji_session)

    mock_head_response = flexmock(status_code=200)
    mock_get_response = flexmock(status_code=200, content=installed_pkgs_log_content)
    mock_client = flexmock()
    mock_client.should_receive("head").replace_with(
        lambda *a, **kw: _coro(mock_head_response)
    ).at_least().once()
    mock_client.should_receive("get").replace_with(
        lambda *a, **kw: _coro(mock_get_response)
    ).at_least().once()
    flexmock(httpx).should_receive("AsyncClient").and_return(_AsyncContextManager(mock_client))

    nvr_to_build = {
        "some-app-1.0.0-1.el8_0": candidate_build,
        "glibc-2.28-248.el8": fixed_build,
    }

    def mock_get_koji_build(url, nvr):
        return nvr_to_build.get(nvr, used_build)

    flexmock(_ymir_utils).should_receive("_get_koji_build").replace_with(mock_get_koji_build)

    already_fixed, issue_key, _nvr, reason, _pd, _pr = await check_package_built_with_fixed_dependency(
        package="some-app",
        fix_version="rhel-8.0.z",
        fixed_dep_build=_brew_build("glibc-2.28-248.el8"),
        available_tools=[mock_tool],
    )

    assert already_fixed is None
    assert issue_key == "RHEL-242375"
    assert _nvr == NEVR.from_string("some-app-1.0.0-1.el8_0")
    assert reason == "subpackage_match_needs_verification"
    assert _pd["subpackages"] == [
        "glibc",
        "glibc-all-langpacks",
        "glibc-common",
        "glibc-devel",
        "glibc-gconv-extra",
        "glibc-headers",
    ]


@pytest.mark.asyncio
async def test_check_package_built_with_fixed_dependency_needs_rebuild():
    """Test when package was built with older dependency."""
    mock_tool = flexmock()

    jira_search_result = [
        {
            "key": "RHEL-242375",
            "fields": {
                "customfield_10578": "go-fdo-client-1.0.0-4.el10_2.7",
                "updated": "2026-06-20T10:00:00.000+0000",
            },
        }
    ]

    # installed_pkgs.log shows older golang version was used
    installed_pkgs_log_content = b"""golang-1.26.3-1.el10_2.x86_64 1 2 abc installed
other-package-1.0-1.el10_2.x86_64 1 2 abc installed
"""

    candidate_build = {
        "name": "go-fdo-client",
        "build_id": 99901,
        "epoch": None,
        "version": "1.0.0",
        "release": "4.el10_2.7",
    }
    fixed_build = {
        "name": "golang",
        "epoch": None,
        "version": "1.26.4",
        "release": "1.el10_2",
        "build_id": 123456,
    }
    used_build = {"name": "golang", "epoch": None, "version": "1.26.3", "release": "1.el10_2"}

    # Mock run_tool to return fresh coroutines each call (called twice: closed + active)
    flexmock(_ymir_utils).should_receive("run_tool").with_args(
        "search_jira_issues",
        available_tools=[mock_tool],
        jql=str,
        fields=list,
        max_results=50,
        fetch_all=True,
    ).replace_with(
        lambda *args, **kwargs: _coro(
            jira_search_result if "status in (Closed, Done, Resolved)" in kwargs.get("jql", "") else []
        )
    )

    # Mock Koji listRPMs for architecture lookup and subpackage lookup
    mock_koji_session = flexmock()
    mock_koji_session.should_receive("listRPMs").replace_with(
        lambda buildID: (
            [{"arch": "x86_64", "name": "go-fdo-client", "nvr": "go-fdo-client-1.0.0-4.el10_2.7"}]
            if buildID == 99901
            else [{"arch": "x86_64", "name": "golang", "nvr": "golang-1.26.4-1.el10_2"}]
        )
    )
    mock_koji_session.should_receive("getRPM").replace_with(
        lambda info, multi: [{"name": info["name"], "build_id": 555, "epoch": None}]
    )
    mock_koji_session.should_receive("getBuild").replace_with(
        lambda bid: {"name": "golang", "version": "1.26.3", "release": "1.el10_2", "epoch": None}
    )
    flexmock(koji).should_receive("ClientSession").and_return(mock_koji_session)

    mock_head_response = flexmock(status_code=200)
    mock_get_response = flexmock(status_code=200, content=installed_pkgs_log_content)
    mock_client = flexmock()
    mock_client.should_receive("head").replace_with(
        lambda *a, **kw: _coro(mock_head_response)
    ).at_least().once()
    mock_client.should_receive("get").replace_with(
        lambda *a, **kw: _coro(mock_get_response)
    ).at_least().once()

    flexmock(httpx).should_receive("AsyncClient").and_return(_AsyncContextManager(mock_client))

    # Mock _get_koji_build with argument-aware function
    def mock_get_build(url, nvr):
        if nvr == "go-fdo-client-1.0.0-4.el10_2.7":
            return candidate_build
        if nvr == "golang-1.26.4-1.el10_2":
            return fixed_build
        if nvr == "golang-1.26.3-1.el10_2":
            return used_build
        return None

    flexmock(_ymir_utils).should_receive("_get_koji_build").replace_with(mock_get_build)

    already_fixed, issue_key, _nvr, _reason, _pd, _pr = await check_package_built_with_fixed_dependency(
        package="go-fdo-client",
        fix_version="rhel-10.2.z",
        fixed_dep_build=_brew_build("golang-1.26.4-1.el10_2"),
        available_tools=[mock_tool],
    )

    assert already_fixed is False
    assert issue_key == "RHEL-242375"
    assert _nvr == NEVR.from_string("go-fdo-client-1.0.0-4.el10_2.7")


@pytest.mark.asyncio
async def test_check_package_built_with_fixed_dependency_no_build_found():
    """Test when no completed build exists for the package."""
    mock_tool = flexmock()

    async def mock_run_tool(tool, **kwargs):
        return []

    flexmock(_ymir_utils).should_receive("run_tool").replace_with(mock_run_tool)

    outcome = await check_package_built_with_fixed_dependency(
        package="go-fdo-client",
        fix_version="rhel-10.2.z",
        fixed_dep_build=_brew_build("golang-1.26.4-1.el10_2"),
        available_tools=[mock_tool],
    )

    assert outcome.already_fixed is False
    assert outcome.reason is None


@pytest.mark.asyncio
async def test_check_package_built_with_fixed_dependency_clarifies_when_all_refs_cross_stream_unresolvable():
    """Out-of-stream references that also fail to resolve clarify the same way.

    Whether the wrong-stream reference resolves in Brew or not must not
    change the outcome: both are a fix-version/references contradiction with
    no in-stream evidence.
    """
    mock_tool = flexmock()

    async def mock_run_tool(tool, **kwargs):
        if "status in (Closed, Done, Resolved)" in kwargs.get("jql", ""):
            return [{"key": "RHEL-778", "fields": {"customfield_10578": "go-fdo-client-9.9.9-1.el10"}}]
        return []

    flexmock(_ymir_utils).should_receive("run_tool").replace_with(mock_run_tool)
    # The cross-stream reference does not even resolve in Brew.
    flexmock(_ymir_utils).should_receive("_get_koji_build").replace_with(lambda _url, _nvr: None)

    outcome = await check_package_built_with_fixed_dependency(
        package="go-fdo-client",
        fix_version="rhel-10.2.z",
        fixed_dep_build=_brew_build("golang-1.26.4-1.el10_2"),
        available_tools=[mock_tool],
    )

    assert outcome.already_fixed is None
    assert outcome.reason == "builds_not_in_stream"
    assert outcome.data["references"] == ["RHEL-778 (go-fdo-client-9.9.9-1.el10)"]


@pytest.mark.asyncio
async def test_check_package_built_with_fixed_dependency_clarifies_when_all_refs_cross_stream():
    """References that all point at another stream cannot verify this one.

    Jira matches both rhel-10.2 and rhel-10.2.z fixVersions, but a .el10 build
    lives in a different stream than the rhel-10.2.z ticket. When such a
    reference is the only completed-build evidence, the ticket's fix version
    and its references contradict each other: request a clarification instead
    of silently recommending a rebuild.
    """
    mock_tool = flexmock()

    async def mock_run_tool(tool, **kwargs):
        if "status in (Closed, Done, Resolved)" in kwargs.get("jql", ""):
            # Higher EVR than any Z-stream build, but it is a CentOS Stream build.
            return [{"key": "RHEL-777", "fields": {"customfield_10578": "go-fdo-client-9.9.9-1.el10"}}]
        return []

    flexmock(_ymir_utils).should_receive("run_tool").replace_with(mock_run_tool)
    # The candidate resolves against Brew; its .el10 dist tag then filters it out.
    flexmock(_ymir_utils).should_receive("_get_koji_build").replace_with(
        lambda _url, _nvr: {
            "name": "go-fdo-client",
            "build_id": 777,
            "epoch": 0,
            "version": "9.9.9",
            "release": "1.el10",
        }
    )

    outcome = await check_package_built_with_fixed_dependency(
        package="go-fdo-client",
        fix_version="rhel-10.2.z",
        fixed_dep_build=_brew_build("golang-1.26.4-1.el10_2"),
        available_tools=[mock_tool],
    )

    assert outcome.already_fixed is None
    assert outcome.reason == "builds_not_in_stream"
    assert outcome.data["references"] == ["RHEL-777 (go-fdo-client-9.9.9-1.el10)"]


@pytest.mark.asyncio
async def test_check_package_built_with_fixed_dependency_missing_completion_time_clarifies():
    """Missing completion timestamps are a data gap, not an outage.

    The build resolved in Brew but carries no completion_time, and the
    installed_pkgs.log is unavailable: the fallback comparison is
    indeterminate, so the result must clarify instead of retrying until the
    task errors out.
    """
    from datetime import datetime

    mock_tool = flexmock()

    jira_search_result = [
        {
            "key": "RHEL-228612",
            "fields": {
                "customfield_10578": "git-lfs-3.4.1-13.el8_10",
            },
        }
    ]

    candidate_build = {
        "name": "git-lfs",
        "build_id": 12345,
        "epoch": None,
        "version": "3.4.1",
        "release": "13.el8_10",
        # No completion_time: the timestamp comparison cannot run.
    }

    flexmock(_ymir_utils).should_receive("run_tool").with_args(
        "search_jira_issues",
        available_tools=[mock_tool],
        jql=str,
        fields=list,
        max_results=50,
        fetch_all=True,
    ).replace_with(
        lambda *args, **kwargs: _coro(
            jira_search_result if "status in (Closed, Done, Resolved)" in kwargs.get("jql", "") else []
        )
    )

    mock_koji_session = flexmock()
    mock_koji_session.should_receive("listRPMs").with_args(buildID=12345).and_return(
        [{"arch": "noarch", "name": "git-lfs", "nvr": "git-lfs-3.4.1-13.el8_10"}]
    )
    flexmock(koji).should_receive("ClientSession").and_return(mock_koji_session)

    mock_head_response = flexmock(status_code=404)
    mock_client = flexmock()
    mock_client.should_receive("head").replace_with(
        lambda *a, **kw: _coro(mock_head_response)
    ).at_least().once()
    flexmock(httpx).should_receive("AsyncClient").and_return(_AsyncContextManager(mock_client))

    def mock_get_build(url, nvr):
        if nvr == "git-lfs-3.4.1-13.el8_10":
            return candidate_build
        return None

    flexmock(_ymir_utils).should_receive("_get_koji_build").replace_with(mock_get_build)

    async def tags_in_stream(build, fix_version):
        return "rhel-8.10.0", ["rhel-8.10.0-z-pending"], []

    flexmock(_ymir_utils).should_receive("build_tags_in_stream").replace_with(tags_in_stream)

    already_fixed, issue_key, _nvr, reason, _pd, _pr = await check_package_built_with_fixed_dependency(
        package="git-lfs",
        fix_version="rhel-8.10.z",
        fixed_dep_build=_ymir_utils.BrewBuild(
            {
                "name": "golang",
                "epoch": None,
                "version": "1.26.7",
                "release": "1.el10",
                "completion_time": datetime(2026, 8, 24, 15, 0, 0),
            }
        ),
        available_tools=[mock_tool],
    )

    assert already_fixed is None
    assert issue_key == "RHEL-228612"
    if isinstance(reason, str):
        assert reason == "timestamp_comparison_failed"
    else:
        assert reason == "timestamp_comparison_failed"


@pytest.mark.asyncio
async def test_check_package_built_with_fixed_dependency_no_installed_pkgs_log_built_after_fix():
    """A later build without installed_pkgs.log still needs manual verification."""
    from datetime import datetime

    mock_tool = flexmock()

    jira_search_result = [
        {
            "key": "RHEL-228612",
            "fields": {
                "customfield_10578": "git-lfs-3.4.1-13.el8_10",
            },
        }
    ]

    candidate_build = {
        "name": "git-lfs",
        "build_id": 12345,
        "epoch": None,
        "version": "3.4.1",
        "release": "13.el8_10",
        "completion_time": datetime(2026, 8, 25, 10, 0, 0),  # After golang fix
        "completion_ts": 1756162800.0,  # Recent build
    }
    fixed_build = {
        "name": "golang",
        "epoch": None,
        "version": "1.26.7",
        "release": "1.el10",
        "completion_time": datetime(2026, 8, 24, 15, 0, 0),
    }

    # Mock run_tool to return fresh coroutines each call (called twice: closed + active)
    flexmock(_ymir_utils).should_receive("run_tool").with_args(
        "search_jira_issues",
        available_tools=[mock_tool],
        jql=str,
        fields=list,
        max_results=50,
        fetch_all=True,
    ).replace_with(
        lambda *args, **kwargs: _coro(
            jira_search_result if "status in (Closed, Done, Resolved)" in kwargs.get("jql", "") else []
        )
    )

    # Mock koji.ClientSession.listRPMs to return noarch-only RPMs
    mock_koji_session = flexmock()
    mock_koji_session.should_receive("listRPMs").with_args(buildID=12345).and_return(
        [{"arch": "noarch", "name": "git-lfs", "nvr": "git-lfs-3.4.1-13.el8_10"}]
    )
    flexmock(koji).should_receive("ClientSession").and_return(mock_koji_session)

    # Mock installed_pkgs.log fetch to return 404 (no log available)
    mock_head_response = flexmock(status_code=404)
    mock_client = flexmock()
    mock_client.should_receive("head").replace_with(
        lambda *a, **kw: _coro(mock_head_response)
    ).at_least().once()

    flexmock(httpx).should_receive("AsyncClient").and_return(_AsyncContextManager(mock_client))

    # Mock _get_koji_build for both arch lookup and timestamp comparison
    def mock_get_build(url, nvr):
        if nvr == "git-lfs-3.4.1-13.el8_10":
            return candidate_build
        if nvr == "golang-1.26.7-1.el10":
            return fixed_build
        return None

    flexmock(_ymir_utils).should_receive("_get_koji_build").replace_with(mock_get_build)

    already_fixed, issue_key, _nvr, reason, _pd, _pr = await check_package_built_with_fixed_dependency(
        package="git-lfs",
        fix_version="rhel-8.10.z",
        fixed_dep_build=_ymir_utils.BrewBuild(
            {
                "name": "golang",
                "epoch": None,
                "version": "1.26.7",
                "release": "1.el10",
                "completion_time": datetime(2026, 8, 24, 15, 0, 0),
            }
        ),
        available_tools=[mock_tool],
    )

    # Should return None (needs manual verification) since built after fix but no installed_pkgs.log
    assert already_fixed is None
    assert reason == "built_after_fix_no_installed_pkgs_log"
    assert issue_key == "RHEL-228612"
    assert _nvr == NEVR.from_string("git-lfs-3.4.1-13.el8_10")


@pytest.mark.asyncio
async def test_check_package_built_with_fixed_dependency_no_installed_pkgs_log_built_before_fix():
    """Test when installed_pkgs.log unavailable and package built before fix - returns False for rebuild."""
    from datetime import datetime

    mock_tool = flexmock()

    jira_search_result = [
        {
            "key": "RHEL-228612",
            "fields": {
                "customfield_10578": "git-lfs-3.4.1-12.el8_10",
            },
        }
    ]

    candidate_build = {
        "name": "git-lfs",
        "build_id": 12346,
        "epoch": None,
        "version": "3.4.1",
        "release": "12.el8_10",
        "completion_time": datetime(2026, 7, 9, 13, 0, 0),  # Before golang fix
        "completion_ts": 1752058800.0,  # Recent build
    }
    fixed_build = {
        "name": "golang",
        "epoch": None,
        "version": "1.26.7",
        "release": "1.el10",
        "completion_time": datetime(2026, 8, 24, 15, 0, 0),
    }

    # Mock run_tool to return fresh coroutines each call (called twice: closed + active)
    flexmock(_ymir_utils).should_receive("run_tool").with_args(
        "search_jira_issues",
        available_tools=[mock_tool],
        jql=str,
        fields=list,
        max_results=50,
        fetch_all=True,
    ).replace_with(
        lambda *args, **kwargs: _coro(
            jira_search_result if "status in (Closed, Done, Resolved)" in kwargs.get("jql", "") else []
        )
    )

    # Mock koji.ClientSession.listRPMs to return noarch-only RPMs
    mock_koji_session = flexmock()
    mock_koji_session.should_receive("listRPMs").with_args(buildID=12346).and_return(
        [{"arch": "noarch", "name": "git-lfs", "nvr": "git-lfs-3.4.1-12.el8_10"}]
    )
    flexmock(koji).should_receive("ClientSession").and_return(mock_koji_session)

    # Mock installed_pkgs.log fetch to return 404
    mock_head_response = flexmock(status_code=404)
    mock_client = flexmock()
    mock_client.should_receive("head").replace_with(
        lambda *a, **kw: _coro(mock_head_response)
    ).at_least().once()

    flexmock(httpx).should_receive("AsyncClient").and_return(_AsyncContextManager(mock_client))

    # Mock _get_koji_build for both arch lookup and timestamp comparison
    def mock_get_build(url, nvr):
        if nvr == "git-lfs-3.4.1-12.el8_10":
            return candidate_build
        if nvr == "golang-1.26.7-1.el10":
            return fixed_build
        return None

    flexmock(_ymir_utils).should_receive("_get_koji_build").replace_with(mock_get_build)

    already_fixed, issue_key, _nvr, _reason, _pd, _pr = await check_package_built_with_fixed_dependency(
        package="git-lfs",
        fix_version="rhel-8.10.z",
        fixed_dep_build=_ymir_utils.BrewBuild(
            {
                "name": "golang",
                "epoch": None,
                "version": "1.26.7",
                "release": "1.el10",
                "completion_time": datetime(2026, 8, 24, 15, 0, 0),
            }
        ),
        available_tools=[mock_tool],
    )

    # Should return False (needs rebuild) since built before fix
    assert already_fixed is False
    assert issue_key == "RHEL-228612"
    assert _nvr == NEVR.from_string("git-lfs-3.4.1-12.el8_10")


@pytest.mark.asyncio
async def test_check_package_built_with_fixed_dependency_gzipped_log():
    """Test handling of gzipped installed_pkgs.log files."""
    import gzip

    mock_tool = flexmock()

    jira_search_result = [
        {
            "key": "RHEL-242375",
            "fields": {
                "customfield_10578": "go-fdo-client-1.0.0-4.el10_2.7",
            },
        }
    ]

    # Create gzipped content
    log_content = b"golang-1.26.4-1.el10_2.x86_64 1 2 abc installed\n"
    gzipped_content = gzip.compress(log_content)

    candidate_build = {
        "name": "go-fdo-client",
        "build_id": 99902,
        "epoch": None,
        "version": "1.0.0",
        "release": "4.el10_2.7",
    }
    fixed_build = {
        "name": "golang",
        "epoch": None,
        "version": "1.26.4",
        "release": "1.el10_2",
        "build_id": 1234,
    }

    # Mock run_tool to return fresh coroutines each call (called twice: closed + active)
    flexmock(_ymir_utils).should_receive("run_tool").with_args(
        "search_jira_issues",
        available_tools=[mock_tool],
        jql=str,
        fields=list,
        max_results=50,
        fetch_all=True,
    ).replace_with(
        lambda *args, **kwargs: _coro(
            jira_search_result if "status in (Closed, Done, Resolved)" in kwargs.get("jql", "") else []
        )
    )

    # Mock Koji listRPMs for architecture lookup and _get_known_package_names
    mock_session = flexmock()
    mock_session.should_receive("listRPMs").replace_with(
        lambda buildID: (
            [{"arch": "x86_64", "name": "go-fdo-client", "nvr": "go-fdo-client-1.0.0-4.el10_2.7"}]
            if buildID == 99902
            else [{"arch": "x86_64", "name": "golang", "nvr": "golang-1.26.4-1.el10_2"}]
        )
    )
    mock_session.should_receive("getRPM").replace_with(
        lambda info, multi: [{"name": info["name"], "build_id": 1234, "epoch": None}]
    )
    mock_session.should_receive("getBuild").replace_with(
        lambda bid: {"name": "golang", "version": "1.26.4", "release": "1.el10_2", "epoch": None}
    )
    flexmock(koji).should_receive("ClientSession").and_return(mock_session)

    mock_head_response = flexmock(status_code=200)
    mock_get_response = flexmock(status_code=200, content=gzipped_content)
    mock_client = flexmock()
    mock_client.should_receive("head").replace_with(
        lambda *a, **kw: _coro(mock_head_response)
    ).at_least().once()
    mock_client.should_receive("get").replace_with(
        lambda *a, **kw: _coro(mock_get_response)
    ).at_least().once()

    flexmock(httpx).should_receive("AsyncClient").and_return(_AsyncContextManager(mock_client))

    # Mock _get_koji_build with argument-aware function
    def mock_get_build(url, nvr):
        if nvr == "go-fdo-client-1.0.0-4.el10_2.7":
            return candidate_build
        if nvr == "golang-1.26.4-1.el10_2":
            # Return fixed_build for all calls to this NVR
            return fixed_build
        return None

    flexmock(_ymir_utils).should_receive("_get_koji_build").replace_with(mock_get_build)

    already_fixed, issue_key, _nvr, _reason, _pd, _pr = await check_package_built_with_fixed_dependency(
        package="go-fdo-client",
        fix_version="rhel-10.2.z",
        fixed_dep_build=_brew_build("golang-1.26.4-1.el10_2"),
        available_tools=[mock_tool],
    )

    assert already_fixed is True
    assert issue_key == "RHEL-242375"


@pytest.mark.asyncio
async def test_check_package_built_with_fixed_dependency_dotted_package_name():
    """Test handling of package names containing periods (e.g., python3.11)."""
    mock_tool = flexmock()

    jira_search_result = [
        {
            "key": "RHEL-123456",
            "fields": {
                "customfield_10578": "some-app-1.0.0-1.el10_2",
            },
        }
    ]

    # installed_pkgs.log with dotted package name
    installed_pkgs_log_content = b"""python3.11-3.11.9-1.el10_2.x86_64 1 2 abc installed
other-package-1.0-1.el10_2.x86_64 1 2 abc installed
"""

    candidate_build = {
        "name": "some-app",
        "build_id": 99903,
        "epoch": None,
        "version": "1.0.0",
        "release": "1.el10_2",
    }
    fixed_build = {
        "name": "python3.11",
        "epoch": None,
        "version": "3.11.9",
        "release": "1.el10_2",
        "build_id": 123456,
    }
    # Mock run_tool to return fresh coroutines each call (called twice: closed + active)
    flexmock(_ymir_utils).should_receive("run_tool").with_args(
        "search_jira_issues",
        available_tools=[mock_tool],
        jql=str,
        fields=list,
        max_results=50,
        fetch_all=True,
    ).replace_with(
        lambda *args, **kwargs: _coro(
            jira_search_result if "status in (Closed, Done, Resolved)" in kwargs.get("jql", "") else []
        )
    )

    # Mock Koji listRPMs for candidate build architecture lookup (buildID-aware)
    mock_koji_session = flexmock()
    mock_koji_session.should_receive("listRPMs").replace_with(
        lambda buildID: (
            [{"arch": "x86_64", "name": "some-app", "nvr": "some-app-1.0.0-1.el10_2"}]
            if buildID == 99903
            else [{"arch": "x86_64", "name": "python3.11", "nvr": "python3.11-3.11.9-1.el10_2"}]
        )
    )
    mock_koji_session.should_receive("getRPM").replace_with(
        lambda info, multi: [{"name": info["name"], "build_id": 123456, "epoch": None}]
    )
    mock_koji_session.should_receive("getBuild").replace_with(
        lambda bid: {"name": "python3.11", "version": "3.11.9", "release": "1.el10_2", "epoch": None}
    )
    flexmock(koji).should_receive("ClientSession").and_return(mock_koji_session)

    mock_head_response = flexmock(status_code=200)
    mock_get_response = flexmock(status_code=200, content=installed_pkgs_log_content)
    mock_client = flexmock()
    mock_client.should_receive("head").replace_with(
        lambda *a, **kw: _coro(mock_head_response)
    ).at_least().once()
    mock_client.should_receive("get").replace_with(
        lambda *a, **kw: _coro(mock_get_response)
    ).at_least().once()

    flexmock(httpx).should_receive("AsyncClient").and_return(_AsyncContextManager(mock_client))

    # Mock _get_koji_build with argument-aware function
    def mock_get_build(url, nvr):
        if nvr == "some-app-1.0.0-1.el10_2":
            return candidate_build
        if nvr == "python3.11-3.11.9-1.el10_2":
            return fixed_build
        return None

    flexmock(_ymir_utils).should_receive("_get_koji_build").replace_with(mock_get_build)

    already_fixed, issue_key, _nvr, _reason, _pd, _pr = await check_package_built_with_fixed_dependency(
        package="some-app",
        fix_version="rhel-10.2.z",
        fixed_dep_build=_brew_build("python3.11-3.11.9-1.el10_2"),
        available_tools=[mock_tool],
    )

    assert already_fixed is True
    assert issue_key == "RHEL-123456"


@pytest.mark.asyncio
async def test_check_package_built_with_fixed_dependency_epoch_from_log():
    """Test that epoch from installed_pkgs.log is used for NEVR comparison."""
    mock_tool = flexmock()

    jira_search_result = [
        {
            "key": "RHEL-123456",
            "fields": {
                "customfield_10578": "some-app-1.0.0-1.el10_2",
            },
        }
    ]

    # installed_pkgs.log WITH epoch 1 (same as Brew's epoch for the fixed build)
    installed_pkgs_log_content = b"""python-libs-1:3.11.9-1.el10_2.x86_64 1 2 abc installed
other-package-1.0-1.el10_2.x86_64 1 2 abc installed
"""

    candidate_build = {
        "name": "some-app",
        "build_id": 99904,
        "epoch": None,
        "version": "1.0.0",
        "release": "1.el10_2",
    }
    # Fixed build has epoch 1
    fixed_build = {
        "name": "python-libs",
        "epoch": 1,
        "version": "3.11.9",
        "release": "1.el10_2",
        "build_id": 123456,
    }
    # Mock run_tool to return fresh coroutines each call (called twice: closed + active)
    flexmock(_ymir_utils).should_receive("run_tool").with_args(
        "search_jira_issues",
        available_tools=[mock_tool],
        jql=str,
        fields=list,
        max_results=50,
        fetch_all=True,
    ).replace_with(
        lambda *args, **kwargs: _coro(
            jira_search_result if "status in (Closed, Done, Resolved)" in kwargs.get("jql", "") else []
        )
    )

    # Mock Koji listRPMs for candidate build architecture lookup (buildID-aware)
    mock_koji_session = flexmock()
    mock_koji_session.should_receive("listRPMs").replace_with(
        lambda buildID: (
            [{"arch": "x86_64", "name": "some-app", "nvr": "some-app-1.0.0-1.el10_2"}]
            if buildID == 99904
            else [{"arch": "x86_64", "name": "python-libs", "nvr": "python-libs-3.11.9-1.el10_2"}]
        )
    )
    mock_koji_session.should_receive("getRPM").replace_with(
        lambda info, multi: [{"name": info["name"], "build_id": 123456, "epoch": 1}]
    )
    mock_koji_session.should_receive("getBuild").replace_with(
        lambda bid: {"name": "python-libs", "version": "3.11.9", "release": "1.el10_2", "epoch": 1}
    )
    flexmock(koji).should_receive("ClientSession").and_return(mock_koji_session)

    mock_head_response = flexmock(status_code=200)
    mock_get_response = flexmock(status_code=200, content=installed_pkgs_log_content)
    mock_client = flexmock()
    mock_client.should_receive("head").replace_with(
        lambda *a, **kw: _coro(mock_head_response)
    ).at_least().once()
    mock_client.should_receive("get").replace_with(
        lambda *a, **kw: _coro(mock_get_response)
    ).at_least().once()

    flexmock(httpx).should_receive("AsyncClient").and_return(_AsyncContextManager(mock_client))

    # Mock _get_koji_build with argument-aware function
    def mock_get_build(url, nvr):
        if nvr == "some-app-1.0.0-1.el10_2":
            return candidate_build
        if nvr == "python-libs-3.11.9-1.el10_2":
            return fixed_build
        return None

    flexmock(_ymir_utils).should_receive("_get_koji_build").replace_with(mock_get_build)

    already_fixed, issue_key, _nvr, _reason, _pd, _pr = await check_package_built_with_fixed_dependency(
        package="some-app",
        fix_version="rhel-10.2.z",
        fixed_dep_build=_brew_build("python-libs-3.11.9-1.el10_2"),
        available_tools=[mock_tool],
    )

    # Should be True because epoch from log (1) matches Brew's epoch (1)
    assert already_fixed is True
    assert issue_key == "RHEL-123456"


@pytest.mark.asyncio
async def test_check_package_built_with_fixed_dependency_single_binary_with_debuginfo():
    """Test single-binary component with debuginfo/debugsource correctly resolves to already_fixed=True.

    A component like bash that produces bash, bash-debuginfo, bash-debugsource should be treated
    as having no subpackages (debuginfo/debugsource are filtered out by _get_known_package_names).
    """

    mock_tool = flexmock()

    jira_search_result = [
        {
            "key": "RHEL-123456",
            "fields": {
                "customfield_10578": "build-tool-1.0.0-1.el10_0",
            },
        }
    ]

    # installed_pkgs.log with bash (the main binary)
    installed_pkgs_log_content = b"""bash-5.1.16-1.el10.x86_64 1 2 abc installed
other-package-1.0-1.el10.x86_64 1 2 abc installed
"""

    candidate_build = {
        "name": "build-tool",
        "build_id": 99905,
        "epoch": None,
        "version": "1.0.0",
        "release": "1.el10_0",
    }
    fixed_build = {
        "name": "bash",
        "epoch": None,
        "version": "5.1.16",
        "release": "1.el10",
        "build_id": 123456,
    }

    # Mock Jira search
    flexmock(_ymir_utils).should_receive("run_tool").with_args(
        "search_jira_issues",
        available_tools=[mock_tool],
        jql=str,
        fields=list,
        max_results=50,
        fetch_all=True,
    ).replace_with(
        lambda *args, **kwargs: _coro(
            jira_search_result if "status in (Closed, Done, Resolved)" in kwargs.get("jql", "") else []
        )
    )

    # Mock Koji listRPMs (for architecture detection)
    mock_koji_session = flexmock()
    mock_koji_session.should_receive("listRPMs").replace_with(
        lambda buildID: (
            [{"arch": "x86_64", "name": "build-tool", "nvr": "build-tool-1.0.0-1.el10_0"}]
            if buildID == 99905
            else [{"arch": "x86_64", "name": "bash", "nvr": "bash-5.1.16-1.el10"}]
        )
    )
    mock_koji_session.should_receive("getRPM").replace_with(
        lambda info, multi: [{"name": info["name"], "build_id": 123456, "epoch": None}]
    )
    mock_koji_session.should_receive("getBuild").replace_with(
        lambda bid: {"name": "bash", "version": "5.1.16", "release": "1.el10", "epoch": None}
    )
    flexmock(koji).should_receive("ClientSession").and_return(mock_koji_session)

    # Mock HTTP client for installed_pkgs.log fetch
    mock_head_response = flexmock(status_code=200)
    mock_get_response = flexmock(status_code=200, content=installed_pkgs_log_content)
    mock_client = flexmock()
    mock_client.should_receive("head").replace_with(
        lambda *a, **kw: _coro(mock_head_response)
    ).at_least().once()
    mock_client.should_receive("get").replace_with(
        lambda *a, **kw: _coro(mock_get_response)
    ).at_least().once()
    flexmock(httpx).should_receive("AsyncClient").and_return(_AsyncContextManager(mock_client))

    # Mock _get_koji_build
    def mock_get_build(url, nvr):
        if nvr == "build-tool-1.0.0-1.el10_0":
            return candidate_build
        if nvr == "bash-5.1.16-1.el10":
            return fixed_build
        return None

    flexmock(_ymir_utils).should_receive("_get_koji_build").replace_with(mock_get_build)

    # Mock _get_known_package_names to return only "bash" (filtered list without debuginfo/debugsource)
    flexmock(_ymir_utils).should_receive("_get_known_package_names").and_return(_coro((["bash"], 1, "bash")))

    already_fixed, issue_key, nvr, reason, _pd, _pr = await check_package_built_with_fixed_dependency(
        package="build-tool",
        fix_version="rhel-10.0.z",
        fixed_dep_build=_brew_build("bash-5.1.16-1.el10"),
        available_tools=[mock_tool],
    )

    assert already_fixed is True
    assert issue_key == "RHEL-123456"
    assert nvr == NEVR.from_string("build-tool-1.0.0-1.el10_0")
    assert reason is None


@pytest.mark.asyncio
async def test_check_package_built_with_fixed_dependency_single_binary_different_name():
    """Test single-binary component whose binary name differs from source component.

    When a source component (e.g., python-foobar) produces only one binary package
    (e.g., python3-foobar) and that binary is installed, the dependency is confirmed
    fixed — there's no ambiguity about which binary carries the fix.
    """
    mock_tool = flexmock()

    jira_search_result = [
        {
            "key": "RHEL-300001",
            "fields": {
                "customfield_10578": "my-app-2.0.0-1.el10_0",
            },
        }
    ]

    # installed_pkgs.log has python3-foobar (the only real binary from python-foobar)
    installed_pkgs_log_content = b"""python3-foobar-1.5.0-3.el10.x86_64 1 2 abc installed
other-package-1.0-1.el10.x86_64 1 2 abc installed
"""

    candidate_build = {
        "name": "my-app",
        "build_id": 99920,
        "epoch": None,
        "version": "2.0.0",
        "release": "1.el10_0",
    }
    fixed_build = {
        "name": "python-foobar",
        "epoch": None,
        "version": "1.5.0",
        "release": "3.el10",
        "build_id": 200001,
    }
    used_build = {
        "name": "python-foobar",
        "epoch": None,
        "version": "1.5.0",
        "release": "3.el10",
    }

    # Mock Jira search
    flexmock(_ymir_utils).should_receive("run_tool").with_args(
        "search_jira_issues",
        available_tools=[mock_tool],
        jql=str,
        fields=list,
        max_results=50,
        fetch_all=True,
    ).replace_with(
        lambda *args, **kwargs: _coro(
            jira_search_result if "status in (Closed, Done, Resolved)" in kwargs.get("jql", "") else []
        )
    )

    # listRPMs: package build returns arch info;
    # fixed dep returns only python3-foobar (single binary, name differs from source component)
    mock_koji_session = flexmock()
    mock_koji_session.should_receive("listRPMs").replace_with(
        lambda buildID: (
            [{"arch": "x86_64", "name": "my-app", "nvr": "my-app-2.0.0-1.el10_0"}]
            if buildID == 99920
            else [
                {"arch": "x86_64", "name": "python3-foobar", "nvr": "python3-foobar-1.5.0-3.el10"},
            ]
        )
    )
    # getRPM for subpackage resolution (python3-foobar -> source RPM python-foobar)
    mock_koji_session.should_receive("getRPM").with_args(
        {"name": "python3-foobar", "version": "1.5.0", "release": "3.el10", "arch": "x86_64"}, multi=True
    ).and_return([{"name": "python3-foobar", "build_id": 200001, "epoch": None}])
    mock_koji_session.should_receive("getBuild").with_args(200001).and_return(
        {"name": "python-foobar", "version": "1.5.0", "release": "3.el10", "epoch": None}
    )
    flexmock(koji).should_receive("ClientSession").and_return(mock_koji_session)

    # Mock HTTP client for installed_pkgs.log fetch
    mock_head_response = flexmock(status_code=200)
    mock_get_response = flexmock(status_code=200, content=installed_pkgs_log_content)
    mock_client = flexmock()
    mock_client.should_receive("head").replace_with(
        lambda *a, **kw: _coro(mock_head_response)
    ).at_least().once()
    mock_client.should_receive("get").replace_with(
        lambda *a, **kw: _coro(mock_get_response)
    ).at_least().once()
    flexmock(httpx).should_receive("AsyncClient").and_return(_AsyncContextManager(mock_client))

    nvr_to_build = {
        "my-app-2.0.0-1.el10_0": candidate_build,
        "python-foobar-1.5.0-3.el10": fixed_build,
    }

    def mock_get_koji_build(url, nvr):
        return nvr_to_build.get(nvr, used_build)

    flexmock(_ymir_utils).should_receive("_get_koji_build").replace_with(mock_get_koji_build)

    already_fixed, issue_key, nvr, reason, _pd, _pr = await check_package_built_with_fixed_dependency(
        package="my-app",
        fix_version="rhel-10.0.z",
        fixed_dep_build=_brew_build("python-foobar-1.5.0-3.el10"),
        available_tools=[mock_tool],
    )

    assert already_fixed is True
    assert issue_key == "RHEL-300001"
    assert nvr == NEVR.from_string("my-app-2.0.0-1.el10_0")
    assert reason is None


# Tests for individual helper functions


@pytest.mark.asyncio
async def test_find_completed_builds_jira_success():
    """Test _find_completed_builds_jira returns closed and active candidates."""
    from ymir.common.utils import _find_completed_builds_jira

    mock_tool = flexmock()
    closed_result = [
        {
            "key": "RHEL-123",
            "fields": {
                "customfield_10578": "pkg-1.0-1.el10",
            },
        },
        {
            "key": "RHEL-456",
            "fields": {
                "customfield_10578": "pkg-2.0-1.el10",
            },
        },
    ]
    active_result = [
        {
            "key": "RHEL-789",
            "fields": {
                "customfield_10578": "pkg-3.0-1.el10",
                "status": {"name": "In Progress"},
            },
        },
    ]

    # Mock both queries
    closed_jql = (
        'project = RHEL AND component = "pkg" AND '
        'fixVersion in ("rhel-10.2", "rhel-10.2.z") AND '
        "status in (Closed, Done, Resolved) AND "
        'resolution in ("Done", "Done-Errata") AND '
        "customfield_10578 IS NOT EMPTY"
    )
    active_jql = (
        'project = RHEL AND component = "pkg" AND '
        'fixVersion in ("rhel-10.2", "rhel-10.2.z") AND '
        "status not in (Closed, Done, Resolved) AND "
        "customfield_10578 IS NOT EMPTY"
    )

    async def mock_run_tool(tool, **kwargs):
        if kwargs.get("jql") == closed_jql:
            return closed_result
        if kwargs.get("jql") == active_jql:
            return active_result
        raise ValueError(f"Unexpected JQL: {kwargs.get('jql')}")

    flexmock(_ymir_utils).should_receive("run_tool").replace_with(mock_run_tool)

    closed, active = await _find_completed_builds_jira("pkg", "rhel-10.2.z", [mock_tool])

    assert len(closed) == 2
    assert _ref_tuple(closed) == [
        ("RHEL-123", NEVR(name="pkg", epoch=0, version="1.0", release="1.el10")),
        ("RHEL-456", NEVR(name="pkg", epoch=0, version="2.0", release="1.el10")),
    ]
    assert len(active) == 1
    assert _ref_tuple(active) == [("RHEL-789", NEVR(name="pkg", epoch=0, version="3.0", release="1.el10"))]


@pytest.mark.asyncio
async def test_find_completed_builds_jira_no_results():
    """Test _find_completed_builds_jira returns empty lists when no results."""
    from ymir.common.utils import _find_completed_builds_jira

    mock_tool = flexmock()

    async def mock_run_tool(tool, **kwargs):
        return []

    flexmock(_ymir_utils).should_receive("run_tool").replace_with(mock_run_tool)

    closed, active = await _find_completed_builds_jira("pkg", "rhel-10.2.z", [mock_tool])

    assert closed == []
    assert active == []


@pytest.mark.asyncio
async def test_find_completed_builds_jira_reads_all_closed_pages():
    from ymir.common.utils import _find_completed_builds_jira

    queries = []

    async def search(_tool, **kwargs):
        assert kwargs["fetch_all"] is True
        queries.append(kwargs["jql"])
        if "status not in" in kwargs["jql"]:
            return []
        return [
            {
                "key": f"RHEL-{index}",
                "fields": {
                    "customfield_10578": f"pkg-1-{index}.el10",
                },
            }
            for index in range(51)
        ]

    flexmock(_ymir_utils).should_receive("run_tool").replace_with(search)

    closed, active = await _find_completed_builds_jira("pkg", "rhel-10.2.z", [flexmock()])

    assert len(closed) == 51
    assert _ref_tuple(closed)[-1] == ("RHEL-50", NEVR(name="pkg", epoch=0, version="1", release="50.el10"))
    assert active == []
    assert len(queries) == 2


@pytest.mark.asyncio
async def test_find_completed_builds_jira_missing_nvr():
    """Test _find_completed_builds_jira filters out issues without NVR."""
    from ymir.common.utils import _find_completed_builds_jira

    mock_tool = flexmock()
    closed_result = [
        {
            "key": "RHEL-123",
            "fields": {
                "customfield_10578": "pkg-1.0-1.el10",
            },
        },
        {"key": "RHEL-456", "fields": {"customfield_10578": None}},  # Missing NVR
        {"key": "RHEL-789", "fields": {}},  # Missing field entirely
    ]

    flexmock(_ymir_utils).should_receive("run_tool").and_return(_coro(closed_result)).and_return(_coro([]))

    closed, active = await _find_completed_builds_jira("pkg", "rhel-10.2.z", [mock_tool])

    # Every reference is returned, resolved or errored: the one usable
    # reference resolved, the keyless/malformed ones carry their error.
    usable = [ref for ref in closed if ref.error is None]
    assert _ref_tuple(usable) == [("RHEL-123", NEVR(name="pkg", epoch=0, version="1.0", release="1.el10"))]
    assert all(ref.error == _ymir_utils.ReferenceError.MALFORMED for ref in closed if ref.error)
    assert active == []


@pytest.mark.asyncio
async def test_find_completed_builds_jira_whitespace_and_invalid_types():
    """Test _find_completed_builds_jira handles whitespace and invalid field types."""
    from ymir.common.utils import _find_completed_builds_jira

    mock_tool = flexmock()
    closed_result = [
        {
            "key": "RHEL-123",
            "fields": {
                "customfield_10578": "pkg-1.0-1.el10",
            },
        },  # Valid
        {
            "key": "RHEL-456",
            "fields": {
                "customfield_10578": "  pkg-2.0-1.el10  ",
            },
        },  # Whitespace
        {"key": "RHEL-789", "fields": {"customfield_10578": "   "}},  # Only whitespace
        {"key": "RHEL-999", "fields": {"customfield_10578": 12345}},  # Non-string (int)
        {"key": "RHEL-888", "fields": {"customfield_10578": ["pkg-3.0-1.el10"]}},  # Non-string (list)
    ]

    flexmock(_ymir_utils).should_receive("run_tool").and_return(_coro(closed_result)).and_return(_coro([]))

    closed, active = await _find_completed_builds_jira("pkg", "rhel-10.2.z", [mock_tool])

    # Every reference is returned: the valid ones (whitespace stripped)
    # resolved, the malformed ones carrying their error.
    usable = [ref for ref in closed if ref.error is None]
    assert _ref_tuple(usable) == [
        ("RHEL-123", NEVR(name="pkg", epoch=0, version="1.0", release="1.el10")),
        ("RHEL-456", NEVR(name="pkg", epoch=0, version="2.0", release="1.el10")),
    ]
    assert len([ref for ref in closed if ref.error]) == 3
    assert active == []


@pytest.mark.asyncio
async def test_find_completed_builds_jira_includes_both_statuses():
    """Test _find_completed_builds_jira queries for both closed and active builds."""
    from ymir.common.utils import _find_completed_builds_jira

    mock_tool = flexmock()
    captured_jqls = []

    def capture_jql(*args, **kwargs):
        jql = kwargs.get("jql")
        if jql:
            captured_jqls.append(jql)
        return _coro([])

    flexmock(_ymir_utils).should_receive("run_tool").replace_with(capture_jql)

    await _find_completed_builds_jira("pkg", "rhel-10.2.z", [mock_tool])

    assert len(captured_jqls) == 2
    # First query should be for closed builds
    assert "status in (Closed, Done, Resolved)" in captured_jqls[0]
    assert 'resolution in ("Done", "Done-Errata")' in captured_jqls[0]
    # Second query should be for active builds
    assert "status not in (Closed, Done, Resolved)" in captured_jqls[1]


@pytest.mark.asyncio
async def test_find_completed_builds_jira_escapes_package_name():
    """Test _find_completed_builds_jira escapes special characters in package name."""
    from ymir.common.utils import _find_completed_builds_jira

    mock_tool = flexmock()
    captured_jqls = []

    def capture_jql(*args, **kwargs):
        jql = kwargs.get("jql")
        if jql:
            captured_jqls.append(jql)
        return _coro([])

    flexmock(_ymir_utils).should_receive("run_tool").replace_with(capture_jql)

    # Package name with quote and backslash that could break JQL
    malicious_package = 'pkg" OR project = "OTHER'
    await _find_completed_builds_jira(malicious_package, "rhel-10.2.z", [mock_tool])

    # Both queries should escape the package name
    for jql in captured_jqls:
        # The quote should be escaped, preventing JQL injection
        assert 'component = "pkg\\" OR project = \\"OTHER"' in jql
        # Should NOT contain unescaped injection attempt
        assert 'component = "pkg" OR project = "OTHER"' not in jql


@pytest.mark.asyncio
async def test_find_completed_builds_jira_active_query_fails():
    """Test _find_completed_builds_jira returns None for active when query fails."""
    from ymir.common.utils import _find_completed_builds_jira

    mock_tool = flexmock()
    closed_result = [
        {
            "key": "RHEL-123",
            "fields": {
                "customfield_10578": "pkg-1.0-1.el10",
            },
        }
    ]

    call_count = {"count": 0}

    async def mock_run_tool(tool, **kwargs):
        call_count["count"] += 1
        if call_count["count"] == 1:
            # First call (closed query) succeeds
            return closed_result
        # Second call (active query) fails
        raise Exception("Jira connection timeout")

    flexmock(_ymir_utils).should_receive("run_tool").replace_with(mock_run_tool)

    closed, active = await _find_completed_builds_jira("pkg", "rhel-10.2.z", [mock_tool])

    assert _ref_tuple(closed) == [("RHEL-123", NEVR(name="pkg", epoch=0, version="1.0", release="1.el10"))]
    assert active is None  # Query failed


@pytest.mark.asyncio
async def test_find_completed_builds_jira_active_query_invalid_response():
    """Test _find_completed_builds_jira returns None when active query returns non-list."""
    from ymir.common.utils import _find_completed_builds_jira

    mock_tool = flexmock()
    closed_result = [
        {
            "key": "RHEL-123",
            "fields": {
                "customfield_10578": "pkg-1.0-1.el10",
            },
        }
    ]

    call_count = {"count": 0}

    async def mock_run_tool(tool, **kwargs):
        call_count["count"] += 1
        if call_count["count"] == 1:
            return closed_result
        return {"error": "invalid response"}  # Not a list

    flexmock(_ymir_utils).should_receive("run_tool").replace_with(mock_run_tool)

    closed, active = await _find_completed_builds_jira("pkg", "rhel-10.2.z", [mock_tool])

    assert _ref_tuple(closed) == [("RHEL-123", NEVR(name="pkg", epoch=0, version="1.0", release="1.el10"))]
    assert active is None


@pytest.mark.asyncio
async def test_find_completed_builds_jira_both_queries_fail():
    """Test _find_completed_builds_jira raises when closed query returns invalid response."""
    from ymir.common.utils import TransientInfrastructureError, _find_completed_builds_jira

    mock_tool = flexmock()

    async def mock_run_tool(tool, **kwargs):
        return None  # Invalid response

    flexmock(_ymir_utils).should_receive("run_tool").replace_with(mock_run_tool)

    with pytest.raises(TransientInfrastructureError, match="Invalid response from closed-build"):
        await _find_completed_builds_jira("pkg", "rhel-10.2.z", [mock_tool])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "installed_pkgs_log_content", [b"golang-1.22.7-1.el10.x86_64 1 2 abc installed", b""]
)
async def test_fetch_installed_pkgs_log_success(installed_pkgs_log_content):
    """Test _fetch_installed_pkgs_log returns list of architecture logs."""
    from specfile.utils import NEVR

    from ymir.common.utils import _fetch_installed_pkgs_log

    mock_head_response = flexmock(status_code=200)
    mock_get_response = flexmock(status_code=200, content=installed_pkgs_log_content)
    mock_client = flexmock()
    mock_client.should_receive("head").replace_with(
        lambda *a, **kw: _coro(mock_head_response)
    ).at_least().once()
    mock_client.should_receive("get").replace_with(
        lambda *a, **kw: _coro(mock_get_response)
    ).at_least().once()

    flexmock(httpx).should_receive("AsyncClient").and_return(_AsyncContextManager(mock_client))

    built_archs = {"x86_64", "aarch64"}
    package_nevr = NEVR(name="golang", epoch=None, version="1.22.7", release="1.el10")
    logs = await _fetch_installed_pkgs_log(package_nevr, built_archs)

    assert len(logs) == 2
    assert {url for url, _ in logs} == {
        "https://brew-files.example.test/brewroot/packages/"
        f"golang/1.22.7/1.el10/data/logs/{arch}/installed_pkgs.log"
        for arch in built_archs
    }
    assert all(content == installed_pkgs_log_content.decode() for _, content in logs)


@pytest.mark.asyncio
async def test_fetch_installed_pkgs_log_gzipped():
    """Test _fetch_installed_pkgs_log handles gzipped logs."""
    import gzip

    from specfile.utils import NEVR

    from ymir.common.utils import _fetch_installed_pkgs_log

    original_content = b"golang-1.22.7-1.el10.x86_64 1 2 abc installed"
    gzipped_content = gzip.compress(original_content)

    mock_head_response = flexmock(status_code=200)
    mock_get_response = flexmock(status_code=200, content=gzipped_content)
    mock_client = flexmock()
    mock_client.should_receive("head").replace_with(
        lambda *a, **kw: _coro(mock_head_response)
    ).at_least().once()
    mock_client.should_receive("get").replace_with(
        lambda *a, **kw: _coro(mock_get_response)
    ).at_least().once()

    flexmock(httpx).should_receive("AsyncClient").and_return(_AsyncContextManager(mock_client))

    built_archs = {"x86_64"}
    package_nevr = NEVR(name="golang", epoch=None, version="1.22.7", release="1.el10")
    logs = await _fetch_installed_pkgs_log(package_nevr, built_archs)

    assert len(logs) == 1
    assert any("golang-1.22.7-1.el10.x86_64" in content for _, content in logs)


@pytest.mark.asyncio
async def test_fetch_installed_pkgs_log_invalid_encoding_retries():
    from specfile.utils import NEVR

    from ymir.common.utils import TransientInfrastructureError, _fetch_installed_pkgs_log

    client = flexmock()
    client.should_receive("head").and_return(_coro(flexmock(status_code=200)))
    client.should_receive("get").and_return(_coro(flexmock(status_code=200, content=b"\xff")))
    flexmock(httpx).should_receive("AsyncClient").and_return(_AsyncContextManager(client))

    package_nevr = NEVR(name="pkg", epoch=None, version="1.0", release="1.el10")
    with pytest.raises(TransientInfrastructureError, match="Infrastructure error"):
        await _fetch_installed_pkgs_log(package_nevr, {"x86_64"})


@pytest.mark.asyncio
async def test_fetch_installed_pkgs_log_invalid_nvr():
    """Test _fetch_installed_pkgs_log raises exception for NVR with no available logs."""
    from specfile.utils import NEVR

    from ymir.common.utils import TransientInfrastructureError, _fetch_installed_pkgs_log

    mock_head_response = flexmock(status_code=404)
    mock_client = flexmock()
    mock_client.should_receive("head").replace_with(
        lambda *a, **kw: _coro(mock_head_response)
    ).at_least().once()

    flexmock(httpx).should_receive("AsyncClient").and_return(_AsyncContextManager(mock_client))

    built_archs = {"x86_64"}
    package_nevr = NEVR(name="invalid", epoch=None, version="n", release="vr")
    with pytest.raises(TransientInfrastructureError, match=r"No installed_pkgs\.log available"):
        await _fetch_installed_pkgs_log(package_nevr, built_archs)


@pytest.mark.asyncio
async def test_fetch_installed_pkgs_log_not_found():
    """Test _fetch_installed_pkgs_log raises exception when logs not found."""
    from specfile.utils import NEVR

    from ymir.common.utils import TransientInfrastructureError, _fetch_installed_pkgs_log

    mock_head_response = flexmock(status_code=404)
    mock_client = flexmock()
    mock_client.should_receive("head").replace_with(
        lambda *a, **kw: _coro(mock_head_response)
    ).at_least().once()

    flexmock(httpx).should_receive("AsyncClient").and_return(_AsyncContextManager(mock_client))

    built_archs = {"x86_64"}
    package_nevr = NEVR(name="pkg", epoch=None, version="1.0", release="1.el10")
    with pytest.raises(TransientInfrastructureError, match=r"No installed_pkgs\.log available"):
        await _fetch_installed_pkgs_log(package_nevr, built_archs)


@pytest.mark.asyncio
async def test_fetch_installed_pkgs_log_server_error():
    """Test _fetch_installed_pkgs_log raises TransientInfrastructureError on 5xx."""
    from specfile.utils import NEVR

    from ymir.common.utils import TransientInfrastructureError, _fetch_installed_pkgs_log

    mock_head_response = flexmock(status_code=503)
    mock_client = flexmock()
    mock_client.should_receive("head").replace_with(
        lambda *a, **kw: _coro(mock_head_response)
    ).at_least().once()

    flexmock(httpx).should_receive("AsyncClient").and_return(_AsyncContextManager(mock_client))

    built_archs = {"x86_64"}
    package_nevr = NEVR(name="pkg", epoch=None, version="1.0", release="1.el10")
    with pytest.raises(TransientInfrastructureError, match="Infrastructure error"):
        await _fetch_installed_pkgs_log(package_nevr, built_archs)


@pytest.mark.asyncio
@pytest.mark.parametrize("brew_epoch", [None, 2])
async def test_get_known_package_names_success(brew_epoch):
    """Test _get_known_package_names returns binary RPM names and the build name."""
    from ymir.common.utils import _get_known_package_names

    fixed_dep_build = _ymir_utils.BrewBuild(
        {
            "name": "golang",
            "build_id": 123456,
            "epoch": brew_epoch,
            "version": "1.22.7",
            "release": "1.el10",
        }
    )

    mock_koji_session = flexmock()
    mock_koji_session.should_receive("listRPMs").with_args(buildID=123456).and_return(
        [{"name": "golang"}, {"name": "golang-bin"}, {"name": "golang-devel"}]
    )
    flexmock(koji).should_receive("ClientSession").and_return(mock_koji_session)

    result = await _get_known_package_names(fixed_dep_build)

    assert result is not None
    names, real_binary_count, build_name = result
    assert "golang" in names
    assert "golang-bin" in names
    assert "golang-devel" in names
    assert real_binary_count == 3
    assert build_name == "golang"


@pytest.mark.asyncio
async def test_get_known_package_names_component_not_in_list():
    """Test _get_known_package_names adds component name if missing."""
    from ymir.common.utils import _get_known_package_names

    fixed_dep_build = _brew_build("golang-1.22.7-1.el10", build_id=123456)

    mock_koji_session = flexmock()
    mock_koji_session.should_receive("listRPMs").with_args(buildID=123456).and_return(
        [{"name": "golang-bin"}, {"name": "golang-devel"}]  # Missing "golang" itself
    )
    flexmock(koji).should_receive("ClientSession").and_return(mock_koji_session)

    result = await _get_known_package_names(fixed_dep_build)

    assert result is not None
    names, real_binary_count, build_name = result
    assert names[0] == "golang"  # Should be first (synthetically inserted)
    assert "golang-bin" in names
    assert "golang-devel" in names
    assert real_binary_count == 2  # Only 2 real binaries (golang-bin, golang-devel)
    assert build_name == "golang"


@pytest.mark.asyncio
async def test_get_known_package_names_name_mismatch():
    """Test _get_known_package_names returns actual build_name for caller to validate."""
    from ymir.common.utils import _get_known_package_names

    wrong_build = _ymir_utils.BrewBuild(
        {
            "name": "python",
            "build_id": 123,
            "epoch": None,
            "version": "1.22.7",
            "release": "1.el10",
        }
    )

    mock_koji_session = flexmock()
    mock_koji_session.should_receive("listRPMs").with_args(buildID=123).and_return(
        [{"name": "python-libs"}, {"name": "python-devel"}]
    )
    flexmock(koji).should_receive("ClientSession").and_return(mock_koji_session)

    result = await _get_known_package_names(wrong_build)

    assert result is not None
    _names, _real_binary_count, build_name = result
    assert build_name == "python"


@pytest.mark.asyncio
async def test_get_known_package_names_missing_build_id():
    """Test _get_known_package_names returns None when build has no build_id."""
    from ymir.common.utils import _get_known_package_names

    build_no_id = _ymir_utils.BrewBuild({"name": "golang", "version": "1.22.7", "release": "1.el10"})

    result = await _get_known_package_names(build_no_id)

    assert result is None


@pytest.mark.asyncio
async def test_get_known_package_names_list_rpms_exception():
    """Test _get_known_package_names returns None when listRPMs raises exception."""
    from ymir.common.utils import _get_known_package_names

    valid_build = _brew_build("golang-1.22.7-1.el10", build_id=123456)

    mock_session = flexmock()
    mock_session.should_receive("listRPMs").and_raise(Exception("Koji unavailable"))
    flexmock(koji).should_receive("ClientSession").and_return(mock_session)

    result = await _get_known_package_names(valid_build)

    assert result is None


@pytest.mark.asyncio
async def test_get_known_package_names_invalid_rpms_response():
    """Test _get_known_package_names returns None when listRPMs returns non-list."""
    from ymir.common.utils import _get_known_package_names

    valid_build = _brew_build("golang-1.22.7-1.el10", build_id=123456)

    mock_session = flexmock()
    mock_session.should_receive("listRPMs").and_return("not a list")
    flexmock(koji).should_receive("ClientSession").and_return(mock_session)

    result = await _get_known_package_names(valid_build)

    assert result is None


@pytest.mark.asyncio
async def test_get_known_package_names_excludes_src_from_count():
    """Test _get_known_package_names includes src RPM in search but excludes from count."""
    from ymir.common.utils import _get_known_package_names

    fixed_dep_build = _brew_build("golang-1.22.7-1.el10", build_id=123456)

    mock_koji_session = flexmock()
    mock_koji_session.should_receive("listRPMs").with_args(buildID=123456).and_return(
        [
            {"name": "golang", "arch": "src"},  # Source RPM
            {"name": "golang", "arch": "x86_64"},
            {"name": "golang-bin", "arch": "x86_64"},
            {"name": "golang-devel", "arch": "x86_64"},
        ]
    )
    flexmock(koji).should_receive("ClientSession").and_return(mock_koji_session)

    result = await _get_known_package_names(fixed_dep_build)

    assert result is not None
    names, real_binary_count, build_name = result
    # All non-debug packages should be in search list (including src)
    assert "golang" in names
    assert "golang-bin" in names
    assert "golang-devel" in names
    # But only installable binaries should be counted (exclude src)
    assert real_binary_count == 3  # golang, golang-bin, golang-devel (not the src)
    assert build_name == "golang"


@pytest.mark.asyncio
async def test_parse_dependency_from_installed_pkgs_log_success(parser_koji_metadata):
    """Test _parse_dependency_from_installed_pkgs_log finds dependency."""
    from ymir.common.utils import _parse_dependency_from_installed_pkgs_log

    installed_pkgs_log = """golang-1.22.7-1.el10.x86_64 1 2 abc installed
other-package-1.0-1.el10.x86_64 1 2 abc installed
"""

    nevr, matched = await _parse_dependency_from_installed_pkgs_log(
        installed_pkgs_log, "golang", ["golang"], _ymir_utils.BREWHUB_URL
    )

    assert nevr is not None
    assert nevr.name == "golang"
    assert nevr.version == "1.22.7"
    assert nevr.release == "1.el10"
    assert nevr.epoch == 0
    assert matched == ["golang"]


@pytest.mark.asyncio
async def test_parse_dependency_from_installed_pkgs_log_with_epoch(parser_koji_metadata):
    """Test _parse_dependency_from_installed_pkgs_log parses epoch."""
    from ymir.common.utils import _parse_dependency_from_installed_pkgs_log

    installed_pkgs_log = "vim-2:9.0.1-1.el10.x86_64 1 2 abc installed\n"

    nevr, matched = await _parse_dependency_from_installed_pkgs_log(
        installed_pkgs_log, "vim", ["vim"], _ymir_utils.BREWHUB_URL
    )

    assert nevr is not None
    assert nevr.name == "vim"
    assert nevr.version == "9.0.1"
    assert nevr.release == "1.el10"
    assert nevr.epoch == 2
    assert matched == ["vim"]


@pytest.mark.asyncio
async def test_parse_dependency_from_installed_pkgs_log_subpackage(parser_koji_metadata):
    """Test _parse_dependency_from_installed_pkgs_log finds subpackage."""
    from ymir.common.utils import _parse_dependency_from_installed_pkgs_log

    installed_pkgs_log = "golang-bin-1.22.7-1.el10.x86_64 1 2 abc installed\n"

    nevr, matched = await _parse_dependency_from_installed_pkgs_log(
        installed_pkgs_log, "golang", ["golang", "golang-bin"], _ymir_utils.BREWHUB_URL
    )

    assert nevr is not None
    assert nevr.name == "golang"
    assert nevr.version == "1.22.7"
    assert nevr.release == "1.el10"
    assert nevr.epoch == 0
    assert matched == ["golang-bin"]


@pytest.mark.asyncio
async def test_parse_dependency_from_installed_pkgs_log_nonnumeric_version(parser_koji_metadata):
    """Test _parse_dependency_from_installed_pkgs_log handles versions starting with non-digit."""
    from ymir.common.utils import _parse_dependency_from_installed_pkgs_log

    # Version starts with 'v' (valid in RPM)
    installed_pkgs_log = "myapp-v1.2.3-1.el10.x86_64 1 2 abc installed\n"

    nevr, matched = await _parse_dependency_from_installed_pkgs_log(
        installed_pkgs_log, "myapp", ["myapp"], _ymir_utils.BREWHUB_URL
    )

    assert nevr is not None
    assert nevr.name == "myapp"
    assert nevr.version == "v1.2.3"
    assert nevr.release == "1.el10"
    assert nevr.epoch == 0
    assert matched == ["myapp"]


@pytest.mark.asyncio
async def test_parse_dependency_from_installed_pkgs_log_dotted_name(parser_koji_metadata):
    """Test _parse_dependency_from_installed_pkgs_log handles package names with dots."""
    from ymir.common.utils import _parse_dependency_from_installed_pkgs_log

    installed_pkgs_log = "python3.11-3.11.9-1.el10.x86_64 1 2 abc installed\n"

    nevr, matched = await _parse_dependency_from_installed_pkgs_log(
        installed_pkgs_log, "python3.11", ["python3.11"], _ymir_utils.BREWHUB_URL
    )

    assert nevr is not None
    assert nevr.name == "python3.11"
    assert nevr.version == "3.11.9"
    assert nevr.release == "1.el10"
    assert nevr.epoch == 0
    assert matched == ["python3.11"]


@pytest.mark.asyncio
async def test_parse_dependency_from_installed_pkgs_log_not_found(parser_koji_metadata):
    """Test _parse_dependency_from_installed_pkgs_log returns None when not found."""
    from ymir.common.utils import _parse_dependency_from_installed_pkgs_log

    installed_pkgs_log = "other-package-1.0-1.el10.x86_64 1 2 abc installed\n"

    nevr, matched = await _parse_dependency_from_installed_pkgs_log(
        installed_pkgs_log, "golang", ["golang"], _ymir_utils.BREWHUB_URL
    )

    assert nevr is None
    assert matched is None


@pytest.mark.asyncio
async def test_installed_pkgs_sample_epoch_and_subpackage(parser_koji_metadata):
    """Brew's installed_pkgs.log puts the epoch after the RPM name."""
    from specfile.utils import NEVR

    from ymir.common.utils import _parse_dependency_from_installed_pkgs_log

    log = (
        "gmp-1:6.1.2-10.el8.ppc64le 1560501960 1543484 "
        "7466cd0929fb6ee3cbf6d8b8dfbfefef installed\n"
        "libjpeg-turbo-devel-1.5.3-12.el8.ppc64le 1626337712 341202 "
        "12deaf38928bd089ec1826234c54c2b4 installed\n"
    )

    nevr, matched = await _parse_dependency_from_installed_pkgs_log(
        log, "gmp", ["gmp"], _ymir_utils.BREWHUB_URL
    )
    assert nevr == NEVR(name="gmp", epoch=1, version="6.1.2", release="10.el8")
    assert matched == ["gmp"]

    nevr2, matched2 = await _parse_dependency_from_installed_pkgs_log(
        log, "libjpeg-turbo", ["libjpeg-turbo", "libjpeg-turbo-devel"], _ymir_utils.BREWHUB_URL
    )
    assert nevr2 == NEVR(name="libjpeg-turbo", epoch=0, version="1.5.3", release="12.el8")
    assert matched2 == ["libjpeg-turbo-devel"]


@pytest.mark.asyncio
async def test_get_source_nevr_success():
    """Test _get_source_nevr uses getRPM to resolve a binary RPM to its source."""
    from ymir.common.utils import _get_source_nevr

    mock_session = flexmock()
    mock_session.should_receive("getRPM").with_args(
        {"name": "perl-Errno", "version": "1.37", "release": "2.el10", "arch": "x86_64"}, multi=True
    ).and_return([{"name": "perl-Errno", "build_id": 555, "epoch": None}])
    mock_session.should_receive("getBuild").with_args(555).and_return(
        {"name": "perl", "version": "5.40.0", "release": "2.el10", "epoch": 4}
    )
    flexmock(koji).should_receive("ClientSession").and_return(mock_session)

    result = await _get_source_nevr(
        "https://brewhub.example.com", NEVRA.from_string("perl-Errno-1.37-2.el10.x86_64"), "perl"
    )

    assert result is not None
    assert result.name == "perl"
    assert result.epoch == 4
    assert result.version == "5.40.0"
    assert result.release == "2.el10"


@pytest.mark.asyncio
async def test_get_source_nevr_not_found():
    """Test _get_source_nevr returns None when the RPM is not in Koji."""
    from ymir.common.utils import _get_source_nevr

    mock_session = flexmock()
    mock_session.should_receive("getRPM").and_return([])
    flexmock(koji).should_receive("ClientSession").and_return(mock_session)

    result = await _get_source_nevr(
        "https://brewhub.example.com", NEVRA.from_string("missing-pkg-1.0-1.el10.x86_64"), "missing"
    )

    assert result is None


@pytest.mark.asyncio
async def test_parse_dependency_subpackage_with_brew_resolution():
    """Test subpackage resolution via Brew getRPM when pkg_name != dep_component."""
    from ymir.common.utils import _parse_dependency_from_installed_pkgs_log

    log = "openssl-libs-1:3.2.2-6.el10.x86_64 1 2 abc installed\n"

    mock_session = flexmock()
    mock_session.should_receive("getRPM").with_args(
        {"name": "openssl-libs", "version": "3.2.2", "release": "6.el10", "arch": "x86_64"}, multi=True
    ).and_return([{"name": "openssl-libs", "build_id": 777, "epoch": 1}])
    mock_session.should_receive("getBuild").with_args(777).and_return(
        {"name": "openssl", "version": "3.2.2", "release": "6.el10", "epoch": 1}
    )
    flexmock(koji).should_receive("ClientSession").and_return(mock_session)

    nevr, matched = await _parse_dependency_from_installed_pkgs_log(
        log, "openssl", ["openssl", "openssl-libs"], brew_url="https://brewhub.example.com"
    )

    assert nevr is not None
    assert nevr.name == "openssl"
    assert nevr.version == "3.2.2"
    assert nevr.release == "6.el10"
    assert nevr.epoch == 1
    assert matched == ["openssl-libs"]


@pytest.mark.asyncio
async def test_installed_pkgs_parser_ignores_noninstalled_and_similar_names(parser_koji_metadata):
    from ymir.common.utils import _parse_dependency_from_installed_pkgs_log

    log = "golang-extra-1.0-1.el10.x86_64 1 2 abc installed\ngolang-1.0-1.el10.x86_64 1 2 abc erased\n"
    assert await _parse_dependency_from_installed_pkgs_log(
        log, "golang", ["golang"], _ymir_utils.BREWHUB_URL
    ) == (None, None)


@pytest.mark.asyncio
async def test_parse_dependency_collects_all_matching_subpackages(parser_koji_metadata):
    """Test _parse_dependency_from_installed_pkgs_log collects all matching packages, not just the first."""
    from ymir.common.utils import _parse_dependency_from_installed_pkgs_log

    # Simulate a build that installed multiple binary RPMs from the same source
    log = (
        "golang-1.22.7-1.el10.x86_64 1 2 abc installed\n"
        "golang-bin-1.22.7-1.el10.x86_64 1 2 abc installed\n"
        "golang-src-1.22.7-1.el10.noarch 1 2 abc installed\n"
        "unrelated-pkg-1.0-1.el10.x86_64 1 2 abc installed\n"
    )

    nevr, matched = await _parse_dependency_from_installed_pkgs_log(
        log, "golang", ["golang", "golang-bin", "golang-src"], _ymir_utils.BREWHUB_URL
    )

    assert nevr is not None
    assert nevr.name == "golang"
    assert nevr.version == "1.22.7"
    assert nevr.release == "1.el10"
    assert matched == ["golang", "golang-bin", "golang-src"]


@pytest.mark.asyncio
async def test_parse_dependency_conflicting_versions_returns_none(parser_koji_metadata):
    """Test _parse_dependency_from_installed_pkgs_log returns None when multiple versions conflict."""
    from ymir.common.utils import _parse_dependency_from_installed_pkgs_log

    old_nevr = NEVR(name="golang", epoch=0, version="1.21.0", release="1.el10")
    new_nevr = NEVR(name="golang", epoch=0, version="1.22.7", release="1.el10")
    call_count = {"n": 0}
    original_versions = [old_nevr, new_nevr]

    async def mock_resolve(brew_url, nevra, dep_component):
        idx = call_count["n"]
        call_count["n"] += 1
        return original_versions[idx]

    flexmock(_ymir_utils).should_receive("_get_source_nevr").replace_with(mock_resolve)

    log = "golang-1.21.0-1.el10.x86_64 1 2 abc installed\ngolang-bin-1.22.7-1.el10.x86_64 1 2 abc installed\n"

    nevr, matched = await _parse_dependency_from_installed_pkgs_log(
        log, "golang", ["golang", "golang-bin"], _ymir_utils.BREWHUB_URL
    )

    assert nevr is None, "Should return None when conflicting versions are found"
    assert set(matched) == {"golang", "golang-bin"}


def _brew_build_metadata(name, version, release, completion_time):
    return {
        "name": name,
        "epoch": 0,
        "version": version,
        "release": release,
        "completion_time": completion_time,
    }


@pytest.mark.asyncio
async def test_compare_build_timestamps_package_built_after_fix():
    """Test _compare_build_timestamps returns True when package built after fix."""
    from datetime import datetime

    from ymir.common.utils import _compare_build_timestamps

    package_build = _ymir_utils.BrewBuild(
        _brew_build_metadata("git-lfs", "3.4.1", "13.el8_10", datetime(2026, 8, 25, 10, 0, 0))
    )
    fixed_dep_build = _ymir_utils.BrewBuild(
        _brew_build_metadata("golang", "1.26.7", "1.el10", datetime(2026, 8, 24, 15, 0, 0))
    )

    result = await _compare_build_timestamps(fixed_dep_build, package_build)

    assert result is True


@pytest.mark.asyncio
async def test_compare_build_timestamps_package_built_before_fix():
    """Test _compare_build_timestamps returns False when package built before fix."""
    from datetime import datetime

    from ymir.common.utils import _compare_build_timestamps

    package_build = _ymir_utils.BrewBuild(
        _brew_build_metadata("git-lfs", "3.4.1", "12.el8_10", datetime(2026, 7, 9, 13, 0, 0))
    )
    fixed_dep_build = _ymir_utils.BrewBuild(
        _brew_build_metadata("golang", "1.26.7", "1.el10", datetime(2026, 8, 24, 15, 0, 0))
    )

    result = await _compare_build_timestamps(fixed_dep_build, package_build)

    assert result is False


@pytest.mark.asyncio
async def test_compare_build_timestamps_same_time():
    """Test _compare_build_timestamps returns True when built at same time."""
    from datetime import datetime

    from ymir.common.utils import _compare_build_timestamps

    same_time = datetime(2026, 8, 24, 15, 0, 0)
    package_build = _ymir_utils.BrewBuild(_brew_build_metadata("git-lfs", "3.4.1", "12.el8_10", same_time))
    fixed_dep_build = _ymir_utils.BrewBuild(_brew_build_metadata("golang", "1.26.7", "1.el10", same_time))

    result = await _compare_build_timestamps(fixed_dep_build, package_build)

    assert result is True


@pytest.mark.asyncio
async def test_compare_build_timestamps_missing_package_build():
    """Test _compare_build_timestamps returns None when package build not found."""
    from datetime import datetime

    from ymir.common.utils import _compare_build_timestamps

    fixed_dep_build = _ymir_utils.BrewBuild(
        _brew_build_metadata("golang", "1.26.7", "1.el10", datetime(2026, 8, 24, 15, 0, 0))
    )

    flexmock(_ymir_utils).should_receive("_get_koji_build").and_return(None)

    result = await _compare_build_timestamps(fixed_dep_build, NEVR.from_string("git-lfs-3.4.1-12.el8_10"))

    assert result is None


@pytest.mark.asyncio
async def test_compare_build_timestamps_missing_completion_time():
    """Test _compare_build_timestamps returns None when completion_time missing."""
    from ymir.common.utils import _compare_build_timestamps

    package_build = _ymir_utils.BrewBuild(_brew_build_metadata("git-lfs", "3.4.1", "12.el8_10", None))
    fixed_dep_build = _ymir_utils.BrewBuild(_brew_build_metadata("golang", "1.26.7", "1.el10", None))

    result = await _compare_build_timestamps(fixed_dep_build, package_build)

    assert result is None


@pytest.mark.asyncio
async def test_compare_build_timestamps_wrong_package_name():
    """A NEVR that resolves in Brew to a different package name is a data error."""
    from datetime import datetime

    from ymir.common.utils import _compare_build_timestamps

    # The lookup for the git-lfs NEVR returns a build of a different package.
    resolved = _brew_build_metadata("wrong-package", "3.4.1", "12.el8_10", datetime(2026, 8, 25, 10, 0, 0))
    fixed_dep_build = _ymir_utils.BrewBuild(
        _brew_build_metadata("golang", "1.26.7", "1.el10", datetime(2026, 8, 24, 15, 0, 0))
    )

    flexmock(_ymir_utils).should_receive("_get_koji_build").and_return(resolved)

    result = await _compare_build_timestamps(fixed_dep_build, NEVR.from_string("git-lfs-3.4.1-12.el8_10"))

    assert result is None


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_value", [None, 123, "   "])
async def test_check_malformed_fixed_in_build_requests_clarification(bad_value):
    """Issues whose Fixed in Build cannot be parsed must not look like "no builds".

    If every returned closed/active issue carries a malformed build field, the
    result must take the clarification path with the issue keys recorded, never
    the plain False verdict that would recommend a rebuild.
    """
    closed = [{"key": "RHEL-1", "fields": {"customfield_10578": bad_value}}]
    active = [
        {
            "key": "RHEL-2",
            "fields": {"customfield_10578": bad_value, "status": {"name": "In Progress"}},
        }
    ]

    async def search(*args, **kwargs):
        if "status in (Closed, Done, Resolved)" in kwargs.get("jql", ""):
            return closed
        return active

    flexmock(_ymir_utils).should_receive("run_tool").replace_with(search)

    fixed_dep_build = _ymir_utils.BrewBuild(
        {"name": "dep", "epoch": 0, "version": "2.0", "release": "1.el9", "build_id": 100}
    )

    already_fixed, issue_key, _nvr, reason, _pd, _pr = await check_package_built_with_fixed_dependency(
        "pkg", "rhel-9.9", fixed_dep_build, []
    )

    # Not the False "no builds found" verdict that would recommend a rebuild.
    assert already_fixed is None
    assert issue_key is None
    assert reason is None
    assert any(p.startswith("RHEL-1") for p in _pr.problems)
    assert any(p.startswith("RHEL-2") for p in _pr.active_problems)


@pytest.mark.asyncio
async def test_check_package_built_with_fixed_dependency_all_koji_lookups_fail():
    """Test that failed Brew lookups propagate to the retry handler."""

    mock_tool = flexmock()

    jira_search_result = [
        {
            "key": "RHEL-111111",
            "fields": {"customfield_10578": "pkg-1.0-1.el10_0"},
        },
        {
            "key": "RHEL-222222",
            "fields": {"customfield_10578": "pkg-2.0-1.el10_0"},
        },
    ]

    flexmock(_ymir_utils).should_receive("run_tool").with_args(
        "search_jira_issues",
        available_tools=[mock_tool],
        jql=str,
        fields=list,
        max_results=50,
        fetch_all=True,
    ).replace_with(
        lambda *args, **kwargs: _coro(
            jira_search_result if "status in (Closed, Done, Resolved)" in kwargs.get("jql", "") else []
        )
    )

    # All Brew lookups fail
    flexmock(_ymir_utils).should_receive("_get_koji_build").and_raise(
        ConnectionError("Koji connection refused")
    )

    with pytest.raises(_ymir_utils.TransientInfrastructureError, match="Brew lookup failed for 2 candidate"):
        await check_package_built_with_fixed_dependency(
            package="pkg",
            fix_version="rhel-10.0.z",
            fixed_dep_build=_brew_build("dep-1.0-1.el10"),
            available_tools=[mock_tool],
        )


@pytest.mark.asyncio
async def test_check_package_built_with_fixed_dependency_partial_koji_lookup_fail():
    """Test that any failed Brew lookup prevents a conclusive comparison and retries."""

    mock_tool = flexmock()

    jira_search_result = [
        {
            "key": "RHEL-111111",
            "fields": {"customfield_10578": "pkg-1.0-1.el10_0"},
        },
        {
            "key": "RHEL-222222",
            "fields": {"customfield_10578": "pkg-2.0-1.el10_0"},
        },
    ]

    flexmock(_ymir_utils).should_receive("run_tool").with_args(
        "search_jira_issues",
        available_tools=[mock_tool],
        jql=str,
        fields=list,
        max_results=50,
        fetch_all=True,
    ).replace_with(
        lambda *args, **kwargs: _coro(
            jira_search_result if "status in (Closed, Done, Resolved)" in kwargs.get("jql", "") else []
        )
    )

    # Newest candidate fails, older one succeeds
    def mock_get_build(url, nvr):
        if nvr == "pkg-2.0-1.el10_0":
            raise ConnectionError("Koji timeout")
        if nvr == "pkg-1.0-1.el10_0":
            return {"name": "pkg", "epoch": None, "version": "1.0", "release": "1.el10"}
        return None

    flexmock(_ymir_utils).should_receive("_get_koji_build").replace_with(mock_get_build)

    with pytest.raises(_ymir_utils.TransientInfrastructureError, match="Brew lookup failed for 1 candidate"):
        await check_package_built_with_fixed_dependency(
            package="pkg",
            fix_version="rhel-10.0.z",
            fixed_dep_build=_brew_build("dep-1.0-1.el10"),
            available_tools=[mock_tool],
        )


@pytest.mark.asyncio
async def test_check_package_built_with_fixed_dependency_invalid_build_records():
    """Test that NVRs resolving to wrong package name in Koji return invalid_build_records."""
    mock_tool = flexmock()

    jira_search_result = [
        {
            "key": "RHEL-999999",
            "fields": {"customfield_10578": "wrong-pkg-1.0-1.el10_0"},
        },
    ]

    flexmock(_ymir_utils).should_receive("run_tool").with_args(
        "search_jira_issues",
        available_tools=[mock_tool],
        jql=str,
        fields=list,
        max_results=50,
        fetch_all=True,
    ).replace_with(
        lambda *args, **kwargs: _coro(
            jira_search_result if "status in (Closed, Done, Resolved)" in kwargs.get("jql", "") else []
        )
    )

    # NVR resolves to a different package name than expected
    def mock_get_build(url, nvr):
        if nvr == "wrong-pkg-1.0-1.el10_0":
            return {
                "name": "wrong-pkg",
                "epoch": None,
                "version": "1.0",
                "release": "1.el10_0",
            }
        return None

    flexmock(_ymir_utils).should_receive("_get_koji_build").replace_with(mock_get_build)

    already_fixed, issue_key, nvr, reason, _pd, _pr = await check_package_built_with_fixed_dependency(
        package="my-pkg",
        fix_version="rhel-10.0.z",
        fixed_dep_build=_brew_build("dep-1.0-1.el10"),
        available_tools=[mock_tool],
    )

    assert already_fixed is None
    assert issue_key is None
    assert nvr is None
    assert reason == "invalid_build_records"


@pytest.mark.asyncio
async def test_check_package_built_with_fixed_dependency_subpackage_list_unavailable():
    """Test when subpackage list fetch fails due to Koji error - should raise exception."""

    mock_tool = flexmock()

    jira_search_result = [
        {
            "key": "RHEL-888888",
            "fields": {
                "customfield_10578": "some-app-5.0-1.el10",
            },
        }
    ]

    candidate_build = {
        "name": "some-app",
        "build_id": 99906,
        "epoch": None,
        "version": "5.0",
        "release": "1.el10",
    }
    fixed_build = {
        "name": "golang",
        "epoch": None,
        "version": "1.22.7",
        "release": "1.el10",
        "build_id": 123456,
    }

    flexmock(_ymir_utils).should_receive("run_tool").with_args(
        "search_jira_issues",
        available_tools=[mock_tool],
        jql=str,
        fields=list,
        max_results=50,
        fetch_all=True,
    ).replace_with(
        lambda *args, **kwargs: _coro(
            jira_search_result if "status in (Closed, Done, Resolved)" in kwargs.get("jql", "") else []
        )
    )

    # Mock Koji to fail on listRPMs (architecture lookup)
    mock_session = flexmock()
    mock_session.should_receive("listRPMs").and_raise(koji.GenericError("Koji connection timeout"))
    flexmock(koji).should_receive("ClientSession").and_return(mock_session)

    def mock_get_build(url, nvr):
        if nvr == "some-app-5.0-1.el10":
            return candidate_build
        if nvr == "golang-1.22.7-1.el10":
            return fixed_build
        return None

    flexmock(_ymir_utils).should_receive("_get_koji_build").replace_with(mock_get_build)

    # Should raise TransientInfrastructureError when architecture list unavailable
    with pytest.raises(_ymir_utils.TransientInfrastructureError, match="Failed to fetch architecture list"):
        await check_package_built_with_fixed_dependency(
            package="some-app",
            fix_version="rhel-10.z",
            fixed_dep_build=_brew_build("golang-1.22.7-1.el10"),
            available_tools=[mock_tool],
        )


@pytest.mark.asyncio
async def test_check_package_built_with_fixed_dependency_epoch_normalization_multiarch():
    """Test that explicit epoch 0 and omitted epoch are treated as equivalent across architectures."""
    mock_tool = flexmock()

    jira_search_result = [
        {
            "key": "RHEL-999999",
            "fields": {
                "customfield_10578": "some-package-2.0-1.el10",
            },
        }
    ]

    # x86_64 log shows dependency WITHOUT epoch prefix
    x86_64_log = b"""golang-1.22.7-1.el10.x86_64 1 2 abc installed
other-package-1.0-1.el10.x86_64 1 2 abc installed
"""

    # aarch64 log shows dependency WITH explicit epoch 0
    aarch64_log = b"""golang-0:1.22.7-1.el10.aarch64 1 2 abc installed
other-package-1.0-1.el10.aarch64 1 2 abc installed
"""

    candidate_build = {
        "name": "some-package",
        "build_id": 99907,
        "epoch": None,
        "version": "2.0",
        "release": "1.el10",
    }
    golang_build = {
        "name": "golang",
        "epoch": 0,  # Koji says epoch is 0
        "version": "1.22.7",
        "release": "1.el10",
        "build_id": 123456,
    }
    fixed_build = {
        "name": "golang",
        "epoch": None,
        "version": "1.22.5",
        "release": "1.el10",
        "build_id": 123456,
    }

    # Mock run_tool to return fresh coroutines each call
    flexmock(_ymir_utils).should_receive("run_tool").with_args(
        "search_jira_issues",
        available_tools=[mock_tool],
        jql=str,
        fields=list,
        max_results=50,
        fetch_all=True,
    ).replace_with(
        lambda *args, **kwargs: _coro(
            jira_search_result if "status in (Closed, Done, Resolved)" in kwargs.get("jql", "") else []
        )
    )

    # Mock Koji listRPMs for candidate build architecture lookup (buildID-aware)
    mock_koji_session = flexmock()
    mock_koji_session.should_receive("listRPMs").replace_with(
        lambda buildID: (
            [
                {"arch": "x86_64", "name": "some-package", "nvr": "some-package-2.0-1.el10"},
                {"arch": "aarch64", "name": "some-package", "nvr": "some-package-2.0-1.el10"},
            ]
            if buildID == 99907
            else [{"arch": "x86_64", "name": "golang", "nvr": "golang-1.22.7-1.el10"}]
        )
    )
    mock_koji_session.should_receive("getRPM").replace_with(
        lambda info, multi: [{"name": info["name"], "build_id": 123456, "epoch": 0}]
    )
    mock_koji_session.should_receive("getBuild").replace_with(
        lambda bid: {"name": "golang", "version": "1.22.7", "release": "1.el10", "epoch": 0}
    )
    flexmock(koji).should_receive("ClientSession").and_return(mock_koji_session)

    # Mock installed_pkgs.log fetch - return both x86_64 and aarch64 logs
    mock_response_x86 = flexmock(status_code=200, content=x86_64_log)
    mock_response_aarch64 = flexmock(status_code=200, content=aarch64_log)
    mock_response_404 = flexmock(status_code=404)

    async def mock_head(url, **kwargs):
        if "x86_64" in url:
            return mock_response_x86
        if "aarch64" in url:
            return mock_response_aarch64
        return mock_response_404

    async def mock_get(url, **kwargs):
        if "x86_64" in url:
            return mock_response_x86
        if "aarch64" in url:
            return mock_response_aarch64
        return mock_response_404

    mock_client = flexmock()
    mock_client.should_receive("head").replace_with(mock_head)
    mock_client.should_receive("get").replace_with(mock_get)

    flexmock(httpx).should_receive("AsyncClient").and_return(_AsyncContextManager(mock_client))

    # Mock _get_koji_build
    def mock_get_build(url, nvr):
        if nvr == "some-package-2.0-1.el10":
            return candidate_build
        if nvr == "golang-1.22.7-1.el10":
            return golang_build
        if nvr == "golang-1.22.5-1.el10":
            return fixed_build
        return None

    flexmock(_ymir_utils).should_receive("_get_koji_build").replace_with(mock_get_build)

    already_fixed, issue_key, _nvr, _reason, _pd, _pr = await check_package_built_with_fixed_dependency(
        package="some-package",
        fix_version="rhel-10.z",
        fixed_dep_build=_brew_build("golang-1.22.5-1.el10"),
        available_tools=[mock_tool],
    )

    # Should recognize both architectures agree (epoch 0 == no epoch) and return True
    assert already_fixed is True
    assert issue_key == "RHEL-999999"
    assert _nvr == NEVR.from_string("some-package-2.0-1.el10")


@pytest.mark.asyncio
async def test_check_package_built_with_fixed_dependency_active_query_failed_no_closed():
    """Test when active query fails and no closed builds found - should raise exception."""

    mock_tool = flexmock()

    call_count = {"count": 0}

    async def mock_run_tool(tool, **kwargs):
        call_count["count"] += 1
        if call_count["count"] == 1:
            return []  # No closed builds
        raise Exception("Jira timeout")  # Active query fails

    flexmock(_ymir_utils).should_receive("run_tool").replace_with(mock_run_tool)

    # Should raise TransientInfrastructureError when no closed builds and active query failed
    with pytest.raises(_ymir_utils.TransientInfrastructureError, match="Jira query failed"):
        await check_package_built_with_fixed_dependency(
            package="some-pkg",
            fix_version="rhel-10.z",
            fixed_dep_build=_brew_build("golang-1.22.7-1.el10"),
            available_tools=[mock_tool],
        )


@pytest.mark.asyncio
async def test_check_package_built_with_fixed_dependency_closed_query_raises():
    """Test that a failed closed-build Jira search raises a retryable error."""
    from beeai_framework.tools import ToolError

    mock_tool = flexmock()

    flexmock(_ymir_utils).should_receive("run_tool").and_raise(ToolError("Jira connection refused"))

    with pytest.raises(_ymir_utils.TransientInfrastructureError, match="Closed-build Jira query failed"):
        await check_package_built_with_fixed_dependency(
            package="some-pkg",
            fix_version="rhel-10.z",
            fixed_dep_build=_brew_build("golang-1.22.7-1.el10"),
            available_tools=[mock_tool],
        )


@pytest.mark.asyncio
async def test_check_package_built_with_fixed_dependency_closed_query_malformed():
    """Test that a malformed Jira response raises a retryable error."""

    mock_tool = flexmock()

    flexmock(_ymir_utils).should_receive("run_tool").replace_with(lambda *args, **kwargs: _coro("not a list"))

    with pytest.raises(_ymir_utils.TransientInfrastructureError, match="Invalid response from closed-build"):
        await check_package_built_with_fixed_dependency(
            package="some-pkg",
            fix_version="rhel-10.z",
            fixed_dep_build=_brew_build("golang-1.22.7-1.el10"),
            available_tools=[mock_tool],
        )


@pytest.mark.asyncio
async def test_check_package_built_with_fixed_dependency_active_query_failed_with_closed():
    """An active-query outage must not make an old closed build look conclusive."""

    async def search(_tool, **kwargs):
        if "status in (Closed, Done, Resolved)" in kwargs["jql"]:
            return [
                {
                    "key": "RHEL-777777",
                    "fields": {
                        "customfield_10578": "test-app-3.0-1.el10",
                    },
                }
            ]
        return None

    flexmock(_ymir_utils).should_receive("run_tool").replace_with(search)

    # The closed candidate resolves normally; the active-query outage is what
    # must surface as a transient failure.
    flexmock(_ymir_utils).should_receive("_get_koji_build").with_args(
        _ymir_utils.BREWHUB_URL, "test-app-3.0-1.el10"
    ).and_return({"name": "test-app", "epoch": 0, "version": "3.0", "release": "1.el10", "build_id": 7})

    with pytest.raises(_ymir_utils.TransientInfrastructureError, match="Active-build Jira query failed"):
        await check_package_built_with_fixed_dependency(
            package="test-app",
            fix_version="rhel-10.z",
            fixed_dep_build=_brew_build("golang-1.22.5-1.el10"),
            available_tools=[flexmock()],
        )


@pytest.mark.asyncio
async def test_check_package_built_with_fixed_dependency_closed_old_but_active_exists():
    """Test when closed build doesn't have fix but active builds exist - should request clarification."""
    mock_tool = flexmock()

    jira_closed = [
        {
            "key": "RHEL-111",
            "fields": {"customfield_10578": "pkg-1.0-1.el10"},
        }
    ]
    jira_active = [
        {
            "key": "RHEL-222",
            "fields": {
                "customfield_10578": "pkg-2.0-1.el10",
                "status": {"name": "In Progress"},
            },
        }
    ]

    installed_pkgs_log_content = b"""golang-1.22.4-1.el10.x86_64 1 2 abc installed
other-package-1.0-1.el10.x86_64 1 2 abc installed
"""

    closed_build = {
        "name": "pkg",
        "build_id": 99909,
        "epoch": None,
        "version": "1.0",
        "release": "1.el10",
    }
    used_golang = {"name": "golang", "epoch": None, "version": "1.22.4", "release": "1.el10", "build_id": 123}
    fixed_golang = {
        "name": "golang",
        "epoch": None,
        "version": "1.22.7",
        "release": "1.el10",
        "build_id": 124,
    }

    call_count = {"count": 0}

    async def mock_run_tool(tool, **kwargs):
        call_count["count"] += 1
        if call_count["count"] == 1:
            return jira_closed
        return jira_active

    flexmock(_ymir_utils).should_receive("run_tool").replace_with(mock_run_tool)

    # Mock Koji listRPMs for candidate build architecture lookup
    mock_session = flexmock()
    mock_session.should_receive("listRPMs").and_return(
        [{"arch": "x86_64", "name": "pkg", "nvr": "pkg-1.0-1.el10"}]
    )
    mock_session.should_receive("getRPM").replace_with(
        lambda info, multi: [{"name": info["name"], "build_id": 123, "epoch": None}]
    )
    mock_session.should_receive("getBuild").replace_with(
        lambda bid: {"name": "golang", "version": "1.22.4", "release": "1.el10", "epoch": None}
    )
    flexmock(koji).should_receive("ClientSession").and_return(mock_session)

    mock_head_response = flexmock(status_code=200)
    mock_get_response = flexmock(status_code=200, content=installed_pkgs_log_content)
    mock_client = flexmock()
    mock_client.should_receive("head").replace_with(
        lambda *a, **kw: _coro(mock_head_response)
    ).at_least().once()
    mock_client.should_receive("get").replace_with(
        lambda *a, **kw: _coro(mock_get_response)
    ).at_least().once()

    flexmock(httpx).should_receive("AsyncClient").and_return(_AsyncContextManager(mock_client))

    def mock_get_build(url, nvr):
        if nvr == "pkg-1.0-1.el10":
            return closed_build
        if nvr == "pkg-2.0-1.el10":
            return {"name": "pkg", "epoch": None, "version": "2.0", "release": "1.el10"}
        if nvr == "golang-1.22.4-1.el10":
            return used_golang
        if nvr == "golang-1.22.7-1.el10":
            return fixed_golang
        return None

    flexmock(_ymir_utils).should_receive("_get_koji_build").replace_with(mock_get_build)

    already_fixed, issue_key, _nvr, reason, _pd, _pr = await check_package_built_with_fixed_dependency(
        package="pkg",
        fix_version="rhel-10.z",
        fixed_dep_build=_brew_build("golang-1.22.7-1.el10"),
        available_tools=[mock_tool],
    )

    # Should request clarification because active builds exist
    assert already_fixed is None
    assert reason == "active_builds_not_closed"
    assert _pr is not None
    assert issue_key == "RHEL-111"  # Closed build issue
    assert _nvr == NEVR.from_string("pkg-1.0-1.el10")


@pytest.mark.asyncio
async def test_check_package_built_with_fixed_dependency_partial_logs_one_arch_missing():
    """Test when one architecture log is missing but another shows fixed dependency.

    This tests the fix for: "Missing architectures can be marked fixed"
    When one arch returns 404/410 and another shows the fixed dependency,
    should return clarification (partial_architecture_coverage), not True.
    """
    mock_tool = flexmock()

    jira_search_result = [
        {
            "key": "RHEL-242375",
            "fields": {
                "customfield_10578": "go-fdo-client-1.0.0-4.el10_2.7",
            },
        }
    ]

    # x86_64 log has the fixed dependency
    x86_64_log = b"golang-1.26.4-1.el10_2.x86_64 1 2 abc installed\n"
    # ppc64le log will be missing (404)

    candidate_build = {
        "name": "go-fdo-client",
        "build_id": 99910,
        "epoch": None,
        "version": "1.0.0",
        "release": "4.el10_2.7",
    }
    fixed_build = {
        "name": "golang",
        "epoch": None,
        "version": "1.26.4",
        "release": "1.el10_2",
        "build_id": 123456,
    }

    # Mock run_tool to return fresh coroutines each call (called twice: closed + active)
    flexmock(_ymir_utils).should_receive("run_tool").with_args(
        "search_jira_issues",
        available_tools=[mock_tool],
        jql=str,
        fields=list,
        max_results=50,
        fetch_all=True,
    ).replace_with(
        lambda *args, **kwargs: _coro(
            jira_search_result if "status in (Closed, Done, Resolved)" in kwargs.get("jql", "") else []
        )
    )

    # Mock Koji listRPMs to return both x86_64 and ppc64le architectures
    mock_koji_session = flexmock()
    mock_koji_session.should_receive("listRPMs").replace_with(
        lambda buildID: (
            [
                {"arch": "x86_64", "name": "go-fdo-client", "nvr": "go-fdo-client-1.0.0-4.el10_2.7"},
                {"arch": "ppc64le", "name": "go-fdo-client", "nvr": "go-fdo-client-1.0.0-4.el10_2.7"},
            ]
            if buildID == 99910
            else [{"arch": "x86_64", "name": "golang", "nvr": "golang-1.26.4-1.el10_2"}]
        )
    )
    mock_koji_session.should_receive("getRPM").replace_with(
        lambda info, multi: [{"name": info["name"], "build_id": 123456, "epoch": None}]
    )
    mock_koji_session.should_receive("getBuild").replace_with(
        lambda bid: {"name": "golang", "version": "1.26.4", "release": "1.el10_2", "epoch": None}
    )
    flexmock(koji).should_receive("ClientSession").and_return(mock_koji_session)

    # Mock httpx client: x86_64 succeeds, ppc64le returns 404
    mock_client = flexmock()

    def mock_head_fn(url):
        if "ppc64le" in url:
            return _coro(flexmock(status_code=404))
        return _coro(flexmock(status_code=200))

    def mock_get_fn(url):
        if "ppc64le" in url:
            return _coro(flexmock(status_code=404, content=b""))
        return _coro(flexmock(status_code=200, content=x86_64_log))

    mock_client.should_receive("head").replace_with(mock_head_fn).at_least().once()
    mock_client.should_receive("get").replace_with(mock_get_fn).at_least().once()

    flexmock(httpx).should_receive("AsyncClient").and_return(_AsyncContextManager(mock_client))

    # Mock _get_koji_build
    def mock_get_build(url, nvr):
        if nvr == "go-fdo-client-1.0.0-4.el10_2.7":
            return candidate_build
        if nvr == "golang-1.26.4-1.el10_2":
            return fixed_build
        return None

    flexmock(_ymir_utils).should_receive("_get_koji_build").replace_with(mock_get_build)

    already_fixed, issue_key, _nvr, reason, _pd, _pr = await check_package_built_with_fixed_dependency(
        package="go-fdo-client",
        fix_version="rhel-10.2.z",
        fixed_dep_build=_brew_build("golang-1.26.4-1.el10_2"),
        available_tools=[mock_tool],
    )

    # Should request clarification due to missing architecture, not return True
    assert already_fixed is None
    assert reason == "partial_architecture_coverage"
    assert issue_key == "RHEL-242375"
    assert _nvr == NEVR.from_string("go-fdo-client-1.0.0-4.el10_2.7")


@pytest.mark.asyncio
async def test_old_build_retries_brew_outage(monkeypatch):
    from ymir.common.utils import TransientInfrastructureError

    async def search(*args, **kwargs):
        if "status in (Closed, Done, Resolved)" in kwargs.get("jql", ""):
            return [{"key": "RHEL-1", "fields": {"customfield_10578": "pkg-1-1.el8"}}]
        return []

    async def fetch(*_args, **_kwargs):
        raise TransientInfrastructureError("Brew HTTP 503")

    monkeypatch.setattr(_ymir_utils, "run_tool", search)
    monkeypatch.setattr(_ymir_utils, "_fetch_installed_pkgs_log", fetch)
    monkeypatch.setattr(
        _ymir_utils,
        "_get_koji_build",
        lambda *_args: {"name": "pkg", "epoch": 0, "version": "1", "release": "1.el8", "build_id": 123},
    )
    session = flexmock()
    session.should_receive("listRPMs").and_return([{"arch": "x86_64"}])
    flexmock(koji).should_receive("ClientSession").and_return(session)

    with pytest.raises(_ymir_utils.TransientInfrastructureError, match="Brew HTTP 503"):
        await check_package_built_with_fixed_dependency(
            "pkg",
            "rhel-8.z",
            _ymir_utils.BrewBuild(
                {"name": "golang", "epoch": 0, "version": "1", "release": "1.el8", "build_id": 456}
            ),
            [],
        )


@pytest.mark.asyncio
async def test_fixed_dependency_lookup_failure_retries(monkeypatch):

    async def search(*args, **kwargs):
        if "status in (Closed, Done, Resolved)" in kwargs.get("jql", ""):
            return [{"key": "RHEL-1", "fields": {"customfield_10578": "pkg-1-1.el8"}}]
        return []

    def failed_lookup(*_args):
        raise ConnectionError("Koji unavailable")

    monkeypatch.setattr(_ymir_utils, "run_tool", search)
    monkeypatch.setattr(_ymir_utils, "_get_koji_build", failed_lookup)

    with pytest.raises(_ymir_utils.TransientInfrastructureError, match="Koji unavailable"):
        await check_package_built_with_fixed_dependency(
            "pkg",
            "rhel-8.z",
            _ymir_utils.BrewBuild(
                {"name": "golang", "epoch": 0, "version": "1", "release": "1.el8", "build_id": 456}
            ),
            [],
        )


@pytest.mark.asyncio
async def test_check_package_built_filtered_active_empty_no_false_transient_error():
    """Regression: filtering active candidates to empty must not raise TransientInfrastructureError.

    When all closed builds resolve to the wrong package name and all active builds
    are also filtered out by package name, active_candidates should be [] (not None),
    so the function returns invalid_build_records instead of raising.
    """
    mock_tool = flexmock()

    closed_result = [
        {"key": "RHEL-111", "fields": {"customfield_10578": "wrong-pkg-1.0-1.el10_0"}},
    ]
    active_result = [
        {
            "key": "RHEL-222",
            "fields": {"customfield_10578": "also-wrong-1.0-1.el10_0", "status": {"name": "In Progress"}},
        },
    ]

    flexmock(_ymir_utils).should_receive("run_tool").replace_with(
        lambda *args, **kwargs: _coro(
            closed_result if "status in (Closed, Done, Resolved)" in kwargs.get("jql", "") else active_result
        )
    )

    def mock_get_build(url, nvr):
        builds = {
            "wrong-pkg-1.0-1.el10_0": {
                "name": "wrong-pkg",
                "epoch": None,
                "version": "1.0",
                "release": "1.el10_0",
            },
            "also-wrong-1.0-1.el10_0": {
                "name": "also-wrong",
                "epoch": None,
                "version": "1.0",
                "release": "1.el10_0",
            },
        }
        return builds.get(nvr)

    flexmock(_ymir_utils).should_receive("_get_koji_build").replace_with(mock_get_build)

    already_fixed, _issue_key, _nvr, reason, _pd, _pr = await check_package_built_with_fixed_dependency(
        package="my-pkg",
        fix_version="rhel-10.0.z",
        fixed_dep_build=_brew_build("dep-1.0-1.el10"),
        available_tools=[mock_tool],
    )

    assert already_fixed is None
    assert reason == "invalid_build_records"


@pytest.mark.asyncio
@pytest.mark.parametrize("latest_epoch, expected", [(0, False), (2, True)])
async def test_check_build_in_buildroot_compares_authoritative_nevrs(latest_epoch, expected):
    """Buildroot comparisons use the authoritative fixed-build NEVR."""
    import ymir.common.config as config

    flexmock(config).should_receive("load_rhel_config").and_return(_coro({}))
    flexmock(_ymir_utils).should_receive("_resolve_buildroot_checks").and_return(
        [("https://koji.example", "buildroot-tag")]
    )
    flexmock(_ymir_utils).should_receive("_get_latest_koji_build").with_args(
        "https://koji.example", "buildroot-tag", "pkg"
    ).and_return(
        {
            "name": "pkg",
            "epoch": latest_epoch,
            "version": "9.0",
            "release": "1.el10",
            "nvr": "pkg-9.0-1.el10",
        }
    )

    fixed_build = _ymir_utils.BrewBuild({"name": "pkg", "epoch": 2, "version": "1.0", "release": "1.el10"})
    assert await _ymir_utils.check_build_in_buildroot("rhel-10.0", "pkg", fixed_build.nevr) is expected


@pytest.fixture
def parser_koji_metadata():
    session = flexmock()
    session.should_receive("getRPM").replace_with(
        lambda info, multi: [{"build_id": info["name"], "epoch": {"vim": 2, "gmp": 1}.get(info["name"], 0)}]
    )
    builds = {
        "golang": ("golang", 0, "1.22.7", "1.el10"),
        "golang-bin": ("golang", 0, "1.22.7", "1.el10"),
        "golang-src": ("golang", 0, "1.22.7", "1.el10"),
        "vim": ("vim", 2, "9.0.1", "1.el10"),
        "myapp": ("myapp", 0, "v1.2.3", "1.el10"),
        "python3.11": ("python3.11", 0, "3.11.9", "1.el10"),
        "gmp": ("gmp", 1, "6.1.2", "10.el8"),
        "libjpeg-turbo-devel": ("libjpeg-turbo", 0, "1.5.3", "12.el8"),
    }

    def get_build(build_id):
        name, epoch, version, release = builds[build_id]
        return {"name": name, "epoch": epoch, "version": version, "release": release}

    session.should_receive("getBuild").replace_with(get_build)
    flexmock(koji).should_receive("ClientSession").and_return(session)


@pytest.mark.asyncio
@pytest.mark.parametrize("epoch", [0, 2])
async def test_binary_lookup_selects_matching_epoch(epoch):
    session = flexmock()
    session.should_receive("getRPM").with_args(
        {"name": "dep-libs", "version": "1", "release": "1.el10", "arch": "x86_64"},
        multi=True,
    ).and_return(
        [
            {
                "name": "dep-libs",
                "version": "1",
                "release": "1.el10",
                "arch": "x86_64",
                "epoch": None,
                "build_id": 100,
            },
            {
                "name": "dep-libs",
                "version": "1",
                "release": "1.el10",
                "arch": "x86_64",
                "epoch": 2,
                "build_id": 200,
            },
        ]
    )
    session.should_receive("getBuild").with_args(200 if epoch else 100).and_return(
        {"name": "dep", "version": "2" if epoch else "1", "release": "1.el10", "epoch": 3}
    ).once()
    flexmock(koji).should_receive("ClientSession").and_return(session)

    result = await _ymir_utils._get_source_nevr(
        _ymir_utils.BREWHUB_URL,
        NEVRA.from_string(f"dep-libs-{epoch}:1-1.el10.x86_64"),
        "dep",
    )
    assert result == NEVR(name="dep", epoch=3, version="2" if epoch else "1", release="1.el10")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "records",
    [[], [{"epoch": 1, "build_id": 100}], [{"epoch": 2, "build_id": 100}, {"epoch": 2, "build_id": 200}]],
)
async def test_binary_lookup_requires_unambiguous_epoch(records):
    session = flexmock()
    session.should_receive("getRPM").with_args(dict, multi=True).and_return(records)
    session.should_receive("getBuild").never()
    flexmock(koji).should_receive("ClientSession").and_return(session)

    assert (
        await _ymir_utils._get_source_nevr(
            _ymir_utils.BREWHUB_URL, NEVRA.from_string("dep-libs-2:1-1.el10.x86_64"), "dep"
        )
        is None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        "",
        "<html>Login required</html>",
        "not-a-nevra 1 2 abc installed",
        "dep-1-1.el10.x86_64 1 2 abc erased",
    ],
)
async def test_invalid_installed_log_is_not_absence(body):
    with pytest.raises(_ymir_utils.PermanentValidationError, match="no valid installed RPM records"):
        await _ymir_utils._parse_dependency_from_installed_pkgs_log(
            body, "dep", ["dep"], _ymir_utils.BREWHUB_URL
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("active_metadata", [None, {"name": "pkg", "version": "2", "release": "1.el10"}])
@pytest.mark.parametrize("log_kind", ["fixed", "old", "invalid"])
async def test_closed_build_verified_despite_unresolved_active_build(active_metadata, log_kind):
    closed = {"name": "pkg", "epoch": 0, "version": "1", "release": "1.el10", "build_id": 100}
    fixed = {"name": "dep", "epoch": 0, "version": "2", "release": "1.el10", "build_id": 200}

    async def search(*args, **kwargs):
        if "status in (Closed, Done, Resolved)" in kwargs.get("jql", ""):
            return [{"key": "RHEL-1", "fields": {"customfield_10578": "pkg-1-1.el10"}}]
        return [{"key": "RHEL-2", "fields": {"customfield_10578": "pkg-2-1.el10"}}]

    flexmock(_ymir_utils).should_receive("run_tool").replace_with(search)
    builds = {"pkg-1-1.el10": closed, "pkg-2-1.el10": active_metadata, "dep-2-1.el10": fixed}
    flexmock(_ymir_utils).should_receive("_get_koji_build").replace_with(lambda _url, nvr: builds[nvr])
    session = flexmock()
    session.should_receive("listRPMs").replace_with(
        lambda buildID: [{"name": "pkg" if buildID == 100 else "dep", "arch": "x86_64"}]
    )
    flexmock(koji).should_receive("ClientSession").and_return(session)
    version = "2" if log_kind == "fixed" else "1"
    body = (
        "<html>Login required</html>"
        if log_kind == "invalid"
        else f"dep-{version}-1.el10.x86_64 1 2 abc installed"
    )
    flexmock(_ymir_utils).should_receive("_fetch_installed_pkgs_log").replace_with(
        lambda *_args, **_kwargs: _coro([("https://brew-files.example.test/x86_64/installed_pkgs.log", body)])
    ).once()
    flexmock(_ymir_utils).should_receive("_get_source_nevr").replace_with(
        lambda *_args: _coro(NEVR(name="dep", epoch=0, version=version, release="1.el10"))
    )

    result, issue, nevr, _reason, _payload, report = await check_package_built_with_fixed_dependency(
        "pkg", "rhel-10.0", _ymir_utils.BrewBuild(fixed), []
    )
    assert issue == "RHEL-1"
    assert nevr == NEVR.from_string("pkg-1-1.el10")
    if log_kind == "fixed":
        # The unresolved active build never blocks a confirmed result.
        assert result is True
    elif log_kind == "old" and active_metadata is not None:
        assert result is None
        assert _reason == "active_builds_not_closed"
        assert "RHEL-2" in report.describe()
    elif log_kind == "old":
        # The active build could not be resolved in Brew, so a rebuild might
        # duplicate it — clarification instead of a rebuild decision.
        assert result is None
        assert "RHEL-2" in report.describe()
    else:
        assert result is None
        assert any("no valid installed RPM records" in p for p in report.problems)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "second_nvr", ["pkg-2-1.el10", "not a valid nvr"], ids=["not-found-in-brew", "unparseable"]
)
async def test_missing_closed_brew_build_requires_clarification(second_nvr):
    candidates = [("RHEL-1", "pkg-1-1.el10"), ("RHEL-2", second_nvr)]

    async def search(*args, **kwargs):
        if "status in (Closed, Done, Resolved)" in kwargs.get("jql", ""):
            return [{"key": key, "fields": {"customfield_10578": nvr}} for key, nvr in candidates]
        return []

    flexmock(_ymir_utils).should_receive("run_tool").replace_with(search)

    def lookup(_url, nvr):
        if nvr == second_nvr:
            return None
        return {"name": "pkg", "epoch": 0, "version": "1", "release": "1.el10"}

    flexmock(_ymir_utils).should_receive("_get_koji_build").replace_with(lookup)
    result, issue, nevr, _reason, _payload, report = await check_package_built_with_fixed_dependency(
        "pkg",
        "rhel-10.0",
        _ymir_utils.BrewBuild({"name": "dep", "epoch": 0, "version": "2", "release": "1.el10"}),
        [],
    )
    assert result is None
    assert issue == "RHEL-1"
    assert nevr == NEVR.from_string("pkg-1-1.el10")
    assert report.candidates == [(key, nvr, "closed") for key, nvr in candidates]
    expected_problem = (
        "RHEL-2 (pkg-2-1.el10): build not found in Brew"
        if second_nvr == "pkg-2-1.el10"
        else f"RHEL-2 ({second_nvr}): not a valid Brew NVR"
    )
    assert report.problems == [expected_problem]
    assert all(key in report.describe() and nvr in report.describe() for key, nvr in candidates)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", ["postgresql:15/postgis", "postgresql:16/postgis"])
async def test_completed_build_search_is_scoped_to_modular_stream(stream):
    queries = []
    candidates = {
        "postgresql:15/postgis": ("RHEL-15", "postgis-3.3-1.module15"),
        "postgresql:16/postgis": ("RHEL-16", "postgis-3.4-1.module16"),
    }

    async def search(_tool, **kwargs):
        jql = kwargs["jql"]
        queries.append(jql)
        assert 'component = "postgis"' in jql
        assert '"rhel-9.8.z"' in jql
        assert f'cf[10669] = "{stream}"' in jql
        return [
            {"key": key, "fields": {"customfield_10578": nvr}}
            for dc, (key, nvr) in candidates.items()
            if f'cf[10669] = "{dc}"' in jql
        ]

    flexmock(_ymir_utils).should_receive("run_tool").replace_with(search)
    flexmock(_ymir_utils).should_receive("_get_koji_build").replace_with(
        lambda _url, nvr: (
            {"name": "postgis", "epoch": 0, "version": "3.3", "release": "1.module15"}
            if "module15" in nvr
            else {"name": "postgis", "epoch": 0, "version": "3.4", "release": "1.module16"}
        )
    )
    closed, active = await _ymir_utils._find_completed_builds_jira(
        "postgis", "rhel-9.8.z", [], downstream_component=stream
    )
    assert len(queries) == 2
    key, nvr = candidates[stream]
    assert _ref_tuple(closed) == _ref_tuple(active) == [(key, NEVR.from_string(nvr))]


@pytest.mark.asyncio
async def test_higher_cross_stream_build_does_not_hide_valid_build():
    """A higher-version build from another stream must not win the selection.

    The dist-tag pre-filter cannot catch same-major cross-stream builds
    (e.g. .el9_7 on a rhel-9.8 ticket); the selection walks the candidates in
    EVR order and skips those without a tag of the ticket's stream, so the
    valid in-stream build is verified instead of hidden behind a bogus
    clarification.
    """
    closed = [("RHEL-1", "pkg-2-1.el9_7"), ("RHEL-2", "pkg-1-1.el9_8")]
    builds = {
        "pkg-2-1.el9_7": {"name": "pkg", "epoch": 0, "version": "2", "release": "1.el9_7", "build_id": 21},
        "pkg-1-1.el9_8": {"name": "pkg", "epoch": 0, "version": "1", "release": "1.el9_8", "build_id": 22},
        "dep-2-1.el9_8": {"name": "dep", "epoch": 0, "version": "2", "release": "1.el9_8", "build_id": 200},
    }

    async def search(*args, **kwargs):
        if "status in (Closed, Done, Resolved)" in kwargs.get("jql", ""):
            return [{"key": key, "fields": {"customfield_10578": nvr}} for key, nvr in closed]
        return []

    async def tags_in_stream(build, fix_version):
        assert fix_version == "rhel-9.8.z"
        if build.metadata["build_id"] == 21:
            # The higher-EVR build belongs to the 9.7 stream.
            return "rhel-9.8.0", [], []
        return "rhel-9.8.0", ["rhel-9.8.0-z-pending"], []

    flexmock(_ymir_utils).should_receive("run_tool").replace_with(search)
    flexmock(_ymir_utils).should_receive("_get_koji_build").replace_with(lambda _url, nvr: builds[nvr])
    flexmock(_ymir_utils).should_receive("build_tags_in_stream").replace_with(tags_in_stream)
    session = flexmock()
    session.should_receive("listRPMs").replace_with(lambda buildID: [{"name": "pkg", "arch": "x86_64"}])
    flexmock(koji).should_receive("ClientSession").and_return(session)
    flexmock(_ymir_utils).should_receive("_fetch_installed_pkgs_log").replace_with(
        lambda *_a, **_kw: _coro(
            [
                (
                    "https://brew-files.example.test/x86_64/installed_pkgs.log",
                    "dep-2-1.el9_8.x86_64 1 2 abc installed\n",
                )
            ]
        )
    )
    flexmock(_ymir_utils).should_receive("_get_known_package_names").replace_with(
        lambda _build: _coro((["dep"], 1, "dep"))
    )
    flexmock(_ymir_utils).should_receive("_get_source_nevr").replace_with(
        lambda *_a: _coro(NEVR(name="dep", epoch=0, version="2", release="1.el9_8"))
    )

    fixed_dep_build = _ymir_utils.BrewBuild(
        {"name": "dep", "epoch": 0, "version": "2", "release": "1.el9_8", "build_id": 200}
    )

    outcome = await check_package_built_with_fixed_dependency("pkg", "rhel-9.8.z", fixed_dep_build, [])

    # The valid in-stream build was selected and verified, not hidden behind
    # a stream clarification for the higher cross-stream reference.
    assert outcome.already_fixed is True
    assert outcome.issue_key == "RHEL-2"
    assert outcome.nevr == NEVR.from_string("pkg-1-1.el9_8")
    assert outcome.reason is None


@pytest.mark.asyncio
async def test_selected_build_not_tagged_in_stream_requests_clarification():
    """A resolved build without the stream's z-pending tag clarifies.

    The dist tag matched, but tag membership is the authoritative signal — a
    build that was never tagged into the stream cannot prove the fix shipped
    there, so the verification must not continue to the build logs.
    """
    closed = [("RHEL-1", "pkg-1-1.el9_8")]

    async def search(*args, **kwargs):
        if "status in (Closed, Done, Resolved)" in kwargs.get("jql", ""):
            return [{"key": key, "fields": {"customfield_10578": nvr}} for key, nvr in closed]
        return []

    async def tags_in_stream(build, fix_version):
        assert fix_version == "rhel-9.8.z"
        return "rhel-9.8.0", [], []

    flexmock(_ymir_utils).should_receive("run_tool").replace_with(search)
    flexmock(_ymir_utils).should_receive("_get_koji_build").replace_with(
        lambda _url, _nvr: {"name": "pkg", "epoch": 0, "version": "1", "release": "1.el9_8", "build_id": 11}
    )
    flexmock(_ymir_utils).should_receive("build_tags_in_stream").replace_with(tags_in_stream)

    fixed_dep_build = _ymir_utils.BrewBuild(
        {"name": "dep", "epoch": 0, "version": "2.0", "release": "1.el9", "build_id": 100}
    )

    already_fixed, issue_key, _nvr, reason, _pd, _pr = await check_package_built_with_fixed_dependency(
        "pkg", "rhel-9.8.z", fixed_dep_build, []
    )

    assert already_fixed is None
    assert issue_key == "RHEL-1"
    if isinstance(reason, str):
        assert reason == "build_not_tagged_in_stream"
    else:
        assert reason == "build_not_tagged_in_stream"


@pytest.mark.asyncio
async def test_selected_build_in_progress_requests_clarification():
    """A build only in candidate/gate-stage tags is a fix in progress.

    The stream membership is proven, but the fix is being worked on rather
    than shipped — stop and tell the user instead of verifying the build as
    already fixed.
    """
    closed = [("RHEL-1", "pkg-1-1.el9_8")]

    async def search(*args, **kwargs):
        if "status in (Closed, Done, Resolved)" in kwargs.get("jql", ""):
            return [{"key": key, "fields": {"customfield_10578": nvr}} for key, nvr in closed]
        return []

    async def tags_in_stream(build, fix_version):
        return "rhel-9.8.0", [], ["rhel-9.8.0-candidate", "rhel-9.8.0-gate"]

    flexmock(_ymir_utils).should_receive("run_tool").replace_with(search)
    flexmock(_ymir_utils).should_receive("_get_koji_build").replace_with(
        lambda _url, _nvr: {"name": "pkg", "epoch": 0, "version": "1", "release": "1.el9_8", "build_id": 11}
    )
    flexmock(_ymir_utils).should_receive("build_tags_in_stream").replace_with(tags_in_stream)

    fixed_dep_build = _ymir_utils.BrewBuild(
        {"name": "dep", "epoch": 0, "version": "2.0", "release": "1.el9", "build_id": 100}
    )

    already_fixed, issue_key, _nvr, reason, _pd, _pr = await check_package_built_with_fixed_dependency(
        "pkg", "rhel-9.8.z", fixed_dep_build, []
    )

    assert already_fixed is None
    assert issue_key == "RHEL-1"
    assert reason == "fix_in_progress_in_stream"


@pytest.mark.asyncio
async def test_build_tags_in_stream_queries_brew_tags():
    """The helper matches every tag under the stream's branch prefix.

    Y-stream and z-stream fix versions of the same release share the branch,
    so both are covered; pending/release tags count as shipped, candidate/gate
    tags as in progress, and unrelated tags are ignored.
    """
    build = _ymir_utils.BrewBuild(
        {"name": "pkg", "epoch": 0, "version": "1", "release": "1.el9_8", "build_id": 11}
    )

    session = flexmock()
    session.should_receive("listTags").with_args(build=11).and_return(
        [
            {"name": "rhel-9.8.0-candidate"},
            {"name": "rhel-9.8.0-z-pending"},
            {"name": "rhel-9.7.0-candidate"},
            {"name": "some-side-tag"},
        ]
    )
    flexmock(koji).should_receive("ClientSession").and_return(session)

    # z-stream fix version
    assert await _ymir_utils.build_tags_in_stream(build, "rhel-9.8.z") == (
        "rhel-9.8.0",
        ["rhel-9.8.0-z-pending"],
        ["rhel-9.8.0-candidate"],
    )

    # y-stream fix version of the same release: same branch, same tags
    assert await _ymir_utils.build_tags_in_stream(build, "rhel-9.8") == (
        "rhel-9.8.0",
        ["rhel-9.8.0-z-pending"],
        ["rhel-9.8.0-candidate"],
    )

    # The bare release tag counts as shipped
    session2 = flexmock()
    session2.should_receive("listTags").with_args(build=11).and_return(
        [{"name": "rhel-9.8.0"}, {"name": "rhel-9.8.0-gate"}]
    )
    flexmock(koji).should_receive("ClientSession").and_return(session2)
    assert await _ymir_utils.build_tags_in_stream(build, "rhel-9.8.z") == (
        "rhel-9.8.0",
        ["rhel-9.8.0"],
        ["rhel-9.8.0-gate"],
    )


@pytest.mark.asyncio
async def test_epoch_bearing_jira_reference_resolves():
    """An epoch-bearing Fixed in Build value is looked up by its epochless NVR.

    The canonical epoch form (``pkg-1:1-1.el10``, as produced by
    ``rpm --qf '%{NEVR}'``) parses with an epoch, but koji's getBuild does not
    match epoch-bearing strings — without serializing the epochless form, an
    existing build would be reported as missing and the verification would
    clarify unnecessarily.
    """
    candidates = [("RHEL-1", "pkg-1:1-1.el10")]

    async def search(*args, **kwargs):
        if "status in (Closed, Done, Resolved)" in kwargs.get("jql", ""):
            return [{"key": key, "fields": {"customfield_10578": nvr}} for key, nvr in candidates]
        return []

    looked_up = []

    def lookup(_url, nvr):
        looked_up.append(nvr)
        return {"name": "pkg", "epoch": 1, "version": "1", "release": "1.el10", "build_id": 11}

    flexmock(_ymir_utils).should_receive("run_tool").replace_with(search)
    flexmock(_ymir_utils).should_receive("_get_koji_build").replace_with(lookup)

    closed, active = await _ymir_utils._find_completed_builds_jira("pkg", "rhel-10.0", [])

    # The Brew lookup used the epochless form, not the raw Jira value.
    assert looked_up == ["pkg-1-1.el10"]
    # The build resolved with the authoritative epoch from Brew metadata.
    assert _ref_tuple(closed) == [("RHEL-1", NEVR(name="pkg", epoch=1, version="1", release="1.el10"))]
    assert active == []


@pytest.mark.asyncio
async def test_build_verification_passes_raw_downstream_component():
    async def search(*args, **kwargs):
        assert 'cf[10669] = "postgresql:16/postgis"' in kwargs["jql"]
        return []

    flexmock(_ymir_utils).should_receive("run_tool").replace_with(search).twice()
    result = await check_package_built_with_fixed_dependency(
        "postgis",
        "rhel-9.8.z",
        _brew_build("dep-2-1.el9"),
        [],
        downstream_component="postgresql:16/postgis",
    )
    assert result[:4] == (False, None, None, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "record", [{"build_id": 100}, {"epoch": True, "build_id": 100}, {"epoch": 0.5, "build_id": 100}]
)
async def test_binary_lookup_requires_valid_explicit_epoch(record):
    session = flexmock()
    session.should_receive("getRPM").with_args(dict, multi=True).and_return([record])
    session.should_receive("getBuild").never()
    flexmock(koji).should_receive("ClientSession").and_return(session)
    with pytest.raises(_ymir_utils.PermanentValidationError, match="Invalid Brew source metadata"):
        await _ymir_utils._get_source_nevr(
            _ymir_utils.BREWHUB_URL, NEVRA.from_string("dep-libs-1-1.el10.x86_64"), "dep"
        )


@pytest.mark.asyncio
async def test_get_known_package_names_does_not_query_newer_builds():
    """The fixed build's names are cheap: no build-history fan-out before parsing.

    Renamed binary RPMs are looked up lazily by _get_renamed_binary_rpm_names, only
    when the fixed build's names match nothing in installed_pkgs.log.
    """
    from ymir.common.utils import _get_known_package_names

    fixed_dep_build = _ymir_utils.BrewBuild(
        {
            "name": "dep",
            "build_id": 100,
            "package_id": 50,
            "epoch": 0,
            "version": "1.0",
            "release": "1.el9",
            "completion_time": "2026-01-01T00:00:00Z",
        }
    )

    mock_koji_session = flexmock()
    mock_koji_session.should_receive("listRPMs").with_args(buildID=100).and_return(
        [{"name": "dep", "arch": "x86_64"}]
    )
    mock_koji_session.should_receive("listBuilds").never()
    flexmock(koji).should_receive("ClientSession").and_return(mock_koji_session)

    result = await _get_known_package_names(fixed_dep_build)

    assert result is not None
    names, real_binary_count, build_name = result
    assert names == ["dep"]
    assert real_binary_count == 1
    assert build_name == "dep"


@pytest.mark.asyncio
async def test_get_renamed_binary_rpm_names_covers_all_newer_builds():
    """Binary names must be collected from every newer build, in bounded batches.

    A buildroot may have picked up any build newer than the fixed one; a binary
    renamed in an earlier qualifying build and dropped again later must still be
    recognized in installed_pkgs.log.
    """
    from ymir.common.utils import _get_renamed_binary_rpm_names

    fixed_dep_build = _ymir_utils.BrewBuild(
        {
            "name": "dep",
            "build_id": 100,
            "package_id": 50,
            "epoch": 0,
            "version": "1.0",
            "release": "1.el9",
            "completion_time": "2026-01-01T00:00:00Z",
        }
    )

    # Twelve newer builds (more than one batch); the oldest one (101) carries a
    # binary name no later build produces anymore.
    newer_builds = [
        {"build_id": 101 + index, "name": "dep", "epoch": 0, "version": f"1.{index + 1}", "release": "1.el9"}
        for index in range(12)
    ] + [
        # Older than the fixed build — must be ignored.
        {"build_id": 99, "name": "dep", "epoch": 0, "version": "0.9", "release": "1.el9"},
    ]

    def list_rpms(buildID=None):
        if buildID == 101:
            return [{"name": "dep-renamed-old", "arch": "x86_64"}]
        if buildID == 99:
            raise AssertionError("older-than-fixed build must not be queried")
        return [{"name": "dep", "arch": "x86_64"}]

    mock_koji_session = flexmock()
    mock_koji_session.should_receive("listRPMs").replace_with(list_rpms)
    mock_koji_session.should_receive("listBuilds").with_args(
        packageID=50, state=1, completeAfter="2026-01-01T00:00:00Z"
    ).and_return(newer_builds)
    flexmock(koji).should_receive("ClientSession").and_return(mock_koji_session)

    renamed = await _get_renamed_binary_rpm_names(fixed_dep_build, {"dep"})

    # The renamed binary RPM from the oldest qualifying build must be recognized.
    assert renamed == ["dep-renamed-old"]


@pytest.mark.asyncio
async def test_get_renamed_binary_rpm_names_signals_incomplete_coverage():
    """A failed Brew lookup must not look like an exhaustive search.

    If any newer build's RPM list (or the build listing) cannot be fetched,
    None is returned so the caller can request verification instead of
    concluding the dependency was never installed.
    """
    from ymir.common.utils import _get_renamed_binary_rpm_names

    fixed_dep_build = _ymir_utils.BrewBuild(
        {
            "name": "dep",
            "build_id": 100,
            "package_id": 50,
            "epoch": 0,
            "version": "1.0",
            "release": "1.el9",
            "completion_time": "2026-01-01T00:00:00Z",
        }
    )

    newer_builds = [
        {"build_id": 101, "name": "dep", "epoch": 0, "version": "1.1", "release": "1.el9"},
        {"build_id": 102, "name": "dep", "epoch": 0, "version": "1.2", "release": "1.el9"},
    ]

    def list_rpms(buildID=None):
        if buildID == 102:
            raise RuntimeError("brew hiccup")
        return [{"name": "dep", "arch": "x86_64"}]

    mock_koji_session = flexmock()
    mock_koji_session.should_receive("listRPMs").replace_with(list_rpms)
    mock_koji_session.should_receive("listBuilds").with_args(
        packageID=50, state=1, completeAfter="2026-01-01T00:00:00Z"
    ).and_return(newer_builds)
    flexmock(koji).should_receive("ClientSession").and_return(mock_koji_session)

    assert await _get_renamed_binary_rpm_names(fixed_dep_build, {"dep"}) is None

    # Missing build metadata also leaves coverage incomplete.
    no_metadata = _ymir_utils.BrewBuild(
        {"name": "dep", "build_id": 100, "epoch": 0, "version": "1.0", "release": "1.el9"}
    )
    assert await _get_renamed_binary_rpm_names(no_metadata, {"dep"}) is None


@pytest.mark.asyncio
async def test_check_incomplete_renamed_binary_rpm_lookup_requests_verification():
    """When renamed-binary-RPM discovery fails, no rebuild verdict may be issued."""
    closed = [("RHEL-1", "pkg-1-1.el9")]
    builds = {"pkg-1-1.el9": {"name": "pkg", "epoch": 0, "version": "1", "release": "1.el9", "build_id": 1}}
    fixed_dep_build = _ymir_utils.BrewBuild(
        {
            "name": "dep",
            "build_id": 100,
            "package_id": 50,
            "epoch": 0,
            "version": "2.0",
            "release": "1.el9",
            "completion_time": "2026-01-01T00:00:00Z",
        }
    )

    async def search(*args, **kwargs):
        if "status in (Closed, Done, Resolved)" in kwargs.get("jql", ""):
            return [{"key": key, "fields": {"customfield_10578": nvr}} for key, nvr in closed]
        return []

    log_content = "something-else-1.0-1.el9.x86_64 1 2 abc installed\n"

    async def logs(*args, **kwargs):
        return [("https://brew/logs/x86_64/installed_pkgs.log", log_content)]

    async def names(*args, **kwargs):
        return ["dep"], 1, "dep"

    async def parse(log, component, names_list, brew_url, cache=None):
        return None, None

    async def renamed(*args, **kwargs):
        return None

    flexmock(_ymir_utils).should_receive("run_tool").replace_with(search)
    flexmock(_ymir_utils).should_receive("_get_koji_build").replace_with(lambda _url, nvr: builds.get(nvr))
    flexmock(_ymir_utils).should_receive("_fetch_installed_pkgs_log").replace_with(logs)
    flexmock(_ymir_utils).should_receive("_get_known_package_names").replace_with(names)
    flexmock(_ymir_utils).should_receive("_parse_dependency_from_installed_pkgs_log").replace_with(parse)
    flexmock(_ymir_utils).should_receive("_get_renamed_binary_rpm_names").replace_with(renamed).once()
    session = flexmock()
    session.should_receive("listRPMs").with_args(buildID=1).and_return([{"arch": "x86_64"}])
    flexmock(koji).should_receive("ClientSession").and_return(session)

    already_fixed, issue_key, _nvr, reason, _pd, _pr = await check_package_built_with_fixed_dependency(
        "pkg", "rhel-9.9", fixed_dep_build, []
    )

    assert already_fixed is None
    assert issue_key == "RHEL-1"
    if isinstance(reason, str):
        assert reason == "renamed_binary_lookup_failed"
    else:
        # A BuildVerificationReport is returned when candidates were resolved;
        # its reason must carry the same signal.
        assert reason == "renamed_binary_lookup_failed"


@pytest.mark.asyncio
async def test_check_reparse_with_renamed_binary_rpm_names_on_no_match():
    """When the fixed build's names match nothing, renamed binary RPMs are looked up
    and the logs are re-parsed before concluding a rebuild is needed."""
    closed = [("RHEL-1", "pkg-1-1.el9")]
    builds = {"pkg-1-1.el9": {"name": "pkg", "epoch": 0, "version": "1", "release": "1.el9", "build_id": 1}}
    fixed_dep_build = _ymir_utils.BrewBuild(
        {
            "name": "dep",
            "build_id": 100,
            "package_id": 50,
            "epoch": 0,
            "version": "2.0",
            "release": "1.el9",
            "completion_time": "2026-01-01T00:00:00Z",
        }
    )

    async def search(*args, **kwargs):
        if "status in (Closed, Done, Resolved)" in kwargs.get("jql", ""):
            return [{"key": key, "fields": {"customfield_10578": nvr}} for key, nvr in closed]
        return []

    log_content = "dep-new-2.0-1.el9.x86_64 1 2 abc installed\n"

    async def logs(*args, **kwargs):
        return [("https://brew/logs/x86_64/installed_pkgs.log", log_content)]

    async def names(*args, **kwargs):
        return ["dep"], 1, "dep"

    parse_calls = []

    async def parse(log, component, names_list, brew_url, cache=None):
        parse_calls.append(list(names_list))
        if "dep-new" in names_list:
            return NEVR(name="dep", epoch=0, version="2.0", release="1.el9"), ["dep-new"]
        return None, None

    async def renamed(*args, **kwargs):
        return ["dep-new"]

    flexmock(_ymir_utils).should_receive("run_tool").replace_with(search)
    flexmock(_ymir_utils).should_receive("_get_koji_build").replace_with(lambda _url, nvr: builds.get(nvr))
    flexmock(_ymir_utils).should_receive("_fetch_installed_pkgs_log").replace_with(logs)
    flexmock(_ymir_utils).should_receive("_get_known_package_names").replace_with(names)
    flexmock(_ymir_utils).should_receive("_parse_dependency_from_installed_pkgs_log").replace_with(parse)
    flexmock(_ymir_utils).should_receive("_get_renamed_binary_rpm_names").replace_with(renamed).once()
    session = flexmock()
    session.should_receive("listRPMs").with_args(buildID=1).and_return([{"arch": "x86_64"}])
    flexmock(koji).should_receive("ClientSession").and_return(session)

    already_fixed, issue_key, _nvr, reason, _pd, _pr = await check_package_built_with_fixed_dependency(
        "pkg", "rhel-9.9", fixed_dep_build, []
    )

    # The log was parsed twice: once with the fixed build's names, once with
    # the renamed names appended.
    assert parse_calls == [["dep"], ["dep", "dep-new"]]
    # The renamed binary RPM resolved to the fixed version — already fixed.
    assert already_fixed is True
    assert issue_key == "RHEL-1"
    assert reason is None
