from contextlib import asynccontextmanager

import pytest
from flexmock import flexmock

from ymir.tools.unprivileged import greenwave
from ymir.tools.unprivileged.greenwave import FetchGreenWaveInput, FetchGreenWaveTool, greenwave_query_url

MODULE_NVR = "example-module-stable-8040020240101120000.abcdef12"
MODULE_URL = (
    "https://gating-status.osci.redhat.com/query"
    f"?type=redhat-module&nvr={MODULE_NVR}&product=rhel-8"
)


@pytest.mark.parametrize(
    "nvr, expected",
    [
        pytest.param(
            "foo-1.2.3-4.el8",
            "https://gating-status.osci.redhat.com/query?nvr=foo-1.2.3-4.el8",
            id="rpm-rhel8",
        ),
        pytest.param(
            "podman-5.4.0-1.el9_6",
            "https://gating-status.osci.redhat.com/query?nvr=podman-5.4.0-1.el9_6",
            id="rpm-rhel9",
        ),
        pytest.param(MODULE_NVR, MODULE_URL, id="module-hyphenated-name"),
        pytest.param(
            "postgresql-16-8100020250101123456.abcdef12",
            "https://gating-status.osci.redhat.com/query"
            "?type=redhat-module&nvr=postgresql-16-8100020250101123456.abcdef12&product=rhel-8",
            id="module-simple-name",
        ),
        pytest.param(
            "perl-5.32-9000020250101123456.0123abcd",
            "https://gating-status.osci.redhat.com/query"
            "?type=redhat-module&nvr=perl-5.32-9000020250101123456.0123abcd&product=rhel-9",
            id="module-rhel9",
        ),
        pytest.param(
            "example-module-stable-820240101120000.abcdef12",
            "https://gating-status.osci.redhat.com/query"
            "?type=redhat-module&nvr=example-module-stable-820240101120000.abcdef12&product=rhel-8",
            id="module-legacy-version",
        ),
    ],
)
def test_greenwave_query_url(nvr, expected):
    assert greenwave_query_url(nvr) == expected


def test_greenwave_query_url_rpm_with_context_like_release_is_not_a_module():
    nvr = "foo-1.2.3-20250101123456.el9"
    assert greenwave_query_url(nvr) == f"https://gating-status.osci.redhat.com/query?nvr={nvr}"


class _Response:
    def __init__(self, status, text):
        self.status = status
        self._text = text

    async def text(self):
        return self._text


@asynccontextmanager
async def _session_cm(*args, **kwargs):
    yield flexmock()


def _mock_get(requested_urls, response):
    @asynccontextmanager
    async def get_with_retries(session, url):
        requested_urls.append(url)
        yield response

    flexmock(greenwave.aiohttp).should_receive("ClientSession").replace_with(_session_cm)
    flexmock(greenwave).should_receive("aiohttp_get_with_retries").replace_with(get_with_retries)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "nvr, expected_url",
    [
        pytest.param(
            "foo-1.2.3-4.el8",
            "https://gating-status.osci.redhat.com/query?nvr=foo-1.2.3-4.el8",
            id="rpm",
        ),
        pytest.param(MODULE_NVR, MODULE_URL, id="module"),
    ],
)
async def test_fetch_greenwave_queries_expected_url(nvr, expected_url):
    requested_urls = []
    _mock_get(requested_urls, _Response(200, "<html>Policies Satisfied</html>"))

    output = await FetchGreenWaveTool().run(input=FetchGreenWaveInput(nvr=nvr))

    assert requested_urls == [expected_url]
    assert output.result == f"GreenWave Monitor URL: {expected_url}\n<html>Policies Satisfied</html>"


@pytest.mark.asyncio
async def test_fetch_greenwave_http_error():
    requested_urls = []
    _mock_get(requested_urls, _Response(404, "not found"))

    output = await FetchGreenWaveTool().run(input=FetchGreenWaveInput(nvr=MODULE_NVR))

    assert requested_urls == [MODULE_URL]
    assert output.result == "Failed to fetch GreenWave gating status (HTTP 404): not found"
