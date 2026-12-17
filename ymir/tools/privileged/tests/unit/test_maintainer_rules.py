from contextlib import asynccontextmanager

import pytest
from beeai_framework.tools import ToolError
from flexmock import flexmock

from ymir.common.constants import GITLAB_API_URL
from ymir.tools.privileged import maintainer_rules
from ymir.tools.privileged.maintainer_rules import (
    LOCAL_RULES_FILE_ENV,
    RULES_NOT_FOUND_PREFIX,
    MaintainerRulesTool,
)

REMOTE_RULES = "# Rules from the rules repository\n"
LOCAL_RULES = "# Local rules under test\n"


def _tool():
    return MaintainerRulesTool(options={"working_directory": None})


class _FakeResponse:
    def __init__(self, status: int, body: str):
        self.status = status
        self._body = body

    async def text(self) -> str:
        return self._body


def _serve(status: int = 200, body: str = REMOTE_RULES, requested_urls: list[str] | None = None):
    """Replace the GitLab request with a canned response and record requested URLs."""

    @asynccontextmanager
    async def _fake_get(_session, url, **_kwargs):
        if requested_urls is not None:
            requested_urls.append(url)
        yield _FakeResponse(status, body)

    flexmock(maintainer_rules).should_receive("aiohttp_get_with_retries").replace_with(_fake_get)


def _forbid_network():
    flexmock(maintainer_rules).should_receive("aiohttp_get_with_retries").never()


@pytest.fixture
def local_rules(tmp_path, monkeypatch):
    path = tmp_path / "AGENTS.md"
    path.write_text(LOCAL_RULES, encoding="utf-8")
    monkeypatch.setenv(LOCAL_RULES_FILE_ENV, str(path))
    return path


@pytest.mark.asyncio
async def test_fetches_rules_from_gitlab(monkeypatch):
    monkeypatch.delenv(LOCAL_RULES_FILE_ENV, raising=False)
    urls: list[str] = []
    _serve(requested_urls=urls)

    result = await _tool().run({"package": "curl"})

    assert result.result == REMOTE_RULES
    assert urls == [
        f"{GITLAB_API_URL}/projects/redhat%2Fcentos-stream%2Frules%2Fcurl/repository/files/AGENTS.md/raw?ref=main"
    ]


@pytest.mark.asyncio
async def test_missing_rules_reported_as_not_found(monkeypatch):
    monkeypatch.delenv(LOCAL_RULES_FILE_ENV, raising=False)
    _serve(status=404, body="")

    result = await _tool().run({"package": "curl"})

    assert result.result.startswith(RULES_NOT_FOUND_PREFIX)


@pytest.mark.asyncio
async def test_local_rules_file_replaces_package_rules(local_rules):
    _forbid_network()

    result = await _tool().run({"package": "curl"})

    assert result.result == LOCAL_RULES


@pytest.mark.asyncio
async def test_local_rules_file_matches_normalized_agents_path(local_rules):
    _forbid_network()

    result = await _tool().run({"package": "curl", "file_path": "./AGENTS.md"})

    assert result.result == LOCAL_RULES


@pytest.mark.asyncio
async def test_relative_local_rules_file_resolved_against_git_repo_basepath(tmp_path, monkeypatch):
    rules = tmp_path / ".local-rules" / "AGENTS.md"
    rules.parent.mkdir()
    rules.write_text(LOCAL_RULES, encoding="utf-8")
    monkeypatch.setenv("GIT_REPO_BASEPATH", str(tmp_path))
    monkeypatch.setenv(LOCAL_RULES_FILE_ENV, ".local-rules/AGENTS.md")
    _forbid_network()

    result = await _tool().run({"package": "curl"})

    assert result.result == LOCAL_RULES


@pytest.mark.asyncio
async def test_shared_rules_still_fetched_from_gitlab(local_rules):
    urls: list[str] = []
    _serve(requested_urls=urls)

    result = await _tool().run({"package": "shared-rules", "file_path": "python/AGENTS.md"})

    assert result.result == REMOTE_RULES
    assert len(urls) == 1 and "shared-rules" in urls[0]


@pytest.mark.asyncio
async def test_shared_rules_agents_md_not_replaced(local_rules):
    _serve()

    result = await _tool().run({"package": "shared-rules", "file_path": "AGENTS.md"})

    assert result.result == REMOTE_RULES


@pytest.mark.asyncio
async def test_other_package_files_still_fetched_from_gitlab(local_rules):
    _serve()

    result = await _tool().run({"package": "curl", "file_path": "docs/backport.md"})

    assert result.result == REMOTE_RULES


@pytest.mark.asyncio
async def test_empty_local_rules_setting_uses_gitlab(monkeypatch):
    monkeypatch.setenv(LOCAL_RULES_FILE_ENV, "")
    _serve()

    result = await _tool().run({"package": "curl"})

    assert result.result == REMOTE_RULES


@pytest.mark.asyncio
async def test_unreadable_local_rules_file_raises(tmp_path, monkeypatch):
    monkeypatch.setenv(LOCAL_RULES_FILE_ENV, str(tmp_path / "missing.md"))
    _forbid_network()

    with pytest.raises(ToolError, match="Cannot read local maintainer rules file"):
        await _tool().run({"package": "curl"})
