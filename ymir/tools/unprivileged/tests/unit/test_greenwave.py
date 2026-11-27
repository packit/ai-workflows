import json
from contextlib import asynccontextmanager

import pytest
from flexmock import flexmock

import ymir.tools.unprivileged.greenwave as greenwave_mod
from ymir.tools.unprivileged.greenwave import FetchTestingFarmResultsInput, FetchTestingFarmResultsTool

ARTIFACT_URL = "https://artifacts.osci.redhat.com/testing-farm/cbcb1edf-5f3a-4bcf-98da-08a87e084cef"


class _StreamedBody:
    """Mimics aiohttp's StreamReader: read(n) returns only the first buffered chunk, not n bytes."""

    def __init__(self, chunks):
        self._chunks = chunks

    async def read(self, n=-1):
        return self._chunks[0]

    async def iter_chunked(self, n):
        for chunk in self._chunks:
            yield chunk


@pytest.mark.asyncio
async def test_fetch_returns_whole_results_xml_when_body_arrives_in_chunks():
    # The late testcase sits past the first 8KB chunk, so reading only one chunk would miss it
    chunks = [
        b'<testsuites><testsuite name="/p"><testcase name="/early"><system-out>' + b"a" * 8000,
        b"</system-out></testcase>" + b'<testcase name="/late"/></testsuite></testsuites>',
    ]
    response = flexmock(status=200, content=_StreamedBody(chunks))

    @asynccontextmanager
    async def fake_get(session, url, **kwargs):
        yield response

    flexmock(greenwave_mod).should_receive("aiohttp_get_with_retries").replace_with(fake_get)

    tool = FetchTestingFarmResultsTool()
    result = await tool.run(input=FetchTestingFarmResultsInput(artifact_url=ARTIFACT_URL))

    names = [case["name"] for case in json.loads(result.result)["suites"][0]["testcases"]]
    assert names == ["/early", "/late"]


@pytest.mark.asyncio
async def test_fetch_returns_compact_json_of_every_testcase_without_system_out(monkeypatch):
    junit = (
        '<testsuites><testsuite name="/plans/all">'
        '<testcase name="/Security/CVE-2026-1"><system-out>' + "noise" * 5000 + "</system-out></testcase>"
        '<testcase name="/Regression/bz1"><failure message="assert 1 == 2">long trace</failure></testcase>'
        '<testcase name="/Smoke/x" result="error"/>'
        "</testsuite></testsuites>"
    )
    response = flexmock(status=200, content=_StreamedBody([junit.encode()]))

    @asynccontextmanager
    async def fake_get(session, url, **kwargs):
        yield response

    flexmock(greenwave_mod).should_receive("aiohttp_get_with_retries").replace_with(fake_get)

    result = await FetchTestingFarmResultsTool().run(
        input=FetchTestingFarmResultsInput(artifact_url=ARTIFACT_URL)
    )

    assert json.loads(result.result) == {
        "suites": [
            {
                "name": "/plans/all",
                "testcases": [
                    {"name": "/Security/CVE-2026-1", "status": "passed"},
                    {"name": "/Regression/bz1", "status": "failed", "message": "assert 1 == 2"},
                    {"name": "/Smoke/x", "status": "error"},
                ],
            }
        ]
    }
    assert "noise" not in result.result


@pytest.mark.asyncio
async def test_fetch_reads_results_file_past_ten_megabytes_without_truncating(monkeypatch):
    big_log = "x" * (6 * 1024 * 1024)
    junit = (
        '<testsuites><testsuite name="/plans/all">'
        f'<testcase name="/first"><system-out>{big_log}</system-out></testcase>'
        f'<testcase name="/second"><system-out>{big_log}</system-out></testcase>'
        '<testcase name="/last"><failure message="late failure"/></testcase>'
        "</testsuite></testsuites>"
    ).encode()
    chunks = [junit[i : i + 64 * 1024] for i in range(0, len(junit), 64 * 1024)]
    response = flexmock(status=200, content=_StreamedBody(chunks))

    @asynccontextmanager
    async def fake_get(session, url, **kwargs):
        yield response

    flexmock(greenwave_mod).should_receive("aiohttp_get_with_retries").replace_with(fake_get)

    result = await FetchTestingFarmResultsTool().run(
        input=FetchTestingFarmResultsInput(artifact_url=ARTIFACT_URL)
    )

    names = [case["name"] for case in json.loads(result.result)["suites"][0]["testcases"]]
    assert names == ["/first", "/second", "/last"]


@pytest.mark.asyncio
async def test_fetch_keeps_full_failure_message(monkeypatch):
    message = "Traceback line " * 100
    junit = (
        f'<testsuites><testsuite name="/p"><testcase name="/a"><failure message="{message}"/></testcase>'
        "</testsuite></testsuites>"
    )
    response = flexmock(status=200, content=_StreamedBody([junit.encode()]))

    @asynccontextmanager
    async def fake_get(session, url, **kwargs):
        yield response

    flexmock(greenwave_mod).should_receive("aiohttp_get_with_retries").replace_with(fake_get)

    result = await FetchTestingFarmResultsTool().run(
        input=FetchTestingFarmResultsInput(artifact_url=ARTIFACT_URL)
    )

    assert json.loads(result.result)["suites"][0]["testcases"][0]["message"] == message.strip()
