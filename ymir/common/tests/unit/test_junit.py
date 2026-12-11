from xml.etree.ElementTree import ParseError

import pytest

from ymir.common.junit import JunitStreamParser, parse_junit_text

_RESULTS = (
    '<?xml version="1.0"?>\n<testsuites>\n'
    ' <testsuite name="/plans/all" tests="3">\n'
    '  <testcase name="/a"><system-out>ok</system-out></testcase>\n'
    '  <testcase name="/b"><failure message="boom"/></testcase>\n'
    '  <testcase name="/c"><skipped message="not on arch"/></testcase>\n'
    " </testsuite>\n"
    ' <testsuite name="/plans/empty" tests="0"/>\n'
    "</testsuites>\n"
)


def test_parse_junit_text_returns_suites_with_status_message_and_logs():
    suites = parse_junit_text(
        '<testsuites><testsuite name="/p"><testcase name="/x"><failure message="m"/>'
        '<logs><log href="https://artifacts.osci.redhat.com/a.log"/></logs></testcase></testsuite></testsuites>'
    )

    [case] = suites[0].testcases
    assert (case.name, case.status, case.message) == ("/x", "failed", "m")
    assert case.log_urls == ["https://artifacts.osci.redhat.com/a.log"]


def test_parse_junit_text_keeps_suites_without_testcases():
    suites = parse_junit_text(_RESULTS)

    assert [(suite.name, len(suite.testcases)) for suite in suites] == [
        ("/plans/all", 3),
        ("/plans/empty", 0),
    ]
    assert [case.status for case in suites[0].testcases] == ["passed", "failed", "skipped"]


def test_stream_parser_gives_the_same_result_for_any_chunking():
    whole = parse_junit_text(_RESULTS)

    parser = JunitStreamParser()
    for start in range(0, len(_RESULTS), 7):
        parser.feed(_RESULTS[start : start + 7])

    assert parser.close() == whole


def test_stream_parser_does_not_cut_long_messages():
    message = "frame " * 500
    junit = f'<testsuites><testsuite name="/p"><testcase name="/a"><failure message="{message}"/>'
    [suite] = parse_junit_text(junit + "</testcase></testsuite></testsuites>")

    assert suite.testcases[0].message == message.strip()


def test_parse_junit_text_raises_on_a_file_cut_short():
    with pytest.raises(ParseError):
        parse_junit_text(_RESULTS[: _RESULTS.index('<testcase name="/b">') + 30])


def test_parser_keeps_classname_and_bounds_retained_testcases():
    cases = "".join(
        f'<testcase classname="C{i % 2}" name="t"><failure message="{"m" * 50}"/></testcase>'
        for i in range(6)
    )
    parser = JunitStreamParser(offset=1, limit=2, max_message_chars=10)
    parser.feed(f'<testsuites><testsuite name="/p">{cases}</testsuite></testsuites>')

    [suite] = parser.close()

    assert [(c.classname, c.message) for c in suite.testcases] == [("C1", "m" * 10), ("C0", "m" * 10)]
    assert suite.counts == {"failed": 6}
    assert parser.matching == 6
