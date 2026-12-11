import json
from contextlib import asynccontextmanager

import pytest
from flexmock import flexmock

from ymir.tools.unprivileged import testing_farm_results as tfr
from ymir.tools.unprivileged.testing_farm_results import (
    ResultsFileCache,
    SearchTestingFarmResultsTool,
    results_urls,
    search_results_file,
)

ARTIFACT_URL = "https://artifacts.osci.redhat.com/testing-farm/abc"

_RESULTS = """<?xml version="1.0"?>
<testsuites>
 <testsuite name="/plans/all">
  <testcase name="/Sanity/upstream-tests/t1">
   <system-out>ok 1 - parses
ok 2 - CVE-2025-1234 regression: rejects oversized header</system-out>
  </testcase>
  <testcase name="/Sanity/other"><system-out>nothing relevant</system-out></testcase>
  <testcase name="/Security/CVE-2025-9999"><failure message="cve case failed"/></testcase>
 </testsuite>
</testsuites>
"""


def _write(tmp_path, content=_RESULTS):
    path = tmp_path / "results.xml"
    path.write_text(content)
    return path


def test_search_finds_a_cve_in_output_of_a_testcase_without_it_in_its_name(tmp_path):
    found = search_results_file(_write(tmp_path), "cve-2025-1234", max_testcases=20)

    assert found["matching_testcases"] == 1
    [case] = found["testcases"]
    assert case["name"] == "/Sanity/upstream-tests/t1"
    assert case["suite"] == "/plans/all"
    assert case["matches"] == ["system-out: ok 2 - CVE-2025-1234 regression: rejects oversized header"]
    assert case["status"] == "passed"


def test_search_matches_testcase_names_and_failure_messages(tmp_path):
    found = search_results_file(_write(tmp_path), "CVE-2025-9999", max_testcases=20)

    assert [case["name"] for case in found["testcases"]] == ["/Security/CVE-2025-9999"]
    assert found["testcases"][0]["matches"] == []
    assert found["testcases"][0]["status"] == "failed"


def test_search_reports_all_matches_but_returns_only_max_testcases(tmp_path):
    content = _RESULTS.replace(
        '<testcase name="/Sanity/other"><system-out>nothing relevant</system-out></testcase>',
        '<testcase name="/Sanity/other"><system-out>CVE-2025-1234 again</system-out></testcase>',
    )

    found = search_results_file(_write(tmp_path, content), "CVE-2025-1234", max_testcases=1)

    assert found["matching_testcases"] == 2
    assert len(found["testcases"]) == 1


def test_search_returns_nothing_when_the_text_is_absent(tmp_path):
    assert search_results_file(_write(tmp_path), "CVE-0000-0000", max_testcases=5) == {
        "matching_testcases": 0,
        "testcases": [],
    }


def test_results_urls_only_accepts_the_testing_farm_host():
    assert results_urls("https://artifacts.osci.redhat.com/testing-farm/abc/") == [
        "https://artifacts.osci.redhat.com/testing-farm/abc/results-junit.xml",
        "https://artifacts.osci.redhat.com/testing-farm/abc/results.xml",
    ]
    assert results_urls("https://example.com/testing-farm/abc") is None
    # Legacy plaintext links are upgraded
    assert results_urls("http://artifacts.osci.redhat.com/testing-farm/abc") == [
        "https://artifacts.osci.redhat.com/testing-farm/abc/results-junit.xml",
        "https://artifacts.osci.redhat.com/testing-farm/abc/results.xml",
    ]


class _Body:
    def __init__(self, data: bytes) -> None:
        self._data = data

    async def iter_chunked(self, n):
        for start in range(0, len(self._data), n):
            yield self._data[start : start + n]


@pytest.mark.asyncio
async def test_cache_downloads_the_full_file_once_and_reuses_it(tmp_path):
    calls = []
    response = flexmock(status=200, content_length=None, content=_Body(_RESULTS.encode()))

    @asynccontextmanager
    async def fake_get(session, url, **kwargs):
        calls.append(url)
        yield response

    flexmock(tfr).should_receive("aiohttp_get_with_retries").replace_with(fake_get)
    cache = ResultsFileCache(tmp_path)

    first = await cache.file_for(flexmock(), ARTIFACT_URL)
    second = await cache.file_for(flexmock(), ARTIFACT_URL)

    assert first == second
    assert first.read_text() == _RESULTS
    assert calls == [f"{ARTIFACT_URL}/results-junit.xml"]


@pytest.mark.asyncio
async def test_search_tool_searches_the_cached_file(tmp_path):
    path = _write(tmp_path)
    cache = ResultsFileCache(tmp_path)

    async def file_for(session, artifact_url):
        return path

    flexmock(cache).should_receive("file_for").replace_with(file_for)
    tool = SearchTestingFarmResultsTool(results_cache=cache)

    result = await tool.run(input={"artifact_url": ARTIFACT_URL, "needle": "CVE-2025-1234"})

    assert result.result["matching_testcases"] == 1
    assert json.dumps(result.result)


@pytest.mark.asyncio
async def test_cache_removes_partial_download_when_transfer_times_out(tmp_path):
    class _Stalled:
        async def iter_chunked(self, n):
            yield b"<testsuites>"
            raise TimeoutError("stalled")

    response = flexmock(status=200, content_length=None, content=_Stalled())

    @asynccontextmanager
    async def fake_get(session, url, **kwargs):
        yield response

    flexmock(tfr).should_receive("aiohttp_get_with_retries").replace_with(fake_get)

    assert await ResultsFileCache(tmp_path).file_for(flexmock(), ARTIFACT_URL) is None
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_search_tool_names_an_unexpected_failure_instead_of_a_generic_tool_error(tmp_path):
    cache = ResultsFileCache(tmp_path)

    async def file_for(session, artifact_url):
        raise OSError("disk full")

    flexmock(cache).should_receive("file_for").replace_with(file_for)
    tool = SearchTestingFarmResultsTool(results_cache=cache)

    with pytest.raises(Exception) as excinfo:
        await tool.run(input={"artifact_url": ARTIFACT_URL, "needle": "CVE-2025-1234"})

    assert "OSError: disk full" in str(excinfo.value)


@pytest.mark.asyncio
async def test_concurrent_requests_for_one_file_download_it_once(tmp_path):
    """A search and a fetch of the same plan can run in parallel; they must share one download."""
    import asyncio

    calls = []

    class _Slow:
        async def iter_chunked(self, n):
            await asyncio.sleep(0.01)
            yield _RESULTS.encode()

    response = flexmock(status=200, content_length=None, content=_Slow())

    @asynccontextmanager
    async def fake_get(session, url, **kwargs):
        calls.append(url)
        yield response

    flexmock(tfr).should_receive("aiohttp_get_with_retries").replace_with(fake_get)
    cache = ResultsFileCache(tmp_path)

    first, second = await asyncio.gather(
        cache.file_for(flexmock(), ARTIFACT_URL), cache.file_for(flexmock(), ARTIFACT_URL)
    )

    assert first == second
    assert first.read_text() == _RESULTS
    assert calls == [f"{ARTIFACT_URL}/results-junit.xml"]


@pytest.mark.asyncio
async def test_search_tool_without_a_cache_downloads_into_a_scratch_directory_removed_afterwards(monkeypatch):
    """Registered on the gateway, the tool has no run cache: each request gets a scratch directory."""
    scratch_dirs = []

    async def file_for(self, session, artifact_url):
        scratch_dirs.append(self._directory)
        path = self._directory / "r.xml"
        path.write_text(_RESULTS)
        return path

    monkeypatch.setattr(ResultsFileCache, "file_for", file_for)

    result = await SearchTestingFarmResultsTool().run(
        input={"artifact_url": ARTIFACT_URL, "needle": "CVE-2025-1234"}
    )

    assert result.result["matching_testcases"] == 1
    assert len(scratch_dirs) == 1 and not scratch_dirs[0].exists()


def _fake_get_of(bodies, calls):
    @asynccontextmanager
    async def fake_get(session, url, **kwargs):
        calls.append((url, kwargs))
        status, body = bodies.get(url, (404, b""))
        yield flexmock(status=status, content_length=None, content=_Body(body))

    return fake_get


@pytest.mark.asyncio
async def test_cache_falls_back_to_the_next_candidate_when_the_first_is_malformed(tmp_path):
    calls = []
    bodies = {
        f"{ARTIFACT_URL}/results-junit.xml": (200, b"<html><body>not junit</body></html>"),
        f"{ARTIFACT_URL}/results.xml": (200, _RESULTS.encode()),
    }
    flexmock(tfr).should_receive("aiohttp_get_with_retries").replace_with(_fake_get_of(bodies, calls))

    path = await ResultsFileCache(tmp_path).file_for(flexmock(), ARTIFACT_URL)

    assert path.read_text() == _RESULTS
    assert [url for url, _ in calls] == [f"{ARTIFACT_URL}/results-junit.xml", f"{ARTIFACT_URL}/results.xml"]
    assert [f.name for f in tmp_path.iterdir()] == [path.name]


@pytest.mark.asyncio
async def test_cache_discards_truncated_xml(tmp_path):
    bodies = {f"{ARTIFACT_URL}/results-junit.xml": (200, b"<testsuites><testsuite name='a'>")}
    flexmock(tfr).should_receive("aiohttp_get_with_retries").replace_with(_fake_get_of(bodies, []))

    assert await ResultsFileCache(tmp_path).file_for(flexmock(), ARTIFACT_URL) is None
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_cache_never_follows_redirects_and_only_uses_https(tmp_path):
    calls = []
    flexmock(tfr).should_receive("aiohttp_get_with_retries").replace_with(
        _fake_get_of({f"{ARTIFACT_URL}/results-junit.xml": (302, b"")}, calls)
    )

    await ResultsFileCache(tmp_path).file_for(flexmock(), ARTIFACT_URL.replace("https", "http"))

    assert calls and all(url.startswith("https://") for url, _ in calls)
    assert all(kwargs == {"allow_redirects": False} for _, kwargs in calls)


@pytest.mark.asyncio
async def test_artifact_get_rejects_plaintext_and_foreign_hosts():
    for url in ("http://artifacts.osci.redhat.com/x.xml", "https://example.com/x.xml"):
        with pytest.raises(Exception, match=r"x\.xml"):
            async with tfr.artifact_get(flexmock(), url):
                pass


@pytest.mark.asyncio
async def test_cache_rejects_a_download_over_the_file_limit_and_removes_the_partial_file(tmp_path):
    bodies = {f"{ARTIFACT_URL}/results-junit.xml": (200, _RESULTS.encode())}
    flexmock(tfr).should_receive("aiohttp_get_with_retries").replace_with(_fake_get_of(bodies, []))

    cache = ResultsFileCache(tmp_path, max_file_bytes=50)

    assert await cache.file_for(flexmock(), ARTIFACT_URL) is None
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_cache_total_budget_counts_files_already_cached(tmp_path):
    (tmp_path / "other.xml").write_bytes(b"x" * 1000)
    bodies = {f"{ARTIFACT_URL}/results-junit.xml": (200, _RESULTS.encode())}
    flexmock(tfr).should_receive("aiohttp_get_with_retries").replace_with(_fake_get_of(bodies, []))

    cache = ResultsFileCache(tmp_path, max_file_bytes=10**6, max_total_bytes=1000 + len(_RESULTS) - 1)

    assert await cache.file_for(flexmock(), ARTIFACT_URL) is None
    assert [f.name for f in tmp_path.iterdir()] == ["other.xml"]


@pytest.mark.asyncio
async def test_cache_removes_partial_download_when_cancelled(tmp_path):
    import asyncio

    class _Hanging:
        async def iter_chunked(self, n):
            yield b"<testsuites>"
            await asyncio.sleep(60)

    @asynccontextmanager
    async def fake_get(session, url, **kwargs):
        yield flexmock(status=200, content_length=None, content=_Hanging())

    flexmock(tfr).should_receive("aiohttp_get_with_retries").replace_with(fake_get)

    task = asyncio.ensure_future(ResultsFileCache(tmp_path).file_for(flexmock(), ARTIFACT_URL))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert list(tmp_path.iterdir()) == []
